"""网关（doubao_proxy.gateway）离线回归：Ark 请求翻译、账号池换号、HTTP 路由。"""
import importlib.util
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
spec = importlib.util.spec_from_file_location(
    "gateway_entry", Path(__file__).resolve().parents[1] / "src/doubao_media_proxy.py"
)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)

from doubao_proxy import gateway  # noqa: E402
from doubao_proxy.errors import DoubaoBusyError, DoubaoError, DoubaoUpstreamError  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16
DATA_URL = "data:image/png;base64," + __import__("base64").b64encode(PNG).decode()


class FakeClient:
    def __init__(self, name, behaviour=None):
        self.name = name
        self.behaviour = behaviour or {}
        self.config = SimpleNamespace(transcode_download_dir="")
        self.calls = []
        self.chat_envs = []
        self.chat_keys = []
        self.chat_items = []

    def generate(self, kind, prompt, options):
        self.calls.append((kind, prompt, dict(options)))
        action = self.behaviour.get("generate")
        if action:
            action()
        if kind == "video":
            return {"status": "succeeded", "video_urls": [f"https://cdn.test/{self.name}.mp4"],
                    "video_meta": {"duration": 5}}
        if kind == "audio":
            return {"status": "succeeded", "audio_urls": [f"https://cdn.test/{self.name}.wav"]}
        return {"status": "succeeded", "media_urls": [f"https://cdn.test/{self.name}.png"]}

    def chat(self, messages, *args):
        action = self.behaviour.get("chat")
        if action:
            action()
        self.chat_envs.append(args[0] if args else "")
        self.chat_keys.append(args[1] if len(args) > 1 else "")
        self.chat_items.append(args[4] if len(args) > 4 else "")
        return f"{self.name}:ok"

    def chat_stream(self, messages, *args):
        self.chat_keys.append(args[1] if len(args) > 1 else "")
        yield "你好"
        yield "，世界"

    def upload_reference_image(self, raw, filename, content_type):
        self.calls.append(("upload", filename, content_type, len(raw)))
        return {"type": 1, "identifier": filename, "image": {"name": filename, "uri": "tos://x"},
                "upload_status": 1}


def build_runtime(accounts):
    pool = gateway.AccountPool(accounts)
    settings = gateway.GatewaySettings(api_keys=frozenset({"sk-test"}), model_mapping={"ark-image": "seedream_5.0_pro"})
    return gateway.GatewayRuntime(settings, pool)


