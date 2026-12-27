<p align="center">
  <img src="docs/images/logo.svg" alt="Mi Fitness MCP Logo" width="84" height="84">
</p>

<h1 align="center">Mi Fitness MCP</h1>

<p align="center">
  <strong>把腕间流动的脉搏、深夜合眼的时刻与四季走过的山海，安静地留在自己的电脑里。</strong><br>
  本地优先的小米运动健康数据中枢 · MCP 服务端 · 沉浸式年度报告 · 单端口 Web 仪表盘<br>
  中文文档 · <a href="README.en.md">English Documentation</a>
</p>

<p align="center">
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml"><img src="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/mi-fitness-mcp/"><img src="https://img.shields.io/badge/PyPI-mi--fitness--mcp-blue.svg" alt="PyPI"></a>
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/pkgs/container/mi-fitness-mcp-cn"><img src="https://img.shields.io/badge/Docker-GHCR-2496ED.svg" alt="Docker"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
  <a href="https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.0.25"><img src="https://img.shields.io/badge/release-v1.0.25-d4a664.svg" alt="v1.0.25"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT License"></a>
</p>

<p align="center">
  <em>时光从不喧哗，只是替你把每一次远行、每一次安眠与每一声心跳，妥帖折进本机档案。</em>
</p>

<p align="center">
  <a href="#年度健康报告岁末长信">年度健康报告</a> ·
  <a href="#零配置体验不需要小米账号">30 秒预览</a> ·
  <a href="#接入你自己的小米账号">登录与同步</a> ·
  <a href="#在终端扫码">终端扫码</a> ·
  <a href="#personal-agentdotmusegrok-bot--gorkbot">Personal Agent</a> ·
  <a href="#统一单端口-web-仪表盘与-rest-api8321">Web 仪表盘</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

<p align="center">
  <img src="docs/images/demo.gif" alt="Mi Fitness 本地 Web 仪表盘动态演示" width="820">
</p>

