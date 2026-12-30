from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
    RESOURCE_DIR = BASE_DIR

DATA_DIR = BASE_DIR / "data"
CACHE_DIR = BASE_DIR / "cache"
RAW_OUTPUTS_DIR = BASE_DIR / "outputs" / "raw"
FIXED_OUTPUTS_DIR = BASE_DIR / "outputs" / "fixed"
FINAL_OUTPUTS_DIR = BASE_DIR / "outputs" / "final"
DB_PATH = DATA_DIR / "factory.db"
CLEANED_SKU_DIR = CACHE_DIR / "cleaned_sku"
FIRST_FRAMES_DIR = CACHE_DIR / "first_frames"
RAW_SHOTS_DIR = RAW_OUTPUTS_DIR / "shots"
FIXED_SHOTS_DIR = FIXED_OUTPUTS_DIR / "shots"

for _d in (
    DATA_DIR, CACHE_DIR, RAW_OUTPUTS_DIR, FIXED_OUTPUTS_DIR, FINAL_OUTPUTS_DIR,
    CLEANED_SKU_DIR, FIRST_FRAMES_DIR, RAW_SHOTS_DIR, FIXED_SHOTS_DIR,
):
    _d.mkdir(parents=True, exist_ok=True)

DEFAULT_FISSION_PROMPT = """你是一名顶级短视频爆款编导与 AI 视频提示词专家。
请严格结合提供的【真实产品参考图（已标注 @图片1~@图片N）】、【参考视频关键帧画面（如有）】和【原始参考脚本母本】，为产品裂变出差异化的高质量视频生成脚本。

要求：
1. 严格锁定产品外观、颜色、结构与比例，必须准确引用 @图片1~@图片N（不得凭空编造不存在的图片编号）。
2. 每条裂变脚本必须与原脚本和彼此之间形成明显差异：更换前 3 秒视觉钩子、拍摄视角、人物动作或使用场景氛围，但保持核心卖点清晰。
3. 保留完整的分镜时间段（如 0-5s、5-10s、10-15s）、画面、动作、物理音效与【负向约束】（严禁穿模、变形、果冻抖动、文字乱码、水印）。
4. 直接输出可直接发给视频生成模型的纯中文脚本，风格自然流畅、极具转化力。""".strip()

DEFAULT_SETTINGS: dict[str, Any] = {
    # 飞书多维表格设置
    "feishu_app_id": "",
    "feishu_app_secret": "",
    "feishu_table_url": "",
    "feishu_field_product": "产品名",
    "feishu_field_ref_video": "参考视频",
    "feishu_field_ref_images": "参考图",
    "feishu_field_ref_script": "参考脚本",
    "feishu_field_fission_prefix": "裂变脚本",
    # 裂变设置
    "fission_engine": "antigravity",  # antigravity | codex | cloud_api
    "fission_count": "2",
    "include_original_script": "1",
    "fission_overwrite_existing": "0",
    "fission_prompt_template": DEFAULT_FISSION_PROMPT,
    # 去穿模修片与剪映 1080P 画质增强设置
    "declip_engine": "antigravity",  # antigravity | codex | cloud_api
    "declip_min_severity": "high",
    "declip_auto_jianying_1080p": "1",
    "jianying_export_resolution": "1080P",
    "jianying_edit_prompt": "仅将附件视频加入主轨道，不要做任何分析、调色、特效、字幕或多余检查，直接结束。",
    # 三引擎凭证与路径
    "antigravity_path": "",
    "codex_path": "",
    "agent_model": "",
    "cloud_api_base": "https://nblol.cc/v1",
    "cloud_api_key": "",
    "cloud_api_model": "gpt-4o-mini",
    # NBlol Seedance 视频生成设置
    "nblol_api_base": "https://nblol.cc",
    "nblol_api_key": "",
    "default_model": "seedance 2.6",
    "custom_models": "seedance 2.6\nseedance 2.6 flash\nseedance 2.5\npixverse v7\nhappywan\nseedance2.5flash720p\nseedance2.5flash480p\nseedance 2.0 fast 720p\nseedance 2.0 fast 480p\nseedance 2.0 720p\nseedance 2.0 480p",
    "default_resolution": "720p",
    # 全品类防穿模分镜流水线
    "generation_mode": "storyboard",  # storyboard | direct
    "product_category": "auto",
    "enable_asset_purify": "1",
    "enable_first_frame_lock": "1",
    "shot_duration": "4",
    "shot_max_retries": "3",
    "enable_shot_pool_reuse": "0",
    "enable_ref_video_motion": "0",
    "video_pace_speed": "1.25",
    "hook_trim_lead_sec": "0.35",
    "migration_v2_seedance26": "0",
    "migration_v3_history_recover": "0",
    "migration_v4_fast_pacing": "0",
    "migration_v5_auto_jianying_1080p": "0",
    "migration_v6_jianying_lean_prompt": "0",
    "default_duration": "15",
    "default_ratio": "9:16",
    "poll_interval_seconds": "10",
    "ffmpeg_path": "",
}


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, col_name: str, col_ddl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col_name not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_ddl}")


