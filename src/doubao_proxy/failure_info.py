"""失败现场精简采集：generate() 抛异常时把 agent 现场浓缩成可入库的结构。

网关把适配器错误体原样存进失败任务记录（attempts[].response_body），这里只留
能定位「卡在哪一步」的字段，体积控制在几十 KB：完整 SSE/轨迹原文是 MB 级且
同一内容重复 3~4 次，不适合进 SQL 列。拿到 locate 键后仍可事后拉全量补细节。
"""
from __future__ import annotations

import json
import time
from typing import Any

from .errors import DoubaoError, DoubaoMediaNoDeliveryError, DoubaoMediaRefusalError
from .generation import _chain_agent_ids, _chain_sandbox_id
from .logutil import _log, _log_value
from .sse import _message_text_parts, chain_conversation, truncate_utf8
from .util import _maybe_json

# 失败后采集的总时间预算：网关任务预算有限，采集不能把错误响应拖到被掐断。
_COLLECT_BUDGET_SECONDS = 10.0
# 「任务已结束但没产物」的采集必须近乎不花时间：这一跳注定要换号，采集只
# 复用轮询期间已经拿到的链路快照，允许的最坏情况就是再拉一次链路。
_LIGHT_BUDGET_SECONDS = 2.0
_TRAJECTORY_TAIL_ENTRIES = 30
_ENTRY_CHAR_LIMIT = 1024
_STREAM_TEXT_TAIL = 2000
# 失败记录里的正文（流式拼接 / texts 累积）：网关侧响应体上限已到 500KB，
# 这里按字节给足 200KB，正常一轮会话（几 KB）不会被截断。
_STREAM_TEXT_FULL = 200 * 1024
# 链路快照是「结构视图」，正文以 conversation 为准；这里仍留 8KB 便于单条对照。
_CHAIN_TEXT_LIMIT = 8 * 1024
_EXT_VALUE_LIMIT = 500
_HEARTBEAT_RESPONSE_LIMIT = 8192
_MISS_AGENT_LIMIT = 3
_AGENT_EVENT_LIMIT = 30
_CARD_TEXT_LIMIT = 2000
_EXT_KEYS = (
    "reply_unique_key",
    "commerce_model_data_v1",
    "commerce_usage_data_v1",
    "finish_reason_chat",
    "bot_state",
)


def _truncate_entry(entry: Any) -> Any:
    raw = json.dumps(entry, ensure_ascii=False, sort_keys=True)
    if len(raw) <= _ENTRY_CHAR_LIMIT:
        return entry
    return {"_truncated": raw[:_ENTRY_CHAR_LIMIT]}


def _message_text(message: dict[str, Any]) -> str:
    return "\n".join(_message_text_parts(message))


def _block_summary(block: Any) -> dict[str, Any]:
    """一条消息里每个块只留「是什么类型、里面装了什么键」。

    卡片有没有投到这一跳，全看这里有没有 `interaction_ask_block`；排障时
    第一眼要判断的就是这件事，所以块结构必须原样带上。
    """
    if not isinstance(block, dict):
        return {"block_type": None, "content_keys": []}
    inner = block.get("content")
    content_keys = sorted(inner.keys()) if isinstance(inner, dict) else []
    summary: dict[str, Any] = {
        "block_type": block.get("block_type"),
        "content_type": block.get("content_type"),
        "content_status": block.get("content_status"),
        "content_keys": content_keys,
    }
    inner_block = inner.get("elapsed_block") if isinstance(inner, dict) else None
    if isinstance(inner_block, dict):
        summary["elapsed"] = inner_block.get("elapsed_ms") or inner_block.get("elapsed")
    return summary


def _chain_interaction_cards(chain: dict[str, Any]) -> list[dict[str, Any]]:
    """把链路里出现的交互卡原样摘出来（含标题、选项、clarify_id、状态）。

    只要卡片到过链路，这里就一定看得到；为空就说明这一跳压根没收到卡，
    不用再去猜「是不是规则没命中」。
    """
    cards: list[dict[str, Any]] = []
    for message in chain.get("messages") or []:
        if not isinstance(message, dict):
            continue
        for block in message.get("content_block") or []:
            inner = block.get("content") if isinstance(block, dict) else None
            if not isinstance(inner, dict):
                continue
            card = inner.get("interaction_ask_block")
            if not isinstance(card, dict):
                continue
            raw = json.dumps(card, ensure_ascii=False)
            if len(raw) > _CARD_TEXT_LIMIT:
                cards.append({
                    "index_in_conv": message.get("index_in_conv"),
                    "_truncated": raw[:_CARD_TEXT_LIMIT],
                })
                continue
            cards.append({
                "index_in_conv": message.get("index_in_conv"),
                "clarify_id": card.get("clarify_id"),
                "status": card.get("status"),
                "title": card.get("title"),
                "questions": card.get("questions"),
            })
    return cards


