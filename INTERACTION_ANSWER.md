# 选项卡自动应答：路径探索与实现记录

生成链路里豆包 General Agent 会发 `interaction.ask` 选项卡（追问时长/画幅/镜头等），
无人应答时 adapter 只能轮询到超时、任务失败。本文记录 2026-11-04 ~ 11-05
为解决该问题探索过的所有路径、最终方案与遗留缺口。

## 背景与目标

- 链路：`POST /v1/videos/generations` → adapter 同步提交 → General Agent 生成 →
  期间可能出现选项卡 → adapter 轮询链路拿结果。
- 目标：adapter 内自动**检测到选项卡（输出日志）**并自动**回复「按默认执行」**，
  线上部署后不再因卡在选项处导致生成失败。
- 应答规则（用户指定）：无论什么选项卡、不管多少个问题，统一回「按默认执行」。

## 结论速览

| 状态 | 说明 |
| --- | --- |
| **闭环已验证** | 桌面端在跑、adapter 的 SSE 被停靠时，参数卡片由补投泵答掉、确认卡片由静默窗口回「按要求生成」，205.6s 出片（见「闭环实测」） |
| 已实现 | 应答构造 + 直答上传：所有选项卡一律取第一项作答（执行环境由网关请求头主动选择，不参与卡片应答） |
| 已实现 | 检测日志：`media_interaction detected` / `media_confirmation detected` 均为 info |
| 已修复 | `agent_id` 来源：链路 `ext.reply_unique_key`（不依赖 `sandbox connect`） |
| 已修复 | 订阅时机：tool_local 流从 +10s 提前到 +1s 建立（建流 0.3s） |
| **不成立** | 原「链路扫描 + 直答已打通」：链路 REST 从不暴露未答卡片，20:45 那次成功是卡片已被别处应答后才物化（见「复测与修复」） |
| 受限于环境 | 卡片要求 client 环境（本地 sandbox 实例）真实就绪；仅 adapter、无桌面端时服务端直接判 `interaction.ask` 失败，Agent 改走云主机 |

## 探索过的路径

### 路径一：桌面端 GUI 自动点击（UIA）——本机辅助，不可上线

`tools/doubao_auto_first_option.py`（项目根 tools/）用 UIA 检测豆包工作桌面端的
选项弹窗，执行环境按「云电脑 → 本地电脑 → 其他」点击，其余问题自动选第一项。

- 结论：仅本机可用（依赖 GUI、窗口前台）；线上服务器没有桌面客户端，不能作为方案。
- 保留价值：本机调试辅助；坑——窗口被遮挡时坐标点击失效，须先 `SetActive`。

### 路径二：CDP 驱动客户端 UI（_generate_via_client_ui）——评估后放弃

- 思路：像导出账号那样连客户端 CDP，在真实客户端 UI 里检测并点击选项。
- 结论：依赖真实客户端与 CDP 通道，重且脆；线上同样无客户端，放弃。

### 路径三：tool_local SSE 流接 tool_call——流停靠不可依赖

- 思路：服务端把 `interaction.ask` 作为 tool_call 经
  `/alice/office/tool_local/chunk_stream` SSE 推给 adapter，dispatcher 侧本来就有
  应答通道（`runtime.py` 的 `_interaction_result`，经
  `/alice/office/tool_local/upload_ask_human_result` 上传）。
- 实测：流能连上，但整晚收不到任何 `interaction.ask` tool_call——疑似服务端对
  同设备重复建流时把流停靠数分钟（当晚 adapter 多次重启，命中概率高）。
- 结论：不能依赖；但这套上传路由与报文形态成为路径四的模板。

### 路径四：链路直扫 + 直答——最终采用

用户监控网络请求发现选项信息就在 `/im/chain/single` 拉取结果里：
`message.content_block[i].content.interaction_ask_block`。于是改为每次链路拉取后
直接扫描全历史提取未答卡片并上传应答，不再依赖任何推送通道。

## 最终实现

### 应答构造（src/doubao_proxy/runtime.py）

- `_extract_interaction_clarifies(chain)`（runtime.py:53）：扫整条链路历史，
  从 `content_block[i].content`（dict 或 JSON 字符串）提取
  `interaction_ask_block`；跳过已答（`answer.status == 2`）与占位形态
  （只有 `{'interaction_ask_block': {'status': 1}}`、无 clarify_id/questions）；
  按 clarify_id 去重。