class TranslationTests(unittest.TestCase):
    def test_image_translate_size_and_references(self):
        plan = gateway.translate_image({
            "model": "ark-image", "prompt": "一只玻璃杯", "size": "2048x1024",
            "image": ["https://a.test/1.png", DATA_URL], "watermark": True,
        })
        self.assertEqual(plan.options["ratio"], "2:1")
        self.assertEqual(plan.options["resolution"], "2k")
        self.assertTrue(plan.options["watermark"])
        self.assertEqual(plan.reference_urls, ["https://a.test/1.png", DATA_URL])
        self.assertIn("目标图片尺寸为 2048x1024", plan.prompt)
        self.assertIn("参考图片", plan.prompt)

    def test_image_translate_rejects_asset_reference(self):
        with self.assertRaises(DoubaoError):
            gateway.translate_image({"prompt": "x", "image": "asset://abc"})

    def test_video_translate_content(self):
        plan = gateway.translate_video({
            "model": "seedance_2.5",
            "content": [
                {"type": "text", "text": "镜头缓慢环绕"},
                {"type": "image_url", "image_url": {"url": "https://a.test/first.png"}, "role": "first_frame"},
                {"type": "video_url", "video_url": {"url": "asset://vid-1"}},
            ],
            "duration": -1, "camera_fixed": True, "generate_audio": True,
        })
        self.assertTrue(plan.prompt.startswith("镜头缓慢环绕"))
        self.assertIn("视频首帧", plan.prompt)
        self.assertIn("第1个附件视频", plan.prompt)
        self.assertEqual(plan.reference_urls, ["https://a.test/first.png"])
        self.assertEqual(plan.reference_media, [{"media_type": "video", "role": "reference_video", "url": "asset://vid-1"}])
        self.assertNotIn("duration", plan.options)
        self.assertTrue(plan.options["duration_match_reference"])
        self.assertEqual(plan.options["camera_movement"], "固定镜头，不移动摄像机")
        self.assertTrue(plan.options["generate_audio"])
        self.assertEqual(plan.options["resolution"], "720p")
        self.assertFalse(plan.options["watermark"])

    def test_video_translate_rejects_bad_input(self):
        with self.assertRaises(DoubaoError):
            gateway.translate_video({"prompt": "x", "duration": 4.5})
        with self.assertRaises(DoubaoError):
            gateway.translate_video({"prompt": "x", "resolution": "8k"})
        with self.assertRaises(DoubaoError):
            gateway.translate_video({"prompt": "x", "frames": 12})

    def test_audio_translate_prompt_alias(self):
        plan = gateway.translate_audio({"input": "念一段独白", "references": [{"speaker": "male"}]})
        self.assertEqual(plan.prompt, "念一段独白")
        self.assertEqual(plan.options["references"], [{"speaker": "male"}])
        with self.assertRaises(DoubaoError):
            gateway.translate_audio({"model": "seed-audio-1.0"})

    def test_fetch_reference_image_variants(self):
        data, content_type, filename = gateway.fetch_reference_image(DATA_URL)
        self.assertEqual(data, PNG)
        self.assertEqual(content_type, "image/png")
        self.assertEqual(filename, "reference.png")
        with self.assertRaises(DoubaoError):
            gateway.fetch_reference_image("data:text/plain;base64,aGVsbG8=")
        with self.assertRaises(DoubaoError):
            gateway.fetch_reference_image("ftp://x/1.png")


class PoolTests(unittest.TestCase):
    def test_failover_to_next_account(self):
        busy = gateway.GatewayAccount("busy", FakeClient("busy", {"generate": lambda: (_ for _ in ()).throw(DoubaoBusyError("busy"))}), 1)
        ok = gateway.GatewayAccount("ok", FakeClient("ok"), 1)
        pool = gateway.AccountPool([busy, ok])
        result = pool.run(lambda account: account.client.generate("image", "p", {}))
        self.assertEqual(result["media_urls"], ["https://cdn.test/ok.png"])
        self.assertEqual(busy.inflight, 0)
        self.assertEqual(ok.inflight, 0)

    def test_busy_when_no_capacity(self):
        account = gateway.GatewayAccount("a", FakeClient("a"), 1)
        self.assertTrue(account.acquire())
        pool = gateway.AccountPool([account])
        with self.assertRaises(DoubaoBusyError):
            pool.run(lambda acc: "never")

    def test_client_error_does_not_failover(self):
        first = gateway.GatewayAccount("first", FakeClient("first", {"generate": lambda: (_ for _ in ()).throw(DoubaoError("bad duration"))}), 1)
        second = gateway.GatewayAccount("second", FakeClient("second"), 1)
        pool = gateway.AccountPool([first, second])
        with self.assertRaises(DoubaoError):
            pool.run(lambda account: account.client.generate("video", "p", {}))
        self.assertEqual(second.client.calls, [])

    def test_all_upstream_errors_raise_last(self):
        def boom():
            raise DoubaoUpstreamError("down", code="chain_unavailable")
        pool = gateway.AccountPool([
            gateway.GatewayAccount("a", FakeClient("a", {"chat": boom}), 1),
            gateway.GatewayAccount("b", FakeClient("b", {"chat": boom}), 1),
        ])
        with self.assertRaises(DoubaoUpstreamError) as caught:
            pool.run(lambda account: account.client.chat([]))
        self.assertEqual(caught.exception.code, "chain_unavailable")


class GatewayHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = build_runtime([gateway.GatewayAccount("a", FakeClient("a"), 2)])
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_gateway_handler(cls.runtime))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, headers=None):
        status, text, headers = self.request_text(method, path, body, headers)
        return status, json.loads(text), headers

    def request_text(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, response.read().decode(), response.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode(), exc.headers

    def test_health_is_public(self):
        status, body, _ = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["gateway"])
        self.assertEqual(body["accounts"][0]["name"], "a")

    def test_auth_required_for_api_routes(self):
        status, body, _ = self.request("GET", "/v1/models", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "AuthenticationError")
        status, body, _ = self.request("GET", "/api/v3/models", headers={"Authorization": "Bearer sk-test"})
        self.assertEqual(status, 200)
        kinds = {item["id"]: item["kind"] for item in body["data"]}
        self.assertEqual(kinds["ark-image"], "image")       # model_mapping 的对外名归入同用途
        self.assertEqual(kinds["seedance_2.5"], "video")
        self.assertEqual(kinds["默认模型"], "chat")
        self.assertEqual(kinds["seed-audio-1.0"], "audio")

    def test_chat_model_selection_maps_to_model_item_key(self):
        self.runtime.settings.chat_models.append(
            {"name": "深度", "model_item_key": "9", "item_id": "10001", "mode_id": "3", "reasoning_effort": "5"})
        status, _, _ = self.request("POST", "/v1/chat/completions", {
            "model": "深度", "messages": [{"role": "user", "content": "hi"}],
        }, headers={"Authorization": "Bearer sk-test"})
        self.assertEqual(status, 200)
        client = self.runtime.pool.accounts[0].client
        self.assertEqual((client.chat_keys[-1], client.chat_items[-1]), ("9", "10001"))
        # 请求体显式指定优先于目录
        status, _, _ = self.request("POST", "/v1/chat/completions", {
            "model": "深度", "model_config": {"model_item_key": "77"}, "messages": [{"role": "user", "content": "hi"}],
        }, headers={"Authorization": "Bearer sk-test"})
        self.assertEqual((client.chat_keys[-1], client.chat_items[-1]), ("77", "10001"))
        status, body, _ = self.request("GET", "/v1/models")
        entry = next(item for item in body["data"] if item["id"] == "深度")
        self.assertEqual((entry["kind"], entry["model_item_key"], entry["item_id"], entry["mode_id"]),
                         ("chat", "9", "10001", "3"))

    def test_deprecated_adapter_api_returns_410(self):
        for path in ("/v1/probe", "/api/v3/reference-images", "/docs", "/v1/auth-check"):
            status, body, _ = self.request("POST", path, {}, headers={"Authorization": "Bearer sk-test"})
            self.assertEqual(status, 410, path)
            self.assertEqual(body["error"]["code"], "DeprecatedApi")

    def test_playground_served_without_auth(self):
        status, text, headers = self.request_text("GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        self.assertIn("Doubao Work Gateway Playground", text)
        self.assertNotIn('id="token"', text)
        status, _, _ = self.request_text("GET", "/api/v3/playground.html")
        self.assertEqual(status, 200)

    def test_loopback_without_authorization_is_allowed(self):
        # 127.0.0.1 发起、不带 Authorization：即使配置了 api key 也放行（Playground 免 key）。
        status, body, _ = self.request("GET", "/v1/models")
        self.assertEqual(status, 200)
        status, body, _ = self.request("POST", "/v1/images/generations", {"prompt": "x"})
        self.assertEqual(status, 200, body)

    def test_execution_environment_header_overrides_account(self):
        status, _, _ = self.request("POST", "/v1/videos/generations", {"prompt": "x", "duration": 5},
                                    headers={"Authorization": "Bearer sk-test", "X-Doubao-Execution-Environment": "cloud"})
        self.assertEqual(status, 200)
        kind, _, options = self.runtime.pool.accounts[0].client.calls[-1]
        self.assertEqual(options["execution_environment"], "cloud")
        status, _, _ = self.request("POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]},
                                    headers={"Authorization": "Bearer sk-test", "X-Doubao-Execution-Environment": "local"})
        self.assertEqual(self.runtime.pool.accounts[0].client.chat_envs[-1], "local")
        # 非法取值按「不指定」处理，不拒绝请求
        status, _, _ = self.request("POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]},
                                    headers={"Authorization": "Bearer sk-test", "X-Doubao-Execution-Environment": "bogus"})
        self.assertEqual(status, 200)
        self.assertEqual(self.runtime.pool.accounts[0].client.chat_envs[-1], "")

    def test_unknown_route_404(self):
        status, body, _ = self.request("POST", "/v1/nope", {}, headers={"Authorization": "Bearer sk-test"})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NotFound")

    def test_images_generations_maps_model_and_uploads_references(self):
        status, body, _ = self.request("POST", "/v1/images/generations", {
            "model": "ark-image", "prompt": "透明蓝色玻璃杯", "image": DATA_URL, "size": "1024x1024",
        }, headers={"Authorization": "Bearer sk-test"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["model"], "seedream_5.0_pro")
        self.assertEqual(body["data"], [{"url": "https://cdn.test/a.png"}])
        self.assertEqual(body["usage"]["generated_images"], 1)
        kind, prompt, options = self.runtime.pool.accounts[0].client.calls[-1]
        self.assertEqual(kind, "image")
        self.assertEqual(options["model"], "seedream_5.0_pro")
        self.assertEqual(options["resolution"], "1k")
        self.assertEqual(options["reference_images"][0]["upload_status"], 1)

    def test_images_b64_json_response(self):
        with mock.patch.object(gateway, "_b64_image", return_value="QUJD"):
            status, body, _ = self.request("POST", "/v1/images/generations", {
                "prompt": "x", "response_format": "b64_json",
            }, headers={"Authorization": "Bearer sk-test"})
        self.assertEqual(status, 200)
        self.assertEqual(body["data"], [{"b64_json": "QUJD"}])

    def test_invalid_request_is_400_without_retry(self):
        status, body, _ = self.request("POST", "/v1/videos/generations", {"prompt": "x", "duration": 3},
                                       headers={"Authorization": "Bearer sk-test"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "InvalidParameterError")

    def test_video_generation_and_task_lifecycle(self):
        with mock.patch.object(gateway, "finalize_video"), mock.patch.object(
                gateway, "resolve_reference_media", return_value=([], [])):
            status, body, _ = self.request("POST", "/api/v3/videos/generations", {
                "model": "seedance_2.5", "prompt": "镜头缓慢环绕", "duration": 5,
            }, headers={"Authorization": "Bearer sk-test"})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["status"], "succeeded")
            self.assertEqual(body["content"]["video_url"], "https://cdn.test/a.mp4")
            self.assertEqual(body["video_meta"], {"duration": 5})

            status, task, headers = self.request("POST", "/api/v3/contents/generations/tasks", {
                "model": "seedance_2.5", "prompt": "镜头缓慢环绕", "duration": 5,
            }, headers={"Authorization": "Bearer sk-test"})
            self.assertEqual(status, 200)
            self.assertIn(task["status"], {"queued", "running", "succeeded"})
            deadline = time.time() + 5
            while time.time() < deadline:
                status, task, _ = self.request("GET", f"/api/v3/contents/generations/tasks/{task['id']}",
                                               headers={"Authorization": "Bearer sk-test"})
                if task["status"] in {"succeeded", "failed"}:
                    break
                time.sleep(0.05)
            self.assertEqual(task["status"], "succeeded", task)
            self.assertEqual(task["content"]["video_url"], "https://cdn.test/a.mp4")

    def test_task_not_found_and_chat(self):
        status, body, _ = self.request("GET", "/v1/contents/generations/tasks/nope", headers={"Authorization": "Bearer sk-test"})
        self.assertEqual(status, 404)
        status, body, _ = self.request("POST", "/v1/chat/completions", {
            "model": "doubao-work", "messages": [{"role": "developer", "content": "简洁"}, {"role": "user", "content": "你好"}],
        }, headers={"Authorization": "Bearer sk-test"})
        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "a:ok")
        self.assertEqual(body["object"], "chat.completion")

    def test_chat_stream(self):
        req = urllib.request.Request(self.base + "/v1/chat/completions",
                                     data=json.dumps({"messages": [{"role": "user", "content": "你好"}], "stream": True}).encode(),
                                     method="POST", headers={"Content-Type": "application/json", "Authorization": "Bearer sk-test"})
        with urllib.request.urlopen(req, timeout=10) as response:
            self.assertTrue(response.headers["Content-Type"].startswith("text/event-stream"))
            text = response.read().decode()
        self.assertIn("你好", text)
        self.assertIn("世界", text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))
        self.assertEqual(self.runtime.pool.accounts[0].inflight, 0)


