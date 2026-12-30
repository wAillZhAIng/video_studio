from __future__ import annotations

import asyncio
import json
import math
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .ai_runner import discover_ffmpeg, run_multimodal_json
from .db import (
    FINAL_OUTPUTS_DIR,
    FIXED_OUTPUTS_DIR,
    add_log,
    get_conn,
    get_settings,
    get_task,
    update_task_fields,
)
from .jianying_mcp import queue_task_for_jianying_1080p
from .seedance_worker import probe_video_info

try:
    from PIL import Image, ImageDraw
except Exception:
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore

DECLIP_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["bad_segments", "summary"],
    "properties": {
        "bad_segments": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["start", "end", "severity", "reason"],
                "properties": {
                    "start": {"type": "number", "minimum": 0},
                    "end": {"type": "number", "minimum": 0},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "reason": {"type": "string", "maxLength": 200},
                },
            },
        },
        "summary": {"type": "string", "maxLength": 400},
    },
}

SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _fmt_sec(sec: float) -> str:
    sec = max(0.0, float(sec))
    m = int(sec // 60)
    s = sec - m * 60
    return f"{m:02d}:{s:05.2f}"


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (name or "video").strip())
    return cleaned[:80] or "video"


def extract_timestamped_sheets(
    *,
    video_path: Path,
    duration: float,
    work_dir: Path,
    ffmpeg: str,
    fps: float | None = None,
) -> tuple[list[Path], str]:
    dur = max(0.5, float(duration or 0.0))
    if fps is None:
        fps = 3.0 if dur <= 12.0 else (2.0 if dur <= 32.0 else max(0.5, min(2.0, 64.0 / dur)))

    frames_dir = work_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-vf", f"fps={fps:.4f},scale=360:-2",
        "-q:v", "4",
        str(frames_dir / "frame_%04d.jpg"),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, creationflags=_creation_flags())
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 抽帧失败：{proc.stderr.decode('utf-8', errors='replace')[-300:]}")

    frame_files = sorted(frames_dir.glob("frame_*.jpg"))
    if not frame_files:
        raise RuntimeError("未能抽取到有效视频帧。")

    frame_times = [min(dur, round((i + 0.5) / fps, 2)) for i in range(len(frame_files))]
    sheets_dir = work_dir / "sheets"
    sheets_dir.mkdir(parents=True, exist_ok=True)
    sheet_paths: list[Path] = []
    guide_lines = [f"抽帧频率：{fps:.2f} fps（共 {len(frame_files)} 帧，视频总时长 {dur:.2f} 秒）"]

    if Image is not None and ImageDraw is not None:
        cols, rows = 4, 4
        per_sheet = cols * rows
        for s_idx in range(math.ceil(len(frame_files) / per_sheet)):
            batch_f = frame_files[s_idx * per_sheet:(s_idx + 1) * per_sheet]
            batch_t = frame_times[s_idx * per_sheet:(s_idx + 1) * per_sheet]
            with Image.open(batch_f[0]) as first:
                cw, ch = first.size
            canvas = Image.new("RGB", (cw * cols, ch * math.ceil(len(batch_f) / cols)), (14, 17, 23))
            draw = ImageDraw.Draw(canvas)
            cells = []
            for local_i, (fp, ts) in enumerate(zip(batch_f, batch_t)):
                r, c = local_i // cols, local_i % cols
                x0, y0 = c * cw, r * ch
                with Image.open(fp) as im:
                    if im.size != (cw, ch):
                        im = im.resize((cw, ch))
                    canvas.paste(im, (x0, y0))
                stamp = f"{_fmt_sec(ts)} ({ts:.2f}s)"
                draw.rectangle([x0 + 4, y0 + 4, x0 + 148, y0 + 24], fill=(0, 0, 0))
                draw.text((x0 + 8, y0 + 8), stamp, fill=(255, 255, 120))
                cells.append(f"({r+1}行{c+1}列={ts:.2f}s)")
            out_sheet = sheets_dir / f"sheet_{s_idx + 1:02d}.jpg"
            canvas.save(out_sheet, format="JPEG", quality=85)
            sheet_paths.append(out_sheet)
            guide_lines.append(f"- {out_sheet.name}：" + " ".join(cells))
    else:
        step = max(1, math.ceil(len(frame_files) / 20))
        for idx in range(0, len(frame_files), step):
            dst = sheets_dir / f"frame_{frame_times[idx]:06.2f}s.jpg"
            dst.write_bytes(frame_files[idx].read_bytes())
            sheet_paths.append(dst)
            guide_lines.append(f"- {dst.name} = {frame_times[idx]:.2f}s")

    return sheet_paths, "\n".join(guide_lines)


