"""豆包工作网关（MVP）：对外提供 Ark 风格 API，内部做多账号调度与换号重试。

取代原 sub2api Go 网关对豆包工作账号的转发职责，也取代原适配器 HTTP API
（/v1/reference-images、/v1/probe、/v1/videos/play-info、/v1/auth-check、
Playground 均已废弃，访问返回 410）。

对外路由（/v1、/api/v3、/v3 前缀等价，也可不带前缀）：

  GET    /health                                 健康检查 + 账号池快照
  GET    /models                                 模型列表
  POST   /chat/completions                       OpenAI 兼容对话（JSON / SSE）
  POST   /images/generations  /images/edits      生图（Ark 参数：prompt/image/size）
  POST   /videos/generations                     同步生视频（Ark content[] 参数）
  POST   /audio/generations                      生音频（text_prompt/references）
  POST   /contents/generations/tasks             创建异步视频任务
  GET    /contents/generations/tasks/{id}        轮询任务
  DELETE /contents/generations/tasks/{id}        取消任务

鉴权：Authorization: Bearer <api key>。api key 与账号来自 gateway.json
（DOUBAO_GATEWAY_CONFIG），没写配置文件时退化为单账号 + DOUBAO_GATEWAY_KEYS /
DOUBAO_PROXY_TOKEN。本机（回环地址）访问不带 Authorization 时免鉴权，方便
Playground 与本地脚本直接调用；远程访问必须带 key。

换号策略沿用原网关口径：账号忙/超时/上游故障/账号未配置/端侧拒绝 都换下一个
账号重试，参数错误直接 400。请求头 X-Doubao-Execution-Environment 可按请求
指定执行环境（local / cloud），优先级高于账号级配置。
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import urlsplit
from urllib.request import Request

from .audio import (
    compose_audio_prompt,
    extract_audio_text_prompt,
    normalize_audio_config,
)
from .client import DoubaoClient
from .config import Config
from .constants import REFERENCE_IMAGE_MAX_BYTES
from .errors import (
    DoubaoAccountNotConfiguredError,
    DoubaoBusyError,
    DoubaoError,
    DoubaoMediaRefusalError,
    DoubaoTimeoutError,
    DoubaoUpstreamError,
)
from .interaction import EXECUTION_ENVIRONMENT_HEADER, normalize_execution_environment
from .logutil import _log, _log_value
from .protocol import resolve_auto_video_duration, split_chat_images, validate_video_reference_capability
from .reference_media import (
    resolve_audio_references,
    resolve_reference_media,
    urlopen,
)
from .transcode import finalize_video
from .util import _json_dumps

# 换号重试的异常集合：都是「换个账号就可能成功」的失败，不是调用方的错。
RETRYABLE_ERRORS = (
    DoubaoBusyError,
    DoubaoTimeoutError,
    DoubaoUpstreamError,
    DoubaoAccountNotConfiguredError,
    DoubaoMediaRefusalError,
)

# 模型目录（对外名 → 用途），供 GET /v1/models 与 Playground 下拉使用；
# gateway.json 的 models 节可按部署覆盖。适配器不校验模型名，只透传给豆包工作。
# 对话模型不在此列：它对应豆包工作聊天框底部的模型选择器，走 model_item_key，
# 由 gateway.json 的 chat_models 节配置（见 DEFAULT_CHAT_MODELS）。
DEFAULT_MODEL_CATALOG: dict[str, tuple[str, ...]] = {
    "image": ("seedream_5.0_pro", "seedream_5.5", "seedream_5.0_flash", "seedream_4.5"),
    "video": ("seedance_2.5", "seedance_2.0"),
    "audio": ("seed-audio-1.0",),
}
# 对话模型默认项：name 对外展示/选用；model_item_key 空串 = 账号默认模型。
DEFAULT_CHAT_MODELS: tuple[dict[str, str], ...] = ({"name": "默认模型", "model_item_key": ""},)
# 已废弃的适配器 API：命中即 410，提示改用网关路由（/ 与 /playground.html 现为 Playground 页面）。
DEPRECATED_PATHS = {
    "/reference-images": "参考图改由 image/images 字段传 URL 或 data: URL，网关自动上传",
    "/probe": "账号探活改用 GET /health",
    "/videos/play-info": "成片地址直接在 videos 响应的 content.video_url",
    "/auth-check": "本机访问免鉴权；远程访问带 Authorization: Bearer <api key>，鉴权失败直接返回 401",
    "/docs": "网关不再提供 Swagger",
    "/openapi.json": "网关不再提供 OpenAPI 文档",
}
PLAYGROUND_FILE = Path(__file__).resolve().parents[1] / "playground.html"
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

_VIDEO_RESOLUTIONS = {"480p": "480p", "720p": "720p", "1080p": "1080p",
                      "1k": "1k", "2k": "2k", "4k": "4k"}


# ---------------------------------------------------------------- 配置 ----


@dataclass
class AccountSpec:
    name: str
    runtime_dir: Path
    concurrency: int = 4
    # 账号级执行环境（local / cloud），空串表示不指定、保持模板原样。
    execution_environment: str = ""


@dataclass
class GatewaySettings:
    api_keys: frozenset[str] = frozenset()
    accounts: list[AccountSpec] = field(default_factory=list)
    # 对外模型名 → 豆包工作模型名；缺省原样透传。
    model_mapping: dict[str, str] = field(default_factory=dict)
    # 模型目录：kind → 模型名列表，缺省 DEFAULT_MODEL_CATALOG。
    model_catalog: dict[str, list[str]] = field(default_factory=dict)
    # 对话模型（聊天框底部选择器）：name + model_item_key(+ item_id / mode_id / reasoning_effort)。
    chat_models: list[dict[str, str]] = field(default_factory=lambda: [dict(item) for item in DEFAULT_CHAT_MODELS])


def load_settings(root: Path, env: Mapping[str, str] | None = None) -> GatewaySettings:
    env = os.environ if env is None else env
    keys = {value.strip() for value in env.get("DOUBAO_GATEWAY_KEYS", "").split(",") if value.strip()}
    token = env.get("DOUBAO_PROXY_TOKEN", "").strip()
    if token:
        keys.add(token)
    path_value = env.get("DOUBAO_GATEWAY_CONFIG", "").strip()
    path = Path(path_value) if path_value else root / "gateway.json"
    accounts: list[AccountSpec] = []
    mapping: dict[str, str] = {}
    catalog: dict[str, list[str]] = {}
    if path.is_file():
        document = json.loads(path.read_text(encoding="utf-8"))
        keys.update(str(key).strip() for key in document.get("api_keys", []) if str(key).strip())
        mapping = {str(k): str(v) for k, v in (document.get("model_mapping") or {}).items()}
        raw_catalog = document.get("models") or {}
        if not isinstance(raw_catalog, dict):
            raise DoubaoError("gateway.json models must be an object keyed by image/video/audio/chat")
        for kind, names in raw_catalog.items():
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                raise DoubaoError(f"gateway.json models.{kind} must be an array of model names")
            catalog[str(kind)] = [name.strip() for name in names if name.strip()]
        chat_models = _load_chat_models(document.get("chat_models"))
        for row in document.get("accounts") or []:
            if not isinstance(row, dict) or not row.get("name") or not row.get("runtime_dir"):
                raise DoubaoError("gateway.json accounts[] requires name and runtime_dir")
            runtime_dir = Path(str(row["runtime_dir"])).expanduser()
            if not runtime_dir.is_absolute():
                runtime_dir = path.parent / runtime_dir
            concurrency = int(row.get("concurrency", 4))
            if not 1 <= concurrency <= 50:
                raise DoubaoError(f"account {row['name']} concurrency must be 1-50")
            accounts.append(AccountSpec(
                name=str(row["name"]), runtime_dir=runtime_dir.resolve(), concurrency=concurrency,
                execution_environment=normalize_execution_environment(str(row.get("execution_environment", ""))),
            ))
    else:
        chat_models = [dict(item) for item in DEFAULT_CHAT_MODELS]
    if not accounts:
        # 没有配置文件：沿用单账号模式（DOUBAO_RUNTIME_DIR 或 <root>/runtime）。
        configured = env.get("DOUBAO_RUNTIME_DIR", "").strip()
        runtime_dir = Path(configured).expanduser() if configured else root / "runtime"
        accounts.append(AccountSpec(name="default", runtime_dir=runtime_dir.resolve(),
                                    concurrency=int(env.get("DOUBAO_MAX_CONCURRENCY", "4") or 4)))
    return GatewaySettings(api_keys=frozenset(keys), accounts=accounts, model_mapping=mapping,
                           model_catalog=catalog, chat_models=chat_models)


def _load_chat_models(raw: Any) -> list[dict[str, str]]:
    """解析 gateway.json 的 chat_models：[{name, model_item_key, item_id?, mode_id?, reasoning_effort?}]。"""
    if raw is None:
        return [dict(item) for item in DEFAULT_CHAT_MODELS]
    if not isinstance(raw, list):
        raise DoubaoError("gateway.json chat_models must be an array")
    models: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            raise DoubaoError("gateway.json chat_models[] requires name")
        models.append({
            "name": str(item["name"]).strip(),
            "model_item_key": str(item.get("model_item_key") or "").strip(),
            "item_id": str(item.get("item_id") or "").strip(),
            "mode_id": str(item.get("mode_id") or "").strip(),
            "reasoning_effort": str(item.get("reasoning_effort") or "").strip(),
        })
    return models or [dict(item) for item in DEFAULT_CHAT_MODELS]


_RUNTIME_FILES = (
    ("DOUBAO_COOKIE_FILE", "cookie.txt"),
    ("DOUBAO_HEADERS_FILE", "headers.json"),
    ("DOUBAO_BODY_TEMPLATE", "request-body.json"),
    ("DOUBAO_BDMS_PROFILE_FILE", "bdms-profile.json"),
    ("DOUBAO_TOOL_DEVICE_ID_FILE", "device-id.txt"),
)


def account_env(spec: AccountSpec, base_env: Mapping[str, str]) -> dict[str, str]:
    """按账号运行时目录生成独立 env：运行时文件、并发、查询串互不串扰。"""
    runtime_dir = spec.runtime_dir
    env = dict(base_env)
    env.update({
        "DOUBAO_RUNTIME_DIR": str(runtime_dir),
        "DOUBAO_CAPTURE_DIR": str(runtime_dir),
        "DOUBAO_QUERY": "",  # 强制读该账号的 query.txt，不继承其他账号的查询串
        "DOUBAO_MAX_CONCURRENCY": str(spec.concurrency),
    })
    env.pop("DOUBAO_MS_TOKEN_FILE", None)
    for key, filename in _RUNTIME_FILES:
        target = runtime_dir / filename
        if not target.is_file():
            raise DoubaoError(f"account {spec.name} missing runtime file: {target}")
        env[key] = str(target)
    if (runtime_dir / "ms-token.txt").is_file():
        env["DOUBAO_MS_TOKEN_FILE"] = str(runtime_dir / "ms-token.txt")
    return env


def build_account(spec: AccountSpec, base_env: Mapping[str, str]) -> "GatewayAccount":
    config = Config.from_env(env=account_env(spec, base_env))
    client = DoubaoClient(config)
    return GatewayAccount(spec.name, client, spec.concurrency, spec.execution_environment)


# ------------------------------------------------------------ 账号池 ----


class GatewayAccount:
    def __init__(self, name: str, client: Any, concurrency: int, execution_environment: str = "") -> None:
        self.name = name
        self.client = client
        self.concurrency = concurrency
        self.execution_environment = execution_environment
        self.inflight = 0
        self._lock = threading.Lock()

    def acquire(self) -> bool:
        with self._lock:
            if self.inflight >= self.concurrency:
                return False
            self.inflight += 1
            return True

    def release(self) -> None:
        with self._lock:
            self.inflight = max(0, self.inflight - 1)


class AccountPool:
    """多账号调度：优先选空闲槽位多（inflight 最小）的账号，失败换下一个。"""

    def __init__(self, accounts: list[GatewayAccount]) -> None:
        self.accounts = accounts
        self._lock = threading.Lock()
        self._cursor = 0

    def ordered(self) -> list[GatewayAccount]:
        """有空闲槽位的账号排前面；轮询保证空闲账号之间均匀分配。"""
        with self._lock:
            start = self._cursor % len(self.accounts)
            self._cursor += 1
        rotated = self.accounts[start:] + self.accounts[:start]
        return sorted(rotated, key=lambda account: account.inflight)

    def run(self, work: Callable[[GatewayAccount], Any], wait_s: float = 0.0) -> Any:
        """wait_s > 0 时，所有账号都忙先排队等待（每 0.5s 探测一次），超时才报忙。"""
        errors: list[tuple[str, Exception]] = []
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            for account in self.ordered():
                if not account.acquire():
                    continue
                try:
                    return work(account)
                except RETRYABLE_ERRORS as exc:
                    errors.append((account.name, exc))
                    _log("warn", f"gateway account={account.name} retryable "
                                 f"{type(exc).__name__}: {_log_value(str(exc), 300)}")
                finally:
                    account.release()
            if time.monotonic() >= deadline:
                break
            time.sleep(2.0 if errors else 0.5)   # 上游报错/限流时放慢重试节奏
        if errors:
            raise errors[-1][1]
        raise DoubaoBusyError("all Doubao accounts are busy")

    def snapshot(self) -> list[dict[str, Any]]:
        return [{"name": account.name, "inflight": account.inflight,
                 "concurrency": account.concurrency} for account in self.accounts]


def build_pool(settings: GatewaySettings, base_env: Mapping[str, str]) -> AccountPool:
    return AccountPool([build_account(spec, base_env) for spec in settings.accounts])


# ------------------------------------------------------ Ark 请求翻译 ----


@dataclass
class MediaPlan:
    kind: str                     # image | video | audio
    prompt: str
    options: dict[str, Any]       # 传给 DoubaoClient.generate 的选项
    reference_urls: list[str] = field(default_factory=list)       # 需网关下载并上传的参考图
    reference_media: list[dict[str, Any]] = field(default_factory=list)  # 视频/音频附件（含 asset://）
    response_format: str = ""
    model: str = ""


def _image_url(value: Any) -> str:
    """兼容 Ark 的 {image_url:{url}} / {image_url:"..."} / {url} / 纯字符串。"""
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, dict):
        raise DoubaoError("image must be a URL/Base64 string or an object")
    inner = value.get("image_url", value.get("url"))
    if isinstance(inner, dict):
        inner = inner.get("url")
    if not isinstance(inner, str) or not inner.strip():
        raise DoubaoError("reference image URL is empty")
    return inner.strip()


def _append_image_sources(plan: MediaPlan, body: Mapping[str, Any], video: bool) -> None:
    sources: list[tuple[str, str]] = []  # (url, role)
    for name in ("image", "images"):
        value = body.get(name)
        if value is None:
            continue
        items = value if isinstance(value, list) else [value]
        for index, item in enumerate(items):
            role = ""
            if isinstance(item, dict):
                role = str(item.get("role") or "").strip()
            if not role and name == "image" and index == 0:
                role = "first_frame"
            sources.append((_image_url(item), role))
    if not sources:
        return
    for url, role in sources:
        if url.startswith("asset://") and video:
            # asset:// 由适配器持有 Ark 凭据自行解析上传。
            plan.reference_media.append({"media_type": "image", "role": role, "url": url})
            continue
        if url.startswith("asset://"):
            raise DoubaoError("asset:// references are only supported for video generation")
        plan.reference_urls.append(url)
    if video:
        lines = []
        for index, (url, role) in enumerate(sources, start=1):
            what = {"first_frame": "视频首帧（起始画面）", "last_frame": "视频尾帧（结束画面）"}.get(role, "视频视觉参考")
            lines.append(f"第{index}张附件图片作为{what}，保持主体外观和场景特征。")
        plan.prompt += "\n" + "\n".join(lines)
        plan.prompt += "\n请结合文字描述和以上全部附件图片使用图生视频，严格遵守各图用途，生成连贯的运动和过渡。"
    else:
        plan.prompt += "\n必须基于附件参考图片进行图片编辑。"


def _size_to_options(size: str) -> tuple[str, str] | None:
    """Ark size（1024x1024 / 2K）→ (ratio, resolution)；无法识别返回 None。"""
    text = size.strip().lower()
    if text in {"1k", "1.5k", "2k", "4k"}:
        return "", text
    parts = text.split("x")
    if len(parts) != 2:
        return None
    try:
        width, height = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if width <= 0 or height <= 0:
        return None
    a, b = width, height
    while b:
        a, b = b, a % b
    longest = max(width, height)
    resolution = "2k" if longest >= 2048 else "1.5k" if longest >= 1536 else "1k"
    return f"{width // a}:{height // a}", resolution


def translate_image(body: Mapping[str, Any]) -> MediaPlan:
    prompt = str(body.get("prompt") or "").strip()
    plan = MediaPlan(kind="image", prompt=prompt, options={},
                     response_format=str(body.get("response_format") or "").strip(),
                     model=str(body.get("model") or "").strip())
    for key in ("model", "style", "ratio", "resolution"):
        if key in body:
            plan.options[key] = body[key]
    if "watermark" in body:
        if not isinstance(body["watermark"], bool):
            raise DoubaoError("watermark must be a boolean")
        plan.options["watermark"] = body["watermark"]
    if isinstance(body.get("size"), str) and body["size"].strip():
        parsed = _size_to_options(body["size"])
        if parsed:
            ratio, resolution = parsed
            if ratio:
                plan.options["ratio"] = ratio
            plan.options["resolution"] = resolution
            plan.prompt += f"\n目标图片尺寸为 {body['size'].strip()}。"
    _append_image_sources(plan, body, video=False)
    if not plan.prompt.strip():
        raise DoubaoError("prompt is required")
    return plan


def translate_video(body: Mapping[str, Any]) -> MediaPlan:
    prompt = str(body.get("prompt") or "").strip()
    plan = MediaPlan(kind="video", prompt=prompt, options={},
                     model=str(body.get("model") or "").strip())
    for key in ("model", "ratio", "resolution", "duration", "camera_movement", "output_format"):
        if key in body:
            plan.options[key] = body[key]
    instructions: list[str] = []
    content = body.get("content")
    if content is not None:
        if not isinstance(content, list):
            raise DoubaoError("content must be an array")
        texts: list[str] = []
        content_images: list[Any] = []
        for item in content:
            if not isinstance(item, dict):
                raise DoubaoError("content items must be objects")
            kind = str(item.get("type") or "")
            if kind == "text":
                if str(item.get("text") or "").strip():
                    texts.append(str(item["text"]).strip())
            elif kind in {"image_url", "input_image"}:
                content_images.append(item)
            elif kind in {"video_url", "audio_url"}:
                url = str(item.get(kind, {}).get("url") if isinstance(item.get(kind), dict) else item.get(kind) or "").strip()
                if not url:
                    raise DoubaoError(f"{kind} url is empty")
                media_type = kind[:-4]
                role = str(item.get("role") or "").strip() or f"reference_{media_type}"
                noun = "视频" if media_type == "video" else "音频"
                ordinal = 1 + sum(1 for m in plan.reference_media if m["media_type"] == media_type)
                plan.reference_media.append({"media_type": media_type, "role": role, "url": url})
                instructions.append(f"第{ordinal}个附件{noun}已作为附件随本消息提供，请直接使用该附件{noun}完成生成。")
            else:
                raise DoubaoError(f"unsupported content type: {kind or 'unknown'}")
        if texts:
            prompt = "\n".join(texts) if not prompt else prompt + "\n" + "\n".join(texts)
            plan.prompt = prompt
        if content_images:
            _append_image_sources(plan, {"images": content_images}, video=True)
    if "image" in body or "images" in body:
        _append_image_sources(plan, body, video=True)
    if not plan.prompt.strip():
        raise DoubaoError("prompt or content text is required")
    if "reference_images" in body:
        if not isinstance(body["reference_images"], list):
            raise DoubaoError("reference_images must be an array")
        plan.options["reference_images"] = body["reference_images"]
    resolution = str(plan.options.get("resolution") or "720p").strip().lower()
    if resolution not in _VIDEO_RESOLUTIONS:
        raise DoubaoError(f"resolution must be one of {', '.join(_VIDEO_RESOLUTIONS)}")
    plan.options["resolution"] = resolution
    duration = plan.options.get("duration", 5)
    if isinstance(duration, bool) or not isinstance(duration, int):
        raise DoubaoError("duration must be an integer")
    if duration == -1:
        plan.options.pop("duration", None)
        plan.options["duration_match_reference"] = True
    else:
        minimum, maximum = _video_duration_bounds(plan.model, bool(plan.reference_media))
        if duration < minimum or duration > maximum:
            route = "media_to_video" if plan.reference_media else "image_to_video" if plan.reference_urls else "text_to_video"
            raise DoubaoError(f"{route} duration must be between {minimum} and {maximum} seconds; duration is not downgraded")
        plan.options["duration"] = duration
    if "frames" in body:
        raise DoubaoError("frames has no Doubao Work equivalent; specify duration in seconds")
    if str(plan.options.get("ratio") or "") == "adaptive":
        plan.options.pop("ratio", None)
    if body.get("camera_fixed"):
        plan.options["camera_movement"] = "固定镜头，不移动摄像机"
    if "generate_audio" in body:
        if not isinstance(body["generate_audio"], bool):
            raise DoubaoError("generate_audio must be a boolean")
        plan.options["generate_audio"] = body["generate_audio"]
        if body["generate_audio"]:
            plan.prompt += "\n请生成与画面同步的声音和音效。"
    if body.get("return_last_frame") is True:
        plan.options["return_last_frame"] = True
    plan.options["watermark"] = _watermark(body)
    if instructions:
        plan.prompt += "\n" + "\n".join(instructions)
    return plan


def translate_audio(body: Mapping[str, Any]) -> MediaPlan:
    prompt = ""
    for key in ("text_prompt", "prompt", "input"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            prompt = value
            break
    plan = MediaPlan(kind="audio", prompt=prompt, options={},
                     model=str(body.get("model") or "").strip())
    if plan.model:
        plan.options["model"] = plan.model
    if "duration" in body:
        plan.options["duration"] = body["duration"]
    if body.get("references") is not None:
        plan.options["references"] = body["references"]
    if body.get("audio_config") is not None:
        plan.options["audio_config"] = body["audio_config"]
    if not prompt.strip():
        raise DoubaoError("text_prompt is required")
    return plan


def _video_duration_bounds(model: str, has_media: bool) -> tuple[int, int]:
    """与适配器 validate_video_capability 同口径：文生/图生 5 秒起，多模态 4 秒起；
    seedance 2.0 系列最多 15 秒，其余最多 30 秒。"""
    minimum = 4 if has_media else 5
    normalized = str(model or "").lower().replace("-", ".").replace("_", ".")
    maximum = 15 if "seedance" in normalized and "2.0" in normalized else 30
    return minimum, maximum


def _watermark(body: Mapping[str, Any]) -> bool:
    if "watermark" not in body:
        return False
    if not isinstance(body["watermark"], bool):
        raise DoubaoError("watermark must be a boolean")
    return body["watermark"]


def _image_type(data: bytes) -> tuple[str, str]:
    """按魔数识别图片类型，返回 (content_type, 扩展名)。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    raise DoubaoError("reference image must be PNG, JPEG, or WebP")


