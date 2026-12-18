"""tool-local 运行时：设备流、卡片应答、任务队列与多会话分发。"""
from __future__ import annotations

import json
import os
import queue
import re
import socket
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .errors import DoubaoError, DoubaoTimeoutError, DoubaoToolError
from .interaction import (_is_media_confirmation, _option_label_list,
                          build_interaction_answer_block)
from .local_tools import LocalToolMixin
from .logutil import _log, _log_value
from .sse import iter_sse
from .util import _append_private_jsonl, _json_dumps, _maybe_json


def _desktop_chats_root() -> Path:
    return (Path.home() / "DoubaoWork/chats").resolve()


# 轨迹路径形如 .sessions/<会话>/agents/<agent>/system/trajectory.jsonl：
# 链路要等整轮结束才物化主 agent 的 reply_unique_key，命令却是按设备广播的，
# 这条路径是任务进行中最早能拿到的 agent id。
_TRAJECTORY_PATH_RE = re.compile(r"(?:^|/)\.sessions/([^/]+)/agents/([^/]+)/")

# 执行子 agent 把成片写成 `aka.doubaocdn.com/s/...` 短链，可能出现在 tool 结果的
# 正文、assistant 的 RichMediaCard，或 workspace.apply 追加的轨迹 JSONL 里。
_MEDIA_HOST_HINT = "doubaocdn.com"
_MEDIA_TEXT_LIMIT = 16


def _agent_media_texts(value: Any, depth: int = 0, out: list[str] | None = None) -> list[str]:
    """收出消息里带豆包 CDN 链接的文本片段（正文 / 工具结果 / 轨迹 JSONL）。"""
    if out is None:
        out = []
    if len(out) >= _MEDIA_TEXT_LIMIT or depth > 8:
        return out
    if isinstance(value, str):
        parsed = _maybe_json(value) if value.startswith(("{", "[")) else value
        if parsed is not value:
            return _agent_media_texts(parsed, depth + 1, out)
        if _MEDIA_HOST_HINT in value and value not in out:
            out.append(value[:8000])
        return out
    if isinstance(value, dict):
        for item in value.values():
            _agent_media_texts(item, depth + 1, out)
    elif isinstance(value, list):
        for item in value:
            _agent_media_texts(item, depth + 1, out)
    return out

# interaction.ask 在 agent 侧只等 120 秒；超时后轨迹里留下的是这句说明，不是
# 用户答案。把它当成「已答」会同时封掉结构化应答和聊天续接两条路。
_INTERACTION_TIMEOUT_HINTS = (
    "no response after",
    "away from keyboard",
    "proceed using your best judgment",
    "未收到回复",
    "没有收到回复",
)


def _interaction_timed_out(content: Any) -> bool:
    text = content if isinstance(content, str) else _json_dumps(content)
    lowered = text.lower()
    return any(hint in lowered for hint in _INTERACTION_TIMEOUT_HINTS)


def _agent_miss_grace_seconds() -> float:
    """agent disconnect 后继续拉 fetch_agent_miss 的宽限时长。"""
    try:
        return max(0.0, float(os.environ.get("DOUBAO_AGENT_MISS_GRACE_SECONDS", "1800") or 0))
    except ValueError:
        return 1800.0