- `build_interaction_answer_block(clarify_id, questions)`（runtime.py:93）：
  - 卡片声明 `allow_text`（客户端「自定义描述」）→ type=3，
    `capability_answer.text = 按默认执行`（`_MEDIA_DEFAULT_TEXT`，runtime.py:50）；
  - 有 options → 一律取第一项（`_option_label_list`，单选 type=1 / 多选 type=2）；
    执行环境不在这里选，由网关请求头主动决定；
  - 无选项无 allow_text 且标题属确认类 → 「按要求生成」；
  - 都不满足 → 抛 `ValueError`（日志 warn 后跳过该卡，不误导服务端）。

### 链路直答（src/doubao_proxy/client.py）

- `_answer_chain_interactions(chain, answered)`（client.py:834）：提取未答卡片 →
  构造应答 → `POST /alice/office/tool_local/upload_ask_human_result`
  （报文 `{"sandbox_id": …, "ask_human_result": {"tool_call_id": clarify_id,
  "InteractionAsk": {"interaction_ask_block_json": …}}}`，与 dispatcher
  `_upload` 同路由同形态）→ 打 `media_interaction chain_answer` 日志。
- 挂点三处，`answered: set[str]` 跨循环去重：
  1. `_generate_via_protocol` 外层 while 顶（client.py:1699）；
  2. `_run_general_agent` 轮询循环内（client.py:1276）；
  3. `_merge_chain_media` 轮询循环内（client.py:1422）。
  关键：结构化卡片的流不会返回到外层（text 交互应答返回空串），只挂外层
  够不到——第一版就栽在这里。两个轮询循环通过
  `answered_interactions` 参数共享同一集合（client.py:1227/1409）。
- sandbox 解析用 `_chain_sandbox_id(chain)`（client.py:131）：链路 ext 里的
  sandbox_id 优先；`runtime.sandbox_id` 跟随最新 resubscribe，并发生成时是错的。

## 验证历程（三次实测，2026-11-05）

1. 第一次：HTTP 504 "Media delivery timed out after 491 chain polls"——卡片从未
   出现在链路拉取里（当时钩子也未挂进轮询循环）。
2. 第二次：卡片捕获进 `runtime/interaction-capture.jsonl`（20:18:05）但没有
   chain_answer——根因即上节「只挂外层」；修复后进入第三次。
3. 第三次（成功）：

   ```
   20:24:21  POST /v1/videos/generations start
   20:45:10  media_interaction chain_answer clarify=6504ca64-… questions=3
             sandbox=sandbox-3081a142 upload_status=0
   20:50:06  generation kind=video status=succeeded media=1 video=1
             status=200  1545313ms
   ```

   三个问题一次应答、`rounds=1` 无文本追问、全程无人点击、成功出片。

单元测试：`tests/test_media_interactions.py` 新增 3 例（全历史扫描提取 /
链路直答上传 / agent 循环内自动应答），套件 17 例全过。fixture 坑：卡片必须带
`content_block[i].content.interaction_ask_block` 包装，漏包装提取为空。

## 观测手段

adapter 日志只进自己控制台 stderr（本机手动运行无重定向）。`tools/scrape_console.py`
用 `AttachConsole(pid)` + `CONOUT$` 读运行中进程的可见缓冲；`--watch` 每 3 秒把
增量追加到项目根 `runtime/console-watch.log`。排障链条：console-watch.log 看
chain_answer 日志 ↔ interaction-capture.jsonl 看卡片捕获时间，两者之差即拉取滞后量。

## 已知坑

- 占位卡片形态 `{'interaction_ask_block': {'status': 1}}`（无 clarify_id/questions）
  会周期性出现，必须跳过，不能当可答卡片。
- 心跳/轮询循环静默轮到 deadline 是默认行为，任何「外层兜底」钩子对结构化卡片无效。
- 上传失败（`DoubaoError`）只 warn 不重试，该 clarify_id 已进 `answered`，
  下一轮不会再答——如需重试要从集合里移除。
- `scripts/start.ps1` 的 `DOUBAO_TIMEOUT` 已从 1200 调到 2400，给拉取滞后场景留轮询余量。

## 复测与修复（2026-11-05 21:15–21:45，四次真实链路）

上文「已打通」的结论不成立：那次 20:45 的成功其实是卡片已被别处应答、消息随之
物化后才被链路扫到。本轮重新测量了所有候选通道，结论如下（探针见
`labs/probe_interaction_channels.py`、`probe_chain_params.py`、
`probe_chat_stream.py`、`probe_tool_stream.py`；旁证为桌面端日志
`%LOCALAPPDATA%/DoubaoWork/User Data/sdk_storage/log/saman_frontend_*.log`）。