def fetch_reference_image(source: str, timeout: float = 60.0) -> tuple[bytes, str, str]:
    """取回参考图：data: URL / 裸 base64 / http(s)。返回 (bytes, content_type, filename)。"""
    if source.startswith("data:"):
        header, _, payload = source.partition(",")
        if ";base64" not in header:
            raise DoubaoError("reference image data URL must be base64")
        try:
            data = base64.b64decode(payload.strip())
        except (ValueError, binascii.Error) as exc:
            raise DoubaoError("invalid reference image base64") from exc
    elif "://" in source:
        if not source.lower().startswith(("http://", "https://")):
            raise DoubaoError("reference image URL must be http(s)")
        request = Request(source, headers={"Accept": "image/*"})
        try:
            with urlopen(request, timeout=timeout) as response:
                data = response.read(REFERENCE_IMAGE_MAX_BYTES + 1)
        except Exception as exc:  # URLError / HTTPError 等
            raise DoubaoUpstreamError(f"download reference image failed: {exc}", code="reference_image_unavailable") from exc
    else:
        try:
            data = base64.b64decode(source.strip(), validate=False)
        except (ValueError, binascii.Error) as exc:
            raise DoubaoError("invalid reference image base64") from exc
    if not data:
        raise DoubaoError("reference image is empty")
    if len(data) > REFERENCE_IMAGE_MAX_BYTES:
        raise DoubaoError("reference image exceeds 20 MiB")
    content_type, extension = _image_type(data)
    return data, content_type, "reference" + extension


