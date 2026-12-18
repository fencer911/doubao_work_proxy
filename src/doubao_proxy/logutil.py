"""轻量日志：级别由 DOUBAO_LOG_LEVEL 控制，URL 查询串自动脱敏。"""
from __future__ import annotations

import os
import re
import sys
import time
from typing import Any

LOG_LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}
LOG_URL_PATTERN = re.compile(r"https?://[^\s'\"<>]+(?:<redacted>)?")


def _log_level() -> int:
    name = os.environ.get("DOUBAO_LOG_LEVEL", "info").strip().lower()
    return LOG_LEVELS.get(name, LOG_LEVELS["info"])


def _log_enabled(level: str) -> bool:
    return LOG_LEVELS[level] >= _log_level()


def _log_value(value: Any, limit: int = 300) -> str:
    def redact(match: re.Match[str]) -> str:
        url = match.group(0)
        if url.endswith("<redacted>"):
            return url
        base = url.split("?", 1)[0]
        return f"{base}?<redacted>" if "?" in url else base

    text = LOG_URL_PATTERN.sub(redact, str(value))
    text = text.replace("\r", "\\r").replace("\n", "\\n")
    return text if len(text) <= limit else text[:limit] + "..."


def _log(level: str, message: str) -> None:
    if not _log_enabled(level):
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    sys.stderr.write(f"{stamp} {level.upper():5} {_log_value(message, 4000)}\n")
    sys.stderr.flush()

