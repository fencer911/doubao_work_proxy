# 豆包工作纯 HTTP 多媒体适配器 / 网关

本目录是可直接迁移的本地 HTTP 服务，封装了豆包工作的文生图、文生视频、文生音频和纯文本对话链路。运行时使用目标账号自己的 Cookie、请求模板、设备标识和 BDMS 签名 profile；这些状态不包含在迁移包中。

> **网关模式（当前）**：`serve` 启动的是一个 Ark 风格网关——多账号调度、换号重试、参考图自动上传、异步视频任务都在本进程内完成，不再依赖 sub2api Go 网关转发。原适配器 HTTP API（`/v1/reference-images`、`/v1/probe`、`/v1/videos/play-info`、`/v1/auth-check`、`/docs`、Playground、`/files/*`）已废弃，访问返回 `410`。详见下文「网关模式」。

已验证能力：

- 客户端和 CDP `9222` 均关闭时，纯 HTTP 文生图成功，结果为 `2048x2048` PNG。
- 客户端和 CDP `9222` 均关闭时，纯 HTTP 文生视频成功；适配器自动处理 Seedance 二次确认，结果为 5 秒、`1280x720` HEVC MP4。
- 文本对话支持 OpenAI 兼容的 `/v1/chat/completions`，含非流式 JSON 与流式 SSE 两种返回。
- Python 运行代码只使用标准库；纯 HTTP 模式不依赖 Node.js、浏览器或 Electron Renderer。

## 目录

```text
doubao-http-media-adapter/
├── README.md                 # 入口和快速使用
├── API.md                    # HTTP 接口详细契约
├── MIGRATION.md              # 迁移、多账号和运行时更新
├── TOKEN_CAPTURE.md          # 单账号和批量 token/runtime 提取
├── INTERACTION_ANSWER.md     # 会话选项卡自动应答：通道探索与实现记录
├── openapi.yaml              # OpenAPI 3.1 定义
├── doubao_media_client.py    # 零依赖 Python 客户端和 CLI
├── .env.example
├── runtime/                  # 目标环境私有运行时，不进入版本库
├── scripts/
│   ├── import-runtime.sh
│   ├── start.sh
│   ├── stop.sh
│   ├── smoke-test.sh
│   ├── import-runtime.ps1
│   ├── start.ps1
│   ├── stop.ps1
│   ├── smoke-test.ps1
│   ├── capture-runtime.mjs
│   ├── capture-runtime.sh
│   ├── capture-runtime.ps1
│   ├── capture-accounts.py
│   ├── device-identity.py
│   └── accounts.example.json
├── src/
│   ├── doubao_media_proxy.py   # 入口与兼容层：CLI、参考媒体补丁点、公开 API 导出
│   ├── doubao_proxy/           # 入口的实现包（按职责拆分）
│   │   ├── constants.py        #   共享常量：任务/技能类型、事件号、媒体识别正则
│   │   ├── errors.py           #   Doubao 错误类型
│   │   ├── logutil.py          #   轻量日志（DOUBAO_LOG_LEVEL，URL 脱敏）
│   │   ├── util.py             #   通用小工具（JSON/secret/Cookie/查询串/JSONL）
│   │   ├── config.py           #   Config：环境变量与模板加载
│   │   ├── protocol.py         #   请求体构建（ability/生成任务/对话/追问链）
│   │   ├── interaction.py      #   选项卡/确认/拒绝判定与应答块构建
│   │   ├── sse.py              #   SSE 流解析与结果收集
│   │   ├── local_tools.py      #   本地工具执行（读文件/glob/bash/下载）
│   │   ├── runtime.py          #   tool-local 运行时与多会话分发
│   │   ├── media.py            #   媒体就绪判定、原始资源与水印/短链收割
│   │   ├── transport.py        #   HTTP/CDP 发送、签名、bot 解析与会话流
│   │   ├── generation.py       #   生成编排：协议流、general agent、执行环境
│   │   ├── client.py           #   DoubaoClient 门面：组合能力 + 上传/播放/探活
│   │   ├── gateway.py          #   网关（当前）：Ark 风格路由、多账号池、换号重试、视频任务
│   │   ├── reference_media.py  #   Ark 素材与参考媒体（urlopen/_ark_asset_client 补丁点）
│   │   ├── openapi.py          #   OpenAPI 文档与 Swagger 页面（已废弃）
│   │   ├── server.py           #   本地 HTTP 服务：路由、鉴权与错误映射（已废弃，仅旧测试使用）
│   │   └── selftest.py         #   离线自检
│   ├── playground.html
│   ├── doubao_device_identity.py
│   └── doubao_bdms_signer.py
└── work/
    ├── doubao_bdms_primitives.py
    └── bdms-helper-parity-20260927.jsonl
```

