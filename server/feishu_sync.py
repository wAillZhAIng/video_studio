"""Feishu Wiki/Bitable sync client for VideoFusion Studio."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

FEISHU_API_BASE = 'https://open.feishu.cn/open-apis'
DEFAULT_FEISHU_TABLE_URL = ''
ALLOWED_FEISHU_HOST_SUFFIXES = ('.feishu.cn', '.larksuite.com', '.feishu.net', '.larkoffice.com')
ALLOWED_FEISHU_EXACT_HOSTS = {'feishu.cn', 'larksuite.com', 'open.feishu.cn', 'open.larksuite.com'}
DEFAULT_FIELD_NAMES = {
    'created_time': '上传时间',
    'reference_video': '参考视频',
    'source_media': '原始素材',
    'script': '剪辑脚本',
    'is_edited': '是否已剪辑',
}
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024


class FeishuError(ValueError):
    """User-facing error from Feishu API or sync workflow."""


def _is_allowed_feishu_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.lower().strip('.')
    return host in ALLOWED_FEISHU_EXACT_HOSTS or any(
        host.endswith(suffix) for suffix in ALLOWED_FEISHU_HOST_SUFFIXES
    )


def parse_feishu_table_url(url: str) -> dict:
    """Parse a Feishu Wiki-embedded Bitable URL or standalone Bitable URL."""
    if not isinstance(url, str) or not url.strip():
        raise FeishuError('请填写飞书多维表格链接。')
    cleaned = url.strip()
    if len(cleaned) > 2048:
        raise FeishuError('飞书多维表格链接过长。')
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme != 'https' or not _is_allowed_feishu_host(parsed.hostname):
        raise FeishuError('飞书链接必须使用 HTTPS 且为飞书/Lark 官方域名。')

    query = urllib.parse.parse_qs(parsed.query)
    table_id = (query.get('table') or [''])[0].strip() or None
    view_id = (query.get('view') or [''])[0].strip() or None

    wiki_match = re.search(r'/wiki/([A-Za-z0-9_-]+)', parsed.path)
    base_match = re.search(r'/base/([A-Za-z0-9_-]+)', parsed.path)
    if wiki_match:
        return {'kind': 'wiki', 'token': wiki_match.group(1), 'table_id': table_id, 'view_id': view_id}
    if base_match:
        return {'kind': 'base', 'token': base_match.group(1), 'table_id': table_id, 'view_id': view_id}
    raise FeishuError('无法从链接识别飞书知识库(/wiki/...)或多维表格(/base/...)标识。')


def extract_text_value(value) -> str:
    """Extract plain text from a Feishu Bitable text cell value."""
    if value is None:
        return ''
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get('text') or item.get('name') or ''
                if isinstance(text, str):
                    parts.append(text)
        return ''.join(parts).strip()
    if isinstance(value, dict):
        text = value.get('text')
        if isinstance(text, str):
            return text.strip()
    return str(value).strip()


def extract_checkbox_value(value) -> bool:
    """Interpret a Feishu Bitable checkbox cell value."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {'true', '1', 'yes', 'y', '是', '已剪辑'}
    return False


def extract_attachments(value) -> list[dict]:
    """Normalize Feishu Bitable attachment cell value into a list of valid items."""
    if not isinstance(value, list):
        return []
    result = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        file_token = entry.get('file_token')
        if not isinstance(file_token, str) or not file_token.strip():
            continue
        result.append({
            'file_token': file_token.strip(),
            'name': str(entry.get('name') or f'{file_token.strip()}.mp4').strip(),
            'size': int(entry.get('size') or 0) if str(entry.get('size') or '').isdigit() else 0,
            'type': str(entry.get('type') or '').strip(),
            'url': str(entry.get('url') or '').strip(),
            'tmp_url': str(entry.get('tmp_url') or '').strip(),
        })
    return result


def format_created_time(value) -> str:
    """Convert Feishu created-time field (ms epoch or string) to readable stamp."""
    if value is None or value == '':
        return ''
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
            ts = float(value)
            if ts > 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts).strftime('%Y%m%d_%H%M')
    except (ValueError, OSError, OverflowError):
        pass
    text = extract_text_value(value)
    digits = re.sub(r'[^\d]', '', text)
    if len(digits) >= 12:
        return f'{digits[:8]}_{digits[8:12]}'
    return text[:20]