1. **链路 REST 从不暴露「未答卡片」。** 同一会话轮询 156 次（7 分钟），
   assistant 消息始终只有一个 `10091 elapsed_block`（思考占位），没有 text 也没有
   卡片；`lazy_load_strategy=1`、`direction=0`、`anchor_index=last`、`limit=50`
   全部无差异。=> 链路扫描只能拿到「已答/已物化」的卡，不能做实时检测。
2. **卡片的实时通道是 sandbox SSE**：`/alice/office/tool_local/chunk_stream`，
   `event_type=1` 的 tool_call，`name=interaction.ask`，`toolCallID` 即 clarify_id。
   桌面端日志实证：`sandbox_sse_tool_call_received {sandboxId, toolCallID,
   toolName:"interaction.ask"}`，提交后 ~13~18 秒到达。
3. **一个 sandbox 同时只有一个连接能拿到 tool_call**，桌面端先连上时 adapter 会被
   停靠：adapter 独占时建流 **0.3s**；与桌面端并存时 83s 甚至 40s 内拿不到响应头。
   把 `DOUBAO_TOOL_DEVICE_ID` 换成独立值也不解决——会话的 sandbox 归属在
   `client_env` 上，桌面端照样收到同一 sandbox 的事件。
4. **心跳 `/samantha/tool/client_heartbeat` 的 `task.tool_calls` 恒为 `[]`**，
   即便卡片正挂起，不能用（上文候选修复 1 已排除；候选 2/3/4 同样无效）。

### 本轮改了什么

- 提前订阅（关键）：`_prime_tool_stream()` 在拿到 `conversation_id` 后立刻拉一次
  链路并订阅；`_wait_for_general_task()` 内每次拉取都调 `_subscribe_chain_sandbox()`。
  实测订阅从 +10s 提前到 **+1s**，建流 0.3s——赶在卡片（+13~18s）之前。
- `resubscribe()` 不再为「同一个 sandbox」拆掉健康连接：每拆一次都要重新排停靠。
- 检测日志：`media_interaction detected source=tool_local tool_id=… sandbox=…`；
  `upload_status` 由 debug 提到 info，线上只看这几行就知道有没有接住。
- 上传失败/被拒不再计入 `answered`，下一轮拉取可以重试（原文档「已知坑」里那条）。
- `_interaction_result()` 放宽会话校验：缺 `conversation_id` 的卡片照答
  （事件已由 dispatcher 按会话路由到这里，不该再以「无活动会话」丢掉）。
- 建流耗时 >15s 打 warn：提示同设备其他客户端占用了流，期间的卡片可能已漏。

### 自洽改造（2026-11-05 22:05–22:35）

目标：不依赖桌面端，adapter 自己接住选项卡。本轮把 sandbox 握手补齐，并找到了
一条 **pull 通道**，卡片不再只能靠实时投递。

1. **`sandbox` 命令原来被静默丢弃**。生产用的是 `ToolLocalDispatcher`，它覆盖了
   `_handle_command()` 并直接 `_dispatch()` 到任务队列；`sandbox` 命令没有会话
   归属，被当成「未绑定命令」挂起，`_handle_command()` 里那段代码永远走不到。
   现改为：设备级命令（`sandbox`）在调度器层直接处理，注册 `agent_id`，不进任务队列。
2. **找到 pull 通道**：`POST /alice/office/tool_local/msg/fetch_agent_miss`
   `{agent_id, agent_type:"main_agent", begin_seq, limit}` 返回该 agent **未被消费**的
   消息（`tool_call` / `cmd_call`）。实测：22:10 产生的 interaction.ask，22:26 仍能
   完整拉到（三条问题 + `display_option`），随后
   `upload_ask_human_result` 返回 `code:0`。这是与 SSE 实时性无关的兜底通道。
3. **两路卡片格式不一致**：pull 通道用 `display_option`，链路/SSE 用 `options`，
   `build_interaction_answer_block()` 只认 `options` → 直接抛
   `additional user clarification is required`。现已把两者归一化。
