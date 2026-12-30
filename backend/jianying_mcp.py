from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .ai_runner import discover_ffmpeg, discover_ffprobe
from .db import (
    BASE_DIR,
    FINAL_OUTPUTS_DIR,
    add_log,
    get_conn,
    get_settings,
    get_task,
    update_task_fields,
)

DEFAULT_UPSCALE_PROMPT = (
    "请对该视频开启画质增强与清晰度提升（智能超分、轻微去噪和细节锐化），"
    "保持原画面构图、时长、镜头节奏与声音完全不变，不要裁切、不要添加任何字幕、花字、贴纸、特效或转场，"
    "处理完成后准备导出 1080P 高清成片。"
)


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (name or "video").strip())
    return cleaned[:80] or "video"


def probe_video_dimensions(video_path: Path, settings: dict[str, str] | None = None) -> tuple[int, int]:
    """Return (width, height) of the primary video stream via ffprobe, falling back to ffmpeg -i."""
    if not video_path.is_file():
        return 0, 0
    s = settings or get_settings()
    ffmpeg = discover_ffmpeg(s.get("ffmpeg_path", "")) or ""
    ffprobe = discover_ffprobe(ffmpeg)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    if ffprobe:
        try:
            proc = subprocess.run(
                [
                    ffprobe, "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=width,height",
                    "-of", "json", str(video_path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=True,
                creationflags=flags,
            )
            data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
            streams = data.get("streams") or []
            if streams:
                return int(streams[0].get("width") or 0), int(streams[0].get("height") or 0)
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
            m = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})\b", info)
            if m:
                return int(m.group(1)), int(m.group(2))
        except Exception:
            pass
    return 0, 0


def _spawn_jianying_mcp() -> subprocess.Popen[str]:
    env = os.environ.copy()
    rt_node = BASE_DIR / ".runtime" / "node"
    npx_bin = shutil.which("npx")
    if not npx_bin and rt_node.is_dir():
        cand = rt_node / ("npx.cmd" if sys.platform == "win32" else "bin/npx")
        if cand.is_file():
            npx_bin = str(cand)
            env["PATH"] = f"{rt_node}{os.pathsep}{rt_node / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    npx_cmd = npx_bin or "npx"
    if sys.platform == "win32":
        cmd = ["cmd.exe", "/d", "/c", npx_cmd, "-y", "--registry=https://registry.npmjs.org/", "@capcut/jianying-mcp@latest"]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        cmd = [npx_cmd, "-y", "--registry=https://registry.npmjs.org/", "@capcut/jianying-mcp@latest"]
        flags = 0
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=flags,
    )


class _SimpleMcpSession:
    def __init__(self) -> None:
        self.proc = _spawn_jianying_mcp()
        self._id = 1
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "seedance-video-factory", "version": "1.0.0"},
        })
        self._notify("notifications/initialized")

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.proc.stdin is not None
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any]) -> Any:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        req_id = self._id
        self._id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("剪映 MCP 进程已退出，请确保本机已安装并登录剪映专业版。")
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("id") != req_id:
                continue
            if obj.get("error"):
                raise RuntimeError(f"剪映 MCP 错误：{obj['error']}")
            return obj.get("result")

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        res = self._request("tools/call", {"name": name, "arguments": args})
        if isinstance(res, dict):
            if isinstance(res.get("structuredContent"), dict):
                return res["structuredContent"]
            content = res.get("content") or []
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            joined = "\n".join(texts).strip()
            if joined:
                try:
                    parsed = json.loads(joined)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    return {"text": joined, "isError": bool(res.get("isError"))}
        return {}

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        if self.proc.poll() is None:
            if sys.platform == "win32" and self.proc.pid:
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                self.proc.terminate()


def _extract_exported_path(data: dict[str, Any]) -> str:
    artifacts = data.get("artifacts") or []
    ready_art = ""
    if isinstance(artifacts, list):
        for art in artifacts:
            if isinstance(art, dict) and str(art.get("status") or "").lower() in ("ready", "completed", ""):
                cand = str(art.get("path") or art.get("videoPath") or art.get("filePath") or "")
                if cand:
                    ready_art = cand
                    break
    return str(
        data.get("videoPath") or data.get("video_path")
        or data.get("outputPath") or data.get("output_path")
        or data.get("filePath") or data.get("file_path")
        or (data.get("artifact") or {}).get("path")
        or ready_art
        or ""
    )


