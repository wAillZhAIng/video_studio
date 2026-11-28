"""HTTPS transport shared by the configured AI services."""
import errno
import http.client
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request


LOOPBACK = {'127.0.0.1', 'localhost', '::1'}
CONNECTION_ERRORS = (OSError, http.client.HTTPException)
_CONNECT_ERRNOS = {errno.ECONNREFUSED, errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH}
_RETRYABLE_GATEWAY_STATUS = {502, 503, 504}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # An AI request may contain credentials and user media for this origin only.
        return None


def _reason(error):
    return error.reason if isinstance(error, urllib.error.URLError) else error


def _proxy_tunnel_error(reason):
    return isinstance(reason, OSError) and str(reason).startswith('Tunnel connection failed:')


def _connection_failed_before_request(reason):
    return (isinstance(reason, (socket.gaierror, ConnectionRefusedError))
        or isinstance(reason, OSError) and reason.errno in _CONNECT_ERRNOS)


def connection_detail(error):
    """Describe a failure without returning URLs, headers, or raw exception text."""
    reason = _reason(error)
    if isinstance(reason, ssl.SSLError):
        return 'TLS 握手或证书校验失败，请检查系统日期、证书和网络代理'
    if _proxy_tunnel_error(reason):
        return '系统代理无法建立 HTTPS 隧道，请检查代理状态和权限'
    if isinstance(reason, socket.gaierror):
        return '域名解析失败，请检查 AI 服务域名和 DNS 设置'
    if isinstance(reason, TimeoutError):
        return '等待服务响应超时，请检查网络或暂时减少任务素材'
    if isinstance(reason, (http.client.RemoteDisconnected, http.client.IncompleteRead, ConnectionResetError,
            ConnectionAbortedError, BrokenPipeError)):
        return '连接被服务端或网络代理中断，请检查网络稳定性'
    if _connection_failed_before_request(reason):
        return '无法建立网络连接，请检查接口端口和网络代理'
    return '网络请求失败，请检查接口地址和网络代理'


def read(request, *, timeout, limit, retry=False):
    """Read a bounded response. Retry generation only when the caller opts in."""
    url = urllib.parse.urlsplit(request.full_url)
    proxies = {} if url.hostname in LOOPBACK else urllib.request.getproxies()
    proxy_url = proxies.get(url.scheme, '')
    local_proxy = urllib.parse.urlsplit(proxy_url if '://' in proxy_url else '//' + proxy_url).hostname in LOOPBACK
    can_bypass = local_proxy and not urllib.request.proxy_bypass(url.hostname)
    direct = not proxies
    for attempt in range(2):
        proxy = urllib.request.ProxyHandler({} if direct else proxies)
        opener = urllib.request.build_opener(proxy, _NoRedirect())
        # ProxyHandler mutates Request (including tunnel target and proxy headers).
        outgoing = urllib.request.Request(request.full_url, data=request.data,
            headers=dict(request.header_items()), method=request.get_method())
        try:
            with opener.open(outgoing, timeout=timeout) as response:
                return response.read(limit + 1)
        except urllib.error.HTTPError as error:
            if attempt or not retry or error.code not in _RETRYABLE_GATEWAY_STATUS:
                raise
            error.close()
        except CONNECTION_ERRORS as error:
            reason = _reason(error)
            if attempt or isinstance(reason, ssl.SSLError):
                raise
            if _connection_failed_before_request(reason) and can_bypass and not direct:
                direct = True
            elif not retry or not (isinstance(reason, (TimeoutError, ConnectionError,
                    http.client.RemoteDisconnected, http.client.IncompleteRead))
                    or _connection_failed_before_request(reason)):
                raise
        time.sleep(0.5)