4. **卡片成立的前提是 client 环境就绪**（本轮最重要的结论）。Agent 轨迹文件
   （`~/DoubaoWork/chats/<dir>/.sessions/<conv>/agents/<m_*>/system/trajectory.jsonl`，
   由 adapter 处理 `local.workspace.apply` 写出）显示：`interaction.ask` 返回的是
   「当前执行环境无法确认或尚未就绪，本次工具未执行」，Agent 随即
   `manage_environment switch env_id="vm"` 切到云主机。也就是说这张卡片要求
   **本地 sandbox 实例真实存在**（桌面端 `ShellApiSandboxInstance.createInGroup`
   创建），adapter 无法伪造。
5. 因此**不再默认上报 `sandbox_info_report available=true`**：22:09 那次声称可用，
   反而把 Agent 留在 client 环境里调 `interaction.ask`，失败后白等十几分钟才切云主机；
   22:23 那次不上报，Agent 开局就切云主机，按 VM 正常推进。
   需要时用 `DOUBAO_SANDBOX_INFO_REPORT=1` 显式开启。

本轮改动清单：

| 文件 | 改动 |
| --- | --- |
| `src/doubao_proxy/runtime.py` | 新增 `_handle_sandbox_command()` / `_report_sandbox_info()` / `_after_agent_registered()`；调度器新增补投泵 `_miss_loop()` / `_handle_agent_miss()`；`build_interaction_answer_block()` 兼容 `display_option` |
| `tests/test_agent_miss_pump.py` | 新增 4 例：tool_call 重新入链、同消息去重、命令走命令通道、`display_option` 可应答 |
| `labs/answer_pending_card.py` | 手工用 pull 通道把挂起卡片答掉的最小脚本（排障用） |

补投泵工作方式：`sandbox connect` 拿到 `agent_id` 后起一条守护线程，每 1.2s 拉一次
`fetch_agent_miss`，把 `tool_call` 包成 `event_type=1`（带 `sandbox_id`、`seq`）喂给
`_handle_tool_call()`，把 `cmd_call` 包成 `event_type=2` 喂给 `_handle_command()`；
按 `msg_id` 去重。分发链、会话路由、应答构造全部复用现有实现。

### 闭环实测（2026-11-05 22:42–23:05，桌面端在跑）

桌面端登录同一账号并保持运行——正是之前唯一走不通的拓扑。三轮真实生成：

| 时间 | 结果 |
| --- | --- |
| 22:42 跑 | 补投泵在 +1s 启动、+20s 拉到并答掉参数卡片（`upload_status=0`），但**第二张确认卡片没答**，最后靠 agent 自身超时才继续（247.7s 出片） |
| 22:52 跑 | 同上；确认卡片仍漏 |
| 22:58 跑 | 参数卡片 +20s 答掉；`media_confirmation source=quiet_window quiet=36s → 按要求生成`；链路出现 user "按要求生成" → assistant 出片，**205.6s succeeded** |

关键的两个补丁：

1. **`agent_id` 不必等 `sandbox connect`**：链路响应每条消息的
   `ext.reply_unique_key` 就是本地 agent id（实测与 connect 命令给出的一致）。
   `_chain_agent_ids()` 从链路里取，`register_agent()` 一登记就起泵，
   所以「SSE 被桌面端占住、connect 收不到」不再是死路。
2. **第二张卡片根本不是本地工具调用**：它是 assistant 正文里的「按要求生成 /
   暂不生成」确认卡片，`fetch_agent_miss` 队列里没有、正文又要 20~30 分钟才落库。
   `_stream_confirmation_reply()` 两条判据都指向同一个动作——回第一项「按要求生成」：
   ① chat 流正文里出现该问句；② 拿不到正文时用「答完参数卡片后 agent 静默 35s」
   作为信号（媒体流程答完参数卡片的下一步必然是这句确认）。

选项策略：所有选项卡恒返回第一项；执行环境由网关请求头主动选择并改写请求体，
  不参与卡片应答。

### 现在的能力边界（2026-11-05 23:05 实测更新）

| 运行拓扑 | 卡片能否被 adapter 检测并应答 |
| --- | --- |
| 桌面端运行、adapter 的 SSE 被停靠 | **能**（三轮实测）：参数卡片走补投泵，确认卡片走静默窗口，最终出片 |
| 桌面端运行、SSE 抢到了 | 能：tool_local 流直接推 `interaction.ask` |
| 仅 adapter、无桌面端 | **不能**：服务端判定 client 环境未就绪，`interaction.ask` 直接失败，Agent 切云主机继续跑；本地 sandbox 实例的创建是 Electron 原生能力（`neotix.sandbox.instance.createInGroup`），HTTP 侧没有等价接口 |

### 收尾整理（2026-11-05 23:10–23:30）

