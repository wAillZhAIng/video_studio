from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

from .ai_runner import AiRunnerError, discover_ffmpeg, generate_image_with_antigravity, run_multimodal_json
from .asset_cleaner import SHOT_ANTI_DRIFT_SUFFIX, clean_product_assets, get_category_guardrail, resolve_product_category
from .db import (
    CACHE_DIR,
    FINAL_OUTPUTS_DIR,
    FIRST_FRAMES_DIR,
    FIXED_OUTPUTS_DIR,
    FIXED_SHOTS_DIR,
    RAW_OUTPUTS_DIR,
    RAW_SHOTS_DIR,
    add_log,
    get_product,
    get_settings,
    get_shot,
    get_task,
    list_reusable_product_shots,
    list_task_shots,
    refresh_task_shot_counts,
    replace_task_shots,
    update_shot_fields,
    update_task_fields,
)
from .declip_worker import (
    DECLIP_JSON_SCHEMA,
    cut_video_cleanly,
    extract_timestamped_sheets,
    sanitize_bad_segments,
)
from .jianying_mcp import queue_task_for_jianying_1080p
from .seedance_worker import probe_video_info
from .video_params import (
    GATEWAY_ONLY_CODES,
    format_http_error,
    normalize_video_params,
    request_with_retry,
    upload_asset_cached,
)


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (name or "video").strip())
    return cleaned[:80] or "video"


# ---------------------------------------------------------------- shot planning

SHOT_PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["shots"],
    "properties": {
        "shots": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["shot_index", "shot_role", "risk_level", "bound_tags", "first_frame_prompt", "video_prompt"],
                "properties": {
                    "shot_index": {"type": "integer", "minimum": 1},
                    "shot_role": {"type": "string", "maxLength": 40},
                    "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
                    "bound_tags": {"type": "array", "minItems": 1, "maxItems": 3, "items": {"type": "string"}},
                    "first_frame_prompt": {"type": "string", "maxLength": 900},
                    "video_prompt": {"type": "string", "maxLength": 1800},
                    "ref_clip_start": {"type": "number"},
                    "ref_clip_end": {"type": "number"},
                },
            },
        }
    },
}

DEFAULT_ROLE_NAMES = ["钩子引入", "核心稳态卖点", "场景收尾", "细节展示", "使用演示", "行动号召"]


def _shot_counts(task: dict[str, Any], settings: dict[str, str]) -> tuple[int, int]:
    try:
        shot_dur = int(settings.get("shot_duration", "4") or 4)
    except Exception:
        shot_dur = 4
    shot_dur = max(4, min(8, shot_dur))
    try:
        total = int(task.get("duration") or 15)
    except Exception:
        total = 15
    # 15s 脚本规划 3 个 4s 快节奏双拍分镜（总计费 12s，比 3×5s 省 20%，通过同态双拍+自动剪死帧呈现 5~6 个快切节拍）
    num = max(2, min(5, round(total / max(5, shot_dur))))
    return num, shot_dur