def _migrate_v2_seedance26(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT value FROM settings WHERE key = 'migration_v2_seedance26'").fetchone()
    if row and row[0] == "1":
        return

    def _get(key: str) -> str:
        r = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return r[0] if r else ""

    def _set(key: str, val: str) -> None:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, val),
        )

    models = [m.strip() for m in _get("custom_models").replace(",", "\n").splitlines() if m.strip()]
    models = ["seedance 2.6 flash" if m.lower().replace(" ", "") == "seedance2.6flash" else m for m in models]
    head = ["seedance 2.6", "seedance 2.6 flash"]
    models = head + [m for m in models if m not in head]
    seen: list[str] = []
    for m in models:
        if m not in seen:
            seen.append(m)
    _set("custom_models", "\n".join(seen))

    cur_model = _get("default_model").strip()
    if cur_model.lower().replace(" ", "") in ("", "seedance2.5", "seedance2.6flash"):
        _set("default_model", "seedance 2.6")
    if _get("default_resolution").strip().lower() == "480p":
        _set("default_resolution", "720p")
    _set("migration_v2_seedance26", "1")


def _migrate_v4_fast_pacing(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT value FROM settings WHERE key = 'migration_v4_fast_pacing'").fetchone()
    if row and row[0] == "1":
        return
    sd = conn.execute("SELECT value FROM settings WHERE key = 'shot_duration'").fetchone()
    if sd and sd[0].strip() == "5":
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('shot_duration', '4') "
            "ON CONFLICT(key) DO UPDATE SET value = '4'"
        )
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('migration_v4_fast_pacing', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = '1'"
    )


def _migrate_v5_auto_jianying_1080p(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT value FROM settings WHERE key = 'migration_v5_auto_jianying_1080p'").fetchone()
    if row and row[0] == "1":
        return
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('declip_auto_jianying_1080p', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = '1'"
    )
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('jianying_edit_prompt', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(DEFAULT_SETTINGS["jianying_edit_prompt"]),),
    )
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('migration_v5_auto_jianying_1080p', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = '1'"
    )


