"""SSE 流解析与结果收集：事件迭代、媒体 URL 扫描、跨事件结果合并。"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import parse_qsl, urlsplit

from .constants import (
    AUDIO_PATH_RE,
    DECORATIVE_MEDIA_KEY_RE,
    EVENT_ERR,
    EVENT_FIN,
    MEDIA_KEY_RE,
    URL_RE,
    VIDEO_MEDIA_KEY_RE,
    VIDEO_PATH_RE,
    VIDEO_PREVIEW_KEY_RE,
)
from .util import _add_unique, _append_private_jsonl, _maybe_json

def iter_sse(lines: Iterable[bytes | str]) -> Iterator[tuple[str, str, str]]:
    event = ""
    event_id = ""
    data: list[str] = []
    for raw_line in lines:
        line = raw_line.decode("utf-8", "replace") if isinstance(raw_line, bytes) else raw_line
        line = line.rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data), event_id
            event, event_id, data = "", "", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "id":
            event_id = value
        elif field == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data), event_id

# 会话快照的防爆上限：正常一轮视频会话正文只有几 KB，这里给足余量，
# 真正需要截断时也只截断「超长单条」和「最旧的消息」，保证现场可用。
_CONVERSATION_MESSAGE_BYTES = 80 * 1024
_CONVERSATION_TOTAL_BYTES = 300 * 1024
_INTERACTION_ASK_TEXT_RE = re.compile(
    r"<interaction_ask[^>]*>\s*(\{.*?\})\s*</interaction_ask[^>]*>", re.S
)


def truncate_utf8(text: str, limit: int, *, keep_tail: bool = False) -> str:
    """按 UTF-8 字节截断（中文 1 字 3 字节，按字数算会误判体积）。"""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    if keep_tail:
        kept = raw[-limit:].decode("utf-8", "ignore")
        return "…<truncated %d bytes>" % (len(raw) - limit) + kept
    kept = raw[:limit].decode("utf-8", "ignore")
    return kept + "…<truncated %d bytes>" % (len(raw) - limit)


def _message_text_parts(message: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    for block in message.get("content_block") or []:
        inner = block.get("content") if isinstance(block, dict) else None
        if not isinstance(inner, dict):
            continue
        text = inner.get("text_block")
        if isinstance(text, dict) and str(text.get("text") or ""):
            parts.append(str(text["text"]))
    return parts


def _block_brief(block: Any) -> dict[str, Any]:
    if not isinstance(block, dict):
        return {"block_type": None, "content_keys": []}
    inner = block.get("content")
    return {
        "block_type": block.get("block_type"),
        "content_keys": sorted(inner.keys()) if isinstance(inner, dict) else [],
    }


def _message_interaction_asks(text: str) -> list[dict[str, Any]]:
    """正文里的 `<interaction_ask>{"questions":[…]}<interaction_ask>` 原文。

    选项卡有时候只以正文形式落库（没有结构化 block），这也是「端侧到底问了
    什么」的唯一证据，必须原样带回去。
    """
    asks: list[dict[str, Any]] = []
    for match in _INTERACTION_ASK_TEXT_RE.finditer(text):
        payload = _maybe_json(match.group(1))
        asks.append(payload if isinstance(payload, dict) else {"_raw": match.group(1)})
    return asks


def chain_conversation(chain: dict[str, Any] | None) -> list[dict[str, Any]]:
    """链路消息 → 按时间排序的完整会话快照（用户与助手正文都在）。

    成功体与失败体共用同一份形状，两边可以直接对照「端侧说了什么、我们回了
    什么、卡在哪一步」。只在超长时丢最旧的消息，正常会话一字不删。
    """
    if not isinstance(chain, dict):
        return []
    rows: list[dict[str, Any]] = []
    for message in chain.get("messages") or []:
        if not isinstance(message, dict):
            continue
        blocks = message.get("content_block") or []
        text = "\n".join(_message_text_parts(message))
        if not blocks and not text:
            continue
        user_type = str(message.get("user_type") or "")
        row: dict[str, Any] = {
            "index_in_conv": message.get("index_in_conv"),
            "role": "user" if user_type == "1" else "assistant",
            "message_id": str(message.get("message_id") or ""),
            "status": message.get("status"),
            "content_status": message.get("content_status"),
            "blocks": [_block_brief(block) for block in blocks],
            "text": truncate_utf8(text, _CONVERSATION_MESSAGE_BYTES),
        }
        asks = _message_interaction_asks(text)
        if asks:
            row["interaction_asks"] = asks
        rows.append(row)
    rows.sort(
        key=lambda item: (
            item.get("index_in_conv") is None,
            item.get("index_in_conv") or 0,
        )
    )
    kept: list[dict[str, Any]] = []
    total = 0
    for row in reversed(rows):
        size = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        if kept and total + size > _CONVERSATION_TOTAL_BYTES:
            break
        kept.append(row)
        total += size
    kept.reverse()
    if len(kept) < len(rows):
        kept.insert(0, {
            "_omitted_messages": len(rows) - len(kept),
            "_reason": "conversation over %d bytes; kept the newest"
                       % _CONVERSATION_TOTAL_BYTES,
        })
    return kept


def _protocol_error(key: str, value: Any, path: str) -> dict[str, Any] | None:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    if normalized in {"errorcode", "errcode"}:
        if value not in (None, "", 0, "0"):
            return {"field": path, "code": value}
        return None
    if normalized in {"errormessage", "errormsg", "errmsg"}:
        message = str(value).strip()
        if message and message.lower() not in {"ok", "success"}:
            return {"field": path, "message": message}
        return None
    if normalized == "exposereason":
        message = str(value).strip()
        if message and re.search(r"(?:agent_err|error|code\s*:)", message, re.I):
            return {"field": path, "message": message}
        return None
    if normalized == "finishreasonchat":
        message = str(value).strip()
        if message and re.search(r"(?:^|[_:-])err(?:or)?(?:$|[_:-])", message, re.I):
            return {"field": path, "message": message}
    return None


POINTS_VALUE_RE = re.compile(r"(-?\d+(?:\.\d+)?)")


def _usage_points(value: Any) -> float | None:
    """Parse Doubao Work's 「17.95 点」 commerce_usage summary value."""
    text = str(value or "").strip()
    if not text:
        return None
    match = POINTS_VALUE_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _record_commerce_metadata(key: str, item: Any, result: dict[str, Any]) -> None:
    if key == "commerce_usage_data_v1":
        usage = _maybe_json(item)
        summary = usage.get("summary") if isinstance(usage, dict) else None
        points = _usage_points(summary.get("value") if isinstance(summary, dict) else None)
        if points is not None:
            current = result.get("upstream_points")
            if not isinstance(current, (int, float)) or points > current:
                result["upstream_points"] = points
    elif key == "commerce_model_data_v1":
        model = _maybe_json(item)
        items = model.get("items") if isinstance(model, dict) else None
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict) and str(entry.get("value") or "").strip():
                    result["upstream_work_model"] = str(entry["value"]).strip()
                    break


