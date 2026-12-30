# CatHarness M1 云中转与本机主机

本次只做本机回环。下列 Linux 部署步骤留待独立审计通过后执行。工作区根目录即项目目录，包含 `cloud/`、`host/`、`tests/` 与 `docs/`。M1 只有单个可信中转、单台 Windows 主机、单一用户权限。中转能看到消息明文，生产链路必须使用 HTTPS 和 WSS。

## 拓扑与边界

- 手机通过同源 HTTPS 登录。中转仅监听 `127.0.0.1:8765`，由 Caddy 或 nginx 终止 TLS，公网只需反向代理入口。主机主动连接 `wss://YOUR_DOMAIN/ws/host`，无需开放入站端口。
- 主机固定使用 `%TEMP%\catharness-m1` 下的自动生成项目，不能通过网页指定仓库、执行命令、选择校验器或提交远端。Git 使用无远端的独立基线及每轮分离的工作树，禁用传输协议和钩子。预设校验只验证目标正文非空、已变更、大小及基本格式，具体需求仍须核对。
- 中转只在内存中保存会话与在线连接，不落盘、不排队、不重播。主机在断线时继续执行，重连后同步最近 20 轮的状态。实时流仅覆盖在线时段，历史内容从脱敏尾部日志查看。
- 原始 JSONL、提示词、账本、回执和工具日志仅在主机本地保存。CLI 需要自己的模型服务连接，用户需求和必要的任务信息会送给相应模型。仅使用可交给这两个服务的测试文本。不要把正式项目、个人数据或真实密钥放进沙盒。
- 权限探针见 [1.6.4 原始结果](agy-probe-1.6.4.json)。允许项不具备排他性，拒写通配会同时挡住允许项。当前使用明确的拒写规则、禁止命令、文件范围检查、独立校验和工具错误判定。此组合无法替代操作系统账号或虚拟机隔离。生产前需审查工作目录 ACL、模型工具边界和账本可信根。

## 云端准备

示例占位域名 `YOUR_DOMAIN` 需全部替换为同一个实际域名。准备 Python 3.13、无登录权限的系统用户及组 `catharness`。只将 `cloud/` 放到 `/opt/catharness/cloud`，文件由管理员维护，服务用户只读。不要复制 Windows 虚拟环境、主机代码、账本或运行目录。

```sh
cd /opt/catharness
python3.13 -m venv .venv
.venv/bin/python -m pip install -r cloud/requirements.txt
.venv/bin/python -B -I cloud/relay_server.py --hash-password
```

在终端交互输入 12～256 字符的独立访问密码。只保存命令生成的 scrypt 散列。另用受信任的密钥管理工具生成 32 字节随机值的 URL 安全无填充编码，或在私密终端运行下列命令一次。将同一结果安全地提供给中转与主机，禁止放入 URL、命令参数、网页或代码库。

