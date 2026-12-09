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

## 10 秒零配置体验（不需要小米账号）

用合成演示数据立刻打开本地 Web 仪表盘，不联网、不写真实库：

**方式 1：一行 `uvx`（推荐，无需 `git clone` 和虚拟环境）**

```bash
uvx --from "mi-fitness-mcp[all]" mi-fitness-mcp dashboard --demo
```

**方式 2：一行 Docker（Self-hosted 首选）**

```bash
docker run --rm -p 8321:8321 -e MI_FITNESS_DEMO=1 ghcr.io/huayue1024/mi-fitness-mcp-cn:latest
```

浏览器访问 **http://127.0.0.1:8321** 即可浏览总览、趋势、睡眠分期与健康洞察。

---

## 你能直接问 AI 什么？

接入 Claude Desktop、Cursor 或任何 MCP 客户端后，直接用中文（或英文）提问：

- **「我今天状态怎么样？昨晚睡得好吗？」** → 汇总当日步数、昨晚睡眠时长与深/浅/REM 占比、静息心率、血氧、压力和近 7 天均值
- **「帮我写这周的健康周报，和上周对比有哪些变化？」** → 自动按等长周期对比步数、睡眠、静息心率、运动量与体重变化
- **「我最近一个月入睡规律吗？哪几天睡得不到 6 小时？」** → 统计平均入睡/起床时间、作息波动（分钟）与短睡眠夜数
- **「这半年的静息心率和睡眠时长趋势怎么走？」** → 按日 / 周 / 月输出 14 项健康指标的时间序列
- **「这个月哪几天没数据？是没戴手环还是没同步？」** → 区分真实 0 值与缺失日期区间，避免 AI 误读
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

### 第二步：登录并同步

**方式 A：扫码登录（推荐，不用开浏览器 F12）**

```bash
mi-fitness-mcp dashboard
```

打开 **http://127.0.0.1:8321** →「接入」→ **扫码登录**，用小米运动健康 / 米家 / 小米账号 App 确认。选择「在此浏览器中使用」后，依次点击「检查连接」和「去选同步范围」。首同步预填最近 7 天，可自行调整；只有点击「开始同步」才拉取数据。成功且数据可绘制时会打开所选范围的首张趋势图；没有数据或同步不完整时留在同步页。演示模式使用合成数据，不开放扫码及云端同步。

**方式 B：命令行配置 `passToken`**

在浏览器登录 [account.xiaomi.com](https://account.xiaomi.com)，从 Cookie 读取 `userId` 和 `passToken` 后运行：

```bash
mi-fitness-mcp setup           # 交互式输入（passToken 不回显，存入系统密钥环）
mi-fitness-mcp doctor          # 检查连接状态
mi-fitness-mcp sync --start-date 2026-01-01 -v   # 首次拉取历史
mi-fitness-mcp sync            # 日常从上次断点增量同步
```

---

## 接入 Claude Desktop / Cursor（零 PATH 坑）

Claude Desktop 等桌面应用通常不会继承终端的虚拟环境 `PATH`。**请优先使用 `uvx`，或填写可执行文件的绝对路径**（切勿裸写 `"command": "mi-fitness-mcp"` 除非已装进系统全局 PATH）：

**推荐配置（`uvx`，跨 macOS / Windows / Linux 直接可用）：**

```json
{
  "mcpServers": {
    "mi-fitness": {
      "command": "uvx",
      "args": ["mi-fitness-mcp", "serve"]
    }
  }
}
```

> 想先用演示数据试试 MCP 效果？把 `args` 改成 `["mi-fitness-mcp", "serve", "--demo"]` 即可。

**虚拟环境绝对路径配置（未使用 `uv` 时）：**

```json
{
  "mcpServers": {
    "mi-fitness": {
      "command": "/绝对路径/.venv/bin/mi-fitness-mcp",
      "args": ["serve"]
    }
  }
}
```

Windows 下将 `command` 替换为 `C:\\path\\to\\.venv\\Scripts\\mi-fitness-mcp.exe`。完整示例见 [mcp-server-config.example.json](mcp-server-config.example.json)。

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

### 可信同步：步数口径、升级与重试

- **0 步不是缺失。** 日均步数以实际有步数的设备测量日为分母，包含明确记录的 0 步。例：7 天内记录了 0 和 6000 步，其余 5 天未记录步数（即使其中某天有热量），则日均是 3000、有效 2 天、缺失 5 天。总览显示最近 7 天，报告以传入区间为准；报告的 `activity_days` 包含非步数活动，步数覆盖请看 `steps_days` 和 `steps_missing_days`。
- **旧库离线升级。** SQLite schema v7 只新增可空的来源标记；不覆盖历史步数、记录或时间戳，也不联网回填。旧正步数仍有效，无法确定来源的旧 0 按未知处理，直到重新同步得到明确的步数。日汇总、活动导出的 JSON `steps` 对未知返回 `null`，CSV 保留原列、未知为空；真实的 0 仍输出为 `0`。
- **不完整不是成功。** 缺少下一页游标、游标不前进或成功响应缺少必要结构时，受影响数据块为 `incomplete`（`error_code: incomplete_page`）；若已有其他块成功，汇总可能为 `partial`。失败块不写入记录和游标，已提交块保留。同步页显示未处理范围，并可从失败块继续到原定结束日期；重试是幂等的。明确的空结果仍算成功。尚未用真实小米账号验证各区域的上游响应。
- **给 MCP 的统计证据。** `get_health_overview`、`get_period_report` 和 `query_metric_series` 新增 `structuredContent`，旧客户端仍可读取 JSON 文本。步数均值/总量及所请求的时间序列有 `evidence`：包含首尾日期、单位、有效/缺失天数和覆盖率。`data_through` 是区间内最后一个**有该指标**的本地日期（没有则为 `null`），不是云端同步游标。合法空结果不标记为错误。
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

## 隐私与安全

- **数据只进不出**：除向小米官方服务器拉取你自己的数据外，零第三方外联、零遥测、零 CDN（图表库已完整本地打包，详见 [docs/PRIVACY.md](docs/PRIVACY.md)）。
- **凭据加密存储**：桌面端存系统 keyring（Windows DPAPI / macOS Keychain / Linux Secret Service）；无头 Linux / Docker 走 AES-256-GCM + Scrypt 加密库，不提供明文兜底。
- **默认仅本机回环**：绑定 `127.0.0.1`，开启 Host 头白名单（防 DNS 重绑定）、本机 CORS、严格 CSP（`script-src 'self'`）。
- 发现安全漏洞请通过 [SECURITY.md](SECURITY.md) 中的私密通道报告，切勿在公开 Issue 贴出 `passToken`。

---

## 开发者文档

- 架构设计、20 个 MCP 工具清单、缓存与性能基准复现：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 隐私与出站请求审计：[docs/PRIVACY.md](docs/PRIVACY.md)
- 版本更新日志：[CHANGELOG.md](CHANGELOG.md)
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)

## 免责声明与许可

本项目与小米公司无关，云端拉取接口为社区逆向成果，请仅用于读取和分析你自己的个人健康数据。

[MIT License](LICENSE) · 早期源自 [kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp)，现由 [@HUAYUE1024](https://github.com/HUAYUE1024) 维护。
