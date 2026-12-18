# doubao-http-media-adapter/src 代码深度解析

> 阅读对象：需要改代码 / 排障 / 接手这个适配器的开发者。  
> 范围：`doubao-http-media-adapter/src/` 全部源码——1 个入口 + 3 个顶层脚本 + `doubao_proxy/` 下 21 个模块 + `playground.html`。  
> 说明：本文以"代码实际行为"为准，不引用 README 的宣传性描述；行号来自 2026-11-17 当前工作区（按职责拆包之后）。  
> **重要**：旧版文档里的 `client.py:2593` 这类行号已全部失效。今天（11-17）把 5000 行单文件拆成 8 个模块，并新增了超分重建、参考音频、执行环境、子 agent 短链交付等能力，本文按新结构重写。



---

## 0. 一分钟速查

| 问题     | 答案                                                                                                                                                       |
| ------ | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 它是什么   | 把豆包桌面端"生图 / 生视频 / 生音频 / 纯文本"包装成本地 HTTP + OpenAI 近似兼容端点                                                                                                   |
| 它不做什么  | 不调 Seedream/Seedance/SeedAudio 官方 OpenAPI，全部走桌面端聊天链路 + 技能                                                                                                |
| 主力模式   | `DOUBAO_GENERATION_MODE=protocol`（11-17 起默认）、`DOUBAO_TRANSPORT=http`、`DOUBAO_TOOL_LOCAL=1`                                                               |
| 最脆弱的地方 | 自动应答 `interaction.ask` 卡片（五条通道 + 一条补投泵，见 §7.6）                                                                                                           |
| 最容易踩的坑 | 上游只原生出 720p；非 720p 靠同会话提示词"超分重建"（§6.3），等不到就回退 720p                                                                                                       |
| 今天新增   | 音频 `text_prompt/references/audio_config`、参考音频上传、`resolution` 基片+重建、`is_finish` 富媒体识别、`X-Doubao-Execution-Environment`、子 agent 短链交付、测试台 `request_body` 模式 |
| 已知红    | `selftest` 目前**必然失败**（`selftest.py:61` 断言与 `protocol._with_implicit_default_note` 不一致，见 §15.1）                                                           |



---

## 1. 这个适配器到底是什么

它把"豆包工作（DoubaoWork / doubao.com 桌面端）"的生图、生视频、生音频、纯文本对话能力，包装成一个**本地 HTTP 服务 + OpenAI 兼容端点**。

关键事实（决定了架构的所有形状）：

1. **它不调用 Seedream / Seedance / SeedAudio 的官方 OpenAPI**。它复用豆包桌面端的**聊天链路**：`POST /chat/completion` 起一轮对话，同时挂一条 `tool_local` 长连接当"本地工具执行器"，再通过 `/im/chain/single`（会话链路）和 `/samantha/tool/client_heartbeat`（心跳）观察任务进度。
2. **"生图/生视频/生音频"在豆包侧是"Agent + 技能"**：请求体里 `mention_skill_list` 指向 seedream-50 / seedance-25 / seed-audio，Agent 在执行过程中会调用 `interaction.ask` 向"用户"（这里就是适配器）提问。**自动应答这些提问是本适配器最核心、最脆弱的部分**（§7.5–7.7）。
3. **交付语义是"无水印原始资源"**：默认 `watermark=false`，适配器不会把链路上第一个出现的视频 URL 当成产物，而是要等本轮产物在 canvas 里有了 creation/vid 身份（§8.4）。云端跑拿不到身份时，允许降级交付执行子 agent 的成片短链（§7.9）。
4. **两种生成模式**：`protocol`（纯 HTTP 协议，默认主力）与 `client_ui`（CDP 驱动桌面端 UI，兜底）。传输层另有 `http` / `cdp` 之分。  
   |  |  |  
   | --- | --- |
5. **执行环境是"账号级"配置**：网关按账号下发请求头 `X-Doubao-Execution-Environment: cloud|local`，适配器只在 `cloud` 时改写请求体（§5.3）。**执行环境不会做成选项卡**，也不再参与卡片应答。
6. **音频是对齐火山音频文档的"文本生成音频"入口**：`text_prompt` + 最多 3 个 `references`（内置音色 / 音频 Base64 / 音频 URL）+ `audio_config`，只交付 wav（§5.4、§9.2）。

---

## 2. 目录与分层

```
src/
├── doubao_media_proxy.py      入口 + CLI + 公开 API 再导出 + 本地启动引导（446 行）
├── doubao_ark_assets.py       火山 Ark OpenAPI 客户端（GetAsset / CreateAsset，V4 签名）
├── doubao_bdms_signer.py      a_bogus / FID150 有状态签名器（依赖 work/doubao_bdms_primitives.py）
├── doubao_device_identity.py  每账号稳定设备身份的 CLI（HMAC 派生 16 位 device_id）
├── playground.html            自测 UI（四个页签：生图 / 生视频 / 生音频 / 对话）
└── doubao_proxy/              ← 真正的实现包（21 个模块）
    ├── __init__.py            空壳，声明"仅供入口组装"
    ├── constants.py           任务/技能编号、事件号、媒体识别正则、体积上限、路径锚点
    ├── errors.py              错误类型（含"该换号重试"的 DoubaoUpstreamError 家族）
    ├── logutil.py             轻量日志 + URL 查询串脱敏
    ├── util.py                JSON/secret 读取、头过滤、query 白名单、私有 JSONL 追加
    ├── config.py              Config dataclass + from_env
    ├── interaction.py         卡片纯函数：问句识别、应答块、去重键、拒绝/确认正则、执行环境归一
    ├── audio.py               音频对外字段校验：text_prompt / audio_config → 提示词附加说明
    ├── protocol.py            请求体构建：模板派生、ability、skill_route、执行环境改写、追问链
    ├── sse.py                 SSE 解析、结果扫描、跨事件合并、媒体分类、原始视频 URL 选择
    ├── transport.py           HTTP/CDP 发送、签名 URL、bot 解析、会话 SSE 常驻 watcher
    ├── generation.py          生成编排：协议流、general agent 轮询、卡片通道、超分重建、generate()
    ├── media.py               产物收割：就绪判定、无水印原始资源、短链探测、链上媒体合并
    ├── runtime.py             tool_local 运行时：设备流、卡片提交、任务队列、补投泵
    ├── local_tools.py         Read / Glob / Bash / workspace.apply 与路径沙箱
    ├── reference_media.py     参考素材：ImageX（图）/ VOD（音视频）上传、Ark asset:// 解析
    ├── transcode.py           成片后处理：探测 / 480p / 去音轨 / 转 MOV / 抽尾帧 / Ark 托管
    ├── openapi.py             /openapi.json schema 与 Swagger 页面
    ├── server.py              HTTP 服务：路由、鉴权、统一错误映射
    └── selftest.py            离线自检
```

### 2.1 依赖方向（无环）

```
doubao_media_proxy.py  (入口, __all__ 再导出, 补丁转发)
        │
        ├──► server.py ──► client.py ──► generation.py ──► protocol.py ──► sse.py
        │         │              │            │   └──► interaction.py
        │         │              │            ├──► media.py ──► sse.py / interaction.py
        │         │              │            └──► runtime.py ──► local_tools.py
        │         │              ├──► transport.py ──► sse.py
        │         │              ├──► media.py / runtime.py
        │         │              └──► reference_media.py ──► doubao_ark_assets.py
        │         └──► audio.py / transcode.py / openapi.py / reference_media.py
        └──► 其余模块任意取用
```

- `constants` / `errors` / `logutil` / `util` 是叶子，谁都能用。
- `interaction.py` 是**纯函数层**：卡片扫描、应答块、去重键、拒绝/确认正则全在这里，`runtime` / `generation` / `protocol` 都从这里取，避免同一套规则散落多处。
- `protocol` 依赖 `sse`（`iter_chat_text_blocks` 只有一份实现，见 `protocol.py:876`），防止拒绝判定与文本输出走偏。
- `media` 不依赖 `generation`；`generation` 反向 import `media` 的 `_media_baseline` / `_drop_baseline_media` / `_prose_video_candidates`。这是本次拆包唯一"跨层但无环"的边。
- `client.py` 只剩 303 行：三个 mixin 拼装 + 参考图上传 + 资源注册 + play_info/probe。**读代码建议从 `generation.generate()` 往外扩散**，不要再从 `client.py` 找主干。

### 2.2 三个 mixin 的隐式契约（拆包后最重要的约定）

```python
class DoubaoClient(GenerationMixin, TransportMixin, MediaMixin):
    ...
```

三个 mixin **不是独立类**，它们的方法直接跑在宿主 `DoubaoClient` 上，靠 `self.xxx` 拿共享状态。每个模块的 docstring 头部都写了自己依赖哪些字段：

