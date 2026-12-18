"""通用小工具：JSON/secret 读取、头与 Cookie 解析、查询串脱敏、私有 JSONL 追加。"""
from __future__ import annotations

import json
import os
import threading
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

from .constants import CHAT_QUERY_RE, DEFAULT_LOG_DIR, PUBLIC_QUERY_KEYS, UNSAFE_FORWARDED_HEADERS
from .errors import DoubaoError

TRACE_LOCK = threading.Lock()

def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _read_secret(path: str | None, env_name: str) -> str:
    if path:
        return Path(path).expanduser().read_text(encoding="utf-8").strip()
    return os.environ.get(env_name, "").strip()


def _read_json_file(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    value = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise DoubaoError(f"{path} must contain a JSON object")
    return value


def _forwarded_headers(value: dict[str, Any]) -> dict[str, str]:
    return {
        str(key): str(item)
        for key, item in value.items()
        if str(key).lower() not in UNSAFE_FORWARDED_HEADERS
    }


def _header_value(headers: dict[str, str], name: str) -> str:
    expected = name.lower()
    return next(
        (str(value) for key, value in headers.items() if key.lower() == expected),
        "",
    )


def _cookie_value(cookie_header: str, name: str) -> str:
    cookies = SimpleCookie()
    try:
        cookies.load(cookie_header)
    except CookieError:
        return ""
    morsel = cookies.get(name)
    return morsel.value if morsel is not None else ""


def _sanitize_query(query: str) -> str:
    pairs = [
        (key, value)
        for key, value in parse_qsl(query.lstrip("?"), keep_blank_values=True)
        if key in PUBLIC_QUERY_KEYS
    ]
    if not any(key == "scene" for key, _ in pairs):
        pairs.append(("scene", "chatsse"))
    return urlencode(pairs)


def _query_from_client_logs() -> str:
    try:
        logs = sorted(
            DEFAULT_LOG_DIR.glob("saman_*.log"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return ""
    for path in logs[:5]:
        latest = ""
        try:
            with path.open("r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    match = CHAT_QUERY_RE.search(line)
                    if match:
                        latest = match.group(1)
        except OSError:
            continue
        if latest:
            return _sanitize_query(latest)
    return ""




def _without_none(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if item is not None}




def _maybe_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped or stripped[0] not in "[{":
        return value
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return value


def _add_unique(items: list[Any], value: Any, limit: int = 200) -> None:
    if len(items) < limit and value not in items:
        items.append(value)


def _append_private_jsonl(path: str, value: dict[str, Any]) -> None:
    if not path:
        return
    destination = Path(path).expanduser()
    with TRACE_LOCK:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with destination.open("a", encoding="utf-8") as stream:
            stream.write(_json_dumps(value) + "\n")
        destination.chmod(0o600)