def _tag_lookup(images: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i, im in enumerate(images, 1):
        out[str(im.get("tag") or f"@图片{i}")] = im
    return out


def _normalize_tag(tag: str) -> str:
    m = re.search(r"(\d+)", str(tag))
    return f"@图片{m.group(1)}" if m else str(tag)


def _default_bound(images: list[dict[str, Any]], shot_index: int) -> list[dict[str, Any]]:
    if not images:
        return []
    front = [im for im in images if im.get("role") == "front"]
    hand = [im for im in images if im.get("role") == "handheld_scale"]
    detail = [im for im in images if im.get("role") in ("detail", "side_back", "active_state")]
    pool: list[dict[str, Any]] = []
    if shot_index == 1:
        pool = (front[:1] + hand[:1] + detail[:1])
    elif shot_index == 2:
        pool = (front[:1] + detail[:2])
    else:
        pool = (front[:1] + hand[:1])
    if not pool:
        pool = images[:3]
    seen: list[dict[str, Any]] = []
    for im in pool:
        if im not in seen:
            seen.append(im)
    return seen[:3]


def _fallback_split_script_into_shots(script: str, num_shots: int) -> list[str]:
    text = (script or "").strip()
    blocks = re.split(r"(?=镜头\s*\d+\s*[（(|｜])", text)
    blocks = [b.strip() for b in blocks if b.strip() and re.match(r"镜头\s*\d+", b.strip())]
    if len(blocks) >= 1:
        return blocks[:6]
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paras) >= num_shots:
        size = max(1, len(paras) // num_shots)
        return ["\n".join(paras[i * size:(i + 1) * size if i < num_shots - 1 else None]) for i in range(num_shots)]
    return [text] * num_shots if text else [""] * num_shots


def plan_shots_for_task(
    task: dict[str, Any], product: dict[str, Any] | None, settings: dict[str, str], force: bool = False
) -> list[dict[str, Any]]:
    if not force:
        existing = list_task_shots(task["id"])
        if existing:
            return existing
    images: list[dict[str, Any]] = list(task.get("ref_images") or [])
    num_shots, shot_dur = _shot_counts(task, settings)
    category = resolve_product_category(product or {}, settings) if product is not None else "hard_gadget"
    _, profile = get_category_guardrail(category, (product or {}).get("product_name", ""), task.get("prompt", ""))

    image_lines = []
    image_items: list[tuple[str, Path]] = []
    for i, im in enumerate(images, 1):
        tag = str(im.get("tag") or f"@图片{i}")
        image_lines.append(f"- {tag}: 角色={im.get('role', '-')}，状态={im.get('state_label', '-')}")
        p = Path(im.get("local_path") or "")
        if p.is_file():
            image_items.append((f"{tag} ({im.get('role', '')})", p))

    # 第一档（零额外费用）：把参考视频的 12 帧时间戳动作拼图交给分镜导演，精准还原参考视频的多次按压/交互节奏
    ref_vid_note = ""
    ref_vid_dur = 0.0
    ref_vid_path = Path((product or {}).get("ref_video_path") or "")
    if ref_vid_path.is_file():
        ffmpeg_bin = discover_ffmpeg(settings.get("ffmpeg_path", ""))
        if ffmpeg_bin:
            ref_vid_dur, _ = probe_video_info(ref_vid_path, settings)
            ref_vid_dur = ref_vid_dur if ref_vid_dur > 0 else 12.0
            sb_dir = CACHE_DIR / "storyboards" / f"prod_{(product or {}).get('id', 0)}_plan"
            sb_dir.mkdir(parents=True, exist_ok=True)
            try:
                ref_fps = max(0.5, min(2.0, 12.0 / ref_vid_dur))
                ref_sheets, ref_guide = extract_timestamped_sheets(
                    video_path=ref_vid_path, duration=ref_vid_dur, work_dir=sb_dir, ffmpeg=ffmpeg_bin, fps=ref_fps
                )
                if ref_sheets:
                    image_items.append(("参考视频动作节奏抽帧拼图（含秒数水印，用于还原手速与多次按压频率）", ref_sheets[0]))
                    ref_vid_note = (
                        f"\n【参考视频动作拼图（总长 {ref_vid_dur:.1f}s，请务必查看）】\n{ref_guide}\n"
                        "- 请精准还原参考视频里的真人手部交互频率（若参考视频有多次连续按压/多点交替轻捏，必须在 video_prompt 中明确写出 2~3 次干脆连续按压动作，严禁缩水为呆滞的单次按压）；\n"
                        "- 同时为每个分镜填好最对应的参考视频时间段 ref_clip_start 与 ref_clip_end（每段 3.0~4.5 秒，在 0~"
                        f"{ref_vid_dur:.1f} 之间）；严禁照搬参考视频的人物面貌与背景。\n"
                    )
            except Exception:
                pass

    prompt = (
        "你是 TikTok 爆款电商短视频分镜导演，请把下面的完整脚本拆成高节奏、零穿模的原子分镜，只输出 JSON。\n"
        f"【总镜头数】恰好 {num_shots} 个，每个镜头请求时长 {shot_dur} 秒。\n"
        f"【品类物理规则】{profile['rules']}\n"
        "【快节奏与防穿模并重规则（极重要）】\n"
        "1. 严禁慢动作、严禁“花 3 秒极缓慢轻转 15 度”、严禁在镜头末尾静止发呆超过 0.4 秒！全片必须采用 1.0x 真实日常干脆利落的手速与紧凑运镜节奏。\n"
        f"2. 同稳态多拍/高频交互：在保持同一商品稳态与同一载体的前提下，每个 {shot_dur} 秒镜头内要充分还原参考视频的高频真实交互（如 2~3 次干脆利落的连续多点按压、交替点按、紧接推近微距看回弹纹理），绝不要把多次按压弱化成呆滞的单次按压。\n"
        "3. 镜头定位分工：镜头 1 为专属开场视觉钩子（强代入感、抓眼球）；镜头 2 及后续核心卖点/材质镜优先采用【近景/微距聚焦手与产品、背景自然虚化】的构图，突出质感且便于多视频跨条无缝拼接。\n"
        "- bound_tags：只绑定 1~3 张与该镜头稳态一致的参考图（例如 @图片1），严禁把互相冲突的状态（闭合/展开、关灯/开灯、磁吸贴合/磁吸分离、穿前/穿后）放进同一镜头；若商品依赖载体（如手机壳+磁吸配件、瓶身+瓶盖），需确保载体结构完整（如摄像头模组不被遮挡、接触面贴合无穿模）；\n"
        "- risk_level：商品静置/推镜为 low；手已握住做利落移动/翻腕展示为 medium；开盖、深按、穿脱、换手为 high；\n"
        "- first_frame_prompt：该镜头第 0 秒起始静态画面的写实描述（真实光线、商品尺寸与状态、手指已自然贴合就位、五指结构准确，无文字水印，不要纯白影棚背景）；\n"
        f"- video_prompt：{shot_dur} 秒紧凑高密度动作描述（明确多次按压或前后 2 秒的紧凑动作推进），务必引用所绑定的 @图片k。\n"
        "- 对 high 风险动作请跳过凌空接触瞬间（第 0 秒手已自然就位），但核心交互动作本身必须清晰可见、频率饱满、干脆利落。\n"
        f"【可用参考图】\n{chr(10).join(image_lines) or '（无）'}"
        f"{ref_vid_note}\n"
        f"【完整脚本】\n{(task.get('prompt') or '').strip()}\n"
    )

    shots_raw: list[dict[str, Any]] = []
    try:
        res = run_multimodal_json(
            engine=settings.get("fission_engine", "antigravity"),
            prompt=prompt,
            image_items=image_items,
            json_schema=SHOT_PLAN_SCHEMA,
            settings=settings,
        )
        shots_raw = [s for s in (res.get("shots") or []) if isinstance(s, dict) and str(s.get("video_prompt") or "").strip()]
    except Exception as exc:
        add_log(f"分镜规划调用失败，改用脚本规则拆分：{exc}", level="warning", task_id=task["id"])

    lookup = _tag_lookup(images)
    planned: list[dict[str, Any]] = []
    if shots_raw:
        shots_raw = sorted(shots_raw, key=lambda s: int(s.get("shot_index") or 0))[:6]
        for idx, s in enumerate(shots_raw, 1):
            bound = []
            for t in s.get("bound_tags") or []:
                im = lookup.get(_normalize_tag(t))
                if im and im not in bound:
                    bound.append(im)
            if not bound:
                bound = _default_bound(images, idx)
            vp = str(s.get("video_prompt") or "").strip()
            if SHOT_ANTI_DRIFT_SUFFIX not in vp:
                vp = f"{vp}\n{SHOT_ANTI_DRIFT_SUFFIX}"
            planned.append({
                "shot_index": idx,
                "shot_role": str(s.get("shot_role") or DEFAULT_ROLE_NAMES[(idx - 1) % 6])[:40],
                "duration": shot_dur,
                "risk_level": str(s.get("risk_level") or "medium"),
                "prompt": vp,
                "first_frame_prompt": str(s.get("first_frame_prompt") or "").strip(),
                "bound_images": bound[:3],
                "ref_clip_start": float(s["ref_clip_start"]) if isinstance(s.get("ref_clip_start"), (int, float)) else -1.0,
                "ref_clip_end": float(s["ref_clip_end"]) if isinstance(s.get("ref_clip_end"), (int, float)) else -1.0,
            })
    else:
        for idx, block in enumerate(_fallback_split_script_into_shots(task.get("prompt", ""), num_shots), 1):
            bound = _default_bound(images, idx)
            planned.append({
                "shot_index": idx,
                "shot_role": DEFAULT_ROLE_NAMES[(idx - 1) % 6],
                "duration": shot_dur,
                "risk_level": "medium",
                "prompt": f"{block}\n【物理约束】{profile['rules']}\n{SHOT_ANTI_DRIFT_SUFFIX}",
                "first_frame_prompt": f"写实静态画面：{block[:240]}。{profile['grip']}无文字水印，不要纯白影棚背景。",
                "bound_images": bound,
            })
    return replace_task_shots(task["id"], planned)


# ---------------------------------------------------------------- first frame lock

FIRST_FRAME_QA_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["passed", "issue", "fix_hint"],
    "properties": {
        "passed": {"type": "boolean"},
        "issue": {"type": "string", "maxLength": 200},
        "fix_hint": {"type": "string", "maxLength": 200},
    },
}