def _record_video_asset(value: dict[str, Any], result: dict[str, Any]) -> None:
    """登记结构化视频节点：链上自带 video_model 或 vid+宽高才是真视频。

    URL 归类只看 key 路径（MEDIA_KEY_RE / VIDEO_PATH_RE），会被工具输出里的
    `.mp4` 文本或参考素材回显误伤；这份集合只看上游元数据，供「产物是否就绪」
    判定使用，不参与交付 URL 的选择。
    """
    video_model = value.get("video_model")
    vid = str(value.get("vid") or value.get("video_id") or "").strip()
    has_dims = any(key in value for key in ("vwidth", "vheight", "width", "height"))
    if not isinstance(video_model, (dict, str)) and not (vid and has_dims):
        return
    meta = {
        "vid": vid,
        "has_video_model": isinstance(video_model, (dict, str)),
        "width": value.get("vwidth") or value.get("width") or 0,
        "height": value.get("vheight") or value.get("height") or 0,
        "duration": value.get("duration") or value.get("video_duration") or 0,
    }
    items = result.setdefault("_video_assets", [])
    if vid:
        existing = next((item for item in items if item.get("vid") == vid), None)
        if existing is not None:
            existing.update({k: v for k, v in meta.items() if v})
            return
    _add_unique(items, meta)


_VIDEO_BLOCK_URL_KEYS = ("resource", "url", "download_url")


