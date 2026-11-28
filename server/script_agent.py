"""Local AI Agent runner (Codex CLI & Antigravity CLI) for script generation and mix planning."""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__:
    from . import ai_audio, complete_mix
else:
    import ai_audio
    import complete_mix


class AgentError(ValueError):
    """User-facing error raised when invoking Codex or Antigravity CLI."""


DEFAULT_SCRIPT_PROMPT_TEMPLATE = """你是一名专业的短视频拉片与混剪导演。请仔细分析提供的参考视频画面与音频信息，并结合即将用于剪辑的原始素材信息，输出一份可直接用于 AI 自动混剪的「剪辑脚本」。

请严格按照以下结构输出纯文本（不要输出代码块包裹）：
输出画幅: <根据参考视频填写，如 9:16 或 16:9>
目标时长: <根据参考视频节奏建议的目标时长，如 15 秒>
配音语言: <BCP 47 语言代码，参考视频无人声或不确定时填 en-US，中文普通话填 zh-CN>
字幕语言: <BCP 47 语言代码，默认与配音语言一致>
配乐风格: <从以下风格中选最接近的一个：ambient, lofi, pop, electronic, hip-hop, rock, cinematic, acoustic, classical, jazz, latin, funk, folk, orchestral>

【整体风格与节奏】
- 总结参考视频的剪辑风格、情绪基调、转场节奏与镜头时长规律。

【分镜与剪辑要求】
- 按时间段（如 0-3s 钩子、3-8s 主体展示、8-15s 高潮与收尾）说明如何选取和拼接原始素材、每个镜头的建议时长和倍速。
- 若提供多个原始素材，请说明如何有机混剪为一条连贯视频；若仅有一个素材，请说明如何精剪高光片段。

【旁白与字幕方向】
- 根据参考视频风格与原始素材内容，给出原创旁白主题、口吻、语速和简短字幕要点（不要照抄参考视频原文）。
"""


def _creation_flags() -> int:
    return getattr(subprocess, 'CREATE_NO_WINDOW', 0) if sys.platform == 'win32' else 0


def _first_existing(candidates: list[Path]) -> str | None:
    existing = [p for p in candidates if p and p.is_file()]
    if not existing:
        return None
    existing.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(existing[0])


def discover_codex_binary(custom_path: str = '') -> str | None:
    if isinstance(custom_path, str) and custom_path.strip():
        candidate = Path(custom_path.strip()).expanduser()
        if candidate.is_file():
            return str(candidate)
    found = shutil.which('codex')
    if found:
        return found
    if sys.platform == 'win32':
        local_app = os.environ.get('LOCALAPPDATA', '')
        user_profile = os.environ.get('USERPROFILE', '')
        app_data = os.environ.get('APPDATA', '')
        candidates: list[Path] = []
        if local_app:
            for match in glob.glob(str(Path(local_app) / 'OpenAI' / 'Codex' / 'bin' / '*' / 'codex.exe')):
                candidates.append(Path(match))
            candidates.append(Path(local_app) / 'OpenAI' / 'Codex' / 'codex.exe')
        if user_profile:
            candidates.append(Path(user_profile) / '.codex' / 'plugins' / '.plugin-appserver' / 'codex.exe')
        if app_data:
            candidates.append(Path(app_data) / 'npm' / 'codex.cmd')
        return _first_existing(candidates)
    return None


