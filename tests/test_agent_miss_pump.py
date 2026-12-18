"""补投泵（fetch_agent_miss）与卡片应答归一化的回归测试。

不联网：直接喂一条 fetch_agent_miss 风格的 agent 消息，验证它被重新送进
命令/tool_call 分发链，并且卡片应答块能消费 display_option 形态的选项。
"""
from __future__ import annotations

import json
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_proxy.interaction import build_interaction_answer_block  # noqa: E402
from doubao_proxy.runtime import ToolLocalDispatcher  # noqa: E402

QUESTIONS = [
    {
        "display_message": "你希望这段视频多长？",
        "display_option": [
            {"description": "", "label": "5秒", "option_id": "5s"},
            {"description": "", "label": "10秒", "option_id": "10s"},
        ],
        "header": "视频时长",
        "question_id": "video_duration",
    }
]


class _Config:
    tool_device_id = "2486453415456344"
    tool_workspace_root = "."
    timeout = 30


class _Client:
    config = _Config()
    _stream_sandbox = ""
    _active_conversation_id = ""


class AgentMissPumpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dispatcher = ToolLocalDispatcher(_Client())
        self.tool_events: list[dict] = []
        self.command_events: list[dict] = []
        self.dispatcher._handle_tool_call = self.tool_events.append  # type: ignore[method-assign]
        self.dispatcher._handle_command = self.command_events.append  # type: ignore[method-assign]

    def _message(self, tool_name: str | None, *, seq: int = 2) -> dict:
        meta = {
            "agent_id": "35dcb5e8-1f30-4e6a-a2e1-b8f4275b9100",
            "agent_type": "main_agent",
            "conversation_id": "38451770651139074",
            "msg_id": "35dcb5e8:2486453415456344:1044603:message:%d" % seq,
            "sandbox_id": "sandbox-3b325960",
            "seq": seq,
        }
        if tool_name:
            return {"body": {"tool_call": {
                "agent_meta": meta,
                "id": "ec4da191-7403-41a1-8383-9b1e265fb92f",
                "name": tool_name,
                "input": json.dumps({"questions": QUESTIONS}),
                "option": {"conversation_id": "38451770651139074"},
            }}}
        return {"body": {"cmd_call": {
            "agent_meta": meta,
            "id": "init_agent_workspace_1",
            "name": "local.workspace.apply",
            "input": "{}",
            "need_ack": False,
        }}}

    def test_tool_call_is_redispatched_with_sandbox(self) -> None:
        self.dispatcher._handle_agent_miss("35dcb5e8", self._message("interaction.ask"))
        self.assertEqual(len(self.tool_events), 1)
        event = self.tool_events[0]
        self.assertEqual(event["event_type"], 1)
        self.assertEqual(event["sandbox_id"], "sandbox-3b325960")
        self.assertEqual(event["tool_call"]["name"], "interaction.ask")
        self.assertEqual(self.dispatcher.miss_tool_calls, 1)

    def test_same_message_is_dispatched_once(self) -> None:
        message = self._message("interaction.ask")
        self.dispatcher._handle_agent_miss("35dcb5e8", message)
        self.dispatcher._handle_agent_miss("35dcb5e8", message)
        self.assertEqual(len(self.tool_events), 1)

    def test_command_message_goes_to_command_path(self) -> None:
        # 默认不重放命令（SSE 主人已经在执行），全量接管时才进命令通道。
        self.dispatcher._handle_agent_miss("35dcb5e8", self._message(None))
        self.assertEqual(self.command_events, [])
        with unittest.mock.patch.dict("os.environ", {"DOUBAO_AGENT_MISS_REPLAY_ALL": "1"}):
            self.dispatcher._handle_agent_miss("35dcb5e8", self._message(None, seq=3))
        self.assertEqual(len(self.command_events), 1)
        self.assertEqual(self.command_events[0]["event_type"], 2)
        self.assertEqual(
            self.command_events[0]["command"]["name"], "local.workspace.apply"
        )

    def test_other_tool_calls_are_not_taken_over(self) -> None:
        # Bash/Read 由 SSE 主人执行；重放会重复执行，默认不接管。
        self.dispatcher._handle_agent_miss("35dcb5e8", self._message("Bash"))
        self.assertEqual(self.tool_events, [])
        self.assertEqual(self.dispatcher.miss_tool_calls, 0)

    def test_miss_workspace_apply_registers_exec_agent_without_replay(self) -> None:
        # 桌面端占住 SSE 时，执行子 agent 的 id 只出现在 miss 队列的
        # workspace.apply 轨迹路径里；默认不重放命令，但必须登记子 agent，
        # 否则它队列里的 interaction.ask 永远拉不到。
        message = self._message(None)
        message["body"]["cmd_call"]["input"] = json.dumps({"operations": [{
            "type": "write_file",
            "path": ".sessions/38451770651139074/agents/m_exec01/system/trajectory.jsonl",
            "mode": "append",
            "content": json.dumps({"role": "assistant", "content": "开始准备"}),
        }]})
        self.dispatcher._handle_agent_miss("35dcb5e8", message)
        self.assertEqual(self.command_events, [])
        self.assertEqual(self.dispatcher.agent_ids.get("m_exec01"), "sandbox-3b325960")
        self.dispatcher._stop.set()

    def test_answer_block_accepts_display_option(self) -> None:
        block = build_interaction_answer_block("card-1", QUESTIONS)
        answer = block["questions"][0]["answer"]
        self.assertEqual(answer["selected_option_ids"], ["5s"])

    def test_chain_reply_unique_key_is_agent_id(self) -> None:
        # 桌面端占住 SSE 时拿不到 sandbox connect，agent_id 只能从链路里取；
        # 实测它与 connect 命令给出的 agent id 一致。
        from doubao_proxy.generation import _chain_agent_ids

        chain = {"messages": [
            {"index_in_conv": 1, "ext": {"reply_unique_key": "1e36cebe-d373-48a8-9a6d-14670b3999a4"}},
            {"index_in_conv": 2, "ext": {"reply_unique_key": "1e36cebe-d373-48a8-9a6d-14670b3999a4"}},
            {"index_in_conv": 3, "ext": {}},
        ]}
        self.assertEqual(_chain_agent_ids(chain), ["1e36cebe-d373-48a8-9a6d-14670b3999a4"])
        self.assertEqual(_chain_agent_ids({}), [])

    def test_register_agent_starts_pump_once(self) -> None:
        self.dispatcher.register_agent("1e36cebe-d373-48a8-9a6d-14670b3999a4", "sandbox-3b325960")
        first = self.dispatcher._miss_thread
        self.assertIsNotNone(first)
        self.assertEqual(self.dispatcher.agent_ids.get(
            "1e36cebe-d373-48a8-9a6d-14670b3999a4"), "sandbox-3b325960")
        self.dispatcher.register_agent("1e36cebe-d373-48a8-9a6d-14670b3999a4", "")
        self.assertIs(self.dispatcher._miss_thread, first)
        self.dispatcher._stop.set()

    def test_trajectory_path_registers_main_agent_and_pump_polls_it(self) -> None:
        # 桌面端占住 SSE、链路又还没物化主 agent 时，任务进行中唯一能拿到的
        # 主 agent id 就在 workspace.apply 的轨迹路径里；登记后补投泵必须按它拉。
        import time

        from doubao_proxy.runtime import ToolLocalTaskRuntime

        client = _Client()
        client._active_conversation_id = "3845"
        fetched: list[str] = []

        def post_json(path, body, **kwargs):
            if path.endswith("/msg/fetch_agent_miss"):
                fetched.append(str(body.get("agent_id")))
            return {"data": {"msgs": []}}

        client._post_json = post_json  # type: ignore[attr-defined]
        dispatcher = ToolLocalDispatcher(client)
        runtime = ToolLocalTaskRuntime(client, dispatcher)
        request = {"operations": [{
            "type": "write_file",
            "path": ".sessions/3845/agents/m_0cweVHBgAWs/system/trajectory.jsonl",
            "mode": "append",
            "content": json.dumps({"role": "assistant", "content": "开始准备"}),
        }]}
        runtime._watch_trajectory(request, "sandbox-3b325960")

        self.assertEqual(dispatcher.agent_ids.get("m_0cweVHBgAWs"), "sandbox-3b325960")
        deadline = time.monotonic() + 3.0
        while not fetched and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(fetched, ["m_0cweVHBgAWs"])
        dispatcher._stop.set()

        # 别的会话的轨迹不登记（同一 adapter 并发时不能张冠李戴）。
        runtime._watch_trajectory({"operations": [{
            "path": ".sessions/999/agents/m_other/system/trajectory.jsonl",
            "content": "",
        }]}, "")
        self.assertNotIn("m_other", dispatcher.agent_ids)

    def test_stream_confirmation_replies_first_option(self) -> None:
        # 「确认后开始生成」这类卡片不是本地工具调用，链路正文又很晚才物化，
        # 只能从 chat 流的 texts 当场判定；选项一律取第一个「按要求生成」。
        from doubao_proxy.client import DoubaoClient

        client = object.__new__(DoubaoClient)
        pending = {"messages": [
            {"conversation_id": "c1", "user_type": "1", "content_block": []},
            {"conversation_id": "c1", "user_type": "2",
             "content_block": [{"content": {"elapsed_block": {"visible": False}}}]},
        ]}
        result = {"texts": ["以上参数和分镜方案是否符合你的预期？确认后我将立即生成这段 5 秒视频。"]}
        reply, key = client._stream_confirmation_reply(result, pending, set())
        self.assertEqual(reply, "按要求生成")
        self.assertTrue(key.startswith("stream:"))
        self.assertEqual(client._stream_confirmation_reply(result, pending, {key}), ("", ""))
        settled = {"messages": [
            {"conversation_id": "c1", "user_type": "2",
             "content_block": [{"content": {"text_block": {"text": "是否生成？"}}}]},
        ]}
        self.assertEqual(client._stream_confirmation_reply(result, settled, set()), ("", ""))

    def test_quiet_window_answers_confirmation_card(self) -> None:
        # 拿不到正文时（链路还没物化），答完卡片后 agent 静默 = 它在等确认。
        import time as _time
        from types import SimpleNamespace

        from doubao_proxy.client import DoubaoClient

        client = object.__new__(DoubaoClient)
        pending = {"messages": [
            {"conversation_id": "c1", "user_type": "2",
             "content_block": [{"content": {"elapsed_block": {"visible": False}}}]},
        ]}
        client._active_tool_runtime = SimpleNamespace(
            answered_cards=1, last_agent_activity=_time.monotonic() - 40)
        reply, key = client._stream_confirmation_reply({}, pending, set())
        self.assertEqual(reply, "按要求生成")
        self.assertEqual(key, "quiet:c1")
        self.assertEqual(client._stream_confirmation_reply({}, pending, {key}), ("", ""))
        # 没答过卡片就不猜（避免打断正常的长时间生成）
        client._active_tool_runtime = SimpleNamespace(
            answered_cards=0, last_agent_activity=_time.monotonic() - 40)
        self.assertEqual(client._stream_confirmation_reply({}, pending, set()), ("", ""))

    def test_trajectory_watch_detects_confirmation_without_any_answered_card(self) -> None:
        # 参数齐全的请求（如首帧用例）不会有参数卡片，answered_cards 一直是 0，
        # 静默窗口被这道门挡住；agent 自己那句话会实时写进 trajectory.jsonl，
        # 用它可以不依赖静默窗口直接判定「在等确认」。
        from doubao_proxy.client import DoubaoClient

        trajectory = "\n".join([
            json.dumps({"role": "assistant", "content": "好的，我来准备这段视频。"}),
            json.dumps({"role": "assistant",
                        "content": "以上参数是否符合预期？确认后我将开始生成，请回复「按要求生成」或「暂不生成」。"}),
            json.dumps({"role": "tool", "content": "按要求生成", "tool_call_id": "t1"}),
        ])
        request = {"operations": [{
            "type": "write_file",
            "path": ".sessions/3845/agents/m_0cw/system/trajectory.jsonl",
            "mode": "append",
            "content": trajectory,
        }]}
        self.dispatcher._watch_trajectory(request)
        self.assertTrue(self.dispatcher.confirmation_pending)

        client = object.__new__(DoubaoClient)
        pending = {"messages": [
            {"conversation_id": "c1", "user_type": "2",
             "content_block": [{"content": {"elapsed_block": {"visible": False}}}]},
        ]}
        client._active_tool_runtime = self.dispatcher
        reply, key = client._stream_confirmation_reply({}, pending, set())
        self.assertEqual(reply, "按要求生成")
        self.assertEqual(key, "trajectory:c1")
        self.assertEqual(client._stream_confirmation_reply({}, pending, {key}), ("", ""))

    def test_trajectory_watch_ignores_tool_lines_and_other_files(self) -> None:
        # tool 结果里也会出现「按要求生成」字样（技能文档原文），不能当成问句。
        self.dispatcher._watch_trajectory({"operations": [{
            "path": ".sessions/3845/agents/m_0cw/system/trajectory.jsonl",
            "content": json.dumps({"role": "tool", "content": "请回复「按要求生成」"}),
        }]})
        self.assertFalse(self.dispatcher.confirmation_pending)
        self.dispatcher._watch_trajectory({"operations": [{
            "path": ".sessions/3845/brief.md",
            "content": json.dumps({"role": "assistant", "content": "请回复「按要求生成」"}),
        }]})
        self.assertFalse(self.dispatcher.confirmation_pending)

    def test_question_without_options_falls_back_to_free_text(self) -> None:
        # 素材/文件类询问既没有 options 也没有 allow_text，早先直接放弃应答，
        # 卡片就挂在客户端上等人点；现在按自由文本回默认值，先把流程放行。
        block = build_interaction_answer_block("card-2", [{
            "question_id": "material_pick",
            "display_message": "请选择要使用的素材",
            "question_capability": {"allow_file": True},
        }])
        answer = block["questions"][0]["answer"]
        self.assertEqual(answer["capability_answer"], {"text": "按要求生成"})
        self.assertEqual(block["questions"][0]["type"], 3)


if __name__ == "__main__":
    unittest.main()