`work/bdms-helper-parity-20260927.jsonl` 是脱敏离线签名回归 fixture，不含账号 Cookie、Token、设备标识或请求 URL。

## 快速开始

适配器要求 Python 3.10 或更高版本。运行时提取额外要求 Node.js 22 或其他提供全局 `fetch`/`WebSocket` 的版本。macOS、Linux 和 WSL 使用 Shell 脚本；Windows 原生可使用 PowerShell，但完整 tool-local 工具兼容优先使用 WSL，原因见 [MIGRATION.md](MIGRATION.md)。

### 1. 离线自测

```bash
chmod +x scripts/*.sh doubao_media_client.py
./scripts/smoke-test.sh
```

期望末行：

```text
package_smoke_test: ok
```

PowerShell：

```powershell
.\scripts\smoke-test.ps1
```

### 2. 导入私有运行时

从已经完成捕获的源目录导入白名单文件：

```bash
./scripts/import-runtime.sh /absolute/path/to/doubao-capture
```

PowerShell：

```powershell
.\scripts\import-runtime.ps1 -Source C:\secure\doubao-capture
```

导入器只复制以下文件：

```text
cookie.txt
headers.json
request-body.json
query.txt
bdms-profile.json
device-id.txt
ms-token.txt       # 可选；也可从 Cookie 中读取 msToken
```

`runtime/` 已在 `.gitignore` 中排除。不要把这些文件写入镜像层、源码仓库或日志。

已有登录客户端时，也可以直接提取或刷新运行时。仅刷新 Cookie 和 `msToken` 不需要发送消息：

```bash
./scripts/capture-runtime.sh \
  --mode token \
  --cdp-url http://127.0.0.1:9222
```

脚本先读取 `msToken` Cookie；Cookie 不存在时会自动发送一次只读配置探针，从最终签名 URL 捕获 BDMS fallback token。它不会把响应 `x-ms-token` 写回请求 token，也不会触发聊天或媒体生成。

完整初始化和多账号并发提取见 [TOKEN_CAPTURE.md](TOKEN_CAPTURE.md)。同一台机器承载多个账号时，可用包内设备身份工具为每个账号稳定派生独立的 16 位 `device_id`，并同步更新 query、request template 和 tool-local device ID：

```bash
python3 scripts/device-identity.py init-secret \
  --secret-file /secure/doubao-device-namespace.key
python3 scripts/device-identity.py apply \
  --runtime-dir /secure/doubao/account-a \
  --account account-a \
  --secret-file /secure/doubao-device-namespace.key
```

### 3. 启动

```bash
cp .env.example .env
./scripts/start.sh
```

健康检查：

```bash
curl --fail http://127.0.0.1:8765/health
```

期望：

```json
{"ok":true,"transport":"http","generation_mode":"protocol"}
```

浏览器打开 `http://127.0.0.1:8765/` 可以使用内置 Playground 页面，直接发起生图、生视频、生音频、文本对话、参考图上传和上游探针调用，无需 curl。

