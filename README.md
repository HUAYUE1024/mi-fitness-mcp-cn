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

**1.0.1 快速入口：** [完整更新说明](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.0.1) · [登录与同步](#接入你自己的小米账号) · [个人 Agent](#personal-agentdotmusegrok-bot--gorkbot) · [区间报告](#区间报告与-personal-agent)

> **升级到 1.0.1**：先停旧进程并备份数据库、配置和凭据库。使用 `uv tool upgrade mi-fitness-mcp` 或在原环境运行 `python -m pip install -U "mi-fitness-mcp[all]==1.0.1"`，用 `mi-fitness-mcp --version` 确认版本。首次打开数据库将离线升级至 schema v9。非回环监听（含 Docker）必须设置 `MI_FITNESS_API_KEY`，Web 登录和密钥管理还需独立的 `MI_FITNESS_ADMIN_KEY`。重启仪表盘和 MCP 客户端。

## 零配置体验（不需要小米账号）

用合成演示数据立刻打开本地 Web 仪表盘，不联网、不写真实库：

**方式 1：一行 `uvx`（推荐，无需 `git clone` 和虚拟环境）**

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
- **「这半年的静息心率和睡眠时长趋势怎么走？」** → 按日 / 周 / 月输出 14 项健康指标的时间序列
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

**从 1.0.0 升级注意**：Web 扫码、密码登录和密钥管理不再自动信任本机。启动前设置独立随机的 `MI_FITNESS_ADMIN_KEY`，在「接入 → 此浏览器」填入同一管理密钥。只用 CLI 登录或本机看图不需要它。PowerShell 7 示例：

```powershell
$env:MI_FITNESS_ADMIN_KEY = Read-Host '输入独立管理密钥' -MaskInput
mi-fitness-mcp dashboard
```

非回环监听（含 Docker）必须设 `MI_FITNESS_API_KEY`，文档页也受保护。管理请求仅限直连回环或 ASGI 收到的 HTTPS；不信任代理转发头，普通反代 HTTP 回源和容器网桥不视作本机。远端部署请使用端到端 TLS，或在本机通过 CLI 登录。浏览器默认同源，显式跨域白名单也要提供有效访问 Key。密码登录每个 Web 进程每 60 秒最多 5 次，同一配置复用一个随机设备标识。

| 场景 | 从这里开始 |
| --- | --- |
| 在自己电脑上使用 | 运行 `mi-fitness-mcp dashboard`，在[接入页](http://127.0.0.1:8321/#access)选「扫码登录」或「账号密码登录」 |
| 终端使用、需要指定默认账号 | 运行 `mi-fitness-mcp login --region cn`，按提示输入小米账号和密码 |
| 已有自己的 `userId` 和 `passToken` | 运行 `mi-fitness-mcp setup`，按提示输入，无需再用密码登录 |

**账号密码登录**支持手机号、邮箱或小米 ID。Web 端请在自己的本机服务输入，CLI 在交互终端隐藏密码输入。项目用密码向小米换取登录凭据，不把密码写入配置或应用日志。凭据保存在系统密钥环或配置好的加密凭据库。选择运动健康账号实际使用的区域（`cn/de/i2/ru/sg/us`），不确定时先查 App 的区域设置。

- 扫码请在手机「设置 → 小米账号」里找扫一扫。所选区域用于运动健康服务，不保证改变小米签发的票据区域；已识别的 `dc` 与所选区域冲突会直接提示。海外部署使用中国区账号时可优先选密码登录。未提供或不认识的 `dc` 不据此拒绝。
- 包含 [HTTPX SOCKS 支持](https://www.python-httpx.org/advanced/proxies/)。代理配置有误不会自动直连。检查 `ALL_PROXY`、`HTTPS_PROXY` 和 `NO_PROXY` 中的 IPv6 写法后重启。`mi-fitness-mcp doctor` 先检查代理；已配置真实账号时还会执行连接诊断。
- 遇到图形验证码，改用扫码；遇到二次验证，由你在小米官方页面完成后重试，或切换扫码。不要把密码、验证码、登录链接、`passToken`、API Key 交给 Agent。
- **Web 的账号和 MCP 的默认账号不是一回事。** Web 登录成功后签发当前账号的 Key。首次交互登录会尝试配置尚未设置的本机默认账号，已有默认账号不会被替换。CLI 和 stdio 读默认账号；要切换它，用 `login` 重新登录，确认账号后重启 MCP 进程。浏览器换 Key 不会切换正在运行的 MCP。
- 演示模式不登录、不拉取真实数据。Web 登录需先在接入页填写管理密钥。不要将密码提交到不可信的远端仪表盘。

### 第三步：同步并确认有数据

**Web**：选择「在此浏览器中使用」→「检查连接」→「去选同步范围」。首次预填最近 7 天，点击「开始同步」才会拉取数据。同步成功且有数据时跳到首张趋势图。要做完整的 7 天环比，先同步至少 14 天。

**CLI**：在与登录相同的系统用户下运行：

```bash
mi-fitness-mcp doctor        # 检查连接；输出可能包含账号信息，仅在本机查看
mi-fitness-mcp sync          # 首次按配置回溯，之后从断点增量同步
mi-fitness-mcp status        # 查看本地覆盖范围，不触发同步
```

有明确日期时可用 `mi-fitness-mcp sync --start-date 2026-11-01 --end-date 2026-11-30`。如果 App 有记录而本地没有，先确认手环已同步至 App、账号与区域一致、查询日期落在本地覆盖区间，再检查该类型是否提示 `incomplete`。缺测本身无法区分未佩戴、未开启监测和未同步。

---

## Personal Agent：Dot、Muse、Grok Bot / Gorkbot

先选**执行位置**。能在保存数据的这台电脑上启动进程，才使用本地 stdio。只在云端运行的 Agent 不会因为填了 `127.0.0.1:8321` 就连到你的电脑。该端口提供 Web / REST，**不是**远程 MCP 地址。

| 使用方式 | 推荐路径 |
| --- | --- |
| [ChatGPT 的 dot](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot) | 默认在对话中粘贴审核过的摘要。已主动连接本机且允许本地任务时，也可以让本地任务仅运行下方 `brief` 命令。 |
| [Meta Muse](https://platform.muse.ai/docs) | 使用「给 Agent」或 `brief` 生成简报，检查后再粘贴到对话。无需给 Muse 提供小米登录信息。 |
| [xAI Grok Bot](https://grok.com/product/bot) | 给云端 Bot 本次批准的摘要；做跨周对比时提供两份等长摘要，不让它自行访问本机数据库。 |
| [VelariumAI Gorkbot](https://github.com/VelariumAI/gorkbot) 或其他本地 Agent | 如果宿主能在本机运行命令，可用 `brief`；若支持自定义 stdio MCP，使用下方只读配置。 |
| Claude Desktop、Cursor 等本地 MCP 客户端 | 优先用 `serve --agent`。需要原始样本或主动同步时，再单独评估是否启用完整 `serve`。 |

以上是按能力选择的工作流，不代表已经上架相应平台、实测所有客户端或提供托管连接器。

### 让 Agent 查得准：两个可以直接照用的例子

**不支持本机 stdio 的对话**：在本机执行第一条，检查 JSON 后再粘贴。**本机 MCP**：第二行是传给 `get_health_context` 的参数，不是终端命令。

```bash
mi-fitness-mcp brief --demo --start-date 2026-04-01 --end-date 2026-04-02 --metrics steps sleep
```

```json
{"start_date":"2026-04-01","end_date":"2026-04-02","metrics":["steps","sleep"],"compare":"none","include_baseline":false,"detail":"summary"}
```

- 用固定日期演示时若日期超出演示库，会如实返回空值；想看有值的样例，用 `--days 7` 替代两个日期。`start_date` 和 `days` 互斥，首尾都计入，未知参数报错。
- `compare` 控制紧邻等长上期；`include_baseline` 独立控制历史基线，省略时随对比开关。只看这次就用 `compare=none`；不想看上期但需要个人基线，再显式传 `include_baseline=true`。基线为本期第一天**之前**的 30 或 90 天，返回 `baseline_period` 和各项证据。只选步数时，连 `full` 也不返回其他指标的覆盖或相关性。
- 读取 `structuredContent`。仅 `serve --agent` 默认把成功结果的文本缩成一句；只读文本的旧宿主在 MCP 配置添加 `"env":{"MI_FITNESS_MCP_TEXT":"json"}` 后重启。普通 `serve` 保留完整 JSON 文本。复用一个进程，不要为每个问题启动一次。
- 每次逐日序列或图表每期上限 31 天（仅限 Agent 模式）。更长时间用周/月、`detail=summary` 或无图报告。周/月点中 `date` 是桶标签，引用区间要用 `start_date`、`end_date` 和 `observed_days`。查询时不要把月初标签当作整月。

### 路径 A：只分享你选中的摘要

- **网页**：「洞察」→ 选区间和一张指标卡 →「给 Agent」→ 检查预览 →「复制摘要」。每次只包含本期的一个指标，不含上期、逐日记录或账号标识。
- **命令行**：`brief` 输出 `mi-fitness.brief.v1` JSON 到标准输出，不自动创建文件或发送给第三方。默认 7 天、步数和睡眠，可用 `--metrics` 只选需要的指标。

```bash
mi-fitness-mcp brief --demo --days 7 --metrics steps
mi-fitness-mcp brief --days 7 --metrics steps sleep
mi-fitness-mcp brief --days 14 --end-date 2026-11-30 --metrics workouts heart_rate
```

`--days` 支持 1–365。可选指标：`steps` 日均步数、`sleep` 平均主睡眠、`workouts` 记录的运动次数、`heart_rate` 平均静息心率（仅实测、按样本等权，无静息样本为 `null`）、`stress` 平均压力、`spo2` 平均血氧、`weight` 期末体重。`source=demo` 是合成数据。`quality=empty` 时值为 `null`，不是 0。日期和汇总值仍属于个人信息，复制前请确认分享范围。

**可直接粘贴给 Agent 的提示词**（把摘要放在提示词后面）：

> 只用我提供的 mi-fitness.brief.v1 数据。先说明来源、区间和各项有效天数，再用不超过三句话总结。标明单位和最后记录日。缺测不要填零，不推断原因。只有两份同指标、同单位、等长且覆盖完整的数据才计算变化率；上期为零时只说绝对差。没有上期就不要编造趋势。不要要求登录、主动同步或作医疗诊断。

### 路径 B：本机只读 MCP

先用 `mi-fitness-mcp serve --help` 确认安装版本有 `--agent`。下面是常见的 `mcpServers` 配置格式；按宿主要求填写。将示例路径替换为**安装了当前源码的 Python 绝对路径**，可用 `python -c "import sys; print(sys.executable)"` 查看。不要把账号或密钥写进配置。

```json
{
  "mcpServers": {
    "mi-fitness": {
      "command": "C:/path/to/.venv/Scripts/python.exe",
      "args": ["-m", "mi_fitness_mcp", "serve", "--agent", "--demo"]
    }
  }
}
```

macOS / Linux 可参考 [配置文件](mcp-server-config.example.json)。先用演示配置重启客户端，确认只出现下方 **5 个工具**，问「只看近 7 天步数，报告有效天数和最后记录日」。确认 `data_mode=demo` 后，移除 `--demo`、重启，才会读取本机默认账号。若没有配置账号，先自行登录、同步，再重启。直接在终端运行 `serve` 会等待客户端的 stdio 消息，并非卡死。

| 任务 | 调用建议 |
| --- | --- |
| 日常问答 | `get_health_context`：`{"days":7,"metrics":["steps","sleep"],"detail":"summary"}`，先用一次请求回答 |
| 查哪些数值字段有记录 | `get_data_coverage`：`{"include_fields":true,"data_types":["workouts"]}` |
| 自定义区间和等长上期 | `get_period_report`：`{"start_date":"2026-11-01","end_date":"2026-11-30","chart_metric":"steps"}` |
| 单指标趋势 | `query_metric_series`：指定起止日期、`metric`，长区间优先 `granularity="week"` |
| 个人基线 | `get_personal_insights`：提供 `end_date` 和 `window`（30 或 90），相关性不代表因果 |

`--agent` 在工具发现和调用两处限制工具，不开放同步、个人资料或原始样本列表。它是**工具权限边界**，不是操作系统沙箱，也不是把 SQLite 文件改为只读。按日查询仍可透露单日信息。有本机文件或终端权限的 Agent 不受 MCP 工具清单约束；只想分享一个数值时请选择路径 A。完整 `serve` 保留原有 23 个工具，不要同时配置两个模式。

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
# 直接调用 REST API（与仪表盘同一端口 8321）
curl "http://127.0.0.1:8321/api/report?start_date=2026-11-01&end_date=2026-11-07"
```

<p align="center">
  <img src="docs/images/dashboard-overview.jpg" alt="总览" width="265">
  <img src="docs/images/dashboard-sleep.jpg" alt="睡眠分期" width="265">
  <img src="docs/images/dashboard-insights.jpg" alt="健康洞察" width="265">
</p>

### 健康总览与个人基线（当前源码）

总览以所选范围的**结束日**为准。活动环目标是 8,000 步；灰色空环配「暂无记录」表示未知，0% 表示已记录但不足 1%。近 7 天最新值未必来自当天。点「每日趋势」可切换步数、心率和压力，无需重新请求；点指标卡可查看详情。选择「自定义」后一次应用两个日期。导航在手机底部，深浅主题和减少动态效果跟随系统，主题可手动切换。

「洞察」或 `GET /api/personal-insights?end_date=2026-04-12&window=30`、MCP `get_personal_insights`：将结束日与**此前** 30 或 90 天的实测均值对比。每项显示有效天数、单位和最后实测日；至少 7 天才计算均值。睡眠按醒来日的主睡眠分钟数求均值（不含小睡），运动无同步证据不算零。睡眠与同日压力、步数与同日压力、运动与次日睡眠按日期配对，不用目标日。少于 14 对或任一列为常数时不计算 Pearson r。门槛不是显著性检验，不做离群校正。相关不代表因果，样本稀疏、记录习惯和设备差异都可能影响结果。

「洞察 → 数据缺口」可预览、确认补缺。REST `POST /api/sync` 传 `{"data_types":["heart_rate","sleep"],"start_date":"2026-04-01","end_date":"2026-04-07","gaps_only":true,"background":true}`。限 1–90 天、每日活动/心率/血氧/睡眠/压力，不能同时强制全量。执行时按账号重新检查，仅拉取该类型整天无记录的连续区间，重试不推进常规增量游标。一天已有热量但无步数、只有部分小时的样本都不是整日缺口，请用普通指定范围同步。上游空页或上传延迟仍可能留下缺口。

离线维护（将路径替换为自己的 SQLite 库，不需要小米登录）：

```sh
mi-fitness-mcp database check --source health.db
mi-fitness-mcp database backup --source health.db --output backup.db
mi-fitness-mcp database restore --source backup.db --output restored.db
```

仅支持当前 schema v7。检查 SQLite 完整性、记录数及同账号同起止时间的疑似重复睡眠/运动组，不自动删除。备份和恢复均只新建经过校验的库，复制**所有账号**的健康表、来源标记和同步游标，不包含 API 密钥或账号凭据，不自动切换数据库。文件未加密，请保存在受保护的目录。恢复后先检查新库，停服再修改数据库路径；如需撤回，切回原路径。非 Windows 目标目录需支持硬链接。

### 区间报告与 Personal Agent

打开「洞察」，选日期后点步数、运动时长、心率或睡眠卡片切图。实线是本期，虚线是紧邻的等长上期；点「上期」切换虚线。悬停、触屏拖动或用 Tab 聚焦图表后按方向键查看对应日期，点「查看趋势」或「逐夜详情」下钻。「打印报告」只打印当前图和完整对照表，可用浏览器另存为 PDF。

- Web 一次请求取四条指标，切图不再请求。REST 示例：`GET /api/report?start_date=2026-11-01&end_date=2026-11-30&chart_metric=all`。MCP `get_period_report` 可传相同参数，建议只取所需的 `steps`、`workout_minutes`、`avg_heart_rate` 或 `sleep_minutes`。省略 `chart_metric` 保持原报告。常规每日图限本期 1–366 天，无图汇总上限 3660 天。只选一张图默认只查对应指标组；也可显式指定 `metrics`（REST 用逗号分隔，MCP 用数组）。
- `daily.<指标>.current` 和 `previous` 分别从本期、上期首日开始，按自然日对齐。无记录为 `null`，不插值；明确的 0 保留。运动按开始日合计分钟，未记录训练不等于确认休息。心率按样本平均，睡眠按醒来日统计主睡眠的平均分钟数（不含小睡）；区间报告、趋势和个人基线沿用同一日值。同步期间可能读到不同批次，需一致对照时请在同步完成后刷新。
- Agent 可先调 `get_data_coverage({"include_fields":true,"data_types":["workouts","body_measurements"]})`，或访问 `GET /api/coverage?include_fields=true`。新增的 `field_counts` 是当前账号本地各数值字段的非空**行数**，不是有效天数；步数需满足记录标记，其他字段可能含历史默认值。只统计已有表数据，不联网，不代表设备或云端一定支持某字段。
- 只问步数时用 `get_health_context({"metrics":["steps"],"days":30,"detail":"compact"})`，无需读取睡眠、心率等无关表；`full` 只保留所选指标之间的关联。`query_workouts` 的 `compact` 只返回类型、开始时间、时长及有记录的距离、热量；可用 `fields` 指定其他字段。

### 查看趋势（当前源码）

总览页用一次 `GET /api/dashboard?start_date=2026-04-06&end_date=2026-04-12&compact=true` 取回结束日快照、五条日趋势和覆盖证据。精简模式只计算首页使用的日均步数、最低血氧、平均压力和个人步数基线。省略 `compact` 仍返回完整区间报告和个人洞察。鉴权与独立接口相同；同步期间如需比较同一批次的数据，请等同步结束后刷新。

连续调整长区间时，心率、血氧和压力查询可复用按月统计。区间报告的平均值按样本数加权，不是各月平均值的平均。缓存仅在当前进程中生效，写入、清缓存或过期后需重算；关闭缓存或缺少时间索引时不拆月。无需升级数据库。

在「趋势」选择按周或按月，步数、距离、活动消耗、睡眠时长、运动时长和运动消耗可切换「合计 / 有效日均」。日均只除以该周期有值的日期数；上方「各周期平均」对图中各点等权，不是全区间日均。按日主图留出缺测位置，超过 3,660 天的视图将连续缺口压缩为一个标记。

`GET /api/metric-series?metric=steps&granularity=week&aggregation=avg&start_date=2026-04-06&end_date=2026-04-12` 仍返回 `data` 数组；新增 `evidence.steps`，其中覆盖率按天计，不是按图中的周数计。静息心率只用实测的 `sample_type=resting`，无静息样本时返回空序列（`source=none`）。查询全部心率样本请用 `avg_heart_rate`。缩放日期范围不会改变同一天的数据来源。

### 运动热量与心率：Agent 应如何读数

- **先看字段，再说总量。** 一次 60 分钟运动没有热量读数：`workout_count=1`、`workout_minutes=60`、`workout_kcal=null`。有读数的 0 千卡保留。只记录了部分热量时，显示已知小计，标记 `quality=partial`，不计算该字段的跨期变化率。即便一天内只有一笔缺热量，也不能把整天的热量当完整。旧库已经丢失的零值无法从空值还原，不做批量回填。
- **证据路径。** 区间报告看 `evidence.workout_kcal`，`get_health_context` 看 `evidence.workouts.fields.workout_kcal`。其中 `coverage` 按天计，`field_coverage` 按次计（`observed_records / total_records`），无运动时字段比例为 `null`。例如 3 次仅 2 次上报、合计 350 千卡，应写“有热量记录的 2/3 次运动共 350 千卡”。全缺为 `source=field_missing`。趋势的部分小计还提供每个点的字段覆盖。
- **没有运动 vs 没有数据。** 已确认无运动的日期，合计为 0，`aggregation=latest` 无点，`synced_empty_days` 与 `not_applicable_days` 分别说明已同步空日和不适用天数，不记缺失。最新一笔缺热量时不拿上一笔充数。普通 MCP 的 `query_workouts(detail="summary")` 也返回结构化证据；`count` 仅表示筛选命中的记录数。筛选无匹配不证明当天没有其他运动。
- **70 和 80 的区别。** 周一静息 60、60、60，周二 100。区间报告和 `get_health_context` 按样本平均为 70 bpm（`weighting=sample`）。静息趋势默认先求日均，再按有效日等权，周/月为 80 bpm（`weighting=day`）。趋势的 `day_mean` 与 MCP 摘要均值在分桶前计算，残周不加权为整周。旧版的实测日最低值可显式指定 `aggregation=min`；`get_heart_rate_summary` 的 `resting_bpm` 仍为当日实测静息最低值。
- **一次只查需要的组。** 例如 `get_health_context({"metrics":["workouts","heart_rate"],"start_date":"2026-04-06","end_date":"2026-04-07","compare":"none","detail":"summary"})`。心率主值始终为静息，全部样本均值在 `metrics.heart_rate.avg_heart_rate` 中单列。只读 Agent 仍为 5 个工具，不开放原始运动明细。

### 可信同步：步数口径、升级与重试

- **0 步不是缺失。** 日均步数以实际有步数的设备测量日为分母，包含明确记录的 0 步。例：7 天内记录了 0 和 6000 步，其余 5 天未记录步数（即使其中某天有热量），则日均是 3000、有效 2 天、缺失 5 天。总览显示最近 7 天，报告以传入区间为准；报告的 `activity_days` 包含非步数活动，步数覆盖请看 `steps_days` 和 `steps_missing_days`。
- **日期与比较。** 覆盖率分母只取已经结束的日期。今天即使有值仍为进行中，不算缺测；未来既不算缺测也不算有效。跨今天的范围另列 `complete_days`（已结束且有值）、`in_progress_days`、`future_days`、`denominator_days`，`observed_days` 可包含今天；分母为 0 时 ratio 用 0 占位。两期各自完整且上期非零才展示变化率。按本地日历分日，跨时区旅行未重新归一化。
- **运动零值。** 整段无训练，只有每天都在日终后成功拉取过运动时才返回 0（`synced_empty`）；未证实或只同步部分返回 `null`（`no_sync_evidence` / `partial_sync`）。有记录则显示已记录合计，不推断缺失部分。零是云端未返回训练，不等于没有活动。
- **从 1.0.0 升级。** 停止旧进程、备份数据库及凭据库，再打开新版本。schema v9 离线迁移：保留原记录时间，新增按用户和类型隔离的成功日期；正常空段推进 `completed_through`，不制造记录，边界日仍回看。旧库没有完整日凭据，按未知处理；补缺模式不推进增量游标。API Key 转为前缀和摘要，已有 Key 与凭据库地址保持有效。旧副本和 WAL 仍可能含明文，若曾外泄须吊销重发。回退应用需恢复匹配旧版本的备份，不要让新旧进程共用同一库。
- **旧库离线升级。** SQLite schema v7 只新增可空的来源标记；不覆盖历史步数、记录或时间戳，也不联网回填。旧正步数仍有效，无法确定来源的旧 0 按未知处理，直到重新同步得到明确的步数。日汇总、活动导出的 JSON `steps` 对未知返回 `null`，CSV 保留原列、未知为空；真实的 0 仍输出为 `0`。
- **不完整不是成功。** 缺少下一页游标、游标不前进或成功响应缺少必要结构时，受影响数据块为 `incomplete`（`error_code: incomplete_page`）；若已有其他块成功，汇总可能为 `partial`。失败块不写入记录和游标，已提交块保留。同步页显示未处理范围，并可从失败块继续到原定结束日期；重试是幂等的。明确的空结果仍算成功。尚未用真实小米账号验证各区域的上游响应。
- **给 MCP 的统计证据。** `get_health_overview`、`get_period_report` 和 `query_metric_series` 新增 `structuredContent`，普通模式和启用兼容开关的旧客户端仍可读取 JSON 文本。步数均值/总量及所请求的时间序列有 `evidence`：包含首尾日期、单位、有效/缺失天数和覆盖率。`data_through` 是区间内最后一个**有该指标**的本地日期（没有则为 `null`），不是云端同步游标。合法空结果不标记为错误。
- **跨午夜睡眠去重。** 同一账号同一睡眠的早期和完整版本可能出现在不同日期；重同步时按记录 ID 或有效入睡时刻合并，保留质量更高的版本。升级无需迁移；已有重复记录可重同步受影响的范围，不会在启动时批量改写。

---

## Docker / Linux 服务器部署

无桌面环境（无系统 keyring）的 Linux 服务器与 Docker 容器，通过环境变量提供主密钥即可启用 **AES-256-GCM 本地加密凭据库**（`secrets.enc`，`0600` 权限，绝不明文落盘）：

`--demo` 不使用真实凭据；单用户、只监听 `127.0.0.1` 且系统 keyring 可用时，可以省略应用的主密钥。未设置主密钥不会生成临时密钥或使用明文存储。绑定非回环地址、多人共享、或持久化／备份 Docker 凭据卷时，请配置稳定的强随机 `MI_FITNESS_SECRET_KEY` 或 `MI_FITNESS_SECRET_KEY_FILE`；对外监听还需配置访问 Key 与 Admin Key。密钥丢失且无备份时，旧凭据无法解密，需要重新初始化凭据库并运行 `setup`。

```bash
# 1. 创建 .env（或使用 docker-compose.yml）
cat <<'EOF' > .env
MI_FITNESS_SECRET_KEY=请替换为高强度随机主密钥
MI_FITNESS_API_KEY=请替换为访问密钥
MI_FITNESS_ADMIN_KEY=请替换为管理密钥
EOF

# 2. 启动（数据与加密凭据持久化在独立卷 /data）
docker compose up -d
```

详见 [docker-compose.yml](docker-compose.yml) 与 [.env.example](.env.example)。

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
