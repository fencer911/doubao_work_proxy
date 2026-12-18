"""执行子 agent 成片短链的交付回归。

豆包 Work 在「按要求生成」之后会拉起第二个执行 agent；成片只以
`aka.doubaocdn.com/s/...` 出现在它的工具结果/轨迹里，宿主链路始终没有
creation/vid。这里验证短链能从 SSE 轨迹和 fetch_agent_miss 两路回流进本轮
结果，并在宽限期后作为产物交付，而不是等满 24 分钟整轮超时。
"""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_proxy.client import DoubaoClient  # noqa: E402
from doubao_proxy.errors import OriginalMediaPending  # noqa: E402
from doubao_proxy.runtime import (  # noqa: E402
    ToolLocalDispatcher,
    ToolLocalTaskRuntime,
)

SHORT_LINK = "https://aka.doubaocdn.com/s/OqA0E9r4ZN"
TOOL_LINE = json.dumps({
    "role": "tool",
    "content": "video (5s 1280x720 mp4) generated." + SHORT_LINK,
    "tool_call_id": "b9d63b07",
})
ASSISTANT_LINE = json.dumps({
    "role": "assistant",
    "content": "已按默认参数生成完成。<RichMediaCard>{\"refs\":[\"%s\"]}</RichMediaCard>" % SHORT_LINK,
})


def _client(result: dict, conversation: str = "38453514573969922") -> DoubaoClient:
    client = object.__new__(DoubaoClient)
    client.config = SimpleNamespace(
        tool_device_id="2486453415456344", tool_workspace_root=".", timeout=30)
    client._stream_sandbox = ""
    client._active_result = result
    client._active_conversation_id = conversation
    client._agent_output_lock = threading.Lock()
    client._post_json = lambda *args, **kwargs: {"data": {"msgs": []}}  # type: ignore[attr-defined]
    return client


def _result(*, outputs: list[str] | None = None, texts: list[str] | None = None) -> dict:
    result = {
        "urls": [], "media_urls": [], "video_urls": [], "media_ids": [],
        "texts": list(texts or []), "errors": [], "events": {},
        "conversation_id": "38453514573969922", "kind": "video",
    }
    if outputs is not None:
        result["_agent_outputs"] = list(outputs)
    return result


