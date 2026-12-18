# Token 与运行时提取

## 直接导出为多账号容器格式

在已登录目标账号的客户端开启 CDP 后，使用 `scripts/export-account.py`：

```bash
python3 scripts/export-account.py \
  --account account-b \
  --cdp-url http://127.0.0.1:9232 \
  --adapter-port 8766 \
  --timeout 300 \
  --archive
```

看到 `ready=true` 后在该账号中发送一条普通消息。默认输出位于
`runtime/account-pool/`：账号目录含 `runtime/`、`home/` 和 `adapter-token.txt`，
同时更新池清单 `accounts.json`，`--archive` 另外生成私有账号 ZIP。
每个账号使用自己的输出目录和代理令牌；清单只记录名称与端口。
ZIP 仅包含该账号的登录运行时、代理令牌和空 home 目录，不包含其他账号清单
或已下载媒体。上传新账号目录后，按服务器现有清单添加该账号记录。

Python 3.10+ 和 Node.js 22+ 即可运行。无参数交互模式会提示账号名和 CDP 地址。
Windows 原生提供 `scripts/export-account.ps1`，依次检查 `py -3`、`python`、
`python3`，选择版本达到 3.10 的解释器并跳过启动失败的候选：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\export-account.ps1 `
  -Account account-b -CdpUrl 'http://127.0.0.1:9232' -AdapterPort 8766 `
  -TimeoutSeconds 300 -Archive
```

已安装 Python 但路径选择不正确时，可附加
`-PythonPath 'C:\实际安装路径\python.exe'`。找不到合适版本时会列出候选检查结果；
可执行 `winget install --exact --id Python.Python.3.12`，重新打开 PowerShell 后重试。

首次完整导出会自动取得当前客户端的 profile，无需预先准备该文件。
省略 `-ProfileFile` 时临时连接 BDMS SDK，通过已识别的 VM 布局读取内部
签名状态、权限和环境；最多等待 30 秒。先看到 `profile_capture_ok=true`
再等待 `ready=true`，此时在客户端手动发送一条普通消息。
采集触发一次只读配置查询，不自动发送聊天或生成请求，退出时清理断点。
SDK 布局变化明确返回 `PROFILE_SDK_UNSUPPORTED`，保留已有账号数据。
刷新用 `-Refresh`，重捕获用
`-Replace`，指定输出根目录用 `-AccountsDir`，离线测试用 `-SelfTest`。
Python 的路径和 Node 输出均显式使用 UTF-8；Windows 设置输出根目录 ACL
为当前用户与 SYSTEM，新导出文件继承该权限。拒绝 Windows 保留账号名及
仅大小写不同的重复名称。完整 PowerShell 操作示例见提取器交付包的 README。

导出器默认从当前客户端重新采集，不静默复用其他机器的 profile。
显式 `--profile-file`/`-ProfileFile` 仍可导入匹配提取机器和客户端构建的文件。
单独的 `capture-runtime.mjs` 仍负责网络运行时捕获，其 `--profile-file` 参数
语义保持不变；自动 profile 流程由 `export-account.py` 负责。

账号已初始化时可只刷新 Cookie 和 msToken：

```bash
python3 scripts/export-account.py --account account-b \
  --cdp-url http://127.0.0.1:9232 --refresh --archive
```

`--refresh` 保留模板、设备文件、profile、代理令牌和媒体工作区。
重新完整捕获使用 `--replace`，仍保留代理令牌和工作区。覆盖前会在
`runtime/account-pool/.backups/` 保存原账号运行时、令牌与清单；同一池只允许
一次导出操作，避免同时修改清单。提取失败不会提交部分运行时。
导出后重启共享容器并分别执行健康、签名探针和实际生成验收。

纯 HTTP 媒体链路需要的不只是一个 access token。一个可启动的账号 runtime 由以下文件组成：

```text
cookie.txt
ms-token.txt
headers.json
query.txt
request-body.json
device-id.txt
bdms-profile.json
```

其中 Cookie 和 `msToken` 会随登录态更新；request template、query 和设备字段可能随客户端版本或安装状态变化；BDMS profile 描述签名环境，不应在不同操作系统或客户端环境之间静默复用。

## 前置条件

1. 账号已在独立豆包工作客户端 profile 中登录。
2. 客户端启动时开放独立 CDP 端口。
3. 提取机安装 Node.js 22 或其他同时提供全局 `fetch` 和 `WebSocket` 的版本。
4. 每个账号使用独立输出目录。

macOS 单账号示例：

```bash
open -a '/Applications/DoubaoWork.app' --args --remote-debugging-port=9222
curl --fail http://127.0.0.1:9222/json/list
```

Windows 启动参数同样需要包含：

```text
--remote-debugging-port=9222
```

若已经存在未带该参数的客户端进程，需要先结束该实例再用调试端口启动。

## 快速刷新 Cookie 和 msToken

在迁移包根目录执行：

```bash
./scripts/capture-runtime.sh \
  --mode token \
  --cdp-url http://127.0.0.1:9222
