import json
import asyncio
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from backend import ai_runner, asset_cleaner, db, declip_worker, feishu_fission, shot_pipeline, video_params


class SeedanceFactoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._orig_db = db.DB_PATH
        db.DB_PATH = self.root / "test.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self.tmp.cleanup()

    def test_find_fission_columns_and_parse_urls(self):
        cols = feishu_fission.find_fission_columns(
            ["产品名", "裂变脚本2", "参考脚本", "裂变脚本1", "裂变脚本10"], "裂变脚本"
        )
        self.assertEqual(cols, ["裂变脚本1", "裂变脚本2", "裂变脚本10"])
        self.assertEqual(
            feishu_fission.parse_feishu_url("https://abc.feishu.cn/base/bascn123?table=tbl456"),
            {"kind": "base", "token": "bascn123", "table_id": "tbl456"},
        )
        self.assertEqual(
            feishu_fission.parse_feishu_url("https://abc.feishu.cn/wiki/wik123?table=tbl999"),
            {"kind": "wiki", "token": "wik123", "table_id": "tbl999"},
        )

    def test_dynamic_fission_count_and_enqueue_includes_original(self):
        ref_img = self.root / "ref1.jpg"
        ref_img.write_bytes(b"fake-jpg")
        with db.get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO products (feishu_record_id, product_name, ref_script, ref_images_json)
                VALUES ('rec1', '十字架投影灯11', '原始母本脚本内容 @图片1', ?)
                """,
                (json.dumps([{"tag": "@图片1", "filename": "ref1.jpg", "local_path": str(ref_img)}]),),
            )
            pid = int(cur.lastrowid)

        prod = db.get_product(pid)
        fake_res = {
            "fission_scripts": [
                {"angle": "情绪钩子", "script": "裂变1完整脚本内容 @图片1 展示十字架圣光效果"},
                {"angle": "开箱仪式", "script": "裂变2完整脚本内容 @图片1 展示细节质感"},
                {"angle": "送礼场景", "script": "裂变3完整脚本内容 @图片1 展示节日氛围"},
            ]
        }
        s = db.get_settings()
        with mock.patch.object(feishu_fission, "run_multimodal_json", return_value=fake_res):
            merged = feishu_fission.generate_fission_scripts_for_product(
                prod, need_count=3, existing_scripts=[], settings=s
            )
        self.assertEqual(len(merged), 3)
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE products SET fission_scripts_json = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), pid),
            )

        count = feishu_fission.enqueue_product_scripts(pid, s)
        # 1 original + 3 fission = 4 tasks
        self.assertEqual(count, 4)
        tasks = db.list_tasks()
        self.assertEqual(len(tasks), 4)
        slots = {t["source_slot"] for t in tasks}
        self.assertEqual(slots, {"参考脚本", "裂变脚本1", "裂变脚本2", "裂变脚本3"})

    def test_declip_sanitize_and_real_ffmpeg_cut(self):
        san = declip_worker.sanitize_bad_segments(
            [
                {"start": 1.5, "end": 2.0, "severity": "high", "reason": "灯体穿模"},
                {"start": 2.2, "end": 2.5, "severity": "high", "reason": "边缘融化"},
                {"start": 4.0, "end": 4.2, "severity": "low", "reason": "轻微模糊"},
            ],
            duration=10.0,
        )
        self.assertFalse(san["aborted"])
        self.assertEqual(len(san["bad_segments"]), 1)
        self.assertEqual(san["keep_segments"], [(0.0, 1.4), (2.6, 10.0)])

        ffmpeg = ai_runner.discover_ffmpeg()
        if not ffmpeg:
            self.skipTest("ffmpeg not available")
        sample = self.root / "raw.mp4"
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=navy:s=320x240:d=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(sample),
            ],
            check=True,
        )
        sheets, guide = declip_worker.extract_timestamped_sheets(
            video_path=sample, duration=4.0, work_dir=self.root / "w", ffmpeg=ffmpeg, fps=2.0
        )
        self.assertGreaterEqual(len(sheets), 1)
        self.assertIn("fps", guide)
        out = self.root / "fixed.mp4"
        declip_worker.cut_video_cleanly(
            video_path=sample, keep_segments=[(0.0, 1.2), (2.2, 4.0)], output_path=out, ffmpeg=ffmpeg, has_audio=True
        )
        self.assertTrue(out.is_file())
        self.assertGreater(out.stat().st_size, 1000)


class StoryboardPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._orig_db = db.DB_PATH
        db.DB_PATH = self.root / "test.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self.tmp.cleanup()

    def _make_png(self, name: str, color=(200, 30, 30), size=(300, 200)) -> Path:
        from PIL import Image

        p = self.root / name
        Image.new("RGB", size, color).save(p)
        return p

    def test_non_destructive_migration_and_seedance26_param_guard(self):
        legacy = self.root / "legacy.db"
        conn = sqlite3.connect(legacy)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE products (id INTEGER PRIMARY KEY AUTOINCREMENT, feishu_record_id TEXT UNIQUE,
                feishu_app_token TEXT NOT NULL DEFAULT '', feishu_table_id TEXT NOT NULL DEFAULT '',
                product_name TEXT NOT NULL, created_date TEXT NOT NULL DEFAULT '', ref_script TEXT NOT NULL DEFAULT '',
                ref_video_path TEXT NOT NULL DEFAULT '', ref_video_name TEXT NOT NULL DEFAULT '',
                ref_images_json TEXT NOT NULL DEFAULT '[]', fission_scripts_json TEXT NOT NULL DEFAULT '[]',
                fission_status TEXT NOT NULL DEFAULT 'pending', fission_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
            CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER, title TEXT NOT NULL,
                prompt TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT 'seedance 2.5',
                resolution TEXT NOT NULL DEFAULT '480p', duration INTEGER NOT NULL DEFAULT 15,
                ratio TEXT NOT NULL DEFAULT '9:16', ref_images_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'draft');
            INSERT INTO settings VALUES ('feishu_app_id','cli_keep'),('nblol_api_key','sk-keep'),
                ('fission_prompt_template','MY TEMPLATE'),('default_model','seedance 2.6 flash'),
                ('default_resolution','480p'),('custom_models','seedance 2.6\nseedance 2.6flash\nseedance 2.5');
            INSERT INTO products (feishu_record_id, product_name) VALUES ('r1', '手机捏捏支架');
            INSERT INTO tasks (product_id, title, status) VALUES (1, 'old task', 'completed');
            """
        )
        conn.commit()
        conn.close()
        db.DB_PATH = legacy
        db.init_db()
        db.init_db()  # idempotent
        s = db.get_settings()
        self.assertEqual(s["feishu_app_id"], "cli_keep")
        self.assertEqual(s["nblol_api_key"], "sk-keep")
        self.assertEqual(s["fission_prompt_template"], "MY TEMPLATE")
        self.assertEqual(s["default_model"], "seedance 2.6")
        self.assertEqual(s["default_resolution"], "720p")
        models = s["custom_models"].splitlines()
        self.assertEqual(models[:2], ["seedance 2.6", "seedance 2.6 flash"])
        self.assertNotIn("seedance 2.6flash", models)
        self.assertEqual(len(db.list_tasks()), 1)
        self.assertEqual(db.get_task(1)["generation_mode"], "storyboard")
        self.assertEqual(db.list_products()[0]["cleaned_images"], [])

        n = video_params.normalize_video_params
        self.assertEqual(n("seedance 2.6", "480p", 5), ("seedance 2.6", "720p", 5))
        self.assertEqual(n("seedance 2.6flash", "480p", 2), ("seedance 2.6 flash", "720p", 4))
        self.assertEqual(n("seedance 2.6", "1080p", 99), ("seedance 2.6", "1080p", 30))
        self.assertEqual(n("seedance 2.5", "1080p", 5), ("seedance 2.5", "720p", 10))

    def test_category_detection_and_asset_cleaner_fallback(self):
        h = asset_cleaner.infer_category_heuristic
        self.assertEqual(h("手机捏捏支架"), "soft_deformable")
        self.assertEqual(h("玻尿酸精华瓶"), "bottle_cosmetic")
        self.assertEqual(h("纯棉卫衣"), "apparel")
        self.assertEqual(h("迷你空气炸锅"), "appliance")
        self.assertEqual(h("十字架投影灯"), "hard_gadget")

        a, b, c = self._make_png("a.png"), self._make_png("b.png"), self._make_png("c.png")
        imgs = [{"tag": f"@图片{i}", "filename": p.name, "local_path": str(p), "content_type": "image/png"}
                for i, p in enumerate([a, b, c], 1)]
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO products (feishu_record_id, product_name, ref_script, ref_images_json) VALUES ('r', '玻尿酸精华瓶', 'x', ?)",
                (json.dumps(imgs),),
            )
            pid = int(cur.lastrowid)
        fake_cls = {
            "category": "bottle_cosmetic", "physical_size_hint": "约手掌大小",
            "images": [
                {"index": 1, "role": "front", "needs_purify": True, "state_label": "闭合"},
                {"index": 2, "role": "discard", "needs_purify": False, "state_label": ""},
                {"index": 3, "role": "detail", "needs_purify": False, "state_label": "细节"},
            ],
        }
        with mock.patch.object(asset_cleaner, "CLEANED_SKU_DIR", self.root / "sku"), \
             mock.patch.object(asset_cleaner, "run_multimodal_json", return_value=fake_cls), \
             mock.patch.object(asset_cleaner, "generate_image_with_antigravity",
                               side_effect=ai_runner.AiRunnerError("503 No capacity")):
            prod = asset_cleaner.clean_product_assets(pid, db.get_settings(), force=True)
        self.assertEqual(prod["clean_status"], "done")
        self.assertEqual(prod["category"], "bottle_cosmetic")
        self.assertEqual(len(prod["cleaned_images"]), 2)  # collage discarded, handheld synth skipped on 503
        from PIL import Image

        with Image.open(prod["cleaned_images"][0]["local_path"]) as im:
            self.assertEqual(im.convert("RGB").getpixel((2, 2)), (229, 231, 235))
        # Clean full-bleed lifestyle image (needs_purify=False) must NOT be wrapped in a gray frame border
        with Image.open(prod["cleaned_images"][1]["local_path"]) as im:
            self.assertEqual(im.convert("RGB").getpixel((2, 2)), (200, 30, 30))

        # Verify no 3-image purification cap and handheld_scale preserves human hands
        d_img, e_img = self._make_png("d.png"), self._make_png("e.png")
        imgs5 = [{"tag": f"@图片{i}", "filename": p.name, "local_path": str(p), "content_type": "image/png"}
                 for i, p in enumerate([a, b, c, d_img, e_img], 1)]
        with db.get_conn() as conn:
            pid2 = int(conn.execute(
                "INSERT INTO products (feishu_record_id, product_name, ref_script, ref_images_json) VALUES ('r2', '捏捏板', 'x', ?)",
                (json.dumps(imgs5),),
            ).lastrowid)
        fake_cls2 = {
            "category": "soft_deformable", "physical_size_hint": "99.5x65x16mm",
            "images": [
                {"index": 1, "role": "handheld_scale", "needs_purify": True, "state_label": "手持按压态"},
                {"index": 2, "role": "front", "needs_purify": False, "state_label": "磁吸贴合静态"},
                {"index": 3, "role": "active_state", "needs_purify": True, "state_label": "手持捏压态"},
                {"index": 4, "role": "detail", "needs_purify": True, "state_label": "细节"},
                {"index": 5, "role": "active_state", "needs_purify": True, "state_label": "磁吸分离态"},
            ],
        }
        seen_prompts: list[tuple[str, str]] = []

        def fake_gen(**kw):
            out_p = Path(kw["output_path"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 64), (229, 231, 235)).save(out_p)
            seen_prompts.append((kw["image_name"], kw["prompt"]))
            return out_p

        with mock.patch.object(asset_cleaner, "CLEANED_SKU_DIR", self.root / "sku2"), \
             mock.patch.object(asset_cleaner, "run_multimodal_json", return_value=fake_cls2), \
             mock.patch.object(asset_cleaner, "generate_image_with_antigravity", side_effect=fake_gen):
            prod2 = asset_cleaner.clean_product_assets(pid2, db.get_settings(), force=True)
        # All 4 needs_purify=True images (including #5) must be purified (old <3 cap removed)
        self.assertEqual(len(seen_prompts), 4)
        self.assertIn("严禁擦除参考图中的人手", seen_prompts[0][1])
        self.assertIn("严禁擦除参考图中的人手", seen_prompts[3][1])
        self.assertNotIn("严禁擦除参考图中的人手", seen_prompts[2][1])  # detail image isolates product
        with Image.open(prod2["cleaned_images"][1]["local_path"]) as im:
            self.assertEqual(im.convert("RGB").getpixel((2, 2)), (200, 30, 30))

    def test_atomic_shot_planning_and_upload_cache(self):
        a, b = self._make_png("front.png"), self._make_png("hand.png", (30, 200, 30))
        imgs = [
            {"tag": "@图片1", "role": "front", "local_path": str(a)},
            {"tag": "@图片2", "role": "handheld_scale", "local_path": str(b)},
        ]
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO tasks (title, prompt, model, resolution, duration, ratio, ref_images_json) "
                "VALUES ('t', '镜头1 开场 镜头2 卖点 镜头3 收尾', 'seedance 2.6', '720p', 15, '9:16', ?)",
                (json.dumps(imgs),),
            )
            tid = int(cur.lastrowid)
        task = db.get_task(tid)
        fake = {"shots": [
            {"shot_index": i, "shot_role": f"r{i}", "risk_level": "medium", "bound_tags": ["@图片1"],
             "first_frame_prompt": "ff", "video_prompt": f"动作{i} @图片1"} for i in (1, 2, 3)
        ]}
        with mock.patch.object(shot_pipeline, "run_multimodal_json", return_value=fake):
            shots = shot_pipeline.plan_shots_for_task(task, None, db.get_settings(), force=True)
        self.assertEqual(len(shots), 3)
        self.assertTrue(all(s["duration"] == 4 for s in shots))
        self.assertTrue(all(asset_cleaner.SHOT_ANTI_DRIFT_SUFFIX in s["prompt"] for s in shots))
        self.assertEqual(shots[0]["bound_images"][0]["tag"], "@图片1")
        self.assertEqual(db.get_task(tid)["shots_total"], 3)

        # LLM failure -> deterministic fallback still yields shots
        with mock.patch.object(shot_pipeline, "run_multimodal_json", side_effect=RuntimeError("timeout")):
            shots2 = shot_pipeline.plan_shots_for_task(db.get_task(tid), None, db.get_settings(), force=True)
        self.assertGreaterEqual(len(shots2), 1)

        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, json={"ok": True, "reference": "mas_abc123"})

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                r1 = await video_params.upload_asset_cached(client, base="https://x", api_key="k", model="seedance 2.6", file_path=a)
                r2 = await video_params.upload_asset_cached(client, base="https://x", api_key="k", model="seedance 2.6", file_path=a)
                return r1, r2

        r1, r2 = asyncio.run(run())
        self.assertEqual((r1, r2), ("mas_abc123", "mas_abc123"))
        self.assertEqual(calls["n"], 1)

    def test_storyboard_pipeline_targeted_retry_and_mixed_audio_ffmpeg_stitch(self):
        ffmpeg = ai_runner.discover_ffmpeg()
        if not ffmpeg:
            self.skipTest("ffmpeg not available")
        db.update_settings({"nblol_api_key": "sk-test", "shot_max_retries": "3", "video_pace_speed": "1.0", "hook_trim_lead_sec": "0"})
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO tasks (title, prompt, model, resolution, duration, ratio, status, generation_mode) "
                "VALUES ('成片测试', '脚本', 'seedance 2.6', '720p', 15, '9:16', 'queued', 'storyboard')"
            )
            tid = int(cur.lastrowid)
        db.replace_task_shots(tid, [
            {"shot_index": i, "shot_role": f"r{i}", "duration": 5, "risk_level": "low",
             "prompt": f"p{i}", "first_frame_prompt": "", "bound_images": []} for i in (1, 2, 3)
        ])
        submit_log: list[int] = []
        qa_log: list[int] = []

        async def fake_submit(client, **kw):
            out = Path(kw["out_path"])
            idx = int(out.stem.split("shot")[1].split("_")[0])
            submit_log.append(idx)
            out.parent.mkdir(parents=True, exist_ok=True)
            cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                   "-f", "lavfi", "-i", f"color=c=navy:s=320x568:d=2:r=24"]
            if idx != 2:  # shot 2 has NO audio stream
                cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "aac"]
            cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", str(out)]
            subprocess.run(cmd, check=True)
            return f"rid{idx}", "http://x/y.mp4"

        def fake_inspect(path, refs, settings, shot_id=0):
            idx = int(Path(path).stem.split("shot")[1].split("_")[0])
            qa_log.append(idx)
            if idx == 2 and qa_log.count(2) == 1:
                return {"decision": "retry", "clean_path": None, "reason": "手指穿模", "removed_seconds": 2.0}
            return {"decision": "pass", "clean_path": Path(path), "reason": "ok", "removed_seconds": 0.0}

        class W:
            paused = False

        raw_dir, fixed_dir, shots_dir = self.root / "raw", self.root / "fixed", self.root / "rawshots"
        with mock.patch.object(shot_pipeline, "_submit_and_download_shot", fake_submit), \
             mock.patch.object(shot_pipeline, "inspect_shot_clipping", fake_inspect), \
             mock.patch.object(shot_pipeline, "RAW_OUTPUTS_DIR", raw_dir), \
             mock.patch.object(shot_pipeline, "FIXED_OUTPUTS_DIR", fixed_dir), \
             mock.patch.object(shot_pipeline, "RAW_SHOTS_DIR", shots_dir):
            asyncio.run(shot_pipeline.run_storyboard_task(W(), tid))

        task = db.get_task(tid)
        self.assertEqual(task["status"], "completed", task.get("error_message"))
        self.assertEqual(task["archived"], 1)  # finished videos move into the library automatically
        self.assertEqual(submit_log, [1, 2, 2, 3])  # only shot 2 re-rolled
        shots = db.list_task_shots(tid)
        self.assertEqual([s["retry_count"] for s in shots], [0, 1, 0])
        self.assertEqual(task["shots_passed"], 3)
        out = Path(task["fixed_video_path"])
        self.assertTrue(out.is_file())
        self.assertGreater(out.stat().st_size, 5000)
        dur, has_audio = shot_pipeline.probe_video_info(out, db.get_settings())
        self.assertTrue(has_audio)
        self.assertAlmostEqual(dur, 6.0, delta=0.6)

    def test_history_recovery_from_backup_and_orphan_disk_mp4(self):
        from backend import history_manager as hm

        raw, fixed, final = self.root / "raw", self.root / "fixed", self.root / "final"
        for d in (raw, fixed, final, self.root / "data" / "backup"):
            d.mkdir(parents=True, exist_ok=True)
        for name in ("raw1.mp4", "raw2.mp4"):
            (raw / name).write_bytes(b"x" * 2048)
        (fixed / "a_fixed.mp4").write_bytes(b"y" * 2048)
        (raw / "手机捏捏支架 · 裂变脚本9_9.mp4").write_bytes(b"z" * 2048)

        live_db = db.DB_PATH
        bak = self.root / "data" / "backup" / "factory_20260101_000000.db"
        db.DB_PATH = bak
        db.init_db()
        with db.get_conn() as conn:
            conn.execute("INSERT INTO tasks (title, prompt, status, raw_video_path, fixed_video_path, fix_status) VALUES ('A', 'pa', 'completed', ?, ?, 'done')", (str(raw / "raw1.mp4"), str(fixed / "a_fixed.mp4")))
            conn.execute("INSERT INTO tasks (title, prompt, status, raw_video_path) VALUES ('B', 'pb', 'completed', ?)", (str(raw / "raw2.mp4"),))
            conn.execute("INSERT INTO tasks (title, prompt, status, raw_video_path) VALUES ('GONE', 'pc', 'completed', ?)", (str(raw / "missing.mp4"),))
        db.DB_PATH = live_db
        with db.get_conn() as conn:
            conn.execute("INSERT INTO products (feishu_record_id, product_name) VALUES ('r', '手机捏捏支架')")

        with mock.patch.object(hm, "DATA_DIR", self.root / "data"), \
             mock.patch.object(hm, "RAW_OUTPUTS_DIR", raw), \
             mock.patch.object(hm, "FIXED_OUTPUTS_DIR", fixed), \
             mock.patch.object(hm, "FINAL_OUTPUTS_DIR", final):
            res1 = hm.recover_historical_tasks(db.get_settings())
            res2 = hm.recover_historical_tasks(db.get_settings())
        self.assertEqual(res1["recovered_from_backup"], 2)
        self.assertEqual(res1["recovered_from_disk"], 1)
        self.assertEqual(res2["total_recovered"], 0)
        tasks = db.list_tasks()
        self.assertEqual(len(tasks), 3)
        self.assertTrue(all(t["archived"] == 1 and t["has_raw_file"] for t in tasks))
        orphan = next(t for t in tasks if "裂变脚本9" in t["title"])
        self.assertEqual(orphan["product_id"], 1)
        self.assertFalse(orphan["title"].endswith("_9"))

    def test_archive_clone_enqueue_and_safe_delete(self):
        from backend import history_manager as hm

        cleaned = [{"tag": "@图片1", "local_path": "/x/clean.png", "role": "front"}]
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO products (feishu_record_id, product_name, ref_script, ref_images_json, cleaned_images_json) "
                "VALUES ('r', 'P', 'script body', '[]', ?)", (json.dumps(cleaned),))
            pid = int(cur.lastrowid)
        s = db.get_settings()
        self.assertEqual(feishu_fission.enqueue_product_scripts(pid, s), 1)
        first = db.list_tasks()[0]
        self.assertEqual(first["archived"], 0)
        db.update_task_fields(first["id"], {"status": "completed"})
        feishu_fission.enqueue_product_scripts(pid, s)
        self.assertEqual(len(db.list_tasks()), 1)  # completed unarchived task is not duplicated
        db.update_task_fields(first["id"], {"archived": 1})
        feishu_fission.enqueue_product_scripts(pid, s)
        tasks = db.list_tasks()
        self.assertEqual(len(tasks), 2)  # archived history no longer blocks a fresh draft
        fresh = next(t for t in tasks if t["archived"] == 0)
        self.assertEqual(fresh["status"], "draft")
        db.update_task_fields(fresh["id"], {"status": "completed"})
        feishu_fission.enqueue_product_scripts(pid, s, force_new=True)
        tasks = db.list_tasks()
        self.assertEqual(len(tasks), 3)
        self.assertEqual(sum(1 for t in tasks if t["archived"] == 1), 2)

        db.update_task_fields(first["id"], {"model": "seedance 2.5", "resolution": "480p"})
        clone = hm.clone_task_for_rerun(first["id"], use_latest_assets=True)
        self.assertNotEqual(clone["id"], first["id"])
        self.assertEqual((clone["model"], clone["resolution"], clone["status"]), ("seedance 2.6", "720p", "draft"))
        self.assertEqual(clone["ref_images"], cleaned)
        self.assertEqual(clone["archived"], 0)

        f_keep, f_del = self.root / "keep.mp4", self.root / "del.mp4"
        f_keep.write_bytes(b"1" * 100)
        f_del.write_bytes(b"2" * 100)
        with db.get_conn() as conn:
            k = int(conn.execute("INSERT INTO tasks (title, raw_video_path) VALUES ('k', ?)", (str(f_keep),)).lastrowid)
            d_ = int(conn.execute("INSERT INTO tasks (title, raw_video_path) VALUES ('d', ?)", (str(f_del),)).lastrowid)
        with mock.patch.object(hm, "BASE_DIR", self.root):
            r1 = hm.delete_tasks_with_options([k], delete_files=False)
            r2 = hm.delete_tasks_with_options([d_], delete_files=True)
        self.assertEqual((r1["deleted_tasks"], r1["deleted_files"]), (1, 0))
        self.assertEqual((r2["deleted_tasks"], r2["deleted_files"]), (1, 1))
        self.assertTrue(f_keep.is_file())
        self.assertFalse(f_del.is_file())

    def test_script_card_crud_and_shot_delete(self):
        from fastapi.testclient import TestClient

        from backend.main import app

        fis = [
            {"slot": "裂变脚本1", "angle": "a1", "script": "脚本一内容"},
            {"slot": "裂变脚本2", "angle": "a2", "script": "脚本二内容"},
        ]
        with db.get_conn() as conn:
            pid = int(conn.execute(
                "INSERT INTO products (feishu_record_id, product_name, ref_script, fission_scripts_json) VALUES ('r', 'P', '原始脚本', ?)",
                (json.dumps(fis, ensure_ascii=False),)).lastrowid)
        s = db.get_settings()
        db.update_settings({"migration_v3_history_recover": "1"})  # keep the test hermetic
        feishu_fission.enqueue_product_scripts(pid, s)
        self.assertEqual(len(db.list_tasks()), 3)
        # a completed historical task for 裂变脚本1 must survive deletion of the card
        with db.get_conn() as conn:
            conn.execute("INSERT INTO tasks (product_id, source_slot, title, status, archived) VALUES (?, '裂变脚本1', 'hist', 'completed', 1)", (pid,))

        with TestClient(app) as c:
            r = c.delete(f"/api/products/{pid}/scripts", params={"kind": "fission", "index": 0})
            self.assertEqual(r.status_code, 200)
            self.assertEqual([f["slot"] for f in r.json()["product"]["fission_scripts"]], ["裂变脚本2"])
            slots = [(t["source_slot"], t["archived"]) for t in db.list_tasks()]
            self.assertIn(("裂变脚本1", 1), slots)          # history kept
            self.assertNotIn(("裂变脚本1", 0), slots)       # unstarted draft removed

            r = c.delete(f"/api/products/{pid}/scripts", params={"kind": "original"})
            self.assertEqual(r.json()["product"]["ref_script"], "")
            self.assertNotIn(("参考脚本", 0), [(t["source_slot"], t["archived"]) for t in db.list_tasks()])

            r = c.put(f"/api/products/{pid}/scripts", json={"kind": "fission", "index": -1, "script": "新脚本", "angle": "手动"})
            slots_now = [f["slot"] for f in r.json()["product"]["fission_scripts"]]
            self.assertEqual(slots_now, ["裂变脚本2", "裂变脚本3"])  # no duplicate slot names after deletion
            r = c.put(f"/api/products/{pid}/scripts", json={"kind": "fission", "index": 0, "script": "改写后脚本二"})
            self.assertEqual(r.json()["product"]["fission_scripts"][0]["script"], "改写后脚本二")

            r = c.post(f"/api/products/{pid}/scripts/enqueue", json={"kind": "fission", "index": 1})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["task"]["source_slot"], "裂变脚本3")
            self.assertEqual(r.json()["task"]["status"], "draft")
            self.assertEqual(c.post(f"/api/products/{pid}/scripts/enqueue", json={"kind": "original"}).status_code, 400)

            tid = r.json()["task"]["id"]
            db.replace_task_shots(tid, [
                {"shot_index": i, "shot_role": f"r{i}", "duration": 5, "risk_level": "low", "prompt": "p", "bound_images": []}
                for i in (1, 2, 3)])
            shots = db.list_task_shots(tid)
            r = c.delete(f"/api/shots/{shots[1]['id']}")
            self.assertEqual([s["shot_index"] for s in r.json()["shots"]], [1, 2])
            self.assertEqual(db.get_task(tid)["shots_total"], 2)

            r = c.delete(f"/api/products/{pid}")
            self.assertEqual(r.status_code, 200)
            self.assertIsNone(db.get_product(pid))
            left = db.list_tasks()
            self.assertEqual(len(left), 1)  # only the archived history task remains, detached
            self.assertIsNone(left[0]["product_id"])

    def test_cloudflare_502_upload_retry_and_html_error_sanitization(self):
        html_502 = ("<!DOCTYPE html>\n<!--[if lt IE 7]> <html class=\"no-js ie6 oldie\" lang=\"en-US\"> <![endif]-->"
                    "<html><head><title>nblol.cc | 502: Bad gateway</title></head><body>x</body></html>")
        msg = video_params.format_http_error("上传素材失败", 502, html_502)
        self.assertIn("502", msg)
        self.assertIn("Bad gateway", msg)
        self.assertNotIn("<!DOCTYPE", msg)
        self.assertNotIn("<html", msg)
        self.assertEqual(video_params.format_http_error("x", 400, '{"error":  "bad"}'), 'x (400): {"error": "bad"}')

        img = self._make_png("up.png")
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] <= 2:
                return httpx.Response(502, text=html_502)
            return httpx.Response(200, json={"ok": True, "reference": "mas_ok"})

        async def fast_sleep(_):
            return None

        async def run_upload():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await video_params.upload_asset_cached(
                    client, base="https://x", api_key="k", model="seedance 2.6", file_path=img)

        with mock.patch.object(video_params.asyncio, "sleep", fast_sleep):
            ref = asyncio.run(run_upload())
        self.assertEqual(ref, "mas_ok")
        self.assertEqual(calls["n"], 3)  # two 502s retried, third succeeded

        # resume an already-paid remote task: no upload / no POST /videos
        seen: list[tuple[str, str]] = []
        polls = {"n": 0}

        def handler2(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, request.url.path))
            if request.url.path == "/v1/studio/tasks/mvid_existing":
                polls["n"] += 1
                if polls["n"] == 1:
                    return httpx.Response(200, json={"task": {"id": "mvid_existing", "status": "processing"}})
                return httpx.Response(200, json={"task": {"id": "mvid_existing", "status": "completed", "output_url": "https://cdn.x/o.mp4"}})
            if request.url.host == "cdn.x":
                return httpx.Response(200, content=b"MP4DATA" * 100)
            return httpx.Response(500, text="unexpected")

        out = self.root / "resumed.mp4"
        with db.get_conn() as conn:
            tid = int(conn.execute("INSERT INTO tasks (title) VALUES ('t')").lastrowid)
        db.replace_task_shots(tid, [{"shot_index": 1, "duration": 5, "risk_level": "low", "prompt": "p", "bound_images": []}])
        sid = db.list_task_shots(tid)[0]["id"]

        async def run_resume():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler2)) as client:
                return await shot_pipeline._submit_and_download_shot(
                    client, base="https://x", api_key="k", model="seedance 2.6", resolution="720p", ratio="9:16",
                    duration=5, prompt="p", image_paths=[img], poll_interval=10, out_path=out, shot_id=sid,
                    progress=lambda m: None, existing_remote_id="mvid_existing")

        with mock.patch.object(shot_pipeline.asyncio, "sleep", fast_sleep):
            rid, url = asyncio.run(run_resume())
        self.assertEqual((rid, url), ("mvid_existing", "https://cdn.x/o.mp4"))
        self.assertTrue(out.is_file())
        self.assertFalse(any(m == "POST" or p.endswith("/upload") for m, p in seen))

    def test_fast_4s_golden_window_trim_and_shot_pool_reuse(self):
        ffmpeg = ai_runner.discover_ffmpeg()
        if not ffmpeg:
            self.skipTest("ffmpeg not available")
        db.update_settings({
            "nblol_api_key": "sk-test", "enable_shot_pool_reuse": "1",
            "shot_duration": "4", "declip_auto_jianying_1080p": "0",
        })

        # 1) Test golden-window dead-frame trimming with real FFmpeg on a 4s video
        clip4 = self.root / "clip4.mp4"
        subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=teal:s=320x568:d=4:r=24",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(clip4)],
            check=True,
        )
        fake_qa = {"bad_segments": [], "active_start": 0.2, "active_end": 2.8, "summary": "ok"}
        with mock.patch.object(shot_pipeline, "run_multimodal_json", return_value=fake_qa), \
             mock.patch.object(shot_pipeline, "FIXED_SHOTS_DIR", self.root / "fixed_shots"):
            qa = shot_pipeline.inspect_shot_clipping(clip4, [], db.get_settings(), shot_id=99)
        self.assertEqual(qa["decision"], "trimmed")
        self.assertIn("精剪呆滞帧", qa["reason"])
        trimmed_dur, _ = shot_pipeline.probe_video_info(Path(qa["clean_path"]), db.get_settings())
        self.assertAlmostEqual(trimmed_dur, 2.6, delta=0.25)

        # 2) Seed 2 completed master tasks (4 reusable mid/tail shots total) for Product #1
        with db.get_conn() as conn:
            pid = int(conn.execute("INSERT INTO products (feishu_record_id, product_name) VALUES ('p1', '捏捏板')").lastrowid)
            t1 = int(conn.execute("INSERT INTO tasks (product_id, title, status, archived) VALUES (?, 'm1', 'completed', 1)", (pid,)).lastrowid)
            t2 = int(conn.execute("INSERT INTO tasks (product_id, title, status, archived) VALUES (?, 'm2', 'completed', 1)", (pid,)).lastrowid)
            t3 = int(conn.execute("INSERT INTO tasks (product_id, title, prompt, model, resolution, duration, ratio, status, generation_mode) VALUES (?, '裂变3', '脚本', 'seedance 2.6', '720p', 15, '9:16', 'queued', 'storyboard')", (pid,)).lastrowid)
        for tid_m in (t1, t2):
            db.replace_task_shots(tid_m, [
                {"shot_index": idx, "shot_role": f"r{idx}", "duration": 4, "risk_level": "low", "prompt": "p", "bound_images": []}
                for idx in (1, 2, 3)
            ])
            for sh in db.list_task_shots(tid_m):
                db.update_shot_fields(sh["id"], {
                    "status": "completed", "qa_status": "pass",
                    "raw_shot_path": str(clip4), "clean_shot_path": str(clip4),
                })

        db.replace_task_shots(t3, [
            {"shot_index": idx, "shot_role": f"r{idx}", "duration": 4, "risk_level": "low", "prompt": f"p{idx}", "bound_images": []}
            for idx in (1, 2, 3)
        ])
        submitted_shots: list[int] = []

        async def fake_submit(client, **kw):
            out = Path(kw["out_path"])
            idx = int(out.stem.split("shot")[1].split("_")[0])
            submitted_shots.append(idx)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(clip4.read_bytes())
            return f"rid_{idx}", "http://x/v.mp4"

        class W:
            paused = False

        with mock.patch.object(shot_pipeline, "_submit_and_download_shot", fake_submit), \
             mock.patch.object(shot_pipeline, "inspect_shot_clipping",
                               lambda p, r, s, shot_id=0: {"decision": "pass", "clean_path": Path(p), "reason": "ok", "removed_seconds": 0.0}), \
             mock.patch.object(shot_pipeline, "RAW_OUTPUTS_DIR", self.root / "raw"), \
             mock.patch.object(shot_pipeline, "FIXED_OUTPUTS_DIR", self.root / "fixed"), \
             mock.patch.object(shot_pipeline, "RAW_SHOTS_DIR", self.root / "rshots"):
            asyncio.run(shot_pipeline.run_storyboard_task(W(), t3))

        # Only Shot #1 (Hook) called Seedance; Shots #2 and #3 were automatically reused from 2 distinct master tasks!
        self.assertEqual(submitted_shots, [1])
        t3_done = db.get_task(t3)
        self.assertEqual(t3_done["status"], "completed")
        self.assertIn("省 8s 费用", t3_done["fix_message"])
        # Verify 1.25x pace + 0.35s opening lead-in trim shortened 3*4s = 12s to ~(3.65 + 4 + 4)/1.25 = 9.32s with audio intact
        d_fast, has_a = shot_pipeline.probe_video_info(Path(t3_done["fixed_video_path"]), db.get_settings())
        self.assertTrue(has_a)
        self.assertAlmostEqual(d_fast, (3.65 + 4.0 + 4.0) / 1.25, delta=0.45)
        self.assertEqual(db.get_product(pid)["pool_shots_count"], 4)
        s3 = db.list_task_shots(t3)
        self.assertEqual([x["qa_status"] for x in s3], ["pass", "reused", "reused"])
        src_tasks = {db.get_shot(x["reused_from_shot_id"])["task_id"] for x in s3[1:]}
        self.assertEqual(src_tasks, {t1, t2})

        # Clicking retry on a reused shot forces skip_pool_reuse=1 so it generates fresh instead of re-pooling
        from fastapi.testclient import TestClient
        from backend.main import app

        db.update_settings({"migration_v3_history_recover": "1"})
        with TestClient(app) as c:
            self.assertEqual(c.post(f"/api/shots/{s3[1]['id']}/retry").status_code, 200)
        reloaded = db.get_shot(s3[1]["id"])
        self.assertEqual(reloaded["skip_pool_reuse"], 1)
        self.assertEqual(reloaded["reused_from_shot_id"], 0)

    def test_ref_video_storyboard_planning_and_tier2_motion_clip(self):
        ffmpeg = ai_runner.discover_ffmpeg()
        if not ffmpeg:
            self.skipTest("ffmpeg not available")
        ref_vid = self.root / "ref_product.mp4"
        subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=purple:s=360x640:d=10:r=24",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(ref_vid)],
            check=True,
        )
        img = self._make_png("sku.png")
        with db.get_conn() as conn:
            pid = int(conn.execute(
                "INSERT INTO products (feishu_record_id, product_name, ref_video_path, ref_images_json) VALUES ('rv', '捏捏板', ?, ?)",
                (str(ref_vid), json.dumps([{"tag": "@图片1", "role": "front", "local_path": str(img)}])),
            ).lastrowid)
            tid = int(conn.execute(
                "INSERT INTO tasks (product_id, title, prompt, model, resolution, duration, ratio, ref_images_json) "
                "VALUES (?, 't', '连续按压脚本', 'seedance 2.6', '720p', 15, '9:16', ?)",
                (pid, json.dumps([{"tag": "@图片1", "role": "front", "local_path": str(img)}])),
            ).lastrowid)

        # Tier 1: plan_shots_for_task attaches timestamped ref video storyboard and stores ref_clip_start/end
        captured_items: list[str] = []
        fake_plan = {"shots": [
            {"shot_index": i, "shot_role": f"r{i}", "risk_level": "high", "bound_tags": ["@图片1"],
             "first_frame_prompt": "ff", "video_prompt": f"连续按压3次 @图片1",
             "ref_clip_start": float((i - 1) * 3), "ref_clip_end": float(i * 3 + 0.5)}
            for i in (1, 2, 3)
        ]}

        def fake_plan_llm(**kw):
            captured_items.extend([lbl for lbl, _ in kw["image_items"]])
            return fake_plan

        with mock.patch.object(shot_pipeline, "CACHE_DIR", self.root / "cache"), \
             mock.patch.object(shot_pipeline, "run_multimodal_json", side_effect=fake_plan_llm):
            shots = shot_pipeline.plan_shots_for_task(db.get_task(tid), db.get_product(pid), db.get_settings(), force=True)
        self.assertTrue(any("参考视频动作节奏" in lbl for lbl in captured_items))
        self.assertEqual((shots[0]["ref_clip_start"], shots[0]["ref_clip_end"]), (0.0, 3.5))

        # Tier 2: slice muted H.264 clip, verify model_supports_ref_video, verify duration 4->5 & reference_videos payload
        self.assertFalse(shot_pipeline.model_supports_ref_video("seedance 2.0 fast 720p"))
        self.assertTrue(shot_pipeline.model_supports_ref_video("seedance 2.6 flash"))
        self.assertEqual(video_params.normalize_video_params("seedance 2.6", "720p", 4, has_av_ref=True), ("seedance 2.6", "720p", 5))

        with mock.patch.object(shot_pipeline, "CACHE_DIR", self.root / "cache"):
            clip = shot_pipeline.slice_ref_video_clip(
                ref_vid, shot_index=1, total_shots=3, planned_start=0.0, planned_end=3.5,
                product_id=pid, settings=db.get_settings(),
            )
        self.assertIsNotNone(clip)
        cdur, has_a = shot_pipeline.probe_video_info(clip, db.get_settings())
        self.assertFalse(has_a)  # reference audio stripped so original speech/BGM never leaks
        self.assertAlmostEqual(cdur, 3.5, delta=0.3)

        posted_bodies: list[dict] = []
        uploaded_kinds: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/studio/upload":
                k = request.url.params.get("kind", "")
                uploaded_kinds.append(k)
                return httpx.Response(200, json={"ok": True, "reference": f"mas_{k}_1"})
            if request.url.path == "/v1/studio/videos":
                posted_bodies.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"ok": True, "task": {"id": "mvid_ref1"}})
            if request.url.path == "/v1/studio/tasks/mvid_ref1":
                return httpx.Response(200, json={"task": {"id": "mvid_ref1", "status": "completed", "output_url": "https://cdn.x/out.mp4"}})
            return httpx.Response(200, content=b"MP4DATA" * 100)

        async def fast_sleep(_):
            return None

        async def run_sub():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await shot_pipeline._submit_and_download_shot(
                    client, base="https://x", api_key="k", model="seedance 2.6", resolution="720p", ratio="9:16",
                    duration=5, prompt="p", image_paths=[img], poll_interval=10,
                    out_path=self.root / "out_ref.mp4", shot_id=shots[0]["id"],
                    progress=lambda m: None, ref_video_path=clip,
                )

        with mock.patch.object(shot_pipeline.asyncio, "sleep", fast_sleep):
            rid, _ = asyncio.run(run_sub())
        self.assertEqual(rid, "mvid_ref1")
        self.assertEqual(uploaded_kinds, ["image", "video"])
        self.assertEqual(posted_bodies[0]["reference_images"], ["mas_image_1"])
        self.assertEqual(posted_bodies[0]["reference_videos"], ["mas_video_1"])

    def test_jianying_1080p_upscale_queue_and_protocol_recovery(self):
        from fastapi.testclient import TestClient

        from backend import jianying_mcp
        from backend.main import app

        src_mp4 = self.root / "src_720p.mp4"
        src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"A" * 20000)
        out_1080 = self.root / "final_1080p.mp4"
        out_1080.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"B" * 25000)

        # 1) Verify MCP session handles project_switch_required WITHOUT blockedRequest -> open_project -> open_and_submit_task -> get_task -> export_video
        calls: list[tuple[str, dict]] = []

        class FakeMcp:
            def call_tool(self, name, args):
                calls.append((name, dict(args)))
                if name == "create_and_submit_task":
                    return {
                        "code": "project_switch_required",
                        "error": "切换会按剪映现有保存流程关闭当前草稿，再打开目标草稿，请确认是否切换。",
                        "projectId": "p_1",
                        "resumeAction": {"tool": "open_project", "arguments": {"kind": "editor", "projectId": "p_1", "confirmed": True, "switchFromProjectId": "p_old"}},
                    }
                if name == "open_project":
                    return {"ok": True, "projectId": "p_1"}
                if name == "get_jianying_state":
                    return {"ready": True, "projectId": "p_1"}
                if name == "open_and_submit_task":
                    return {"projectId": "p_1", "taskId": "tk_1", "status": "running", "heartbeat": {"pollAfterMs": 1500, "arguments": {"kind": "editor", "taskId": "tk_1", "cursor": 1}}}
                if name == "get_task":
                    return {"projectId": "p_1", "taskId": "tk_1", "status": "completed"}
                if name == "export_video":
                    return {"status": "completed", "videoPath": str(out_1080)}
                return {}

            def close(self):
                pass

        with mock.patch.object(jianying_mcp, "_SimpleMcpSession", return_value=FakeMcp()), \
             mock.patch.object(jianying_mcp.time, "sleep", lambda _: None), \
             mock.patch.object(jianying_mcp, "probe_video_dimensions", return_value=(1080, 1920)):
            res = jianying_mcp.polish_and_export_with_jianying(
                video_path=src_mp4, title="demo_1080P", export_dir=self.root / "out_final", resolution="1080P",
            )
        self.assertEqual(Path(res["exported_path"]).resolve(), out_1080.resolve())
        self.assertEqual(res["dims"], "1080×1920")
        create_call = [a for n, a in calls if n == "create_and_submit_task"][0]
        self.assertEqual(create_call.get("skillVersion"), "1.0.0")
        self.assertTrue(any(n == "open_and_submit_task" and a.get("projectId") == "p_1" for n, a in calls))
        exp_call = [a for n, a in calls if n == "export_video"][0]
        self.assertEqual(exp_call.get("resolution"), "1080P")
        self.assertTrue(exp_call.get("confirmed"))

        # 2) Verify worker & API endpoint enqueue, download serves 1080P final, and errors preserve 720P source
        with db.get_conn() as conn:
            tid = int(conn.execute(
                "INSERT INTO tasks (title, status, archived, raw_video_path, fixed_video_path, final_video_path, fix_status) "
                "VALUES ('test1080', 'completed', 1, ?, ?, ?, 'done')",
                (str(src_mp4), str(src_mp4), str(src_mp4)),
            ).lastrowid)

        worker = jianying_mcp.JianyingUpscaleWorker()
        with mock.patch.object(jianying_mcp, "polish_and_export_with_jianying", return_value={
            "exported_path": str(out_1080), "project_id": "p_1", "width": 1080, "height": 1920, "dims": "1080×1920",
        }):
            asyncio.run(worker._run_single_upscale(tid))
        t_done = db.get_task(tid)
        self.assertEqual(t_done["upscale_status"], "done")
        self.assertEqual(t_done["final_video_dims"], "1080×1920")
        self.assertEqual(t_done["final_video_path"], str(out_1080))

        with TestClient(app) as client:
            dl = client.get(f"/api/files/video/final/{tid}?download=1")
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.content, out_1080.read_bytes())

        # Failure path preserves fixed_video_path and marks upscale_status='failed'
        with mock.patch.object(jianying_mcp, "polish_and_export_with_jianying", side_effect=RuntimeError("剪映未登录")):
            asyncio.run(worker._run_single_upscale(tid))
        t_fail = db.get_task(tid)
        self.assertEqual(t_fail["upscale_status"], "failed")
        self.assertIn("剪映未登录", t_fail["upscale_message"])
        self.assertEqual(t_fail["fixed_video_path"], str(src_mp4))

    def test_direct_mode_preserves_ref_script_timeline_and_duration_sync(self):
        # 1) Duration parser
        self.assertEqual(feishu_fission.extract_script_duration("总时长：13秒\n镜头1（00:00—00:04）", 15), 13)
        self.assertEqual(feishu_fission.extract_script_duration("【00:00-00:01】a\n【00:14-00:15】b", 12), 15)
        self.assertEqual(feishu_fission.extract_script_duration("无时间标记脚本", 15), 15)

        # 2) Direct mode with detailed ref_script must enforce original script timeline and NOT inject '4 秒分镜'
        long_ref = (
            "物理规范：亮粉色磁吸慢回弹硅胶减压垫 99.5×65×16mm，严禁变形穿模。\n"
            "【00:00-00:01】POV特写按压，口播：'Finals week.'\n"
            "【00:01-00:02】缓慢回弹细节。\n"
            "【00:14-00:15】收尾点按，口播：'So soft.'"
        )
        captured_prompts: list[str] = []

        def fake_mm(**kw):
            captured_prompts.append(kw["prompt"])
            return {"fission_scripts": [{"angle": "咖啡馆", "script": "总时长：13秒\n【00:00-00:01】按压\n【00:12-00:13】收尾"}]}

        s = db.update_settings({"generation_mode": "direct", "default_duration": "15"})
        with db.get_conn() as conn:
            pid = int(conn.execute(
                "INSERT INTO products (feishu_record_id, product_name, ref_script) VALUES ('rec_dir', '捏捏板', ?)",
                (long_ref,),
            ).lastrowid)
        prod = db.get_product(pid)
        with mock.patch.object(feishu_fission, "run_multimodal_json", side_effect=fake_mm):
            merged = feishu_fission.generate_fission_scripts_for_product(prod, need_count=1, existing_scripts=[], settings=s)
        self.assertEqual(len(merged), 1)
        self.assertIn("严格沿用【原始参考脚本母本】的分镜段数、时间轴格式", captured_prompts[0])
        self.assertNotIn("允许在 4 秒分镜内", captured_prompts[0])

        with db.get_conn() as conn:
            conn.execute("UPDATE products SET fission_scripts_json = ? WHERE id = ?", (json.dumps(merged, ensure_ascii=False), pid))
        feishu_fission.enqueue_product_scripts(pid, s)
        tasks = [t for t in db.list_tasks() if t["product_id"] == pid]
        by_slot = {t["source_slot"]: t for t in tasks}
        self.assertEqual(by_slot["参考脚本"]["duration"], 15)
        self.assertEqual(by_slot["裂变脚本1"]["duration"], 13)

        # 3) Voiceover Chinese translation stripping prevents Seedance from burning Chinese subtitles
        from backend import seedance_worker

        dirty_prompt = (
            "【口播文案（英文+中文）】\n"
            "00:19-00:25（对比与转化）：Say hello to soft heels! Tap below and get yours now.（迎接嫩滑脚跟吧！点击下方立刻入手。）\n"
            "【00:00-00:01】美式主卧，无文字。"
        )
        cleaned = seedance_worker.sanitize_prompt_for_video_model(dirty_prompt)
        self.assertIn("Say hello to soft heels! Tap below and get yours now.", cleaned)
        self.assertNotIn("点击下方立刻入手", cleaned)
        self.assertIn("【00:00-00:01】美式主卧，无文字。", cleaned)

    def test_local_product_upload_and_ffmpeg_probe_fallback(self):
        from fastapi.testclient import TestClient

        from backend import jianying_mcp, seedance_worker
        from backend.main import app

        ffmpeg = ai_runner.discover_ffmpeg()
        if ffmpeg:
            vid = self.root / "probe_test.mp4"
            subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "color=c=blue:s=360x640:d=2:r=24",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(vid)],
                check=True,
            )
            with mock.patch.object(seedance_worker, "discover_ffprobe", return_value=None), \
                 mock.patch.object(jianying_mcp, "discover_ffprobe", return_value=None):
                dur, has_a = seedance_worker.probe_video_info(vid, {})
                w, h = jianying_mcp.probe_video_dimensions(vid, {})
                self.assertAlmostEqual(dur, 2.0, delta=0.25)
                self.assertTrue(has_a)
                self.assertEqual((w, h), (360, 640))

        db.update_settings({"enable_asset_purify": "0", "migration_v3_history_recover": "1"})
        img_bytes = self._make_png("local_sku.png").read_bytes()
        with TestClient(app) as client:
            r = client.post(
                "/api/products/local",
                data={"product_name": "免飞书本地测试品", "ref_script": "手持按压展示特写", "run_fission": "0"},
                files=[("ref_images", ("local_sku.png", img_bytes, "image/png"))],
            )
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["tasks_synced"], 1)
            self.assertEqual(body["product"]["product_name"], "免飞书本地测试品")

    def test_fastapi_smoke(self):
        from fastapi.testclient import TestClient

        from backend.main import app

        with TestClient(app) as client:  # lifespan runs init_db against temp DB
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/api/settings").status_code, 200)
            self.assertEqual(client.get("/api/products").status_code, 200)
            self.assertEqual(client.get("/api/tasks").status_code, 200)


if __name__ == "__main__":
    unittest.main()
