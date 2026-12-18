"""上游链路/网络故障要报 502（可换号重试），不能报 400 直接判死。

生产那条失败记录就是反例：`/im/chain/single` 返回 712010703「调用下游服务器失败」，
适配器抛通用 DoubaoError → 400 → 网关按确定性客户端错误处理 → 不换号 → 任务直接失败。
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
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
source = Path(os.environ.get("MEDIA_SOURCE", str(ROOT / "src/doubao_media_proxy.py")))
sys.path.insert(0, str(source.parent))
spec = importlib.util.spec_from_file_location("upstream_errors", source)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)


class ChainPull(unittest.TestCase):
    def client(self, responses):
        client = object.__new__(media.DoubaoClient)
        client.config = SimpleNamespace(timeout=2)
        client._post_json = Mock(side_effect=list(responses))
        return client

    def pull(self, client):
        with patch.object(media.time, "sleep"):
            return client._pull_chain("conversation-1")

    def test_business_error_becomes_upstream_chain_error(self):
        # 线上原样：712010703 调用下游服务器失败
        client = self.client(
            [{"status_code": 712010703, "status_desc": "调用下游服务器失败"}] * 3
        )
        with self.assertRaises(media.DoubaoChainError) as ctx:
            self.pull(client)
        self.assertIn("712010703", str(ctx.exception))
        self.assertIn("调用下游服务器失败", str(ctx.exception))
        self.assertEqual(ctx.exception.code, "chain_unavailable")
        # 抖动码先原地重试，别一次抖动就把任务甩到别的账号重跑。
        self.assertEqual(client._post_json.call_count, 3)

    def test_transient_error_recovers_within_retries(self):
        client = self.client(
            [
                {"status_code": 712017001, "status_desc": "数据不存在"},
                {
                    "status_code": 0,
                    "downlink_body": {
                        "pull_singe_chain_downlink_body": {"messages": [1]}
                    },
                },
            ]
        )
        self.assertEqual(self.pull(client), {"messages": [1]})
        self.assertEqual(client._post_json.call_count, 2)

    def test_unknown_code_fails_fast(self):
        client = self.client([{"status_code": 712099999, "status_desc": "其它"}])
        with self.assertRaises(media.DoubaoChainError):
            self.pull(client)
        self.assertEqual(client._post_json.call_count, 1)

    def test_missing_payload_is_upstream_error(self):
        client = self.client([{"status_code": 0}])
        with self.assertRaises(media.DoubaoChainError):
            self.pull(client)

    def test_chain_error_is_a_doubao_error(self):
        # 老代码里 except DoubaoError 的地方（如 _prime_tool_stream）仍要能兜住。
        self.assertTrue(issubclass(media.DoubaoChainError, media.DoubaoError))
        self.assertTrue(issubclass(media.DoubaoChainError, media.DoubaoUpstreamError))


class Transport(unittest.TestCase):
    def client(self):
        client = object.__new__(media.DoubaoClient)
        client.config = SimpleNamespace(timeout=2, require_auth=lambda: None)
        client._prepare_http_request = Mock(return_value=object())
        return client

    def open(self, client):
        return client._open("/im/chain/single", {}, "application/json")

    def test_network_failure_is_upstream_error(self):
        client = self.client()
        with patch.object(
            media.reference_media, "urlopen", side_effect=urllib.error.URLError("boom")
        ):
            with self.assertRaises(media.DoubaoTransportError) as ctx:
                self.open(client)
        self.assertEqual(ctx.exception.code, "upstream_unavailable")
        self.assertIn("boom", str(ctx.exception))

    def test_upstream_5xx_is_upstream_error(self):
        client = self.client()
        error = urllib.error.HTTPError(
            "http://x", 502, "bad gateway", {}, Mock(read=Mock(return_value=b"upstream down"))
        )
        with patch.object(media.reference_media, "urlopen", side_effect=error):
            with self.assertRaises(media.DoubaoTransportError):
                self.open(client)

    def test_upstream_4xx_stays_client_error(self):
        # 4xx 多半真是参数/凭据问题，保持原样（400），不要变成无限换号。
        client = self.client()
        error = urllib.error.HTTPError(
            "http://x", 400, "bad request", {}, Mock(read=Mock(return_value=b"bad param"))
        )
        with patch.object(media.reference_media, "urlopen", side_effect=error):
            with self.assertRaises(media.DoubaoError) as ctx:
                self.open(client)
        self.assertNotIsInstance(ctx.exception, media.DoubaoUpstreamError)


class UpstreamHttpBody(unittest.TestCase):
    """网关靠 502 + type=upstream_error 判断「可换号重试」。"""

    @classmethod
    def setUpClass(cls):
        class ChainBrokenClient:
            transport = "http"
            config = SimpleNamespace(generation_concurrency=1, generation_mode="protocol")

            def generate(self, kind, prompt, options):
                raise media.DoubaoChainError(
                    "Doubao chain pull failed (712010703): 调用下游服务器失败",
                    upstream_status="712010703",
                )

        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), media.make_handler(ChainBrokenClient(), "fixture-token")
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def post(self):
        request = urllib.request.Request(
            self.base + "/v1/videos/generations",
            data=json.dumps(
                {"prompt": "海浪拍打礁石", "model": "seedance_2.5", "duration": 5}
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer fixture-token",
            },
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request, timeout=10)
        return raised.exception

    def test_chain_error_returns_502_with_upstream_code(self):
        error = self.post()
        self.assertEqual(error.code, 502)
        payload = json.loads(error.read().decode("utf-8"))
        self.assertEqual(payload["type"], "upstream_error")
        self.assertEqual(payload["code"], "chain_unavailable")
        # 错误消息保留豆包业务码，失败任务记录里能直接看出是哪条链路错误。
        self.assertIn("712010703", payload["error"])


class BusyTimeoutHttpBody(unittest.TestCase):
    """媒体路由的 busy/timeout 扁平体也要带机器可读 code。

    网关任务终态按 type/code 分类失败：只给 type=busy/timeout 而不给 code 时，
    409 限流与 504 超时在客户端看起来都是 upstream_error，无法决定退避重试。
    """

    def post_raising(self, exc):
        class FailingClient:
            transport = "http"
            config = SimpleNamespace(generation_concurrency=1, generation_mode="protocol")

            def generate(self, kind, prompt, options):
                raise exc

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), media.make_handler(FailingClient(), "fixture-token")
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                "http://127.0.0.1:%d/v1/videos/generations" % server.server_address[1],
                data=json.dumps(
                    {"prompt": "海浪拍打礁石", "model": "seedance_2.5", "duration": 5}
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer fixture-token",
                },
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=10)
            return raised.exception
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_busy_body_carries_account_busy_code(self):
        error = self.post_raising(media.DoubaoBusyError("account is generating another task"))
        self.assertEqual(error.code, 409)
        payload = json.loads(error.read().decode("utf-8"))
        self.assertEqual(payload["type"], "busy")
        self.assertEqual(payload["code"], "account_busy")

    def test_timeout_body_carries_upstream_timeout_code(self):
        error = self.post_raising(
            media.DoubaoTimeoutError("Media delivery timed out after 70 chain polls")
        )
        self.assertEqual(error.code, 504)
        payload = json.loads(error.read().decode("utf-8"))
        self.assertEqual(payload["type"], "timeout")
        self.assertEqual(payload["code"], "upstream_timeout")


if __name__ == "__main__":
    unittest.main(verbosity=2)
