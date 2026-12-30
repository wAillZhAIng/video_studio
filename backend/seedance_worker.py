from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import httpx

from .ai_runner import discover_ffmpeg, discover_ffprobe
from .db import RAW_OUTPUTS_DIR, add_log, get_conn, get_settings, get_task, update_task_fields
from .jianying_mcp import queue_task_for_jianying_1080p
from .video_params import GATEWAY_ONLY_CODES, format_http_error, normalize_video_params, request_with_retry, upload_asset_cached


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (name or "video").strip())
    return cleaned[:80] or "video"


def sanitize_prompt_for_video_model(prompt: str) -> str:
    """Strip bilingual parenthesized Chinese translations on voiceover lines so Seedance never renders Chinese text."""
    txt = (prompt or "").strip()
    if not txt:
        return ""
    out_lines: list[str] = []
    for line in txt.splitlines():
        s = line
        if re.search(r"口播文案.*中文", s):
            s = re.sub(r"（[^）]*中文[^）]*）", "（纯外语画外音，仅人声口播，严禁在画面显示任何字幕、文字或贴片）", s)
            s = re.sub(r"\([^)]*中文[^)]*\)", "（纯外语画外音，仅人声口播，严禁在画面显示任何字幕、文字或贴片）", s)
        elif re.search(r"(?:00:\d{2}|口播|台词|旁白|voiceover)", s, re.I) and re.search(r"[A-Za-z]{3,}", s):
            # Remove trailing/inline Chinese translation in parentheses after foreign spoken text
            s = re.sub(r"[（(][^）)]*[\u4e00-\u9fff][^）)]*[）)]\s*$", "", s).rstrip()
            s = re.sub(r"(?<=[.!?\x22'”])\s*[（(][^）)]*[\u4e00-\u9fff][^）)]*[）)]", "", s)
        out_lines.append(s)
    return "\n".join(out_lines)


def probe_video_info(video_path: Path, settings: dict[str, str]) -> tuple[float, bool]:
    """Return (duration_seconds, has_audio) via ffprobe, falling back to ffmpeg -i."""
    if not video_path.is_file():
        return 0.0, True
    ffmpeg = discover_ffmpeg(settings.get("ffmpeg_path", "")) or ""
    ffprobe = discover_ffprobe(ffmpeg)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if __import__("sys").platform == "win32" else 0
    if ffprobe:
        try:
            proc = subprocess.run(
                [
                    ffprobe, "-v", "error",
                    "-show_entries", "format=duration:stream=codec_type",
                    "-of", "json", str(video_path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=True,
                creationflags=flags,
            )
            data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
            dur = float((data.get("format") or {}).get("duration") or 0.0)
            streams = data.get("streams") or []
            has_audio = any(s.get("codec_type") == "audio" for s in streams)
            return round(dur, 3), has_audio
        except Exception:
            pass
    if ffmpeg:
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", str(video_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                creationflags=flags,
            )
            info = proc.stderr.decode("utf-8", errors="replace")
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info)
            dur = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else 0.0
            has_audio = "Audio:" in info
            return round(dur, 3), has_audio
        except Exception:
            pass
    return 0.0, True


