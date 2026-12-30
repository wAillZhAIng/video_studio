from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from .ai_runner import AiRunnerError, generate_image_with_antigravity, run_multimodal_json
from .db import (
    CLEANED_SKU_DIR,
    add_log,
    get_conn,
    get_product,
    update_product_fields,
)

try:
    from PIL import Image
except Exception:
    Image = None  # type: ignore

CATEGORY_LABELS = {
    "hard_gadget": "硬质3C支架灯具",
    "bottle_cosmetic": "美妆瓶罐液体",
    "soft_deformable": "软质捏捏毛绒",
    "apparel": "服装鞋帽穿戴",
    "appliance": "桌面小家电",
}

CATEGORY_PROFILES: dict[str, dict[str, str]] = {
    "hard_gadget": {
        "label": "硬质手持3C数码/支架/投影灯/配件",
        "rules": "刚性几何外壳不可弯曲形变，不可果冻抖动或弹簧凭空弹出；手指仅捏持边缘/底盘，不遮挡核心结构与Logo，单镜头内旋转角度不超过45°。",
        "grip": "手指仅轻捏产品边缘或底盘，五指结构准确，手指不穿入产品内部。",
    },
    "bottle_cosmetic": {
        "label": "美妆瓶罐/护肤洗护/饮品液体",
        "rules": "瓶身对称轮廓、瓶盖比例与正面印刷标签严格锁定；单镜头内严禁拧盖旋转、挤压瓶身或液体倾倒穿模（开盖与闭合分属不同镜头），手指轻托瓶身中下部。",
        "grip": "手指轻托瓶身中下部，标签正面朝向镜头，瓶盖保持闭合。",
    },
    "soft_deformable": {
        "label": "软质捏捏/硅胶解压/毛绒玩具",
        "rules": "保持 1.0x 日常自然快手速（严禁慢动作发呆）：允许在单个动作交互段内忠实还原参考视频的 2~3 次干脆连续按压、多点交替点按与清晰慢回弹波浪起伏；只禁止将产品拉长成细管、暴力拧成麻花、手指陷入材质内部穿模或同一镜混绑冲突产品状态。",
        "grip": "手掌自然托住或指腹干脆连续点按表面，五指结构清晰不陷入材质内部。",
    },
    "apparel": {
        "label": "服装穿搭/鞋帽/箱包配饰",
        "rules": "版型廓形、领口袖口缝线、印花图案位置与自然面料垂坠锁定；严禁单镜头穿脱动作或180°大幅转身，采用已穿戴稳态微动（自然迈步、30°侧身、指尖轻触面料边缘）。",
        "grip": "模特自然站立或行走，手指仅轻触面料边缘，不拉扯变形。",
    },
    "appliance": {
        "label": "桌面小家电/厨电/家居摆件",
        "rules": "机身底面紧贴桌面保留连续接触阴影（严禁悬浮滑动），面板按键与屏幕结构锁定；严禁插拔线材或复杂拆装，手部仅做单次轻触按键后自然撤离。",
        "grip": "手指单次轻触按键后撤离，机身稳放桌面。",
    },
}

SHOT_ANTI_DRIFT_SUFFIX = (
    "多张参考图为同一件商品的不同视角，画面中始终只出现一件该商品，保持真实物理尺寸与结构一致，"
    "严禁出现纯白或纯灰影棚背景、严禁穿模变形、字幕或水印。"
)


def infer_category_heuristic(product_name: str = "", script_text: str = "") -> str:
    text = f"{product_name} {script_text[:400]}"
    if re.search(r"捏捏|解压|毛绒|硅胶软|squish|plush", text, re.I):
        return "soft_deformable"
    if re.search(r"精华|面霜|瓶|喷雾|口红|洗发|水乳|香水|罐|serum|lotion|bottle", text, re.I):
        return "bottle_cosmetic"
    if re.search(r"卫衣|T恤|连衣裙|裤|鞋|帽|包|外套|hoodie|dress|shirt|shoe", text, re.I):
        return "apparel"
    if re.search(r"咖啡机|空气炸锅|加湿器|吸尘器|饮水机|料理|电饭|blender|fryer|humidifier", text, re.I):
        return "appliance"
    return "hard_gadget"