def discover_antigravity_binary(custom_path: str = '') -> str | None:
    if isinstance(custom_path, str) and custom_path.strip():
        candidate = Path(custom_path.strip()).expanduser()
        if candidate.is_file():
            return str(candidate)
    found = shutil.which('agy')
    if found:
        return found
    if sys.platform == 'win32':
        local_app = os.environ.get('LOCALAPPDATA', '')
        user_profile = os.environ.get('USERPROFILE', '')
        app_data = os.environ.get('APPDATA', '')
        candidates = []
        if local_app:
            candidates.extend([
                Path(local_app) / 'agy' / 'bin' / 'agy.exe',
                Path(local_app) / 'Programs' / 'agy' / 'agy.exe',
                Path(local_app) / 'antigravity-cli' / 'agy.exe',
            ])
        if user_profile:
            candidates.extend([
                Path(user_profile) / '.local' / 'bin' / 'agy.exe',
                Path(user_profile) / '.gemini' / 'antigravity' / 'bin' / 'agy.exe',
                Path(user_profile) / '.antigravity' / 'bin' / 'agy.exe',
            ])
        if app_data:
            candidates.append(Path(app_data) / 'npm' / 'agy.cmd')
        return _first_existing(candidates)
    home = Path.home()
    return _first_existing([
        home / '.local' / 'bin' / 'agy',
        home / '.agy' / 'bin' / 'agy',
        Path('/usr/local/bin/agy'),
    ])


def discover_rea_video_binary(custom_path: str = '') -> str | None:
    if isinstance(custom_path, str) and custom_path.strip():
        candidate = Path(custom_path.strip()).expanduser()
        if candidate.is_file():
            return str(candidate)
    found = shutil.which('rea-video')
    if found:
        return found
    if sys.platform == 'win32':
        local_app = os.environ.get('LOCALAPPDATA', '')
        user_profile = os.environ.get('USERPROFILE', '')
        candidates: list[Path] = []
        if local_app:
            for match in glob.glob(str(Path(local_app) / 'Programs' / 'Python' / 'Python*' / 'Scripts' / 'rea-video.exe')):
                candidates.append(Path(match))
        for match in glob.glob(r'C:\Program Files\Python*\Scripts\rea-video.exe'):
            candidates.append(Path(match))
        if user_profile:
            candidates.extend([
                Path(user_profile) / '.local' / 'bin' / 'rea-video.exe',
                Path(user_profile) / '.local' / 'share' / 'rea-video' / 'venv' / 'Scripts' / 'rea-video.exe',
            ])
        return _first_existing(candidates)
    home = Path.home()
    return _first_existing([
        home / '.local' / 'bin' / 'rea-video',
        home / '.local' / 'share' / 'rea-video' / 'venv' / 'bin' / 'rea-video',
        Path('/usr/local/bin/rea-video'),
    ])


def detect_agents(codex_path: str = '', antigravity_path: str = '') -> dict:
    codex = discover_codex_binary(codex_path)
    agy = discover_antigravity_binary(antigravity_path)
    rea = discover_rea_video_binary()
    return {
        'codex': {'available': bool(codex), 'path': codex or ''},
        'antigravity': {'available': bool(agy), 'path': agy or ''},
        'rea_video': {'available': bool(rea), 'path': rea or ''},
    }


def _read_trimmed(path: Path, limit: int) -> str:
    try:
        if not path.is_file():
            return ''
        text = path.read_text(encoding='utf-8', errors='replace').strip()
        if len(text) > limit:
            return text[:limit].rstrip() + '\n...(已截断)'
        return text
    except OSError:
        return ''


