"""OpenAPI 文档：/openapi.json 的 schema 与 /docs 的 Swagger 页面。"""
from __future__ import annotations

from typing import Any

SWAGGER_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Doubao HTTP Media Adapter</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css">
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>SwaggerUIBundle({url:'/openapi.json',dom_id:'#swagger-ui',deepLinking:true});</script>
</body>
</html>
"""


def build_openapi_schema(proxy_token: str) -> dict[str, Any]:
    security = [{"bearerAuth": []}] if proxy_token else []
    json_body = {"required": True, "content": {"application/json": {}}}
    success = {"200": {"description": "Success"}}
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "Doubao HTTP Media Adapter",
            "version": "1.2.0",
            "description": "豆包工作生图、生视频、生音频与文本对话本地 HTTP 适配器",
        },
        "paths": {
            "/health": {
                "get": {
                    "summary": "健康检查",
                    "responses": success,
                }
            },
            "/v1/auth-check": {
                "get": {
                    "summary": "校验本地 Bearer token",
                    "description": "只校验 Authorization 头是否匹配 DOUBAO_PROXY_TOKEN，不访问上游。",
                    "security": security,
                    "responses": success,
                }
            },
            "/v1/probe": {
                "post": {
                    "summary": "探测真实上游连接",
                    "security": security,
                    "requestBody": json_body,
                    "responses": success,
                }
            },
            "/v1/reference-images": {
                "post": {
                    "summary": "上传生成任务使用的参考图",
                    "description": "上传 PNG、JPEG 或 WebP 原始二进制，返回可放入 reference_images 的附件对象。",
                    "security": security,
                    "parameters": [
                        {
                            "name": "filename",
                            "in": "query",
                            "required": True,
                            "schema": {"type": "string", "example": "reference.png"},
                        }
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/octet-stream": {
                                "schema": {"type": "string", "format": "binary"}
                            },
                            "image/png": {
                                "schema": {"type": "string", "format": "binary"}
                            },
                            "image/jpeg": {
                                "schema": {"type": "string", "format": "binary"}
                            },
                            "image/webp": {
                                "schema": {"type": "string", "format": "binary"}
                            },
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "上传成功",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/ReferenceImageUploadResponse"
                                    }
                                }
                            },
                        }
                    },
                }
            },
            "/v1/images/generations": {
                "post": {
                    "summary": "生成图片",
                    "security": security,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ImageRequest"},
                                "example": {
                                    "prompt": "透明蓝色玻璃杯放在白色桌面上，柔和自然光，不要文字和水印",
                                    "ratio": "1:1",
                                    "resolution": "2k",
                                },
                            }
                        },
                    },
                    "responses": success,
                }
            },
            "/v1/videos/generations": {
                "post": {
                    "summary": "生成视频",
                    "security": security,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/VideoRequest"},
                                "example": {
                                    "prompt": "蓝色金属保温杯放在白色桌面上，镜头缓慢环绕，柔和自然光",
                                    "model": "seedance_2.5",
                                    "ratio": "16:9",
                                    "duration": 5,
                                    "resolution": "720p",
                                },
                            }
                        },
                    },
                    "responses": success,
                }
            },
            "/v1/videos/play-info": {
                "post": {
                    "summary": "查询视频播放信息",
                    "security": security,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/PlayInfoRequest"}
                            }
                        },
                    },
                    "responses": success,
                }
            },
            "/v1/audio/generations": {
                "post": {
                    "summary": "生成音频（Seed Audio 1.0，支持参考音频）",
                    "security": security,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/AudioRequest"},
                                "example": {
                                    "model": "seed-audio-1.0",
                                    "text_prompt": "沉稳的中年男性，语速缓慢，像在念独白：\"那一年，我第一次见到海\"",
                                    "references": [
                                        {"audio_url": "https://example.test/voice.wav"}
                                    ],
                                    "audio_config": {"format": "wav", "speech_rate": -10},
                                },
                            }
                        },
                    },
                    "responses": success,
                }
            },
            "/v1/chat/completions": {
                "post": {
                    "summary": "文本对话（OpenAI 兼容）",
                    "description": (
                        "把 messages 按顺序拼接为一次上游对话；接口无状态，不保留多轮会话。"
                        "stream=true 时返回 text/event-stream，每行 data 为 chat.completion.chunk，"
                        "以 data: [DONE] 结束。"
                    ),
                    "security": security,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ChatRequest"},
                                "example": {
                                    "model": "doubao-work",
                                    "messages": [
                                        {"role": "system", "content": "你是一个简洁的中文助手。"},
                                        {"role": "user", "content": "用一句话介绍豆包工作适配器。"},
                                    ],
                                    "stream": False,
                                },
                            }
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "JSON 响应或 SSE 流",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/ChatCompletionResponse"
                                    }
                                },
                                "text/event-stream": {
                                    "schema": {"type": "string"}
                                },
                            },
                        }
                    },
                }
            },
        },
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"}
            },
            "schemas": {
                "ImageRequest": {
                    "type": "object",
                    "required": ["prompt"],
                    "properties": {
                        "prompt": {"type": "string"},
                        "model": {"type": "string"},
                        "style": {"type": "string"},
                        "ratio": {"type": "string", "example": "1:1"},
                        "resolution": {"type": "string", "example": "2k"},
                        "watermark": {"type": "boolean", "default": False, "description": "false 返回画布原始资源；获取失败时明确报错，不回退到带水印资源。"},
                        "reference_images": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"$ref": "#/components/schemas/ReferenceImage"},
                        },
                    },
                },
                "VideoRequest": {
                    "type": "object",
                    "required": ["prompt"],
                    "properties": {
                        "prompt": {"type": "string"},
                        "model": {"type": "string", "example": "seedance_2.5"},
                        "ratio": {"type": "string", "example": "16:9"},
                        "duration": {
                            "type": "integer",
                            "example": 5,
                            "description": "4–30 秒；-1 表示自动：有参考视频时对齐输入视频时长，否则由模型自选。",
                        },
                        "resolution": {"type": "string", "example": "720p"},
                        "watermark": {"type": "boolean", "default": False, "description": "false 返回画布无水印播放流。"},
                        "camera_movement": {"type": "string"},
                        "reference_images": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"$ref": "#/components/schemas/ReferenceImage"},
                        },
                    },
                },
                "ReferenceImage": {
                    "type": "object",
                    "description": "由 POST /v1/reference-images 返回的 attachment 对象，请原样传回。",
                    "required": ["type", "identifier", "image", "upload_status"],
                    "properties": {
                        "type": {"type": "integer", "enum": [1]},
                        "identifier": {"type": "string"},
                        "image": {
                            "type": "object",
                            "required": ["name", "uri"],
                            "properties": {
                                "name": {"type": "string"},
                                "uri": {"type": "string"},
                                "image_ori": {"type": "object"},
                            },
                        },
                        "parse_state": {"type": "integer"},
                        "review_state": {"type": "integer"},
                        "upload_status": {"type": "integer", "enum": [1]},
                        "progress": {"type": "integer"},
                    },
                },
                "ReferenceImageUploadResponse": {
                    "type": "object",
                    "required": ["attachment", "filename", "size"],
                    "properties": {
                        "attachment": {"$ref": "#/components/schemas/ReferenceImage"},
                        "filename": {"type": "string"},
                        "size": {"type": "integer"},
                    },
                },
                "AudioReference": {
                    "type": "object",
                    "description": (
                        "参考音频项：speaker、audio_data、audio_url 三选一。"
                        "audio_url/audio_data 会上传为豆包会话附件，"
                        "text_prompt 里用 @音频N 引用。"
                    ),
                    "properties": {
                        "speaker": {
                            "type": "string",
                            "description": "内置音色标识，作为提示词里的音色说明下发。",
                        },
                        "audio_data": {
                            "type": "string",
                            "description": (
                                "Base64 或 Base64 data URL；wav/mp3/pcm/ogg_opus，"
                                "单个不超过 10 MiB、30 秒。"
                            ),
                        },
                        "audio_url": {
                            "type": "string",
                            "description": "http(s) 音频地址；同样限制 wav/mp3/pcm/ogg_opus、10 MiB、30 秒。",
                        },
                    },
                    "additionalProperties": False,
                },
                "AudioConfig": {
                    "type": "object",
                    "properties": {
                        "format": {
                            "type": "string",
                            "enum": ["wav"],
                            "description": "Seed Audio 技能只交付 wav；其他格式返回 400。",
                        },
                        "sample_rate": {
                            "type": "integer",
                            "description": "作为提示词参数下发，实际采样率由技能输出决定。",
                        },
                        "speech_rate": {
                            "type": "number",
                            "description": "语速参数，负数更慢，正数更快。",
                        },
                        "loudness_rate": {
                            "type": "number",
                            "description": "音量参数。",
                        },
                        "pitch_rate": {
                            "type": "number",
                            "description": "音高参数。",
                        },
                        "enable_subtitle": {
                            "type": "boolean",
                            "description": "暂不支持；传 true 返回 400。",
                        },
                    },
                    "additionalProperties": False,
                },
                "AudioRequest": {
                    "type": "object",
                    "required": ["text_prompt"],
                    "properties": {
                        "model": {
                            "type": "string",
                            "description": "模型标识，默认 seed-audio-1.0。",
                        },
                        "text_prompt": {
                            "type": "string",
                            "maxLength": 3000,
                            "description": (
                                "音频描述本体：台词、旁白、环境声、音效、音乐或复合场景；"
                                "多角色对话用「角色：\"台词\"」形式整段传入；"
                                "参考音频用 @音频N 引用。"
                            ),
                        },
                        "prompt": {
                            "type": "string",
                            "description": "text_prompt 的兼容别名。",
                        },
                        "input": {
                            "type": "string",
                            "description": "text_prompt 的兼容别名。",
                        },
                        "references": {
                            "type": "array",
                            "maxItems": 3,
                            "items": {"$ref": "#/components/schemas/AudioReference"},
                            "description": "参考音频，最多 3 个；speaker 与音频引用可混用。",
                        },
                        "audio_config": {"$ref": "#/components/schemas/AudioConfig"},
                        "duration": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 120,
                            "description": "兼容字段：目标音频时长（秒）。",
                        },
                    },
                },
                "ChatMessage": {
                    "type": "object",
                    "required": ["role", "content"],
                    "properties": {
                        "role": {
                            "type": "string",
                            "enum": ["system", "user", "assistant"],
                        },
                        "content": {
                            "oneOf": [
                                {"type": "string"},
                                {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "type": {
                                                "type": "string",
                                                "enum": ["text", "input_text"],
                                            },
                                            "text": {"type": "string"},
                                        },
                                    },
                                },
                            ]
                        },
                    },
                },
                "ChatRequest": {
                    "type": "object",
                    "required": ["messages"],
                    "properties": {
                        "model": {
                            "type": "string",
                            "description": "仅回显到响应，不影响上游路由。",
                        },
                        "messages": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"$ref": "#/components/schemas/ChatMessage"},
                        },
                        "stream": {
                            "type": "boolean",
                            "default": False,
                            "description": "true 返回 SSE 流；仅支持 text 内容片段。",
                        },
                    },
                },
                "ChatCompletionResponse": {
                    "type": "object",
                    "required": ["id", "object", "created", "model", "choices"],
                    "properties": {
                        "id": {"type": "string"},
                        "object": {"type": "string", "const": "chat.completion"},
                        "created": {"type": "integer"},
                        "model": {"type": "string"},
                        "choices": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "index": {"type": "integer"},
                                    "message": {
                                        "type": "object",
                                        "properties": {
                                            "role": {"type": "string"},
                                            "content": {"type": "string"},
                                        },
                                    },
                                    "finish_reason": {"type": "string"},
                                },
                            },
                        },
                        "usage": {
                            "type": "object",
                            "description": "上游不返回 token 用量，当前固定为 0。",
                            "properties": {
                                "prompt_tokens": {"type": "integer"},
                                "completion_tokens": {"type": "integer"},
                                "total_tokens": {"type": "integer"},
                            },
                        },
                    },
                },
                "PlayInfoRequest": {
                    "type": "object",
                    "required": ["vid"],
                    "properties": {"vid": {"type": "string"}},
                },
            },
        },
    }
