from __future__ import annotations

import base64
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

try:
    from PIL import Image
except Exception:
    Image = None  # type: ignore


class AiRunnerError(RuntimeError):
    """Raised when Antigravity / Codex / Cloud API execution fails."""


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _first_existing(paths: list[Path]) -> str | None:
    existing = [p for p in paths if p and p.is_file()]
    if not existing:
        return None
    existing.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(existing[0])


def discover_ffmpeg(custom_path: str = "") -> str | None:
    if custom_path and Path(custom_path).expanduser().is_file():
        return str(Path(custom_path).expanduser())
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and Path(bundled).is_file():
            return bundled
    except Exception:
        pass
    candidates = [
        Path(r"D:\video-studio\node_modules\ffmpeg-static\ffmpeg.exe"),
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ]
    return _first_existing(candidates)


def discover_ffprobe(ffmpeg_bin: str = "") -> str | None:
    found = shutil.which("ffprobe")
    if found:
        return found
    candidates: list[Path] = [
        Path(r"D:\video-studio\node_modules\ffprobe-static\bin\win32\x64\ffprobe.exe"),
    ]
    if ffmpeg_bin:
        candidates.insert(0, Path(ffmpeg_bin).parent / ("ffprobe.exe" if sys.platform == "win32" else "ffprobe"))
    return _first_existing(candidates)


def discover_antigravity(custom_path: str = "") -> str | None:
    if custom_path and Path(custom_path).expanduser().is_file():
        return str(Path(custom_path).expanduser())
    found = shutil.which("agy")
    if found:
        return found
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        user_profile = os.environ.get("USERPROFILE", "")
        app_data = os.environ.get("APPDATA", "")
        candidates: list[Path] = []
        if local_app:
            candidates += [
                Path(local_app) / "agy" / "bin" / "agy.exe",
                Path(local_app) / "Programs" / "agy" / "agy.exe",
            ]
        if user_profile:
            candidates += [
                Path(user_profile) / ".local" / "bin" / "agy.exe",
                Path(user_profile) / ".gemini" / "antigravity" / "bin" / "agy.exe",
            ]
        if app_data:
            candidates.append(Path(app_data) / "npm" / "agy.cmd")
        return _first_existing(candidates)
    home = Path.home()
    return _first_existing([home / ".local" / "bin" / "agy", Path("/usr/local/bin/agy")])


def discover_codex(custom_path: str = "") -> str | None:
    if custom_path and Path(custom_path).expanduser().is_file():
        return str(Path(custom_path).expanduser())
    found = shutil.which("codex")
    if found:
        return found
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        user_profile = os.environ.get("USERPROFILE", "")
        app_data = os.environ.get("APPDATA", "")
        candidates: list[Path] = []
        if local_app:
            for match in glob.glob(str(Path(local_app) / "OpenAI" / "Codex" / "bin" / "*" / "codex.exe")):
                candidates.append(Path(match))
            candidates.append(Path(local_app) / "OpenAI" / "Codex" / "codex.exe")
        if user_profile:
            candidates.append(Path(user_profile) / ".codex" / "plugins" / ".plugin-appserver" / "codex.exe")
        if app_data:
            candidates.append(Path(app_data) / "npm" / "codex.cmd")
        return _first_existing(candidates)
    return None


def detect_environment(settings: dict[str, str]) -> dict[str, Any]:
    from .db import BASE_DIR

    agy = discover_antigravity(settings.get("antigravity_path", ""))
    codex = discover_codex(settings.get("codex_path", ""))
    ffmpeg = discover_ffmpeg(settings.get("ffmpeg_path", ""))
    ffprobe = discover_ffprobe(ffmpeg or "")
    rt_npx = BASE_DIR / ".runtime" / "node" / ("npx.cmd" if sys.platform == "win32" else "bin/npx")
    npx_path = shutil.which("npx") or (str(rt_npx) if rt_npx.is_file() else "")
    return {
        "antigravity": {"available": bool(agy), "path": agy or ""},
        "codex": {"available": bool(codex), "path": codex or ""},
        "ffmpeg": {"available": bool(ffmpeg), "path": ffmpeg or ""},
        "ffprobe": {"available": bool(ffprobe), "path": ffprobe or ""},
        "npx": {"available": bool(npx_path), "path": npx_path},
        "cloud_api": {"available": bool(settings.get("cloud_api_key", "").strip())},
    }


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            raise AiRunnerError(f"模型未返回有效 JSON 对象：{text[:300]}")
        parsed = json.loads(m.group(0))
    if not isinstance(parsed, dict):
        raise AiRunnerError("模型返回的 JSON 不是对象格式。")
    return parsed


