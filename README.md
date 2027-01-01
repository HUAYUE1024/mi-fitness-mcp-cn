<p align="center">
  <img src="docs/images/logo.svg" alt="Mi Fitness MCP Logo" width="84" height="84">
</p>

<h1 align="center">Mi Fitness MCP</h1>

<p align="center">
  <strong>把腕间流动的脉搏、深夜合眼的时刻与四季走过的山海，安静地留在自己的电脑里。</strong><br>
  本地优先的小米运动健康数据中枢 · 沉浸式年度报告 · 单端口 Web 仪表盘 · MCP 服务端<br>
  中文文档 · <a href="README.en.md">English Documentation</a>
</p>

<p align="center">
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml"><img src="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/mi-fitness-mcp/"><img src="https://img.shields.io/badge/PyPI-mi--fitness--mcp-blue.svg" alt="PyPI"></a>
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/pkgs/container/mi-fitness-mcp-cn"><img src="https://img.shields.io/badge/Docker-GHCR-2496ED.svg" alt="Docker"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.1.8"><img src="https://img.shields.io/badge/release-v1.1.8-d4a664.svg" alt="Release v1.1.8"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT License"></a>
</p>

<p align="center">
  <a href="#30-秒零配置体验">30 秒预览</a> ·
  <a href="#年度健康报告岁末长信">年度健康报告</a> ·
  <a href="#统一单端口-web-仪表盘与-rest-api8321">Web 仪表盘</a> ·
  <a href="#接入你的小米账号三步上手">三步接入</a> ·
  <a href="#接入-ai-与-personal-agent">AI / MCP</a> ·
  <a href="#数据主权服务器部署与安全边界">服务器与隐私</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

> **最新正式版 [`v1.1.8`](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.1.8)**：修复周/月运动时长因热量缺测而消失、周摘要对比预览失败的问题。个人 Agent 减少重复读取，可单独复制不含健康数据的提示词。

> **升级前请备份**：从 1.1.7 升级沿用 SQLite v14，无需再次迁库。更早的库在首次可写打开时离线迁移。请先停止旧服务和 Agent，完整备份数据库（含 WAL）、配置及凭据库。不支持 v14 的旧程序无法直接打开升级后的库。

<p align="center">
  <img src="docs/images/demo.gif" alt="Mi Fitness MCP v1.0.26 年度报告与本地 Web 仪表盘动态预览" width="820">
</p>

---

## 30 秒零配置体验

首次拉取包或镜像需要联网；以下演示全部基于合成数据运行，**不登录小米账号，不读写你的真实数据库**：

```bash
# 1. 打开 2026 合成示例「年度健康报告」（零外链、约 79 KB 单文件网页；省略 --year 则演示当年）
uvx --from "mi-fitness-mcp==1.1.8" mi-fitness-mcp annual --demo --year 2026 --open

# 2. 启动单端口本地 Web 仪表盘（http://127.0.0.1:8321）
uvx --from "mi-fitness-mcp[all]==1.1.8" mi-fitness-mcp dashboard --demo

# 3. Docker 一行体验（需先在当前终端设置 MI_FITNESS_API_KEY，并在接入页填入同一密钥）
docker run --rm -p 127.0.0.1:8321:8321 -e MI_FITNESS_API_KEY -e MI_FITNESS_DEMO=1 ghcr.io/huayue1024/mi-fitness-mcp-cn:latest
```

| 你想怎么用 | 推荐入口 | 说明 |
| --- | --- | --- |
| **年度回顾 · 仪表盘 · 永久备份** | `annual` · `dashboard` · `export` | 本地 SQLite 落盘 8 类数据 + 日内活动明细，断网照常看报告、查图表、导出 CSV/JSON |
| **本地 AI 助手**（Claude / Cursor / Codex） | `serve --agent` 或 `serve` | 默认 6 工具严格只读（`mode=ro`）；完整模式 26 工具含日内活动明细、年度报告导出与同步 |
| **云端轻聊 Agent**（Dot / Muse / Grok Bot） | `brief` · 网页「给 Agent」 | 生成精简、可审阅的文字或 `mi-fitness.brief.v1` JSON 摘要后粘贴 |
| **NAS / Linux 自托管** | Docker Compose + 可信反代 | 内置 AES-256-GCM 加密凭据库与 HTTPS 反向代理引导 |

---

## 年度健康报告：岁末长信

> 把冷冰冰的时间戳与读数，还给原本的温度——有清晨微光里的步履，也有子夜之后才肯放下的灯火。