def sanitize_bad_segments(
    raw_segments: list[dict[str, Any]],
    duration: float,
    *,
    pad: float = 0.10,
    merge_gap: float = 0.40,
    max_remove_ratio: float = 0.38,
    min_keep_seconds: float = 2.0,
    min_severity: str = "high",
) -> dict[str, Any]:
    dur = max(0.0, float(duration or 0.0))
    if dur <= 0.2:
        return {
            "bad_segments": [], "keep_segments": [(0.0, dur)] if dur > 0 else [],
            "removed_seconds": 0.0, "removed_ratio": 0.0, "aborted": False, "abort_reason": "",
        }

    min_rank = SEVERITY_RANK.get(str(min_severity or "high").lower(), 3)
    filtered: list[dict[str, Any]] = []
    for seg in (raw_segments or []):
        if not isinstance(seg, dict):
            continue
        sev = str(seg.get("severity") or "low").lower()
        if SEVERITY_RANK.get(sev, 0) < min_rank:
            continue
        try:
            s, e = float(seg.get("start", 0.0)), float(seg.get("end", 0.0))
        except (TypeError, ValueError):
            continue
        if e <= s:
            s, e = s - 0.15, s + 0.15
        s = max(0.0, round(s - pad, 3))
        e = min(dur, round(e + pad, 3))
        if e - s < 0.05:
            continue
        filtered.append({
            "start": s, "end": e, "severity": sev,
            "reason": str(seg.get("reason") or "产品穿模/变形").strip()[:160],
        })

    filtered.sort(key=lambda x: (x["start"], x["end"]))
    merged: list[dict[str, Any]] = []
    for seg in filtered:
        if not merged or seg["start"] > merged[-1]["end"] + merge_gap:
            merged.append(dict(seg))
        else:
            prev = merged[-1]
            prev["end"] = max(prev["end"], seg["end"])
            if SEVERITY_RANK.get(seg["severity"], 0) > SEVERITY_RANK.get(prev["severity"], 0):
                prev["severity"] = seg["severity"]
            if seg["reason"] and seg["reason"] not in prev["reason"]:
                prev["reason"] = (prev["reason"] + "；" + seg["reason"])[:180]

    removed_seconds = round(sum(seg["end"] - seg["start"] for seg in merged), 3)
    removed_ratio = round(removed_seconds / dur, 4) if dur > 0 else 0.0
    aborted = bool(merged and (removed_ratio > max_remove_ratio or (dur - removed_seconds) < min_keep_seconds))
    abort_reason = (
        f"穿模占比过高（{removed_ratio * 100:.1f}%，{removed_seconds:.2f}s / {dur:.2f}s），触发防误删熔断保护，建议重新生成。"
        if aborted else ""
    )

    keep_segments: list[tuple[float, float]] = []
    if not aborted:
        cursor = 0.0
        for seg in merged:
            if seg["start"] - cursor >= 0.12:
                keep_segments.append((round(cursor, 3), round(seg["start"], 3)))
            cursor = max(cursor, seg["end"])
        if dur - cursor >= 0.12:
            keep_segments.append((round(cursor, 3), round(dur, 3)))
        if not keep_segments and not merged:
            keep_segments = [(0.0, round(dur, 3))]

    return {
        "bad_segments": merged,
        "keep_segments": keep_segments,
        "removed_seconds": removed_seconds,
        "removed_ratio": removed_ratio,
        "aborted": aborted,
        "abort_reason": abort_reason,
    }


