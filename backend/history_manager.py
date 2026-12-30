from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .db import (
    BASE_DIR,
    DATA_DIR,
    FINAL_OUTPUTS_DIR,
    FIXED_OUTPUTS_DIR,
    RAW_OUTPUTS_DIR,
    add_log,
    get_conn,
    get_product,
    get_settings,
    get_task,
)
from .seedance_worker import probe_video_info
from .video_params import normalize_video_params

_PATH_FIELDS = ("raw_video_path", "fixed_video_path", "final_video_path")

_RECOVER_COLUMNS = (
    "product_id", "source_kind", "source_slot", "title", "prompt", "model", "resolution", "duration",
    "ratio", "ref_images_json", "status", "step", "step_message", "remote_task_id", "output_url",
    "raw_video_path", "fix_status", "fix_message", "fixed_video_path", "final_video_path",
    "bad_segments_json", "removed_seconds", "video_duration", "error_message", "created_at",
)


def _resolve(p: str) -> str:
    try:
        return str(Path(p).resolve()).lower()
    except Exception:
        return str(p).lower()


def _tracked_paths() -> set[str]:
    tracked: set[str] = set()
    with get_conn() as conn:
        rows = conn.execute("SELECT raw_video_path, fixed_video_path, final_video_path FROM tasks").fetchall()
    for r in rows:
        for f in _PATH_FIELDS:
            if r[f]:
                tracked.add(_resolve(r[f]))
    return tracked


def _find_product_id(title: str) -> int | None:
    with get_conn() as conn:
        rows = conn.execute("SELECT id, product_name FROM products ORDER BY length(product_name) DESC").fetchall()
    for r in rows:
        if r["product_name"] and title.startswith(r["product_name"]):
            return int(r["id"])
    return None


def _insert_task(values: dict[str, Any]) -> int:
    cols = [c for c in _RECOVER_COLUMNS if c in values] + ["archived", "selected", "generation_mode"]
    vals = [values[c] for c in _RECOVER_COLUMNS if c in values] + [
        1, 0, values.get("generation_mode", "direct"),
    ]
    ph = ",".join("?" for _ in cols)
    with get_conn() as conn:
        cur = conn.execute(f"INSERT INTO tasks ({','.join(cols)}) VALUES ({ph})", vals)
        return int(cur.lastrowid)