<p align="center">
  <img src="docs/images/annual-moonlight.jpg" alt="年度健康报告 · 月色液态玻璃封面" width="265">
  <img src="docs/images/annual-sleep.jpg" alt="年度健康报告 · 24 小时作息钟与睡眠分期" width="265">
  <img src="docs/images/annual-persona.jpg" alt="年度健康报告 · 晨雾素笺玻璃与年度人格" width="265">
</p>

一份纯本地、零外链的沉浸式健康手记（2026 示例约 79 KB 单文件 HTML）。内置 **「月色液态玻璃」** 与 **「晨雾素笺玻璃」** 双主题、桌面顶部 / 手机底部悬浮章节导航与减弱动态适配；所有文字、图表与人格完全来自本机 SQLite 的真实记录——缺测留白，从不虚构，也不把未记录伪装成零。

### 你会翻开怎样的七幕回忆

| 章节 | 真实挖掘内容 | 视觉呈现与统计边界 |
| --- | --- | --- |
| **序章 · 岁序留痕** | 全年记录日、起止区间、可用维度与时区注脚 | 液态玻璃封面 + 记录覆盖环，支持当年进行中与稀疏数据自然降级 |
| **第一章 · 步履山河** | 总步数、累计里程、最远一日、连续达标与 7 日星期节律 | 12 月交互柱图（支持触控与方向键）+ 星期节律 + 53×7 时光热力图 |
| **第二章 · 夜色与梦境** | 累计安眠小时、平均入睡/醒来、最晚合眼夜、最早迎晨日、连续 ≥7h 好眠、周末补觉与分期占比 | 24 小时作息钟 SVG + 18:00–06:59 入睡分布 + 按醒来日去重的主睡眠口径 |
| **第三章 · 炽热时刻** | 专项运动次数、时长、偏爱项目、偏爱时段、最佳月份与最久奔赴 | 12 月运动脉冲 + 项目偏好横条，区分已确认零运动与未同步空窗 |
| **第四章 · 脉搏与呼吸** | 实测静息心率（有效日等权）、最低静息日、最从容之月、最高心跳、压力分布、血氧与体重轨迹 | 月度静息脉搏曲线（缺测月断开不插值）+ 心率强度织带 + 压力三段光带 |
| **第五章 · 四季与拾遗** | 春夏秋冬四季实测剖面（步数、睡眠、运动与静息脉搏）+ 2–6 枚真实日期签 | 四季液态玻璃象限 + 信笺票根排版，每一张皆出自本机真实记录 |
| **终章 · 年度健康人格** | 由真实多维指标透明推导的 **8 类年度健康人格**、诗意短句与可核验依据 | 专属人格色氛围 + 几何矢量徽章 + 一键本地绘制 `1080 × 1920` 纪念海报 PNG / 打印 PDF |

### 八枚年度健康人格（完全由真实数据推导）

| 人格 | 岁末注脚 | 人格 | 岁末注脚 |
| --- | --- | --- | --- |
| **守夜观星人** | *在城市熄灯之后，替自己留着一段安静的余白* | **深海好眠家** | *懂得在夜色深处松开白日的弦，让醒来轻盈如初* |
| **逐晨行者** | *习惯在微光里启程，把一年走成匀净的节拍* | **静水守心人** | *外界喧嚣流转，你的脉搏却始终像微风拂过的深潭* |
| **踏风远行者** | *用一次次心跳的起伏，丈量四季的风与远方* | **四季律动者** | *有张有弛，顺时而动，与身体温和相伴的一年* |
| **丈量大地的人** | *不急于奔跑，却一步一印，把街巷走成了版图* | **初光记录者** | *长卷才刚刚落笔，已留下的每一页都值得珍藏* |

### 三种打开方式

```bash
# 1. 命令行：终端诗意摘要 / 离线液态玻璃单文件网页
mi-fitness-mcp annual --demo --open                         # 预览当年截至报告日的合成示例
mi-fitness-mcp annual --year 2026 --open                    # 打开你自己的 2026 年度报告
mi-fitness-mcp annual --year 2026 --theme paper -o 2026.html # 导出晨雾素笺玻璃单文件，断网可看
mi-fitness-mcp annual --year 2026 --json                    # 输出结构化 JSON
```

- **Web 仪表盘**：打开「洞察」页顶部卡片，选择年份与「月色液态玻璃 / 晨雾素笺玻璃」主题，点击 **「沉浸预览」** 或 **「保存离线版」**（对应只读 REST 接口：`GET /api/annual-report` 与 `GET /api/annual-report/html`）。
- **MCP 对话**：完整模式调用 `get_annual_report` 工具或 `annual_review` 提示词（默认 `summary` 返回指标、证据与各章首段，不把整份 HTML 塞进上下文；显式传 `save_html=true` 才写本地文件并返回路径，同名会替换）。只读 `--agent` 下的 `annual_review` 提示词自动改用 `get_period_report` 与按月趋势，不写文件。