> **关于这个项目**：由 [@HUAYUE1024](https://github.com/HUAYUE1024) 独立演进并持续打磨的本地优先健康数据中枢（早期源自上游 [kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp)，现已完整重写 SQLite 覆盖索引存储层、跨零点睡眠聚合与健康分析引擎、年度健康报告引擎、单栈 FastAPI 仪表盘、AES-256-GCM 加密凭据库与 MCP Python SDK v2 服务端）。支持中国大陆（`cn`）及海外全区域（`de` / `i2` / `ru` / `sg` / `us`）。

---

## v1.0.25 · 年报统计与移动端修复

本版修正主睡眠与小睡、缺测运动、心率及血氧权重，恢复移动端交互预览并优化只读 Agent 提示词。年度报告仍可离线阅读。查看 [发布说明](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/releases/tag/v1.0.25) · [PyPI](https://pypi.org/project/mi-fitness-mcp/1.0.25/) · [Docker 镜像](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/pkgs/container/mi-fitness-mcp-cn)。

- **数据库兼容**：沿用 **SQLite v12**，无表结构迁移、无新增依赖。从 1.0.11 升级后重启 MCP 和仪表盘即可，不要求重新同步。
- **离线轻量**：复用 SQLite 聚合与 TTL 单飞缓存；2026 年合成演示的交互、矢量图表和本地海报渲染包含在约 79 KB 的单文件 HTML 中，无外链。
- **30 秒免账号体验**：
  ```bash
  # 示例指定 2026 年；去掉 --year 2026 则演示当年。首次安装依赖需要联网
  uvx --from "mi-fitness-mcp==1.0.25" mi-fitness-mcp annual --demo --year 2026 --open

  # 或启动本地 Web 仪表盘体验完整交互
  uvx --from "mi-fitness-mcp[all]==1.0.25" mi-fitness-mcp dashboard --demo
  ```

---

## 年度健康报告：岁末长信

> 把冷冰冰的时间戳与读数，还给原本的温度——有清晨微光里的步履，也有子夜之后才肯放下的灯火。

<p align="center">
  <img src="docs/images/annual-moonlight.jpg" alt="年度健康报告 · 月色液态玻璃封面" width="265">
  <img src="docs/images/annual-sleep.jpg" alt="年度健康报告 · 24 小时昼夜睡眠表盘" width="265">
  <img src="docs/images/annual-persona.jpg" alt="年度健康报告 · 晨雾素笺玻璃与年度人格" width="265">
</p>

年度报告是一份可离线浏览的健康手记：以记录覆盖环开篇，先看图表，再读章节手记；双主题、悬浮章节导航与轻量过渡可随时切换。封面覆盖率是**任一健康维度有记录的日期 / 已过日期**，不是健康评分，也不代表每项指标都完整。月柱图用「0」表示确实记录了零步，短横线表示没有步数值。选中月份可区分「未记录」和「尚未到来」。

**怎么用**：点「翻开这一年」或章节导航（宽屏在顶部，手机在底部）。在「步履」中，点按月柱或用 Tab 聚焦后按左右方向键，查看当月总步数和有记录的天数。点热力图或移动「日期游标」可逐日查看。右上角可切换主题与动态效果；系统设置「减弱动态」时会自动遵循。图表进入视野才展开，指标直接显示实际值。终章可在本机生成 PNG，或打印 / 保存 PDF。HTML 与海报不上传数据；分享文件前请检查其中的健康信息。

### 你会翻开怎样的七幕回忆

| 章节 | 真实挖掘内容 | 液态玻璃视觉与边界设计 |
| --- | --- | --- |
| **序章 · 岁序留痕** | 全年陪伴日夜、起止日期、可用维度与时区注脚 | 液态玻璃书封 + 章节自适配极光光晕，支持当年进行中与稀疏数据优雅降级 |
| **第一章 · 步履山河** | 总步数、累计里程、最远一日、最长连续达标、周中/周末对比与 **7 日星期节律** | **12 月步履柱图** + **星期节律柱阵** + **53×7 时光热力织锦**（单事件代理，悬停读数） |
| **第二章 · 夜色与梦境** | 累计安眠小时、平均入睡/醒来、**最晚合眼夜**、**最早迎晨日**、连续 ≥7h 好眠、周末补觉差值与分期结构 | **24 小时昼夜睡眠表盘 SVG** + 跨零点按设备本地醒来日去重，子夜锚点序确保 `02:15` 准确晚于 `23:40` |
| **第三章 · 炽热时刻** | 专项运动次数、时长、偏好项目、偏爱时段、最佳月份与最久奔赴 | **12 月运动脉冲点阵** + 运动偏好横条，区分已记录热量与缺失热量次数 |
| **第四章 · 脉搏与呼吸** | 实测静息心率均值（有效日等权）、最低静息日、最从容之月、最高心跳瞬间、**压力分布比例**、血氧与体重轨迹 | **月度静息脉搏曲线**（缺测月断开不插值）+ **心率强度织带** + **压力三段光带** |
| **第五章 · 四季与拾遗** | **春夏秋冬四季实测剖面**（日均步数、睡眠、运动与静息脉搏）+ 最难忘的 2–6 枚真实日期签 | **四季液态玻璃象限** + 信笺票根式排版，每一格皆出自本地库真实记录 |
| **终章 · 年度健康人格** | 由真实多维指标透明推导的 **8 类年度健康人格**、诗意短句与数据依据 | 专属人格色氛围 + 几何矢量徽章 + **一键本地绘制 `1080 × 1920` 液态玻璃纪念海报 PNG** |

### 八枚年度健康人格（完全由真实数据推导）

- **守夜观星人** · *在城市熄灯之后，替自己留着一段安静的余白*
- **逐晨行者** · *习惯在微光里启程，把一年走成匀净的节拍*
- **踏风远行者** · *用一次次心跳的起伏，丈量四季的风与远方*
- **丈量大地的人** · *不急于奔跑，却一步一印，把街巷走成了版图*
- **深海好眠家** · *懂得在夜色深处松开白日的弦，让醒来轻盈如初*
- **静水守心人** · *外界喧嚣流转，你的脉搏却始终像微风拂过的深潭*
- **四季律动者** · *有张有弛，顺时而动，与身体温和相伴的一年*
- **初光记录者** · *长卷才刚刚落笔，已留下的每一页都值得珍藏*（稀疏或空数据自然降级）

### 三种打开方式（全端离线、零外链）

```bash
# 1. 命令行：终端诗意摘要 / 沉浸式液态玻璃单文件网页（内置「月色液态玻璃」与「晨雾素笺玻璃」双主题切换）
mi-fitness-mcp annual --demo --open                         # 预览当年截至报告日的合成示例
mi-fitness-mcp annual --year 2026 --open                    # 打开你自己的 2026 年度报告
mi-fitness-mcp annual --year 2026 --theme paper -o 2026.html # 导出晨雾素笺玻璃单文件，断网可看
mi-fitness-mcp annual --year 2026 --json                    # 输出结构化 JSON
```

- **MCP 对话**：完整模式使用 `get_annual_report` 或 `annual_review` 提示词。`summary` 保留指标、证据和各章首段，`full` 包含月表与完整文案。显式传 `save_html=true` 才写本地文件，同名会替换，返回路径而非 HTML。只读 `--agent` 的 `annual_review` 改用已有的 `get_period_report`，不导出文件。
- **如何读数**：全天净睡眠含小睡和分类未知片段；「最长一夜」、主睡眠日均及连续 ≥7 小时按醒来日合计去重主睡眠。作息与评分取当日净睡贡献最多的主睡片段，夜间分布只看 18:00–06:59。分期覆盖是有分期时长占记录总时长的比例，不是完整夜数。
- **缺测不等于零**：最低步数包含设备明确记录的 0。没有运动记录时，只有已同步确认的日期才能计零；未确认月份返回 `null`。里程和热量的记录数见 `evidence.workouts.fields`。全部心率和血氧按样本统计，静息心率只用实测静息样本、按有效日等权。体重首末按实际时间排序，活动距离不要求同日有步数。演示模式下 CLI 年报使用专用合成年库，Web/MCP 默认使用近 90 天演示库，比较时请使用同一份数据。
- **Web 仪表盘**：打开「洞察」页顶部卡片，选择年份与「月色液态玻璃 / 晨雾素笺玻璃」主题，点击 **「沉浸预览」** 或 **「保存离线版」**；对应只读 REST 接口为 `GET /api/annual-report` 与 `GET /api/annual-report/html`。

---

## 零配置体验（不需要小米账号）

首次安装软件或拉取镜像需要联网。以下演示只使用合成数据，不登录小米账号，不读取真实数据库：

```bash
# 方式 1：体验已发布包的本地仪表盘
uvx --from "mi-fitness-mcp[all]" mi-fitness-mcp dashboard --demo
# 用合成数据打开年度报告
uvx --from "mi-fitness-mcp==1.0.25" mi-fitness-mcp annual --demo --year 2026 --open

# 方式 2：一行 Docker（Self-hosted 首选；先设置 MI_FITNESS_API_KEY，再于接入页填入同一密钥）
docker run --rm -p 127.0.0.1:8321:8321 -e MI_FITNESS_API_KEY -e MI_FITNESS_DEMO=1 ghcr.io/huayue1024/mi-fitness-mcp-cn:latest
```

浏览器访问 **http://127.0.0.1:8321**，即可游览总览、趋势、睡眠分期、健康洞察与年度健康报告。

---

## 你能直接问 AI 什么？

接入 Claude Desktop、Cursor、Codex 或其他本地 MCP 客户端后，直接用日常语言与自己的健康档案对话：

- **「帮我写一份 2026 年的年度健康报告，顺便导出离线网页版」** → `get_annual_report(year=2026, save_html=true)`
- **「我今天状态怎么样？昨晚睡得好吗？」** → 汇总当日步数、昨晚主睡眠与分期、实测静息心率、血氧、压力及近 7 天均值
- **「帮我写这周的健康周报，和上周对比有哪些变化？」** → 自动按已结束可比日对比步数、睡眠、静息心率、运动量与体重
- **「我最近一个月入睡规律吗？哪几天睡得不到 6 小时？」** → 统计平均入睡/起床时刻、作息波动与短睡夜数
- **「这半年的静息心率和睡眠趋势怎么走？」** → 按日 / 周 / 月输出 16 项指标的时间序列，缺测留空不插值
- **「这个月哪几天没数据？历史步数最高是哪天？」** → 区分真实 0 与未记录，汇总个人纪录与最长连续达标天数

---

## 数据永远属于你

小米云端协议属非官方私有接口，随时可能变动。本项目从第一行代码起就坚持 **「本地留存 · 随时带走」**：

1. **本地 SQLite 永久落盘，断网可用**：全部 8 类健康数据（步数活动、逐分钟心率、睡眠分期、专项运动、体重体成分、血氧、压力、异常心跳）保存在你本机的 `mi_fitness.db`。即使云端接口暂时不可用，所有历史数据的 **年度报告、MCP 问答、仪表盘图表、命令行分析与 REST API 依然离线照常运行**。
2. **大文件流式导出，零锁定**：支持任意时间跨度（含全年 50 万+ 逐分钟心率）恒定内存流式导出标准 CSV（带 UTF-8 BOM，Excel 直开无乱码）或 JSON：
   ```bash
   mi-fitness-mcp export --type heart_rate --start-date 2026-01-01 -o heart_rate.csv
   mi-fitness-mcp export --type sleep --format json -o sleep.json
   ```
3. **社区接口变更响应**：若遇区域登录或协议变动，可通过 [小米接口变更模板](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/new?template=api_change.yml) 反馈脱敏信息。

---

## 接入你自己的小米账号

### 第一步：安装

```bash
# 方式 A：uv tool 全局安装（推荐）
uv tool install --force "mi-fitness-mcp[all]==1.0.25"

# 方式 B：pip 安装
pip install -U "mi-fitness-mcp[all]"

# 方式 C：源码安装
git clone https://github.com/HUAYUE1024/mi-fitness-mcp-cn.git
cd mi-fitness-mcp-cn && pip install -e ".[all]"
```

> 仅使用 MCP、命令行与年度报告可省略 `[all]`（不需要 Web 仪表盘时无需 FastAPI / Uvicorn）。要求 Python ≥ 3.11。

### 第二步：登录账号

#### 在终端扫码

无需启动 Web 服务、无需配置管理员密钥，也不会把登录链接传给任何第三方二维码网站。源码目录执行请加 `uv run --locked` 前缀：

```bash
mi-fitness-mcp --version              # 确认当前终端版本
mi-fitness-mcp setup                  # 回车选扫码，2 选密码，3 输入已有凭据
mi-fitness-mcp setup --qr --region cn # 直达扫码（cn 为默认区域）
```

1. 在 UTF-8 / ANSI 交互终端中执行（SSH 请分配 TTY：`ssh -t`）。无桌面 Linux 服务器请先配置 `MI_FITNESS_SECRET_KEY_FILE`（见下方[凭据库设置](#域名访问扫码报-403-怎么办)），已有主密钥切勿覆盖。
2. 手机打开「设置 → 小米账号」扫一扫确认。二维码直接从小米官方下载，在内存中由 Pillow 转为终端字符；拒绝重定向、管道与 `TERM=dumb`。请勿分享终端截图或录屏。
3. 扫码确认后，会先核验运动健康会话与账号一致，再保存最新凭据并**替换本机默认登录**；不签发 API Key、不自动同步、保留原数据库。保存后请重启已有 MCP 进程。
4. `--region` 对应账号所属区域而非代理出口。仅在遇到**无法确认区域**时核对代理后加 `--allow-unconfirmed-region` 重试；明确的区域冲突仍会被拒绝。

#### 其他登录方式与本机免密仪表盘

- **本机 Web 仪表盘一键解锁**：单人本机直接运行 `mi-fitness-mcp dashboard`。未设静态密钥时，默认回环启动会自动打开并解锁浏览器（`--no-browser` 时在「接入」页输入交互终端输出的本次会话口令，最长 24 小时有效，重启失效）。
- **账号密码登录**：运行 `mi-fitness-mcp login --region cn`（支持手机号 / 邮箱 / 小米 ID，密码不落盘、不写日志，支持官方二次验证页续接）。
- **已有 `user_id` 与 `passToken`**：运行 `mi-fitness-mcp setup` 选择第 3 项，隐藏输入写入加密凭据库。

<details>
<summary><strong>展开：静态密钥模式、扫码区域核验、二次验证与远程接入边界说明</strong></summary>

- **静态密钥模式**：非回环监听（含 Docker）与反代模式必须配置不同的强随机 `MI_FITNESS_API_KEY` 与 `MI_FITNESS_ADMIN_KEY`（仅设后者无法打开管理/扫码接口）：
  ```powershell
  $env:MI_FITNESS_API_KEY = Read-Host '输入访问密钥' -MaskInput
  $env:MI_FITNESS_ADMIN_KEY = Read-Host '输入独立管理密钥' -MaskInput
  mi-fitness-mcp dashboard
  ```
- **外部 Key 默认只读**：未解锁浏览器扫码/密码登录默认签发严格只读 Key（`["read"]`），勾选 `#qr-grant-sync`（`grant_sync=true`）才签发 `["read", "sync"]`；本机已解锁会话继续 `issue_key=false` 直接更新默认登录。
- **状态查询与限流**：`GET /api/status` 默认 `deep=false` 仅返回本地会话状态；主动探测云端需 `?deep=true` 且数据库签发 Key 须含 `sync` 权限。`rate_limit_rpm` 按 Key、按进程滚动 60 秒统计。
- **代理兼容扫码与 SOCKS**：内置 [HTTPX SOCKS](https://www.python-httpx.org/advanced/proxies/) 支持，代理配置有误不会静默直连。遇到 `dc=ak` 等无法确认区域的票据时，Web 勾选「代理兼容扫码」或调用 `POST /api/auth/qr/start?region=cn&allow_unconfirmed_region=true` 并在扫码后核验会话与账号一致。
- **扫码取消**：关闭、换页或失败时自动调用 `POST /api/auth/qr/cancel` 释放待确认票据；已进入提交阶段不会回退或重发 Key。
- **二次验证**：交互终端（或 `login --no-browser`）与 Web 表单会打开经校验的小米官方验证页；确认后回到原终端/表单重输一次密码（单进程限续接一次、5 分钟内有效）。图形验证码请改用扫码。
- **端口能力边界**：`8321` 端口提供 Web 仪表盘与 REST API，暂不提供 Streamable HTTP MCP；MCP 当前仅支持本机 stdio（`mi-fitness-mcp serve`）。库对象 `Config` / `MiFitnessCloudAdapter` 维持 `region="ru"` 兼容默认，CLI / Web 扫码默认 `"cn"`。

</details>

#### 域名访问，扫码报 403 怎么办？

`POST /api/auth/qr/start` 返回 **`403 Origin not allowed`**（[#15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15)）时，是来源校验在向小米取票前拦截了请求。仅本机使用请直接访问启动终端打印的回环地址；通过 HTTPS 域名反代访问时，可在仪表盘 **「接入 → HTTPS 反代配置向导」** 一键复制当前地址对应的配置。

```bash
export MI_FITNESS_ALLOWED_HOSTS=127.0.0.1,localhost,fitness.example.org
export MI_FITNESS_ADMIN_VIA_PROXY=1
export MI_FITNESS_ADMIN_PROXY_IPS=127.0.0.1
export MI_FITNESS_PUBLIC_ORIGIN=https://fitness.example.org:8443
uv run --extra all mi-fitness-mcp dashboard --no-browser
```

<details>
<summary><strong>展开：Nginx 反代配置、<code>--env-file</code> 复用与无桌面 Linux <code>keyrings.alt</code> 凭据库配置</strong></summary>

1. **用 `uv run --env-file` 免每次 export**：将上面四行去掉 `export ` 存入仓库外的 `~/.config/mi-fitness-mcp/dashboard.env`（Linux 建议目录 `700`、文件 `600`，勿放入 Web 目录或提交 Git）：
   ```bash
   uv run --extra all --env-file ~/.config/mi-fitness-mcp/dashboard.env mi-fitness-mcp dashboard --no-browser
   ```
2. **无桌面 Linux / `keyrings.alt` 阻塞或不可用**：Web、终端扫码、MCP 与非交互 `brief` 会自动避开要求交互密码或明文落盘的 `keyrings.alt` 文件后端。无桌面环境可使用系统 Secret Service，或启用内置 AES-256-GCM 加密凭据库：
   - 仅全新安装生成一次主密钥：`(umask 077; set -C; openssl rand -hex 32 > "$HOME/.mi-fitness-master")`（已有主密钥请复用，勿覆盖）。
   - 在环境文件中追加 `MI_FITNESS_SECRET_KEY_FILE=/home/你的服务账号/.mi-fitness-master`（Windows 路径建议用正斜杠），并与数据卷分开备份。更换凭据后端不会自动搬迁原有登录。
3. **HTTPS 虚拟主机 Nginx 示例**（请确保服务监听在仅反代可达的隔离回环/内网端口，切勿开启 `MI_FITNESS_TRUST_LOOPBACK=1`）：
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8321;
       proxy_set_header Host $http_host;
       proxy_set_header X-Forwarded-Proto https;
   }
   ```
   代理必须**覆盖**单个 `X-Forwarded-Proto: https`，且 `MI_FITNESS_ADMIN_PROXY_IPS` 填写应用实际看到的代理对端 IP。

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

## Personal Agent：Dot、Muse、Grok Bot / Gorkbot

先区分**执行位置**：能在保存数据的这台电脑上启动本地进程，使用本机 stdio MCP；仅在云端运行的对话平台，通过 `brief` 或网页「给 Agent」复制你审阅过的受控摘要（`127.0.0.1:8321` 不是远程 MCP 地址）。

| 客户端 / 平台 | 推荐路径 |
| --- | --- |
| **Claude Desktop / Cursor / Codex** | 本地只读 `serve --agent`（严格 6 个只读工具，不碰云凭据；需近期同步再加 `--allow-recent-sync`） |
| **Dot / Muse / Grok Bot** | 用「洞察 → 给 Agent」或 `mi-fitness-mcp brief` 生成脱敏摘要，确认后粘贴 |
| **Gorkbot 或其他本地 Agent** | 可在本机运行 `brief`、`annual --json`，或挂载只读 stdio MCP |

### 快速配置本机只读 MCP

在客户端的 `mcpServers` 中加入（演示配置见 [mcp-server-config.example.json](mcp-server-config.example.json)，真实本机配置见 [mcp-server-config.local.example.json](mcp-server-config.local.example.json)）：

```json
{
  "mcpServers": {
    "mi-fitness": {
      "command": "mi-fitness-mcp",
      "args": ["serve", "--agent"]
    }
  }
}
```

- **本机 Codex**：`codex mcp add mi-fitness -- <Python绝对路径> -I -m mi_fitness_mcp serve --agent`（撤销用 `codex mcp remove mi-fitness`）。
- **命令行简报**：
  ```bash
  mi-fitness-mcp brief --demo --morning                              # 晨报（醒来日主睡眠 + 昨日步数/静息心率 + 30 天基线）
  mi-fitness-mcp brief --days 7 --metrics steps sleep                # 7 天精简 JSON
  mi-fitness-mcp brief --days 7 --metrics sleep --sleep-scope total  # 全天总睡眠（含小睡与未知分类）
  ```
- **完整模式 vs 只读 Agent 模式**：完整 `serve` 提供 **25 个工具**（含 `get_annual_report`、全量查询与同步）与 **5 个提示词**（`morning_brief` / `weekly_review` / `sleep_audit` / `training_load_check` / `annual_review`）；`serve --agent` 严格开放 **6 个只读分析工具**（可选 `--allow-recent-sync` 开启第 7 个受限同步工具 `sync_recent`），两者请勿同时启用。

<details>
<summary><strong>展开：MCP 6 工具用法、个人基线偏离门槛、<code>sync_recent</code> 与证据口径细则</strong></summary>

| 只读工具 | 典型用途 |
| --- | --- |
| `get_health_context` | 一次调用汇总多指标当前值、上期对比与 30/90 天基线（支持 `compare="none"`、`include_baseline`、`sleep_scope="total"`） |
| `get_data_coverage` | 查看覆盖区间、逐日同步凭据状态（`complete`/`partial`/`unknown`/`future`）、字段非空数及进程 `runtime.build_commit` |
| `get_period_report` | 自定义区间与等长上期对照（Agent 图表限 31 天，支持 `compare="none"`） |
| `query_metric_series` | 16 项指标按日 / 周 / 月时间序列（Agent 限 31 日 / 104 周 / 60 月，长区间用 `detail="summary"`） |
| `get_personal_insights` | 指定日与此前 30/90 天基线差及历史配对相关性（不代表因果） |
| `get_anomalies` | 1–31 天相对个人基线的显著偏离筛选（非临床标准：步数降 ≥40%、主睡眠 ±20% 且 ≥45m、静息心率升 ≥8% 或 ≥5 bpm、血氧降 ≥2 百分点、压力升 ≥10 分、体重 ±2%，需 2 天同向或 1.5 倍大幅偏离） |

- **文本兼容**：`--agent` 默认返回精简中文文本 + 完整 `structuredContent`；旧宿主仅解析 JSON 文本时可设 `"env": {"MI_FITNESS_MCP_TEXT": "json"}`。
- **只读保护**：`--agent` 首次查询以 SQLite `mode=ro` 打开已就绪的 v12，缺库或版本不符返回 `not_configured`，绝不建库或静默迁移。
- **可选 `sync_recent`**：启用 `--allow-recent-sync` 后仅同步含今天 1–7 天，成功后跨进程冷却 1 小时，失败冷却 60 秒（遵守上游 `Retry-After`，持久化上限 30 天并标注 `retry_after_truncated`）。

</details>

---

## 统一单端口 Web 仪表盘与 REST API（`8321`）

仪表盘与 REST API 运行在**同一个 FastAPI 进程与同一端口 `8321`**，内置本地 `Chart.js`，断网依然流畅可用：

```bash
mi-fitness-mcp dashboard       # 启动 http://127.0.0.1:8321 并自动打开浏览器
```

| 入口 | 地址 |
| --- | --- |
| Web 仪表盘（含「洞察 → 年度健康报告」） | `http://127.0.0.1:8321/` |
| REST API（直连本地 SQLite，无代理跳转） | `http://127.0.0.1:8321/api/overview` · `/api/annual-report` 等 |
| 交互式 OpenAPI 文档 | `http://127.0.0.1:8321/docs` |

<p align="center">
  <img src="docs/images/dashboard-overview.jpg" alt="总览" width="265">
  <img src="docs/images/dashboard-sleep.jpg" alt="睡眠分期" width="265">
  <img src="docs/images/dashboard-insights.jpg" alt="健康洞察" width="265">
</p>

### 区间报告与 Personal Agent

在「洞察」页顶部可直接预览或下载**年度健康报告**；下方区间报告支持步数、运动时长、心率与睡眠四图切换、上期虚线对照、触屏/键盘逐日滑动、一键打印 PDF 与「给 Agent」精选摘要复制（支持对话摘要与 `mi-fitness.brief.v1` JSON 两种格式）。

<details>
<summary><strong>展开：统计口径、智能补缺、SQLite v12 离线维护与历史版本升级说明</strong></summary>

- **展示与可比变化分离**：曲线保留今天实时读数，但同比/环比变化仅使用两期对齐的已结束日（运动另排除上传宽限期），缺测不补零，明确记录的 0 步与 0 千卡完整保留。
- **睡眠双口径**：主睡眠按醒来日用于作息规律与夜间分析；全天总睡眠汇总主睡眠、小睡及未知分类片段并跨设备去重；周/月睡眠趋势默认按有效日等权均值（需合计请选「合计」或传 `aggregation="sum"`）。分期仅统计完整连续的分期记录，不把缺失分期伪造成 0 分钟深睡。
- **静息心率与运动热量**：静息心率只采用实测 `sample_type=resting` 且按有效日等权；运动热量附带 `field_coverage` 记录率，不把缺失热量当作 0 千卡。
- **智能补缺**：在「洞察 → 数据缺口」或 `POST /api/sync` 传 `gaps_only: true`（限 1–90 天核心 5 类）仅拉取整日无记录区间，不移动常规增量游标。
- **离线数据库维护**（支持 v7–v12，不复制凭据或 Key，不自动覆盖原库）：
  ```bash
  mi-fitness-mcp database check   --source health.db
  mi-fitness-mcp database backup  --source health.db --output backup.db
  mi-fitness-mcp database restore --source backup.db --output restored.db
  ```
- **从 `1.0.4.5` 及更早版本升级（SQLite v11 → v12）**：升级前请停服并保存包含未合并 WAL、配置与凭据库的完整快照。`v12` 为 `api_keys` 新增权限与限流列，**所有既有未吊销 Key 默认迁为只读 `["read"]`**，需触发同步请吊销后重新签发 `["read", "sync"]`。旧版（v11）程序会拒绝打开 v12，降级须恢复升级前完整快照。

</details>

---

## Docker / Linux 服务器部署

无桌面环境（无系统 keyring）通过环境变量提供主密钥即可启用 **AES-256-GCM + Scrypt 本地加密凭据库**（`secrets.enc`，`0600` 权限，绝不明文落盘）：

```bash
cat <<'EOF' > .env
MI_FITNESS_SECRET_KEY=请替换为高强度随机主密钥
MI_FITNESS_API_KEY=请替换为访问密钥
EOF

docker compose run --rm mi-fitness mi-fitness-mcp login --region cn
docker compose run --rm mi-fitness mi-fitness-mcp sync
docker compose up -d
```

如需在可信 TLS 反向代理后启用 Web 管理/扫码，请参考 [docker-compose.yml](docker-compose.yml)、[.env.example](.env.example) 与上文反代章节，配置 `MI_FITNESS_ADMIN_KEY`、`MI_FITNESS_ADMIN_VIA_PROXY=1`、`MI_FITNESS_ADMIN_PROXY_IPS`、`MI_FITNESS_PUBLIC_ORIGIN` 与 `MI_FITNESS_ALLOWED_HOSTS`。

---

## 隐私、安全与开发复现

- **本地数据归你所有**：不主动向任何第三方上报健康数据；年度报告单文件 HTML 与海报 PNG 均在本地完成绘制，无外链、无遥测。使用 MCP 或粘贴摘要时，所选结果将由你的 AI 客户端发送至其模型服务（详见 [docs/PRIVACY.md](docs/PRIVACY.md)）。
- **纵深安全边界**：桌面端使用系统 keyring（DPAPI / Keychain / Secret Service），无头环境走 AES-256-GCM 加密库；默认仅绑定 `127.0.0.1`，开启 Host 白名单、严格同源与 CSP。安全问题请通过 [SECURITY.md](SECURITY.md) 私密上报。
- **本地开发与复现**：
  ```bash
  uv sync --locked --extra all --extra dev
  uv run --locked --extra all --extra dev python -m pytest -q
  ```
- **延伸文档**：[架构与性能](docs/ARCHITECTURE.md) · [隐私与出站审计](docs/PRIVACY.md) · [更新日志](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md)

---

<p align="center">
  <sub>本项目与小米公司无关，云端拉取接口为社区逆向成果，请仅用于读取与回顾你自己的个人健康数据。</sub><br>
  <sub><a href="LICENSE">MIT License</a> · 早期源自 <a href="https://github.com/kubulashvili/mi-fitness-mcp">kubulashvili/mi-fitness-mcp</a>，现由 <a href="https://github.com/HUAYUE1024">@HUAYUE1024</a> 持续维护。</sub>
</p>