def _migrate_v6_jianying_lean_prompt(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT value FROM settings WHERE key = 'migration_v6_jianying_lean_prompt'").fetchone()
    if row and row[0] == "1":
        return
    cur = conn.execute("SELECT value FROM settings WHERE key = 'jianying_edit_prompt'").fetchone()
    if not cur or "智能超分" in str(cur[0]) or "智能调色" in str(cur[0]):
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('jianying_edit_prompt', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(DEFAULT_SETTINGS["jianying_edit_prompt"]),),
        )
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('migration_v6_jianying_lean_prompt', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = '1'"
    )


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                feishu_record_id TEXT UNIQUE,
                feishu_app_token TEXT NOT NULL DEFAULT '',
                feishu_table_id TEXT NOT NULL DEFAULT '',
                product_name TEXT NOT NULL,
                created_date TEXT NOT NULL DEFAULT '',
                ref_script TEXT NOT NULL DEFAULT '',
                ref_video_path TEXT NOT NULL DEFAULT '',
                ref_video_name TEXT NOT NULL DEFAULT '',
                ref_images_json TEXT NOT NULL DEFAULT '[]',
                fission_scripts_json TEXT NOT NULL DEFAULT '[]',
                fission_status TEXT NOT NULL DEFAULT 'pending',
                fission_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER,
                source_kind TEXT NOT NULL DEFAULT 'original',
                source_slot TEXT NOT NULL DEFAULT '参考脚本',
                title TEXT NOT NULL,
                prompt TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT 'seedance 2.5',
                resolution TEXT NOT NULL DEFAULT '480p',
                duration INTEGER NOT NULL DEFAULT 15,
                ratio TEXT NOT NULL DEFAULT '9:16',
                ref_images_json TEXT NOT NULL DEFAULT '[]',
                selected INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'draft',
                step INTEGER NOT NULL DEFAULT 0,
                step_message TEXT NOT NULL DEFAULT '',
                remote_task_id TEXT NOT NULL DEFAULT '',
                output_url TEXT NOT NULL DEFAULT '',
                raw_video_path TEXT NOT NULL DEFAULT '',
                fix_status TEXT NOT NULL DEFAULT 'pending',
                fix_message TEXT NOT NULL DEFAULT '',
                fixed_video_path TEXT NOT NULL DEFAULT '',
                final_video_path TEXT NOT NULL DEFAULT '',
                bad_segments_json TEXT NOT NULL DEFAULT '[]',
                removed_seconds REAL NOT NULL DEFAULT 0.0,
                video_duration REAL NOT NULL DEFAULT 0.0,
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER,
                level TEXT NOT NULL DEFAULT 'info',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS task_shots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                shot_index INTEGER NOT NULL,
                shot_role TEXT NOT NULL DEFAULT '',
                duration INTEGER NOT NULL DEFAULT 5,
                risk_level TEXT NOT NULL DEFAULT 'medium',
                prompt TEXT NOT NULL DEFAULT '',
                first_frame_prompt TEXT NOT NULL DEFAULT '',
                bound_images_json TEXT NOT NULL DEFAULT '[]',
                first_frame_path TEXT NOT NULL DEFAULT '',
                first_frame_status TEXT NOT NULL DEFAULT 'pending',
                status TEXT NOT NULL DEFAULT 'pending',
                retry_count INTEGER NOT NULL DEFAULT 0,
                remote_task_id TEXT NOT NULL DEFAULT '',
                output_url TEXT NOT NULL DEFAULT '',
                raw_shot_path TEXT NOT NULL DEFAULT '',
                clean_shot_path TEXT NOT NULL DEFAULT '',
                qa_status TEXT NOT NULL DEFAULT 'pending',
                qa_reason TEXT NOT NULL DEFAULT '',
                removed_seconds REAL NOT NULL DEFAULT 0.0,
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS upload_cache (
                cache_key TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                model TEXT NOT NULL,
                reference TEXT NOT NULL,
                uploaded_at REAL NOT NULL
            );
            """
        )
        _ensure_column(conn, "products", "category", "TEXT NOT NULL DEFAULT 'auto'")
        _ensure_column(conn, "products", "physical_size_hint", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "products", "cleaned_images_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "products", "clean_status", "TEXT NOT NULL DEFAULT 'pending'")
        _ensure_column(conn, "products", "clean_message", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tasks", "generation_mode", "TEXT NOT NULL DEFAULT 'storyboard'")
        _ensure_column(conn, "tasks", "shots_total", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tasks", "shots_passed", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tasks", "archived", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tasks", "note", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tasks", "upscale_status", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tasks", "upscale_message", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tasks", "final_video_dims", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "task_shots", "reused_from_shot_id", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "task_shots", "skip_pool_reuse", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "task_shots", "target_cut_seconds", "REAL NOT NULL DEFAULT 0.0")
        _ensure_column(conn, "task_shots", "ref_clip_start", "REAL NOT NULL DEFAULT -1.0")
        _ensure_column(conn, "task_shots", "ref_clip_end", "REAL NOT NULL DEFAULT -1.0")
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (k, str(v)),
            )
        _migrate_v2_seedance26(conn)
        _migrate_v4_fast_pacing(conn)
        _migrate_v5_auto_jianying_1080p(conn)
        _migrate_v6_jianying_lean_prompt(conn)


def get_settings() -> dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    data = {k: str(v) for k, v in DEFAULT_SETTINGS.items()}
    for r in rows:
        data[r["key"]] = r["value"]
    return data


def update_settings(updates: dict[str, Any]) -> dict[str, str]:
    with get_conn() as conn:
        for k, v in updates.items():
            if k in DEFAULT_SETTINGS:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, "" if v is None else str(v)),
                )
    return get_settings()


def add_log(message: str, level: str = "info", task_id: int | None = None) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO logs (task_id, level, message) VALUES (?, ?, ?)",
            (task_id, level, message),
        )


def list_logs(limit: int = 80) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def _parse_json(raw: str, fallback: Any) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def _pool_counts_by_product() -> dict[int, int]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT t.product_id, s.clean_shot_path
            FROM task_shots s
            JOIN tasks t ON t.id = s.task_id
            WHERE t.product_id IS NOT NULL
              AND s.shot_index >= 2
              AND s.reused_from_shot_id = 0
              AND s.status = 'completed'
              AND s.qa_status IN ('pass', 'trimmed')
              AND s.clean_shot_path != ''
            """
        ).fetchall()
    counts: dict[int, int] = {}
    for r in rows:
        if Path(r["clean_shot_path"]).is_file():
            pid = int(r["product_id"])
            counts[pid] = counts.get(pid, 0) + 1
    return counts