| mixin             | 文件                  | 依赖宿主提供的字段/方法                                                                                                                                                                                                                                                    |
| ----------------- | ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GenerationMixin` | `generation.py:190` | `config`、`transport`、`_generation_lock`、`_generation_slots`、`_tool_dispatcher_lock`、`_active_tool_runtime`、`_active_result`、`_agent_output_lock`、`_execution_env_local`、`_reference_ids`、`_live_tool_locals`、`_post_json`、`_post_sse`、`_pull_chain`、`play_info` |
| `TransportMixin`  | `transport.py:171`  | `config`、`transport`、`_bot_id`、`_signer`、`_ms_token`、`_ms_token_lock`、`_signing_lock`、`_stream_sandbox`，以及卡片入口 `_handle_media_sse_event`                                                                                                                        |
| `MediaMixin`      | `media.py:140`      | `config`、`_pull_chain`、`_post_json`、`_answer_chain_interactions`、`_raise_on_media_refusal`、`_stream_confirmation_reply`、`_stop_chat_watchers`、`play_info`、`_active_tool_runtime`、`_reference_ids`                                                               |

> **改代码时的硬约束**：新增**请求级可变状态**，必须在 `generation.generate()` 的 `job = copy.copy(self)` 段（`generation.py:1211-1217`）里显式重置，否则会跨并发请求串味。新增 mixin 间调用，只能"mixin → 另一个 mixin 的方法"，不要反向 import 具体类（会成环）。

### 2.3 入口模块的三件事

`doubao_media_proxy.py`（446 行）做三件事：

1. **本地启动引导**（`:152-239`）：IDE 里直接 Run 也能起来。
   - `_load_env_file()`（`:168`）：读适配器根目录 `.env`（`DOUBAO_ENV_FILE` 可换路径，`DOUBAO_SKIP_ENV_FILE=1` 关闭），**只补缺省，不覆盖已有环境变量**。
   - `_apply_runtime_defaults()`（`:192`）：`runtime/`（或 `DOUBAO_RUNTIME_DIR`）存在时，补齐 `COOKIE_FILE / HEADERS_FILE / BODY_TEMPLATE / BDMS_PROFILE_FILE / TOOL_DEVICE_ID_FILE` 与 `DOUBAO_BASE_URL`、`DOUBAO_TIMEOUT=2400`、`DOUBAO_TRANSPORT=http`、`DOUBAO_GENERATION_MODE=protocol`、`DOUBAO_TOOL_LOCAL=1`、`DOUBAO_CAPTURE_DIR`、`DOUBAO_TOOL_WORKSPACE_ROOT` 等默认值，并创建 `runtime/workspace` 与 `~/DoubaoWork/chats`。
   - **注意这里与 `Config` 默认值不同**：IDE 引导把 timeout 推到 2400s，`Config` 自身默认 540s，`.env.example` 写 1200s。排障先看进程实际环境。  
     |  |  |  |  |  |  |  |  |  
     | --- | --- | --- | --- | --- | --- | --- | --- |
2. **CLI**：`make_parser()`（`:253`）+ `main()`（`:320`）。子命令 `image|video|audio|play-info|probe|capture-template|serve|selftest`；**无子命令默认 `serve`**（`:324-326`）。
3. **公开 API 再导出 + 测试补丁转发**：`__all__` 保证 `import doubao_media_proxy as media` 的老用法不破；`_EntryModule`（`:423`）把三个名字的读写转发到真实模块：
   | 名字                    | 真实位置                                |
   | --------------------- | ----------------------------------- |
   | `urlopen`             | `reference_media.urlopen`           |
   | `_ark_asset_client`   | `reference_media._ark_asset_client` |
   | `_desktop_chats_root` | `runtime._desktop_chats_root`       |
   同时 `time` 仍以普通 import 留在入口 `__dict__`（`:53`），测试用它 patch `sleep/monotonic`。**新增补丁点必须在 `_PATCH_FORWARD`（`:416`）登记**，否则测试里 patch 入口对包内调用路径不可见。

---

## 3. 配置：Config 与环境变量

`Config` 是纯 dataclass（`config.py:15`），全部字段由 `Config.from_env()`（`config.py:52`）一次性从环境变量 + 四个"零配置回退文件"生成：

```
<DOUBAO_CAPTURE_DIR>/headers.json      → Config.headers（过滤 UNSAFE_FORWARDED_HEADERS）
<DOUBAO_CAPTURE_DIR>/request-body.json → Config.body_template（★ 协议模式的母版）
<DOUBAO_CAPTURE_DIR>/query.txt         → Config.query（过 _sanitize_query 白名单）
<DOUBAO_CAPTURE_DIR>/ms-token.txt      → Config.ms_token（签名用）
```

默认 `DOUBAO_CAPTURE_DIR = <adapter>/work/doubao-capture`（`constants.py:69`）。

### 3.1 分组速查

| 组          | 变量                                                           | 默认                                                                                  | 作用                                                            |
| ---------- | ------------------------------------------------------------ | ----------------------------------------------------------------------------------- | ------------------------------------------------------------- |
| 传输         | `DOUBAO_TRANSPORT`                                           | `auto`                                                                              | `auto`/`cdp`/`http`；auto 先探测 CDP，失败退 http（`transport.py:174`） |
| 传输         | `DOUBAO_GENERATION_MODE`                                     | **`protocol`**                                                                      | `client_ui`（CDP 点 UI）/ `protocol`（纯协议，默认）                     |
| 传输         | `DOUBAO_CDP_URL` / `DOUBAO_CDP_TARGET_ID`                    | `127.0.0.1:9222` / 空                                                                | CDP 端口与页面 target                                              |
| 鉴权         | `DOUBAO_COOKIE_FILE` / `DOUBAO_COOKIE`                       | 空                                                                                   | 二选一，文件优先                                                      |
| 鉴权         | `DOUBAO_HEADERS_FILE`                                        | capture/headers.json                                                                | 动态请求头（UA、msToken 等）                                           |
| 鉴权         | `DOUBAO_USER_AGENT`                                          | 空                                                                                   | 覆盖 UA（签名必需）                                                   |
| 签名         | `DOUBAO_BDMS_PROFILE_FILE`                                   | 空                                                                                   | FID150 签名 profile（不配则不签名）                                     |
| 签名         | `DOUBAO_BDMS_PAGE_ID` / `_AID` / `_SDK_VERSION`              | `0`/`0`/`1.0.1.20-alpha.14`                                                         | a_bogus 参数                                                    |
| 签名         | `DOUBAO_MS_TOKEN_FILE` / `DOUBAO_MS_TOKEN`                   | capture/ms-token.txt / 空                                                            | 签名需要的 msToken                                                 |
| 生成         | `DOUBAO_TIMEOUT`                                             | `540`（`.env.example` 1200，IDE 引导 2400）                                              | **单次生成总时限**（单调时钟），含超分重建                                       |
| 生成         | `DOUBAO_MAX_CONCURRENCY`                                     | `50`                                                                                | 生成+聊天共享并发槽（1..50，超范围启动即报错）                                     |
| 生成         | `DOUBAO_BOT_ID`                                              | 空                                                                                   | 不填则从模板 `client_meta.bot_id` 或 CDP IndexedDB 反查                |
| 生成         | `DOUBAO_REBUILD_WAIT_SECONDS`                                | `300`                                                                               | 超分重建等新视频的窗口（0 = 不重建）                                          |
| 生成         | `DOUBAO_CONFIRMATION_NUDGE_AFTER`                            | `60`                                                                                | 无任务空闲多久回一次"按要求生成"（0 关闭）                                       |
| tool_local | `DOUBAO_TOOL_LOCAL`                                          | 关                                                                                   | 开启本地工具执行（**必须 `transport=http`**，`generation.py:1221`）        |
| tool_local | `DOUBAO_TOOL_DEVICE_ID_FILE` / `_DEVICE_ID`                  | 空                                                                                   | 设备号，缺了 `start()` 直接报错                                         |
| tool_local | `DOUBAO_TOOL_WORKSPACE_ROOT`                                 | `~/Library/Application Support/DoubaoWork/Default/.doubaowork/agent_mode/workspace` | 本地工具可访问的根之一                                                   |
| tool_local | `DOUBAO_SANDBOX_INFO_REPORT`                                 | 关                                                                                   | 是否回报 `sandbox_info_report(available=true)`（§7.3）              |
| tool_local | `DOUBAO_AGENT_MISS_REPLAY_ALL`                               | 关                                                                                   | 补投泵是否连 Bash/Read/命令一起重放（§7.6）                                 |
| tool_local | `DOUBAO_AGENT_MISS_GRACE_SECONDS`                            | `1800`                                                                              | agent disconnect 后继续补投拉取的宽限                                   |
| 交付         | `DOUBAO_ORIGINAL_WAIT_SECONDS`                               | `120`                                                                               | 等无水印原始身份的兜底窗口                                                 |
| 交付         | `DOUBAO_IMAGE_PROSE_GRACE`                                   | `15`                                                                                | 图片有短链可降级时，留给 canvas 原始身份的宽限（等不到就交付短链）                    |
| 交付         | `DOUBAO_ORIGINAL_POLL_SECONDS`                               | `2`                                                                                 | 上述等待的轮询间隔                                                     |
| 交付         | `DOUBAO_AGENT_LINK_GRACE_SECONDS`                            | `30`                                                                                | 子 agent 成片短链出现后，等原始身份补上的宽限                                    |
| 参考素材       | `VOLC_ACCESS_KEY` / `VOLC_SECRET_KEY` / `VOLC_SESSION_TOKEN` | 空                                                                                   | 仅用于解析 `asset://` 引用与转码托管                                      |

| 转码 | `DOUBAO_TRANSCODE_DOWNLOAD_DIR` / `_BASE_URL` | 空                                             | **两者齐备才启用后处理**                        |      |      |         |
| 转码 | `DOUBAO_TRANSCODE_UPLOAD_ASSET`               | `1`                                           | 产物入 Ark 素材库（否则保留 `/files` URL）        |      |      |         |
| 服务 | `DOUBAO_PROXY_TOKEN`                          | 空                                             | 非空即要求 `Authorization: Bearer`；非回环监听必填 |      |      |         |
| 观测 | `DOUBAO_SSE_TRACE_FILE`                       | 空                                             | SSE / 工具上传 JSONL                      |      |      |         |
| 观测 | `DOUBAO_INTERACTION_CAPTURE_FILE`             | `<adapter>/runtime/interaction-capture.jsonl` | 卡片原始结构落盘（`interaction.py:292`）        |      |      |         |
| 观测 | `DOUBAO_LOG_LEVEL`                            | `info`                                        | \`debug                               | info | warn | error\` |

### 3.2 几个"从模板里榨出来的"字段

- `tool_sandbox_id`（`config.py:69-78`）：从模板 `ext.general_task_param` → `client_option.sandbox_id` 读出。它是**模板里的 deferred-sandbox 占位**，会话创建后服务端会替换成真实 sandbox，`client._stream_sandbox` 随之更新（`runtime.resubscribe`）。
- `query` 的三级回退：`DOUBAO_QUERY` → `query.txt` → 从最近 5 个 `saman_*.log` 里正则抓 `https://www.doubao.com/chat/completion?...`（`util.py:73`）。抓出来还会过 `_sanitize_query`，**只保留 `PUBLIC_QUERY_KEYS` 白名单里的键，msToken/a_bogus 一律丢弃**（`constants.py:73`）。全空时兜底 `scene=chatsse`。
- `Config.require_auth()`（`config.py:158`）：只有在 `cookie` 和请求头里的 Cookie 都没有时才报错——所以 CDP 模式（浏览器自带 cookie）不需要导出 cookie。

---

## 4. HTTP 层（server.py）

### 4.1 路由表

| 方法   | 路径                                     | 行为                                                | 关键实现            |
| ---- | -------------------------------------- | ------------------------------------------------- | --------------- |
| GET  | `/health`                              | 传输/模式/并发 + `tool_local` 计数快照                      | `server.py:389` |
| GET  | `/v1/auth-check`                       | 只校验 Bearer，不打上游                                   | `:417`          |
| GET  | `/openapi.json` / `/docs` / `/swagger` | 手写 OpenAPI 3.0.3（`openapi.py:23`）+ Swagger UI     | `:406`          |
| GET  | `/` `/ui`                              | playground.html                                   | `:410`          |
| GET  | `/files/<name>`                        | 转码产物下载（`safe_download_name` 白名单）                  | `:423`          |
| POST | `/v1/images/generations`               | 同步长请求                                             | `:512`          |
| POST | `/v1/videos/generations`               | 同步长请求 + 转码后处理                                     | `:523`          |
| POST | `/v1/audio/generations`                | `text_prompt`（或 `prompt`/`input` 别名）+ 参考音频 + 音频参数 | `:554`          |
| POST | `/v1/chat/completions`                 | OpenAI 兼容，可流式                                     | `:575`          |
| POST | `/v1/videos/play-info`                 | `vid` → 播放信息                                      | `:606`          |
| POST | `/v1/reference-images`                 | 原始二进制上传参考图（不走 JSON body）                          | `:491`          |
| POST | `/v1/probe`                            | 打上游 `query_video_gen_info` 验会话                    | `:609`          |

POST 路由用表驱动：`Handler._post_routes`（`:692`）。新增端点 = 写一个 `_post_xxx(body, execution_environment)` + 在这里注册 + 补 `openapi.py` + 补 `playground.html`。

### 4.2 handler 的四个通用机制

1. **请求 ID + 耗时日志**：`parse_request` 埋 `_request_id`/`_request_started`（`:183`），`log_request` 输出 `ip port=... req=xxxxxxxx POST /path status=200 1234ms`。排障时按 `req=` 串日志。
2. **两种错误体形状**：
   - OpenAI 路由（`/v1/chat/completions`）→ `{"error": {"message","type","code","refusal_text"}}`（`:242`）。
   - 媒体路由 → 扁平 `{"error": "...", "type": ..., "code": ...}`，并**尽量附 `execution_environment`**（`:264-268`），因为任务失败时网关拿不到成功体，只能从错误体里读执行环境。
3. **统一异常→状态码映射**（`_respond_error`，`:612`）：
   | 异常                                   | HTTP | 媒体路由体                                                    | 网关应有的动作                      |
   | ------------------------------------ | ---- | -------------------------------------------------------- | ---------------------------- |
   | `DoubaoBusyError`                    | 409  | `{"error", "type":"busy", "code":"account_busy"}`        | 账号并发满，等或换号                   |
   | `DoubaoTimeoutError`                 | 504  | `{"error", "type":"timeout", "code":"upstream_timeout"}` | 超时                           |
   | `DoubaoUpstreamError` 家族             | 502  | `{"error", "type":"upstream_error", "code": exc.code}`   | **换号重试，别判死**                 |
   | `DoubaoMediaRefusalError`            | 400  | `{"error","code":"media_refusal","refusal_text"}`        | 端侧拒绝，确定性失败                   |
   | 其他 `DoubaoError`/`ValueError`/JSON 错 | 400  | `{"error": msg}`                                         | 参数问题                         |
   | 未捕获异常                                | 500  | `{"error": "internal error: <TypeName>"}`                | 回显 traceback 到 stderr，不回给客户端 |
   这套映射是"网关换号策略"的契约：**502 = 换号，400 = 不换**。`errors.py:28-55` 的注释在解释这条契约；`DoubaoChainError.code="chain_unavailable"`、`DoubaoTransportError.code="upstream_unavailable"`。
4. **响应只写一次**：路由自己写完响应（如 chat SSE 流）时返回 `_RESPONSE_WRITTEN` 哨兵，`do_POST` 不再包 200（`:53`、`:466-468`）。

### 4.3 执行环境头的注入位置

`_dispatch_post`（`:472`）：

```text
path == /v1/reference-images → 单独走二进制上传（不读 JSON）
读取 JSON body（≤1MiB）
execution_environment = normalize_execution_environment(头 X-Doubao-Execution-Environment)
非 chat 路由 → body["execution_environment"] = 选中值（"" 也会写，表示"不指定"）
按表分发
```

**非法/缺省一律按"不指定"处理，不拒绝请求**——老网关不带这个头也要能照常跑。

### 4.4 视频路由的独有步骤（顺序很重要）

`server.py:523-552`：

```text
pop prompt
pop reference_media / duration_match_reference
validate_video_reference_capability(model, reference_media, reference_images)
   └─ 只拒"仅参考音频 + 非 2.5 模型"，不降档（protocol.py:42）
resolve_reference_media() → attachments + registrations
   └─ attachments 合并进 body["reference_images"]
   └─ registrations 暂存 body["_reference_registrations"]（等 build_request 拿到 local_message_id 才能注册）
resolve_auto_video_duration(body, registrations, match_reference_duration)
   └─ duration=-1 或 *_match_reference → 对齐第一段参考视频时长（4–30s 夹紧）
client.generate("video", prompt, body)
finalize_video(config, body, result)   ← 后处理在 server 层做，不在 client 里
```

> `finalize_video` 放在 server 而不是 client，是因为它只依赖"HTTP 响应体"这一层语义（480p/mov/尾帧这类**请求级参数**），client 只负责拿到媒体。

### 4.5 音频路由的独有步骤（11-17 新增）

`server.py:554-573`：

```text
prompt = extract_audio_text_prompt(body)          # text_prompt / prompt / input，≤3000 字
config_hints = normalize_audio_config(body.pop("audio_config"))   # wav only；语速/音量/音高→提示词
references = body.pop("references")
attachments, registrations, notes = resolve_audio_references(client, references)
   ├─ speaker → 提示词里写"音色：X"
   ├─ audio_url / audio_data → 下载/解码 → VOD 上传 → 附件 + registration
   └─ 每个附件追加一条"第N个附件音频（对应 @音频N）已随本消息提供"
body["reference_images"] = attachments            # 音频也走 10052 附件块
body["_reference_registrations"] = registrations
prompt = compose_audio_prompt(prompt, notes, config_hints)   # 原文 + "\n\n" + 指引
client.generate("audio", prompt, body)
```

`duration` 校验在 `build_request` 里（`protocol.py:490-502`）：必须是 1–120 的整数，否则 400。

---

## 5. 请求体构建（protocol.py）