def synthesize_and_verify_first_frame(
    shot: dict[str, Any], task: dict[str, Any], category_key: str, settings: dict[str, str]
) -> Path | None:
    bound_paths = [Path(b.get("local_path") or "") for b in (shot.get("bound_images") or [])]
    bound_paths = [p for p in bound_paths if p.is_file()]
    if not bound_paths:
        update_shot_fields(shot["id"], {"first_frame_status": "fallback"})
        return None
    _, profile = get_category_guardrail(category_key)
    out = FIRST_FRAMES_DIR / f"task_{task['id']}_shot_{shot['shot_index']}.png"
    base_prompt = (shot.get("first_frame_prompt") or shot.get("prompt") or "").strip()
    hint = ""
    for attempt in (1, 2):
        update_shot_fields(shot["id"], {"first_frame_status": "generating"})
        full_prompt = (
            f"{base_prompt}\n{hint}\n【硬性要求】参考图为同一件商品，画面中只出现一件该商品，外观/比例/颜色/Logo 与参考图完全一致；"
            f"{profile['grip']}五指结构准确、不穿模；严禁出现任何中英文促销文字、标语、水印、纯白/纯灰影棚背景或相框灰白边框；这是视频的第一帧静态画面。"
        )
        try:
            generate_image_with_antigravity(
                prompt=full_prompt,
                output_path=out,
                reference_images=bound_paths[:3],
                aspect_ratio=task.get("ratio") or "9:16",
                image_name=f"ff_t{task['id']}_s{shot['shot_index']}",
                settings=settings,
            )
        except AiRunnerError as exc:
            add_log(f"首帧生成失败，回退为参考图直出：{exc}", level="warning", task_id=task["id"])
            update_shot_fields(shot["id"], {"first_frame_status": "fallback"})
            return None
        try:
            qa = run_multimodal_json(
                engine=settings.get("declip_engine", "antigravity"),
                prompt=(
                    "请对比【待检首帧】与【真实商品参考图】，判断首帧是否合格：只有一件商品；几何/颜色/Logo 一致；"
                    "手指数量与握姿正常、没有手指穿入商品；没有促销文字水印；背景不是纯白或纯灰影棚。"
                    '输出 JSON：{"passed":true/false,"issue":"问题","fix_hint":"重绘时的修正提示"}'
                ),
                image_items=[("待检首帧", out)] + [(f"真实商品参考图{i + 1}", p) for i, p in enumerate(bound_paths[:2])],
                json_schema=FIRST_FRAME_QA_SCHEMA,
                settings=settings,
            )
        except Exception as exc:
            add_log(f"首帧质检不可用，直接采用：{exc}", level="warning", task_id=task["id"])
            update_shot_fields(shot["id"], {"first_frame_path": str(out), "first_frame_status": "locked"})
            return out
        if qa.get("passed"):
            update_shot_fields(shot["id"], {"first_frame_path": str(out), "first_frame_status": "locked"})
            return out
        hint = f"【上一版问题，请修正】{qa.get('issue', '')}；{qa.get('fix_hint', '')}"
    update_shot_fields(shot["id"], {"first_frame_status": "fallback", "first_frame_path": ""})
    return None


# ---------------------------------------------------------------- QA + stitching


SHOT_QA_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["bad_segments", "active_start", "active_end", "summary"],
    "properties": {
        "bad_segments": DECLIP_JSON_SCHEMA["properties"]["bad_segments"],
        "active_start": {"type": "number", "minimum": 0},
        "active_end": {"type": "number", "minimum": 0},
        "summary": {"type": "string", "maxLength": 400},
    },
}


