"""【已废弃】原适配器 HTTP 服务：请求路由、鉴权与统一错误映射；API 文档在 openapi.py。

网关模式下（doubao_proxy.gateway）不再挂载这里的任何路由：/v1/reference-images、
/v1/probe、/v1/videos/play-info、/v1/auth-check、/docs、/openapi.json、Playground、
/files 均已废弃，访问返回 410。本文件只为既有单元测试保留，勿新增功能。
"""
from __future__ import annotations

import json
import shutil
import sys
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlsplit

from .audio import (
    compose_audio_prompt,
    extract_audio_text_prompt,
    normalize_audio_config,
)
from .client import DoubaoClient
from .interaction import (
    EXECUTION_ENVIRONMENT_HEADER,
    normalize_execution_environment,
)
from .protocol import (
    resolve_auto_video_duration,
    validate_video_reference_capability,
)
from .reference_media import resolve_audio_references, resolve_reference_media
from .transcode import finalize_video, safe_download_name
from .constants import REFERENCE_IMAGE_MAX_BYTES
from .errors import (
    DoubaoAccountNotConfiguredError,
    DoubaoBusyError,
    DoubaoError,
    DoubaoMediaRefusalError,
    DoubaoTimeoutError,
    DoubaoUpstreamError,
)
from .logutil import _log, _log_value
from .openapi import SWAGGER_HTML, build_openapi_schema
from .util import _json_dumps

_FILE_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}

# 路由函数已经自己写完响应（如 chat SSE 流），do_POST 不要再包一层 200。
_RESPONSE_WRITTEN = object()


def _file_content_type(name: str) -> str:
    return _FILE_CONTENT_TYPES.get(Path(name).suffix.lower(), "application/octet-stream")


def _tool_local_snapshot(client: Any) -> Any:
    """工具链计数快照：生成中给实时值，空闲时给上一次结果。

    测试夹具用 SimpleNamespace 造 client，没有 live_tool_local()，退回旧字段。
    """
    snapshot = getattr(client, "live_tool_local", None)
    if callable(snapshot):
        try:
            return snapshot()
        except Exception:  # 排障接口不该把 /health 打挂
            pass
    return getattr(client, "_last_tool_local", None)


def _json_response(handler: BaseHTTPRequestHandler, status: int, value: Any) -> None:
    payload = _json_dumps(value).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(payload)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _chat_completion_payload(
    model: str, content: str, response_id: str, created: int
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _chat_chunk_payload(
    model: str,
    response_id: str,
    created: int,
    delta: dict[str, Any],
    finish_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {"index": 0, "delta": delta, "finish_reason": finish_reason}
        ],
    }


def _html_response(handler: BaseHTTPRequestHandler, value: str) -> None:
    payload = value.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(payload)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(payload)


PLAYGROUND_FILE = Path(__file__).resolve().parents[1] / "playground.html"


def _playground_html() -> str:
    return PLAYGROUND_FILE.read_text(encoding="utf-8")


def _log_generation_result(prefix: str, kind: str, result: dict[str, Any]) -> None:
    errors = result.get("errors") or []
    _log(
        "info",
        f"{prefix} generation kind={kind} status={result.get('status', 'unknown')} "
        f"media={len(result.get('media_urls') or [])} "
        f"video={len(result.get('video_urls') or [])} "
        f"audio={len(result.get('audio_urls') or [])} "
        f"local_files={len(result.get('local_files') or [])} errors={len(errors)}",
    )
    if errors:
        first = errors[0] if isinstance(errors[0], dict) else {"message": str(errors[0])}
        _log(
            "warn",
            f"{prefix} generation kind={kind} first_error "
            f"code={first.get('code', '?')} message={_log_value(first.get('message', ''))}",
        )


def _generation_options(options: dict[str, Any]) -> str:
    parts = []
    for key in (
        "model",
        "style",
        "ratio",
        "resolution",
        "duration",
        "watermark",
        "camera_movement",
    ):
        if key in options:
            parts.append(f"{key}={_log_value(options[key], 60)}")
    references = options.get("reference_images")
    if isinstance(references, list):
        parts.append(f"reference_images={len(references)}")
    return " ".join(parts)


