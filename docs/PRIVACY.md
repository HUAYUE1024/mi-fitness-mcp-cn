# 隐私与数据安全审计

> 本文回答一个问题：**我的健康数据到底去了哪里？**
> 结论先行：本项目是"拉取式"本地工具——数据只从小米云**下载**到你的电脑，除小米自己的服务器外**不上传到任何第三方**；无遥测、无统计、无崩溃上报；查询功能完全离线可用。

---

## 1. 数据流向总览

```
小米手环/手表 ──蓝牙──> 小米运动健康 App ──> 小米健康云（小米官方，与本项目无关）
                                              │
                                              │ ① 拉取（登录 + 分页下载，RC4 加密通道）
                                              ▼
                          ┌──────────── 本项目（你的电脑）────────────┐
                          │  SQLite（健康数据）                        │
                          │  系统 keyring（passToken / API Key 密钥）  │
                          │  config.json（无敏感信息）                 │
                          └───────────────────────────────────────────┘
                             │ ② 读取（纯本地，断网可用）
                             ├──> MCP 客户端（stdio，本机进程）
                             ├──> REST API（默认 127.0.0.1）
                             └──> Web 仪表盘（默认 127.0.0.1）
```

**唯一出网的方向是 ①：从小米云拉你自己的数据。** 没有任何"上传健康数据"的代码路径。

## 2. 全部对外网络请求清单（代码审计）

对 `src/` 全量 grep `https://` 的结果，所有外联域名均属小米：

| 端点 | 用途 | 方向 |
|---|---|---|
| `https://account.xiaomi.com/pass/serviceLogin` | passToken 换服务会话 / 账号密码登录握手 | 请求小米 |
| `https://account.xiaomi.com/pass/serviceLoginAuth2` | 账号密码登录：以密码 MD5 换取 `passToken`（密码永不落盘或写入日志） | 请求小米 |
| `https://account.xiaomi.com/longPolling/loginUrl` | 扫码登录：生成二维码会话 | 请求小米 |
| `https://hlth.io.mi.com` / `https://{region}.hlth.io.mi.com` | 健康数据分页拉取 | 请求小米 |
| `https://sts.api.io.mi.com/sts` | 仅作为扫码接口的 callback **参数**（小米校验用），本项目不请求它 | — |

扫码登录流程中由**小米动态下发**的跳转地址（`c3.account.xiaomi.com`、`c3.lp.account.xiaomi.com` 等）也全部位于 `*.xiaomi.com` 小米域名下。

**不存在**：遥测(telemetry)、统计(analytics)、Sentry/PostHog/Mixpanel 等上报 SDK、GitHub star 上报、版本检查回传、任何第三方域名。

**浏览器端与年度报告同样零外链**：Web 仪表盘不引用任何外部 CDN（图表库 `Chart.js` 已完整打包在本地 `web_assets/static/vendor/` 目录内，字体全部使用系统字体栈）；离线单文件年度健康报告与 `1080 × 1920` 纪念海报 PNG 也全部在本地完成渲染与 Canvas 绘制——打开页面与导出海报不会向任何第三方发出请求，断网也能完整使用。

密码和扫码登录复用配置中的随机设备标识。每张二维码票据独享内存 Cookie 和轮询状态，不写入本地库。

终端扫码（`setup --qr`）只在交互终端本地渲染小米返回的二维码，验证连接通过后保存为本机默认登录，不签发 API Key，不自动同步。请勿录屏、转发二维码或共享终端。

未配置静态密钥的单人本机仪表盘使用每次启动随机生成的管理口令。自动打开时口令放在 URL 片段中，前端先替换地址，再向本机提交换取 HttpOnly、SameSite=Strict 的会话 Cookie；手动解锁只在交互终端显示口令。请勿分享启动链接、口令或浏览器会话。锁定只撤销当前会话，原口令在进程重启前仍可解锁。直接登录会更新本机默认账号，未退出小米账号，也不删除原账号的本地数据。

1.0.3 的二次验证由本人在小米官方页面完成。项目只保留本次登录客户端自己的会话 Cookie，不读取浏览器 Cookie，不保留密码用于重试。Web 续接标识仅保留在页面内存，服务端绑定账号摘要、连接来源、区域和访问密钥摘要，单次使用、5 分钟过期、每进程最多 20 个。刷新页面或切换进程后可能需要重新登录。终端可用 `--no-browser` 在交互窗口手动打开验证链接；请勿录屏、转发或粘贴给 Agent。浏览器调试摘要不会保留登录请求的查询串、返回的密钥和验证链接。代理诊断只提示有无配置，不显示地址。

