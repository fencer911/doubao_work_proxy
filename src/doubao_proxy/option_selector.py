"""选项卡选择：在一组选项里挑出能让任务继续执行的那一项。

替代 `option_ids[0]` 的死规则——第一项未必是「继续」。实测卡片是
「1 按要求生成 / 2 暂不生成」，第一项恰好正确只是运气；顺序由上游决定。

见 openspec/changes/replace-finish-grace-with-media-state-machine/design.md D5。
"""
from __future__ import annotations

import os
from typing import Any

from .llm import call_json
from .logutil import _log, _log_value

# 降级用的关键词优先级：命中即视为「推进任务」的选项。
_CONTINUE_KEYWORDS = ("生成", "继续", "确认", "允许", "下载", "同意", "按要求")

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_AUTO = "auto"


def mode() -> str:
    value = (os.environ.get("DOUBAO_OPTION_SELECTOR") or "").strip().lower()
    return value if value in (MODE_OFF, MODE_SHADOW, MODE_AUTO) else MODE_OFF


_SYSTEM = """你是豆包工作的选项卡选择器。给一组选项，选出能让任务继续执行下去的那一项。

只输出 json，格式严格如下：
{"option_id": "opt_2", "reason": "该选项表示继续按已确认参数生成", "confidence": 0.93}

选择标准：
1. 优先选表示「继续 / 生成 / 确认 / 允许 / 下载 / 同意 / 按要求」的选项。
2. 避免表示「取消 / 暂不 / 拒绝 / 稍后 / 跳过 / 关闭」的选项。
3. option_id 必须来自给定的选项列表，不得编造不存在的 id。
4. 如果所有选项都会让任务停下，选第一项并把 confidence 设为 0.5。
5. confidence 表示你的把握，0 到 1 之间。"""


def _keyword_pick(options: list[dict[str, Any]]) -> dict[str, Any]:
    """降级：按关键词挑，挑不到就回退第一项。"""
    for item in options:
        label = str(item.get("label") or "")
        if any(word in label for word in _CONTINUE_KEYWORDS):
            return {
                "option_id": str(item.get("option_id") or ""),
                "reason": "keyword:" + label[:40],
                "confidence": 0.5,
                "source": "keyword",
            }
    first = options[0] if options else {}
    return {
        "option_id": str(first.get("option_id") or ""),
        "reason": "fallback:first",
        "confidence": 0.0,
        "source": "first",
    }


def select(
    question: dict[str, Any],
    options: list[dict[str, Any]],
    *,
    task: dict[str, Any] | None = None,
    user_intent: str = "",
) -> dict[str, Any]:
    """选出推进任务的选项。

    返回 {"option_id", "reason", "confidence", "source"}。
    source 为 llm / keyword / first / invalid，便于事后区分是谁做的决定。
    """
    ids = [str(item.get("option_id") or "") for item in options if isinstance(item, dict)]
    if not ids or not all(ids):
        return {"option_id": "", "reason": "invalid options", "confidence": 0.0, "source": "invalid"}
    first = {
        "option_id": ids[0],
        "reason": "first",
        "confidence": 0.0,
        "source": "first",
    }
    current = mode()
    if current == MODE_OFF:
        # off = 完全保持现状（一律第一项），避免默认行为发生变化。
        return first
    verdict = _decide(question, options, ids, task=task, user_intent=user_intent)
    if current == MODE_SHADOW:
        # shadow = 只记录判定结果，实际仍取第一项，用于与人工标注比对。
        _log("info", "option_selector shadow would_pick=%s source=%s actual=first" % (
            verdict.get("option_id"), verdict.get("source")))
        return first
    return verdict


def _decide(
    question: dict[str, Any],
    options: list[dict[str, Any]],
    ids: list[str],
    *,
    task: dict[str, Any] | None = None,
    user_intent: str = "",
) -> dict[str, Any]:
    """LLM 优先，失败或低置信时回落关键词，再回落第一项。"""
    payload = {
        "question": {
            "title": str(question.get("title") or question.get("display_message") or ""),
            "multi_select": bool(question.get("multi_select")),
        },
        "options": [
            {"option_id": str(o.get("option_id")), "label": str(o.get("label") or "")}
            for o in options if isinstance(o, dict)
        ],
        "task": task or {},
        "user_intent": (user_intent or "")[:200],
        "note": "请以 json 输出 option_id / reason / confidence",
    }
    parsed = call_json(_SYSTEM, payload)
    if not parsed:
        return _keyword_pick(options)
    option_id = str(parsed.get("option_id") or "").strip()
    if option_id not in ids:
        _log("warn", "option_selector_invalid id=%s" % _log_value(option_id, 60))
        return _keyword_pick(options)
    try:
        confidence = float(parsed.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < 0.7:
        _log("info", "option_selector_low_confidence c=%.2f -> keyword" % confidence)
        return _keyword_pick(options)
    verdict = {
        "option_id": option_id,
        "reason": str(parsed.get("reason") or "")[:200],
        "confidence": confidence,
        "source": "llm",
    }
    _log("info", "option_selector option=%s confidence=%.2f reason=%s" % (
        option_id, confidence, _log_value(verdict["reason"], 160)))
    return verdict