def make_handler(client: DoubaoClient, proxy_token: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DoubaoMediaProxy/1.0"

        def parse_request(self) -> bool:
            ok = super().parse_request()
            if ok:
                self._request_id = uuid.uuid4().hex[:8]
                self._request_started = time.monotonic()
            return ok

        def _prefix(self) -> str:
            port = self.server.server_address[1]
            request_id = getattr(self, "_request_id", "")
            extra = f" req={request_id}" if request_id else ""
            return f"{self.address_string()} port={port}{extra}"

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            method = getattr(self, "command", "-")
            path = urlsplit(getattr(self, "path", "")).path
            started = getattr(self, "_request_started", None) or time.monotonic()
            elapsed_ms = (time.monotonic() - started) * 1000
            status = int(code) if isinstance(code, int) else code
            _log(
                "info",
                f"{self._prefix()} {method} {_log_value(path, 200)} "
                f"status={status} {elapsed_ms:.0f}ms",
            )

        def log_message(self, fmt: str, *args: Any) -> None:
            _log("debug", f"{self._prefix()} {fmt % args}")

        def _authorized(self) -> bool:
            if not proxy_token:
                return True
            return self.headers.get("Authorization") == f"Bearer {proxy_token}"

        def _read_body(self) -> dict[str, Any]:
            value = json.loads(self._read_bytes(1_048_576).decode("utf-8"))
            if not isinstance(value, dict):
                raise DoubaoError("request body must be a JSON object")
            return value

        def _read_bytes(self, maximum: int) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > maximum:
                raise DoubaoError(
                    f"request body must be between 1 byte and {maximum // (1024 * 1024)} MiB"
                )
            value = self.rfile.read(length)
            if len(value) != length:
                raise DoubaoError("request body ended before Content-Length")
            return value

        def _error_response(
            self,
            status: int,
            message: str,
            *,
            error_type: str = "invalid_request_error",
            code: str | None = None,
            refusal_text: str = "",
        ) -> None:
            if getattr(self, "_openai_route", False):
                error: dict[str, Any] = {
                    "message": _log_value(message, 1000),
                    "type": error_type,
                }
                if code:
                    error["code"] = code
                if refusal_text:
                    # 端侧拒绝生成的完整正文：网关把它单独存进失败任务记录，
                    # 排查时不用再从截断后的错误消息里拼。
                    error["refusal_text"] = refusal_text
                _json_response(self, status, {"error": error})
                return
            # 媒体路由沿用扁平错误体（{"error": "...", "type": "timeout"}）；
            # type/code 只在显式给出时补上，不改变既有超时体的形状。
            body: dict[str, Any] = {"error": message}
            if error_type:
                body["type"] = error_type
            if code:
                body["code"] = code
            if refusal_text:
                body["refusal_text"] = refusal_text
            # 任务失败时网关拿不到成功结果体，只能从错误体里取执行环境。
            last = getattr(client, "last_execution_environment", None)
            environment = last() if callable(last) else None
            if environment:
                body["execution_environment"] = environment
            failure_info = getattr(self, "_failure_info", None)
            if failure_info:
                body["failure_info"] = failure_info
            _json_response(self, status, body)

        def _media_error_json(self, status: int, body: dict[str, Any]) -> None:
            last = getattr(client, "last_execution_environment", None)
            environment = last() if callable(last) else None
            if environment:
                body = {**body, "execution_environment": environment}
            failure_info = getattr(self, "_failure_info", None)
            if failure_info:
                body = {**body, "failure_info": failure_info}
            _json_response(self, status, body)

        def _fail(
            self,
            status: int,
            message: str,
            *,
            error_type: str = "",
            code: str | None = None,
            refusal_text: str = "",
            media_body: dict[str, Any] | None = None,
        ) -> None:
            """错误出口：OpenAI 路由用嵌套体，媒体路由默认扁平体。

            需要自定义扁平体形状时传 media_body（busy/timeout 的 type 与
            OpenAI 的 error_type 不同名）。media_body 原样发出，不再补
            type/code，要让网关任务终态拿到机器可读 code 就得自己带上。
            """
            if media_body is not None and not getattr(self, "_openai_route", False):
                self._media_error_json(status, media_body)
                return
            self._error_response(
                status, message, error_type=error_type, code=code, refusal_text=refusal_text
            )

        def _sse_write(self, value: Any) -> None:
            payload = ("data: " + _json_dumps(value) + "\n\n").encode("utf-8")
            self.wfile.write(payload)
            self.wfile.flush()

        def _write_chat_stream(
            self,
            deltas: Iterator[str],
            model: str,
            response_id: str,
            created: int,
        ) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            chars = 0
            chunks = 0
            finished = False
            try:
                self._sse_write(
                    _chat_chunk_payload(
                        model,
                        response_id,
                        created,
                        {"role": "assistant", "content": ""},
                    )
                )
                for delta in deltas:
                    if not delta:
                        continue
                    chars += len(delta)
                    chunks += 1
                    self._sse_write(
                        _chat_chunk_payload(
                            model, response_id, created, {"content": delta}
                        )
                    )
                self._sse_write(
                    _chat_chunk_payload(
                        model, response_id, created, {}, "stop"
                    )
                )
                finished = True
                _log(
                    "info",
                    f"{self._prefix()} POST /v1/chat/completions stream done "
                    f"chars={chars} chunks={chunks}",
                )
            except (BrokenPipeError, ConnectionResetError):
                _log(
                    "info",
                    f"{self._prefix()} POST /v1/chat/completions stream cancelled "
                    f"chars={chars} chunks={chunks}",
                )
            except Exception as exc:
                _log(
                    "warn",
                    f"{self._prefix()} POST /v1/chat/completions stream failed "
                    f"chars={chars} chunks={chunks}: {_log_value(exc)}",
                )
                if not finished:
                    try:
                        self._sse_write(
                            {
                                "error": {
                                    "message": _log_value(
                                        f"Doubao chat upstream failed: {exc}", 1000
                                    ),
                                    "type": "upstream_error",
                                }
                            }
                        )
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
            finally:
                try:
                    deltas.close()
                except Exception:
                    pass
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/health":
                _json_response(
                    self,
                    200,
                    {
                        "ok": True,
                        "transport": client.transport,
                        "generation_mode": client.config.generation_mode,
                        "generation_concurrency": (1 if client.config.generation_mode == "client_ui"
                                                   else getattr(client.config, "generation_concurrency", 50)),
                        # 远端排障用：这两个字段一起看就知道跑的是哪个版本、
                        # 卡片有没有被接住（0 表示三条通道都没拿到）。
                        # 生成中读实时计数，避免要等 3~5 分钟结束才有数。
                        "interaction_auto_answer": True,
                        "tool_local": _tool_local_snapshot(client),
                    },
                )
            elif path == "/openapi.json":
                _json_response(self, 200, build_openapi_schema(proxy_token))
            elif path in {"/docs", "/docs/", "/swagger"}:
                _html_response(self, SWAGGER_HTML)
            elif path in {"/", "/ui", "/ui/"}:
                try:
                    page = _playground_html()
                except OSError:
                    _json_response(self, 500, {"error": "playground.html missing"})
                    return
                _html_response(self, page)
            elif path == "/v1/auth-check":
                if self._authorized():
                    _json_response(self, 200, {"ok": True, "auth_required": bool(proxy_token)})
                else:
                    _log("warn", f"{self._prefix()} GET /v1/auth-check unauthorized")
                    _json_response(self, 401, {"error": "unauthorized"})
            elif path.startswith("/files/"):
                name = safe_download_name(path[len("/files/"):])
                file_path = (
                    Path(client.config.transcode_download_dir) / name
                    if name and client.config.transcode_download_dir
                    else None
                )
                if not file_path or not file_path.is_file():
                    _json_response(self, 404, {"error": "not found"})
                    return
                try:
                    size = file_path.stat().st_size
                    with file_path.open("rb") as media:
                        self.send_response(200)
                        self.send_header("Content-Type", _file_content_type(name))
                        self.send_header("Content-Length", str(size))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        shutil.copyfileobj(media, self.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                _json_response(self, 404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed_path = urlsplit(self.path)
            path = parsed_path.path
            self._openai_route = path == "/v1/chat/completions"
            self._request_id = getattr(self, "_request_id", uuid.uuid4().hex[:8])
            _log("info", f"{self._prefix()} POST {_log_value(path, 200)} start")
            try:
                if not self._authorized():
                    _log(
                        "warn",
                        f"{self._prefix()} POST {_log_value(path, 200)} unauthorized",
                    )
                    if self._openai_route:
                        self._error_response(
                            401, "unauthorized", error_type="authentication_error"
                        )
                    else:
                        _json_response(self, 401, {"error": "unauthorized"})
                    return
                result = self._dispatch_post(parsed_path)
                if result is not _RESPONSE_WRITTEN:
                    _json_response(self, 200, result)
            except Exception as exc:  # 状态码契约集中在 _respond_error
                self._respond_error(exc)

        def _dispatch_post(self, parsed_path: Any) -> Any:
            """按路径分发到路由方法；未知路径直接写 404。"""
            path = parsed_path.path
            if path == "/v1/reference-images":
                return self._post_reference_image(parsed_path)
            body = self._read_body()
            # 账号级执行环境由网关按请求头下发；非法/缺省一律按「不指定」处理，
            # 不因此拒绝请求（老网关不带这个头也要能照常跑）。
            execution_environment = normalize_execution_environment(
                self.headers.get(EXECUTION_ENVIRONMENT_HEADER, "")
            )
            if execution_environment and path != "/v1/chat/completions":
                body["execution_environment"] = execution_environment
            route = self._post_routes.get(path)
            if route is None:
                _json_response(self, 404, {"error": "not found"})
                return _RESPONSE_WRITTEN
            return route(self, body, execution_environment)

        def _post_reference_image(self, parsed_path: Any) -> dict[str, Any]:
            query = dict(parse_qsl(parsed_path.query, keep_blank_values=True))
            filename = query.get("filename") or self.headers.get("X-Filename", "")
            raw = self._read_bytes(REFERENCE_IMAGE_MAX_BYTES)
            attachment = client.upload_reference_image(
                raw,
                filename,
                self.headers.get("Content-Type", "").split(";", 1)[0].strip(),
            )
            result = {
                "attachment": attachment,
                "filename": attachment["image"]["name"],
                "size": len(raw),
            }
            _log(
                "debug",
                f"{self._prefix()} reference-image "
                f"name={_log_value(result['filename'], 120)} size={len(raw)}",
            )
            return result

        def _post_images(self, body: dict[str, Any], _env: str | None) -> dict[str, Any]:
            prompt = str(body.pop("prompt", ""))
            _log(
                "debug",
                f"{self._prefix()} generate kind=image "
                f"prompt_chars={len(prompt)} {_generation_options(body)}",
            )
            result = client.generate("image", prompt, body)
            _log_generation_result(self._prefix(), "image", result)
            return result

        def _post_videos(self, body: dict[str, Any], execution_environment: str | None) -> dict[str, Any]:
            prompt = str(body.pop("prompt", ""))
            reference_media = body.pop("reference_media", None)
            match_reference_duration = (
                body.pop("duration_match_reference", False) is True
            )
            validate_video_reference_capability(
                body.get("model"),
                reference_media,
                body.get("reference_images"),
            )
            registrations: list[dict[str, Any]] = []
            if reference_media:
                resolved, registrations = resolve_reference_media(
                    client, reference_media, execution_environment or ""
                )
                if resolved:
                    merged = list(body.get("reference_images") or [])
                    merged.extend(resolved)
                    body["reference_images"] = merged
                if registrations:
                    body["_reference_registrations"] = registrations
            resolve_auto_video_duration(body, registrations, match_reference_duration)
            _log(
                "debug",
                f"{self._prefix()} generate kind=video "
                f"prompt_chars={len(prompt)} {_generation_options(body)}",
            )
            result = client.generate("video", prompt, body)
            finalize_video(client.config, body, result)
            _log_generation_result(self._prefix(), "video", result)
            return result

        def _post_audio(self, body: dict[str, Any], execution_environment: str | None) -> dict[str, Any]:
            prompt = extract_audio_text_prompt(body)
            config_hints = normalize_audio_config(body.pop("audio_config", None))
            references = body.pop("references", None)
            attachments, registrations, notes = resolve_audio_references(
                client, references, execution_environment or ""
            )
            if attachments:
                body["reference_images"] = attachments
                body["_reference_registrations"] = registrations
            prompt = compose_audio_prompt(prompt, notes, config_hints)
            _log(
                "debug",
                f"{self._prefix()} generate kind=audio "
                f"prompt_chars={len(prompt)} references={len(attachments)} "
                f"{_generation_options(body)}",
            )
            result = client.generate("audio", prompt, body)
            _log_generation_result(self._prefix(), "audio", result)
            return result

        def _post_chat(
            self, body: dict[str, Any], execution_environment: str | None
        ) -> Any:
            messages = body.get("messages")
            stream = body.get("stream", False)
            if not isinstance(stream, bool):
                raise DoubaoError("stream must be a boolean")
            model = str(body.get("model") or "doubao-work").strip() or "doubao-work"
            response_id = "chatcmpl-" + uuid.uuid4().hex
            created = int(time.time())
            _log(
                "debug",
                f"{self._prefix()} chat "
                f"messages={len(messages) if isinstance(messages, list) else 0} "
                f"stream={stream}",
            )
            if stream:
                self._write_chat_stream(
                    client.chat_stream(messages, execution_environment),
                    model,
                    response_id,
                    created,
                )
                return _RESPONSE_WRITTEN
            content = client.chat(messages, execution_environment)
            _log(
                "info",
                f"{self._prefix()} chat completed chars={len(content)}",
            )
            return _chat_completion_payload(model, content, response_id, created)

        def _post_play_info(self, body: dict[str, Any], _env: str | None) -> dict[str, Any]:
            return client.play_info(str(body.get("vid", "")))

        def _post_probe(self, _body: dict[str, Any], _env: str | None) -> dict[str, Any]:
            return client.probe()

        def _respond_error(self, exc: Exception) -> None:
            """异常 → HTTP 状态的唯一映射。

            豆包侧故障回 502 让网关换号重试（以前一律 400，网关按确定性
            客户端错误处理不换号，一条本可成功的请求就直接失败了）。
            """
            path = urlsplit(getattr(self, "path", "")).path
            # generate() 失败时挂在异常上的现场精简体：只进媒体路由的扁平错误体，
            # 网关原样存进失败任务记录的响应体。
            failure_info = getattr(exc, "failure_info", None)
            if isinstance(failure_info, dict) and not getattr(self, "_openai_route", False):
                self._failure_info = failure_info
            if isinstance(exc, DoubaoBusyError):
                _log(
                    "warn",
                    f"{self._prefix()} POST {_log_value(path, 200)} busy: {_log_value(exc)}",
                )
                self._fail(
                    409,
                    str(exc),
                    error_type="rate_limit_error",
                    code="account_busy",
                    media_body={"error": str(exc), "type": "busy", "code": "account_busy"},
                )
            elif isinstance(exc, DoubaoTimeoutError):
                _log(
                    "error",
                    f"{self._prefix()} POST {_log_value(path, 200)} timeout: {_log_value(exc)}",
                )
                self._fail(
                    504,
                    str(exc),
                    error_type="timeout_error",
                    code="upstream_timeout",
                    media_body={"error": str(exc), "type": "timeout", "code": "upstream_timeout"},
                )
            elif isinstance(exc, DoubaoUpstreamError):
                _log(
                    "error",
                    f"{self._prefix()} POST {_log_value(path, 200)} upstream_error "
                    f"code={exc.code} status={exc.upstream_status or '-'}: "
                    f"{_log_value(str(exc), 300)}",
                )
                detail_text = getattr(exc, "text", "")
                media_body = {"error": str(exc), "type": "upstream_error"}
                if exc.code:
                    media_body["code"] = exc.code
                if detail_text:
                    # 账号级开关缺失时把端侧原话带给网关，失败记录里能直接看到
                    # 「要打开哪个设置」，不用再去翻适配器日志。
                    media_body["refusal_text"] = detail_text
                self._fail(
                    502, str(exc), error_type="upstream_error", code=exc.code,
                    refusal_text=detail_text, media_body=media_body,
                )
            elif isinstance(exc, DoubaoAccountNotConfiguredError):
                # 本账号配置不全（缺 msToken/UA/aid）：换号就能出片，不是调用方的错。
                # 502/503 而不是 400，网关才会换号并把该号记进调度健康度。
                _log(
                    "error",
                    f"{self._prefix()} POST {_log_value(path, 200)} "
                    f"account_not_configured: {_log_value(exc)}",
                )
                self._fail(
                    503,
                    str(exc),
                    error_type="upstream_error",
                    code="account_not_configured",
                    media_body={
                        "error": str(exc),
                        "type": "upstream_error",
                        "code": "account_not_configured",
                    },
                )
            elif isinstance(exc, DoubaoMediaRefusalError):
                _log(
                    "warn",
                    f"{self._prefix()} POST {_log_value(path, 200)} refused: "
                    f"{_log_value(exc.snippet or str(exc), 200)}",
                )
                self._fail(
                    400,
                    str(exc),
                    error_type="invalid_request_error",
                    code="media_refusal",
                    refusal_text=exc.text,
                )
            elif isinstance(exc, (DoubaoError, ValueError, json.JSONDecodeError)):
                _log(
                    "warn",
                    f"{self._prefix()} POST {_log_value(path, 200)} rejected: "
                    f"{type(exc).__name__}: {_log_value(exc)}",
                )
                self._fail(
                    400,
                    str(exc),
                    error_type="invalid_request_error",
                    media_body={"error": str(exc)},
                )
            else:  # avoid leaking tracebacks through localhost API
                traceback.print_exc(file=sys.stderr)
                _log(
                    "error",
                    f"{self._prefix()} POST {_log_value(path, 200)} internal_error: "
                    f"{type(exc).__name__}: {_log_value(exc)}",
                )
                self._fail(
                    500,
                    "internal error",
                    error_type="server_error",
                    media_body={"error": f"internal error: {type(exc).__name__}"},
                )

    Handler._post_routes = {
        "/v1/images/generations": Handler._post_images,
        "/v1/videos/generations": Handler._post_videos,
        "/v1/audio/generations": Handler._post_audio,
        "/v1/chat/completions": Handler._post_chat,
        "/v1/videos/play-info": Handler._post_play_info,
        "/v1/probe": Handler._post_probe,
    }
    return Handler
