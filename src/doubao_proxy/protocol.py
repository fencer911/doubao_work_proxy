"""请求体构建：能力（ability）、生成任务、纯文本对话与追问链的 Doubao 请求协议。"""
from __future__ import annotations

import copy
import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from .constants import IMAGE_GENERATE, IMAGE_SKILL_TYPE, SKILL_ROUTES, VIDEO_GENERATE, VIDEO_SKILL_TYPE
from .errors import DoubaoError
from .interaction import (
    EXECUTION_ENVIRONMENT_CLOUD,
    _latest_chain_message,
    normalize_execution_environment,
)
from .logutil import _log, _log_value
from .sse import iter_chat_text_blocks
from .util import _json_dumps, _maybe_json, _without_none

_VIDEO_RESOLUTION_PIXELS: dict[str, int] = {
    "480p": 480,
    "720p": 720,
    "1080p": 1080,
    "1k": 1024,
    "2k": 1440,
    "4k": 2160,
}
# 上游只原生出 720p；其他档位先生成 720p 基片，再用提示词超分重建。
_VIDEO_BASE_RESOLUTION = "720p"


def video_model_supports_audio_only_reference(model: Any) -> bool:
    """只有 Seedance 2.5 允许单独用参考音频；2.0 系列要求音频搭配图片或视频。"""
    name = str(model or "").strip().lower()
    if not name:
        return False
    return "2.5" in name or "2-5" in name


def validate_video_reference_capability(
    model: Any, reference_media: Any, reference_images: Any = None
) -> None:
    """仅在「只传参考音频」且模型不是 2.5 时拒绝：不降档，也不发上游。"""
    entries = reference_media if isinstance(reference_media, list) else []
    media_types = {
        str(item.get("media_type") or "").strip().lower()
        for item in entries
        if isinstance(item, dict)
    }
    if "audio" not in media_types:
        return
    if media_types & {"image", "video"} or reference_images:
        return
    if video_model_supports_audio_only_reference(model):
        return
    name = str(model or "").strip() or "unknown model"
    raise DoubaoError(
        f"model {name} requires a reference image or video alongside audio; "
        "audio-only reference is supported by Seedance 2.5 only"
    )


def validate_video_capability(options: dict[str, Any]) -> None:
    """非法档位直接拒绝；具体档位是否超出模型原生上限不再拦截。

    上游只原生输出 720p，更高/更低档位由适配器在 720p 基片上提示词重建，
    因此 480p/1080p/1k/2k/4k 对所有视频模型都可用。
    """
    resolution = str(options.get("resolution") or "").strip().lower()
    if resolution and resolution not in _VIDEO_RESOLUTION_PIXELS:
        raise DoubaoError(
            "resolution must be 480p, 720p, 1080p, 1k, 2k, or 4k; "
            f"{resolution} is not supported"
        )


def reference_video_duration_seconds(registrations: Any) -> int | None:
    """取第一段参考视频的时长（秒，四舍五入并夹在豆包允许的 4–30 秒）。"""
    for registration in registrations or []:
        if not isinstance(registration, dict):
            continue
        if str(registration.get("kind") or "").strip().lower() != "video":
            continue
        try:
            seconds = float(registration.get("duration_ms") or 0) / 1000.0
        except (TypeError, ValueError):
            continue
        if seconds <= 0:
            continue
        return max(4, min(30, int(seconds + 0.5)))
    return None


def _auto_duration_requested(value: Any) -> bool:
    try:
        return int(value) == -1
    except (TypeError, ValueError):
        return False


def resolve_auto_video_duration(
    body: dict[str, Any], registrations: Any, requested: bool = False
) -> None:
    """duration=-1 / duration_match_reference：对齐第一段参考视频的时长。

    显式 duration（非 -1）优先，不受标记影响。命中参考视频时长时把整数秒写回
    duration 并参与提示词；没有可用参考视频则去掉 duration，沿用模型自选时长。
    """
    value = body.get("duration")
    if not requested and not _auto_duration_requested(value):
        return
    if requested and value is not None and not _auto_duration_requested(value):
        return
    matched = reference_video_duration_seconds(registrations)
    if matched is None:
        body.pop("duration", None)
        return
    body["duration"] = matched