**最小化出站请求头**：发往小米的请求不携带脚本指纹（覆盖默认 `python-httpx/*` User-Agent 为浏览器 UA，与 Cookie 登录来源一致），请求体只含协议必需字段。可用以下命令自行复核：

```bash
grep -rnE 'https?://' --include='*.py' src/ | grep -vE '127\.0\.0\.1|\{browse_host\}|fitness\.example\.org|MI_FITNESS_PUBLIC_ORIGIN'  # 应只见 *.xiaomi.com / *.io.mi.com（security.py 中含 3 行反代配置校验正则与示例提示）
grep -rniE '^[[:space:]]*(from|import)[[:space:]]+(telemetry|analytics|sentry_sdk|posthog|mixpanel)([.,[:space:]]|$)' --include='*.py' src/  # 应无结果
```

## 3. 数据在本机的存放位置

| 数据 | 位置 | 保护 |
|---|---|---|
| 健康数据（8 类同步类型 + 日内活动明细表 `activity_samples`） | `<用户数据目录>/mi-fitness-mcp/mi_fitness.db`（SQLite v14） | 新建时权限收紧为 0600（类 Unix；Windows 依赖用户目录 ACL）；不上传。演示模式用独立的 `demo.db`，不接触真实数据 |
| 小米 passToken（setup 凭据） | 桌面端存系统 keyring（Windows DPAPI / macOS Keychain / Linux Secret Service）；无 keyring 的 Linux/Docker 通过 `MI_FITNESS_SECRET_KEY(_FILE)` 存入本地 `secrets.enc` | OS 级加密或 AES-256-GCM（Scrypt 派生，`0600` 权限，永不明文落盘） |
| API Key 对应的 passToken | 同上（桌面端系统 keyring，无头 Linux/Docker 走本地 AES-256-GCM 加密库；旧版 SQLite 明文在 Web 启动时尝试迁移，只有凭据库写入成功才清空原列；写入失败时仍需保护旧库并修复凭据库后重启） | OS 级加密或 AES-256-GCM |
| `api_keys.key`（16 位展示前缀和 SHA-256 摘要）、user_id、region、发放/使用时间 | SQLite `api_keys` 表 | v10 离线升级清理旧 Key，提交后执行 `wal_checkpoint(TRUNCATE)`；请先关闭其他连接。旧备份及其 WAL 不会被改写，泄露后应吊销重发。 |
| 配置 | `<用户配置目录>/mi-fitness-mcp/config.json` | 不含凭据 |
| 仓库内 | 无任何上述文件（`.gitignore` 排除 `.venv/ *.db .env config.json` 等） | — |

## 4. 本地暴露面与防护（v0.2.1 加固）

数据"不上传"之外，还要防**被动窃取**。本项目默认只绑 `127.0.0.1`，针对本机攻击面的防护：

