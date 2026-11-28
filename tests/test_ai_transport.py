import io
import ssl
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from server import ai_transport


class AiTransportTests(unittest.TestCase):
    def setUp(self):
        self.request = urllib.request.Request('https://example.test/v1/chat/completions',
            data=b'{}', headers={'Authorization': 'Bearer test-key'})

    def test_falls_back_to_direct_when_proxy_connection_is_refused(self):
        proxies = {'https': 'http://127.0.0.1:10808'}
        with patch.object(urllib.request, 'getproxies', return_value=proxies), \
                patch.object(urllib.request, 'proxy_bypass', return_value=False), \
                patch.object(urllib.request, 'build_opener') as make, patch.object(ai_transport.time, 'sleep'):
            def open_request(request, **_):
                if make.call_count == 1:
                    request.set_proxy('127.0.0.1:10808', 'http')
                    request.add_header('Proxy-Authorization', 'proxy-only')
                    raise urllib.error.URLError(ConnectionRefusedError())
                self.assertEqual(request.host, 'example.test')
                self.assertEqual(request.get_header('Authorization'), 'Bearer test-key')
                self.assertIsNone(request.get_header('Proxy-authorization'))
                return io.BytesIO(b'{}')

            make.return_value.open.side_effect = open_request
            self.assertEqual(ai_transport.read(self.request, timeout=3, limit=10), b'{}')
            self.assertEqual([call.args[0].proxies for call in make.call_args_list], [proxies, {}])

    def test_retries_a_planner_timeout_only_once(self):
        with patch.object(urllib.request, 'build_opener') as make, patch.object(ai_transport.time, 'sleep'):
            make.return_value.open.side_effect = TimeoutError('private debug info')
            with self.assertRaises(TimeoutError) as raised:
                ai_transport.read(self.request, timeout=3, limit=10, retry=True)
            self.assertEqual(make.return_value.open.call_count, 2)
            self.assertIn('超时', ai_transport.connection_detail(raised.exception))
            self.assertNotIn('private', ai_transport.connection_detail(raised.exception))

    def test_authentication_certificate_and_unconfirmed_audio_timeout_are_not_retried(self):
        errors = [urllib.error.HTTPError(self.request.full_url, 401, 'unauthorized', {}, None),
            urllib.error.URLError(ssl.SSLCertVerificationError('invalid certificate')), TimeoutError()]
        for error in errors:
            with self.subTest(error=type(error)), patch.object(urllib.request, 'build_opener') as make:
                make.return_value.open.side_effect = error
                with self.assertRaises(type(error)):
                    ai_transport.read(self.request, timeout=3, limit=10, retry=not isinstance(error, TimeoutError))
                make.return_value.open.assert_called_once()

    def test_loopback_bypasses_proxy_and_redirections_are_rejected(self):
        request = urllib.request.Request('http://127.0.0.1:1234/v1/chat/completions', data=b'{}')
        with patch.object(urllib.request, 'getproxies') as proxies, patch.object(urllib.request, 'build_opener') as make:
            make.return_value.open.return_value = io.BytesIO(b'{}')
            self.assertEqual(ai_transport.read(request, timeout=3, limit=10), b'{}')
            proxies.assert_not_called()
            proxy_handler, redirect_handler = make.call_args.args
            self.assertEqual(proxy_handler.proxies, {})
            self.assertIsNone(redirect_handler.redirect_request(request, None, 302, '', {}, 'https://elsewhere.test'))
