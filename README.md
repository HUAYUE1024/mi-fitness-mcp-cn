# Mi Fitness MCP CN

[![CI](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml/badge.svg)](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.6.5-orange.svg)](CHANGELOG.md)

**让 AI 读懂你的小米手环数据。** 把小米运动健康（Mi Fitness）里你自己的数据同步到本机 SQLite，再通过 **MCP / REST API / 命令行 / Web 仪表盘** 随时查询、分析、导出。数据不出本机。

> Local-first Mi Fitness (Xiaomi Band / Watch) data hub. Sync your own health data to SQLite, then ask Claude about it over MCP, or use the CLI, REST API and web dashboard.

<p align="center">
  <img src="docs/images/dashboard-overview.jpg" alt="Web 仪表盘总览（演示数据）" width="760">
</p>

<p align="center">
  <img src="docs/images/dashboard-sleep.jpg" alt="睡眠分析" width="380">
  <img src="docs/images/dashboard-insights.jpg" alt="健康洞察" width="380">
</p>

## 10 秒体验（不需要小米账号）

```bash
git clone https://github.com/HUAYUE1024/mi-fitness-mcp-cn.git
cd mi-fitness-mcp-cn
pip install -e '.[all]'
mi-fitness-mcp dashboard --demo      # 自动打开浏览器，里面是 90 天合成的演示数据
```

演示数据写在单独的 `demo.db`，不会碰你的真实数据。命令行同样支持 `--demo`：

```bash
mi-fitness-mcp overview --demo       # 今天的健康快照
mi-fitness-mcp report --demo         # 周报，并与上一周对比
```

```text
📅 2026-11-15 健康快照（演示数据）
==================================================
👣 步数      7,100   距离 4.83 km   活动消耗 293 kcal
😴 昨晚睡眠  7h39m   评分 96
❤️  心率      静息 56 bpm   最近 58 bpm
🫁 血氧 96%   🧠 压力 24
⚖️  体重      73.32 kg   BMI 23.7   体脂 20.9%

近 7 天：日均 7,407 步，最佳 11,205 步，7 天有数据，运动 5 次
```

## 能问 AI 什么

接入 MCP 后，直接用自然语言问 Claude（或任何支持 MCP 的客户端）：

- 「我今天状态怎么样？」→ `get_health_overview`
- 「帮我写这周的周报，和上周比有什么变化？」→ `get_period_report`
- 「我最近睡得规律吗？入睡时间波动多大？」→ `get_sleep_summary`
- 「这个月哪几天没数据？是没戴手环还是没同步？」→ `find_data_gaps`
- 「我的步数最高纪录是哪天？连续几天达标 8000 步？」→ `get_personal_records`
- 「画一下最近三个月的静息心率趋势」→ `query_metric_series`

## 功能

| | |
|---|---|
| **八类数据** | 每日活动、逐分钟心率与静息心率、睡眠（深/浅/REM/清醒分期）、运动、体重与体成分、血氧、压力、异常心跳 |
| **健康分析** | 周报/月报（对比上一期并标注数据覆盖）、睡眠规律度、心率区间、个人纪录与连续达标、数据缺口检测 |
| **四种入口** | MCP（20 个工具）· 命令行 · REST API · Web 仪表盘 |
| **Web 仪表盘** | 总览 · 趋势 · 睡眠 · 洞察 · 数据 · 同步 · 接入；响应式，暗色/亮色自动跟随系统 |
| **可靠同步** | 按 7 天分块、受控并发、增量游标、幂等事务；仪表盘刷新可接续查看进度，也可只重试失败段或补拉缺口 |
| **低延迟缓存** | 持久 SQLite 连接 + 复合索引 + 分层 TTL 缓存（历史不可变长 TTL / 当天短 TTL）+ Singleflight 防击穿 |
| **多账号隔离** | 数据按账号分库存放，API Key 绑定独立账号上下文 |
| **本地优先** | 数据与凭据只在本机（SQLite + 系统 keyring），除小米官方服务器外零第三方请求 |
| **中国区适配** | `--region cn`，同时支持 de / i2 / ru / sg / us |

> ⚠️ 非小米官方项目。云端接口为社区逆向所得，仅用于读取和分析**你自己的**健康数据，请遵守小米用户协议。接口可能因小米改版而失效。

## 安装

```bash
git clone https://github.com/HUAYUE1024/mi-fitness-mcp-cn.git
cd mi-fitness-mcp-cn
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e '.[all]'        # 全功能；只要 MCP + 命令行：pip install -e .
```

