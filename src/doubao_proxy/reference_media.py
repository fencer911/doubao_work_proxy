"""参考媒体与 Ark 素材：资产解析、下载、ImageX/VOD 上传。

本模块持有测试补丁点：urlopen 与 _ark_asset_client 留在本模块全局命名空间，
入口模块 doubao_media_proxy 通过模块子类把对这两个名字的读写转发到这里，
client/runtime 在调用期经本模块取值（reference_media.urlopen(...)）。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.client
import io
import json
import random
import string
import threading
import time
import uuid
import wave
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

import doubao_ark_assets

from .config import Config
from .constants import (
    REFERENCE_AUDIO_MAX_BYTES,
    REFERENCE_AUDIO_MAX_ITEMS,
    REFERENCE_AUDIO_MAX_SECONDS,
    REFERENCE_IMAGE_EXTENSIONS,
    REFERENCE_IMAGE_MAX_BYTES,
    REFERENCE_VIDEO_MAX_BYTES,
)
from .errors import DoubaoError
from .logutil import _log, _log_value

_ark_asset_client: "doubao_ark_assets.ArkAssetClient | None" = None
_ark_asset_client_lock = threading.Lock()

# 参考素材下载是单次 urlopen，上游 CDN 偶发 TLS 断连会让整单 400 判死；
# 网络类错误重试两跳（1s/2s），4xx 属确定性错误不重试。
_DOWNLOAD_RETRY_DELAYS = (1.0, 2.0)
_RETRYABLE_DOWNLOAD_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


def _reference_url_label(url: str, limit: int = 200) -> str:
    """保留 scheme://host/path，丢掉 query/fragment：签名参数不进错误文本。"""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return _log_value(url, limit)
    if parsed.hostname:
        host = parsed.netloc.rsplit("@", 1)[-1]
        label = f"{parsed.scheme}://{host}{parsed.path}"
    else:
        label = str(url).split("?", 1)[0].split("#", 1)[0]
    return _log_value(label, limit)


def get_ark_asset_client(config: Config) -> "doubao_ark_assets.ArkAssetClient":
    """Lazily build the process-wide Ark asset resolver from Config credentials."""
    global _ark_asset_client
    with _ark_asset_client_lock:
        if _ark_asset_client is None:
            _ark_asset_client = doubao_ark_assets.ArkAssetClient(
                access_key=config.ark_access_key,
                secret_key=config.ark_secret_key,
                session_token=config.ark_session_token,
            )
        return _ark_asset_client


def _download_reference_media(
    url: str, max_bytes: int | None = None, timeout: float = 300
) -> tuple[bytes, str]:
    cap = max_bytes if max_bytes is not None else REFERENCE_IMAGE_MAX_BYTES
    kind = "media" if max_bytes is not None else "image"
    label = _reference_url_label(url)
    attempt = 0
    while True:
        attempt += 1
        try:
            request = Request(url, headers={"User-Agent": "doubao-media-adapter/1.0"})
            with urlopen(request, timeout=timeout) as response:
                content_type = (response.headers.get("Content-Type") or "").split(";")[
                    0
                ].strip().lower()
                raw = response.read(cap + 1)
            break
        except HTTPError as exc:
            if (
                exc.code not in _RETRYABLE_DOWNLOAD_HTTP_STATUSES
                or attempt > len(_DOWNLOAD_RETRY_DELAYS)
            ):
                raise DoubaoError(
                    f"reference {kind} download failed ({label}): HTTP {exc.code}"
                ) from exc
            retry_error = f"HTTP {exc.code}"
        except (URLError, OSError, http.client.HTTPException) as exc:
            if attempt > len(_DOWNLOAD_RETRY_DELAYS):
                raise DoubaoError(
                    f"reference {kind} download failed ({label}): {exc}"
                ) from exc
            retry_error = str(exc)
        _log(
            "warn",
            f"reference {kind} download retry {attempt}/{len(_DOWNLOAD_RETRY_DELAYS) + 1} "
            f"({label}): {retry_error}",
        )
        time.sleep(_DOWNLOAD_RETRY_DELAYS[attempt - 1])
    if not raw:
        raise DoubaoError(f"reference {kind} download returned no data ({label})")
    if len(raw) > cap:
        raise DoubaoError(
            f"reference {kind} exceeds {cap // (1024 * 1024)} MiB ({label})"
        )
    return raw, content_type