def upload_references(account: GatewayAccount, plan: MediaPlan) -> None:
    """把 Ark 请求里的参考图下载后上传为豆包附件，并入 reference_images。"""
    if not plan.reference_urls:
        return
    attachments = list(plan.options.get("reference_images") or [])
    for source in plan.reference_urls:
        data, content_type, filename = fetch_reference_image(source)
        attachments.append(account.client.upload_reference_image(data, filename, content_type))
    plan.options["reference_images"] = attachments


def upload_chat_images(account: GatewayAccount, image_urls: list[str]) -> list[dict[str, Any]] | None:
    """对话附图：下载 / 解码后上传为豆包附件，供 chat 请求以 10052 附件块携带。"""
    if not image_urls:
        return None
    attachments: list[dict[str, Any]] = []
    for source in image_urls:
        data, content_type, filename = fetch_reference_image(source)
        attachments.append(account.client.upload_reference_image(data, filename, content_type))
    return attachments


# -------------------------------------------------------- 生成执行 ----


def run_plan(account: GatewayAccount, plan: MediaPlan, execution_environment: str = "") -> dict[str, Any]:
    """执行生成；execution_environment 为请求级执行环境，空串时回落账号级配置。"""
    environment = execution_environment or account.execution_environment
    options = dict(plan.options)
    if environment:
        options["execution_environment"] = environment
    if plan.kind == "video":
        reference_media = plan.reference_media or None
        validate_video_reference_capability(
            options.get("model"), reference_media, options.get("reference_images")
        )
        registrations: list[dict[str, Any]] = []
        if reference_media:
            resolved, registrations = resolve_reference_media(
                account.client, reference_media, environment
            )
            if resolved:
                options["reference_images"] = list(options.get("reference_images") or []) + resolved
            if registrations:
                options["_reference_registrations"] = registrations
        resolve_auto_video_duration(options, registrations, bool(options.pop("duration_match_reference", False)))
        if plan.reference_urls:            # content / image 字段里的参考图：与生图一样先上传为附件
            upload_references(account, plan)
            options["reference_images"] = list(options.get("reference_images") or []) + \
                list(plan.options.get("reference_images") or [])
        result = account.client.generate("video", plan.prompt, options)
        finalize_video(account.client.config, options, result)
        return result
    if plan.kind == "audio":
        body = dict(options)
        config_hints = normalize_audio_config(body.pop("audio_config", None))
        attachments, registrations, notes = resolve_audio_references(
            account.client, body.pop("references", None), environment
        )
        if attachments:
            body["reference_images"] = attachments
            body["_reference_registrations"] = registrations
        prompt = compose_audio_prompt(plan.prompt, notes, config_hints)
        return account.client.generate("audio", prompt, body)
    # 参考图先上传并入 plan.options，再拷贝给本次生成。
    upload_references(account, plan)
    result = account.client.generate("image", plan.prompt, dict(plan.options))
    _require_success("image", result)
    return result


