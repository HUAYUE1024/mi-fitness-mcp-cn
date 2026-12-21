# Changelog

## 本地合并版 1.0.1（未发布，区别于下方同号发行包）

### 第一轮 · 运动字段覆盖与实测静息心率

- 修复运动热量缺测被计作 0：全缺为 `null`，部分记录显示已知小计、逐次覆盖和说明。任一期热量缺项都不展示变化率。云端解析保留明确为 0 的热量、距离和运动步数。
- 已同步空日的运动合计为 0，最新一笔不适用，不记缺测。最新一笔没有热量时不回退到更早一笔。运动统计在同一 SQLite 快照读取分日汇总与同步凭据，报告和趋势复用。
- 静息心率不再用普通心率替代，默认日均替代日最低（可显式用 `min`）。报告按样本等权，周/月趋势按有效日等权；Web、CLI、REST 和 MCP 明示口径。空的静息趋势仍是查询成功。
- MCP：`get_health_context` 分开标注主值、其他心率与运动热量证据。部分热量在短文本和结构化结果中均有提示。普通模式 `query_workouts` 增加结构化结果，热量、距离缺测不补零；筛选无匹配与无运动分开。保留 JSON 文本兼容；原始运动明细不进入 Agent 工具集。
- 无新依赖，不改写历史运动与心率或自动重同步；旧版落为 NULL 的真实零值无法离线还原。下述访问、同步凭据和结构变化需单独注意。

### A · 访问安全与数据正确性

#### A1 · 进行中日期与变化率
`services/analytics.py`、`services/query_service.py`：两期仅用已结束日判断可比性，均值是否含今天由 `includes_in_progress_day` 指示。合格变化恢复亮点；未来范围不比较。回归：`test_today_comparison_and_metric_specific_coverage`。

#### A2 · 明确授权本机例外
`api/_context.py`、`api/__init__.py`、`main.py`、`.env.example`：真实数据本机访问默认也需 Key。单人无代理环境且没有静态 Key 才可选 `MI_FITNESS_TRUST_LOOPBACK=1`。拒绝带代理标记的无头访问，CLI demo 保留直连。回归：`test_loopback_requires_opt_in_and_no_proxy_markers`。

#### A3 · 二维码区域
`api/_auth.py`、`tools/smoke_release.py`：合并 dc、链接参数与主机子域证据，识别 sgp、in；ak 无可靠区域映射。未知或冲突返回 409 并提示检查出口 IP 或使用密码登录。回归：`test_qr_ticket_dc_aliases_and_host`。

#### A4 · 受控反代的管理入口
`api/_context.py`、`docker-compose.yml`：容器默认通过 CLI 登录。只有已经隔离 HTTP 回源并由可信代理终止 TLS 时才开启 `MI_FITNESS_ADMIN_VIA_PROXY=1`，仍须正确的独立 Admin Key 和访问授权。回归：`test_issued_remote_key_and_proxy_admin_require_separate_opt_in`。

#### A5 · 晚到数据
`constants.py`、`services/sync_service.py`、`storage/{__init__,migrations,maintenance}.py`：增量从游标往前 3 天重取。D+3 起成功重查才确认 D 日为空，预留两个完整日给设备上传；更早日期的迟到记录仍需手动重查。升级或复制旧库时重开近期日期。回归：`test_late_workout_and_grace_period`。

#### A6 · 有界等待
`adapters/mi_fitness_cloud.py`：429 和带 Retry-After 的 503 最多等 300 秒；超限立即失败并给出恢复时间，非法、负数及非有限值按未提供处理。回归：`test_retry_after_fails_fast_or_waits`、`test_rate_limit_detection_and_retry_after_parsing`。

#### A7 · 分指标可比性
`services/analytics.py`、`services/query_service.py`、`mcp_queries.py`：步数、活动要求已结束日完整；睡眠、心率、血氧和压力每期需 7 个观测日，短期至少一半且不少于 3 天；体重比较两期末次读数。补齐日覆盖与来源，`change_pct_suppressed` 区分覆盖不足和零基线。回归：`test_today_comparison_and_metric_specific_coverage`。

#### A8 · MCP 范围与参数
`server.py`：Agent 趋势每次最多 31 日、104 周或 60 月，摘要不增加该上限；图表每期最多 31 日。可选 null 视为省略；普通模式忽略未知参数，Agent 严格校验。回归：`test_agent_bucket_caps_and_optional_null`。

#### A9 · 认证与数据库升级
`api/_auth.py`、`api/_context.py`、`storage/migrations.py`：每进程按实际对端 IP 和账号摘要限 15 分钟 5 次失败；成功清零，挑战不计入。签发 Key 可直接验证。停旧进程、备份库及凭据后离线升到 v10；保留原 Key、同步游标及健康记录，旧 Key 转摘要后截断 WAL。降级需恢复匹配备份。回归：`test_password_login_budget_per_worker`、`test_password_login_endpoint_guards_success_and_challenges`、`test_key_upgrade_truncates_wal_and_preserves_access`、A4 的远端用例。

### B · Personal Agent

#### B1 · 新鲜度
`services/query_service.py`、`services/analytics.py`、`main.py`、`web_assets/static/js/views/report.js`：按本地日计算 `staleness_days`，允许隔夜同步；超过一天、未知或未来时标记 stale。跨日刷新缓存；CLI/网页简报均有带时区的生成时间。回归：`test_metric_staleness_and_baseline_deviations`、`test_agent_brief_limits_fields_and_has_no_identifiers`。

#### B2 · 文本宿主
`server.py`：保留完整结构化结果，默认短文本减少 JSON 重复但保留质量、截止日、覆盖、可用基线和变化率。旧宿主可设 `MI_FITNESS_MCP_TEXT=json`。回归：`test_compact_agent_evidence_and_guidance`、`test_agent_strict_range_selectors_and_legacy_text`。

#### B3 · 自助选工具与纠错
`server.py`、`mcp_queries.py`：初始化指令与双语描述提供日常问答、趋势、基线、覆盖与偏离的调用示例；日期顺序错误给出示例。回归：`test_mcp_v2_version_and_bilingual_agent_tools`、`test_compact_agent_evidence_and_guidance`。

#### B4 · 偏离个人基线
`constants.py`、`services/analytics.py`、`mcp_queries.py`、`server.py`：只读 `get_anomalies` 默认截至昨天 7 天；主睡眠、步数、实测静息心率按有效日等权，至少覆盖一半，之前 30 天至少 7 个观测日且均值非零。绝对偏离达到 20% 才列出；空列表结合 reason 解释，不作诊断。回归：`test_metric_staleness_and_baseline_deviations`。

#### B5 · 晨报与网页多指标摘要
`main.py`、`services/analytics.py`、`web_assets/static/js/views/report.js`：`brief --morning` 分开醒来日主睡眠与昨日步数、静息心率，分别对照 30 天。网页可预览并复制所选指标与等长上期或滚动 7 对 7，不自动发送。回归：`test_morning_brief_wake_date_and_missing_night`、`test_agent_brief_shares_only_checked_metrics_across_both_periods`。

#### B6 · 安装与最小同步权限
`server.py`、`main.py`、`storage/{__init__,migrations}.py`、`mcp-server-config.example.json`、`pyproject.toml`：完整模式 24 个工具，Agent 默认 6 个只读；仅显式 `--agent --allow-recent-sync` 增加 `sync_recent`，含当天 1–7 天，同库同账号每小时一次尝试。按需加载登录信息、校验身份，成功仅报新增天数和截止日。回归：`test_agent_config_example`、`test_sync_recent_opt_in_window_and_persistent_limit`、`test_sync_recent_redacts_upstream_failure`、`test_recent_sync_binds_original_account_and_drops_credentials`。

## 1.0.1（可信查询与个人 Agent，2026-12-20）

本次更新保持普通 MCP 23 个工具、`serve --agent` 5 个只读工具不变，重点修复同步证据、区间统计、登录与访问控制。最直接的变化：**没有同步过运动数据时，报告显示“未知”，而不是“运动 0 次”。**

### 升级前必读

- **先停旧进程并备份数据库、配置和凭据库。** SQLite 从 v7 离线升级到 v9，保留历史记录和原游标，不强制联网或重拉。旧数据不会凭空获得“已同步”证明。不要让新旧进程共用同一个库；降级时恢复升级前的匹配备份。
- **非回环监听必须设置 `MI_FITNESS_API_KEY`**，包括容器内监听 `0.0.0.0` 的 Docker 和 Compose 部署。浏览器在「接入」页填写对应访问密钥。
- **Web 扫码、密码登录和密钥管理必须另设 `MI_FITNESS_ADMIN_KEY`**，本机也不例外。管理请求仅允许本机直连或应用实际接收的 HTTPS，HTTP 反代回源和容器网桥不等于本机。CLI 登录不需要 Admin Key。
- 旧 Agent 若只解析文本 JSON，请设置 `MI_FITNESS_MCP_TEXT=json` 并重启。普通 `serve` 仍返回完整 JSON 文本。