> 不想配环境？`pip install -e . && mi-fitness-mcp dashboard --demo`，浏览器打开的是合成数据演示界面，不连小米。

要求 Python ≥ 3.11。Linux 没有系统 keyring 时可 `pip install keyrings.alt`（会明文存储凭据，仅限无其它办法时）。

## 连接你自己的账号

**方式 A：扫码登录（推荐，无需浏览器 F12）**

```bash
mi-fitness-mcp dashboard
```

浏览器里点右上角「扫码登录」，用小米运动健康 / 米家 / 小米账号 App 扫码确认，即可自动发放 API Key。

**方式 B：手动配置 passToken**

浏览器登录 [account.xiaomi.com](https://account.xiaomi.com)，从 Cookie 取 `userId` 与 `passToken`：

```bash
mi-fitness-mcp setup           # 交互式，passToken 输入不回显
mi-fitness-mcp doctor          # 验证连通性
```

**同步数据**

```bash
mi-fitness-mcp sync --start-date 2026-01-01      # 首次：拉取历史
mi-fitness-mcp sync                              # 之后：从上次断点增量续传
mi-fitness-mcp sync --type sleep -v              # 只同步睡眠，逐块显示进度
mi-fitness-mcp status                            # 看本地库里各类型有多少数据
```

## 接入 MCP（Claude Desktop 等）

```json
{
  "mcpServers": {
    "mi-fitness": { "command": "mi-fitness-mcp", "args": ["serve"] }
  }
}
```

想先试试效果？把 `args` 改成 `["serve", "--demo"]`，AI 会读到合成的演示数据。

<details>
<summary><b>20 个 MCP 工具</b></summary>

| 类别 | 工具 |
|---|---|
| 连接与同步 | `get_connection_status` · `sync_data` · `get_sync_status` · `get_profile` |
| 原始数据 | `get_daily_summary` · `query_heart_rate` · `query_sleep` · `query_workouts` · `query_body_measurements` · `query_spo2` · `query_stress` · `query_abnormal_heart_beat` · `get_data_coverage` |
| 趋势 | `query_metric_series`（14 个指标，按日/周/月聚合） |
| 分析 | `get_health_overview` · `get_period_report` · `get_sleep_summary` · `get_heart_rate_summary` · `get_personal_records` · `find_data_gaps` |

原始心率/血氧/压力等高频样本工具在未传 `limit` 时默认安全上限 500 条（附带 `truncated` 与总数提示，防爆上下文）；`query_sleep` 默认按阶段汇总分期压缩体积（可传 `raw_stages=true` 取原始片段）；所有查询与状态工具支持可选 `force_refresh=true` 绕过内存缓存。

</details>

## 命令行

所有只读命令都不联网，并支持 `--json` 与 `--demo`。

| 命令 | 作用 |
|---|---|
| `status` | 本地库每类数据的记录数与覆盖范围 |
| `overview [--date]` | 某天的健康快照 |
| `report [--period week\|month]` | 周报/月报，并与上一期对比 |
| `records [--step-goal 8000]` | 历史个人纪录与连续达标天数 |
| `gaps [--type sleep]` | 找出缺数据的日期（没戴手环 / 没开监测 / 没同步） |
| `export --type sleep -o sleep.csv` | 导出 CSV（带 BOM，Excel 直接打开）或 JSON |
| `sync` · `setup` · `doctor` | 同步、配置凭据、诊断 |
| `serve` · `api` · `web` · `dashboard` | 启动 MCP、REST API、仪表盘，或一条命令全部启动 |

```text
$ mi-fitness-mcp report --demo
📊 2026-11-08 ~ 2026-11-14（7 天，演示数据）
   对比上一期 2026-11-01 ~ 2026-11-07
==================================================
总步数               51,120  (▼13.8%)
日均步数               7,303  (▼13.8%)
平均睡眠              452 分钟  (▲3.4%)
平均静息心率          56.7 bpm  (▼3.2%)
运动次数                 3 次  (＝0.0%)

😴 平均 23:23 入睡 / 07:14 起床，入睡时间波动 ±14 分钟，0 晚睡不足 6 小时
```

## REST API

```bash
mi-fitness-mcp api               # http://127.0.0.1:8321 ，交互式文档 /docs
```

| 分类 | 端点 |
|---|---|
| 原始数据 | `/api/summary` `/api/heart-rate` `/api/sleep` `/api/workouts` `/api/body-measurements` `/api/spo2` `/api/stress` `/api/abnormal-heart-beat` `/api/coverage` |
| 趋势 | `/api/metric-series?metric=resting_heart_rate&granularity=week` |
| 分析 | `/api/overview` `/api/report` `/api/sleep-summary` `/api/heart-rate-summary` `/api/records` `/api/gaps` |
| 同步与导出 | `POST /api/sync`（`background=true` 后台执行）· `GET /api/sync/{id}` · `/api/export?format=csv` |
| 鉴权 | `/api/auth/keys`（发放/列出/吊销）· `/api/auth/qr/*`（扫码登录）· `/api/status` |

```bash
curl "http://127.0.0.1:8321/api/report?start_date=2026-11-01&end_date=2026-11-07" -H "X-API-Key: mif_sk_..."
```

心率、血氧、压力和异常心跳的大范围导出可用 CLI 分批写盘，无需启动 REST 服务。例如：

```bash
mi-fitness-mcp export --type heart_rate --start-date 2026-01-01 --end-date 2026-11-30 -o heart-rate.csv
```

仪表盘在浏览器支持[原生文件选择器](https://developer.mozilla.org/en-US/docs/Web/API/Window/showSaveFilePicker)时，也能边下载边写入，其他浏览器仍可常规下载。需要用 REST 流式响应直接写文件时：

```bash
curl --fail "http://127.0.0.1:8321/api/export?data_type=heart_rate&start_date=2026-01-01&end_date=2026-11-30&format=csv" -H "X-API-Key: mif_sk_..." --output heart-rate.csv
```

鉴权分层：不带 Key 时用本机 `setup` 的凭据（仅建议本机）；设置 `MI_FITNESS_API_KEY` 后所有请求必须带 `X-API-Key`；管理端点（发放/吊销 Key、扫码登录）要求 `X-Admin-Key`（`MI_FITNESS_ADMIN_KEY`），未设置时只接受 127.0.0.1 调用。

## 架构

```mermaid
flowchart LR
    A[小米手环/手表] -->|蓝牙| B[小米运动健康 App]
    B --> C[小米健康云]
    C -->|RC4 + 签名<br/>逆向协议| D[SyncService<br/>分块 · 增量游标]
    D -->|批量 UPSERT| E[(本地 SQLite<br/>WAL)]
    E --> F[AnalyticsService<br/>报告 · 纪录 · 缺口]
    F --> G[MCP Server]
    F --> H[REST API]
    F --> I[CLI]
    H <--> J[Web 仪表盘]
```

```text
src/mi_fitness_mcp/
├── main.py              # CLI 入口（按子命令 Lazy Import）
├── constants.py         # 零依赖领域常量（数据类型、指标定义）
├── cache.py             # 可观测 LRU+TTL 分层缓存与异步 Singleflight
├── server.py            # MCP 工具注册表、紧凑序列化、样本安全上限与响应缓存
├── api.py               # FastAPI：数据/分析端点、Key 体系、扫码登录
├── web.py               # Flask 仪表盘与反向代理；前端资源在 web_assets/
│   ├── static/js/         # 手写 ES Module：lib/ 基础库 + views/ 七个页面
│   └── static/css/        # 设计令牌 + 布局 + 组件 + 图表样式
├── demo.py              # 合成演示数据，走真实存储链路（当日新鲜度快路径）
├── adapters/            # 小米云协议：连接池、DCL 重登锁、风控退避、RC4、分页
├── services/
│   ├── sync_service.py  # 受控并发 + 分块增量同步
│   ├── query_service.py # 列投影读取、单扫聚合与时间序列
│   └── analytics.py     # 周报、睡眠规律、个人纪录、缺口
└── storage/
    ├── schema.py        # 8 张表的声明式定义与复合索引（DDL、写入、过滤）
    └── __init__.py      # 线程局部持久 SQLite 连接、user_version 快路径、迁移与聚合
```

数据库与配置在系统用户目录（Linux `~/.local/share/mi-fitness-mcp/`，Windows `%LOCALAPPDATA%\mi-fitness-mcp\`），凭据在系统 keyring，都不在仓库里。从旧版本升级时，数据库会自动迁移，无需手动处理。

## 常见问题

<details>
<summary><b>心率/血氧/压力同步不到最新数据？</b></summary>

链路是「手环 → 手机 App → 小米云 → 本项目」。步数实时性最好；心率、血氧、压力的连续监测需要在小米运动健康 App 里开启（如「全天心率监测」），手环要保持佩戴。云端没有的数据本项目无法生成。可以用 `mi-fitness-mcp gaps` 看看是哪几天缺。
</details>

<details>
<summary><b>passToken 过期 / 同步报 401？</b></summary>

退出登录、改密码、在账号安全中心踢出设备都会让 passToken 失效。重新扫码登录，或重新运行 `setup`。
</details>

<details>
<summary><b>启动报错 <code>'Server' object has no attribute 'list_tools'</code>？</b></summary>

MCP SDK 2.x 移除了该 API，本项目固定 `mcp>=1.0.0,<2`。从旧版本升级后重新 `pip install -e .` 即可。
</details>

<details>
<summary><b>同步要多久？会重复入库吗？</b></summary>

首次全量按 7 天分块并受控并发（默认并发度 `3`，`MI_FITNESS_SYNC_CONCURRENCY` 可调，兼顾速度与小米风控退避）拉取，之后增量同步只拉最近几天。写入是幂等 UPSERT，重复同步安全且受云端缓存加速，同步结果会如实区分「新增 / 更新 / 未变」。
</details>

## 安全与隐私

**数据只进不出**：从小米云拉取你自己的数据到本地，除小米官方服务器外不与任何第三方通信，无遥测、无统计、无崩溃上报，所有查询断网可用。完整审计见 [docs/PRIVACY.md](docs/PRIVACY.md)。

- `passToken` 等同小米账号登录态，**切勿提交或泄露**；泄露后请到小米账号安全中心退出设备并重新登录
- 凭据与 API Key 密钥存系统 keyring（Windows DPAPI / macOS Keychain / Linux Secret Service）
- 数据库文件创建时权限收紧为仅当前用户可读写（类 Unix 系统）
- 服务默认只绑定 `127.0.0.1`，启用 CORS 本机限制与 Host 白名单，防恶意网页跨站读取和 DNS 重绑定。向局域网开放前务必设置 `MI_FITNESS_API_KEY` 与 `MI_FITNESS_ADMIN_KEY`
- 密钥比较使用恒定时间算法；按前缀吊销 Key 要求至少 12 位且唯一匹配
- 扫码登录端点允许扫码者把账号登录到你的服务器，务必保持管理鉴权开启

## 性能与调优

v0.6.5 将高频样本的流式导出扩展到 CLI 与支持原生保存的浏览器。CLI JSON 导出 25 万条合成心率时，峰值进程内存从 364 MiB 降到 47 MiB，输出与 v0.6.1 一致。

v0.6.1 在覆盖索引、批量写入和 SQLite 流式导出的基础上，修复同一时间戳的记录顺序、SQLite 参数上限和云端缓存计重；历史库里的短时段心率查询不再扫描无关旧记录。详见 [更新日志](CHANGELOG.md)。

- **全链路优化**：线程局部 SQLite 持久连接 + 复合索引 + 单扫 SQL 聚合；历史不可变区间（默认 3600s）/ 当天准实时（默认 120s）/ 云端探活（默认 60s）分层缓存与异步 Singleflight；`Semaphore` 受控并发同步与 `Retry-After` 全局冷却退避；MCP 紧凑 JSON、睡眠分期汇总与高频样本默认 500 条保护。
- **常用调优环境变量**（详见 [.env.example](.env.example)）：
  - `MI_FITNESS_SYNC_CONCURRENCY`：云端并发上限（默认 `3`，范围 `1~8`）
  - `MI_FITNESS_CACHE_ENABLED`：缓存总开关（默认 `1`，设为 `0` 关闭）
  - `MI_FITNESS_HISTORY_CACHE_TTL` / `MI_FITNESS_TODAY_CACHE_TTL` / `MI_FITNESS_HEALTH_CHECK_TTL`：三档缓存 TTL（秒）
  - `MI_FITNESS_DEFAULT_SAMPLE_LIMIT`：高频原始样本工具默认上限（默认 `500`，设为 `0` 不限）
- **复现基准测试**：

```bash
python tools/benchmark.py --mode mock   # 离线 Mock 模式（冷启动 / 冷热延迟 / HTTP 次数 / Payload 体积）
python tools/benchmark.py --mode mock --extended  # 全年数据、MCP stdio、REST/代理流式导出
python tools/benchmark.py --mode live   # 真实账号模式（需已完成 mi-fitness-mcp setup）
```

## 开发

```bash
pip install -e '.[all,dev]'
ruff check src tests     # 代码规范（CI 同款）
pytest -q                # 全部离线运行
python -m build
```

贡献前请看 [CONTRIBUTING.md](CONTRIBUTING.md)。`tools/probe_mifitness.py` 是协议探测脚本，`tools/benchmark.py` 是性能基准脚本。

## 免责声明

本项目与小米公司无关，接口为社区逆向成果，不保证持续可用。请仅用于读取和分析您自己的个人健康数据。

## License

[MIT](LICENSE) · 源自上游项目 [kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp)
