"""交互卡片：问句/选项卡识别、应答块构建与去重键。

纯函数集合，不依赖客户端或运行时；runtime / protocol / client 都从这里取，
避免同一套卡片扫描规则散落在多处。

执行环境不参与卡片应答：执行环境由网关请求头主动选择，请求体在 protocol 里
按所选环境改写，上游不会把执行环境做成选项卡。
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any

from . import option_selector
from .logutil import _log, _log_value
from .util import _json_dumps, _maybe_json

# 账号级执行环境（网关管理端可切换）：cloud / local / ""（不指定）。
EXECUTION_ENVIRONMENT_HEADER = "X-Doubao-Execution-Environment"
EXECUTION_ENVIRONMENT_CLOUD = "cloud"
EXECUTION_ENVIRONMENT_LOCAL = "local"
EXECUTION_ENVIRONMENTS = (EXECUTION_ENVIRONMENT_CLOUD, EXECUTION_ENVIRONMENT_LOCAL)


def normalize_execution_environment(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in EXECUTION_ENVIRONMENTS else ""


def _is_media_confirmation(text: str) -> bool:
    return bool(re.search(
        r"生成前确认|是否.{0,120}(?:生成|继续|开始|允许|下载)|(?:请|等待).{0,20}确认|"
        r"确认.{0,60}(?:生成|开始|继续)|按要求生成[？?]|"
        r"请.{0,30}(?:回复|点击).{0,30}(?:按要求生成|确认|继续|生成)|"
        # 视频技能的参数确认卡，卡片标题实测为
        # 「是否按照以上参数开始生成这条 24 秒视频」：先声明「按以上参数」再问
        # 是否开始，跟单纯问「是否生成」不是同一个句式，单独列一条，避免被
        # 「按照以上参数」这段插话挤到 120 字窗口之外。
        r"是否.{0,60}(?:按|依据|使用)[^。！？\n]{0,24}"
        r"(?:参数|设置|配置|规格|要求)[^。！？\n]{0,24}(?:开始|生成|继续|制作)"
        # agent 在弹卡前会先把参数整理成一份清单（正文「## 视频生成参数确认」+
        # 模型/时长/比例/条数），随后那张卡才是「是否按照以上参数开始生成…」。
        # 卡片只投到桌面端 UI 时，正文这份清单就是唯一还能自动确认的信号，
        # 不认它就只能干等 agent 的 120s ask 超时。
        r"|(?:视频|图片|音频|素材)?生成参数(?:确认|核对|复核)"
        r"|两个?选项[：:]", text, re.S))


# 端侧拒绝生成时的正文特征。这类回复不会产生 general task，也不会产生媒体，
# 轮询到超时也等不到结果，必须在轮询里当终态处理。
_MEDIA_REFUSAL_RE = re.compile(
    r"(?:很?抱歉|对不起|很遗憾)[^。！？\n]{0,60}"
    r"(?:无法|不能|没法|不支持|做不到|没有(?:权限|办法|能力))"
    r"|(?:我|目前|当前|暂时|这边)[^。！？\n]{0,12}(?:无法|不能|没法|不支持)"
    r"[^。！？\n]{0,20}(?:读取|识别|解析|访问|获取|处理|生成|延长|续写|下载|上传|完成|执行)"
    r"|(?:无法|不能|没法)[^。！？\n]{0,16}(?:读取|识别|解析|访问|获取)"
    r"[^。！？\n]{0,16}(?:附件|视频|图片|文件|素材)"
    r"|(?:无法|不能|没法)[^。！？\n]{0,6}(?:生成|延长|续写)"
    r"[^。！？\n]{0,8}(?:视频|图片|图像|音频|内容)"
    r"|(?:不支持|无法支持)[^。！？\n]{0,12}(?:该|这个|此|这类|这种|延长|续写|读取|上传|下载|生成)"
    # 否定式不算失败：「生成成功，无失败」「生成没有失败」是在报成功。
    # 用 tempered 写法要求中间 0~4 字内不出现否定词，避免「生成」+「失败」
    # 隔着「成功，无」被误命中。
    r"|(?:生成|任务|请求)(?:(?![无没未不0零])[^。！？\n]){0,4}(?:失败|出错|异常|被中断)"
    r"|(?:i'?m sorry|sorry|i apologi[sz]e)[^.\n]{0,60}"
    r"(?:cannot|can ?not|can'?t|unable to|not able to)"
    r"|(?:cannot|can ?not|can'?t|unable to|not able to)[^.\n]{0,40}"
    r"(?:read|access|process|generate|extend|analy[sz]e)[^.\n]{0,30}"
    r"(?:attachment|video|image|file)"
    r"|(?:generation|task|request)[^.\n]{0,10}(?:failed|error)"
    # 「需要我继续帮你优化这个提示词吗？」——端侧不打算出片、改问你还要不要它改
    # 提示词。这句本身不产出 media，也不会起 general task，同样只能当终态。
    r"|(?:需要|要不要|是否要)我[^。！？\n]{0,12}(?:帮你)?(?:继续)?"
    r"(?:优化|调整|改写|重写|完善|润色)[^。！？\n]{0,10}提示词"
    r"|(?:would you like|do you want) me to[^.\n]{0,20}"
    r"(?:refine|improve|adjust|rewrite)[^.\n]{0,20}prompt",
    re.I,
)


# 「这一轮已经判定不出片」的终态表述。上面 _MEDIA_REFUSAL_RE 靠「无法/不支持」
# 这类能力否决词识别，覆盖不到上游改用「叙事」方式宣布失败的说法：生产
# cgt-dbw-d4d0b06d… 的首跳原文是
#   「这次生成没有完成：工具在执行过程中被素材合规校验拦截，返回的结果是参考
#     图片里含有不符合规定的人脸，因此没有产出视频，我也没有自行重试…」
# 全句没有「无法/不支持/抱歉」，旧正则一条都不命中，于是白白等满 593 次链路
# 轮询（1465s）才报 504。这类句子必须单独识别：
#   1) 带「这次/本次/本轮」限定的完成状态否定；
#   2) 明确「没有产出视频/图片」；
#   3) 合规/审核拦截（含「不符合规定的人脸」这类结果描述）；
#   4) 「没有自行重试」——端侧在告诉你它不会自己再试；
#   5) 要求打开「素材合规承诺」/先完成某项设置——账号级前置开关没开。
_MEDIA_ABORT_RE = re.compile(
    r"(?:这次|本次|本轮|这一轮|该次|当前)(?:的)?(?:生成|制作|渲染|出片)"
    r"[^。！？\n]{0,10}(?:没有完成|未完成|未能完成|没能完成|没有成功|未成功|失败)"
    r"|(?:没有|未能|没能|无法|不能)(?:再)?(?:产出|生成出?|输出|渲染出?)"
    r"[^。！？\n]{0,6}(?:视频|图片|图像|成片|音频|素材)"
    r"|(?:素材|内容|图片|参考图|附件|人脸|画面)[^。！？\n]{0,12}"
    r"(?:合规|审核|安全)[^。！？\n]{0,10}(?:拦截|不通过|未通过|拒绝|拦下)"
    r"|(?:被|因|由于)[^。！？\n]{0,16}(?:合规校验|合规审核|内容审核|安全审核|素材校验)"
    r"[^。！？\n]{0,6}(?:拦截|拦下|拒绝|卡住|阻断)"
    r"|(?:含有|存在|包含|检测到)[^。！？\n]{0,10}不符合(?:规定|规范|要求)"
    r"|(?:没有|未|不会)自行(?:重试|重做|重新生成)"
    r"|(?:打开|开启|勾选)[^。！？\n]{0,10}(?:素材合规承诺|合规承诺|内容合规)"
    r"|(?:需要你|请你|得先|要先)[^。！？\n]{0,12}(?:完成|打开|开启|勾选)"
    r"[^。！？\n]{0,10}(?:设置|承诺|合规|开关)",
)

# 进度播报里也会出现「没完成」，但那是「还在跑」，不能当终态提前换号。
# 只在没有命中强特征（合规拦截/没产出/要求改设置）时用来否决。
_MEDIA_ABORT_PENDING_RE = re.compile(
    r"(?:还在|仍在|正在|继续)[^。！？\n]{0,8}(?:生成|制作|渲染|出片|处理)"
    r"|请(?:稍候|稍等|耐心等)"
    r"|(?:进度|排队|渲染)[^。！？\n]{0,6}(?:\d{1,3}\s*%)"
)

# 强特征：命中即视为终态，不管正文里是否还有「正在生成」的安抚句。
_MEDIA_ABORT_STRONG_RE = re.compile(
    r"合规|审核[^。！？\n]{0,6}(?:拦截|不通过|未通过)|不符合(?:规定|规范|要求)"
    r"|(?:没有|未能|没能)[^。！？\n]{0,4}(?:产出|生成出?)"
    r"|(?:打开|开启|勾选)[^。！？\n]{0,10}(?:合规|承诺)"
)


def _media_refusal_snippet(text: str) -> str:
    """返回命中拒绝/终态特征的那一小段原文，未命中返回空串。"""
    if not text or not text.strip():
        return ""
    match = _MEDIA_REFUSAL_RE.search(text)
    if match:
        return match.group(0).strip()
    abort = _MEDIA_ABORT_RE.search(text)
    if not abort:
        return ""
    if not _MEDIA_ABORT_STRONG_RE.search(text) and _MEDIA_ABORT_PENDING_RE.search(text):
        # 「这次生成没有完成，目前还在渲染中，请稍候」= 进度播报，继续等。
        return ""
    return abort.group(0).strip()


# 账号侧「素材合规承诺」一类的开关没开：同一账号再重试多少次都出不了片，
# 换号通常立刻能出。单独识别成账号级故障（code=account_not_configured），
# 让网关把该号记进调度健康度，而不是当成 400 客户端错误判死。
_MEDIA_ACCOUNT_SETUP_RE = re.compile(
    r"(?:打开|开启|勾选)[^。！？\n]{0,12}(?:素材合规承诺|合规承诺)"
    r"|(?:素材合规|内容合规)(?:承诺|开关)?[^。！？\n]{0,8}(?:未开启|没开启|未打开|未勾选)"
    r"|(?:素材合规承诺|合规承诺)[^。！？\n]{0,8}(?:未开启|没开启|未打开|未勾选)"
)


def _media_account_setup_snippet(text: str) -> str:
    """命中「账号侧开关未开」时返回那一段原文，否则空串。"""
    if not text or not text.strip():
        return ""
    match = _MEDIA_ACCOUNT_SETUP_RE.search(text)
    return match.group(0).strip() if match else ""


def _is_media_refusal(text: str) -> bool:
    return bool(_media_refusal_snippet(text))


def _block_text(block: Any) -> str:
    """取文字块的 text；链路落盘瞬间 text_block 可能是 null，不能直接链式 .get。"""
    block_content = _maybe_json(block.get("content") or {}) if isinstance(block, dict) else {}
    text_block = block_content.get("text_block") if isinstance(block_content, dict) else None
    text = text_block.get("text") if isinstance(text_block, dict) else None
    return text if isinstance(text, str) else ""


def _latest_chain_message(chain: dict[str, Any]) -> dict[str, Any]:
    messages = chain.get("messages")
    if not isinstance(messages, list):
        return {}

    def message_index(value: Any) -> int:
        try:
            return int(value.get("index_in_conv", -1)) if isinstance(value, dict) else -1
        except (TypeError, ValueError):
            return -1

    candidates = [item for item in messages if isinstance(item, dict)]
    return max(candidates, key=message_index, default={})


def _latest_assistant_text(chain: dict[str, Any]) -> str:
    messages = chain.get("messages") if isinstance(chain, dict) else None
    if not isinstance(messages, list):
        return ""

    def message_index(value: Any) -> int:
        try:
            return int(value.get("index_in_conv", -1)) if isinstance(value, dict) else -1
        except (TypeError, ValueError):
            return -1

    ordered = sorted((item for item in messages if isinstance(item, dict)), key=message_index)
    for message in reversed(ordered):
        if str(message.get("user_type")) != "2":
            continue
        texts: list[str] = []
        for block in message.get("content_block", message.get("content_blocks_v2", [])) or []:
            text = _block_text(block)
            if text.strip():
                texts.append(text.strip())
        if texts:
            return "\n".join(texts)
    return ""


_OPTION_LABEL_KEYS = ("label", "title", "text", "name", "option_label", "option_name")


def _option_label(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in _OPTION_LABEL_KEYS:
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()
    return ""


def _option_label_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [item.strip() for item in re.split(r"[、，,;；/]\s*", value) if item.strip()]
    if isinstance(value, list):
        return [_option_label(item) for item in value]
    return []


_MEDIA_DEFAULT_TEXT = "按要求生成"


def _extract_interaction_clarifies(chain: dict[str, Any]) -> list[dict[str, Any]]:
    # 结构化选项卡会被 agent 的后续消息推进历史，扫描必须覆盖全量消息而非仅最新一条。
    found: dict[str, dict[str, Any]] = {}
    resolved: set[str] = set()
    if not isinstance(chain, dict):
        return []
    for message in chain.get("messages") or []:
        if not isinstance(message, dict):
            continue
        if str(message.get("user_type", "")) not in ("", "2"):
            continue
        for block in message.get("content_block") or message.get("content_blocks_v2") or []:
            if not isinstance(block, dict):
                continue
            card = block.get("interaction_ask_block")
            content = _maybe_json(block.get("content") or {})
            if isinstance(content, dict) and content.get("interaction_ask_block"):
                card = content.get("interaction_ask_block")
            if isinstance(card, str):
                card = _maybe_json(card)
            if not isinstance(card, dict):
                continue
            clarify_id = str(card.get("clarify_id") or "")
            questions = card.get("questions")
            if isinstance(questions, str):
                questions = _maybe_json(questions)
            if not clarify_id or not isinstance(questions, list) or not questions:
                continue
            pending = []
            for question in questions:
                if not isinstance(question, dict) or not question.get("question_id"):
                    continue
                answer = question.get("answer")
                if isinstance(answer, dict) and answer.get("status") == 2:
                    continue
                pending.append(question)
            if card.get("status") in (2, 3) or not pending:
                resolved.add(clarify_id)
            else:
                found[clarify_id] = {**card, "questions": questions}
    return [card for clarify_id, card in found.items() if clarify_id not in resolved]


def build_interaction_answer_block(
    clarify_id: str,
    questions: Any,
) -> dict[str, Any]:
    # tool call 通道与链路直答通道共用此策略，保证两侧应答形态一致。
    if not isinstance(questions, list) or not questions:
        raise ValueError("interaction questions must be a nonempty list")
    answered_questions = []
    for question in questions:
        # 链路/卡片通道给的是 options，agent 消息通道（fetch_agent_miss）给的是
        # display_option，两者语义相同，这里统一取。
        if not isinstance(question, dict) or not question.get("question_id"):
            raise ValueError("additional user clarification is required")
        if isinstance(question.get("answer"), dict) and question["answer"].get("status") == 2:
            answered_questions.append(question)
            continue
        options = question.get("options") or question.get("display_option") or []
        title = question.get("display_message") or question.get("header") or question.get("title") or ""
        capability = question.get("question_capability")
        if not isinstance(capability, dict):
            capability = {}
        answer = {"status": 2, "question_id": question["question_id"]}
        if capability.get("allow_text"):
            # 卡片声明可自由文本作答（客户端「自定义描述」）：统一回
            # 「按默认执行」，交由上游按默认参数继续，不替用户挑具体选项
            question_type = 3
            answer["capability_answer"] = {"text": _MEDIA_DEFAULT_TEXT}
        elif options:
            if not isinstance(options, list):
                raise ValueError("interaction options are malformed")
            option_ids: list[str] = []
            for item in options:
                option_id = str(item.get("option_id", "")) if isinstance(item, dict) else ""
                label = _option_label(item) or option_id
                if not option_id or not label:
                    raise ValueError("interaction options are malformed")
                option_ids.append(option_id)
            # 选项卡不再一律取第一项：第一项未必是「继续」——实测卡片
            # 「1 按要求生成 / 2 暂不生成」只是恰好顺序有利。由选择器挑出能
            # 推进任务的那一项；LLM 不可用或低置信时回落关键词，再回落第一项。
            verdict = option_selector.select(
                {"title": str(title),
                 "multi_select": bool(question.get("multi_select")
                                      or question.get("type") in (2, "2"))},
                [{"option_id": option_id, "label": _option_label(item) or option_id}
                 for option_id, item in zip(option_ids, options) if isinstance(item, dict)],
                task={"kind": "media"},
            )
            selected = str(verdict.get("option_id") or "")
            if selected not in option_ids:
                selected = option_ids[0]
            question_type = 2 if question.get("multi_select") or question.get("type") in (2, "2") else 1
            answer["selected_option_ids"] = [selected]
        elif _is_media_confirmation(str(title)):
            question_type = 3
            answer["capability_answer"] = {"text": "按要求生成"}
        else:
            # 既没有选项也没有 allow_text（素材/文件类询问常见）：不再直接放弃，
            # 按自由文本回默认值，避免整张卡片无人应答、任务卡到超时。
            # 上传被服务端拒绝时按 upload_status 打日志，不会静默。
            question_type = 3
            answer["capability_answer"] = {"text": _MEDIA_DEFAULT_TEXT}
            _log("warn", "media_interaction fallback=free_text question=%s title=%s" % (
                _log_value(question.get("question_id"), 40), _log_value(title, 80)))
        answered_questions.append({**question,
            "type": question_type, "title": title, "required": True, "answer": answer})
    # The client routes interaction.ask through AGWUploadAskHumanResult,
    # not the generic tool-result uploader. Enum values are Finish=2,
    # Answered=2, SingleSelect=1, MultiSelect=2, FreeText=3 in the client.
    return {"clarify_id": clarify_id, "questions": answered_questions,
            "status": 2, "is_async": False}


_MEDIA_QUESTION_LOGGED: dict[str, str] = {}


def _log_media_question_once(latest: dict[str, Any], content: str, answer: str, reason: str) -> None:
    # 每个会话消息的每种应答状态只记一条，用于生产定位「提问为何未被自动应答」。
    identity = "|".join(str(latest.get(key, "")) for key in
                        ("conversation_id", "message_id", "index_in_conv"))
    key = hashlib.sha256((identity + "|" + content[:200] + "|" + answer).encode("utf-8")).hexdigest()[:16]
    if _MEDIA_QUESTION_LOGGED.get(key):
        return
    if len(_MEDIA_QUESTION_LOGGED) > 64:
        _MEDIA_QUESTION_LOGGED.clear()
    _MEDIA_QUESTION_LOGGED[key] = "1"
    ext = _maybe_json(latest.get("ext") or {})
    _log("info", "media_question diag reason=%s answer=%r user_type=%r is_finish=%r text=%s" % (
        reason, answer, latest.get("user_type"),
        ext.get("is_finish") if isinstance(ext, dict) else None,
        _log_value(content, 400)))


_INTERACTION_CARD_CAPTURED: dict[str, str] = {}


def _capture_interaction_card(latest: dict[str, Any]) -> None:
    # 结构化交互卡（interaction_ask_block）在链路消息里的真实字段结构只此一处可见，
    # 落盘全量消息供排查与自动应答实现对照；每条消息只记一次。
    identity = "|".join(str(latest.get(key, "")) for key in
                        ("conversation_id", "section_id", "message_id", "index_in_conv"))
    if _INTERACTION_CARD_CAPTURED.get(identity):
        return
    if len(_INTERACTION_CARD_CAPTURED) > 64:
        _INTERACTION_CARD_CAPTURED.clear()
    _INTERACTION_CARD_CAPTURED[identity] = "1"
    default_path = Path(__file__).resolve().parents[2] / "runtime" / "interaction-capture.jsonl"
    path = Path(os.environ.get("DOUBAO_INTERACTION_CAPTURE_FILE", "") or default_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\t" + _json_dumps(latest) + "\n")
        _log("info", "media_interaction card captured path=%s identity=%s" % (path, identity))
    except OSError as exc:
        _log("warn", "media_interaction card capture failed: %s" % exc)


def _media_interaction_reply(chain: dict[str, Any]) -> str:
    latest = _latest_chain_message(chain)
    texts = []
    for block in latest.get("content_block", latest.get("content_blocks_v2", [])) or []:
        texts.append(_block_text(block))
    content = "\n".join(texts)
    answer = ""
    reason = "skipped"
    if latest.get("user_type") in (2, "2"):
        ext = _maybe_json(latest.get("ext") or {})
        serialized = _json_dumps(latest)
        if isinstance(ext, dict) and ext.get("is_finish", "1") not in (1, "1", True):
            reason = "not_finished"
        # Structured tool questions are answered via upload_ask_human_result only.
        elif "interaction_ask_block" in serialized or '"interaction.ask"' in serialized:
            reason = "interaction_block"
            _capture_interaction_card(latest)
        elif (re.search(r"已(?:确认|完成|生成)|正在(?:生成|执行|处理)|无需.{0,4}确认", content)
                and not re.search(r"是否|[？?]|请.{0,30}(?:确认|选择|回复|点击)", content)):
            pass
        else:
            selecting = bool(re.search(
                r"(?:请选择|请.{0,12}选择|"
                r"选择.{0,15}(?:风格|方案|选项|比例|尺寸|画幅|时长|模型)|"
                r"选一项|任选|选项[：:]|哪种|哪个|哪一个|哪一项|"
                r"请回复(?:序号|数字|编号)|两个?选项[：:])", content))
            confirming = _is_media_confirmation(content)
            if selecting or confirming:
                bare_only = False
                choices = re.findall(
                    r"(?m)^\s*(?:[-*]\s*)?(?:\*\*)?"
                    r"(?:[（(]?(?:\d+|[A-Za-z]|[①-⑳]|[一二三四五六七八九十]+)[)）.、]"
                    r"|[（(]?(?:\d+|[A-Za-z])[:：](?!\d)"
                    r"|[①-⑳])"
                    r"\s*(.+)",
                    content)
                if not choices and selecting:
                    choices = re.findall(r"(?m)^\s*[-*]\s+(.+)", content)
                if not choices and selecting:
                    option_line = re.search(r"两个?选项[：:]\s*([^\n]+)", content)
                    if option_line:
                        choices = [item for item in re.split(r"[、，,;；/]\s*", option_line.group(1)) if item.strip()]
                if not choices:
                    # 无编号、无列表符、无「两个选项：」引导的独立选项行，
                    # 如「是否允许下载参考视频到临时目录？\n允许\n拒绝」。
                    bare = re.findall(
                        r"(?m)^\s*(?:\*\*)?(允许|同意|可以|好的?|是的?|OK|okay|拒绝|不允许|不行|取消|禁止|暂不|稍后)(?:\*\*)?\s*$",
                        content, re.I)
                    if len(bare) >= 2:
                        bare_only = True
                        choices = bare
                if choices:
                    labels = [label.strip().strip('*').strip() for label in choices]
                    # 允许/拒绝类授权行必须回具体选项，「按默认执行」语义不通；
                    # 其余问题交给上游按默认参数继续。
                    answer = labels[0] if bare_only else "按默认执行"
                else:
                    answer = "按要求生成" if confirming else "按默认执行"
                reason = "answered"
    if reason in ("answered", "not_finished", "interaction_block"):
        _log_media_question_once(latest, content, answer, reason)
    return answer


def _media_interaction_key(chain: dict[str, Any]) -> str:
    latest = _latest_chain_message(chain)
    identity = [str(latest.get(key, "")) for key in
                ("conversation_id", "section_id", "message_id", "index_in_conv")]
    if not any(identity[2:]):
        identity.append(hashlib.sha256(
            _media_interaction_reply(chain).encode()).hexdigest())
    return "|".join(identity)


def _video_confirmation_requested(chain: dict[str, Any]) -> bool:
    return bool(_media_interaction_reply(chain))


def _interaction_notify(payload: Any, depth: int = 0) -> dict[str, Any] | None:
    """按负载结构找出云端选项卡通知，不依赖 SSE 事件名。

    聊天流的信封普遍带数字 `event_type`，事件名会被盖成 "1"/"2" 之类，
    只按 `event == "DOWNLINK_CMD"` 分派就会整条漏掉卡片。
    """
    if depth > 10:
        return None
    value = _maybe_json(payload)
    if isinstance(value, dict):
        notify = value.get("general_interaction_ask_notify")
        if isinstance(notify, dict):
            return notify
        for item in value.values():
            found = _interaction_notify(item, depth + 1)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _interaction_notify(item, depth + 1)
            if found is not None:
                return found
    return None


def _interaction_cards(
    payload: Any, found: list[dict[str, Any]] | None = None, depth: int = 0,
) -> list[dict[str, Any]]:
    """收集事件体里的选项卡块（FULL_MSG_NOTIFY 会带整条消息全文）。"""
    found = [] if found is None else found
    if depth > 10:
        return found
    value = _maybe_json(payload)
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "interaction_ask_block":
                card = _maybe_json(item)
                if isinstance(card, dict) and str(card.get("clarify_id") or ""):
                    found.append(card)
                continue
            _interaction_cards(item, found, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _interaction_cards(item, found, depth + 1)
    return found