日志默认输出到 stderr，每行带本地时间和级别。`DOUBAO_LOG_LEVEL` 可取 `debug`、`info`、`warn`、`error`（默认 `info`）；`debug` 会额外记录上游请求、生成参数摘要和工具交互细节。

```text
2026-10-21 15:30:01 INFO  127.0.0.1 port=8765 req=1a2b3c4d GET /health status=200 1ms
2026-10-21 15:30:05 INFO  127.0.0.1 port=8765 req=5e6f7a8b POST /v1/images/generations start
2026-10-21 15:30:22 INFO  127.0.0.1 port=8765 req=5e6f7a8b generation kind=image status=succeeded media=1 video=0 audio=0 local_files=0 errors=0
2026-10-21 15:30:22 INFO  127.0.0.1 port=8765 req=5e6f7a8b POST /v1/images/generations status=200 17031ms
```

日志不会输出 token、Cookie、完整签名 URL；上游错误里的 URL 查询串会被替换为 `?<redacted>`，500 的 traceback 只写本地 stderr。

## 网关模式

`serve` 对外只提供 Ark 风格路由，`/v1`、`/api/v3`、`/v3` 前缀等价（也可不带前缀）。鉴权为 `Authorization: Bearer <api key>`；**本机（回环地址）访问不带 Authorization 时免鉴权**，浏览器打开 `http://localhost:8766/` 即是 Playground（生图 / 生视频 / 生音频 / 对话 / 异步任务），无需填写 api key。请求头 `X-Doubao-Execution-Environment: local|cloud` 可按请求指定执行环境。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/`、`/playground.html` | Playground 页面（免鉴权） |
| GET | `/health` | 健康检查 + 账号池快照（不需鉴权） |
| GET | `/models` | 模型列表 |
| POST | `/chat/completions` | OpenAI 兼容对话，`stream=true` 返回 SSE |
| POST | `/images/generations`、`/images/edits` | 生图：`prompt`、`image`/`images`（URL 或 base64，自动上传为参考图）、`size`、`response_format=b64_json` |
| POST | `/videos/generations` | 同步生视频：`prompt` 或 Ark `content[]`（text / image_url / video_url / audio_url）、`duration`（`-1` 自动时长）、`ratio`、`resolution`、`camera_fixed`、`generate_audio`、`return_last_frame` |
| POST | `/audio/generations` | 生音频：`text_prompt`、`references`、`audio_config` |
| POST / GET / DELETE | `/contents/generations/tasks[/{id}]` | Ark 异步视频任务（进程内存储，重启即丢） |

错误体统一为 `{"error":{"code":"…","message":"…"}}`：参数错误 `400 InvalidParameterError`；账号忙 `429 account_busy`、上游故障 `502`、账号未配置 `503`、超时 `504`、端侧拒绝 `400 media_refusal`——后几类会自动换下一个账号重试，全部失败才回给调用方。

### 配置

账号与 api key 写在适配器根目录 `gateway.json`（已加入 `.gitignore`，参考 `gateway.json.example`）：

```json
{
  "api_keys": ["sk-replace-me"],
  "model_mapping": {"doubao-seedance-2-5": "seedance_2.5"},
  "accounts": [
    {"name": "account-a", "runtime_dir": "runtime", "concurrency": 4},
    {"name": "account-b", "runtime_dir": "runtime-other", "concurrency": 4}
  ]
}
```

- `accounts[]`：每个账号一个独立运行时目录（`cookie.txt`、`headers.json`、`request-body.json`、`bdms-profile.json`、`device-id.txt`、`query.txt`，可选 `ms-token.txt`），`concurrency` 为该账号并发上限；可选 `execution_environment`（`local` / `cloud`）指定账号级执行环境。
- `models`：模型目录（按 `image` / `video` / `audio` 分组），决定 `GET /v1/models` 返回和 Playground 下拉选项；不写则用内置默认目录。适配器不校验模型名，只是透传给豆包工作，按需增删即可。
- `chat_models`：对话模型，对应豆包工作聊天框底部的模型选择器，每项 `name`（展示/选用名）+ `model_item_key`（空串 = 账号默认），可选 `mode_id` / `reasoning_effort`。对话请求用 `model` 选中某项，或直接传 `model_config.model_item_key` 覆盖。客户端选择器的条目 key 可在 `%LOCALAPPDATA%\DoubaoWork\User Data\sdk_storage\log\saman_frontend_*.log` 里搜 `model_item_key` 得到（每次在客户端用某模型发消息都会记录）。
- 没有 `gateway.json` 时退化为单账号：沿用 `DOUBAO_RUNTIME_DIR`（或 `runtime/`），api key 取 `DOUBAO_GATEWAY_KEYS`（逗号分隔）或 `DOUBAO_PROXY_TOKEN`。
- 对外监听（非回环地址）必须配置至少一个 api key。

MVP 范围说明：多账号在**同一进程内**隔离（各自 Config / DoubaoClient / 签名计数器），tool-local 工作区仍共用 `~/DoubaoWork/chats`（每条请求的会话目录独立）；视频任务不持久化；不包含计费、用量与分组白名单。

停止适配器（端口默认读取 `.env` 的 `PORT`，缺省 8765）：

```bash
./scripts/stop.sh            # 无进程时幂等返回 0
./scripts/stop.sh 8799       # 指定端口
./scripts/stop.sh --force    # 10 秒内未退出则强制终止
```

Windows PowerShell：

```powershell
.\scripts\stop.ps1
.\scripts\stop.ps1 -Port 8799 -Force
```

停止脚本只会终止命令行包含 `doubao_media_proxy.py` 的进程；端口被其他程序占用时会跳过并报错，不会误杀。

默认只监听回环地址。需要非回环监听时，必须设置 `DOUBAO_PROXY_TOKEN` 并显式传入 `--allow-remote`：

```bash
HOST=0.0.0.0 DOUBAO_PROXY_TOKEN='replace-me' ./scripts/start.sh --allow-remote
```

### 4. 在 PyCharm 里调试

入口模块内置了启动脚本的环境引导，IDE 里不需要复制 start.ps1 的那套参数：

1. Run/Debug Configuration → Python
2. Script path：`src/doubao_media_proxy.py`
3. Working directory：适配器根目录
4. Script parameters：留空（无子命令等价于 `serve`）；需要换端口再填 `serve --port 8799`

启动时入口会自动完成 start.ps1/start.sh 在进程外做的事：

| start.ps1/start.sh 的行为 | 入口模块内的等价实现 |
| --- | --- |
| 加载根目录 `.env` | `_load_env_file`（已有环境变量优先，`DOUBAO_ENV_FILE` 换路径，`DOUBAO_SKIP_ENV_FILE=1` 关闭） |
| 计算 `runtime/` 及各文件路径 | `_apply_runtime_defaults`（仅当 `DOUBAO_RUNTIME_DIR` 或 `runtime/` 存在时生效） |
| `HOST`/`PORT` 传给 `serve` | 无命令行参数时读取同名环境变量，缺省 `127.0.0.1:8765` |
| 非回环 HOST 追加 `--allow-remote` | 同样自动放行，但仍要求 `DOUBAO_PROXY_TOKEN`；命令行显式 `--host 0.0.0.0` 仍需手动 `--allow-remote` |
| 创建 `runtime/workspace`、`~/DoubaoWork/chats` | 启动时尽力创建 |

默认值只在变量缺省时填充，Docker/CI 通过环境变量注入的配置不会被覆盖。调试时把 `DOUBAO_LOG_LEVEL=debug` 放进 `.env` 或 Run Configuration 即可看到上游请求与生成参数摘要。

### 5. 文生图

```bash
curl --max-time 600 \
  -X POST http://127.0.0.1:8765/v1/images/generations \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt":"透明蓝色玻璃杯放在白色桌面上，柔和自然光，不要文字和水印",
    "ratio":"1:1",
    "resolution":"2k"
  }'