### 5.1 两种形态：ability 模式 vs skill_route 模式

`build_request()`（`protocol.py:463`）先判模板是否"现代模板"：

```python
modern_template = template if isinstance(template, dict) and "client_meta" in template else {}
skill_route = bool(modern_template and (
    (isinstance(template_ext, dict) and template_ext.get("resourcemention") == "1")
    or "chat_ability" not in modern_template
))
```

|         | ability 模式（老/简模板）                                                                | skill_route 模式（现代 work 模板，主力）                                           |
| ------- | -------------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| 技能声明    | 顶层 `chat_ability`（JSON 字符串，双层：`ability_type` + 内层 `ability_param`）               | `option.aggregate_params.mention_skill_list = '["seedance-25"]'`        |
| 提示词（视频） | `_direct_media_prompt()` 加"直接生成，无需确认，选项默认第一项"                                    | `_routed_media_prompt()`："生成一段视频：…（模型：…，时长：5秒）"                         |
| 提示词（图片） | 同上                                                                               | 提示词 + 画幅/分辨率/模型参数后缀（**不再拼 skill:// 链接**）                                |
| 提示词（音频） | **直接报错**："audio generation requires the DoubaoWork skill-route request template" | 前缀 `[Seed Audio 1.0](skill://seed-audio?type=2&id=352734720258)` + 参数后缀 |
| 模板融合    | `_merge_template_ability()` 合并 vendor 私有字段（`protocol.py:168`）                    | `_refresh_general_task_param(..., ext_copy=True/False)`                 |

技能编号硬编码在 `constants.py:14-30`：

```python
"image": {"display_name": "Seedream 5.0 Pro", "name": "seedream-50", "external_skill_id": "360075272194"}
"video": {"display_name": "Seedance 2.5",    "name": "seedance-25", "external_skill_id": "353376777986"}
"audio": {"display_name": "Seed Audio 1.0",  "name": "seed-audio",  "external_skill_id": "352734720258"}
```

### 5.2 请求体骨架

`build_request` 的返回是一个"桌面端聊天请求"：

```jsonc
{
  "client_meta": { "local_conversation_id": uuid, "conversation_id": "", "bot_id": ..., "local_permissions": [...] },
  "messages": [{
    "local_message_id": uuid,          // ★ 参考素材注册必须用这个 id
    "content_block": [
      { "block_type": 10052, ...attachments },   // 有参考图/参考音视频时插在最前
      { "block_type": 10000, content.text_block.text = 提示词 }
    ],
    "message_status": 0
  }],
  "option": { ..._request_defaults(now) 与模板 option 合并, general_task_param, aggregate_params },
  "user_context": [],
  "ext": { "answer_with_suggest": "0", "resourcemention": "1", "is_finish": "1", "general_task_param": ... }
}
```

`_request_defaults()`（`protocol.py:409`）是一大坨桌面端默认值（`send_message_scene`/`tts_switch`/`recovery_option`/`model_config`…）。它们看起来无用，但**保持与桌面端一致可以降低被风控的概率**，改之前先抓包对比。

### 5.3 改写函数：把本地环境伪装成桌面端（以及云模式反向抹掉）

| 函数                                      | 位置                | 做什么                                                                                                                                                                                                                           |
| --------------------------------------- | ----------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `_refresh_general_task_param()`         | `protocol.py:230` | 重写 `thread_local_message_id`、`client_env_id`（分享同一个 `shared_env_id`）、`sandbox_id`（`ext_copy=True` → `deferred-sandbox-*`，否则 `sandbox-*`）、`sandbox_env_id`、`workspace`、`shared_folder_path`、`agent_workspace.local_skill_paths` |
| `_refresh_agent_task_param()`           | `:215`            | 只改 `workspace`                                                                                                                                                                                                                |
| `_force_cloud_task_param()`             | `:293`            | 云电脑模式：`runtime_type=1`、`enable_sandbox=false`、**抹掉本地设备/沙箱/工作区字段**（`_CLOUD_STRIPPED_CLIENT_OPTION_KEYS`，`:275`）、`task_input_json` 只剩 `project_context`                                                                         |
| `_force_cloud_agent_task_param()`       | `:320`            | 同类抹除（`_CLOUD_STRIPPED_AGENT_TASK_KEYS`，`:283`），只留 `runtime_type` 与其余字段                                                                                                                                                        |
| `apply_execution_environment_request()` | `:339`            | 只在 `cloud` 时动作，并顺手把 `option.support_lazy_fetch_stream=False`；`""`/`local` 保持模板原样                                                                                                                                              |

**工作区路径**由 `_request_workspace()`（`protocol.py:206`）生成：

```
~/DoubaoWork/chats/<YYYY-MM-DD>/api-<local_conversation_id[:12]>
```

这解释了为什么 `ToolLocalTaskRuntime._checked_path` 要校验 `api-<12位>` 与会话匹配（`runtime.py:904`）——**目录名就是并发隔离标识**。

### 5.4 音频提示词的拼装（新增）

音频走的是 skill_route，`build_request` 内（`:568-573`）：

```python
skill_link = f"[{display_name}](skill://seed-audio?type=2&id={external_skill_id})"
routed_prompt = f"{skill_link} {prompt}（时长 30 秒, 模型 …）"
```

`audio.py` 只做对外字段的"翻译"，不改请求形状：

- `extract_audio_text_prompt()`（`:18`）：`text_prompt` 主字段，`prompt`/`input` 兼容别名；非空、≤3000 字。
- `normalize_audio_config()`（`:35`）：`format` 只允许 `wav`（其余明确报"需要转码"）；`sample_rate` 必须正整数；`speech_rate`/`loudness_rate`/`pitch_rate` 必须数字；`enable_subtitle=true` 直接拒。
- `compose_audio_prompt()`（`:74`）：把参考音频指引与参数说明以 `\n\n` 拼在 `text_prompt` 后面。

### 5.5 追问链：`build_follow_up_request()`

`protocol.py:896`。用途：确认卡片是纯文本问句时，往**同一个会话**追加一条用户消息。

与首次请求的差异：

| 字段                                       | 首次                 | 追问                          |
| ---------------------------------------- | ------------------ | --------------------------- |
| `client_meta.local_conversation_id`      | uuid               | `""`                        |
| `client_meta.conversation_id`            | `""`               | 链路最新消息的 conversation_id     |
| `last_section_id` / `last_message_index` | 空                  | 链路最新消息的 section/index       |
| `option.need_create_conversation`        | `True`             | `False`                     |
| `option.conversation_init_ext`           | 有                  | **删除**                      |
| `aggregate_params.mention_skill_list`    | `["seed-audio"]` 等 | `[]`                        |
| 顶层 `chat_ability`                        | 可能                 | **删除**                      |
| `messages`                               | 提示词                | 一句 `按要求生成` / `允许` / `按默认执行` |

### 5.6 文本对话请求：`build_chat_request()`

`protocol.py:753`。`_chat_prompt()`（`:716`）把 OpenAI `messages` 压成**一段纯文本**：

- 单条 user → 直接用；
- 多轮 → `以下是本次对话的上下文：\n\n用户：…\n\n助手：…\n\n请基于以上上下文回复最后一条用户消息。`
- system → 前缀 `系统指令：\n…`


即：**适配器侧无多轮状态**，每次把历史塞进提示词。`mention_skill_list` 固定 `"[]"`、`resourcemention` 被 `pop` 掉，确保这是普通聊天而不是技能任务；执行环境仍按请求头改写。

### 5.7 能力校验（"不降档，也不发注定失败的请求"）

- `validate_video_capability()`（`protocol.py:65`）：分辨率必须是 `480p/720p/1080p/1k/2k/4k`。上游原生只输出 720p，其余档位由适配器先出 720p 基片再提示词超分重建，因此**不再按模型编码限制上限**。
- `_VIDEO_RESOLUTION_PIXELS`（`:22`）只做档位白名单；`_VIDEO_BASE_RESOLUTION="720p"`（`:31`）。
- `video_model_supports_audio_only_reference()`（`:34`）：只有 2.5 允许"仅参考音频"；`validate_video_reference_capability()`（`:42`）在"参考里没有图/视频且模型非 2.5"时 400。
- **这些校验放在 adapter 的校验层（4xx），网关与测试工具不做能力判定**——项目里的明确约定：能力预期不支持的请求不应该打到豆包。

---

## 6. 生成主流程（protocol 模式）

入口：`DoubaoClient.generate()`（`generation.py:1183`）。

### 6.1 `generate()` 的骨架

```text
1. _reset_execution_environment()
2. environment_mode = normalize_execution_environment(options["execution_environment"])
   → record_execution_environment(mode)         # 线程本地，错误体/结果体都要读
3. 校验：prompt 非空、watermark 是 bool、video 能力
4. generation_mode == "client_ui" → 抢 _generation_lock（非阻塞）
   → _generate_via_client_ui() → _apply_media_preference() → 释放
5. 否则：
   a. _generation_slots.acquire(blocking=False)      # 满则 409 account_busy
   b. job = copy.copy(self)                          # ★ 每请求隔离
      job._active_tool_runtime=None / _active_conversation_id="" / _chat_watchers=[]
      job._reference_ids=set() / _generation_deadline=None
   c. tool_local 开启 → 校验 transport=="http"
      → tool_runtime = ToolLocalTaskRuntime(job, ToolLocalDispatcher(self))
      → self._live_tool_locals[id(runtime)] = runtime
      → _start_task_runtime(job, runtime)           # attach + start（此时还不建流）
   d. result = job._generate_via_protocol()
   e. tool_runtime.downloads_for(conversation_id) → local_files
      → 同时补进 urls/media_urls/video_urls/audio_urls，按 kind 修正 status
      → result["tool_local"] = summary()；self._last_tool_local = 同一份
   f. job._apply_media_preference(deadline=job._generation_deadline)
   g. finally: _stop_chat_watchers → 摘除 live 计数 → _finish_task_runtime → 释放并发槽
```

`copy.copy(self)` 只重置**请求级状态**。锁、semaphore、dispatcher、签名器、`_live_tool_locals`、`_last_tool_local`、`_stream_sandbox` 都是共享的。所以并发安全靠：

- `_generation_slots`（BoundedSemaphore，容量 1..50）；
- `_generation_lock`（client_ui 全局单例）；
- `_signing_lock` / `_ms_token_lock`（签名器有状态，必须串行）；
- `_tool_dispatcher_lock`（dispatcher 的创建/切换/计数合并）；
- `_agent_output_lock`（子 agent 短链回流去重）。

### 6.2 `_generate_via_protocol()`（`generation.py:1263`）时序

```text
deadline = now + config.timeout ; self._generation_deadline = deadline
self._generation_prompt = prompt                       # 拒绝判定要剔除提示词回显

★ 超分重建前置：kind=video 且 resolution 非空且 != 720p
   rebuild_target = resolution ; options.resolution = "720p"
   （发给上游的基片请求与提示词都写 720p；后处理仍读调用方 body 的目标档位）

require_original = not options.watermark               # ★ 默认 True
registrations = options.pop("_reference_registrations") or []
_reference_ids = _collect_reference_ids(registrations)

body = build_request(kind, prompt, options, template, bot_id)
if registrations:
    _register_reference_resources(registrations, body.messages[0].local_message_id, bot_id)
if tool_local: active_tool_runtime.local_conversation_id = body.client_meta.local_conversation_id

result = _post_sse("/chat/completion", body,
                   stop_after_downlink=tool_local, keep_open=tool_local)
result["kind"] = kind ; self._active_result = result    # 补投泵/轨迹按这个字典回流短链

if tool_local: _prime_tool_stream(conversation_id)      # 拉一次链路 → 真实 sandbox → resubscribe
if 没有常驻 watcher: _continue_async_stream(result)     # 用 task_id + seq_start 续流
_raise_on_media_refusal(result)                         # 关闭 tool_local 时也要判拒

if tool_local:
    conversation_id 必须存在（否则列出 errors/events 报错）
    _bind_tool_conversation(conversation_id)
    thread_id, initial_chain, source = _wait_for_general_task(conversation_id)
    resubscribe(_chain_sandbox_id(initial_chain))
    _scan_result(initial_chain, result, "chain")
    while not errors:
        ── 每轮固定动作 ────────────────────────────────
        _answer_chain_interactions(settled_chain, answered)
        _raise_on_media_refusal(result, settled_chain)
        _subscribe_chain_sandbox(settled_chain)        # 真 sandbox / agent id 一出现就登记
        media_ready = _video_ready(...) 或 bool(media_urls)
        reply/key = _media_interaction_reply(settled_chain)
        若没有 reply: reply,key = _stream_confirmation_reply(...)
        ── 分支 ──────────────────────────────────────
        if reply and key not in answered:
            answered.add(key)                           # 先标记再发，防重复
            body = build_follow_up_request(body, chain, reply)
            _stop_chat_watchers(); result.stream_text = ""
            confirmation = _post_sse(..., live_result=result)
            result.confirmations += 1 ; general_agent.rounds += 1
            thread_id, settled_chain, source = _wait_for_general_task(...)
            _scan_result(...) ; continue
        else:
            agent = _run_general_agent(thread_id, confirmation_*, deadline)
            settled_chain = agent.confirmation_chain or _pull_chain(...)
            ... 再判 media_ready / 卡片 / 错误
            settled_chain = _merge_chain_media(conversation_id, result, kind, ...)
            break 当 media_ready 或不再有卡片
    result.events.GENERAL_AGENT_HEARTBEAT = polls ; result.general_agent = {...}
result.finished = True

视频/音频兜底再解析一次 URL：
  video 无 video_urls → _resolve_video_media()
  audio 无 audio_urls → _resolve_audio_media()

if rebuild_target 且无 errors 且已有视频：
  _rebuild_video_resolution(result, body, rebuild_target, require_original=...)

终态 status（只回答"有没有媒体"，身份是否就绪交给 _apply_media_preference）：
  failed / succeeded / completed_without_media / pending
result.execution_environment = last_execution_environment()
```

