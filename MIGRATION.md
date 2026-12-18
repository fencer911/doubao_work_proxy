# 跨项目迁移指南

## 迁移边界

迁移包分为两层：

- 可版本化代码：适配器、签名器、Python 客户端、脚本、文档和脱敏测试 fixture。
- 不可版本化运行时：账号 Cookie、`msToken`、headers、query、request template、BDMS profile、device ID、workspace、SSE trace 和生成媒体。

代码可以复制到其他项目；运行时必须由目标环境为目标账号单独提供。复制代码并不会复制登录态。

## 最小代码布局

保持以下相对路径：

```text
src/doubao_media_proxy.py
src/doubao_bdms_signer.py
src/doubao_device_identity.py
work/doubao_bdms_primitives.py
```

签名器会从 `../work` 导入 primitives。完整离线自测还需要：

```text
work/bdms-helper-parity-20260927.jsonl
```

生产运行不读取 parity fixture。

## 迁移到目标项目

### 方案 A：作为 sidecar 目录

推荐把整个目录放到目标项目，例如：

```text
target-project/
├── app/
└── integrations/
    └── doubao-http-media-adapter/
```

目标项目通过 `http://127.0.0.1:<port>` 调用，业务代码只依赖 `API.md` 或 `openapi.yaml`。这种方式隔离运行时状态，升级也最简单。

### 方案 B：复用 Python 客户端

把 `doubao_media_client.py` 加入业务项目，服务端仍单独运行：

```python
from doubao_media_client import DoubaoMediaClient

client = DoubaoMediaClient(
    base_url="http://127.0.0.1:8765",
    token="local-proxy-token",
    timeout=1200,
)
```

客户端只负责调用本地适配器，不读取豆包 Cookie 或签名状态。

## 导入运行时

假设源运行时位于 `/secure/doubao-capture`：

```bash
cd integrations/doubao-http-media-adapter
./scripts/import-runtime.sh /secure/doubao-capture
```

脚本采用白名单复制，只接收：

```text
cookie.txt
headers.json
request-body.json
query.txt
bdms-profile.json
device-id.txt
ms-token.txt
```

以下文件不会导入：

```text
meta.json
SSE trace
原始网络日志
生成媒体
*.private.*
```

也可不复制状态，直接让 `DOUBAO_RUNTIME_DIR` 指向目标机器上的安全目录：

```bash
DOUBAO_RUNTIME_DIR=/secure/account-a ./scripts/start.sh
```

已有登录客户端且开放 CDP 时，可以直接提取或刷新运行时：

```bash
# 不发送消息，刷新 Cookie 和 msToken
./scripts/capture-runtime.sh --mode token --cdp-url http://127.0.0.1:9222

# 监听下一条普通聊天请求，初始化完整 runtime
./scripts/capture-runtime.sh \
  --mode full \
  --cdp-url http://127.0.0.1:9222 \
  --profile-file /secure/current-machine/bdms-profile.json \
  --replace
```

Cookie 中没有 `msToken` 时，token 模式会自动使用一次只读配置探针，从最终签名请求捕获 BDMS fallback token。详细流程、批量账号配置和结果验证见 [TOKEN_CAPTURE.md](TOKEN_CAPTURE.md)。

## 环境变量映射

启动脚本把 runtime 文件映射为适配器环境变量：

| runtime 文件 | 环境变量 | 说明 |
| --- | --- | --- |
| `cookie.txt` | `DOUBAO_COOKIE_FILE` | 账号登录 Cookie |
| `headers.json` | `DOUBAO_HEADERS_FILE` | 动态请求 headers 和 User-Agent |
| `request-body.json` | `DOUBAO_BODY_TEMPLATE` | 当前版本聊天/Agent 模板 |
| `query.txt` | 由 `DOUBAO_CAPTURE_DIR` 自动读取 | 公开 query 字段；也可设置 `DOUBAO_QUERY` |
| `bdms-profile.json` | `DOUBAO_BDMS_PROFILE_FILE` | Python 动态签名 profile |
| `device-id.txt` | `DOUBAO_TOOL_DEVICE_ID_FILE` | tool-local 设备标识 |
| `ms-token.txt` | `DOUBAO_MS_TOKEN_FILE` | 可选；Cookie 中有 `msToken` 时可不提供 |
| `workspace/` | `DOUBAO_TOOL_WORKSPACE_ROOT` | 账号独立工作区 |