```

### 6. 文生视频

```bash
curl --max-time 1200 \
  -X POST http://127.0.0.1:8765/v1/videos/generations \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt":"蓝色金属保温杯放在白色桌面上，镜头缓慢环绕，柔和自然光",
    "model":"seedance_2.5",
    "ratio":"16:9",
    "duration":5,
    "resolution":"720p"
  }'
```

生成接口是同步长请求。调用端超时应高于服务端 `DOUBAO_TIMEOUT` 的实际任务时间；实测视频可能需要数分钟。

上游原生只输出 720p。`resolution` 传 `720p` 或缺省时直接返回 720p 成片；传 `480p`/`1080p`/`1k`/`2k`/`4k` 时，适配器先生成 720p 基片，再在同一会话里发送“将这个视频的分辨率改为<目标>”超分重建，只返回重建后的新片。重建是独立一轮任务，整体耗时会明显长于单次生成。

### 7. 文本对话

```bash
curl --max-time 300 \
  -X POST http://127.0.0.1:8765/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model":"doubao-work",
    "messages":[{"role":"user","content":"用一句话介绍豆包工作"}],
    "stream":false
  }'
```

需要流式输出时传 `"stream":true`，响应为 OpenAI 兼容的 `text/event-stream`，以 `data: [DONE]` 结束。完整字段、错误形状和多轮拼接语义见 [API.md](API.md#post-v1chatcompletions)。

## Python 集成

将 `doubao_media_client.py` 放入目标项目，或直接把本目录加入模块搜索路径：

```python
from doubao_media_client import DoubaoMediaClient