def resolve_field_map(fields: list[dict]) -> dict[str, str]:
    """Map logical column roles to actual Feishu Bitable field names."""
    if not isinstance(fields, list) or not fields:
        raise FeishuError('飞书多维表格中未找到任何列字段。')

    valid_fields = [f for f in fields if isinstance(f, dict) and isinstance(f.get('field_name'), str)]
    by_name = {f['field_name'].strip(): f for f in valid_fields}

    def pick(role: str, exact_names: tuple[str, ...], keywords: tuple[str, ...],
             preferred_types: tuple[int, ...], fallback_index: int) -> str:
        for candidate in exact_names:
            if candidate in by_name:
                return by_name[candidate]['field_name']
        for f in valid_fields:
            name = f['field_name'].strip()
            if any(k in name for k in keywords):
                if not preferred_types or f.get('type') in preferred_types:
                    return f['field_name']
        for f in valid_fields:
            name = f['field_name'].strip()
            if any(k in name for k in keywords):
                return f['field_name']
        if 0 <= fallback_index < len(valid_fields):
            fallback = valid_fields[fallback_index]
            if not preferred_types or fallback.get('type') in preferred_types:
                return fallback['field_name']
        # Try by preferred type alone if fallback index didn't match type
        if preferred_types:
            typed = [f['field_name'] for f in valid_fields if f.get('type') in preferred_types]
            if role == 'reference_video' and len(typed) >= 1:
                return typed[0]
            if role == 'source_media' and len(typed) >= 2:
                return typed[1]
            if role in ('created_time', 'is_edited') and len(typed) >= 1:
                return typed[0]
        if 0 <= fallback_index < len(valid_fields):
            return valid_fields[fallback_index]['field_name']
        raise FeishuError(f'飞书表格缺少必需列：{DEFAULT_FIELD_NAMES[role]}。')

    return {
        'created_time': pick('created_time', ('上传时间', '创建时间'), ('上传时间', '创建时间', '时间'), (1001, 5), 0),
        'reference_video': pick('reference_video', ('参考视频',), ('参考',), (17,), 1),
        'source_media': pick('source_media', ('原始素材', '素材'), ('原始', '素材'), (17,), 2),
        'script': pick('script', ('剪辑脚本', '脚本', '提示词'), ('脚本', '提示词', '要求'), (1,), 3),
        'is_edited': pick('is_edited', ('是否已剪辑', '已剪辑'), ('已剪辑', '剪辑状态', '完成'), (7,), 4),
    }


def build_folder_name(created_value, source_attachments: list[dict], record_id: str) -> str:
    """Create a readable, filesystem-safe task folder name from Feishu row data."""
    stamp = format_created_time(created_value) or datetime.now().strftime('%Y%m%d_%H%M')
    first_name = ''
    if source_attachments:
        stem = Path(source_attachments[0].get('name', '')).stem
        first_name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', '_', stem).strip(' ._')[:40]
    suffix = f'_{len(source_attachments)}素材' if len(source_attachments) > 1 else ''
    short_id = re.sub(r'[^A-Za-z0-9]', '', str(record_id or ''))[-6:] or 'task'
    parts = [part for part in (stamp, first_name or short_id) if part]
    name = '_'.join(parts) + suffix
    return name[:120]


def _extract_extra_from_attachment_url(raw_url: str) -> str | None:
    if not raw_url:
        return None
    try:
        parsed = urllib.parse.urlsplit(raw_url)
        extra = (urllib.parse.parse_qs(parsed.query).get('extra') or [''])[0].strip()
        return extra or None
    except ValueError:
        return None


def _friendly_feishu_api_error(code, msg: str, action: str) -> str:
    code_str = str(code)
    hint = ''
    if code_str in {'99991663', '99991668', '99991661', '10003', '10014'}:
        hint = '（请检查飞书 App ID / App Secret 是否正确）'
    elif code_str in {'99991672', '91403', '1254302', '131006'}:
        hint = '（应用权限不足，请确认已开通 wiki:wiki:readonly、bitable:app、drive:drive:readonly 并给该表格授权可编辑）'
    elif code_str in {'131005', '1254040', '1254041'}:
        hint = '（未找到目标知识库或数据表，请检查链接并确认已将应用添加到该文档）'
    safe_msg = str(msg or '')[:180]
    return f'飞书{action}失败（错误码 {code_str}：{safe_msg}）{hint}'