def make_ability(kind: str, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
    if not prompt.strip():
        raise DoubaoError("prompt must not be empty")
    if kind == "image":
        skill_type = IMAGE_SKILL_TYPE
        ability_type = IMAGE_GENERATE
        input_box = {
            "user_input_content": prompt,
            "reply_message_format": "%s",
            "style_message_text": options.get("style"),
        }
        ability_param = _without_none(
            {
                "model": options.get("model"),
                "style": options.get("style"),
                "ratio": options.get("ratio"),
                "resolution": options.get("resolution"),
                "input_box_content": _without_none(input_box),
            }
        )
    elif kind == "video":
        skill_type = VIDEO_SKILL_TYPE
        ability_type = VIDEO_GENERATE
        duration = options.get("duration")
        if duration is not None and not 4 <= int(duration) <= 30:
            raise DoubaoError("video duration must be between 4 and 30 seconds")
        ability_param = _without_none(
            {
                "model": options.get("model"),
                "ratio": options.get("ratio"),
                "duration": int(duration) if duration is not None else None,
                "resolution": options.get("resolution"),
                "camera_movement": options.get("camera_movement"),
                "input_box_content": {
                    "user_input_content": prompt,
                    "reply_message_format": "%s",
                },
            }
        )
    else:
        raise DoubaoError("kind must be image or video")
    inner = {"ability_type": ability_type, "ability_param": ability_param}
    return {"ability_type": skill_type, "ability_param": _json_dumps(inner)}


def _merge_template_ability(
    raw_existing: Any, ability: dict[str, Any]
) -> dict[str, Any]:
    try:
        existing = json.loads(raw_existing) if isinstance(raw_existing, str) else {}
    except json.JSONDecodeError:
        existing = {}
    if not isinstance(existing, dict) or existing.get("ability_type") != ability["ability_type"]:
        return ability
    try:
        existing_inner = json.loads(existing.get("ability_param", ""))
        new_inner = json.loads(ability["ability_param"])
    except (TypeError, json.JSONDecodeError):
        return ability
    if (
        not isinstance(existing_inner, dict)
        or not isinstance(new_inner, dict)
        or existing_inner.get("ability_type") != new_inner.get("ability_type")
    ):
        return ability
    existing_param = existing_inner.get("ability_param")
    new_param = new_inner.get("ability_param")
    merged = copy.deepcopy(existing_param) if isinstance(existing_param, dict) else {}
    if isinstance(new_param, dict):
        existing_input = merged.get("input_box_content")
        merged.update(new_param)
        if isinstance(existing_input, dict) and isinstance(new_param.get("input_box_content"), dict):
            merged["input_box_content"] = {
                **existing_input,
                **new_param["input_box_content"],
            }
    new_inner["ability_param"] = merged
    return {
        "ability_type": ability["ability_type"],
        "ability_param": _json_dumps(new_inner),
    }


def _request_workspace(local_conversation_id: str) -> str:
    return str(
        Path.home()
        / "DoubaoWork/chats"
        / time.strftime("%Y-%m-%d")
        / f"api-{local_conversation_id[:12]}"
    )


_SKILLS_PROVISION_LOGGED: set[str] = set()


def provision_workspace_skills(workspace: str, skills_dir: str) -> None:
    """把公共 skill 目录复制进 workspace/.skills。

    请求体 local_skill_paths 指向 workspace/.skills；目录缺失时执行 agent
    会反复本地搜索 skill 文件（实测耗掉 2~3 分钟），确认卡片因此迟到。
    预置失败不阻断生成：云端沙箱路径仍可读。
    """
    if not skills_dir:
        return
    source = Path(skills_dir)
    if not source.is_dir():
        return
    target = Path(workspace) / ".skills"
    try:
        target.mkdir(parents=True, exist_ok=True)
        names = []
        for skill in sorted(source.iterdir()):
            if not skill.is_dir():
                continue
            shutil.copytree(skill, target / skill.name, dirs_exist_ok=True)
            names.append(skill.name)
    except OSError as exc:
        _log("warn", "skills provision failed workspace=%s error=%s" % (
            _log_value(workspace, 120), _log_value(str(exc), 200)))
        return
    if names and workspace not in _SKILLS_PROVISION_LOGGED:
        if len(_SKILLS_PROVISION_LOGGED) > 256:
            _SKILLS_PROVISION_LOGGED.clear()
        _SKILLS_PROVISION_LOGGED.add(workspace)
        _log("info", "skills provisioned workspace=%s skills=%s" % (
            _log_value(workspace, 120), ",".join(names)))


def _refresh_agent_task_param(raw_value: Any, workspace: str) -> Any:
    was_json = isinstance(raw_value, str)
    if was_json:
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            return raw_value
    else:
        value = copy.deepcopy(raw_value)
    if not isinstance(value, dict):
        return raw_value
    value["workspace"] = workspace
    return _json_dumps(value) if was_json else value


def _refresh_general_task_param(
    raw_value: Any,
    local_message_id: str,
    local_conversation_id: str,
    *,
    ext_copy: bool,
    shared_env_id: str,
) -> Any:
    was_json = isinstance(raw_value, str)
    if was_json:
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            return raw_value
    else:
        value = copy.deepcopy(raw_value)
    if not isinstance(value, dict):
        return raw_value

    value["thread_local_message_id"] = [local_message_id]
    client_option = value.get("client_option")
    if isinstance(client_option, dict):
        workspace = _request_workspace(local_conversation_id)
        client_option["client_env_id"] = shared_env_id
        client_option["sandbox_id"] = (
            f"deferred-sandbox-{uuid.uuid4()}"
            if ext_copy
            else f"sandbox-{uuid.uuid4()}"
        )
        if "sandbox_env_id" in client_option:
            client_option["sandbox_env_id"] = str(uuid.uuid4())
        client_option["workspace"] = workspace
        client_option["shared_folder_path"] = [workspace]
        agent_workspace = client_option.get("agent_workspace")
        if isinstance(agent_workspace, dict):
            agent_workspace["agent_workspace"] = workspace
            agent_workspace["local_skill_paths"] = [str(Path(workspace) / ".skills")]
        agent_task_param = value.get("agent_task_param")
        if isinstance(agent_task_param, dict):
            agent_task_param["workspace"] = workspace
    return _json_dumps(value) if was_json else value


# 云电脑模式要抹掉的本地设备/沙箱字段：请求模板是桌面端「本地电脑」抓的，
# 云模式多带这些键会让服务端按本地设备路由。
_CLOUD_STRIPPED_CLIENT_OPTION_KEYS = (
    "client_env_id",
    "sandbox_id",
    "sandbox_env_id",
    "sandbox_auth_type",
    "workspace",
    "agent_workspace",
)
_CLOUD_STRIPPED_AGENT_TASK_KEYS = (
    "sandbox_auth_type",
    "device_name",
    "folder_name",
    "local_app_id",
    "local_device_id",
    "workspace",
)


def _force_cloud_task_param(raw_value: Any) -> Any:
    was_json = isinstance(raw_value, str)
    if was_json:
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            return raw_value
    else:
        value = copy.deepcopy(raw_value)
    if not isinstance(value, dict):
        return raw_value
    value["runtime_type"] = 1
    value["enable_steer"] = True
    client_option = value.get("client_option")
    if isinstance(client_option, dict):
        for key in _CLOUD_STRIPPED_CLIENT_OPTION_KEYS:
            client_option.pop(key, None)
        client_option["enable_sandbox"] = False
        client_option["shared_folder_path"] = []
        client_option.setdefault("os", "Windows")
    agent_task_param = value.get("agent_task_param")
    if isinstance(agent_task_param, dict):
        value["agent_task_param"] = {"runtime_type": 1}
    value["task_input_json"] = _json_dumps({"project_context": {}})
    return _json_dumps(value) if was_json else value


def _force_cloud_agent_task_param(raw_value: Any) -> Any:
    was_json = isinstance(raw_value, str)
    if was_json:
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            return raw_value
    else:
        value = copy.deepcopy(raw_value)
    if not isinstance(value, dict):
        return raw_value
    cloud_value = {"runtime_type": 1}
    for key, item in value.items():
        if key in _CLOUD_STRIPPED_AGENT_TASK_KEYS or key == "runtime_type":
            continue
        cloud_value[key] = item
    return _json_dumps(cloud_value) if was_json else cloud_value


def apply_execution_environment_request(body: dict[str, Any], mode: Any) -> dict[str, Any]:
    """按账号级执行环境改写请求体；未指定（""）时保持抓包模板原样。

    云电脑的请求形状以桌面端切到云电脑后的抓包为准：runtime_type=1、
    enable_sandbox=false、去掉本地设备/沙箱/工作区字段、task_input_json 只剩
    project_context，且不懒加载 SSE。
    """
    if normalize_execution_environment(mode) != EXECUTION_ENVIRONMENT_CLOUD:
        return body
    option = body.get("option")
    if isinstance(option, dict):
        if option.get("general_task_param") is not None:
            option["general_task_param"] = _force_cloud_task_param(
                option.get("general_task_param")
            )
        option["support_lazy_fetch_stream"] = False
        conversation_init_ext = option.get("conversation_init_ext")
        if isinstance(conversation_init_ext, dict):
            agent_task_param = conversation_init_ext.get("agent_task_param")
            if agent_task_param is not None:
                conversation_init_ext["agent_task_param"] = _force_cloud_agent_task_param(
                    agent_task_param
                )
    ext = body.get("ext")
    if isinstance(ext, dict) and ext.get("general_task_param") is not None:
        ext["general_task_param"] = _force_cloud_task_param(
            ext.get("general_task_param")
        )
    return body


def _with_implicit_default_note(prompt: str) -> str:
    return f"{prompt}\n"


def _direct_media_prompt(prompt: str) -> str:
    if not prompt.strip():
        raise DoubaoError("prompt must not be empty")
    return prompt + "\n请按已提供的需求和参数直接生成，无需再次确认；如有选项，默认选择第一项并继续执行。"


_ROUTED_PROMPT_VERBS = {
    "image": "生成一张图片",
    "video": "生成一段视频",
    "audio": "生成一段音频",
}


def _routed_media_prompt(kind: str, prompt: str, options: dict[str, Any]) -> str:
    if not prompt.strip():
        raise DoubaoError("prompt must not be empty")
    details: list[str] = []
    for label, key in (
        ("模型", "model"),
        ("时长", "duration"),
        ("分辨率", "resolution"),
        ("画幅", "ratio"),
        ("镜头运动", "camera_movement"),
    ):
        value = options.get(key)
        if value in (None, ""):
            continue
        if key == "duration":
            details.append(f"{label}：{int(value)}秒")
        else:
            details.append(f"{label}：{value}")
    suffix = f" （{'，'.join(details)}）" if details else ""
    return f"{_ROUTED_PROMPT_VERBS[kind]}：{prompt}{suffix}"


def _request_defaults(now_ms: int) -> dict[str, Any]:
    return {
        "send_message_scene": "",
        "create_time_ms": now_ms,
        "collect_id": "",
        "is_audio": False,
        "answer_with_suggest": False,
        "tts_switch": False,
        "need_deep_think": 0,
        "click_clear_context": False,
        "from_suggest": False,
        "is_regen": False,
        "is_replace": False,
        "is_from_click_option": False,
        "is_from_click_softlink": False,
        "disable_sse_cache": False,
        "select_text_action": "",
        "is_select_text": False,
        "resend_for_regen": False,
        "scene_type": 0,
        "unique_key": "",
        "start_seq": 0,
        "need_create_conversation": True,
        "regen_query_id": [],
        "edit_query_id": [],
        "regen_instruction": "",
        "no_replace_for_regen": False,
        "message_from": 0,
        "shared_app_name": "",
        "shared_app_id": "",
        "sse_recv_event_options": {"support_chunk_delta": True},
        "support_lazy_fetch_stream": True,
        "is_ai_playground": False,
        "is_old_user": False,
        "recovery_option": {
            "is_recovery": False,
            "req_create_time_sec": now_ms // 1000,
            "append_sse_event_scene": 0,
        },
        "message_storage_type": 0,
        "related_deleted_message_ids": {},
        "connector_info_list": [],
        "model_config": {"model_item_key": "", "model_extra_params": {}},
        "aggregate_params": {
            "conversation_mode": "",
            "mode_id": "",
            "model_item_key": "",
            "agent_mode": "",
            "reasoning_effort": "",
            "provider_id": "",
        },
    }


def build_request(
    kind: str,
    prompt: str,
    options: dict[str, Any],
    template: dict[str, Any] | None = None,
    bot_id: str = "",
) -> dict[str, Any]:
    # 视频参数由 ability_param 结构化承载，文本统一为「生成一段视频：…（模型…）」；
    # image 维持原格式（自动确认行 + 技能链接后缀）；audio 纯提示词，不挂技能。
    modern_template = copy.deepcopy(template) if isinstance(template, dict) and "client_meta" in template else {}
    template_ext = modern_template.get("ext")
    skill_route = bool(
        modern_template
        and (
            (
                isinstance(template_ext, dict)
                and template_ext.get("resourcemention") == "1"
            )
            or "chat_ability" not in modern_template
        )
    )
    if kind == "video":
        prompt = _routed_media_prompt(kind, prompt, options)
    else:
        prompt = _direct_media_prompt(prompt)
    if kind == "audio":
        ability = None
        duration = options.get("duration")
        if duration is not None:
            try:
                duration = int(duration)
            except (TypeError, ValueError) as exc:
                raise DoubaoError(
                    "audio duration must be an integer between 1 and 120 seconds"
                ) from exc
            if not 1 <= duration <= 120:
                raise DoubaoError(
                    "audio duration must be an integer between 1 and 120 seconds"
                )
            options = {**options, "duration": duration}
    else:
        if kind in ("image", "video") and not skill_route:
            prompt = _with_implicit_default_note(prompt)
        ability = make_ability(kind, prompt, options)
    if not skill_route:
        if ability is None:
            raise DoubaoError(
                "audio generation requires the DoubaoWork skill-route request template"
            )
        ability = _merge_template_ability(modern_template.get("chat_ability"), ability)
    local_conversation_id = str(uuid.uuid4())
    local_message_id = str(uuid.uuid4())
    block_id = str(uuid.uuid4())
    general_task_env_id = str(uuid.uuid4())
    now_ms = int(time.time() * 1000)
    template_meta = modern_template.get("client_meta")
    client_meta = copy.deepcopy(template_meta) if isinstance(template_meta, dict) else {}
    local_permissions = client_meta.get("local_permissions")
    client_meta.update(
        {
            "local_conversation_id": local_conversation_id,
            "conversation_id": "",
            "last_section_id": "",
            "last_message_index": None,
            "local_permissions": local_permissions if isinstance(local_permissions, list) else [],
        }
    )
    if bot_id:
        client_meta["bot_id"] = bot_id
    else:
        client_meta.setdefault("bot_id", "")

    defaults = _request_defaults(now_ms)
    template_option = modern_template.get("option")
    if isinstance(template_option, dict):
        defaults.update(copy.deepcopy(template_option))
    defaults.update(
        {
            "create_time_ms": now_ms,
            "unique_key": str(uuid.uuid4()),
            "start_seq": 0,
            "need_create_conversation": True,
            "recovery_option": {
                "is_recovery": False,
                "req_create_time_sec": now_ms // 1000,
                "append_sse_event_scene": 0,
            },
        }
    )
    routed_prompt = prompt
    if skill_route:
        route = SKILL_ROUTES[kind]
        if kind != "video":
            details: list[str] = []
            for label, key in (
                ("画幅", "ratio"),
                ("分辨率", "resolution"),
                ("模型", "model"),
                ("镜头运动", "camera_movement"),
            ):
                if options.get(key) not in (None, ""):
                    details.append(f"{label} {options[key]}")
            if kind == "audio" and options.get("duration") is not None:
                details.append(f"时长 {int(options['duration'])} 秒")
            suffix = f"（{', '.join(details)}）" if details else ""
            if kind == "audio":
                # 音频纯提示词驱动：不挂技能链接，技能列表也置空。
                routed_prompt = f"{_ROUTED_PROMPT_VERBS[kind]}：{prompt}{suffix}"
            else:
                # 文生图提示词不再出现技能链接；技能仍由 mention_skill_list 指定。
                routed_prompt = f"{prompt}{suffix}"
        if kind in ("image", "video"):
            routed_prompt = _with_implicit_default_note(routed_prompt)
        _log("info", f"routed_prompt kind={kind} text={_log_value(routed_prompt, 2000)}")
        defaults["general_task_param"] = _refresh_general_task_param(
            defaults.get("general_task_param"),
            local_message_id,
            local_conversation_id,
            ext_copy=False,
            shared_env_id=general_task_env_id,
        )
        conversation_init_ext = defaults.get("conversation_init_ext")
        if isinstance(conversation_init_ext, dict):
            agent_task_param = conversation_init_ext.get("agent_task_param")
            if agent_task_param is not None:
                conversation_init_ext["agent_task_param"] = _refresh_agent_task_param(
                    agent_task_param,
                    _request_workspace(local_conversation_id),
                )
        aggregate = defaults.get("aggregate_params")
        if not isinstance(aggregate, dict):
            aggregate = {}
            defaults["aggregate_params"] = aggregate
        mention_skills = [] if kind == "audio" else [route["name"]]
        aggregate.update(
            {
                "mention_skill_list": _json_dumps(mention_skills),
                "mention_plugin_list": "[]",
                "mention_ext": _json_dumps([{"skill": 1}] if mention_skills else []),
            }
        )
    text_block = {
        "block_type": 10000,
        "content": {
            "text_block": {
                "text": routed_prompt,
                "icon_url": "",
                "icon_url_dark": "",
                "summary": "",
            },
            "pc_event_block": "",
        },
        "block_id": block_id,
        "parent_id": "",
        "meta_info": [],
        "append_fields": [],
    }
    request_ext = copy.deepcopy(template_ext) if isinstance(template_ext, dict) else {}
    request_ext["answer_with_suggest"] = "0"
    if skill_route:
        request_ext.update({"resourcemention": "1", "is_finish": "1"})
        request_ext["general_task_param"] = _refresh_general_task_param(
            request_ext.get("general_task_param"),
            local_message_id,
            local_conversation_id,
            ext_copy=True,
            shared_env_id=general_task_env_id,
        )
    content_blocks = [text_block]
    references = options.get("reference_images")
    if references is not None:
        if not isinstance(references, list):
            raise DoubaoError("reference_images must be an array of uploaded images")
        attachments = copy.deepcopy(references)
        if not attachments:
            raise DoubaoError("reference_images must contain at least one uploaded image")
        for attachment in attachments:
            if not isinstance(attachment, dict) or attachment.get("type") not in (1, 2, 8):
                raise DoubaoError(
                    "reference image must be an uploaded image or video attachment"
                )
            if attachment.get("type") == 1:
                image = attachment.get("image")
                if not isinstance(image, dict) or not image.get("uri"):
                    raise DoubaoError("reference image is missing its uploaded URI")
            elif attachment.get("type") == 8:
                local_item = attachment.get("local_item")
                if not isinstance(local_item, dict) or not local_item.get("abs_path"):
                    raise DoubaoError("reference local file is missing its abs_path")
            else:
                media = attachment.get("media")
                if not isinstance(media, dict) or not media.get("resource_uri"):
                    raise DoubaoError("reference video is missing its uploaded URI")
            if attachment.get("upload_status") != 1:
                raise DoubaoError("reference upload is not complete")
        content_blocks.insert(
            0,
            {
                "block_type": 10052,
                "content": {
                    "attachment_block": {"attachments": attachments},
                    "pc_event_block": "",
                },
                "block_id": str(uuid.uuid4()),
                "parent_id": "",
                "meta_info": [],
                "append_fields": [],
            },
        )
    body = {
        "client_meta": client_meta,
        "messages": [
            {
                "local_message_id": local_message_id,
                "content_block": content_blocks,
                "message_status": 0,
            }
        ],
        "option": defaults,
        "user_context": [],
        "ext": request_ext,
    }
    if not skill_route:
        body["chat_ability"] = _json_dumps(ability)
    return apply_execution_environment_request(
        body, options.get("execution_environment")
    )


def _chat_message_text(content: Any, index: int) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get("type") not in (None, "text", "input_text"):
                    raise DoubaoError(
                        f"messages[{index}] only supports text content parts"
                    )
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
            else:
                raise DoubaoError(f"messages[{index}] has an invalid content part")
        return "".join(parts)
    if content is None:
        return ""
    raise DoubaoError(
        f"messages[{index}].content must be a string or an array of text parts"
    )


def split_chat_images(messages: Any) -> tuple[list[Any], list[str]]:
    """把对话里的图片部分（image_url / input_image，data URL 或 http(s)）拆出来。

    返回 (只剩文本的 messages, 图片地址列表)。图片由调用方上传成豆包附件后，
    以 images 参数交给 build_chat_request，按 10052 附件块随文本一起发送。
    """
    if not isinstance(messages, list):
        return messages, []
    image_urls: list[str] = []
    stripped: list[Any] = []
    for index, item in enumerate(messages):
        if not isinstance(item, dict) or not isinstance(item.get("content"), list):
            stripped.append(item)
            continue
        kept: list[Any] = []
        for part in item["content"]:
            if isinstance(part, dict) and part.get("type") in ("image_url", "input_image"):
                # 兼容 {image_url:{url}} / {image_url:"..."} / {url}
                value = part.get("image_url", part.get("url"))
                url = value.get("url") if isinstance(value, dict) else value
                if isinstance(url, str) and url.strip():
                    image_urls.append(url.strip())
                continue
            kept.append(part)
        content = kept if kept else "（见附件图片）"
        stripped.append({**item, "content": content})
    return stripped, image_urls


def _chat_prompt(messages: Any) -> str:
    if not isinstance(messages, list) or not messages:
        raise DoubaoError("messages must be a non-empty array")
    parsed: list[tuple[str, str]] = []
    for index, item in enumerate(messages):
        if not isinstance(item, dict):
            raise DoubaoError(f"messages[{index}] must be an object")
        role = str(item.get("role", "")).strip().lower()
        if role not in {"system", "user", "assistant"}:
            raise DoubaoError(
                "chat message role must be system, user, or assistant"
            )
        text = _chat_message_text(item.get("content"), index)
        if not text.strip():
            raise DoubaoError(f"messages[{index}].content must not be empty")
        parsed.append((role, text))
    if not any(role == "user" for role, _ in parsed):
        raise DoubaoError("messages must contain at least one user message")
    system_parts = [text.strip() for role, text in parsed if role == "system"]
    conversation = [(role, text.strip()) for role, text in parsed if role != "system"]
    if len(conversation) == 1 and conversation[0][0] == "user":
        prompt = conversation[0][1]
    else:
        lines = [
            ("用户：" if role == "user" else "助手：") + text
            for role, text in conversation
        ]
        prompt = (
            "以下是本次对话的上下文：\n\n"
            + "\n\n".join(lines)
            + "\n\n请基于以上上下文回复最后一条用户消息。"
        )
    if system_parts:
        prompt = "系统指令：\n" + "\n\n".join(system_parts) + "\n\n" + prompt
    return prompt


def _apply_chat_model(
    body: dict[str, Any],
    model_item_key: str,
    mode_id: str,
    reasoning_effort: str,
    item_id: str = "",
) -> dict[str, Any]:
    """把聊天框底部选择的模型写进请求：option 与 ext.general_task_param 两处同步。

    model_item_key 是豆包工作客户端模型选择器的条目 key（空串 = 账号默认）；
    item_id 是同一条目的 item_id，服务端按它路由（写入 need_deep_think / use_deep_think，
    只给 model_item_key 时服务端仍按"自动"处理）；mode_id / reasoning_effort 与客户端
    同名字段对齐，空串不覆盖模板原值。
    """
    if not (model_item_key or mode_id or reasoning_effort or item_id):
        return body
    option = body.get("option") if isinstance(body.get("option"), dict) else {}
    model_config = option.get("model_config")
    model_config = model_config if isinstance(model_config, dict) else {}
    if model_item_key:
        model_config["model_item_key"] = model_item_key
    option["model_config"] = model_config
    aggregate = option.get("aggregate_params")
    aggregate = aggregate if isinstance(aggregate, dict) else {}
    for key, value in (
        ("model_item_key", model_item_key),
        ("mode_id", mode_id),
        ("reasoning_effort", reasoning_effort),
    ):
        if value:
            aggregate[key] = value
    option["aggregate_params"] = aggregate
    init_ext = option.get("conversation_init_ext")
    init_ext = init_ext if isinstance(init_ext, dict) else {}
    for key, value in (
        ("model_item_key", model_item_key),
        ("mode_id", mode_id),
        ("reasoning_effort", reasoning_effort),
    ):
        if value:
            init_ext[key] = value
    if init_ext:
        option["conversation_init_ext"] = init_ext
    if item_id:
        option["need_deep_think"] = int(item_id) if item_id.isdigit() else item_id
    body["option"] = option

    ext = body.get("ext")
    if isinstance(ext, dict) and item_id:
        ext["use_deep_think"] = item_id
    raw_value = ext.get("general_task_param") if isinstance(ext, dict) else None
    if raw_value is None:
        return body
    was_json = isinstance(raw_value, str)
    try:
        value = json.loads(raw_value) if was_json else copy.deepcopy(raw_value)
    except json.JSONDecodeError:
        return body
    if not isinstance(value, dict):
        return body
    inner_config = value.get("model_config")
    inner_config = inner_config if isinstance(inner_config, dict) else {}
    if model_item_key:
        inner_config["model_item_key"] = model_item_key
    value["model_config"] = inner_config
    inner_aggregate = value.get("aggregate_params")
    inner_aggregate = inner_aggregate if isinstance(inner_aggregate, dict) else {}
    for key, item in (
        ("model_item_key", model_item_key),
        ("mode_id", mode_id),
        ("reasoning_effort", reasoning_effort),
    ):
        if item:
            inner_aggregate[key] = item
    value["aggregate_params"] = inner_aggregate
    ext["general_task_param"] = _json_dumps(value) if was_json else value
    return body


def build_chat_request(
    messages: Any,
    template: dict[str, Any] | None = None,
    bot_id: str = "",
    execution_environment: Any = "",
    model_item_key: str = "",
    mode_id: str = "",
    reasoning_effort: str = "",
    item_id: str = "",
    images: list[Any] | None = None,
) -> dict[str, Any]:
    prompt = _chat_prompt(messages)
    modern_template = (
        copy.deepcopy(template)
        if isinstance(template, dict) and "client_meta" in template
        else {}
    )
    template_ext = modern_template.get("ext")
    local_conversation_id = str(uuid.uuid4())
    local_message_id = str(uuid.uuid4())
    shared_env_id = str(uuid.uuid4())
    now_ms = int(time.time() * 1000)

    template_meta = modern_template.get("client_meta")
    client_meta = copy.deepcopy(template_meta) if isinstance(template_meta, dict) else {}
    local_permissions = client_meta.get("local_permissions")
    client_meta.update(
        {
            "local_conversation_id": local_conversation_id,
            "conversation_id": "",
            "last_section_id": "",
            "last_message_index": None,
            "local_permissions": local_permissions if isinstance(local_permissions, list) else [],
        }
    )
    if bot_id:
        client_meta["bot_id"] = bot_id
    else:
        client_meta.setdefault("bot_id", "")

    defaults = _request_defaults(now_ms)
    template_option = modern_template.get("option")
    if isinstance(template_option, dict):
        defaults.update(copy.deepcopy(template_option))
    defaults.update(
        {
            "create_time_ms": now_ms,
            "unique_key": str(uuid.uuid4()),
            "start_seq": 0,
            "need_create_conversation": True,
            "recovery_option": {
                "is_recovery": False,
                "req_create_time_sec": now_ms // 1000,
                "append_sse_event_scene": 0,
            },
        }
    )
    if defaults.get("general_task_param") is not None:
        defaults["general_task_param"] = _refresh_general_task_param(
            defaults.get("general_task_param"),
            local_message_id,
            local_conversation_id,
            ext_copy=False,
            shared_env_id=shared_env_id,
        )
    conversation_init_ext = defaults.get("conversation_init_ext")
    if isinstance(conversation_init_ext, dict):
        agent_task_param = conversation_init_ext.get("agent_task_param")
        if agent_task_param is not None:
            conversation_init_ext["agent_task_param"] = _refresh_agent_task_param(
                agent_task_param, _request_workspace(local_conversation_id)
            )
    aggregate = defaults.get("aggregate_params")
    if not isinstance(aggregate, dict):
        aggregate = {}
        defaults["aggregate_params"] = aggregate
    aggregate.update(
        {
            "mention_skill_list": "[]",
            "mention_plugin_list": "[]",
            "mention_ext": "[{}]",
        }
    )
    request_ext = copy.deepcopy(template_ext) if isinstance(template_ext, dict) else {}
    request_ext["answer_with_suggest"] = "0"
    request_ext.pop("resourcemention", None)
    if request_ext.get("general_task_param") is not None:
        request_ext["general_task_param"] = _refresh_general_task_param(
            request_ext.get("general_task_param"),
            local_message_id,
            local_conversation_id,
            ext_copy=True,
            shared_env_id=shared_env_id,
        )
    text_block = {
        "block_type": 10000,
        "content": {
            "text_block": {
                "text": prompt,
                "icon_url": "",
                "icon_url_dark": "",
                "summary": "",
            },
            "pc_event_block": "",
        },
        "block_id": str(uuid.uuid4()),
        "parent_id": "",
        "meta_info": [],
        "append_fields": [],
    }
    content_blocks = [text_block]
    # 对话附图：与带图对话抓包一致，图片放在 10052 附件块里，排在文本块之前。
    if images:
        for attachment in images:
            if not isinstance(attachment, dict) or attachment.get("type") != 1 \
                    or not isinstance(attachment.get("image"), dict) \
                    or not attachment["image"].get("uri"):
                raise DoubaoError("chat images must be uploaded image attachments")
        content_blocks.insert(
            0,
            {
                "block_type": 10052,
                "content": {"attachment_block": {"attachments": list(images)}, "pc_event_block": ""},
                "block_id": str(uuid.uuid4()),
                "parent_id": "",
                "meta_info": [],
                "append_fields": [],
            },
        )
    return apply_execution_environment_request(
        _apply_chat_model(
            {
                "client_meta": client_meta,
                "messages": [
                    {
                        "local_message_id": local_message_id,
                        "content_block": content_blocks,
                        "message_status": 0,
                    }
                ],
                "option": defaults,
                "user_context": [],
                "ext": request_ext,
            },
            model_item_key,
            mode_id,
            reasoning_effort,
            item_id,
        ),
        execution_environment,
    )


def _iter_chat_text_blocks(envelope: Any) -> Iterator[tuple[str, str]]:
    # 与 SSE 消费共用一份解析：拒绝判定要靠它拼出整句，两处写两份必然走偏。
    yield from iter_chat_text_blocks(envelope)


def _update_thread_local_message_id(raw_value: Any, local_message_id: str) -> Any:
    was_json = isinstance(raw_value, str)
    if was_json:
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            return raw_value
    else:
        value = copy.deepcopy(raw_value)
    if not isinstance(value, dict):
        return raw_value
    value["thread_local_message_id"] = [local_message_id]
    return _json_dumps(value) if was_json else value


def build_follow_up_request(
    previous_body: dict[str, Any],
    chain: dict[str, Any],
    text: str,
) -> dict[str, Any]:
    latest = _latest_chain_message(chain)
    conversation_id = str(latest.get("conversation_id", ""))
    section_id = str(latest.get("section_id", ""))
    if not conversation_id:
        raise DoubaoError("Cannot continue media interaction without conversation_id")
    try:
        message_index = int(latest.get("index_in_conv", 0))
    except (TypeError, ValueError):
        message_index = 0

    body = copy.deepcopy(previous_body)
    now_ms = int(time.time() * 1000)
    local_message_id = str(uuid.uuid4())
    client_meta = body.get("client_meta")
    if not isinstance(client_meta, dict):
        client_meta = {}
        body["client_meta"] = client_meta
    client_meta.update(
        {
            "local_conversation_id": "",
            "conversation_id": conversation_id,
            "last_section_id": section_id,
            "last_message_index": message_index,
        }
    )

    option = body.get("option")
    if not isinstance(option, dict):
        option = {}
        body["option"] = option
    option.update(
        {
            "create_time_ms": now_ms,
            "unique_key": str(uuid.uuid4()),
            "start_seq": 0,
            "need_create_conversation": False,
            "recovery_option": {
                "is_recovery": False,
                "req_create_time_sec": now_ms // 1000,
                "append_sse_event_scene": 0,
            },
        }
    )
    option.pop("conversation_init_ext", None)
    if "general_task_param" in option:
        option["general_task_param"] = _update_thread_local_message_id(
            option["general_task_param"], local_message_id
        )
    aggregate = option.get("aggregate_params")
    if isinstance(aggregate, dict):
        aggregate.update(
            {
                "mention_skill_list": "[]",
                "mention_plugin_list": "[]",
                "mention_ext": "[]",
            }
        )

    request_ext = body.get("ext")
    if not isinstance(request_ext, dict):
        request_ext = {}
        body["ext"] = request_ext
    request_ext.pop("resourcemention", None)
    if "general_task_param" in request_ext:
        request_ext["general_task_param"] = _update_thread_local_message_id(
            request_ext["general_task_param"], local_message_id
        )

    body["messages"] = [
        {
            "local_message_id": local_message_id,
            "content_block": [
                {
                    "block_type": 10000,
                    "content": {
                        "text_block": {
                            "text": text,
                            "icon_url": "",
                            "icon_url_dark": "",
                            "summary": "",
                        },
                        "pc_event_block": "",
                    },
                    "block_id": str(uuid.uuid4()),
                    "parent_id": "",
                    "meta_info": [],
                    "append_fields": [],
                }
            ],
            "message_status": 0,
        }
    ]
    body.pop("chat_ability", None)
    return body