### 6.3 超分重建：`_rebuild_video_resolution()`（11-17 新增）

`generation.py:1481`。设计目标：**在不换会话、不超预算的前提下，把 720p 基片"提示词重建"成目标档位**。

```text
conversation_id = _conversation_id(result)
baseline = _media_baseline(result)          # 基片身份/URL/本地文件/已落定块 URL 快照
chain = _pull_chain() ; _scan_result(...)
body = _submit_follow_up("将这个视频的分辨率改为<target>", result)
result["resolution_rebuild"] = target

budget_deadline = _generation_deadline      # ★ 沿用本轮预算，不再续时
window = DOUBAO_REBUILD_WAIT_SECONDS (300)
deadline = min(budget_deadline, now + window)

tool_local: thread_id, chain = _wait_for_general_task() → resubscribe → scan

while now < deadline:
    delivered() = _video_ready(result, require_original, baseline)
                  or _accept_finished_rebuild_video(result, baseline)
    if delivered(): _drop_baseline_media(result, baseline) → return
    if thread_id: _run_general_agent(..., media_baseline=baseline)
                  → scan → 若 confirmation_requested 就 _rebuild_reply + 再追问
    否则: _merge_chain_media(..., media_baseline=baseline)
          （DoubaoTimeoutError 只 break，不判死）
    再判 delivered / errors / 追问
    sleep 2

窗口耗尽：
  保留 720p 基片（不 drop baseline）+ result["resolution_rebuild_fallback"]="no_new_media"
  日志 video_resolution_rebuild fallback ...
```

两个关键判定：

- **只认基线之后的新视频**：链路会把上一轮 720p 一并回放，所以 `_video_identity` / `_resolve_video_media` / `_probe_prose_video_links` 都带 `baseline` 维度（`media.py:166/239/263`）。
- **`is_finish` 富媒体块是另一种产物形态**：豆包可能不在本轮重新生成，而是在 sandbox 里直接转码，产物只是 `rich_media_layout_block` 里的 super_tool 资产（没有 creation/vid）。`sse._record_finished_video_block()`（`sse.py:138`）只收 `is_finish=1` 的块，`media._accept_finished_rebuild_video()`（`:316`）探测通过后把它单独作为成片（`media_source="prose_link"`），避免把同链上的源片/中间文件当结果。

> 为什么不再"续时"：续时会让单次请求突破网关每跳预算，结果是网关先放弃、适配器继续空转。等不到新片时回退基片交付，比整轮 504 再换号重烧一遍划算。

### 6.4 四个并行观察通道

| 通道 | 实现 | 频率 | 提供什么 |
|---|---|---|---|
| 会话 SSE（常驻） | `_ChatStreamWatcher`（`transport.py:110`）→ `consume_sse(stop_after_downlink=False)` | 实时 | `conversation_id`、卡片（`DOWNLINK_CMD`/`FULL_MSG_NOTIFY`）、正文增量 |
| 心跳 + 链路轮询 | `_run_general_agent()`（`generation.py:874`）→ `/samantha/tool/client_heartbeat` + `_pull_chain()` | 2s | 任务状态（1..5）、tool_calls 数量、媒体、卡片 |
| tool_local 长连接 | `runtime.ToolLocalRuntime._run()`（`runtime.py:351`） | 实时 | `interaction.ask` 工具调用、`sandbox` 命令、`workspace.apply` |
| 补投泵（pull） | `Dispatcher._miss_loop()`（`runtime.py:1055`） | 1.2s | 按 agent_id 拉 `fetch_agent_miss` 的未消费消息（§7.6） |

`_ChatStreamWatcher` 的合并策略很关键（`transport.py:131-155` + `_merge_live_sse` `:86`）：它**只合并媒体/正文/会话标识/资产身份，不合并 `errors`/`finished`**——常驻连接被服务端提前收掉不算本轮失败，判定仍以心跳和链路为准。

### 6.5 任务 ID 的两级来源

`_wait_for_general_task()`（`generation.py:856`）：最多等 5 秒，每 0.5s 拉一次链路，从任意 key 名归一化后匹配 `threadid` / `generaltaskthreadid`（`_collect_named_values`）。拿到了返回 `("chain", thread_id)`；拿不到就退化成用 `conversation_id` 当 task_id（`task_id_source="conversation_id"`，心跳会一直查不到 task）。

这个函数还有一个副作用：**每次拉链路都会 `_subscribe_chain_sandbox()`**，看到真实 sandbox 就 resubscribe、看到 `ext.reply_unique_key` 就登记 agent id（`generation.py:120` 的 `_chain_agent_ids`）。云端跑时这是补投泵唯一的 agent id 来源。

### 6.6 链路查询的抖动重试（新增）

`_pull_chain()`（`generation.py:614`）对 `/im/chain/single` 的业务错误码做了分类：

- 成功态但没有 `pull_singe_chain_downlink_body` → 直接 `DoubaoChainError`（502 换号）。
- `712010703`（调用下游服务器失败）/ `712017001`（数据不存在）→ 视为刚建会话的瞬时态，**原地重试 3 次、间隔 1s**。
- 其他错误码 → 不猜，直接 `DoubaoChainError`。

把链路错误保持为"上游故障"而不是 400，是网关"换号重试"能生效的前提（`generation.py:151-157` 的注释）。

---

## 7. tool_local 运行时（runtime.py + local_tools.py）—— 最需要理解的部分

### 7.1 三个类的关系

```
ToolLocalRuntime(LocalToolMixin)   单条 sandbox SSE 流的读写、工具执行、卡片提交
      ▲
      ├── ToolLocalTaskRuntime     每次生成一个：串行队列 + 结果缓存 + 会话/工作区隔离
      └── ToolLocalDispatcher      每进程一个：单设备流 + 事件按会话路由 + 补投泵
```

- **Dispatcher 是唯一持有设备流的人**：服务端对"同设备重复建流"会停靠数分钟，所以必须复用（`runtime.py:187` 的 `resubscribe`）。
- **TaskRuntime 只消费**：`_events` 队列里是 `(method, event)`，`_work()` 串行执行；`_handle_command` 与 `Read/Glob` 走 `dispatcher._workspace_lock` 串行（防止同一 workspace 并发写，`runtime.py:886`）。
- `generate()` 里 `ToolLocalTaskRuntime(job, ToolLocalDispatcher(self))`（`generation.py:1223`）：dispatcher 首次创建会被记到 `client._tool_dispatcher`，后续复用；但**任务开始时不建流**（`_start_task_runtime`，`generation.py:1088`），等链路给出真实 sandbox 才 `start()`。

### 7.2 SSE 事件分派

`_run()` 里按 `event_type` 分流（`runtime.py:416-420`）：

| event_type | 含义 | 处理 |
|---|---|---|
| `2` | 命令（设备级广播） | `_handle_command`：`sandbox` 命令由 Dispatcher 自己处理；`local.workspace.apply` 进 TaskRuntime 队列 |
| `1` | 工具调用（按 sandbox 路由） | `_handle_tool_call`：`Read` / `Glob` / `Bash` / `interaction.ask` / 其他（回 `UNSUPPORTED_LOCAL_TOOL`） |


重连策略：指数退避 `min(30, 2**(n-1))`，实际 `wait(delay*0.75)`；`opened_once` 为真后连接异常**不置 `_error`**（流被抢是常态，靠链路/补投泵兜底）。连接超过 15 秒才建上会打 `tool_local stream late connect` 警告（`:384-390`）。

### 7.3 `sandbox` 命令：为什么不回报 available

`_handle_sandbox_command()`（`runtime.py:448`）：

- `type=1` connect：登记 `agent_id → sandbox_id`（补投泵靠它）、必要时设置 `client._stream_sandbox`、`sandbox_connects += 1`，然后 `_after_agent_registered()` → `register_agent()` 启动补投泵。
- `type=2` disconnect：不直接删 agent id，走 `_retire_agent()` 保留 `DOUBAO_AGENT_MISS_GRACE_SECONDS`（默认 1800s）——执行子 agent 交完成片就断，队列里那条消息还没拉过。
- **默认不调 `sandbox_info_report(available=true)`**。原因写在注释里（`:486-489`）：adapter 没有真正的本地 sandbox 实例，一旦声称可用，Agent 会留在 client 环境里调 `interaction.ask`，服务端判定环境未就绪后返回"本次工具未执行"，白等十几分钟才切云主机。需要时 `DOUBAO_SANDBOX_INFO_REPORT=1` 显式开启。

> 注意 `ToolLocalRuntime.__init__` 里有一句旧注释（`runtime.py:127-130`）说"同样必须回报"，与实现相反。**以实现和 `:486` 的注释为准**，别被那句带偏。

### 7.4 本地工具实现（安全边界）

四个工具都在本地进程内完成，**共同点：所有路径必须落在 `workspace_root` 或 `~/DoubaoWork/chats` 内**（`local_tools.py:33` 的 `_within_workspace`）。

| 工具 | 位置 | 支持 | 安全校验 |
|---|---|---|---|
| `Read` | `local_tools.py:131` | offset/limit、行号（`read_config`）、`total_lines/truncated` | `_checked_path`（NUL 检查、`resolve()` 后必须 `relative_to` 某个根） |
| `Glob` | `:217` | 排序、`max_results`（1..5000）、目录/软链开关、truncated 场景 | 模式里禁 `..`；静态前缀必须落在根内；每个命中再校验 |
| `Bash` | `:323` | **只允许** `ls` / `cat` / `curl` | `ls/cat` 非选项参数必须通过 `_checked_path`；`curl` 只允许 `-L/-s/-S/--location/--silent/--show-error`，必须 `-o OUTPUT` + 一个 URL，URL 必须 `https` 且 host ∈ `aka.doubaocdn.com` / `*.doubaocdn.com` / `*.byteimg.com`，落盘 ≤100 MiB |
| `workspace.apply` | `:52` | `ensure_dir` / `ensure_file` / `write_file(replace/append/create_only/keep)` | 每个 operation 单独 try，失败计 `partial_success` |

Bash 的 Windows 特殊处理（`local_tools.py:334-341`）：

```python
posix = os.name != "nt"
argv = shlex.split(command, posix=posix)
if not posix: argv = [_unquote_arg(a) for a in argv]   # 剥掉成对引号
```

POSIX 模式会把 `C:\Users\...\a.png` 的反斜杠当转义符，文件被写到怪名字上——**这是实测踩过的坑，别改回去**。

下载类 `curl` 成功后会把目标文件登记到 `self._downloads[conversation_id]`，之后 `generate()` 会把它转成 `local_files` + `file://` URL 交付（`generation.py:1228`）。

### 7.5 卡片应答策略（本项目的"大脑"）

统一的应答构造器：`build_interaction_answer_block()`（`interaction.py:198`）。策略表：

| 卡片形态 | 应答 |
|---|---|
| `question_capability.allow_text` | 自由文本 `按默认执行` |
| 有 `options` / `display_option` | 一律取第一项（**执行环境不参与卡片应答**） |
| 无选项但文案像"确认生成" | 自由文本 `按要求生成` |
| 既无选项也无 allow_text | 兜底 `按默认执行` + warn 日志（避免整卡无人应答卡到超时） |
| 卡片已 `status ∈ {2,3}` 或全部 answer.status==2 | 直接 `resolved`，不重发 |

文本通道的"允许/拒绝"类授权行会**回第一项具体选项**而不是"按默认执行"（语义不通），见 `interaction._media_interaction_reply()`（`:303`）的 `bare_only` 分支与 selftest 的 `是否允许下载参考视频` 用例。

`_submit_interaction()`（`runtime.py:259`）：

- 同一张卡可能同时来自 5 条通道，只有**上游确认**后才进 `_resolved_interactions`；
- 失败**不进**已答集合（保持可重试），且有 `expires_at`（云端通知带 TTL）、`_expired_interactions`（agent 侧 120 秒超时）；
- 计数：`answered_cards` / `upload_count` / `upload_error_count`，都在 `/health` 里。

> 一个容易忽略的闸门：`runtime.has_confirmation_card` 为真时，`_stream_confirmation_reply()` 直接返回空（`generation.py:782`）。**看到结构化确认卡就只走原生提交**，再发一句聊天"按要求生成"会另起一轮并打断原来那轮，卡片却仍挂着。

### 7.6 五条卡片通道 + 一条兜底