def analyze_with_rea_video(
    *,
    reference_video_path: Path,
    reference_meta: dict,
    ffmpeg: str,
    cache_root: Path | None = None,
    timeout: int = 300,
) -> dict | None:
    """Run rea-video forensic breakdown on the reference video (cached by sha256/id)."""
    rea_bin = discover_rea_video_binary()
    if not rea_bin or not reference_video_path.is_file():
        return None

    raw_key = str(reference_meta.get('sha256') or reference_meta.get('id') or reference_video_path.stem)
    cache_key = re.sub(r'[^A-Za-z0-9_-]', '_', raw_key)[:64] or 'ref'
    base_dir = (cache_root / 'rea-video-cache') if cache_root else (Path(tempfile.gettempdir()) / 'vf-rea-video-cache')
    out_dir = base_dir / cache_key
    summary_file = out_dir / '_summary.txt'

    env = os.environ.copy()
    env['PYTHONUTF8'] = '1'
    extra_paths = [str(Path(rea_bin).parent)]
    ffmpeg_path = Path(ffmpeg)
    if ffmpeg_path.is_file():
        extra_paths.append(str(ffmpeg_path.parent))
    env['PATH'] = os.pathsep.join(extra_paths + [env.get('PATH', '')])

    if not ((out_dir / 'VIDEO.md').is_file() and (out_dir / 'breakdown.json').is_file()):
        out_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='vf-rea-stage-') as stage_tmp:
            ext = Path(reference_meta.get('name') or 'reference.mp4').suffix or '.mp4'
            staged_video = Path(stage_tmp) / f'reference{ext}'
            if not _stage_media_copy(reference_video_path, staged_video):
                return None
            try:
                proc = subprocess.run(
                    [rea_bin, 'decompose', str(staged_video), '-o', str(out_dir), '--lang', 'zh'],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    env=env,
                    creationflags=_creation_flags(),
                )
            except (OSError, subprocess.SubprocessError):
                return None
            if proc.returncode != 0 or not (out_dir / 'breakdown.json').is_file():
                return None

    if not summary_file.is_file() and (out_dir / 'breakdown.json').is_file():
        try:
            sproc = subprocess.run(
                [rea_bin, 'summary', str(out_dir / 'breakdown.json')],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=60,
                env=env,
                creationflags=_creation_flags(),
            )
            if sproc.returncode == 0:
                summary_text = sproc.stdout.decode('utf-8', errors='replace').strip()
                if summary_text:
                    summary_file.write_text(summary_text, encoding='utf-8')
        except (OSError, subprocess.SubprocessError):
            pass

    storyboard = out_dir / 'storyboard.jpg'
    audio_png = out_dir / 'audio.png'
    return {
        'out_dir': out_dir,
        'summary': _read_trimmed(summary_file, 4000),
        'video_md': _read_trimmed(out_dir / 'VIDEO.md', 4000),
        'timeline_md': _read_trimmed(out_dir / 'video' / 'timeline.md', 4000),
        'rhythm_md': _read_trimmed(out_dir / 'video' / 'rhythm.md', 2500),
        'audio_md': _read_trimmed(out_dir / 'video' / 'audio.md', 2200),
        'packaging_md': _read_trimmed(out_dir / 'video' / 'packaging.md', 2200),
        'storyboard_path': storyboard if storyboard.is_file() else None,
        'audio_png_path': audio_png if audio_png.is_file() else None,
    }


def _format_rea_video_context(rea_data: dict | None, work_dir: Path,
                              extra_images: list[Path]) -> list[str]:
    if not rea_data:
        return []
    blocks = ['', '=== rea-video 引擎参考视频专业拆片结果（默认启用，请优先结合以下镜头切点、BPM、音频与节奏数据）===']
    if rea_data.get('storyboard_path'):
        dst = work_dir / 'rea_storyboard.jpg'
        if _stage_media_copy(rea_data['storyboard_path'], dst):
            extra_images.append(dst)
            blocks.append(f'- rea-video 全片分镜联系表已附带：{dst.name}')
    if rea_data.get('audio_png_path'):
        dst = work_dir / 'rea_audio.png'
        if _stage_media_copy(rea_data['audio_png_path'], dst):
            extra_images.append(dst)
            blocks.append(f'- rea-video 音频波形/人声配乐能量图已附带：{dst.name}')
    for title, key in (
        ('rea-video 摘要 (summary)', 'summary'),
        ('VIDEO.md 总览', 'video_md'),
        ('分镜时间线 (video/timeline.md)', 'timeline_md'),
        ('剪辑节奏与转场 (video/rhythm.md)', 'rhythm_md'),
        ('声音与音乐分析 (video/audio.md)', 'audio_md'),
        ('字幕与包装层 (video/packaging.md)', 'packaging_md'),
    ):
        content = rea_data.get(key)
        if content:
            blocks.extend([f'--- {title} ---', content])
    return blocks