调试期留下的临时状态已收口，提交后的代码与上节实测行为一致。

1. **设备流改为懒启动**：`_bind_tool_conversation()` 不再立刻 `dispatcher.start()`
   （原 `_start_task_runtime()` 里那行已删），只登记任务；等链路揭示真实 sandbox 后
   由 `ToolLocalRuntime.resubscribe()` 建流。整场只建一条流，不在 deferred 与真实
   sandbox 之间来回拆建——每拆一次都要重新排停靠，正好错过十几秒后下发的卡片。
   代价：`test_account_concurrency` 里整体打桩 `_generate_via_protocol` 的三例不会
   自动起流，已按新契约改为显式 `resubscribe()`（见下）。
2. **`_IMPLICIT_DEFAULT_NOTE` 还原**：排查期曾把它清空做对照，副作用是提示词末尾
   少了「参数不全按默认值生成」，4 例提示词断言因此挂掉；现已恢复原文。
3. **`Config.tool_sandbox_id`**：从请求模板 `ext.general_task_param` 的
   `client_option.sandbox_id` 读出 deferred sandbox，作为 `client._stream_sandbox`
   的初值，第一次建流就带上 `client_attrs.sandbox_id`（服务端按 sandbox 路由
   tool_call）。
4. **文字选项的应答语统一**：`_media_interaction_reply()` 对链路正文里罗列的选项
   一律回「按默认执行」，不再逐条比对后挑一项；只有裸授权行（允许/同意/拒绝…）
   仍回第一项——授权语境下「按默认执行」语义不通。
5. **原文卡片落盘**：`_capture_interaction_card()` 把含 `interaction_ask_block` 的
   消息整条写入 `runtime/interaction-capture.jsonl`，用于对照应答字段是否缺项。

自测：`py -m pytest tests -q` → **127 passed / 2 failed**。挂的两例
（`test_downloads_and_session_files_are_owned_by_the_correct_task`、
`test_http_capacity_five_successes_and_sixth_busy`）是既有夹具缺字段
`transcode_download_dir`，本轮改动之前的 `main` 上同样是红的，与选项卡无关。

### 参数齐全的用例为什么还会弹（2026-11-07 首帧用例复盘）

现场反馈：明确要求「用选项问我三个问题」的提示词已经不会弹了，但首帧用例
（`content` 里带 `image_url` + `role: first_frame`）仍会弹。逐段对照代码后，
结论是**跟上传文件本身无关，跟「参数齐全 ⇒ 没有参数卡片」有关**。

1. 后端把 `content[].image_url` 转成 `reference_media`，`role` 会写进提示词
   （「第1张附件图片作为视频首帧…」，见 `backend/internal/service/doubao_work_ark.go`）；
   adapter 把它上传成 `attachment_block(10052)` attach 到首条消息。
2. 同一段代码把 `ratio: "adaptive"` **删掉**（`doubao_work_ark.go:313`
   `delete(payload, "ratio")`），所以最终提示词里只有「模型 / 时长 / 分辨率」。
3. 提示词末尾还有「参数不全按默认值生成、不要提供选项」的提醒，于是 Agent
   **不问参数**，直接进入确认环节。
4. 确认卡片（「按要求生成 / 暂不生成」）不是工具调用，`fetch_agent_miss` 里没有；
   链路正文要 20~30 分钟才落库。此前只能靠 chat 流正文（媒体流程通常没有 text）
   或静默窗口。
5. 静默窗口的判据是 `answered_cards > 0`，而 `answered_cards` 只在 **tool_call
   通道**答卡时自增；链路直答不计。参数齐全的用例一张参数卡都没答过，计数恒为 0
   → 静默窗口被挡死 → 确认卡片无人应答，就挂在桌面端上等人点。

这也解释了为什么「必须用选项问我三个问题」的提示词反而正常：它必然产生参数卡，
卡片被答掉后计数非零，确认卡随后被静默窗口兜住。

### 这轮补的四件事（2026-11-07）

1. **轨迹判据**（新，最可靠）：agent 每说一句话都会经 `local.workspace.apply`
   实时追加到 `<session>/agents/<id>/system/trajectory.jsonl`，确认问句也在里面。
   `ToolLocalRuntime._watch_trajectory()` 解析这些 append 行，命中
   `_is_media_confirmation()` 就置 `confirmation_pending`，
   `_stream_confirmation_reply()` 立刻回「按要求生成」——不依赖静默窗口，
   也不要求先有参数卡片。日志：
   `media_confirmation detected source=trajectory text=…`。