class ChatModelRequestTests(unittest.TestCase):
    """适配器核心：build_chat_request 把模型选择写进 option 与 ext.general_task_param。"""

    def test_model_item_key_written_to_both_places(self):
        from doubao_proxy import protocol
        template = {"client_meta": {}, "ext": {"general_task_param": json.dumps({
            "client_option": {"sandbox_id": "x"},
            "model_config": {"model_item_key": "", "model_extra_params": {}},
            "aggregate_params": {"mode_id": "", "model_item_key": "", "reasoning_effort": ""},
        })}}
        body = protocol.build_chat_request([{"role": "user", "content": "hi"}], template,
                                           model_item_key="9", mode_id="3", reasoning_effort="5", item_id="10001")
        self.assertEqual(body["option"]["model_config"]["model_item_key"], "9")
        self.assertEqual(body["option"]["aggregate_params"]["mode_id"], "3")
        # 服务端按 item_id 路由：need_deep_think / use_deep_think / conversation_init_ext 同步
        self.assertEqual(body["option"]["need_deep_think"], 10001)
        self.assertEqual(body["ext"]["use_deep_think"], "10001")
        self.assertEqual(body["option"]["conversation_init_ext"]["model_item_key"], "9")
        self.assertEqual(body["option"]["conversation_init_ext"]["reasoning_effort"], "5")
        ext_param = json.loads(body["ext"]["general_task_param"])
        self.assertEqual(ext_param["model_config"]["model_item_key"], "9")
        self.assertEqual(ext_param["aggregate_params"]["reasoning_effort"], "5")
        # 不指定时保持模板原样（账号默认模型）
        body = protocol.build_chat_request([{"role": "user", "content": "hi"}], template)
        self.assertEqual(body["option"]["model_config"]["model_item_key"], "")
        self.assertEqual(json.loads(body["ext"]["general_task_param"])["model_config"]["model_item_key"], "")