def _trajectory_entries(content: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for line in str(content or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


class FailureInfoMixin:
    def _attach_failure_info(self, exc: Exception) -> None:
        """best-effort：采集失败只记日志，绝不吞掉或替换原始异常。"""
        # 失败一律要带现场（成功/失败同形）。拒绝与「FINISH 无产物」都要快速
        # 换号，所以走 light：只用轮询期间已缓存的链路，绝不额外发网络请求。
        refusal = isinstance(exc, DoubaoMediaRefusalError)
        light = refusal or isinstance(exc, DoubaoMediaNoDeliveryError)
        try:
            info = self._collect_failure_info(exc, light=light, pull_chain=not refusal)
        except Exception as collect_exc:
            _log("warn", "failure_info collect failed: %s" % _log_value(str(collect_exc), 200))
            return
        if info is not None:
            try:
                exc.failure_info = info
            except Exception:
                pass

    def _attach_conversation(self, result: dict[str, Any]) -> None:
        """成功体也带完整会话：与失败体同形，两边可以直接对照。

        取轮询结束时缓存的最后一份链路（`_last_chain`），拿不到就跳过——
        成功路径不能再为「补一份现场」多发一次网络请求。
        """
        if not isinstance(result, dict) or "conversation" in result:
            return
        try:
            conversation = chain_conversation(getattr(self, "_last_chain", None))
        except Exception as exc:  # best-effort，绝不影响成功返回
            _log("warn", "conversation snapshot failed: %s" % _log_value(str(exc), 200))
            return
        if conversation:
            result["conversation"] = conversation

    def _collect_failure_info(
        self,
        exc: Exception,
        *,
        light: bool = False,
        pull_chain: bool = True,
    ) -> dict[str, Any] | None:
        conversation_id = str(getattr(self, "_active_conversation_id", "") or "")
        result = getattr(self, "_active_result", None)
        if not conversation_id and isinstance(result, dict):
            conversation_id = str(result.get("conversation_id") or "")
        if not conversation_id:
            return None
        started = time.monotonic()
        budget = _LIGHT_BUDGET_SECONDS if light else _COLLECT_BUDGET_SECONDS

        def expired() -> bool:
            return time.monotonic() - started >= budget

        runtime = getattr(self, "_active_tool_runtime", None)
        dispatcher = getattr(runtime, "dispatcher", None)
        info: dict[str, Any] = {
            "error": {"type": type(exc).__name__, "message": str(exc)[:1000]},
            "locate": {
                "conversation_id": conversation_id,
                "device_id": str(getattr(self.config, "tool_device_id", "") or ""),
                "sandbox_id": "",
                "agent_ids": [],
                "thread_id": "",
            },
            "trajectory_tail": [],
            "chain_snapshot": [],
            "conversation": [],
            "interaction_cards": [],
            "answered_cards": [],
            "agent_miss_tool_calls": [],
            "stream_text_tail": "",
            "stream_text": "",
            "texts": "",
            "chain_polls": None,
            "general_agent": None,
            "confirmations": None,
            "heartbeat": None,
            "agent_events": [],
            "tool_local": None,
            "collect_meta": {
                "elapsed_ms": 0,
                "partial": False,
                "mode": "light" if light else "full",
            },
        }
        locate = info["locate"]
        heartbeat = getattr(self, "_last_heartbeat", None)
        if isinstance(heartbeat, dict):
            request = heartbeat.get("request")
            response = heartbeat.get("response")
            raw = json.dumps(response, ensure_ascii=False)
            if len(raw) > _HEARTBEAT_RESPONSE_LIMIT:
                response = {"_truncated": raw[:_HEARTBEAT_RESPONSE_LIMIT]}
            info["heartbeat"] = {"request": request, "response": response}
            task_ids = (request or {}).get("task_ids") or []
            if task_ids:
                locate["thread_id"] = str(task_ids[0])
        if isinstance(result, dict):
            stream_text = str(result.get("stream_text") or "")
            info["stream_text"] = truncate_utf8(
                stream_text, _STREAM_TEXT_FULL, keep_tail=True)
            info["stream_text_tail"] = stream_text[-_STREAM_TEXT_TAIL:]
            texts = [str(item).strip() for item in (result.get("texts") or [])
                     if str(item).strip()]
            info["texts"] = truncate_utf8("\n".join(texts), _STREAM_TEXT_FULL)
            info["chain_polls"] = result.get("chain_polls")
            info["general_agent"] = result.get("general_agent")
            info["confirmations"] = result.get("confirmations")
            # 结果里若已经带过会话快照（成功路径会挂），失败时一并带上。
            if isinstance(result.get("conversation"), list):
                info["conversation"] = result["conversation"]

        writes: list[dict[str, Any]] = []
        seen: set[str] = set()

        def take_writes(agent_id: str, entries: list[dict[str, Any]]) -> None:
            for entry in entries:
                key = json.dumps(entry, ensure_ascii=False, sort_keys=True)
                if key in seen:
                    continue
                seen.add(key)
                writes.append({"agent_id": agent_id, "entry": entry})

        agent_ids: list[str] = []
        if runtime is not None:
            try:
                info["tool_local"] = runtime.summary()
            except Exception:
                pass
            for item in list(getattr(runtime, "trajectory_tail", None) or []):
                if isinstance(item, dict) and isinstance(item.get("entry"), dict):
                    take_writes(str(item.get("agent_id") or ""), [item["entry"]])
        # 卡片原文 + 我们回的答案：链路里常常没有卡片（走 tool_local /
        # agent_miss），这是判断「没收到卡」还是「答错选项」的唯一证据。
        for owner in (runtime, dispatcher):
            cards = getattr(owner, "recent_cards", None)
            if not cards:
                continue
            try:
                info["answered_cards"].extend(list(cards)[-5:])
            except TypeError:
                pass
        if dispatcher is not None:
            # 补投泵的真实计数在设备级 dispatcher 上，任务 runtime 的同名
            # 计数器恒 0；只记任务侧会让排障误判「泵没工作」。
            if isinstance(info["tool_local"], dict):
                try:
                    info["tool_local"]["dispatcher"] = dispatcher.summary()
                except Exception:
                    pass
            # 卡片到底有没有经 agent_miss 这一路到过本机：只记名字就够判断。
            recent = getattr(dispatcher, "recent_tool_calls", None)
            if recent:
                try:
                    info["agent_miss_tool_calls"] = list(recent)[-20:]
                except TypeError:
                    pass
            for agent_id, sandbox in dict(getattr(dispatcher, "agent_ids", {}) or {}).items():
                if agent_id not in agent_ids:
                    agent_ids.append(agent_id)
                if sandbox and not locate["sandbox_id"]:
                    locate["sandbox_id"] = str(sandbox)

        chain: dict[str, Any] = {}
        # light 模式优先用轮询里已经拿到的最后一份链路快照，避免失败路径再
        # 多一次网络往返；没有缓存才补拉一次（仍在 2s 预算内）。
        cached_chain = getattr(self, "_last_chain", None)
        if light and isinstance(cached_chain, dict) and cached_chain.get("messages"):
            chain = cached_chain
        elif not pull_chain or expired():
            # 拒绝路径连补拉都不做：正文已走 refusal_text，这里只补结构现场。
            info["collect_meta"]["partial"] = True
        else:
            try:
                chain = self._pull_chain(conversation_id)
            except DoubaoError as pull_exc:
                info["collect_meta"]["partial"] = True
                info["collect_meta"]["chain_error"] = str(pull_exc)[:300]
        if chain:
            sandbox = _chain_sandbox_id(chain)
            if sandbox:
                locate["sandbox_id"] = sandbox
            for agent_id in _chain_agent_ids(chain):
                if agent_id not in agent_ids:
                    agent_ids.append(agent_id)
            info["interaction_cards"] = _chain_interaction_cards(chain)
            # 完整会话（用户 + 助手）永远是第一现场，优先保证它完整。
            if not info["conversation"]:
                info["conversation"] = chain_conversation(chain)
            snapshot: list[dict[str, Any]] = []
            for message in chain.get("messages") or []:
                if not isinstance(message, dict):
                    continue
                ext = message.get("ext") if isinstance(message.get("ext"), dict) else {}
                snapshot.append({
                    "message_id": str(message.get("message_id") or ""),
                    "user_type": str(message.get("user_type") or ""),
                    "index_in_conv": message.get("index_in_conv"),
                    "status": message.get("status"),
                    "content_status": message.get("content_status"),
                    "blocks": [_block_summary(block)
                               for block in (message.get("content_block") or [])],
                    "text": truncate_utf8(_message_text(message), _CHAIN_TEXT_LIMIT,
                                          keep_tail=True),
                    "ext": {
                        key: str(ext[key])[:_EXT_VALUE_LIMIT]
                        for key in _EXT_KEYS
                        if ext.get(key) not in (None, "")
                    },
                })
            info["chain_snapshot"] = snapshot
        if not locate["sandbox_id"]:
            stream_sandbox = str(getattr(self, "_stream_sandbox", "") or "")
            if stream_sandbox and not stream_sandbox.startswith("deferred-"):
                locate["sandbox_id"] = stream_sandbox

        events: list[dict[str, Any]] = []
        # light 模式不打网络：agent_miss 现场由 runtime 的 recent_tool_calls 提供。
        for agent_id in ([] if light else agent_ids[:_MISS_AGENT_LIMIT]):
            if expired():
                info["collect_meta"]["partial"] = True
                break
            try:
                response = self._post_json(
                    "/alice/office/tool_local/msg/fetch_agent_miss",
                    {"agent_id": agent_id, "agent_type": "main_agent",
                     "begin_seq": 0, "limit": 50},
                )
            except DoubaoError:
                info["collect_meta"]["partial"] = True
                continue
            for msg in ((response.get("data") or {}).get("msgs") or []):
                body = msg.get("body") if isinstance(msg, dict) else None
                if not isinstance(body, dict):
                    continue
                finished = body.get("agent_finished")
                if finished is not None:
                    events.append({
                        "type": "agent_finished",
                        "agent_id": agent_id,
                        "detail": json.dumps(finished, ensure_ascii=False)[:_EXT_VALUE_LIMIT],
                    })
                tool_call = body.get("tool_call")
                if isinstance(tool_call, dict):
                    events.append({
                        "type": "tool_call",
                        "agent_id": agent_id,
                        "name": str(tool_call.get("name") or ""),
                        "id": str(tool_call.get("id") or ""),
                    })
                command = body.get("cmd_call")
                if not isinstance(command, dict) or command.get("name") != "local.workspace.apply":
                    continue
                request = _maybe_json(command.get("input") or {})
                operations = request.get("operations") if isinstance(request, dict) else None
                for operation in operations or []:
                    if not isinstance(operation, dict):
                        continue
                    path = str(operation.get("path") or "")
                    if not path.endswith("/system/trajectory.jsonl"):
                        continue
                    write_agent = (
                        path.split("/agents/")[-1].split("/")[0]
                        if "/agents/" in path else agent_id
                    )
                    take_writes(write_agent, _trajectory_entries(operation.get("content")))

        locate["agent_ids"] = agent_ids
        info["trajectory_tail"] = [
            {"agent_id": item["agent_id"], "entry": _truncate_entry(item["entry"])}
            for item in writes[-_TRAJECTORY_TAIL_ENTRIES:]
        ]
        info["agent_events"] = events[-_AGENT_EVENT_LIMIT:]
        info["collect_meta"]["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        _log(
            "info",
            "failure_info collected mode=%s conversation=%s writes=%d chain=%d "
            "msgs=%d cards=%d texts=%d elapsed_ms=%d partial=%s" % (
                info["collect_meta"]["mode"],
                _log_value(conversation_id, 40), len(info["trajectory_tail"]),
                len(info["chain_snapshot"]), len(info["conversation"]),
                len(info["interaction_cards"]),
                len(info["texts"]), info["collect_meta"]["elapsed_ms"],
                info["collect_meta"]["partial"],
            ),
        )
        return info