| # | 通道 | 代码 | 识别方式 |
|---|---|---|---|
| 1 | tool_local SSE `tool_call` | `runtime._handle_tool_call`（`:770`）→ `_interaction_result`（`:705`） | `tool_call.name == "interaction.ask"` |
| 2 | 链路 `interaction_ask_block` | `generation._answer_chain_interactions`（`:512`） | `_extract_interaction_clarifies`（`interaction.py:155`）扫**全量**消息（卡片会被后续消息推进历史） |
| 3 | 云端通知 `general_interaction_ask_notify` | `generation._answer_notify_card`（`:449`） | `_interaction_notify`（`interaction.py:381`）按**负载结构**找，不看事件名；校验 `operation ∈ {1,2}` 与 TTL |
| 4 | 消息全文 `FULL_MSG_NOTIFY` | `generation._answer_stream_cards`（`:492`） | `_interaction_cards`（`interaction.py:406`）递归找 `interaction_ask_block` 且带 `clarify_id` |
| 5 | agent 轨迹 `trajectory.jsonl` | `runtime._watch_trajectory`（`:590`） | 从 `workspace.apply` 的 path/content 里解析 `interaction.ask` tool_calls；路径 `.sessions/<会话>/agents/<agent>/` 同时给出 agent id |
| 兜底 | 补投泵 `fetch_agent_miss` | `Dispatcher._miss_loop`（`:1055`）/ `_handle_agent_miss`（`:1094`） | 按 agent_id 拉未消费消息；默认只接管 `interaction.ask`（`DOUBAO_AGENT_MISS_REPLAY_ALL=1` 才全接管） |

**为什么要这么多通道**：桌面端（Mac 客户端）会先占住同一个 sandbox 的 SSE，服务端"谁先占谁收到"。适配器此时收不到 `tool_call`，只能靠**链路（20~30 分钟后才物化）**、**轨迹（`local.workspace.apply` 实时推送，最早）**、**云端通知（只在那条会话 SSE 上，120 秒窗口）** 和**补投泵（pull 模型，自洽）** 来补。

补投泵的三个细节：

- agent id 有两个来源：SSE `sandbox connect`、链路 `ext.reply_unique_key`，以及**轨迹路径**（`_watch_trajectory`，`runtime.py:613-618`）。三者都调 `Dispatcher.register_agent()`（`:1029`），它会确保泵线程在跑。
- 泵每 1.2s 对每个 agent 调一次 `/alice/office/tool_local/msg/fetch_agent_miss`，`_miss_seen` 按 `msg_id` 去重。
- 即使默认不重放非卡片工具调用，也会先 `_observe_miss_media()` 把成片短链接住（§7.9）。

去重统一用 key：

- 卡片：`clarify_id`；
|  |  |  |  |
| --- | --- | --- | --- |
- 链路问答：`conversation_id|section_id|message_id|index_in_conv`（`interaction.py:367`，无 message 信息时补 hash）；
- 流内确认：`"stream:" + sha1(conversation + 内容尾 160 字)`；
- 轨迹：`"trajectory:" + conversation`；
- 空闲兜底：`"nudge:" + conversation`。

### 7.7 纯文本确认的可靠性排序

`_stream_confirmation_reply()`（`generation.py:760`）按可靠性降序：

1. `runtime.confirmation_pending`（轨迹里 agent 自己说了"后面可回复：按要求生成"）；
2. `stream_text` 里命中 `_is_media_confirmation`（且链路还没有 assistant 正文）；
3. `texts` 最后一条命中；
4. 已答过卡片但 agent 静默 ≥35 秒；
5. **无任务空闲兜底**：`idle_without_task >= DOUBAO_CONFIRMATION_NUDGE_AFTER`（默认 60s，0 关闭）且没答过任何卡片 → 回一次"按要求生成"。

第 5 条是为了"桌面端把卡片画在自己 UI 上，适配器什么都看不到"的极端情况；只回一次（`nudge:` key），避免重复下达生成。

`_is_media_confirmation` 正则（`interaction.py:33`）覆盖：`生成前确认`、`是否…生成/继续/开始/允许/下载`、`请…确认`、`按要求生成？`、`两个选项：`。

### 7.8 拒绝判定（另一个"终态"）

`_MEDIA_REFUSAL_RE`（`interaction.py:43`）是几十行正则，覆盖中英双语 + "需要我帮你优化提示词吗"这种**不出片也不起任务的软拒绝**。

判定流程 `_media_refusal_text()`（`generation.py:701`）：

```text
候选正文 = stream_text（最快）→ texts 拼接（兜底）→ 链路最新 assistant 正文
去掉本轮提示词回显（否则提示词里写"生成失败"会误判）
只看尾部 1600 字（历史轮次正文不代表本轮）
命中 → 返回**完整正文**（截断到 4000 字尾部），snippet 只留命中句
```

两条硬约束：

- **已经拿到媒体就不再判拒**（`generation.py:745`）——成片后助手常补一句"需要我继续优化吗"，那不是拒绝；
- 拒绝时**不继续轮询**。不掐断的话 heartbeat 永远没 task、链路永远没媒体，只能空转到 `DOUBAO_TIMEOUT`（生产 2400s）才报超时。

### 7.9 执行子 agent 的成片短链回流（新增）

云端跑 / 桌面端占流时，工具会把成片写成 `aka.doubaocdn.com/s/...` 塞进**执行 agent** 的正文、工具结果或轨迹 JSONL，而宿主链路始终没有 creation/vid。两条来源都汇到 `GenerationMixin._observe_agent_output()`（`generation.py:1146`）：

```text
runtime._watch_trajectory → _agent_media_texts(content) → _record_agent_media(conv, texts)
Dispatcher._handle_agent_miss → _observe_miss_media(conv, sandbox, node) → 同上
        ↓ 按会话归属过滤（多任务并发时不猜）
result["_agent_outputs"] += 文本片段（≤24 条）
        ↓
media._video_ready(): 只从 _agent_outputs 里取 doubaocdn.com 短链
   → 记录 _agent_link_seen_at → 等 DOUBAO_AGENT_LINK_GRACE_SECONDS(30)
   → _probe_prose_video_links() 探测 Content-Type: video/* 通过 → 交付
   → media_source = "prose_link"
```

`_apply_media_preference()` 对 `prose_link` 有豁免：没有原始身份也不再判失败（`media.py:606`）；若同时拿到了 `ORIGINAL_MEDIA_UNAVAILABLE`，`_fail_or_keep_prose_link()`（`:575`）会保留已验证的成片。

---

## 8. 媒体判定与"无水印交付"

### 8.1 结果字典（`sse.new_sse_result()`，`sse.py:327`）

```python
{
  "events": {event_key: count},        # 事件计数，用于排障/统计
  "urls": [], "media_urls": [], "video_urls": [], "audio_urls": [],
  "media_ids": [],                     # vid / uri / image_token 这类身份
  "texts": [],                         # 去重后的正文片段（粗略）
  "stream_text": "",                   # 原样拼接的正文尾部窗口（6000 字），判拒/判确认用
  "errors": [], "downlink_commands": [],
  "last_event_id": "0", "finished": False,
  # 扫描过程中按需出现：
  # task_id / append_scene / fetch_type / conversation_id / message_id / section_id
  # upstream_points / upstream_work_model / _original_assets / _video_assets
  # _finished_video_urls（is_finish 富媒体块里的视频 URL）
  # _agent_outputs / _agent_link_seen_at / _video_link_probe / media_source
  # play_info / local_files
  # 流程追加：kind / status / general_agent / confirmations / chain_polls
  #           resolution_rebuild / resolution_rebuild_fallback / execution_environment / tool_local
}
```

### 8.2 `_scan_result()`（`sse.py:169`）：递归扫描的全部规则

深度上限 12，遇到 JSON 字符串先 `_maybe_json` 再扫。规则：

| 规则 | 作用 |
|---|---|
| `user_type ∈ {1,"1"}` 且带 content_block → **整节点跳过**（`sse.py:178`） | 会话链路会回显用户附件，不是产物 |
| `async_task.id` → `task_id` | 异步续流用 |
| key 归一化后是 `errorcode/errcode/errormessage/errmsg/expose_reason/finish_reason_chat` → `errors` | 协议级错误（`sse.py:48`） |
| `creation.image.key` / `creation.video.vid` → `_original_assets[{kind,key,info}]` | ★ 无水印原始身份 |
| 结构化视频节点（有 `video_model` 或 vid+宽高）→ `_video_assets`（`sse.py:107`） | 产物就绪判定用，不参与交付 URL 选择 |
| `is_finish=1` + `rich_media_layout_block` 里的 `video_item/creation` URL → `_finished_video_urls`（`:138`） | 超分重建的转码产物形态 |
| 字符串且 `http(s)://` → `urls`；路径 key 命中 `MEDIA_KEY_RE` 且非装饰性/非 conversation_info/bot_info → `media_urls`；再按 `VIDEO_MEDIA_KEY_RE`/`VIDEO_PATH_RE` 且非预览 key → `video_urls`；`.mp3/.wav/...` → `audio_urls` | 媒体分类 |
| key ∈ `vid/uri/video_uri/image_token/...` → `media_ids` | 需要二次解析的 id |
| key ∈ `text/summary` → `texts` | 正文 |
| `commerce_usage_data_v1` → `upstream_points`（取最大值）；`commerce_model_data_v1` → `upstream_work_model` | 上游计费点数与模型名（使用记录用） |

### 8.3 视频"就绪"的三套标准

`_video_ready()`（`media.py:184`）：

```python
if not require_original:                  # watermark=true
    return _resolve_video_media(result, baseline)      # 有 URL 即可
new_files = local_files - baseline.files
if new_files or result.media_source == "prose_link":
    return _resolve_video_media(result, baseline)      # 工具已下载 / 短链，豁免身份要求
identity = _video_identity(result, baseline)           # creation.vid 或 v[0-9a-z]{20,80}
if identity: return True
# 第三条：执行子 agent 短链（宽限期 + Content-Type 探测，见 7.9）
candidates = _prose_video_candidates({}, result._agent_outputs) - baseline.urls
if not candidates: return False
... 宽限 30s → _probe_prose_video_links() → media_source="prose_link"
```

`_video_identity()`（`:166`）会**排除参考素材身份**（`_reference_ids` 来自 registrations 的 uri/identifier/md5/file_name/vid）与 `baseline.identities`。这就是"链上回显的参考视频不能当成本次产物"的实现。

`_resolve_video_media()`（`:239`）的三级尝试：

1. 已有 `video_urls`（排除 baseline）；
2. 对每个非 URL 的 `media_id` 调 `play_info(vid)`，再 `_scan_result`；
3. `_probe_prose_video_links()`（`:263`）：从正文/`_agent_outputs` 里找 `*.doubaocdn.com` 短链，HEAD/GET `Range: bytes=0-0` 看 `Content-Type` 是否 `video/*`；结果带 60s 负缓存，最多探 3 条，命中后标 `media_source="prose_link"`。


音频同理：`_resolve_audio_media()`（`:353`）跟随一次重定向按 `Content-Type` 分类（Seed Audio 给的是无扩展名短链）。

### 8.4 无水印：canvas 原始资源

`_apply_media_preference()`（`media.py:591`）：

```text
kind == audio → 直接返回（音频没有 canvas 对应物），顺手清掉内部字段
watermark != false 或 status != succeeded 或有 errors → 原样返回
media_source == "prose_link" 且无 identity → 跳过原始资源选择（短链就是产物）
否则：
  _select_original_media(kind, result)
   ├─ 成功 → urls/media_urls/video_urls 全部改写为原始资源，local_files 清空，watermark=False
   ├─ OriginalMediaPending 且 kind == image → _resolve_image_original()
   │     ├─ 没有短链候选 → 沿用长等待（DOUBAO_ORIGINAL_WAIT_SECONDS=120s 或到总 deadline）
   │     └─ 有短链候选 → 原始身份只等 DOUBAO_IMAGE_PROSE_GRACE=15s
   │            ├─ 身份补上 → 照旧走 canvas 原始资源
   │            └─ 等不到 → _probe_prose_image_links() 交付已验证短链（media_source=prose_link）
   ├─ OriginalMediaPending 且 kind == video → _wait_for_original_media()（每 DOUBAO_ORIGINAL_POLL_SECONDS=2s 拉链路，
   │                          最多 DOUBAO_ORIGINAL_WAIT_SECONDS=120s 或到总 deadline）
   │                          仍失败 → _fail_or_keep_prose_link()
   └─ 其他 DoubaoError/HTTP 错 → 同样 _fail_or_keep_prose_link()
最后 pop _original_assets / _video_assets / _agent_outputs / _finished_video_urls（内部字段不外泄）
```

**图片的短链降级**（2026-11-23 补）：本地执行环境下生图由沙箱/mediakit 直接出图，
链路永远没有 `creation.image.key`，只回一条 `aka.doubaocdn.com/s/...` 短链。此前
图片分支没有视频那套 prose_link 降级，于是空转 120s（50 次轮询）后判
`ORIGINAL_MEDIA_UNAVAILABLE` 并把已拿到的 URL 清空，网关收到 `status=failed`
只能换号/502，而豆包 Work 里图早就生成成功、上游也已计费。

- 候选来源（`_prose_image_candidates`）：优先链路结构化字段扫出来的 `media_urls`
  里的 Doubao CDN 短链（已过 media 键路径过滤，参考图回显进不来），其次是执行
  agent 正文/轨迹（`_agent_outputs`）里的同类短链。
- 甄别参考图回显：`_probe_image_url()` 跟随 302 拿到落点，产物在
  `.../rc_gen_image/<uuid>.jpeg`，上传的参考图是 `.../<uuid>.jpg`（`_GENERATED_IMAGE_PATH_RE`）。
  只对来自正文的候选做这层甄别；链路 `media_urls` 里的短链直接信任。
- 交付形态与视频一致：`urls = media_urls = [短链]`、`media_source = "prose_link"`，
  于是 `_fail_or_keep_prose_link()` 的豁免生效，不再判死。

`_select_original_media()`（`:504`）对每个 asset：

