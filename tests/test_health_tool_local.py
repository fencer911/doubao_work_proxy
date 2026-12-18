"""/health 的工具链计数快照。

线上排障最常发生在请求刚发出、卡片还没到位的那几分钟：这时任务还在跑，
旧实现只读 `_last_tool_local`（结束才写），返回永远是 null，看不出补投泵
有没有起来、卡片有没有被接住。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_proxy.server import _tool_local_snapshot  # noqa: E402

LAST = {"answered_cards": 2}


class ToolLocalSnapshot(unittest.TestCase):
    def test_prefers_live_counts_while_running(self):
        client = SimpleNamespace(live_tool_local=lambda: {"answered_cards": 1, "active_tasks": 1})
        self.assertEqual(_tool_local_snapshot(client), {"answered_cards": 1, "active_tasks": 1})

    def test_falls_back_to_last_result_when_idle(self):
        # live_tool_local() 在空闲时返回上一次结果；这里确认快照不吞掉它
        client = SimpleNamespace(live_tool_local=lambda: LAST, _last_tool_local=LAST)
        self.assertEqual(_tool_local_snapshot(client)["answered_cards"], 2)

    def test_survives_exception_and_missing_attribute(self):
        def boom():
            raise RuntimeError("boom")

        broken = SimpleNamespace(live_tool_local=boom, _last_tool_local={"commands": 3})
        self.assertEqual(_tool_local_snapshot(broken), {"commands": 3})
        self.assertIsNone(_tool_local_snapshot(SimpleNamespace()))


class LiveToolLocalMerge(unittest.TestCase):
    def test_merges_concurrent_tasks_and_flags_any_confirmation(self):
        import tempfile

        from doubao_proxy.client import DoubaoClient
        from doubao_proxy.config import Config

        with tempfile.TemporaryDirectory() as root:
            client = DoubaoClient(Config(
                base_url="https://example.invalid", query="", headers={}, cookie="",
                timeout=5, body_template=None, transport="http", cdp_url="",
                cdp_target_id="", bot_id="fixture", generation_mode="protocol",
                bdms_profile=None, bdms_page_id=1, bdms_aid=0,
                bdms_sdk_version="1.0.0", ms_token="", user_agent="fixture",
                tool_local_enabled=True, tool_device_id="device-fixture",
                tool_workspace_root=root,
            ))
            first = SimpleNamespace(summary=lambda: {
                "commands": 1, "answered_cards": 1, "confirmation_seen": False,
                "sandbox_connects": 1, "last_seq": 3})
            second = SimpleNamespace(summary=lambda: {
                "commands": 2, "answered_cards": 0, "confirmation_seen": True,
                "sandbox_connects": 0, "last_seq": 9})
            client._live_tool_locals = {1: first, 2: second}
            merged = client.live_tool_local()
            self.assertEqual(merged["commands"], 3)
            self.assertEqual(merged["answered_cards"], 1)
            self.assertTrue(merged["confirmation_seen"])
            self.assertEqual(merged["active_tasks"], 2)
            # 全部结束后退回上一次结果（从未跑完过，应为 None）
            client._live_tool_locals = {}
            self.assertIsNone(client.live_tool_local())


if __name__ == "__main__":
    unittest.main()