```

PowerShell：

```powershell
.\scripts\capture-runtime.ps1 `
  --mode token `
  --cdp-url http://127.0.0.1:9222
```

快速模式不要求用户发送消息：

```text
Network.getCookies(www.doubao.com)
  -> Cookie 中有 msToken：直接写入
  -> Cookie 中没有 msToken：页面发起只读 /alice/user/config/pull 探针
       -> BDMS 包装器加入 fallback msToken/a_bogus
       -> Network.requestWillBeSent 捕获最终请求 token
```

输出仅写入：

```text
runtime/cookie.txt
runtime/ms-token.txt
runtime/capture-manifest.json
```

命令行只显示文件名、Cookie 数量和 token 来源，不打印凭据值。`capture-manifest.json` 只记录文件是否存在和字节数。

响应头 `x-ms-token` 与请求 token 是不同状态，提取器不会把它写入 `ms-token.txt`。

## 完整运行时初始化

完整模式监听下一次真实 `POST /chat/completion`。先运行：

```bash
./scripts/capture-runtime.sh \
  --mode full \
  --cdp-url http://127.0.0.1:9222 \
  --profile-file /secure/current-machine/bdms-profile.json \
  --replace
```

看到以下状态后，在对应豆包工作账号中发送一条普通消息：

```json
{"ready":true,"mode":"full","action":"send one ordinary message in this DoubaoWork account"}
```

提取器将最终出站请求转换为：

- `cookie.txt`：通过 `Network.getCookies` 获取的同域 Cookie header。
- `ms-token.txt`：最终请求 query 的 `msToken`；缺失时回退 Cookie 值。
- `headers.json`：请求 headers，并使用页面 `navigator.userAgent` 固定 UA。
- `query.txt`：移除逐请求 `a_bogus` 和 `msToken` 后的公开 query。
- `request-body.json`：实际现代聊天/Agent 请求模板。
- `device-id.txt`：当前版本已验证与 query 的 `device_id` 相同；缺失时使用 `tea_uuid`。
- `bdms-profile.json`：从 `--profile-file` 显式复制并校验。

未提供 `--profile-file` 且输出目录没有现有 profile 时，其余文件仍会生成，但结果标记为：

```json
{"complete":false,"missingFiles":["bdms-profile.json"]}
```

完整模式默认拒绝覆盖已有 runtime。更新同一目录时显式使用 `--replace`；生产环境更推荐先写入新的版本目录，通过探针验证后再切换。

## BDMS profile

profile 不是账号 token，它描述当前客户端签名环境。推荐通过上述
`export-account.py` / `export-account.ps1` 完整导出自动取得。
采集器读取当前 SDK，动态查找已识别的 VM 执行入口，校验内部 helper 对应
关系，然后读取真实环境。它不使用固定代码偏移，也不生成默认 Windows 指纹。
`profile-capture-manifest.json` 记录 `source=current_client` 和 SDK SHA256。
新 SDK 的布局若变化需要适配，自动采集会明确失败并清理临时调试状态。

已有 parity 日志时，仍可通过以下命令离线转换：

```bash
python3 src/doubao_bdms_signer.py profile-from-log \
  /secure/current-machine/bdms-helper-parity.jsonl \
  > /secure/current-machine/bdms-profile.json
chmod 600 /secure/current-machine/bdms-profile.json
```

同一机器和同一客户端构建上的多个账号可以把该文件作为捕获输入，但每个账号 runtime 仍保存自己的副本，且每个适配器进程独立维护 signer 计数器。跨操作系统、浏览器环境或客户端大版本时应重新取得 profile。

## 批量快速刷新

复制并修改示例配置：

```bash
cp scripts/accounts.example.json scripts/accounts.private.json
python3 scripts/device-identity.py init-secret \
  --secret-file /secure/doubao-device-namespace.key