def _require_success(kind: str, result: Mapping[str, Any]) -> None:
    if result.get("status") != "succeeded":
        detail = _first_error(result.get("errors"))
        raise DoubaoUpstreamError(f"Doubao {kind} generation failed with status {result.get('status')!r}"
                                  + (f": {detail}" if detail else ""), code="generation_failed")
    key = "video_urls" if kind == "video" else "media_urls"
    if not result.get(key):
        raise DoubaoUpstreamError(f"Doubao {kind} generation returned no media output", code="no_media_output")


def _first_error(errors: Any) -> str:
    if not isinstance(errors, list):
        return ""
    for item in errors:
        if isinstance(item, dict):
            code, message = str(item.get("code") or ""), str(item.get("message") or "")
            if code or message:
                return f"{code}: {message}".strip(": ")
    return ""


def _b64_image(url: str) -> str:
    request = Request(url)
    with urlopen(request, timeout=120) as response:
        return base64.b64encode(response.read()).decode("ascii")


def image_response(result: Mapping[str, Any], model: str, response_format: str) -> dict[str, Any]:
    urls = [str(url) for url in result.get("media_urls") or []]
    data: list[dict[str, str]] = []
    for url in urls:
        if response_format == "b64_json":
            try:
                data.append({"b64_json": _b64_image(url)})
                continue
            except Exception as exc:  # 下载失败退回 URL，不让整单失败
                _log("warn", f"gateway b64_json download failed: {_log_value(str(exc), 200)}")
        data.append({"url": url})
    return {
        "created": int(time.time()),
        "data": data,
        "model": model,
        "usage": {"generated_images": len(data), "output_tokens": len(data), "total_tokens": len(data)},
        "doubao_work": _extras(result, ("status", "local_files", "upstream_work_model", "upstream_points")),
    }