def _poll_sleep_sec(data: dict[str, Any], default: float = 4.0) -> float:
    hb = data.get("heartbeat") or {}
    ms = hb.get("pollAfterMs")
    if isinstance(ms, (int, float)) and ms > 0:
        return max(1.5, min(15.0, float(ms) / 1000.0))
    return default


def _blocking_error_text(data: dict[str, Any]) -> str:
    code = str(data.get("code") or (data.get("failure") or {}).get("code") or "").strip()
    if code in ("native_bridge_unavailable", "client_not_installed", "client_update_required", "login_required", "insufficient_credits", "entitlement_required"):
        ug = data.get("userGuidance") or {}
        return str(ug.get("message") or data.get("error") or data.get("message") or code)
    failure = data.get("failure") or {}
    if isinstance(failure, dict) and (failure.get("message") or failure.get("code")):
        return str(failure.get("message") or failure.get("code"))
    return ""


def _extract_project_id(data: dict[str, Any], fallback: str = "") -> str:
    if not isinstance(data, dict):
        return fallback
    return str(
        data.get("projectId") or data.get("project_id")
        or data.get("targetProjectId") or data.get("target_project_id")
        or ((data.get("resumeAction") or {}).get("arguments") or {}).get("projectId")
        or ((data.get("nextAction") or {}).get("arguments") or {}).get("projectId")
        or ((data.get("blockedRequest") or {}).get("arguments") or {}).get("projectId")
        or (data.get("project") or {}).get("projectId")
        or (data.get("project") or {}).get("project_id")
        or fallback
    )


def _extract_switch_action(data: dict[str, Any], fallback_pid: str = "") -> tuple[str, dict[str, Any]] | None:
    if not isinstance(data, dict):
        return None
    ra = data.get("resumeAction") or data.get("nextAction") or {}
    if isinstance(ra, dict) and isinstance(ra.get("tool"), str) and isinstance(ra.get("arguments"), dict):
        return str(ra["tool"]), dict(ra["arguments"])
    target_pid = _extract_project_id(data, fallback_pid)
    from_pid = str(data.get("switchFromProjectId") or data.get("currentProjectId") or data.get("current_project_id") or "")
    page_token = str(data.get("switchFromPageToken") or "")
    if target_pid and from_pid:
        return "open_project", {
            "kind": "editor", "projectId": target_pid, "confirmed": True, "switchFromProjectId": from_pid,
        }
    if target_pid and page_token:
        return "open_project", {
            "kind": "editor", "projectId": target_pid, "confirmed": True, "switchFromPageToken": page_token,
        }
    return None


def _wait_editor_ready(session: _SimpleMcpSession, target_pid: str = "", max_sec: float = 15.0) -> None:
    deadline = time.time() + max_sec
    while time.time() < deadline:
        try:
            st = session.call_tool("get_jianying_state", {"kind": "editor"})
            cur_pid = _extract_project_id(st, "")
            if (st.get("ready") or st.get("agentReady") or st.get("agentSessionReady")) and (not target_pid or not cur_pid or cur_pid == target_pid):
                return
        except Exception:
            pass
        time.sleep(1.5)


