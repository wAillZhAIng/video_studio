from __future__ import annotations

import json
import asyncio
import math
import mimetypes
import re
import subprocess
import tempfile
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from .ai_runner import AiRunnerError, discover_ffmpeg, run_multimodal_json
from .asset_cleaner import clean_product_assets, get_category_guardrail, resolve_product_category
from .db import CACHE_DIR, add_log, get_conn, get_product, get_settings
from .video_params import normalize_video_params

try:
    from PIL import Image
except Exception:
    Image = None  # type: ignore

FEISHU_BASE = "https://open.feishu.cn/open-apis"

FISSION_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["fission_scripts"],
    "properties": {
        "fission_scripts": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["angle", "script"],
                "properties": {
                    "angle": {"type": "string", "maxLength": 80},
                    "script": {"type": "string", "minLength": 20, "maxLength": 4000},
                },
            },
        }
    },
}


def _safe_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (name or "asset").strip())
    return cleaned[:100] or "asset"


def parse_feishu_url(url: str) -> dict[str, str | None]:
    raw = (url or "").strip()
    if not raw:
        raise RuntimeError("请先在【引擎与飞书设置】中填写飞书多维表格链接。")
    parsed = urllib.parse.urlsplit(raw)
    qs = urllib.parse.parse_qs(parsed.query)
    table_id = (qs.get("table") or [""])[0].strip() or None
    wiki_m = re.search(r"/wiki/([A-Za-z0-9_-]+)", parsed.path)
    base_m = re.search(r"/base/([A-Za-z0-9_-]+)", parsed.path)
    if wiki_m:
        return {"kind": "wiki", "token": wiki_m.group(1), "table_id": table_id}
    if base_m:
        return {"kind": "base", "token": base_m.group(1), "table_id": table_id}
    raise RuntimeError("无法识别飞书链接，请提供含 /base/ 或 /wiki/ 的飞书多维表格 URL。")


def extract_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        parts = []
        for x in val:
            if isinstance(x, dict):
                parts.append(str(x.get("text") or x.get("name") or ""))
            else:
                parts.append(str(x))
        return "".join(parts).strip()
    if isinstance(val, dict):
        return str(val.get("text") or val.get("name") or "").strip()
    return str(val).strip()


def format_date(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, (int, float)) or (isinstance(val, str) and val.strip().isdigit()):
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts).strftime("%Y/%m/%d")
        except Exception:
            pass
    return extract_text(val)[:20]