1. 图片取 `info.image_ori_raw.url`；视频取 `_original_video_url(info.video_model)`；
2. 取不到 → `_canvas_original_asset()`（`:434`）走 `/creativity/canvas_workspace/doc/*`：`get_by_asset` → `get` → 若 canvas 里没有这个 asset 就用 `actions(type=101)` **主动把 asset 插进 canvas**，再重试读取；
3. 仍取不到 → `OriginalMediaPending`（"不是错误，通常再等几秒"）。

`_original_video_url()`（`sse.py:451`）：只接受 `video_list[*].main_url` 里 `query.lr == "unwatermarked"` 的流，且 `encrypt_info` 必须为空；多条时按 `(宽×高, 码率)` 取最大。

**顺序上的一个坑**（`_fail_original_media`，`media.py:559`）：必须先 `_stop_chat_watchers()` 再清空 URL，否则 watcher 收尾时的合并会把刚清掉的 urls 又并回来，记录变成 `status=failed` 却带可用 URL 的矛盾形态。

### 8.5 终态 status

`_generate_via_protocol` 末尾（`generation.py:1441-1452`）：

```python
media_ready = bool(video_urls if kind=="video" else media_urls)
status = "failed" if errors else "succeeded" if media_ready else "completed_without_media" if finished else "pending"
```

**"身份是否就绪"不在这里判**，交给 `_apply_media_preference`。这个分层是刻意的：这里只回答"有没有媒体"，那里回答"能不能无水印交付"。

---

## 9. 参考素材（reference_media.py）

### 9.1 图片/视频参考：`resolve_reference_media()`

`resolve_reference_media()`（`reference_media.py:137`）把 API 的轻量描述变成**上行消息附件**：

```jsonc
// 请求侧
{"reference_media": [
  {"media_type": "image|video|audio", "url": "https://... | asset://asset-...", "role": "首帧"}
]}
```

处理链：

```text
_validate(media_type, url)
url = _resolve_reference_url()            # asset:// → Ark GetAsset → https URL（带缓存）
image  → _download_reference_media(≤20MiB) → client.upload_reference_image()
          （prepare_upload → ImageX ApplyImageUpload → 二进制 → CommitImageUpload → attachment type=1）
video/audio → _download_reference_media(≤200MiB) → upload_vod_media()
          （get_upload_token → ApplyUploadInner → 二进制 → CommitUploadInner → attachment type=2 + registration）
```

两条重要设计：

1. **失败不降级**（`:180` 注释）：参考是请求方显式要求的，拿不到就整单失败，**绝不静默丢参考继续生成**。
2. **注册必须延后**：`registration` 要带上行消息的 `local_message_id`/`bot_id`，所以先返回给 server 暂存，`build_request` 之后由 `client._register_reference_resources()`（`client.py:198`）调 `/alice/resource/register` 绑定。

### 9.2 参考音频：`resolve_audio_references()`（新增）

`reference_media.py:287`。音频文档的 `references` 是**三选一**：`speaker`、`audio_data`、`audio_url`。

```text
speaker      → 不进附件，提示词里写"音色：X"
audio_url    → 下载（≤10MiB）→ upload_vod_media(..., "audio")
audio_data   → 裸 Base64 或 data URL → 解码（≤10MiB）→ 同上
格式识别     → 扩展名 / MIME / 魔数（RIFF+WAVE、OggS、ID3/0xFFEx）→ 只接受 wav/mp3/pcm/ogg_opus
时长校验     → registration.duration_ms > 30s → 400
每个附件追加 → "第N个附件音频（对应 @音频N）已随本消息提供，请直接引用该附件音频完成生成。"
```

音频附件同样是 `type=2`，但 `media.media_type=1`（视频是 2），registration 的 `kind="audio"`——注册接口因此走**另一套参数**：`tenant_id=5 / scene_id=109 / resource_type=3 / meta.audio_meta`（`client.py:246-271`）。

### 9.3 技术细节

- **ImageX 上传**（`_imagex_request`，`:389`）：手写 AWS4-HMAC-SHA256（`cn-north-1/imagex`），因为要保持 stdlib-only；二进制 host 必须在 `.bytedancevod.com/.byteimg.com/.vodupload.com` 白名单内；`Content-CRC32` 用 zlib。
- **VOD 上传**（`_vod_request`，`:511`）：另一个 AWS4 签名（`<region>/vod`），region 从 STS token 的 PolicyString 里解（`_vod_region_from_session_token`，`:489`）；`FileType` 固定 `video`（**音频也走视频通道**，传 `audio` 会 `30402 invalid fileType`）。
- 下载重试：`_DOWNLOAD_RETRY_DELAYS = (1.0, 2.0)`，只重试 `{408,425,429,500,502,503,504}` 与网络类异常，4xx 直接失败（`:47`）。
- 日志/错误里 URL 只保留 `scheme://host/path`，**签名 query 不进日志**（`_reference_url_label`，`:51`）。
- 体积上限：参考图 20 MiB、参考音视频 200 MiB、参考音频 10 MiB/30s/最多 3 个（`constants.py:61-68`）。

---

## 10. 成片后处理（transcode.py）

`finalize_video()`（`transcode.py:332`）在 server 层调用，**尽力而为**：任何失败都只 warn，保留上一步可用 URL。

前置条件：`status ∈ {None,"succeeded"}` 且 `transcode_download_dir` + `transcode_download_base_url` 都配了。

### 10.1 触发矩阵（"上游恒定 720p"导致的补丁）

非 720p 档位已由生成阶段的超分重建覆盖（见 6.3）；后处理只兜底与音轨/容器/尾帧相关的能力。

| 请求 | 处理 | 源片已满足时 |
|---|---|---|
| `resolution=480p` | 兜底：源片短边 >480 时缩放到短边 480 | 短边 ≤480 → 不处理，回原链 |
| `generate_audio=false` | `-an` 去音轨 | 源片无音轨 → 不处理 |
| `output_format=mov` | 重封装 MOV（视频流不重编码） | —（必须下载） |
| `return_last_frame=true` | `-sseof -1 -frames:v 1` 抽尾帧 → 托管 | —（必须下载） |
| 以上都没命中 | 只做**远程探测**，补 `video_meta{width,height,duration}` | 不下载 |

探测用 `ffmpeg -i` 的 stderr 解析（镜像只带 imageio-ffmpeg，**没有 ffprobe**，`transcode.py:73` 有注释）。支持直接传 https URL（读 moov 即可）。

### 10.2 托管

- 处理产物落到 `transcode_download_dir`，URL 为 `<base_url>/<name>`，server 的 `/files/*` 路由提供下载（`safe_download_name` 白名单防穿越）。
- `DOUBAO_TRANSCODE_UPLOAD_ASSET`（默认开）→ `ArkAssetClient.CreateAsset` 入素材库，**用 `/files` 公网地址回源**，轮询到 `Status=Active` 后把结果里的 URL 替换成素材 TOS URL（`_upload_asset`，`:258`）。
- 素材统一放进 `adapter-transcode-480p` 组：`_resolve_group_id()`（`:231`）找不到就 `create_group`。
- CreateAsset 有 QPM 限制（约 3–4 次/分），所以有进程级 `_reserve_asset_slot()`：全局串行 + 最小间隔 20s（`:222`）。

---

## 11. client_ui 模式（CDP 点 UI）

`client_ui` 是"协议被风控时"的兜底：通过 CDP 在真实桌面端里点"更多技能 → 选技能 → 输入提示词 → 回车"。

### 11.1 CDP 调用链

`_cdp_eval()`（`transport.py:308`）→ `subprocess.run(["node","-e", CDP_NODE_RUNNER, ...])`，Node 脚本（`transport.py:28`）：

1. `GET <cdp>/json/list` 找 `type=="page"` 且 URL 含 `doubaowork-chat/chat` 的 target（或指定的 `cdp_target_id`）；
2. 开 WebSocket `Runtime.evaluate`（`awaitPromise: true, returnByValue: true`）；
3. 用 `setTimeout` + `process.exit` 做超时（避免 ws 不关闭导致挂死）。

需要本机有 Node.js，否则 `DoubaoError("Node.js is required for CDP transport")`。

### 11.2 UI 自动化步骤（`_generate_via_client_ui`，`generation.py:223`）

```text
点 [data-testid=create_office_task_button]（先 elementFromPoint 校验可点）
等 editor + "更多技能" 按钮 + URL 回到 /chat + 无"消耗 N 点"按钮
点"更多技能" → 输入 skillName → 等 role=option[aria-selected=true] → Enter
等技能 chip 出现 → 输入提示词 → Enter
等 URL 离开 /chat（新会话创建）→ 等"消耗 N 点"按钮数量增加（首个技能响应）
video：若第一条回复没有 <video> 且文案含"按要求生成/确认" → 输入"按要求生成"再 Enter
最后收集 responseRoot 内可见的 img/video/audio/source（图片要求 ≥120×80，避免图标）
返回 {url, confirmations, mediaUrls, pageText(尾 4000 字)}
```

同时用 `_media_snapshot()`（`generation.py:192`）对 `~/DoubaoWork/chats` 做前后快照（mtime_ns + size），差集就是新落盘文件 → `local_files` + `file://` URL。快照扩展名包含音频（11-17 起加 `.mp3/.wav/.m4a/...`）。

注意：client_ui 模式下 `generation_mode` 让并发强制为 1（`doubao_media_proxy.py:374`），且有独立 `_generation_lock`。**它拿不到 canvas 原始资源**，`_apply_media_preference` 仍会尝试，失败则 `ORIGINAL_MEDIA_UNAVAILABLE`——这是已知限制。音频在 client_ui 下走 `_direct_media_prompt`（没有 skill_route 的 skill:// 前缀，靠点技能解决）。

---

## 12. 签名与设备身份

### 12.1 a_bogus（`doubao_bdms_signer.py` + `work/doubao_bdms_primitives.py`）

- `DoubaoBogusSigner` 是**有状态**的：`counter` 每次签名 +1（FID150 要求连续），所以 `_signed_url()` 全程持 `_signing_lock`（`transport.py:277`）。
- `_signed_url()`（`transport.py:234`）：
  1. 取当前 query（去掉旧 `a_bogus`）；
  2. 没有 `msToken` 就从 `Config.ms_token` 或 Cookie 里的 `msToken` 补；
  3. UA 必须有；
  4. `aid` 取 `DOUBAO_BDMS_AID` 或 query 里的 `aid`，`page_id` 必须 >0；
  5. 签名 → 追加 `a_bogus`。
- profile 来源：`DOUBAO_BDMS_PROFILE_FILE`（JSON）或 `profile_from_parity_log()` 从 parity 日志提取。不配 profile 就**不签名**（`_signed_url` 直接返回 `_url`）。
- `transport._query_for_path()`（`:207`）：非 `/chat/` 路径去掉 `scene`；`tool_local/chunk_stream` 额外补 `sand_box_id`（客户端同款）。
- `work/doubao_bdms_primitives.py` 是从 VM 字节码恢复的算法原语（5 套自定义 alphabet、JS ToInt32 语义等），**不要试图"理解"它，只保证计数器与输入一致**；`selftest` 用固定随机数校验 `length` 与 `fnv1a` 指纹（`doubao_bdms_signer.py:177`）。

### 12.2 设备身份（`doubao_device_identity.py`，CLI，不是服务运行时依赖）

用途：多账号部署时每个账号有**稳定且互不相同**的 16 位十进制 `device_id`，写进 `query.txt`（`device_id`/`tea_uuid`）与 `request-body.json`（所有 `local_device_id`，含嵌套在 JSON 字符串里的）。

```text
init-secret   → 32 字节密钥（0600）
apply         → device_id = HMAC-SHA256(secret, "doubao-device-identity-v1\0" + account) % 9e15 + 1e15
              → 原子替换 query.txt / request-body.json / device-id.txt（临时文件 + os.replace）
labs          → 校验三处一致 + 权限位 + 可选用 account 反推校验
```

注意 `_rewrite_local_device_ids()`（`:116`）会**递归进字符串里再 json.loads**，因为豆包的参数存在"JSON 里套 JSON 字符串"的形态。

---

## 13. 并发、线程与锁一览

| 资源 | 保护 | 位置 |
|---|---|---|
| 生成/聊天并发 | `BoundedSemaphore(DOUBAO_MAX_CONCURRENCY)` | `client.py:35`；acquire `generation.py:1209` |
| client_ui 生成 | `threading.Lock`（非阻塞 acquire） | `client.py:31`、`generation.py:1200` |
| 签名器 counter | `_signing_lock` | `client.py:38`、`transport.py:277` |
| msToken 读取 | `_ms_token_lock` | `client.py:39`、`transport.py:248` |
| 子 agent 短链回流 | `_agent_output_lock` | `client.py:45`、`generation.py:1165` |
| dispatcher 创建/切换/计数 | `_tool_dispatcher_lock`（RLock） | `client.py:36`、`generation.py:1089/1115/1139` |
| 会话 SSE 常驻 | `_ChatStreamWatcher._lock` + `_stop` Event | `transport.py:122` |
| 执行环境（线程本地） | `threading.local()` | `client.py:48`、`generation.py:1062` |
| tool_local 单流启动 | `ToolLocalRuntime._start_lock` | `runtime.py:109` |
| 卡片提交去重 | `_interaction_lock`（RLock） | `runtime.py:122` |
| 事件路由 / workspace 串行 | `Dispatcher._routing_lock` / `_workspace_lock` | `runtime.py:925-926` |
| 补投泵去重 | `_miss_seen`（只在泵线程写） | `runtime.py:936` |
| Ark CreateAsset 限速 | `_asset_slot_lock` + 全局时间戳 | `transcode.py:54` |
| trace 文件追加 | `TRACE_LOCK` | `util.py:15` |