2. **链路直答也计入 `answered_cards`**：`_answer_chain_interactions()` 上传成功后
   自增，静默窗口不再因「直答不算」而永久失效。
3. **无选项卡片兜底**：既没有 `options` 也没有 `allow_text` 的询问（素材/文件类
   常见）不再抛 `clarification_required` 放弃应答，改回自由文本「按默认执行」并
   打 `media_interaction fallback=free_text` warn —— 卡片不会彻底没人管。
4. **`/health` 带诊断计数**：新增 `interaction_auto_answer: true` 与
   `tool_local`（`sandbox_connects` / `agent_miss_fetches` /
   `agent_miss_tool_calls` / `answered_cards` / `confirmation_seen` /
   `uploads` / `upload_errors`）。远端部署一条 curl 就能判断「跑的是不是新版本」
   和「上一轮卡片有没有被接住」。

### Mac 客户端占住 sandbox（2026-11-07 现场反馈）

现场：Mac 上开着豆包工作客户端（账号 acc-guo-teng-fei），先上传参考图再生成视频，
客户端 UI 弹出「按要求生成 / 暂不生成」确认卡片，请求侧一直等到超时。

根因不在应答逻辑：这张卡是 `interaction.ask` 工具调用，服务端按 sandbox 路由，
sandbox 归属在 Mac 客户端；adapter 跑在服务器，既收不到该 sandbox 的 tool_call，
也读不到 Mac 本机的 `trajectory.jsonl`（见上文「桌面端在跑时，卡片可能根本不归
adapter」）。此时 `answered_cards` 恒为 0，轨迹、补投泵、静默窗口都不会触发。

兜底：`_stream_confirmation_reply()` 新增**无任务空闲**判据（client.py）。
心跳一直没有任务、或任务持续 `GENERAL_TASK_PAUSE` 超过
`DOUBAO_CONFIRMATION_NUDGE_AFTER`（默认 60 秒），且本轮没答过任何卡片
（`answered_cards == 0`）、也没发过确认时，主动发一次「按要求生成」。

```text
media_confirmation detected source=idle_no_task idle=62s -> reply=按要求生成
```

边界：这条只保证会话不再阻塞、能继续出片，**不会让 Mac UI 上的卡片消失**。
要完全不弹，只能让该账号的 sandbox 不归桌面端（关闭客户端，或换一个没有客户端
在线的账号/环境）。

### 现场判断顺序

现场判断顺序（以 macOS 部署为例，端口按实际改）：

```bash
curl -s http://127.0.0.1:8765/health | python3 -m json.tool
```

- 没有 `interaction_auto_answer` 字段 → 跑的是旧版本适配器，先更新代码/镜像；
- 有该字段但 `answered_cards` 一直是 0 → 卡片根本没到 adapter：
  `sandbox_connects`、`agent_miss_fetches` 同时为 0 说明既没收到 `sandbox connect`
  也没起补投泵（连 agent_id 都没拿到）；
- `agent_miss_tool_calls > 0` 但 `answered_cards == 0` → 拉到了卡片但应答被拒，
  看 `upload_status` 与 `media_interaction fallback=free_text` 日志。

### 本机复现与验证（2026-11-07 11:20–11:50，Windows + 桌面端在跑）

**为什么要本机测**：生产镜像里没带这轮修复，直接重建镜像风险大；先在源码上跑
真实请求，确认「卡片到底会不会到 adapter」。

启动方式（`labs/run-adapter-local.sh`，读 `runtime/` 下现成的 cookie/headers/
BDMS profile，端口可传参）：

```bash
bash labs/run-adapter-local.sh 8766          # 默认不声称 client 环境可用
DOUBAO_SANDBOX_INFO_REPORT=1 bash labs/run-adapter-local.sh 8766   # 需要研究卡片时
curl -s http://127.0.0.1:8766/health
```

环境：Windows 11，DoubaoWork 桌面端常驻（多进程，未开 9222），adapter 走源码 +
`http` transport + `protocol` 模式。

| # | 请求 | 结果 | 耗时 | `sandbox_connects` | `answered_cards` |
| --- | --- | --- | --- | --- | --- |
| 1 | 首帧用例（`reference_media` + `role=first_frame`） | succeeded，有 `video_urls` | 328.6s | 0 | 0 |
| 2 | 「必须用选项问我三个问题」的挑衅提示词 | succeeded，有 `video_urls` | 245.5s | 0 | 0 |
| 3 | 首帧用例重跑（带新的实时 `/health`） | succeeded，有 `video_urls` | 251.4s | 0 | 0 |

