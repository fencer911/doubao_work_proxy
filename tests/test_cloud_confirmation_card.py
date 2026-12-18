"""确认选项卡的无人应答回归测试。

覆盖三个真实投递通道：聊天 SSE 的云端通知、agent 轨迹里的 interaction.ask、
链路历史卡片。判据只有一个：上游接受结构化答案，卡片等待才会解除；聊天里
补一句「按要求生成」不算答卡。
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_proxy.client import DoubaoClient  # noqa: E402
from doubao_proxy.interaction import _extract_interaction_clarifies  # noqa: E402
from doubao_proxy.runtime import ToolLocalRuntime  # noqa: E402
from doubao_proxy.sse import consume_sse  # noqa: E402

CONVERSATION = "38453028409134082"
CLARIFY = "8cb5d8b5-d638-43ff-9fcd-ea7f2e507bd7"
QUESTIONS = [{
    "display_message": "是否按以上参数开始生成视频？",
    "header": "生成确认",
    "multi_select": False,
    "options": [
        {"description": "确认后开始后台生成。", "label": "按要求生成", "option_id": "generate"},
        {"description": "暂停执行。", "label": "暂不生成", "option_id": "cancel"},
    ],
    "question_id": "video_confirm",
}]


def card_notify(operation=1, conversation=CONVERSATION, ttl_ms=60000, clarify=CLARIFY,
                age_ms=0):
    return {
        "cmd": 110002,
        "downlink_body": {"general_interaction_ask_notify": {
            "conversation_id": conversation,
            "thread_id": "thread-1",
            "operation": operation,
            "update_time_ms": str(int(time.time() * 1000) - age_ms),
            "ttl_ms": str(ttl_ms),
            "blocks": [{
                "block_id": "block-1",
                "block_type": 10082,
                "content": {"interaction_ask_block": {
                    "clarify_id": clarify,
                    "status": 1,
                    "questions": QUESTIONS,
                }},
            }],
        }},
    }


def sse_lines(*payloads):
    lines = []
    for payload in payloads:
        lines.extend(["event: DOWNLINK_CMD", "data: " + json.dumps(payload), ""])
    return lines


class FakeSSE:
    def __init__(self, lines):
        self._lines = lines
        self.headers = {"Content-Type": "text/event-stream"}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self._lines)

    def close(self):
        pass


class GatedSSE(FakeSSE):
    """前半段立刻给出，后半段等测试放行——模拟会话流在回执后一直开着。"""

    def __init__(self, first, later):
        super().__init__([])
        self._first = first
        self._later = later
        self.gate = threading.Event()
        self.closed = False

    def __iter__(self):
        yield from self._first
        self.gate.wait(5)
        yield from self._later

    def close(self):
        self.closed = True
        self.gate.set()


class ConfirmationCardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.uploaded: list[tuple[str, dict]] = []
        self.sequence: list[str] = []
        self.accept = True
        client = SimpleNamespace(
            config=SimpleNamespace(tool_device_id="fixture", tool_workspace_root=self.tmp.name),
            _active_conversation_id=CONVERSATION,
            _execution_environment_mode="",
        )
        self.runtime = ToolLocalRuntime(client)

        def upload(path, body, **kwargs):
            self.uploaded.append((path, body))
            self.sequence.append("upload")
            return self.accept

        self.runtime._upload = upload
        self.client = object.__new__(DoubaoClient)
        self.client.transport = "http"
        self.client._active_conversation_id = CONVERSATION
        self.client._active_tool_runtime = self.runtime
        self.client._stream_sandbox = ""
        self.client._generation_prompt = ""

    def tearDown(self):
        self.client._stop_chat_watchers()
        self.runtime._stop.set()
        self.tmp.cleanup()

    def answer_block(self, index=-1):
        _path, body = self.uploaded[index]
        return json.loads(
            body["ask_human_result"]["InteractionAsk"]["interaction_ask_block_json"])

    def test_sse_card_is_answered_mid_stream_without_a_click(self):
        # 卡片事件一到就提交结构化答案，且发生在后来的全量消息通知之前；
        # 全过程没有人工点击，也没有等流结束才补发。
        handler = self.client._handle_media_sse_event

        def spy(event, data):
            self.sequence.append("event:" + str(event))
            handler(event, data)

        self.client._handle_media_sse_event = spy
        lines = [
            "event: SSE_ACK",
            'data: {"event_type": 1, "event_data": {"conversation_id": "%s"}}' % CONVERSATION,
            "",
            "event: DOWNLINK_CMD",
            "data: " + json.dumps(card_notify()),
            "",
            "event: FULL_MSG_NOTIFY",
            'data: {"event_type": 2, "event_data": {"conversation_id": "%s"}}' % CONVERSATION,
            "",
        ]
        self.client._open = lambda *args, **kwargs: FakeSSE(lines)
        result = self.client._post_sse("/chat/completion", {}, stop_after_downlink=False)

        self.assertEqual(result["conversation_id"], CONVERSATION)
        self.assertIn("event:DOWNLINK_CMD", self.sequence)
        self.assertIn("event:2", self.sequence)
        self.assertLess(self.sequence.index("upload"), self.sequence.index("event:2"))
        path, body = self.uploaded[0]
        self.assertEqual(path, "/alice/office/tool_local/upload_ask_human_result")
        # 云端通用卡片按原生提交，不带 sandbox_id。
        self.assertNotIn("sandbox_id", body)
        self.assertEqual(body["ask_human_result"]["tool_call_id"], CLARIFY)
        block = self.answer_block()
        self.assertEqual(block["status"], 2)
        question = block["questions"][0]
        self.assertEqual(question["answer"]["status"], 2)
        self.assertEqual(question["answer"]["selected_option_ids"], ["generate"])
        self.assertEqual(self.runtime.answered_cards, 1)

    def test_duplicate_delivery_and_hidden_card_are_not_resubmitted(self):
        card = card_notify()
        consume_sse(
            sse_lines(card, card),
            stop_after_downlink=True,
            on_event=self.client._handle_media_sse_event,
        )
        self.assertEqual(len(self.uploaded), 1)

        consume_sse(
            sse_lines(card_notify(operation=2, clarify="hidden-card")),
            stop_after_downlink=True,
            on_event=self.client._handle_media_sse_event,
        )
        self.assertEqual(len(self.uploaded), 1)
        self.assertIn("hidden-card", self.runtime._resolved_interactions)

    def test_other_conversation_and_expired_cards_are_ignored(self):
        consume_sse(
            sse_lines(card_notify(conversation="999")),
            stop_after_downlink=True,
            on_event=self.client._handle_media_sse_event,
        )
        consume_sse(
            sse_lines(card_notify(ttl_ms=1000, age_ms=60000)),
            stop_after_downlink=False,
            on_event=self.client._handle_media_sse_event,
        )
        self.assertEqual(self.uploaded, [])
        self.assertEqual(self.runtime.answered_cards, 0)

    def test_card_arriving_before_conversation_binding_is_still_answered(self):
        # 卡片可能先于 FULL_MSG_NOTIFY 到达；它属于本轮流，不能被当成别人的卡丢掉。
        self.client._active_conversation_id = ""
        consume_sse(
            sse_lines(card_notify()),
            stop_after_downlink=True,
            on_event=self.client._handle_media_sse_event,
        )
        self.assertEqual(self.client._active_conversation_id, CONVERSATION)
        self.assertEqual(len(self.uploaded), 1)
        self.assertEqual(self.runtime.answered_cards, 1)

    def test_conversation_stream_stays_open_and_answers_a_late_card(self):
        # 老路径在首个回执后就断开，卡片随后到达也没人接；120 秒窗口内
        # 这条会话流必须留在后台继续读，卡片一到就当场作答。
        self.client.config = SimpleNamespace(timeout=5)
        ack = ["event: SSE_ACK",
               'data: {"event_type": 1, "event_data": {"conversation_id": "%s"}}' % CONVERSATION,
               ""]
        late_card = sse_lines(card_notify())
        response = GatedSSE(ack, late_card)
        self.client._open = lambda *args, **kwargs: response

        started = time.monotonic()
        result = self.client._post_sse(
            "/chat/completion", {}, stop_after_downlink=True, keep_open=True)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(result["conversation_id"], CONVERSATION)
        self.assertEqual(self.uploaded, [])

        response.gate.set()
        deadline = time.monotonic() + 3.0
        while not self.uploaded and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(self.uploaded), 1)
        self.assertEqual(
            self.uploaded[0][1]["ask_human_result"]["tool_call_id"], CLARIFY)
        self.assertEqual(self.runtime.answered_cards, 1)
        self.assertEqual(self.uploaded[0][0],
                         "/alice/office/tool_local/upload_ask_human_result")

        self.client._stop_chat_watchers()
        self.assertEqual(self.client._chat_watchers, [])
        self.assertTrue(response.closed)

    def test_rejected_upload_keeps_card_pending_and_blocks_text_follow_up(self):
        self.accept = False
        outcome = self.runtime.answer_interaction_card(card_notify()["downlink_body"][
            "general_interaction_ask_notify"]["blocks"][0]["content"]["interaction_ask_block"])
        self.assertEqual(outcome, "failed")
        self.assertEqual(len(self.uploaded), 3)
        self.assertEqual(self.runtime.answered_cards, 0)

        chain = {"messages": [{
            "conversation_id": CONVERSATION, "user_type": 2,
            "content_block": [{"content": {"elapsed_block": {}}}],
        }]}
        pending = {"stream_text": "参数已就绪，是否按以上参数开始生成？可以回复：按要求生成 / 暂不生成"}
        self.assertEqual(
            self.client._stream_confirmation_reply(pending, chain, set()), ("", ""))

        # 上游恢复后重试成功，才计入已答。
        self.accept = True
        self.assertEqual(
            self.runtime.answer_interaction_card(card_notify()["downlink_body"][
                "general_interaction_ask_notify"]["blocks"][0]["content"]["interaction_ask_block"]),
            "answered")
        self.assertEqual(self.runtime.answered_cards, 1)
        self.assertEqual(len(self.uploaded), 4)

    def test_card_behind_numeric_event_type_is_still_answered(self):
        # 信封带数字 event_type 时事件键会变成 "3"，只按事件键分派就整条漏卡；
        # 这里按负载结构识别，同时事件名仍然认 DOWNLINK_CMD。
        notify = card_notify()
        self.client._open = lambda *args, **kwargs: FakeSSE([
            "event: DOWNLINK_CMD",
            'data: ' + json.dumps({"event_type": 3, "event_data": notify}),
            "",
        ])
        result = self.client._post_sse("/chat/completion", {}, stop_after_downlink=False)
        self.assertEqual(len(self.uploaded), 1)
        self.assertEqual(result["downlink_commands"], [notify])
        self.assertEqual(
            self.uploaded[0][1]["ask_human_result"]["tool_call_id"], CLARIFY)

    def test_card_block_inside_message_notify_is_answered(self):
        # FULL_MSG_NOTIFY 会带整条消息全文，卡片块直接嵌在消息里
        # （没有 cmd=110002 外壳），同样当场应答。
        payload = {
            "conversation_id": CONVERSATION,
            "messages": [{
                "conversation_id": CONVERSATION,
                "user_type": 2,
                "content_block": [{
                    "block_type": 10082,
                    "content": {"interaction_ask_block": {
                        "clarify_id": CLARIFY, "status": 1, "questions": QUESTIONS}},
                }],
            }],
        }
        consume_sse(
            ["event: 2", 'data: ' + json.dumps({"event_type": 2, "event_data": payload}), ""],
            stop_after_downlink=False,
            on_event=self.client._handle_media_sse_event,
        )
        self.assertEqual(len(self.uploaded), 1)
        path, body = self.uploaded[0]
        self.assertEqual(path, "/alice/office/tool_local/upload_ask_human_result")
        self.assertNotIn("sandbox_id", body)
        self.assertEqual(self.answer_block()["status"], 2)

    def test_card_from_another_conversation_is_ignored(self):
        payload = {
            "conversation_id": "999",
            "messages": [{"user_type": 2, "content_block": [{"content": {
                "interaction_ask_block": {
                    "clarify_id": "other-card", "status": 1, "questions": QUESTIONS}}}]}],
        }
        consume_sse(
            ["event: 2", 'data: ' + json.dumps(payload), ""],
            stop_after_downlink=False,
            on_event=self.client._handle_media_sse_event,
        )
        self.assertEqual(self.uploaded, [])

    def trajectory(self, entries, session=CONVERSATION):
        return {"operations": [{
            "type": "write_file",
            "path": ".sessions/%s/agents/m_0cw/system/trajectory.jsonl" % session,
            "mode": "append",
            "content": "\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries),
        }]}

    def assistant_with_card(self):
        return {
            "role": "assistant",
            "content": "已读完规范。是否按以上参数开始生成视频？",
            "tool_calls": [{
                "id": CLARIFY,
                "type": "function",
                "function": {"name": "interaction.ask", "arguments": {"questions": QUESTIONS}},
            }],
        }

    def test_trajectory_interaction_ask_is_answered_instead_of_text(self):
        self.runtime._watch_trajectory(self.trajectory([self.assistant_with_card()]))
        self.assertEqual(len(self.uploaded), 1)
        self.assertEqual(self.uploaded[0][1]["ask_human_result"]["tool_call_id"], CLARIFY)
        self.assertEqual(self.runtime.answered_cards, 1)
        self.assertFalse(self.runtime.confirmation_pending)
        self.assertTrue(self.runtime.has_confirmation_card)

        # 同一份轨迹再次追加（重连/重放）不得再答一次。
        self.runtime._watch_trajectory(self.trajectory([self.assistant_with_card()]))
        self.assertEqual(len(self.uploaded), 1)

    def test_trajectory_with_existing_answer_does_not_reanswer_or_text_follow_up(self):
        answered = {"role": "tool", "tool_call_id": CLARIFY,
                    "content": 'Your questions have been answered: "是否按以上参数开始生成视频？"="按要求生成"'}
        self.runtime._watch_trajectory(self.trajectory([self.assistant_with_card(), answered]))
        self.assertEqual(self.uploaded, [])
        self.assertIn(CLARIFY, self.runtime._resolved_interactions)
        self.assertFalse(self.runtime.confirmation_pending)

        chain = {"messages": [{"conversation_id": CONVERSATION, "user_type": 2,
                               "content_block": [{"content": {"elapsed_block": {}}}]}]}
        self.assertEqual(
            self.client._stream_confirmation_reply({}, chain, set()), ("", ""))

    def test_trajectory_timeout_result_is_not_mistaken_for_an_answer(self):
        # interaction.ask 在 agent 侧只等 120 秒；超时后轨迹里落的是这句说明。
        # 把它当成「已答」会同时封掉结构化提交和聊天续接两条恢复路径。
        timed_out = {
            "role": "tool", "tool_call_id": CLARIFY,
            "content": "No response after 120s — the user may be away from keyboard. "
                       "Proceed using your best judgment.",
        }
        self.runtime._watch_trajectory(
            self.trajectory([self.assistant_with_card(), timed_out]))
        self.assertEqual(self.uploaded, [])
        self.assertIn(CLARIFY, self.runtime._resolved_interactions)
        self.assertIn(CLARIFY, self.runtime._expired_interactions)
        self.assertFalse(self.runtime.has_confirmation_card)

        # 超时的卡不再接受应答：轨迹重放或链路补答都只能拿到 resolved，
        # 且不能把 has_confirmation_card 重新竖回来。
        self.runtime._watch_trajectory(self.trajectory([self.assistant_with_card()]))
        self.assertEqual(
            self.runtime.answer_interaction_card(
                {"clarify_id": CLARIFY, "status": 1, "questions": QUESTIONS}),
            "resolved")
        self.assertEqual(self.uploaded, [])
        self.assertFalse(self.runtime.has_confirmation_card)

        # agent 超时后会改口让用户「回复按要求生成」——这时必须放行聊天续接。
        self.runtime._watch_trajectory(self.trajectory([{
            "role": "assistant",
            "content": "生成确认尚未收到回复，按流程暂不提交视频生成。"
                       "你回来后回复「按要求生成」，我就直接开始后台制作。",
        }]))
        self.assertTrue(self.runtime.confirmation_pending)
        chain = {"messages": [{
            "conversation_id": CONVERSATION, "user_type": 2,
            "content_block": [{"content": {"elapsed_block": {}}}],
        }]}
        self.assertEqual(
            self.client._stream_confirmation_reply({}, chain, set()),
            ("按要求生成", "trajectory:" + CONVERSATION))

    def test_answered_card_keeps_text_follow_up_blocked(self):
        answered = {"role": "tool", "tool_call_id": CLARIFY,
                    "content": 'Your questions have been answered: "是否按以上参数开始生成视频？"="按要求生成"'}
        self.runtime._watch_trajectory(self.trajectory([self.assistant_with_card(), answered]))
        self.assertEqual(self.uploaded, [])
        self.assertNotIn(CLARIFY, self.runtime._expired_interactions)
        self.assertTrue(self.runtime.has_confirmation_card)

    def test_trajectory_from_another_session_is_ignored(self):
        self.runtime.client._active_conversation_id = CONVERSATION
        self.runtime._watch_trajectory(self.trajectory([self.assistant_with_card()], session="999"))
        self.assertEqual(self.uploaded, [])
        self.assertFalse(self.runtime.has_confirmation_card)

    def test_chain_native_block_shape_is_recognized_and_terminal_state_wins(self):
        card = {"clarify_id": CLARIFY, "status": 1, "questions": QUESTIONS}

        def message(card_value, index):
            return {
                "conversation_id": CONVERSATION, "user_type": 2, "index_in_conv": str(index),
                "content_blocks_v2": [{
                    "block_type": 10082,
                    "content": {"interaction_ask_block": card_value},
                }],
            }

        chain = {"messages": [message(card, 0)]}
        found = _extract_interaction_clarifies(chain)
        self.assertEqual([item["clarify_id"] for item in found], [CLARIFY])

        answered = {**card, "status": 2, "questions": [{**QUESTIONS[0], "answer": {
            "status": 2, "question_id": "video_confirm", "selected_option_ids": ["generate"]}}]}
        chain["messages"].append(message(answered, 2))
        self.assertEqual(_extract_interaction_clarifies(chain), [])


if __name__ == "__main__":
    unittest.main()