def _shutdown_response(response: Any) -> None:
    # Closing an http.client response while another thread reads it can block
    # on the SSL socket lock; shutdown first so the reader returns.
    try:
        sock = response.fp.raw._sock
    except AttributeError:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class ToolLocalRuntime(LocalToolMixin):
    def __init__(self, client: "DoubaoClient") -> None:
        self.client = client
        self.device_id = client.config.tool_device_id
        self.workspace_root = Path(
            client.config.tool_workspace_root
        ).expanduser().resolve()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        # 五个会话同时 resubscribe 同一个 sandbox 时，两线程都可能看到
        # _thread is None 各建一条流；服务端对同设备重复建流会停靠数分钟。
        self._start_lock = threading.Lock()
        self._response: Any = None
        self._error: Exception | None = None
        self.last_event_id = ""
        self.last_seq: int | None = None
        self.sandbox_id = ""
        self.reconnect_count = 0
        self.command_count = 0
        self.tool_call_count = 0
        self.upload_count = 0
        self.upload_error_count = 0
        self._command_results: dict[str, dict[str, Any]] = {}
        self._tool_results: dict[str, dict[str, Any]] = {}
        self._interaction_lock = threading.RLock()
        self._resolved_interactions: set[str] = set()
        # agent 侧 120 秒等不到答案就终态；这张卡之后再也不能按结构化应答。
        self._expired_interactions: set[str] = set()
        self._downloads: dict[str, list[str]] = {}
        # sandbox 绑定：桌面端收到 sandbox(connect) 会拉起本地实例并回报可用，
        # adapter 没有本地实例，但同样必须回报，否则服务端不会把 tool_call
        # （含 interaction.ask 选项卡）路由到这个设备。
        self.sandbox_connects = 0
        self.agent_ids: dict[str, str] = {}
        # sandbox(disconnect) 之后仍保留一段时间的 agent id：执行子 agent 交完成片
        # 就断开，但 fetch_agent_miss 里那条成片消息还没被拉过（见 _retire_agent）。
        self._retired_agents: dict[str, float] = {}
        self.miss_fetches = 0
        self.miss_tool_calls = 0
        # 卡片答完后 agent 会再问一句「确认后开始生成」——那张卡片不在本地工具
        # 队列里、正文也要很久才落库，只能靠「答完卡片后 agent 是否静默」判断。
        self.answered_cards = 0
        # agent 自己的话和 interaction.ask 调用会实时追加进 trajectory.jsonl
        # （workspace.apply 命令）：工具调用按结构化答案提交，纯文本问句才回聊天。
        self.confirmation_pending = False
        self.confirmation_at = 0.0
        self.has_confirmation_card = False
        self.last_agent_activity = 0.0
        # SSE 轨迹写入流的滚动尾部：失败现场精简体直接取这里，
        # 不必事后重建（桌面端占住 SSE 时为空，由 agent_miss 补拉兜底）。
        self.trajectory_tail: deque = deque(maxlen=60)
        # 最近经 agent_miss 到达本机的 tool_call 名字（tool_local 流拿不到卡片时
        # 这是唯一来源）。失败记录里要能直接看出「卡片有没有走这一路」。
        self.recent_tool_calls: deque = deque(maxlen=20)
        # 最近应答过的卡片原文（标题/选项/我们回的答案）：卡片往往只走
        # tool_local 或 agent_miss，链路里根本没有，失败记录必须靠这份留证
        # 才能判断「是没收到卡，还是答错了选项」。
        self.recent_cards: deque = deque(maxlen=10)

    def start(self) -> None:
        if not self.device_id:
            raise DoubaoError(
                "tool-local requires DOUBAO_TOOL_DEVICE_ID_FILE or "
                "DOUBAO_TOOL_DEVICE_ID"
            )
        with self._start_lock:
            # 并发调用只让第一个真正建流，其余等它 became ready 后直接复用。
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run,
                name="doubao-tool-local",
                daemon=True,
            )
            self._thread.start()
            if not self._ready.wait(timeout=min(15, self.client.config.timeout)):
                self.stop()
                raise DoubaoTimeoutError("tool-local stream did not become ready")
            self.raise_if_failed()

    def stop(self) -> None:
        self._stop.set()
        response = self._response
        if response is not None:
            _shutdown_response(response)
        if self._thread is not None:
            self._thread.join(timeout=5)
        if response is not None and (
            self._thread is None or not self._thread.is_alive()
        ):
            try:
                response.close()
            except Exception:
                pass

    def raise_if_failed(self) -> None:
        if self._error is not None:
            raise DoubaoError(f"tool-local runtime failed: {self._error}")

    def resubscribe(self, sandbox_id: str) -> None:
        """用会话真实 sandbox 建流（懒启动）或切换已存活流的订阅。

        工具调用严格按 sandbox 路由（COMMAND 按设备广播，例外）；服务端对
        同设备重复建流会停靠数分钟，所以流只在拿到真实 id 后建立一次。
        并发多会话共享单流，跟随最近一次 resubscribe。
        """
        if sandbox_id and sandbox_id != self.client._stream_sandbox:
            _log("info", "tool_local resubscribe sandbox=%s (was %s)" % (
                sandbox_id, self.client._stream_sandbox or "(none)"))
            self.client._stream_sandbox = sandbox_id
        elif self._thread is not None and self._thread.is_alive():
            # 已在同一 sandbox 上建流：不要为了“重订阅”拆掉健康连接，
            # 拆一次就要等停靠计时，正好错过十几秒后下发的选项卡。
            return
        if self._thread is None or not self._thread.is_alive():
            self.start()
            return
        response = self._response
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    def summary(self) -> dict[str, Any]:
        return {
            "commands": self.command_count,
            "sandbox_connects": self.sandbox_connects,
            "agent_miss_fetches": self.miss_fetches,
            "agent_miss_tool_calls": self.miss_tool_calls,
            "answered_cards": self.answered_cards,
            "confirmation_seen": self.confirmation_pending or self.has_confirmation_card,
            "confirmation_card": self.has_confirmation_card,
            "tool_calls": self.tool_call_count,
            "uploads": self.upload_count,
            "upload_errors": self.upload_error_count,
            "last_seq": self.last_seq,
            "reconnects": self.reconnect_count,
        }

    def downloads_for(self, conversation_id: str) -> list[str]:
        return list(self._downloads.get(conversation_id, []))

    def _upload(
        self,
        path: str,
        body: dict[str, Any],
        *,
        current_conversation: bool = False,
    ) -> bool:
        response = self.client._post_json(path, body)
        status_code = response.get("status_code", response.get("code", 0))
        _append_private_jsonl(
            os.environ.get("DOUBAO_SSE_TRACE_FILE", ""),
            {
                "stream": "tool_upload",
                "path": path,
                "status_code": status_code,
                "current_conversation": current_conversation,
                "message": response.get("status_desc")
                or response.get("msg")
                or response.get("message")
                or "",
            },
        )
        if status_code not in (0, "0", None):
            self.upload_error_count += 1
        if path.endswith("/upload_ask_human_result") or body.get("tool_result", {}).get("name") == "interaction.ask":
            _log("info", f"media_interaction upload_status={status_code}")
        return status_code in (0, "0", None)

    def _submit_interaction(
        self,
        tool_id: str,
        body: dict[str, Any],
        *,
        expires_at: float = 0,
        current_conversation: bool = True,
    ) -> str:
        """提交一次卡片应答，返回 answered / resolved / failed。

        同一张卡可能同时来自 tool_local 流、轨迹、链路和云端通知，只有拿到
        上游确认后才记「已答」；重复投递由 resolved 短路，失败保持可重试。
        """
        with self._interaction_lock:
            if tool_id in self._resolved_interactions:
                return "resolved"
            path = ("/alice/office/tool_local/upload_ask_human_result" if "ask_human_result" in body
                    else "/alice/office/tool_local/upload_tool_call_result_v2")
            for attempt in range(3):
                if self._stop.is_set() or (expires_at and time.time() > expires_at):
                    return "failed"
                try:
                    accepted = self._upload(
                        path, body, current_conversation=current_conversation)
                except (DoubaoError, OSError) as exc:
                    self.upload_error_count += 1
                    accepted = False
                    _log("warn", "media_interaction upload failed tool_id=%s error=%s" % (
                        tool_id, _log_value(str(exc), 200)))
                if accepted:
                    self._resolved_interactions.add(tool_id)
                    self._tool_results[tool_id] = body
                    self.answered_cards += 1
                    self.upload_count += 1
                    _log("info", "media_interaction accepted tool_id=%s" % tool_id)
                    return "answered"
                if attempt < 2:
                    self._stop.wait(0.5)
            _log("warn", "media_interaction upload rejected tool_id=%s" % tool_id)
            return "failed"

    def _observe_interaction_questions(self, questions: list[Any]) -> None:
        for question in questions:
            if not isinstance(question, dict):
                continue
            text = " ".join(str(question.get(key) or "") for key in (
                "display_message", "header", "title", "question"))
            labels = _option_label_list(question.get("options") or question.get("display_option") or [])
            if _is_media_confirmation(text) or "按要求生成" in labels:
                self.has_confirmation_card = True
                self.confirmation_pending = False
                return

    def answer_interaction_card(
        self, card: dict[str, Any], sandbox_id: str = "", *, expires_at: float = 0,
    ) -> str:
        clarify_id = str(card.get("clarify_id") or "")
        questions = _maybe_json(card.get("questions"))
        if not clarify_id or not isinstance(questions, list) or not questions:
            return "failed"
        if card.get("status") not in (2, 3):
            with self._interaction_lock:
                expired = clarify_id in self._expired_interactions
            if expired:
                # 120 秒已过：上游这张卡不再接受应答，重放也不该再把
                # has_confirmation_card 竖回来，否则聊天续接会被一直挡住。
                return "resolved"
        self._observe_interaction_questions(questions)
        if card.get("status") in (2, 3) or all(
            isinstance(q, dict) and isinstance(q.get("answer"), dict)
            and q["answer"].get("status") == 2 for q in questions
        ):
            with self._interaction_lock:
                self._resolved_interactions.add(clarify_id)
            return "resolved"
        if card.get("status", 1) != 1:
            return "resolved"
        with self._interaction_lock:
            if clarify_id in self._resolved_interactions:
                return "resolved"
        try:
            answer = build_interaction_answer_block(clarify_id, questions)
        except (ValueError, TypeError) as exc:
            raise DoubaoError("Invalid interaction card: " + clarify_id) from exc
        block = {**card, **answer, "is_async": card.get("is_async", False)}
        # 云端通用卡片走原生提交时不带 sandbox_id；只有本地工具卡才有。
        body = {"ask_human_result": {"tool_call_id": clarify_id,
            "InteractionAsk": {"interaction_ask_block_json": _json_dumps(block)}}}
        if sandbox_id:
            body["sandbox_id"] = sandbox_id
        try:
            self.recent_cards.append({
                "clarify_id": clarify_id,
                "title": str(card.get("title") or "")[:300],
                "questions": [
                    {
                        "question_id": str(question.get("question_id") or "")[:80],
                        "title": str(
                            question.get("display_message") or question.get("header")
                            or question.get("title") or "")[:300],
                        "options": _option_label_list(
                            question.get("options") or question.get("display_option") or []),
                        "answer": question.get("answer"),
                    }
                    for question in answer.get("questions") or []
                    if isinstance(question, dict)
                ],
                "ts": int(time.time()),
            })
        except Exception:  # 留证失败不能影响应答
            pass
        return self._submit_interaction(clarify_id, body, expires_at=expires_at)

    def _run(self) -> None:
        reconnect_attempt = 0
        opened_once = False
        self._ready.set()
        while not self._stop.is_set():
            connect_started = time.monotonic()
            try:
                with self.client._open(
                    "/alice/office/tool_local/chunk_stream",
                    {
                        "device_id": self.device_id,
                        # 服务端按 sandbox 路由工具调用；会话创建后 deferred-sandbox
                        # 会被换成真实 id（见 resubscribe），这里始终读客户端当前订阅值。
                        "client_attrs": (
                            {"sandbox_id": self.client._stream_sandbox}
                            if self.client._stream_sandbox else {}
                        ),
                    },
                    "text/event-stream",
                ) as response:
                    self._response = response
                    content_type = response.headers.get("Content-Type", "")
                    if "text/event-stream" not in content_type:
                        detail = response.read(4096).decode("utf-8", "replace")
                        raise DoubaoError(
                            f"Expected tool-local SSE, got {content_type or 'unknown'}: "
                            f"{detail[:1000]}"
                        )
                    opened_once = True
                    reconnect_attempt = 0
                    _log("info", "tool_local stream connected device_id=%s sandbox=%s after=%.1fs" % (
                        self.device_id, self.client._stream_sandbox or "(none)",
                        time.monotonic() - connect_started))
                    if time.monotonic() - connect_started > 15:
                        # 同设备已有别的客户端（桌面端）占着流时会被停靠，期间的
                        # 选项卡服务端只会推给先占位的连接，这里只能事后靠链路兜底。
                        _log("warn", "tool_local stream late connect %.1fs sandbox=%s "
                             "(另一个同设备客户端可能占用了流，期间的选项卡可能已漏)" % (
                                 time.monotonic() - connect_started,
                                 self.client._stream_sandbox or "(none)"))
                    for _, raw_data, event_id in iter_sse(response):
                        if self._stop.is_set():
                            break
                        if event_id:
                            self.last_event_id = event_id
                        try:
                            event = json.loads(raw_data)
                        except json.JSONDecodeError:
                            continue
                        _append_private_jsonl(
                            os.environ.get("DOUBAO_SSE_TRACE_FILE", ""),
                            {
                                "stream": "tool_local",
                                "sse_id": event_id,
                                "envelope": event,
                            },
                        )
                        if not isinstance(event, dict):
                            continue
                        sandbox_id = event.get("sandbox_id")
                        if sandbox_id not in (None, ""):
                            self.sandbox_id = str(sandbox_id)
                        seq = event.get("seq")
                        if isinstance(seq, int):
                            self.last_seq = seq
                        event_type = event.get("event_type")
                        if event_type in (2, "2"):
                            self._handle_command(event)
                        elif event_type in (1, "1"):
                            self._handle_tool_call(event)
            except DoubaoToolError as exc:
                if not self._stop.is_set():
                    self._error = exc
                break
            except Exception as exc:
                if self._stop.is_set():
                    break
                if not opened_once and reconnect_attempt >= 2:
                    self._error = exc
                    break
            finally:
                self._response = None
            if self._stop.is_set():
                break
            self.reconnect_count += 1
            reconnect_attempt += 1
            delay = min(30.0, 2.0 ** min(reconnect_attempt - 1, 5))
            self._stop.wait(delay * 0.75)
        self._ready.set()

    def _workspace_roots(self) -> list[Path]:
        roots = [self.workspace_root]
        chats_root = _desktop_chats_root()
        if chats_root not in roots:
            roots.append(chats_root)
        return roots

    def _handle_sandbox_command(
        self, event: dict[str, Any], command: dict[str, Any]
    ) -> None:
        """处理 sandbox 接入命令（type=1 connect / type=2 disconnect）。

        桌面端在这里会 `createInstanceInGroup` 拉起本地 sandbox 实例。adapter
        没有本地实例（Read/Glob/Bash/workspace.apply 都在本进程完成），所以：
        - 只登记 `agent_id`（补投泵靠它拉 `fetch_agent_miss`，这是唯一来源）；
        - 默认**不**回报 `sandbox_info_report.available=true`——声称可用会让
          Agent 留在 client 环境里调 interaction.ask，服务端判定环境未就绪后
          直接返回「本次工具未执行」，白等十几分钟才切云主机。
          需要时用 DOUBAO_SANDBOX_INFO_REPORT=1 显式开启。
        """
        try:
            payload = json.loads(str(command.get("input") or "{}"))
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        kind = payload.get("type")
        node = payload.get("connect") if kind == 1 else payload.get("disconnect")
        if not isinstance(node, dict):
            node = {}
        agent_id = str(node.get("agent_id") or node.get("id") or "")
        sandbox_id = str(node.get("sandbox_id") or event.get("sandbox_id") or "")
        if kind == 2:
            _log("info", "tool_local sandbox disconnect sandbox=%s agent=%s" % (
                _log_value(sandbox_id, 60), _log_value(agent_id, 40)))
            if agent_id:
                self._retire_agent(agent_id)
            return
        self.sandbox_connects += 1
        if agent_id:
            self.agent_ids[agent_id] = sandbox_id
        if sandbox_id and not self.client._stream_sandbox:
            self.client._stream_sandbox = sandbox_id
        _log("info", "tool_local sandbox connect sandbox=%s agent=%s" % (
            _log_value(sandbox_id, 60), _log_value(agent_id, 40)))
        # 默认不回报 available：adapter 没有真正的本地 sandbox 实例，一旦声称
        # 可用，Agent 会留在 client 环境里调 interaction.ask，服务端判定环境
        # 未就绪后直接返回「本次工具未执行」，白等十几分钟才切云主机。
        # 需要时可用 DOUBAO_SANDBOX_INFO_REPORT=1 显式开启。
        if os.environ.get("DOUBAO_SANDBOX_INFO_REPORT", "").strip() in {"1", "true"}:
            self._report_sandbox_info(agent_id, True)
        self._after_agent_registered(agent_id, sandbox_id)

    def _after_agent_registered(self, agent_id: str, sandbox_id: str) -> None:
        """sandbox 接入后的扩展点；调度器在这里启动补投泵。"""
        self.register_agent(agent_id, sandbox_id)

    def _record_agent_media(self, conversation_id: str, texts: list[str]) -> None:
        """把 agent 输出里的成片短链交给本轮结果（client 侧按会话归属过滤）。"""
        if not texts:
            return
        observer = getattr(self.client, "_observe_agent_output", None)
        if callable(observer):
            observer(conversation_id, texts)

    def _retire_agent(self, agent_id: str) -> None:
        """disconnect 只表示 sandbox 断开，`fetch_agent_miss` 队列还在。

        执行子 agent 交完成片（消息仍未被消费）就 disconnect；如果同步把 id
        删掉，补投泵就再也拿不到那条短链，云端跑只能等到整轮超时。
        """
        self.agent_ids.pop(agent_id, None)
        grace = _agent_miss_grace_seconds()
        if grace > 0:
            self._retired_agents[agent_id] = time.monotonic() + grace

    def register_agent(self, agent_id: str, sandbox_id: str = "") -> None:
        """登记本地 agent id（默认无操作，调度器用它启动补投泵）。"""

    def _report_sandbox_info(
        self, agent_id: str, available: bool, reason: str = ""
    ) -> None:
        info: dict[str, Any] = {"available": available}
        if reason:
            info["unavailable_reason"] = reason
        body = {
            "agent_id": agent_id,
            "info": info,
            "protocol_version": "v1.0.0",
        }
        try:
            self._upload("/alice/office/tool_local/sandbox_info_report", body)
        except Exception as exc:  # 握手失败不该拖垮流
            _log("warn", "tool_local sandbox_info_report failed agent=%s error=%s" % (
                _log_value(agent_id, 40), exc))

    def _handle_command(self, event: dict[str, Any]) -> None:
        command = event.get("command")
        if not isinstance(command, dict):
            return
        self.command_count += 1
        name = str(command.get("name") or "")
        if name == "sandbox":
            self._handle_sandbox_command(event, command)
            return
        if name != "local.workspace.apply":
            return
        command_id = str(command.get("id", ""))
        cached = self._command_results.get(command_id)
        if cached is not None:
            if command.get("need_ack"):
                self._upload(
                    "/alice/office/tool_local/upload_command_result",
                    cached,
                )
                self.upload_count += 1
            return
        try:
            request = json.loads(str(command.get("input") or "{}"))
            if not isinstance(request, dict):
                raise ValueError("workspace command input must be an object")
            self._watch_trajectory(request, str(event.get("sandbox_id") or ""))
            workspace_result = self._apply_workspace(request)
            success = workspace_result.get("status") == "success"
            message = None if success else str(workspace_result.get("error_message", ""))
        except Exception as exc:
            success = False
            message = str(exc)
            workspace_result = None
        if not command.get("need_ack"):
            return
        body: dict[str, Any] = {
            "device_id": self.device_id,
            "command_result": {
                "id": command_id,
                "code": 0 if success else 1,
            },
        }
        if message:
            body["command_result"]["message"] = message
        if workspace_result is not None:
            body["workspace_apply_response"] = workspace_result
        self._command_results[command_id] = body
        self._upload(
            "/alice/office/tool_local/upload_command_result",
            body,
        )
        self.upload_count += 1

    def _watch_trajectory(
        self, request: dict[str, Any], sandbox_id: str = ""
    ) -> None:
        """从 agent 轨迹里抢答 interaction.ask 卡片，纯文本问句才退回聊天续接。

        agent 的每句话和工具调用都会经 `local.workspace.apply` 实时追加进
        `<session>/agents/<id>/system/trajectory.jsonl`，比链路正文（20~30 分钟
        才物化）早得多。确认卡片就在这里的 `interaction.ask` tool_calls 里，
        必须按结构化答案提交；只回一句聊天消息不会解除卡片的等待。
        """
        active = str(getattr(self.client, "_active_conversation_id", "") or "")
        for operation in request.get("operations") or []:
            if not isinstance(operation, dict):
                continue
            path = str(operation.get("path") or "")
            if not path.endswith("/system/trajectory.jsonl"):
                continue
            session = re.search(r"(?:^|/)\.sessions/([^/]+)/", path)
            if active:
                if session and session.group(1) != active:
                    continue
            # 执行 agent 一写出成片短链就回流给本轮结果，就绪判定不必等链路物化。
            self._record_agent_media(active, _agent_media_texts(operation.get("content") or ""))
            agent_path = _TRAJECTORY_PATH_RE.search(path)
            if active and agent_path:
                # 命令按设备广播，主 agent 一开始干活就能从轨迹路径拿到它的
                # agent id；补投泵据此 1.2s 轮询 fetch_agent_miss，卡片兜底不再
                # 依赖链路（链路要整轮结束才给出 reply_unique_key）。
                self._after_agent_registered(agent_path.group(2), sandbox_id)
            entries = []
            for line in str(operation.get("content") or "").splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    entries.append(entry)
            tail_agent = agent_path.group(2) if agent_path else ""
            for entry in entries:
                self.trajectory_tail.append({"agent_id": tail_agent, "entry": entry})
            asks: dict[str, list[Any]] = {}
            finished: set[str] = set()
            expired: set[str] = set()
            plain_confirmation = ""
            for entry in entries:
                role = str(entry.get("role") or "")
                if role == "tool":
                    tool_id = str(entry.get("tool_call_id") or entry.get("tool_id")
                                  or entry.get("id") or "")
                    if tool_id:
                        finished.add(tool_id)
                        if _interaction_timed_out(entry.get("content")):
                            expired.add(tool_id)
                            with self._interaction_lock:
                                self._expired_interactions.add(tool_id)
                    continue
                if role != "assistant":
                    continue
                has_ask = False
                for call in entry.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function") or {}
                    if str(function.get("name") or "") != "interaction.ask":
                        continue
                    has_ask = True
                    tool_id = str(call.get("id") or "")
                    arguments = _maybe_json(function.get("arguments") or {})
                    questions = arguments.get("questions") if isinstance(arguments, dict) else None
                    if tool_id and isinstance(questions, list) and questions:
                        asks[tool_id] = questions
                text = str(entry.get("content") or "")
                # 同一句里既有确认问句又有卡片时，以卡片为准，别再发聊天续接。
                if text.strip() and not has_ask and _is_media_confirmation(text):
                    plain_confirmation = text
            for tool_id, questions in asks.items():
                with self._interaction_lock:
                    expired_card = tool_id in expired or tool_id in self._expired_interactions
                if expired_card:
                    # 卡片已在 agent 侧超时终态，再上传应答不会解除等待；agent
                    # 随后会转头等一句聊天回复，这里必须放开聊天续接的闸门。
                    # 也不能 observe：那会把 has_confirmation_card 重新竖回来。
                    with self._interaction_lock:
                        self._resolved_interactions.add(tool_id)
                    self.has_confirmation_card = False
                    if tool_id in expired:
                        _log("warn", "media_confirmation card expired source=trajectory "
                             "tool_id=%s reason=ask_timeout" % tool_id)
                    else:
                        _log("debug", "media_confirmation card expired replay "
                             "source=trajectory tool_id=%s" % tool_id)
                    continue
                self._observe_interaction_questions(questions)
                if tool_id in finished:
                    with self._interaction_lock:
                        self._resolved_interactions.add(tool_id)
                    _log("info", "media_confirmation card already answered "
                         "source=trajectory tool_id=%s" % tool_id)
                    continue
                try:
                    self.answer_interaction_card(
                        {"clarify_id": tool_id, "status": 1, "questions": questions})
                except DoubaoError as exc:
                    _log("warn", "media_confirmation card answer failed source=trajectory "
                         "tool_id=%s error=%s" % (tool_id, _log_value(str(exc), 200)))
            if asks:
                self.confirmation_pending = False
                return
            if plain_confirmation:
                self.confirmation_pending = True
                self.confirmation_at = time.monotonic()
                _log("info", "media_confirmation detected source=trajectory text=%s" % (
                    _log_value(plain_confirmation, 120)))
                return

    def _interaction_result(self, tool_call: dict[str, Any], sandbox_id: str) -> dict[str, Any]:
        """Answer the agent's question: option cards always take the first option."""
        tool_id = str(tool_call.get("id", ""))
        _log("info", "interaction.ask enter tool_id=%s sandbox_id=%s input=%s" % (
            tool_id, sandbox_id, _log_value(tool_call.get("input"), 1000)))
        try:
            request = _maybe_json(tool_call.get("input") or {})
            questions = request.get("questions")
            option = tool_call.get("option") or {}
            current_id = self.client._active_conversation_id
            tool_conversation = str(option.get("conversation_id", "") or "")
            # 事件已由 dispatcher 按会话路由到这里：只有明确指向别的会话才拒绝，
            # 缺 conversation_id 的卡片照答（否则会以「无活动会话」被丢掉）。
            if not current_id or (tool_conversation and tool_conversation != str(current_id)):
                _log("warn", "interaction.ask conversation mismatch tool_id=%s tool_conv=%r active_conv=%r" % (
                    tool_id, option.get("conversation_id"), current_id))
                raise ValueError("interaction requires an active conversation")
            # The native ask tool also accepts a flat question/display_option
            # form. Its reply is a normal text tool result (client gj/gO/Gf),
            # without an InteractionAsk block or a made-up structured scene.
            if questions is None:
                choices = _option_label_list(
                    request.get("display_option")
                    or request.get("displayOption")
                    or request.get("options")
                    or []
                )
                if any(not label for label in choices):
                    raise ValueError("interaction options must be nonempty labels")
                question_text = str(request.get("question") or "")
                if choices:
                    # 选项卡一律取第一项；执行环境由网关请求头在请求体里决定。
                    selected = choices[0].strip()
                    _log("info", "interaction.ask flat tool_id=%s question=%s choices=%s -> label=%r" % (
                        tool_id, _log_value(question_text, 200),
                        _log_value(" | ".join(choices), 300), selected))
                else:
                    selected = "按要求生成" if _is_media_confirmation(question_text) else ""
                    _log("info", "interaction.ask flat tool_id=%s question=%s no_options media_confirm=%s -> %r" % (
                        tool_id, _log_value(question_text, 200),
                        _is_media_confirmation(question_text), selected))
                if not selected:
                    raise ValueError("additional user clarification is required")
                return {"sandbox_id": sandbox_id, "device_id": self.device_id, "tool_result": {
                    "id": tool_id, "name": "interaction.ask", "isError": False,
                    "content": [{"type": "text", "text": selected}]}}
            if not isinstance(questions, list) or not questions:
                raise ValueError("interaction questions must be a nonempty list")
            block = build_interaction_answer_block(tool_id, questions)
            _log("info", "interaction.ask answered tool_id=%s questions=%d block=%s" % (
                tool_id, len(block.get("questions") or []), _log_value(_json_dumps(block), 600)))
            return {"sandbox_id": sandbox_id, "ask_human_result": {
                "tool_call_id": tool_id,
                "InteractionAsk": {"interaction_ask_block_json": _json_dumps(block)}}}
        except (ValueError, TypeError, AttributeError) as exc:
            _log("warn", "interaction.ask clarification_required tool_id=%s reason=%s" % (tool_id, exc))
            data = {"error": str(exc)}
        return {"sandbox_id": sandbox_id, "device_id": self.device_id, "tool_result": {
            "id": tool_id, "name": "interaction.ask", "isError": True,
            "content": [{"type": "text", "text": _json_dumps(data)}],
            "structured_result": {"data": data, "is_success": False,
                "scene": "interaction.clarification_required",
                "tool_call": {"id": tool_id, "name": "interaction.ask"}},
        }}

    def _handle_tool_call(self, event: dict[str, Any]) -> None:
        tool_call = event.get("tool_call")
        if not isinstance(tool_call, dict):
            return
        self.tool_call_count += 1
        self.last_agent_activity = time.monotonic()
        tool_id = str(tool_call.get("id", ""))
        option = tool_call.get("option")
        tool_conversation_id = (
            str(option.get("conversation_id", "")) if isinstance(option, dict) else ""
        )
        current_conversation = bool(
            self.client._active_conversation_id
            and tool_conversation_id == str(self.client._active_conversation_id)
        )
        cached = self._tool_results.get(tool_id)
        if cached is not None:
            if (tool_call.get("name") == "interaction.ask"
                    and ("ask_human_result" in cached
                         or cached.get("tool_result", {}).get("isError") is False)):
                self._submit_interaction(
                    tool_id, cached, current_conversation=current_conversation)
                return
            self._upload(
                ("/alice/office/tool_local/upload_ask_human_result" if "ask_human_result" in cached
                 else "/alice/office/tool_local/upload_tool_call_result_v2"),
                cached,
                current_conversation=current_conversation,
            )
            self.upload_count += 1
            return
        if tool_call.get("name") == "Read":
            body = self._read_result(tool_call, str(event.get("sandbox_id", "")))
        elif tool_call.get("name") == "Glob":
            body = self._glob_result(tool_call, str(event.get("sandbox_id", "")))
        elif tool_call.get("name") == "Bash":
            body = self._bash_result(tool_call, str(event.get("sandbox_id", "")))
        elif tool_call.get("name") == "interaction.ask":
            # 检测日志：线上排障只需要看这一行就知道选项卡有没有被接住。
            _log("info", "media_interaction detected source=tool_local tool_id=%s sandbox=%s "
                 "conversation=%s" % (
                     tool_id, _log_value(event.get("sandbox_id"), 60),
                     _log_value(tool_conversation_id, 40)))
            body = self._interaction_result(tool_call, str(event.get("sandbox_id", "")))
            answered = ("ask_human_result" in body
                        or not body.get("tool_result", {}).get("isError", True))
            if answered:
                request = _maybe_json(tool_call.get("input") or {})
                questions = request.get("questions") if isinstance(request, dict) else None
                if isinstance(questions, list):
                    self._observe_interaction_questions(questions)
                outcome = self._submit_interaction(
                    tool_id, body, current_conversation=current_conversation)
                _log("info", "media_interaction result=%s" % outcome)
                return
            _log("info", "media_interaction result=clarification_required")
        else:
            tool_name = str(tool_call.get("name") or "unknown")
            body = {
                "sandbox_id": str(event.get("sandbox_id", "")),
                "device_id": self.device_id,
                "tool_result": {
                    "content": [],
                    "id": tool_id,
                    "isError": True,
                    "name": tool_name,
                    "structured_result": {
                        "data": {
                            "unsupported_tool": {
                                "code": "UNSUPPORTED_LOCAL_TOOL",
                                "message": f"unsupported local tool: {tool_name}",
                            }
                        },
                        "is_success": False,
                        "scene": "tool.failure.unsupported",
                        "tool_call": {"id": tool_id, "name": tool_name},
                    },
                },
            }
        self._tool_results[tool_id] = body
        self._upload(
            ("/alice/office/tool_local/upload_ask_human_result" if "ask_human_result" in body
             else "/alice/office/tool_local/upload_tool_call_result_v2"),
            body,
            current_conversation=current_conversation,
        )
        self.upload_count += 1


