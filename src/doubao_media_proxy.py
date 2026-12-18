#!/usr/bin/env python3
"""Unofficial local wrapper for DoubaoWork image/video generation.

This client only uses the client-visible chat endpoints. It does not extract
cookies or call Seedream/Seedance provider APIs. Direct HTTP can optionally
compute the recovered BDMS a_bogus value from an operator-supplied profile.

By default the client reuses a running DoubaoWork CDP session at
http://127.0.0.1:9222. No cookie export is needed. Start DoubaoWork with:

  open -a '/Applications/DoubaoWork.app' --args --remote-debugging-port=9222

Direct HTTP is retained as a fallback and uses the operator's own request context:

  export DOUBAO_COOKIE_FILE=/secure/path/doubao-cookie.txt
  export DOUBAO_QUERY='aid=...&device_platform=...'
  export DOUBAO_HEADERS_FILE=/secure/path/doubao-headers.json
  export DOUBAO_BDMS_PROFILE_FILE=/secure/path/doubao-bdms-profile.json
  export DOUBAO_BDMS_PAGE_ID=26930

Optional DOUBAO_BODY_TEMPLATE points to a modern `/chat/completion` JSON body.
The script replaces its prompt, ability, and local IDs while preserving
client-version-specific option fields.

Examples:

  python3 doubao_media_proxy.py image --prompt '一只玻璃杯' --ratio 1:1
  python3 doubao_media_proxy.py video --prompt '镜头缓慢环绕玻璃杯' --duration 5
  python3 doubao_media_proxy.py serve --port 8765
  python3 doubao_media_proxy.py          # 无子命令 = serve，供 IDE 直接 Run/Debug

启动时会自动加载适配器根目录的 `.env`（`DOUBAO_ENV_FILE` 可换路径，
`DOUBAO_SKIP_ENV_FILE=1` 关闭），并在 `runtime/` 存在时补齐 start.ps1 /
start.sh 用到的 DOUBAO_* 默认值；只填充缺省项，不覆盖已有环境变量。

Local HTTP endpoints (gateway mode, served by doubao_proxy.gateway.py):
  /v1、/api/v3、/v3 前缀等价；鉴权 Authorization: Bearer <api key>
  (gateway.json 的 api_keys，或 DOUBAO_GATEWAY_KEYS / DOUBAO_PROXY_TOKEN)

  GET    /health
  GET    /models
  POST   /chat/completions
  POST   /images/generations | /images/edits
  POST   /videos/generations
  POST   /audio/generations
  POST   /contents/generations/tasks        创建异步视频任务
  GET    /contents/generations/tasks/{id}   轮询
  DELETE /contents/generations/tasks/{id}   取消

The former adapter API (/v1/reference-images, /v1/probe, /v1/videos/play-info,
/v1/auth-check, /docs, /openapi.json, /, /files/*) is deprecated and now
answers 410 Gone. server.py is kept only for the legacy unit tests.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time  # 兼容导出：测试通过 media.time 对 sleep/monotonic 打补丁
import types
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.request import urlopen  # 补丁面：测试通过 media.urlopen 替换（见文件末尾转发）

import doubao_ark_assets

# ---- 实现包：按职责拆分的内部模块（见 doubao_proxy/ 各模块 docstring）----
from doubao_proxy.client import DoubaoClient
from doubao_proxy.config import Config
from doubao_proxy.constants import (
    ADAPTER_ROOT,
    DEFAULT_CAPTURE_DIR,
    DEFAULT_LOG_DIR,
    GENERAL_TASK_CANCEL,
    GENERAL_TASK_FAIL,
    GENERAL_TASK_FINISH,
    GENERAL_TASK_PAUSE,
    GENERAL_TASK_PROCESSING,
    IMAGE_GENERATE,
    IMAGE_SKILL_TYPE,
    SKILL_ROUTES,
    VIDEO_GENERATE,
    VIDEO_SKILL_TYPE,
)
from doubao_proxy.errors import (
    DoubaoBusyError,
    DoubaoChainError,
    DoubaoError,
    DoubaoMediaNoDeliveryError,
    DoubaoMediaRefusalError,
    DoubaoTimeoutError,
    DoubaoToolError,
    DoubaoTransportError,
    DoubaoUpstreamError,
)
from doubao_proxy.logutil import _log, _log_value
from doubao_proxy.interaction import (
    EXECUTION_ENVIRONMENT_HEADER,
    _extract_interaction_clarifies,
    _is_media_refusal,
    _latest_assistant_text,
    _media_interaction_reply,
    _media_refusal_snippet,
    build_interaction_answer_block,
    normalize_execution_environment,
)
from doubao_proxy.protocol import (
    build_chat_request,
    build_follow_up_request,
    build_request,
    make_ability,
    _refresh_general_task_param,
    _request_workspace,
)
from doubao_proxy.reference_media import (
    get_ark_asset_client,
    resolve_reference_media,
    _ark_asset_client,  # 补丁面：测试通过 media._ark_asset_client 替换
    _download_reference_media,
    _imagex_request,
    _reference_image_name,
)
from doubao_proxy import reference_media, runtime
from doubao_proxy.runtime import (ToolLocalDispatcher, ToolLocalRuntime, ToolLocalTaskRuntime,
                                  _desktop_chats_root)
from doubao_proxy.selftest import selftest
from doubao_proxy.gateway import (
    GatewayRuntime,
    build_pool,
    load_settings,
    make_gateway_handler,
)
from doubao_proxy.server import make_handler  # 已废弃：仅旧单元测试使用
from doubao_proxy.sse import consume_sse, iter_sse, _merge_result, _original_video_url, _scan_result

__all__ = [
    "Config",
    "DoubaoBusyError",
    "DoubaoChainError",
    "DoubaoClient",
    "DoubaoError",
    "DoubaoMediaRefusalError",
    "DoubaoTimeoutError",
    "DoubaoToolError",
    "DoubaoTransportError",
    "DoubaoUpstreamError",
    "GatewayRuntime",
    "ToolLocalDispatcher",
    "ToolLocalRuntime",
    "ToolLocalTaskRuntime",
    "build_chat_request",
    "build_follow_up_request",
    "build_pool",
    "build_request",
    "consume_sse",
    "get_ark_asset_client",
    "iter_sse",
    "load_settings",
    "main",
    "make_ability",
    "make_gateway_handler",
    "make_handler",
    "make_parser",
    "resolve_reference_media",
    "selftest",
]

# ---- 本地/IDE 启动引导 ----
# start.ps1 / start.sh 在进程外做两件事：加载适配器根目录的 .env，并按
# runtime/ 目录补齐 DOUBAO_* 文件路径。直接在 IDE（PyCharm 等）里跑本文件
# 没有这层壳，下面用等价逻辑补上，使 `Run` 零参数即可启动。

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_TRUTHY = {"1", "true", "yes", "on"}
_RUNTIME_REQUIRED_FILES = (
    ("DOUBAO_COOKIE_FILE", "cookie.txt"),
    ("DOUBAO_HEADERS_FILE", "headers.json"),
    ("DOUBAO_BODY_TEMPLATE", "request-body.json"),
    ("DOUBAO_BDMS_PROFILE_FILE", "bdms-profile.json"),
    ("DOUBAO_TOOL_DEVICE_ID_FILE", "device-id.txt"),
)


def _load_env_file(path: Path) -> None:
    """加载 KEY=VALUE 形式的 .env；已存在的环境变量优先（不覆盖）。"""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return
    for line in lines:
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.startswith("export "):
            entry = entry[len("export "):].lstrip()
        key, separator, raw = entry.partition("=")
        key = key.strip()
        if not separator or not key or key in os.environ:
            continue
        os.environ[key] = raw.strip().strip('"').strip("'")


def _runtime_dir() -> Path:
    configured = os.environ.get("DOUBAO_RUNTIME_DIR", "").strip()
    return Path(configured).expanduser() if configured else ADAPTER_ROOT / "runtime"


def _apply_runtime_defaults() -> Path | None:
    """复刻启动脚本的 DOUBAO_* 默认值；runtime/ 不存在时不做任何事。"""
    runtime = _runtime_dir()
    if not runtime.is_dir():
        return None
    workspace_root = Path.home() / "DoubaoWork" / "chats"
    defaults = {
        "DOUBAO_RUNTIME_DIR": str(runtime),
        "DOUBAO_BASE_URL": "https://www.doubao.com",
        "DOUBAO_TIMEOUT": "2400",
        "DOUBAO_TRANSPORT": "http",
        "DOUBAO_GENERATION_MODE": "protocol",
        "DOUBAO_TOOL_LOCAL": "1",
        "DOUBAO_BDMS_PAGE_ID": "26930",
        "DOUBAO_BDMS_AID": "0",
        "DOUBAO_BDMS_SDK_VERSION": "1.0.1.20-alpha.14",
        "DOUBAO_CAPTURE_DIR": str(runtime),
        "DOUBAO_TOOL_WORKSPACE_ROOT": str(workspace_root),
    }
    for key, relative in _RUNTIME_REQUIRED_FILES:
        defaults[key] = str(runtime / relative)
    for key, value in defaults.items():
        os.environ.setdefault(key, value)
    ms_token = runtime / "ms-token.txt"
    if "DOUBAO_MS_TOKEN_FILE" not in os.environ and ms_token.is_file():
        os.environ["DOUBAO_MS_TOKEN_FILE"] = str(ms_token)
    for directory in (runtime / "workspace", workspace_root):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return runtime


def _bootstrap_local_env() -> Path | None:
    if os.environ.get("DOUBAO_SKIP_ENV_FILE", "").strip().lower() not in _TRUTHY:
        env_file = Path(
            os.environ.get("DOUBAO_ENV_FILE") or ADAPTER_ROOT / ".env"
        ).expanduser()
        _load_env_file(env_file)
    return _apply_runtime_defaults()


def _warn_missing_runtime_files() -> None:
    for key, _ in _RUNTIME_REQUIRED_FILES:
        value = os.environ.get(key, "").strip()
        if value and not Path(value).expanduser().is_file():
            _log("warn", f"{key} does not exist: {_log_value(value, 300)}")


# ---- 命令行入口 ----
def _options_from_args(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "model": getattr(args, "model", None),
        "style": getattr(args, "style", None),
        "ratio": getattr(args, "ratio", None),
        "resolution": getattr(args, "resolution", None),
        "duration": getattr(args, "duration", None),
        "camera_movement": getattr(args, "camera_movement", None),
    }

def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--template",
        help="JSON request-body template; overrides DOUBAO_BODY_TEMPLATE",
    )
    commands = parser.add_subparsers(dest="command")

    image = commands.add_parser("image", help="generate an image")
    image.add_argument("--prompt", required=True)
    image.add_argument("--model")
    image.add_argument("--style")
    image.add_argument("--ratio", default="1:1")
    image.add_argument("--resolution")

    video = commands.add_parser("video", help="generate a video")
    video.add_argument("--prompt", required=True)
    video.add_argument("--model", default="seedance_2.5")
    video.add_argument("--ratio", default="16:9")
    video.add_argument("--duration", type=int, default=5)
    video.add_argument("--resolution", default="720p")
    video.add_argument("--camera-movement")

    audio = commands.add_parser("audio", help="generate audio from text (Seed Audio 1.0)")
    audio.add_argument("--prompt", required=True)
    audio.add_argument(
        "--duration",
        type=int,
        help="target duration in seconds (1-120); omit to let the model decide",
    )

    play = commands.add_parser("play-info", help="resolve a video vid")
    play.add_argument("--vid", required=True)

    commands.add_parser("probe", help="verify the selected transport and session")

    capture = commands.add_parser(
        "capture-template",
        help="capture a live modern work-task request from client IndexedDB",
    )
    capture.add_argument("--timeout", type=int, default=120)
    capture.add_argument(
        "--output",
        default=str(DEFAULT_CAPTURE_DIR / "request-body.json"),
    )

    serve = commands.add_parser("serve", help="start the localhost HTTP wrapper")
    serve.add_argument(
        "--host",
        default=None,
        help="bind host; defaults to $HOST, then 127.0.0.1",
    )
    serve.add_argument(
        "--port",
        type=int,
        default=None,
        help="bind port; defaults to $PORT, then 8765",
    )
    serve.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a non-loopback bind; set DOUBAO_PROXY_TOKEN too",
    )

    commands.add_parser("selftest", help="run offline request/SSE checks")
    return parser

def main(argv: list[str] | None = None) -> int:
    _bootstrap_local_env()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    args = make_parser().parse_args(raw_args)
    if args.command is None:
        # 无子命令时默认 serve（IDE 里直接 Run 本文件即可）；顶层 --template 仍生效。
        args = make_parser().parse_args([*raw_args, "serve"])
    if args.command == "selftest":
        selftest()
        return 0

    config = Config.from_env(args.template)
    client = DoubaoClient(config)
    try:
        if args.command == "image":
            result = client.generate("image", args.prompt, _options_from_args(args))
        elif args.command == "video":
            result = client.generate("video", args.prompt, _options_from_args(args))
        elif args.command == "audio":
            result = client.generate("audio", args.prompt, _options_from_args(args))
        elif args.command == "play-info":
            result = client.play_info(args.vid)
        elif args.command == "probe":
            result = client.probe()
        elif args.command == "capture-template":
            path = client.capture_template(args.output, args.timeout)
            print(f"captured private request template: {path}")
            return 0
        elif args.command == "serve":
            host = args.host or os.environ.get("HOST", "").strip() or "127.0.0.1"
            explicit_host = args.host is not None
            if args.port is not None:
                port = args.port
            else:
                try:
                    port = int(os.environ.get("PORT", "").strip() or 0)
                except ValueError as exc:
                    raise DoubaoError("PORT must be an integer") from exc
                if port <= 0:
                    port = 8765
            # 与启动脚本一致：HOST 环境变量非回环即视为明确要求对外监听；
            # 命令行 --host 仍须显式 --allow-remote 才放行。
            allow_remote = args.allow_remote or (
                not explicit_host and host not in LOOPBACK_HOSTS
            )
            if host not in LOOPBACK_HOSTS and not allow_remote:
                raise DoubaoError("non-loopback bind requires --allow-remote")
            # 网关模式：api key 来自 gateway.json / DOUBAO_GATEWAY_KEYS /
            # DOUBAO_PROXY_TOKEN（兼容旧 .env）。对外监听必须配置至少一个 key。
            settings = load_settings(ADAPTER_ROOT, os.environ)
            if allow_remote and not settings.api_keys:
                raise DoubaoError("remote bind requires api keys (gateway.json api_keys or DOUBAO_GATEWAY_KEYS)")
            _warn_missing_runtime_files()
            pool = build_pool(settings, os.environ)
            runtime = GatewayRuntime(settings, pool)
            server = ThreadingHTTPServer((host, port), make_gateway_handler(runtime))
            _log(
                "info",
                f"gateway transport={config.transport} "
                f"generation_mode={config.generation_mode} "
                f"timeout={config.timeout:g}s "
                f"auth={'bearer' if settings.api_keys else 'none'} "
                f"tool_local={int(config.tool_local_enabled)} "
                f"log_level={os.environ.get('DOUBAO_LOG_LEVEL', 'info')}",
            )
            for spec in settings.accounts:
                _log(
                    "info",
                    f"account name={spec.name} concurrency={spec.concurrency} "
                    f"capture_dir={_log_value(str(spec.runtime_dir), 300)}",
                )
            _log("info", f"listening on http://{host}:{port}")
            server.serve_forever()
            return 0
        else:
            raise DoubaoError("unknown command")
    except KeyboardInterrupt:
        return 130
    except DoubaoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

# ---- 测试补丁点转发 ----
# urlopen / _ark_asset_client / _desktop_chats_root 的实现分别在 reference_media
# 与 runtime 模块的全局命名空间；测试历史上直接替换入口模块上的这三个名字，
# 这里用模块子类把读写转发过去，使补丁对包内所有调用路径可见——
# 包括 unittest 下多个测试文件各自按路径加载本入口的场景。
# 这三个名字同时以普通 import 存在于本模块 __dict__（补丁面默认值），
# 使 mock.patch.object 视其为本地属性、退出时走 setattr 恢复而非 delattr。
_PATCH_FORWARD = {
    "urlopen": reference_media,
    "_ark_asset_client": reference_media,
    "_desktop_chats_root": runtime,
}


class _EntryModule(types.ModuleType):
    def __getattr__(self, name):
        target = _PATCH_FORWARD.get(name)
        if target is not None:
            try:
                return getattr(target, name)
            except AttributeError:
                pass
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name, value):
        target = _PATCH_FORWARD.get(name)
        if target is not None:
            setattr(target, name, value)
            return
        super().__setattr__(name, value)


if __name__ != "__main__":
    sys.modules[__name__].__class__ = _EntryModule

if __name__ == "__main__":
    raise SystemExit(main())