def recover_historical_tasks(settings: dict[str, str] | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    tracked = _tracked_paths()
    from_backup = 0
    from_disk = 0

    # Pass 1: restore rich metadata from backup databases (newest first)
    backup_dir = DATA_DIR / "backup"
    for bak in sorted(backup_dir.glob("factory_*.db"), reverse=True) if backup_dir.is_dir() else []:
        try:
            bconn = sqlite3.connect(f"file:{bak.as_posix()}?mode=ro", uri=True)
            bconn.row_factory = sqlite3.Row
            rows = bconn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()
            bconn.close()
        except Exception as exc:
            add_log(f"读取备份库失败 {bak.name}：{exc}", level="warning")
            continue
        for r in rows:
            d = dict(r)
            existing = [
                _resolve(d[f]) for f in _PATH_FIELDS
                if d.get(f) and Path(d[f]).is_file()
            ]
            if not existing or any(p in tracked for p in existing):
                continue
            pid = d.get("product_id")
            if pid is not None:
                with get_conn() as conn:
                    ok = conn.execute("SELECT 1 FROM products WHERE id = ?", (pid,)).fetchone()
                if not ok:
                    pid = _find_product_id(str(d.get("title") or ""))
            else:
                pid = _find_product_id(str(d.get("title") or ""))
            values = {c: d[c] for c in _RECOVER_COLUMNS if c in d and d[c] is not None}
            values["product_id"] = pid
            values["generation_mode"] = "direct"
            _insert_task(values)
            tracked.update(existing)
            from_backup += 1

    # Pass 2: orphan MP4 files on disk
    def _add_orphan(raw: Path | None, fixed: Path | None, final: Path | None, title_src: str) -> None:
        nonlocal from_disk
        main = raw or fixed or final
        assert main is not None
        title = re.sub(r"_\d+$", "", title_src)
        title = re.sub(r"_(已去穿模|防穿模成片|1080P)$", "", title)
        dur, _ = probe_video_info(main, s)
        has_fix = bool(fixed or final)
        values = {
            "product_id": _find_product_id(title),
            "source_kind": "recovered",
            "source_slot": "本地恢复",
            "title": title,
            "prompt": "",
            "model": s.get("default_model", "seedance 2.6"),
            "resolution": s.get("default_resolution", "720p"),
            "duration": int(round(dur)) if dur > 0 else 15,
            "ratio": s.get("default_ratio", "9:16"),
            "status": "completed",
            "step": 4,
            "step_message": "已从本地磁盘扫描恢复",
            "raw_video_path": str((raw or fixed or final)),
            "fixed_video_path": str(fixed) if fixed else "",
            "final_video_path": str(final) if final else "",
            "fix_status": "done" if has_fix else "ready",
            "fix_message": "已从本地磁盘扫描恢复",
            "video_duration": dur,
        }
        _insert_task(values)
        for p in (raw, fixed, final):
            if p:
                tracked.add(_resolve(str(p)))
        from_disk += 1

    for raw_mp4 in sorted(RAW_OUTPUTS_DIR.glob("*.mp4")):
        if _resolve(str(raw_mp4)) in tracked:
            continue
        stem = raw_mp4.stem
        fixed = next(
            (p for p in (FIXED_OUTPUTS_DIR / f"{stem}_已去穿模.mp4", FIXED_OUTPUTS_DIR / f"{stem}_防穿模成片.mp4") if p.is_file()),
            None,
        )
        final_p = FINAL_OUTPUTS_DIR / f"{stem}_1080P.mp4"
        _add_orphan(raw_mp4, fixed, final_p if final_p.is_file() else None, stem)

    for folder in (FIXED_OUTPUTS_DIR, FINAL_OUTPUTS_DIR):
        for mp4 in sorted(folder.glob("*.mp4")):
            if _resolve(str(mp4)) in tracked:
                continue
            if folder is FINAL_OUTPUTS_DIR:
                _add_orphan(None, None, mp4, mp4.stem)
            else:
                _add_orphan(None, mp4, None, mp4.stem)

    total = from_backup + from_disk
    if total:
        add_log(f"已恢复历史任务 {total} 条（备份库 {from_backup}，本地视频扫描 {from_disk}）")
    return {"recovered_from_backup": from_backup, "recovered_from_disk": from_disk, "total_recovered": total}


def clone_task_for_rerun(task_id: int, *, use_latest_assets: bool = True, auto_queue: bool = False) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise RuntimeError("任务不存在")
    s = get_settings()
    product = get_product(task["product_id"]) if task.get("product_id") else None
    if use_latest_assets:
        images = (product.get("cleaned_images") or product.get("ref_images")) if product else task.get("ref_images")
        images = images or task.get("ref_images") or []
        model = s.get("default_model", "seedance 2.6")
        resolution = s.get("default_resolution", "720p")
        gen_mode = s.get("generation_mode", "storyboard")
    else:
        images = task.get("ref_images") or []
        model, resolution = task["model"], task["resolution"]
        gen_mode = task.get("generation_mode") or "storyboard"
    model, resolution, duration = normalize_video_params(model, resolution, task["duration"])
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (
                product_id, source_kind, source_slot, title, prompt, model, resolution, duration, ratio,
                ref_images_json, selected, status, step_message, generation_mode, archived, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 0, ?)
            """,
            (
                task.get("product_id"), task.get("source_kind") or "original", task.get("source_slot") or "",
                task["title"], task["prompt"], model, resolution, duration, task["ratio"],
                json.dumps(images, ensure_ascii=False),
                "queued" if auto_queue else "draft",
                "排队中…" if auto_queue else "由历史任务复制，待生成",
                gen_mode, f"复制自任务 #{task_id}",
            ),
        )
        new_id = int(cur.lastrowid)
    return get_task(new_id) or {}


def _inside_base(p: Path) -> bool:
    try:
        p.resolve().relative_to(BASE_DIR.resolve())
        return True
    except Exception:
        return False


def delete_tasks_with_options(task_ids: list[int], *, delete_files: bool = False) -> dict[str, int]:
    if not task_ids:
        return {"deleted_tasks": 0, "deleted_files": 0}
    ph = ",".join("?" for _ in task_ids)
    candidates: set[str] = set()
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT raw_video_path, fixed_video_path, final_video_path FROM tasks WHERE id IN ({ph})", task_ids
        ).fetchall()
        for r in rows:
            for f in _PATH_FIELDS:
                if r[f]:
                    candidates.add(r[f])
        shot_rows = conn.execute(
            f"SELECT first_frame_path, raw_shot_path, clean_shot_path FROM task_shots WHERE task_id IN ({ph})", task_ids
        ).fetchall()
        for r in shot_rows:
            for f in ("first_frame_path", "raw_shot_path", "clean_shot_path"):
                if r[f]:
                    candidates.add(r[f])
        cur = conn.execute(f"DELETE FROM tasks WHERE id IN ({ph})", task_ids)
        deleted = cur.rowcount

    removed = 0
    if delete_files and candidates:
        still_used: set[str] = set()
        with get_conn() as conn:
            for r in conn.execute("SELECT raw_video_path, fixed_video_path, final_video_path FROM tasks").fetchall():
                for f in _PATH_FIELDS:
                    if r[f]:
                        still_used.add(_resolve(r[f]))
            for r in conn.execute("SELECT first_frame_path, raw_shot_path, clean_shot_path FROM task_shots").fetchall():
                for f in ("first_frame_path", "raw_shot_path", "clean_shot_path"):
                    if r[f]:
                        still_used.add(_resolve(r[f]))
        for c in candidates:
            p = Path(c)
            if p.is_file() and _inside_base(p) and _resolve(c) not in still_used:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
    return {"deleted_tasks": int(deleted), "deleted_files": removed}