class SeedanceWorker:
    def __init__(self) -> None:
        self.paused: bool = False
        self.running_task_id: int | None = None
        self._bg_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        # 服务重启后，把上次中断、状态停在 running 的任务重新排队（分镜进度和已提交的云端任务 ID 都会保留，不会重复计费）
        with get_conn() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'queued', step_message = '服务重启后自动断点续跑…' WHERE status = 'running'"
            )
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass

    def _next_queued_task_id(self) -> int | None:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM tasks WHERE status = 'queued' ORDER BY id ASC LIMIT 1"
            ).fetchone()
        return int(row["id"]) if row else None

    async def _loop(self) -> None:
        while True:
            try:
                if not self.paused:
                    next_id = self._next_queued_task_id()
                    if next_id is not None:
                        self.running_task_id = next_id
                        try:
                            await self._run_single_task(next_id)
                        finally:
                            self.running_task_id = None
                        continue
            except Exception as exc:
                add_log(f"Seedance 队列调度异常：{exc}", level="error")
            await asyncio.sleep(2.0)

    async def _run_single_task(self, task_id: int) -> None:
        task = get_task(task_id)
        if not task:
            return
        s = get_settings()
        mode = (task.get("generation_mode") or s.get("generation_mode") or "storyboard").strip().lower()
        if mode == "storyboard":
            from .shot_pipeline import run_storyboard_task  # lazy import avoids circular dependency

            await run_storyboard_task(self, task_id)
            return
        base = (s["nblol_api_base"].strip() or "https://nblol.cc").rstrip("/")
        api_key = s["nblol_api_key"].strip()
        poll_interval = max(10, int(s["poll_interval_seconds"] or "10"))
        RAW_OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)

        if not api_key:
            msg = "未填写 NBlol API Key，请先在【引擎与飞书设置】中配置"
            update_task_fields(task_id, {"status": "failed", "error_message": msg, "step_message": msg})
            add_log(msg, level="error", task_id=task_id)
            self.paused = True
            return

        auth_headers = {"Authorization": f"Bearer {api_key}"}
        ref_images: list[str] = []

        update_task_fields(
            task_id,
            {"status": "running", "step": 1, "step_message": "节点 1/4：获取素材上传票据…", "error_message": ""},
        )
        add_log(f"开始生成视频 [{task['title']}]", level="info", task_id=task_id)

        try:
            norm_model, norm_res, norm_dur = normalize_video_params(
                task["model"], task["resolution"], task["duration"]
            )
            async with httpx.AsyncClient() as client:
                images = task.get("ref_images") or []
                for idx, img in enumerate(images, 1):
                    local_path = Path(img.get("local_path") or "")
                    if not local_path.is_file():
                        continue
                    ctype = img.get("content_type") or "image/jpeg"
                    fname = img.get("filename") or local_path.name

                    # 步骤 1：上传参考素材（带 11 小时缓存，相同文件不重复上传）
                    update_task_fields(
                        task_id,
                        {"step": 1, "step_message": f"步骤 1/3：上传参考图 ({idx}/{len(images)}) {fname}"},
                    )
                    reference = await upload_asset_cached(
                        client, base=base, api_key=api_key, model=norm_model,
                        file_path=local_path, content_type=ctype,
                    )
                    ref_images.append(str(reference))

                # 步骤 2：提交视频任务
                update_task_fields(task_id, {"step": 2, "step_message": "步骤 2/3：创建视频生成任务…"})
                payload: dict[str, Any] = {
                    "model": norm_model,
                    "prompt": sanitize_prompt_for_video_model(task["prompt"]),
                    "resolution": norm_res,
                    "duration": norm_dur,
                    "ratio": task["ratio"],
                }
                if ref_images:
                    payload["reference_images"] = ref_images

                remote_id = ""
                existing_rid = str(task.get("remote_task_id") or "")
                if existing_rid:
                    rc = await request_with_retry(
                        "GET", f"{base}/v1/studio/tasks/{existing_rid}", client=client,
                        max_attempts=3, headers=auth_headers, timeout=30.0,
                    )
                    if rc.status_code < 400:
                        try:
                            o = rc.json()
                            o = o.get("task") or o.get("data") or o
                        except Exception:
                            o = {}
                        st_old = str(o.get("status") or "").lower()
                        if st_old and st_old not in ("failed", "error", "cancelled"):
                            remote_id = existing_rid  # 云端任务还在跑/已完成，直接续跑，不重复计费

                if not remote_id:
                    r3 = await request_with_retry(
                        "POST", f"{base}/v1/studio/videos", client=client, headers=auth_headers, json=payload,
                        timeout=45.0, retry_statuses=GATEWAY_ONLY_CODES,
                    )
                    if r3.status_code == 400:
                        self.paused = True
                        raise RuntimeError(f"创建任务返回 400（已自动暂停队列，请检查账户余额或参数）：{r3.text[:300]}")
                    if r3.status_code >= 400:
                        raise RuntimeError(format_http_error("创建视频任务失败", r3.status_code, r3.text))

                    res3 = r3.json()
                    remote_id = (
                        (res3.get("task") or {}).get("id")
                        or res3.get("id")
                        or (res3.get("data") or {}).get("id")
                    )
                    if not remote_id:
                        raise RuntimeError(f"未获取到 task.id：{res3}")

                update_task_fields(
                    task_id,
                    {
                        "remote_task_id": str(remote_id),
                        "step": 4,
                        "step_message": f"节点 4/4：任务已提交 ({remote_id})，等待 {poll_interval}s 后轮询…",
                    },
                )

                # 节点 4：每 >= 10s 轮询直到 completed
                poll_count = 0
                bad_polls = 0
                while True:
                    await asyncio.sleep(poll_interval)
                    poll_count += 1
                    r4 = await request_with_retry(
                        "GET", f"{base}/v1/studio/tasks/{remote_id}", client=client,
                        max_attempts=3, headers=auth_headers, timeout=30.0,
                    )
                    if r4.status_code >= 500:
                        bad_polls += 1
                        if bad_polls > 4:
                            raise RuntimeError(format_http_error("轮询状态失败", r4.status_code, r4.text))
                        continue
                    if r4.status_code >= 400:
                        raise RuntimeError(format_http_error("轮询状态失败", r4.status_code, r4.text))
                    bad_polls = 0
                    data4 = r4.json()
                    task_obj = data4.get("task") or data4.get("data") or data4
                    status = str(task_obj.get("status") or "").lower()
                    output_url = str(task_obj.get("output_url") or "")

                    update_task_fields(
                        task_id,
                        {"step_message": f"节点 4/4：第 {poll_count} 次轮询，状态={status or 'pending'}"},
                    )

                    if status == "completed" and output_url:
                        raw_mp4 = RAW_OUTPUTS_DIR / f"{_safe_filename(task['title'])}_{task_id}.mp4"
                        dl = await request_with_retry("GET", output_url, client=client, max_attempts=4, timeout=180.0)
                        dl.raise_for_status()
                        raw_mp4.write_bytes(dl.content)
                        dur, _ = probe_video_info(raw_mp4, s)
                        update_task_fields(
                            task_id,
                            {
                                "status": "completed",
                                "archived": 1,
                                "selected": 0,
                                "output_url": output_url,
                                "raw_video_path": str(raw_mp4),
                                "video_duration": dur if dur > 0 else float(task["duration"]),
                                "fix_status": "ready",
                                "fix_message": "原片已生成，待一键修视频",
                                "step": 4,
                                "step_message": f"已完成并转存原片：{raw_mp4.name}",
                            },
                        )
                        if s.get("declip_auto_jianying_1080p", "1") == "1":
                            queue_task_for_jianying_1080p(task_id, force=True)
                        add_log(f"原片生成完成：{raw_mp4.name}", level="info", task_id=task_id)
                        return
                    if status in ("failed", "error", "cancelled"):
                        raise RuntimeError(f"云端任务失败 ({status}): {task_obj.get('error') or task_obj}")
        except Exception as exc:
            err = str(exc)
            update_task_fields(
                task_id,
                {"status": "failed", "error_message": err, "step_message": f"失败：{err[:120]}"},
            )
            add_log(f"视频生成失败 [{task['title']}]：{err}", level="error", task_id=task_id)


seedance_worker = SeedanceWorker()
