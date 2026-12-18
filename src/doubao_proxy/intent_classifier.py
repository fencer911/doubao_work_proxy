"""正文意图判定：替代正则，判断助手这条正文在请求确认、宣告派发还是宣告失败。

为什么不用正则：实测同一段正文里，`确认.{0,60}(?:生成|开始|继续)` 因 re.S
跨行匹配到参数列表，`(?:视频|图片|音频|素材)?生成参数(?:确认|核对|复核)` 命中的
是正文开头的预告语「然后给你完整的生成参数确认」。收紧单个子模式只会把误判
推到下一段文本，因此整体改为语义判定。

见 openspec/changes/replace-finish-grace-with-media-state-machine/design.md D8。
"""
from __future__ import annotations

import os
from typing import Any

from .llm import call_json
from .logutil import _log, _log_value

INTENT_DISPATCHED = "dispatched"
INTENT_AWAITING_CONFIRM = "awaiting_confirm"
INTENT_FAILED = "failed"
INTENT_IN_PROGRESS = "in_progress"
INTENT_NONE = "none"
INTENTS = (
    INTENT_DISPATCHED,
    INTENT_AWAITING_CONFIRM,
    INTENT_FAILED,
    INTENT_IN_PROGRESS,
    INTENT_NONE,
)

# 分类器模式：off（默认，不调用）/ shadow（只记录不动作）/ auto（结果生效）
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_AUTO = "auto"


def mode() -> str:
    value = (os.environ.get("DOUBAO_INTENT_CLASSIFIER") or "").strip().lower()
    return value if value in (MODE_OFF, MODE_SHADOW, MODE_AUTO) else MODE_OFF


_SYSTEM = """你是豆包工作视频生成流程的状态判定器。给一段助手回复，判断它属于哪一类。

只输出 json，格式严格如下：
{"intent": "dispatched", "evidence": "引用的原句", "confidence": 0.93}

intent 只能取以下五个值之一：

- dispatched：已派发或已开始制作。典型措辞「已委派子智能体执行」「子智能体 xxx 已开始工作」「已开始按确认方案制作」「生成完成后会直接交付给你」。
- awaiting_confirm：正在请求用户确认。典型措辞「是否按以上参数继续生成？」「请确认参数后再开始」「请选择」。
- failed：明确表示不会出片。典型措辞「没有产出视频」「被素材合规校验拦截」「参考图片里含有不符合规定的人脸」「需要先打开素材合规承诺」。
- in_progress：进行中的播报但尚未派发。典型措辞「正在读取技能」「我先核实素材」「规则已读完」。
- none：以上都不是。

判断要点：
1. 主 agent 派发子智能体后自己结束对话属于正常流程，不等于失败。
2. 正文里出现台词、分镜描述、问号，都不改变上述判断。
3. 一段正文里既有大量参数清单、结尾又写「已确认。我现在派发执行任务」时，判 dispatched。
4. confidence 表示你的把握，0 到 1 之间。
5. evidence 必须逐字引用原文，不得改写或编造。"""


def classify(
    text: str,
    *,
    already_answered: int = 0,
    has_card: bool = False,
    general_task_status: int | None = None,
    elapsed_s: float = 0.0,
) -> dict[str, Any]:
    """判定一段助手正文的意图。

    返回值固定为 {"intent", "evidence", "confidence"}；分类器关闭、调用失败、
    返回非法枚举或置信度不足时，一律返回 intent=none（调用方不动作）。
    """
    blank = {"intent": INTENT_NONE, "evidence": "", "confidence": 0.0}
    if not text or not text.strip():
        return blank
    if mode() == MODE_OFF:
        return blank
    payload = {
        "text_tail": text[-1200:],
        "text_len": len(text),
        "already_answered": already_answered,
        "has_card": has_card,
        "general_task_status": general_task_status,
        "elapsed_s": round(elapsed_s, 1),
        "note": "请以 json 输出 intent / evidence / confidence",
    }
    parsed = call_json(_SYSTEM, payload)
    if not parsed:
        return blank
    intent = str(parsed.get("intent") or "").strip().lower()
    if intent not in INTENTS:
        _log("warn", "intent_classifier_unknown intent=%s" % _log_value(intent, 40))
        return blank
    try:
        confidence = float(parsed.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    verdict = {
        "intent": intent,
        "evidence": str(parsed.get("evidence") or "")[:300],
        "confidence": confidence,
    }
    _log("info", "intent_classifier intent=%s confidence=%.2f evidence=%s" % (
        intent, confidence, _log_value(verdict["evidence"], 160)))
    return verdict