client = DoubaoMediaClient(
    "http://127.0.0.1:8765",
    token=None,
    timeout=1200,
)

image = client.require_succeeded(
    client.generate_image(
        "透明蓝色玻璃杯放在白色桌面上，柔和自然光",
        ratio="1:1",
        resolution="2k",
    )
)
print(image["media_urls"])

video = client.require_succeeded(
    client.generate_video(
        "蓝色金属保温杯放在白色桌面上，镜头缓慢环绕",
        model="seedance_2.5",
        ratio="16:9",
        duration=5,
        resolution="720p",
    )
)
print(video["video_urls"])
```

也可直接使用 CLI：

```bash
python3 doubao_media_client.py image \
  --prompt '雨后的江南石桥，电影感自然光' \
  --ratio 1:1 --resolution 2k

python3 doubao_media_client.py video \
  --prompt '雨后的江南石桥，镜头缓慢前推' \
  --model seedance_2.5 --ratio 16:9 --duration 5 --resolution 720p
```

## 结果判定

HTTP `200` 仅说明适配器完成了本次处理，不代表生成成功。调用方必须同时检查：

```text
status == "succeeded"
errors 为空
生图：media_urls 非空
生视频：video_urls 非空
```

状态值：

- `succeeded`：已有最终媒体。
- `failed`：上游或工具链返回错误，查看 `errors`。
- `completed_without_media`：流程结束但没有拿到目标媒体。
- `pending`：尚未完成。

生视频以 `video_urls` 为最终依据。`media_urls` 可能同时包含封面图，不能只检查 `media_urls`。

## 会话选项卡自动应答

生成过程中豆包 General Agent 会发 `interaction.ask` 选项卡（时长、画幅、镜头等）。
适配器会自动应答：选项卡**一律取第一项**；卡片声明可自由文本时回「按默认执行」，
「按要求生成 / 暂不生成」这类确认卡片回第一项「按要求生成」。调用方不需要任何额外参数，
也不会因为没人点选项而超时。

执行环境不参与选项卡应答：它由网关请求头 `X-Doubao-Execution-Environment` 主动选择，
适配器据此改写请求体（见「执行环境」一节）。

五条通道并行，谁先拿到卡片谁答：

1. tool_local SSE 直接推 `interaction.ask`（抢到设备流时）；
2. 补投泵：每 1.2s 拉 `msg/fetch_agent_miss`，把漏投的卡片补进分发链（设备流被
   桌面端占住时的主通道）；
3. agent 轨迹：agent 自己的问句会实时追加进 `trajectory.jsonl`，确认卡片
   （「按要求生成 / 暂不生成」）靠这条判定，不再等静默；
4. 静默窗口：答过卡片后 Agent 静默 35s，兜底认定它在等确认；
5. 无任务空闲：桌面端（如 Mac 客户端）占住 sandbox 时，卡片只出现在它的 UI 上，
   前四条都拿不到；若心跳一直没有任务（或任务持续暂停）超过
   `DOUBAO_CONFIRMATION_NUDGE_AFTER`（默认 60s），adapter 主动回一次「按要求生成」，
   让流程继续。卡片本身仍会显示在桌面端 UI 上，这条只保证不再阻塞。

日志里看到下面这几行即可确认生效：

```text
tool_local agent_miss pump started agent=…
media_interaction detected source=tool_local tool_id=… sandbox=…
media_interaction upload_status=0
media_confirmation detected source=trajectory text=…
media_confirmation detected source=idle_no_task idle=… -> reply=按要求生成
```

远端部署（含 macOS）排查用 `GET /health`：带 `interaction_auto_answer: true` 说明
是新版本，`tool_local` 里的 `sandbox_connects` / `agent_miss_fetches` /
`answered_cards` 能直接看出卡片有没有被接住。没有 `interaction_auto_answer` 字段
就是旧版本适配器，卡片当然还会弹。生成过程中这里就是实时值（多任务会累加，
`active_tasks` 是正在跑的数量），不用等请求结束。

如果请求成功出片、但这些计数全是 0，说明这次 Agent 没走适配器的 sandbox
（切了云主机，或用的是桌面端自己的环境）——卡片归另一个客户端，跟应答逻辑无关。

注意：卡片成立的前提是会话里有可用的本地 sandbox 实例（由豆包工作桌面端创建）。
只跑适配器、不开桌面端时，服务端会判定 client 环境未就绪，Agent 直接切云主机继续跑，
这时不会有卡片，也不影响出片。不要为了“更可靠”打开 `DOUBAO_SANDBOX_INFO_REPORT`，
误报的可用性反而会把 Agent 困在未就绪的环境里。完整探索过程和通道实测见
[INTERACTION_ANSWER.md](INTERACTION_ANSWER.md)。

## 并发与多账号

纯 HTTP 模式下，每个账号默认允许 50 路生成，可通过 `DOUBAO_MAX_CONCURRENCY` 设置为 1–50。每条请求使用独立的会话、运行时和工具工作区；账号签名状态通过共享锁保护。容量已满时返回 HTTP `409`。client-ui 模式仍串行执行。多账号部署应为每个账号分配独立的：

- 适配器进程和端口；
- `runtime/` 目录；
- tool-local workspace；
- Cookie、device ID、BDMS profile 和 signer 状态。

不要在账号之间共享运行时目录或 signer 计数器。派生设备身份时可以共享一个私有 namespace secret，但账号逻辑名称必须保持稳定；该 secret 不是账号凭据，也不能进入源码仓库。调用方应按账号容量排队。具体拓扑见 [MIGRATION.md](MIGRATION.md)。

## 运行时更新

Cookie、`msToken`、设备状态和请求模板会过期或随客户端版本变化。出现 `401`、`block`、签名错误、持续 `completed_without_media` 或工具链协议变化时，应在源环境重新取得运行时文件，再执行 `import-runtime` 并重启对应账号进程。

接口字段和错误码详见 [API.md](API.md)，跨项目部署步骤详见 [MIGRATION.md](MIGRATION.md)。