### 同步、缺测与统计

- 成功分段与记录在同一事务提交，按账号、数据类型和日期保存完成证据。明确空页推进 `completed_through`，不伪造 `last_record_timestamp`；保留边界日回看，失败分段不产生证据，历史补缺不推进增量游标。
- 没有运动记录时，只有区间内每天都在日终后成功同步，次数、时长和热量才记为 0（`synced_empty`）。无证据或仅部分同步分别标记 `no_sync_evidence`、`partial_sync`，数值为 `null`。这不等于判断用户是否活动。
- 个人基线取本期首日**之前**的 30 或 90 天，返回起止日期和覆盖证据。示例：前 30 天日均 100 步、本期日均 1000 步，旧版基线为 970、差值为 30；修复后基线为 100、差值为 900。
- 已结束且有值的日期、进行中的今天、缺测日和未来日分开统计。今天和未来不进完整日覆盖率分母。周/月点保留桶标签，另返回实际统计起止日和观测天数。
- 步数、睡眠、心率、血氧、压力等指标分别检查两期覆盖；两期均完整且上期非零才显示变化率，覆盖不足不触发变化亮点。
- 主睡眠按醒来日归组，排除小睡；同日多个主睡眠取平均，趋势、报告和个人基线使用同一日值并标注口径。历史均值至少需要 7 个有效日，Pearson 相关系数至少需要 14 对且两列均有变化。

### 个人 Agent、报告与 Web

- `get_health_context` 支持 `start_date` 或 `days`，二选一；`brief` 支持 `--start-date`。未知字段报错，不再把拼错的查询当成默认 30 天。上期对比 `compare` 与个人基线 `include_baseline` 分开控制，`compare=none` 默认也关闭基线。
- `metrics` 限制查询、数值、覆盖、基线和关联分析；即使 `detail=full`，只选步数也不附带心率样本数或睡眠关联。报告只选一张图时默认只返回对应指标组；REST 支持逗号分隔的 `metrics`，MCP 使用数组。
- Agent 优先读取 `structuredContent`，成功时兼容文本默认只有一句；合法空结果不是执行错误。逐日序列和图表在 Agent 模式每期最多 31 天，长区间可查周/月或摘要。普通报告图表上限 366 天，无图上限 3660 天。
- Web「给 Agent」预览同步展示口径、来源和日期状态，保留有证据的运动零值。更新中英文接入说明、dot、Muse、Grok Bot / Gorkbot 的简报与本地 stdio 示例；不新增托管连接器。

### 访问控制、扫码、代理与导出

- 三个启动入口关闭代理头信任；API 校验直连来源、Host、Origin 和 Sec-Fetch-Site。默认同源，显式允许的跨域请求仍须提供有效访问 Key。文档和 OpenAPI 路由纳入鉴权。
- SQLite 只保存动态 API Key 的展示前缀与 SHA-256 摘要，已有 Key、吊销状态和密钥环地址保持有效。旧备份或 WAL 可能仍含旧值，曾泄露的 Key 应吊销重发。
- 密码登录每个 Web 进程 60 秒内最多尝试 5 次；合并账号拒绝提示，非安全浏览器上下文阻止发送密码。CLI 和 Web 复用同一份配置中的随机设备标识。
- 每张二维码独立维护 Cookie 和客户端，同一票据同时只进行一次长轮询。手机从「设置 → 小米账号」扫码。识别到票据 `dc` 与所选区域冲突时直接提示；未知区域不猜测，海外部署遇到区域不符可改用密码登录。
- 安装包补齐 HTTPX SOCKS 支持，`doctor` 检查代理初始化，不再静默退回直连。上游 `Retry-After` 不再被截短到 30 秒。CLI、REST 和流式 CSV 统一防护公式型文本，保留合法负数。

### 工程验证与边界

- 新增 `uv.lock` 用于源码开发复现；发布检查用干净虚拟环境安装实际 wheel，覆盖模拟 SOCKS 扫码、demo Web/REST、普通及只读 stdio、结构化结果与兼容文本。
- 本地 Python 3.12.10 合成数据测试 591 项通过；原版及独立回滚副本各 568 项通过。15 轮、每轮 6 个并发 SQLite 首次打开及读写通过，未复现偶发锁问题。
- 同机 demo 对照：7 天步数和睡眠 `full` 响应从 5280 降至 2888 字节；15 次强制刷新中位数从 3.49 降至 2.02 ms。5 次握手中位数从 866 降至 851 ms，冷启动基本持平。字节数不是 Token 计数，建议复用 stdio 进程。
- 未使用真实小米账号，也未逐一认证第三方客户端。跨时区日切归一化、相关性显著性和离群值处理、REST 同步取消与百分比进度、GDPR 离线导入不在本版。

## 1.0.0（个人 Agent、交互式区间报告与账号密码登录）

从 0.8.1 升级：继续使用 SQLite schema v7 和已有默认账号，不需要重建本地库。完整 `serve` 仍可用；新配置示例默认启用 `--agent --demo`，连接真实数据前请自行移除 `--demo`。需要运动详情的旧客户端请用 `detail=full` 或显式指定 `fields`。

已知限制：只读模式限制 MCP 工具，不限制宿主的文件访问权限。云端 Agent 的摘要分享由用户手动完成，不是托管连接器。各区域小米真实登录及第三方客户端未逐一实测，遇到验证挑战可改用扫码。同步过程中跨查询的读数可能来自不同批次，完成后请刷新。

