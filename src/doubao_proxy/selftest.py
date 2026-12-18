"""离线自检：请求构建、SSE 解析、媒体交互与 openapi 模式的快速回归。"""
from __future__ import annotations

import copy
import io
import json
import shlex
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from doubao_bdms_signer import profile_from_parity_log

from .client import DoubaoClient
from .config import Config
from .constants import (
    GENERAL_TASK_CANCEL,
    GENERAL_TASK_FAIL,
    GENERAL_TASK_FINISH,
    GENERAL_TASK_PAUSE,
    GENERAL_TASK_PROCESSING,
    IMAGE_GENERATE,
    IMAGE_SKILL_TYPE,
    VIDEO_GENERATE,
    VIDEO_SKILL_TYPE,
)
from .errors import DoubaoError
from .interaction import (
    _media_interaction_reply,
    _video_confirmation_requested,
)
from .protocol import (
    build_follow_up_request,
    build_request,
)
from .reference_media import _reference_image_name
from .runtime import ToolLocalRuntime
from .openapi import build_openapi_schema
from .sse import _collect_named_values, _scan_result, consume_sse
from .util import _cookie_value, _forwarded_headers, _json_dumps, _sanitize_query

def selftest() -> None:
    assert (
        GENERAL_TASK_CANCEL,
        GENERAL_TASK_FINISH,
        GENERAL_TASK_FAIL,
        GENERAL_TASK_PROCESSING,
        GENERAL_TASK_PAUSE,
    ) == (1, 2, 3, 4, 5)
    body = build_request(
        "video",
        "test prompt",
        {"model": "seedance_2.0_fast", "ratio": "16:9", "duration": 5},
    )
    ability = json.loads(body["chat_ability"])
    ability_param = json.loads(ability["ability_param"])
    assert ability["ability_type"] == VIDEO_SKILL_TYPE
    assert ability_param["ability_type"] == VIDEO_GENERATE
    assert ability_param["ability_param"]["duration"] == 5
    sent_prompt = body["messages"][0]["content_block"][0]["content"]["text_block"]["text"]
    assert sent_prompt == (
        "生成一段视频：test prompt （模型：seedance_2.0_fast，时长：5秒，画幅：16:9）\n"
        "【重要】 ：遇到不明确的参数或信息不全时，按默认的值生成，不要提供选项让我选择。"
    )
    assert body["messages"][0]["message_status"] == 0

    reference = {
        "type": 1,
        "identifier": "reference-fixture",
        "image": {
            "name": "reference.png",
            "uri": "tos-cn-i-a9rns2rl98/reference.png",
            "image_ori": {
                "url": "",
                "width": 768,
                "height": 768,
                "format": "png",
                "url_formats": {},
            },
        },
        "parse_state": 0,
        "review_state": 1,
        "upload_status": 1,
        "progress": 100,
    }
    reference_two = copy.deepcopy(reference)
    reference_two["identifier"] = "reference-fixture-two"
    reference_two["image"] = copy.deepcopy(reference["image"])
    reference_two["image"]["name"] = "reference-two.png"
    reference_two["image"]["uri"] = "tos-cn-i-a9rns2rl98/reference-two.png"
    reference_options = {"reference_images": [reference, reference_two]}
    original_reference_options = copy.deepcopy(reference_options)
    for kind in ("image", "video"):
        referenced = build_request(kind, "reference test", reference_options)
        blocks = referenced["messages"][0]["content_block"]
        assert blocks[0]["block_type"] == 10052
        assert blocks[0]["content"]["attachment_block"]["attachments"] == [reference, reference_two]
        assert blocks[1]["block_type"] == 10000
    assert reference_options == original_reference_options
    assert _reference_image_name("reference.PNG", "application/octet-stream") == (
        "reference.PNG",
        ".png",
    )
    for invalid_reference in (
        {"type": 1, "image": {}, "upload_status": 1},
        {"type": 1, "image": {"uri": "fixture.png"}, "upload_status": 0},
    ):
        try:
            build_request(
                "image", "reference test", {"reference_images": [invalid_reference]}
            )
        except DoubaoError:
            pass
        else:
            raise AssertionError("invalid reference image accepted")
    try:
        build_request("image", "reference test", {"reference_images": []})
    except DoubaoError:
        pass
    else:
        raise AssertionError("empty reference image array accepted")

    scanned_reference = {
        "urls": [],
        "media_urls": [],
        "video_urls": [],
        "media_ids": [],
        "texts": [],
        "errors": [],
    }
    _scan_result(
        {
            "messages": [
                {
                    "user_type": 1,
                    "content_block": [
                        {"content": {"image_url": "https://example.test/input.png"}}
                    ],
                },
                {
                    "user_type": 2,
                    "content_block": [
                        {"content": {"image_url": "https://example.test/output.png"}}
                    ],
                },
            ]
        },
        scanned_reference,
        "chain",
    )
    assert "https://example.test/input.png" not in scanned_reference["media_urls"]
    assert "https://example.test/output.png" in scanned_reference["media_urls"]
    schema = build_openapi_schema("test-token")
    assert "/v1/reference-images" in schema["paths"]
    assert "/v1/audio/generations" in schema["paths"]
    assert "/v1/chat/completions" in schema["paths"]
    assert "reference_images" in schema["components"]["schemas"]["ImageRequest"][
        "properties"
    ]

    template_ability = {
        "client_meta": {},
        "chat_ability": _json_dumps(
            {
                "ability_type": IMAGE_SKILL_TYPE,
                "ability_param": _json_dumps(
                    {
                        "ability_type": IMAGE_GENERATE,
                        "ability_param": {"model": "template-model", "vendor_flag": 1},
                    }
                ),
            }
        ),
    }
    templated = build_request("image", "new prompt", {"ratio": "1:1"}, template_ability)
    merged_outer = json.loads(templated["chat_ability"])
    merged_inner = json.loads(merged_outer["ability_param"])
    assert merged_inner["ability_param"]["model"] == "template-model"
    assert merged_inner["ability_param"]["vendor_flag"] == 1

    work_template = {
        "client_meta": {},
        "option": {
            "aggregate_params": {},
            "general_task_param": {},
        },
        "ext": {"general_task_param": "{}"},
    }
    routed = build_request("image", "new prompt", {"resolution": "2k"}, work_template)
    assert "chat_ability" not in routed
    assert routed["ext"]["resourcemention"] == "1"
    assert "skill://" not in routed["messages"][0]["content_block"][0][
        "content"
    ]["text_block"]["text"]
    assert json.loads(routed["option"]["aggregate_params"]["mention_skill_list"]) == [
        "seedream-50"
    ]
    task_template = {
        "client_meta": {},
        "option": {
            "unique_key": "already-used",
            "conversation_init_ext": {
                "agent_task_param": _json_dumps({"workspace": "/old/workspace"})
            },
            "aggregate_params": {},
            "general_task_param": {
                "client_option": {
                    "client_env_id": "old-env",
                    "sandbox_id": "old-sandbox",
                    "workspace": "/old/workspace",
                    "shared_folder_path": ["/old/workspace", "/keep/shared"],
                },
                "agent_task_param": {"workspace": "/old/workspace"},
            },
        },
        "ext": {
            "general_task_param": _json_dumps(
                {
                    "client_option": {
                        "client_env_id": "old-env",
                        "sandbox_id": "old-deferred-sandbox",
                        "sandbox_env_id": "old-sandbox-env",
                        "workspace": "/old/workspace",
                        "shared_folder_path": ["/old/workspace"],
                    },
                    "agent_task_param": {"workspace": "/old/workspace"},
                }
            )
        },
    }
    refreshed = build_request("image", "new prompt", {}, task_template)
    option_task = refreshed["option"]["general_task_param"]
    ext_task = json.loads(refreshed["ext"]["general_task_param"])
    assert option_task["client_option"]["client_env_id"] != "old-env"
    assert (
        option_task["client_option"]["client_env_id"]
        == ext_task["client_option"]["client_env_id"]
    )
    assert option_task["client_option"]["sandbox_id"].startswith("sandbox-")
    assert ext_task["client_option"]["sandbox_id"].startswith("deferred-sandbox-")
    assert ext_task["client_option"]["sandbox_env_id"] != "old-sandbox-env"
    assert (
        option_task["client_option"]["workspace"]
        == ext_task["client_option"]["workspace"]
    )
    assert refreshed["option"]["unique_key"] != "already-used"
    init_agent_task = json.loads(
        refreshed["option"]["conversation_init_ext"]["agent_task_param"]
    )
    assert init_agent_task["workspace"] == option_task["client_option"]["workspace"]

    video_routed = build_request(
        "video",
        "video prompt",
        {"model": "seedance_2.5", "ratio": "16:9", "duration": 5},
        task_template,
    )
    confirmation_chain = {
        "messages": [
            {
                "conversation_id": "conv-video",
                "section_id": "section-video",
                "index_in_conv": "2",
                "user_type": 2,
                "content_block": [
                    {
                        "content": {
                            "text_block": {
                                "text": "以上是生成前确认信息，是否按以上信息生成？"
                            }
                        }
                    }
                ],
            }
        ]
    }
    assert _video_confirmation_requested(confirmation_chain)
    follow_up = build_follow_up_request(
        video_routed,
        confirmation_chain,
        "按要求生成",
    )
    assert follow_up["client_meta"]["local_conversation_id"] == ""
    assert follow_up["client_meta"]["conversation_id"] == "conv-video"
    assert follow_up["client_meta"]["last_section_id"] == "section-video"
    assert follow_up["client_meta"]["last_message_index"] == 2
    assert follow_up["option"]["need_create_conversation"] is False
    assert "conversation_init_ext" not in follow_up["option"]
    assert json.loads(
        follow_up["option"]["aggregate_params"]["mention_skill_list"]
    ) == []
    follow_message = follow_up["messages"][0]
    assert follow_message["content_block"][0]["content"]["text_block"]["text"] == "按要求生成"
    assert (
        follow_up["option"]["general_task_param"]["thread_local_message_id"]
        == [follow_message["local_message_id"]]
    )
    assert (
        follow_up["option"]["general_task_param"]["client_option"]["workspace"]
        == video_routed["option"]["general_task_param"]["client_option"]["workspace"]
    )
    assert "chat_ability" not in follow_up

    audio_routed = build_request(
        "audio",
        '男性 (青年): "你好呀!"',
        {"duration": 30},
        task_template,
    )
    audio_text = audio_routed["messages"][0]["content_block"][0]["content"][
        "text_block"
    ]["text"]
    assert "skill://" not in audio_text
    assert audio_text.startswith("生成一段音频：")
    assert "时长 30 秒" in audio_text
    assert json.loads(audio_routed["option"]["aggregate_params"]["mention_skill_list"]) == []
    assert json.loads(audio_routed["option"]["aggregate_params"]["mention_ext"]) == []
    assert "chat_ability" not in audio_routed
    for invalid_duration in (0, 121, "abc"):
        try:
            build_request("audio", "音频", {"duration": invalid_duration})
        except DoubaoError:
            pass
        else:
            raise AssertionError("invalid audio duration accepted")
    try:
        build_request("audio", "音频", {})
    except DoubaoError as exc:
        assert "skill-route" in str(exc)
    else:
        raise AssertionError("audio request accepted without skill-route template")

    class FastConfirmationConfig:
        timeout = 1
        tool_device_id = "device-fast-confirm"

    fast_confirmation_client = object.__new__(DoubaoClient)
    fast_confirmation_client.config = FastConfirmationConfig()
    fast_confirmation_client._active_tool_runtime = None
    fast_confirmation_client._post_json = lambda path, request: {"tasks": []}
    fast_confirmation_client._pull_chain = lambda conversation_id: confirmation_chain
    fast_confirmation_result = {
        "urls": [],
        "media_urls": [],
        "video_urls": [],
        "media_ids": [],
        "texts": [],
        "errors": [],
    }
    fast_confirmation_agent = fast_confirmation_client._run_general_agent(
        "thread-fast-confirm",
        confirmation_conversation_id="conv-video",
        confirmation_result=fast_confirmation_result,
    )
    assert fast_confirmation_agent["status"] == "confirmation_requested"
    assert fast_confirmation_agent["polls"] == 1
    assert fast_confirmation_agent["confirmation_source"] == "heartbeat_chain"
    assert fast_confirmation_agent["confirmation_chain"] is confirmation_chain

    # The agent asks for network-download permission before extending/editing
    # a reference video; the adapter must default to the first (allow) option.
    download_question = (
        "我先读取视频创作技能，确认延长视频的正确调用方式。\n"
        "我先下载参考视频，确认它的画面比例和内容，再调用延长工具。\n"
        "是否允许从网络下载视频文件并保存至本地？\n"
        "两个选项：允许， 拒绝"
    )
    download_permission_chain = {
        "messages": [
            {
                "conversation_id": "conv-video",
                "section_id": "section-video",
                "index_in_conv": "4",
                "user_type": 2,
                "content_block": [
                    {"content": {"text_block": {"text": download_question}}}
                ],
            }
        ]
    }
    assert _video_confirmation_requested(download_permission_chain)
    assert _media_interaction_reply(download_permission_chain) == "允许"
    permission_follow_up = build_follow_up_request(
        video_routed,
        download_permission_chain,
        "允许",
    )
    assert permission_follow_up["client_meta"]["conversation_id"] == "conv-video"
    assert (
        permission_follow_up["messages"][0]["content_block"][0]["content"][
            "text_block"
        ]["text"]
        == "允许"
    )

    # 2026-10-30 生产实测变体：选项独立成行，无「两个选项：」引导。
    bare_question = (
        "是否允许下载参考视频到临时目录？\n"
        "允许\n"
        "拒绝"
    )
    bare_permission_chain = {
        "messages": [
            {
                "conversation_id": "conv-video",
                "section_id": "section-video",
                "index_in_conv": "5",
                "user_type": 2,
                "content_block": [
                    {"content": {"text_block": {"text": bare_question}}}
                ],
            }
        ]
    }
    assert _video_confirmation_requested(bare_permission_chain)
    assert _media_interaction_reply(bare_permission_chain) == "允许"

    sample = "".join(
        (
            "event: FETCH_STREAM\nid: 7\ndata: "
            + _json_dumps({"fetch_key": "task-1", "fetch_type": 2, "append_scene": 10})
            + "\n\n",
            "event: STREAM_MSG_NOTIFY\nid: 8\ndata: "
            + _json_dumps({"message": {"image_url": "https://example.test/image.png"}})
            + "\n\n",
            "event: SSE_REPLY_END\nid: 9\ndata: {}\n\n",
        )
    )
    result = consume_sse(io.BytesIO(sample.encode("utf-8")))
    assert result["task_id"] == "task-1"
    assert result["media_urls"] == ["https://example.test/image.png"]
    assert result["last_event_id"] == "9"
    assert result["finished"] is True
    early_result = consume_sse(
        io.BytesIO(
            (
                'event: FULL_MSG_NOTIFY\ndata: {"conversation_id":"conv-1"}\n\n'
                'event: STREAM_ERROR\ndata: {"message":"too late"}\n\n'
            ).encode("utf-8")
        ),
        stop_after_downlink=True,
    )
    assert early_result["conversation_id"] == "conv-1"
    assert early_result["errors"] == []
    protocol_error_result = consume_sse(
        io.BytesIO(
            (
                "event: STREAM_MSG_NOTIFY\n"
                'data: {"message":{"ext":{"expose_reason":'
                '"agent_err_real_answer, code:623020014, msg:task already started",'
                '"finish_reason_chat":"agent_err:completion"}}}\n\n'
            ).encode("utf-8")
        )
    )
    assert len(protocol_error_result["errors"]) == 2
    assert protocol_error_result["errors"][0]["field"].endswith("expose_reason")
    decorative_result = consume_sse(
        io.BytesIO(
            (
                "event: STREAM_MSG_NOTIFY\n"
                'data: {"message":{"icon_url":"https://example.test/icon.png"}}\n\n'
            ).encode("utf-8")
        )
    )
    assert decorative_result["urls"] == ["https://example.test/icon.png"]
    assert decorative_result["media_urls"] == []
    video_media_result = consume_sse(
        io.BytesIO(
            (
                "event: STREAM_MSG_NOTIFY\n"
                'data: {"message":{"cover_url":"https://example.test/cover.png",'
                '"output_video_id":"video-1",'
                '"video_url":"https://example.test/final.mp4"}}\n\n'
            ).encode("utf-8")
        )
    )
    assert "https://example.test/cover.png" in video_media_result["media_urls"]
    assert video_media_result["video_urls"] == ["https://example.test/final.mp4"]
    assert video_media_result["media_ids"] == ["video-1"]
    audio_media_result = consume_sse(
        io.BytesIO(
            (
                "event: STREAM_MSG_NOTIFY\n"
                'data: {"message":{"audio_url":"https://example.test/clip.mp3"}}\n\n'
            ).encode("utf-8")
        )
    )
    assert audio_media_result["audio_urls"] == ["https://example.test/clip.mp3"]
    assert audio_media_result["media_urls"] == ["https://example.test/clip.mp3"]
    sanitized = _sanitize_query("aid=1&msToken=secret&a_bogus=secret&web_id=2")
    assert "msToken" not in sanitized and "a_bogus" not in sanitized
    assert "aid=1" in sanitized and "scene=chatsse" in sanitized
    assert _cookie_value("sessionid=test; msToken=fixed-token", "msToken") == "fixed-token"
    forwarded = _forwarded_headers(
        {
            "User-Agent": "Fixed-UA",
            "Agw-Js-Conv": "str, str",
            "Content-Type": "application/json",
            "Last-Event-ID": "undefined",
            "x-flow-trace": "stale",
        }
    )
    assert forwarded == {"User-Agent": "Fixed-UA"}
    assert _collect_named_values(
        {"card": '{"threadId":"thread-1"}', "thread_id": "thread-2"},
        {"threadid", "generaltaskthreadid"},
    ) == ["thread-1", "thread-2"]

    profile = profile_from_parity_log(
        Path(__file__).resolve().parents[2]
        / "work"
        / "bdms-helper-parity-20260927.jsonl"
    )
    signed_config = Config(
        base_url="https://www.doubao.com",
        query="aid=1044603&scene=chatsse",
        headers={"User-Agent": "Fixed-UA"},
        cookie="sessionid=test; msToken=fixed-token",
        timeout=1,
        body_template=None,
        transport="http",
        cdp_url="http://127.0.0.1:9222",
        cdp_target_id="",
        bot_id="test-bot",
        generation_mode="protocol",
        bdms_profile=profile.to_mapping(),
        bdms_page_id=26930,
        bdms_aid=0,
        bdms_sdk_version="1.0.1.20-alpha.14",
        ms_token="",
        user_agent="",
        tool_local_enabled=False,
        tool_device_id="",
        tool_workspace_root="",
    )
    signed_client = DoubaoClient(signed_config)
    signed_request = signed_client._prepare_http_request(
        "/chat/completion", {"unicode": "测试"}, "text/event-stream"
    )
    signed_query = dict(parse_qsl(urlsplit(signed_request.full_url).query))
    assert signed_query["msToken"] == "fixed-token"
    assert 160 <= len(signed_query["a_bogus"]) <= 256
    assert signed_request.data == _json_dumps({"unicode": "测试"}).encode("utf-8")
    assert signed_client._signer is not None and signed_client._signer.counter == 1
    signed_client.config.body_template = {"client_meta": {"bot_id": "template-bot"}}
    signed_client._bot_id = ""
    assert signed_client._resolve_bot_id() == "template-bot"
    tool_request = signed_client._prepare_http_request(
        "/samantha/tool/client_heartbeat",
        {"task_ids": ["task-1"], "client_id": "device-1", "tools": [], "scene": 1},
        "application/json",
    )
    tool_query = dict(parse_qsl(urlsplit(tool_request.full_url).query))
    assert "scene" not in tool_query

    with tempfile.TemporaryDirectory() as temporary_root:
        signed_config.tool_workspace_root = temporary_root
        signed_config.tool_device_id = "0123456789abcdef"
        runtime = ToolLocalRuntime(signed_client)
        workspace_result = runtime._apply_workspace(
            {
                "request_id": "request-1",
                "workspace": {"root": temporary_root},
                "operations": [
                    {"type": "ensure_dir", "path": ".skills/sample"},
                    {
                        "type": "write_file",
                        "path": ".skills/sample/SKILL.md",
                        "mode": "replace",
                        "content": "---\nname: sample\n---\n",
                        "sequence": 1790502348533701324,
                    },
                ],
            }
        )
        assert workspace_result["status"] == "success"
        assert workspace_result["workspace_ready"] is True
        assert workspace_result["operation_results"][1]["sequence"] == int(
            float(1790502348533701324)
        )
        read_body = runtime._read_result(
            {
                "id": "tool-1",
                "name": "Read",
                "input": _json_dumps(
                    {
                        "file_path": str(
                            Path(temporary_root) / ".skills/sample/SKILL.md"
                        ),
                        "offset": 1,
                        "limit": 1,
                    }
                ),
                "option": {
                    "read_config": _json_dumps(
                        {"read_protocol_v2": "1", "includeLineNumbers": True}
                    )
                },
            },
            "sandbox-1",
        )
        assert read_body["tool_result"]["isError"] is False
        read_success = read_body["tool_result"]["structured_result"]["data"][
            "read_success_text"
        ]
        assert read_success["body"] == "1\t---"
        assert read_success["total_lines"] == 3
        assert read_success["truncated"] is True
        glob_body = runtime._glob_result(
            {
                "id": "tool-2",
                "name": "Glob",
                "input": _json_dumps(
                    {"pattern": str(Path(temporary_root) / ".skills/*/SKILL.md")}
                ),
                "option": {
                    "glob_config": _json_dumps(
                        {"max_results": 500, "include_directories": False}
                    )
                },
            },
            "sandbox-1",
        )
        glob_result = glob_body["tool_result"]["structured_result"]
        assert glob_result["scene"] == "glob.success.matched", glob_result
        assert glob_result["data"]["glob_success_matched"]["matched_count"] == 1
        bash_body = runtime._bash_result(
            {
                "id": "tool-3",
                "name": "Bash",
                "input": _json_dumps({"command": f"ls {shlex.quote(temporary_root)}"}),
            },
            "sandbox-1",
        )
        bash_result = bash_body["tool_result"]["structured_result"]
        assert bash_result["scene"] == "bash.success.exited"
        assert bash_result["data"]["bash_success_exited"]["exit_code"] == 0
    print("selftest: ok")