class ToolLocalTaskRuntime(ToolLocalRuntime):
    """One serial tool queue and result cache per generation."""

    def __init__(self, client: "DoubaoClient", dispatcher: "ToolLocalDispatcher") -> None:
        super().__init__(client)
        self.dispatcher = dispatcher
        self.local_conversation_id = ""
        self._events: queue.Queue = queue.Queue()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._work, name="doubao-task-tools", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._events.put(None)
        if self._thread is not None:
            self._thread.join(timeout=5)

    def raise_if_failed(self) -> None:
        super().raise_if_failed()
        self.dispatcher.raise_if_failed()

    def _after_agent_registered(self, agent_id: str, sandbox_id: str = "") -> None:
        # 任务队列里看到的 agent id（轨迹路径）也要登记到设备级补投泵。
        self.dispatcher.register_agent(agent_id, sandbox_id)

    def _work(self) -> None:
        while not self._stop.is_set():
            item = self._events.get()
            if item is None or self._stop.is_set():
                break
            method, event = item
            try:
                self.last_seq = event.get("seq", self.last_seq)
                self.sandbox_id = str(event.get("sandbox_id", self.sandbox_id))
                if method == "_handle_command" or (event.get("tool_call") or {}).get("name") in {"Read", "Glob"}:
                    with self.dispatcher._workspace_lock:
                        getattr(self, method)(event)
                else:
                    getattr(self, method)(event)
            except Exception as exc:
                self._error = exc
                break

    def _checked_path(self, root: Path, raw_path: str) -> Path:
        path = super()._checked_path(root, raw_path)
        parts = path.parts
        conversation_id = str(self.client._active_conversation_id)
        for index, part in enumerate(parts):
            if part == ".sessions" and index + 1 < len(parts) and parts[index + 1] != conversation_id:
                raise ValueError("path belongs to another generation session")
            if (re.fullmatch(r"api-[0-9a-f-]{12}", part) and self.local_conversation_id
                    and part != "api-" + self.local_conversation_id[:12]):
                raise ValueError("path belongs to another generation workspace")
        return path

    def _claim_download(self, destination: Path) -> None:
        self.dispatcher.claim_output(self, destination)