class SettingsTests(unittest.TestCase):
    def test_load_settings_from_config_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "rt").mkdir()
            (root / "gateway.json").write_text(json.dumps({
                "api_keys": ["sk-a"], "model_mapping": {"m": "seedance_2.5"},
                "models": {"image": ["seedream_custom"]},
                "accounts": [{"name": "one", "runtime_dir": "rt", "concurrency": 2, "execution_environment": "cloud"}],
            }), encoding="utf-8")
            settings = gateway.load_settings(root, env={})
        self.assertEqual(settings.api_keys, frozenset({"sk-a"}))
        self.assertEqual(settings.model_catalog, {"image": ["seedream_custom"]})
        self.assertEqual(settings.accounts[0].runtime_dir, (root / "rt").resolve())
        self.assertEqual(settings.accounts[0].execution_environment, "cloud")
        self.assertEqual(settings.model_mapping, {"m": "seedance_2.5"})

    def test_load_settings_env_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = gateway.load_settings(Path(tmp), env={"DOUBAO_GATEWAY_KEYS": "k1, k2", "DOUBAO_PROXY_TOKEN": "tok"})
        self.assertEqual(settings.api_keys, frozenset({"k1", "k2", "tok"}))
        self.assertEqual(settings.accounts[0].name, "default")

    def test_account_env_isolates_runtime_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            for _, name in gateway._RUNTIME_FILES:
                (runtime / name).write_text("{}", encoding="utf-8")
            (runtime / "ms-token.txt").write_text("token", encoding="utf-8")
            env = gateway.account_env(gateway.AccountSpec("a", runtime), {"DOUBAO_QUERY": "aid=other", "DOUBAO_MS_TOKEN_FILE": "/elsewhere"})
            self.assertEqual(env["DOUBAO_COOKIE_FILE"], str(runtime / "cookie.txt"))
            self.assertEqual(env["DOUBAO_MS_TOKEN_FILE"], str(runtime / "ms-token.txt"))
            self.assertEqual(env["DOUBAO_QUERY"], "")
            with self.assertRaises(DoubaoError):
                gateway.account_env(gateway.AccountSpec("b", runtime / "missing"), {})