<details>
<summary><strong>展开：年度报告交互操作、读数口径与缺测边界</strong></summary>

- **浏览与导出**：点「翻开这一年」或章节导航（宽屏置顶、手机置底）跳转。在「步履」中点按月柱，或用 Tab 聚焦后按左右方向键查看当月累计步数与记录天数；点热力图或拖动「日期游标」逐日查看。右上角可随时切换主题与动效开关（自动遵循系统「减弱动态」）。图表进入视野才展开，数值直接呈现真实值。终章支持本地绘制 `1080 × 1920` 海报 PNG 或打印 / 存为 PDF；文件均在本地生成且不上传，分享前请自行检查个人健康信息。
- **覆盖环与步数口径**：封面覆盖率是「任一健康维度有记录的日期 / 已过日期」，不是健康评分，也不代表每项指标均完整。月柱图中的 `0` 表示设备确实记录了零步，短横线表示缺失；选中月份可区分「未记录」与「尚未到来」。最低步数包含设备明确记录的 `0`；活动距离不要求同日有步数。
- **睡眠口径**：全天净睡眠含小睡与分类未知片段；「最长一夜」、主睡眠日均与连续 ≥7 小时按醒来日合计去重后的主睡眠。作息钟与评分取当日净睡贡献最多的主睡片段，入睡分布仅统计当地时间 `18:00–06:59`。分期覆盖率是有分期时长占记录总时长的比例，而非完整夜数。
- **运动、心率、血氧与体重**：无运动记录时，仅已同步确认的日期计 `0`，未确认月份返回 `null`；里程与热量记录率见 `evidence.workouts.fields`。全部心率与血氧按样本加权统计，静息心率仅取实测静息样本并按有效日等权。跨时区体重首末按实际时刻排序。
- **演示库提示**：CLI `annual --demo` 使用全年合成演示库，而 `dashboard --demo` / `serve --demo` 默认使用近 90 天演示库；横向比对口径时请使用同一份数据。

</details>

---

## 统一单端口 Web 仪表盘与 REST API（`8321`）

仪表盘与 REST API 运行在**同一个 FastAPI 进程与同一端口 `8321`**，内置本地 `Chart.js`，断网照常流畅浏览：

<p align="center">
  <img src="docs/images/dashboard-overview.jpg" alt="健康总览" width="265">
  <img src="docs/images/dashboard-sleep.jpg" alt="睡眠分期" width="265">
  <img src="docs/images/dashboard-insights.jpg" alt="健康洞察与年度报告" width="265">
</p>

```bash
mi-fitness-mcp dashboard       # 启动 http://127.0.0.1:8321 并自动打开浏览器
```

| 入口 | 地址 |
| --- | --- |
| Web 仪表盘（含「洞察 → 年度健康报告」） | `http://127.0.0.1:8321/` |
| REST API（直连本地 SQLite，无代理跳转） | `http://127.0.0.1:8321/api/overview` · `/api/activity-samples` · `/api/annual-report` 等 |
| 交互式 OpenAPI 文档 | `http://127.0.0.1:8321/docs` |

### 区间报告与 Personal Agent

在「洞察」页顶部可直接预览或导出**年度健康报告**；下方区间报告支持步数、运动时长、心率与睡眠四图切换、上期虚线对照、触屏/键盘逐日滑动、一键打印 PDF，以及「给 Agent」精选摘要复制（支持对话摘要与 `mi-fitness.brief.v1` JSON 两种格式）。

<details>
<summary><strong>展开：统计口径、智能补缺、SQLite v14 离线维护与升级指南</strong></summary>