- **个人 Agent 接入**：`serve --agent` 限制为 5 个本地查询工具，直接调用也校验白名单，附带只读标注和数据模式；覆盖查询也支持结构化结果。新增 `brief` 命令与洞察页「给 Agent」摘要预览，按需分享汇总，不自动上传。中英文 README 补充账号密码登录、默认账号切换、云端摘要与本地 stdio 接入。
- **可交互区间报告**：洞察页新增四指标大屏、等长上期虚线对照、逐日读数、下钻、手机排版与打印样式。REST/MCP 报告按需加入 `chart_metric`（最多 366 天），缺测保留空位，主睡眠不混入小睡。默认报告与数据库格式不变。
- **Personal Agent**：覆盖查询可选 `include_fields` 查看本地数值字段非空行数；仅步数的精简上下文不再扫描其他健康表；运动列表的 `compact` 改为真正的精简投影，显式 `fields` 优先。
- **账号密码登录**：新增小米账号密码登录模块（`auth/password_login.py`）、REST `POST /api/auth/login`、CLI `mi-fitness-mcp login`（及 `setup --username`）与 Web 仪表盘「接入」页登录表单。密码仅直连 `account.xiaomi.com` 换取 `passToken`，永不落盘、不写入日志、不在前端 `api.js` 响应日志驻留；签发前通过云端适配器实测校验凭据，首次登录在跨进程锁内自动配置默认账号且不覆盖已有默认配置；遇到图形验证码或二次安全验证时返回清晰状态与官方域名白名单验证链接，并引导一键切换扫码登录。
- **MCP 可信度与校验**：23 个 MCP 工具统一错误语义（错误、不完整、部分完成或取消时返回 `isError=true` 与结构化 `error_code`/`retryable`，合法空数据保持 `isError=false`）。严格校验整数、布尔、枚举与字段列表（拒绝 `limit=1.9`、未知枚举等隐式截断/空查）。四类原始样本工具支持零 `OFFSET` 键集游标分页（`cursor` / `next_cursor`）与统一截断信号（`total_available`/`has_more`/`truncated`，显式传入 `limit` 时亦提示）。
- **MCP Token 精简与多指标分析**：新增核心工具 `get_health_context`（一次调用汇总睡眠、活动、心率、压力、血氧多指标统计、上期变化、个人基线、数据覆盖率与缺测说明）及 `cancel_sync`。查询与摘要工具支持可选 `detail`（`summary`/`compact`/`full`）与 `fields` 字段筛选；`get_period_report`、`get_sleep_summary`、`get_heart_rate_summary`、`get_personal_records`、`find_data_gaps` 等全部 9 个分析工具均返回结构化 `structuredContent` 与指标级 `evidence`。
- **MCP 并发缓存、智能同步与启动提速**：MCP 响应缓存支持 8 MiB 字节预算、256 KiB 单条跳过上限，以及同一数据库快照版本下的并发 `force_refresh` 请求合并；消除重复 JSON 编解码，增加工具级 P50/P95 延迟与响应体积统计（`get_cache_stats`）和查询超时保护；`sync_data` 暴露 `gaps_only`、`preview_only` 与实时分块进度回调。通过延迟加载云端适配器与 `services` 子模块、批量读取凭据并精简 CLI/MCP 导入链降低冷启动耗时。
- **前端性能与液态玻璃体验**：统一服务挂载 `GZipMiddleware` 并为 `/static/*`（`must-revalidate`）与 `/static/vendor/*`（`immutable`）分层设置 `Cache-Control`；`chart.umd.min.js` 使用 `defer` 非阻塞加载，7 个视图按需动态懒加载并拆分睡眠元数据；客户端新增带鉴权隔离的 20 秒 GET 缓存、并发去重与首页至趋势页缓存预热；睡眠页切换夜晚 0 请求原地刷新并支持键盘操作，洞察页修改步数目标仅局部刷新个人纪录；Chart.js 缓存样式变量/渐变、限制 DPR ≤ 2 并在大数据或切主题时跳过动画；修正 4 处液态玻璃 WCAG AA 对比度问题、将 `backdrop-filter` 收缩至浮动导航栏并补齐弹窗 `aria-labelledby` 与焦点陷阱。
- **构建、Docker 与 CI/CD**：`pyproject.toml` 切换为 Hatchling 动态单源版本、PEP 639 许可证声明（含 Chart.js 许可证）、`Metadata-Version: 2.4`、去重 extras 与 sdist 瘦身（剔除截图及仓库元数据，约缩减 550 KiB），新增 `python -m mi_fitness_mcp` 入口与 `adapters/__init__.py`；`Dockerfile` 升级为依赖分层缓存、无 `pip` 的 `/opt/venv` 运行时、预编译 `.pyc`、`0700 /data` 及轻量化 `http.client` 健康探针，`docker-compose.yml` 增加只读根文件系统与最小权限加固；GitHub Actions 全量升级至 Node 24 动作，新增发布标签一致性校验、`SOURCE_DATE_EPOCH`、`twine check --strict`、无扩展裸 wheel 验证、Docker SBOM/provenance 及 Dependabot 配置。
- **界面**：浮动玻璃导航、日夜活动环、移动端底栏、日期范围弹窗和指标详情跳转。首页步数、心率和压力图原地切换；系统减少动态效果时关闭图表和界面过渡。所有字体、图标和图表均在本地使用。
- **个人洞察**：新增 REST `/api/personal-insights` 与 MCP `get_personal_insights`（结构化结果和兼容文本）。30/90 天个人基线排除目标日，显示有效天数和历史配对相关性；样本不足或无变异时不推断相关性。
- **智能补缺**：`POST /api/sync` 可选 `gaps_only`，在同步锁内按类型重查整日缺口，保留普通增量游标。仅支持 1–90 天和五类日常数据，不修复部分缺测。
- **本地维护**：新增 `database check/backup/restore`，只读检查当前版本来源，健康数据和游标复制到新文件，不复制密钥，不覆盖在用库。重复候选只统计、不删除。
- **长区间**：开启缓存后，至少 90 天的心率、血氧和压力趋势（不含 latest）按首尾整月读取并裁切。对实际查询跨度为 180–3,660 天且有时间索引的趋势、心率汇总和报告采样指标，复用重叠月份。合并时先累加样本总和与样本数，再计算均值。分段读取期间检测到写入时，整段重读该指标。仅进程内缓存，不改库表。
- **性能验证**：离线扩展基准新增连续切换 8 个年度区间和精简首页请求。真实 stdio 检查改为逐个核对已注册工具名，修复新增个人洞察后仍假定只有 20 个工具的问题。
- **总览**：新增只读 `GET /api/dashboard`，将结束日快照、区间报告和五条趋势的 7 次请求合成 1 次。首页用 `compact=true` 复用趋势统计，跳过上期报告和相关性计算，默认请求仍返回完整数据。沿用账号鉴权和数据版本缓存，原有独立接口保留。合并请求不代表并发同步期间的跨表事务快照。
- **趋势**：步数、距离、活动消耗、睡眠时长、运动时长及运动消耗支持在周/月视图切换合计和有效日均。显示有效天数、缺测天数与最后记录日。总览和趋势的按日主图保留缺口，不再跨缺测日连线。修正 7,999 步因取整被判为完成 8,000 步目标。
- **来源**：REST `/api/metric-series` 保留原有 `status/count/data` 并新增与 MCP 相同的 `evidence`。整个区间没有静息样本时保留旧的全样本回退，明确标识来源，避免误作静息测量。周/月累计类指标的有效日均单位标为 `/day`。
- **最新读数**：总览与最新体测不再只选本地时间倒序的前 8 条；支持时区变化、夏令时回拨和同一时间多条记录。按本地日期归组，在组内按实际时刻比较。
- **性能**：同一区间的趋势切换复用按日统计，按日取最新值无需把全部分钟样本转成 Python 字典。沿用 SQLite schema v7，无需迁移；缺失索引、非标准时间或多偏移混合可能需要逐行比较。仅用合成数据验证。

## 0.8.1（跨午夜睡眠去重与缺测查询提速）

