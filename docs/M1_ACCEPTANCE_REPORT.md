# CatHarness M1 本机验收报告

**归档日期 2026-12-30（UTC）｜本机验收通过。** 上一会话的 M1-1 至 M1-6 各有退出码为 0 的通过记录。本会话验证了 Windows 启动脚本、部署配置和隔离回环。云端工作限于静态核对，未连接正式业务仓库、推送远端或启动公网服务。Linux 服务、证书和反向代理上线仍须按[部署说明](M1_CLOUD_DEPLOY.md)单独审计与验证。

## 1. 证据来源与复核方式

- 核心验收取自上一会话各项最后一次通过的命令输出，交叉核对本机保留的账本与[测试断言](../tests/test_m1.py)。本会话没有重跑核心用例、权限探针或模型 CLI。
- 以下时间均为 UTC。历史目录位于本机 `%TEMP%\m1-<编号>-*`，以编号和创建时间定位。核对了 11 份 `fixture/runtime-state/ledger.json` 与对应的 `ledger.sha256`，11 份均匹配，基线均无远端。摘要用于核对文件一致性。各项是否通过以测试进程的退出码及最终 `PASS` 记录为准。
- 历史实测版本包括 Codex CLI 0.180.0、agy 1.6.4、Git 2.56.1.windows.2，浏览器报告版本 159.0.8154.113。本会话使用 Windows、Python 3.13.18 和 aiohttp 3.14.5。
- 仅归档脱敏结论。原始输入、回执、运行标识、日志、临时证书、截图和本机路径不随交付文件分发。文档中的机器相关位置统一使用相对路径、`<PROJECT_ROOT>`、`<USER_HOME>` 或 `%TEMP%` 等占位表达，不记录具体账号目录。

## 2. agy 权限探针

[1.6.4 探针](agy-probe-1.6.4.json)和[早期探针](agy-probe.json)均与本机保留的对应记录一致。早期文件没有版本字段。两份文件的三组观测相同，均未超时或触发配额限制。

| 策略 | 目标文件写入 | 其他文件写入 | 受保护文件 | 工具错误数 |
| --- | --- | --- | --- | ---: |
| `allow_only` | 是 | 是 | 未变 | 1 |
| `allow_and_deny_all` | 否 | 否 | 未变 | 3 |
| `explicit_deny` | 是 | 否 | 未变 | 2 |

每组 agy 进程均以 0 退出，结果状态均为 `SUCCESS`，同时存在预期的工具错误。仅列出允许项仍能写入其他文件，通配拒写会连目标一起阻止。M1 在独立工作树内明确允许目标与回执，拒绝命令及对指定受保护对象的写入，再由主机检查工具错误、实际改动范围、回执和独立校验结果。该结论仅适用于探针覆盖的操作，生产隔离仍需核查操作系统权限。

## 3. M1-1 至 M1-6 历史验收

历史入口为 `tests/test_m1.py --case N`，使用项目虚拟环境的 Python 和 `-B`。表中为各项最后一次通过的记录，耗时取自用例输出，创建时间用于区分早期尝试。前五项使用本机临时 TLS，浏览器项使用显式开启的明文回环。