def cut_video_cleanly(
    *,
    video_path: Path,
    keep_segments: list[tuple[float, float]],
    output_path: Path,
    ffmpeg: str,
    has_audio: bool = True,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    filter_parts: list[str] = []
    concat_inputs: list[str] = []

    for idx, (start, end) in enumerate(keep_segments):
        filter_parts.append(f"[0:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS[v{idx}]")
        concat_inputs.append(f"[v{idx}]")
        if has_audio:
            seg_dur = max(0.05, end - start)
            fade_d = min(0.025, seg_dur / 4.0)
            af = f"[0:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS"
            if fade_d >= 0.005:
                af += f",afade=t=in:st=0:d={fade_d:.3f},afade=t=out:st={max(0.0, seg_dur - fade_d):.3f}:d={fade_d:.3f}"
            af += f"[a{idx}]"
            filter_parts.append(af)
            concat_inputs.append(f"[a{idx}]")

    n = len(keep_segments)
    filter_parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a={1 if has_audio else 0}[outv]{'[outa]' if has_audio else ''}")

    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(video_path), "-filter_complex", ";".join(filter_parts), "-map", "[outv]"]
    if has_audio:
        cmd += ["-map", "[outa]", "-c:a", "aac", "-b:a", "192k"]
    cmd += ["-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output_path)]

    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=240, creationflags=_creation_flags())
    if proc.returncode != 0 or not output_path.is_file():
        raise RuntimeError(f"FFmpeg 裁剪失败：{proc.stderr.decode('utf-8', errors='replace')[-400:]}")
    return output_path


def run_declip_sync(task: dict[str, Any], settings: dict[str, str]) -> dict[str, Any]:
    raw_path = Path(task.get("raw_video_path") or "")
    if not raw_path.is_file():
        raise RuntimeError("找不到 Seedance 生成的原片文件。")
    ffmpeg = discover_ffmpeg(settings.get("ffmpeg_path", ""))
    if not ffmpeg:
        raise RuntimeError("未找到 FFmpeg，请在【引擎与飞书设置】中填写 ffmpeg.exe 路径。")

    dur, has_audio = probe_video_info(raw_path, settings)
    if dur <= 0:
        dur = float(task.get("video_duration") or task.get("duration") or 15.0)

    ref_imgs = task.get("ref_images") or []
    image_items: list[tuple[str, Path]] = []
    for idx, img in enumerate(ref_imgs[:6], 1):
        p = Path(img.get("local_path") or "")
        if p.is_file():
            image_items.append((f"真实无穿模产品参考图 @图片{idx} ({img.get('filename', p.name)})", p))
    if not image_items:
        raise RuntimeError("该任务未绑定飞书产品参考图，无法执行参考图对照去穿模。")

    with tempfile.TemporaryDirectory(prefix="svf-declip-") as tmp:
        wdir = Path(tmp)
        sheets, grid_guide = extract_timestamped_sheets(
            video_path=raw_path, duration=dur, work_dir=wdir, ffmpeg=ffmpeg,
        )
        for s_idx, sp in enumerate(sheets, 1):
            image_items.append((f"待质检视频抽帧拼图第 {s_idx} 张（每格左上角为秒数）", sp))

        prompt = (
            "你是一名严谨的 AI 视频产品穿模视觉质检专家。\n"
            "请将【真实无穿模产品参考图】与【待质检视频抽帧拼图】逐格对比，精准找出所有产品穿模或画面崩坏的时间区间。\n\n"
            f"【抽帧时间对照】\n{grid_guide}\n\n"
            "【判定标准】\n"
            "- high（必须切除）：产品明显穿模、肢体穿入产品内部、产品核心形状/结构融化变形、凭空多出或缺失部件、画面崩坏撕裂。\n"
            "- medium（较明显异常）：局部细节短暂扭曲或比例明显失真。\n"
            "- low（正常不要切）：运动模糊、光影反光、景深虚化。\n"
            f"- start 和 end 必须使用精确秒数（0 ~ {dur:.2f}），严格依据每格左上角时间戳。\n"
            "- 如果整片无明显穿模，返回空数组 bad_segments: []。\n"
            '请严格输出 JSON：{"bad_segments":[{"start":2.4,"end":3.1,"severity":"high","reason":"原因"}],"summary":"总结"}'
        )

        detected = run_multimodal_json(
            engine=settings.get("declip_engine", "antigravity"),
            prompt=prompt,
            image_items=image_items,
            json_schema=DECLIP_JSON_SCHEMA,
            settings=settings,
            work_dir=wdir,
        )

        sanitized = sanitize_bad_segments(
            detected.get("bad_segments") or [],
            dur,
            min_severity=settings.get("declip_min_severity", "high"),
        )
        if sanitized["aborted"]:
            return {
                "aborted": True,
                "abort_reason": sanitized["abort_reason"],
                "bad_segments": sanitized["bad_segments"],
                "removed_seconds": sanitized["removed_seconds"],
                "fixed_path": "",
                "summary": detected.get("summary", ""),
            }

        if not sanitized["bad_segments"]:
            return {
                "aborted": False,
                "abort_reason": "",
                "bad_segments": [],
                "removed_seconds": 0.0,
                "fixed_path": str(raw_path),
                "summary": detected.get("summary") or "质检通过，未发现明显穿模（直接沿用原片）",
            }

        FIXED_OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
        fixed_mp4 = FIXED_OUTPUTS_DIR / f"{_safe_filename(task['title'])}_{task['id']}_已去穿模.mp4"
        cut_video_cleanly(
            video_path=raw_path,
            keep_segments=sanitized["keep_segments"],
            output_path=fixed_mp4,
            ffmpeg=ffmpeg,
            has_audio=has_audio,
        )
        return {
            "aborted": False,
            "abort_reason": "",
            "bad_segments": sanitized["bad_segments"],
            "removed_seconds": sanitized["removed_seconds"],
            "fixed_path": str(fixed_mp4),
            "summary": detected.get("summary") or f"已精准切除 {len(sanitized['bad_segments'])} 处穿模（共 {sanitized['removed_seconds']:.2f}s）",
        }