关键固定运行模式：

```text
DOUBAO_TRANSPORT=http
DOUBAO_GENERATION_MODE=protocol
DOUBAO_TOOL_LOCAL=1
DOUBAO_BDMS_PAGE_ID=26930
```

`DOUBAO_BDMS_AID` 默认是 `0`，此时从 query 的 `aid` 读取；若 query 不含合法 `aid`，再显式配置该值。

## 启动和接入

```bash
cp .env.example .env
./scripts/smoke-test.sh
./scripts/start.sh
```

在目标业务配置中设置：

```text
DOUBAO_ADAPTER_URL=http://127.0.0.1:8765
DOUBAO_PROXY_TOKEN=<与适配器一致，可选>
DOUBAO_CLIENT_TIMEOUT=1200
```

若由进程管理器启动，工作目录可以不同；脚本会按自身路径解析 package root。

## 多账号部署

每个账号运行一个独立进程。不要在一个进程中动态切换 Cookie，也不要共享以下状态：

- Cookie 和 `msToken`；
- device ID 和 BDMS profile；
- signer 计数器/随机状态；
- tool-local workspace；
- 请求模板和 query；
- SSE trace 与媒体下载目录。

示例：

```bash
DOUBAO_RUNTIME_DIR=/secure/doubao/account-a PORT=8765 ./scripts/start.sh
DOUBAO_RUNTIME_DIR=/secure/doubao/account-b PORT=8766 ./scripts/start.sh
DOUBAO_RUNTIME_DIR=/secure/doubao/account-c PORT=8767 ./scripts/start.sh
```

目标系统维护账号到端口的静态映射，并为每个账号建立串行队列：

```text
业务任务 -> 账号调度器 -> account-a queue -> adapter :8765
                       -> account-b queue -> adapter :8766
                       -> account-c queue -> adapter :8767
```

单进程已有任务时返回 HTTP `409`。调度器可以切换到空闲账号或排队，但不应并发调用同一账号进程。

多个已登录客户端开放不同 CDP 端口后，可用 `scripts/capture-accounts.py` 并发刷新各账号的 Cookie/token。批量配置只保存逻辑账号名、CDP 地址和 runtime 路径，不保存凭据值。

多容器部署时，把 runtime 挂载为只对对应进程用户可读的独立目录。代码镜像可以共享。

### 单容器管理多个账号

`scripts/serve-accounts.py` 可以在一个 Linux 容器内启动多个独立账号进程。
账号清单仅保存名称与端口，例如：

```json
{"accounts": [{"name": "account-a", "port": 8765}, {"name": "account-b", "port": 8766}]}
```

清单放在 `/data/accounts/accounts.json`；每个账号目录必须包含
`runtime/`、`home/`、`adapter-token.txt`。runtime 文件要求与单账号一致。
父进程为每个子进程设置独立 HOME、runtime、工具目录和令牌，清除父环境中
单账号的 Cookie、query、token、trace 与文件路径，并跳过包根 `.env`。

```bash
DOUBAO_ACCOUNTS_FILE=/data/accounts/accounts.json python3 scripts/serve-accounts.py
python3 scripts/serve-accounts.py --config /data/accounts/accounts.json --check
```

Sub2API 为每个账号保留一条上游记录，使用同一容器主机名和不同端口。
每个账号并发仍设为 1。单个子进程退出时，启动器清理整个进程组并退出，
由 Docker 的重启策略重启共享容器。新增账号和更新凭据后需重启共享容器；
操作前等待该容器内所有生成任务结束。健康检查验证每个端口，不验证登录态。

这是进程与目录隔离；同一容器中的账号使用同一 UID，不提供互不信任进程的
文件权限隔离。每账号仍有独立 Python 进程，资源占用随账号数量增加。
完整 Compose 部署与迁移步骤见 `sub2api/docs/DOUBAO_WORK_ACCOUNT_POOL_CN.md`。

### 同机多账号设备身份