class ToolLocalDispatcher(ToolLocalRuntime):
    """Keep one device stream; route events to isolated generation queues."""

    def __init__(self, client: "DoubaoClient") -> None:
        super().__init__(client)
        self._routing_lock = threading.RLock()
        self._workspace_lock = threading.RLock()
        self._tasks: set[ToolLocalTaskRuntime] = set()
        self._conversations: dict[str, ToolLocalTaskRuntime] = {}
        self._sandboxes: dict[str, ToolLocalTaskRuntime | None] = {}
        self._pending: list[tuple[str, dict[str, Any]]] = []
        self._outputs: dict[Path, ToolLocalTaskRuntime] = {}
        # 补投泵：sandbox SSE 会漏投 tool_call（尤其桌面端先占位时），但
        # /msg/fetch_agent_miss 能按 agent 拉到未消费的消息，卡片在里面。这是
        # 不依赖实时投递的自洽通道，见 _miss_loop。
        self._miss_thread: threading.Thread | None = None
        self._miss_seen: set[str] = set()

    def attach(self, runtime: ToolLocalTaskRuntime) -> None:
        with self._routing_lock:
            self._tasks.add(runtime)

    def detach(self, runtime: ToolLocalTaskRuntime) -> None:
        with self._routing_lock:
            self._tasks.discard(runtime)
            removed = {key for key, value in self._conversations.items() if value is runtime}
            self._conversations = {key: value for key, value in self._conversations.items() if value is not runtime}
            self._sandboxes = {key: value for key, value in self._sandboxes.items() if value is not runtime}
            self._pending = [(method, event) for method, event in self._pending if self._conversation(event) not in removed]
            # An in-flight download keeps ownership until its task thread exits.
            self._outputs = {key: value for key, value in self._outputs.items()
                             if value is not runtime or (runtime._thread is not None and runtime._thread.is_alive())}

    @staticmethod
    def _conversation(event: dict[str, Any]) -> str:
        tool = event.get("tool_call") or {}
        option = tool.get("option") or {}
        if option.get("conversation_id") not in (None, ""):
            return str(option["conversation_id"])
        command = event.get("command") or {}
        request = _maybe_json(command.get("input") or {})
        workspace = request.get("workspace") or {} if isinstance(request, dict) else {}
        return str(workspace.get("session_id") or "")

    def _route(self, method: str, event: dict[str, Any]) -> bool:
        conversation = self._conversation(event)
        sandbox = str(event.get("sandbox_id") or "")
        runtime = self._conversations.get(conversation) if conversation else self._sandboxes.get(sandbox)
        if runtime is None or runtime not in self._tasks:
            return False
        if sandbox:
            if sandbox not in self._sandboxes:
                self._sandboxes[sandbox] = runtime
            elif self._sandboxes[sandbox] is not runtime:
                self._sandboxes[sandbox] = None
        if not runtime._stop.is_set():
            runtime._events.put((method, event))
        return True

    def bind(self, runtime: ToolLocalTaskRuntime, conversation_id: str) -> None:
        with self._routing_lock:
            existing = self._conversations.get(conversation_id)
            if existing is not None and existing is not runtime:
                raise DoubaoError("conversation is already assigned to another generation")
            self._conversations[conversation_id] = runtime
            # Discover sandbox ownership before replaying commands that preceded binding.
            for _, event in self._pending:
                if self._conversation(event) == conversation_id and event.get("sandbox_id"):
                    sandbox = str(event["sandbox_id"])
                    if sandbox not in self._sandboxes:
                        self._sandboxes[sandbox] = runtime
                    elif self._sandboxes[sandbox] is not runtime:
                        self._sandboxes[sandbox] = None
            pending, self._pending = self._pending, []
            for method, event in pending:
                if not self._route(method, event):
                    self._pending.append((method, event))

    def _dispatch(self, method: str, event: dict[str, Any]) -> None:
        with self._routing_lock:
            # Flush earlier unscoped commands once a scoped event identifies its sandbox.
            conversation = self._conversation(event)
            sandbox = str(event.get("sandbox_id") or "")
            runtime = self._conversations.get(conversation)
            if sandbox and runtime is not None and sandbox not in self._sandboxes:
                self._sandboxes[sandbox] = runtime
                pending, self._pending = self._pending, []
                for previous_method, previous in pending:
                    if not self._route(previous_method, previous):
                        self._pending.append((previous_method, previous))
            if not self._route(method, event):
                if len(self._pending) >= 1024:
                    raise DoubaoToolError("tool-local routing backlog exceeded 1024 unassigned events")
                self._pending.append((method, event))

    def _handle_command(self, event: dict[str, Any]) -> None:
        command = event.get("command")
        if isinstance(command, dict) and str(command.get("name") or "") == "sandbox":
            # 设备级握手：sandbox 接入与具体会话无关，由调度器统一回报可用，
            # 不进任务队列（否则会被当成“未绑定会话”的命令挂起）。
            self.command_count += 1
            self._handle_sandbox_command(event, command)
            return
        self._dispatch("_handle_command", event)

    def _handle_tool_call(self, event: dict[str, Any]) -> None:
        self._dispatch("_handle_tool_call", event)

    # ---- 补投泵（pull 通道） -------------------------------------------------
    def register_agent(self, agent_id: str, sandbox_id: str = "") -> None:
        """登记 agent id 并确保补投泵在跑。

        两个来源：SSE 的 `sandbox connect` 命令、会话链路的 `ext.reply_unique_key`
        （桌面端占住 SSE 时只有后者可用）。泵与 SSE 并行，谁先拿到卡片都行。
        """
        if not agent_id:
            return
        with self._routing_lock:
            if sandbox_id:
                self.agent_ids[agent_id] = sandbox_id
            else:
                self.agent_ids.setdefault(agent_id, "")
            self._retired_agents.pop(agent_id, None)
            if sandbox_id and not self.client._stream_sandbox:
                self.client._stream_sandbox = sandbox_id
        thread = self._miss_thread
        if thread is not None and thread.is_alive():
            return
        self._miss_thread = threading.Thread(
            target=self._miss_loop, name="doubao-agent-miss", daemon=True
        )
        self._miss_thread.start()
        _log("info", "tool_local agent_miss pump started agent=%s sandbox=%s" % (
            _log_value(agent_id, 40), _log_value(sandbox_id, 60)))

    def _miss_loop(self) -> None:
        """轮询 fetch_agent_miss，把漏投的 tool_call / command 重新喂进分发链。

        sandbox SSE 是“谁先占住连接谁收到”，adapter 与桌面端共存时长期收不到
        interaction.ask；这个接口按 agent 拉未消费消息，卡片一定在里面。
        """
        while not self._stop.is_set():
            now = time.monotonic()
            for agent_id, until in list(self._retired_agents.items()):
                if until <= now:
                    self._retired_agents.pop(agent_id, None)
            agents = list(self.agent_ids.items())
            known = {agent_id for agent_id, _sandbox in agents}
            agents.extend((agent_id, "") for agent_id in list(self._retired_agents)
                          if agent_id not in known)
            for agent_id, _sandbox in agents:
                if self._stop.is_set():
                    break
                try:
                    response = self.client._post_json(
                        "/alice/office/tool_local/msg/fetch_agent_miss",
                        {"agent_id": agent_id, "agent_type": "main_agent",
                         "begin_seq": 0, "limit": 50},
                    )
                except Exception as exc:  # 网络/鉴权抖动不该终止泵
                    _log("debug", "agent_miss fetch failed agent=%s error=%s" % (
                        _log_value(agent_id, 40), exc))
                    continue
                self.miss_fetches += 1
                for msg in ((response.get("data") or {}).get("msgs") or []):
                    if self._stop.is_set():
                        break
                    try:
                        self._handle_agent_miss(agent_id, msg)
                    except Exception as exc:
                        _log("warn", "agent_miss dispatch failed agent=%s error=%s" % (
                            _log_value(agent_id, 40), exc))
            self._stop.wait(1.2)

    def _handle_agent_miss(self, agent_id: str, msg: dict[str, Any]) -> None:
        body = msg.get("body") if isinstance(msg, dict) else None
        if not isinstance(body, dict):
            return
        tool_call = body.get("tool_call")
        command = body.get("cmd_call")
        node = tool_call if isinstance(tool_call, dict) else command
        if not isinstance(node, dict):
            return
        meta = node.get("agent_meta") or {}
        msg_id = str(meta.get("msg_id") or node.get("id") or "")
        if not msg_id or msg_id in self._miss_seen:
            return
        self._miss_seen.add(msg_id)
        self.last_agent_activity = time.monotonic()
        sandbox_id = str(meta.get("sandbox_id") or "") or self.agent_ids.get(agent_id, "")
        # 成片短链常常只在执行 agent 这条未消费消息里（工具结果 / RichMediaCard），
        # 默认不重放命令也要先把它接住，否则云端跑只能等链路 24 分钟超时。
        self._observe_miss_media(str(meta.get("conversation_id") or ""), sandbox_id, node)
        # 默认只接管选项卡：SSE 归桌面端时，Bash/Read/命令都由它执行，我们重放
        # 只会重复执行并上传假结果。需要全量接管时设 DOUBAO_AGENT_MISS_REPLAY_ALL=1。
        replay_all = os.environ.get("DOUBAO_AGENT_MISS_REPLAY_ALL", "").strip() in {"1", "true"}
        if isinstance(tool_call, dict):
            name = str(tool_call.get("name") or "")
            self.recent_tool_calls.append({
                "name": name,
                "id": str(node.get("id") or ""),
                "agent_id": agent_id,
                "ts": int(time.time()),
            })
            if not replay_all and name != "interaction.ask":
                return
            self.miss_tool_calls += 1
            _log("info", "tool_local agent_miss tool_call name=%s tool_id=%s sandbox=%s "
                 "conversation=%s" % (
                     name, _log_value(node.get("id"), 40),
                     _log_value(sandbox_id, 60),
                     _log_value((tool_call.get("option") or {}).get("conversation_id"), 40)))
            self._handle_tool_call({
                "event_type": 1,
                "sandbox_id": sandbox_id,
                "seq": meta.get("seq"),
                "tool_call": tool_call,
            })
        else:
            if command.get("name") == "local.workspace.apply":
                self._register_miss_trajectory_agents(command, sandbox_id)
            if not replay_all:
                return
            _log("info", "tool_local agent_miss command name=%s command_id=%s sandbox=%s" % (
                _log_value(command.get("name"), 40), _log_value(command.get("id"), 40),
                _log_value(sandbox_id, 60)))
            self._handle_command({
                "event_type": 2,
                "sandbox_id": sandbox_id,
                "seq": meta.get("seq"),
                "command": command,
            })

    def _register_miss_trajectory_agents(self, command: dict[str, Any], sandbox_id: str) -> None:
        # 桌面端占住 SSE 时，sandbox connect 与实时 workspace.apply 都被它消费，
        # 执行子 agent 的 id 只能从 miss 队列的轨迹路径拿到；不登记的话，
        # 泵永远拉不到这个 agent 队列里的 interaction.ask 选项卡。
        request = _maybe_json(command.get("input") or {})
        if not isinstance(request, dict):
            return
        for operation in request.get("operations") or []:
            if not isinstance(operation, dict):
                continue
            agent_path = _TRAJECTORY_PATH_RE.search(str(operation.get("path") or ""))
            if agent_path:
                self.register_agent(agent_path.group(2), sandbox_id)

    def _observe_miss_media(self, conversation: str, sandbox_id: str, node: dict[str, Any]) -> None:
        with self._routing_lock:
            runtime = self._conversations.get(conversation) if conversation else None
            if runtime is None and sandbox_id:
                runtime = self._sandboxes.get(sandbox_id)
            if runtime is not None:
                source = conversation
            else:
                # 执行 agent 的会话/沙箱若与本轮对不上，单任务账号就唯一归属；
                # 并发多任务时不猜，避免张冠李戴。
                active = [task for task in self._tasks if not task._stop.is_set()]
                runtime = active[0] if len(active) == 1 else None
                source = ""
        if runtime is None:
            return
        texts = _agent_media_texts(node)
        if texts:
            runtime._record_agent_media(source, texts)

    def claim_output(self, runtime: ToolLocalTaskRuntime, path: Path) -> None:
        path = path.resolve()
        with self._routing_lock:
            owner = self._outputs.get(path)
            if owner is not None and owner is not runtime:
                raise ValueError("output path belongs to another active generation")
            self._outputs[path] = runtime