- **睡眠**：同一账号内按精确记录 ID 或有效的入睡时刻去重，覆盖跨午夜、时区修正和重复的本地钟点。优先保留有效区间及分期覆盖证据更完整的版本；不同入睡时刻的独立记录保留。替换旧版本（包括 ID 变化）、删除重复行和推进游标在同一个事务中完成，替换计为更新。感谢 [@Yannz02](https://github.com/Yannz02) 提交 [PR #6](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/pull/6)。
- **缺测查询**：心率、压力与血氧按有记录的本地日期跳读索引。长断档不再触发逐样本扫描；小而稀疏的区间、旧库异常日期与缺索引仍有兼容回退，不改 SQLite schema。
- **同步边界**：分段大小必须为正；带账户的同步写入在开启事务前拒绝混入其他账号的样本。普通批量写入仍支持多个账号，游标仍使用本地测量日。
- **验证**：扩展基准绑定合成数据库；新增日期、幂等写入、分页、睡眠、步数覆盖和缓存的确定性属性测试。见[不变量与反例](docs/INVARIANTS.md)。
- **升级边界**：无需迁移或重建数据库。历史重复睡眠在重同步匹配记录时修正，不在启动时批量改写。旧分期只存分钟总量，覆盖相近不等于已证明明细连续；上游真实账号跨区域行为未验证。

## 0.8.0（同步续跑与模块拆分）

- **同步**：损坏记录的失败详情与日志只显示数据类型、日期范围、固定错误类别、字段名和类型，不包含原始值。部分完成或不完整时会列出未处理日期，并可从首个失败分段续跑到原定结束日期。
- **睡眠**：分期明细连续覆盖整个会话时按分期计算时长；否则按起止时间跨度和可用的清醒时长计算。不再猜测云端 `duration` 的口径。圆周均值无定义时回退到输入中位数，结果不受记录顺序影响。
- **接入与发布**：上下文超过软上限时记录计数，不驱逐正在同步的上下文。升级 CI 中的 checkout 和 setup-python；补充凭据存储、原子游标及发布检查文档。
- **模块拆分**：按职责拆分 REST 鉴权／同步／查询、各类云端记录解析、SQLite 迁移与读取和 MCP 查询工具。现有 REST 路由、MCP 工具定义、CLI 命令和导出格式保持兼容。
- **验收边界**：使用合成云端数据，真实账号跨区同步仍待验证。

## 0.7.9（损坏记录与发布门槛）

- **同步**：所有指标使用同一个记录解码器。非空 `value` 的 JSON 损坏或类型不符时，当前分段标为 `incomplete`（`invalid_record`），不写入记录或推进游标；此前成功的分段和其他独立数据类型不受影响。错误只包含数据类型、日期范围和固定类别。明确空页、空值、已有设备缺测哨兵、真实 0 步和仅有热量的有效日期保持可区分。无需迁移数据库。
- **发布**：复用 CI 的 Python 3.11–3.13 矩阵，验证同一个发布提交；矩阵通过后，把实际构建的 wheel 安装到独立虚拟环境，跑 demo Web/REST 与真实 stdio MCP（同时验证结构化结果和兼容文本），随后才允许 PyPI 和 Docker 发布。

## 0.7.8（可信同步）

- **步数统计**：总览、报告、REST 与 MCP 将明确的 0 步计入有效日，排除没有步数的活动日。SQLite schema v7 离线升级、保留历史原值；旧正步数照常统计，未标记的旧 0 保守视为未知，查询与导出分别用 JSON `null` 与 CSV 空单元格表示未知。
- **分页完整性**：活动与运动分页共用终止检查；缺失/重复游标或结构不全为 `incomplete_page`，不提交当前块记录或游标；此前成功的块保留，重试幂等，明确空页正常成功。
- **MCP 与首次同步**：关键工具同时返回结构化证据与兼容文本；Web 扫码后由用户检查连接、选择日期并启动同步，有数据才打开趋势，无数据或不完整留在同步页。
- **已知限制**：旧 0 无法离线追溯来源；真实账号及跨区域上游响应未验证。仅重试失败块不会拉取还未处理的后续块。
- **验收覆盖**：固定时区的七天数据、旧 SQLite 库及分页断点重试；演示 REST、模拟扫码到首张图表（桌面和移动布局）以及真实 stdio MCP 传输。

## 0.7.7

- **活动同步**：每日活动拉取窗口向前后扩展覆盖设备本地日与次日补传窗口，游标改为按测量日推进并自动回看一天，且同步期间绕过旧的云端页缓存，避免按天分块遗漏凌晨数据或增量同步错过次日补传。
- **默认账号一致性**：统一 `load_default_account` / `save_default_account`，仪表盘、CLI 与 MCP 在同一跨进程锁内原子读写账号与区域；配置写入失败时自动恢复并校验原凭据，同账号历史半配置状态可平滑修复。
- **跨进程同步互斥**：新增基于数据库路径与账号哈希的非阻塞文件锁（`Database.sync_lock`），同一数据库、同一账号的并发同步在拉取云端数据前即被拦截（REST 返回 HTTP 409，CLI/MCP 返回明确错误）。
- **浏览器存储容错**：禁用或拒绝浏览器存储时，API Key 与 Admin Key 均平滑回退至页面内存；状态请求失败不再阻塞接入页渲染；同步页任务记忆与主题/日期范围持久化同步容错。
- **验证**：新增 17 项回归测试，本地 Ruff 与全量 `pytest`（392 项）全部通过；MCP 工具定义、REST OpenAPI 契约及 16 份导出格式保持不变。

## 0.7.6

- **每日活动**：拉取时多覆盖一天的上传窗口，仅写入请求区间内的测量日。按天分块或单独重同步次日，不会再用迟到的尾段数据覆盖前一天的完整步数、距离和热量。
- **默认账号**：扫码与 CLI 配置共用跨进程锁；扫码首配重新检查磁盘配置和默认凭据，已有默认账号时仅为扫码账号发独立 Key。
- **同步一致性**：同一账号的默认凭据与签发 Key 共用同步占位和状态。分块记录与游标同事务提交，失败一并回滚；REST 和同步服务拒绝显式空数据类型列表。
- **浏览器接入**：会话存储写入或删除失败时，Admin Key 的当前标签页内存值优先生效。
- **验证**：新增 17 项回归测试。Windows 实测 Python 3.12、3.13 各 **375 项通过**；Python 3.11 **373 项通过、2 项按设计跳过**（需 eager task factory）。20 个 MCP 工具定义、27 条 REST OpenAPI 路径及组件和 16 份 CSV/JSON 导出均与 `2bd317b` 一致。

## 0.7.5

- **接入与鉴权**：仪表盘可直接保存或清除 API Key 和仅保留在标签页会话中的 Admin Key；凭据变更刷新状态，并发 401 不再反复弹出提示。扫码支持区域选择，首次成功后保存为 MCP 与 CLI 可用的默认账号；演示模式禁止签发真实 Key 或联网扫码。
- **并发与同步**：修复 eager task factory 下的缓存死锁及旧刷新覆盖新值，避免被吊销或驱逐的用户上下文重新启动同步。同步超时时保留已提交分块的计数和进度；修复 Windows 凭据文件锁、重复数据类型及最大日期边界。
- **查询与云端数据**：万年跨度的缺口报告不再逐日枚举，SQLite 密度探针按窗口定位；拒绝超界分页值、倒置导出日期和重复 Host 头，并支持带端口的 Host 白名单。隔离畸形云端记录，修正跨零点步数与无效时间戳、睡眠和运动字段的回退。
- **前端、CLI 与打包**：修复图表字体、配色、目标参考线和全零轴，改善移动端主题切换与窄屏布局；加固原子配置写入、只读路径和 CLI/MCP 参数处理，移除未使用的直接依赖和 Smithery 配置项。
- **验证**：新增 57 项回归测试。Windows 实测 Python 3.12、3.13 各 **358 项通过**；Python 3.11 **356 项通过、2 项按设计跳过**（需 eager task factory）。20 个 MCP 工具定义、27 条 REST OpenAPI 路径及组件、16 份 CSV/JSON 导出的 SHA-256 均与 `ece68be` 一致。

## 0.7.4（安全与并发加固、统计数学修正、云端哨兵容错与 Docker 开箱体验修复）

### 安全与持久化

- **Host 白名单严格化与 IPv6 修复（`security.py`）**：拒绝 `[::1].evil.com`、`localhost:evil.com`、非法端口等绕过形式；支持裸 `::1` 与局域网 IPv6 地址匹配；空白/逗号环境变量 `MI_FITNESS_ALLOWED_HOSTS` 自动回退本机回环而非锁死全部请求；修复 `build_async_http_client(trust_env=True)` 异常代理降级时的重复关键字 `TypeError`。
- **API Key 吊销上下文驱逐与容量上限（`api.py`）**：`app.state.contexts` 改为有界 `OrderedDict`（上限 64）；`DELETE /api/auth/keys/{prefix}` 同步驱逐并关闭不再被引用的 `UserContext` 及其 `httpx.AsyncClient`（正在同步时标记空闲后自动关闭）。
- **SQLite `-wal`/`-shm` 权限收紧与加密凭据库原子化（`storage/__init__.py`、`security.py`、`auth/__init__.py`）**：新建数据库在开启 WAL 前以 `0600` 预创建，消除 `-wal`/`-shm` 侧边文件 `0644` 可读窗口；加密凭据库新增跨进程文件锁、`fsync` 落盘与 Windows `os.replace` 短退避重试；`save_mi_fitness_token` / `delete_mi_fitness_token` 改为单次原子批量写入（keyring 失败自动回滚）。

### 并发、缓存与生命周期

- **Singleflight 取消隔离与失效竞态修复（`cache.py`）**：`TTLCache.get_or_set_async` 改用引用计数共享任务，Leader 取消/超时不再向健康 Follower 注入 `CancelledError`；引入单调失效 epoch，避免 `clear()`/`delete()`/`force_refresh` 被在途旧查询回写污染；`MI_FITNESS_CACHE_ENABLED=0` 完全跳过 Singleflight 并累计 `bypasses`；`_inflight` 改为 `WeakKeyDictionary` 消除事件循环泄漏。
- **云端刷新与 API 生命周期加固（`mi_fitness_cloud.py`、`api.py`）**：`_refresh_auth` 被取消时恢复 `_connected` 状态，避免毒化存活并发请求；`lifespan` 停机改用 `asyncio.to_thread(db.close)` 避免与流式导出死锁并对关闭错误逐项隔离；`create_key` 请求取消时释放 `httpx.AsyncClient`；`post_sync` 先注册任务表再创建后台任务，兼容 Python 3.12+ eager task factory。

### 数据分析、云端容错与 MCP/CLI

- **统计与查询语义修正（`analytics.py`、`query_service.py`、`demo.py`）**：
  - 修复 `get_personal_records` 在当天步数尚未达标时将连续达标天数 `current_goal_streak_days` 清零的问题，并校验 `step_goal >= 1` 与未来日期边界。
  - 修复 `get_metric_series` 按日查询静默忽略 `aggregation`、按周/月查 `min`/`max` 先日均再取极值，以及 `resting_heart_rate` 与 `how == "min"` 耦合的问题。
  - 睡眠平均入睡/起床时间与波动改用圆周均值（circular mean），消除跨 `00:00`/`18:00` 的 12 小时跳变；加固 `stages="null"` 读取、跨时区最新记录排序、`find_data_gaps` 区间交集及 `0001-01-01` 溢出边界；向嵌套缓存子查询透传 `force_refresh`。
  - 修复演示数据 `demo.py` 当日无静息心率样本及超大 `days` 跨度下体脂越界问题。
- **严格日期校验、云端空值/哨兵容错与 MCP/CLI 守卫（`storage/__init__.py`、`models/__init__.py`、`constants.py`、`mi_fitness_cloud.py`、`server.py`、`main.py`）**：
  - `validate_date` 与 `DailyActivity.date` 强制 10 位标准 `YYYY-MM-DD`，杜绝 `"2026-1-5"` 导致的 SQLite 字典序静默空查；`QueryService` 全方法补齐前置日期区间与非负 `limit` 校验；`export_rows` 拒绝空列并确保单数值列 CSV 输出字符串。
  - 云端适配器安全容忍 `"result": null` / `"data_list": null` / `"sport_records": null` / `"value": null`、脱腕 `bpm=0`、体脂/运动/血氧/压力 `-1`/`255` 哨兵值，支持浮点 `visceral_fat`（如 `8.5`），并在 `_login_with_token` 中拒绝空 Cookie/凭据；`HEART_RATE_ZONES` 静息下界改为 `1 bpm`。
  - MCP 工具优雅处理 LLM 传入的显式 `null` 可选参数并拒绝负 `limit` 或字符串伪装数组；`mi-fitness-mcp setup` 重配账号时保留已有自定义 `config.json` 字段。

### Docker、CI 与 Web 前端

- **Docker 与发布流水线（`Dockerfile`、`docker-compose.yml`、`publish.yml`）**：容器内 `GET /healthz` 回环探针豁免自定义 `MI_FITNESS_ALLOWED_HOSTS` 拦截；运行时镜像预装 `tzdata` 并在 `docker-compose.yml` 提供 `TZ` 默认值，同时放开 `MI_FITNESS_SECRET_KEY` 硬阻断以便 `MI_FITNESS_DEMO=1` 与 `MI_FITNESS_SECRET_KEY_FILE` 开箱运行；`publish.yml` 禁止 pre-release 覆盖 `:latest` 标签。
- **前端细节修复（`sync.js`、`format.js`、`ui.js`、`access.js`）**：同步任务进入终态后立即清理 `sessionStorage` 中的任务 ID；`duration()`/`pace()` 改为先整体四舍五入（杜绝 `"5'60\""` / `"6 小时 60 分"`）；`modal().close()` 幂等化并在路由离开接入页时自动关闭扫码弹窗。
- **测试**：新增 20 项覆盖安全、Singleflight、存储、云端解析、统计数学、API/MCP/CLI 与前端的回归测试，测试套件扩充至 **301** 项并全部离线通过。

## 0.7.3（仪表盘鉴权与资源回收加固、扫码长轮询串行化与 API 状态/日期边界修复）

### 修复

- **前端错误响应空值隔离与页面防崩溃（`api.js`、`insights.js`、`overview.js`）**：非 2xx 响应（如 `401` 未授权、`503` 未配置）不再把 `{detail: "..."}` 误塞入 `res.data`，统一返回 `data: null`，彻底消除洞察页与概览页在鉴权失败或未配置时抛出 `TypeError` 崩溃的问题；同时移除概览页冗余的 `/api/heart-rate-summary` 请求。
- **Chart.js 实例与 `ResizeObserver` 生命周期回收（`charts.js`、`app.js`）**：新增 `destroyChartsIn(root)` 与断连节点自动清理，在视图切换销毁旧 DOM 前同步销毁所有图表实例并移除主题重绘监听，杜绝长时间使用仪表盘时的 Canvas / 内存泄漏。
- **扫码登录长轮询串行化与资源释放（`access.js`、`api.py`）**：
  - 将前端扫码轮询由重叠 `setInterval(2500)` 改为等待单次 15 秒长轮询返回后再调度的串行 `setTimeout`，在确认、过期、`401`/`404` 或切页/关窗时立即停止并调用 `URL.revokeObjectURL()` 释放二维码 Blob。
  - 修复 `GET /api/auth/qr/{token}.png` 在扫码确认/过期清除 PNG 后触发 `KeyError` 返回 HTTP 500 的问题（现返回 `404`）；`qr_start` 下载二维码增加 `raise_for_status()` 校验。
- **未配置账号状态准确回显与事件循环非阻塞（`api.py`）**：修复无默认凭据时 `GET /api/status` 返回 `503` 导致仪表盘误报“后端离线”的问题，现准确返回 `200 {"mode": "not_configured"}`；将 `GET /api/auth/keys` 改为同步端点交由线程池执行，避免 SQLite 读取阻塞 FastAPI 事件循环。
- **前端异步竞态与后端日期边界校验（`views/*.js`、`analytics.py`、`storage/__init__.py`）**：为趋势、睡眠、洞察、数据、接入页补齐单调请求序号与 `root.isConnected` 守卫，防止快速切换筛选或切页时旧响应覆盖新内容；`get_sleep_summary`、`find_data_gaps` 显式拒绝 `start_date > end_date`（返回 `400`），`Database.distinct_dates` 补齐 `end_date` 校验。
- **测试**：新增 6 项后端与 Node.js 前端回归测试，测试套件扩充至 **281** 项并全部离线通过。

## 0.7.2（代理容错、Docker 健康检查与 `--host 0.0.0.0` 白名单及云端字段健壮性修复）

### 修复

- **代理 / `NO_PROXY=[::1]` 环境容错**：新增 `build_async_http_client()`（同时覆盖云端适配器与扫码登录客户端），当环境变量含 `[::1]` 等 `httpx` 无法解析的代理写法时自动记录警告并降级为直连（合法代理继续生效），并将 `_build_client()` 移入 `connect()` 的 `try` 块内，彻底杜绝代理环境登录直接崩溃。
- **Docker `docker run` / `--host 0.0.0.0` Host 白名单修复**：修复绑定 `0.0.0.0` / `::` 时误将 `MI_FITNESS_ALLOWED_HOSTS` 设为 `"0.0.0.0"` 导致 `127.0.0.1` / `localhost` 返回 HTTP 403 的问题；绑定指定局域网 IP 时同时保留回环地址。
- **Docker `HEALTHCHECK` 兼容静态 API Key 与代理环境**：新增无敏感数据的纯存活探针 `GET /healthz`（免 `X-API-Key` 鉴权），`Dockerfile` 健康检查改用 `/healthz` 且显式绕过环境代理，解决开启 `MI_FITNESS_API_KEY` 后容器恒定 `unhealthy` 的问题。
- **云端字段解析健壮性**：
  - `iter_sleep_sessions` 的 `is_nap` 改为安全布尔解析（避免字符串 `"false"`/`"0"` 被 `bool()` 误转为 `True`）；`_sleep_stage_name` 对未验证/未知分期码（如 `1`）按码去重记录一次 `warning` 日志。
  - `iter_body_measurements` 跳过非法 `weight <= 0` 记录，并对 `bmi` 使用 `_optional_float`（解决基础体脂秤返回 `bmi: 0` 触发 `gt=0` 校验崩溃）；`_optional_float` / `_optional_int` 安全处理空串 `""`；心率构建兼容 `null` 数值字段。
- **CLI `report --period month --end-date` 修复**：当显式指定历史 `--end-date` 时，月报起始日期按 `end_date - 29 天` 计算而非按今天倒推。
- **文档与测试**：`README.md` / `README.en.md` 版本徽章升级为 PyPI 动态徽章；新增 7 项回归测试，测试套件扩充至 **275** 项并全部离线通过。
- **发布说明**：[PyPI 发布两次失败](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/runs/47857051322)，两次构建和 Docker 发布均成功；PyPI 没有 0.7.2，失败根因未核实。[0.7.3](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/runs/47860872701) 和 [0.7.4](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/actions/runs/47985688248) 的发布流程成功，`uvx` 用户请用 0.7.3 或更新版。

## 0.7.1（云端步数去重、睡眠分期映射、净睡眠时长与午睡识别修复）

> 感谢社区贡献者 [@DuanZGit](https://github.com/DuanZGit)（PR #1）与 [@codinglemom](https://github.com/codinglemom)（PR #2）基于真实国服小米运动健康云端响应与 App 界面逐项验证并提交修复！
> 老用户升级后建议重拉一次活动与睡眠以原地覆盖历史 SQLite 数据：`mi-fitness-mcp sync --type daily_activity --full` 与 `mi-fitness-mcp sync --type sleep --full`（如需更早历史可加 `--start-date YYYY-MM-DD`）。测试套件扩充至 **268** 项。

### 修复

- **修正睡眠分期状态码映射（`_sleep_stage_name`）**：对照国服云端顶层 `sleep_deep/light/rem/awake_duration` 实测校验，将状态码修正为 `2=deep`、`3=light`、`4=rem`、`5=awake`（未观测到的 `1` 回退为 `light`）。
- **多源日常活动 30 分钟桶去重（`iter_daily_activity`）**：小米云端同时返回手环与手机（`hlth.gen_*`）的多 `sid` 记录时，按本地 30 分钟桶 `(raw_ts + zone_offset) // 1800` 分源汇总并择优，消除步数/距离/热量 1.2×–2.7× 重复累加。
- **修复睡眠时长二次扣减清醒时间（`iter_sleep_sessions`）**：识别国服云端 `duration` 为净睡眠分钟数的格式，避免再次减去 `awake_minutes`；同时保留旧版总跨度格式兼容，并对 `duration=0` / 空串回退时间戳跨度做边界防护。
- **修复白天午睡 `is_nap` 缺失识别**：当国服记录省略 `is_nap`、无分期明细且显式返回全 0 的 `sleep_*_duration` 字段且净睡眠 `< 180` 分钟时自动识别为午睡，同时避免误伤不含分期字段的旧版短夜睡眠。

## 0.7.0（单栈架构统一、MCP SDK v2、Chart.js、Docker 与 PyPI 发布就绪）

### 架构与协议升级

- **移除 Flask，统一单栈 FastAPI 单端口（`8321`）**：Web 仪表盘（`/`、`/dashboard`、`/static/*`）与 REST API（`/api/*`、`/docs`）合并到同一 FastAPI 进程与端口 `8321`，彻底消除双 Web 框架依赖、反向代理多跳与 `8321/8322/8323` 端口分裂；浏览器访问 `/` 返回仪表盘壳页面，API/curl 访问 `/` 返回 JSON 服务元数据（另提供 `/api/info`）；`web`/`webui` 命令保留为兼容别名。
- **升级至 MCP Python SDK v2（`mcp>=2.0.0,<3`）**：移除 `<2` 版本锁定，迁移至 v2 `Server(..., on_list_tools=..., on_call_tool=...)` 与 `input_schema`，并在握手 `serverInfo` 中准确声明版本号。
- **20 个 MCP 工具 Schema 全面国际化**：工具描述、参数说明与截断提示统一改为清晰英文（保留全部工具名与参数结构零破坏性兼容），全面兼容 Glama / Smithery 与全球 MCP 客户端，中文提问仍自然以中文回复。

### 前端图表与视觉

- **本地打包 `Chart.js 4.6.3`（零 CDN / 零外链）**：在 `web_assets/static/vendor/` 本地内置 MIT 许可的 `chart.umd.min.js`，以高分 Canvas 图表引擎升级全部折线/面积/柱状趋势图（含目标参考线、悬浮准星、平滑提示框、明暗主题即时切换）及睡眠分期水平区间图，继续严格遵守 `script-src 'self'` CSP 与离线可用隐私承诺。
- **品牌 Logo 与最新首屏动图**：新增原创极简 SVG Logo（`docs/images/logo.svg` 与仪表盘 favicon），基于最新日期与 `Chart.js` 仪表盘重新录制首屏演示动图 `docs/images/demo.gif` 及三张视图截图。

### 安全、部署与分发

- **无头 Linux / Docker 加密凭据库**：新增基于 `cryptography`（`AES-256-GCM` + `Scrypt`、`0600` 权限原子落盘）的本地加密凭据库，通过 `MI_FITNESS_SECRET_KEY` 或 `MI_FITNESS_SECRET_KEY_FILE` 启用；当系统无 keyring 且未配置主密钥时明确报错，彻底告别明文 `keyrings.alt` 兜底。
- **安全策略完善**：重写 `SECURITY.md`，明确 GitHub Private Vulnerability Reporting 漏洞上报通道、支持版本范围与 72h 响应周期。
- **容器化与自动化发版**：新增多阶段精简 `Dockerfile`（非 root 用户、单卷 `/data`、健康检查）、`docker-compose.yml`、`.dockerignore`、PyPI OIDC Trusted Publishing + 多架构 GHCR 发布流水线 `.github/workflows/publish.yml`、`glama.json`、`smithery.yaml` 及 3 套 GitHub Issue 模板。
- **文档与工程规范**：明确 `pyproject.toml` 维护者身份与元数据；按真实用户视角重写 `README.md` 并新增完整英文文档 `README.en.md`（技术架构与基准下沉至 `docs/ARCHITECTURE.md`，MCP 配置改用零 PATH 坑的 `uvx` / 绝对路径方案，首页突出本地 SQLite 留存与流式导出避险能力）；按领域语义重命名内部测试文件（去除“第几轮”黑话）。

### 性能优化（实测对比 `v0.6.0` 与优化前 `v0.7.0`）

- **SQLite 原生 RFC 4180 CSV 流式投影**：`Database.export_rows(..., as_csv=True)` 直接在 SQLite C 层完成 CSV 拼接与逗号/双引号/换行安全转义，移除 `csv.writer` + `StringIO` 逐行桥接；全年 52.6 万行心率 CSV 导出耗时 **669.9 → 531.2 ms（-20.7%）**，API Python 峰值内存 **0.663 → 0.259 MiB（-60.9%）**，全部 16 份 CSV/JSON 导出 SHA-256 与历史版本 **100% 逐字节一致**。
- **单栈 FastAPI 响应缓存与中间件合并**：合并 Host 白名单与安全头为单层 `LocalSecurityMiddleware`（并为本地 `/static/vendor/*` 添加 `max-age=86400` 缓存），缓存仪表盘 HTML 字节；16 个只读端点新增预序列化 `api_json` TTL/Singleflight 缓存，热命中零线程池跳转、零 `jsonable_encoder`（ASGI 8 面板并发热刷 **12.31 → 6.55 ms，-46.8%**），并随 SQLite 写入版本号与 `clear_cache()` 自动失效。
- **同步链路与加密凭据库提速**：云端高频采样支持整批 JSON 解码（3.4×）、零采样键/标量尺寸缓存的精确页预算评估、无逐条协程切换的心率批拉取与单元组直连编码，全年 52.6 万行同步耗时 **8,082 → 7,666 ms**（纯 Python 同步开销 **-15.6%**）；大响应的 `base64 + RC4 + json.loads` 合并为单次后台线程卸载；加密凭据库新增 Scrypt 派生密钥 LRU 与原字节比对快照缓存，重复读取 **28.66 → 0.137 ms（209×）** 且实时检测任意单字节篡改。
- **MCP v2 协议吞吐与 Schema 瘦身**：精简全部 20 个英文工具描述与重复枚举，Schema 体积从 **13,186 → 9,846 B（-25.3%，约 2,462 tokens，比 `v0.6.0` 再省 16.1%）**；得益于 MCP SDK v2，stdio 串行热调用 P50 降至 **0.468 ms（较 `v0.6.0` -51.8%）**，8 路并发冷查询期间 ping P95 降至 **3.90 ms（-53.0%）**。测试套件扩充至 **264** 项并全部离线通过。

## 0.6.5（大文件流式导出）

- 心率、血氧、压力与异常心跳支持在 CLI 分批导出，不再要求安装 REST API 扩展；CSV 和 JSON 文件格式不变。写盘成功前会保留原文件。
- 仪表盘可在支持原生文件选择器的浏览器里把数据直接写入文件，其他环境仍可常规下载。取消选择不会启动导出请求。

## 0.6.1（同步体验与稳定性修复）

- 修复覆盖索引升级后同时间样本改变顺序、批量语句超过 SQLite 连接的变量上限，以及混合大小的云端记录绕过缓存预算的问题。
- 将 API Key 写事务移出 REST 事件循环；心率区间统计将索引扫描限制在查询日期范围内。
- 仪表盘在刷新或切回同步页时接续当前任务，显示分块进度，支持单独重试失败段、从洞察页补拉缺口。同步任务进度仅对同账号开放，服务重启后不保留。
- 区间报告同时显示本期和上期的数据覆盖；活动记录不足整期时保留原值，不报告活动指标百分比变化。

本地合成基准：查询单日 1,440 条心率样本时，如果库中另外有 60,000 条更早的非被动记录，心率汇总 P50 从 3.002 ms 降到 0.207 ms。

## 0.6.0（第三轮深度性能优化与并发加固）

### 优化

- **SQLite 原地覆盖索引与 `mmap_size`（`SCHEMA_VERSION = 6`）**：
  - 将 `heart_rate_samples`、`spo2_samples`、`stress_samples` 的时间与过滤索引原地升级为覆盖索引（保留原索引名与同刻排序语义，不增加额外 B-Tree 数量），旧库升级在 `BEGIN IMMEDIATE` 事务内原子重建变更索引；为常规线程连接启用 `PRAGMA mmap_size=128 MiB`（导出专用连接保持无 mmap 以维持低 RSS）。
  - `period_heart_rate_stats` 与 `heart_rate_summary_data` 在同一只读快照内利用覆盖过滤索引剥离稀有静息/非被动样本，主扫描彻底消除 `sample_type` 字符串比较（缺索引时自动回退）。
  - `_indexed_days()` 移除 2.8 年（1,024 天）硬上限，超长跨度改为首/中/尾 O(1) 32 天窗口密度探测，并将密集跳读扩展至 `stress` 与 `spo2`。
- **同步与写入吞吐突破**：
  - `Table.__post_init__` 预编译 `encode()`（`operator.attrgetter` + `collected_at is timestamp` 去重 `isoformat()`）并缓存 SQL；`Database.upsert()` 扩块至 `2000` 行，单账号探针改走主键前缀 `user_id = ? AND id IN (...)`，在 `BEGIN IMMEDIATE` 且 `existing == 0` 时使用多行 `INSERT`（500 行/语句）。
  - `TTLCache` 为扁平基础类型 dict 提供 C 级 `copy()` 快路径，消除 miss 路径二次深拷贝并在只读同步迭代中通过 `_READONLY_FETCH_CTX` 零拷贝读取（同时保持直接调用与合并等待者的完整写隔离）；`_raw_page_weight()` 大页改为 16 点均匀 O(1) 采样；云端迭代器缓存时区对象、复用 `JSONDecoder.decode` 与 chunk 级时间戳。
- **SQLite 原生 `json_object()` 零 dict 流式导出**：
  - `Database.export_rows(..., as_json=True)` 直接在 SQLite C 层输出紧凑 JSON 对象字符串，免除每行 Python `dict(zip(...))` 与 `json.dumps()` 分配，导出正文与旧版逐字节一致。

### 修复

- **MCP 优雅停机顺序**：`server.main()` 关闭阶段先取消并等待 `sync_tasks` 完成，再通过 `asyncio.to_thread` 非阻塞关闭查询线程池，最后关闭适配器与数据库。
- **Web 代理连接清理**：`web.create_app()` 为内部 `httpx.Client` 注册 `weakref.finalize` 清理器，避免应用回收时连接池泄漏。
- **锁与事务加固**：`api.py` 中 `_migrate_key_secrets`、`_create_key_record`、`revoke_key` 统一纳入 `db._write_lock` + `BEGIN IMMEDIATE`；`Database.cache_token()` 的观察连接解耦至独立 `_observer_lock`，消除与连接池锁竞争；`TTLCache.set()` 显式保护无预算模式下的驱逐条件；`MiFitnessCloudAdapter._request()` 循环顶部无条件初始化 `observed_epoch`。
- **重定向白名单边界**：`security.xiaomi_https_url()` 同时允许精确根域名 `xiaomi.com` / `io.mi.com` 与其子域名，继续严格拒绝非 HTTPS、带 userinfo 或仿冒后缀地址。

### 兼容性与实测（对比 `v0.5.5`）

- **零破坏性兼容**：全部 20 个 MCP 工具 Schema（`schema_sha256`）及 8×2 份 CSV/JSON 导出 SHA-256 与 `v0.5.5` 100% 一致；测试数从 232 增至 **243** 个（全部离线通过）。
- **365 天（525,965 条心率）实测**：
  - `get_period_report` 冷 P50：**132.87 → 24.30 ms (-81.7%)**；`daily_avg_heart_rate`：**149.18 → 43.12 ms (-71.1%)**；`get_heart_rate_summary`：**235.34 → 76.23 ms (-67.6%)**；`get_data_coverage`：**28.11 → 11.58 ms (-58.8%)**。
  - 全年同步耗时：**13,170 → 6,977 ms (-47.0%)**，`upsert` 吞吐：**68,865 → 113,467 rows/s (+64.8%)**，同步 Python 峰值内存 **23.19 → 21.64 MiB (-6.7%)**。
  - MCP stdio 串行冷调用 P50：**214.31 → 77.53 ms (-63.8%)**，8 路并发冷批量 P50：**1,289.15 → 335.40 ms (-74.0%)**，8 路并发期间 ping P95：**10.81 → 8.29 ms (-23.4%)**。
  - HTTP 全年 JSON 导出总耗时（39.7 MiB）：**831.40 → 331.60 ms (-60.1%)**，API Python 峰值内存 **0.60 → 0.39 MiB (-33.9%)**；CSV 导出总耗时 **677.20 → 526.62 ms (-22.2%)**。

## 0.5.5（第二轮性能优化与一致性修复）

### 修复

- **SQLite 一致性**：使用固定观察连接判断外部提交，避免跨线程、跨进程读到旧缓存；回收短命线程连接，关闭后不再重开。批量 UPSERT 的存在性检查和写入同一事务，跨进程同步时新增、更新、跳过统计准确。
- **旧库升级**：旧表复制、游标迁移与版本更新原子提交；恢复先前中断升级遗留的数据，不覆盖同主键的新记录。并发启动时只执行一次迁移。
- **同步与认证**：取消后等待后台写入结束，再释放同步锁；日活动或心率的两路请求任一路失败时，取消并等另一路退出。合并同一认证代的 401 刷新，排队的同步等待刷新完成，并重检被延长的 429 冷却。
- **REST 与验收**：并发首次请求共享用户上下文；导出中途断开时先等正在读取的批次结束，再释放 SQLite 快照和上游连接。MCP Schema 或导出数据哈希不符时，基准比较以非零状态退出。

### 优化

- **SQLite 查询**：复用现有复合索引，覆盖统计只查请求的数据类型；密集心率按本地日期跳读，稀疏或缺索引时退回单扫。
- **MCP 与导出**：冷缓存查询用固定双线程池，热缓存和异步网络路径不切线程。高频 CSV/JSON 通过 REST 和 Flask 两层流式导出，不再整包缓冲。
- **云同步与 RC4**：限制原始页缓存占用，保留分块原子性及游标规则；惰性探测已安装的原生 ARC4，核对含 1,024 字节丢弃的向量后才启用，失败自动回退纯 Python，不新增依赖。

### 兼容性与实测

- 保持 20 个 MCP 工具 Schema、REST 路径和仪表盘行为；16 份 CSV/JSON 导出正文与 v0.5.0 的 SHA-256 一致。
- 离线 365 天、525,965 条合成心率：心率汇总冷查询 P95 从 382 ms 降至 233 ms，8 路 MCP 冷查询期间的 ping P95 从 2,999 ms 降至 11 ms；代理导出首字节 P95（CSV / JSON）从 1,564 / 2,507 ms 降至 15 / 43 ms。
- 同一基准下，全年同步 Python 内存峰值从 160.3 降至 23.2 MiB；耗时从 10.86 升至 12.52 秒。该项降低内存占用，并未提高同步吞吐。

## 0.5.0（全链路性能优化）

**存储与查询优化**

- SQLite 改为线程局部持久连接（`threading.local` + `PRAGMA cache_size=-16000` / `temp_store=MEMORY`），消除每次查询反复建连与关闭；启动引入 `PRAGMA user_version` 快路径，跳过已初始化库的 28+ 条重复 DDL 检查
- 新增复合索引（`heart_rate_samples(user_id, sample_type, timestamp)` / `(user_id, sample_type, bpm)`、`sleep_sessions(user_id, is_nap, end_at)`、`stress_samples(user_id, level, timestamp)`、`daily_activity(user_id, steps)`、`body_measurements(user_id, weight_kg)`），老库升级时自动补建
- `Database.query` 支持列投影消除无用 `SELECT *`；`get_heart_rate_summary` 4 遍扫描合并为 1 条 SQL；`get_period_report` 复用当期睡眠查询且上期跳过 `stages` JSON 解析；`get_health_overview` 去除重复日查询并聚合昨晚睡眠分期；`get_body_measurements(latest_only=True)` 下推为 SQL `DESC LIMIT 1`；`get_connection_status` 一次批量读取全部同步游标

**分层缓存与 Singleflight**

- 新增 `cache.py`：提供可观测 LRU + TTL 缓存与跨事件循环安全的异步 Singleflight（请求合并）
- 按数据可变性自动分档 TTL：历史不可变区间（`end_date < today`）默认 `3600s`，当天准实时区间默认 `120s`，云端健康探活默认 `60s`
- `QueryService`/`AnalyticsService` 与 MCP JSON 响应缓存绑定 `Database.cache_token()`（进程内写入序号 + SQLite `PRAGMA data_version`），写入及跨进程同步后即时失效
- 支持环境变量 `MI_FITNESS_CACHE_ENABLED=0` 全局关闭与各工具可选 `force_refresh=true` 手动绕过；暴露 `clear_caches()` / `get_cache_stats()`

**云端同步、鉴权与风控退避**

- `SyncService.sync_many` 跨类型同步及 `iter_daily_activity` / `iter_heart_rate` 双 key 拉取改为 `asyncio.Semaphore` 受控异步并发（默认上限 `3`，`MI_FITNESS_SYNC_CONCURRENCY` 可调），单类型内分块仍按时间顺序推进游标；批量入库卸载至 `asyncio.to_thread`
- `httpx.AsyncClient` 显式配置连接池与细分超时（connect/read/write/pool）；`connect()` 补齐 Double-Checked Locking，401/403 刷新经 `_reauth_lock` + `_auth_epoch` 合并去重，杜绝并发重登风暴
- 解析 HTTP `Retry-After` 与小米业务级限流文案，触发限流时通过全局共享冷却闸门（Shared Cooldown）协同退避；`_rc4_crypt` 内联去闭包并在载荷 ≥ 32 KB 时卸载出事件循环
- REST API 合并 `_gate` 与 `_resolve_context` 重复查库、为 API Key 密钥加 300s 内存缓存（吊销即时驱逐）、`last_used_at` 改为 60s 节流写、扫码复用持久化 HTTP 连接池并在发放 Key 后复用已认证会话

**MCP Payload 精简与冷启动瘦身**

- MCP 响应采用紧凑 JSON（`separators=(",", ":")`）并裁剪空值与大批量成功 `chunks` 明细；`query_sleep` 默认合并零碎分期片段（可传 `raw_stages=true` 获取原始段；REST `/api/sleep` 保持原始片段以兼容仪表盘睡眠分期图）
- 高频样本工具（`query_heart_rate` / `query_spo2` / `query_stress` / `query_abnormal_heart_beat`）未传 `limit` 时默认安全上限 `500` 条（`MI_FITNESS_DEFAULT_SAMPLE_LIMIT` 可配），截断时返回 `truncated` 与 `total_available`，防止上下文爆窗
- 拆分零依赖 `constants.py`，对 CLI、MCP Server、Keyring 与存储层的重型依赖实施 Lazy Import；`demo_database()` 增加当日新鲜度快路径，重复启动跳过 15,000 条样本重建

**基准实测与测试**

- 新增独立基准脚本 `tools/benchmark.py`（支持 `--mode mock` / `--mode live` 及基线对比）：CLI 导入耗时 `-68.3%`，Demo 二次启动 `-77.5%`，复合分析工具冷查询 P95 `-84%~-94%`、热缓存 `-99%+`，`query_sleep` 体积 `-81.2%`，`get_health_overview` 体积 `-65.0%`，14 天全量同步耗时 `-72.4%`、重复同步 HTTP 请求降至 `0`
- **测试**：168 → 181 个，新增缓存、Singleflight、并发限流、风控退避、Payload 安全截断专项测试

## 0.4.0（仪表盘重做 + 数据模型修复）

**重做**

- Web 仪表盘从零重写：无 emoji、无第三方字体、无框架，纯 ES Module + CSS 变量；响应式（桌面左导航栏 → 平板窄栏 → 手机底部标签栏），暗色/亮色跟随系统
- 新增「洞察」页：区间报告（对比上一周期）、个人纪录、心率区间分布、数据缺口
- 趋势页支持 14 个指标按日/周/月聚合
- 仪表盘代理增加严格 CSP、X-Frame-Options、Referrer-Policy，JS 模板自动转义防 XSS

**修复**

- 睡眠按入睡日归属时，0:08 入睡与 23:21 入睡的两晚落在同一天，睡眠序列出现翻倍的假峰值；改为按起床日归属
- 总览页睡眠分期条无法显示（flex 布局嵌套 grid）
- 图表 X 轴最后一个标签与相邻标签重叠
- 图表悬浮数据放在 HTML 属性里，改回内存对象

**测试**：115 → 132 个，新增前端专项（无 emoji、CSP 兼容、XSS 转义、静态资源可访问）

## 0.3.0（分析与可靠性）

**新增**

- 演示模式：`--demo` / `MI_FITNESS_DEMO=1` 用合成数据体验全部功能，无需小米账号；写入独立的 `demo.db`
- `dashboard` 命令：一条命令同时启动 API 与仪表盘并打开浏览器
- 命令行：`status` `overview` `report` `records` `gaps` `export`，均不联网，支持 `--json`；`sync` 增加 `--full`、`-v` 进度；全局 `--version`
- 6 个分析型 MCP 工具与对应 REST 端点：`get_health_overview` `get_period_report`（自动对比上一等长区间）`get_sleep_summary`（入睡时间波动、各阶段占比）`get_heart_rate_summary`（心率区间）`get_personal_records`（含连续达标）`find_data_gaps`
- `query_metric_series` 指标从 3 个扩到 14 个：睡眠/运动时长、静息/平均/最高心率、血氧、压力、体重、BMI、体脂
- 仪表盘新增「健康洞察」页（区间报告、个人纪录、数据缺口）；指标页覆盖全部指标
- 数据库权限：新建时收紧为 0600（类 Unix）

**修复**

- 同日增量同步崩溃：游标落在今天时，起点（带时刻）晚于终点（当天零点），抛 `start_date must not be after end_date`。现在从游标所在日重拉，UPSERT 保证不重复
- 同步统计失真：`updated` 恒为 0（UPSERT 的 rowcount 总是 1），现在如实区分新增 / 更新 / 未变
- 游标可能越过未入库的数据：改为每个分块整体入库成功后才推进，且只前进不后退（补拉历史不再把增量起点拉回去）
- 多账号互相覆盖：记录 ID 不含账号，两个账号同日数据会共用一行，后者覆盖前者；主键改为 `(user_id, id)`，同步游标改为按账号。**旧库启动时自动迁移，数据不丢**
- `aggregation=latest` 被静默当成求和；`weight_kg` 在 MCP 枚举里却始终返回空
- 仪表盘概览卡片全是 `--`：前端读取的字段名与 API 实际返回不符；睡眠分期条同理
- 仪表盘 API Key 列表无法吊销（读取了不存在的字段），且标签、用户 ID 未转义（存储型 XSS）
- 按前缀吊销 Key 时 `mif_` 这样的短前缀会吊销全部 Key；现在要求至少 12 位且唯一匹配
- 扫码确认后重复轮询会反复返回完整 API Key；现在只在确认那一次返回

**性能与结构**

- 写入改为单事务批量 UPSERT，并启用 WAL：一天的逐分钟心率（1440 条）从约 12 秒降到约 20 毫秒
- 日期过滤改用时间列的范围比较，走 `(user_id, 时间)` 索引，不再对每行 `substr`
- 心率统计在 SQL 里聚合，不再把几万条样本读进内存
- 8 张表的 DDL、写入、过滤、覆盖统计由一份声明式定义生成，存储层从 878 行降到 559 行
- MCP 服务改为装饰器注册工具，schema 与处理函数同处定义；MCP 与 REST 共用同一个 `sync_many`
- 数据类型清单只在 `models.DATA_TYPES` 定义一份
- 密钥比较改用 `hmac.compare_digest`（恒定时间）
- 多设备同日记录取各指标最大值而非相加（预防性处理：当前云端适配器不写 `device_id`，尚不会触发）
- 签名 nonce 的时间戳改用 `time.time()`（结果不变，仅去掉对本地时区函数的依赖）
- 删除未使用的模型、配置项与重复的前端目录 `testpage/`（与 `web_assets/` 逐字节相同）；探测脚本移入 `tools/`

**测试**：28 → 115 个，覆盖迁移、同步游标、分析、API 鉴权、CLI 与 MCP 工具注册

## 0.2.2（零第三方请求）

- 移除 Web 仪表盘与测试页的 Google Fonts 外链：打开页面不再向 Google 发送任何请求（此前浏览器会上传 IP/UA），改用系统字体栈，国内加载也更快、离线可渲染
- 发往小米的请求覆盖默认 `python-httpx/*` User-Agent 为浏览器 UA，去除脚本指纹（与 Cookie 登录来源一致）
- `docs/PRIVACY.md` 补充浏览器端零外链与最小化出站请求头说明

## 0.2.1（隐私加固）

- 数据安全审计文档 `docs/PRIVACY.md`：全部对外请求清单（仅小米域名）、本机数据存放表、威胁模型与自验方法
- CORS 收紧：默认仅允许本机来源（原来为 `*`，恶意网页可跨站读取本地健康数据）；可用 `MI_FITNESS_CORS_ORIGINS` 覆盖
- Host 头白名单中间件（FastAPI + Flask 双侧）：阻断 DNS 重绑定攻击；非回环绑定时 CLI 自动放行绑定地址，可用 `MI_FITNESS_ALLOWED_HOSTS` 覆盖
- API Key 的 passToken 迁出 SQLite 明文，改存系统 keyring（启动时自动迁移历史数据）；吊销时同步清理
- `api` 命令默认关闭 uvicorn 访问日志（查询参数不再落入终端）
- 新增 `GET /api/export`：本地数据导出为 JSON/CSV（含 Excel BOM），纯离线操作

## 0.2.0

- 内置 Web 仪表盘（`mi-fitness-mcp web`，Flask）：可视化测试全部 API 端点、Key 管理、扫码登录，内置反向代理（自动附加 X-API-Key/X-Admin-Key，上游耗时透传）
- REST API 服务（`mi-fitness-mcp api`，FastAPI）：全部数据端点 + 同步（前台/后台）+ 覆盖统计，交互式文档 `/docs`
- API Key 体系：`POST /api/auth/keys` 用小米凭据换取 `mif_sk_*` Key（类大模型平台风格），支持多账号上下文、last_used 统计、按前缀吊销；静态 Key 经 `MI_FITNESS_API_KEY`、管理端点经 `MI_FITNESS_ADMIN_KEY`
- 扫码登录：逆向小米通用扫码流程（`sid=xiaomiio`），`/api/auth/qr/start|poll` 生成二维码并轮询换取凭据后自动发放 Key，无需浏览器 F12
- Rust 测试页 `testpage/`（可选，内置 Web 仪表盘的 Rust 替代实现）
- 修复：`mcp` 依赖加上界 `<2`（MCP SDK 2.x 移除 `Server.list_tools` 导致启动崩溃）
- 文档：隐私与数据安全审计 `docs/PRIVACY.md`

## 0.1.0

- initial standalone `mi-fitness-mcp` repository
- Xiaomi auth via `userId + passToken`
- Mi Fitness cloud sync for steps, heart rate, calories, body measurements
- MCP tools for sync, summaries, heart rate, body measurements, coverage