class FeishuClient:
    """Minimal stdlib-only Feishu Open API client for Bitable sync."""

    def __init__(self, app_id: str, app_secret: str, timeout: int = 30):
        self.app_id = (app_id or '').strip()
        self.app_secret = (app_secret or '').strip()
        self.timeout = timeout
        self._token: str | None = None
        self._token_expire_at: float = 0.0
        if not self.app_id or not self.app_secret:
            raise FeishuError('请先在 AI 设置中填写飞书 App ID 和 App Secret。')

    def _request_json(self, method: str, path: str, *, payload: dict | None = None,
                      query: dict | None = None, auth: bool = True, action: str = '请求') -> dict:
        url = FEISHU_API_BASE + path
        if query:
            clean_query = {k: v for k, v in query.items() if v is not None and v != ''}
            if clean_query:
                url += '?' + urllib.parse.urlencode(clean_query, doseq=True)
        headers = {'Accept': 'application/json'}
        data = None
        if auth:
            headers['Authorization'] = 'Bearer ' + self.get_tenant_access_token()
        if payload is not None:
            headers['Content-Type'] = 'application/json; charset=utf-8'
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(16 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            body = ''
            try:
                body = exc.read(4096).decode('utf-8', 'replace')
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get('code') is not None:
                    raise FeishuError(_friendly_feishu_api_error(
                        parsed.get('code'), parsed.get('msg', ''), action)) from None
            except FeishuError:
                raise
            except (ValueError, OSError):
                pass
            raise FeishuError(f'飞书{action}返回 HTTP {exc.code}，请检查应用权限与网络。') from None
        except urllib.error.URLError as exc:
            raise FeishuError(f'无法连接飞书开放平台（{exc.reason}），请检查网络。') from None
        except (TimeoutError, OSError) as exc:
            raise FeishuError(f'连接飞书超时或失败（{exc}）。') from None

        try:
            result = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise FeishuError(f'飞书{action}返回了无效的 JSON 数据。') from None
        if not isinstance(result, dict):
            raise FeishuError(f'飞书{action}响应格式异常。')
        if result.get('code', 0) != 0:
            raise FeishuError(_friendly_feishu_api_error(
                result.get('code'), result.get('msg', ''), action))
        return result

    def get_tenant_access_token(self) -> str:
        now = time.monotonic()
        if self._token and now < self._token_expire_at:
            return self._token
        result = self._request_json(
            'POST',
            '/auth/v3/tenant_access_token/internal',
            payload={'app_id': self.app_id, 'app_secret': self.app_secret},
            auth=False,
            action='获取访问令牌',
        )
        token = result.get('tenant_access_token')
        if not isinstance(token, str) or not token.strip():
            raise FeishuError('飞书未返回有效的 tenant_access_token。')
        expire = int(result.get('expire') or 7200)
        self._token = token.strip()
        self._token_expire_at = now + max(60, expire - 120)
        return self._token

    def resolve_bitable_target(self, table_url: str) -> dict:
        parsed = parse_feishu_table_url(table_url)
        title = ''
        if parsed['kind'] == 'wiki':
            result = self._request_json(
                'GET',
                '/wiki/v2/spaces/get_node',
                query={'token': parsed['token']},
                action='解析知识库节点',
            )
            node = (result.get('data') or {}).get('node') or {}
            obj_type = node.get('obj_type')
            app_token = node.get('obj_token')
            title = str(node.get('title') or '').strip()
            if obj_type != 'bitable' or not app_token:
                raise FeishuError('该飞书知识库页面不是多维表格（bitable），请确认链接。')
        else:
            app_token = parsed['token']

        table_id = parsed['table_id']
        if not table_id:
            tables_resp = self._request_json(
                'GET',
                f'/bitable/v1/apps/{urllib.parse.quote(app_token, safe="")}/tables',
                query={'page_size': 20},
                action='获取数据表列表',
            )
            items = (tables_resp.get('data') or {}).get('items') or []
            if not items or not items[0].get('table_id'):
                raise FeishuError('飞书多维表格中没有可用的数据表。')
            table_id = items[0]['table_id']

        return {
            'app_token': app_token,
            'table_id': table_id,
            'view_id': parsed['view_id'],
            'title': title,
        }

    def list_fields(self, app_token: str, table_id: str) -> list[dict]:
        fields = []
        page_token = None
        while True:
            resp = self._request_json(
                'GET',
                f'/bitable/v1/apps/{urllib.parse.quote(app_token, safe="")}/tables/{urllib.parse.quote(table_id, safe="")}/fields',
                query={'page_size': 100, 'page_token': page_token},
                action='读取表头字段',
            )
            data = resp.get('data') or {}
            fields.extend(data.get('items') or [])
            if not data.get('has_more') or not data.get('page_token'):
                break
            page_token = data['page_token']
        return fields

    def list_records(self, app_token: str, table_id: str, view_id: str | None = None) -> list[dict]:
        records = []
        page_token = None
        while True:
            resp = self._request_json(
                'GET',
                f'/bitable/v1/apps/{urllib.parse.quote(app_token, safe="")}/tables/{urllib.parse.quote(table_id, safe="")}/records',
                query={'page_size': 500, 'page_token': page_token, 'view_id': view_id},
                action='读取多维表格记录',
            )
            data = resp.get('data') or {}
            records.extend(data.get('items') or [])
            if not data.get('has_more') or not data.get('page_token'):
                break
            page_token = data['page_token']
        return records

    def update_record(self, app_token: str, table_id: str, record_id: str, fields: dict) -> dict:
        resp = self._request_json(
            'PUT',
            (f'/bitable/v1/apps/{urllib.parse.quote(app_token, safe="")}'
             f'/tables/{urllib.parse.quote(table_id, safe="")}'
             f'/records/{urllib.parse.quote(record_id, safe="")}'),
            payload={'fields': fields},
            action='更新飞书记录',
        )
        return resp.get('data') or {}

    def _get_tmp_download_url(self, file_token: str, extra: str | None = None) -> str | None:
        query = {'file_tokens': [file_token]}
        if extra:
            query['extra'] = extra
        try:
            resp = self._request_json(
                'GET',
                '/drive/v1/medias/batch_get_tmp_download_url',
                query=query,
                action='获取附件临时下载链接',
            )
            items = (resp.get('data') or {}).get('tmp_download_urls') or []
            if items and isinstance(items[0].get('tmp_download_url'), str):
                return items[0]['tmp_download_url']
        except FeishuError:
            return None
        return None

    def download_attachment(self, attachment: dict, dest_path: Path,
                            *, app_token: str | None = None, table_id: str | None = None) -> tuple[str, int]:
        """Stream a Feishu Bitable attachment to disk and return (sha256, bytes_written)."""
        file_token = attachment['file_token']
        extra = _extract_extra_from_attachment_url(attachment.get('url', ''))
        if not extra and table_id:
            extra = json.dumps({'bitablePerm': {'tableId': table_id}}, separators=(',', ':'))

        candidates: list[tuple[str, dict[str, str]]] = []
        tmp_url = self._get_tmp_download_url(file_token, extra)
        if tmp_url:
            candidates.append((tmp_url, {}))

        token = self.get_tenant_access_token()
        direct_query = urllib.parse.urlencode({'extra': extra}) if extra else ''
        direct_url = (
            f'{FEISHU_API_BASE}/drive/v1/medias/{urllib.parse.quote(file_token, safe="")}/download'
            + (f'?{direct_query}' if direct_query else '')
        )
        candidates.append((direct_url, {'Authorization': 'Bearer ' + token}))

        if attachment.get('url') and attachment['url'].startswith('https://'):
            candidates.append((attachment['url'], {'Authorization': 'Bearer ' + token}))

        last_error = None
        for url, headers in candidates:
            req = urllib.request.Request(url, headers=headers, method='GET')
            try:
                with urllib.request.urlopen(req, timeout=max(self.timeout, 120)) as resp:
                    digest = hashlib.sha256()
                    written = 0
                    with dest_path.open('wb') as out:
                        while True:
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > MAX_DOWNLOAD_BYTES:
                                raise FeishuError(f'附件「{attachment.get("name", file_token)}」超过 2 GB 限制。')
                            out.write(chunk)
                            digest.update(chunk)
                    if written == 0:
                        raise FeishuError(f'附件「{attachment.get("name", file_token)}」下载内容为空。')
                    return digest.hexdigest(), written
            except FeishuError:
                dest_path.unlink(missing_ok=True)
                raise
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
                dest_path.unlink(missing_ok=True)
                last_error = exc
                continue
        raise FeishuError(f'下载飞书附件「{attachment.get("name", file_token)}」失败：{last_error}')

    def test_connection(self, table_url: str) -> dict:
        """Verify credentials, Wiki/Bitable access, field mapping, and pending row count."""
        target = self.resolve_bitable_target(table_url)
        fields = self.list_fields(target['app_token'], target['table_id'])
        field_map = resolve_field_map(fields)
        records = self.list_records(target['app_token'], target['table_id'], target.get('view_id'))
        pending = 0
        for rec in records:
            row = rec.get('fields') or {}
            if not extract_checkbox_value(row.get(field_map['is_edited'])):
                if extract_attachments(row.get(field_map['source_media'])):
                    pending += 1
        return {
            'ok': True,
            'title': target.get('title') or target['table_id'],
            'app_token': target['app_token'],
            'table_id': target['table_id'],
            'field_map': field_map,
            'total_records': len(records),
            'pending_records': pending,
        }
