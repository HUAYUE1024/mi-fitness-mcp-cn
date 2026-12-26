<p align="center">
  <img src="docs/images/logo.svg" alt="Mi Fitness MCP Logo" width="84" height="84">
</p>

<h1 align="center">Mi Fitness MCP</h1>

<p align="center">
  <strong>把小米手环 / 手表的健康数据留在自己电脑里，用自然语言问 AI，或在本地仪表盘随时查看与导出。</strong><br>
  中文文档 · <a href="README.en.md">English Documentation</a>
</p>

<p align="center">
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml"><img src="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/mi-fitness-mcp/"><img src="https://img.shields.io/badge/PyPI-mi--fitness--mcp-blue.svg" alt="PyPI"></a>
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/pkgs/container/mi-fitness-mcp-cn"><img src="https://img.shields.io/badge/Docker-GHCR-2496ED.svg" alt="Docker"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
  <a href="https://pypi.org/project/mi-fitness-mcp/"><img src="https://img.shields.io/pypi/v/mi-fitness-mcp?color=orange&label=version" alt="PyPI Version"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT License"></a>
</p>

<p align="center">
  <img src="docs/images/demo.gif" alt="Mi Fitness 本地 Web 仪表盘动态演示" width="820">
</p>

> **项目定位**：由 [@HUAYUE1024](https://github.com/HUAYUE1024) 持续独立演进的本地优先健康数据中枢（早期源自上游 [kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp)，现已完整重写存储层、健康分析引擎、单栈 FastAPI 仪表盘、加密凭据库与 MCP SDK v2 服务端）。支持中国大陆（`cn`）及海外全区域。

---

**[v1.0.11](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.0.11) · SQLite v12** — [终端扫码](#在终端扫码) · [更新与迁移](CHANGELOG.md) · [登录与同步](#接入你自己的小米账号) · [个人 Agent](#personal-agentdotmusegrok-bot--gorkbot) · [区间报告](#区间报告与-personal-agent)

**30 秒 demo（在本源码目录）**：`uv run --locked --extra all mi-fitness-mcp dashboard --demo`。仅使用合成数据，首次安装依赖需要网络。想直接看晨报：`uv run --locked mi-fitness-mcp brief --demo --morning`。

### 升级到 1.0.11

从 1.0.10 升级：`uv tool install --force "mi-fitness-mcp[all]==1.0.11"`，重启 MCP 和仪表盘并刷新页面。新增 Pillow 自动安装，SQLite v12 不变，不必重新同步。主睡眠、全天睡眠周/月趋势默认按有效日取均值；需要时长合计请选「合计」或传 `aggregation="sum"`。

**已装 `keyrings.alt` 的用户**：Web、终端扫码、MCP 和非交互简报避开可能要求输入密码的文件后端。请保留原配置和凭据库，按下文配置非交互系统凭据库或固定的加密库主密钥；旧凭据不会自动搬迁。通过域名扫码遇到 `403 Origin not allowed` 时，请按下方[反代配置示例](#域名访问扫码报-403-怎么办)检查协议、域名和端口；升级不会替你改写代理配置。

**当前接入与权限策略（1.0.11）**：未解锁浏览器扫码/密码登录默认严格签发只读 Key（`["read"]`），勾选 `#qr-grant-sync`（`grant_sync=true`）才签发 `["read", "sync"]`；本机已解锁会话继续 `issue_key=false`。无头模式须同时配置访问密钥（`MI_FITNESS_API_KEY` 或已签发 `X-API-Key`）与 `MI_FITNESS_ADMIN_KEY`（仅设后者不能访问管理/扫码接口）。库对象默认 `region="ru"` 兼容策略不变，CLI/Web 扫码默认 `"cn"`。已在 Windows 终端验证手机扫码和运动健康连接；长期令牌轮换、其他地区及系统凭据库仍需分别验证。

### 从 1.0.4.5 及更早版本升级（SQLite v12，含 1.0.5 的 API Key 权限变更）

- **⚠️ 破坏性变更（既有 API Key 迁为只读）**：SQLite 由 `v11` 升至 **`v12`**，为 `api_keys` 新增 `scopes`、`expires_at`、`rate_limit_rpm` 列。所有升级前已存在的未吊销 Key **自动默认为只读 `["read"]`**，调用 `POST /api/sync` 或 `GET /api/sync/{id}` 会立即返回 HTTP `403`（扫码登录同样仅签发只读 Key）。需外部触发同步请吊销旧 Key 后重新签发含 `["read", "sync"]` 的 Key。
- **停服备份与回退**：升级前请停服并保存完整数据库快照（含未合并 WAL）、配置与凭据库。`v1.0.4` / `v1.0.4.5`（SQLite v11）会拒绝读取或写入 `v12` 数据库（含只读 `serve --agent`），回退必须恢复升级前完整快照；`mi-fitness-mcp database check/backup/restore` 现支持 `v7–v12`。
- **关键加固**：混合时区睡眠去重与 `±2d` 窗口不变性修复；`passToken` 轮换 CAS 持久化及故障可见性；`POST /api/auth/keys/from-session` 已登录态直接签发受限外部 Key；`/static/v/<hash>/` 防混用静态资源（旧哈希返回 `410`，自动刷新一次）；裸安装执行 `dashboard` 友好提示安装 `[web]` 或 `[all]`。
- **Issue #9 与未验证事项**：报告者已于 `2026-12-23` 确认 `v1.0.4.5` 恢复短睡眠显示并匹配手环总时长（[Issue #9](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/9) 已关闭）；真实小米云端长期 `passToken` 轮换周期与全机型 App 口径仍待持续观察。

**排查睡眠缺失（只读脱敏诊断）：** `mi-fitness-mcp doctor --diagnose sleep --days 14 --json`（可加 `--offline` 离线仅查本地库，不触碰凭据库）。

**今天按哪个时区？（配置与迁移说明）** 报表使用 `MI_FITNESS_TIMEZONE`，其次是 `config.json` 的 `timezone`，默认 `UTC`（Compose 默认 `Asia/Shanghai`）。请显式设置为 IANA 时区名称（例如 `Asia/Shanghai`）后重启；演示模式忽略真实配置，用环境变量或 `UTC`。访问 `/api/status?deep=false` 查看 `today` 和 `timezone`。切换时区会改变相对日期、日界和新鲜度，**不会**猜测旧版无时区记录的原始时区，也不会重写或重分桶历史记录；若库内混有旧版无时区与新版带时区睡眠记录，聚合器会保守去重并标记 `mixed_timezone_detected` / `overlap_uncertain`，建议按需重新同步对应日期。

## 零配置体验（不需要小米账号）

用合成演示数据立刻打开本地 Web 仪表盘，不联网、不写真实库：

**方式 1：uvx 运行 PyPI 发行版**

```bash
uvx --from "mi-fitness-mcp[all]" mi-fitness-mcp dashboard --demo
```

**方式 2：一行 Docker（Self-hosted 首选）**

```bash
# 先设置环境变量 MI_FITNESS_API_KEY，在接入页填入同一访问密钥
docker run --rm -p 127.0.0.1:8321:8321 -e MI_FITNESS_API_KEY -e MI_FITNESS_DEMO=1 ghcr.io/huayue1024/mi-fitness-mcp-cn:latest
```

浏览器访问 **http://127.0.0.1:8321** 即可浏览总览、趋势、睡眠分期与健康洞察。

---

## 你能直接问 AI 什么？

接入 Claude Desktop、Cursor 或任何 MCP 客户端后，直接用中文（或英文）提问：

- **「我今天状态怎么样？昨晚睡得好吗？」** → 汇总当日步数、昨晚睡眠时长与深/浅/REM 占比、静息心率、血氧、压力和近 7 天均值
- **「帮我写这周的健康周报，和上周对比有哪些变化？」** → 自动按等长周期对比步数、睡眠、静息心率、运动量与体重变化
- **「我最近一个月入睡规律吗？哪几天睡得不到 6 小时？」** → 统计平均入睡/起床时间、作息波动（分钟）与短睡眠夜数
- **「这半年的静息心率和睡眠时长趋势怎么走？」** → 按日 / 周 / 月输出 16 项健康指标的时间序列
- **「这个月哪几天没数据？」** → 找出缺失日期，区分真实 0 和未记录，不凭缺口猜原因
- **「我历史步数最高是哪天？连续达标 8000 步最长几天？」** → 汇总个人纪录与连续达标天数

---

## 数据永远属于你（不惧云端接口变动）

小米云端接口属非官方私有协议，随时可能调整。本项目从设计之初就围绕**「本地留存 + 随时逃生」**构建：

1. **本地 SQLite 永久落盘，断网可用**：同步下来的全部 8 类健康数据（步数、逐分钟心率、睡眠分期、运动、体重体成分、血氧、压力、异常心跳）保存在你本机的 `mi_fitness.db`。哪怕小米未来改版导致云端拉取暂时失效，所有历史数据的 **MCP 问答、仪表盘图表、命令行分析和 REST API 全部离线照常工作**。
2. **大文件流式一键导出（CSV / JSON）**：随时把任意时间范围（含全年 50 万+ 逐分钟心率）导出为标准 CSV（带 UTF-8 BOM，Excel 直接打开不乱码）或 JSON，零锁定：
   ```bash
   mi-fitness-mcp export --type heart_rate --start-date 2026-01-01 -o heart_rate.csv
   mi-fitness-mcp export --type sleep --format json -o sleep.json
   ```
   也可在仪表盘「数据」页直接流式落盘导出，浏览器不卡顿、内存不暴涨。
3. **社区接口变更快速响应**：若遇到某个区域登录或接口异常，可通过 [小米接口变更模板](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/new?template=api_change.yml) 提交脱敏信息。

---

## 接入你自己的小米账号

### 第一步：安装

```bash
# 方式 A：pipx / uv tool 全局安装（推荐）
uv tool install "mi-fitness-mcp[all]"

# 方式 B：pip 安装
pip install "mi-fitness-mcp[all]"

# 方式 C：源码开发安装
git clone https://github.com/HUAYUE1024/mi-fitness-mcp-cn.git
cd mi-fitness-mcp-cn && pip install -e ".[all]"
```

> 仅使用 MCP + 命令行可省去 `[all]`：`uv tool install mi-fitness-mcp`。要求 Python ≥ 3.11。

### 第二步：选择一种登录方式

#### 在终端扫码

从 1.0.11 起支持 [#16](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/16) 的交互向导，无需打开 Web、管理员 Key 或第三方二维码网站。源码版在仓库内给命令加上 `uv run --locked` 前缀。

```bash
mi-fitness-mcp --version             # 确认当前终端运行的是 1.0.11 或更高版本
mi-fitness-mcp setup                 # 回车选扫码，2 选密码，3 输入已有凭据
mi-fitness-mcp setup --qr --region cn # 或直接扫码；cn 为默认值
```

1. 在自己的 UTF-8、ANSI 交互终端执行（SSH 请分配 TTY，例如 `ssh -t`）。无桌面服务器先配置 `MI_FITNESS_SECRET_KEY_FILE`，见[凭据库设置](#域名访问扫码报-403-怎么办)。已有主密钥不要重新生成。
2. 手机打开「设置 → 小米账号」扫一扫，核对后在手机确认。二维码直接从小米下载，Pillow 仅在扫码时加载，在内存中转换为终端字符。勿分享终端、录屏或转发二维码。重定向、管道和 `TERM=dumb` 不显示二维码。窗口过小时请按提示放大；图案变形时请使用等宽字体、关闭全角字符宽度或改用 Web。
3. 每次只申请一张票；等待时按 Ctrl+C 取消，过期后重跑。扫码确认后，还要验证运动健康会话和账号一致，再保存最新凭据并**替换本机默认登录**。不会发放 API Key，不会自动同步；原数据库保留。取消、过期或验证失败不会替换原登录。保存成功后请重启已有 MCP 进程。
4. `--region` 不是切换出口的开关。仅遇到**无法确认区域**时，核对代理后可加 `--allow-unconfirmed-region` 重试；明确不匹配或冲突仍会被拒绝。验证连通不代表该区域一定有数据。

**单人本机默认免手动配 Key：直接运行 `mi-fitness-mcp dashboard`。** 未设访问和管理密钥时，默认回环启动会自动打开并解锁浏览器。手动访问首页不会获得权限；用 `dashboard --no-browser` 时，在「接入」输入本次交互终端显示的口令。口令具有本机管理权限，不要转发。锁定或重启使会话失效，最长 24 小时。重定向输出不打印口令。设置任一静态密钥、`MI_FITNESS_ADMIN_VIA_PROXY=1` 或 `MI_FITNESS_DASHBOARD_NO_SESSION=1` 会关闭此入口；无头服务、反代和 Docker 请按下面的密钥方案配置。

> **反向代理端口隔离提示**：若将本服务部署在反向代理后方，请将服务绑定在仅反代可达的独立回环端口或容器内网端口，避免直连与反代请求共用同一受信来源 IP；**不要**在反代场景开启 `MI_FITNESS_TRUST_LOOPBACK=1`。外部脚本 API Key 现默认只读（`["read"]`），仅显式传入 `scopes: ["read", "sync"]` 才允许触发同步。

**状态查询与限流**：`GET /api/status` 默认 `deep=false`，`connected` 只反映本地会话状态，未连接不代表凭据失效。需要主动检查云端时使用 `?deep=true`；数据库签发的 Key 必须包含 `sync` 权限，否则返回 403。只读 Agent 轮询请保留默认值。

`rate_limit_rpm` 按 Key、按进程统计最近 60 秒的请求，重启清零。N 个 worker 或副本的总额度可能达到 N 倍。要严格限制总量，请使用单进程，或在所有入口共用的网关按 Key 统一限流。

> **远程接入能力边界**：当前端口 `8321` 提供 Web 仪表盘与 REST API，**暂不提供 Streamable HTTP MCP 端点**；MCP 客户端当前仅支持本地 stdio 模式（`mi-fitness-mcp serve`）。

**静态密钥模式：本地 Web 访问也需要密钥。** 启动前配置 `MI_FITNESS_API_KEY`，在「接入 → 此浏览器」输入相同的访问密钥。扫码、密码登录、Key 管理另需 `MI_FITNESS_ADMIN_KEY`，两者用不同的强随机值。CLI 登录不走 Web 门禁。PowerShell 7 示例：

```powershell
$env:MI_FITNESS_API_KEY = Read-Host '输入访问密钥' -MaskInput
$env:MI_FITNESS_ADMIN_KEY = Read-Host '输入独立管理密钥' -MaskInput
mi-fitness-mcp dashboard
```

非回环监听（含 Docker）启动必须设 `MI_FITNESS_API_KEY`。数据 API、文档与 OpenAPI 也可用有效的已签发 Key（`X-API-Key`）。仅在**无代理、单人本机**、未配置静态 Key 时，可显式设 `MI_FITNESS_TRUST_LOOPBACK=1` 允许无头直连；`--demo` 与 `MI_FITNESS_DEMO=1` 默认仅对演示应用启用此例外，显式 `MI_FITNESS_TRUST_LOOPBACK=0` 可关闭。要求连接来源和 Host 均为回环，且没有 Forwarded、X-Forwarded-*、Via、X-Real-IP、CF-Connecting-IP、True-Client-IP。无头同机反代与直连可能无法区分，反代切勿开启该选项。

管理还要求 `X-Admin-Key` 及直连回环或应用实际收到 HTTPS；HTTP 回源的受控例外见下方 Docker 章节。Web 密码登录按实际连接 IP × 账号摘要、每进程 15 分钟最多 5 次失败（429 带 Retry-After）；成功清零，验证码与二次确认不计。代理后的用户共享代理来源 IP，转发头不会改变限流身份。

| 场景 | 从这里开始 |
| --- | --- |
| 在自己电脑上使用 | 按上方示例配置 `MI_FITNESS_API_KEY` 与 `MI_FITNESS_ADMIN_KEY` 后运行 `mi-fitness-mcp dashboard`，在[接入页](http://127.0.0.1:8321/#access)先填入密钥再选「扫码登录」或「账号密码登录」 |
| 终端使用、需要指定默认账号 | 运行 `mi-fitness-mcp login --region cn`，按提示输入小米账号和密码 |
| 已有自己的 `userId` 和 `passToken` | 运行 `mi-fitness-mcp setup`，选择「已有 user_id 和 passToken」后按提示输入 |

**账号密码登录**支持手机号、邮箱或小米 ID。Web 端请在自己的本机服务输入，CLI 在交互终端隐藏密码输入。项目用密码向小米换取登录凭据，不把密码写入配置或应用日志。凭据保存在系统密钥环或配置好的加密凭据库。选择运动健康账号实际使用的区域（`cn/de/i2/ru/sg/us`），不确定时先查 App 的区域设置。

- 扫码请打开手机「设置 → 小米账号」。选的是账号区域，不是代理出口。服务端会联合检查票据 `dc`、链接参数和域名（`sgp→sg`、`in→i2`）。遇到 `dc=ak` 等无法确认区域的票据，默认返回 409。
- **代理兼容扫码（1.0.3）**：保留现有代理，在「接入」勾选「代理兼容扫码」再扫码。仅当票据缺少区域或含单一未识别标记时允许继续，返回 `region_verified=false`；扫码后核验运动健康会话及账号一致性，通过才签发 Key，不把未知区域当成中国区。明确不匹配、相互冲突或不受信任的链接仍被拒绝。REST 管理客户端可为单次请求指定 `POST /api/auth/qr/start?region=cn&allow_unconfirmed_region=true`。会话验证不查询健康记录，也不保证所选区有数据。
- 包含 [HTTPX SOCKS 支持](https://www.python-httpx.org/advanced/proxies/)。代理配置有误不会自动直连。检查 `ALL_PROXY`、`HTTPS_PROXY` 和 `NO_PROXY` 中的 IPv6 写法后重启。`mi-fitness-mcp doctor` 先检查代理；已配置真实账号时还会执行连接诊断。
- **二次验证（1.0.3）**：交互终端或 Web 表单会尝试打开已校验的小米官方页面。请本人确认，再回到原终端或原表单重新输入密码一次。页面显示 `OK` 不是连接成功。Web 若拦截弹窗请点「打开小米官方验证页」；同一进程、同一账号和区域的续接限一次、5 分钟内有效。终端可用 `login --no-browser` 手动打开链接。若仍要求验证，停止重试，检查手机确认结果与网络出口。图形验证码需改用扫码。不要把密码、验证码、验证链接、`passToken` 或 Key 交给 Agent。
- **扫码区域异常**：看服务端而非浏览器所在设备的代理、系统 VPN 及分流规则。检测到代理不代表请求一定经过它。请自行核对与账号区域是否一致；项目不会自动改代理、切到直连，或把未知票据当成中国区。长轮询无结果会等待，代理和 HTTP 错误会明确报错。
- **main 源码的直接登录会替换本机默认账号。** 在已解锁的本机仪表盘扫码或密码登录，或在「接入」用已有凭据直接登录，不额外签发 Key。已有 MCP 进程仍使用原账号，需重启；切换后请先核对账号，再同步。已签发的个人 Key 始终绑定原账号；在密钥模式下切换默认账号请用静态访问密钥和管理密钥。
- **v1.0.3 及签发 Key 模式：** Web 登录成功后签发当前账号的 Key。首次交互登录会尝试配置尚未设置的本机默认账号，已有默认账号不会被替换。CLI 和 stdio 读默认账号；要切换它，用 `login` 重新登录，确认账号后重启 MCP 进程。浏览器换 Key 不会切换正在运行的 MCP。
- 演示模式不登录、不拉取真实数据。未使用本机解锁会话时，Web 登录需先在接入页填写管理密钥。不要将密码提交到不可信的远端仪表盘。

**扫码取消**：取消、换页、图片加载或轮询失败时，仪表盘会尝试释放等待中的票据。自建客户端可在原访问权限和管理员鉴权下调用 `POST /api/auth/qr/cancel`，JSON 请求体为 `{"token":"<qr_token>"}`。返回 `expired` 表示票据已失效或不存在；`issuing` / `confirmed` 表示已进入提交阶段或已完成，不会回退账号、吊销或重发 Key。断网、强制退出浏览器时，取消请求可能未送达，未使用的票据仍按时过期。

#### 域名访问，扫码报 403 怎么办？

`POST /api/auth/qr/start` 返回 **`403 Origin not allowed`**（[议题 #15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15)）时，仪表盘在向小米取票前就拒绝了请求。切换小米账号区域或勾选「代理兼容扫码」解决不了来源校验。仅本机使用时，直接打开启动终端给出的回环地址。

**HTTPS 域名访问**：在「接入 → HTTPS 反代配置向导」查看按当前地址生成的示例。下例假设 Nginx 与服务同机、只有可信代理可访问 HTTP 回源，浏览器打开 `https://fitness.example.org:8443`。换成自己的域名、端口和实际代理 IP。预先通过服务环境注入**不同**的强随机 `MI_FITNESS_API_KEY` 与 `MI_FITNESS_ADMIN_KEY`。

```bash
export MI_FITNESS_ALLOWED_HOSTS=127.0.0.1,localhost,fitness.example.org
export MI_FITNESS_ADMIN_VIA_PROXY=1
export MI_FITNESS_ADMIN_PROXY_IPS=127.0.0.1
export MI_FITNESS_PUBLIC_ORIGIN=https://fitness.example.org:8443
uv run --extra all mi-fitness-mcp dashboard --no-browser
```

**偶尔打开仪表盘，不想每次 export？** 使用 [uv 的 `--env-file`](https://docs.astral.sh/uv/reference/cli/#uv-run--env-file) 即可。把上面四行去掉 `export `，存为仓库外的 `~/.config/mi-fitness-mcp/dashboard.env`。「接入 → HTTPS 反代配置向导」支持直接复制这四项，复制前核对域名和端口。访问密钥与管理员密钥可由服务环境注入；若也用此文件配置，须先限制为仅服务账号可读（Linux：目录 `700`、文件 `600`），使用两个不同的强随机值。以下 `uv run` 命令在已更新的源码目录执行。不要把文件放在 Web 静态目录或提交进 Git。

```bash
uv run --extra all --env-file ~/.config/mi-fitness-mcp/dashboard.env mi-fitness-mcp dashboard --no-browser
```

**预检提示 keyring 不可用，或扫码后终端要求设置密码？** 这是服务端保存凭据的问题，不是反代 403 或小米验证码。部分 `keyrings.alt` 文件后端会阻塞在终端，另一些以明文存储。无桌面 Linux 可选用[系统 Secret Service](https://keyring.readthedocs.io/en/latest/#using-keyring-on-headless-linux-systems)，或使用项目已有的加密凭据库：

1. **仅全新安装**：用服务账号在非共享目录生成一次随机主密钥。例如 Linux 下执行 `(umask 077; set -C; openssl rand -hex 32 > "$HOME/.mi-fitness-master")`。已有主密钥请复用，不要重新生成或覆盖。
2. 在上述环境文件追加 `MI_FITNESS_SECRET_KEY_FILE=/home/你的服务账号/.mi-fitness-master`（替换为绝对路径）。Windows 的 `--env-file` 参数和文件内路径建议用正斜杠，如 `D:/private/dashboard.env`。密钥文件仅允许服务账号读取，和数据卷分开备份。重启后重新检查、扫码。CLI、仪表盘及需要凭据的同步进程应使用同一配置。
3. **已有账号**：更换凭据后端不会自动搬迁原有登录。先备份并保留原凭据库与配置，必要时切回原环境；勿把主密钥、环境文件或终端密码发到议题。预检只判断已知后端和加密库可读性，不保证后续写入一定成功。

在该域名的 **HTTPS** 虚拟主机内配置（勿用于明文入口）：

```nginx
location / {
    proxy_pass http://127.0.0.1:8321;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
}
```

- **外部地址**：若反代原样保留 Host 和端口，可不设 `MI_FITNESS_PUBLIC_ORIGIN`。若反代改写为 `127.0.0.1:8321` 或丢失外部端口，设为浏览器使用的单个 HTTPS 来源（默认 443 可省略，不含路径、账号、查询参数、通配符）。只对可信 TLS 反代生效，认证接口按这个来源而非内部地址匹配，不采信 `X-Forwarded-Host`。
- **Host not allowed**：`MI_FITNESS_ALLOWED_HOSTS` 应包含后端实际收到的主机名，如容器内的服务名。外部地址不会跳过 Host 白名单。
- **Origin not allowed**：保留原始 Origin，代理必须**覆盖**单个 `X-Forwarded-Proto: https`。信任的是应用看到的代理连接 IP，不是浏览器 IP。不要开启回环免密，同源访问无需额外放开 CORS。
- **检查并登录**：重启应用并重载代理，在「接入 → 此浏览器」分别填写 `X-API-Key` 和 `X-Admin-Key`。点向导中的「检查扫码权限」或直接点「扫码登录」。`POST /api/auth/qr/preflight` 检查本地权限与凭据后端，不联系小米；实际取票仍独立鉴权并复查后端。本机终端口令仅限本机直连。图片或轮询失败可点「重新生成」。

### 第三步：同步并确认有数据

**Web**：选择「在此浏览器中使用」→「检查连接」→「去选同步范围」。首次预填最近 7 天，点击「开始同步」才会拉取数据。同步成功且有数据时跳到首张趋势图。要做完整的 7 天环比，先同步至少 14 天。

**CLI**：在与登录相同的系统用户下运行：

```bash
mi-fitness-mcp doctor        # 仅验证服务会话，不查健康记录；1.0.3 缺凭据或连接失败退出 1
mi-fitness-mcp sync          # 首次按配置回溯，之后从断点增量同步
mi-fitness-mcp status        # 查看本地覆盖范围，不触发同步
```

有明确日期时可用 `mi-fitness-mcp sync --start-date 2026-11-01 --end-date 2026-11-30`。如果 App 有记录而本地没有，先确认手环已同步至 App、账号与区域一致、查询日期落在本地覆盖区间，再检查该类型是否提示 `incomplete`。缺测本身无法区分未佩戴、未开启监测和未同步。

**检查覆盖**：按范围排查空记录，例如 `get_data_coverage({"data_types":["heart_rate","spo2"],"start_date":"2026-04-01","end_date":"2026-04-07"})`。日期必须成对传入；省略两者保持原有全库查询，仅列有记录的类型。REST 对应 `GET /api/coverage?data_types=heart_rate&start_date=2026-04-01&end_date=2026-04-07`。

- 区间内没有记录的类型也会出现。查看 MCP 的 `data.evidence.<类型>.sync` 或 REST 每行的 `sync`：`complete` / `partial` 代表逐日同步凭据齐全 / 部分存在，`unknown` 代表没有凭据，`future` 代表全在未来。同步覆盖包括今天、不包括未来；`closed_days` 是经过补传期后又同步确认的天数。`last_synced_date` 是凭据覆盖的最晚日期，不是任务执行时间，也不保证前面无缺口。
- 记录覆盖和同步覆盖是两回事。记录按本地表行统计（如睡眠含小睡、活动可能只有热量）；同步后无可用记录不证明没运动、没佩戴或设备不支持。需要字段计数时加 `include_fields=true`。
- MCP 的 `data.runtime.build_commit` 是该进程启动时的构建标识。与相同 Python 环境的 `doctor --offline` 对照；若不一致，请核对注册路径并重启宿主，而不是反复同步。旧版没有此字段。
- 单项指标排障（main 源码）：运行 `mi-fitness-mcp doctor --diagnose sleep --days 14`（加 `--offline` 仅查本地库，加 `--json` 输出可附到 Issue 的脱敏 JSON）。只读不写库、不推进游标，也不输出 Cookie、`passToken`、账号 ID 或原始记录；可区分云端空响应、云端记录解析跳过（`missing_timestamp`/`invalid_timestamp`/`invalid_order`）、分页中断，以及本地已入库但因小睡或 `UTC` 报表时区被过滤。

支持 MCP Prompts 的客户端可选 `morning_brief`、`weekly_review`、`sleep_audit`、`training_load_check`（main 源码）。晨报的 `date` 是醒来日，步数和静息心率看前一天；周回顾默认截至昨天。趋势 `query_metric_series` 的短文本列出首末观测值，不是最小值和最大值。`detail="summary"` 时查看 `summary.avg_weighting`：`day` 按有效日等权，`bucket` 按分组等权，首尾不满一周或一月时尤其要区分。

**同步完成不等于有读数。** `doctor` 列出的是适配器可以请求的类型，不是账号已上传的项目。同步结果中「未变 N」表示已有记录或未采用的版本；新增、更新、未变均为 0 表示这次范围没有可用记录，不是测量值为 0。用 `get_data_coverage` 查每类最近记录日，再与同步游标、手机 App 对照。日常活动不等于专项运动，异常心搏事件也不是普通心率。

---

## Personal Agent：Dot、Muse、Grok Bot / Gorkbot

先选**执行位置**。能在保存数据的这台电脑上启动进程，才使用本地 stdio。只在云端运行的 Agent 不会因为填了 `127.0.0.1:8321` 就连到你的电脑。该端口提供 Web / REST，**不是**远程 MCP 地址。

| 使用方式 | 推荐路径 |
| --- | --- |
| [ChatGPT 的 dot](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot) | 默认在对话中粘贴审核过的摘要。已主动连接本机且允许本地任务时，也可以让本地任务仅运行下方 `brief` 命令。 |
| [Meta Muse](https://platform.muse.ai/docs) | 使用「给 Agent」或 `brief` 生成简报，检查后再粘贴到对话。无需给 Muse 提供小米登录信息。 |
| [xAI Grok Bot](https://grok.com/product/bot) | 给云端 Bot 本次批准的摘要；做跨周对比时提供两份等长摘要，不让它自行访问本机数据库。 |
| [VelariumAI Gorkbot](https://github.com/VelariumAI/gorkbot) 或其他本地 Agent | 如果宿主能在本机运行命令，可用 `brief`；若支持自定义 stdio MCP，使用下方只读配置。 |
| Claude Desktop、Cursor 等本地 MCP 客户端 | 首选 `serve --agent`。只需近期同步时，可单独授权 `--allow-recent-sync`，不必开放完整 `serve`。 |

以上是按能力选择的工作流，不代表已经上架相应平台、实测所有客户端或提供托管连接器。

**先用合成数据验收**：打开演示仪表盘，在「接入」复制演示配置（本源码的演示页默认带 `--demo`），确认宿主发现 6 个只读工具。先调用 `get_health_context(days=7, metrics=["sleep"], compare="none")`，再在**同一会话**追问 `compare="previous_period"`。第一份不应附带上期；第二份先看比较日期、覆盖和分母，再解释变化。正式接入前在本机完成登录与同步，然后移除 `--demo` 并重启宿主。

**本机 Codex**：同一系统用户下，用独立安装环境的绝对路径注册一次：`codex mcp add mi-fitness -- <Python绝对路径> -I -m mi_fitness_mcp serve --agent`。重启客户端，核对六个工具。撤销用 `codex mcp remove mi-fitness`，不删除数据或退出小米账号。全局注册意味着此用户的其他项目也可能调用这些查询，请只在可信环境中启用。不要把凭据写入 MCP 配置。

只读模式使用本机默认账号。工具发现不打开数据库，首次查询以 SQLite `mode=ro` 打开已准备好的 v12。库缺失或不匹配时 MCP 返回 `not_configured`，本源码中的本地 `brief` 退出码为 1，两者都不会建库或升级。请先运行 `doctor --offline`，按升级说明处理后手动同步。更换默认账号后须重启 MCP。仅当明确授权写入时才添加 `--allow-recent-sync`。

### 让 Agent 查得准：两个可以直接照用的例子

**不支持本机 stdio 的对话**：在本机执行第一条，检查 JSON 后再粘贴。**本机 MCP**：第二行是传给 `get_health_context` 的参数，不是终端命令。

```bash
mi-fitness-mcp brief --demo --start-date 2026-04-01 --end-date 2026-04-02 --metrics steps sleep
```

```json
{"start_date":"2026-04-01","end_date":"2026-04-02","metrics":["steps","sleep"],"compare":"none","include_baseline":false,"detail":"summary"}
```

- `start_date` 和 `days` 互斥，首尾都计入。MCP 可选参数 `null` 等同未传；`--agent` 拒绝未知参数，普通 `serve` 为兼容旧宿主会忽略，务必核对返回的 `period`。示例超出演示库会返回空值，可改用 `--days 7`。
- `compare` 控制紧邻等长上期；`include_baseline` 独立控制历史基线，省略时随对比开关。只看这次就用 `compare=none`；不想看上期但需要个人基线，再显式传 `include_baseline=true`。基线为本期第一天**之前**的 30 或 90 天，返回 `baseline_period` 和各项证据。只选步数时，连 `full` 也不返回其他指标的覆盖或相关性。
- 优先读 `structuredContent`。`--agent` 默认用短文本减少重复，同时保留 `quality`、`data_through`、覆盖天数和可用的变化率、基线。仅解析 JSON 文本的宿主可添加 `"env":{"MI_FITNESS_MCP_TEXT":"json"}` 并重启。普通 `serve` 仍返回完整 JSON 文本。复用一个进程即可。
- Agent 的 `get_period_report` 图表每期最多 31 天。超出时省略 `chart_metric`，或改用 `query_metric_series(metric="steps", granularity="week")`（也支持 `month`），不要把 `granularity` 传给报告。趋势最多 31 日、104 个自然周或 60 个自然月（含首尾部分桶）。更长用 `query_metric_series(detail="summary")` 或无图报告。周/月引用实际 `start_date`、`end_date`、`observed_days`，不要把桶标签当作整月。

### 路径 A：只分享你选中的摘要

- **网页**：「洞察」→ 选择不超过 366 天的区间 →「给 Agent」→ 勾选一项或多项 → 仅本期、等长上期或截至所选末日的近 7 天 vs 前 7 天 → 预览后复制。本源码默认给出适合粘贴的「对话摘要」，需要机器读取时切换到 JSON。两种格式都只复制选中指标及证据，不含逐日明细或账号。浏览器拒绝剪贴板权限时可手动复制预览。
- **命令行**：本源码可在「接入 / CLI 简报」复制命令，在本机终端运行。`brief` 输出 `mi-fitness.brief.v1` JSON 到标准输出，不自动创建文件或发送给第三方。默认 7 天、步数和睡眠，可用 `--metrics` 只选需要的指标。

```bash
mi-fitness-mcp brief --demo --days 7 --metrics steps
mi-fitness-mcp brief --days 7 --metrics steps sleep
mi-fitness-mcp brief --days 14 --end-date 2026-11-30 --metrics workouts heart_rate
mi-fitness-mcp brief --demo --morning
```

`--days` 支持 1–365。可选指标：`steps` 日均步数、`sleep` 平均主睡眠、`workouts` 记录的运动次数、`heart_rate` 平均静息心率（仅实测、按有效日等权，无静息样本为 `null`）、`stress` 平均压力、`spo2` 平均血氧、`weight` 期末体重。`source=demo` 是合成数据。`quality=empty` 时值为 `null`，不是 0。日期和汇总值仍属于个人信息，复制前请确认分享范围。

**可直接粘贴给 Agent 的提示词**（把摘要放在提示词后面）：

> 只用下面的 mi-fitness.brief.v1 生成三句晨报。先写生成时间、各指标统计日期和观测天数，再说昨晚主睡眠、昨日步数与实测静息心率。只转述提供的基线偏离；stale 为真须说明数据截至哪天，空值说未知，不要推断病因，不索要登录信息。

`--morning` 以今天（或不晚于今天的 `--end-date`）为醒来日，步数与静息心率取前一天，各自对照此前 30 天；不和 `--days`、`--start-date` 或 `--sleep-scope total` 混用。CLI 和网页的 JSON 都带有时区的 `generated_at`。今天尚未收到主睡眠时，晨报返回 `value=null, observed_days=0, missing_days=0, in_progress_days=1`；已结束日无记录才算缺失。看含小睡的全天统计请用 `mi-fitness-mcp brief --days 7 --metrics sleep --sleep-scope total`，分期看 `total_stage_days` 而非主睡眠的 `stage_nights`。

只查本期时，`get_health_context` 与 `get_period_report` 均可传 `compare="none"`，后者的图表只含本期点；默认仍比较上期。摘要按起止日查询时不要再传 `days`。历史基线仅在 `get_health_context` 用 `include_baseline` 单独控制；`get_personal_insights` 的 `window` 支持 30 或 90 天。

`staleness_days` 衡量最后一条区间内观测距参考日的日历天数，不是距同步的时间。结束日在昨天之前时，以区间结束日为参考，`stale=false` 仍须检查覆盖和空值。否则以今天为参考，超过一天、未知或未来记录标为过期；运动以可确认日为准，不因补传宽限而报警。

### 路径 B：本机只读 MCP

安装命令行工具后，在 Claude Desktop、Cursor 或兼容 `mcpServers` 的客户端合并[配置片段](mcp-server-config.example.json)。宿主须能从 PATH 找到 `mi-fitness-mcp`，否则把 `command` 换成该可执行文件的绝对路径。不要在配置里写账号或密钥。

```json
{
  "mcpServers": {
    "mi-fitness": {
      "command": "mi-fitness-mcp",
      "args": ["serve", "--agent", "--demo"]
    }
  }
}
```

真实账号请先在本机登录并同步，再用[本地只读配置](mcp-server-config.local.example.json)替换演示配置，两份不要同时启用。GUI 不一定继承终端 PATH，可把 `command` 写为已安装可执行文件（含项目 `.venv`）的绝对路径，或用以下启动器的**绝对路径**和对应 `args`（运行 PyPI 已发布版，首次可能联网下载；不用预先把 mi-fitness-mcp 加到 PATH）：

- `uvx`：`["--from","mi-fitness-mcp","mi-fitness-mcp","serve","--agent"]`
- `pipx`：`["run","--spec","mi-fitness-mcp","mi-fitness-mcp","serve","--agent"]`

重启客户端，确认只出现下方 **6 个只读工具**。问「只看近 7 天步数，报告有效天数和最后记录日」。确认 `data_mode=demo` 后，移除 `--demo`、重启，才读取本机默认账号。没有配置账号时请本人先登录、同步。终端运行 `serve` 会等候 stdio 消息。

| 任务 | 调用建议 |
| --- | --- |
| 日常问答 | `get_health_context`：`{"days":7,"metrics":["steps","sleep"],"detail":"summary"}`，先用一次请求回答 |
| 查哪些数值字段有记录 | `get_data_coverage`：`{"include_fields":true,"data_types":["workouts"]}` |
| 自定义区间和等长上期 | `get_period_report`：`{"start_date":"2026-11-01","end_date":"2026-11-30","chart_metric":"steps"}` |
| 单指标趋势 | `query_metric_series`：指定起止日期、`metric`，长区间优先 `granularity="week"` |
| 个人基线 | `get_personal_insights`：`end_date` 默认昨天，`window` 为 30 或 90，相关性不代表因果 |
| 最近有没有明显偏离 | `get_anomalies(days=7)`：默认截至昨天；默认查 `steps`、`sleep`、`heart_rate`（实测静息），另可指定 `spo2`、`stress`、`weight`，限 1–31 天 |

**偏离个人基线**：按有效日等权，今天只计已完成的主睡眠。窗口至少有一半天数有观测，之前 30 天至少 7 天有观测且均值非零。窗口均值达到下表门槛且至少两天同向达到门槛，或均值偏离达到门槛的 1.5 倍，才列入 `anomalies`。因此单日只报大幅偏离。以下为减少误报的产品参数，不是临床标准：

| 指标 | 与本人基线的差异 | 设计原因 |
| --- | --- | --- |
| 步数 | 下降 ≥40% | 容纳周末等日程波动 |
| 主睡眠 | 增减 ≥20% 且 ≥45 分钟 | 短基线不放大小差异 |
| 实测静息心率 | 上升 ≥8% 或 ≥5 bpm | 兼顾不同基线的相对与绝对变化 |
| 血氧 | 下降 ≥2 个百分点 | 有上界，用百分点而非相对百分比 |
| 压力 | 上升 ≥10 分 | 避免低分基线放大变化 |
| 体重 | 增减 ≥2% | 按个人体重缩放 |

看 `metrics.*.threshold`、`level`、`supporting_days` 和 `reason`；旧 `threshold_pct=20` 仅保留睡眠相对门槛。空列表可能是信息不足。不会主动推送，也不作诊断。

`--agent` 的 `get_health_context` 在 `compact/summary` 中只保留一份单位、口径及覆盖天数，见 `evidence.<指标>`。`period` 汇总进行中、未来和通用分母天数，单项 `coverage.denominator_days` 优先。子字段与父项相同的证据可继承，运动热量保留独立字段覆盖。`stale` 和 `staleness_days` 看 `metrics`。`comparison.full_period_metrics` 中的指标直接用 `value` / `previous_value` 和两期原日期比较，其他裁剪项仍用 `comparison_value` / `comparison_previous_value`。睡眠分期详情只在 `full` 返回。看主睡眠分期用 `stage_nights`，看 `sleep_scope=total` 时用 `total_stage_days`，不要混用晚数与全天日期数。基线证据仅含质量、截至日、观测和缺失天数；暂停比较的原因见 `change_pct_suppressed`。需要原始层次及全部明细字段时选 `detail=full`。旧宿主可用 `MI_FITNESS_MCP_TEXT=json` 读取相同内容。

**个人 Agent**：`get_health_context(sleep_scope="total")` 的基线与关联也按全天去重睡眠计算，基线证据键为 `total_sleep_minutes`，默认主睡眠仍为 `sleep_minutes`。纯文本客户端可用 `detail="full"` 读取主睡眠作息、短睡晚数；`get_personal_insights` 的关联会注明同日/次日、配对数和局限。MCP 周/月趋势的 `data` 标明 `granularity` 和 `bucket_aggregation`，首尾点按实际日期阅读，部分周/月不是完整周期。

**可选第 7 个工具**：仅在信任本地宿主、本人同意其访问小米云并写入本地库后，将参数改为 `["serve","--agent","--allow-recent-sync"]`。过期时可先调 `sync_recent({"days":3,"data_types":["sleep"]})` 再重查。含今天 1–7 天，默认 3 天、日活动/睡眠/心率；每库每账号成功后冷却 1 小时；失败仅冷却 60 秒，防止连续重试又能在修复登录后尽快恢复，跨进程生效。遵守错误中的 `retry_after_seconds`。升级前已存在的小时限额可能继续到期。成功时区分本次范围 `window`、新增有记录日期数 `added_days`、范围内最后记录日 `window_data_through`（兼容 `data_through`）和本地最后记录日 `local_data_through`；`synced_at` 和 `cloud_verified` 表示同步时间与云端验证结果；超频 `rate_limited`，失败请本人检查登录或手动同步。不会修改账户配置，demo 不会同步。

默认 `--agent` 在发现和调用时都限制工具，不加载云端令牌，不开放同步、账号和原始样本。它不是系统沙箱，逐日查询仍可透露个人信息。完整 `serve` 有 24 个工具（含完整同步，不含 `sync_recent`），不要同时配置两种模式。

---

## 统一单端口 Web 仪表盘与 REST API（`8321`）

`dashboard` 与 `api` 统一运行在**同一个 FastAPI 进程与同一端口 `8321`**（不再需要双框架或额外反代端口）：

```bash
mi-fitness-mcp dashboard       # 启动 http://127.0.0.1:8321 并自动打开浏览器
```

| 入口 | 地址 |
|---|---|
| Web 仪表盘（内置本地打包 `Chart.js`，断网可用） | `http://127.0.0.1:8321/` |
| REST API（直连本地 SQLite，无代理跳转） | `http://127.0.0.1:8321/api/overview` 等 |
| 交互式 OpenAPI 文档 | `http://127.0.0.1:8321/docs` |

```bash
# 直接调用 REST API（与仪表盘同一端口 8321；真实模式需带 X-API-Key，演示模式可省略）
curl "http://127.0.0.1:8321/api/report?start_date=2026-11-01&end_date=2026-11-07" -H "X-API-Key: $MI_FITNESS_API_KEY"
```

<p align="center">
  <img src="docs/images/dashboard-overview.jpg" alt="总览" width="265">
  <img src="docs/images/dashboard-sleep.jpg" alt="睡眠分期" width="265">
  <img src="docs/images/dashboard-insights.jpg" alt="健康洞察" width="265">
</p>

### 健康总览与个人基线

总览以所选范围的**结束日**为准。活动环目标是 8,000 步；灰色空环配「暂无记录」表示未知，0% 表示已记录但不足 1%。近 7 天最新值未必来自当天。点「每日趋势」可切换步数、心率和压力，无需重新请求；点指标卡可查看详情。选择「自定义」后一次应用两个日期。导航在手机底部，深浅主题和减少动态效果跟随系统，主题可手动切换。

「洞察」或 `GET /api/personal-insights?end_date=2026-04-12&window=30`、MCP `get_personal_insights`：将结束日与**此前** 30 或 90 天的实测均值对比。每项显示有效天数、单位和最后实测日；至少 7 天才计算均值。睡眠按醒来日的主睡眠分钟数求均值（不含小睡），运动无同步证据不算零。睡眠与同日压力、步数与同日压力、运动与次日睡眠按日期配对，不用目标日。少于 14 对或任一列为常数时不计算 Pearson r。门槛不是显著性检验，不做离群校正。相关不代表因果，样本稀疏、记录习惯和设备差异都可能影响结果。

「洞察 → 数据缺口」可预览、确认补缺。REST `POST /api/sync` 传 `{"data_types":["heart_rate","sleep"],"start_date":"2026-04-01","end_date":"2026-04-07","gaps_only":true,"background":true}`。限 1–90 天、每日活动/心率/血氧/睡眠/压力，不能同时强制全量。执行时按账号重新检查，仅拉取该类型整天无记录的连续区间，重试不推进常规增量游标。一天已有热量但无步数、只有部分小时的样本都不是整日缺口，请用普通指定范围同步。上游空页或上传延迟仍可能留下缺口。

离线维护（将路径替换为自己的 SQLite 库，不需要小米登录）：

```sh
mi-fitness-mcp database check --source health.db
mi-fitness-mcp database backup --source health.db --output backup.db
mi-fitness-mcp database restore --source backup.db --output restored.db
```

可读取 schema v7–v12，新建副本为当前目标版本 v12。检查 SQLite 完整性、记录数及同账号同起止时间的疑似重复睡眠/运动组，不自动删除。备份和恢复均只新建经过校验的库，复制**所有账号**的健康表、来源标记和同步游标，不包含 API 密钥或账号凭据，不自动切换数据库。文件未加密，请保存在受保护的目录。恢复后先检查新库，停服再修改数据库路径；如需撤回，切回原路径。非 Windows 目标目录需支持硬链接。**注意**：若需从 v12 降级到只支持旧版 schema 的程序，必须恢复升级前保存的完整原库快照（含 WAL、配置与凭据），旧版程序会拒绝直接打开 v12。

### 区间报告与 Personal Agent

打开「洞察」，选日期后点步数、运动时长、心率或睡眠卡片切图。实线是本期，虚线是紧邻的等长上期；点「上期」切换虚线。悬停、触屏拖动或用 Tab 聚焦图表后按方向键查看对应日期，点「查看趋势」或「逐夜详情」下钻。「打印报告」只打印当前图和完整对照表，可用浏览器另存为 PDF。

- **展示与变化率分开。** 展示值和曲线保留今天读数，以便看到当前进度。查截至今天的 7 天步数，变化率、亮点和基线差只用两期对应的前 6 个已结束日。已醒的主睡眠和称重可用今天实测值；运动另排除上传宽限期。实际日期见 `comparison.period` 和分组例外 `comparison.metric_periods`，实际数值见报告 `comparison.metrics/previous_metrics` 或上下文的 `comparison_value/comparison_previous_value`。无裁剪时直接比较两期值；单日洞察等当天结束后给差值。
- Web 一次请求取四条指标，切图不再请求。REST 示例：`GET /api/report?start_date=2026-11-01&end_date=2026-11-30&chart_metric=all`。MCP `get_period_report` 可传相同参数，建议只取所需的 `steps`、`workout_minutes`、`avg_heart_rate` 或 `sleep_minutes`。省略 `chart_metric` 保持原报告。常规每日图限本期 1–366 天，无图汇总上限 3660 天。只选一张图默认只查对应指标组；也可显式指定 `metrics`（REST 用逗号分隔，MCP 用数组）。
- `daily.<指标>.current` 和 `previous` 分别从本期、上期首日开始，按自然日对齐。无记录为 `null`，不插值；明确的 0 保留。运动按开始日合计分钟，未记录训练不等于确认休息。普通心率按样本平均，睡眠按醒来日统计主睡眠的平均分钟数（不含小睡）；区间报告、趋势和个人基线沿用同一日值。同步期间可能读到不同批次，需一致对照时请在同步完成后刷新。
- **睡眠时长与分期是两种证据。** 净睡眠扣除清醒时间。只有已识别、连续且覆盖全段的分期才画图；无法识别的状态（包括 `6`）不算浅睡，也不意味着深睡为零。分期占比含清醒，按有分期的分钟加权；`stage_nights` 是有分期的醒来日数，可能远少于有时长的晚数。Web 的 `/api/sleep-summary?include_daily=true` 需同时传起止日期，返回与汇总同源的逐日值。
- v1.0.3 中，同一醒来日两条主睡眠重叠超过**两者各自时长的一半**时，统计优先采用分期更完整的版本，再比较净时长；这是一条去重规则，不是设备来源鉴定。被排除的条数见 `overlap_excluded`；不同起点的明细仍保留。独立主睡眠按日内平均，不拼成一段。
- **主睡眠择优（非全天汇总）**还检查跨午夜的实际重叠；重叠达到较短记录的 80% 也判为候选重复。先择优再精简分期。历史分期缺损或分钟总量与时长不符（容许逐段取整）时仍统计有效时长，但不推算分期。仅有分钟总量不能证明分期时间轴连续。
- 旧库无法从已存的“浅睡”反推原状态。升级后按需运行 `mi-fitness-mcp sync --type sleep --start-date 2026-04-01 --end-date 2026-04-30`（换成待核对的日期）。只在同步时依据云端证据更新，离线打开旧库不批量改写。
- Agent 可先调 `get_data_coverage({"include_fields":true,"data_types":["workouts","body_measurements"]})`，或访问 `GET /api/coverage?include_fields=true`。新增的 `field_counts` 是当前账号本地各数值字段的非空**行数**，不是有效天数；步数需满足记录标记，其他字段可能含历史默认值。只统计已有表数据，不联网，不代表设备或云端一定支持某字段。
- 只问步数时用 `get_health_context({"metrics":["steps"],"days":30,"detail":"compact"})`，无需读取睡眠、心率等无关表；`full` 只保留所选指标之间的关联。`query_workouts` 的 `compact` 只返回类型、开始时间、时长及有记录的距离、热量；可用 `fields` 指定其他字段。

### 查看趋势

总览页用一次 `GET /api/dashboard?start_date=2026-04-06&end_date=2026-04-12&compact=true` 取回结束日快照、五条日趋势和覆盖证据。精简模式只计算首页使用的日均步数、最低血氧、平均压力和个人步数基线。省略 `compact` 仍返回完整区间报告和个人洞察。鉴权与独立接口相同；同步期间如需比较同一批次的数据，请等同步结束后刷新。

连续调整长区间时，心率、血氧和压力查询可复用按月统计。区间报告的平均值按样本数加权，不是各月平均值的平均。缓存仅在当前进程中生效，写入、清缓存或过期后需重算；关闭缓存或缺少时间索引时不拆月。这项缓存本身无需额外迁移。

在「趋势」选择按周或按月，步数、距离、活动消耗、睡眠时长、运动时长和运动消耗可切换「合计 / 有效日均」。日均只除以该周期有值的日期数；上方「各周期平均」对图中各点等权，不是全区间日均。按日主图留出缺测位置，超过 3,660 天的视图将连续缺口压缩为一个标记。

`GET /api/metric-series?metric=steps&granularity=week&aggregation=avg&start_date=2026-04-06&end_date=2026-04-12` 仍返回 `data` 数组；新增 `evidence.steps`，其中覆盖率按天计，不是按图中的周数计。静息心率只用实测的 `sample_type=resting`，无静息样本时返回空序列（`source=none`）。查询全部心率样本请用 `avg_heart_rate`。缩放日期范围不会改变同一天的数据来源。

### 运动热量与心率：Agent 应如何读数

- **先看字段，再说总量。** 一次 60 分钟运动没有热量读数：`workout_count=1`、`workout_minutes=60`、`workout_kcal=null`。有读数的 0 千卡保留。只记录了部分热量时，显示已知小计，标记 `quality=partial`，不计算该字段的跨期变化率。即便一天内只有一笔缺热量，也不能把整天的热量当完整。旧库已经丢失的零值无法从空值还原，不做批量回填。
- **证据路径。** 区间报告看 `evidence.workout_kcal`，`get_health_context` 看 `evidence.workouts.fields.workout_kcal`。其中 `coverage` 按天计，`field_coverage` 按次计（`observed_records / total_records`），无运动时字段比例为 `null`。例如 3 次仅 2 次上报、合计 350 千卡，应写“有热量记录的 2/3 次运动共 350 千卡”。全缺为 `source=field_missing`。趋势的部分小计还提供每个点的字段覆盖。
- **没有运动 vs 没有数据。** 已确认无运动的日期，合计为 0，`aggregation=latest` 无点，`synced_empty_days` 与 `not_applicable_days` 分别说明已同步空日和不适用天数，不记缺失。最新一笔缺热量时不拿上一笔充数。普通 MCP 的 `query_workouts(detail="summary")` 也返回结构化证据；`count` 仅表示筛选命中的记录数。筛选无匹配不证明当天没有其他运动。
- **70 和 80 的区别。** 周一静息 60、60、60，周二 100。每日摘要 `resting_bpm` 和趋势默认取当日实测静息均值。区间平均静息、周/月趋势、`get_health_context` 按日等权给 80 bpm（`weighting=day`）。若只有上述四条记录，全部心率按样本给 70 bpm（`weighting=sample`）。显式 `aggregation=min` 可取最低值。压力均值与个人基线也按日等权。
- **一次只查需要的组。** 例如 `get_health_context({"metrics":["workouts","heart_rate"],"start_date":"2026-04-06","end_date":"2026-04-07","compare":"none","detail":"summary"})`。心率主值始终为静息，全部样本均值在 `metrics.heart_rate.avg_heart_rate` 中单列。默认 Agent 仅有 6 个只读工具，不开放原始运动明细。

### 可信同步：步数口径、升级与重试

- **0 步不是缺失。** 日均步数以实际有步数的设备测量日为分母，包含明确记录的 0 步。例：7 天内记录了 0 和 6000 步，其余 5 天未记录步数（即使其中某天有热量），则日均是 3000、有效 2 天、缺失 5 天。总览显示最近 7 天，报告以传入区间为准；报告的 `activity_days` 包含非步数活动，步数覆盖请看 `steps_days` 和 `steps_missing_days`。
- **日期与比较。** 覆盖率只以已结束日为分母。今天进行中，实际参与均值时 `includes_in_progress_day=true`；未来不算有效或缺测。步数与活动要求两期已结束日均完整且各有至少一天；睡眠、心率、血氧、压力各期需 ≥7 天，短于 14 天至少一半（向上取整）且 ≥3 天；今晨已完成的主睡眠算一晚；体重比较两期末次观测。最低血氧易随观测增加而降低，两期观测天数较少方不足较多方的 75% 时另抑制最低值变化（`unequal_observation_days`），不影响均值。未达标、包含未来或上期为零时，查看 `change_pct_suppressed`（`no_closed_days` / `future_days` / `insufficient_coverage` / `zero_baseline`）。只有可比变化才进入亮点。按本地日历分日，不重新归一化跨时区旅行。
- **运动零值。** 增量从游标日往前回看 3 天，给设备至少两个完整本地日补传。日期 D 要在 D+3 或之后成功重查，才将 `synced` 视为 `closed`。不靠时间流逝自动转为零。只有每一天都已确认且无记录，区间合计才为 0；未证实返回 `null`。更晚补传需手动重同步相应范围。零只代表没有返回运动记录。
- **运动宽限。** 今天及之前两个完整日不参与零证明和比较。30 天截至今天、每天均已同步时，按两期对应的 27 天比较；`grace_days` 指两个已结束的待补传日，不计有效或缺失。期间已有运动可展示；仅成熟日确认无运动，0 仅代表已确认部分。全在宽限内、没有记录则为 `null`，比较原因 `upload_grace`。再次成功同步后才有零证明。
- **数据库诊断。** 拒绝写入高于 v12 的数据库。若 `doctor --offline` 显示待迁移凭据，先修复系统密钥环或加密库，重启 Web 后复查。迁移失败的有效凭据仍可能在旧库中，保护好数据库和备份。待清理的 WAL 不是健康记录丢失。
- **离线迁移。** 从旧库升级时注意 v12 的 Key 权限变化（见文首）。此前的 v10 迁移保留旧记录、游标和已签发 Key，重开近期同步日，新增受限同步限频表，不强制联网。空分段推进 `completed_through`；补缺模式不推进游标。旧 Key 转前缀加摘要，旧 passToken 仅在成功写入凭据库后清空。清理旧 Key 和旧 passToken 时启用 `secure_delete`，提交后截断 WAL；若被占用请关闭其他连接并重启，v10 也会继续清理。旧备份可能含明文。降级须恢复匹配的升级前备份。
- **旧库离线升级。** SQLite schema v7 只新增可空的来源标记；不覆盖历史步数、记录或时间戳，也不联网回填。旧正步数仍有效，无法确定来源的旧 0 按未知处理，直到重新同步得到明确的步数。日汇总、活动导出的 JSON `steps` 对未知返回 `null`，CSV 保留原列、未知为空；真实的 0 仍输出为 `0`。
- **云端限流。** 429 或带 `Retry-After` 的 503：合法等待时间不超过 300 秒时遵守；超出则本次立即失败并提示恢复时间，单次阻塞等待上限为 300 秒，同时保留真实冷却期限（持久化上限 30 天 / 2,592,000 秒；超出时标记 `retry_after_truncated=true`）。同一进程内新建的同账号适配器会继承真实剩余冷却并快速失败，后续更短的失败不会缩短已记录的长冷却；`sync_recent` 冷却同时持久化到 SQLite 以跨重启生效。历史 `v1.0.3` 需启用查询缓存且仅保留 300 秒内存冷却。负数、非有限及非法值回退到常规重试。
- **不完整不是成功。** 缺少下一页游标、游标不前进、成功响应缺少必要结构或非空记录解析跳过时，受影响数据块为 `incomplete`（`error_code: incomplete_page` / `skipped_invalid_records`）；若已有其他块成功，汇总可能为 `partial`。未解析成功的分片不推进连续同步游标，并在同一事务内将同分片有效记录与失败日期写入 `sync_failures`（自 SQLite v11 起），避免崩溃窗口与后续跳过缺口。同步页显示未处理范围，并可从失败块继续到原定结束日期；重试是幂等的。明确的空结果仍算成功。不同账号、设备型号与区域的真实云端载荷仍需结合只读诊断 `mi-fitness-mcp doctor --diagnose sleep` 按需核实。
- **给 MCP 的统计证据。** `get_health_overview`、`get_period_report` 和 `query_metric_series` 新增 `structuredContent`，普通模式和启用兼容开关的旧客户端仍可读取 JSON 文本。步数均值/总量及所请求的时间序列有 `evidence`：包含首尾日期、单位、有效/缺失天数和覆盖率。`data_through` 是区间内最后一个**有该指标**的本地日期（没有则为 `null`），不是云端同步游标。合法空结果不标记为错误。
- **跨午夜睡眠去重。** 同一账号同一睡眠的早期和完整版本可能出现在不同日期；重同步时按记录 ID 或有效入睡时刻合并，保留质量更高的版本。睡眠去重本身无需额外迁移；已有重复记录可重同步受影响的范围，不会在启动时批量改写。

---

## Docker / Linux 服务器部署

无桌面环境（无系统 keyring）的 Linux 服务器与 Docker 容器，通过环境变量提供主密钥即可启用 **AES-256-GCM 本地加密凭据库**（`secrets.enc`，`0600` 权限，绝不明文落盘）：

`--demo` 不读取真实凭据。有可用系统 keyring 的本机可省略主密钥。容器应稳定提供 `MI_FITNESS_SECRET_KEY` 或 `MI_FITNESS_SECRET_KEY_FILE`，并与数据卷分开备份。没有主密钥且没有系统 keyring 时不会改用明文。

```bash
# 1. 创建 .env（或使用 docker-compose.yml）
cat <<'EOF' > .env
MI_FITNESS_SECRET_KEY=请替换为高强度随机主密钥
MI_FITNESS_API_KEY=请替换为访问密钥
# 默认不用 Web 管理，先在同一个卷里通过 CLI 登录
EOF

# 2. 用 CLI 登录和同步，再启动（数据卷 /data）
docker compose run --rm mi-fitness mi-fitness-mcp login --region cn
docker compose run --rm mi-fitness mi-fitness-mcp sync
docker compose up -d
```

默认 Compose 发布到宿主回环，但容器看到的是网桥 HTTP。使用上面的 CLI 登录即可，浏览器填访问密钥。若必须通过 Web 登录，**仅在可信 TLS 反代已终止 HTTPS 且 HTTP 回源隔离**时，向 `.env` 增加以下设置并重建容器。代理保留外部 Host、转发两个密钥请求头，禁止公网直连上游，勿启用 `MI_FITNESS_TRUST_LOOPBACK`。代理必须**覆盖**（不能追加或透传）单个 `X-Forwarded-Proto: https`。把 `MI_FITNESS_ADMIN_PROXY_IPS` 设为应用实际看到的代理 IP，逗号分隔，默认仅 `127.0.0.1,::1`；不是客户端地址，不接受网段。如果无法隔离或确定可信对端，请使用 CLI。以下地址需替换：

```dotenv
MI_FITNESS_ADMIN_KEY=请替换为独立强随机密钥
MI_FITNESS_ADMIN_VIA_PROXY=1
MI_FITNESS_ADMIN_PROXY_IPS=172.20.0.5
MI_FITNESS_PUBLIC_ORIGIN=https://fitness.example.org
MI_FITNESS_ALLOWED_HOSTS=127.0.0.1,localhost,fitness.example.org
```

在浏览器填好两个 Key。详见 [docker-compose.yml](docker-compose.yml) 与 [.env.example](.env.example)。

---

## 开发复现

```bash
uv sync --locked --extra all --extra dev
uv run --locked --extra all --extra dev python -m pytest -q
```

`uv.lock` 固定源码开发依赖；PyPI 安装按依赖范围解析，并非锁定环境。发布验收另用干净环境安装 wheel，执行 `python -I tools/smoke_release.py`。

## 隐私与安全

- **本地存储与对外分享是两件事**：项目不主动向第三方发送健康数据，图表资源随包提供。MCP 客户端可能将工具结果发送给其模型服务；粘贴摘要也会将所选内容交给对话平台。详见 [docs/PRIVACY.md](docs/PRIVACY.md)。
- **凭据加密存储**：桌面端存系统 keyring（Windows DPAPI / macOS Keychain / Linux Secret Service）；无头 Linux / Docker 走 AES-256-GCM + Scrypt 加密库，不提供明文兜底。
- **默认仅本机回环**：绑定 `127.0.0.1`，开启 Host 头白名单（防 DNS 重绑定）、默认同源、严格 CSP（`script-src 'self'`）。
- 发现安全漏洞请通过 [SECURITY.md](SECURITY.md) 中的私密通道报告，切勿在公开 Issue 贴出 `passToken`。

---

## 开发者文档

- 架构设计、MCP 工具清单、缓存与性能基准复现：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 隐私与出站请求审计：[docs/PRIVACY.md](docs/PRIVACY.md)
- 版本更新日志：[CHANGELOG.md](CHANGELOG.md)
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)

## 免责声明与许可

本项目与小米公司无关，云端拉取接口为社区逆向成果，请仅用于读取和分析你自己的个人健康数据。

[MIT License](LICENSE) · 早期源自 [kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp)，现由 [@HUAYUE1024](https://github.com/HUAYUE1024) 维护。