**每请求隔离**的字段：`_active_tool_runtime`、`_active_conversation_id`、`_chat_watchers`、`_reference_ids`、`_generation_deadline`、`_generation_prompt`、`_active_result`、`_execution_env_local` 的值。

**共享但刻意不隔离**的：`_stream_sandbox`（跟随最近一次 resubscribe，单设备单流）、`_live_tool_locals` / `_last_tool_local`（`/health` 看所有在跑任务）、`_tool_dispatcher`。

> 为什么 `copy.copy(self)` 够用：`Config` 只读；`_signer` 有锁；`_tool_dispatcher` 有锁且被设计成多 TaskRuntime 共享。新增**可变请求级字段**时，务必在 `generate()` 里重置（`generation.py:1211-1217`），否则会跨请求串味。

---

## 14. 可观测性

### 14.1 日志

- 输出到 stderr，格式 `YYYY-mm-dd HH:MM:SS LEVEL 内容`（`logutil.py:36`）。
- 所有 URL 的 query 被替换成 `<redacted>`（`_log_value`，`:23`），正文/异常默认截断 300–4000 字。
- 级别由 `DOUBAO_LOG_LEVEL` 控制；`debug` 额外输出上游请求与生成参数摘要。


排障用的高价值日志关键字（grep 这些就能定位到阶段）：

| 关键字 | 含义 |
|---|---|
| `routed_prompt` | 实际发出去的提示词 |
| `media_execution_environment code=` | 本次请求选中的执行环境 |
| `tool_local stream connected / late connect` | 设备流建立/被停靠 |
| `tool_local agent_miss pump started` | 补投泵已启动（没这行说明 agent id 没拿到） |
| `media_interaction detected source=` | 卡片从哪条通道被接住 |
| `media_interaction result=answered/resolved/failed` | 卡片提交结果 |
| `media_interaction chain_answer / notify / stream_card` | 各通道应答 |
| `media_confirmation card expired` | 卡片 120s 超时，转入聊天续接 |
| `media_confirmation detected source=` | 纯文本确认判定来源（trajectory/stream/quiet/idle_no_task） |
| `general_task_missing` | 心跳查不到 task，附正文尾巴 |
| `chain pull transient error` | 链路抖动码重试中 |
| `media_refusal detected` | 拒判命中 |
| `media_identity_pending` | 有 URL 但身份未到（正常等待中） |
| `media_original_ready / media_original_wait_timeout` | 无水印身份等待结果 |
| `media_prose_link / media_agent_link_seen / media_agent_link_delivery` | 短链交付 |
| `media_prose_fallback kind=image` | 图片没有 canvas 身份，改为交付已验证短链 |
| `media_image_probe_reference` | 正文里的短链判定为参考图回显，不交付 |
| `media_finished_video` | 接受 `is_finish` 富媒体块里的重建片 |
| `video_resolution_rebuild start / done / fallback` | 超分重建生命周期 |
| `transcode done / last frame extracted / asset uploaded` | 后处理 |

### 14.2 `/health`

```jsonc
{
  "ok": true,
  "transport": "http", "generation_mode": "protocol", "generation_concurrency": 50,
  "interaction_auto_answer": true,          // 常量，表能力
  "tool_local": {                            // 生成中给实时合并值，空闲给上一次
    "commands": 0, "sandbox_connects": 3, "agent_miss_fetches": 120,
    "agent_miss_tool_calls": 2, "answered_cards": 2, "confirmation_seen": true,
    "confirmation_card": true, "tool_calls": 12, "uploads": 9, "upload_errors": 0,
    "last_seq": 987, "reconnects": 0, "active_tasks": 1   // active_tasks 由合并层补
  }
}
```

`_tool_local_snapshot()`（`server.py:60`）和 `live_tool_local()`（`generation.py:1109`）保证了"生成中也能看到计数"——远端排障最常发生在"刚发出去、卡片还没到"的那几分钟，这两个字段能直接看出补投泵起没起、卡片有没有被接住。多任务并发时按 runtime 逐个 `summary()` 相加，`confirmation_seen` 取或，`active_tasks` 是运行中的 runtime 数。

### 14.3 trace 文件

`DOUBAO_SSE_TRACE_FILE` 非空时，三类事件追加为 JSONL（`_append_private_jsonl`，文件 0600）：

- `{"stream":"chat", "event","sse_id","envelope"}` —— 会话流每个事件；
- `{"stream":"tool_local", ...}` —— 设备流每个事件；
- `{"stream":"tool_upload", "path","status_code","current_conversation","message"}` —— 每次工具结果上传。

卡片结构另有一份落盘：`runtime/interaction-capture.jsonl`（`interaction.py:282`，`DOUBAO_INTERACTION_CAPTURE_FILE` 可改路径），每条消息只记一次。

---

## 15. 自检与测试面

### 15.1 selftest：当前有一条**已知红**

`python src/doubao_media_proxy.py selftest`（`selftest.py:42`）是**离线**的，覆盖：

1. 常量一致性、ability 模式请求体、提示词格式；
2. 参考素材校验与 10052 块插入；
3. `_scan_result` 不会把用户输入当产物；
4. OpenAPI schema 含关键路径（含 `/v1/audio/generations`）；
5. 模板 ability 合并、work 模板 skill_route、general_task_param 刷新（sandbox/workspace/env 共享）；
6. 追问链字段重置；
7. 音频 duration 校验、skill:// 链接、`mention_skill_list`；
8. `_run_general_agent` 在"链路已出现确认问句"时快速返回 `confirmation_requested`；
9. 授权行"允许/拒绝"与裸选项行解析（含 10-30 生产变体：选项独立成行）；
10. SSE 解析：task_id、媒体分类、装饰性 URL、协议错误、停止条件；
11. query 脱敏、header 过滤、`_collect_named_values`；
12. 签名（固定 profile/随机数，校验长度与指纹）；
13. workspace apply / Read（行号）/ Glob / Bash（ls）。

> **已知失败（2026-11-17 实测）**：`selftest.py:61` 断言视频提示词带 `【重要】 ：遇到不明确的参数或信息不全时，按默认的值生成…`，但 `protocol._with_implicit_default_note()`（`protocol.py:370`）现在只返回 `f"{prompt}\n"`，那段说明文字只存在于 selftest 里。结果是**任何一次 selftest 都会在第一条断言失败**。
> 修复方向二选一（改前先确认线上是否依赖那句提示词，它影响上游是否弹确认卡）：
> - 恢复常量并拼进 `_with_implicit_default_note`；
> - 或删掉 selftest 里那段期望，改成只断言 `生成一段视频：…（模型：…）`。
> 在修之前，**不要把 selftest 当作"能全绿"的回归门禁**，`pytest tests/` 才是当前唯一可信的回归面。

### 15.2 补丁面（改代码时别破坏）

| 补丁点 | 真实位置 | 入口转发 |
|---|---|---|
| `media.urlopen` | `reference_media.urlopen` | `_PATCH_FORWARD` |
| `media._ark_asset_client` | `reference_media._ark_asset_client` | `_PATCH_FORWARD` |
| `media._desktop_chats_root` | `runtime._desktop_chats_root` | `_PATCH_FORWARD` |
| `media.time` | 本模块 `time`（测试 patch `sleep/monotonic`） | 直接是本地属性 |

### 15.3 测试清单（`tests/`，21 个文件）

| 文件 | 覆盖 |
|---|---|
| `test_media_interactions.py` | 五条卡片通道、应答块、去重 |
| `test_cloud_confirmation_card.py` | 云端通知卡、TTL、operation |
| `test_agent_miss_pump.py` | 补投泵、agent 登记、短链回流 |
| `test_agent_short_link_delivery.py` | `prose_link` 交付与降级 |
| `test_video_resolution_rebuild.py` | 超分重建、baseline、`is_finish` 回退 |
| `test_audio_generation.py` | `text_prompt`/`references`/`audio_config`、VOD 音频注册 |
| `test_execution_environment.py` | 请求头归一化、云模式请求体改写 |
| `test_chat_completion.py` / `test_usage_metadata.py` | 对话与计费字段 |
| `test_ark_asset_references.py` / `test_original_media.py` / `test_delivery_completion.py` | 参考与无水印交付 |
| `test_video_capability.py` / `test_video_reference_capability.py` | 档位与"仅参考音频"校验 |
| `test_video_transcode.py` / `test_video_runtime_portability.py` | 后处理与跨平台路径 |
| `test_account_concurrency.py` / `test_upstream_errors.py` | 并发槽与 502 语义 |
| `test_canvas_dimensions.py` / `test_health_tool_local.py` | canvas 尺寸兜底与 `/health` |

---

## 16. 端到端请求示例（把上面所有东西串起来）

### 16.1 视频：1080p + tool_local + 云端执行环境

```text
[gateway] ──POST /v1/videos/generations, X-Doubao-Execution-Environment: cloud──► adapter:8766
  server.do_POST
    ├ 鉴权、读 body（≤1MiB）
    ├ execution_environment = "cloud" → body["execution_environment"]="cloud"
    ├ pop prompt / reference_media / duration_match_reference
    ├ validate_video_reference_capability()            // 仅"纯音频参考 + 非 2.5"报 400
    ├ resolve_reference_media()                        // 下载 → ImageX/VOD 上传 → attachments+registrations
    ├ resolve_auto_video_duration()                    // duration=-1 → 对齐参考视频
    └ client.generate("video", prompt, body)
        ├ execution_environment 归一 → record_execution_environment("cloud")
        ├ validate_video_capability()                  // "1080p" 合法
        ├ 抢并发槽 → job = copy(self)
        ├ ToolLocalTaskRuntime + ToolLocalDispatcher(start)  // 先不建流
        └ job._generate_via_protocol()
            ├ resolution=1080p → 本地改写成 720p，rebuild_target="1080p"
            ├ build_request() → skill_route 模板 → cloud 改写（runtime_type=1, enable_sandbox=false）
            ├ _register_reference_resources(local_message_id, bot_id)
            ├ POST /chat/completion (SSE, stop_after_downlink + keep_open)
            │    ├ 首包 FULL_MSG_NOTIFY → conversation_id
            │    └ 连接转 _ChatStreamWatcher 常驻（卡片 120s 窗口）
            ├ _prime_tool_stream() → /im/chain/single → 真实 sandbox → resubscribe
            ├ _wait_for_general_task() → threadId
            └ while 循环
                ├ /samantha/tool/client_heartbeat（2s）
                ├ _pull_chain → _scan_result（媒体/creation/commerce/is_finish）
                ├ _answer_chain_interactions / _handle_media_sse_event / _watch_trajectory
                │    └ 选项卡一律回第一项（执行环境由网关请求头主动选择，不进选项卡）
                │    └ Agent 问"是否按以上信息生成？" → "按要求生成"
                ├ _video_ready(require_original=True) → 等 creation.vid，不是等第一个 mp4
                └ break
        ├ 收集 local_files（Agent 用 curl 下载的成片）
        ├ _rebuild_video_resolution()（仅非 720p）
        │    ├ baseline = _media_baseline(result)
        │    ├ _submit_follow_up("将这个视频的分辨率改为1080p")
        │    ├ deadline = min(本轮预算, now + 300s)      // 不再续时
        │    ├ _video_ready(..., baseline) 或 _accept_finished_rebuild_video(...)
        │    └ 成功 → _drop_baseline_media；超窗 → resolution_rebuild_fallback="no_new_media"
  _apply_media_preference()：canvas 原始无水印 URL 改写；失败 → ORIGINAL_MEDIA_UNAVAILABLE
  server: finalize_video()（mov/去音轨/尾帧 + Ark 素材托管；480p 仅在短边仍 >480 时兜底降档）
  server: 200 JSON（status/media_urls/video_urls/video_meta/local_files/resolution_rebuild/...）
```

### 16.2 音频：参考音频 + 语速

```text
POST /v1/audio/generations
{
  "text_prompt": "使用 @音频1 的音色，沉稳缓慢地念白：\"那一年，我第一次见到海\"",
  "references": [{"audio_url": "https://example.test/voice.wav"}],
  "audio_config": {"format": "wav", "speech_rate": -10},
  "duration": 30
}
  server._post_audio
    ├ extract_audio_text_prompt()          // ≤3000 字
    ├ normalize_audio_config()             // wav only；speech_rate → "语速：-10"
    ├ resolve_audio_references()           // 下载 ≤10MiB → VOD 上传 → type=2 附件 + kind=audio 注册
    ├ body["reference_images"] = [附件]    // 10052 块
    ├ compose_audio_prompt()               // 原文 + 附件指引 + 参数说明
    └ generate("audio", ...)
        ├ build_request() → "[Seed Audio 1.0](skill://seed-audio?type=2&id=352734720258) <prompt>（时长 30 秒）"
        ├ duration 1..120 校验
        ├ _generate_via_protocol()（audio 不走重建）
        ├ 缺 audio_urls → _resolve_audio_media()（跟随重定向按 Content-Type 分类）
        └ _apply_media_preference() 对 audio 直接返回（无 canvas 原始资源）
```

---

## 17. "想改什么 → 改哪里" 对照表