class _ProbeResponse:
    def __init__(self, content_type: str) -> None:
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class AgentShortLinkDeliveryTest(unittest.TestCase):
    def test_trajectory_media_reaches_active_result(self) -> None:
        result = _result()
        client = _client(result)
        dispatcher = ToolLocalDispatcher(client)
        runtime = ToolLocalTaskRuntime(client, dispatcher)
        request = {"operations": [{
            "type": "write_file",
            "path": ".sessions/38453514573969922/agents/m_exec/system/trajectory.jsonl",
            "mode": "append",
            "content": TOOL_LINE + "\n" + ASSISTANT_LINE,
        }]}

        runtime._watch_trajectory(request, "sandbox-916918d3")

        self.assertTrue(result["_agent_outputs"])
        self.assertIn(SHORT_LINK, "\n".join(result["_agent_outputs"]))
        # 第二个执行 agent 也会登记进补投泵（各自有独立队列）。
        self.assertIn("m_exec", dispatcher.agent_ids)
        dispatcher._stop.set()

    def test_other_conversation_trajectory_is_ignored(self) -> None:
        result = _result()
        client = _client(result)
        dispatcher = ToolLocalDispatcher(client)
        runtime = ToolLocalTaskRuntime(client, dispatcher)
        runtime._watch_trajectory({"operations": [{
            "path": ".sessions/999/agents/m_other/system/trajectory.jsonl",
            "content": TOOL_LINE,
        }]})
        self.assertFalse(result.get("_agent_outputs"))
        dispatcher._stop.set()

    def test_miss_message_media_is_observed_without_replay(self) -> None:
        result = _result()
        client = _client(result)
        dispatcher = ToolLocalDispatcher(client)
        runtime = ToolLocalTaskRuntime(client, dispatcher)
        dispatcher._conversations["38453514573969922"] = runtime

        message = {"body": {"cmd_call": {
            "agent_meta": {
                "agent_id": "b12d6ee2", "agent_type": "main_agent",
                "conversation_id": "38453514573969922",
                "msg_id": "b12d6ee2:2486453415456344:1044603:message:7",
                "sandbox_id": "sandbox-916918d3",
            },
            "id": "append_workspace_trajectory_memory_x",
            "name": "local.workspace.apply",
            "input": json.dumps({"operations": [{
                "path": ".sessions/38453514573969922/agents/m_exec/system/trajectory.jsonl",
                "content": TOOL_LINE,
            }]}),
        }}}
        dispatcher._handle_agent_miss("b12d6ee2", message)

        self.assertIn(SHORT_LINK, "\n".join(result.get("_agent_outputs") or []))
        # 默认不重放命令（SSE 主人还在执行），观察媒体不改变这个约定。
        self.assertEqual(dispatcher.miss_tool_calls, 0)
        # 补投泵的分发路径仍应在：同一条消息不重复观察。
        count = len(result["_agent_outputs"])
        dispatcher._handle_agent_miss("b12d6ee2", message)
        self.assertEqual(len(result["_agent_outputs"]), count)

    def test_agent_short_link_delivers_after_grace(self) -> None:
        result = _result(outputs=[TOOL_LINE])
        client = _client(result)
        with unittest.mock.patch.dict("os.environ", {"DOUBAO_AGENT_LINK_GRACE_SECONDS": "0"}):
            # 首见只记时间（给宿主链路的 vid 一个补上的机会）。
            self.assertFalse(client._video_ready(result, True))
            with unittest.mock.patch(
                "doubao_proxy.client.reference_media.urlopen",
                lambda *a, **k: _ProbeResponse("video/mp4"),
            ):
                self.assertTrue(client._video_ready(result, True))
        self.assertEqual(result["video_urls"], [SHORT_LINK])
        self.assertEqual(result["media_source"], "prose_link")

    def test_scattered_chain_url_does_not_deliver(self) -> None:
        result = _result(texts=["成片地址 " + SHORT_LINK])
        client = _client(result)
        with unittest.mock.patch.dict("os.environ", {"DOUBAO_AGENT_LINK_GRACE_SECONDS": "0"}):
            self.assertFalse(client._video_ready(result, True))
            self.assertFalse(client._video_ready(result, True))
        self.assertFalse(result.get("video_urls"))

    def test_prose_link_survives_original_preference(self) -> None:
        result = _result(outputs=[TOOL_LINE])
        result.update(status="succeeded", media_source="prose_link", video_urls=[SHORT_LINK])
        result["media_urls"] = [SHORT_LINK]
        result["urls"] = [SHORT_LINK]
        client = _client(result)

        out = client._apply_media_preference(
            "video", result, {"watermark": False}, deadline=time.monotonic() + 1)

        self.assertEqual(out["status"], "succeeded")
        self.assertEqual(out["video_urls"], [SHORT_LINK])
        self.assertEqual(out["errors"], [])
        self.assertNotIn("_agent_outputs", out)

    def test_canvas_failure_keeps_prose_link(self) -> None:
        # 链路给了 vid 但 canvas 原始资源拉不到：留着已验证的成片短链，别整轮判死。
        result = _result(outputs=[TOOL_LINE])
        result.update(status="succeeded", media_source="prose_link", video_urls=[SHORT_LINK])
        result["media_urls"] = [SHORT_LINK]
        result["urls"] = [SHORT_LINK]
        result["_video_assets"] = [{"vid": "v" + "0" * 24}]
        client = _client(result)

        def pending(*args, **kwargs):
            raise OriginalMediaPending("no canvas")

        client._select_original_media = pending  # type: ignore[method-assign]
        with unittest.mock.patch.dict(
                "os.environ", {"DOUBAO_ORIGINAL_WAIT_SECONDS": "0"}):
            out = client._apply_media_preference(
                "video", result, {"watermark": False}, deadline=time.monotonic() + 1)

        self.assertEqual(out["status"], "succeeded")
        self.assertEqual(out["video_urls"], [SHORT_LINK])
        self.assertEqual(out["errors"], [])

    def test_disconnect_keeps_pump_grace(self) -> None:
        client = _client(_result())
        dispatcher = ToolLocalDispatcher(client)
        dispatcher.register_agent("b12d6ee2", "sandbox-916918d3")
        dispatcher._handle_sandbox_command({}, {
            "name": "sandbox",
            "input": json.dumps({
                "type": 2,
                "disconnect": {"agent_id": "b12d6ee2", "sandbox_id": "sandbox-916918d3"},
            }),
        })
        self.assertNotIn("b12d6ee2", dispatcher.agent_ids)
        self.assertIn("b12d6ee2", dispatcher._retired_agents)
        dispatcher._stop.set()


if __name__ == "__main__":
    unittest.main()