def inspect_shot_clipping(
    shot_video_path: Path, ref_image_paths: list[Path], settings: dict[str, str], shot_id: int = 0
) -> dict[str, Any]:
    ffmpeg = discover_ffmpeg(settings.get("ffmpeg_path", ""))
    if not ffmpeg:
        return {"decision": "pass", "clean_path": shot_video_path, "reason": "未找到 FFmpeg，跳过质检", "removed_seconds": 0.0}
    dur, has_audio = probe_video_info(shot_video_path, settings)
    if dur <= 0:
        dur = 4.0
    image_items: list[tuple[str, Path]] = [
        (f"真实无穿模商品参考图{i + 1}", p) for i, p in enumerate(ref_image_paths[:4]) if p.is_file()
    ]
    try:
        with tempfile.TemporaryDirectory(prefix="svf-shotqa-") as tmp:
            wdir = Path(tmp)
            sheets, guide = extract_timestamped_sheets(
                video_path=shot_video_path, duration=dur, work_dir=wdir, ffmpeg=ffmpeg, fps=3.0
            )
            for s_idx, sp in enumerate(sheets, 1):
                image_items.append((f"待检分镜抽帧拼图{s_idx}（左上角为秒数）", sp))
            prompt = (
                "你是 AI 视频穿模质检与节奏精剪员。对比【真实商品参考图】与【待检抽帧拼图】，完成两件事：\n"
                "1. bad_segments：找出商品穿模/融化/变形、手指穿入商品、凭空多件商品、与参考图明显不一致的时间区间。\n"
                "   判定：high=必须剔除；medium=较明显异常；low=模糊/反光等正常现象不要报；无异常返回 []。\n"
                "2. active_start / active_end（黄金快节奏区间）：标出本段视频里动作最干脆饱满、且零穿模的起止秒数，"
                "自动去掉开头呆滞停顿帧或结尾超过 0.5 秒的静止发呆尾巴（区间长度至少 2.2 秒；若全段节奏都很紧凑则直接返回 0 与视频总时长）。\n"
                f"{guide}\n"
                f"所有秒数必须在 0 ~ {dur:.2f} 之间。\n"
                '输出 JSON：{"bad_segments":[],"active_start":0.2,"active_end":3.2,"summary":"总结"}'
            )
            detected = run_multimodal_json(
                engine=settings.get("declip_engine", "antigravity"),
                prompt=prompt,
                image_items=image_items,
                json_schema=SHOT_QA_SCHEMA,
                settings=settings,
                work_dir=wdir,
            )
    except Exception as exc:
        return {"decision": "pass", "clean_path": shot_video_path, "reason": f"质检引擎不可用，已跳过（{str(exc)[:80]}）", "removed_seconds": 0.0}

    san = sanitize_bad_segments(
        detected.get("bad_segments") or [], dur, min_severity=settings.get("declip_min_severity", "high")
    )
    if not san["bad_segments"]:
        # 零穿模：检查是否有超过 0.45s 的首尾呆滞死帧需要自动精剪提节奏
        try:
            a_s = max(0.0, min(dur, float(detected.get("active_start", 0.0))))
            a_e = max(0.0, min(dur, float(detected.get("active_end", dur))))
        except (TypeError, ValueError):
            a_s, a_e = 0.0, dur
        kept_len = round(a_e - a_s, 3)
        trim_saved = round(dur - kept_len, 3)
        if kept_len >= 2.2 and trim_saved >= 0.45:
            out = FIXED_SHOTS_DIR / f"shot_{shot_id}_clean.mp4"
            try:
                cut_video_cleanly(
                    video_path=shot_video_path, keep_segments=[(round(a_s, 3), round(a_e, 3))],
                    output_path=out, ffmpeg=ffmpeg, has_audio=has_audio,
                )
                return {
                    "decision": "trimmed", "clean_path": out,
                    "reason": f"零穿模 · 自动精剪呆滞帧（保留 {a_s:.1f}s–{a_e:.1f}s 快节奏精华）",
                    "removed_seconds": trim_saved,
                }
            except Exception:
                pass
        return {"decision": "pass", "clean_path": shot_video_path, "reason": "质检通过（零穿模）", "removed_seconds": 0.0}
    removed = float(san["removed_seconds"])
    if not san["aborted"] and removed <= 1.4 and (dur - removed) >= 2.2:
        out = FIXED_SHOTS_DIR / f"shot_{shot_id}_clean.mp4"
        try:
            cut_video_cleanly(
                video_path=shot_video_path, keep_segments=san["keep_segments"],
                output_path=out, ffmpeg=ffmpeg, has_audio=has_audio,
            )
            return {
                "decision": "trimmed", "clean_path": out,
                "reason": f"微裁边缘瑕疵 -{removed:.2f}s 后通过", "removed_seconds": removed,
            }
        except Exception as exc:
            return {"decision": "retry", "clean_path": None, "reason": f"裁剪失败：{exc}", "removed_seconds": removed}
    reason = san["abort_reason"] or "；".join(b["reason"] for b in san["bad_segments"])[:160] or detected.get("summary", "")
    return {"decision": "retry", "clean_path": None, "reason": reason, "removed_seconds": removed}


def _canvas_size(ratio: str, resolution: str) -> tuple[int, int]:
    short = {"480p": 480, "720p": 720, "1080p": 1080, "2k": 1440, "4k": 2160}.get((resolution or "720p").lower(), 720)
    try:
        a, b = [float(x) for x in (ratio or "9:16").split(":")]
    except Exception:
        a, b = 9.0, 16.0
    if a <= b:
        w, h = short, short * b / a
    else:
        w, h = short * a / b, short
    return int(round(w / 2) * 2), int(round(h / 2) * 2)


