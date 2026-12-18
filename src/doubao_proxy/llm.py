"""DeepSeek JSON Output 客户端：一次调用、严格 JSON、失败即「无结论」。

仅供 adapter 内部判定使用（正文意图 / 选项卡选择）。约束见
openspec/changes/replace-finish-grace-with-media-state-machine/design.md D6：

- `response_format` 必须是 {"type": "json_object"}；
- system / user prompt 中必须出现 json 字样，并给出期望的 JSON 样例；
- max_tokens 取 12000，避免 JSON 被中途截断；
- 已知失败形态：输出无法识别为 JSON 时，非 JSON 内容被替换为空格
  （U+0020），content 可能只剩空白而 finish_reason 仍是 stop。因此空
  content 必须重试一次，仍空则视为无结论。

设计原则：任何异常都返回 None，调用方据此走保守降级（不动作），
绝不猜测补全。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from .logutil import _log, _log_value

_DEFAULT_BASE_URL = "https://api.deepseek.com"
_MODEL = "deepseek-flash"
_MAX_TOKENS = 12000
_TIMEOUT_SECONDS = 3.0


def _base_url() -> str:
    return (os.environ.get("DOUBAO_LLM_BASE_URL") or _DEFAULT_BASE_URL).rstrip("/")


def _api_key() -> str:
    return (os.environ.get("DEEPSEEK_API_KEY") or "").strip()


def enabled() -> bool:
    """未配置密钥时所有 LLM 判定都按「无结论」处理。"""
    return bool(_api_key())


def _post(body: dict[str, Any], timeout: float) -> str | None:
    """发一次请求，返回 assistant content；失败返回 None。"""
    request = urllib.request.Request(
        _base_url() + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + _api_key(),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError) as exc:
        _log("warn", "llm_call_failed error=%s" % _log_value(str(exc), 200))
        return None
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices:
        _log("warn", "llm_call_no_choices")
        return None
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = message.get("content")
    return content if isinstance(content, str) else ""


def call_json(system_prompt: str, user_payload: dict[str, Any]) -> dict[str, Any] | None:
    """调用一次 JSON Output。返回解析后的 dict；任何异常/空内容/非 JSON 返回 None。"""
    if not enabled():
        return None
    if "json" not in system_prompt.lower():
        # 官方要求 prompt 中出现 json 字样，否则可能返回空白。
        system_prompt = system_prompt + "\n输出必须是 json。"
    body = {
        "model": _MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0,
        "max_tokens": _MAX_TOKENS,
    }
    for attempt in (1, 2):
        content = _post(body, _TIMEOUT_SECONDS)
        if content is None:
            return None
        stripped = content.strip()
        if not stripped:
            # 官方已知形态：非 JSON 被替换成空格，content 只剩空白。
            _log("warn", "llm_call_blank_content attempt=%d" % attempt)
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            _log("warn", "llm_call_invalid_json attempt=%d content=%s" % (
                attempt, _log_value(stripped, 200)))
            return None
        return parsed if isinstance(parsed, dict) else None
    return None
