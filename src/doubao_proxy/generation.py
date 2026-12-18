"""生成编排：协议流与 general agent 轮询、卡片应答、执行环境与 generate 主流程。

`GenerationMixin` 依赖宿主（`DoubaoClient`）保证 `__init__` 里已建好：
`_generation_lock`、`_generation_slots`、`_tool_dispatcher_lock`、
`_tool_dispatcher`、`_active_tool_runtime`、`_active_result`、
`_agent_output_lock`、`_execution_env_local`、`_reference_ids`、
`_live_tool_locals`，以及 `config` / `transport`。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from . import intent_classifier
from .media_state import MediaState, MediaStateMachine
from .constants import (
    AUDIO_PATH_RE,
    EVENT_ERR,
    GENERAL_TASK_CANCEL,
    GENERAL_TASK_FAIL,
    GENERAL_TASK_FINISH,
    GENERAL_TASK_PAUSE,
    VIDEO_PATH_RE,
)
from .errors import (
    DoubaoBusyError,
    DoubaoChainError,
    DoubaoError,
    DoubaoMediaNoDeliveryError,
    DoubaoMediaRefusalError,
    DoubaoTimeoutError,
    DoubaoUpstreamError,
)
from .interaction import (
    _extract_interaction_clarifies,
    _interaction_cards,
    _interaction_notify,
    _is_media_confirmation,
    _latest_assistant_text,
    _media_account_setup_snippet,
    _media_interaction_key,
    _media_interaction_reply,
    _media_refusal_snippet,
    build_interaction_answer_block,
    normalize_execution_environment,
)
from .logutil import _log, _log_value
from .media import _drop_baseline_media, _media_baseline, _prose_video_candidates
from .protocol import (
    build_chat_request,
    build_follow_up_request,
    build_request,
    provision_workspace_skills,
    _request_workspace,
    _VIDEO_BASE_RESOLUTION,
    _iter_chat_text_blocks,
    validate_video_capability,
)
from .runtime import ToolLocalDispatcher, ToolLocalRuntime, ToolLocalTaskRuntime
from .sse import _collect_named_values, _merge_result, _scan_result, chunk_delta_text
from .util import _add_unique, _json_dumps, _maybe_json


_CHAT_ERROR_FIELDS = ("error_code", "code", "error_msg", "message", "msg", "type")


def _rebuild_wait_seconds() -> float:
    """超分重建等多久算失败。

    模型常回「已改分辨率」却不给基线之后的新视频，链路里始终只有上一轮
    720p 基片。到窗口就回退基片交付，不再把整轮预算耗在重建上，剩余时间
    留给网关换号/下一跳。
    """
    try:
        return max(0.0, float(os.environ.get("DOUBAO_REBUILD_WAIT_SECONDS", "300") or 0))
    except ValueError:
        return 300.0


_CHAT_DELTA_MERGE_CHARS = 400   # 正文增量攒够这么多再和开头合并，重叠段一般远短于此


def _merge_chat_head(head: str, deltas: str) -> str:
    """把 text_block 开头和 CHUNK_DELTA 正文拼成完整答案，削掉两者重叠的那一段。"""
    if not head:
        return deltas
    if not deltas:
        return head
    if deltas.startswith(head):
        return deltas
    # 至少 8 字才算重叠，免得「。」「，」这类重复标点被误判。
    for size in range(min(len(head), len(deltas)), 7, -1):
        if head.endswith(deltas[:size]):
            return head + deltas[size:]
    return head + deltas


def _chat_stream_error_detail(envelope: dict[str, Any], event_name: str) -> str:
    for source in (envelope.get("event_data"), envelope):
        if not isinstance(source, dict):
            continue
        fields = []
        for key in _CHAT_ERROR_FIELDS:
            value = source.get(key)
            if value in (None, "", 0) or isinstance(value, (dict, list)):
                continue
            fields.append(f"{key}={value}")
        if fields:
            return ", ".join(fields)[:300]
    return f"event={event_name}"


def _chain_sandbox_id(chain: dict[str, Any]) -> str:
    """服务端给会话分配的真实 sandbox id（模板 deferred 值会被替换）。"""
    for message in (chain or {}).get("messages") or []:
        if not isinstance(message, dict):
            continue
        ext = message.get("ext")
        raw = ext.get("general_task_param") if isinstance(ext, dict) else None
        if not raw:
            continue
        try:
            param = json.loads(str(raw))
        except ValueError:
            continue
        option = param.get("client_option") if isinstance(param, dict) else None
        sandbox = str(option.get("sandbox_id") or "") if isinstance(option, dict) else ""
        if sandbox:
            return sandbox
    return ""


def _chain_agent_ids(chain: dict[str, Any]) -> list[str]:
    """链路里暴露的本地 agent id（`ext.reply_unique_key`）。

    这是 `fetch_agent_miss` 唯一需要的键：sandbox SSE 被别的客户端占住时，
    adapter 收不到 `sandbox connect`（agent id 通常从那里来），但链路响应里
    每个消息都带 `reply_unique_key`，值与 sandbox connect 给出的 agent id 一致。
    """
    found: list[str] = []
    for message in (chain or {}).get("messages") or []:
        if not isinstance(message, dict):
            continue
        ext = message.get("ext")
        if not isinstance(ext, dict):
            continue
        agent_id = str(ext.get("reply_unique_key") or "").strip()
        if agent_id and agent_id not in found:
            found.append(agent_id)
    return found


_CONFIRMATION_LOGGED: set[str] = set()

# 拒绝句连同它前面那句交代（「好的，已按参数配置…」）一般在 200 字内，
# 后面还可能跟一段「可复制下面这段提示词」的尾巴，窗口取 1600 字足够覆盖整段，
# 又不至于回头翻到上一轮的正文。
_MEDIA_REFUSAL_WINDOW = 1600

# 拒绝正文进失败任务记录前的截断长度：整段回复通常几百字，保留尾部 4000 字
# 既覆盖判定窗口里的原话，又不至于把整段 6000 字缓冲全塞进 SQL 列。
_MEDIA_REFUSAL_TEXT_LIMIT = 4000

# 链路查询（/im/chain/single）的业务错误码：会话在豆包侧读不出来时，重试同号多半没用，
# 但换一台账号就能接着跑。这里先原地重试几次吃掉短暂抖动，仍失败则抛 DoubaoChainError，
# 由适配器回 502、网关换号，而不是当成客户端 400 直接判死。
_CHAIN_PULL_ATTEMPTS = 3
_CHAIN_PULL_RETRY_DELAY = 1.0
# 712010703 调用下游服务器失败 / 712017001 数据不存在：都可能是刚建会话的瞬时态。
_CHAIN_PULL_TRANSIENT = {"712010703", "712017001"}


def _refusal_text(text: str) -> str:
    trimmed = str(text or "").strip()
    if len(trimmed) <= _MEDIA_REFUSAL_TEXT_LIMIT:
        return trimmed
    return trimmed[-_MEDIA_REFUSAL_TEXT_LIMIT:]


def _log_confirmation_once(key: str, line: str) -> None:
    if key in _CONFIRMATION_LOGGED:
        return
    if len(_CONFIRMATION_LOGGED) > 64:
        _CONFIRMATION_LOGGED.clear()
    _CONFIRMATION_LOGGED.add(key)
    _log("info", line)


def _confirmation_nudge_after() -> float:
    """桌面端占住 sandbox 时，确认卡片不会到 adapter，只能靠空闲时间兜底。

    默认 60 秒；设 0 关闭。只在「没有任务、也没答过任何卡片」时生效，
    避免把正常生成中的安静误判成在等确认。
    """
    try:
        return max(0.0, float(os.environ.get("DOUBAO_CONFIRMATION_NUDGE_AFTER", "60") or 0))
    except ValueError:
        return 60.0


class GenerationMixin:
    def _handle_media_sse_event(self, event: str, data: Any) -> None:
        """消费聊天流里的实时事件：卡片按负载结构识别，首个会话回执即绑定订阅。

        云端/通用选项卡以 DOWNLINK_CMD(cmd=110002) 下发，原生客户端就是在这条
        SSE 上直接处理；信封普遍带数字 event_type，事件名会被盖掉，所以这里看
        负载结构而不是事件名，当场提交结构化答案，避免等到链路物化。
        """
        runtime = getattr(self, "_active_tool_runtime", None)
        if not isinstance(runtime, ToolLocalRuntime):
            return
        try:
            runtime.raise_if_failed()
        except DoubaoError as exc:
            _log("warn", "media_sse runtime failed: %s" % _log_value(str(exc), 200))
            return
        notify = _interaction_notify(data)
        if notify is not None:
            self._answer_notify_card(notify, runtime)
            return
        cards = _interaction_cards(data)
        if cards:
            self._answer_stream_cards(cards, data, runtime)
            return
        if self._active_conversation_id:
            return
        conversations = _collect_named_values(data, {"conversationid"})
        if len(conversations) == 1:
            self._bind_tool_conversation(conversations[0])
            self._prime_tool_stream(conversations[0])

    def _answer_notify_card(
        self, notify: dict[str, Any], runtime: ToolLocalRuntime
    ) -> None:
        conversation = str(notify.get("conversation_id") or "")
        if not conversation:
            return
        if not self._active_conversation_id:
            # 卡片先于会话回执到达时这也是本轮流，先绑定会话，
            # 否则这张卡会被当成别人的卡丢掉。
            self._bind_tool_conversation(conversation)
        elif conversation != self._active_conversation_id:
            return
        operation = str(notify.get("operation") or "")
        if operation not in ("1", "2"):
            return
        try:
            ttl = int(notify.get("ttl_ms", 0))
            expires = int(notify.get("update_time_ms", 0)) + ttl
        except (TypeError, ValueError):
            return
        if ttl <= 0 or time.time() * 1000 > expires:
            _log("info", "media_interaction notify ignored reason=expired conversation=%s"
                 % conversation)
            return
        for block in notify.get("blocks") or []:
            if not isinstance(block, dict) or str(block.get("block_type")) != "10082":
                continue
            content = _maybe_json(block.get("content"))
            card = _maybe_json(content.get("interaction_ask_block")) if isinstance(content, dict) else None
            if not isinstance(card, dict):
                continue
            if operation == "2":
                card = {**card, "status": 3}
            try:
                outcome = runtime.answer_interaction_card(
                    card, expires_at=expires / 1000)
            except DoubaoError as exc:
                _log("warn", "media_interaction notify skipped reason=%s"
                     % _log_value(str(exc), 200))
                continue
            _log("info", "media_interaction notify clarify=%s operation=%s result=%s" % (
                card.get("clarify_id"), operation, outcome))

    def _answer_stream_cards(
        self, cards: list[dict[str, Any]], data: Any, runtime: ToolLocalRuntime
    ) -> None:
        """消息全文里直接带出卡片块（FULL_MSG_NOTIFY）时同样当场应答。"""
        conversations = _collect_named_values(data, {"conversationid"})
        if self._active_conversation_id:
            if conversations and self._active_conversation_id not in conversations:
                return
        elif len(conversations) == 1:
            self._bind_tool_conversation(conversations[0])
        for card in cards:
            try:
                outcome = runtime.answer_interaction_card(card)
            except DoubaoError as exc:
                _log("warn", "media_interaction stream_card skipped reason=%s"
                     % _log_value(str(exc), 200))
                continue
            _log("info", "media_interaction stream_card clarify=%s result=%s" % (
                card.get("clarify_id"), outcome))

    def _answer_chain_interactions(self, chain: dict[str, Any], answered: set[str]) -> int:
        # tool_local 流送不到 tool_call 时（服务端对同设备重复建流会停靠数分钟），
        # 直接扫链路里的结构化选项卡上传应答，避免任务卡死等人工点击。
        count = 0
        runtime = getattr(self, "_active_tool_runtime", None)
        for clarify in _extract_interaction_clarifies(chain):
            clarify_id = str(clarify.get("clarify_id"))
            key = "clarify:" + clarify_id
            if key in answered:
                continue
            sandbox = _chain_sandbox_id(chain)
            if not sandbox and isinstance(runtime, ToolLocalTaskRuntime):
                sandbox = str(getattr(runtime, "sandbox_id", "") or "")
            if isinstance(runtime, ToolLocalTaskRuntime):
                # 与 tool_local 流、轨迹、云端通知共用一套「已答」判定，
                # 任一路径答过就不再重复提交。
                try:
                    outcome = runtime.answer_interaction_card(clarify, sandbox)
                except DoubaoError as exc:
                    _log("warn", "media_interaction chain_answer skipped clarify=%s reason=%s" % (
                        clarify_id, exc))
                    continue
                if outcome == "failed":
                    continue
                answered.add(key)
                if outcome == "answered":
                    count += 1
                _log("info", "media_interaction chain_answer clarify=%s result=%s sandbox=%s" % (
                    clarify_id, outcome, _log_value(sandbox, 80)))
                continue
            answered.add(key)
            try:
                block = build_interaction_answer_block(clarify_id, clarify.get("questions"))
            except (ValueError, TypeError) as exc:
                _log("warn", "media_interaction chain_answer skipped clarify=%s reason=%s" % (
                    clarify_id, exc))
                continue
            body = {"ask_human_result": {
                "tool_call_id": clarify_id,
                "InteractionAsk": {"interaction_ask_block_json": _json_dumps(block)}}}
            # 云端通用卡片的原生提交不带 sandbox_id，只有本地工具卡才带。
            if sandbox:
                body["sandbox_id"] = sandbox
            try:
                response = self._post_json(
                    "/alice/office/tool_local/upload_ask_human_result", body)
            except DoubaoError as exc:
                # 上传失败就别把它算成已答：下一轮拉取还会看到这张卡，可以重试。
                answered.discard(key)
                _log("warn", "media_interaction chain_answer upload failed clarify=%s error=%s" % (
                    clarify_id, exc))
                continue
            status = response.get("status_code", response.get("code", 0)) if isinstance(response, dict) else 0
            if status not in (0, "0", None, ""):
                answered.discard(key)
                _log("warn", "media_interaction chain_answer rejected clarify=%s status=%s msg=%s" % (
                    clarify_id, status,
                    _log_value(response.get("status_desc") or response.get("msg"), 200)))
                continue
            count += 1
            _log("info", "media_interaction chain_answer clarify=%s questions=%d sandbox=%s upload_status=%s" % (
                clarify_id, len(block.get("questions") or []), _log_value(sandbox, 80), status))
        return count

    def chat_stream(
        self,
        messages: Any,
        execution_environment: Any = "",
        model_item_key: str = "",
        mode_id: str = "",
        reasoning_effort: str = "",
        item_id: str = "",
        images: list[Any] | None = None,
    ) -> Iterator[str]:
        body = build_chat_request(
            messages,
            self.config.body_template,
            self._resolve_bot_id(),
            execution_environment,
            model_item_key,
            mode_id,
            reasoning_effort,
            item_id,
            images,
        )
        if not self._generation_slots.acquire(blocking=False):
            raise DoubaoBusyError("account chat capacity is full")

        def generate() -> Iterator[str]:
            # 答案开头走 content_block 的 text_block 补丁，之后正文改走 CHUNK_DELTA（顶层 text），
            # 两者有一段重叠：先把开头和增量各自攒着，增量够了再按重叠拼成完整正文发出去。
            head: list[str] = []
            deltas: list[str] = []
            saw_delta = False
            merged = False
            try:
                for event_name, envelope in self._iter_sse_envelopes(
                    "/chat/completion", body
                ):
                    if event_name in {"STREAM_ERROR", "gateway-error"}:
                        detail = _chat_stream_error_detail(envelope, event_name)
                        # 上游限流：按「忙」处理，网关回 429，调用方退避重试。
                        if "rate limited" in detail.lower():
                            raise DoubaoBusyError(detail)
                        raise DoubaoError(
                            "Doubao chat stream returned an error "
                            f"({detail})"
                        )
                    if str(envelope.get("event_type")) == str(EVENT_ERR):
                        detail = _chat_stream_error_detail(envelope, event_name)
                        if "rate limited" in detail.lower():
                            raise DoubaoBusyError(detail)
                        raise DoubaoError(
                            "Doubao chat stream returned an error "
                            f"({detail})"
                        )
                    delta = chunk_delta_text(envelope)
                    if delta:
                        saw_delta = True
                        if merged:
                            yield delta
                        else:
                            deltas.append(delta)
                            if sum(len(part) for part in deltas) >= _CHAT_DELTA_MERGE_CHARS:
                                yield _merge_chat_head("".join(head), "".join(deltas))
                                merged = True
                        continue
                    if not saw_delta:
                        for _block_id, text in _iter_chat_text_blocks(envelope):
                            head.append(text)
                if saw_delta and not merged:
                    yield _merge_chat_head("".join(head), "".join(deltas))
                elif head and not saw_delta:
                    yield "".join(head)
            finally:
                self._generation_slots.release()

        return generate()

    def chat(
        self,
        messages: Any,
        execution_environment: Any = "",
        model_item_key: str = "",
        mode_id: str = "",
        reasoning_effort: str = "",
        item_id: str = "",
        images: list[Any] | None = None,
    ) -> str:
        content = "".join(
            self.chat_stream(messages, execution_environment, model_item_key, mode_id, reasoning_effort, item_id, images)
        )
        if not content.strip():
            raise DoubaoError("Doubao returned no text content")
        return content

    def _pull_chain(self, conversation_id: str) -> dict[str, Any]:
        body = {
            "cmd": 3100,
            "uplink_body": {
                "pull_singe_chain_uplink_body": {
                    "conversation_id": conversation_id,
                    "anchor_index": 9_007_199_254_740_991,
                    "conversation_type": 3,
                    "direction": 1,
                    "limit": 20,
                    "ext": {},
                    "filter": {"index_list": []},
                    "evaluate_ab_params": "",
                    "evaluate_common_params": "",
                    "option": {"lazy_load_strategy": 0},
                }
            },
            "sequence_id": str(uuid.uuid4()),
            "channel": 2,
            "version": "1",
        }
        last_error = ""
        last_status = ""
        for attempt in range(1, _CHAIN_PULL_ATTEMPTS + 1):
            response = self._post_json(
                "/im/chain/single",
                body,
                accept="application/json, text/plain, */*",
                extra_headers={"Content-Type": "application/json; encoding=utf-8"},
            )
            status_code = str(response.get("status_code", response.get("code", 0)) or "")
            if status_code in ("", "0", "None"):
                downlink = response.get("downlink_body")
                payload = (
                    downlink.get("pull_singe_chain_downlink_body")
                    if isinstance(downlink, dict)
                    else None
                )
                if not isinstance(payload, dict):
                    # 上游回了成功态却没有消息体，同样属于链路异常，交给网关换号重试。
                    raise DoubaoChainError(
                        "Doubao chain pull returned no message payload",
                        upstream_status=status_code,
                    )
                return payload
            desc = response.get("status_desc") or response.get("msg") or "unknown error"
            last_status = status_code
            last_error = f"Doubao chain pull failed ({status_code}): {desc}"
            if status_code not in _CHAIN_PULL_TRANSIENT:
                # 非已知抖动码：不猜，直接按上游故障处理。
                break
            if attempt >= _CHAIN_PULL_ATTEMPTS:
                break
            _log(
                "warn",
                f"chain pull transient error {status_code} attempt={attempt} "
                f"conversation={_log_value(conversation_id, 80)} -> retry",
            )
            time.sleep(_CHAIN_PULL_RETRY_DELAY)
        raise DoubaoChainError(last_error or "Doubao chain pull failed", upstream_status=last_status)

    def _subscribe_chain_sandbox(self, chain: dict[str, Any]) -> str:
        """链路里一出现真实 sandbox 就立刻订阅，越早建流越可能接住选项卡。"""
        runtime = getattr(self, "_active_tool_runtime", None)
        if not isinstance(runtime, ToolLocalTaskRuntime):
            return ""
        sandbox = _chain_sandbox_id(chain)
        if sandbox:
            runtime.dispatcher.resubscribe(sandbox)
        register = getattr(runtime.dispatcher, "register_agent", None)
        if callable(register):
            for agent_id in _chain_agent_ids(chain):
                register(agent_id, sandbox)
        return sandbox

    def _chain_has_assistant_text(self, chain: dict[str, Any]) -> bool:
        for message in reversed(chain.get("messages") or []):
            if not isinstance(message, dict) or str(message.get("user_type")) != "2":
                continue
            for block in message.get("content_block") or []:
                inner = block.get("content") if isinstance(block, dict) else None
                text = inner.get("text_block") if isinstance(inner, dict) else None
                if isinstance(text, dict) and str(text.get("text") or "").strip():
                    return True
            return False
        return False

    def _media_refusal_text(
        self, result: dict[str, Any], chain: dict[str, Any] | None = None
    ) -> str:
        """端侧明确拒绝生成时正文就是终态：它不会产出 media，也不会起 general task。

        不在这里掐断的话，heartbeat 永远没有 task、链路永远没有媒体，只能空转到
        DOUBAO_TIMEOUT（生产 2400s）才报超时。

        判定顺序：chat 流拼回的正文（最快）→ texts 兜底 → 链路里最新一条 assistant 正文。
        正文必须整段拼起来再匹配：流式增量单条只有几个字，拒绝句必然跨片。
        """
        prompt = str(getattr(self, "_generation_prompt", "") or "").strip()
        candidates: list[str] = []
        streamed = str(result.get("stream_text") or "")
        if streamed:
            candidates.append(streamed)
        fragments = [
            str(item).strip() for item in (result.get("texts") or []) if str(item).strip()
        ]
        if fragments:
            # texts 逐条去重过，拼回只是近似文本，仅作 stream_text 缺失时的兜底
            # （client_ui 模式整段正文也只走这里）。
            candidates.append("".join(fragments))
        latest = _latest_assistant_text(chain) if isinstance(chain, dict) else ""
        if latest:
            candidates.append(latest)
        for text in candidates:
            if prompt:
                # 流里会回显用户提示词；提示词本身写了「生成失败」之类不算端侧拒绝。
                text = text.replace(prompt, "")
            if not text.strip():
                continue
            # 只看正文尾部：历史轮次的正文留在缓冲里，不代表本轮被拒。
            snippet = _media_refusal_snippet(text[-_MEDIA_REFUSAL_WINDOW:])
            if snippet:
                # 返回完整正文（不是命中的那一句）：网关要把它整段写进失败任务记录。
                return _refusal_text(text.strip())
        return ""

    def _semantic_verdict(
        self, result: dict[str, Any], chain: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """语义判定这段正文的意图；分类器关闭时返回 None，调用方回落正则。

        按 message_id 缓存：同一段正文只判一次，避免每轮轮询都打一次 LLM。
        shadow 模式同样走这里（只记录日志），是否生效由调用方按 mode() 决定。
        """
        if intent_classifier.mode() == intent_classifier.MODE_OFF:
            return None
        text = self._media_refusal_text(result, chain)
        if not text.strip():
            return None
        key = _media_interaction_key(chain) if isinstance(chain, dict) else ""
        cache = getattr(self, "_intent_cache", None)
        if cache is None:
            cache = {}
            self._intent_cache = cache
        if key and key in cache:
            return cache[key]
        started = getattr(self, "_generation_started_at", None)
        elapsed = (
            max(0.0, time.monotonic() - started)
            if isinstance(started, (int, float)) else 0.0
        )
        verdict = intent_classifier.classify(
            text,
            has_card=bool(_extract_interaction_clarifies(chain or {})),
            elapsed_s=elapsed,
        )
        if key:
            cache[key] = verdict
        return verdict

    def _raise_on_media_refusal(
        self, result: dict[str, Any] | None, chain: dict[str, Any] | None = None
    ) -> None:
        if not isinstance(result, dict):
            return
        if result.get("video_urls") or result.get("media_urls"):
            # 已经拿到媒体就别再翻正文：成片后助手常顺手补一句「需要我继续帮你
            # 优化提示词吗」，那不算拒绝。
            return
        # 语义判定优先：识别到明确的「不会出片」时直接判死，不再靠正则措辞。
        # 只在 auto 模式生效；shadow 只记录日志，行为仍走正则。
        verdict = self._semantic_verdict(result, chain)
        if (intent_classifier.mode() == intent_classifier.MODE_AUTO
                and verdict
                and verdict["intent"] == intent_classifier.INTENT_FAILED
                and verdict["confidence"] >= 0.7):
            _log("warn", "media_failed_by_semantics evidence=%s"
                 % _log_value(verdict.get("evidence", ""), 200))
            raise DoubaoMediaNoDeliveryError(
                "Doubao Work reported no deliverable: "
                + (verdict.get("evidence") or "")[:200])
        text = self._media_refusal_text(result, chain)
        if text:
            # 账号侧开关没开（如「打开素材合规承诺后就可生成视频」）：这台号跑不动，
            # 换号立刻能出片。用 account_not_configured 上报（可换号），
            # 别当 400 把请求判死、也别按 refusal 只换个号却不给账号降权。
            setup = _media_account_setup_snippet(text)
            if setup:
                _log("warn", "media_account_setup_missing snippet=%s" % _log_value(setup, 200))
                raise DoubaoUpstreamError(
                    "Doubao Work account requires a media compliance setting: " + setup,
                    code="account_not_configured",
                    text=text,
                )
            snippet = _media_refusal_snippet(text) or text[:200]
            _log("warn", "media_refusal detected len=%d snippet=%s" % (
                len(text), _log_value(snippet, 200)))
            raise DoubaoMediaRefusalError(
                "Doubao Work declined the media request: " + _log_value(snippet, 300),
                text=text,
                snippet=snippet,
            )

    def _stream_confirmation_reply(
        self, result: dict[str, Any], chain: dict[str, Any], answered: set[str],
        *, idle_without_task: float = 0.0,
    ) -> tuple[str, str]:
        """确认卡片一律回第一项「按要求生成」。

        判据按可靠性排序，都不依赖链路正文（正文要 20~30 分钟才物化）：
        1. agent 轨迹里已经出现这句问话；
        2. chat 流拼回的正文里出现这句问话；
        3. 答完卡片后 agent 静默 35 秒；
        4. 桌面端占住 sandbox 时以上都拿不到，用「无任务空闲」兜底。
        """
        conversation = ""
        for message in (chain.get("messages") or []):
            if isinstance(message, dict) and message.get("conversation_id"):
                conversation = str(message["conversation_id"])
                break
        if not conversation:
            return "", ""
        runtime = getattr(self, "_active_tool_runtime", None)
        # 已经看到结构化确认卡就只走原生提交；再发一句聊天「按要求生成」只会
        # 另起一轮对话并打断原来那轮，卡片本身仍然挂着。
        if runtime is not None and getattr(runtime, "has_confirmation_card", False):
            return "", ""
        # 最可靠的一条：agent 自己刚说的那句话已经写进 trajectory.jsonl，
        # 内容就是「后面可以回复：按要求生成 / 暂不生成」。不依赖静默窗口。
        if runtime is not None and getattr(runtime, "confirmation_pending", False):
            key = "trajectory:" + conversation
            if key not in answered:
                _log_confirmation_once(
                    key, "media_confirmation detected source=trajectory -> reply=按要求生成")
                return "按要求生成", key
        streamed = str(result.get("stream_text") or "").strip()
        if streamed and not self._chain_has_assistant_text(chain):
            prompt = str(getattr(self, "_generation_prompt", "") or "").strip()
            content = (streamed.replace(prompt, "") if prompt else streamed)[-_MEDIA_REFUSAL_WINDOW:]
            if _is_media_confirmation(content):
                key = "stream:" + hashlib.sha1(
                    (conversation + content[-160:]).encode("utf-8")
                ).hexdigest()[:16]
                if key not in answered:
                    _log_confirmation_once(
                        key, "media_confirmation detected source=stream_text -> reply=按要求生成")
                    return "按要求生成", key
        texts = [str(item).strip() for item in (result.get("texts") or []) if str(item).strip()]
        # 链路一旦已经有 assistant 正文，就交给既有的链路判定，避免重复应答。
        if texts and not self._chain_has_assistant_text(chain):
            content = texts[-1]
            if _is_media_confirmation(content):
                key = "stream:" + hashlib.sha1(
                    (conversation + content[-160:]).encode("utf-8")
                ).hexdigest()[:16]
                if key not in answered:
                    _log_confirmation_once(
                        key, "media_confirmation detected source=stream -> reply=按要求生成")
                    return "按要求生成", key
        if runtime is not None and getattr(runtime, "answered_cards", 0) > 0:
            last = float(getattr(runtime, "last_agent_activity", 0.0) or 0.0)
            quiet = time.monotonic() - last if last else 0.0
            if last and quiet >= 35.0:
                key = "quiet:" + conversation
                if key not in answered:
                    _log_confirmation_once(
                        key,
                        "media_confirmation detected source=quiet_window quiet=%.0fs "
                        "-> reply=按要求生成" % quiet)
                    return "按要求生成", key
        # 桌面端（如 Mac 客户端）占住 sandbox 时，卡片在它自己的 UI 上，adapter
        # 既收不到 tool_call 也读不到 trajectory；此时唯一可用的判据是服务端能
        # 看到的「没有任务、也没答过任何卡片」。只回一次，避免重复下达生成。
        nudge_after = _confirmation_nudge_after()
        if (nudge_after > 0 and idle_without_task >= nudge_after
                and runtime is not None
                and not getattr(runtime, "answered_cards", 0)
                and not result.get("confirmations")):
            key = "nudge:" + conversation
            if key not in answered:
                _log_confirmation_once(
                    key,
                    "media_confirmation detected source=idle_no_task idle=%.0fs "
                    "-> reply=按要求生成" % idle_without_task)
                return "按要求生成", key
        return "", ""

    def _prime_tool_stream(self, conversation_id: str) -> str:
        if not isinstance(getattr(self, "_active_tool_runtime", None), ToolLocalTaskRuntime):
            return ""
        if not conversation_id:
            return ""
        try:
            chain = self._pull_chain(conversation_id)
        except DoubaoError as exc:
            _log("debug", "tool_local sandbox probe failed: %s" % _log_value(str(exc), 200))
            return ""
        return self._subscribe_chain_sandbox(chain)

    def _wait_for_general_task(
        self, conversation_id: str
    ) -> tuple[str, dict[str, Any], str]:
        deadline = time.monotonic() + min(5, self.config.timeout)
        latest: dict[str, Any] = {}
        while time.monotonic() < deadline:
            latest = self._pull_chain(conversation_id)
            # 一看到真实 sandbox 就订阅 tool_local 流（不额外增加一次拉取）。
            self._subscribe_chain_sandbox(latest)
            thread_ids = _collect_named_values(
                latest,
                {"threadid", "generaltaskthreadid"},
            )
            if thread_ids:
                return thread_ids[0], latest, "chain"
            time.sleep(0.5)
        return conversation_id, latest, "conversation_id"

    def _run_general_agent(
        self,
        thread_id: str,
        *,
        confirmation_conversation_id: str = "",
        confirmation_result: dict[str, Any] | None = None,
        generation_kind: str = "video",
        answered_interactions: set[str] | None = None,
        deadline: float | None = None,
        media_baseline: dict[str, set[str]] | None = None,
    ) -> dict[str, Any]:
        deadline = deadline if deadline is not None else time.monotonic() + self.config.timeout
        # 结构化卡片在此轮询期间到达时直接上传应答；agent 的后续消息会把卡片推进历史，
        # 只靠外层 while 顶部的钩子会漏答。
        answered = set() if answered_interactions is None else answered_interactions
        polls = 0
        last_status: int | None = None
        max_tool_calls = 0
        no_task_logged = False
        no_task_polls = 0
        # 「没任务 / 任务暂停」持续了多久：桌面端占住 sandbox 时，确认卡片只在
        # 它自己的 UI 上，服务端唯一的等待信号就是这两条。
        idle_since = 0.0
        def media_delivered() -> bool:
            if confirmation_result is None or confirmation_result.get("errors"):
                return False
            return bool(self._resolve_video_media(confirmation_result, media_baseline)
                        if generation_kind == "video"
                        else confirmation_result.get("media_urls"))

        while time.monotonic() < deadline:
            idle_without_task = time.monotonic() - idle_since if idle_since else 0.0
            if self._active_tool_runtime is not None:
                self._active_tool_runtime.raise_if_failed()
            if media_delivered():
                return {"polls": polls, "status": "media_ready",
                        "heartbeat_tool_calls": max_tool_calls}
            self._raise_on_media_refusal(confirmation_result)
            heartbeat_body = {
                "task_ids": [thread_id],
                "client_id": self.config.tool_device_id,
                "tools": [],
                "scene": 1,
            }
            response = self._post_json(
                "/samantha/tool/client_heartbeat", heartbeat_body
            )
            self._last_heartbeat = {"request": heartbeat_body, "response": response}
            polls += 1
            status_code = response.get("code", 0)
            base_response = response.get("BaseResp")
            base_status = (
                base_response.get("StatusCode", 0)
                if isinstance(base_response, dict)
                else 0
            )
            if status_code not in (0, "0", None) or base_status not in (0, "0", None):
                raise DoubaoError(
                    "General Agent heartbeat failed "
                    f"({status_code}/{base_status}): "
                    f"{response.get('msg') or (base_response or {}).get('StatusMessage') or 'unknown error'}"
                )
            if confirmation_conversation_id and confirmation_result is not None:
                confirmation_chain = self._pull_chain(confirmation_conversation_id)
                self._last_chain = confirmation_chain
                _scan_result(confirmation_chain, confirmation_result, "chain")
                self._raise_on_media_refusal(confirmation_result, confirmation_chain)
                self._answer_chain_interactions(confirmation_chain, answered)
                # Chain delivery is authoritative even if the heartbeat task
                # is absent or has not published its terminal status yet.
                if media_delivered():
                    return {"polls": polls, "status": "media_ready",
                            "heartbeat_tool_calls": max_tool_calls}
                if (
                    not (self._resolve_video_media(confirmation_result, media_baseline)
                         if generation_kind == "video"
                         else confirmation_result.get("media_urls"))
                    and _media_interaction_reply(confirmation_chain)
                    and _media_interaction_key(confirmation_chain) not in answered
                ):
                    return {
                        "polls": polls,
                        "status": "confirmation_requested",
                        "heartbeat_tool_calls": max_tool_calls,
                        "confirmation_chain": confirmation_chain,
                        "confirmation_source": "heartbeat_chain",
                    }
                # 确认卡片（"按要求生成 / 暂不生成"）不是本地工具调用，链路正文
                # 又要 20~30 分钟才物化；chat 流里已经有这句问句，直接按第一项回。
                stream_reply, stream_key = self._stream_confirmation_reply(
                    confirmation_result, confirmation_chain, answered,
                    idle_without_task=idle_without_task)
                if stream_reply:
                    return {
                        "polls": polls,
                        "status": "confirmation_requested",
                        "heartbeat_tool_calls": max_tool_calls,
                        "confirmation_chain": confirmation_chain,
                        "confirmation_source": stream_key.split(":", 1)[0],
                    }
            tasks = response.get("tasks")
            task = next(
                (
                    item
                    for item in tasks
                    if isinstance(item, dict) and str(item.get("task_id", "")) == thread_id
                ),
                None,
            ) if isinstance(tasks, list) else None
            if task is None:
                no_task_polls += 1
                if not idle_since:
                    idle_since = time.monotonic()
                stream_text = (str(confirmation_result.get("stream_text") or "")
                               if isinstance(confirmation_result, dict) else "")
                if not no_task_logged and (stream_text or no_task_polls >= 3):
                    # 「没有 task 又没判出拒」在生产上只有两种可能：正文压根没到
                    # 适配器，或正文到了但特征没命中。这里把收到的正文尾巴落一条，
                    # 下次直接从日志分辨，不必再猜。
                    no_task_logged = True
                    _log("info", "general_task_missing polls=%d stream_text_len=%d tail=%s" % (
                        no_task_polls, len(stream_text), _log_value(stream_text[-200:], 220)))
                time.sleep(2)
                continue
            task_scan: dict[str, Any] = {
                "urls": [],
                "media_urls": [],
                "media_ids": [],
                "texts": [],
                "errors": [],
            }
            _scan_result(task, task_scan, "heartbeat")
            if task_scan["errors"]:
                raise DoubaoError(
                    "General Agent heartbeat reported an error: "
                    + _json_dumps(task_scan["errors"])
                )
            try:
                last_status = int(task.get("status"))
            except (TypeError, ValueError):
                last_status = None
            tool_calls = task.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                max_tool_calls = max(max_tool_calls, len(tool_calls))
            # 任务暂停 = 主 Agent 在等人答话；确认卡片若落在桌面端 UI 上，
            # adapter 永远看不到，只能靠暂停持续时间判断。
            if last_status == GENERAL_TASK_PAUSE:
                if not idle_since:
                    idle_since = time.monotonic()
            else:
                idle_since = 0.0
            if last_status == GENERAL_TASK_FINISH:
                return {
                    "polls": polls,
                    "status": "finished",
                    "heartbeat_tool_calls": max_tool_calls,
                }
            if last_status in {GENERAL_TASK_CANCEL, GENERAL_TASK_FAIL}:
                state = "cancelled" if last_status == GENERAL_TASK_CANCEL else "failed"
                raise DoubaoError(f"General Agent task {state}")
            time.sleep(2)
        raise DoubaoTimeoutError(
            f"General Agent heartbeat timed out (last status: {last_status})"
        )

    def _continue_async_stream(self, result: dict[str, Any]) -> None:
        task_id = result.get("task_id")
        if not task_id:
            return
        last_event_id = result.get("last_event_id", "0")
        # The async stream normally stays open until completion. Retry only
        # when it closes without FIN and made event-id progress.
        for _ in range(5):
            continuation = self._post_sse(
                "/chat/async/chunk_stream",
                {
                    "task_id": task_id,
                    "seq_start": int(last_event_id)
                    if str(last_event_id).isdigit()
                    else 0,
                    "append_scene": result.get("append_scene", 0),
                    "ext": {},
                },
            )
            previous_event_id = last_event_id
            _merge_result(result, continuation)
            last_event_id = result.get("last_event_id", previous_event_id)
            if continuation.get("finished") or last_event_id == previous_event_id:
                break

    def _execution_env_store(self) -> threading.local:
        # 测试夹具会绕过 __init__ 直接造客户端，这里兜底懒建。
        store = getattr(self, "_execution_env_local", None)
        if store is None:
            store = threading.local()
            self._execution_env_local = store
        return store

    def record_execution_environment(self, code: str, label: str = "", question: str = "") -> None:
        code = str(code or "").strip()
        if not code:
            return
        self._execution_env_store().value = {
            "code": code,
            "label": str(label or "").strip()[:200],
            "question": str(question or "").strip()[:200],
        }
        _log("info", "media_execution_environment code=%s label=%s" % (
            code, _log_value(label, 120)))

    def last_execution_environment(self) -> dict[str, str] | None:
        return getattr(self._execution_env_store(), "value", None)

    def _reset_execution_environment(self) -> None:
        self._execution_env_store().value = None

    def _start_task_runtime(self, runtime: ToolLocalTaskRuntime) -> None:
        with self._tool_dispatcher_lock:
            new_dispatcher = self._tool_dispatcher is None
            if new_dispatcher:
                self._tool_dispatcher = runtime.dispatcher
            dispatcher = self._tool_dispatcher
            runtime.dispatcher = dispatcher
            dispatcher.raise_if_failed()
            dispatcher.attach(runtime)
            try:
                # 流不在此刻建立：会话的真实 sandbox 要等首次链路拉取才知道，
                # 而同设备已有流时服务端会把新流停靠数分钟（见 dispatcher.resubscribe）。
                runtime.start()
            except Exception:
                runtime.stop()
                dispatcher.detach(runtime)
                if not dispatcher._tasks:
                    dispatcher.stop()
                    self._tool_dispatcher = None
                raise

    def live_tool_local(self) -> dict[str, Any] | None:
        """正在运行的任务的工具链计数；没有在跑就退回上一次的结果。

        远端排障最常发生在一句话刚发出去、卡片还没到的那几分钟，
        这时 /health 必须能看出“补投泵有没有起、卡片有没有被接住”。
        """
        with self._tool_dispatcher_lock:
            runtimes = list(self._live_tool_locals.values())
        if not runtimes:
            return self._last_tool_local
        merged: dict[str, Any] = {}
        for runtime in runtimes:
            try:
                part = runtime.summary()
            except Exception:  # 运行时刚被回收，忽略
                continue
            for key, value in part.items():
                if key == "confirmation_seen":
                    merged[key] = bool(merged.get(key)) or bool(value)
                elif value is None:
                    merged.setdefault(key, None)
                elif isinstance(value, (int, float)):
                    merged[key] = merged.get(key, 0) + value
                else:
                    merged[key] = value
        merged["active_tasks"] = len(runtimes)
        return merged

    def _finish_task_runtime(self, runtime: ToolLocalTaskRuntime) -> None:
        runtime.stop()
        with self._tool_dispatcher_lock:
            dispatcher = runtime.dispatcher
            dispatcher.detach(runtime)
            if not dispatcher._tasks and self._tool_dispatcher is dispatcher:
                dispatcher.stop()
                self._tool_dispatcher = None

    def _observe_agent_output(self, conversation_id: str, texts: list[str]) -> None:
        """收下 agent 侧实时输出里带视频短链的文本（轨迹 JSONL / 工具结果）。

        豆包 Work 会用第二个「执行」子 agent 跑工具，成片只作为
        `aka.doubaocdn.com/s/...` 写进它的正文或轨迹，宿主链路始终没有
        creation/vid。这些消息可能从 sandbox SSE 的 workspace.apply 来，也可能
        只能从 fetch_agent_miss 补投泵拉到；两路都汇到这里，轮询时就绪判定
        才能看到它们。只按会话归属，不按 agent id——同一轮里先后有两个 agent。
        """
        result = getattr(self, "_active_result", None)
        if not isinstance(result, dict) or not texts:
            return
        source = str(conversation_id or "")
        mine = str(result.get("conversation_id") or self._active_conversation_id or "")
        if source and mine and source != mine:
            _log("debug", "agent_output ignored conversation=%s active=%s" % (
                _log_value(source, 40), _log_value(mine, 40)))
            return
        added: list[str] = []
        with self._agent_output_lock:
            bucket = result.setdefault("_agent_outputs", [])
            for text in texts:
                value = str(text or "")[:8000]
                if not value or value in bucket or len(bucket) >= 24:
                    continue
                bucket.append(value)
                added.append(value)
        if added:
            _log("info", "media_agent_output conversation=%s snippets=%d urls=%s" % (
                _log_value(source or mine, 40), len(added),
                _log_value(",".join(_prose_video_candidates({}, added))[:300], 320)))

    def _bind_tool_conversation(self, conversation_id: str) -> None:
        self._active_conversation_id = str(conversation_id)
        if isinstance(self._active_tool_runtime, ToolLocalTaskRuntime):
            self._active_tool_runtime.dispatcher.bind(self._active_tool_runtime, str(conversation_id))

    def generate(self, kind: str, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        self._reset_execution_environment()
        # 账号级执行环境：网关按账号下发请求头，指定后请求体按所选环境改写；
        # 未指定则保持模板原样。选项卡不参与执行环境选择。
        environment_mode = normalize_execution_environment(
            options.get("execution_environment")
        )
        self._execution_environment_mode = environment_mode
        if environment_mode:
            self.record_execution_environment(environment_mode)
        if not prompt.strip():
            raise DoubaoError("prompt must not be empty")
        if "watermark" in options and not isinstance(options["watermark"], bool):
            raise DoubaoError("watermark must be a boolean")
        if kind == "video":
            validate_video_capability(options)
        if self.config.generation_mode == "client_ui":
            if not self._generation_lock.acquire(blocking=False):
                raise DoubaoBusyError(
                    "another client_ui generation is already running"
                )
            try:
                result = self._generate_via_client_ui(kind, prompt, options)
                return self._apply_media_preference(kind, result, options)
            finally:
                self._generation_lock.release()
        if not self._generation_slots.acquire(blocking=False):
            raise DoubaoBusyError("account generation capacity is full")
        # Auth/signing locks are shared; active conversation and tools belong to this request.
        job = copy.copy(self)
        job._active_tool_runtime = None
        job._active_conversation_id = ""
        job._chat_watchers = []
        job._reference_ids = set()
        job._generation_deadline = None
        job._last_heartbeat = None
        tool_runtime: ToolLocalTaskRuntime | None = None
        try:
            if self.config.tool_local_enabled:
                if self.transport != "http":
                    raise DoubaoError("tool-local execution requires direct HTTP transport")
                tool_runtime = ToolLocalTaskRuntime(job, ToolLocalDispatcher(self))
                job._active_tool_runtime = tool_runtime
                self._live_tool_locals[id(tool_runtime)] = tool_runtime
                self._start_task_runtime(tool_runtime)
            result = job._generate_via_protocol(kind, prompt, options)
            if tool_runtime is not None:
                tool_runtime.raise_if_failed()
                conversation_id = str(result.get("conversation_id", ""))
                local_files = tool_runtime.downloads_for(conversation_id)
                if local_files:
                    result["local_files"] = local_files
                    for path in local_files:
                        file_url = Path(path).resolve().as_uri()
                        _add_unique(result["urls"], file_url)
                        _add_unique(result["media_urls"], file_url)
                        if kind == "video" and VIDEO_PATH_RE.search(file_url):
                            _add_unique(result.setdefault("video_urls", []), file_url)
                        if kind == "audio" and AUDIO_PATH_RE.search(file_url):
                            _add_unique(result.setdefault("audio_urls", []), file_url)
                    if not result["errors"]:
                        result["status"] = (
                            "succeeded"
                            if kind != "video" or result.get("video_urls")
                            else "completed_without_media"
                        )
                result["tool_local"] = tool_runtime.summary()
                # 留一份最近一次的工具链计数给 /health，远端部署不用翻日志就能看出
                # 卡片有没有被接住（sandbox_connects / agent_miss_tool_calls / 已答卡片数）。
                self._last_tool_local = result["tool_local"]
            final_result = job._apply_media_preference(
                kind, result, options, deadline=job._generation_deadline)
            # 成功体与失败体同形：都带一份完整会话（用户 + 助手正文 + 卡片原文），
            # 排查时不用再靠「适配器日志里翻到哪一句」。
            job._attach_conversation(final_result)
            return final_result
        except Exception as exc:
            # 失败现场精简体挂在异常上，由 server 错误出口随错误体透传给网关；
            # 必须在 finally 停掉 tool runtime 之前采集（轨迹缓冲/补投泵还活着）。
            job._attach_failure_info(exc)
            raise
        finally:
            try:
                job._stop_chat_watchers()
                if tool_runtime is not None:
                    self._live_tool_locals.pop(id(tool_runtime), None)
                    self._finish_task_runtime(tool_runtime)
            finally:
                self._generation_slots.release()

    def _generate_via_protocol(
        self, kind: str, prompt: str, options: dict[str, Any]
    ) -> dict[str, Any]:
        # 总耗时用 wall clock：monotonic 会被测试 patch 成有限序列，
        # 这里不能多消耗一次。记录口径见 design.md D9。
        started_wall = time.time()
        deadline = time.monotonic() + self.config.timeout
        self._generation_deadline = deadline
        self._generation_prompt = prompt.strip()
        # 显式状态机：FINISH 不产生任何转移，状态由正文语义与成片到达决定。
        machine = MediaStateMachine()
        machine.transition(MediaState.DISPATCHING, "start")
        # 上游只原生出 720p：非 720p 档位先按 720p 生成基片，再走超分重建。
        rebuild_target = ""
        if kind == "video":
            requested = str(options.get("resolution") or "").strip().lower()
            if requested and requested != _VIDEO_BASE_RESOLUTION:
                rebuild_target = requested
                options = {**options, "resolution": _VIDEO_BASE_RESOLUTION}
        # 无水印交付要等本轮产物的原始身份，不能看到第一个视频 URL 就收工。
        require_original = not options.get("watermark", False)
        registrations = options.pop("_reference_registrations", None) or []
        self._reference_ids = self._collect_reference_ids(registrations)
        body = build_request(
            kind,
            prompt,
            options,
            self.config.body_template,
            self._resolve_bot_id(),
        )
        provision_workspace_skills(
            _request_workspace(str(body["client_meta"]["local_conversation_id"])),
            getattr(self.config, "skills_dir", ""),
        )
        if registrations:
            self._register_reference_resources(
                registrations,
                str(body["messages"][0].get("local_message_id") or ""),
                str(body["client_meta"].get("bot_id") or ""),
            )
        if isinstance(self._active_tool_runtime, ToolLocalTaskRuntime):
            self._active_tool_runtime.local_conversation_id = str(body["client_meta"]["local_conversation_id"])
        result = self._post_sse(
            "/chat/completion",
            body,
            stop_after_downlink=self.config.tool_local_enabled,
            # tool_local 下首个回执后还要跑十几分钟 general agent；云端确认卡
            # 只在这条流上实时下发，断开就只剩 120 秒超时后的轨迹。
            keep_open=self.config.tool_local_enabled,
        )
        result["kind"] = kind
        # 补投泵/轨迹线程按这个字典回流执行 agent 的成片短链（见 _observe_agent_output）。
        self._active_result = result
        if self.config.tool_local_enabled:
            # 先抢订阅再续流：真实 sandbox 只出现在链路里，而 Agent 往往十几秒内
            # 就下发 interaction.ask。晚一步订阅就拿不到卡片（服务端按 sandbox
            # 路由 tool_call），所以这里先用一次链路拉取把流建到正确 sandbox 上。
            self._prime_tool_stream(str(result.get("conversation_id", "")))
        if not getattr(self, "_chat_watchers", None):
            # 会话流已常驻，async 续流会重复消费同一批事件。
            self._continue_async_stream(result)
        # 关闭 tool_local 时没有轮询兜底，正文拒绝同样要当确定性失败，否则会被
        # 当成 completed_without_media 甩给网关做无意义的换号重试。
        self._raise_on_media_refusal(result)

        if self.config.tool_local_enabled:
            conversation_id = str(result.get("conversation_id", ""))
            if not conversation_id:
                raise DoubaoError(
                    "Chat response did not include a conversation_id: errors="
                    + _json_dumps(result.get("errors") or [])
                    + " events=" + _json_dumps(result.get("events") or {})
                )
            self._bind_tool_conversation(conversation_id)
            thread_id, initial_chain, task_id_source = self._wait_for_general_task(
                conversation_id
            )
            if isinstance(self._active_tool_runtime, ToolLocalTaskRuntime):
                self._active_tool_runtime.dispatcher.resubscribe(
                    _chain_sandbox_id(initial_chain)
                )
            _scan_result(initial_chain, result, "chain")
            self._raise_on_media_refusal(result, initial_chain)
            if result["errors"]:
                result["general_agent"] = {
                    "polls": 0,
                    "status": "failed",
                    "task_id_source": task_id_source,
                }
            else:
                general_agent = {"polls": 0, "heartbeat_tool_calls": 0,
                                 "task_id_source": task_id_source, "rounds": 1}
                answered_interactions: set[str] = set()
                settled_chain = initial_chain
                while not result["errors"]:
                    if time.monotonic() >= deadline:
                        raise DoubaoTimeoutError("Media interaction timed out")
                    answered_this_round = self._answer_chain_interactions(
                        settled_chain, answered_interactions) > 0
                    self._raise_on_media_refusal(result, settled_chain)
                    # 每轮都重新登记一次：agent id 可能到得比首个 5 秒窗口更晚，
                    # 补投泵靠它才能拉 fetch_agent_miss（桌面端占住 SSE 时唯一通道）。
                    self._subscribe_chain_sandbox(settled_chain)
                    media_ready = (self._video_ready(result, require_original) if kind == "video"
                                   else bool(result["media_urls"]))
                    if media_ready:
                        machine.transition(MediaState.DELIVERED, "chain")
                    if answered_this_round:
                        # 本轮已经用结构化卡片应答推进，绝不再叠一条正文 follow-up。
                        # 两者叠加会把流程反复推回确认环节：线上实测链路始终停在
                        # 「下面是生成前的完整参数确认」，走不到「已委派子智能体执行」，
                        # 于是白等满整轮预算。卡片优先，正文只在没有卡片时才应答。
                        _log("info", "media_interaction card_first skip_text_reply")
                        reply = ""
                        key = ""
                    else:
                        verdict = self._semantic_verdict(result, settled_chain)
                        if (intent_classifier.mode() == intent_classifier.MODE_AUTO
                                and verdict
                                and verdict["confidence"] >= 0.7):
                            # 语义判定生效：只有明确「在请求确认」才应答。
                            # dispatched / in_progress / none 一律不动作，交给轮询。
                            if verdict["intent"] == intent_classifier.INTENT_AWAITING_CONFIRM:
                                machine.transition(MediaState.AWAITING_CONFIRM, "semantic")
                                reply = "按要求生成"
                                key = _media_interaction_key(settled_chain)
                                _log("info", "media_reply_by_semantics intent=%s"
                                     % verdict["intent"])
                            else:
                                if verdict["intent"] == intent_classifier.INTENT_DISPATCHED:
                                    machine.transition(MediaState.GENERATING, "semantic")
                                reply = ""
                                key = ""
                        else:
                            reply = "" if media_ready else _media_interaction_reply(settled_chain)
                            key = _media_interaction_key(settled_chain)
                            if not reply and not media_ready:
                                reply, key = self._stream_confirmation_reply(
                                    result, settled_chain, answered_interactions)
                    if reply and key not in answered_interactions:
                        # Mark before posting: a repeated chain snapshot must not resubmit.
                        answered_interactions.add(key)
                        body = build_follow_up_request(body, settled_chain, reply)
                        # 新的确认轮会重开会话流；旧流留着会同时往 result 里写上一轮正文。
                        self._stop_chat_watchers()
                        result["stream_text"] = ""
                        confirmation_result = self._post_sse(
                            "/chat/completion", body, stop_after_downlink=True,
                            keep_open=self.config.tool_local_enabled, live_result=result)
                        if not getattr(self, "_chat_watchers", None):
                            self._continue_async_stream(confirmation_result)
                        # 上一轮正文已经判过拒；新的一轮从零拼，避免旧正文被反复重判。
                        if confirmation_result is not result:
                            result["stream_text"] = ""
                            _merge_result(result, confirmation_result)
                        result["confirmations"] = result.get("confirmations", 0) + 1
                        general_agent["rounds"] += 1
                        thread_id, settled_chain, source = self._wait_for_general_task(conversation_id)
                        general_agent["confirmation_task_id_source"] = source
                        _scan_result(settled_chain, result, "chain")
                        continue
                    agent = self._run_general_agent(
                        thread_id, confirmation_conversation_id=conversation_id,
                        confirmation_result=result, generation_kind=kind,
                        answered_interactions=answered_interactions, deadline=deadline)
                    general_agent["polls"] += agent["polls"]
                    general_agent["heartbeat_tool_calls"] = max(
                        general_agent["heartbeat_tool_calls"], agent.get("heartbeat_tool_calls", 0))
                    general_agent["status"] = agent["status"]
                    settled_chain = agent.get("confirmation_chain") or self._pull_chain(conversation_id)
                    self._subscribe_chain_sandbox(settled_chain)
                    _scan_result(settled_chain, result, "chain")
                    media_ready = (self._video_ready(result, require_original) if kind == "video"
                                   else bool(result["media_urls"]))
                    # 本轮卡片已答：不再用正文兜底，否则下一轮会重新发出
                    # 「按要求生成」，把流程推回确认环节。
                    if (not answered_this_round and not media_ready
                            and _media_interaction_reply(settled_chain)
                            and _media_interaction_key(settled_chain)
                            not in answered_interactions):
                        continue
                    if (not answered_this_round and not media_ready
                            and self._stream_confirmation_reply(
                                result, settled_chain, answered_interactions)[0]):
                        continue
                    if result["errors"]:
                        break
                    settled_chain = self._merge_chain_media(
                        conversation_id, result, kind,
                        answered_interactions=answered_interactions, deadline=deadline,
                        require_original=require_original,
                        # 心跳已 FINISH 且没媒体：只给链路落库一点余量，之后按
                        # 「这一跳不会出片」快速失败换号，不再等满剩余预算。
                        agent_finished_at=(
                            time.monotonic() if agent.get("status") == "finished" else None),
                    ) or {}
                    media_ready = (self._video_ready(result, require_original) if kind == "video"
                                   else bool(result["media_urls"]))
                    if media_ready or not (
                        (_media_interaction_reply(settled_chain)
                         and _media_interaction_key(settled_chain)
                         not in answered_interactions)
                        or self._stream_confirmation_reply(
                            result, settled_chain, answered_interactions)[0]
                    ):
                        break
                result["events"]["GENERAL_AGENT_HEARTBEAT"] = general_agent["polls"]
                result["general_agent"] = general_agent
            result["finished"] = True

        if kind == "video" and not result.get("video_urls"):
            self._resolve_video_media(result)
        if kind == "audio" and not result.get("audio_urls"):
            self._resolve_audio_media(result)

        if (
            rebuild_target
            and kind == "video"
            and not result["errors"]
            and (result.get("video_urls") or self._video_ready(result, require_original))
        ):
            self._rebuild_video_resolution(
                result, body, rebuild_target, require_original=require_original
            )

        # 终态只看「有没有媒体」，身份是否就绪交给 _apply_media_preference：
        # 那里会等待原始资源，等不到才判 ORIGINAL_MEDIA_UNAVAILABLE。
        media_ready = bool(
            result.get("video_urls") if kind == "video" else result["media_urls"]
        )
        result["status"] = (
            "failed"
            if result["errors"]
            else "succeeded"
            if media_ready
            else "completed_without_media"
            if result["finished"]
            else "pending"
        )
        if not machine.terminal:
            if result["errors"]:
                machine.transition(MediaState.FAILED, "errors")
            elif media_ready:
                machine.transition(MediaState.DELIVERED, "final")
            else:
                # 没有媒体也没有错误：预算耗尽或链路始终没出片。
                machine.transition(MediaState.EXPIRED, "no_media")
        result["media_state"] = machine.summary()
        result["total_elapsed_ms"] = int((time.time() - started_wall) * 1000)
        environment = self.last_execution_environment()
        if environment:
            result["execution_environment"] = environment
        return result

    def _submit_follow_up(
        self,
        body: dict[str, Any],
        chain: dict[str, Any],
        text: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """在已有会话里追加一轮对话；返回可直接发起下一轮追问的请求体。"""
        body = build_follow_up_request(body, chain, text)
        # 新一轮会重开会话流；旧流留着会同时往 result 里写上一轮正文。
        self._stop_chat_watchers()
        result["stream_text"] = ""
        follow = self._post_sse(
            "/chat/completion", body, stop_after_downlink=True,
            keep_open=self.config.tool_local_enabled, live_result=result)
        if not getattr(self, "_chat_watchers", None):
            self._continue_async_stream(follow)
        if follow is not result:
            result["stream_text"] = ""
            _merge_result(result, follow)
        result["confirmations"] = result.get("confirmations", 0) + 1
        return body

    def _rebuild_video_resolution(
        self,
        result: dict[str, Any],
        body: dict[str, Any],
        target: str,
        *,
        require_original: bool,
    ) -> None:
        """在已生成的 720p 基片上用提示词超分重建到目标档位。

        第二次生成会把基片一并回放到同一会话的链路里，所以先记录基片身份，
        只把基线之后出现的新视频当作重建结果；落定后清掉基线媒体，避免基片
        和重建片一起回给网关。

        重建沿用本轮生成预算（不再续时）：续时会让单次请求突破网关每跳预算，
        结果是网关先放弃、适配器继续空转。等不到新视频时回退基片交付，
        不再让重建把整轮预算吃满。
        """
        conversation_id = self._conversation_id(result)
        if not conversation_id:
            raise DoubaoError("Cannot rebuild video resolution without conversation_id")
        baseline = _media_baseline(result)
        chain = self._pull_chain(conversation_id)
        _scan_result(chain, result, "chain")
        _log("info", "video_resolution_rebuild start target=%s conversation=%s" % (
            target, _log_value(conversation_id, 60)))
        body = self._submit_follow_up(
            body, chain, f"将这个视频的分辨率改为{target}", result)
        result["resolution_rebuild"] = target
        budget_deadline = float(self._generation_deadline or 0)
        if budget_deadline <= 0:
            budget_deadline = time.monotonic() + self.config.timeout
            self._generation_deadline = budget_deadline
        started = time.monotonic()
        window = _rebuild_wait_seconds()
        deadline = min(budget_deadline, started + window)
        answered: set[str] = set()
        thread_id = ""
        if self.config.tool_local_enabled:
            thread_id, chain, _ = self._wait_for_general_task(conversation_id)
            if isinstance(self._active_tool_runtime, ToolLocalTaskRuntime):
                self._active_tool_runtime.dispatcher.resubscribe(
                    _chain_sandbox_id(chain))
            _scan_result(chain, result, "chain")

        def delivered() -> bool:
            return self._video_ready(result, require_original, baseline) or (
                self._accept_finished_rebuild_video(result, baseline))

        def finish() -> None:
            _drop_baseline_media(result, baseline)
            _log("info", "video_resolution_rebuild done target=%s" % target)

        while time.monotonic() < deadline:
            if self._active_tool_runtime is not None:
                self._active_tool_runtime.raise_if_failed()
            if delivered():
                finish()
                return
            if thread_id:
                agent = self._run_general_agent(
                    thread_id,
                    confirmation_conversation_id=conversation_id,
                    confirmation_result=result,
                    generation_kind="video",
                    answered_interactions=answered,
                    deadline=deadline,
                    media_baseline=baseline,
                )
                chain = agent.get("confirmation_chain") or self._pull_chain(
                    conversation_id)
                _scan_result(chain, result, "chain")
                if delivered():
                    finish()
                    return
                if result["errors"]:
                    _log("warn", "video_resolution_rebuild failed target=%s errors=%d" % (
                        target, len(result["errors"])))
                    return
                if agent["status"] == "confirmation_requested":
                    reply, key = self._rebuild_reply(chain, result, answered)
                    if reply and key not in answered:
                        answered.add(key)
                        body = self._submit_follow_up(body, chain, reply, result)
                        thread_id, chain, _ = self._wait_for_general_task(
                            conversation_id)
                        _scan_result(chain, result, "chain")
                        continue
            try:
                chain = self._merge_chain_media(
                    conversation_id, result, "video",
                    answered_interactions=answered, deadline=deadline,
                    require_original=require_original, media_baseline=baseline)
            except DoubaoTimeoutError:
                # 轮询窗口耗尽不能把整轮判死：跳出循环，交付 720p 基片。
                break
            if delivered():
                finish()
                return
            if result["errors"]:
                _log("warn", "video_resolution_rebuild failed target=%s errors=%d" % (
                    target, len(result["errors"])))
                return
            reply, key = self._rebuild_reply(chain, result, answered)
            if reply and key not in answered:
                answered.add(key)
                body = self._submit_follow_up(body, chain, reply, result)
                if thread_id:
                    thread_id, chain, _ = self._wait_for_general_task(
                        conversation_id)
                    _scan_result(chain, result, "chain")
                continue
            time.sleep(2)
        if delivered():
            finish()
            return
        # 等不到基线之后的新视频：保留 720p 基片交付（不 drop baseline），
        # 标记回退原因供网关/排查识别，避免整轮以 504 收尾再换号重烧一遍。
        _log("warn", "video_resolution_rebuild fallback target=%s waited=%.0fs window=%.0fs" % (
            target, max(0.0, time.monotonic() - started), window))
        result["resolution_rebuild_fallback"] = "no_new_media"

    def _rebuild_reply(
        self,
        chain: dict[str, Any],
        result: dict[str, Any],
        answered: set[str],
    ) -> tuple[str, str]:
        reply = _media_interaction_reply(chain)
        key = _media_interaction_key(chain) if reply else ""
        if not reply:
            reply, key = self._stream_confirmation_reply(result, chain, answered)
        return reply, key