**三条请求都没有弹卡，也都没有经过 adapter 的 sandbox**。轨迹文件说明了去向：

- 第 1 次：会话一开始就是
  `manage_environment switch env_id="vm"`（`previous_env_id` 是
  `client:1044603:2486453415456344`），Agent 直接去云主机执行；
- 第 2 次：Agent 留在本地客户端环境，但跑的是**桌面端**的 sandbox
  （轨迹里 `Get-ChildItem C:\Users\…\DoubaoWork\chats\…\.skills`，adapter 计数全 0）。

这解释了两件事：

1. **提示词抑制是有效的**。连「必须把问题以选项形式发出来」这种明确要求，在
   末尾那句「参数不全按默认值生成，不要提供选项」面前也没问 —— 三次生成全部
   一次过，没有参数卡，也没有确认卡。
2. **桌面端在跑时，卡片可能根本不归 adapter**。Agent 用桌面端 sandbox 时，
   `interaction.ask` 直接弹在桌面 UI 上等人点，adapter 既收不到 SSE 也拉不到
   `fetch_agent_miss`（`agent_id` 不是它登记的）。这就是「有些 Mac 上开关无效、
   选项卡照样弹」的机制：**不是应答逻辑没生效，而是卡片从一开始就发给了另一个
   客户端**。adapter 只有在拿到该会话的 sandbox / `agent_id`（即它自己的
   `sandbox connect` 出现）时才有资格接管。

判断一张卡片归谁，看 `/health` 的 `tool_local` 即可：`sandbox_connects`、
`agent_miss_fetches` 全 0 而请求照常成功 → 这次根本没走 adapter，别去翻应答代码。

顺带修掉的问题（都是本机跑起来才暴露的）：

| 问题 | 现象 | 修法 |
| --- | --- | --- |
| `/health` 只在生成结束后写计数 | 生成中的 3~5 分钟里 `tool_local` 恒为 `null`，正是要看的时候看不到 | 新增 `DoubaoClient.live_tool_local()`：汇总所有在跑任务的 `summary()`，带 `active_tasks`；空闲回退 `_last_tool_local` |
| `shlex.split` 用 POSIX 模式 | Windows 上 `-o C:\Users\…\a.png` 被反斜杠转义成 `C:Users…`，下载写到 chats 根目录的怪名字上 | `os.name == "nt"` 时 `posix=False` 并剥一层引号；Linux/macOS 行为不变 |
| `start()` 无并发保护 | 五个会话同时 `resubscribe` 同一 sandbox，偶发各建一条流（服务端判重复建流会停靠数分钟） | 加 `_start_lock`，已存活直接复用 |
| 测试夹具缺字段 | 2 例 `transcode_download_dir`、1 例只 patch `HOME`（Windows 读 `USERPROFILE`） | 补齐；`test_account_concurrency` 现已全绿 |

改动后 `py -m pytest tests -q`：**163 passed**（连跑 3 次稳定）。

### 排障开关（环境变量）

| 变量 | 作用 |
| --- | --- |
| `DOUBAO_TOOL_LOCAL=1` | 启用 tool_local 通道、补投泵与卡片应答（生产默认开） |
| `DOUBAO_SANDBOX_INFO_REPORT=1` | 向服务端上报「本地 sandbox 可用」。**默认关**：误报会把 Agent 困在 client 环境里调 `interaction.ask`，失败后白等十几分钟才切云主机 |
| `DOUBAO_AGENT_MISS_REPLAY_ALL=1` | 补投泵接管所有漏投消息（默认只接管 `interaction.ask`，其余照旧走 SSE） |
| `DOUBAO_CONFIRMATION_NUDGE_AFTER` | 无任务空闲多少秒后主动回一次「按要求生成」，默认 60；设 0 关闭（用于线上对照） |
| `DOUBAO_INTERACTION_CAPTURE_FILE` | 选项卡原始报文落盘路径，默认 `runtime/interaction-capture.jsonl` |
| `DOUBAO_SSE_TRACE_FILE` | SSE 原始帧 trace 落盘路径 |

### 相关文件