| 威胁 | 场景 | 防护 |
|---|---|---|
| 恶意网页跨站读取 | 你浏览器里开着的任意网页用 JS 请求 `http://127.0.0.1:8321` 并读取响应 | API 默认只允许同源浏览器请求（包括端口），校验 Origin / Sec-Fetch-Site；显式允许的跨域请求仍需有效 Key |
| DNS 重绑定 | 攻击者域名解析到 127.0.0.1 绕过同源策略 | **Host 头白名单中间件**（统一 FastAPI 服务）：Host 非本机域名直接 403 |
| 本机其他进程或反代读取 | 同机反代可能与本机直连看起来一样 | 默认要求访问 Key。只有无静态 Key、可信单人直连环境可显式设 `MI_FITNESS_TRUST_LOOPBACK=1`（仅 `--demo` 或 `MI_FITNESS_DEMO=1` 默认开启，可设 0 关闭）；要求来源与 Host 都是回环、无代理头。反代禁止开启。 |
| 凭据落盘明文 | SQLite 被复制/同步盘上传 | 新令牌使用系统 keyring 或本机加密凭据库；旧明文 Key 转为前缀及摘要；清空旧 passToken 时开启 `secure_delete`，提交后截断 WAL。被占用时请关掉其他连接再重启，v10 仍会重试。历史备份、底层存储快照不在清理范围内 |
| 日志泄密 | 终端/日志文件留下查询参数（日期等） | `api` 命令默认关闭 uvicorn 访问日志 |
| 扫码端点滥用 | 未授权的人在服务器上登录 | 扫码、密码和 Key 管理另需 `X-Admin-Key`，未设置则关闭；要求直连回环或 HTTPS。仅在可信 TLS 终止且回源隔离时才启用 `MI_FITNESS_ADMIN_VIA_PROXY=1`。HTTP 回源还需对端列入 `MI_FITNESS_ADMIN_PROXY_IPS`，代理覆盖单个 `X-Forwarded-Proto: https`，不可让客户端直连。默认拒绝未知区域。单次勾选「代理兼容扫码」可显示无区域或只有单一未知标记（如 `dc=ak`）的二维码，随后必须验证运动健康会话和账号一致性才发放 Key。明确不匹配、冲突或不可信地址仍拒绝；不修改代理。 |
| 密码反复尝试 | 账号状态与凭据保护 | 每进程按连接 IP 与规范化账号的摘要在内存记失败时间，15 分钟 5 次，过期清理；成功清零，验证码和二次确认不计。代理头不决定来源 IP。 |

环境变量开关（见 `.env.example`）：`MI_FITNESS_ALLOWED_HOSTS`（Host 白名单，非回环绑定时 CLI 自动设置）、`MI_FITNESS_CORS_ORIGINS`（显式放开跨域来源，不支持 `*`）。

### Personal Agent 的授权范围

- `serve --agent` 默认 6 个只读工具，不载入云端令牌。1.0.3 发现工具时不打开健康库；查询连接和变更观察连接均以只读模式打开，不创建或升级数据库，不清理 WAL。全局注册会让其他项目也能调用这些查询。偏离提醒根据本地有效日及前 30 天基线计算，无推送。摘要包含时间、覆盖、最近记录日及过期标记；短文本仍含统计值。网页只在用户点击后把选中指标及可选的上期数据复制到剪贴板。发给第三方即分享这些信息。
- `--agent --allow-recent-sync` 额外授权本地宿主调用 `sync_recent`。调用时才读取默认账号凭据并复核账号、数据库与区域，访问上列小米云接口，写入本地同步数据。含当天最多 7 天，SQLite 分开记录账号成功和失败时间，跨进程成功间隔一小时，失败冷却 60 秒。超限时遵守 `retry_after_seconds`；单次调用最多阻塞等待 300 秒，更长的上游 `Retry-After` 冷却截止时间会在当前进程内保持并由 `sync_recent` 持久化写入 SQLite 跨重启生效（上限 30 天并标注 `retry_after_truncated=true`），不含口令。工具不返回令牌、账号或云端错误正文，不修改登录设置。该选项并非每次弹窗确认；只向可信客户端开放。

## 5. 如何自行验证

1. **断网测试**：拔网线后所有查询端点、`/api/export`、Web 仪表盘图表照常工作（同步/扫码会失败，属预期）——证明查询链路纯本地。
2. **抓包**：`netstat`/Wireshark 观察进程外联，目标应只有 `*.xiaomi.com` / `*.io.mi.com`。
3. **代码审计**：第 2 节的两条 grep 命令；全部网络代码集中在 `adapters/mi_fitness_cloud.py`、`auth/password_login.py`、`auth/qr_login.py`、`auth/terminal_qr.py` 与 `api/_auth.py`（扫码）。
4. **仓库审计**：`git ls-files | grep -iE "\.db|\.sqlite|config\.json|\.env$"` 应无结果。

## 6. 明确不做的事

- ❌ 不上传、不转发、不备份健康数据到任何第三方服务
- ❌ 不内置任何遥测、统计、崩溃上报
- ❌ 不在代码仓库或文档中存放任何凭据
- ❌ 不写入小米账号（全协议只读；唯一"写"是登录换 token，属认证必需）

## 7. 边界说明（与本项目无关的上传）

- 手环 → 小米云的上传由**小米官方 App**完成，这是设备生态本身的行为；本项目只读取。介意者请在小米 App 内管理同步策略。
- 你若把 SQLite 文件自行放进网盘/同步盘，属于你自己的操作，请自行加密。
