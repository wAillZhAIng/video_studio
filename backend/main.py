from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

from .ai_runner import detect_environment
from .db import (
    CACHE_DIR,
    FINAL_OUTPUTS_DIR,
    FIXED_OUTPUTS_DIR,
    RAW_OUTPUTS_DIR,
    RESOURCE_DIR,
    add_log,
    get_conn,
    get_product,
    get_settings,
    get_shot,
    get_task,
    init_db,
    list_logs,
    list_products,
    list_task_shots,
    list_tasks,
    refresh_task_shot_counts,
    update_product_fields,
    update_settings,
    update_shot_fields,
    update_task_fields,
)
from .asset_cleaner import CATEGORY_PROFILES, clean_product_assets
from .declip_worker import declip_worker
from .jianying_mcp import jianying_worker, queue_task_for_jianying_1080p
from .feishu_fission import (
    _next_fission_slot,
    enqueue_single_script,
    enqueue_product_scripts,
    generate_fission_scripts_for_product,
    sync_feishu_and_fission,
)
from .seedance_worker import seedance_worker
from .history_manager import clone_task_for_rerun, delete_tasks_with_options, recover_historical_tasks
from .shot_pipeline import plan_shots_for_task, synthesize_and_verify_first_frame
from .asset_cleaner import resolve_product_category

FRONTEND_FILE = RESOURCE_DIR / "frontend" / "index.html"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    if get_settings().get("migration_v3_history_recover") != "1":
        try:
            recover_historical_tasks(get_settings())
        except Exception as exc:
            add_log(f"历史任务自动恢复失败：{exc}", level="warning")
        update_settings({"migration_v3_history_recover": "1"})
    seedance_worker.start()
    declip_worker.start()
    jianying_worker.start()
    yield
    await seedance_worker.stop()
    await declip_worker.stop()
    await jianying_worker.stop()