def list_products() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
    pool_counts = _pool_counts_by_product()
    result = []
    for r in rows:
        d = dict(r)
        d["ref_images"] = _parse_json(d.get("ref_images_json") or "[]", [])
        d["fission_scripts"] = _parse_json(d.get("fission_scripts_json") or "[]", [])
        d["cleaned_images"] = _parse_json(d.get("cleaned_images_json") or "[]", [])
        d["pool_shots_count"] = pool_counts.get(int(d["id"]), 0)
        result.append(d)
    return result


def get_product(product_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["ref_images"] = _parse_json(d.get("ref_images_json") or "[]", [])
    d["fission_scripts"] = _parse_json(d.get("fission_scripts_json") or "[]", [])
    d["cleaned_images"] = _parse_json(d.get("cleaned_images_json") or "[]", [])
    d["pool_shots_count"] = _pool_counts_by_product().get(int(d["id"]), 0)
    return d


def _shot_dict(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["bound_images"] = _parse_json(d.get("bound_images_json") or "[]", [])
    return d


def list_task_shots(task_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM task_shots WHERE task_id = ? ORDER BY shot_index ASC", (task_id,)
        ).fetchall()
    return [_shot_dict(r) for r in rows]


def get_shot(shot_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM task_shots WHERE id = ?", (shot_id,)).fetchone()
    return _shot_dict(r) if r else None


def replace_task_shots(task_id: int, shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    with get_conn() as conn:
        conn.execute("DELETE FROM task_shots WHERE task_id = ?", (task_id,))
        for sh in shots:
            conn.execute(
                """
                INSERT INTO task_shots (
                    task_id, shot_index, shot_role, duration, risk_level, prompt,
                    first_frame_prompt, bound_images_json, target_cut_seconds, ref_clip_start, ref_clip_end
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id, int(sh["shot_index"]), str(sh.get("shot_role") or ""),
                    int(sh.get("duration") or 4), str(sh.get("risk_level") or "medium"),
                    str(sh.get("prompt") or ""), str(sh.get("first_frame_prompt") or ""),
                    json.dumps(sh.get("bound_images") or [], ensure_ascii=False),
                    float(sh.get("target_cut_seconds") or 0.0),
                    float(sh.get("ref_clip_start") if sh.get("ref_clip_start") is not None else -1.0),
                    float(sh.get("ref_clip_end") if sh.get("ref_clip_end") is not None else -1.0),
                ),
            )
        conn.execute(
            "UPDATE tasks SET shots_total = ?, shots_passed = 0 WHERE id = ?", (len(shots), task_id)
        )
    return list_task_shots(task_id)


SHOT_FIELDS = {
    "shot_role", "duration", "risk_level", "prompt", "first_frame_prompt", "bound_images_json",
    "first_frame_path", "first_frame_status", "status", "retry_count", "remote_task_id",
    "output_url", "raw_shot_path", "clean_shot_path", "qa_status", "qa_reason",
    "removed_seconds", "error_message", "reused_from_shot_id", "skip_pool_reuse", "target_cut_seconds",
    "ref_clip_start", "ref_clip_end",
}


def list_reusable_product_shots(
    product_id: int, *, exclude_task_id: int = 0, min_pool_size: int = 4
) -> list[dict[str, Any]]:
    """Return verified zero-clipping mid/tail master shots (shot_index >= 2) of a product for batch reuse."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.*
            FROM task_shots s
            JOIN tasks t ON t.id = s.task_id
            WHERE t.product_id = ?
              AND t.id != ?
              AND s.shot_index >= 2
              AND s.reused_from_shot_id = 0
              AND s.status = 'completed'
              AND s.qa_status IN ('pass', 'trimmed')
              AND s.clean_shot_path != ''
            ORDER BY s.id ASC
            """,
            (product_id, exclude_task_id),
        ).fetchall()
        counts_rows = conn.execute(
            "SELECT reused_from_shot_id, COUNT(*) AS cnt FROM task_shots WHERE reused_from_shot_id > 0 GROUP BY reused_from_shot_id"
        ).fetchall()
    usage = {int(r["reused_from_shot_id"]): int(r["cnt"]) for r in counts_rows}
    pool: list[dict[str, Any]] = []
    for r in rows:
        d = _shot_dict(r)
        if Path(d["clean_shot_path"]).is_file():
            d["reuse_count"] = usage.get(int(d["id"]), 0)
            pool.append(d)
    return pool if len(pool) >= min_pool_size else []


def update_shot_fields(shot_id: int, fields: dict[str, Any]) -> None:
    cols, vals = [], []
    for k, v in fields.items():
        if k in SHOT_FIELDS:
            cols.append(f"{k} = ?")
            vals.append(v)
    if not cols:
        return
    cols.append("updated_at = datetime('now', 'localtime')")
    vals.append(shot_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE task_shots SET {', '.join(cols)} WHERE id = ?", vals)


def refresh_task_shot_counts(task_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET shots_total = (SELECT COUNT(*) FROM task_shots WHERE task_id = ?), "
            "shots_passed = (SELECT COUNT(*) FROM task_shots WHERE task_id = ? AND status = 'completed') "
            "WHERE id = ?",
            (task_id, task_id, task_id),
        )


def update_product_fields(product_id: int, fields: dict[str, Any]) -> None:
    allowed = {"category", "physical_size_hint", "cleaned_images_json", "clean_status", "clean_message", "ref_script", "fission_scripts_json", "fission_status", "fission_message"}
    cols, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            cols.append(f"{k} = ?")
            vals.append(v)
    if not cols:
        return
    cols.append("updated_at = datetime('now', 'localtime')")
    vals.append(product_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE products SET {', '.join(cols)} WHERE id = ?", vals)


def _attach_file_flags(d: dict[str, Any]) -> None:
    for key, flag in (("raw_video_path", "has_raw_file"), ("fixed_video_path", "has_fixed_file"), ("final_video_path", "has_final_file")):
        p = d.get(key) or ""
        d[flag] = bool(p and Path(p).is_file())


def list_tasks() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
        shot_rows = conn.execute("SELECT * FROM task_shots ORDER BY task_id ASC, shot_index ASC").fetchall()
    shots_by_task: dict[int, list[dict[str, Any]]] = {}
    for sr in shot_rows:
        sd = _shot_dict(sr)
        shots_by_task.setdefault(int(sd["task_id"]), []).append(sd)
    out = []
    for r in rows:
        d = dict(r)
        d["ref_images"] = _parse_json(d.get("ref_images_json") or "[]", [])
        d["bad_segments"] = _parse_json(d.get("bad_segments_json") or "[]", [])
        d["shots"] = shots_by_task.get(int(d["id"]), [])
        _attach_file_flags(d)
        out.append(d)
    return out


def get_task(task_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        r = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["ref_images"] = _parse_json(d.get("ref_images_json") or "[]", [])
    d["bad_segments"] = _parse_json(d.get("bad_segments_json") or "[]", [])
    d["shots"] = list_task_shots(task_id)
    _attach_file_flags(d)
    return d


def update_task_fields(task_id: int, fields: dict[str, Any]) -> None:
    if not fields:
        return
    allowed = {
        "title", "prompt", "model", "resolution", "duration", "ratio", "ref_images_json",
        "selected", "status", "step", "step_message", "remote_task_id", "output_url",
        "raw_video_path", "fix_status", "fix_message", "fixed_video_path", "final_video_path",
        "upscale_status", "upscale_message", "final_video_dims",
        "bad_segments_json", "removed_seconds", "video_duration", "error_message",
        "generation_mode", "shots_total", "shots_passed", "archived", "note",
    }
    cols, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            cols.append(f"{k} = ?")
            vals.append(v)
    if not cols:
        return
    cols.append("updated_at = datetime('now', 'localtime')")
    vals.append(task_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE tasks SET {', '.join(cols)} WHERE id = ?", vals)