class DeclipWorker:
    def __init__(self) -> None:
        self.running_task_id: int | None = None
        self._bg_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass

    def _next_fix_task_id(self) -> int | None:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM tasks WHERE fix_status = 'queued' ORDER BY id ASC LIMIT 1"
            ).fetchone()
        return int(row["id"]) if row else None

    async def _loop(self) -> None:
        while True:
            try:
                next_id = self._next_fix_task_id()
                if next_id is not None:
                    self.running_task_id = next_id
                    try:
                        await self._run_single_fix(next_id)
                    finally:
                        self.running_task_id = None
                    continue
            except Exception as exc:
                add_log(f"修视频队列调度异常：{exc}", level="error")
            await asyncio.sleep(2.0)

    async def _run_single_fix(self, task_id: int) -> None:
        task = get_task(task_id)
        if not task:
            return
        s = get_settings()
        update_task_fields(
            task_id,
            {"fix_status": "running", "fix_message": f"正在使用 {s['declip_engine']} 对照参考图识别穿模…"},
        )
        add_log(f"开始一键修视频 [{task['title']}]", level="info", task_id=task_id)

        try:
            res = await asyncio.to_thread(run_declip_sync, task, s)
            if res["aborted"]:
                update_task_fields(
                    task_id,
                    {
                        "fix_status": "aborted",
                        "fix_message": res["abort_reason"],
                        "bad_segments_json": json.dumps(res["bad_segments"], ensure_ascii=False),
                        "removed_seconds": res["removed_seconds"],
                    },
                )
                add_log(f"修视频触发熔断 [{task['title']}]：{res['abort_reason']}", level="warning", task_id=task_id)
                return

            fixed_path = res["fixed_path"]
            msg = res["summary"]
            no_cuts = not res.get("bad_segments")
            already_1080p = (
                no_cuts
                and task.get("upscale_status") == "done"
                and bool(task.get("final_video_path"))
                and Path(task["final_video_path"]).is_file()
            )
            auto_1080p = (not already_1080p) and s.get("declip_auto_jianying_1080p", "1") == "1" and bool(fixed_path and Path(fixed_path).is_file())

            upd: dict[str, Any] = {
                "fix_status": "done",
                "fix_message": msg,
                "fixed_video_path": fixed_path,
                "bad_segments_json": json.dumps(res["bad_segments"], ensure_ascii=False),
                "removed_seconds": res["removed_seconds"],
            }
            if not already_1080p:
                upd["final_video_path"] = fixed_path
                upd["final_video_dims"] = ""
            update_task_fields(task_id, upd)
            if auto_1080p:
                queue_task_for_jianying_1080p(task_id, force=True)
            add_log(f"一键修视频完成 [{task['title']}]：{msg}" + ("（已自动入队剪映 1080P 画质增强）" if auto_1080p else ""), level="info", task_id=task_id)
        except Exception as exc:
            err = str(exc)
            update_task_fields(task_id, {"fix_status": "failed", "fix_message": f"修复失败：{err[:160]}"})
            add_log(f"一键修视频失败 [{task['title']}]：{err}", level="error", task_id=task_id)


declip_worker = DeclipWorker()