def stitch_shots_ffmpeg(
    shot_paths: list[Path], output_path: Path, ratio: str, resolution: str, settings: dict[str, str]
) -> tuple[Path, float]:
    ffmpeg = discover_ffmpeg(settings.get("ffmpeg_path", ""))
    if not ffmpeg:
        raise RuntimeError("未找到 FFmpeg，无法拼接分镜。")
    if not shot_paths:
        raise RuntimeError("没有可拼接的分镜视频。")
    try:
        speed = max(1.0, min(1.5, float(settings.get("video_pace_speed", "1.25") or 1.25)))
    except Exception:
        speed = 1.25
    try:
        hook_lead = max(0.0, min(0.8, float(settings.get("hook_trim_lead_sec", "0.35") or 0.35)))
    except Exception:
        hook_lead = 0.35
    W, H = _canvas_size(ratio, resolution)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd: list[str] = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    parts: list[str] = []
    labels: list[str] = []
    for i, p in enumerate(shot_paths):
        cmd += ["-i", str(p)]
        dur, has_audio = probe_video_info(p, settings)
        dur = dur if dur > 0 else 4.0
        lead = hook_lead if (i == 0 and hook_lead > 0.05 and dur - hook_lead >= 2.0) else 0.0
        eff_dur = max(0.2, (dur - lead) / speed)
        v_chain = [f"[{i}:v]"]
        if lead > 0:
            v_chain.append(f"trim=start={lead:.3f},setpts=PTS-STARTPTS,")
        else:
            v_chain.append("setpts=PTS-STARTPTS,")
        if speed > 1.01:
            v_chain.append(f"setpts=PTS/{speed:.4f},")
        v_chain.append(
            f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
            f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[v{i}]"
        )
        parts.append("".join(v_chain))

        fade = min(0.025, eff_dur / 4.0)
        fade_f = f",afade=t=in:st=0:d={fade:.3f},afade=t=out:st={max(0.0, eff_dur - fade):.3f}:d={fade:.3f}"
        if has_audio:
            a_trim = f"atrim=start={lead:.3f}:end={dur:.3f}" if lead > 0 else f"atrim=0:{dur:.3f}"
            a_tempo = f",atempo={speed:.4f}" if speed > 1.01 else ""
            parts.append(
                f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"{a_trim},asetpts=PTS-STARTPTS{a_tempo}{fade_f}[a{i}]"
            )
        else:
            parts.append(
                f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{eff_dur:.3f},"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS{fade_f}[a{i}]"
            )
        labels.append(f"[v{i}][a{i}]")
    parts.append(f"{''.join(labels)}concat=n={len(shot_paths)}:v=1:a=1[outv][outa]")
    cmd += [
        "-filter_complex", ";".join(parts), "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(output_path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600, creationflags=_creation_flags())
    if proc.returncode != 0 or not output_path.is_file():
        raise RuntimeError(f"FFmpeg 拼接失败：{proc.stderr.decode('utf-8', errors='replace')[-400:]}")
    total, _ = probe_video_info(output_path, settings)
    return output_path, total


def restitch_task_with_current_pace(task_id: int) -> dict[str, Any]:
    """Re-stitch an existing completed storyboard task using the current pace/lead settings without re-generating shots."""
    task = get_task(task_id)
    if not task:
        raise RuntimeError("任务不存在")
    shots = list_task_shots(task_id)
    clean_paths = [Path(sh["clean_shot_path"]) for sh in shots if sh.get("clean_shot_path") and Path(sh["clean_shot_path"]).is_file()]
    if not clean_paths:
        raise RuntimeError("该任务没有可重拼的分镜文件")
    s = get_settings()
    _, resolution, _ = normalize_video_params(task["model"], task["resolution"], 4)
    safe_title = _safe_filename(task["title"])
    stitched = FIXED_OUTPUTS_DIR / f"{safe_title}_{task_id}_防穿模成片.mp4"
    stitched, total_dur = stitch_shots_ffmpeg(clean_paths, stitched, task["ratio"], resolution, s)
    raw_copy = RAW_OUTPUTS_DIR / f"{safe_title}_{task_id}.mp4"
    raw_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(stitched, raw_copy)
    spd = s.get("video_pace_speed", "1.25")
    update_task_fields(task_id, {
        "raw_video_path": str(raw_copy),
        "fixed_video_path": str(stitched),
        "final_video_path": str(stitched),
        "video_duration": total_dur,
        "fix_status": "done",
        "fix_message": f"已按 {spd}x 快节奏重拼（含开场去静止起势 · 共 {total_dur:.1f}s）",
        "step_message": f"已完成：{stitched.name}",
    })
    return get_task(task_id) or {}


# ---------------------------------------------------------------- orchestration


def _simplify_prompt_for_safe_retry(prompt: str) -> str:
    scene = re.sub(r"\s+", " ", prompt or "").strip()[:140]
    return (
        "【稳态安全版】商品稳放在桌面或被手掌平稳托举保持静止，镜头缓慢推近或轻微环绕，仅有柔和自然的光影变化；"
        "禁止开合、按压、旋转、穿脱、换手等复杂交互。场景参考：" + scene + "\n" + SHOT_ANTI_DRIFT_SUFFIX
    )


def model_supports_ref_video(model: str) -> bool:
    low = (model or "").strip().lower()
    if low.startswith("seedance 2.0") or low in ("720fast", "480fast", "2.0-720p", "2.0-480p"):
        return False
    return True


def slice_ref_video_clip(
    ref_video_path: Path,
    *,
    shot_index: int,
    total_shots: int,
    planned_start: float,
    planned_end: float,
    product_id: int,
    settings: dict[str, str],
) -> Path | None:
    """Cut a compact muted <=4s H.264 clip from the product's reference video for Tier-2 motion cloning."""
    if not ref_video_path.is_file():
        return None
    ffmpeg = discover_ffmpeg(settings.get("ffmpeg_path", ""))
    if not ffmpeg:
        return None
    total_dur, _ = probe_video_info(ref_video_path, settings)
    if total_dur <= 0.8:
        return None
    if planned_start >= 0 and planned_end > planned_start + 1.0 and planned_start < total_dur:
        start = max(0.0, min(total_dur - 1.0, planned_start))
        end = min(total_dur, start + min(4.5, max(2.5, planned_end - start)))
    else:
        seg = max(2.5, min(4.0, total_dur / max(1, total_shots)))
        start = min(max(0.0, (shot_index - 1) * seg), max(0.0, total_dur - seg))
        end = min(total_dur, start + seg)
    if end - start < 1.0:
        start, end = 0.0, min(total_dur, 4.0)

    out_dir = CACHE_DIR / "ref_clips"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"prod{product_id}_s{shot_index}_{start:.1f}_{end:.1f}.mp4"
    if out.is_file() and out.stat().st_size > 2000:
        return out
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(ref_video_path),
        "-an", "-vf", "scale='min(720,iw)':-2,fps=30",
        "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(out),
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, creationflags=_creation_flags())
        if proc.returncode == 0 and out.is_file() and out.stat().st_size <= 19 * 1024 * 1024:
            return out
    except Exception:
        pass
    return None


