"""账号侧配置缺失必须回 503 + code=account_not_configured，而不是 400。

线上真实故障：某个账号的适配器缺 msToken，BDMS 签名抛 DoubaoError → 400
invalid_request_error → 网关按「确定性客户端错误」处理、不换号 → 一条本可成功的
视频请求直接失败，客户端还被告知「你的参数有问题」。
"""

import importlib.util
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(os.environ.get('MEDIA_SOURCE', str(Path(__file__).resolve().parents[1] / 'src/doubao_media_proxy.py')))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
spec = importlib.util.spec_from_file_location('account_not_configured', SOURCE)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)

from doubao_proxy.errors import DoubaoAccountNotConfiguredError  # noqa: E402


class AccountNotConfigured(unittest.TestCase):
    MESSAGE = 'BDMS signing requires an msToken Cookie or DOUBAO_MS_TOKEN'

    @classmethod
    def setUpClass(cls):
        message = cls.MESSAGE

        class BrokenAccountClient:
            transport = 'http'
            config = SimpleNamespace(generation_concurrency=1, generation_mode='protocol')

            def generate(self, kind, prompt, options):
                raise DoubaoAccountNotConfiguredError(message)

        cls.server = ThreadingHTTPServer(
            ('127.0.0.1', 0), media.make_handler(BrokenAccountClient(), 'fixture-token')
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = 'http://127.0.0.1:%d' % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_video_reports_503_account_not_configured(self):
        request = urllib.request.Request(
            self.base + '/v1/videos/generations',
            data=json.dumps({'prompt': '海浪拍打礁石', 'model': 'seedance_2.5', 'duration': 5}).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer fixture-token'},
            method='POST')
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(raised.exception.code, 503, '账号配置故障不能回 400')
        payload = json.loads(raised.exception.read().decode('utf-8'))
        self.assertEqual(payload['code'], 'account_not_configured')
        self.assertEqual(payload['type'], 'upstream_error')
        self.assertIn('msToken', payload['error'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