```sh
.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

管理员按 [环境模板](../cloud/.env.example) 创建 `/etc/catharness/relay.env`，设置文件所有者为 root，权限为 0600。本机调试可在 `cloud/` 下复制模板为 `cloud/.env`（已忽略，禁止入库）；配置读取顺序为系统环境变量优先于本地 `cloud/.env`。下列占位内容不可直接使用。完整散列中的美元符号按原样保留，避免用 shell 加载此文件。若修改 `PORT`，同步修改所选反向代理的上游端口。

```ini
HOST_TOKEN=CHANGE_ME_HOST_TOKEN
PASSWORD_HASH=CHANGE_ME_PASSWORD_HASH
ALLOWED_ORIGINS=https://YOUR_DOMAIN
SESSION_TTL_SECONDS=3600
PORT=8765
```

`ALLOWED_ORIGINS` 必须是精确来源，无路径、结尾斜杠或通配符。多项按英文逗号分隔。TTL 为 1～86400 秒。生产环境不要设置 `M1_LOOPBACK`。如果关键配置缺失，或 `HOST_TOKEN`、`PASSWORD_HASH`、`ALLOWED_ORIGINS` 仍含 `CHANGE_ME_` / `YOUR_` 占位符，中转会打印以 `Relay startup refused` 开头的错误并以退出码 2 拒绝启动，且不回显配置值。登录接口在 60 秒内累计五次失败后限流，一次只做一次密码派生。会话上限为 16，连接到期或注销会被关闭。重启中转会清空会话。

### systemd 和反向代理

将 [服务单元](../cloud/deploy/catharness-relay.service) 放到 `/etc/systemd/system/`。服务只运行一个进程，禁止多进程分摊内存态会话。审计通过后在 Linux 验证并启动。

```sh
systemd-analyze verify /etc/systemd/system/catharness-relay.service
systemctl daemon-reload
systemctl enable --now catharness-relay.service
systemctl status catharness-relay.service
```

选择一种代理。两个模板都默认透传 Origin、Cookie 和 X-Host-Token，并保留响应中的 Set-Cookie。禁止记录请求头、请求体或敏感查询参数。不要在边缘缓存或重写 HTML、CSS 与 JS，页面策略绑定了脚本和样式摘要。

主机连接 `/ws/host` 时使用 `X-Host-Token`。浏览器登录后访问 `/ws/client` 时由浏览器自动携带会话 Cookie `catharness`。生产环境设置 `HttpOnly`、`Secure`、`SameSite=Strict`、`Path=/` 和 `Max-Age=SESSION_TTL_SECONDS`（实际值为配置的秒数）。仅本机明文回环测试启用 `M1_LOOPBACK=1` 时省略 `Secure`。

- [Caddyfile](../cloud/deploy/Caddyfile) 中替换域名。将站点块并入现有配置，使用 `caddy validate --config /etc/caddy/Caddyfile` 后再重载服务。
- [nginx.conf.example](../cloud/deploy/nginx.conf.example) 需从 `http` 上下文包含，替换域名和证书路径，确认已有证书可用。执行 `nginx -t` 后再重载服务。示例设置 90 秒代理读写超时，与 20 秒心跳配合。

## Windows 主机

从本项目根目录打开 PowerShell。复用现有 `.venv`，新环境才需先执行 `py -3.13 -m venv .venv`。仅主机需要安装主机依赖。首次使用先完成 Codex 与 agy 各自正常的登录流程并确认 Git 可用。

```powershell
.\.venv\Scripts\python.exe -m pip install -r host\requirements.txt
codex --version
git --version
.\.venv\Scripts\python.exe -B -c "from host.sandbox import executor_binary; print(executor_binary())"
```

版本与权限策略模板见 [workers.example.json](../host/workers.example.json)。首次使用复制为 `host/workers.local.json`（已忽略），填写自己的 `YOUR_*` 值。验收使用 Codex CLI 0.180.0 和 agy 1.6.4。项目内 Windows x64 便携程序的预期位置是 `.venv\agy-1.6.4\agy.exe`。从 [WinGet 1.6.4 清单](https://github.com/microsoft/winget-pkgs/blob/master/manifests/g/Google/AntigravityCLI/1.6.4/Google.AntigravityCLI.installer.yaml) 选 x64 对应的 Google 下载地址，核对 SHA-256 及 Google LLC 数字签名。项目内副本存在时优先核对其散列及版本，缺失时才查 PATH 里的同版本程序。版本不符即拒绝执行。不要覆盖系统安装。子进程设置 `AGY_CLI_DISABLE_AUTO_UPDATE=1`。

主机支持两种互不冲突的配置方式：复制 `host/host.env.example` 为已忽略的 `host/host.env` 并替换 `CHANGE_ME_*` / `YOUR_*`，或者仅在启动进程中临时设置环境变量。`start_host.bat` 与 `bridge.py` 按“进程环境变量 > `host/host.env`”读取；`runtime.py` 按 `CATHARNESS_WORKERS_PATH` 环境变量 > `host/workers.local.json` 读取，示例模板不会被当作运行配置加载。关键配置缺失或仍为占位值时，主机打印 `Host startup refused` 并以退出码 2 拒绝启动。拉起 codex、agy 等子进程时会主动移除 `HOST_TOKEN`、`CATHARNESS_*`、`M1_*` 及其他宿主中转配置，保留正常代理环境变量。

在主机单独的 PowerShell 进程执行以下示例。输入主机随机值时关闭回显，退出后清除本进程中的配置。不要使用永久用户环境变量保存该值。

```powershell
$env:RELAY_URL = 'wss://YOUR_DOMAIN/ws/host'
$env:HOST_TOKEN = Read-Host 'Host token' -MaskInput
try {
    & .\host\start_host.bat
} finally {
    Remove-Item Env:HOST_TOKEN, Env:RELAY_URL -ErrorAction SilentlyContinue
}
```

`-MaskInput` 使用 PowerShell 7.1 或更高版本。主机仅向指定端点发送 X-Host-Token，不跟随重定向，默认校验证书。主机断线后退避上限依次为 1、2、4、8、16、32、60 秒，每次在对应上限的 80%～100% 间随机等待。稳定连接超过 40 秒后重置。重复启动同一沙盒会争用独占锁。

## 使用与恢复

1. 手机上通过 HTTPS 打开根页面并登录。顶部显示连接中、主机离线、空闲、执行中或已阻塞。新会话会产生新请求编号和独立工作区。输入纯文本变更要求即可，勿传本机路径。
2. 展开 agy 进度查看工具类型和状态。点击尾部日志读取最近 80 行可展示事件，服务上限为 100 行或 32 KiB。页面不会获取原始工具参数和标准错误。较长的机器标识可能导致整段脱敏，此时查看宿主汇总。
3. 截图需要由可信本地流程放入 `runtime-state\runs\<run_id>\artifacts\`。不自动截取桌面。刷新后仅最近已关闭的一轮可按编号预览。扫描前 32 项，最多返回 8 个有效编号。支持静态 PNG、JPG 或 WebP，输入和输出均不超过 5 MiB，最大单边 8192 像素，总计不超过 1200 万像素。图片经解码和重新编码，仍需在本地确认图中没有敏感内容。
4. 急停绑定当前轮次和代数，保留工作区。重启遇到存活孤儿会阻塞派发，不自动续跑。先核实红条中的轮次，确认后清理遗留进程。另一个操作“清理已关闭工作区”只删除已核对注册关系的指定工作树，保留日志、账本及截图。该删除不可撤销。
5. 断线时不会自动重发命令，先看历史。重复请求编号和相同正文返回原记录，正文不同则冲突。遇到账本校验失败或进程身份不明，停止新任务，保留现场供本机审查。不要手改账本或对未知 PID 执行强制结束。
6. 轮换主机值时先停主机，更新服务配置并重启中转，再用新值启动主机。离开时退出登录，关闭浏览器不等同于注销。审计前保持两端停止。

## 本机回环验收

在 Windows 上单独验证部署模板与启动脚本时，从项目根目录运行以下命令。测试使用独立临时目录、随机回环端口和临时凭据，等待一次真实心跳并请求空闲状态，退出后清理本次进程与临时文件。无需登录或调用模型 CLI。

```powershell
.\.venv\Scripts\python.exe -m pip install -r host\requirements.txt
.\.venv\Scripts\python.exe -B -X utf8 tests\test_m1_deploy_and_startup.py
```

原有 M1 核心验收单独运行。

```powershell
.\.venv\Scripts\python.exe -m pip install -r tests\requirements.txt
.\.venv\Scripts\python.exe -B -X utf8 tests\probe_agy.py
.\.venv\Scripts\python.exe -B -X utf8 tests\test_m1.py
```

可追加 `--case 1` 至 `--case 6` 单项运行。第 1、3、6 项调用真实 CLI，探针也调用真实 agy，会使用模型额度。第 3 项特意让测试主机以 73 退出，随后验证孤儿恢复。第 6 项使用临时浏览器配置，优先本机 Chrome 或 Edge，也支持 Playwright 已安装的 Chromium。测试生成随机凭据，仅监听回环随机端口。前五项使用临时 TLS 证书及单独信任上下文，不修改系统信任库。浏览器项使用仅限回环的 HTTP 和 WS。手动明文回环必须在两端显式启用 `M1_LOOPBACK=1`，仅供本机测试。

每项输出临时目录名、脱敏记录和断言结论。原始证据仅留在 `%TEMP%\m1-<编号>-*` 下，可能含本地路径和 CLI 诊断信息，禁止整目录外发。测试关闭监听器、清理本轮工作树，并保留独立审计所需的账本与日志。