| 路径 | 说明 |
| --- | --- |
| `src/doubao_proxy/runtime.py` | `sandbox` 命令处理、补投泵、`build_interaction_answer_block()`、`resubscribe()` |
| `src/doubao_proxy/client.py` | 提前订阅、链路直答、`_chain_agent_ids()`、`_stream_confirmation_reply()` |
| `src/doubao_proxy/protocol.py` | 选项解析、应答文案、卡片落盘 |
| `tests/test_agent_miss_pump.py` | 补投泵、轨迹路径登记与应答策略 |
| `tests/test_health_tool_local.py` | `/health` 实时计数与多任务合并 4 例 |
| `labs/run-adapter-local.sh` | 本机用当前源码启动 adapter（读 `runtime/` 现成凭据） |
| `tests/test_media_interactions.py` | 选项卡提取/应答/链路直答/静默窗口 |
| `labs/probe_*.py` | 通道探针（链路、chat 流、tool_local SSE、async 流） |
| `labs/answer_pending_card.py` | 用 pull 通道手工答掉挂起卡片的最小脚本 |
| `labs/verify_card_answer.py` | 校验一次应答是否被服务端接受 |

探针产出的 trace（`labs/*.jsonl`、`labs/chain-*.json` 等）是当次会话的原始报文，
体积大且含账号痕迹，**不入库**，需要时现跑探针重新生成。

## 主 agent 的登记来源（2026-11-12，代码改动，待生产实测）

上文把补投泵的 agent id 来源写成两个：`sandbox connect` 命令、链路
`ext.reply_unique_key`。实测两者都会漏掉主 agent：

- 桌面端占住 sandbox SSE 时拿不到它的 `sandbox connect`；
- 链路里主 agent 的 `reply_unique_key` 要等整轮结束才物化（20~30 分钟）。

抓到 `cgt-dbw-df5a76d002604497b2307710a8a42c7a` 的现场就是这样：补投泵一直在跑，
但登记的全是子 agent（`4ddb3473…`、`6df58ad3…`），主 agent `m_0cweVHBgAWs` 从没进过
`agent_ids`，`fetch_agent_miss` 自然拉不到它的卡片；轨迹文件里那次 120 秒超时是
唯一的痕迹。

第三个来源是 `local.workspace.apply` 的**轨迹路径**：
`.sessions/<会话>/agents/<agent>/system/trajectory.jsonl`。命令按设备广播（不像
tool_call 按 sandbox 路由），主 agent 一开始干活就能看到，因此这是任务进行中最早
能拿到的 agent id。`_watch_trajectory()` 现在从路径里取出 `<agent>` 并
`register_agent()`，补投泵随即按它 1.2s 轮询，卡片在几十秒内就能答掉。

同一轮还补了两处「不认事件名」的兜底：

1. `consume_sse()` 的 `downlink_commands` 改为事件键或事件名任一命中
   `DOWNLINK_CMD` 就收集——信封普遍带数字 `event_type`，事件键会被盖成 `"1"/"2"`，
   之前这类卡片既进不了 `downlink_commands` 也走不到分派。
2. `_handle_media_sse_event()` 改为按**负载结构**识别：先找
   `general_interaction_ask_notify`，再找任意位置的 `interaction_ask_block`。这样
   不论卡片挂在 `DOWNLINK_CMD` 还是 `FULL_MSG_NOTIFY` 的消息全文里都能当场应答；
   会话归属仍以 `conversation_id` 为准，别的会话的卡片一律不动。

回归测试：`test_agent_miss_pump.py::test_trajectory_path_registers_main_agent_and_pump_polls_it`、
`test_cloud_confirmation_card.py::test_card_behind_numeric_event_type_is_still_answered`、
`::test_card_block_inside_message_notify_is_answered`、`::test_card_from_another_conversation_is_ignored`。

## 遗留事项与下一步

1. **静默窗口是启发式**：35 秒无 agent 消息即认定「在等确认」。若某次生成中途
   长时间无工具调用，会多发一条「按要求生成」用户消息（一次会话只发一次，
   key 为 `quiet:<conversation>`）。想更保守就调大
   `_stream_confirmation_reply()` 里的 35.0。
2. 多会话并发时 `client._active_conversation_id` 是单值，`interaction.ask`
   只答当前活动会话；并发 >1 需要改成按会话判定（未做）。
3. ~~测试夹具缺 `transcode_download_dir`~~：已补齐，另修了 Windows 上只 patch
   `HOME` 导致下载目录落到真实用户目录的问题；`test_account_concurrency` 现全绿。
4. 网关对 adapter 原始错误的透传改造仍未做（失败任务只显示笼统
   "Upstream request failed"）。