def _encode_image_data_url(img_path: Path, max_side: int = 768) -> str | None:
    if not img_path.is_file():
        return None
    try:
        if Image is not None:
            with Image.open(img_path) as im:
                im = im.convert("RGB")
                im.thumbnail((max_side, max_side))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=75)
                raw = buf.getvalue()
                ctype = "image/jpeg"
        else:
            raw = img_path.read_bytes()
            ctype = "image/jpeg" if img_path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
        if len(raw) > 2 * 1024 * 1024:
            return None
        return f"data:{ctype};base64,{base64.b64encode(raw).decode('ascii')}"
    except Exception:
        return None


def _run_antigravity_cli(
    *,
    binary: str,
    prompt: str,
    work_dir: Path,
    schema_file: Path,
    model: str = "",
    timeout: int = 240,
) -> dict[str, Any]:
    prompt_file = work_dir / "task_prompt.txt"
    prompt_file.write_text(prompt, encoding="utf-8")

    cmd = [
        binary,
        "--output-format", "json",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--print-timeout", f"{timeout}s",
        "--add-dir", str(work_dir),
        "--json-schema", str(schema_file),
    ]
    if model.strip():
        cmd += ["--model", model.strip()]

    short_instruction = (
        f"请读取 {prompt_file.as_posix()} 中的完整任务说明，并查看 {work_dir.as_posix()} 目录下的图片文件完成分析。"
        "不要输出寒暄、解释或额外前缀，只输出严格符合 JSON Schema 的 JSON。"
    )
    cmd.append(f"--print={short_instruction}")

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout + 20,
            cwd=str(work_dir),
            env=env,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError:
        raise AiRunnerError("未找到 Antigravity CLI (agy)，请确认已安装或在设置中指定路径。") from None
    except subprocess.TimeoutExpired:
        raise AiRunnerError("Antigravity CLI 执行超时，请重试。") from None

    text = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 and not text:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[-500:]
        raise AiRunnerError(f"Antigravity CLI 失败（退出码 {proc.returncode}）：{err}")
    if not text:
        raise AiRunnerError("Antigravity CLI 未返回内容。")

    try:
        envelope = json.loads(text)
        if isinstance(envelope, dict):
            if isinstance(envelope.get("structured_output"), dict):
                return envelope["structured_output"]
            if isinstance(envelope.get("response"), str) and envelope["response"].strip():
                return _extract_json_object(envelope["response"])
            if any(k in envelope for k in ("fission_scripts", "bad_segments")):
                return envelope
    except json.JSONDecodeError:
        pass
    return _extract_json_object(text)


def _run_codex_cli(
    *,
    binary: str,
    prompt: str,
    image_paths: list[Path],
    work_dir: Path,
    schema_file: Path,
    model: str = "",
    timeout: int = 240,
) -> dict[str, Any]:
    out_file = work_dir / "codex_output.json"
    cmd = [
        binary, "exec",
        "--skip-git-repo-check",
        "--output-schema", str(schema_file),
        "--output-last-message", str(out_file),
        "-C", str(work_dir),
    ]
    if model.strip():
        cmd += ["-m", model.strip()]
    for img in image_paths[:10]:
        if img.is_file():
            cmd += ["-i", str(img)]
    cmd.append("-")

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    try:
        proc = subprocess.run(
            cmd,
            input=prompt.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout + 20,
            cwd=str(work_dir),
            env=env,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError:
        raise AiRunnerError("未找到 Codex CLI，请确认已安装或在设置中指定路径。") from None
    except subprocess.TimeoutExpired:
        raise AiRunnerError("Codex CLI 执行超时，请重试。") from None

    if out_file.is_file():
        content = out_file.read_text(encoding="utf-8", errors="replace").strip()
        if content:
            return _extract_json_object(content)
    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 and not stdout_text:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[-500:]
        raise AiRunnerError(f"Codex CLI 失败（退出码 {proc.returncode}）：{err}")
    return _extract_json_object(stdout_text)


def _run_cloud_api_stream(
    *,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    image_items: list[tuple[str, Path]],
    timeout: float = 180.0,
) -> dict[str, Any]:
    if not api_key.strip():
        raise AiRunnerError("请先在【引擎与飞书设置】中填写云端 API Key。")
    url = f"{(base_url.strip() or 'https://api.openai.com/v1').rstrip('/')}/chat/completions"

    content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for label, path in image_items[:12]:
        data_url = _encode_image_data_url(path)
        if data_url:
            content_parts.append({"type": "text", "text": f"【{label}】"})
            content_parts.append({"type": "image_url", "image_url": {"url": data_url}})

    user_content: Any = content_parts if len(content_parts) > 1 else prompt
    payload = {
        "model": model.strip() or "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": "你必须只输出合法的纯 JSON 对象，不要包含 Markdown 代码块或任何多余文字。"},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.4,
        "stream": True,
    }
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
    }

    chunks: list[str] = []
    with httpx.Client(timeout=httpx.Timeout(timeout, connect=30.0)) as client:
        with client.stream("POST", url, headers=headers, json=payload) as resp:
            if resp.status_code >= 400:
                body = resp.read().decode("utf-8", errors="replace")
                raise AiRunnerError(f"云端 API 调用失败 ({resp.status_code})：{body[:400]}")
            ctype = resp.headers.get("content-type", "").lower()
            if "event-stream" not in ctype:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                msg = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
                return _extract_json_object(msg)
            for line in resp.iter_lines():
                s = (line or "").strip()
                if not s or not s.startswith("data:"):
                    continue
                body = s[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    obj = json.loads(body)
                    delta = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")
                    if delta:
                        chunks.append(str(delta))
                except Exception:
                    continue
    return _extract_json_object("".join(chunks))


IMAGE_GEN_RESULT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["ok", "image_path", "error"],
    "properties": {
        "ok": {"type": "boolean"},
        "image_path": {"type": "string"},
        "error": {"type": "string"},
    },
}