def video_response(result: Mapping[str, Any], model: str) -> dict[str, Any]:
    videos = [str(url) for url in result.get("video_urls") or []]
    content: dict[str, Any] = {"video_url": videos[0] if videos else ""}
    if result.get("last_frame_url"):
        content["last_frame_url"] = result["last_frame_url"]
    now = int(time.time())
    meta = result.get("video_meta") if isinstance(result.get("video_meta"), dict) else {}
    response: dict[str, Any] = {
        "id": str(result.get("task_id") or "cgt-dbw-" + uuid.uuid4().hex),
        "model": model,
        "status": result.get("status") or "succeeded",
        "created_at": now,
        "updated_at": now,
        "content": content,
        "usage": {"completion_tokens": 0, "execution_duration": int(meta.get("duration") or 0)},
    }
    if meta:
        response["video_meta"] = meta
    response["doubao_work"] = _extras(result, ("status", "local_files", "upstream_work_model", "upstream_points",
                                               "execution_environment"))
    return response


def audio_response(result: Mapping[str, Any], model: str) -> dict[str, Any]:
    urls = [str(url) for url in result.get("audio_urls") or result.get("media_urls") or []]
    return {
        "created": int(time.time()),
        "data": [{"url": url} for url in urls],
        "model": model,
        "usage": {"output_tokens": 0, "total_tokens": 0},
        "doubao_work": _extras(result, ("status", "local_files", "upstream_work_model", "upstream_points")),
    }


