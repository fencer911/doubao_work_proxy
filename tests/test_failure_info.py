"""失败现场精简体：generate() 失败时随错误体透传，网关原样入失败任务记录。

体积与形状约定（与网关失败记录响应体列对齐）：
- 只留定位键 + 轨迹尾部 + 链路快照 + **完整会话** + 正文 + 末次心跳 + agent 事件；
- 单条轨迹截断 1KB、链路快照单条正文 8KB、会话单条 80KB/整段 300KB；
- 采集 best-effort：任何采集失败不吞原始异常，只标 collect_meta.partial。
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
spec = importlib.util.spec_from_file_location("failure_info_media", source)
media = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = media
spec.loader.exec_module(media)
from doubao_proxy.sse import chain_conversation  # noqa: E402  (需先设好 sys.path)


def make_chain(sandbox="sandbox-real", agent="agent-main"):
    return {
        "messages": [
            {"message_id": "1", "user_type": "1", "ext": {}, "content_block": []},
            {
                "message_id": "2",
                "user_type": "2",
                "ext": {
                    "reply_unique_key": agent,
                    "commerce_model_data_v1": '{"model":"seedance"}',
                    "general_task_param": json.dumps(
                        {"client_option": {"sandbox_id": sandbox}}
                    ),
                },
                "content_block": [
                    {"content": {"text_block": {"text": "开始生成" + "z" * 800}}}
                ],
            },
        ]
    }


def make_chain_with_card(title="是否按照以上参数开始生成这条 24 秒视频"):
    chain = make_chain()
    chain["messages"].append({
        "message_id": "3",
        "user_type": "2",
        "index_in_conv": 3,
        "content_status": 100,
        "content_block": [
            {
                "block_type": 10082,
                "content": {
                    "interaction_ask_block": {
                        "clarify_id": "clarify-1",
                        "status": 1,
                        "title": title,
                        "questions": [{"title": title}],
                    }
                },
            },
            {"block_type": 10091, "content": {"elapsed_block": {"elapsed_ms": 1200}}},
        ],
    })
    return chain


def make_miss_response():
    return {
        "data": {
            "msgs": [
                {"body": {"tool_call": {"name": "interaction.ask", "id": "t1"}}},
                {"body": {"agent_finished": {"reason": "done"}}},
                {
                    "body": {
                        "cmd_call": {
                            "name": "local.workspace.apply",
                            "input": json.dumps(
                                {
                                    "operations": [
                                        {
                                            "path": ".sessions/conv-1/agents/o_9/system/trajectory.jsonl",
                                            "content": json.dumps(
                                                {"role": "tool", "content": "ok"}
                                            ),
                                        }
                                    ]
                                }
                            ),
                        }
                    }
                },
            ]
        }
    }


def make_job(**overrides):
    job = object.__new__(media.DoubaoClient)
    job.config = SimpleNamespace(tool_device_id="dev-1", timeout=5)
    job._active_conversation_id = "conv-1"
    job._active_result = {"stream_text": "x" * 5000, "conversation_id": "conv-1"}
    job._last_heartbeat = {
        "request": {"task_ids": ["conv-1"]},
        "response": {"code": 0, "tasks": [{"status": 4}]},
    }
    job._stream_sandbox = "deferred-sandbox-template"
    job._active_tool_runtime = SimpleNamespace(
        summary=lambda: {"commands": 3},
        trajectory_tail=[
            {"agent_id": "m_1", "entry": {"role": "assistant", "content": "y" * 3000}}
        ],
        dispatcher=SimpleNamespace(
            agent_ids={"m_1": "sandbox-real"},
            summary=lambda: {"agent_miss_fetches": 42},
        ),
    )
    job._pull_chain = Mock(return_value=make_chain())
    job._post_json = Mock(return_value=make_miss_response())
    for key, value in overrides.items():
        setattr(job, key, value)
    return job


class Collect(unittest.TestCase):
    def test_no_conversation_returns_none(self):
        job = make_job(_active_conversation_id="", _active_result=None)
        self.assertIsNone(job._collect_failure_info(media.DoubaoTimeoutError("t")))

    def test_slim_body_shape_and_limits(self):
        job = make_job()
        info = job._collect_failure_info(media.DoubaoTimeoutError("timed out"))
        self.assertEqual(info["error"]["type"], "DoubaoTimeoutError")
        self.assertEqual(info["locate"]["conversation_id"], "conv-1")
        self.assertEqual(info["locate"]["sandbox_id"], "sandbox-real")
        self.assertEqual(info["locate"]["thread_id"], "conv-1")
        self.assertEqual(info["locate"]["agent_ids"], ["m_1", "agent-main"])
        # SSE 缓冲的大条目截断到 1KB；agent_miss 补拉的条目原样保留。
        self.assertEqual(len(info["trajectory_tail"]), 2)
        self.assertIn("_truncated", info["trajectory_tail"][0]["entry"])
        self.assertEqual(info["trajectory_tail"][1]["agent_id"], "o_9")
        self.assertEqual(len(info["stream_text_tail"]), 2000)
        # 链路快照单条正文按 8KB 兜底，正常消息（804 字）一字不删。
        self.assertEqual(len(info["chain_snapshot"][1]["text"]), 804)
        self.assertEqual(
            info["chain_snapshot"][1]["ext"]["commerce_model_data_v1"],
            '{"model":"seedance"}',
        )
        self.assertEqual(
            {event["type"] for event in info["agent_events"]},
            {"tool_call", "agent_finished"},
        )
        self.assertEqual(info["heartbeat"]["response"]["tasks"][0]["status"], 4)
        self.assertEqual(
            info["tool_local"],
            {"commands": 3, "dispatcher": {"agent_miss_fetches": 42}},
        )
        self.assertFalse(info["collect_meta"]["partial"])
        # 精简体整体应当远小于全量 dump（几十 KB 量级）。
        self.assertLess(len(json.dumps(info, ensure_ascii=False).encode("utf-8")), 64 * 1024)

    def test_chain_failure_marks_partial_but_keeps_buffers(self):
        job = make_job()
        job._pull_chain = Mock(side_effect=media.DoubaoChainError("chain down"))
        info = job._collect_failure_info(media.DoubaoTimeoutError("timed out"))
        self.assertTrue(info["collect_meta"]["partial"])
        self.assertIn("chain down", info["collect_meta"]["chain_error"])
        self.assertEqual(info["chain_snapshot"], [])
        # 链路拉不到时 SSE 缓冲与补投泵登记的 agent 仍在，
        # agent_miss 是独立通道，照样补拉到执行子 agent 的轨迹。
        self.assertEqual(info["locate"]["agent_ids"], ["m_1"])
        self.assertEqual(len(info["trajectory_tail"]), 2)

    def test_refusal_collects_without_network(self):
        """拒绝也要有 body，但只准用缓存链路，绝不额外发请求。"""
        job = make_job(_last_chain=make_chain_with_card())
        exc = media.DoubaoMediaRefusalError("拒绝", text="拒绝正文")
        job._attach_failure_info(exc)
        info = exc.failure_info
        self.assertIsNotNone(info)
        self.assertEqual(info["collect_meta"]["mode"], "light")
        self.assertEqual(len(info["conversation"]), 2)
        job._pull_chain.assert_not_called()
        job._post_json.assert_not_called()

    def test_refusal_without_cache_marks_partial(self):
        job = make_job()
        exc = media.DoubaoMediaRefusalError("拒绝", text="拒绝正文")
        job._attach_failure_info(exc)
        self.assertTrue(exc.failure_info["collect_meta"]["partial"])
        job._pull_chain.assert_not_called()

    def test_no_delivery_collects_light_body(self):
        """FINISH 无产物也要有 body：复用缓存链路，不打网络。"""
        job = make_job(
            _active_result={
                "stream_text": "我先加载视频生成相关的技能规范。",
                "texts": ["确认生成素材完备"],
                "conversation_id": "conv-1",
                "chain_polls": 32,
            },
            _last_chain=make_chain_with_card(),
        )
        exc = media.DoubaoMediaNoDeliveryError(
            "General Agent finished without media after 32 chain polls")
        job._attach_failure_info(exc)
        info = exc.failure_info
        self.assertIsNotNone(info)
        self.assertEqual(info["collect_meta"]["mode"], "light")
        # light 模式不许再发网络请求，也不许再拉一次链路。
        job._post_json.assert_not_called()
        job._pull_chain.assert_not_called()
        # 端侧原文与轮询次数要带上，失败记录里能直接看「卡在哪」。
        self.assertEqual(info["chain_polls"], 32)
        self.assertEqual(info["stream_text"], "我先加载视频生成相关的技能规范。")
        self.assertEqual(info["texts"], "确认生成素材完备")
        # 卡片到没到这一跳，是排查第一眼要看的东西。
        self.assertEqual(len(info["interaction_cards"]), 1)
        self.assertEqual(
            info["interaction_cards"][0]["title"],
            "是否按照以上参数开始生成这条 24 秒视频",
        )
        last = info["chain_snapshot"][-1]
        self.assertIn(
            "interaction_ask_block",
            {key for block in last["blocks"] for key in block["content_keys"]},
        )

    def test_light_mode_without_cache_pulls_chain_once(self):
        job = make_job(_last_chain=None)
        exc = media.DoubaoMediaNoDeliveryError("finished without media")
        job._attach_failure_info(exc)
        self.assertIsNotNone(exc.failure_info)
        job._pull_chain.assert_called_once()
        job._post_json.assert_not_called()

    def test_failure_body_carries_full_conversation(self):
        """失败体必须带完整会话：用户消息、助手正文、卡片原文一个都不能少。"""
        chain = {
            "messages": [
                {"message_id": "1", "index_in_conv": 1, "user_type": "1",
                 "content_block": [{"block_type": 10000,
                                    "content": {"text_block": {"text": "用这 5 张图生成 24 秒视频"}}}]},
                {"message_id": "2", "index_in_conv": 2, "user_type": "2",
                 "content_block": [{"block_type": 10000, "content": {"text_block": {
                     "text": ("收到，按当前方案执行。\n\n<interaction_ask>\n"
                              '{"questions":[{"display_message":"是否按照以上要求生成这条 24 秒视频？",'
                              '"options":[{"label":"按要求生成"},{"label":"暂不生成"}]}]}\n'
                              "</interaction_ask>")}}}]},
            ]
        }
        job = make_job(_last_chain=chain)
        exc = media.DoubaoMediaNoDeliveryError("finished without media")
        job._attach_failure_info(exc)
        conversation = exc.failure_info["conversation"]
        self.assertEqual([row["role"] for row in conversation], ["user", "assistant"])
        self.assertEqual(conversation[0]["text"], "用这 5 张图生成 24 秒视频")
        self.assertIn("按当前方案执行", conversation[1]["text"])
        self.assertIn("是否按照以上要求生成这条 24 秒视频？",
                      json.dumps(conversation[1]["interaction_asks"], ensure_ascii=False))

    def test_success_result_gets_same_conversation_shape(self):
        """成功体也挂同一份 conversation，两边可直接对照。"""
        job = make_job(_last_chain=make_chain_with_card())
        result = {"status": "succeeded", "texts": ["已出片"]}
        job._attach_conversation(result)
        self.assertEqual(
            [row["role"] for row in result["conversation"]],
            ["assistant", "assistant"],
        )
        # 只挂一次：重复调用不覆盖已有快照。
        result["conversation"] = ["keep"]
        job._attach_conversation(result)
        self.assertEqual(result["conversation"], ["keep"])

    def test_oversized_conversation_keeps_newest(self):
        chain = {"messages": []}
        for index in range(1, 11):
            chain["messages"].append({
                "message_id": str(index),
                "index_in_conv": index,
                "user_type": "2",
                "content_block": [{"block_type": 10000, "content": {
                    "text_block": {"text": ("第%d条" % index) + "长" * 40000}}}],
            })
        rows = chain_conversation(chain)
        self.assertIn("_omitted_messages", rows[0])
        self.assertNotIn("_omitted_messages", rows[-1])
        self.assertEqual(rows[-1]["index_in_conv"], 10)
        total = len(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
        self.assertLess(total, 320 * 1024)

    def test_collect_error_never_masks_original(self):
        job = make_job()
        job._pull_chain = Mock(side_effect=RuntimeError("unexpected"))
        exc = media.DoubaoTimeoutError("timed out")
        job._attach_failure_info(exc)  # 不抛
        self.assertIsNone(getattr(exc, "failure_info", None))

    def test_oversized_heartbeat_response_truncated(self):
        job = make_job()
        job._last_heartbeat = {
            "request": {"task_ids": ["conv-1"]},
            "response": {"tasks": [{"tool_calls": ["c" * 20000]}]},
        }
        info = job._collect_failure_info(media.DoubaoTimeoutError("t"))
        self.assertIn("_truncated", info["heartbeat"]["response"])


class GenerateHook(unittest.TestCase):
    def test_generate_failure_attaches_info(self):
        client = object.__new__(media.DoubaoClient)
        client.config = SimpleNamespace(
            generation_mode="protocol", tool_local_enabled=False, timeout=5
        )
        client._generation_slots = threading.BoundedSemaphore(1)
        client._execution_env_local = threading.local()
        client._generation_prompt = ""

        def failing_protocol(self, kind, prompt, options):
            self._active_conversation_id = "conv-1"
            self._active_result = {"stream_text": "尾巴"}
            self._active_tool_runtime = None
            self._last_heartbeat = None
            self._pull_chain = Mock(return_value=make_chain())
            self._post_json = Mock(return_value=make_miss_response())
            raise media.DoubaoTimeoutError("Media delivery timed out")

        with patch.object(media.DoubaoClient, "_generate_via_protocol", failing_protocol):
            with self.assertRaises(media.DoubaoTimeoutError) as raised:
                client.generate("image", "画一只猫", {})
        info = getattr(raised.exception, "failure_info", None)
        self.assertIsNotNone(info)
        self.assertEqual(info["locate"]["conversation_id"], "conv-1")
        self.assertEqual(info["stream_text_tail"], "尾巴")
        # 槽位必须已释放：失败采集不能把并发槽漏掉。
        self.assertTrue(client._generation_slots.acquire(blocking=False))

    def test_generate_success_attaches_conversation(self):
        """成功返回体也要带会话：与失败体同形，记录里能直接看端侧说了什么。"""
        client = object.__new__(media.DoubaoClient)
        client.config = SimpleNamespace(
            generation_mode="protocol", tool_local_enabled=False, timeout=5
        )
        client._generation_slots = threading.BoundedSemaphore(1)
        client._execution_env_local = threading.local()
        client._generation_prompt = ""

        def ok_protocol(self, kind, prompt, options):
            self._generation_deadline = None
            self._last_chain = make_chain_with_card()
            return {
                "status": "succeeded",
                "urls": [],
                "media_urls": [],
                "errors": [],
                "texts": ["已出片"],
                "kind": kind,
            }

        with patch.object(media.DoubaoClient, "_generate_via_protocol", ok_protocol):
            result = client.generate("audio", "读一段旁白", {})
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            [row["role"] for row in result["conversation"]],
            ["assistant", "assistant"],
        )


class ServerPassthrough(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class FailingClient:
            transport = "http"
            config = SimpleNamespace(generation_concurrency=1, generation_mode="protocol")

            def generate(self, kind, prompt, options):
                exc = media.DoubaoTimeoutError("Media delivery timed out")
                exc.failure_info = {
                    "error": {"type": "DoubaoTimeoutError", "message": "timed out"},
                    "locate": {"conversation_id": "conv-1"},
                }
                raise exc

        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), media.make_handler(FailingClient(), "fixture-token")
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_timeout_body_carries_failure_info(self):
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
        self.assertEqual(raised.exception.code, 504)
        payload = json.loads(raised.exception.read().decode("utf-8"))
        self.assertEqual(payload["type"], "timeout")
        self.assertEqual(payload["failure_info"]["locate"]["conversation_id"], "conv-1")


if __name__ == "__main__":
    unittest.main(verbosity=2)