_ASPECTS = {"1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9"}


def _antigravity_brain_root() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "brain"


def _find_recent_generated_png(image_name: str, since_ts: float) -> Path | None:
    root = _antigravity_brain_root()
    if not root.is_dir():
        return None
    best: tuple[float, Path] | None = None
    for p in root.rglob(f"*{image_name}*.png"):
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if mt >= since_ts - 3.0 and (best is None or mt > best[0]):
            best = (mt, p)
    return best[1] if best else None


def generate_image_with_antigravity(
    *,
    prompt: str,
    output_path: Path,
    reference_images: list[Path] | None = None,
    aspect_ratio: str = "9:16",
    image_name: str = "svf_gen",
    settings: dict[str, str],
    max_attempts: int = 2,
    timeout: int = 240,
) -> Path:
    """Generate / edit an image using local Antigravity (agy) built-in image-generator subagent (Gemini)."""
    binary = discover_antigravity(settings.get("antigravity_path", ""))
    if not binary:
        raise AiRunnerError("未检测到本机 Antigravity CLI (agy)，无法生成图片。")
    aspect = aspect_ratio if aspect_ratio in _ASPECTS else "9:16"
    safe_name = re.sub(r"[^A-Za-z0-9_]+", "_", image_name).strip("_")[:40] or "svf_gen"
    safe_name = f"{safe_name}_{int(time.time()) % 100000}"
    last_err = ""

    for attempt in range(1, max(1, max_attempts) + 1):
        with tempfile.TemporaryDirectory(prefix="svf-img-") as tmp:
            wdir = Path(tmp)
            refs_dir = wdir / "refs"
            refs_dir.mkdir(parents=True, exist_ok=True)
            staged: list[str] = []
            for idx, src in enumerate((reference_images or [])[:4], 1):
                if src and Path(src).is_file():
                    dst = refs_dir / f"ref_{idx}{Path(src).suffix.lower() or '.jpg'}"
                    shutil.copy2(src, dst)
                    staged.append(str(dst.resolve()))
            schema_file = wdir / "image_result_schema.json"
            schema_file.write_text(json.dumps(IMAGE_GEN_RESULT_SCHEMA), encoding="utf-8")
            image_paths_line = (
                f"ImagePaths = {json.dumps(staged, ensure_ascii=False)}"
                if staged else "ImagePaths 留空（纯文生图）"
            )
            task_text = (
                "请立即调用 invoke_subagent，TypeName=\"image-generator\"，让它调用 generate_image 生成或编辑图片。"
                "不要自己写代码或用其它工具绘图。\n"
                f"ImageName = {safe_name}\nAspectRatio = {aspect}\n{image_paths_line}\n"
                f"Prompt =\n{prompt}\n\n"
                "等它返回保存的 .png 绝对路径后，只输出 JSON："
                '{"ok": true, "image_path": "<绝对路径>", "error": ""}；'
                '若失败（如 503 容量不足）则输出 {"ok": false, "image_path": "", "error": "原因"}。不要重试。'
            )
            prompt_file = wdir / "task_prompt.txt"
            prompt_file.write_text(task_text, encoding="utf-8")
            cmd = [
                binary,
                "--output-format", "json",
                "--dangerously-skip-permissions",
                "--disable-slash-commands",
                "--print-timeout", f"{timeout}s",
                "--add-dir", str(wdir),
                "--json-schema", str(schema_file),
            ]
            if settings.get("agent_model", "").strip():
                cmd += ["--model", settings["agent_model"].strip()]
            cmd.append(f"--print=请读取 {prompt_file.as_posix()} 中的任务说明并严格执行，只输出符合 JSON Schema 的 JSON。")

            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            start_ts = time.time()
            try:
                proc = subprocess.run(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=timeout + 30, cwd=str(wdir), env=env, creationflags=_creation_flags(),
                )
            except subprocess.TimeoutExpired:
                last_err = "Antigravity 生图超时"
                continue
            except FileNotFoundError:
                raise AiRunnerError("未找到 Antigravity CLI (agy)。") from None

            text = proc.stdout.decode("utf-8", errors="replace").strip()
            result: dict[str, Any] = {}
            try:
                env_obj = json.loads(text) if text else {}
                if isinstance(env_obj, dict):
                    if isinstance(env_obj.get("structured_output"), dict):
                        result = env_obj["structured_output"]
                    elif isinstance(env_obj.get("response"), str) and env_obj["response"].strip():
                        result = _extract_json_object(env_obj["response"])
                    elif "image_path" in env_obj:
                        result = env_obj
            except Exception:
                result = {}

            found: Path | None = None
            cand = str(result.get("image_path") or "").strip()
            if cand and Path(cand).is_file():
                found = Path(cand)
            if found is None:
                found = _find_recent_generated_png(safe_name.rsplit("_", 1)[0], start_ts)
            if found is not None:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(found, output_path)
                if output_path.is_file() and output_path.stat().st_size > 1024:
                    return output_path
            last_err = str(result.get("error") or proc.stderr.decode("utf-8", errors="replace")[-200:] or "未生成图片")
        if attempt < max_attempts:
            time.sleep(3.0)
    raise AiRunnerError(f"Antigravity 生图失败：{last_err[:240]}")


