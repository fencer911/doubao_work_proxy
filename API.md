# HTTP API 契约

> **已废弃（适配器 API）**：自网关模式起，`serve` 只挂载 [doubao_proxy/gateway.py](src/doubao_proxy/gateway.py) 的 Ark 风格路由，本文描述的 `/v1/reference-images`、`/v1/probe`、`/v1/videos/play-info`、`/v1/auth-check`、`/docs`、`/openapi.json`、Playground、`/files/*` 一律返回 `410 DeprecatedApi`。网关路由、鉴权与多账号配置见 [README.md「网关模式」](README.md#网关模式)。本文仅作历史参考。

默认基地址：`http://127.0.0.1:8765`。当前局域网实例：`http://192.168.0.130:8765`。

机器可读定义见 [openapi.yaml](openapi.yaml)。本文记录实现中的运行语义和上游边界。

## 通用约定

- 除参考图上传外，所有 POST 请求使用 UTF-8 JSON object，body 大小为 1 byte 至 1 MiB。
- `POST /v1/reference-images` 接收图片原始二进制，大小为 1 byte 至 20 MiB。
- 响应为 `application/json; charset=utf-8`，并带 `Cache-Control: no-store`；`/v1/chat/completions` 在 `stream=true` 时返回 `text/event-stream`。
- 生成调用是同步长请求，不是提交任务后立即返回的异步 API。
- HTTP `200` 不等于生成成功，必须检查业务字段 `status`、`errors` 和目标媒体数组。
- HTTP 接口未给图片/视频参数设置默认值；本文的“推荐值”是已验证调用值。CLI 客户端会设置推荐值。

## 鉴权

未设置 `DOUBAO_PROXY_TOKEN` 时，本地 POST 接口不校验调用方 token。设置后，每个 POST 请求必须包含：

```http
Authorization: Bearer <DOUBAO_PROXY_TOKEN>
```

`GET /health` 当前不校验该 token，不应在健康响应中暴露凭据或账号信息。服务默认只绑定回环地址；远程绑定还必须在启动命令中显式传入 `--allow-remote`。

## GET /health

检查进程和选定 transport，不会触发上游生成。

响应：

```json
{
  "ok": true,
  "transport": "http",
  "generation_mode": "protocol"
}
```

`ok=true` 只证明本地服务已初始化，不证明 Cookie 仍有效或上游生成可用。

## GET /v1/auth-check

只校验本地 Bearer token 是否匹配 `DOUBAO_PROXY_TOKEN`，不访问上游、不触发生成。供 Playground 页面的「验证 Token」按钮使用。

响应：

```json
{"ok": true, "auth_required": true}
```

未配置 `DOUBAO_PROXY_TOKEN` 时任何请求都返回 200，且 `auth_required=false`；token 不匹配时返回 `401 {"error":"unauthorized"}`。

## 浏览器 Playground

`GET /`、`GET /ui`、`GET /ui/` 返回 `src/playground.html`，可在页面上直接发起生图、生视频、生音频、文本对话、参考图上传、探针和 play-info 调用。页面从磁盘读取，修改后刷新即可生效，无需重启服务。

## POST /v1/reference-images

把本地 PNG、JPEG 或 WebP 图片上传为豆包附件。此接口不是生成接口，不会创建图片或视频；返回的 `attachment` 必须原样放入后续生成请求的 `reference_images` 数组。

请求：

```http
POST /v1/reference-images?filename=reference.png
Authorization: Bearer <DOUBAO_PROXY_TOKEN>
Content-Type: image/png

<图片原始二进制>
```

`filename` 必填，扩展名必须是 `.png`、`.jpg`、`.jpeg` 或 `.webp`。请求体最大 20 MiB。不要发送 JSON、Base64、Data URL、本地路径或公网图片 URL。

`curl`：

```bash
BASE_URL=http://192.168.0.130:8765
TOKEN=$(cat /Users/invoker/Documents/Codex/2026-09-23/wo/work/token-capture-batch-runtime-test/proxy-token.txt)

curl --fail --silent --show-error --max-time 180 \
  -X POST "$BASE_URL/v1/reference-images?filename=reference.png" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: image/png' \
  --data-binary @/absolute/path/reference.png \
  -o reference-upload.json
```

成功响应：

```json
{
  "attachment": {
    "type": 1,
    "identifier": "生成的附件标识",
    "image": {
      "name": "reference.png",
      "uri": "tos-cn-i-a9rns2rl98/上传后的资源路径",
      "image_ori": {
        "url": "",
        "width": 768,
        "height": 768,
        "format": "png",
        "url_formats": {}
      }
    },
    "parse_state": 0,
    "review_state": 1,
    "upload_status": 1,
    "progress": 100
  },
  "filename": "reference.png",
  "size": 123456
}
```

调用方应保存整个 `attachment`，不要只保存 `image.uri`。上传凭据由适配器内部临时获取，不会出现在响应中。

## POST /v1/images/generations

文生图或多参考图图生图。已验证两张参考图可同时进入 `image_edit` 工具；客户端模型的最大数量由上游动态配置决定，适配器不人为截断。

请求：

```json
{
  "prompt": "透明蓝色玻璃杯放在白色桌面上，柔和自然光",
  "model": "seedream_5.0_pro",
  "style": "摄影",
  "ratio": "1:1",
  "resolution": "2k"
}
```

字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `prompt` | string | 是 | 非空生成描述 |
| `model` | string | 否 | 交给 Agent/技能路由的模型提示 |
| `style` | string | 否 | 风格提示 |
| `ratio` | string | 否 | 推荐 `1:1` |
| `resolution` | string | 否 | 推荐 `2k` |
| `reference_images` | object[] | 否 | 一个或多个元素；每个元素必须是上传接口返回的完整 `attachment`，顺序会保留 |

`model` 是上游 Agent 的路由输入，不应仅凭请求值断言最终底层模型；需要结合返回文本和上游资源元数据核验。

图生图完整调用：

```bash
jq -n --slurpfile first reference-upload.json --slurpfile second reference-upload-2.json '{
  prompt: "同时使用两张附件参考图，保留两个主体外观并置于木质桌面上。必须使用附件进行图片编辑。",
  ratio: "1:1",
  resolution: "2k",
  reference_images: [$first[0].attachment, $second[0].attachment]
}' | curl --fail --silent --show-error --max-time 600 \
  -X POST "$BASE_URL/v1/images/generations" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @-
```

添加参考图后，上游已验证的实际工具为 `image_edit`。提示词应明确“基于附件参考图片生成/编辑”，避免 Agent 改走纯文生图。

成功判据：

```text
status == "succeeded" && errors 为空 && media_urls 非空
```

## POST /v1/videos/generations

文生视频或多参考图图生视频。已验证两张参考图可同时进入 `image_to_video` 工具。适配器会在同一会话中识别 Seedance 生成前确认并自动发送“按要求生成”，随后等待真实视频 URL 或 `vid -> play-info`。上游原生只输出 720p；`resolution` 为其他档位时，适配器先生成 720p 基片，再在同一会话里发送“将这个视频的分辨率改为<目标>”超分重建并返回新片。

请求：

```json
{
  "prompt": "蓝色金属保温杯放在白色桌面上，镜头缓慢环绕",
  "model": "seedance_2.5",
  "ratio": "16:9",
  "duration": 5,
  "resolution": "720p",
  "camera_movement": "缓慢环绕"
}
```

字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `prompt` | string | 是 | 非空生成描述 |
| `model` | string | 否 | 推荐 `seedance_2.5` |
| `ratio` | string | 否 | 推荐 `16:9` |
| `duration` | integer | 否 | 允许 `4` 至 `30` 秒，推荐 `5`；传 `-1` 时自动对齐第一段参考视频的时长（无参考视频则由模型自选） |
| `resolution` | string | 否 | `480p`/`720p`/`1080p`/`1k`/`2k`/`4k`，默认 `720p`。仅 `720p` 直接交付；其他档位在 720p 基片上超分重建后交付 |
| `generate_audio` | boolean | 否 | `false` 时适配器去掉成片音轨；缺省保留上游音轨 |
| `return_last_frame` | boolean | 否 | `true` 时适配器抽取尾帧并在响应中返回 `last_frame_url` |
| `output_format` | string | 否 | `mp4`（默认）或 `mov`；`mov` 时适配器把成片重封装为 MOV 后缀文件 |
| `camera_movement` | string | 否 | 镜头运动描述 |
| `reference_images` | object[] | 否 | 一个或多个元素；每个元素必须是上传接口返回的完整 `attachment`，顺序会保留 |
| `reference_media` | object[] | 否 | Ark 原生多模态参考项，元素为 `{"media_type":"image\|video\|audio","role":"first_frame\|last_frame\|reference_image\|reference_video\|reference_audio","url":"asset://<id>\|https://..."}`。`image` 项会解析 `asset://`（经火山 Ark OpenAPI `GetAsset`，需配置 `VOLC_ACCESS_KEY`/`VOLC_SECRET_KEY`）并自动上传为附件，合并到 `reference_images` 之后；`video`/`audio` 项下载后上传豆包 VOD 并注册为会话附件（`get_upload_token`→`ApplyUploadInner`→直传→`CommitUploadInner`→`/alice/resource/register`），下载或上传失败则整个任务失败，提示词中不写参考直链 |

图生视频完整调用：

```bash
jq -n --slurpfile first reference-upload.json --slurpfile second reference-upload-2.json '{
  prompt: "同时使用两张附件参考图，保持两个主体外观、颜色和标记，镜头缓慢拉远。请使用图生视频。",
  model: "seedance_2.5",
  ratio: "16:9",
  duration: 5,
  resolution: "720p",
  reference_images: [$first[0].attachment, $second[0].attachment]
}' | curl --fail --silent --show-error --max-time 1200 \
  -X POST "$BASE_URL/v1/videos/generations" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @-
```

添加参考图后，上游已验证的实际工具为 `image_to_video`。当前协议没有单独的 `first_frame` 字段；“作为首帧”由附件块和提示词共同表达。

成功判据：

```text
status == "succeeded" && errors 为空 && video_urls 非空
```

`media_urls` 可能包含视频封面和其他媒体；最终视频必须从 `video_urls` 读取。

### 成片后处理

上游原生只输出 720p；`resolution` 为非 720p 档位时，适配器已先在 720p 基片上用提示词超分重建，再进入后处理。`generate_audio=false`、`return_last_frame=true`、`output_format=mov` 上游不认，仍由适配器在返回前按请求补齐（需同时配置 `DOUBAO_TRANSCODE_DOWNLOAD_DIR` 与 `DOUBAO_TRANSCODE_DOWNLOAD_BASE_URL`，缺一则保持原行为）：

- 始终探测成片宽高/时长，写入响应 `video_meta`；纯元数据请求先远程探测，读不出时下载后本地探测。
- `resolution=480p`：若重建产物短边仍大于 480，兜底缩放到短边 480 并以可播放的 H.264/yuv420p MP4 输出。
- `output_format=mov`：以视频流原样拷贝的方式重封装为 MOV（`.mov`）容器。
- `generate_audio=false`：去掉音轨；其余场景视频流原样拷贝，避免二次有损编码。
- `return_last_frame=true`：抽取最后一帧 JPG，返回 `last_frame_url`。
- 处理产物托管在 `DOUBAO_TRANSCODE_DOWNLOAD_BASE_URL/<file>`；默认再经 Ark `CreateAsset` 入素材库并替换为素材 TOS URL，`DOUBAO_TRANSCODE_UPLOAD_ASSET=false` 时直接返回 adapter 的 `/files/` 地址。
- 下载、转码或托管任一步失败只记 warning 并保留上一步可用的 URL，不改变任务成功状态。

## POST /v1/audio/generations

音频生成（Seed Audio 1.0 技能），字段对齐火山音频生成文档：`text_prompt` + `references` + `audio_config`。`text_prompt` 使用音频描述本体：台词、旁白、环境声、音效、背景音乐或复合场景；多角色对话按 `角色："台词"` 形式整段传入，单次调用即可生成完整场景。

请求（参考音频）：

```json
{
  "model": "seed-audio-1.0",
  "text_prompt": "使用 @音频1 的音色，沉稳缓慢地念白：\"那一年，我第一次见到海\"",
  "references": [
    {"audio_url": "https://example.test/voice.wav"}
  ],
  "audio_config": {"format": "wav", "speech_rate": -10}
}
```

字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `text_prompt` | string | 是 | 音频描述本体，最长 3000 字符；也接受 `prompt` / `input` 作为兼容别名 |
| `model` | string | 否 | 模型标识，默认 `seed-audio-1.0` |
| `references` | object[] | 否 | 参考音频，最多 3 项；每项 `speaker` / `audio_data` / `audio_url` 三选一 |
| `references[].speaker` | string | 否 | 内置音色标识，作为提示词里的音色说明下发 |
| `references[].audio_data` | string | 否 | Base64 或 Base64 data URL；wav/mp3/pcm/ogg_opus，≤10 MiB、≤30 秒 |
| `references[].audio_url` | string | 否 | http(s) 音频地址，约束同上；下载后上传为豆包会话附件 |
| `audio_config` | object | 否 | `format`（仅 `wav`）、`sample_rate`、`speech_rate`、`loudness_rate`、`pitch_rate`、`enable_subtitle` |
| `duration` | integer | 否 | 兼容字段：目标时长 `1` 至 `120` 秒；缺省由模型决定 |

参考音频说明：

- `audio_url` / `audio_data` 会下载或解码后按 VOD 音频附件上传，并在消息里注册为会话附件；`text_prompt` 中的 `@音频N` 按 `references` 中音频项的顺序对应（`speaker` 不占音频序号）。
- 单个参考音频超过 10 MiB、超过 30 秒，或格式不在 wav/mp3/pcm/ogg_opus 内时，请求直接返回 400。
- `speaker` 没有可上传的媒体，只把音色标识写进提示词；参考音频优先用 `audio_url` / `audio_data`。
- `audio_config.format` 只支持 `wav`（技能实际交付格式）；`enable_subtitle=true` 返回 400；`sample_rate` 与三个 rate 字段会作为提示词参数下发，实际输出以技能为准。

成功判据：

```text
status == "succeeded" && errors 为空 && media_urls 非空
```

音频没有画布原始资源流程；`media_urls` 中的 URL 即最终交付地址。上游常以无扩展名短链（`aka.doubaocdn.com/s/...`）交付，适配器会跟随一次重定向并按 `Content-Type` 识别音频，把确认的音频地址填入 `audio_urls`；短链解析失败时 `audio_urls` 可能为空，仍以 `media_urls` 为准。

## POST /v1/chat/completions

OpenAI Chat Completions 兼容的纯文本对话接口，底层调用豆包工作 `/chat/completion` SSE。支持 `stream=false` 的 JSON 响应和 `stream=true` 的 SSE 流式响应。

请求：

```json
{
  "model": "doubao-work",
  "messages": [
    {"role": "system", "content": "只回答一句"},
    {"role": "user", "content": "你好"}
  ],
  "stream": false
}
```

字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `messages` | array | 是 | 消息数组，支持 `system`、`user`、`assistant`，且至少包含一条 `user` |
| `stream` | boolean | 否 | 缺省 `false`；必须为 JSON 布尔值，字符串 `"true"` 会被拒绝 |
| `model` | string | 否 | 仅回显到响应，缺省 `doubao-work`；不会切换上游模型 |

`messages[].content` 可以是字符串，也可以是 `{"type":"text","text":"..."}` 形式的文本片段数组（`input_text` 同义）；当前不支持图片、音频等多模态内容。

本接口是无状态映射：适配器把 `system` 指令和全部历史轮次拼成一条上游 prompt，由模型基于上下文重新回答最后一条用户消息；不会在豆包侧复用或创建持久会话。单轮单条用户消息按原文透传。

非流式响应：

```json
{
  "id": "chatcmpl-0123456789abcdef",
  "object": "chat.completion",
  "created": 1761100000,
  "model": "doubao-work",
  "choices": [
    {
      "index": 0,
      "message": {"role": "assistant", "content": "你好！"},
      "finish_reason": "stop"
    }
  ],
  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
}
```

上游不返回 token 计数，`usage` 各字段固定为 `0`，调用方不应据此计费或统计。

流式响应为 `text/event-stream`，依次发送首帧 `delta.role`、若干 `delta.content` 文本增量、`finish_reason="stop"` 结束帧，最后以 `data: [DONE]` 收尾：

```text
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1761100000,"model":"doubao-work","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1761100000,"model":"doubao-work","choices":[{"index":0,"delta":{"content":"你好"},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1761100000,"model":"doubao-work","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

流式请求一旦开始返回 `200`，之后的上游失败只能通过事件表达：适配器会发送一条 `data: {"error":{"message":"...","type":"upstream_error"}}`，随后仍发送 `data: [DONE]`。客户端需要同时处理数据流内的 `error` 对象。`error.message` 会附带上游错误详情（如 `error_code=710022004, error_msg=rate limited, type=verify`），便于定位失败原因。

本路由的错误响应采用 OpenAI 形状 `{"error":{"message":"...","type":"...","code":"..."}}`，与媒体生成接口的 `{"error":"..."}` 不同。`401` 为 `authentication_error`，`400` 为 `invalid_request_error`，`409` 为 `rate_limit_error`（`code=account_busy`，账号繁忙且不排队），`504` 为 `timeout_error`，`500` 为 `server_error`。

对话与图片/视频/音频生成共享账号并发槽；槽位占满时立即返回 `409`，不会排队。上游思考过程（thinking 块）不会透出，只返回最终正文。

## 生成响应

图片、视频和音频共享以下主要字段。上游协议允许增加字段，调用方应忽略未知字段。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `status` | string | `succeeded`、`failed`、`completed_without_media` 或 `pending` |
| `finished` | boolean | 本地状态机是否结束 |
| `kind` | string | `image`、`video` 或 `audio` |
| `events` | object | 聚合后的 SSE/执行事件计数 |
| `urls` | string[] | 扫描到的所有 URL，可能含非媒体 URL |
| `media_urls` | string[] | 候选媒体 URL；视频时可能含封面 |
| `video_urls` | string[] | 已识别的最终视频 URL |
| `audio_urls` | string[] | 已识别的最终音频 URL |
| `media_ids` | string[] | 上游图片或视频资源 ID |
| `texts` | string[] | Agent 文本和状态说明 |
| `errors` | object[] | 上游业务错误和 tool-local 错误 |
| `confirmations` | integer | 自动发送的视频确认次数 |
| `general_agent` | object | heartbeat 轮询、轮次和确认来源 |
| `tool_local` | object | command/tool call/上传/重连统计 |
| `chain_polls` | integer | 最终媒体 chain 轮询次数 |
| `local_files` | string[] | tool-local 下载到本地的文件，可能省略 |
| `play_info` | object | 通过 `media_id` 解析视频时的上游响应，可能省略 |
| `video_meta` | object | 成片元数据 `{"width": 480, "height": 854, "duration": 4.0}`，仅在启用成片后处理时返回 |
| `last_frame_url` | string | 尾帧 JPG 地址，仅 `return_last_frame=true` 且抽取成功时返回 |
| `last_event_id` | string/null | 最后一个 SSE event ID |

成功生视频响应的结构示例：

```json
{
  "events": {"SSE_ACK": 2, "GENERAL_AGENT_HEARTBEAT": 1},
  "urls": ["https://media.example/video.mp4"],
  "media_urls": ["https://media.example/cover.png", "https://media.example/video.mp4"],
  "video_urls": ["https://media.example/video.mp4"],
  "media_ids": ["video-id"],
  "texts": ["已生成视频"],
  "errors": [],
  "finished": true,
  "kind": "video",
  "status": "succeeded",
  "confirmations": 1,
  "general_agent": {
    "status": "finished",
    "rounds": 2,
    "confirmation_source": "initial_chain"
  }
}
```

示例中的 URL 和 ID 是占位值。

## POST /v1/videos/play-info

把已有视频 `vid` 交给上游 `/samantha/video/get_play_info` 解析。

请求：

```json
{"vid":"video-id"}
```

响应是上游 JSON object 原样透传，已观察到的字段包括 `data.main`、`data.backup`、`data.width`、`data.height` 和 `view_count`。这些字段由上游控制，调用方应优先使用 `data.main`，缺失时回退 `data.backup`，并容忍字段增加或缺失。

## POST /v1/probe

调用上游视频信息探针，验证当前 transport/session 是否能完成已签名请求。

请求必须是 JSON object；通常传空 object：

```json
{}
```

响应：

```json
{
  "ok": true,
  "transport": "http",
  "generation_mode": "protocol",
  "top_level_keys": ["data", "status_code"]
}
```

`top_level_keys` 来自上游响应，仅用于诊断，不是稳定业务 schema。

## HTTP 状态码

下表错误响应形状适用于媒体、参考图、探针和 play-info 路由；`/v1/chat/completions` 使用 OpenAI 错误对象，见该接口说明。

| HTTP | 响应 | 含义 |
| --- | --- | --- |
| `200` | 业务 JSON | 请求处理完成；生成仍须检查 `status` |
| `400` | `{"error":"..."}` | JSON、字段、配置、签名或上游协议错误 |
| `400` | `{"error":"...","type":"invalid_request_error","code":"media_refusal","refusal_text":"..."}` | 端侧明确拒绝生成（模型不支持、只肯帮你改提示词等）。`refusal_text` 是端侧整段回复原文，网关据此单独写入失败任务记录的「拒绝正文」列。拒绝来自该账号上的豆包 agent，网关按账号级失败继续换号（每跳约几秒），全部被拒才以最后一次拒绝作为任务终态 |
| `401` | `{"error":"unauthorized"}` | 本地 Bearer token 缺失或不匹配 |
| `404` | `{"error":"not found"}` | 路由不存在 |
| `409` | `{"error":"...","type":"busy","code":"account_busy"}` | 当前进程已有生成任务 |
| `502` | `{"error":"...","type":"upstream_error","code":"chain_unavailable"}` | 上游链路查询失败（如 `712010703` 调用下游服务器失败、`712017001` 数据不存在）。请求本身没问题，**换账号重试即可**；此前误报为 `400` 导致网关不换号直接判死 |
| `502` | `{"error":"...","type":"upstream_error","code":"upstream_unavailable"}` | 连不上豆包（DNS/连接重置/超时）或上游返回 5xx |
| `504` | `{"error":"...","type":"timeout","code":"upstream_timeout"}` | 上游或媒体轮询超时 |
| `500` | `{"error":"internal error: <type>"}` | 未预期本地异常 |

上游限流或内容拦截可能以 HTTP `200` 和 `status="failed"` 返回，例如 `errors` 内包含业务错误码和消息。调用方不能只依赖 HTTP 状态码重试。

网关异步任务（`/v1/videos/generations/async`、Ark `contents/generations/tasks`）的终态 `error` 是对象形状：`type` 按网关口径映射（`timeout`→`timeout_error`、`busy`→`rate_limit_error`，其余原样保留），`code` 优先取上表的上游 code，缺失时按 `type` 派生大写（如 `TIMEOUT_ERROR`）。同步媒体路由仍逐字节透传上表的扁平体，不做映射。

## 推荐调用方策略

1. 为视频请求设置不低于 1200 秒的客户端超时。
2. 每个账号同一时刻只提交一个生成请求；对 `409` 排队重试。
3. 对 `failed` 读取 `errors`，区分限流、认证、内容和工具链错误。
4. 对 `completed_without_media` 保存脱敏诊断字段并重新获取运行时状态；不要把它当成功。
5. 仅把 `media_urls`/`video_urls` 返回给下游，日志中不要持久化完整签名 URL。