| 想改的东西 | 改哪里 |
|---|---|
| 新增一个 HTTP 端点 | `server.py:692`（`_post_routes`）+ 写 `_post_xxx`；GET 在 `do_GET`（`:387`）+ `openapi.py:23` + `playground.html` |
| 改错误码映射（网关换号语义） | `server.py:612`（`_respond_error`）；新异常类型放 `errors.py` |
| 新增环境变量 / 配置项 | `config.py:15`（字段）+ `:52`（from_env）+ `.env.example`；IDE 引导默认值在 `doubao_media_proxy.py:192` |
| 改提示词拼装规则 | `protocol.py:374`（`_direct_media_prompt`）/ `:387`（`_routed_media_prompt`）/ `:370`（`_with_implicit_default_note`，**注意 §15.1 的已知红**） |
| 改音频请求字段/校验 | `audio.py:18/35/74` + `server.py:554` + `reference_media.py:287` |
| 新增/修改技能 id 与显示名 | `constants.py:14-30`（`SKILL_ROUTES`、`*_SKILL_TYPE`、`*_GENERATE`） |
| 改能力校验（分辨率/参考音频） | `protocol.py:65`（档位白名单）/ `:22`（`_VIDEO_RESOLUTION_PIXELS`）/ `:42`（`validate_video_reference_capability`） |
| 改请求体字段（客户端版本升级后） | `protocol.py:409`（`_request_defaults`）与 `:463`（`build_request`）的 `client_meta/option/ext` 组装 |
| 改云电脑请求形状 | `protocol.py:339`（`apply_execution_environment_request`）/ `:293`（`_force_cloud_task_param`）/ `:275`（要抹掉的字段） |
| 改执行环境取值归一 | `interaction.py:28`（`normalize_execution_environment`）+ `:22`（请求头名） |
| 改追问链（确认后第二轮） | `protocol.py:896`（`build_follow_up_request`）；重建轮提交 `generation.py:1458`（`_submit_follow_up`） |
| 改超分重建流程 | `generation.py:1481`（`_rebuild_video_resolution`）/ `:1603`（`_rebuild_reply`）/ `:72`（窗口）/ `media.py:66`（`_media_baseline`）/ `:89`（`_drop_baseline_media`）/ `:316`（`is_finish` 重建片） |
| 改卡片应答策略 | `interaction.py:198`（`build_interaction_answer_block`）；文本通道 `:303`（`_media_interaction_reply`） |
| 改拒绝判定 / 确认判定正则 | `interaction.py:43`（`_MEDIA_REFUSAL_RE`）/ `:33`（`_is_media_confirmation`）；窗口长度 `generation.py:145` |
| 改"就绪"判定（什么时候算生成完） | `media.py:184`（`_video_ready`）/ `:166`（`_video_identity`）/ `:239`（`_resolve_video_media`）/ `:353`（`_resolve_audio_media`） |
| 改无水印取原始资源 | `media.py:504`（`_select_original_media`）/ `:434`（`_canvas_original_asset`）/ `sse.py:451`（`_original_video_url`） |
| 改媒体 URL 分类规则 | `sse.py:169-243`（`_scan_result`）+ `constants.py:52-60`（各类正则） |
| 改 SSE 停止/收敛条件 | `sse.py:344`（`consume_sse`）/ `:411`（`_merge_result`）/ `transport.py:549`（`_post_sse`）/ `:588`（`_post_sse_watching`） |
| 改链路轮询节奏 | `generation.py:856`（心跳前 5s 探测）/ `:1032`（2s sleep）/ `:874`（`_run_general_agent`）/ `:614`（`_pull_chain` 重试） |
| 改卡片去重 key | `interaction.py:367`（`_media_interaction_key`）/ `generation.py:787`（`trajectory:`/`stream:`/`quiet:`/`nudge:`） |
| 新增本地工具 | `runtime.py:801-826`（`_handle_tool_call` 分支）+ 在 `local_tools.py` 实现 `_xxx_result` + selftest |
| 改本地工具安全边界 | `local_tools.py:33`（`_within_workspace`）/ `:42`（`_checked_path`）/ `:323`（Bash 白名单）/ `runtime.py:904`（会话隔离重写） |
| 改 tool_local 重连/订阅 | `runtime.py:187`（`resubscribe`）/ `:351`（`_run` 退避） |
| 改补投泵（漏卡片兜底） | `runtime.py:1055`（`_miss_loop`）/ `:1094`（`_handle_agent_miss`）/ `:1029`（`register_agent`）/ `DOUBAO_AGENT_MISS_REPLAY_ALL` |
| 改子 agent 短链回流 | `generation.py:1146`（`_observe_agent_output`）/ `runtime.py:38`（`_agent_media_texts`）/ `:1145`（`_observe_miss_media`）/ `media.py:53`（宽限） |
| 改参考素材上传 | `reference_media.py:137`（`resolve_reference_media`）/ `:287`（`resolve_audio_references`）/ `:626`（`upload_vod_media`）/ `:389`（`_imagex_request`） |
| 改成片后处理（音轨/尾帧/容器） | `transcode.py:332`（`finalize_video`）/ `:142`（`_transcode_bytes`）/ `:43`（`_TRANSCODE_TRIGGERS`）/ `:231`（素材组）/ `:222`（QPM 限速） |
| 改 Ark 素材/asset:// 解析 | `doubao_ark_assets.py:130`（`ArkAssetClient`）/ `reference_media.py:123`（`_resolve_reference_url`） |
| 改签名（a_bogus） | `transport.py:234`（`_signed_url`）/ `doubao_bdms_signer.py:72`；算法原语别动 |
| 改设备身份派生 | `doubao_device_identity.py:75`（`derive_device_id`）/ `:192`（`apply_identity`） |
| 改 client_ui 自动化 | `generation.py:249-382`（DOM 表达式）/ `transport.py:28`（Node CDP runner） |
| 改 /health 暴露字段 | `server.py:389` + `runtime.summary()`（`runtime.py:212`）+ `generation.live_tool_local()`（`:1109`） |
| 改 OpenAPI 文档 | `openapi.py:23` |
| 改测试台（四页签、request_body 模式） | `playground.html:109/346/433`（模式切换、常量、JSON 注释剥离） |

---

## 18. 关键不变量（改代码前务必确认）

1. **502 换号 / 400 判死**：`DoubaoUpstreamError` 家族必须保持 502。把链路错误改成 400 会让网关放弃一条本可换号成功的请求（`server.py:615` 注释）。
2. **常驻流与 async 续流互斥**：有 `_chat_watchers` 就不要再 `_continue_async_stream`，否则同一批事件消费两次（`generation.py:1311`）。
3. **卡片先标记后提交**：`answered.add(key)` 必须在 `_post_sse` 之前（`generation.py:1364`），否则链路重复快照会重复提交。
4. **身份未到 ≠ 失败**：`OriginalMediaPending` 是"再等等"，不要当错误抛出。
5. **参考素材身份必须从产物里排除**，否则链上回显的参考视频会被当成本次成片（`media._is_reference_id`）。
6. **`texts` 是去重后的近似文本**，只作 `stream_text` 缺失时的兜底；拒绝/确认判定优先用 `stream_text`。
7. **不要为了"重订阅"拆健康连接**：拆一次就要等服务端停靠计时，正好错过十几秒后下发的选项卡（`runtime.py:198-201`）。
8. **不要回报 sandbox available**（默认）：会让 Agent 留在 client 环境白等（`runtime.py:486`）。
9. **失败清空媒体时必须先停 watcher**（`media.py:559`），否则合并会写回 URL。
10. **`user_type==1` 的节点整棵跳过**（`sse.py:178`），这是"用户附件不是产物"的硬隔离。
11. **Bash 在 Windows 必须 `posix=False` 并剥引号**（`local_tools.py:334`）。
12. **`/files` 文件名必须过白名单**（`transcode.py:59`），否则路径穿越。
13. **签名是有状态的**：任何绕过 `_signed_url` 直接拼 URL 的代码都会破坏 counter 连续性。
14. **超分重建不续时**：预算用本轮 `_generation_deadline`，窗口用 `DOUBAO_REBUILD_WAIT_SECONDS`；等不到就回退 720p，不要让单请求突破网关每跳预算（`generation.py:1495-1516`）。
15. **看到结构化确认卡就不要再发聊天续接**（`has_confirmation_card` 闸门，`generation.py:782`）。
16. **补投泵默认只接管 `interaction.ask`**：重放 Bash/Read/命令会重复执行并上传假结果。

---

## 19. 已知限制与坑


| 限制 | 说明 |
|---|---|
| `selftest` 第一条断言必红 | `selftest.py:61` 期望一句已不在代码里的提示词说明（`protocol.py:370` 只加换行），见 §15.1 |
| 上游只原生出 720p | 480p/1080p/1k/2k/4k 先出 720p 基片，再在同会话用「将这个视频的分辨率改为<目标>」超分重建；300s 窗口内拿不到新片就回退基片并标 `resolution_rebuild_fallback` |
| 重建可能没有 creation/vid | 豆包可能在 sandbox 内直接转码，产物只在 `is_finish` 富媒体块里；只认基线之后、探测通过的链接 |
| `client_ui` 拿不到 canvas 原始资源 | 无水印交付会 `ORIGINAL_MEDIA_UNAVAILABLE`，属已知 |
| 同设备抢占 | 桌面端先连 SSE 时适配器收不到 `tool_call`，只能靠轨迹/链路/补投泵（延迟从秒级到分钟级） |
| `interaction.ask` 120 秒窗口 | 超时后卡片作废（`_expired_interactions`），只能退化成聊天续接 |
| `tool_local` 只能配 `transport=http` | 有显式校验（`generation.py:1221`），CDP 下无法本地执行工具 |
| 音频无 canvas 原始资源 | `_apply_media_preference` 对 audio 直接返回 |
| 音频只交付 wav | `audio_config.format` 其他值 400（`audio.py:9`），不做静默转码 |
| 音频上传走 VOD 视频通道 | 传 `audio` 会被上游 `30402` 拒 |
| 参考音频限 10 MiB / 30s / 3 个 | `constants.py:65-67`、`reference_media.py:355` |
| Ark CreateAsset 限流 | 20s 最小间隔 + 全局串行，高并发转码会排队 |
| 代理 token 是单字符串 | 多租户/多 key 不支持 |
| 请求体上限 1 MiB | `server.py:217`（参考图单独走 20 MiB 的二进制读） |
| 参考图 ≤20 MiB、参考音视频 ≤200 MiB、Bash 下载 ≤100 MiB | `constants.py:61-63`、`local_tools.py:406` |
| `_with_implicit_default_note` 是空实现 | 只加换行；如上游确认卡行为变化，先查这里是不是丢了那句"参数不全按默认" |

---

## 20. 建议的阅读顺序

1. `constants.py` + `errors.py` + `config.py`（15 分钟，建立词汇表）
2. `server.py` 的 `do_POST` / `_dispatch_post`（看请求怎么进来、错误怎么出去）
3. `generation.py` 的 `generate()` → `_generate_via_protocol()`（主干，其中 §6.3 重建单独看）
4. `protocol.py` 的 `build_request()`（为什么请求长这样）
5. `sse.py` 的 `_scan_result()` + `new_sse_result()`（结果字典怎么长出来）
6. `runtime.py` 的 `ToolLocalRuntime` → `TaskRuntime` → `Dispatcher`（卡片与本地工具）
7. `media.py` 的 `_video_ready()` / `_apply_media_preference()` / `_select_original_media()`（何时算完成、无水印）
8. `interaction.py`（卡片/拒绝/确认的正则与应答策略，改行为最常动这里）
9. 剩余按需：`audio.py` / `reference_media.py` / `transcode.py` / `transport.py`

读完这 9 步，再跑一遍 `pytest tests/`，就基本具备"能读懂并且能改"的条件。

---

## 附录 A：2026-11-17 变更清单（相对本文旧版）

| 提交 | 变更 | 对本文的影响 |
|---|---|---|
| `a12588919` | 按职责拆分为单向依赖模块：`client.py` → `generation.py` / `media.py` / `transport.py` / `interaction.py` / `audio.py` / `local_tools.py` / `openapi.py` | 全文重写目录、依赖图、行号；新增 §2.2 mixin 契约 |
| `a6a2e9734` | `DOUBAO_GENERATION_MODE` 默认改为 `protocol` | §3.1 默认值 |
| `8b0472d3c` | 选项卡统一取第一项，移除"执行环境卡片应答" | §7.5 策略表；执行环境只在请求头/请求体 |
| `00e2e5183` | 视频非 720p 档位先生成 720p 基片再提示词超分重建 | 新增 §6.3；§8.3 增加 baseline 维度 |
| `5a052c816` | 超分重建只认 `is_finish` 富媒体块里的新视频 | §6.3、§8.2、`media._accept_finished_rebuild_video` |
| `137860679` | 视频任务总时限默认 1200s，单跳预算按剩余时间推导 | §3.1 timeout 说明 |
| `324fe0274` | 重建轮询内接受 `is_finish` 成片，窗口耗尽回退 720p 基片 | §6.3 回退分支 |
| `5995ce44e` | 音频生成接口对齐火山文档并支持参考音频 | 新增 §4.5、§5.4、§9.2 |
| `3a771c36a` | 测试台生图/生视频/生音频/对话支持 `request_body` 模式 | §4.1、§17、`playground.html` |
| `b1dabafca` | 测试台支持上传参考音频并回显所有请求体 | §4.5、`playground.html` 常量（3 个/10 MiB/20k 字符预览） |

> 旧文档里"`client.py:2593` / `runtime.py:1627` / `protocol.py:1197`"这类行号全部作废；对应实现已按上表迁移到新模块。查代码请用本文 §17 的对照表。