def _extract_ref_video_storyboard(video_path: Path, out_jpg: Path, ffmpeg_bin: str | None) -> Path | None:
    """Extract up to 12 evenly spaced keyframes from the reference video into one compact storyboard sheet."""
    if not ffmpeg_bin or not video_path.is_file():
        return None
    with tempfile.TemporaryDirectory(prefix="svf-refvid-") as tmp:
        tdir = Path(tmp)
        pattern = str(tdir / "f_%02d.jpg")
        cmd = [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path),
            "-vf", "fps=1.0,scale=320:-2",
            "-frames:v", "12", "-q:v", "5", pattern,
        ]
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=True)
        except Exception:
            return None
        frames = sorted(tdir.glob("f_*.jpg"))
        if not frames:
            return None
        out_jpg.parent.mkdir(parents=True, exist_ok=True)
        if Image is not None:
            cols = 4
            rows = math.ceil(len(frames) / cols)
            with Image.open(frames[0]) as first:
                cw, ch = first.size
            canvas = Image.new("RGB", (cw * cols, ch * rows), (14, 17, 23))
            for idx, fp in enumerate(frames):
                with Image.open(fp) as im:
                    if im.size != (cw, ch):
                        im = im.resize((cw, ch))
                    canvas.paste(im, ((idx % cols) * cw, (idx // cols) * ch))
            canvas.save(out_jpg, format="JPEG", quality=80)
            return out_jpg
        out_jpg.write_bytes(frames[0].read_bytes())
        return out_jpg


async def _get_tenant_token(client: httpx.AsyncClient, app_id: str, app_secret: str) -> str:
    resp = await client.post(
        f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=20.0,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"飞书鉴权失败：{data.get('msg') or data}")
    return str(data["tenant_access_token"])


async def _resolve_target(client: httpx.AsyncClient, token: str, table_url: str) -> tuple[str, str]:
    parsed = parse_feishu_url(table_url)
    headers = {"Authorization": f"Bearer {token}"}
    if parsed["kind"] == "wiki":
        r = await client.get(
            f"{FEISHU_BASE}/wiki/v2/spaces/get_node",
            headers=headers,
            params={"token": parsed["token"]},
            timeout=20.0,
        )
        d = r.json()
        if d.get("code") != 0:
            raise RuntimeError(f"解析飞书 Wiki 节点失败：{d.get('msg') or d}")
        app_token = str(((d.get("data") or {}).get("node") or {}).get("obj_token") or "")
    else:
        app_token = str(parsed["token"] or "")

    table_id = parsed["table_id"]
    if not table_id:
        r = await client.get(
            f"{FEISHU_BASE}/bitable/v1/apps/{app_token}/tables",
            headers=headers,
            params={"page_size": 20},
            timeout=20.0,
        )
        d = r.json()
        if d.get("code") != 0:
            raise RuntimeError(f"获取飞书数据表列表失败：{d.get('msg') or d}")
        items = (d.get("data") or {}).get("items") or []
        if not items:
            raise RuntimeError("该飞书多维表格没有任何数据表。")
        table_id = str(items[0]["table_id"])
    return app_token, str(table_id)


async def _download_media(
    client: httpx.AsyncClient,
    token: str,
    file_token: str,
    filename: str,
    subdir: str,
) -> tuple[str, str, int]:
    target_dir = CACHE_DIR / _safe_name(subdir)
    target_dir.mkdir(parents=True, exist_ok=True)
    local_file = target_dir / _safe_name(filename)
    if local_file.exists() and local_file.stat().st_size > 0:
        ctype = mimetypes.guess_type(local_file.name)[0] or "application/octet-stream"
        return str(local_file), ctype, local_file.stat().st_size

    r = await client.get(
        f"{FEISHU_BASE}/drive/v1/medias/{file_token}/download",
        headers={"Authorization": f"Bearer {token}"},
        timeout=90.0,
    )
    r.raise_for_status()
    local_file.write_bytes(r.content)
    ctype = r.headers.get("content-type", "").split(";")[0].strip()
    if not ctype or ctype == "application/octet-stream":
        ctype = mimetypes.guess_type(local_file.name)[0] or "application/octet-stream"
    return str(local_file), ctype, len(r.content)


def find_fission_columns(field_names: list[str], prefix: str) -> list[str]:
    matched: list[tuple[int, str]] = []
    for name in field_names:
        m = re.match(rf"^{re.escape(prefix)}\s*(\d+)$", name.strip())
        if m:
            matched.append((int(m.group(1)), name))
    matched.sort(key=lambda x: x[0])
    return [name for _, name in matched]


def _next_fission_slot(scripts: list[dict[str, Any]], prefix: str = "裂变脚本") -> str:
    nums = [0]
    for s in scripts:
        m = re.search(r"(\d+)\s*$", str(s.get("slot") or ""))
        if m:
            nums.append(int(m.group(1)))
    return f"{prefix}{max(nums) + 1}"


def extract_script_duration(script_text: str, default_duration: int = 15) -> int:
    """Extract target video duration (seconds) from script text, falling back to default_duration."""
    txt = (script_text or "").strip()
    if not txt:
        return default_duration
    m_total = re.search(r"(?:视频)?总时长\s*[:：]\s*(\d{1,2})\s*(?:秒|s\b)", txt, re.I)
    if m_total:
        val = int(m_total.group(1))
        if 4 <= val <= 30:
            return val
    # Check explicit timestamps like 00:14-00:15, 00:11—00:13, or 10-15s
    max_end = 0
    for m in re.finditer(r"00:(\d{2})\s*[-–—~至到]\s*00:(\d{2})", txt):
        end_s = int(m.group(2))
        if 4 <= end_s <= 30:
            max_end = max(max_end, end_s)
    if max_end == 0:
        for m in re.finditer(r"(?<!\d)(\d{1,2})\s*(?:秒|s)?\s*[-–—~]\s*(\d{1,2})\s*(?:秒|s\b)", txt, re.I):
            end_s = int(m.group(2))
            if 4 <= end_s <= 30:
                max_end = max(max_end, end_s)
    return max_end if 4 <= max_end <= 30 else default_duration


def generate_fission_scripts_for_product(
    product: dict[str, Any],
    *,
    need_count: int,
    existing_scripts: list[dict[str, Any]],
    settings: dict[str, str],
) -> list[dict[str, Any]]:
    """Run multimodal fission using prompt template + reference script + reference images + reference video frames."""
    if need_count <= 0:
        return existing_scripts

    ref_images = product.get("cleaned_images") or product.get("ref_images") or []
    image_items: list[tuple[str, Path]] = []
    img_desc_lines: list[str] = []
    for idx, img in enumerate(ref_images, 1):
        p = Path(img.get("local_path") or "")
        if p.is_file():
            label = f"@图片{idx} ({img.get('filename', p.name)})"
            image_items.append((label, p))
            img_desc_lines.append(f"- @图片{idx}: {img.get('filename', p.name)}")

    gen_mode = (settings.get("generation_mode") or "storyboard").strip().lower()
    ref_script_text = (product.get("ref_script") or "").strip()
    prefer_ref_script = gen_mode == "direct" and len(ref_script_text) >= 120

    ref_vid_path = Path(product.get("ref_video_path") or "")
    storyboard_note = ""
    if ref_vid_path.is_file():
        ffmpeg_bin = discover_ffmpeg(settings.get("ffmpeg_path", ""))
        sb_path = CACHE_DIR / "storyboards" / f"prod_{product['id']}_ref.jpg"
        sb = _extract_ref_video_storyboard(ref_vid_path, sb_path, ffmpeg_bin)
        if sb:
            if prefer_ref_script:
                image_items.append(("参考视频关键帧拼图（仅作手部按压频次与慢回弹物理手感参考）", sb))
                storyboard_note = (
                    "已附带【参考视频关键帧拼图】，仅用于参考手部按压频率、慢回弹物理质感与手持透视；"
                    "【重要】分镜段数、时间轴颗粒度（含逐秒拆解）、总时长与口播结构必须严格以【原始参考脚本母本】为准，不要用参考视频的切镜去覆盖参考脚本！"
                )
            else:
                image_items.append(("参考视频关键帧拼图（节奏/构图/光影参考）", sb))
                storyboard_note = "已附带【参考视频关键帧拼图】，请吸收其镜头节奏、构图与光影氛围，但产品外观严格以 @图片1~@图片N 为准。"

    existing_preview = ""
    if existing_scripts:
        lines = [f"- 已有裂变{i + 1}: {s.get('script', '')[:120]}..." for i, s in enumerate(existing_scripts)]
        existing_preview = "\n【已有裂变脚本（新裂变必须与之有明显差异，不要重复角度）】\n" + "\n".join(lines)

    template = (settings.get("fission_prompt_template") or "").strip()
    cat_key = resolve_product_category(product, settings)
    _, cat_profile = get_category_guardrail(cat_key)
    if prefer_ref_script:
        guard_text = (
            f"\n\n【品类物理防穿模规则（{cat_profile['label']}）】{cat_profile['rules']}\n"
            "【一键直出 · 严格按原始参考脚本裂变规则（最高优先级）】\n"
            "1. 当前为「一键直出」模式，且已提供精细的【原始参考脚本母本】。你必须**严格沿用【原始参考脚本母本】的分镜段数、时间轴格式（例如逐秒拆解【00:00-00:01】…或原始时间段）、总时长与口播台词结构**，严禁私自改写成 4 秒一段的分镜、严禁删减口播或缩水总时长！\n"
            "2. 裂变差异化只体现在：更换美国本土生活场景、人物手部/穿搭细节、光线氛围与更具转化力的英文口播台词及开头钩子；物理规范、核心交互动作与慢回弹细节完整保留。\n"
            "3. 若上方模板中出现“以原视频为唯一镜头依据”的表述，在本任务中一律让位于【原始参考脚本母本】的时间轴结构；严禁复用参考视频原人物面貌、美甲与原背景。\n"
            "4. 【纯净无字规范】即使原始参考脚本的口播带有括号中文翻译（如 `English...（中文翻译）`），裂变脚本中也**只准输出纯英文台词、严禁附带括号中文翻译**，并明确标明「仅纯人声画外音，画面中严禁出现任何中英文字幕、贴片或文字」。"
        )
    else:
        guard_text = (
            f"\n\n【品类物理防穿模规则（{cat_profile['label']}）】{cat_profile['rules']}\n"
            "【分镜与动作节奏规则】请忠实吸收参考视频关键帧中的真实手部交互频率与紧凑节奏（如参考视频有连续多次按压、多点交替轻捏，裂变脚本必须保留这种干脆解压的多次交互，不要缩水成呆滞的单次按压）；"
            "仅禁止在同一分镜内混合互相冲突的产品状态（如分离与贴合、开盖与闭盖），严禁复用参考视频原人物面貌与原背景。\n"
            "【纯净无字规范】外语口播台词严禁附带括号中文翻译，画面中严禁出现任何中英文字幕、文字或贴片。"
        )
    template = template + guard_text
    prompt = (
        f"{template}\n\n"
        f"【产品名称】{product.get('product_name', '')}\n"
        f"【可用真实产品参考图编号（严格按以下编号引用）】\n"
        + ("\n".join(img_desc_lines) if img_desc_lines else "（无参考图）")
        + (f"\n{storyboard_note}" if storyboard_note else "")
        + f"\n\n【原始参考脚本母本】\n{product.get('ref_script', '').strip()}\n"
        + existing_preview
        + f"\n\n请一次性裂变生成 **恰好 {need_count} 条** 互不相同的视频脚本，返回严格 JSON："
        '{"fission_scripts": [{"angle": "裂变切入角度简述", "script": "完整可直接生成的视频脚本"}, ...]}'
    )

    result = run_multimodal_json(
        engine=settings.get("fission_engine", "antigravity"),
        prompt=prompt,
        image_items=image_items,
        json_schema=FISSION_JSON_SCHEMA,
        settings=settings,
    )
    generated = result.get("fission_scripts") or []
    merged = list(existing_scripts)
    for item in generated[:need_count]:
        if isinstance(item, dict) and str(item.get("script") or "").strip():
            merged.append({
                "slot": _next_fission_slot(merged),
                "angle": str(item.get("angle") or f"裂变角度{len(merged) + 1}").strip()[:80],
                "script": str(item.get("script")).strip(),
            })
    return merged


def enqueue_product_scripts(product_id: int, settings: dict[str, str], force_new: bool = False) -> int:
    """Create or update Seedance tasks for original reference script (if enabled) + all fission scripts."""
    product = get_product(product_id)
    if not product:
        return 0

    include_original = settings.get("include_original_script", "1") == "1"
    model = settings.get("default_model", "seedance 2.6") or "seedance 2.6"
    resolution = settings.get("default_resolution", "720p") or "720p"
    try:
        duration = int(settings.get("default_duration", "15") or 15)
    except Exception:
        duration = 15
    model, resolution, duration = normalize_video_params(model, resolution, duration)
    ratio = settings.get("default_ratio", "9:16") or "9:16"
    gen_mode = (settings.get("generation_mode") or "storyboard").strip().lower()
    if gen_mode not in ("storyboard", "direct"):
        gen_mode = "storyboard"
    ref_images_json = json.dumps(
        product.get("cleaned_images") or product.get("ref_images") or [], ensure_ascii=False
    )

    items_to_sync: list[tuple[str, str, str]] = []
    if include_original and product.get("ref_script", "").strip():
        items_to_sync.append(("original", "参考脚本", product["ref_script"].strip()))
    for idx, f in enumerate(product.get("fission_scripts") or [], 1):
        slot = str(f.get("slot") or f"裂变脚本{idx}")
        script = str(f.get("script") or "").strip()
        if script:
            items_to_sync.append(("fission", slot, script))

    created_or_updated = 0
    with get_conn() as conn:
        for source_kind, slot, script in items_to_sync:
            title = f"{product['product_name']} · {slot}"
            item_dur = duration
            if gen_mode == "direct":
                _, _, item_dur = normalize_video_params(model, resolution, extract_script_duration(script, duration))
            existing = conn.execute(
                "SELECT id, status FROM tasks WHERE product_id = ? AND source_slot = ? AND archived = 0 "
                "ORDER BY id DESC LIMIT 1",
                (product_id, slot),
            ).fetchone()
            if existing and force_new and existing["status"] == "completed":
                conn.execute("UPDATE tasks SET archived = 1, selected = 0 WHERE id = ?", (existing["id"],))
                existing = None
            if existing:
                if existing["status"] in ("draft", "failed"):
                    conn.execute(
                        """
                        UPDATE tasks
                        SET title = ?, prompt = ?, ref_images_json = ?, model = ?, resolution = ?,
                            duration = ?, generation_mode = ?, updated_at = datetime('now', 'localtime')
                        WHERE id = ?
                        """,
                        (title, script, ref_images_json, model, resolution, item_dur, gen_mode, existing["id"]),
                    )
                created_or_updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO tasks (
                        product_id, source_kind, source_slot, title, prompt,
                        model, resolution, duration, ratio, ref_images_json,
                        selected, status, generation_mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'draft', ?)
                    """,
                    (
                        product_id, source_kind, slot, title, script,
                        model, resolution, item_dur, ratio, ref_images_json, gen_mode,
                    ),
                )
                created_or_updated += 1
    return created_or_updated


def enqueue_single_script(
    product_id: int,
    *,
    kind: str,
    index: int = -1,
    settings: dict[str, str] | None = None,
    force_new: bool = True,
) -> dict[str, Any]:
    """Enqueue exactly one script card (original or one fission script) as a Seedance task."""
    from .db import get_task

    product = get_product(product_id)
    if not product:
        raise RuntimeError("产品不存在")
    s = settings or get_settings()
    if kind == "original":
        source_kind, slot, script = "original", "参考脚本", (product.get("ref_script") or "").strip()
    else:
        fissions = product.get("fission_scripts") or []
        if not (0 <= index < len(fissions)):
            raise RuntimeError("裂变脚本不存在")
        item = fissions[index]
        source_kind = "fission"
        slot = str(item.get("slot") or f"裂变脚本{index + 1}")
        script = str(item.get("script") or "").strip()
    if not script:
        raise RuntimeError("脚本内容为空")

    try:
        duration = int(s.get("default_duration", "15") or 15)
    except Exception:
        duration = 15
    model, resolution, duration = normalize_video_params(
        s.get("default_model", "seedance 2.6") or "seedance 2.6",
        s.get("default_resolution", "720p") or "720p",
        duration,
    )
    ratio = s.get("default_ratio", "9:16") or "9:16"
    gen_mode = (s.get("generation_mode") or "storyboard").strip().lower()
    if gen_mode not in ("storyboard", "direct"):
        gen_mode = "storyboard"
    if gen_mode == "direct":
        _, _, duration = normalize_video_params(model, resolution, extract_script_duration(script, duration))
    ref_images_json = json.dumps(product.get("cleaned_images") or product.get("ref_images") or [], ensure_ascii=False)
    title = f"{product['product_name']} · {slot}"
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id, status FROM tasks WHERE product_id = ? AND source_slot = ? AND archived = 0 ORDER BY id DESC LIMIT 1",
            (product_id, slot),
        ).fetchone()
        if existing and force_new and existing["status"] == "completed":
            conn.execute("UPDATE tasks SET archived = 1, selected = 0 WHERE id = ?", (existing["id"],))
            existing = None
        if existing and existing["status"] in ("draft", "failed"):
            conn.execute(
                "UPDATE tasks SET title = ?, prompt = ?, ref_images_json = ?, model = ?, resolution = ?, "
                "duration = ?, generation_mode = ?, updated_at = datetime('now', 'localtime') WHERE id = ?",
                (title, script, ref_images_json, model, resolution, duration, gen_mode, existing["id"]),
            )
            task_id = int(existing["id"])
        elif existing:
            task_id = int(existing["id"])
        else:
            cur = conn.execute(
                "INSERT INTO tasks (product_id, source_kind, source_slot, title, prompt, model, resolution, duration, "
                "ratio, ref_images_json, selected, status, generation_mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'draft', ?)",
                (product_id, source_kind, slot, title, script, model, resolution, duration, ratio, ref_images_json, gen_mode),
            )
            task_id = int(cur.lastrowid)
    return get_task(task_id) or {}


async def sync_feishu_and_fission(
    *,
    run_fission: bool = True,
    auto_enqueue: bool = True,
    fission_count_override: int | None = None,
    engine_override: str | None = None,
) -> dict[str, Any]:
    s = get_settings()
    if fission_count_override is not None:
        s["fission_count"] = str(max(0, min(20, int(fission_count_override))))
    if engine_override:
        s["fission_engine"] = engine_override

    app_id = s["feishu_app_id"].strip()
    app_secret = s["feishu_app_secret"].strip()
    table_url = s["feishu_table_url"].strip()
    if not app_id or not app_secret or not table_url:
        raise RuntimeError("请先在【引擎与飞书设置】中填写飞书 App ID、App Secret 和多维表格链接。")

    target_fission_count = max(0, min(20, int(s.get("fission_count", "2") or 2)))
    overwrite_existing = s.get("fission_overwrite_existing", "0") == "1"

    col_product = s["feishu_field_product"].strip() or "产品名"
    col_ref_vid = s["feishu_field_ref_video"].strip() or "参考视频"
    col_ref_img = s["feishu_field_ref_images"].strip() or "参考图"
    col_ref_script = s["feishu_field_ref_script"].strip() or "参考脚本"
    fission_prefix = s["feishu_field_fission_prefix"].strip() or "裂变脚本"

    synced_products = 0
    total_fissioned = 0
    total_tasks = 0
    errors: list[str] = []

    async with httpx.AsyncClient() as client:
        token = await _get_tenant_token(client, app_id, app_secret)
        headers = {"Authorization": f"Bearer {token}"}
        app_token, table_id = await _resolve_target(client, token, table_url)

        # Fetch field schema to discover 裂变脚本1, 裂变脚本2, ...
        f_resp = await client.get(
            f"{FEISHU_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
            headers=headers,
            params={"page_size": 100},
            timeout=20.0,
        )
        f_data = f_resp.json()
        if f_data.get("code") != 0:
            raise RuntimeError(f"读取飞书表格列失败：{f_data.get('msg') or f_data}")
        field_names = [str(it.get("field_name") or "") for it in ((f_data.get("data") or {}).get("items") or [])]
        fission_cols = find_fission_columns(field_names, fission_prefix)

        # Fetch all records
        records: list[dict[str, Any]] = []
        page_token = ""
        while True:
            params: dict[str, Any] = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            r = await client.get(
                f"{FEISHU_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                headers=headers,
                params=params,
                timeout=30.0,
            )
            payload = r.json()
            if payload.get("code") != 0:
                raise RuntimeError(f"拉取飞书记录失败：{payload.get('msg') or payload}")
            data = payload.get("data") or {}
            records.extend(data.get("items") or [])
            if not data.get("has_more"):
                break
            page_token = str(data.get("page_token") or "")

        for rec in records:
            record_id = str(rec.get("record_id") or "")
            fields = rec.get("fields") or {}
            product_name = extract_text(fields.get(col_product))
            ref_script = extract_text(fields.get(col_ref_script))
            if not product_name and not ref_script:
                continue
            if not product_name:
                product_name = f"产品_{record_id[-6:]}"

            created_date = format_date(fields.get("创建日期") or fields.get("上传时间") or fields.get("创建时间"))

            # Download reference images
            ref_images: list[dict[str, Any]] = []
            raw_imgs = fields.get(col_ref_img)
            if isinstance(raw_imgs, list):
                for idx_i, att in enumerate(raw_imgs, 1):
                    if not isinstance(att, dict) or not att.get("file_token"):
                        continue
                    fname = str(att.get("name") or f"ref_{idx_i}.jpg")
                    lpath, ctype, sz = await _download_media(
                        client, token, str(att["file_token"]), fname, f"feishu_{record_id}/images"
                    )
                    ref_images.append({
                        "tag": f"@图片{len(ref_images) + 1}",
                        "filename": fname,
                        "local_path": lpath,
                        "content_type": ctype,
                        "size_bytes": sz,
                    })

            # Download reference video (optional)
            ref_video_path = ""
            ref_video_name = ""
            raw_vids = fields.get(col_ref_vid)
            if isinstance(raw_vids, list) and raw_vids and isinstance(raw_vids[0], dict) and raw_vids[0].get("file_token"):
                v_att = raw_vids[0]
                ref_video_name = str(v_att.get("name") or "ref_video.mp4")
                ref_video_path, _, _ = await _download_media(
                    client, token, str(v_att["file_token"]), ref_video_name, f"feishu_{record_id}/video"
                )

            # Read existing fission scripts from Feishu columns
            existing_feishu_fissions: list[dict[str, Any]] = []
            if not overwrite_existing:
                for col in fission_cols:
                    txt = extract_text(fields.get(col))
                    if txt:
                        existing_feishu_fissions.append({"slot": col, "angle": "飞书已有", "script": txt})

            with get_conn() as conn:
                ex = conn.execute("SELECT id, fission_scripts_json FROM products WHERE feishu_record_id = ?", (record_id,)).fetchone()
                if ex:
                    prod_id = int(ex["id"])
                    if not existing_feishu_fissions and not overwrite_existing:
                        try:
                            existing_feishu_fissions = json.loads(ex["fission_scripts_json"] or "[]")
                        except Exception:
                            existing_feishu_fissions = []
                    conn.execute(
                        """
                        UPDATE products
                        SET feishu_app_token = ?, feishu_table_id = ?, product_name = ?,
                            created_date = ?, ref_script = ?, ref_video_path = ?, ref_video_name = ?,
                            ref_images_json = ?, fission_scripts_json = ?,
                            updated_at = datetime('now', 'localtime')
                        WHERE id = ?
                        """,
                        (
                            app_token, table_id, product_name, created_date, ref_script,
                            ref_video_path, ref_video_name,
                            json.dumps(ref_images, ensure_ascii=False),
                            json.dumps(existing_feishu_fissions, ensure_ascii=False),
                            prod_id,
                        ),
                    )
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO products (
                            feishu_record_id, feishu_app_token, feishu_table_id, product_name,
                            created_date, ref_script, ref_video_path, ref_video_name,
                            ref_images_json, fission_scripts_json, fission_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'synced')
                        """,
                        (
                            record_id, app_token, table_id, product_name, created_date, ref_script,
                            ref_video_path, ref_video_name,
                            json.dumps(ref_images, ensure_ascii=False),
                            json.dumps(existing_feishu_fissions, ensure_ascii=False),
                        ),
                    )
                    prod_id = int(cur.lastrowid)

            synced_products += 1
            if s.get("enable_asset_purify", "1") == "1" and ref_images:
                try:
                    add_log(f"正在整理「{product_name}」SKU 纯净素材包…")
                    await asyncio.to_thread(clean_product_assets, prod_id, s, False)
                except Exception as exc:
                    add_log(f"「{product_name}」素材清洗失败（已沿用原始参考图）：{exc}", level="warning")
            prod = get_product(prod_id)
            if not prod:
                continue

            # Run AI script fission if requested and we still need more scripts
            final_fissions = list(existing_feishu_fissions)
            need = max(0, target_fission_count - len(final_fissions))
            if run_fission and need > 0 and ref_script:
                try:
                    add_log(f"正在使用 {s['fission_engine']} 为「{product_name}」裂变 {need} 条脚本…")
                    final_fissions = generate_fission_scripts_for_product(
                        prod,
                        need_count=need,
                        existing_scripts=final_fissions,
                        settings=s,
                    )
                    total_fissioned += max(0, len(final_fissions) - len(existing_feishu_fissions))
                    # Write back to matching Feishu columns (裂变脚本1, 裂变脚本2, ...)
                    write_fields: dict[str, Any] = {}
                    for col_idx, col_name in enumerate(fission_cols):
                        if col_idx < len(final_fissions):
                            write_fields[col_name] = final_fissions[col_idx]["script"]
                    if write_fields:
                        await client.put(
                            f"{FEISHU_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}",
                            headers=headers,
                            json={"fields": write_fields},
                            timeout=20.0,
                        )
                    with get_conn() as conn:
                        conn.execute(
                            "UPDATE products SET fission_scripts_json = ?, fission_status = 'done', fission_message = ? WHERE id = ?",
                            (
                                json.dumps(final_fissions, ensure_ascii=False),
                                f"已完成 {len(final_fissions)} 条脚本裂变（已回写飞书 {len(write_fields)} 列）",
                                prod_id,
                            ),
                        )
                except (AiRunnerError, Exception) as exc:
                    err_msg = f"「{product_name}」裂变失败：{exc}"
                    errors.append(err_msg)
                    add_log(err_msg, level="error")
                    with get_conn() as conn:
                        conn.execute(
                            "UPDATE products SET fission_status = 'error', fission_message = ? WHERE id = ?",
                            (str(exc)[:300], prod_id),
                        )
            else:
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE products SET fission_status = 'done', fission_message = ? WHERE id = ?",
                        (f"已同步 {len(final_fissions)} 条裂变脚本", prod_id),
                    )

            if auto_enqueue:
                total_tasks += enqueue_product_scripts(prod_id, s)

    add_log(
        f"飞书同步裂变完成：产品 {synced_products} 个，新裂变 {total_fissioned} 条，已同步任务 {total_tasks} 条",
        level="info",
    )
    return {
        "synced_products": synced_products,
        "fissioned_count": total_fissioned,
        "tasks_count": total_tasks,
        "errors": errors,
    }