def _record_finished_video_block(value: dict[str, Any], result: dict[str, Any]) -> None:
    """登记 `is_finish` 富媒体块里的视频 URL。

    超分重建可能由豆包在 sandbox 内直接转码完成，产物只是 rich_media 里的
    super_tool 资产（没有 creation/vid）；重建就绪判定只认这些已落定的链接，
    避免把同一条链上出现的源片、中间转码文件当成成片。
    """
    if str(value.get("is_finish", "")).strip().lower() not in ("1", "true"):
        return
    content = value.get("content")
    rich = content.get("rich_media_layout_block") if isinstance(content, dict) else None
    if not isinstance(rich, dict):
        return
    media = rich.get("media")
    if not isinstance(media, list):
        return
    for item in media:
        if not isinstance(item, dict):
            continue
        candidates: list[Any] = []
        video_item = item.get("video_item")
        if isinstance(video_item, dict):
            candidates.extend(video_item.get(key) for key in _VIDEO_BLOCK_URL_KEYS)
        creation = item.get("creation")
        if isinstance(creation, dict) and isinstance(creation.get("video"), dict):
            candidates.extend(creation["video"].get(key) for key in _VIDEO_BLOCK_URL_KEYS)
        for url in candidates:
            if isinstance(url, str) and URL_RE.match(url):
                _add_unique(result.setdefault("_finished_video_urls", []), url)


def _record_local_file_media(value: dict[str, Any], result: dict[str, Any]) -> None:
    """登记 local_file_block（10063）交付的本机音视频文件。

    音色克隆（audio_to_audio_plus）等工具在 local 环境把成片落到本机、以
    local_file_block 交付，块里只有 path、没有 http URL，URL 扫描认不出。
    这里按扩展名归类成 file:// 媒体链接，与 tool_local 下载的 local_files
    交付形态对称；非音视频文件不算媒体，避免误判「已出片」。
    """
    block = value.get("local_file_block")
    if not isinstance(block, dict):
        return
    path = str(block.get("path") or "").strip()
    if not path:
        return
    try:
        file_url = Path(path).resolve().as_uri()
    except (OSError, ValueError):
        return
    is_audio = bool(AUDIO_PATH_RE.search(file_url))
    is_video = bool(VIDEO_PATH_RE.search(file_url))
    if not (is_audio or is_video):
        return
    _add_unique(result["urls"], file_url)
    _add_unique(result["media_urls"], file_url)
    if is_video:
        _add_unique(result.setdefault("video_urls", []), file_url)
    if is_audio:
        _add_unique(result.setdefault("audio_urls", []), file_url)


def _scan_result(value: Any, result: dict[str, Any], path: str = "", depth: int = 0) -> None:
    if depth > 12:
        return
    parsed = _maybe_json(value)
    if parsed is not value:
        _scan_result(parsed, result, path, depth + 1)
        return
    if isinstance(value, dict):
        # Conversation chains echo the user's attachment; it is not generated output.
        if value.get("user_type") in (1, "1") and (
            "content_block" in value or "content_blocks_v2" in value
        ):
            return
        _record_video_asset(value, result)
        _record_finished_video_block(value, result)
        _record_local_file_media(value, result)
        async_task = value.get("async_task")
        if isinstance(async_task, dict) and async_task.get("id"):
            result["task_id"] = str(async_task["id"])
        for key, item in value.items():
            key_lower = str(key).lower()
            item_path = f"{path}.{key_lower}" if path else key_lower
            if key_lower in {"commerce_usage_data_v1", "commerce_model_data_v1"}:
                _record_commerce_metadata(key_lower, item, result)
            if key_lower == "creation" and isinstance(item, dict):
                for kind, id_field in (("image", "key"), ("video", "vid")):
                    asset = item.get(kind)
                    if isinstance(asset, dict) and asset.get(id_field):
                        _add_unique(result.setdefault("_original_assets", []), {
                            "kind": kind, "key": str(asset[id_field]), "info": asset,
                        })
            error = _protocol_error(key_lower, item, item_path)
            if error is not None:
                _add_unique(result["errors"], error)
            if key_lower in {
                "conversation_id",
                "message_id",
                "section_id",
                "stream_id",
            } and item not in (None, ""):
                result.setdefault(key_lower, item)
            if isinstance(item, str) and URL_RE.match(item):
                _add_unique(result["urls"], item)
                if (
                    MEDIA_KEY_RE.search(item_path)
                    and not DECORATIVE_MEDIA_KEY_RE.search(item_path)
                    and "conversation_info" not in item_path
                    and "bot_info" not in item_path
                ):
                    _add_unique(result["media_urls"], item)
                    if (
                        not VIDEO_PREVIEW_KEY_RE.search(item_path)
                        and (
                            VIDEO_MEDIA_KEY_RE.search(item_path)
                            or VIDEO_PATH_RE.search(item)
                        )
                    ):
                        _add_unique(result.setdefault("video_urls", []), item)
                    if AUDIO_PATH_RE.search(item):
                        _add_unique(result.setdefault("audio_urls", []), item)
            elif key_lower in {
                "vid",
                "uri",
                "video_id",
                "video_uri",
                "output_video_id",
                "image_token",
                "image_uri",
            } and isinstance(item, (str, int)) and item != "":
                _add_unique(result["media_ids"], str(item))
            elif key_lower in {"text", "summary"} and isinstance(item, str) and item.strip():
                _add_unique(result["texts"], item.strip())
            _scan_result(item, result, item_path, depth + 1)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _scan_result(item, result, f"{path}[{index}]", depth + 1)