def _resolve_project_switch(
    session: _SimpleMcpSession,
    data: dict[str, Any],
    *,
    conv_id: str,
    fallback_project_id: str = "",
    submit_args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Handle editor project switch confirmations safely, including missing blockedRequest and source-changed."""
    for _ in range(4):
        code = str(data.get("code") or "")
        err_txt = str(data.get("error") or data.get("message") or "")
        needs_switch = (
            code in ("project_switch_required", "tool_page_switch_required", "project_switch_source_changed", "close_current_project_first")
            or ("请确认是否切换" in err_txt)
        )
        if not needs_switch:
            return data
        blocked = data.get("blockedRequest") or {}
        target_pid = _extract_project_id(data, fallback_project_id)

        if code == "project_switch_source_changed" and target_pid:
            op_res = session.call_tool("open_project", {
                "kind": "editor",
                "projectId": target_pid,
                "hostConversationId": conv_id,
            })
            act = _extract_switch_action(op_res, target_pid)
            if act:
                session.call_tool(act[0], act[1])
                _wait_editor_ready(session, target_pid, 15.0)
        else:
            act = _extract_switch_action(data, target_pid)
            if not act and target_pid:
                cur_st = session.call_tool("get_jianying_state", {"kind": "editor"})
                cur_pid = _extract_project_id(cur_st, "")
                if cur_pid and cur_pid != target_pid:
                    act = ("open_project", {
                        "kind": "editor", "projectId": target_pid, "confirmed": True, "switchFromProjectId": cur_pid,
                    })
            if act:
                sw = session.call_tool(act[0], act[1])
                if str(sw.get("code") or "") == "project_switch_source_changed":
                    data = {**data, "code": "project_switch_source_changed"}
                    continue
                target_pid = _extract_project_id(sw, target_pid or str(act[1].get("projectId") or ""))
                _wait_editor_ready(session, target_pid, 15.0)

        if isinstance(blocked, dict) and blocked.get("tool") and isinstance(blocked.get("arguments"), dict):
            data = session.call_tool(str(blocked["tool"]), dict(blocked["arguments"]))
            continue
        if submit_args and target_pid:
            replay_args: dict[str, Any] = {
                "kind": "editor",
                "projectId": target_pid,
                "hostConversationId": submit_args.get("hostConversationId") or conv_id,
                "requestId": submit_args.get("requestId") or f"sw_{uuid.uuid4().hex[:10]}",
                "user_request": submit_args.get("user_request") or DEFAULT_UPSCALE_PROMPT,
            }
            if submit_args.get("skillVersion"):
                replay_args["skillVersion"] = submit_args["skillVersion"]
            if submit_args.get("attachments"):
                replay_args["attachments"] = submit_args["attachments"]
            data = session.call_tool("open_and_submit_task", replay_args)
            continue
        break
    return data


def polish_and_export_with_jianying(
    *,
    video_path: Path,
    title: str,
    export_dir: Path,
    resolution: str = "1080P",
    edit_prompt: str = "",
    settings: dict[str, str] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Send a video to local Jianying Pro via MCP, enhance quality, and export verified 1080P MP4."""
    if not video_path.is_file():
        raise RuntimeError(f"找不到待送入剪映的视频文件：{video_path}")
    export_dir.mkdir(parents=True, exist_ok=True)
    conv_id = f"svf-{uuid.uuid4().hex[:12]}"
    req_id = f"svf_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    prompt = (edit_prompt or "").strip() or DEFAULT_UPSCALE_PROMPT
    res_norm = (resolution or "1080P").strip().upper()
    if res_norm not in ("ORIGINAL", "480P", "720P", "1080P", "2K", "4K", "8K"):
        res_norm = "1080P"
    if res_norm == "ORIGINAL":
        res_norm = "original"

    def report(msg: str) -> None:
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    session = _SimpleMcpSession()
    try:
        report("正在向本机剪映专业版提交画质增强任务…")
        submit_args = {
            "kind": "editor",
            "hostConversationId": conv_id,
            "requestId": req_id,
            "skillVersion": "1.0.0",
            "name": title[:100],
            "user_request": prompt,
            "attachments": [{"name": video_path.name, "path": str(video_path.resolve())}],
        }
        data: dict[str, Any] = {}
        for busy_try in range(1, 37):
            data = session.call_tool("create_and_submit_task", submit_args)
            data = _resolve_project_switch(session, data, conv_id=conv_id, submit_args=submit_args)
            raw_err = str(data.get("error") or data.get("message") or data.get("code") or "")
            if "editor_task_busy" in raw_err:
                report(f"剪映当前有任务正在执行，等待空闲后自动继续（{busy_try}/36）…")
                time.sleep(10.0)
                continue
            break

        blk = _blocking_error_text(data)
        if blk:
            raise RuntimeError(blk)

        project_id = str(data.get("projectId") or data.get("project_id") or "")
        task_id = str(data.get("taskId") or data.get("task_id") or "")
        if not task_id:
            raise RuntimeError(f"剪映未受理画质增强任务：{data.get('error') or data.get('message') or data}")

        # Poll get_task until completed
        sync_token = ""
        cursor = None
        completed = False
        for poll_i in range(1, 180):
            blk = _blocking_error_text(data)
            if blk:
                raise RuntimeError(blk)
            st = str(data.get("status") or data.get("state") or "").lower()
            project_id = str(data.get("projectId") or data.get("project_id") or project_id)
            if st in ("completed", "done", "succeeded"):
                completed = True
                break
            if st in ("failed", "error", "cancelled", "canceled"):
                raise RuntimeError(f"剪映画质增强终止 ({st})：{data.get('message') or data.get('error') or data}")
            if st == "waiting_user":
                card = data.get("cardPresentation") or (data.get("cardPresentations") or [{}])[0]
                hint = (data.get("userGuidance") or {}).get("message") or (card.get("title") if isinstance(card, dict) else "") or "需要登录或确认权益"
                raise RuntimeError(f"剪映需要人工处理（{hint}），请检查本机剪映专业版窗口后重试。")

            hb = data.get("heartbeat") or {}
            hb_args = hb.get("arguments") or {}
            if hb_args.get("syncToken"):
                sync_token = str(hb_args["syncToken"])
            if isinstance(hb_args.get("cursor"), int):
                cursor = hb_args["cursor"]
            wait_sec = _poll_sleep_sec(data, 4.0)
            report(f"剪映正在执行画质增强（第 {poll_i} 次查询，状态={st or 'running'}）…")
            time.sleep(wait_sec)
            if hb.get("tool") == "get_task" and isinstance(hb_args, dict) and hb_args.get("taskId"):
                poll_args = dict(hb_args)
            else:
                poll_args = {"kind": "editor", "taskId": task_id, "waitSeconds": 5}
                if sync_token:
                    poll_args["syncToken"] = sync_token
                if cursor is not None:
                    poll_args["cursor"] = cursor
            data = session.call_tool("get_task", poll_args)

        if not completed:
            raise RuntimeError("剪映画质增强处理超时，请检查本机剪映专业版窗口状态。")
        if not project_id:
            raise RuntimeError("剪映未返回工程 ID，无法导出 1080P。")

        # Ensure the target draft is active in editor and export 1080P MP4
        report(f"画质增强完成，正在调用剪映导出 {res_norm} MP4…")
        exp_req_id = f"exp_{uuid.uuid4().hex[:10]}"
        exp_args = {
            "projectId": project_id,
            "requestId": exp_req_id,
            "confirmed": True,
            "resolution": res_norm,
            "format": "MP4",
            "title": title[:160],
            "directory": str(export_dir.resolve()),
        }
        exp_data = session.call_tool("export_video", exp_args)
        exp_data = _resolve_project_switch(session, exp_data, conv_id=conv_id, fallback_project_id=project_id)

        for exp_i in range(1, 180):
            exp_data = _resolve_project_switch(session, exp_data, conv_id=conv_id, fallback_project_id=project_id)
            blk = _blocking_error_text(exp_data)
            if blk:
                raise RuntimeError(blk)
            out_path = _extract_exported_path(exp_data)
            st = str(exp_data.get("status") or exp_data.get("state") or "").lower()
            if st == "waiting_user":
                # Try once to open the target project if Jianying asked to open original draft first
                ug_msg = str((exp_data.get("userGuidance") or {}).get("message") or exp_data.get("message") or "")
                if exp_i <= 2 and ("打开" in ug_msg or "原工程" in ug_msg):
                    op = session.call_tool("open_project", {
                        "kind": "editor",
                        "projectId": project_id,
                        "hostConversationId": conv_id,
                    })
                    _resolve_project_switch(session, op, conv_id=conv_id, fallback_project_id=project_id)
                    _wait_editor_ready(session, project_id, 15.0)
                    exp_data = session.call_tool("export_video", exp_args)
                    continue
                raise RuntimeError(f"剪映导出等待确认（{ug_msg or '请检查剪映窗口登录或权益状态'}）")

            if st in ("completed", "done", "ready", "succeeded") or (out_path and Path(out_path).is_file() and st not in ("running", "queued", "pending", "exporting")):
                if not out_path or not Path(out_path).is_file() or Path(out_path).stat().st_size < 10_000:
                    raise RuntimeError(f"剪映声称导出完成但未找到有效视频文件：{out_path or exp_data}")
                w, h = probe_video_dimensions(Path(out_path), settings)
                dims = f"{w}×{h}" if w > 0 and h > 0 else res_norm
                return {
                    "exported_path": str(Path(out_path).resolve()),
                    "project_id": project_id,
                    "width": w,
                    "height": h,
                    "dims": dims,
                }
            if st in ("failed", "error", "cancelled", "canceled"):
                raise RuntimeError(f"剪映导出失败：{exp_data.get('message') or exp_data.get('error') or exp_data}")
            if exp_data.get("error") and not exp_data.get("heartbeat"):
                raise RuntimeError(f"剪映导出异常：{exp_data.get('error')}")

            hb_args = (exp_data.get("heartbeat") or {}).get("arguments")
            prog = exp_data.get("progress")
            prog_txt = f" {prog}%" if prog is not None else ""
            report(f"剪映正在导出 {res_norm}{prog_txt}（第 {exp_i} 次查询，状态={st or 'exporting'}）…")
            time.sleep(_poll_sleep_sec(exp_data, 4.0))
            exp_data = session.call_tool("export_video", hb_args if isinstance(hb_args, dict) else exp_args)

        last_st = str(exp_data.get("status") or exp_data.get("state") or "unknown")
        last_msg = str(exp_data.get("message") or exp_data.get("error") or "")
        raise RuntimeError(f"剪映 {res_norm} 导出超时（最后状态：{last_st}{' / ' + last_msg if last_msg else ''}）。")
    finally:
        session.close()


def queue_task_for_jianying_1080p(task_id: int, *, force: bool = False) -> bool:
    """Queue a task for serial local Jianying Pro 1080P quality enhancement."""
    task = get_task(task_id)
    if not task:
        return False
    src = task.get("fixed_video_path") or task.get("raw_video_path") or ""
    if not src or not Path(src).is_file():
        return False
    if not force and task.get("upscale_status") in ("queued", "running"):
        return False
    update_task_fields(
        task_id,
        {
            "upscale_status": "queued",
            "upscale_message": "排队等待剪映画质增强导出 1080P…",
        },
    )
    return True


class JianyingUpscaleWorker:
    """Dedicated serial background queue for local Jianying Pro 1080P upscale & export."""

    def __init__(self) -> None:
        self.running_task_id: int | None = None
        self._bg_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        with get_conn() as conn:
            conn.execute(
                "UPDATE tasks SET upscale_status = 'queued', upscale_message = '服务重启后自动继续剪映 1080P 队列…' "
                "WHERE upscale_status = 'running'"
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

    def _next_upscale_task_id(self) -> int | None:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT id FROM tasks WHERE upscale_status = 'queued' ORDER BY id ASC LIMIT 1"
            ).fetchone()
        return int(row["id"]) if row else None

    async def _loop(self) -> None:
        while True:
            try:
                next_id = self._next_upscale_task_id()
                if next_id is not None:
                    self.running_task_id = next_id
                    try:
                        await self._run_single_upscale(next_id)
                    finally:
                        self.running_task_id = None
                    continue
            except Exception as exc:
                add_log(f"剪映 1080P 队列调度异常：{exc}", level="error")
            await asyncio.sleep(2.0)

    async def _run_single_upscale(self, task_id: int) -> None:
        task = get_task(task_id)
        if not task:
            return
        src_str = task.get("fixed_video_path") or task.get("raw_video_path") or ""
        src_path = Path(src_str) if src_str else Path("")
        if not src_str or not src_path.is_file():
            update_task_fields(
                task_id,
                {"upscale_status": "failed", "upscale_message": "找不到本地源视频，无法送剪映导出 1080P"},
            )
            return

        s = get_settings()
        res_target = s.get("jianying_export_resolution", "1080P") or "1080P"
        update_task_fields(
            task_id,
            {"upscale_status": "running", "upscale_message": f"正在启动本机剪映画质增强并导出 {res_target}…"},
        )
        add_log(f"开始剪映画质增强 1080P [{task['title']}]", level="info", task_id=task_id)

        def on_progress(msg: str) -> None:
            update_task_fields(task_id, {"upscale_message": msg[:200]})

        try:
            FINAL_OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
            jy = await asyncio.to_thread(
                polish_and_export_with_jianying,
                video_path=src_path,
                title=f"{_safe_filename(task['title'])}_{task_id}_{res_target}",
                export_dir=FINAL_OUTPUTS_DIR,
                resolution=res_target,
                edit_prompt=s.get("jianying_edit_prompt", ""),
                settings=s,
                progress=on_progress,
            )
            out_path = jy["exported_path"]
            dims = jy.get("dims") or res_target
            ok_msg = f"已通过剪映画质增强并导出 {dims} 成片"
            prev_fix_msg = str(task.get("fix_message") or "").strip()
            merged_fix_msg = prev_fix_msg if "剪映" in prev_fix_msg else (f"{prev_fix_msg} · {ok_msg}" if prev_fix_msg else ok_msg)
            update_task_fields(
                task_id,
                {
                    "final_video_path": out_path,
                    "final_video_dims": dims,
                    "upscale_status": "done",
                    "upscale_message": ok_msg,
                    "fix_message": merged_fix_msg,
                },
            )
            add_log(f"剪映 1080P 终片已就绪 [{task['title']}]：{Path(out_path).name} ({dims})", level="info", task_id=task_id)
        except Exception as exc:
            err = str(exc)
            update_task_fields(
                task_id,
                {"upscale_status": "failed", "upscale_message": f"剪映 1080P 失败：{err[:180]}"},
            )
            add_log(f"剪映 1080P 导出失败 [{task['title']}]：{err}", level="warning", task_id=task_id)


jianying_worker = JianyingUpscaleWorker()