async def _submit_and_download_shot(
    client: httpx.AsyncClient | None,
    *,
    base: str,
    api_key: str,
    model: str,
    resolution: str,
    ratio: str,
    duration: int,
    prompt: str,
    image_paths: list[Path],
    poll_interval: int,
    out_path: Path,
    shot_id: int,
    progress: Any,
    existing_remote_id: str = "",
    ref_video_path: Path | None = None,
) -> tuple[str, str]:
    """Submit one shot (or resume an already-submitted remote task) and download the MP4."""
    own_client = client is None
    active = client if client is not None else httpx.AsyncClient(
        limits=httpx.Limits(max_keepalive_connections=2, keepalive_expiry=15.0)
    )
    auth = {"Authorization": f"Bearer {api_key}"}

    async def _download(url: str) -> None:
        dl = await request_with_retry("GET", url, client=active, max_attempts=4, timeout=180.0)
        if dl.status_code >= 400:
            raise RuntimeError(format_http_error("下载成片失败", dl.status_code, dl.text))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(dl.content)

    try:
        remote_id = ""
        # ---- resume an already-submitted remote task (never pay twice) ----
        if existing_remote_id:
            rc = await request_with_retry(
                "GET", f"{base}/v1/studio/tasks/{existing_remote_id}", client=active,
                max_attempts=3, headers=auth, timeout=30.0,
            )
            if rc.status_code < 400:
                try:
                    dc = rc.json()
                    obj0 = dc.get("task") or dc.get("data") or dc
                except Exception:
                    obj0 = {}
                st0 = str(obj0.get("status") or "").lower()
                url0 = str(obj0.get("output_url") or "")
                if st0 == "completed" and url0:
                    progress("检测到已完成的云端任务，直接下载（不重复计费）")
                    await _download(url0)
                    return existing_remote_id, url0
                if st0 and st0 not in ("failed", "error", "cancelled"):
                    remote_id = existing_remote_id
                    progress("续跑已提交的云端任务（不重复计费）")

        # ---- upload + create (only when not resuming) ----
        if not remote_id:
            refs: list[str] = []
            for i, p in enumerate(image_paths, 1):
                progress(f"上传参考图 {i}/{len(image_paths)}…")
                refs.append(await upload_asset_cached(active, base=base, api_key=api_key, model=model, file_path=p))
            ref_vids: list[str] = []
            if ref_video_path and ref_video_path.is_file() and model_supports_ref_video(model):
                progress("上传 4s 参考动作视频片段…")
                vref = await upload_asset_cached(
                    active, base=base, api_key=api_key, model=model,
                    file_path=ref_video_path, kind="video", content_type="video/mp4",
                )
                ref_vids.append(vref)
            payload: dict[str, Any] = {
                "model": model, "prompt": prompt, "resolution": resolution, "duration": duration, "ratio": ratio,
            }
            if refs:
                payload["reference_images"] = refs
            if ref_vids:
                payload["reference_videos"] = ref_vids
            r = await request_with_retry(
                "POST", f"{base}/v1/studio/videos", client=active, headers=auth, json=payload,
                timeout=45.0, retry_statuses=GATEWAY_ONLY_CODES,
            )
            if r.status_code == 400:
                raise PermissionError(f"创建任务返回 400（已暂停队列，请检查余额或参数）：{r.text[:300]}")
            if r.status_code >= 400:
                raise RuntimeError(format_http_error("创建视频任务失败", r.status_code, r.text))
            res = r.json()
            remote_id = str((res.get("task") or {}).get("id") or res.get("id") or (res.get("data") or {}).get("id") or "")
            if not remote_id:
                raise RuntimeError(f"未获取到 task.id：{res}")
            update_shot_fields(shot_id, {"remote_task_id": remote_id})

        # ---- poll ----
        polls = 0
        bad_polls = 0
        max_polls = max(30, int(1500 / max(10, poll_interval)))
        while polls < max_polls:
            await asyncio.sleep(poll_interval)
            polls += 1
            r4 = await request_with_retry(
                "GET", f"{base}/v1/studio/tasks/{remote_id}", client=active, max_attempts=3, headers=auth, timeout=30.0,
            )
            if r4.status_code >= 500:
                bad_polls += 1
                if bad_polls > 4:
                    raise RuntimeError(format_http_error("轮询状态失败", r4.status_code, r4.text))
                progress(f"云端网关暂时波动，稍后重试（{bad_polls}/4）")
                continue
            if r4.status_code >= 400:
                raise RuntimeError(format_http_error("轮询状态失败", r4.status_code, r4.text))
            bad_polls = 0
            d4 = r4.json()
            obj = d4.get("task") or d4.get("data") or d4
            status = str(obj.get("status") or "").lower()
            progress(f"生成中（第 {polls} 次轮询：{status or 'pending'}）")
            url = str(obj.get("output_url") or "")
            if status == "completed" and url:
                await _download(url)
                return remote_id, url
            if status in ("failed", "error", "cancelled"):
                raise RuntimeError(f"云端分镜任务失败 ({status}): {obj.get('error') or obj}")
        raise RuntimeError("分镜生成轮询超时")
    finally:
        if own_client:
            await active.aclose()


def _pick_pool_shot(
    pool: list[dict[str, Any]],
    *,
    shot_index: int,
    used_shot_ids: set[int],
    used_source_tasks: set[int],
) -> dict[str, Any] | None:
    """Select the least-used verified pool shot, rotating across distinct master tasks for anti-dedup variety."""
    avail = [c for c in pool if int(c["id"]) not in used_shot_ids]
    if not avail:
        return None
    avail.sort(
        key=lambda c: (
            1 if int(c["task_id"]) in used_source_tasks else 0,
            0 if int(c["shot_index"]) == shot_index else 1,
            int(c.get("reuse_count") or 0),
            int(c["id"]),
        )
    )
    return avail[0]