app = FastAPI(title="Seedance 全自动视频工坊", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    if not FRONTEND_FILE.exists():
        return HTMLResponse("<h1>前端页面缺失</h1>", status_code=500)
    return HTMLResponse(FRONTEND_FILE.read_text(encoding="utf-8"))


@app.get("/api/settings")
async def api_get_settings() -> dict[str, Any]:
    s = get_settings()
    return {"settings": s, "env": detect_environment(s)}


@app.post("/api/settings")
async def api_save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    saved = update_settings(payload)
    add_log("系统设置已保存")
    return {"settings": saved, "env": detect_environment(saved)}


@app.get("/api/products")
async def api_list_products() -> dict[str, Any]:
    return {"products": list_products()}


@app.post("/api/products/local")
async def api_create_local_product(
    product_name: str = Form(...),
    ref_script: str = Form(""),
    run_fission: str = Form("1"),
    fission_count: int = Form(2),
    ref_images: list[UploadFile] = File(default=[]),
    ref_video: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    """Create a local product with uploaded images/video + script without requiring Feishu config."""
    name = (product_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请填写产品名称")
    rec_id = f"local_{uuid.uuid4().hex[:12]}"
    local_dir = CACHE_DIR / "local_uploads" / rec_id
    local_dir.mkdir(parents=True, exist_ok=True)

    saved_images: list[dict[str, Any]] = []
    for idx, img in enumerate(ref_images or [], 1):
        raw_name = Path(img.filename or f"img_{idx}.png").name
        dst = local_dir / f"{idx:02d}_{raw_name}"
        content = await img.read()
        if not content:
            continue
        dst.write_bytes(content)
        saved_images.append({
            "filename": raw_name,
            "local_path": str(dst),
            "content_type": img.content_type or "image/png",
            "size": len(content),
        })

    ref_vid_path, ref_vid_name = "", ""
    if ref_video and ref_video.filename:
        vbytes = await ref_video.read()
        if vbytes:
            ref_vid_name = Path(ref_video.filename).name
            vdst = local_dir / ref_vid_name
            vdst.write_bytes(vbytes)
            ref_vid_path = str(vdst)

    if not saved_images and not ref_vid_path and not (ref_script or "").strip():
        raise HTTPException(status_code=400, detail="请至少上传参考图、参考视频或填写脚本之一")

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO products (
                feishu_record_id, product_name, ref_script, ref_video_path, ref_video_name,
                ref_images_json, fission_scripts_json, fission_status, fission_message
            ) VALUES (?, ?, ?, ?, ?, ?, '[]', 'pending', '本地导入已就绪')
            """,
            (rec_id, name, (ref_script or "").strip(), ref_vid_path, ref_vid_name, json.dumps(saved_images, ensure_ascii=False)),
        )
        pid = int(cur.lastrowid)

    s = get_settings()
    prod = get_product(pid)
    if prod and saved_images and s.get("enable_asset_purify", "1") == "1":
        try:
            prod = await asyncio.to_thread(clean_product_assets, pid, s, False)
        except Exception as exc:
            add_log(f"本地产品「{name}」素材净化跳过：{exc}", level="warning")

    if prod and run_fission == "1" and fission_count > 0 and (prod.get("ref_script") or saved_images or ref_vid_path):
        try:
            merged = await asyncio.to_thread(
                generate_fission_scripts_for_product,
                prod,
                need_count=max(1, min(20, int(fission_count))),
                existing_scripts=[],
                settings=s,
            )
            with get_conn() as conn:
                conn.execute(
                    "UPDATE products SET fission_scripts_json = ?, fission_status = 'done', fission_message = ? WHERE id = ?",
                    (json.dumps(merged, ensure_ascii=False), f"已生成 {len(merged)} 条裂变脚本", pid),
                )
        except Exception as exc:
            add_log(f"本地产品「{name}」脚本裂变跳过：{exc}", level="warning")

    synced = enqueue_product_scripts(pid, s)
    add_log(f"已本地新建产品「{name}」（{len(saved_images)} 张图），同步 {synced} 条任务")
    return {"ok": True, "product": get_product(pid), "tasks_synced": synced}


@app.post("/api/feishu/sync-fission")
async def api_sync_fission(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    try:
        res = await sync_feishu_and_fission(
            run_fission=bool(body.get("run_fission", True)),
            auto_enqueue=bool(body.get("auto_enqueue", True)),
            fission_count_override=body.get("fission_count"),
            engine_override=body.get("fission_engine"),
        )
        return {"ok": True, **res}
    except Exception as exc:
        add_log(f"飞书同步裂变失败：{exc}", level="error")
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/products/{product_id}/fission")
async def api_fission_single_product(product_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    prod = get_product(product_id)
    if not prod:
        raise HTTPException(status_code=404, detail="产品不存在")
    body = payload or {}
    s = get_settings()
    if body.get("fission_engine"):
        s["fission_engine"] = str(body["fission_engine"])
    count = max(1, min(20, int(body.get("fission_count") or s.get("fission_count") or 2)))
    overwrite = bool(body.get("overwrite", False))
    existing = [] if overwrite else list(prod.get("fission_scripts") or [])
    need = count if overwrite else max(1, count - len(existing))
    try:
        merged = generate_fission_scripts_for_product(prod, need_count=need, existing_scripts=existing, settings=s)
        with get_conn() as conn:
            conn.execute(
                "UPDATE products SET fission_scripts_json = ?, fission_status = 'done', fission_message = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), f"已生成 {len(merged)} 条裂变脚本", product_id),
            )
        synced_tasks = enqueue_product_scripts(product_id, s)
        add_log(f"产品「{prod['product_name']}」已完成裂变，共 {len(merged)} 条裂变脚本，已同步 {synced_tasks} 条任务")
        return {"ok": True, "product": get_product(product_id), "tasks_synced": synced_tasks}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/products/{product_id}/enqueue")
async def api_enqueue_product(product_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    s = get_settings()
    count = enqueue_product_scripts(product_id, s, force_new=bool((payload or {}).get("force_new", False)))
    return {"ok": True, "tasks_synced": count}


@app.delete("/api/products/{product_id}/scripts")
async def api_delete_script_card(
    product_id: int, kind: str = "fission", index: int = -1, slot: str = ""
) -> dict[str, Any]:
    prod = get_product(product_id)
    if not prod:
        raise HTTPException(status_code=404, detail="产品不存在")
    removed_slot = ""
    if kind == "original":
        update_product_fields(product_id, {"ref_script": ""})
        removed_slot = "参考脚本"
    else:
        fissions = list(prod.get("fission_scripts") or [])
        if not (0 <= index < len(fissions)):
            idx = next((i for i, f in enumerate(fissions) if slot and f.get("slot") == slot), -1)
            if idx < 0:
                raise HTTPException(status_code=404, detail="裂变脚本不存在")
            index = idx
        removed_slot = str(fissions[index].get("slot") or f"裂变脚本{index + 1}")
        fissions.pop(index)
        update_product_fields(product_id, {
            "fission_scripts_json": json.dumps(fissions, ensure_ascii=False),
            "fission_message": f"当前保留 {len(fissions)} 条裂变脚本",
        })
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM tasks WHERE product_id = ? AND source_slot = ? AND archived = 0 AND status IN ('draft', 'failed')",
            (product_id, removed_slot),
        )
    add_log(f"已删除「{prod['product_name']}」的脚本框：{removed_slot}")
    return {"ok": True, "product": get_product(product_id)}


@app.put("/api/products/{product_id}/scripts")
async def api_put_script_card(product_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    prod = get_product(product_id)
    if not prod:
        raise HTTPException(status_code=404, detail="产品不存在")
    kind = str(payload.get("kind") or "fission")
    script = str(payload.get("script") or "").strip()
    if not script:
        raise HTTPException(status_code=400, detail="脚本内容不能为空")
    index = int(payload.get("index", -1))
    if kind == "original":
        update_product_fields(product_id, {"ref_script": script})
        slot = "参考脚本"
    else:
        fissions = list(prod.get("fission_scripts") or [])
        angle = str(payload.get("angle") or "").strip()[:80]
        if 0 <= index < len(fissions):
            fissions[index]["script"] = script
            if angle:
                fissions[index]["angle"] = angle
            slot = str(fissions[index].get("slot") or f"裂变脚本{index + 1}")
            fissions[index]["slot"] = slot
        else:
            slot = _next_fission_slot(fissions)
            fissions.append({"slot": slot, "angle": angle or "手动添加", "script": script})
        update_product_fields(product_id, {
            "fission_scripts_json": json.dumps(fissions, ensure_ascii=False),
            "fission_message": f"当前保留 {len(fissions)} 条裂变脚本",
        })
    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET prompt = ? WHERE product_id = ? AND source_slot = ? AND archived = 0 AND status IN ('draft', 'failed')",
            (script, product_id, slot),
        )
    return {"ok": True, "product": get_product(product_id)}


@app.post("/api/products/{product_id}/scripts/enqueue")
async def api_enqueue_script_card(product_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        task = enqueue_single_script(
            product_id, kind=str(payload.get("kind") or "fission"), index=int(payload.get("index", -1)),
            settings=get_settings(), force_new=True,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "task": task}


@app.delete("/api/products/{product_id}")
async def api_delete_product(product_id: int) -> dict[str, Any]:
    prod = get_product(product_id)
    if not prod:
        raise HTTPException(status_code=404, detail="产品不存在")
    with get_conn() as conn:
        conn.execute("DELETE FROM tasks WHERE product_id = ? AND archived = 0 AND status IN ('draft', 'failed')", (product_id,))
        conn.execute("UPDATE tasks SET product_id = NULL WHERE product_id = ?", (product_id,))
        conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
    add_log(f"已删除产品「{prod['product_name']}」（历史视频任务已保留）")
    return {"ok": True}


@app.delete("/api/shots/{shot_id}")
async def api_delete_shot(shot_id: int) -> dict[str, Any]:
    shot = get_shot(shot_id)
    if not shot:
        raise HTTPException(status_code=404, detail="分镜不存在")
    task_id = shot["task_id"]
    with get_conn() as conn:
        conn.execute("DELETE FROM task_shots WHERE id = ?", (shot_id,))
        rows = conn.execute("SELECT id FROM task_shots WHERE task_id = ? ORDER BY shot_index ASC", (task_id,)).fetchall()
        for i, r in enumerate(rows, 1):
            conn.execute("UPDATE task_shots SET shot_index = ? WHERE id = ?", (i, r["id"]))
    refresh_task_shot_counts(task_id)
    return {"ok": True, "shots": list_task_shots(task_id)}


@app.get("/api/tasks")
async def api_list_tasks() -> dict[str, Any]:
    return {
        "tasks": list_tasks(),
        "seedance_queue": {
            "paused": seedance_worker.paused,
            "running_task_id": seedance_worker.running_task_id,
        },
        "declip_queue": {
            "running_task_id": declip_worker.running_task_id,
        },
        "jianying_queue": {
            "running_task_id": jianying_worker.running_task_id,
        },
    }


@app.patch("/api/tasks/{task_id}")
async def api_update_task(task_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    if not get_task(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    update_task_fields(task_id, payload)
    return get_task(task_id) or {}


@app.delete("/api/tasks/{task_id}")
async def api_delete_task(task_id: int, delete_files: bool = False) -> dict[str, Any]:
    res = delete_tasks_with_options([task_id], delete_files=delete_files)
    return {"ok": True, **res}


@app.post("/api/history/recover")
async def api_history_recover() -> dict[str, Any]:
    res = await asyncio.to_thread(recover_historical_tasks, get_settings())
    return {"ok": True, **res}


@app.post("/api/tasks/{task_id}/clone")
async def api_clone_task(task_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = payload or {}
    try:
        new_task = clone_task_for_rerun(
            task_id,
            use_latest_assets=bool(body.get("use_latest_assets", True)),
            auto_queue=bool(body.get("auto_queue", False)),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if body.get("auto_queue"):
        seedance_worker.paused = False
    add_log(f"已从历史任务 #{task_id} 复制新任务 #{new_task.get('id')}")
    return {"ok": True, "task": new_task}


@app.post("/api/tasks/batch")
async def api_batch_tasks(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action") or "")
    ids = [int(x) for x in (payload.get("task_ids") or [])]
    ph = ",".join("?" for _ in ids)
    with get_conn() as conn:
        if action == "archive":
            if payload.get("only_completed") and not ids:
                cur = conn.execute("UPDATE tasks SET archived = 1, selected = 0 WHERE archived = 0 AND status = 'completed'")
            elif ids:
                cur = conn.execute(f"UPDATE tasks SET archived = 1, selected = 0 WHERE id IN ({ph}) AND status != 'running'", ids)
            else:
                return {"ok": True, "affected": 0}
            return {"ok": True, "affected": cur.rowcount}
        if action == "unarchive" and ids:
            cur = conn.execute(f"UPDATE tasks SET archived = 0 WHERE id IN ({ph})", ids)
            return {"ok": True, "affected": cur.rowcount}
        if action == "enqueue" and ids:
            cur = conn.execute(
                f"UPDATE tasks SET archived = 0, selected = 1, status = 'queued', error_message = '', step = 0, "
                f"step_message = '排队中…' WHERE id IN ({ph}) AND status != 'running'",
                ids,
            )
            seedance_worker.paused = False
            return {"ok": True, "affected": cur.rowcount}
    if action == "delete" and ids:
        res = delete_tasks_with_options(ids, delete_files=bool(payload.get("delete_files", False)))
        return {"ok": True, "affected": res["deleted_tasks"], **res}
    if action in ("archive", "unarchive", "enqueue", "delete"):
        return {"ok": True, "affected": 0}
    raise HTTPException(status_code=400, detail="未知操作")


@app.post("/api/tasks/{task_id}/reveal-file")
async def api_reveal_task_file(task_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    kind = (payload or {}).get("kind")
    order = [kind] if kind in ("raw", "fixed", "final") else ["final", "fixed", "raw"]
    field_of = {"raw": "raw_video_path", "fixed": "fixed_video_path", "final": "final_video_path"}
    for k in order:
        p = Path(task.get(field_of[k]) or "")
        if task.get(field_of[k]) and p.is_file():
            if os.name == "nt":
                subprocess.Popen(["explorer", f"/select,{p.resolve()}"])
            return {"ok": True, "path": str(p)}
    raise HTTPException(status_code=404, detail="本地视频文件不存在")


@app.post("/api/queue/start")
async def api_start_seedance_queue(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    task_ids = (payload or {}).get("task_ids")
    with get_conn() as conn:
        if task_ids:
            ph = ",".join("?" for _ in task_ids)
            cur = conn.execute(
                f"UPDATE tasks SET archived = 0, status = 'queued', error_message = '', step = 0, step_message = '排队中…' "
                f"WHERE id IN ({ph}) AND status IN ('draft', 'failed', 'completed')",
                task_ids,
            )
        else:
            cur = conn.execute(
                "UPDATE tasks SET status = 'queued', error_message = '', step = 0, step_message = '排队中…' "
                "WHERE selected = 1 AND archived = 0 AND status IN ('draft', 'failed')"
            )
        enqueued = cur.rowcount
    seedance_worker.paused = False
    add_log(f"已启动 Seedance 生成队列，共 {enqueued} 条任务入队")
    return {"ok": True, "enqueued": enqueued}


@app.post("/api/queue/pause")
async def api_pause_queue() -> dict[str, Any]:
    seedance_worker.paused = True
    return {"ok": True, "paused": True}


@app.post("/api/queue/resume")
async def api_resume_queue() -> dict[str, Any]:
    seedance_worker.paused = False
    return {"ok": True, "paused": False}


@app.post("/api/fix/all")
async def api_fix_all_videos(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """One-click repair: queue all generated videos (or specific task_ids) for automatic declipping + optional Jianying 1080P."""
    task_ids = (payload or {}).get("task_ids")
    with get_conn() as conn:
        if task_ids:
            ph = ",".join("?" for _ in task_ids)
            cur = conn.execute(
                f"UPDATE tasks SET fix_status = 'queued', fix_message = '排队等待一键去穿模…' "
                f"WHERE id IN ({ph}) AND raw_video_path != ''",
                task_ids,
            )
        else:
            cur = conn.execute(
                "UPDATE tasks SET fix_status = 'queued', fix_message = '排队等待一键去穿模…' "
                "WHERE status = 'completed' AND raw_video_path != '' AND fix_status IN ('pending', 'ready', 'failed', 'aborted')"
            )
        count = cur.rowcount
    add_log(f"一键修视频已启动：共 {count} 条已生成原片加入自动去穿模队列")
    return {"ok": True, "queued": count}


@app.post("/api/upscale/jianying")
async def api_upscale_jianying(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Queue completed video(s) for local Jianying Pro AI quality enhancement & 1080P export."""
    body = payload or {}
    task_ids = [int(x) for x in (body.get("task_ids") or [])]
    if not task_ids:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE status = 'completed' AND (fixed_video_path != '' OR raw_video_path != '') "
                "AND upscale_status NOT IN ('queued', 'running', 'done') ORDER BY id DESC"
            ).fetchall()
        task_ids = [int(r["id"]) for r in rows]
    queued = 0
    for tid in task_ids:
        if queue_task_for_jianying_1080p(tid, force=bool(body.get("force", True))):
            queued += 1
    if queued:
        add_log(f"剪映 1080P 画质增强队列已受理 {queued} 条成片")
    return {"ok": True, "queued": queued}


@app.get("/api/files/product-image/{product_id}/{idx}")
async def api_product_image(product_id: int, idx: int):
    prod = get_product(product_id)
    if not prod:
        raise HTTPException(status_code=404, detail="产品不存在")
    imgs = prod.get("ref_images") or []
    if idx < 0 or idx >= len(imgs):
        raise HTTPException(status_code=404, detail="参考图不存在")
    path = Path(imgs[idx].get("local_path") or "")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="图片文件缺失")
    return FileResponse(path, media_type=imgs[idx].get("content_type") or "image/jpeg")


@app.get("/api/files/video/{kind}/{task_id}")
async def api_task_video_file(kind: str, task_id: int, download: int = 0):
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    field = {"raw": "raw_video_path", "fixed": "fixed_video_path", "final": "final_video_path"}.get(kind)
    if not field or not task.get(field):
        raise HTTPException(status_code=404, detail="对应视频尚未生成")
    path = Path(task[field])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="本地视频文件缺失")
    return FileResponse(path, media_type="video/mp4", filename=path.name if download else None)