- **展示与可比变化分离**：曲线保留今天实时读数，但同比/环比变化仅使用两期对齐的已结束日（运动另排除上传宽限期），缺测不补零，明确记录的 `0` 步与 `0` 千卡完整保留。
- **日内步数与热量明细（[#17](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/17)）**：同步 `daily_activity` 时自动按 30 分钟桶对手机/手环多源 `sid` 去重并持久化分钟级记录到 `activity_samples` 表（同批观测按字段汇总，不增加云端请求）；支持 `GET /api/activity-samples?granularity=30m|hour|minute`、MCP `query_activity_samples` 与 `export --type activity_samples`。
- **有日报，没分钟数据？** 旧库升级不会生成历史分钟记录。用 `get_data_coverage` 同查 `daily_activity` 和 `activity_samples`，并指定起止日。只有日报的日期不再算作明细已同步；如需补拉，请确认备份后执行 `mi-fitness-mcp sync --type daily_activity --start-date YYYY-MM-DD --end-date YYYY-MM-DD`。智能补缺只查整日缺口；云端是否仍保存明细取决于上游。
- **运动趋势**：只有部分休息日得到同步确认时，不将整周或整月显示为零。完整空区间和实际记录的零值仍可见。
- **睡眠双口径**：主睡眠按醒来日用于作息规律与夜间分析；全天总睡眠汇总主睡眠、小睡及未知分类片段并跨设备去重；周/月睡眠趋势默认按有效日等权均值（需合计请选「合计」或传 `aggregation="sum"`）。分期仅统计实际有分期的记录，不把缺失分期伪造成 0 分钟深睡。
- **静息心率与运动热量**：静息心率只采用实测 `sample_type=resting` 且按有效日等权；运动热量附带 `field_coverage` 记录率，不把缺失热量当作 0 千卡。
- **智能补缺**：在「洞察 → 数据缺口」或 `POST /api/sync` 传 `gaps_only: true`（限 1–90 天核心 5 类）仅拉取整日无记录区间，不移动常规增量游标。
- **离线数据库维护**（支持 v7–v14，不复制凭据或 Key，不自动覆盖原库）：
  ```bash
  mi-fitness-mcp database check   --source health.db
  mi-fitness-mcp database backup  --source health.db --output backup.db
  mi-fitness-mcp database restore --source backup.db --output restored.db
  ```
- **升级与回退：SQLite v14**：先停掉旧服务及 Agent，备份完整数据库（含未合并的 WAL）、配置和凭据库，并预留重建两张活动表及索引的空间。上面的健康数据备份不包含凭据，不能代替原版本完整快照。先运行 `mi-fitness-mcp doctor --offline` 核对路径与版本；首次用新版可写方式打开时，SQLite 在同一事务内离线迁移。再核对版本、重启只读 Agent。只读查询和 doctor 不升级。回退到不支持 v14 的版本时需恢复升级前快照。从 ≤v11 升级的既有 Key 默认迁为只读。
- **缺测与实测 0**：旧库的活动距离和活动热量 0 可能是默认值，升级时在日表和分钟表中按未知（`NULL`）处理，保留行、正值、步数记录标志与游标。不自动联网补算。新版按设备实际字段判断，明确上报 0 仍是 0；只累计有值记录，全缺返回空，不能据此推断下降。旧的混合来源没有独立热量设备标识，不猜测其归属。
- **同步与查询**：上次成功后若重刷失败，保留原数据，但未解决的失败日不再证明“无运动”；覆盖率返回 `partial` 和 `failed_days`，成功重试后恢复。主睡眠与全天占比都不分配冲突分钟。普通 MCP 与 `--agent` 均拒绝未声明参数（`invalid_argument`），请使用 `start_date` / `end_date`。

</details>

---

## 接入你的小米账号（三步上手）

### 第一步：安装

```bash
# 方式 A：uv tool 全局安装（推荐）
uv tool install --force "mi-fitness-mcp[all]==1.1.8"

# 方式 B：pip 安装
pip install -U "mi-fitness-mcp[all]"

# 方式 C：源码安装
git clone https://github.com/HUAYUE1024/mi-fitness-mcp-cn.git
cd mi-fitness-mcp-cn && pip install -e ".[all]"
```

> 仅使用 MCP、命令行与年度报告可省略 `[all]`（不需要 Web 仪表盘时无需 FastAPI / Uvicorn）。要求 Python ≥ 3.11。

### 第二步：登录账号

#### 在终端扫码（推荐）

无需启动 Web 服务、无需配置管理员密钥，也不会把登录链接传给任何第三方二维码网站（源码目录执行请加 `uv run --locked` 前缀）：

```bash
mi-fitness-mcp --version              # 确认当前终端版本
mi-fitness-mcp setup                  # 回车选扫码，2 选密码，3 输入已有凭据
mi-fitness-mcp setup --qr --region cn # 直达扫码（cn 为默认区域）
```

1. 在 UTF-8 / ANSI 交互终端中执行（SSH 请分配 TTY：`ssh -t`）。无桌面 Linux 服务器请先配置 `MI_FITNESS_SECRET_KEY_FILE`（见下方[无桌面凭据库与反代配置](#服务器部署反向代理与-403-排查)），已有主密钥切勿覆盖。
2. 手机打开「设置 → 小米账号」扫一扫确认。二维码直接从小米官方下载，在内存中由 Pillow 转为终端字符；拒绝重定向、管道与 `TERM=dumb`。请勿分享终端截图或录屏。
3. 扫码确认后先核验运动健康会话与账号一致，再保存最新凭据并**替换本机默认登录**；不签发 API Key、不自动同步、保留原数据库。保存后请重启已有 MCP 进程。
4. `--region` 对应账号所属区域而非代理出口。仅在遇到**无法确认区域**时核对代理后加 `--allow-unconfirmed-region` 重试；明确的区域冲突仍会被拒绝。

#### 其他登录方式

- **本机 Web 仪表盘一键解锁**：单人本机直接运行 `mi-fitness-mcp dashboard`。未设静态密钥时，默认回环启动会自动打开并解锁浏览器（`--no-browser` 时在「接入」页输入交互终端输出的本次会话口令，最长 24 小时有效，重启失效）。
- **账号密码登录**：运行 `mi-fitness-mcp login --region cn`（支持手机号 / 邮箱 / 小米 ID，密码不落盘、不写日志，支持官方二次验证页续接）。
- **已有 `user_id` 与 `passToken`**：运行 `mi-fitness-mcp setup` 选择第 3 项，隐藏输入写入加密凭据库。

<details>
<summary><strong>展开：静态密钥模式、代理兼容扫码、二次验证与认证边界说明</strong></summary>

- **静态密钥模式**：非回环监听（含 Docker）与反代模式必须配置不同的强随机 `MI_FITNESS_API_KEY` 与 `MI_FITNESS_ADMIN_KEY`（仅设后者无法打开管理/扫码接口）：
  ```powershell
  $env:MI_FITNESS_API_KEY = Read-Host '输入访问密钥' -MaskInput
  $env:MI_FITNESS_ADMIN_KEY = Read-Host '输入独立管理密钥' -MaskInput
  mi-fitness-mcp dashboard
  ```
- **外部 Key 默认只读**：未解锁浏览器扫码/密码登录默认签发严格只读 Key（`["read"]`），勾选「同时授予此登录 Key 同步权限」（`grant_sync=true`）才签发 `["read", "sync"]`；本机已解锁会话继续 `issue_key=false` 直接更新默认登录。
- **状态查询与限流**：`GET /api/status` 默认 `deep=false` 仅返回本地会话状态；主动探测云端需 `?deep=true` 且数据库签发 Key 须含 `sync` 权限。`rate_limit_rpm` 按 Key、按进程滚动 60 秒统计。
- **代理兼容扫码与 SOCKS**：内置 [HTTPX SOCKS](https://www.python-httpx.org/advanced/proxies/) 支持，代理配置有误不会静默直连。遇到 `dc=ak` 等无法确认区域的票据时，Web 勾选「代理兼容扫码」或调用 `POST /api/auth/qr/start?region=cn&allow_unconfirmed_region=true` 并在扫码后核验会话与账号一致。
- **扫码取消**：关闭、换页或失败时自动调用 `POST /api/auth/qr/cancel` 释放待确认票据；已进入提交阶段不会回退或重发 Key。
- **二次验证**：交互终端（或 `login --no-browser`）与 Web 表单会打开经校验的小米官方验证页；确认后回到原终端/表单重输一次密码（单进程限续接一次、5 分钟内有效）。图形验证码请改用扫码。
- **端口能力边界**：`8321` 端口提供 Web 仪表盘与 REST API，暂不提供 Streamable HTTP MCP；MCP 当前仅支持本机 stdio（`mi-fitness-mcp serve`）。库对象 `Config` / `MiFitnessCloudAdapter` 维持 `region="ru"` 兼容默认，CLI / Web 扫码默认 `"cn"`。

</details>

### 第三步：同步与排查

```bash
mi-fitness-mcp doctor                                # 检查代理、凭据与运动健康会话
mi-fitness-mcp sync                                  # 增量同步（支持 --start-date / --end-date / --type）
mi-fitness-mcp status                                # 查看本地数据量与覆盖区间（不联网）
mi-fitness-mcp doctor --diagnose sleep --days 14     # 睡眠专项只读脱敏诊断（可加 --offline / --json）
```

> **今天按哪个时区？** 报表优先使用 `MI_FITNESS_TIMEZONE`，其次 `config.json` 的 `timezone`，默认 `UTC`（Docker Compose 默认 `Asia/Shanghai`）。中国区用户建议为 CLI 与 MCP 宿主统一配置 `MI_FITNESS_TIMEZONE=Asia/Shanghai` 后重启。切换时区不会重写历史记录，混合时区睡眠会保守去重并标注不确定性。

---

## 接入 AI 与 Personal Agent

### 你能直接问 AI 什么？

- **「我最近一周状态怎么样？和上周比有哪些变化？」** *(只读 / 完整通用)* → 自动按已结束可比日汇总步数、睡眠、静息心率、运动与体重
- **「我最近一个月入睡规律吗？有没有明显偏离个人基线的几天？」** *(只读 / 完整通用)* → 结合 30/90 天个人基线与显著偏离筛选
- **「这半年的静息心率和睡眠趋势怎么走？」** *(只读 / 完整通用)* → 按日 / 周 / 月输出 16 项指标时间序列，缺测留空不插值
- **「帮我回顾 2026 年的整体健康变化」** *(只读 / 完整通用)* → 触发内置 `annual_review` 提示词（只读模式基于区间汇总与月度趋势）
- **「帮我生成 2026 年度健康报告，并导出离线液态玻璃网页」** *(完整模式)* → `get_annual_report(year=2026, save_html=true)`
- **「查一下这个月哪几天没数据，以及我历史步数最高是哪一天」** *(完整模式)* → `find_data_gaps` / `get_personal_records`

### 客户端与运行模式选择

先区分**执行位置**：能在保存数据的本机启动子进程，用本机 stdio MCP；仅在云端运行的对话平台，用 `brief` 或网页「洞察 → 给 Agent」复制你审阅过的受控摘要（`127.0.0.1:8321` 不是远程 MCP 地址）。

| 运行模式 / 客户端 | 开放能力 | 适用场景 |
| --- | --- | --- |
| **只读 Agent 模式** `serve --agent`（默认推荐） | **6** 只读分析工具 + **5** 提示词；`mode=ro` 不碰云凭据（可选 `--allow-recent-sync` 加第 7 个受限同步工具 `sync_recent`） | Claude Desktop / Cursor / Codex 日常健康问答 |
| **完整模式** `serve` | **26** 工具（含 `query_activity_samples` 日内明细、`get_annual_report` 离线导出、原始明细、个人纪录与云同步）+ **5** 提示词 | 需要查询分钟/30分钟活动明细、导出年度报告 HTML 或由 AI 触发同步（勿与 `--agent` 同时挂载） |
| **云端 Agent**（Dot / Muse / Grok Bot） | `mi-fitness-mcp brief` 或网页「洞察 → 给 Agent」 | 手机或网页端粘贴审阅后的精简文本 / JSON 摘要 |

### 给个人 Agent 设置提示词

- **本机 MCP**：重启服务并让客户端重新连接。握手的 `instructions` 会根据只读、允许近期同步、完整或演示模式给出不同指引。客户端是否采纳取决于宿主；这不会更改客户端的全局设置或授予权限。
- **Dot / Muse / Grok Bot 等纯聊天入口**：打开「洞察 → 给 Agent」，把格式选成「系统提示词」，点「复制提示词」，粘贴到自定义指令或对话开头。提示词不含数据。切回「对话摘要」或 JSON，勾选需要的指标，检查预览后再单独分享。

试问：“最近 7 天睡得怎么样？有几晚有记录？分期够不够判断深睡？”只查睡眠可用 `sleep_audit`（默认截至昨天）。需要对比时再问“与上期相比，可比的日期有哪些？”如果今天的日期与手机不同，先核对响应的 `timezone`；可为 MCP 进程显式设置 `MI_FITNESS_TIMEZONE=Asia/Shanghai` 后重启。生成时间不等于最后一条记录的日期。

### 快速配置本机 MCP

在客户端的 `mcpServers` 中任选一种配置（演示配置见 [mcp-server-config.example.json](mcp-server-config.example.json)，真实只读配置见 [mcp-server-config.local.example.json](mcp-server-config.local.example.json)；GUI 客户端若找不到命令，可将 `command` 改为 `uvx` 并配 `["mi-fitness-mcp", "serve", "--agent"]`）：

```json
// 推荐：严格只读 Agent 模式（6 工具 + 5 提示词，不加载小米凭据）
{
  "mcpServers": {
    "mi-fitness": {
      "command": "mi-fitness-mcp",
      "args": ["serve", "--agent"]
    }
  }
}
```

```json
// 完整模式（26 工具 + 5 提示词，支持 query_activity_samples、get_annual_report 与完整同步）
{
  "mcpServers": {
    "mi-fitness": {
      "command": "mi-fitness-mcp",
      "args": ["serve"]
    }
  }
}
```

- **本机 Codex**：`codex mcp add mi-fitness -- <Python绝对路径> -I -m mi_fitness_mcp serve --agent`（撤销用 `codex mcp remove mi-fitness`）。
- **命令行简报**（可配合本地或云端 Agent）：
  ```bash
  mi-fitness-mcp brief --demo --morning                              # 晨报（醒来日主睡眠 + 昨日步数/静息心率 + 30 天基线）
  mi-fitness-mcp brief --days 7 --metrics steps sleep                # 7 天精简 JSON
  mi-fitness-mcp brief --days 7 --metrics sleep --sleep-scope total  # 全天总睡眠（含小睡与未知分类）
  ```

<details>
<summary><strong>展开：只读 6 工具清单、5 个内置提示词、个人基线偏离门槛与 <code>sync_recent</code> 细则</strong></summary>

| 只读工具 | 典型用途 |
| --- | --- |
| `get_health_context` | 一次调用汇总多指标当前值、上期对比与 30/90 天基线（支持 `compare="none"`、`include_baseline`、`sleep_scope="total"`） |
| `get_data_coverage` | 查看覆盖区间、逐日同步凭据状态（`complete`/`partial`/`unknown`/`future`）、字段非空数及进程 `runtime.build_commit` |
| `get_period_report` | 自定义区间与等长上期对照（Agent 图表限 31 天，支持 `compare="none"`） |
| `query_metric_series` | 16 项指标按日 / 周 / 月时间序列（Agent 限 31 日 / 104 周 / 60 月，长区间用 `detail="summary"`） |
| `get_personal_insights` | 指定日与此前 30/90 天基线差及历史配对相关性（描述性关联，不代表因果） |
| `get_anomalies` | 1–31 天相对个人基线的显著偏离筛选（非临床标准：步数降 ≥40%、主睡眠 ±20% 且 ≥45m、静息心率升 ≥8% 或 ≥5 bpm、血氧降 ≥2 百分点、压力升 ≥10 分、体重 ±2%，需 2 天同向或 1.5 倍大幅偏离） |

- **5 个内置提示词**（完整模式与 `--agent` 均可用）：`morning_brief`、`weekly_review`、`sleep_audit`、`training_load_check`、`annual_review`（`--agent` 下 `annual_review` 自动限定为只读 `get_period_report` + 按月 `query_metric_series`）。
- **文本兼容与只读保护**：`--agent` 默认返回精简中文文本 + 完整 `structuredContent`（旧宿主仅解析 JSON 文本时可设 `"env": {"MI_FITNESS_MCP_TEXT": "json"}`）；首次查询以 SQLite `mode=ro` 打开已就绪的 v14，缺库或版本不符返回 `not_configured`，绝不建库或静默迁移。
- **可选 `sync_recent`**：启用 `--allow-recent-sync` 后仅同步含今天 1–7 天，成功后跨进程冷却 1 小时，失败冷却 60 秒（遵守上游 `Retry-After`，持久化上限 30 天并标注 `retry_after_truncated`）。

</details>

---

## 数据主权、服务器部署与安全边界

### 数据永远属于你

小米云端协议属非官方私有接口，随时可能变动。本项目从第一行代码起坚持 **「本地留存 · 随时带走」**：

1. **本地 SQLite 永久落盘，断网可用**：8 类健康数据（步数活动、逐分钟心率、睡眠分期、专项运动、体重体成分、血氧、压力、异常心跳）保存在你本机的 `mi_fitness.db`。即使云端接口暂时不可用，所有历史数据的年度报告、MCP 问答、仪表盘图表、命令行分析与 REST API 依然离线照常运行。
2. **大文件恒定内存流式导出**：支持全年 50 万+ 逐分钟心率及分钟级日内步数/热量明细流式导出标准 CSV（UTF-8 BOM，Excel 直开无乱码）或 JSON：
   ```bash
   mi-fitness-mcp export --type heart_rate --start-date 2026-01-01 -o heart_rate.csv
   mi-fitness-mcp export --type activity_samples --start-date 2026-12-01 -o steps_min.csv
   mi-fitness-mcp export --type sleep --format json -o sleep.json
   ```
3. **社区接口变更响应**：如遇区域登录或协议变动，可通过 [小米接口变更模板](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/new?template=api_change.yml) 反馈脱敏信息。

### Docker / Linux 无头部署

无桌面环境（无系统 keyring）通过主密钥环境变量即可启用 **AES-256-GCM + Scrypt 本地加密凭据库**（`secrets.enc`，`0600` 权限，绝不明文落盘）。克隆本仓库后（或将 [docker-compose.yml](docker-compose.yml) 中的 `image: ghcr.io/huayue1024/mi-fitness-mcp-cn:latest` 取消注释以直接拉取预构建镜像）执行：

```bash
cat <<'EOF' > .env
MI_FITNESS_SECRET_KEY=请替换为高强度随机主密钥
MI_FITNESS_API_KEY=请替换为访问密钥
EOF

docker compose run --rm mi-fitness mi-fitness-mcp login --region cn
docker compose run --rm mi-fitness mi-fitness-mcp sync
docker compose up -d
```

### 服务器部署、反向代理与 403 排查

通过 HTTPS 域名访问并扫码时，若 `POST /api/auth/qr/start` 返回 **`403 Origin not allowed`**（[#15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15)），说明来源校验在向小米取票前拦截了请求。仅本机使用请访问终端打印的回环地址；需要域名反代时，可在仪表盘 **「接入 → HTTPS 反代配置向导」** 一键复制当前地址配置：

```bash
export MI_FITNESS_ALLOWED_HOSTS=127.0.0.1,localhost,fitness.example.org
export MI_FITNESS_ADMIN_VIA_PROXY=1
export MI_FITNESS_ADMIN_PROXY_IPS=127.0.0.1
export MI_FITNESS_PUBLIC_ORIGIN=https://fitness.example.org:8443
uv run --locked --extra all mi-fitness-mcp dashboard --no-browser
```

<details>
<summary><strong>展开：Nginx 反代示例、<code>--env-file</code> 复用与无桌面 Linux <code>keyrings.alt</code> 凭据库配置</strong></summary>

1. **用 `uv run --env-file` 免每次 export**：将上面四行去掉 `export ` 存入仓库外的 `~/.config/mi-fitness-mcp/dashboard.env`（Linux 建议目录 `700`、文件 `600`，勿放入 Web 目录或提交 Git）：
   ```bash
   uv run --locked --extra all --env-file ~/.config/mi-fitness-mcp/dashboard.env mi-fitness-mcp dashboard --no-browser
   ```
2. **无桌面 Linux / `keyrings.alt` 阻塞或不可用**：Web、终端扫码、MCP 与非交互 `brief` 会自动避开要求交互密码或明文落盘的 `keyrings.alt` 文件后端。无桌面环境可使用系统 Secret Service，或启用内置 AES-256-GCM 加密凭据库：
   - 仅全新安装生成一次主密钥：`(umask 077; set -C; openssl rand -hex 32 > "$HOME/.mi-fitness-master")`（已有主密钥请复用，勿覆盖）。
   - 在环境文件中追加 `MI_FITNESS_SECRET_KEY_FILE=/home/你的服务账号/.mi-fitness-master`（Windows 路径建议用正斜杠），并与数据卷分开备份。更换凭据后端不会自动搬迁原有登录。
3. **HTTPS 虚拟主机 Nginx 示例**（请确保服务监听在仅反代可达的隔离回环/内网端口，切勿开启 `MI_FITNESS_TRUST_LOOPBACK=1`；更多变量见 [.env.example](.env.example)）：
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8321;
       proxy_set_header Host $http_host;
       proxy_set_header X-Forwarded-Proto https;
   }
   ```
   代理必须**覆盖**单个 `X-Forwarded-Proto: https`，且 `MI_FITNESS_ADMIN_PROXY_IPS` 填写应用实际看到的代理对端 IP。

</details>

### 隐私、安全与本地开发

- **零第三方上报**：不主动向任何第三方发送健康数据；年度报告单文件 HTML 与海报 PNG 均在本地绘制，无外链、无遥测。使用 MCP 或粘贴摘要时，所选结果将由你的 AI 客户端发送至其模型服务（详见 [docs/PRIVACY.md](docs/PRIVACY.md)）。
- **纵深安全边界**：桌面端使用系统 keyring（DPAPI / Keychain / Secret Service），无头环境走 AES-256-GCM 加密库；默认仅绑定 `127.0.0.1`，开启 Host 白名单、严格同源与 CSP。安全漏洞请通过 [SECURITY.md](SECURITY.md) 私密上报。
- **本地开发与复现**：
  ```bash
  uv sync --locked --extra all --extra dev
  uv run --locked --extra all --extra dev python -m pytest -q
  ```
- **延伸文档**：[架构与性能](docs/ARCHITECTURE.md) · [隐私与出站审计](docs/PRIVACY.md) · [更新日志](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md)

---

<p align="center">
  <sub>本项目与小米公司无关，云端拉取接口为社区逆向成果，请仅用于读取与回顾你自己的个人健康数据。</sub><br>
  <sub><a href="LICENSE">MIT License</a> · 早期源自 <a href="https://github.com/kubulashvili/mi-fitness-mcp">kubulashvili/mi-fitness-mcp</a>，现由 <a href="https://github.com/HUAYUE1024">@HUAYUE1024</a> 独立演进并持续维护。</sub>
</p>