客户端完整捕获默认会把同一安装的设备 ID 写入所有账号 runtime。同一台机器批量登录时，可为每个账号派生稳定的合成设备身份：

```bash
python3 scripts/device-identity.py init-secret \
  --secret-file /secure/doubao-device-namespace.key

python3 scripts/device-identity.py apply \
  --runtime-dir /secure/doubao/account-a \
  --account account-a \
  --secret-file /secure/doubao-device-namespace.key

python3 scripts/device-identity.py labs \
  --runtime-dir /secure/doubao/account-a \
  --account account-a \
  --secret-file /secure/doubao-device-namespace.key
```

派生算法使用 HMAC-SHA256(namespace secret, account label)，输出 16 位十进制 ID。同一 secret 和账号名重复执行结果不变，不同账号得到不同 ID。工具在一次操作中同步：

- `device-id.txt`；
- `query.txt` 的 `device_id`；
- `query.txt` 的 `tea_uuid`；
- `request-body.json` 中所有普通字段和 JSON 字符串内的 `local_device_id`。

工具不修改 Cookie、`msToken`、`install_id`、`device_name` 或 `device_changed`。不要轮换 namespace secret 或重命名账号标签，除非确实需要让该账号获得新设备身份。Unix 上 secret 和 runtime 文件必须为 `0600`，目录为 `0700`。

这只隔离协议中显式出现的设备 ID，不会伪装 IP、User-Agent、BDMS 环境或操作系统指纹，也不替代独立客户端 profile、Cookie、workspace 和 signer 进程。批量账号仍必须保持这些状态相互隔离。

批量模式在 `accounts.private.json` 顶层加入：

```json
"device_identity": {
  "mode": "derived",
  "secret_file": "/secure/doubao-device-namespace.key"
}
```

`capture-accounts.py` 会在每个账号捕获成功后应用并验证身份。`mode=token` 只刷新 Cookie/token，因此首次使用派生身份前必须已有 `query.txt` 和 `request-body.json`；缺少任一文件会把该账号标记为失败，不会写入不完整设备状态。

`POST /v1/probe` 成功表示当前 Cookie、签名和 query 设备身份被只读上游请求接受；它不等于 tool-local 生图链已验证。投入业务前仍需执行一次低成本生图并检查 `status=succeeded`、`errors=[]` 和非空 `media_urls`。

## Windows

PowerShell 原生启动：

```powershell
.\scripts\import-runtime.ps1 -Source C:\secure\doubao\account-a
.\scripts\smoke-test.ps1
.\scripts\start.ps1 -ListenHost 127.0.0.1 -Port 8765
```

当前 tool-local `Bash` 契约可能收到 `ls` 或 `cat` 命令。Windows 原生环境不保证这些命令存在，因此完整兼容推荐 WSL：

```bash
cd /mnt/c/path/to/doubao-http-media-adapter
./scripts/start.sh
```

已实测的文生图/文生视频主要使用 workspace command；Windows 原生仍应先以实际账号跑一次端到端测试，再投入调度。

## 更新账号状态

出现以下任一情况时重新取得运行时：

- Cookie 过期或上游要求重新登录；
- 返回限流/拦截且持续不恢复；
- 签名校验失败；
- 客户端升级后请求模板字段变化；
- tool-local device 状态失效；
- 多次返回 `completed_without_media`，且上游任务实际未完成。

更新步骤：

1. 停止该账号的适配器进程，并暂停其任务队列。
2. 在源环境获取该账号的新运行时文件。
3. 重新执行 `import-runtime`，不要混用旧账号文件。
4. 启动进程并调用 `/health`。
5. 调用 `/v1/probe` 验证已签名上游请求。
6. 用低成本提示词完成一次生图，再恢复业务流量。

`/health` 成功不能代替第 5、6 步的真实验证。

## 打包和发布检查

发布前执行：

```bash
./scripts/smoke-test.sh
find runtime -type f ! -name .gitkeep -print
```

第二条命令必须没有输出。归档时排除：

```text
.env
runtime/*（仅保留 .gitkeep）
*.private.*
__pycache__/
*.pyc
```

然后校验 `MANIFEST.sha256`，并在全新临时目录解压后再次运行 `scripts/smoke-test.sh`。
