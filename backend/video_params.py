from __future__ import annotations

import asyncio
import mimetypes
import re
import time
from pathlib import Path

import httpx

from .db import get_conn

UPLOAD_CACHE_TTL_SECONDS = 11 * 3600  # NBlol keeps uploaded references for 12h
TRANSIENT_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
GATEWAY_ONLY_CODES = {429, 502, 503, 504, 520, 521, 522, 523, 524}


def format_http_error(prefix: str, status_code: int, body_text: str) -> str:
    """Turn raw (possibly Cloudflare HTML) error bodies into a short readable message."""
    body = body_text or ""
    low = body.lower()
    if "<!doctype html" in low or "<html" in low:
        m = re.search(r"<title>(.*?)</title>", body, re.I | re.S)
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""
        return f"{prefix}（云端网关暂时波动 HTTP {status_code}{' · ' + title if title else ''}）"
    clean = re.sub(r"\s+", " ", body).strip()
    return f"{prefix} ({status_code}): {clean[:240]}"


async def request_with_retry(
    method: str,
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    max_attempts: int = 4,
    backoff: tuple[float, ...] = (2.0, 5.0, 10.0),
    retry_statuses: set[int] | None = None,
    **kwargs,
) -> httpx.Response:
    """HTTP request with retry on transient gateway errors; retries use a fresh socket."""
    statuses = TRANSIENT_HTTP_CODES if retry_statuses is None else retry_statuses
    is_mock = isinstance(getattr(client, "_transport", None), httpx.MockTransport)
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        wait = backoff[min(attempt - 1, len(backoff) - 1)]
        try:
            if client is not None and (is_mock or attempt == 1):
                resp = await client.request(method, url, **kwargs)
            else:
                async with httpx.AsyncClient(limits=httpx.Limits(max_keepalive_connections=0)) as fresh:
                    resp = await fresh.request(method, url, **kwargs)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_exc = exc
            if attempt < max_attempts:
                await asyncio.sleep(wait)
                continue
            raise RuntimeError(f"网络请求异常（已重试 {max_attempts} 次）：{exc}") from exc
        if resp.status_code in statuses and attempt < max_attempts:
            await asyncio.sleep(wait)
            continue
        return resp
    raise RuntimeError(f"网络请求异常：{last_exc}")


def normalize_video_params(
    model: str, resolution: str, duration: int | float, has_av_ref: bool = False
) -> tuple[str, str, int]:
    """Clamp resolution / duration to what the chosen NBlol model accepts."""
    m = (model or "").strip()
    if m.lower().replace(" ", "") == "seedance2.6flash":
        m = "seedance 2.6 flash"
    res = (resolution or "720p").strip().lower()
    try:
        dur = int(round(float(duration)))
    except Exception:
        dur = 5
    low = m.lower()
    if low.startswith("seedance 2.6"):
        if res not in ("720p", "1080p", "4k"):
            res = "720p"
        dur = max(5 if has_av_ref else 4, min(30, dur))
    elif low == "seedance 2.5":
        if res not in ("480p", "720p"):
            res = "720p"
        dur = max(10, min(30, dur))
    return m, res, dur


async def upload_asset_cached(
    client: httpx.AsyncClient,
    *,
    base: str,
    api_key: str,
    model: str,
    file_path: Path,
    kind: str = "image",
    content_type: str = "",
) -> str:
    """PUT a file to NBlol /v1/studio/upload, reusing a cached mas_... reference for 11 hours."""
    st = file_path.stat()
    cache_key = f"{model}|{kind}|{file_path.resolve()}|{int(st.st_mtime)}|{st.st_size}"
    now = time.time()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT reference, uploaded_at FROM upload_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
    if row and now - float(row["uploaded_at"]) < UPLOAD_CACHE_TTL_SECONDS:
        return str(row["reference"])

    ctype = content_type or mimetypes.guess_type(file_path.name)[0] or "image/jpeg"
    r = await request_with_retry(
        "PUT",
        f"{base.rstrip('/')}/v1/studio/upload",
        client=client,
        params={"model": model, "kind": kind, "name": file_path.name},
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": ctype},
        content=file_path.read_bytes(),
        timeout=120.0,
    )
    if r.status_code >= 400:
        raise RuntimeError(format_http_error("上传素材失败", r.status_code, r.text))
    data = r.json()
    reference = data.get("reference") or data.get("asset_id") or (data.get("data") or {}).get("reference")
    if not reference:
        raise RuntimeError(f"上传素材未返回 reference：{data}")
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO upload_cache (cache_key, file_path, model, reference, uploaded_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (cache_key, str(file_path), model, str(reference), now),
        )
    return str(reference)