def _resolve_reference_url(client: "DoubaoClient", url: str) -> str:
    if not url.lower().startswith("asset://"):
        return url
    asset_id = doubao_ark_assets.parse_asset_id(url)
    if asset_id is None:
        raise DoubaoError(f"invalid asset reference: {_log_value(url, 120)}")
    resolved = get_ark_asset_client(client.config).resolve(asset_id)
    _log(
        "info",
        f"asset resolved id={_log_value(asset_id, 80)} url={_log_value(resolved['url'], 120)}",
    )
    return resolved["url"]


def resolve_reference_media(
    client: "DoubaoClient", items: Any, execution_environment: str = ""
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve `reference_media` entries into uploaded message attachments.

    Images go through prepare_upload + ImageX exactly as before. Video
    references are downloaded and uploaded into Doubao VOD
    (get_upload_token -> ApplyUploadInner -> raw upload -> CommitUploadInner);
    the wire attachment (block 10052, type 2) plus the send-time registration
    payload are returned separately because registration must carry the
    uplink message's local_message_id/bot_id, which only exist after
    build_request. Audio references in the local environment (including
    unspecified) instead become type=8 local-file attachments that the agent
    reads from disk; cloud keeps the VOD type=2 path.
    """
    if items is None:
        return [], []
    if not isinstance(items, list):
        raise DoubaoError("reference_media must be an array")
    is_cloud = execution_environment == "cloud"
    attachments: list[dict[str, Any]] = []
    registrations: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise DoubaoError("reference_media entries must be objects")
        media_type = str(item.get("media_type") or "").strip().lower()
        role = str(item.get("role") or "").strip()
        url = str(item.get("url") or "").strip()
        if media_type not in {"image", "video", "audio"}:
            raise DoubaoError(
                "reference_media.media_type must be image, video, or audio"
            )
        if not url:
            raise DoubaoError("reference_media.url is empty")
        url = _resolve_reference_url(client, url)
        if not url.lower().startswith(("http://", "https://")):
            raise DoubaoError(
                "reference_media url must be http(s) or asset://"
            )
        if media_type == "image":
            raw, content_type = _download_reference_media(url)
            filename = Path(urlsplit(url).path).name or "reference"
            attachments.append(
                client.upload_reference_image(raw, filename, content_type)
            )
            continue
        # 网关提示词不再写参考直链，附件上传失败时降级已无从谈起：
        # 参考是请求方显式要求的，拿不到就整个任务失败，绝不静默丢参考生成。
        raw, content_type = _download_reference_media(
            url, max_bytes=REFERENCE_VIDEO_MAX_BYTES
        )
        filename = Path(urlsplit(url).path).name or (
            "reference.mp4" if media_type == "video" else "reference.mp3"
        )
        # 音频也统一使用 VOD 上传（type=2），不再使用本地文件附件（type=8）。
        # 本地文件附件要求文件在客户端可访问，但适配器运行在容器内，
        # 豆包工作 Windows 客户端无法访问容器 Linux 路径。
        attachment, registration = upload_vod_media(
            client, raw, filename, content_type, media_type
        )
        registrations.append(registration)
        attachments.append(attachment)
        _log(
            "info",
            f"reference {media_type} uploaded vid={_log_value(attachment['media']['vid'], 60)} "
            f"role={_log_value(role, 60)} url={_log_value(url, 120)}",
        )
    return attachments, registrations


_AUDIO_REFERENCE_SUFFIXES = {
    "wav": ".wav",
    "mp3": ".mp3",
    "pcm": ".pcm",
    "ogg_opus": ".ogg",
}
_AUDIO_REFERENCE_EXTENSIONS = {
    ".wav": "wav",
    ".mp3": "mp3",
    ".pcm": "pcm",
    ".ogg": "ogg_opus",
    ".opus": "ogg_opus",
}
_AUDIO_REFERENCE_MIME_FORMATS = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/pcm": "pcm",
    "audio/x-pcm": "pcm",
    "audio/ogg": "ogg_opus",
    "audio/opus": "ogg_opus",
}


def _audio_reference_format(
    filename: str, content_type: str, raw: bytes
) -> str:
    """识别参考音频格式，只接受文档列出的 wav/mp3/pcm/ogg_opus。"""
    suffix = Path(filename).suffix.lower()
    if suffix in _AUDIO_REFERENCE_EXTENSIONS:
        return _AUDIO_REFERENCE_SUFFIXES[_AUDIO_REFERENCE_EXTENSIONS[suffix]]
    media_type = content_type.split(";", 1)[0].strip().lower()
    detected = _AUDIO_REFERENCE_MIME_FORMATS.get(media_type)
    if detected:
        return _AUDIO_REFERENCE_SUFFIXES[detected]
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return ".wav"
    if raw[:4] == b"OggS":
        return ".ogg"
    if raw[:3] == b"ID3" or (
        len(raw) > 1 and raw[0] == 0xFF and raw[1] & 0xE0 == 0xE0
    ):
        return ".mp3"
    raise DoubaoError(
        "reference audio format must be wav, mp3, pcm, or ogg_opus"
    )


def build_local_file_attachment(
    raw: bytes, filename: str, workspace_root: str
) -> tuple[dict[str, Any], str]:
    """把参考音频落成本地文件，构造人工上传同款 type=8 本地附件。

    桌面端人工上传参考音频走 AttachmentTypeLocalItem：只在本机 stat + 安检，
    不向服务端传字节、不注册 VOD；agent 在本地环境直接按 abs_path 读盘，
    UI 也经原生 fs.getFileUrls(file://) 播放，因此可点击可播放。
    """
    name = Path(filename).name.strip()
    if name in ("", ".", ".."):
        name = "reference.audio"
    directory = (
        Path(workspace_root).expanduser().resolve()
        / "reference-audio"
        / uuid.uuid4().hex
    )
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(raw)
    abs_path = str(path)
    attachment = {
        "type": 8,
        "identifier": str(uuid.uuid4()),
        "local_item": {"name": name, "abs_path": abs_path, "file_type": 1},
        "parse_state": 1,
        "review_state": 1,
        "upload_status": 1,
        "progress": 100,
        "src": "",
    }
    return attachment, abs_path


def _mp3_duration_ms(raw: bytes) -> int:
    """按 MPEG Layer III 帧累加时长；CBR/VBR 均逐帧解析，best-effort。"""
    data = raw
    if data[:3] == b"ID3" and len(data) >= 10:
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        data = data[10 + size:]
    v1l3 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
    v2l3 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]
    rates = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}
    total_ms = 0.0
    i = 0
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF or (data[i + 1] & 0xE0) != 0xE0:
            i += 1
            continue
        b1, b2 = data[i + 1], data[i + 2]
        version = (b1 >> 3) & 3
        layer = (b1 >> 1) & 3
        if version == 1 or layer != 1:
            i += 1
            continue
        bitrate_index = (b2 >> 4) & 0xF
        rate_index = (b2 >> 2) & 3
        padding = (b2 >> 1) & 1
        if version not in rates or rate_index == 3 or bitrate_index in (0, 15):
            i += 1
            continue
        samplerate = rates[version][rate_index]
        bitrate = (v1l3 if version == 3 else v2l3)[bitrate_index] * 1000
        samples = 1152 if version == 3 else 576
        frame_len = int(samples / 8 * bitrate / samplerate) + padding
        if frame_len <= 0:
            i += 1
            continue
        total_ms += samples / samplerate * 1000
        i += frame_len
    return int(round(total_ms))


def _ogg_opus_duration_ms(raw: bytes) -> int:
    """Opus granule 恒为 48kHz：末页 granule 减 OpusHead pre-skip。"""
    pre_skip = 0
    head = raw.find(b"OpusHead")
    if head >= 0 and head + 12 <= len(raw):
        pre_skip = int.from_bytes(raw[head + 10:head + 12], "little")
    last_granule = 0
    i = 0
    n = len(raw)
    while True:
        j = raw.find(b"OggS", i)
        if j < 0 or j + 27 > n:
            break
        granule = int.from_bytes(raw[j + 6:j + 14], "little", signed=True)
        if granule > 0:
            last_granule = granule
        seg_count = raw[j + 26]
        table_start = j + 27
        table_end = table_start + seg_count
        if table_end > n:
            break
        body_len = sum(raw[table_start:table_end])
        i = table_end + body_len
    if last_granule <= 0:
        return 0
    return int(round((last_granule - pre_skip) / 48000 * 1000))


def _audio_duration_ms(raw: bytes, fmt: str) -> int:
    """本地参考音频时长（毫秒），解析失败回 0（无法判定则不拦 30s 闸）。"""
    try:
        if fmt == "wav":
            with wave.open(io.BytesIO(raw)) as handle:
                rate = handle.getframerate()
                if rate:
                    return int(round(handle.getnframes() / rate * 1000))
            return 0
        if fmt == "mp3":
            return _mp3_duration_ms(raw)
        if fmt == "ogg_opus":
            return _ogg_opus_duration_ms(raw)
    except Exception:
        return 0
    return 0


def _decode_audio_data(value: str, index: int) -> tuple[bytes, str]:
    """解析 references[].audio_data：裸 Base64 或 data URL 均可。"""
    text = value.strip()
    content_type = ""
    if text.startswith("data:"):
        header, separator, payload = text.partition(",")
        if not separator or ";base64" not in header.lower():
            raise DoubaoError(
                f"references[{index}].audio_data must be Base64 or a Base64 data URL"
            )
        content_type = header[5:].split(";", 1)[0].strip().lower()
        text = payload
    text = "".join(text.split())
    if not text:
        raise DoubaoError(f"references[{index}].audio_data is empty")
    if len(text) * 3 // 4 > REFERENCE_AUDIO_MAX_BYTES + 3:
        raise DoubaoError(
            f"references[{index}] audio exceeds "
            f"{REFERENCE_AUDIO_MAX_BYTES // (1024 * 1024)} MiB"
        )
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DoubaoError(
            f"references[{index}].audio_data is not valid Base64"
        ) from exc
    if not raw:
        raise DoubaoError(f"references[{index}].audio_data is empty")
    if len(raw) > REFERENCE_AUDIO_MAX_BYTES:
        raise DoubaoError(
            f"references[{index}] audio exceeds "
            f"{REFERENCE_AUDIO_MAX_BYTES // (1024 * 1024)} MiB"
        )
    return raw, content_type


def resolve_audio_references(
    client: "DoubaoClient", references: Any, execution_environment: str = ""
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """把音频文档的 references 落成豆包会话附件。

    speaker 是内置音色，没有可上传的媒体，转成提示词里的音色说明；
    audio_url/audio_data 落成音频附件，并返回与 @音频N 对齐的附件指引。
    本地环境（含缺省）走人工上传同款 type=8 本地文件附件，agent 直接读盘、
    UI 可播放；云电脑环境仍走 VOD type=2（云端无本机 abs_path 可读）。
    """
    if references is None:
        return [], [], []
    if not isinstance(references, list):
        raise DoubaoError("references must be an array")
    if len(references) > REFERENCE_AUDIO_MAX_ITEMS:
        raise DoubaoError(
            f"references supports at most {REFERENCE_AUDIO_MAX_ITEMS} items"
        )
    is_cloud = execution_environment == "cloud"
    attachments: list[dict[str, Any]] = []
    registrations: list[dict[str, Any]] = []
    prompt_notes: list[str] = []
    audio_ordinal = 0
    for index, item in enumerate(references):
        if not isinstance(item, dict):
            raise DoubaoError(f"references[{index}] must be an object")
        provided = [
            key
            for key in ("speaker", "audio_data", "audio_url")
            if item.get(key) not in (None, "")
        ]
        if len(provided) != 1:
            raise DoubaoError(
                f"references[{index}] must contain exactly one of "
                "speaker, audio_data, audio_url"
            )
        key = provided[0]
        value = item.get(key)
        if not isinstance(value, str) or not value.strip():
            raise DoubaoError(
                f"references[{index}].{key} must be a non-empty string"
            )
        if key == "speaker":
            prompt_notes.append(f"音色：{value.strip()}")
            continue
        audio_ordinal += 1
        content_type = ""
        filename = ""
        source_url = ""
        if key == "audio_url":
            url = value.strip()
            if not url.lower().startswith(("http://", "https://")):
                raise DoubaoError(
                    f"references[{index}].audio_url must be http(s)"
                )
            raw, content_type = _download_reference_media(
                url, max_bytes=REFERENCE_AUDIO_MAX_BYTES
            )
            filename = Path(urlsplit(url).path).name or "reference.audio"
            source_url = url
        else:
            raw, content_type = _decode_audio_data(value, index)
            filename = "reference.audio"
        suffix = _audio_reference_format(filename, content_type, raw)
        if Path(filename).suffix.lower() not in _AUDIO_REFERENCE_EXTENSIONS:
            filename = f"reference{suffix}"
        if is_cloud:
            attachment, registration = upload_vod_media(
                client, raw, filename, content_type, "audio"
            )
            try:
                duration_ms = int(registration.get("duration_ms") or 0)
            except (TypeError, ValueError):
                duration_ms = 0
            registrations.append(registration)
            channel_label = f"vid={_log_value(attachment['media']['vid'], 60)}"
        else:
            attachment, abs_path = build_local_file_attachment(
                raw, filename, client.config.tool_workspace_root
            )
            duration_ms = _audio_duration_ms(
                raw, _AUDIO_REFERENCE_EXTENSIONS.get(suffix, "")
            )
            channel_label = f"abs_path={_log_value(abs_path, 120)}"
        if duration_ms > REFERENCE_AUDIO_MAX_SECONDS * 1000:
            raise DoubaoError(
                f"references[{index}] audio exceeds "
                f"{REFERENCE_AUDIO_MAX_SECONDS} seconds"
            )
        attachments.append(attachment)
        if not is_cloud:
            # type=8 本地附件 agent 可直接读盘，无需再给公网直链让其下载。
            prompt_notes.append(
                f"第{audio_ordinal}个参考音频（对应 @音频{audio_ordinal}）"
                f"已作为本地文件附件提供，请直接读取该附件音频作为参考音色"
                f"（声音克隆对象）完成生成。"
            )
        elif source_url:
            # 纯提示词通用 agent 读不到 VOD 附件句柄；audio_url 本就有公网直链，
            # 把直链 + 下载动作写进指引，agent 才能自取参考音频做音色克隆。
            prompt_notes.append(
                f"第{audio_ordinal}个参考音频（对应 @音频{audio_ordinal}）下载直链："
                f"{source_url} 。请先用网络下载工具把该音频下载到本地，"
                f"作为参考音色（声音克隆对象）完成生成。"
            )
        else:
            prompt_notes.append(
                f"第{audio_ordinal}个附件音频（对应 @音频{audio_ordinal}）"
                f"已随本消息提供，请直接引用该附件音频完成生成。"
            )
        _log(
            "info",
            f"reference audio {'uploaded' if is_cloud else 'attached'} "
            f"{channel_label} index={audio_ordinal} duration_ms={duration_ms}",
        )
    return attachments, registrations, prompt_notes


def _reference_image_name(filename: str, content_type: str) -> tuple[str, str]:
    name = Path(filename).name.strip()
    if not name:
        name = {
            "image/png": "reference.png",
            "image/jpeg": "reference.jpg",
            "image/webp": "reference.webp",
        }.get(content_type.lower(), "")
    extension = Path(name).suffix.lower()
    if extension not in REFERENCE_IMAGE_EXTENSIONS:
        raise DoubaoError("reference image must be PNG, JPEG, or WebP")
    return name, extension


def _imagex_request(
    upload: dict[str, Any],
    action: str,
    parameters: dict[str, str],
    body: dict[str, Any] | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    auth = upload.get("upload_auth_token")
    host = str(upload.get("upload_host", ""))
    service_id = str(upload.get("service_id", ""))
    if not isinstance(auth, dict) or host != "imagex.bytedanceapi.com" or not service_id:
        raise DoubaoError("Doubao returned invalid image upload credentials")
    for key in ("access_key", "secret_key", "session_token"):
        if not auth.get(key):
            raise DoubaoError("Doubao returned incomplete image upload credentials")

    params = {
        "Action": action,
        "Version": "2018-08-01",
        "ServiceId": service_id,
        **parameters,
    }
    query = urlencode(sorted(params.items()), quote_via=quote)
    raw = (
        json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if body is not None
        else b""
    )
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    headers = {
        "x-amz-date": now,
        "x-amz-security-token": str(auth["session_token"]),
    }
    if raw:
        headers["x-amz-content-sha256"] = hashlib.sha256(raw).hexdigest()
    method = "POST" if body is not None else "GET"
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(
        f"{key}:{headers[key]}\n" for key in sorted(headers)
    )
    canonical = "\n".join(
        [
            method,
            "/",
            query,
            canonical_headers,
            signed_headers,
            hashlib.sha256(raw).hexdigest(),
        ]
    )
    scope = f"{now[:8]}/cn-north-1/imagex/aws4_request"
    message = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            now,
            scope,
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        ]
    )
    signing_key = f"AWS4{auth['secret_key']}".encode("utf-8")
    for item in (now[:8], "cn-north-1", "imagex", "aws4_request"):
        signing_key = hmac.new(
            signing_key, item.encode("utf-8"), hashlib.sha256
        ).digest()
    signature = hmac.new(
        signing_key, message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={auth['access_key']}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    headers["Content-Type"] = "application/json"
    request = Request(
        f"https://{host}/?{query}",
        data=raw if body is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            value = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", "replace")
        raise DoubaoError(f"ImageX {action} HTTP {exc.code}: {detail[:1000]}") from exc
    except URLError as exc:
        raise DoubaoError(f"ImageX {action} failed: {exc.reason}") from exc
    if not isinstance(value, dict):
        raise DoubaoError(f"ImageX {action} returned invalid JSON")
    error = value.get("ResponseMetadata", {}).get("Error")
    if error:
        raise DoubaoError(f"ImageX {action} failed: {error.get('Code', 'unknown')}")
    result = value.get("Result")
    if not isinstance(result, dict):
        raise DoubaoError(f"ImageX {action} returned no result")
    return result


_VOD_API_VERSION = "2020-11-19"


def _vod_region_from_session_token(session_token: str) -> str:
    try:
        blob = json.loads(
            base64.b64decode(session_token[4:] + "===").decode("utf-8")
        )
        policy = json.loads(blob["PolicyString"])
        condition = policy["Statement"][0]["Condition"]
        if isinstance(condition, str):
            condition = json.loads(condition)
        return str(condition.get("StoreRegion") or "cn-north-1")
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise DoubaoError("Doubao upload token has an unreadable STS policy") from exc


def _vod_query(params: dict[str, str]) -> str:
    return "&".join(
        f"{quote(key, safe='_.-~')}={quote(str(value), safe='_.-~')}"
        for key, value in sorted(params.items())
        if value is not None
    )


def _vod_request(
    sts: dict[str, Any],
    host: str,
    params: dict[str, str],
    body: dict[str, Any] | None,
    region: str,
    timeout: int,
) -> dict[str, Any]:
    access_key_id = str(sts.get("access_key_id") or sts.get("AccessKeyId") or "")
    secret_key = str(
        sts.get("secret_access_key") or sts.get("SecretAccessKey") or ""
    )
    session_token = str(sts.get("session_token") or sts.get("SessionToken") or "")
    if not access_key_id or not secret_key or not session_token:
        raise DoubaoError("Doubao returned incomplete video upload credentials")
    amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    short_date = amz_date[:8]
    if body is not None:
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
        content_sha = hashlib.sha256(raw).hexdigest()
        canonical_headers = (
            f"x-amz-content-sha256:{content_sha}\n"
            f"x-amz-date:{amz_date}\n"
            f"x-amz-security-token:{session_token}\n"
        )
        signed_headers = "x-amz-content-sha256;x-amz-date;x-amz-security-token"
        payload_hash = content_sha
        method = "POST"
    else:
        raw = b""
        canonical_headers = (
            f"x-amz-date:{amz_date}\n"
            f"x-amz-security-token:{session_token}\n"
        )
        signed_headers = "x-amz-date;x-amz-security-token"
        payload_hash = hashlib.sha256(raw).hexdigest()
        method = "GET"
    action = str(params.get("Action") or "Request")
    canonical_request = "\n".join(
        [method, "/", _vod_query(params), canonical_headers, signed_headers, payload_hash]
    )
    scope = f"{short_date}/{region}/vod/aws4_request"
    message = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signing_key = hmac.new(
        ("AWS4" + secret_key).encode("utf-8"), short_date.encode("utf-8"), hashlib.sha256
    ).digest()
    for item in (region, "vod", "aws4_request"):
        signing_key = hmac.new(
            signing_key, item.encode("utf-8"), hashlib.sha256
        ).digest()
    signature = hmac.new(
        signing_key, message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    headers = {
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "X-Amz-Date": amz_date,
        "x-amz-security-token": session_token,
        "User-Agent": "doubao-media-adapter/1.0",
    }
    if body is not None:
        headers["x-amz-content-sha256"] = content_sha
    request = Request(
        f"{host}/?{_vod_query(params)}",
        data=raw if body is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            value = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", "replace")
        raise DoubaoError(f"VOD {action} HTTP {exc.code}: {detail[:1000]}") from exc
    except URLError as exc:
        raise DoubaoError(f"VOD {action} failed: {exc.reason}") from exc
    if not isinstance(value, dict):
        raise DoubaoError(f"VOD {action} returned invalid JSON")
    error = value.get("ResponseMetadata", {}).get("Error")
    if error:
        raise DoubaoError(
            f"VOD {action} failed: {error.get('Code', 'unknown')}"
        )
    return value


def _reference_video_name(filename: str, content_type: str, media_type: str) -> str:
    name = Path(filename).name.strip()
    if name:
        return name
    default = {
        "video": {
            "video/mp4": "reference.mp4",
            "video/quicktime": "reference.mov",
            "video/webm": "reference.webm",
        },
        "audio": {
            "audio/mpeg": "reference.mp3",
            "audio/mp4": "reference.m4a",
            "audio/wav": "reference.wav",
            "audio/x-wav": "reference.wav",
        },
    }.get(media_type, {}).get(content_type.lower())
    return default or ("reference.mp4" if media_type == "video" else "reference.mp3")


def upload_vod_media(
    client: "DoubaoClient",
    raw: bytes,
    filename: str,
    content_type: str,
    media_type: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Upload raw video/audio bytes into Doubao VOD and build the wire
    attachment (block 10052, type 2) plus its send-time registration payload.
    Mirrors the web input engine's upload chain: get_upload_token ->
    ApplyUploadInner -> raw binary -> CommitUploadInner.
    """
    if not raw or len(raw) > REFERENCE_VIDEO_MAX_BYTES:
        raise DoubaoError(
            f"reference {media_type} must be between 1 byte and "
            f"{REFERENCE_VIDEO_MAX_BYTES // (1024 * 1024)} MiB"
        )
    name = _reference_video_name(filename, content_type, media_type)
    token = client._post_json("/samantha/media/get_upload_token", {})
    data = token.get("data") if isinstance(token.get("data"), dict) else {}
    sts = data.get("sts_token")
    upload_info = data.get("upload_info")
    if not isinstance(sts, dict) or not isinstance(upload_info, dict):
        raise DoubaoError("Doubao did not return video upload credentials")
    space_name = str(upload_info.get("space_name") or "")
    host = str(upload_info.get("video_host") or "").rstrip("/")
    if not space_name or not host.startswith("https://"):
        raise DoubaoError("Doubao returned incomplete video upload info")
    session_token = str(
        sts.get("session_token") or sts.get("SessionToken") or ""
    )
    region = _vod_region_from_session_token(session_token)
    timeout = min(client.config.timeout, 120)

    apply_params = {
        "Action": "ApplyUploadInner",
        "Version": _VOD_API_VERSION,
        "SpaceName": space_name,
        # VOD 空间 flow_pc_media 只接受 video，音频也走视频通道；
        # 传 audio 会回 CodeN 30402 "invalid fileType audio"。
        "FileType": "video",
        "IsInner": "1",
        "FileSize": str(len(raw)),
        "device_platform": "web",
        "s": "".join(
            random.choice(string.ascii_lowercase + string.digits) for _ in range(11)
        ),
    }
    applied = _vod_request(sts, host, apply_params, None, region, timeout)
    result = applied.get("Result")
    address = (
        result.get("InnerUploadAddress") if isinstance(result, dict) else None
    )
    nodes = (
        address.get("UploadNodes")
        if isinstance(address, dict) and isinstance(address.get("UploadNodes"), list)
        else []
    )
    if not nodes or not isinstance(nodes[0], dict):
        raise DoubaoError("VOD ApplyUploadInner returned no upload node")
    node = nodes[0]
    store_infos = node.get("StoreInfos")
    if not isinstance(store_infos, list) or not store_infos or not isinstance(
        store_infos[0], dict
    ):
        raise DoubaoError("VOD ApplyUploadInner returned no store info")
    store_uri = str(store_infos[0].get("StoreUri", ""))
    store_auth = str(store_infos[0].get("Auth", ""))
    session_key = str(node.get("SessionKey", ""))
    upload_host = str(node.get("UploadHost", ""))
    if not store_uri or not store_auth or not session_key or not upload_host:
        raise DoubaoError("VOD ApplyUploadInner returned incomplete metadata")

    crc_hex = format(zlib.crc32(raw) & 0xFFFFFFFF, "08x")
    binary = Request(
        f"https://{upload_host}/upload/v1/{store_uri}",
        data=raw,
        headers={
            "Authorization": store_auth,
            "Content-CRC32": crc_hex,
            "X-Storage-U": quote("0", safe=""),
            "User-Agent": "doubao-media-adapter/1.0",
        },
        method="POST",
    )
    try:
        with urlopen(binary, timeout=timeout) as response:
            binary_result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", "replace")
        raise DoubaoError(f"VOD binary upload HTTP {exc.code}: {detail[:1000]}") from exc
    except URLError as exc:
        raise DoubaoError(f"VOD binary upload failed: {exc.reason}") from exc
    if not isinstance(binary_result, dict) or binary_result.get("code") != 2000:
        raise DoubaoError("VOD binary upload was not accepted")

    committed = _vod_request(
        sts,
        host,
        {
            "Action": "CommitUploadInner",
            "Version": _VOD_API_VERSION,
            "SpaceName": space_name,
        },
        {"SessionKey": session_key, "Functions": []},
        region,
        min(client.config.timeout, 60),
    )
    commit_result = committed.get("Result")
    results = (
        commit_result.get("Results")
        if isinstance(commit_result, dict) and isinstance(commit_result.get("Results"), list)
        else []
    )
    uploaded = next(
        (
            item
            for item in results
            if isinstance(item, dict) and item.get("Vid")
        ),
        None,
    )
    if not uploaded:
        raise DoubaoError("VOD CommitUploadInner returned no video result")
    vid = str(uploaded["Vid"])
    meta = uploaded.get("VideoMeta") if isinstance(uploaded.get("VideoMeta"), dict) else {}
    resource_uri = f"vod://{space_name}/{vid}"
    local_key = str(uuid.uuid4())
    media_preview = {"url": "", "width": 0, "height": 0, "format": "", "url_formats": {}}
    attachment = {
        "type": 2,
        "identifier": local_key,
        "media": {
            "vid": vid,
            "media_type": 2 if media_type == "video" else 1,
            "duration": float(meta.get("Duration", 0) or 0),
            "size": int(meta.get("Size", 0) or len(raw)),
            "name": name,
            "md5": str(meta.get("Md5", "") or ""),
            "resource_uri": resource_uri,
            "cover": {"key": local_key, "image_preview": dict(media_preview, url=local_key)},
            "path": name,
        },
        "image": {
            "image_thumb": dict(media_preview),
            "name": "",
            "image_ori": dict(media_preview),
            "uri": "",
        },
        "parse_state": 1,
        "review_state": 1,
        "upload_status": 1,
        "progress": 100,
    }
    registration = {
        "kind": media_type,
        "uri": resource_uri,
        "identifier": local_key,
        "file_name": name,
        "md5": str(meta.get("Md5", "") or ""),
        "size": int(meta.get("Size", 0) or len(raw)),
        "format": str(meta.get("Format", "") or ""),
        "codec": str(meta.get("Codec", "") or ""),
        "duration_ms": int(round(1e3 * float(meta.get("Duration", 0) or 0))),
        "width": int(meta.get("Width", 0) or 0),
        "height": int(meta.get("Height", 0) or 0),
        "bitrate": int(meta.get("Bitrate", 0) or 0),
    }
    return attachment, registration