class ChatImageInputTest(unittest.TestCase):
    """对话附图：图片部分拆出后以 10052 附件块随文本发送。"""

    def test_split_and_build_with_images(self):
        from doubao_proxy.protocol import build_chat_request, split_chat_images

        messages = [
            {"role": "system", "content": "只输出 JSON"},
            {"role": "user", "content": [
                {"type": "text", "text": "描述这两帧"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                {"type": "input_image", "image_url": "https://example.test/b.jpg"},
            ]},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.test/c.png"}}]},
        ]
        text_messages, urls = split_chat_images(messages)
        self.assertEqual(urls, ["data:image/png;base64,AAAA", "https://example.test/b.jpg", "https://example.test/c.png"])
        self.assertEqual(text_messages[1]["content"], [{"type": "text", "text": "描述这两帧"}])
        self.assertEqual(text_messages[2]["content"], "（见附件图片）")

        uploaded = [{"type": 1, "identifier": "x", "image": {"name": "a.png", "uri": "tos://a"},
                     "upload_status": 1}]
        body = build_chat_request(text_messages, None, "bot", "", "", "", "", "", images=uploaded)
        blocks = body["messages"][0]["content_block"]
        self.assertEqual([b["block_type"] for b in blocks], [10052, 10000])
        self.assertEqual(blocks[0]["content"]["attachment_block"]["attachments"], uploaded)

        with self.assertRaises(DoubaoError):
            build_chat_request(text_messages, None, "bot", "", "", "", "", "", images=[{"type": 1}])

    def test_merge_chat_head_overlaps(self):
        from doubao_proxy.generation import _merge_chat_head

        head = "武汉热干面是这座城市最具代表性的早餐，芝麻酱的香气直往"
        deltas = "芝麻酱的香气直往人鼻子里钻。它的面条用的是碱水细面。"
        merged = _merge_chat_head(head, deltas)
        self.assertEqual(merged, "武汉热干面是这座城市最具代表性的早餐，芝麻酱的香气直往人鼻子里钻。它的面条用的是碱水细面。")
        self.assertEqual(_merge_chat_head("", deltas), deltas)
        self.assertEqual(_merge_chat_head(head, ""), head)
        self.assertEqual(_merge_chat_head("甲乙", "甲乙丙丁"), "甲乙丙丁")
        self.assertEqual(_merge_chat_head("甲乙丙。", "丁戊。"), "甲乙丙。丁戊。")   # 无重叠直接拼接


if __name__ == "__main__":
    unittest.main()