def _collect_named_values(
    value: Any,
    names: set[str],
    found: list[str] | None = None,
    depth: int = 0,
) -> list[str]:
    if found is None:
        found = []
    if depth > 16:
        return found
    parsed = _maybe_json(value)
    if parsed is not value:
        return _collect_named_values(parsed, names, found, depth + 1)
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if normalized in names and isinstance(item, (str, int)) and str(item):
                _add_unique(found, str(item), limit=20)
            _collect_named_values(item, names, found, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _collect_named_values(item, names, found, depth + 1)
    return found


def chunk_delta_text(envelope: Any) -> str:
    """CHUNK_DELTA 事件的正文增量（顶层 text 字段）。

    豆包对话的答案正文主要走 CHUNK_DELTA 逐段下发；content_block 里的 text_block 补丁
    只覆盖开头一小段，单靠它拼出来的回答会被截断。
    """
    if not isinstance(envelope, dict):
        return ""
    text = envelope.get("text")
    return text if isinstance(text, str) else ""


def iter_chat_text_blocks(envelope: Any) -> Iterator[tuple[str, str]]:
    """按出现顺序产出答案块的增量文本（block_type 10000）。"""
    if not isinstance(envelope, dict):
        return
    patch_ops = envelope.get("patch_op")
    if not isinstance(patch_ops, list):
        event_data = envelope.get("event_data")
        if isinstance(event_data, dict):
            patch_ops = event_data.get("patch_op")
    if not isinstance(patch_ops, list):
        return
    for patch_op in patch_ops:
        if not isinstance(patch_op, dict):
            continue
        patch_value = patch_op.get("patch_value")
        if not isinstance(patch_value, dict):
            continue
        blocks = patch_value.get("content_block")
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict) or block.get("block_type") != 10000:
                continue
            content = block.get("content")
            text_block = content.get("text_block") if isinstance(content, dict) else None
            if not isinstance(text_block, dict):
                continue
            text = text_block.get("text")
            if isinstance(text, str) and text:
                yield str(block.get("block_id") or ""), text


# 答案正文按增量下发：单条只有几个字，跨片的整句（「很抱歉…无法…」）只有
# 拼起来才判得出来。texts 逐条去过重、去过首尾空白，拼回也只是近似文本，
# 所以另存一份原样拼接的尾部窗口专供正文判定使用。
STREAM_TEXT_LIMIT = 6000


def _stream_answer_text(envelope: Any) -> str:
    return "".join(text for _block_id, text in iter_chat_text_blocks(envelope))


def _append_stream_text(current: str, extra: str) -> str:
    """续流拼接正文：削掉可能被重放的重叠前缀，再截成尾部窗口。"""
    if not extra:
        return str(current or "")[-STREAM_TEXT_LIMIT:]
    current = str(current or "")
    if current:
        # 至少 8 字才算重叠，免得「。」「，」这类重复标点被当成重放削掉。
        for size in range(min(len(current), len(extra), 400), 7, -1):
            if current.endswith(extra[:size]):
                extra = extra[size:]
                break
    return (current + extra)[-STREAM_TEXT_LIMIT:]


def new_sse_result() -> dict[str, Any]:
    return {
        "events": {},
        "urls": [],
        "media_urls": [],
        "video_urls": [],
        "audio_urls": [],
        "media_ids": [],
        "texts": [],
        "stream_text": "",
        "errors": [],
        "downlink_commands": [],
        "last_event_id": "0",
        "finished": False,
    }


