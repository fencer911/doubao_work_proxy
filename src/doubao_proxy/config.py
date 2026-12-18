"""Config：从环境变量与请求模板文件加载的运行配置。

`from_env(env=None)` 默认读 `os.environ`；网关多账号模式下为每个账号传入一份
独立的 env 映射（运行时目录、Cookie、设备标识、并发等），从而在同一进程里
得到互不串扰的 Config / DoubaoClient。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .constants import DEFAULT_CAPTURE_DIR
from .errors import DoubaoError
from .util import _forwarded_headers, _query_from_client_logs, _read_json_file, _read_secret, _sanitize_query

def _env_positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    """读正数浮点环境变量：非法或 <=0 时回落默认值，不让单个配置写错起不来。"""
    raw = env.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


@dataclass
class Config:
    base_url: str
    query: str
    headers: dict[str, str]
    cookie: str
    timeout: float
    body_template: dict[str, Any] | None
    transport: str
    cdp_url: str
    cdp_target_id: str
    bot_id: str
    generation_mode: str
    bdms_profile: dict[str, Any] | None
    bdms_page_id: int
    bdms_aid: int
    bdms_sdk_version: str
    ms_token: str
    user_agent: str
    tool_local_enabled: bool
    tool_device_id: str
    tool_workspace_root: str
    # 公共 skill 目录：请求构建时复制进 workspace/.skills，供执行 agent 本地读取。
    # 默认随部署包携带（adapter 根目录 skills/）；设空串关闭预置。
    skills_dir: str = ""
    # 模板 general_task_param 里声明的 deferred-sandbox id：tool_local 流用它做
    # client_attrs.sandbox_id 订阅，服务端按 sandbox 路由工具调用（见 runtime._run）。
    tool_sandbox_id: str = ""
    generation_concurrency: int = 50
    # Volcano Ark OpenAPI credentials, used only to resolve asset:// references.
    ark_access_key: str = ""
    ark_secret_key: str = ""
    ark_session_token: str = ""
    # 480p 降档托管：两者齐备才启用转码，缺一则保持上游原样回传。
    transcode_download_dir: str = ""
    transcode_download_base_url: str = ""
    # 转码产物托管开关（默认开）：经 Ark CreateAsset 入素材库返回 TOS URL；
    # 关闭时保留 adapter 自托管的 /files 下载 URL。
    transcode_upload_asset: bool = True
    # 出片后的收尾预算（秒）：下载成片 + 探测 + 转码 + 抽尾帧 + 上传素材。
    # 生成预算（DOUBAO_TIMEOUT）走完之后，收尾只能在这个额度内做完；超了就
    # 降级保留上游原链，绝不让整个 HTTP 响应挂在这里等 ffmpeg。
    # 网关侧每跳预算按 DOUBAO_TIMEOUT + 这个值推导（IMAGE_TASK_ADAPTER_TIMEOUT
    # / IMAGE_TASK_FINALIZE_RESERVE），两边要对齐。
    finalize_timeout: float = 180.0

    @classmethod
    def from_env(
        cls, template_path: str | None = None, env: Mapping[str, str] | None = None
    ) -> "Config":
        env = os.environ if env is None else env
        capture_dir = Path(env.get("DOUBAO_CAPTURE_DIR", DEFAULT_CAPTURE_DIR))
        default_headers = capture_dir / "headers.json"
        default_template = capture_dir / "request-body.json"
        default_query = capture_dir / "query.txt"
        default_ms_token = capture_dir / "ms-token.txt"
        headers_path = env.get("DOUBAO_HEADERS_FILE") or (
            str(default_headers) if default_headers.exists() else None
        )
        headers = _forwarded_headers(_read_json_file(headers_path))
        cookie = _read_secret(env.get("DOUBAO_COOKIE_FILE"), "DOUBAO_COOKIE")
        if not env.get("DOUBAO_COOKIE_FILE") and env.get("DOUBAO_COOKIE"):
            cookie = env["DOUBAO_COOKIE"].strip()
        template_path = template_path or env.get("DOUBAO_BODY_TEMPLATE") or (
            str(default_template) if default_template.exists() else None
        )
        template = _read_json_file(template_path) if template_path else None
        tool_sandbox_id = ""
        if isinstance(template, dict):
            try:
                general_task = json.loads(
                    str((template.get("ext") or {}).get("general_task_param") or "{}")
                )
                client_option = general_task.get("client_option") or {}
                tool_sandbox_id = str(client_option.get("sandbox_id") or "")
            except (ValueError, TypeError):
                tool_sandbox_id = ""
        raw_query = env.get("DOUBAO_QUERY", "").lstrip("?")
        if not raw_query and default_query.exists():
            raw_query = default_query.read_text(encoding="utf-8").strip().lstrip("?")
        query = _sanitize_query(raw_query) if raw_query else _query_from_client_logs()
        if not query:
            query = "scene=chatsse"
        profile_path = env.get("DOUBAO_BDMS_PROFILE_FILE")
        try:
            generation_concurrency = int(env.get("DOUBAO_MAX_CONCURRENCY", "50"))
        except ValueError as exc:
            raise DoubaoError("DOUBAO_MAX_CONCURRENCY must be an integer from 1 to 50") from exc
        try:
            bdms_page_id = int(env.get("DOUBAO_BDMS_PAGE_ID", "0") or 0)
            bdms_aid = int(env.get("DOUBAO_BDMS_AID", "0") or 0)
        except ValueError as exc:
            raise DoubaoError(
                "DOUBAO_BDMS_PAGE_ID and DOUBAO_BDMS_AID must be integers"
            ) from exc
        return cls(
            base_url=env.get(
                "DOUBAO_BASE_URL", "https://www.doubao.com"
            ).rstrip("/"),
            query=query,
            headers=headers,
            cookie=cookie,
            timeout=float(env.get("DOUBAO_TIMEOUT", "540")),
            body_template=template,
            transport=env.get("DOUBAO_TRANSPORT", "auto").lower(),
            cdp_url=env.get(
                "DOUBAO_CDP_URL", "http://127.0.0.1:9222"
            ).rstrip("/"),
            cdp_target_id=env.get("DOUBAO_CDP_TARGET_ID", ""),
            bot_id=env.get("DOUBAO_BOT_ID", "").strip(),
            generation_mode=env.get(
                "DOUBAO_GENERATION_MODE", "protocol"
            ).strip().lower(),
            bdms_profile=_read_json_file(profile_path) if profile_path else None,
            bdms_page_id=bdms_page_id,
            bdms_aid=bdms_aid,
            bdms_sdk_version=env.get(
                "DOUBAO_BDMS_SDK_VERSION", "1.0.1.20-alpha.14"
            ).strip(),
            ms_token=_read_secret(
                env.get("DOUBAO_MS_TOKEN_FILE")
                or (str(default_ms_token) if default_ms_token.exists() else None),
                "DOUBAO_MS_TOKEN",
            )
            or env.get("DOUBAO_MS_TOKEN", "").strip(),
            user_agent=env.get("DOUBAO_USER_AGENT", "").strip(),
            tool_local_enabled=env.get("DOUBAO_TOOL_LOCAL", "").lower()
            in {"1", "true", "yes", "on"},
            tool_device_id=_read_secret(
                env.get("DOUBAO_TOOL_DEVICE_ID_FILE"),
                "DOUBAO_TOOL_DEVICE_ID",
            )
            or env.get("DOUBAO_TOOL_DEVICE_ID", "").strip(),
            tool_sandbox_id=tool_sandbox_id,
            tool_workspace_root=env.get(
                "DOUBAO_TOOL_WORKSPACE_ROOT",
                str(
                    Path.home()
                    / "Library/Application Support/DoubaoWork/Default/.doubaowork/agent_mode/workspace"
                ),
            ),
            skills_dir=env.get(
                "DOUBAO_SKILLS_DIR",
                str(Path(__file__).resolve().parents[2] / "skills"),
            ).strip(),
            generation_concurrency=generation_concurrency,
            ark_access_key=env.get("VOLC_ACCESS_KEY")
            or env.get("VOLC_AK", ""),
            ark_secret_key=env.get("VOLC_SECRET_KEY")
            or env.get("VOLC_SK", ""),
            ark_session_token=env.get("VOLC_SESSION_TOKEN", ""),
            transcode_download_dir=env.get(
                "DOUBAO_TRANSCODE_DOWNLOAD_DIR", ""
            ).strip(),
            transcode_download_base_url=env.get(
                "DOUBAO_TRANSCODE_DOWNLOAD_BASE_URL", ""
            ).strip().rstrip("/"),
            transcode_upload_asset=env.get(
                "DOUBAO_TRANSCODE_UPLOAD_ASSET", "1"
            ).strip().lower() not in {"0", "false", "no", "off"},
            finalize_timeout=_env_positive_float(env, "DOUBAO_FINALIZE_TIMEOUT", 180.0),
        )

    def require_auth(self) -> None:
        has_cookie_header = any(key.lower() == "cookie" for key in self.headers)
        if not self.cookie and not has_cookie_header:
            raise DoubaoError(
                "Missing authentication. Set DOUBAO_COOKIE_FILE (preferred) or "
                "DOUBAO_COOKIE. Dynamic client headers can be supplied through "
                "DOUBAO_HEADERS_FILE, or start DoubaoWork with CDP on port 9222."
            )