def run_multimodal_json(
    *,
    engine: str,
    prompt: str,
    image_items: list[tuple[str, Path]],
    json_schema: dict[str, Any],
    settings: dict[str, str],
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Unified entry point for Antigravity CLI, Codex CLI, and Cloud OpenAI-compatible streaming API."""
    eng = (engine or "antigravity").strip().lower()
    if eng == "cloud_api":
        return _run_cloud_api_stream(
            base_url=settings.get("cloud_api_base", ""),
            api_key=settings.get("cloud_api_key", ""),
            model=settings.get("cloud_api_model", ""),
            prompt=prompt,
            image_items=image_items,
        )

    def _exec_in_dir(wdir: Path) -> dict[str, Any]:
        schema_file = wdir / "output_schema.json"
        schema_file.write_text(json.dumps(json_schema, ensure_ascii=False, indent=2), encoding="utf-8")
        staged_paths: list[Path] = []
        ref_lines: list[str] = []
        img_dir = wdir / "assets"
        img_dir.mkdir(parents=True, exist_ok=True)
        for idx, (label, src) in enumerate(image_items[:14], 1):
            if not src.is_file():
                continue
            ext = src.suffix or ".jpg"
            dst = img_dir / f"img_{idx:02d}{ext}"
            shutil.copy2(src, dst)
            staged_paths.append(dst)
            ref_lines.append(f"- {dst.relative_to(wdir).as_posix()} （{label}）")

        full_prompt = prompt
        if ref_lines:
            full_prompt += "\n\n【本目录已提供的参考图片文件（请全部读取查看）】\n" + "\n".join(ref_lines)

        if eng == "codex":
            binary = discover_codex(settings.get("codex_path", ""))
            if not binary:
                raise AiRunnerError("未检测到 Codex CLI，请先安装或在设置中填写路径，或切换为 Antigravity / 云端 API。")
            return _run_codex_cli(
                binary=binary,
                prompt=full_prompt,
                image_paths=staged_paths,
                work_dir=wdir,
                schema_file=schema_file,
                model=settings.get("agent_model", ""),
            )
        binary = discover_antigravity(settings.get("antigravity_path", ""))
        if not binary:
            raise AiRunnerError("未检测到 Antigravity CLI (agy)，请先安装或在设置中填写路径，或切换为 Codex / 云端 API。")
        return _run_antigravity_cli(
            binary=binary,
            prompt=full_prompt,
            work_dir=wdir,
            schema_file=schema_file,
            model=settings.get("agent_model", ""),
        )

    if work_dir is not None:
        return _exec_in_dir(work_dir)
    with tempfile.TemporaryDirectory(prefix="svf-ai-") as tmp:
        return _exec_in_dir(Path(tmp))
