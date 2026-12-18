"""传输层：纯 HTTP / CDP 发送、签名 URL、bot 解析与会话 SSE 信封迭代。

`TransportMixin` 依赖宿主（`DoubaoClient`）提供：`config`、`transport`、
`_bot_id`、`_signer`、`_ms_token`、`_ms_token_lock`、`_signing_lock`、
`_stream_sandbox` 以及卡片的实时处理入口 `_handle_media_sse_event`。
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin
from urllib.request import Request

from . import reference_media
from .constants import UNSAFE_FORWARDED_HEADERS
from .errors import (
    DoubaoAccountNotConfiguredError,
    DoubaoError,
    DoubaoTimeoutError,
    DoubaoTransportError,
)
from .logutil import _log, _log_value
from .sse import consume_sse, iter_sse, new_sse_result
from .util import _add_unique, _cookie_value, _header_value, _json_dumps

CDP_NODE_RUNNER = r"""
const [cdpBase, targetId, expression, timeoutText] = process.argv.slice(1);
const timeoutMs = Number(timeoutText);
const finishDelayMs = 25;
let done = false;
let ws;

function finish(code, value) {
  if (done) return;
  done = true;
  clearTimeout(timer);
  if (code === 0) process.stdout.write(JSON.stringify(value));
  else process.stderr.write(typeof value === "string" ? value : JSON.stringify(value));
  if (ws) ws.close();
  setTimeout(() => process.exit(code), finishDelayMs);
}