def extract_frames(source_path: Path, media_type: str, duration: float,
                   ffmpeg: str, out_dir: Path, prefix: str, count: int = 8,
                   start: float = 0.0, end: float | None = None) -> list[tuple[float, Path]]:
    """Extract evenly spaced JPEG keyframes from a video or image."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if media_type == 'image':
        target = out_dir / f'{prefix}_01.jpg'
        subprocess.run(
            [ffmpeg, '-hide_banner', '-loglevel', 'error', '-y', '-i', str(source_path),
             '-frames:v', '1', '-vf', 'scale=768:768:force_original_aspect_ratio=decrease',
             str(target)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=60,
            creationflags=_creation_flags(),
        )
        return [(0.0, target)]

    seg_start = max(0.0, float(start))
    seg_end = min(float(duration), float(end)) if end is not None else float(duration)
    span = max(0.05, seg_end - seg_start)
    frame_count = max(1, min(count, int(max(1, round(span * 1.5)))))
    positions = [
        max(seg_start, min(seg_end - 0.02, seg_start + span * ((i + 0.5) / frame_count)))
        for i in range(frame_count)
    ]
    extracted: list[tuple[float, Path]] = []
    for idx, pos in enumerate(positions, 1):
        target = out_dir / f'{prefix}_{idx:02d}_{pos:.2f}s.jpg'
        result = subprocess.run(
            [ffmpeg, '-hide_banner', '-loglevel', 'error', '-y',
             '-ss', f'{pos:.3f}', '-i', str(source_path),
             '-frames:v', '1', '-vf', 'scale=768:768:force_original_aspect_ratio=decrease',
             '-q:v', '4', str(target)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False, timeout=60,
            creationflags=_creation_flags(),
        )
        if result.returncode == 0 and target.is_file() and target.stat().st_size > 0:
            extracted.append((pos, target))
    if not extracted:
        raise AgentError(f'无法从媒体文件提取采样画面：{source_path.name}')
    return extracted


def _stage_media_copy(source_path: Path, dest_path: Path) -> bool:
    """Link or copy media with proper file extension into workspace dir."""
    try:
        os.link(source_path, dest_path)
        return True
    except OSError:
        try:
            shutil.copy2(source_path, dest_path)
            return True
        except OSError:
            return False


def _run_codex(*, binary: str, prompt: str, work_dir: Path,
               images: list[Path] | None = None,
               output_schema: Path | None = None,
               model: str = '', timeout: int = 300) -> str:
    out_file = work_dir / 'codex_output.txt'
    cmd = [
        binary, 'exec',
        '--skip-git-repo-check',
        '--ephemeral',
        '-s', 'read-only',
        '-C', str(work_dir),
        '-o', str(out_file),
    ]
    if model and model.strip():
        cmd += ['-m', model.strip()]
    if output_schema is not None:
        cmd += ['--output-schema', str(output_schema)]
    for image in (images or []):
        if image.is_file():
            cmd += ['-i', str(image)]
    cmd.append('-')

    env = os.environ.copy()
    env['PYTHONUTF8'] = '1'
    try:
        proc = subprocess.run(
            cmd,
            input=prompt.encode('utf-8'),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            cwd=str(work_dir),
            env=env,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError:
        raise AgentError('未找到 Codex CLI 可执行程序，请检查 Codex 安装或设置中的路径。') from None
    except subprocess.TimeoutExpired:
        raise AgentError('Codex 分析超时（超过 5 分钟），请重试或更换较短参考视频。') from None
    except OSError as exc:
        raise AgentError(f'启动 Codex CLI 失败：{exc}') from None

    text = ''
    if out_file.is_file():
        text = out_file.read_text(encoding='utf-8', errors='replace').strip()
    if not text:
        text = proc.stdout.decode('utf-8', errors='replace').strip()
    if proc.returncode != 0 and not text:
        err = proc.stderr.decode('utf-8', errors='replace').strip()[-600:]
        raise AgentError(f'Codex CLI 执行失败（退出码 {proc.returncode}）：{err or "请检查 Codex 登录状态"}')
    if not text:
        raise AgentError('Codex CLI 未返回任何内容。')
    return text


def _run_antigravity(*, binary: str, prompt: str, work_dir: Path,
                     output_schema: Path | None = None,
                     model: str = '', timeout: int = 300) -> str:
    prompt_file = work_dir / 'task_prompt.txt'
    prompt_file.write_text(prompt, encoding='utf-8')

    output_format = 'json' if output_schema is not None else 'text'
    cmd = [
        binary,
        '--output-format', output_format,
        '--dangerously-skip-permissions',
        '--disable-slash-commands',
        '--print-timeout', f'{timeout}s',
        '--add-dir', str(work_dir),
    ]
    if model and model.strip():
        cmd += ['--model', model.strip()]
    if output_schema is not None:
        cmd += ['--json-schema', str(output_schema)]

    short_instruction = (
        f'请使用文件读取工具读取 {prompt_file.as_posix()} 中的完整任务说明，'
        f'并查看 {work_dir.as_posix()} 目录下的参考视频或抽帧图片完成分析。'
        '不要输出寒暄、解释过程或额外前缀，只输出最终要求的文本或严格 JSON。'
    )
    cmd.append(f'--print={short_instruction}')

    env = os.environ.copy()
    env['PYTHONUTF8'] = '1'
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
        raise AgentError('未找到 Antigravity CLI (agy)，请确认已安装或在设置中指定路径。') from None
    except subprocess.TimeoutExpired:
        raise AgentError('Antigravity CLI 执行超时（超过 5 分钟），请重试。') from None
    except OSError as exc:
        raise AgentError(f'启动 Antigravity CLI 失败：{exc}') from None

    text = proc.stdout.decode('utf-8', errors='replace').strip()
    if proc.returncode != 0 and not text:
        err = proc.stderr.decode('utf-8', errors='replace').strip()[-600:]
        hint = '（首次使用请先在终端运行 agy 完成账号登录）' if re.search(r'auth|login|sign|cred', err, re.I) else ''
        raise AgentError(f'Antigravity CLI 执行失败（退出码 {proc.returncode}）：{err or "未知错误"}{hint}')
    if not text:
        err = proc.stderr.decode('utf-8', errors='replace').strip()[-400:]
        raise AgentError(f'Antigravity CLI 未返回内容。{err}')
    if output_schema is not None:
        try:
            envelope = json.loads(text)
            if isinstance(envelope, dict):
                if isinstance(envelope.get('structured_output'), dict):
                    return json.dumps(envelope['structured_output'], ensure_ascii=False)
                if isinstance(envelope.get('response'), str) and envelope['response'].strip():
                    return envelope['response'].strip()
                if envelope.get('error'):
                    raise AgentError(f'Antigravity CLI 返回错误：{envelope["error"]}')
        except ValueError:
            pass
    return text


def _strip_code_fences(text: str) -> str:
    cleaned = text.strip()
    fenced = re.match(r'^```(?:json|text|markdown)?\s*\n(.*?)\n```\s*$', cleaned, flags=re.S | re.I)
    if fenced:
        return fenced.group(1).strip()
    return cleaned


def _extract_json_object(text: str) -> dict:
    cleaned = _strip_code_fences(text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    first = cleaned.find('{')
    last = cleaned.rfind('}')
    if first != -1 and last > first:
        try:
            parsed = json.loads(cleaned[first:last + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    raise AgentError('本地 Agent 返回的剪辑方案不是有效的 JSON 格式，请重试。')


def generate_editing_script(
    *,
    agent: str,
    reference_video_path: Path,
    reference_meta: dict,
    source_metas: list[dict],
    ffmpeg: str,
    prompt_template: str = '',
    codex_path: str = '',
    antigravity_path: str = '',
    agent_model: str = '',
    audio_analysis: dict | None = None,
    cache_root: Path | None = None,
) -> str:
    """Invoke Codex or Antigravity CLI to analyze the reference video and output an editing script."""
    selected = (agent or 'codex').strip().lower()
    if selected not in ('codex', 'antigravity'):
        raise AgentError(f'不支持的脚本生成 Agent：{agent}')

    binary = (discover_codex_binary(codex_path) if selected == 'codex'
              else discover_antigravity_binary(antigravity_path))
    if not binary:
        name = 'Codex CLI (codex.exe)' if selected == 'codex' else 'Antigravity CLI (agy.exe)'
        raise AgentError(f'未检测到 {name}，请先安装或在「⚙ AI 设置」中填写可执行文件路径。')

    rea_data = analyze_with_rea_video(
        reference_video_path=reference_video_path,
        reference_meta=reference_meta,
        ffmpeg=ffmpeg,
        cache_root=cache_root,
    )

    template = (prompt_template or '').strip() or DEFAULT_SCRIPT_PROMPT_TEMPLATE
    with tempfile.TemporaryDirectory(prefix='vf-script-agent-') as temp:
        work_dir = Path(temp)
        ref_frames = extract_frames(
            reference_video_path, 'video', float(reference_meta.get('duration') or 5.0),
            ffmpeg, work_dir, 'ref', count=8,
        )

        ref_staged_name = ''
        if selected == 'antigravity':
            ext = Path(reference_meta.get('name') or 'reference.mp4').suffix or '.mp4'
            if reference_video_path.stat().st_size <= 80 * 1024 * 1024:
                staged = work_dir / f'reference_video{ext}'
                if _stage_media_copy(reference_video_path, staged):
                    ref_staged_name = staged.name

        source_lines = []
        for idx, src in enumerate(source_metas, 1):
            w = src.get('display_width') or src.get('width') or '?'
            h = src.get('display_height') or src.get('height') or '?'
            source_lines.append(
                f'{idx}. {src.get("name", "素材")}（类型：{src.get("type", "video")}，'
                f'时长：{float(src.get("duration") or 0):.2f} 秒，尺寸：{w}x{h}）'
            )

        ref_w = reference_meta.get('display_width') or reference_meta.get('width') or '?'
        ref_h = reference_meta.get('display_height') or reference_meta.get('height') or '?'
        frame_desc = '\n'.join(f'- {p.name}（参考视频 {pos:.2f} 秒处画面）' for pos, p in ref_frames)

        extra_images: list[Path] = []
        context_blocks = [
            template,
            '',
            '=== 参考视频信息 ===',
            f'- 文件名：{reference_meta.get("name", "reference.mp4")}',
            f'- 时长：{float(reference_meta.get("duration") or 0):.2f} 秒',
            f'- 分辨率：{ref_w}x{ref_h}',
            f'- 是否含音轨：{"是" if reference_meta.get("has_audio") else "否"}',
            '已抽取的参考视频关键帧：',
            frame_desc,
        ]
        if ref_staged_name:
            context_blocks.append(f'- 完整参考视频文件也位于当前目录：{ref_staged_name}（可直接读取查看画面与音轨）')
        context_blocks.extend(_format_rea_video_context(rea_data, work_dir, extra_images))
        if audio_analysis:
            context_blocks.extend([
                '',
                '=== 参考视频音频分析结果 ===',
                json.dumps(audio_analysis, ensure_ascii=False, indent=2),
            ])
        context_blocks.extend([
            '',
            f'=== 待剪辑原始素材信息（共 {len(source_metas)} 条，'
            + ('需将多条素材混剪为 1 条视频' if len(source_metas) > 1 else '仅剪辑这 1 条素材')
            + '）===',
            '\n'.join(source_lines) if source_lines else '（暂无原始素材明细）',
            '',
            '请直接输出最终的剪辑脚本正文，总字数控制在 2500 字以内，不要包含与脚本无关的客套话。',
        ])
        full_prompt = '\n'.join(context_blocks)

        if selected == 'codex':
            output = _run_codex(
                binary=binary,
                prompt=full_prompt,
                work_dir=work_dir,
                images=[*extra_images, *(p for _, p in ref_frames)],
                model=agent_model,
            )
        else:
            output = _run_antigravity(
                binary=binary,
                prompt=full_prompt,
                work_dir=work_dir,
                model=agent_model,
            )

    cleaned = _strip_code_fences(output).strip()
    if not cleaned:
        raise AgentError('Agent 生成的剪辑脚本为空，请重试。')
    return cleaned[:11500]


def _complete_mix_plan_schema() -> dict:
    return {
        'type': 'object',
        'additionalProperties': False,
        'required': ['explanation', 'clips', 'audio_script'],
        'properties': {
            'explanation': {'type': 'string'},
            'clips': {
                'type': 'array',
                'minItems': 1,
                'maxItems': 100,
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['candidate_index', 'id', 'start', 'end', 'speed'],
                    'properties': {
                        'candidate_index': {'type': 'integer', 'minimum': 0},
                        'id': {'type': 'string'},
                        'start': {'type': 'number', 'minimum': 0},
                        'end': {'type': 'number', 'minimum': 0.05},
                        'speed': {'type': 'number', 'minimum': 0.25, 'maximum': 4.0},
                    },
                },
            },
            'audio_script': {
                'type': 'object',
                'additionalProperties': False,
                'required': [
                    'requested_speech_locale',
                    'requested_subtitle_locale',
                    'requested_music_style',
                    'speech_locale',
                    'subtitle_locale',
                    'music_style',
                    'voice_style',
                    'cues',
                ],
                'properties': {
                    'requested_speech_locale': {'type': ['string', 'null']},
                    'requested_subtitle_locale': {'type': ['string', 'null']},
                    'requested_music_style': {'type': ['string', 'null']},
                    'speech_locale': {'type': 'string'},
                    'subtitle_locale': {'type': 'string'},
                    'music_style': {'type': 'string'},
                    'voice_style': {'type': 'string'},
                    'cues': {
                        'type': 'array',
                        'minItems': 1,
                        'maxItems': 16,
                        'items': {
                            'type': 'object',
                            'additionalProperties': False,
                            'required': ['speech', 'subtitle'],
                            'properties': {
                                'speech': {'type': 'string'},
                                'subtitle': {'type': 'string'},
                            },
                        },
                    },
                },
            },
        },
    }


def _video_only_plan_schema() -> dict:
    return {
        'type': 'object',
        'additionalProperties': False,
        'required': ['explanation', 'clips', 'text_clips', 'music_style'],
        'properties': {
            'explanation': {'type': 'string'},
            'music_style': {'type': ['string', 'null']},
            'clips': {
                'type': 'array',
                'minItems': 1,
                'maxItems': 100,
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['candidate_index', 'id', 'start', 'end', 'speed'],
                    'properties': {
                        'candidate_index': {'type': 'integer', 'minimum': 0},
                        'id': {'type': 'string'},
                        'start': {'type': 'number', 'minimum': 0},
                        'end': {'type': 'number', 'minimum': 0.05},
                        'speed': {'type': 'number', 'minimum': 0.25, 'maximum': 4.0},
                    },
                },
            },
            'text_clips': {
                'type': 'array',
                'maxItems': 50,
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['text', 'start', 'end'],
                    'properties': {
                        'text': {'type': 'string'},
                        'start': {'type': 'number', 'minimum': 0},
                        'end': {'type': 'number', 'minimum': 0.05},
                    },
                },
            },
        },
    }


def plan_mix_with_agent(
    *,
    agent: str,
    system_prompt: str,
    plan_input: dict,
    clips: list[dict],
    media_lookup,
    media_dir: Path,
    reference_video_id: str | None,
    reference: dict | None,
    ffmpeg: str,
    full_mix: bool,
    codex_path: str = '',
    antigravity_path: str = '',
    agent_model: str = '',
    include_audio_script: bool = True,
    cache_root: Path | None = None,
) -> dict:
    """Use Codex or Antigravity CLI to generate the structured VideoFusion editing plan JSON."""
    selected = (agent or 'codex').strip().lower()
    if selected not in ('codex', 'antigravity'):
        raise AgentError(f'不支持的本地剪辑 Agent：{agent}')

    binary = (discover_codex_binary(codex_path) if selected == 'codex'
              else discover_antigravity_binary(antigravity_path))
    if not binary:
        name = 'Codex CLI (codex.exe)' if selected == 'codex' else 'Antigravity CLI (agy.exe)'
        raise AgentError(f'未检测到 {name}，请先安装或在「⚙ AI 设置」中配置路径。')

    rea_data = None
    if reference_video_id and reference:
        rea_data = analyze_with_rea_video(
            reference_video_path=media_dir / reference_video_id,
            reference_meta=reference,
            ffmpeg=ffmpeg,
            cache_root=cache_root,
        )

    with tempfile.TemporaryDirectory(prefix='vf-plan-agent-') as temp:
        work_dir = Path(temp)
        schema_path = work_dir / 'plan_schema.json'
        schema = _complete_mix_plan_schema() if (full_mix and include_audio_script) else _video_only_plan_schema()
        schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding='utf-8')

        image_paths: list[Path] = []
        image_notes: list[str] = []

        # Sample source clips (up to 6 clips, 2 frames each -> max 12 source frames)
        for idx, clip in enumerate(clips[:6]):
            item = media_lookup(clip['id'])
            frames_per_clip = 1 if item.get('type') == 'image' else 2
            extracted = extract_frames(
                media_dir / clip['id'], item.get('type', 'video'),
                float(item.get('duration') or 5.0), ffmpeg, work_dir,
                f'cand{idx}', count=frames_per_clip,
                start=float(clip.get('start', 0)), end=float(clip.get('end', item.get('duration', 5.0))),
            )
            for pos, path in extracted:
                image_paths.append(path)
                image_notes.append(
                    f'- {path.name}：候选片段 candidate_index={idx} (id={clip["id"]}, name={item["name"]}) '
                    f'在 {pos:.2f} 秒处的采样画面'
                )

        ref_staged_name = ''
        if reference_video_id and reference:
            ref_path = media_dir / reference_video_id
            ref_frames = extract_frames(
                ref_path, 'video', float(reference.get('duration') or 5.0),
                ffmpeg, work_dir, 'ref', count=4,
            )
            for pos, path in ref_frames:
                image_paths.append(path)
                image_notes.append(
                    f'- {path.name}：参考视频 {reference["name"]} 在 {pos:.2f} 秒处的采样画面（仅作节奏和风格参考，禁止剪入成片）'
                )
            if selected == 'antigravity' and ref_path.is_file() and ref_path.stat().st_size <= 80 * 1024 * 1024:
                ext = Path(reference.get('name') or 'reference.mp4').suffix or '.mp4'
                staged = work_dir / f'reference_video{ext}'
                if _stage_media_copy(ref_path, staged):
                    ref_staged_name = staged.name

        rea_blocks = _format_rea_video_context(rea_data, work_dir, image_paths)
        prompt_parts = [
            system_prompt,
            '',
            '=== 输入元数据（JSON）===',
            json.dumps(plan_input, ensure_ascii=False, indent=2),
            '',
            '=== 采样画面清单 ===',
            '\n'.join(image_notes),
        ]
        if ref_staged_name:
            prompt_parts.append(f'- 完整参考视频文件位于当前目录：{ref_staged_name}（仅用于参考节奏/风格/声音，不可作为成片素材）')
        prompt_parts.extend(rea_blocks)
        prompt_parts.extend([
            '',
            '请严格只输出符合 plan_schema.json 的单个 JSON 对象，不要输出任何额外说明或 Markdown 代码块。',
        ])
        full_prompt = '\n'.join(prompt_parts)

        if selected == 'codex':
            raw = _run_codex(
                binary=binary,
                prompt=full_prompt,
                work_dir=work_dir,
                images=image_paths,
                output_schema=schema_path,
                model=agent_model,
            )
        else:
            raw = _run_antigravity(
                binary=binary,
                prompt=full_prompt,
                work_dir=work_dir,
                output_schema=schema_path,
                model=agent_model,
            )

    return _extract_json_object(raw)