def consume_sse(
    lines: Iterable[bytes | str],
    *,
    stop_after_downlink: bool = False,
    trace_file: str = "",
    on_event: Callable[[str, Any], None] | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # 常驻流需要边读边把结果给别的线程看，所以允许传入累计字典复用。
    result = new_sse_result() if result is None else result
    for event_name, raw_data, sse_id in iter_sse(lines):
        if sse_id:
            result["last_event_id"] = sse_id
        try:
            envelope = json.loads(raw_data)
        except json.JSONDecodeError:
            if raw_data.strip():
                _add_unique(result["errors"], f"non-JSON SSE data: {raw_data[:300]}")
            continue
        _append_private_jsonl(
            trace_file,
            {
                "stream": "chat",
                "event": event_name,
                "sse_id": sse_id,
                "envelope": envelope,
            },
        )
        event_type = envelope.get("event_type") if isinstance(envelope, dict) else None
        if isinstance(event_type, str) and event_type.isdigit():
            event_type = int(event_type)
        event_id = envelope.get("event_id") if isinstance(envelope, dict) else None
        if event_id not in (None, ""):
            result["last_event_id"] = str(event_id)
        event_key = str(event_type if event_type is not None else event_name or "unknown")
        result["events"][event_key] = result["events"].get(event_key, 0) + 1
        event_data = _maybe_json(envelope.get("event_data", envelope)) if isinstance(envelope, dict) else envelope
        _scan_result(event_data, result)
        delta = _stream_answer_text(event_data)
        if delta:
            result["stream_text"] = (str(result.get("stream_text") or "") + delta)[-STREAM_TEXT_LIMIT:]
        # 信封常带数字 event_type，事件名会因此被盖掉；控制类事件两种写法都认，
        # 否则 DOWNLINK_CMD 里的云端选项卡永远不会进 downlink_commands。
        if event_key == "DOWNLINK_CMD" or event_name == "DOWNLINK_CMD":
            _add_unique(result["downlink_commands"], event_data, limit=20)
        if event_key == "FETCH_STREAM" and isinstance(event_data, dict):
            fetch_key = event_data.get("fetch_key")
            fetch_type = event_data.get("fetch_type")
            if fetch_key not in (None, "") and fetch_type in (None, 2, "2"):
                result["task_id"] = str(fetch_key)
                result["append_scene"] = event_data.get("append_scene", 0)
                result["fetch_type"] = fetch_type
        if event_type == EVENT_FIN or event_key == "SSE_REPLY_END":
            result["finished"] = True
        elif event_type == EVENT_ERR or event_key in {"STREAM_ERROR", "gateway-error"}:
            _add_unique(result["errors"], event_data)
        if on_event is not None:
            on_event(event_key, event_data)
        if (
            stop_after_downlink
            and event_key in {"DOWNLINK_CMD", "FULL_MSG_NOTIFY"}
            and result.get("conversation_id")
        ):
            break
    return result


def _merge_result(target: dict[str, Any], source: dict[str, Any]) -> None:
    for key in ("urls", "media_urls", "video_urls", "audio_urls", "media_ids", "texts", "errors", "_original_assets", "_video_assets", "downlink_commands"):
        target.setdefault(key, [])
        for value in source.get(key, []):
            _add_unique(target[key], value)
    for key, count in source.get("events", {}).items():
        target["events"][key] = target["events"].get(key, 0) + count
    for key in (
        "task_id",
        "conversation_id",
        "message_id",
        "section_id",
        "stream_id",
        "last_event_id",
        "append_scene",
        "fetch_type",
        "upstream_points",
        "upstream_work_model",
    ):
        if source.get(key) not in (None, ""):
            target[key] = source[key]
    # 续流的正文是接着上一段写的，拼接而不是取其一。
    merged_text = _append_stream_text(
        str(target.get("stream_text") or ""), str(source.get("stream_text") or "")
    )
    if merged_text:
        target["stream_text"] = merged_text
    target["finished"] = bool(target.get("finished") or source.get("finished"))


def _canvas_dimension(value: Any) -> int:
    if isinstance(value, bool):
        return 1024
    try:
        dimension = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 1024
    return dimension if dimension > 0 else 1024


def _original_video_url(video_model: Any) -> str:
    model = _maybe_json(video_model)
    if not isinstance(model, dict):
        return ""
    streams = model.get("video_list", {})
    streams = list(streams.values()) if isinstance(streams, dict) else streams
    if not isinstance(streams, list):
        return ""
    candidates = []
    for stream in streams:
        if not isinstance(stream, dict) or stream.get("encrypt_info"):
            continue
        encoded = stream.get("main_url")
        if not isinstance(encoded, str) or not encoded:
            continue
        try:
            url = encoded if encoded.startswith(("https://", "http://")) else base64.b64decode(encoded, validate=True).decode("utf-8")
            parsed = urlsplit(url)
            if parsed.scheme not in ("https", "http") or dict(parse_qsl(parsed.query)).get("lr") != "unwatermarked":
                continue
            quality = (int(stream.get("vwidth", 0)) * int(stream.get("vheight", 0)), int(stream.get("bitrate", 0)))
        except (ValueError, TypeError, UnicodeError):
            continue
        candidates.append((quality, url))
    return max(candidates, key=lambda item: item[0])[1] if candidates else ""