const timer = setTimeout(() => finish(2, "CDP evaluation timed out"), timeoutMs);
try {
  const response = await fetch(cdpBase.replace(/\/$/, "") + "/json/list");
  const targets = await response.json();
  const target = targetId
    ? targets.find(item => item.id === targetId)
    : targets.find(item => item.type === "page" && item.url.includes("doubaowork-chat/chat"));
  if (!target) finish(3, "DoubaoWork chat target not found");
  else {
    ws = new WebSocket(target.webSocketDebuggerUrl);
    ws.onopen = () => ws.send(JSON.stringify({
      id: 1,
      method: "Runtime.evaluate",
      params: {expression, awaitPromise: true, returnByValue: true}
    }));
    ws.onmessage = event => {
      const message = JSON.parse(String(event.data));
      if (message.id !== 1) return;
      const details = message.result && message.result.exceptionDetails;
      if (message.error || details) {
        finish(4, message.error || details.exception?.description || details.text);
      } else {
        finish(0, message.result?.result?.value ?? null);
      }
    };
    ws.onerror = () => finish(5, "CDP WebSocket error");
  }
} catch (error) {
  finish(6, String(error));
}
"""

_LIVE_SSE_LIST_KEYS = ("urls", "media_urls", "video_urls", "audio_urls", "media_ids",
                       "texts", "downlink_commands")
# 资产身份走单独的合并逻辑：按 key/vid 去重，避免每条事件都做深比较。
_LIVE_SSE_ASSET_KEYS = ("_original_assets", "_video_assets")
_LIVE_SSE_SCALAR_KEYS = ("conversation_id", "message_id", "section_id", "stream_id",
                         "task_id", "append_scene", "fetch_type",
                         "upstream_points", "upstream_work_model")


def _merge_live_sse(target: dict[str, Any], source: dict[str, Any]) -> None:
    for key in _LIVE_SSE_LIST_KEYS:
        target.setdefault(key, [])
        for value in source.get(key, []):
            _add_unique(target[key], value)
    for key in _LIVE_SSE_ASSET_KEYS:
        target.setdefault(key, [])
        known = {str(item.get("key") or item.get("vid") or "") for item in target[key]}
        for item in source.get(key, []):
            identity = str(item.get("key") or item.get("vid") or "")
            if identity and identity in known:
                continue
            target[key].append(item)
            if identity:
                known.add(identity)
    for key in _LIVE_SSE_SCALAR_KEYS:
        if source.get(key) not in (None, ""):
            target[key] = source[key]
    # consume_sse 的 stream_text 是累计值，直接覆盖不会重复拼接。
    text = str(source.get("stream_text") or "")
    if text:
        target["stream_text"] = text


class _ChatStreamWatcher:
    """后台常驻消费会话 SSE，卡片事件实时处理，进度并回调用方结果。

    只并媒体/正文/会话标识，不并 errors/finished：常驻连接被服务端提前收掉
    不算本轮失败，判定仍以心跳和链路为准。
    """

    def __init__(self, response, result: dict[str, Any], on_event) -> None:
        self._response = response
        self._result = result
        self._on_event = on_event
        self._state = new_sse_result()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.finished = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="doubao-chat-stream", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _handle(self, event: str, data: Any) -> None:
        try:
            self._on_event(event, data)
        except Exception as exc:
            _log("warn", "media_sse handler failed event=%s error=%s" % (
                event, _log_value(str(exc), 200)))
        with self._lock:
            _merge_live_sse(self._result, self._state)

    def _run(self) -> None:
        try:
            consume_sse(
                self._response,
                stop_after_downlink=False,
                trace_file=os.environ.get("DOUBAO_SSE_TRACE_FILE", ""),
                on_event=self._handle,
                result=self._state,
            )
        except Exception as exc:
            if not self._stop.is_set():
                _log("debug", "media chat stream closed: %s" % _log_value(str(exc), 200))
        finally:
            with self._lock:
                _merge_live_sse(self._result, self._state)
            self.finished.set()
            self._close()

    def stop(self) -> None:
        self._stop.set()
        self._close()
        if self._thread.is_alive():
            self._thread.join(timeout=2)

    def _close(self) -> None:
        try:
            self._response.close()
        except Exception:
            pass


class TransportMixin:
    """HTTP/CDP 发送与会话流迭代；由 `DoubaoClient` 混入。"""

    def _select_transport(self) -> str:
        if self.config.transport not in {"auto", "cdp", "http"}:
            raise DoubaoError("DOUBAO_TRANSPORT must be auto, cdp, or http")
        if self.config.transport == "http":
            return "http"
        try:
            with reference_media.urlopen(self.config.cdp_url + "/json/list", timeout=1) as response:
                targets = json.loads(response.read().decode("utf-8"))
            found = any(
                isinstance(item, dict)
                and item.get("type") == "page"
                and "doubaowork-chat/chat" in str(item.get("url", ""))
                and (
                    not self.config.cdp_target_id
                    or item.get("id") == self.config.cdp_target_id
                )
                for item in targets
            )
            if found:
                return "cdp"
        except (OSError, ValueError, URLError):
            pass
        if self.config.transport == "cdp":
            raise DoubaoError(
                f"DoubaoWork CDP target is unavailable at {self.config.cdp_url}"
            )
        return "http"

    def _url(self, path: str) -> str:
        url = urljoin(self.config.base_url + "/", path.lstrip("/"))
        query = self._query_for_path(path)
        return f"{url}?{query}" if query else url

    def _query_for_path(self, path: str) -> str:
        pairs = parse_qsl(self.config.query, keep_blank_values=True)
        if not path.startswith("/chat/"):
            pairs = [(key, value) for key, value in pairs if key != "scene"]
        # tool_local 流按查询串里的 sand_box_id 订阅沙箱事件（客户端 buildUrl 同款）。
        if path.endswith("/tool_local/chunk_stream") and self._stream_sandbox:
            pairs = [(key, value) for key, value in pairs if key != "sand_box_id"]
            pairs.append(("sand_box_id", self._stream_sandbox))
        return urlencode(pairs)

    def _headers(self, accept: str) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "Content-Type": "application/json",
            "Agw-Js-Conv": "str",
            "Origin": self.config.base_url,
            "Referer": self.config.base_url + "/",
        }
        headers.update(self.config.headers)
        if self.config.cookie and not any(key.lower() == "cookie" for key in headers):
            headers["Cookie"] = self.config.cookie
        if self.config.user_agent and not any(
            key.lower() == "user-agent" for key in headers
        ):
            headers["User-Agent"] = self.config.user_agent
        return headers

    def _signed_url(
        self, path: str, body_text: str, headers: dict[str, str]
    ) -> str:
        if self._signer is None:
            return self._url(path)

        pairs = [
            (key, value)
            for key, value in parse_qsl(
                self._query_for_path(path), keep_blank_values=True
            )
            if key != "a_bogus"
        ]
        if not any(key == "msToken" for key, _ in pairs):
            with self._ms_token_lock:
                token = self._ms_token
            token = token or _cookie_value(_header_value(headers, "Cookie"), "msToken")
            if not token:
                raise DoubaoAccountNotConfiguredError(
                    "BDMS signing requires an msToken Cookie or DOUBAO_MS_TOKEN"
                )
            pairs.append(("msToken", token))
        query = urlencode(pairs)

        user_agent = _header_value(headers, "User-Agent")
        if not user_agent:
            raise DoubaoAccountNotConfiguredError(
                "BDMS signing requires User-Agent in DOUBAO_HEADERS_FILE or "
                "DOUBAO_USER_AGENT"
            )
        raw_aid = self.config.bdms_aid or next(
            (value for key, value in pairs if key == "aid" and value),
            0,
        )
        try:
            aid = int(raw_aid)
        except (TypeError, ValueError) as exc:
            raise DoubaoAccountNotConfiguredError(
                "BDMS aid must be an integer"
            ) from exc
        if self.config.bdms_page_id <= 0 or aid <= 0:
            raise DoubaoAccountNotConfiguredError(
                "BDMS signing requires DOUBAO_BDMS_PAGE_ID and an aid query "
                "parameter or DOUBAO_BDMS_AID"
            )
        with self._signing_lock:
            signature, _ = self._signer.sign(
                query=query,
                body=body_text,
                user_agent=user_agent,
                page_id=self.config.bdms_page_id,
                aid=aid,
                sdk_version=self.config.bdms_sdk_version,
            )
        pairs.append(("a_bogus", signature))
        url = urljoin(self.config.base_url + "/", path.lstrip("/"))
        return f"{url}?{urlencode(pairs)}"

    def _prepare_http_request(
        self,
        path: str,
        body: dict[str, Any],
        accept: str,
        extra_headers: dict[str, str] | None = None,
    ) -> Request:
        body_text = _json_dumps(body)
        headers = self._headers(accept)
        if extra_headers:
            headers.update(extra_headers)
        return Request(
            self._signed_url(path, body_text, headers),
            data=body_text.encode("utf-8"),
            headers=headers,
            method="POST",
        )

    def _cdp_eval(self, expression: str) -> Any:
        try:
            completed = subprocess.run(
                [
                    "node",
                    "-e",
                    CDP_NODE_RUNNER,
                    self.config.cdp_url,
                    self.config.cdp_target_id,
                    expression,
                    str(int((self.config.timeout + 5) * 1000)),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=self.config.timeout + 10,
            )
        except FileNotFoundError as exc:
            raise DoubaoError("Node.js is required for CDP transport") from exc
        except subprocess.TimeoutExpired as exc:
            raise DoubaoTimeoutError("CDP request timed out") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip()[:1000] or "unknown CDP error"
            if "timed out" in detail.lower():
                raise DoubaoTimeoutError(detail)
            raise DoubaoError(detail)
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise DoubaoError("CDP returned invalid JSON") from exc

    def _cdp_fetch(
        self,
        path: str,
        body: dict[str, Any],
        accept: str,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        blocked = UNSAFE_FORWARDED_HEADERS | {
            "cookie",
            "origin",
            "referer",
            "user-agent",
        }
        headers = {
            key: value
            for key, value in self._headers(accept).items()
            if key.lower() not in blocked
        }
        if extra_headers:
            headers.update(extra_headers)
        timeout_ms = int(self.config.timeout * 1000)
        expression = """(async () => {
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), %d);
          try {
            const response = await fetch(%s, {
              method: "POST",
              headers: %s,
              credentials: "include",
              body: %s,
              signal: controller.signal
            });
            return {
              status: response.status,
              statusText: response.statusText,
              contentType: response.headers.get("content-type") || "",
              body: await response.text()
            };
          } catch (error) {
            return {networkError: String(error)};
          } finally {
            clearTimeout(timer);
          }
        })()""" % (
            timeout_ms,
            json.dumps(self._url(path)),
            json.dumps(headers, ensure_ascii=False),
            json.dumps(_json_dumps(body), ensure_ascii=False),
        )
        value = self._cdp_eval(expression)
        if not isinstance(value, dict):
            raise DoubaoError("CDP fetch returned an invalid result")
        if value.get("networkError"):
            raise DoubaoError(str(value["networkError"]))
        status = int(value.get("status", 0))
        if not 200 <= status < 300:
            detail = str(value.get("body", ""))[:1000]
            raise DoubaoError(f"Doubao HTTP {status}: {detail}")
        return value

    def _resolve_bot_id(self) -> str:
        if self._bot_id:
            return self._bot_id
        template_meta = (
            self.config.body_template.get("client_meta")
            if isinstance(self.config.body_template, dict)
            else None
        )
        template_bot_id = (
            str(template_meta.get("bot_id", "")).strip()
            if isinstance(template_meta, dict)
            else ""
        )
        if template_bot_id:
            self._bot_id = template_bot_id
            return template_bot_id
        if self.transport != "cdp":
            raise DoubaoError(
                "Direct HTTP requires client_meta.bot_id in DOUBAO_BODY_TEMPLATE "
                "or DOUBAO_BOT_ID"
            )
        expression = r"""(async () => {
          const databases = await indexedDB.databases();
          const names = databases
            .map(item => item.name || "")
            .filter(name => name.startsWith("DoubaoPC_"));
          for (const name of names) {
            const conversations = await new Promise(resolve => {
              const request = indexedDB.open(name);
              request.onerror = () => resolve([]);
              request.onsuccess = () => {
                const database = request.result;
                if (!database.objectStoreNames.contains("conversationListDataSnapshots")) {
                  database.close();
                  resolve([]);
                  return;
                }
                const transaction = database.transaction(
                  "conversationListDataSnapshots", "readonly"
                );
                const record = transaction
                  .objectStore("conversationListDataSnapshots")
                  .get("overall");
                record.onerror = () => resolve([]);
                record.onsuccess = () => {
                  const values = record.result?.data?.conversations || [];
                  resolve(Array.isArray(values) ? values : []);
                };
                transaction.oncomplete = () => database.close();
              };
            });
            conversations.sort(
              (left, right) => Number(right.update_time) - Number(left.update_time)
            );
            const match = conversations.find(item => item && item.bot_id);
            if (match) return String(match.bot_id);
          }
          return "";
        })()"""
        value = self._cdp_eval(expression)
        if not isinstance(value, str) or not value:
            raise DoubaoError(
                "Unable to resolve the current Doubao bot context; open a chat once "
                "or set DOUBAO_BOT_ID"
            )
        self._bot_id = value
        return value

    def capture_template(self, output: str, timeout: int) -> Path:
        if self.transport != "cdp":
            raise DoubaoError("template capture requires CDP transport")
        expression = r"""(async () => {
          if (globalThis.__codexCapturedSyncTask) {
            return globalThis.__codexCapturedSyncTask;
          }
          const readTask = () => new Promise(resolve => {
            const request = indexedDB.open("samantha-web");
            request.onerror = () => resolve(null);
            request.onsuccess = () => {
              const database = request.result;
              const transaction = database.transaction("store", "readonly");
              const record = transaction
                .objectStore("store")
                .get("default-chat-im-protocol-store");
              record.onerror = () => resolve(null);
              record.onsuccess = () => {
                const taskMap = record.result?.state?.mainTaskDataMap || {};
                for (const task of Object.values(taskMap)) {
                  const body = task?.requestQuery?.syncTask;
                  if (body) {
                    resolve(body);
                    return;
                  }
                }
                resolve(null);
              };
              transaction.oncomplete = () => database.close();
            };
          });
          const deadline = Date.now() + %d;
          while (Date.now() < deadline) {
            const body = await readTask();
            if (body) return body;
            await new Promise(resolve => setTimeout(resolve, 40));
          }
          throw new Error("No active DoubaoWork request was observed");
        })()""" % (timeout * 1000)
        body = self._cdp_eval(expression)
        if not isinstance(body, dict) or not isinstance(body.get("client_meta"), dict):
            raise DoubaoError("Captured request is not a modern chat request")
        path = Path(output).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def _open(
        self,
        path: str,
        body: dict[str, Any],
        accept: str,
        extra_headers: dict[str, str] | None = None,
    ):
        self.config.require_auth()
        request = self._prepare_http_request(path, body, accept, extra_headers)
        _log("debug", f"upstream POST {path}")
        try:
            response = reference_media.urlopen(request, timeout=self.config.timeout)
            _log("debug", f"upstream POST {path} status={getattr(response, 'status', '?')}")
            return response
        except HTTPError as exc:
            detail = exc.read(4096).decode("utf-8", "replace")
            _log("warn", f"upstream POST {path} status={exc.code} body={_log_value(detail, 500)}")
            if exc.code >= 500:
                # 上游 5xx 是豆包自己挂了，与请求无关：回 502 让网关换号，别报成 400。
                raise DoubaoTransportError(
                    f"Doubao HTTP {exc.code}: {detail[:1000]}",
                    upstream_status=str(exc.code),
                ) from exc
            raise DoubaoError(f"Doubao HTTP {exc.code}: {detail[:1000]}") from exc
        except URLError as exc:
            _log("error", f"upstream POST {path} network_error={_log_value(exc.reason)}")
            raise DoubaoTransportError(
                f"Doubao request failed: {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            _log("error", f"upstream POST {path} timeout={_log_value(exc)}")
            raise

    def _post_sse(
        self,
        path: str,
        body: dict[str, Any],
        *,
        stop_after_downlink: bool = False,
        keep_open: bool = False,
        live_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.transport == "cdp":
            response = self._cdp_fetch(path, body, "text/event-stream")
            content_type = str(response.get("contentType", ""))
            if "text/event-stream" not in content_type:
                detail = str(response.get("body", ""))[:1000]
                raise DoubaoError(
                    f"Expected SSE, got {content_type or 'unknown'}: {detail}"
                )
            return consume_sse(
                io.BytesIO(str(response.get("body", "")).encode("utf-8")),
                stop_after_downlink=stop_after_downlink,
                trace_file=os.environ.get("DOUBAO_SSE_TRACE_FILE", ""),
                on_event=self._handle_media_sse_event,
            )
        if keep_open and stop_after_downlink:
            return self._post_sse_watching(path, body, live_result)
        with self._open(path, body, "text/event-stream") as response:
            content_type = response.headers.get("Content-Type", "")
            if "text/event-stream" not in content_type:
                detail = response.read(4096).decode("utf-8", "replace")
                raise DoubaoError(
                    f"Expected SSE, got {content_type or 'unknown'}: {detail[:1000]}"
                )
            return consume_sse(
                response,
                stop_after_downlink=stop_after_downlink,
                trace_file=os.environ.get("DOUBAO_SSE_TRACE_FILE", ""),
                on_event=self._handle_media_sse_event,
            )

    def _post_sse_watching(
        self, path: str, body: dict[str, Any],
        live_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """把会话流留在后台常驻，主流程照旧按心跳/链路推进。

        云端通用选项卡（DOWNLINK_CMD cmd=110002）只在这条会话流上实时下发，
        而 agent 只等 120 秒。老路径在首个回执后就断开，这 120 秒里没有任何
        通道能看到卡片；轨迹要等工具结果落盘才补上，链路要等整轮结束后才物化。
        """
        result = live_result if live_result is not None else new_sse_result()
        response = self._open(path, body, "text/event-stream")
        content_type = response.headers.get("Content-Type", "")
        if "text/event-stream" not in content_type:
            detail = response.read(4096).decode("utf-8", "replace")
            response.close()
            raise DoubaoError(
                f"Expected SSE, got {content_type or 'unknown'}: {detail[:1000]}"
            )
        watcher = _ChatStreamWatcher(response, result, self._handle_media_sse_event)
        watchers = getattr(self, "_chat_watchers", None)
        if watchers is None:
            watchers = self._chat_watchers = []
        watchers.append(watcher)
        watcher.start()
        deadline = time.monotonic() + min(10, self.config.timeout)
        while time.monotonic() < deadline:
            if str(result.get("conversation_id") or ""):
                break
            if watcher.finished.is_set():
                break
            time.sleep(0.1)
        return result

    def _stop_chat_watchers(self) -> None:
        for watcher in getattr(self, "_chat_watchers", None) or []:
            watcher.stop()
        self._chat_watchers = []

    def _post_json(
        self,
        path: str,
        body: dict[str, Any],
        *,
        accept: str = "application/json",
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if self.transport == "cdp":
            response = self._cdp_fetch(path, body, accept, extra_headers)
            try:
                value = json.loads(str(response.get("body", "")))
            except json.JSONDecodeError as exc:
                raise DoubaoError("Doubao returned invalid JSON") from exc
            if not isinstance(value, dict):
                raise DoubaoError("Doubao returned a non-object JSON response")
            return value
        with self._open(path, body, accept, extra_headers) as response:
            value = json.loads(response.read().decode("utf-8"))
        if not isinstance(value, dict):
            raise DoubaoError("Doubao returned a non-object JSON response")
        return value

    def _iter_sse_envelopes(
        self, path: str, body: dict[str, Any]
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        response = None
        if self.transport == "cdp":
            fetched = self._cdp_fetch(path, body, "text/event-stream")
            content_type = str(fetched.get("contentType", ""))
            if "text/event-stream" not in content_type:
                detail = str(fetched.get("body", ""))[:1000]
                raise DoubaoError(
                    f"Expected SSE, got {content_type or 'unknown'}: {detail}"
                )
            lines: Iterable[bytes | str] = io.BytesIO(
                str(fetched.get("body", "")).encode("utf-8")
            )
        else:
            response = self._open(path, body, "text/event-stream")
            content_type = response.headers.get("Content-Type", "")
            if "text/event-stream" not in content_type:
                detail = response.read(4096).decode("utf-8", "replace")
                response.close()
                raise DoubaoError(
                    f"Expected SSE, got {content_type or 'unknown'}: {detail[:1000]}"
                )
            lines = response
        try:
            for event_name, raw_data, _sse_id in iter_sse(lines):
                try:
                    envelope = json.loads(raw_data)
                except json.JSONDecodeError:
                    continue
                if isinstance(envelope, dict):
                    yield event_name, envelope
        finally:
            if response is not None:
                try:
                    response.close()
                except OSError:
                    pass