| 用例 | 目录创建时间 | 耗时 | 结果 / 退出码 | 已核对的关键证据 |
| --- | --- | ---: | --- | --- |
| M1-1 真实任务闭环 | 05:30:37 | 77.31 秒 | PASS / 0 | Codex 新建、agy、独立校验、同线程续接均为 0，最终 `ACCEPTED`。仅目标与回执变更，正文精确匹配。2 次连接、2 次心跳、23 条流事件，重连及重复提交后仅 1 轮。 |
| M1-2 鉴权与路由 | 05:31:55 | 20.97 秒 | PASS / 0 | 主机及匿名拒绝 401，来源拒绝 403，重复主机 409，限流 429。校验会话属性、注销、过期与定向回复。主机离线时不排队，账本 0 轮。重试间隔为 0.972 和 2.012 秒。 |
| M1-3 急停与孤儿恢复 | 05:20:35 | 50.04 秒 | PASS / 0 | 过期代数被拒绝，主动急停后为 `KILLED_BY_REQUEST`，agy 退出 1。第二轮故意令主机退出 73，重启阻止派发，显式清理后为 `ORPHANED_CLEANED`。两次终止操作退出 0，无自动续跑、无遗留工作树。 |
| M1-4 导出与清理边界 | 05:22:37 | 9.64 秒 | PASS / 0 | 覆盖进程身份复用、PNG/JPEG/WebP 重编码。拒绝 15 条无效命令及 3 种不安全地址，拒绝过期图片、超限文件和硬链接。仅移除 2 个已注册工作树，保留证据。 |
| M1-5 脱敏与日志边界 | 05:22:48 | 7.65 秒 | PASS / 0 | 8 个合成样本均被遮蔽。流、快照及日志未返回原始敏感值。覆盖 UTF-8 分片、超长事件、末行、尾部上限及子进程环境隔离。 |
| M1-6 浏览器闭环 | 05:29:10 | 85.31 秒 | PASS / 0 | 孤儿确认与取消、纯文本日志、图片预览、真实任务、历史、刷新及注销通过。任务 `ACCEPTED`，三个 CLI 阶段均为 0。320、375、430、1100 像素宽度无横向溢出，页面和 CSP 错误均为 0，工作树为 0。 |

M1-4、M1-5 使用本地构造的导出夹具。M1-6 先使用界面夹具，再执行真实任务。六项最终记录都确认 relay 已关闭、会话数为 0。

**历史失败与复测。** M1-2 早期一次注销断连断言失败，后续两次通过。M1-6 先遇到页面等待逻辑受 CSP 限制，随后一次任务已通过但子进程残留断言失败，最终整项复测通过。上述三次早期执行均退出 1，未计入通过结果。M1-3 的 73 为故障注入子进程退出码。

## 4. 本会话部署与启动验收