@app.post("/api/open-dir")
async def api_open_dir(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    which = (payload or {}).get("which", "fixed")
    target = {"raw": RAW_OUTPUTS_DIR, "fixed": FIXED_OUTPUTS_DIR, "final": FINAL_OUTPUTS_DIR}.get(which, FIXED_OUTPUTS_DIR)
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.Popen(["explorer", str(target)])
    return {"ok": True, "path": str(target)}


@app.get("/api/logs")
async def api_logs() -> dict[str, Any]:
    return {"logs": list_logs(80)}


# ---------------------------------------------------------------- SKU pack / storyboard shots


@app.post("/api/products/{product_id}/clean-assets")
async def api_clean_assets(product_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    if not get_product(product_id):
        raise HTTPException(status_code=404, detail="产品不存在")
    force = bool((payload or {}).get("force", True))
    try:
        prod = await asyncio.to_thread(clean_product_assets, product_id, get_settings(), force)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "product": prod}


@app.patch("/api/products/{product_id}")
async def api_patch_product(product_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    if not get_product(product_id):
        raise HTTPException(status_code=404, detail="产品不存在")
    cat = str(payload.get("category") or "auto")
    if cat != "auto" and cat not in CATEGORY_PROFILES:
        raise HTTPException(status_code=400, detail="未知品类")
    update_product_fields(product_id, {"category": cat})
    return {"ok": True, "product": get_product(product_id)}


@app.get("/api/files/cleaned-image/{product_id}/{idx}")
async def api_cleaned_image(product_id: int, idx: int):
    prod = get_product(product_id)
    if not prod:
        raise HTTPException(status_code=404, detail="产品不存在")
    imgs = prod.get("cleaned_images") or []
    if idx < 0 or idx >= len(imgs):
        raise HTTPException(status_code=404, detail="素材包图片不存在")
    path = Path(imgs[idx].get("local_path") or "")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="图片文件缺失")
    return FileResponse(path, media_type=imgs[idx].get("content_type") or "image/png")


@app.get("/api/tasks/{task_id}/shots")
async def api_task_shots(task_id: int) -> dict[str, Any]:
    return {"shots": list_task_shots(task_id)}


@app.post("/api/tasks/{task_id}/plan-shots")
async def api_plan_shots(task_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    product = get_product(task["product_id"]) if task.get("product_id") else None
    force = bool((payload or {}).get("force", True))
    try:
        shots = await asyncio.to_thread(plan_shots_for_task, task, product, get_settings(), force)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "shots": shots}


@app.post("/api/shots/{shot_id}/retry")
async def api_retry_shot(shot_id: int) -> dict[str, Any]:
    shot = get_shot(shot_id)
    if not shot:
        raise HTTPException(status_code=404, detail="分镜不存在")
    update_shot_fields(shot_id, {
        "status": "pending", "qa_status": "pending", "qa_reason": "", "retry_count": 0,
        "clean_shot_path": "", "error_message": "", "remote_task_id": "",
        "skip_pool_reuse": 1, "reused_from_shot_id": 0,
    })
    update_task_fields(shot["task_id"], {
        "status": "queued", "error_message": "", "step": 0, "step_message": f"重抽分镜 {shot['shot_index']}…", "archived": 0,
    })
    refresh_task_shot_counts(shot["task_id"])
    seedance_worker.paused = False
    return {"ok": True}


@app.post("/api/shots/{shot_id}/regen-first-frame")
async def api_regen_first_frame(shot_id: int) -> dict[str, Any]:
    shot = get_shot(shot_id)
    if not shot:
        raise HTTPException(status_code=404, detail="分镜不存在")
    task = get_task(shot["task_id"])
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    product = get_product(task["product_id"]) if task.get("product_id") else None
    s = get_settings()
    cat = resolve_product_category(product or {}, s) if product else "hard_gadget"
    await asyncio.to_thread(synthesize_and_verify_first_frame, shot, task, cat, s)
    return {"ok": True, "shot": get_shot(shot_id)}


@app.get("/api/files/shot/{kind}/{shot_id}")
async def api_shot_file(kind: str, shot_id: int):
    shot = get_shot(shot_id)
    if not shot:
        raise HTTPException(status_code=404, detail="分镜不存在")
    field, mtype = {
        "first_frame": ("first_frame_path", "image/png"),
        "raw": ("raw_shot_path", "video/mp4"),
        "clean": ("clean_shot_path", "video/mp4"),
    }.get(kind, ("", ""))
    if not field or not shot.get(field):
        raise HTTPException(status_code=404, detail="文件尚未生成")
    path = Path(shot[field])
    if not path.is_file():
        raise HTTPException(status_code=404, detail="本地文件缺失")
    return FileResponse(path, media_type=mtype)