def get_category_guardrail(
    category: str, product_name: str = "", script_text: str = ""
) -> tuple[str, dict[str, str]]:
    cat = (category or "").strip()
    if cat not in CATEGORY_PROFILES:
        cat = infer_category_heuristic(product_name, script_text)
    return cat, CATEGORY_PROFILES[cat]


def resolve_product_category(product: dict[str, Any], settings: dict[str, str]) -> str:
    """Product-level override > settings override > heuristic."""
    cat = (product.get("category") or "auto").strip()
    if cat in CATEGORY_PROFILES:
        return cat
    global_cat = (settings.get("product_category") or "auto").strip()
    if global_cat in CATEGORY_PROFILES:
        return global_cat
    return infer_category_heuristic(product.get("product_name", ""), product.get("ref_script", ""))


def normalize_studio_gray_fallback(
    src_path: Path, dst_path: Path, target_size: tuple[int, int] = (1024, 1024)
) -> Path:
    """Deterministic fallback: center product on neutral light-gray #E5E7EB canvas."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if Image is None:
        shutil.copy2(src_path, dst_path)
        return dst_path
    with Image.open(src_path) as im:
        im = im.convert("RGBA")
        w, h = target_size
        margin = int(min(w, h) * 0.06)
        im.thumbnail((w - 2 * margin, h - 2 * margin))
        canvas = Image.new("RGB", (w, h), (229, 231, 235))
        px = (w - im.width) // 2
        py = (h - im.height) // 2
        canvas.paste(im, (px, py), im.split()[-1])
        canvas.save(dst_path, format="PNG")
    return dst_path


CLASSIFY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["category", "physical_size_hint", "images"],
    "properties": {
        "category": {
            "type": "string",
            "enum": ["hard_gadget", "bottle_cosmetic", "soft_deformable", "apparel", "appliance"],
        },
        "physical_size_hint": {"type": "string", "maxLength": 80},
        "images": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["index", "role", "needs_purify", "state_label"],
                "properties": {
                    "index": {"type": "integer", "minimum": 1},
                    "role": {
                        "type": "string",
                        "enum": ["front", "side_back", "detail", "handheld_scale", "active_state", "discard"],
                    },
                    "needs_purify": {"type": "boolean"},
                    "state_label": {"type": "string", "maxLength": 30},
                },
            },
        },
    },
}

ROLE_LABELS = {
    "front": "正面",
    "side_back": "侧背",
    "detail": "细节",
    "handheld_scale": "手持比例",
    "active_state": "使用态",
}


def _classify_images(
    product: dict[str, Any], items: list[tuple[str, Path]], settings: dict[str, str]
) -> dict[str, Any]:
    prompt = (
        "你是电商商品图审核专家。请逐张检查所给商品图（序号对应 @图片k），输出 JSON。\n"
        f"【商品名】{product.get('product_name', '')}\n"
        f"【脚本摘录】{(product.get('ref_script') or '')[:300]}\n"
        "要求：\n"
        "1. category：从 hard_gadget/bottle_cosmetic/soft_deformable/apparel/appliance 中选最贴近的一类。\n"
        "2. physical_size_hint：用一句话描述商品真实物理尺寸（如“约手掌大小 6cm”）。\n"
        "3. images：每张图给出 index、role、needs_purify、state_label。\n"
        "   - role=discard：多款/多色拼图、多 SKU 对比图、左右分屏对比图（如 Press|Release）、纯文字海报或带尺寸标注箭头的工程图（尺寸数值请提取到 physical_size_hint，但图本身标记 discard）；\n"
        "   - needs_purify=true：保留图中只要出现任何中英文促销文字、标语、角标、贴纸、箭头、水印，或纯白(#FFFFFF)硬抠图背景，都必须标 true；干净无文字的完整实景图请标 false；\n"
        "   - state_label：该图展示的稳态（如 闭合静态、点亮投影态、手持按压态、磁吸分离态）。\n"
        "只输出 JSON。"
    )
    return run_multimodal_json(
        engine=settings.get("declip_engine", "antigravity"),
        prompt=prompt,
        image_items=items,
        json_schema=CLASSIFY_SCHEMA,
        settings=settings,
    )


def clean_product_assets(product_id: int, settings: dict[str, str], force: bool = False) -> dict[str, Any]:
    product = get_product(product_id)
    if not product:
        raise RuntimeError("产品不存在")
    cached = product.get("cleaned_images") or []
    if (
        not force
        and product.get("clean_status") == "done"
        and cached
        and all(Path(c.get("local_path", "")).is_file() for c in cached)
    ):
        return product

    raw_imgs = [im for im in (product.get("ref_images") or []) if Path(im.get("local_path") or "").is_file()]
    if not raw_imgs:
        update_product_fields(product_id, {"clean_status": "skipped", "clean_message": "无可用参考图，跳过素材清洗"})
        return get_product(product_id) or product

    update_product_fields(product_id, {"clean_status": "running", "clean_message": "正在识别品类并分类商品图…"})
    items = [(f"@图片{i}", Path(im["local_path"])) for i, im in enumerate(raw_imgs[:10], 1)]

    detected_cat = ""
    size_hint = product.get("physical_size_hint") or ""
    class_map: dict[int, dict[str, Any]] = {}
    try:
        res = _classify_images(product, items, settings)
        detected_cat = str(res.get("category") or "")
        size_hint = str(res.get("physical_size_hint") or size_hint)
        for it in res.get("images") or []:
            try:
                class_map[int(it["index"])] = it
            except Exception:
                continue
    except Exception as exc:
        add_log(f"「{product['product_name']}」素材分类失败，退回启发式：{exc}", level="warning")

    manual_cat = (product.get("category") or "auto").strip()
    category = manual_cat if manual_cat in CATEGORY_PROFILES else (
        detected_cat if detected_cat in CATEGORY_PROFILES
        else infer_category_heuristic(product.get("product_name", ""), product.get("ref_script", ""))
    )
    profile = CATEGORY_PROFILES[category]

    kept: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for i, im in enumerate(raw_imgs[:10], 1):
        info = class_map.get(i) or {"role": "front" if i == 1 else "detail", "needs_purify": False, "state_label": ""}
        if str(info.get("role")) == "discard":
            continue
        kept.append((i, im, info))
    if not kept:
        kept = [
            (i, im, {"role": "front" if i == 1 else "detail", "needs_purify": False, "state_label": ""})
            for i, im in enumerate(raw_imgs[:4], 1)
        ]
    kept = kept[:6]

    out_dir = CLEANED_SKU_DIR / f"prod_{product_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    purify_on = settings.get("enable_asset_purify", "1") == "1"
    purified_count = 0
    fallback_count = 0
    cleaned: list[dict[str, Any]] = []

    def _build_purify_prompt(role_key: str, state_txt: str) -> str:
        if role_key in ("handheld_scale", "active_state"):
            return (
                "请对参考图进行去字与背景净化，严格保留图中真实的人手及其与商品的握持/按压/贴合交互姿态和尺寸比例"
                f"（当前状态：{state_txt or '手持交互态'}；商品真实尺寸：{size_hint or '与参考图一致'}）："
                "1. 严禁擦除参考图中的人手，保留自然五指结构与真实触压关系（如有鲜艳彩色美甲请统一为干净自然的短裸色指甲）；"
                "2. 彻底删除图中所有中英文促销文字、标题标语、角标、贴纸、箭头和水印；"
                "3. 100%保留商品及载体（如手机壳/摄像头模组/配件本体）的精确形状、厚度、颜色、材质纹理与比例，画面中只保留这一件商品；"
                "4. 若原图是自然实景背景（如木桌）请保留干净自然的实景表面，若原图是刺眼纯白背景请替换为柔和自然的哑光中性浅灰(#E5E7EB)平面；"
                "5. 画面满幅无边框、无任何文字、无水印。"
            )
        return (
            "请仅保留并重绘参考图中的这一件商品（若原图已安装在手机/底座等载体上请一并保持正确装配结构）："
            "彻底删除所有中英文促销文字、标语、贴纸、角标、拼图杂物与多余道具，"
            "100%保留商品的精确形状、厚度、比例、材质纹理、颜色与Logo；"
            "放置在干净的哑光中性浅灰色(#E5E7EB)平面上，带柔和自然的接触阴影；"
            "画面中只有一件商品，不要纯白背景，不要相框边框，不要任何文字。"
        )

    for i, im, info in kept:
        src = Path(im["local_path"])
        role = str(info.get("role") or "detail")
        state_lbl = str(info.get("state_label") or "")
        dst = out_dir / f"sku_{len(cleaned) + 1}_{role}.png"
        final_path = src
        if purify_on and info.get("needs_purify"):
            try:
                generate_image_with_antigravity(
                    prompt=_build_purify_prompt(role, state_lbl),
                    output_path=dst,
                    reference_images=[src],
                    aspect_ratio="1:1",
                    image_name=f"purify_p{product_id}_{i}",
                    settings=settings,
                )
                final_path = dst
                purified_count += 1
            except AiRunnerError as exc:
                add_log(f"素材净化降级为灰底裁切（{exc}）", level="warning")
                try:
                    final_path = normalize_studio_gray_fallback(src, dst)
                    fallback_count += 1
                except Exception:
                    final_path = src
        else:
            # 干净无字的满幅实景图或关闭净化时，直接无边框原图复制，绝不强行套灰框
            dst_raw = out_dir / f"sku_{len(cleaned) + 1}_{role}{src.suffix.lower() or '.png'}"
            try:
                shutil.copy2(src, dst_raw)
                final_path = dst_raw
            except Exception:
                final_path = src
        cleaned.append({
            "tag": f"@图片{len(cleaned) + 1}",
            "filename": final_path.name,
            "local_path": str(final_path),
            "content_type": "image/png" if final_path.suffix.lower() == ".png" else (im.get("content_type") or "image/jpeg"),
            "role": role,
            "state_label": str(info.get("state_label") or ""),
            "source_index": i,
        })

    has_handheld = any(c["role"] == "handheld_scale" for c in cleaned)
    if purify_on and not has_handheld and cleaned:
        front = next((c for c in cleaned if c["role"] == "front"), cleaned[0])
        hh_dst = out_dir / "sku_handheld_scale.png"
        try:
            generate_image_with_antigravity(
                prompt=(
                    f"一位自然的欧美人手持/轻触参考图中的这一件商品，美国居家温暖自然光场景，"
                    f"商品真实尺寸：{size_hint or '符合日常手持物品的真实大小'}。"
                    f"{profile['grip']}五指结构准确，手指不穿入商品，商品外观严格与参考图一致，"
                    "画面中只出现一件商品，无文字无水印，不要纯白影棚背景。"
                ),
                output_path=hh_dst,
                reference_images=[Path(front["local_path"])],
                aspect_ratio=settings.get("default_ratio", "9:16") or "9:16",
                image_name=f"handheld_p{product_id}",
                settings=settings,
            )
            cleaned.append({
                "tag": f"@图片{len(cleaned) + 1}",
                "filename": hh_dst.name,
                "local_path": str(hh_dst),
                "content_type": "image/png",
                "role": "handheld_scale",
                "state_label": "合成手持比例锚点",
                "source_index": 0,
            })
        except AiRunnerError as exc:
            add_log(f"未能合成手持比例图（已跳过，不影响流程）：{exc}", level="warning")

    msg = (
        f"已整理 SKU 素材包 {len(cleaned)} 张（品类：{CATEGORY_LABELS.get(category, category)}；"
        f"AI 净化 {purified_count} 张，灰底兜底 {fallback_count} 张）"
    )
    update_product_fields(product_id, {
        "category": category if manual_cat == "auto" or manual_cat not in CATEGORY_PROFILES else manual_cat,
        "physical_size_hint": size_hint,
        "cleaned_images_json": json.dumps(cleaned, ensure_ascii=False),
        "clean_status": "done",
        "clean_message": msg,
    })
    # Refresh not-yet-started tasks of this product with the cleaned pack
    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET ref_images_json = ? WHERE product_id = ? AND status IN ('draft', 'failed')",
            (json.dumps(cleaned, ensure_ascii=False), product_id),
        )
    add_log(f"「{product['product_name']}」{msg}")
    return get_product(product_id) or product
