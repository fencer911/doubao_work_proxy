"""DoubaoClient：组合传输、生成与媒体能力，并保留上传、播放信息与探活入口。"""
from __future__ import annotations

import json
import threading
import uuid
import zlib
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request

from doubao_bdms_signer import DoubaoBogusSigner, SigningProfile

from . import reference_media
from .client_ui import ClientUIMixin
from .config import Config
from .constants import REFERENCE_IMAGE_MAX_BYTES
from .errors import DoubaoError
from .failure_info import FailureInfoMixin
from .generation import GenerationMixin
from .logutil import _log, _log_value
from .media import MediaMixin
from .reference_media import _imagex_request, _reference_image_name
from .runtime import ToolLocalDispatcher, ToolLocalRuntime
from .transport import TransportMixin


class DoubaoClient(FailureInfoMixin, ClientUIMixin, GenerationMixin, TransportMixin, MediaMixin):
    def __init__(self, config: Config):
        self.config = config
        self.transport = self._select_transport()
        self._bot_id = config.bot_id
        self._generation_lock = threading.Lock()
        capacity = getattr(config, "generation_concurrency", 50)
        if type(capacity) is not int or not 1 <= capacity <= 50:
            raise DoubaoError("DOUBAO_MAX_CONCURRENCY must be an integer from 1 to 50")
        self._generation_slots = threading.BoundedSemaphore(capacity)
        self._tool_dispatcher_lock = threading.RLock()
        self._tool_dispatcher: ToolLocalDispatcher | None = None
        self._signing_lock = threading.Lock()
        self._ms_token_lock = threading.Lock()
        self._active_tool_runtime: ToolLocalRuntime | None = None
        self._active_conversation_id = ""
        # 本轮结果字典（每个请求是 copy 出来的独立 client）：执行子 agent 的
        # 成片短链从补投泵 / 轨迹线程写进来，就绪判定再从这里取。
        self._active_result: dict[str, Any] | None = None
        # 执行期间末次 client_heartbeat 请求/响应：general task 的 status/tool_calls
        # 只在心跳响应里，失败现场精简体据此保留任务终态。
        self._last_heartbeat: dict[str, Any] | None = None
        self._agent_output_lock = threading.Lock()
        # 本次请求选中的执行环境（local/cloud/other）。同一 adapter 可并发多个
        # 任务，用线程本地保存：工具链与文本通道都会写入，生成结果与错误体读取。
        self._execution_env_local = threading.local()
        # 本轮提示词：用于把流里回显的用户消息排除在拒绝判定之外。
        self._generation_prompt = ""
        # 本轮参考素材的身份集合（VOD uri/identifier/md5）：链上回显的参考视频
        # 不能当成本次产物，产物身份判定要用它做排除。
        self._reference_ids: set[str] = set()
        # 生成总时限（monotonic），供 _apply_media_preference 兜底等待复用。
        self._generation_deadline: float | None = None
        # tool_local 流当前订阅的 sandbox id：初始取模板 deferred-sandbox，
        # 会话创建后被服务端换成真实 sandbox（见 _generate_via_protocol 重订阅）。
        # getattr 兜底：测试夹具用 SimpleNamespace 造 config，没有这个字段。
        self._stream_sandbox = getattr(config, "tool_sandbox_id", "") or ""
        self._last_tool_local: dict[str, Any] | None = None
        # 正在跑的任务运行时：/health 要在生成过程中就能看到计数，
        # 不能等 3~5 分钟结束才写 _last_tool_local。
        self._live_tool_locals: dict[int, Any] = {}
        self._ms_token = config.ms_token
        self._signer: DoubaoBogusSigner | None = None
        if config.bdms_profile is not None:
            try:
                profile = SigningProfile.from_mapping(config.bdms_profile)
            except (KeyError, TypeError, ValueError) as exc:
                raise DoubaoError(f"Invalid BDMS signing profile: {exc}") from exc
            self._signer = DoubaoBogusSigner(profile)
        if config.generation_mode not in {"client_ui", "protocol"}:
            raise DoubaoError(
                "DOUBAO_GENERATION_MODE must be client_ui or protocol"
            )

    def upload_reference_image(
        self, raw: bytes, filename: str, content_type: str
    ) -> dict[str, Any]:
        if not raw or len(raw) > REFERENCE_IMAGE_MAX_BYTES:
            raise DoubaoError("reference image must be between 1 byte and 20 MiB")
        name, extension = _reference_image_name(filename, content_type)
        prepared = self._post_json(
            "/alice/resource/prepare_upload",
            {"tenant_id": "5", "scene_id": "5", "resource_type": 2},
        )
        if prepared.get("code") not in (0, "0") or not isinstance(
            prepared.get("data"), dict
        ):
            raise DoubaoError("Doubao did not return image upload credentials")
        upload = prepared["data"]
        applied = _imagex_request(
            upload,
            "ApplyImageUpload",
            {
                "FileSize": str(len(raw)),
                "FileExtension": extension,
                "NeedFallback": "true",
                "s": uuid.uuid4().hex[:10],
            },
            timeout=min(self.config.timeout, 120),
        )
        address = applied.get("UploadAddress")
        if not isinstance(address, dict):
            raise DoubaoError("ImageX returned no upload address")
        store_infos = address.get("StoreInfos")
        upload_hosts = address.get("UploadHosts")
        if not isinstance(store_infos, list) or not store_infos or not isinstance(
            upload_hosts, list
        ) or not upload_hosts:
            raise DoubaoError("ImageX returned an incomplete upload address")
        info = store_infos[0]
        if not isinstance(info, dict):
            raise DoubaoError("ImageX returned invalid upload metadata")
        binary_host = str(upload_hosts[0])
        if not binary_host.endswith(
            (".bytedancevod.com", ".byteimg.com", ".vodupload.com")
        ):
            raise DoubaoError("ImageX returned an unexpected binary upload host")
        store_uri = str(info.get("StoreUri", ""))
        upload_auth = str(info.get("Auth", ""))
        session_key = str(address.get("SessionKey", ""))
        if not store_uri or not upload_auth or not session_key:
            raise DoubaoError("ImageX returned incomplete binary upload metadata")
        headers = {
            "Authorization": upload_auth,
            "Content-CRC32": f"{zlib.crc32(raw) & 0xffffffff:08x}",
            "Content-Type": "application/octet-stream",
        }
        extra_headers = address.get("UploadHeader")
        if isinstance(extra_headers, dict):
            headers.update({str(key): str(value) for key, value in extra_headers.items()})
        request = Request(
            f"https://{binary_host}/upload/v1/{store_uri}",
            data=raw,
            headers=headers,
            method="POST",
        )
        try:
            with reference_media.urlopen(request, timeout=min(self.config.timeout, 120)) as response:
                binary_result = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read(4096).decode("utf-8", "replace")
            raise DoubaoError(f"ImageX binary upload HTTP {exc.code}: {detail[:1000]}") from exc
        except URLError as exc:
            raise DoubaoError(f"ImageX binary upload failed: {exc.reason}") from exc
        if not isinstance(binary_result, dict) or binary_result.get("code") != 2000:
            raise DoubaoError("ImageX binary upload was not accepted")

        committed = _imagex_request(
            upload,
            "CommitImageUpload",
            {},
            {"SessionKey": session_key},
            timeout=min(self.config.timeout, 120),
        )
        results = committed.get("Results")
        if not isinstance(results, list):
            raise DoubaoError("ImageX commit returned no image result")
        image_result = next(
            (
                item
                for item in results
                if isinstance(item, dict) and item.get("Uri") == store_uri
            ),
            None,
        )
        if not image_result or image_result.get("UriStatus") != 2000:
            raise DoubaoError("ImageX image commit was not accepted")
        plugin_result = committed.get("PluginResult")
        metadata = (
            plugin_result[0]
            if isinstance(plugin_result, list)
            and plugin_result
            and isinstance(plugin_result[0], dict)
            else {}
        )
        return {
            "type": 1,
            "identifier": str(uuid.uuid4()),
            "image": {
                "name": name,
                "uri": store_uri,
                "image_ori": {
                    "url": "",
                    "width": int(metadata.get("ImageWidth", 0) or 0),
                    "height": int(metadata.get("ImageHeight", 0) or 0),
                    "format": str(metadata.get("ImageFormat", extension.lstrip("."))),
                    "url_formats": {},
                },
            },
            "parse_state": 0,
            "review_state": 1,
            "upload_status": 1,
            "progress": 100,
        }

    def _register_reference_resources(
        self,
        registrations: list[dict[str, Any]],
        local_message_id: str,
        bot_id: str,
    ) -> None:
        """Bind uploaded VOD references to the uplink message being sent.

        Mirrors the web client's VideoReferenceMessageLifecyclePlugin: the
        registration must carry the exact local_message_id (and bot_id) of the
        message, otherwise the agent cannot resolve the attachment.
        """
        for reg in registrations:
            if not isinstance(reg, dict) or not reg.get("uri"):
                continue
            if reg.get("kind") == "video":
                request_body = {
                    "tenant_id": "4",
                    "scene_id": "133",
                    "resource_list": [{
                        "uri": reg["uri"],
                        "resource_type": 4,
                        "meta": {
                            "video_meta": {
                                "md5": reg.get("md5", ""),
                                "custom_video_meta": {
                                    "format": reg.get("format", ""),
                                    "duration_ms": reg.get("duration_ms", 0),
                                    "fps": 0,
                                    "height": reg.get("height", 0),
                                    "codec": reg.get("codec", ""),
                                    "file_name": reg.get("file_name", ""),
                                    "identifier": reg.get("identifier", ""),
                                    "size_byte": reg.get("size", 0),
                                    "bitrate": reg.get("bitrate", 0),
                                    "width": reg.get("width", 0),
                                },
                            }
                        },
                    }],
                    "extra": json.dumps({
                        "local_message_id": local_message_id,
                        "device_id": self.config.tool_device_id or "",
                        "section_id": "",
                        "conversation_id": "",
                        "bot_id": bot_id,
                    }),
                }
            elif reg.get("kind") == "audio":
                request_body = {
                    "tenant_id": "5",
                    "scene_id": "109",
                    "resource_list": [{
                        "uri": reg["uri"],
                        "resource_type": 3,
                        "meta": {
                            "audio_meta": {
                                "file_name": reg.get("file_name", ""),
                                "md5": reg.get("md5", ""),
                                "identifier": reg.get("identifier", ""),
                                "size": reg.get("size", 0),
                                "parse_extra": {
                                    "bot_id": bot_id,
                                    "local_message_id": local_message_id,
                                },
                            }
                        },
                    }],
                    "extra": json.dumps({
                        "bot_id": bot_id,
                        "conversation_id": "",
                        "local_message_id": local_message_id,
                    }),
                }
            else:
                continue
            try:
                response = self._post_json("/alice/resource/register", request_body)
            except DoubaoError as exc:
                _log(
                    "warn",
                    f"reference {reg.get('kind')} register failed: {_log_value(str(exc), 300)} "
                    f"uri={_log_value(str(reg.get('uri')), 120)}",
                )
                continue
            if response.get("code") not in (0, "0"):
                _log(
                    "warn",
                    f"reference {reg.get('kind')} register rejected: "
                    f"{_log_value(str(response.get('msg') or response.get('code')), 200)} "
                    f"uri={_log_value(str(reg.get('uri')), 120)}",
                )

    def play_info(self, vid: str) -> dict[str, Any]:
        if not vid.strip():
            raise DoubaoError("vid must not be empty")
        return self._post_json("/samantha/video/get_play_info", {"vid": vid})

    def probe(self) -> dict[str, Any]:
        value = self._post_json("/samantha/video/query_video_gen_info", {})
        return {
            "ok": True,
            "transport": self.transport,
            "generation_mode": self.config.generation_mode,
            "top_level_keys": sorted(str(key) for key in value),
        }