def _extras(result: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: result[key] for key in keys if key in result}


def map_model(settings: GatewaySettings, model: str) -> str:
    model = str(model or "").strip()
    return settings.model_mapping.get(model, model)


# ------------------------------------------------------ 异步视频任务 ----


class VideoTaskStore:
    """进程内异步视频任务（MVP：不落盘，重启即丢）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._cancel: set[str] = set()

    def create(self, plan: MediaPlan, model: str) -> dict[str, Any]:
        task_id = "cgt-dbw-" + uuid.uuid4().hex
        now = int(time.time())
        task: dict[str, Any] = {
            "id": task_id, "model": model, "status": "queued",
            "created_at": now, "updated_at": now, "prompt": plan.prompt[:2000],
        }
        for key in ("duration", "resolution", "ratio"):
            if key in plan.options:
                task[key] = plan.options[key]
        with self._lock:
            self._tasks[task_id] = task
        return dict(task)

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return dict(task) if task else None

    def cancel(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            if task["status"] in {"queued", "running"}:
                self._cancel.add(task_id)
                if task["status"] == "queued":
                    task.update(status="canceled", updated_at=int(time.time()))
            return dict(task)

    def execute(self, task_id: str, work: Callable[[], Any], on_success: Callable[[Any], dict[str, Any]]) -> None:
        def runner() -> None:
            with self._lock:
                task = self._tasks[task_id]
                if task_id in self._cancel or task["status"] != "queued":
                    return
                task.update(status="running", started_at=int(time.time()), updated_at=int(time.time()))
            try:
                body = work()
                result = on_success(body)
                status, error = "succeeded", None
            except RETRYABLE_ERRORS + (DoubaoError, ValueError) as exc:
                result, status = None, "failed"
                error = {"code": _error_code(exc), "message": _log_value(str(exc), 1000)}
            except Exception as exc:  # 不把 traceback 暴露给调用方
                traceback.print_exc()
                result, status = None, "failed"
                error = {"code": "InternalError", "message": f"internal error: {type(exc).__name__}"}
            with self._lock:
                task = self._tasks[task_id]
                task.update(status=status, updated_at=int(time.time()))
                if status == "succeeded":
                    task["content"] = result["content"]
                    for key in ("video_meta", "doubao_work"):
                        if key in result:
                            task[key] = result[key]
                else:
                    task["error"] = error
                self._cancel.discard(task_id)

        threading.Thread(target=runner, name=f"video-task-{task_id[-8:]}", daemon=True).start()


# ---------------------------------------------------------- HTTP 层 ----


def _error_status(exc: Exception) -> tuple[int, str]:
    """异常 → (HTTP 状态, Ark 错误码)。"""
    if isinstance(exc, DoubaoBusyError):
        return 429, "account_busy"
    if isinstance(exc, DoubaoTimeoutError):
        return 504, "upstream_timeout"
    if isinstance(exc, DoubaoAccountNotConfiguredError):
        return 503, "account_not_configured"
    if isinstance(exc, DoubaoUpstreamError):
        return 502, str(getattr(exc, "code", "") or "upstream_error")
    if isinstance(exc, DoubaoMediaRefusalError):
        return 400, "media_refusal"
    if isinstance(exc, (DoubaoError, ValueError, json.JSONDecodeError)):
        return 400, "InvalidParameterError"
    return 500, "InternalError"


def _error_code(exc: Exception) -> str:
    return _error_status(exc)[1]


def _chat_completion(model: str, content: str, response_id: str, created: int) -> dict[str, Any]:
    return {
        "id": response_id, "object": "chat.completion", "created": created, "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _chat_chunk(model: str, response_id: str, created: int, delta: dict[str, Any],
                finish_reason: str | None = None) -> dict[str, Any]:
    return {
        "id": response_id, "object": "chat.completion.chunk", "created": created, "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _normalize_chat_roles(messages: list[Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(messages):
        if not isinstance(item, dict):
            raise DoubaoError(f"messages[{index}] must be an object")
        role = str(item.get("role") or "").strip().lower()
        if role == "developer":
            role = "system"
        normalized.append({**item, "role": role})
    return normalized


CHAT_QUEUE_WAIT_S = 120.0   # 非流式对话等空闲账号的最长时间（秒）


class GatewayRuntime:
    def __init__(self, settings: GatewaySettings, pool: AccountPool) -> None:
        self.settings = settings
        self.pool = pool
        self.tasks = VideoTaskStore()

    def models(self) -> list[dict[str, Any]]:
        """模型列表：按用途（chat/image/video/audio）分组，目录可在 gateway.json 的 models 节覆盖。"""
        catalog = {kind: list(names) for kind, names in DEFAULT_MODEL_CATALOG.items()}
        for kind, names in self.settings.model_catalog.items():
            merged = list(catalog.get(kind, []))
            merged.extend(name for name in names if name not in merged)
            catalog[kind] = merged
        # model_mapping 的对外名也列出来，便于调用方直接选用。
        for public, target in self.settings.model_mapping.items():
            kind = next((k for k, names in catalog.items() if target in names), "chat")
            if public not in catalog[kind]:
                catalog[kind].append(public)
        media = [{"id": name, "object": "model", "owned_by": "doubao-work", "kind": kind}
                 for kind, names in catalog.items() for name in names]
        chat = [{"id": item["name"], "object": "model", "owned_by": "doubao-work", "kind": "chat",
                 "model_item_key": item["model_item_key"],
                 **{k: v for k in ("item_id", "mode_id", "reasoning_effort") if (v := item.get(k))}}
                for item in self.settings.chat_models]
        for public in self.settings.model_mapping:
            if public not in {item["id"] for item in chat} and public in catalog.get("chat", []):
                chat.append({"id": public, "object": "model", "owned_by": "doubao-work", "kind": "chat",
                             "model_item_key": self.settings.model_mapping[public]})
        return chat + media

    def chat_model_selection(self, body: Mapping[str, Any]) -> tuple[str, str, str, str]:
        """解析对话请求的模型选择 → (model_item_key, mode_id, reasoning_effort, item_id)。

        优先级：请求体 model_config.model_item_key / 顶层 model_item_key >
        model 命中 chat_models 的 name > 空串（账号默认）。
        """
        config = body.get("model_config") if isinstance(body.get("model_config"), dict) else {}
        key = str(config.get("model_item_key") or body.get("model_item_key") or "").strip()
        mode = str(config.get("mode_id") or body.get("mode_id") or "").strip()
        effort = str(config.get("reasoning_effort") or body.get("reasoning_effort") or "").strip()
        item_id = str(config.get("item_id") or body.get("item_id") or "").strip()
        model = str(body.get("model") or "").strip()
        matched = next((item for item in self.settings.chat_models if item["name"] == model), None)
        if matched is None and model:
            matched = next((item for item in self.settings.chat_models if item["model_item_key"] == model), None)
        if matched:
            key = key or matched["model_item_key"]
            mode = mode or matched.get("mode_id", "")
            effort = effort or matched.get("reasoning_effort", "")
            item_id = item_id or matched.get("item_id", "")
        return key, mode, effort, item_id

    def chat(self, body: Mapping[str, Any], execution_environment: str = "") -> Any:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise DoubaoError("messages must be a non-empty array")
        stream = body.get("stream", False)
        if not isinstance(stream, bool):
            raise DoubaoError("stream must be a boolean")
        messages = _normalize_chat_roles(messages)
        text_messages, image_urls = split_chat_images(messages)
        model = map_model(self.settings, str(body.get("model") or "doubao-work"))
        environment = execution_environment
        key, mode, effort, item_id = self.chat_model_selection(body)

        def work(account: GatewayAccount) -> str:
            images = upload_chat_images(account, image_urls)
            return account.client.chat(text_messages, environment or account.execution_environment,
                                       key, mode, effort, item_id, images)

        # 对话（含复刻工作台的视觉解析）并发常高于账号并发：忙时排队 2 分钟而不是立刻 429。
        return self.pool.run(work, wait_s=CHAT_QUEUE_WAIT_S)

    def chat_stream_account(self) -> GatewayAccount:
        """流式对话只选一次账号：选不到空闲账号时报忙。"""
        for account in self.pool.ordered():
            if account.acquire():
                return account
        raise DoubaoBusyError("all Doubao accounts are busy")

    def media(self, kind: str, body: Mapping[str, Any], execution_environment: str = "") -> dict[str, Any]:
        plan = {"image": translate_image, "video": translate_video, "audio": translate_audio}[kind](body)
        plan.model = map_model(self.settings, plan.model)
        if plan.model:
            plan.options["model"] = plan.model

        def work(account: GatewayAccount) -> dict[str, Any]:
            return run_plan(account, plan, execution_environment)

        result = self.pool.run(work)
        if kind == "video":
            return video_response(result, plan.model or "seedance_2.5")
        if kind == "audio":
            return audio_response(result, plan.model or "seed-audio-1.0")
        return image_response(result, plan.model or "doubao-work", plan.response_format)

    def create_video_task(self, body: Mapping[str, Any], execution_environment: str = "") -> dict[str, Any]:
        plan = translate_video(body)
        plan.model = map_model(self.settings, plan.model)
        if plan.model:
            plan.options["model"] = plan.model
        task = self.tasks.create(plan, plan.model or "seedance_2.5")

        def work() -> dict[str, Any]:
            return self.pool.run(lambda account: run_plan(account, plan, execution_environment))

        self.tasks.execute(task["id"], work, lambda result: video_response(result, task["model"]))
        return task


def _strip_prefix(path: str) -> str:
    for prefix in ("/api/v3", "/v3", "/v1"):
        if path == prefix:
            return "/"
        if path.startswith(prefix + "/"):
            return path[len(prefix):]
    return path


def make_gateway_handler(runtime: GatewayRuntime):
    class GatewayHandler(BaseHTTPRequestHandler):
        server_version = "DoubaoWorkGateway/1.0"

        def parse_request(self) -> bool:
            ok = super().parse_request()
            if ok:
                self._request_id = uuid.uuid4().hex[:8]
                self._request_started = time.monotonic()
            return ok

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            elapsed_ms = (time.monotonic() - getattr(self, "_request_started", time.monotonic())) * 1000
            _log("info", f"{self.address_string()} req={getattr(self, '_request_id', '')} "
                         f"{getattr(self, 'command', '-')} {_log_value(urlsplit(getattr(self, 'path', '')).path, 200)} "
                         f"status={code} {elapsed_ms:.0f}ms")

        def log_message(self, fmt: str, *args: Any) -> None:
            _log("debug", f"{self.address_string()} {fmt % args}")

        # ---- 基础工具 ----

        def _send_json(self, status: int, value: Any) -> None:
            payload = _json_dumps(value).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _error(self, status: int, code: str, message: str, **extra: Any) -> None:
            error: dict[str, Any] = {"code": code, "message": message}
            error.update({key: value for key, value in extra.items() if value})
            self._send_json(status, {"error": error})

        def _fail(self, exc: Exception) -> None:
            status, code = _error_status(exc)
            message = "internal error" if status == 500 else _log_value(str(exc), 1000)
            _log("warn" if status < 500 else "error",
                 f"req={getattr(self, '_request_id', '')} {code} status={status}: {_log_value(str(exc), 300)}")
            if status == 500:
                traceback.print_exc()
            self._error(status, code, message,
                        refusal_text=getattr(exc, "text", "") if isinstance(exc, DoubaoMediaRefusalError) else "",
                        failure_info=getattr(exc, "failure_info", None))

        def _authorized(self) -> bool:
            keys = runtime.settings.api_keys
            if not keys:
                return True
            authorization = self.headers.get("Authorization")
            if not authorization and self.client_address[0] in LOOPBACK_HOSTS:
                return True  # 本机访问免鉴权，供 Playground 与本地脚本直接调用
            return any(authorization == f"Bearer {key}" for key in keys)

        def _execution_environment(self) -> str:
            """请求级执行环境：非法/缺省一律按「不指定」处理，不因此拒绝请求。"""
            return normalize_execution_environment(self.headers.get(EXECUTION_ENVIRONMENT_HEADER, ""))

        def _send_playground(self) -> None:
            try:
                payload = PLAYGROUND_FILE.read_bytes()
            except OSError:
                self._error(500, "InternalError", "playground.html missing")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _read_json(self, limit: int = 32 * 1024 * 1024) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > limit:
                raise DoubaoError(f"request body must be between 1 byte and {limit // (1024 * 1024)} MiB")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise DoubaoError("request body ended before Content-Length")
            value = json.loads(raw.decode("utf-8"))
            if not isinstance(value, dict):
                raise DoubaoError("request body must be a JSON object")
            return value

        def _sse_write(self, value: Any) -> None:
            self.wfile.write(("data: " + _json_dumps(value) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        def _chat_stream(self, body: dict[str, Any], execution_environment: str = "") -> None:
            messages = _normalize_chat_roles(body.get("messages") if isinstance(body.get("messages"), list) else [])
            if not messages:
                raise DoubaoError("messages must be a non-empty array")
            messages, image_urls = split_chat_images(messages)
            model = map_model(runtime.settings, str(body.get("model") or "doubao-work"))
            account = runtime.chat_stream_account()
            environment = execution_environment or account.execution_environment
            key, mode, effort, item_id = runtime.chat_model_selection(body)
            images = upload_chat_images(account, image_urls)
            response_id = "chatcmpl-" + uuid.uuid4().hex
            created = int(time.time())
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            deltas: Iterator[str] | None = None
            try:
                self._sse_write(_chat_chunk(model, response_id, created, {"role": "assistant", "content": ""}))
                deltas = account.client.chat_stream(messages, environment, key, mode, effort, item_id, images)
                for delta in deltas:
                    if delta:
                        self._sse_write(_chat_chunk(model, response_id, created, {"content": delta}))
                self._sse_write(_chat_chunk(model, response_id, created, {}, "stop"))
            except (BrokenPipeError, ConnectionResetError):
                _log("info", f"req={self._request_id} chat stream cancelled")
            except Exception as exc:
                _log("warn", f"req={self._request_id} chat stream failed: {_log_value(str(exc), 300)}")
                try:
                    self._sse_write({"error": {"code": _error_code(exc), "message": _log_value(str(exc), 1000)}})
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            finally:
                if deltas is not None:
                    try:
                        deltas.close()
                    except Exception:
                        pass
                account.release()
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        # ---- 路由 ----

        def do_GET(self) -> None:
            path = _strip_prefix(urlsplit(self.path).path)
            if path in {"/", "/playground.html", "/ui"}:
                self._send_playground()
                return
            if path == "/health":
                self._send_json(200, {"ok": True, "gateway": True,
                                      "auth_required": bool(runtime.settings.api_keys),
                                      "accounts": runtime.pool.snapshot()})
                return
            if not self._authorized():
                self._error(401, "AuthenticationError", "invalid or missing API key")
                return
            if path == "/models":
                self._send_json(200, {"object": "list", "data": runtime.models()})
                return
            if path.startswith("/contents/generations/tasks/"):
                task = runtime.tasks.get(path.rsplit("/", 1)[-1])
                if not task:
                    self._error(404, "NotFound", "video task not found")
                else:
                    self._send_json(200, task)
                return
            self._not_found(path)

        def do_DELETE(self) -> None:
            path = _strip_prefix(urlsplit(self.path).path)
            if not self._authorized():
                self._error(401, "AuthenticationError", "invalid or missing API key")
                return
            if path.startswith("/contents/generations/tasks/"):
                task = runtime.tasks.cancel(path.rsplit("/", 1)[-1])
                if not task:
                    self._error(404, "NotFound", "video task not found")
                else:
                    self._send_json(200, task)
                return
            self._not_found(path)

        def do_POST(self) -> None:
            path = _strip_prefix(urlsplit(self.path).path)
            try:
                if not self._authorized():
                    self._error(401, "AuthenticationError", "invalid or missing API key")
                    return
                environment = self._execution_environment()
                if path == "/contents/generations/tasks":
                    self._send_json(200, runtime.create_video_task(self._read_json(), environment))
                    return
                if path == "/chat/completions":
                    body = self._read_json(4 * 1024 * 1024)
                    if body.get("stream") is True:
                        self._chat_stream(body, environment)
                        return
                    content = runtime.chat(body, environment)
                    self._send_json(200, _chat_completion(
                        map_model(runtime.settings, str(body.get("model") or "doubao-work")),
                        content, "chatcmpl-" + uuid.uuid4().hex, int(time.time())))
                    return
                routes = {"/images/generations": "image", "/images/edits": "image",
                          "/videos/generations": "video", "/audio/generations": "audio"}
                if path in routes:
                    self._send_json(200, runtime.media(routes[path], self._read_json(), environment))
                    return
                self._not_found(path)
            except Exception as exc:
                self._fail(exc)

        def _not_found(self, path: str) -> None:
            deprecated = DEPRECATED_PATHS.get(path, DEPRECATED_PATHS.get(path.rstrip("/") or "/"))
            if deprecated:
                self._error(410, "DeprecatedApi",
                            f"{path} is deprecated; the adapter API was replaced by the gateway. {deprecated}")
                return
            if path.startswith("/files/"):
                self._error(410, "DeprecatedApi", "/files is deprecated; media is delivered by URL in the response body")
                return
            self._error(404, "NotFound", f"unknown route: {path}")

    return GatewayHandler