```

配置中的相对路径以迁移包根目录为基准：

```json
{
  "mode": "token",
  "concurrency": 4,
  "timeout_ms": 120000,
  "device_identity": {
    "mode": "derived",
    "secret_file": "/secure/doubao-device-namespace.key"
  },
  "accounts": [
    {
      "name": "account-a",
      "cdp_url": "http://127.0.0.1:9222",
      "output_dir": "runtime/accounts/account-a"
    },
    {
      "name": "account-b",
      "cdp_url": "http://127.0.0.1:9232",
      "output_dir": "runtime/accounts/account-b"
    }
  ]
}
```

执行：

```bash
python3 scripts/capture-accounts.py \
  --config scripts/accounts.private.json
```

批量工具并发连接不同 CDP 端口。每个账号的输出、Cookie、token 和 manifest 相互隔离；标准输出只包含逻辑账号名、退出码、文件数量、设备身份处理状态和错误摘要。

`device_identity.mode=derived` 使用一个私有 namespace secret 和账号 `name` 稳定派生 16 位十进制 ID。同一账号反复刷新不会变化，不同账号不会共享捕获机器的同一个 ID。批量工具会同步更新 `device-id.txt`、query 的 `device_id/tea_uuid`，以及 request body 中所有 `local_device_id`。它不会修改 Cookie、`install_id`、`device_name` 或 `device_changed`。

派生 ID 只隔离协议里的显式设备字段，不会改变 IP、User-Agent、BDMS 环境或系统指纹。每个账号仍需要独立登录 profile、runtime、workspace、适配器进程和串行队列。

`mode=token` 不重新捕获 query/template。启用派生身份时，输出目录必须已经包含完整初始化得到的 `query.txt` 和 `request-body.json`；缺失时该账号明确失败。首次部署应先使用 `mode=full`，或导入完整 runtime 后再运行批量 token 刷新。

完整批量初始化可把 `mode` 改为 `full`，并为每个账号增加：

```json
"profile_file": "/secure/current-machine/bdms-profile.json"
```

然后在超时时间内分别对每个客户端发送一条普通消息。完整模式不会自动发送聊天请求。

单账号也可以显式应用和核验：

```bash
python3 scripts/device-identity.py apply \
  --runtime-dir /secure/doubao/account-a \
  --account account-a \
  --secret-file /secure/doubao-device-namespace.key

python3 scripts/device-identity.py labs \
  --runtime-dir /secure/doubao/account-a \
  --account account-a \
  --secret-file /secure/doubao-device-namespace.key
```

namespace secret 在 Unix 上必须为 `0600`，其目录为 `0700`。不要把它放入仓库或镜像；不要随意轮换 secret 或重命名账号，否则派生 ID 会变化。

## 一百账号的部署方式

提取器假设每个账号已经有独立登录上下文，不负责自动登录。建议分层：

```text
账号清单
  -> 独立 OS 用户、VM 或已隔离客户端 profile
  -> 每个账号一个 CDP 地址
  -> capture-accounts.py 并发刷新
  -> 每个账号一个 runtime 目录
  -> 每个账号一个 adapter 进程和生成队列
```

建议每批控制在 4 至 10 个并发 CDP 捕获任务；token 模式通常很快，完整模式需要等待每个客户端的聊天请求。账号调度清单只保存逻辑账号名、CDP/adapter 端口、runtime 路径和最后验证状态，不保存 Cookie、token 或签名 URL。

## 提取后的有效性验证

不要把“文件已生成”视为登录有效。最小验证顺序：

```text
1. 文件存在且权限正确
2. adapter /health
3. POST /v1/probe
4. 低成本生图并检查 status/errors/media_urls
```

探针命令：

```bash
curl --fail --max-time 60 \
  -X POST http://127.0.0.1:8765/v1/probe \
  -H 'Content-Type: application/json' \
  -d '{}'
```

`/health` 只验证本地进程；`/v1/probe` 验证当前 Cookie/token、签名和 query 设备身份能否完成已签名上游请求。它不执行 tool-local 生图，因此仍需第 4 步确认完整生成链。

## 保存与刷新

- Unix 目录使用 `0700`，凭据文件使用 `0600`。
- Windows 应把账号 runtime ACL 限制为对应服务账号。
- `runtime/`、`accounts.private.json` 和捕获输出不得提交源码仓库或写入镜像层。
- 未启用 `device_identity` 时，快速 token 刷新只更新 `cookie.txt`、`ms-token.txt` 和 manifest；启用后会在捕获完成后同步派生 query/template/device ID，但不覆盖 profile。
- 客户端升级、设备状态变化或持续签名错误时运行完整初始化，而不是只刷新 token。