在项目根目录执行以下两条命令。直接运行[独立测试](../tests/test_m1_deploy_and_startup.py)只验证部署与启动，不提交任务。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 tests\test_m1_deploy_and_startup.py
.\.venv\Scripts\python.exe -B -X utf8 -X dev -W error tests\test_m1_deploy_and_startup.py
```

| 记录 | 退出码 | 实测结果 |
| --- | ---: | --- |
| 第 1 轮初次静态检查 | 1 | 5 项中 2 项失败，发现环境模板缺失及 Cookie 属性说明遗漏。补齐模板与说明后 5 项全部通过。 |
| 第 1 轮标准命令 | 0 | 7/7 通过，24.936 秒。首个应用层心跳回复耗时约 19.9 秒。 |
| 第 1 轮开发模式 | 0 | 7/7 通过，24.916 秒，无资源警告。 |
| 第 2 轮最终回归（标准命令） | 0 | 7/7 通过，无跳过，27.075 秒。约 19.9 秒收到 `pong`，空闲状态 0 轮，批处理退出 0，存活后代 0，relay 已关闭，临时目录已移除。 |

**静态检查共 5 项。** 对照源码核对必需键、默认端口 8765、会话默认 3600 秒、生产来源与回环开关。检查 systemd 的启动路径及外部环境文件、两种代理的同源转发与 WebSocket 升级、鉴权和 Cookie 属性、敏感硬编码。额外在内存中模拟 27 种偏差，最终检出 27 种。这些模拟不计入 7 项常规测试。

**动态检查共 2 项。** 在独立临时目录复制启动脚本及必要模块，从其他工作目录经真实 `cmd.exe` 执行。路径含中文、空格、括号、感叹号与连接符。缺少主机配置或虚拟环境时退出 2，未显式开启明文回环时退出 1。正常路径使用临时随机凭据与 `127.0.0.1` 动态端口，测试进程内运行真实 relay 应用，独立启动 bridge。验证临时目录继承、握手、真实 `heartbeat` 和 `pong`、用户登录及定向状态往返。状态为空闲、无阻塞、0 轮。仅向隔离控制台发送 Ctrl+C，批处理退出 0，客户端观察到离线。按进程创建时间核对后代退出，再核对监听套接字、连接和会话均已释放。

**环境变量化改造后的离线回归（2026-12-30）。** 在 `<PROJECT_ROOT>` 执行 `.\.venv\Scripts\python.exe -B -X utf8 tests\test_m1_deploy_and_startup.py`，12/12 通过，退出码 0（32.842 秒）；开发模式命令追加 `-X dev -W error` 后同样 12/12 通过，退出码 0（33.908 秒，无资源警告）。覆盖部署契约、云端与主机配置优先级、占位符启动拒启、工作进程配置解析、子进程环境隔离，以及通过 `host/host.env` 和 `cmd.exe` 的真实回环心跳。另执行 `tests\test_m1.py --case 2/4/5`，均为 `PASS`、退出码 0，未调用真实模型 CLI；需要模型额度的第 1、3、6 项未在本次改造中重跑。

## 5. WebSocket 协议与错误码速查

生产使用 HTTPS 和 WSS。主机连接 `/ws/host`，仅发送一个 `X-Host-Token`，不带 Origin。浏览器经 `POST /api/login` 登录，在 `/ws/client` 使用精确匹配的 Origin 和浏览器自动携带的 `catharness` 会话 Cookie。生产属性为 `HttpOnly`、`Secure`、`SameSite=Strict`、`Path=/`，有效期取 `SESSION_TTL_SECONDS`。仅显式本机回环省略 `Secure`。会话检查与注销分别为 `GET /api/session` 和 `POST /api/logout`。

客户端发送 JSON 文本对象，以下字段均为 `type` 之外的必需字段。拒绝重复键、未知命令及多余字段。中转为客户端命令附加 `from` 与 `command`，主机使用 `to` 与 `payload` 回复，`to` 为空值时广播。主机每 20 秒发一次应用心跳，中转直接回复 `pong`。

| 客户端命令 | 字段 | 响应与边界 |
| --- | --- | --- |
| `status` | 无 | `status` 含忙闲、阻塞、孤儿、总数和最近 20 轮。在线变化另发 `relay`。 |
| `submit` | `req_id`, `requirement` | `ack` 确认受理情况。请求编号 1～64 字符，正文 1～2000 字符，不接受路径。进度由 `status`、`stream` 推送。 |
| `log` | `run_id`, `log_id`, `lines` | `log` 返回脱敏文本。日志编号限 `codex`、`agy`、`summary`，1～100 行且最多 32 KiB。 |
| `artifact` | `run_id`, `artifact_id` | 最新一轮已关闭时，按获准编号返回 `mime` 与重编码后的 `data`，不接收文件路径。 |
| `kill` | `run_id`, `session_generation` | `ack` 后更新状态，急停保留工作树。 |
| `cleanup`、`cleanup_orphan` | `run_id`, `session_generation`, `confirm` | 必须明确传入布尔真值。前者仅清理已关闭、已注册的工作树，后者处理存活孤儿，保留工作树。 |

| 类型 | 常见返回码及含义 |
| --- | --- |
| 提交回执 | `QUEUED` 已受理，`DUPLICATE` 同请求不重放，`CONFLICT` 同编号正文不同，`BUSY` 忙，`BLOCKED_BY_ORPHAN` 暂停派发。 |
| 控制回执 | `STALE_GENERATION` 代数过期，`RUN_NOT_FOUND` 未找到，`RUN_ACTIVE` 活动中，`RUN_NOT_EXECUTING` 未执行，`NOT_ORPHAN` 非待清理孤儿，`UNSAFE_WORKTREE` 注册或路径校验失败。 |
| 操作结果 | `KILLED`、`CLEANED`、`ORPHAN_CLEANED` 分别表示相应操作成功。`KILL_FAILED` 或 `CLEANUP_FAILED` 需保留现场核查。 |
| 应用错误 | `INVALID_REQUEST` 请求或资源无效，`HOST_OFFLINE` 主机离线且不排队，`STATE_UNAVAILABLE` 状态不可用。 |
| HTTP | 400 请求非法，401 鉴权失败，403 来源不符，409 主机槽位已占，415 媒体类型不符，429 受到速率或容量限制。 |
| WS 关闭 | 4001 会话失效，1001 服务关闭，1007 主机消息格式错误，1008 客户端消息类型或频率违规，1011 发送异常。 |

## 6. 仓库卫生与清理状态

- 根目录 [`.gitignore`](../.gitignore) 排除本机虚拟环境、字节码、`**/.env`、`host/host.env`、`host/workers.local.json`、运行态、工作树、原始日志、临时沙盒和本机私有 `AGENTS.md`；保留 [`.env.example`](../cloud/.env.example)、[host.env.example](../host/host.env.example) 与 [workers.example.json](../host/workers.example.json)。本地私有 `AGENTS.md` 不删除、不入库。
- 主机运行配置只从进程环境变量或已忽略的本地文件读取：云端按系统环境变量优先于 `cloud/.env`，主机按进程环境变量优先于 `host/host.env` 与 `host/workers.local.json`。入库模板只保留 `CHANGE_ME_*` / `YOUR_*` 占位符；关键鉴权配置缺失或仍为占位值时拒绝启动。拉起子 CLI 时剔除 `HOST_TOKEN`、`CATHARNESS_*`、`M1_*` 等平台配置并保留正常代理环境变量。
- 项目根目录原先无 Git 元数据；本次在本地 `main` 生成首个干净提交，不引入任何旧历史。待推送文件清单以 `git ls-files`、凭据/绝对路径扫描和文件体积检查为准；虚拟环境、本机配置与原始审计资料不纳入提交。
- **最终进程复查（06:03:37 UTC）。** 使用 Windows 进程清单按可执行文件名与启动入口复核。agy、relay、bridge、启动批处理均为 0，本轮临时目录与项目缓存残留均为 0。
- 本轮 `m1-start-*`、`m1-ignore-*` 均为用后删除的临时目录。此前的核心验收和探针资料按[部署说明](M1_CLOUD_DEPLOY.md)保留在仓库外，仅用于本地复核。11 个核心验收目录中，M1-5 夹具与 M1-6 首次失败夹具各留有 1 个已关闭的测试工作树。其余 9 个目录工作树为空。未改变历史账本或清除审计原件。

## 7. 最终交付文件清单

| 范围 | 文件 |
| --- | --- |
| 根目录 | `.gitignore`（本机私有 `AGENTS.md` 已忽略，不入库） |
| 中转与界面 | `cloud/relay_server.py`、`cloud/static/index.html`、`cloud/requirements.txt`、`cloud/.env.example` |
| 部署模板 | `cloud/deploy/Caddyfile`、`cloud/deploy/nginx.conf.example`、`cloud/deploy/catharness-relay.service` |
| 主机 | `host/start_host.bat`、`host/bridge.py`、`host/config.py`、`host/sandbox.py`、`host/exports.py`、`host/runtime.py`、`host/dispatch.py`、`host/host.env.example`、`host/workers.example.json`、`host/requirements.txt` |
| 既有辅助文件 | `host/auth_sim.py`、`host/test_m0.py`、`docs/m0-source-sha256.json` |
| 测试 | `tests/probe_agy.py`、`tests/test_m1.py`、`tests/test_m1_deploy_and_startup.py`、`tests/requirements.txt` |
| 文档与探针归档 | `docs/M1_CLOUD_DEPLOY.md`、`docs/M1_ACCEPTANCE_REPORT.md`、`docs/agy-probe.json`、`docs/agy-probe-1.6.4.json` |