async def run_storyboard_task(worker: Any, task_id: int) -> None:
    task = get_task(task_id)
    if not task:
        return
    s = get_settings()
    base = (s["nblol_api_base"].strip() or "https://nblol.cc").rstrip("/")
    api_key = s["nblol_api_key"].strip()
    poll_interval = max(10, int(s.get("poll_interval_seconds") or "10"))
    try:
        max_retries = max(0, min(5, int(s.get("shot_max_retries", "3") or 3)))
    except Exception:
        max_retries = 3

    def set_msg(msg: str, step: int = 2) -> None:
        update_task_fields(task_id, {"step": step, "step_message": msg})

    if not api_key:
        msg = "未填写 NBlol API Key，请先在【引擎与飞书设置】中配置"
        update_task_fields(task_id, {"status": "failed", "error_message": msg, "step_message": msg})
        worker.paused = True
        return

    update_task_fields(task_id, {"status": "running", "step": 1, "error_message": "", "step_message": "分镜流水线启动…"})
    add_log(f"分镜流水线开始 [{task['title']}]", task_id=task_id)

    try:
        product = get_product(task["product_id"]) if task.get("product_id") else None
        if product and s.get("enable_asset_purify", "1") == "1" and product.get("clean_status") != "done":
            set_msg("整理 SKU 素材包（品类识别/去牛皮癣/比例锚点）…", 1)
            product = await asyncio.to_thread(clean_product_assets, product["id"], s, False)
        if product and product.get("cleaned_images") and not list_task_shots(task_id):
            update_task_fields(task_id, {"ref_images_json": json.dumps(product["cleaned_images"], ensure_ascii=False)})
        task = get_task(task_id) or task
        category = resolve_product_category(product or {}, s) if product else "hard_gadget"

        shots = list_task_shots(task_id)
        if not shots:
            set_msg("AI 拆分快节奏防穿模分镜…", 1)
            shots = await asyncio.to_thread(plan_shots_for_task, task, product, s, False)
            task = get_task(task_id) or task

        model, resolution, _ = normalize_video_params(task["model"], task["resolution"], 4)
        total = len(shots)

        # 方案 A：批量裂变自动复用同商品零穿模好镜头池（仅复用中后段分镜 >=2，分镜 1 永远新生成专属钩子）
        reuse_pool: list[dict[str, Any]] = []
        if s.get("enable_shot_pool_reuse", "1") == "1" and task.get("product_id"):
            reuse_pool = list_reusable_product_shots(int(task["product_id"]), exclude_task_id=task_id, min_pool_size=4)
        used_pool_ids: set[int] = {
            int(sh.get("reused_from_shot_id") or 0) for sh in shots if int(sh.get("reused_from_shot_id") or 0) > 0
        }
        used_pool_tasks: set[int] = set()
        reused_saved_sec = 0

        for shot in shots:
            shot = get_shot(shot["id"]) or shot
            if shot["status"] == "completed":
                continue
            tag = f"分镜 {shot['shot_index']}/{total}"
            if (
                reuse_pool
                and int(shot["shot_index"]) >= 2
                and not int(shot.get("skip_pool_reuse") or 0)
            ):
                cand = _pick_pool_shot(
                    reuse_pool,
                    shot_index=int(shot["shot_index"]),
                    used_shot_ids=used_pool_ids,
                    used_source_tasks=used_pool_tasks,
                )
                if cand is not None:
                    used_pool_ids.add(int(cand["id"]))
                    used_pool_tasks.add(int(cand["task_id"]))
                    reused_saved_sec += int(shot["duration"] or 4)
                    reason = (
                        f"自动复用零穿模好镜头（源自任务 #{cand['task_id']} 分镜 #{cand['shot_index']}，"
                        f"省 {shot['duration']}s 费用）"
                    )
                    update_shot_fields(shot["id"], {
                        "status": "completed",
                        "qa_status": "reused",
                        "qa_reason": reason,
                        "reused_from_shot_id": int(cand["id"]),
                        "raw_shot_path": str(cand.get("raw_shot_path") or cand["clean_shot_path"]),
                        "clean_shot_path": str(cand["clean_shot_path"]),
                        "first_frame_status": "reused",
                    })
                    set_msg(f"{tag}：{reason}")
                    add_log(f"[{task['title']}] {tag} {reason}", task_id=task_id)
                    refresh_task_shot_counts(task_id)
                    continue
            attempt = int(shot.get("retry_count") or 0)
            while True:
                if worker.paused:
                    update_task_fields(task_id, {"status": "queued", "step_message": "队列已暂停，分镜进度已保留"})
                    return
                tag = f"分镜 {shot['shot_index']}/{total}"
                update_shot_fields(shot["id"], {"status": "running", "error_message": ""})
                shot = get_shot(shot["id"]) or shot
                prompt = shot["prompt"]
                last_try = attempt >= max_retries and attempt > 0
                if last_try:
                    prompt = _simplify_prompt_for_safe_retry(prompt)
                    update_shot_fields(shot["id"], {"first_frame_path": "", "first_frame_status": "fallback"})
                    shot = get_shot(shot["id"]) or shot
                elif (
                    s.get("enable_first_frame_lock", "1") == "1"
                    and shot["risk_level"] in ("medium", "high")
                    and shot.get("first_frame_status") != "locked"
                    and shot.get("first_frame_status") != "fallback"
                ):
                    set_msg(f"{tag}：合成并质检静态首帧…")
                    await asyncio.to_thread(synthesize_and_verify_first_frame, shot, task, category, s)
                    shot = get_shot(shot["id"]) or shot

                image_paths: list[Path] = []
                ff = Path(shot.get("first_frame_path") or "")
                if shot.get("first_frame_status") == "locked" and ff.is_file():
                    image_paths.append(ff)
                for b in shot.get("bound_images") or []:
                    p = Path(b.get("local_path") or "")
                    if p.is_file() and p not in image_paths:
                        image_paths.append(p)

                ref_vid_clip: Path | None = None
                if (
                    s.get("enable_ref_video_motion", "0") == "1"
                    and product
                    and product.get("ref_video_path")
                    and model_supports_ref_video(model)
                    and not last_try
                ):
                    ref_vid_clip = await asyncio.to_thread(
                        slice_ref_video_clip,
                        Path(product["ref_video_path"]),
                        shot_index=int(shot["shot_index"]),
                        total_shots=total,
                        planned_start=float(shot.get("ref_clip_start") if shot.get("ref_clip_start") is not None else -1.0),
                        planned_end=float(shot.get("ref_clip_end") if shot.get("ref_clip_end") is not None else -1.0),
                        product_id=int(product["id"]),
                        settings=s,
                    )
                    if ref_vid_clip:
                        prompt = (
                            f"{prompt}\n【参考视频动作复刻】严格学习 @视频1 中的真人手部按压频率、连续多次按压节奏与运镜速度，"
                            "严禁复制 @视频1 的人物面貌、美甲与原背景，商品外观与场景严格以参考图片和文字脚本为准。"
                        )

                _, _, shot_dur = normalize_video_params(model, resolution, shot["duration"], has_av_ref=bool(ref_vid_clip))
                raw_path = RAW_SHOTS_DIR / f"task{task_id}_shot{shot['shot_index']}_try{attempt}.mp4"
                try:
                    remote_id, url = await _submit_and_download_shot(
                        None, base=base, api_key=api_key, model=model, resolution=resolution,
                        ratio=task["ratio"], duration=shot_dur, prompt=prompt,
                        image_paths=image_paths[:6], poll_interval=poll_interval,
                        out_path=raw_path, shot_id=shot["id"],
                        existing_remote_id=str(shot.get("remote_task_id") or ""),
                        ref_video_path=ref_vid_clip,
                        progress=lambda m, _t=tag: set_msg(f"{_t}：{m}"),
                    )
                except PermissionError as exc:
                    worker.paused = True
                    update_shot_fields(shot["id"], {"status": "pending", "error_message": str(exc)[:300]})
                    raise RuntimeError(str(exc)) from exc
                update_shot_fields(shot["id"], {
                    "remote_task_id": remote_id, "output_url": url, "raw_shot_path": str(raw_path),
                })

                set_msg(f"{tag}：逐帧穿模质检…")
                qa = await asyncio.to_thread(
                    inspect_shot_clipping, raw_path,
                    [Path(b.get("local_path") or "") for b in (shot.get("bound_images") or [])], s, shot["id"],
                )
                decision = qa["decision"]
                if decision in ("pass", "trimmed"):
                    update_shot_fields(shot["id"], {
                        "status": "completed", "qa_status": decision, "qa_reason": qa["reason"],
                        "clean_shot_path": str(qa["clean_path"]), "removed_seconds": qa["removed_seconds"],
                        "retry_count": attempt,
                    })
                    break
                if attempt >= max_retries:
                    update_shot_fields(shot["id"], {
                        "status": "completed", "qa_status": "warn_kept", "qa_reason": qa["reason"],
                        "clean_shot_path": str(raw_path), "retry_count": attempt,
                    })
                    add_log(f"{tag} 重试 {attempt} 次仍有穿模风险，保留当前版本：{qa['reason']}", level="warning", task_id=task_id)
                    break
                attempt += 1
                update_shot_fields(shot["id"], {
                    "status": "pending", "qa_status": "retrying", "qa_reason": qa["reason"], "retry_count": attempt,
                    "remote_task_id": "",
                })
                add_log(f"{tag} 穿模质检未通过，仅重抽该镜（第 {attempt}/{max_retries} 次）：{qa['reason']}", level="warning", task_id=task_id)
            refresh_task_shot_counts(task_id)

        shots = list_task_shots(task_id)
        clean_paths = [Path(sh["clean_shot_path"]) for sh in shots if sh.get("clean_shot_path")]
        if len(clean_paths) != len(shots) or not all(p.is_file() for p in clean_paths):
            raise RuntimeError("存在未完成的分镜，无法拼接。")
        set_msg("FFmpeg 拼接全部分镜…", 3)
        safe_title = _safe_filename(task["title"])
        stitched = FIXED_OUTPUTS_DIR / f"{safe_title}_{task_id}_防穿模成片.mp4"
        stitched, total_dur = await asyncio.to_thread(
            stitch_shots_ffmpeg, clean_paths, stitched, task["ratio"], resolution, s
        )
        raw_copy = RAW_OUTPUTS_DIR / f"{safe_title}_{task_id}.mp4"
        raw_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(stitched, raw_copy)
        msg = (
            f"快节奏分镜首帧锁定 + 逐镜去穿模拼接完成（复用好镜头省 {reused_saved_sec}s 费用）"
            if reused_saved_sec > 0
            else "快节奏分镜首帧锁定 + 逐镜去穿模质检拼接完成"
        )
        removed = sum(float(sh.get("removed_seconds") or 0.0) for sh in shots)
        auto_1080p = s.get("declip_auto_jianying_1080p", "1") == "1"
        update_task_fields(task_id, {
            "status": "completed", "step": 4, "step_message": f"已完成：{stitched.name}", "archived": 1, "selected": 0,
            "raw_video_path": str(raw_copy), "fixed_video_path": str(stitched), "final_video_path": str(stitched),
            "final_video_dims": "",
            "video_duration": total_dur, "fix_status": "done", "fix_message": msg, "removed_seconds": removed,
        })
        if auto_1080p:
            queue_task_for_jianying_1080p(task_id, force=True)
        refresh_task_shot_counts(task_id)
        add_log(f"分镜流水线完成 [{task['title']}]：{stitched.name}" + ("（已自动入队剪映 1080P 画质增强）" if auto_1080p else ""), task_id=task_id)
    except Exception as exc:
        err = str(exc)
        update_task_fields(task_id, {"status": "failed", "error_message": err, "step_message": f"失败：{err[:120]}"})
        add_log(f"分镜流水线失败 [{task['title']}]：{err}", level="error", task_id=task_id)
