# Changelog

## 1.1.8（个人 Agent 周摘要与查询优化，2027-01-01）

- **Windows 源码启动**：读取构建号时 Git 不再继承宿主的标准输入。合并 Web 冷启动时并发的首次构建号读取，避免管道被占用导致首屏请求超时。已安装的 wheel 仍直接读取内置版本戳。
- **运动时长**：设备只报告时长、未报告热量时，周/月趋势不再丢掉整组运动。求和、平均、最小、最大和最新一笔分别按所查字段判断覆盖，缺测热量仍为空，实测 0 仍为 0。
- **周摘要对比**：修复从非 7 天区间切到周对比时预览失败的问题。`/api/report` 现在可用 `include_previous_evidence=true` 只附加上期证据；默认返回及 `chart_metric=all` 保持兼容。响应不完整时允许重新请求，不再命中错误缓存。
- **查询性能**：`get_health_context` 的 compact/full 模式复用本期已观测日期计算缺口，避免再次读取睡眠和其他指标。保留主睡眠/全天睡眠、实测静息心率、失败分段和仅统计已结束日的规则。
- **升级**：沿用 SQLite v14，从 1.1.7 升级无需迁库；更早版本请先按 README 备份。

- **扫码**：Web 与终端统一票据时限。到期即停止展示及新轮询，10 秒宽限只允许已发出的轮询完成确认。异常 JSON 不保存登录；到期后轮询断线不会让会话滞留在等待中。
- **统计**：个人纪录的步数峰值、当前与最长连续达标天数均截至报告时区的今天。未来记录不再延长或打断连续天数。
- **MCP**：单页明细和总数读取同一个 SQLite 快照；跨页仍可见新提交。短文本的缓存预算计入结构化数据，切换输出格式不再无限追加缓存。
- **个人 Agent**：握手提示匹配当前模式和可用工具。睡眠排查默认只查截至昨天的主睡眠，不附加其他指标、上期对比或基线。区分没有记录、字段缺测和数据过旧。
- **聊天客户端**：「洞察 → 给 Agent」可单独预览和复制不含个人数据的系统提示词；分享摘要与 JSON 仍需单独确认。周摘要只请求所选指标组，不再加载逐日图表。

## 1.1.7（可信查询、长区间性能与 SQLite v14，2027-01-01）

- **扫码登录**：识别中国大陆的 `c3` 票据与轮询域名，保留区域冲突校验（[#18](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/pull/18)）。

- **历史日汇总不是分钟明细**：`get_data_coverage(activity_samples)` 不再将仅有日记录的旧历史标为完整。排除未恢复的失败日；整天确认无记录和确有分钟明细的证明仍有效。升级不自动补拉历史。
- **运动零值**：周/月趋势不再用部分已确认休息日推断整段运动时长或热量为 0。保留可验证的每日零值、实测 0 和完整空区间。
- **复合查询**：年报、概览、个人纪录、异常、基线及运动趋势也固定数据库视图。报告图表复用已计算的步数、睡眠、运动数据，缓存按图表种类区分。睡眠统计交由区间解析器一次校验，明细继续严格过滤；大区间强制刷新减少月分片，普通滑窗仍复用整月缓存。
- **开发者基准**：`tools/benchmark.py --mode live` 现仅测已就绪的本地真实账号，使用配置时区、只读打开，不再加载云令牌、不升级数据库。原连接状态计时错误命中演示分支，已移除；新增 30 天健康上下文计时，失败的调用不计为成功样本。

- **活动同步**：跨日合并后再次同步，保留同一分钟已独立记录的步数（含真零）、距离和热量，不恢复被设备去重淘汰的来源。修复部分字段更新导致的日汇总与分钟合计不一致，以及同一时间戳的偏移冲突解决后日汇总仍沿用旧时区的问题。

- **活动来源与缺测**：按物理半小时分别核对步数和热量的胜出设备；换设备不再恢复旧来源，同设备跨日重放仍保留独立分钟。活动距离与活动热量从云端、SQLite 到报告/趋势/覆盖率区分缺测和显式 0，缺测不再生成 −100%。
- **同步凭据**：后续失败不再沿用此前空结果证明“没有运动”。保留已存数据并标记失败日，报告、序列、只读 Agent 与覆盖查询在成功重试后恢复确认。
- **查询一致性**：报告、图表与健康上下文共用 SQLite 读快照。主睡眠阶段占比改用已去重、不含冲突分钟的贡献值，保留原主睡眠时长均值。完整模式 MCP 与 Agent 一样拒绝未知参数，避免日期拼错后默认查 30 天。
- **回归**：覆盖跨进程提交时的报告一致性、换设备与跨日重放、分期冲突、失败重刷、旧库备份及迁移回滚。消除月初/元旦假设。

**SQLite v14（无新增依赖）**：停止旧客户端，先完整备份数据库及 WAL、配置与凭据。首次可写打开时在一个事务内重建两张活动表；旧距离/活动热量 0 缺少来源证据，按未知迁为 NULL，不推测热量设备标识。保留步数真零标志、正值、记录和游标；不自动同步。只读 Agent 不迁移，需在可写升级后重启。旧版拒绝 v14，回退须恢复升级前完整快照。

## 1.1.6（跨日期多流精细合并、全栈性能优化与安全/前端深度加固，2026-12-31）

**从 1.1.0–1.1.5 升级**：沿用 **SQLite v13**，零表结构迁移、零新增依赖、REST/MCP/CLI 接口完全向后兼容。

- **日内活动多流与跨偏移守恒加固（深度复审 1 项 P1 + 3 项 P2）**：
  - **P1 跨日期双流同日碰撞逐分钟字段保留**：修复 `Database.upsert_activity_bundle` 在跨本地日期主键碰撞且同日为双流（`is_full_authoritative=True`）时，仅凭日级标志覆盖既有独立 `steps`/`distance_m` 或 `calories` 分钟字段的问题；改为统一按 `_activity_placement_rank` 决策后再逐分钟按实际观测字段（`inc_has_step`、`inc_has_cal`）合并，并追踪 `cross_merged_days` 强制重算受影响 `daily_activity`，同时保留同日全量批次的失效明细清理语义。
  - **P2 同日不同时区偏移统一排位**：将批次预检扩展至同日碰撞样本（`same_by_id`），在同日遇到不同偏移/时区记录时同样执行 `_activity_placement_rank` 并在 6 条 `ON CONFLICT` 分支中统一写入胜出 `(timestamp, bucket_start, timezone)` 及非 UTC `daily_activity.timezone`，确保 `A→B`、`B→A` 与 `A+B` 同步结果完全一致。
  - **P2 全零独立卡路里值保护与日期/偏移排位解耦**：`noop_cal_days` 仅阻止全零卡路里覆写既有正值热量并跳过无共享零热量新行，不再阻断跨日迁移与同日非 UTC 偏移升级，并补齐新迁入空日的 `daily_activity` 回退写入。
  - **P2 年度报告 HTML 冷缓存 Singleflight 并发合并恢复**：`/api/annual-report/html` 恢复异步 `get_or_set_async` 单飞合并与 `_WeightedCacheValue` 字节权重记账，在保留每次请求独立 CSP `nonce` 与写缓存前版本漂移守卫的前提下，消除并发冷访问重复计算年度指标。
- **全链路性能优化（存储、分析、年报、MCP 与 Web）**：
  - **SQLite 导出与取消**：`export_rows("activity_samples")` 对单一偏移且时间戳唯一的常规数据集启用 `idx_activity_samples_user_timestamp` 覆盖索引流式快路径（零 `TEMP B-TREE`，99,360 行实测提速 **1.32×**，遇到 DST 混合偏移自动无缝回退）；`Database.query_deadline` 新增 `cancel_event` 支持 MCP 超时/取消即时中断底层 SQLite 查询。
  - **分析与年报 SQL 精简**：`_extract_vitals` 将最多 732 次按日心率/血氧查询合并为单次年度覆盖扫描（`build_annual_report` SQL 次数由 266 降至 85，**-68%**）；`get_heart_rate_summary` 缓存跨月合并结果（热命中 0 SQL）；`get_anomalies` 复用纯基线缓存（`include_current=False`）；`get_overview` 去重睡眠聚合；`_sample_stats("spo2", daily=True)` 复用日序列；`find_data_gaps` 改用 `set` 查重。
  - **MCP 工具体积瘦身与共享线缓存**：精简 `_METRIC_EVIDENCE_SCHEMA` 重复属性定义，全量 `tools/list` 体积从 `62,441 B` 降至 **`49,097 B`**（**-21.4%**），只读 `--agent` 从 `25,011 B` 降至 **`19,548 B`**（**-21.8%**）；新增 `_WireCachedPayload` 在 `raw`/`agent`/`agent_json` 间共享计算结果与一致 `generated_at` 并消除冗余序列化；`_pack_sample_page` 复用 `total_available` 缓存；`sync_recent` `output_schema` 补齐 `error`/`error_code`/`retryable`。
  - **Web 仪表盘低带宽按需查询**：`GET /api/sleep` 新增 `include_stages`、`compact_stages` 与 `limit`（含 `has_more`/`total_available`/`truncated`），`GET /api/activity-samples` 新增 `include_total`；前端「数据」页浏览明细默认启用轻载模式，睡眠明细载荷缩减约 **47%**。
- **安全、正确性、CLI 与前端细节加固**：
  - **鉴权与 API 防护**：`_gate()` 对非 `/api/auth/*` 路径提前 fail-closed 拦截零作用域数据库 API Key（不触碰凭据库与 `last_used_at`）；非 HTML `GET /` 校验 `_allowed_origin`；`/docs` 401/403 响应补齐安全响应头；全部 17 个 `_cached_json` 读接口接入 `db.query_deadline`（超时返回 HTTP `504`）；`/api/status` 返回 `can_sync`；`file_lock` / `config_lock` / `_vault_file_lock` 新增只读卷回退（`EROFS`/`EACCES`/`EPERM`）；`MiFitnessCloudAdapter._request` 在信号量内锁定局部 `client` 引用。
  - **睡眠评分、年报与 CLI 健壮性**：`_best_main_sleep_score` 改为逐候选日 ±2 天窗口执行 `select_main_sleep`，剔除重叠重复睡眠并保护 `9999-12-31` 边界；`resolve_target_year` 忽略 `abnormal_heart_beat` 杂表；`get_personal_records` MCP 证据截止至本地今日；`export_annual_html` 拒绝 Windows 保留设备名并设置嵌套新建目录 `0o700` 权限；CLI `_open_service` 对既有库默认只读打开且按 `_cli_owns_db` 精确回收连接；`setup` 支持免 `--mode` 直接传入 `--user-id` + `--pass-token` 并拒绝混用 `--password`；`terminal_qr.py` 在 Windows 自动启用 VT ANSI 模式；`_fail` 在 `serve`/`export` 时路由至 `stderr`。
  - **Web 仪表盘与年度报告交互修复**：修复午夜自动刷新丢滚动位置、异步分块加载失败状态清理、离线/无权限（`can_sync=false`）同步按钮引导与 `cancelled` 态展示、只读弹窗与模态框 `#app.inert` 焦点管理、移动端触控区 44px 与 `charts.css` 范围选择器样式、Safari/非 AbortError 下载回退与 Blob 60 秒回收、年度报告 `paper` 主题 WCAG AA 对比度及字体就绪导出 PNG。

## 1.1.5（跨日期多记录热量守恒、并发续页快照一致性与真实账号全链路深度审查修复，2026-12-30）

**从 1.1.0–1.1.4 升级**：沿用 **SQLite v13**，零表结构迁移、零新增依赖、REST/MCP/CLI 接口完全向后兼容。

- **P1 跨本地日期多记录单流重同步热量顺序无关性**：
  - **统一受影响日期的独立热量优先口径**：修复 `v1.1.4` 在跨本地日期单流重同步包含多条分钟样本时（例如同日既有共享碰撞分钟又有非共享步数分钟，且 `steps` 流与 `calories` 流采用不同时区偏移分批到达），先步数后热量与先热量后步数或单次全量同步得到不同卡路里总计的问题。`Database.upsert_activity_bundle` 在同事务跨日 reconcile 阶段先校验受影响最终日期是否存在正值独立卡路里（`calories_source='calories' AND active_kcal > 0`），按与 `cloud_activity.py` 一致的单日独立热量优先规则归一化同日残留的 `calories_source='steps'` 行，再重算 `daily_activity`；不含正值独立卡路里的日期、原始来源标记及 v1.0.x 存量 `daily_activity` 行均保持不变。
  - **跨日零值独立热量与全量批次防偷行保护**：预判跨日碰撞各目标日期是否具备正值独立卡路里，避免单条 `0.0 kcal` 跨日独立热量样本覆盖无独立热量日期的既有步数内嵌热量；`is_full_authoritative=True` 同步同样评估 `_activity_placement_rank`，阻止低优先级跨分片重复记录把高优先级样本偷移到另一本地日。覆盖正负偏移方向（如 `+08:00` / `-05:00` 与 `UTC`）、正反顺序、`ABA`/`BAB` 重复同步、混合零热量与存量日汇总回归。
- **P2 并发续页 `total_available` 快照一致性**：
  - **总数复用绑定读取快照**：修复 `QueryService.get_activity_samples` 在游标续页复用 `total_available` 缓存时，若在开启新 SQLite 快照前发生同进程或跨进程写入（插入/删除），返回旧 `total_available` 与当前页实际读取快照不一致的问题。`Database.activity_samples_page` 新增可选 `cached_total` 与 `expected_cache_token` 参数，在同一次 `_read_snapshot()` 只读事务内核对 `cache_token()`：数据库未变化时沿用零额外计数查询快路径（1,469 天合成库续页中位数 `minute` `0.42 ms`、`30m` `0.50 ms`、`hour` `0.69 ms`），检测到任意并发提交时立即在**同一快照连接**上执行 `_count_total(conn)` 重算且跳过写入过期缓存，确保单次响应的 `items` 与 `total_available` 始终来自同一 SQLite 快照。
- **真实小米 CN 账号实测与全仓库深度审查修复**：
  - **睡眠异常分期一致性与亚分钟取整守恒**：修复 `_parse_usable_stages` 丢弃已存储分期对导致 `get_sleep_summary` 与 `diagnose_data_type` 的 `overlap_uncertain_days` 统计分歧（真实历史库 `62` vs `96` 统一为 `96 == 96`）；`get_overview` 与前端 `sleep.js` 自动隐藏 `stage_mismatch` 的异常分期；`sleep_metrics.py` 对未被重叠裁剪且无分期冲突的精确睡眠区间保留已校验时长，消除亚分钟余数导致 `total_sleep_minutes < main_sleep_minutes` 的 1 分钟倒挂（修复真实账号 2026 年 5 晚异常）。
  - **真实云端数据解析与幂等重同步**：`cloud_activity.py` 对每日 `distance_m` 与 `active_kcal` 总计统一舍入 2 位小数，消除小米云端 IEEE-754 浮点尾差引起的重复无谓更新（实测 CN 30 天二次同步由 11 次无谓更新降至 `added=0, updated=0`）；拒绝 `time <= 0` 的非法时间戳；迟到上传但测量日在同步窗内的脏活动/样本记录不再被误判为 `out_of_range`；`cloud_sleep.py` 将已证实的小米 CN 手机端粗粒度睡眠轨迹码 `state=6`（`sleep_trace_duration`）降级为 `DEBUG` 日志（仍保持无分期细分）并修复 `item["time"]` 缺失时的 `sleep_id` / `workout_id` 碰撞；`storage/queries.py` 小时级活动折叠保留 SQL `NULL` 为 `None` 不再伪造 `0.0`；补齐 `outdoor_riding`（户外骑行）、`indoor_running`（室内跑）、`free_exercise`（自由训练）等小米 CN 运动类型中文标签（年度报告 + Web 前端）。
  - **云端鉴权、同步回溯、分析、API 与前端加固**：`mi_fitness_cloud.py` 将 `_persisted_token` 更新移入受 `asyncio.shield` 保护的工作线程回调防止取消卡死 CAS，校验空/非字符串 `passToken`/`ssecurity` 与布尔 `code: false`，并在 HTTP 429/503/401/403 重试耗尽时保留带 `retry_after` 的类型化异常；`api/_context.py` 同步更新兄弟默认上下文的 `adapter.pass_token`；`sync_service.py` 在存在远古失败记录时仍检查回溯窗内的近期失败日；`cache.py` 在 `force_refresh=True, ttl_seconds<=0` 时清除陈旧缓存；`models/__init__.py` 为 `Workout`/`BodyMeasurement`/`HeartRateSample` 整数字段补充 `MAX_SQLITE_LIMIT` 上界；`analytics.py` 与 `query_service.py` 过滤非法日历日期桶、严格按非空列统计距离/热量覆盖率、防止未来日污染个人基线与个人纪录、修复单日今日 `baseline_delta_suppressed` 与 `compare="none"` 运动截断；`api` 新增 `TimeoutError` (`504`) 与 `DatabaseNotReadyError` (`503`) 处理器、拒绝零/损坏作用域 API Key 访问 `/api/info` 与 `/api/status`、为 `/api/annual-report/html` 补齐写缓存前版本漂移守卫；`diagnostics.py` 修复 `9999-12-31` 边界与正常缺测日状态分类；前端 `sync.js`/`access.js`/`app.js` 在本地解锁切换账号时清理旧同步任务状态并消除陈旧 Key 自动清理竞态。

## 1.1.4（跨本地日期单流重同步守恒修复、缓存隔离与前端图表/接入回归修复，2026-12-29）

**从 1.1.0–1.1.3 升级**：沿用 **SQLite v13**，零表结构迁移、零新增依赖、REST/MCP/CLI 接口完全向后兼容。建议所有使用 `v1.1.0–1.1.3` 且计划执行多年历史 `--force` 补拉的用户先升级至 **`1.1.4`** 并提前备份 SQLite 数据库（含 `-wal` / `-shm`）。

- **P0 跨本地日期单流重同步与存量数据保护**：
  - **消除跨日主键无条件删除导致的数据丢失**：`Database.upsert_activity_bundle` 在遇到同一物理 UTC 秒（`mi_fitness_act_min_{raw_ts}`）因不同偏移（如 `UTC` vs `+08:00`）跨本地日期碰撞时，不再无条件删除原日期整行；改为复用与 `cloud_activity.py` 一致的确定性偏移优先级（非 UTC > UTC > 新 `collected_at` > 非手机设备 > 确定性 tie-break），按流语义合并保留未同步流的 `steps`/`distance_m` 或 `calories_source='calories'` 热量并同步重算新旧两日 `daily_activity`，做到与同步先后顺序无关且与单次全量同步一致。
  - **跨日零热量保护与 v1.0.x 存量 `daily_activity` 守卫**：全零独立卡路里 no-op 判定扩展至跨日碰撞行且不为无操作空日写入幽灵零值行；当跨日样本从仅含升级前旧版 `daily_activity` 汇总（无步数分钟样本支撑）的日期移出时，保留存量步数与距离，不再误删 `daily_activity` 行。
- **P1 缓存隔离与前端回归修复**：
  - **修复 `readonly_cache_reads()` 跨缓存别名污染**：`AnalyticsService.get_health_context`、`get_anomalies` 与 `annual.metrics` 对复用自内部缓存的可变子字典执行脱钩拷贝，防止外部修改返回值反向污染 `period_report`、`personal_insights` 与 `sleep_summary` 缓存。
  - **修复 >120 天稀疏按日图表空白与主题渐变不刷新**：`charts.js` 在 `data.length > 120` 窗口下对稀疏序列（`observed.length <= 35`）与前后均为 `null` 的孤立单点恢复可见圆点，避免 `spanGaps: false` 导致年度体重/体脂等非连续日图完全不可见；`updateTheme()` 同步刷新面积图渐变填充色。
  - **修复「接入」页清除/切换 Key 后旧账号状态残留**：`access.js` 在清除或切换 `X-API-Key` 时同步清空 `state.status` 并无条件允许 `ui.refreshStatus` 重拉 `/api/status`，消除非解锁/远程/无头模式下清除或输入无效 Key 后残留上一账号已登录横幅的问题。
- **P2/P3 后端缓存、API、MCP、导出与舍入细节修复**：
  - **MCP 响应缓存与事件循环非阻塞**：`server.py` 移除入库后原地向 `extra` 写入可变对象导致的预算绕过，改为按不可变三元组缓存并在出站按需格式化，并将 `query_service._cache_version()` 下放至 `_query_pool` 工作线程执行；公开调用返回脱钩副本（stdio 线路由内层只读传输保持零额外拷贝）。
  - **API 预压缩预算、`Vary`、静态缓存与 `q = 0` 解析**：`_cached_json` 对不可压缩大载荷（`raw + gz > 512 KiB`）按真实合并体积 `combined` 计重并跳过缓存；`_accepts_gzip_header` 兼容 `gzip; q = 0` 空格格式；`_SelectiveGZipMiddleware` 在跳过 gzip 时补齐 `Vary: Accept-Encoding`；`_cached_static_asset` / `_weak_etag_for_file` 将 `st_ctime_ns` 纳入缓存键、增加读后 re-stat TOCTOU 守卫并限制 `_FILE_ETAG_CACHE` 上限。
  - **并发锁、小时舍入、BLOB CSV 与年报刷新**：`TTLCache.get_or_set_async` 将命中深拷贝移出 `self._lock`；`activity_samples_page` `hour` 折叠改用半远离零四舍五入与 `30m` SQLite `ROUND(..., 2)` 保持一致，无界分组查询显式附带 `ORDER BY date ASC, bucket_start ASC`（保持覆盖索引扫描、零临时 B-Tree）；`_csv_col_sql` 数值列补齐 `BLOB` 转义；`annual/metrics.py` `_extract_workouts` 正确透传 `force_refresh` 至 `_workout_days`；前端 `api.js` 导出 `getCacheEpoch()` 并在 `overview.js` `primeTrendCache` 写入前校验 `cacheEpoch`。

## 1.1.3（全栈深度审查修复与大库性能优化，2026-12-29）

**从 1.1.0–1.1.2 升级**：沿用 **SQLite v13**，零表结构迁移、零新增依赖、REST/MCP/CLI 接口完全向后兼容。

- **全链路性能优化（基于 1,469 天 / ~91 万行合成库实测对比）**：
  - **SQLite 与流式导出提速 2.4–2.5×**：`export_rows` CSV 导出引入纯 SQLite C 安全 ASCII 快速路径（仅在含公式前导符、逗号/引号/换行等边界时回退 Python `csv_text()`，字节输出 100% 一致），35.2 万行心率 CSV 导出由 `1,195.8 ms` 降至 **`480.0 ms`**（**2.49×**），35.2 万行日内活动 CSV 导出由 `2,135.7 ms` 降至 **`885.4 ms`**（**2.41×**）。
  - **睡眠聚合、心率与缓存零深拷贝**：`cache.py` 新增上下文级 `readonly_cache_reads()`，消除内部分析与序列化路径的 69,000+ 次递归深拷贝；`storage/sleep.py` 单次解析分期并传递 `_preparsed_stages`，`sleep_metrics.py` 非时间线模式跳过冗余明细构造；1,469 天冷睡眠汇总实测提速 **4.6×**（无 tracemalloc `256 ms` → **`55.4 ms`**；带 tracemalloc 峰值内存 `12.23 MiB` → **`9.11 MiB`，-25.5%**）；`_indexed_days` 去掉多余排序并将稠密探针封顶 `4095`，365 天心率汇总由 `55.7 ms` 降至 **`30.5 ms`**（**1.83×**）。
  - **大库分页、写入、年报与冷启动**：`QueryService.get_activity_samples` 跨游标页复用范围总数缓存，1,469 天 `hour` 游标续页由 `87.5 ms` 降至 **`0.42 ms`**（**208×**）；`activity_samples` 覆盖索引补全 `sid` 并使用元组游标与按日折叠；`upsert_activity_bundle` 全量批次预检与多行 `INSERT ... ON CONFLICT` 令 30 天 7,200 条分钟样本写入仅 **`49.8 ms`**（幂等重同步 **`36.3 ms`**）；`resolve_target_year` 与 `sync_recent` 改用 `O(log N)` 有界 `latest_dates()`（`~65 ms` → **`0.24 ms`**）；`table_stats()` 改用索引跳跃扫描统计去重账号数；`find_data_gaps` 批量单 SQL 读取 `failed_sync_days_batch`；`reporting.py` 延迟导入 `zoneinfo` 令 CLI 冷启动由 `73.0 ms` 降至 **`53.3 ms`**（**-27.0%**）。
  - **FastAPI 预压缩缓存、ETag 304 与前端响应优化**：`_cached_json` 在工作线程完成 JSON 序列化与预压缩 gzip 并支持 `If-None-Match` **`304 Not Modified`**（零事件循环压缩），超过 512 KiB 的高压缩比 JSON（如 1,469 天 `/api/sleep`，512.5 KiB → 13.9 KiB）自动以纯压缩态缓存，命中耗时由 `108.8 ms` 降至 **`2.78 ms`**（304 为 **`1.84 ms`**）；静态版本化资源启用内存预压缩缓存、`os.scandir` 扫描与已安装包零线程跳转快路径；`/api/annual-report/html` 渲染与压缩卸载至工作线程；MCP `--agent` 响应在同缓存项内复用格式化文本与精简上下文；前端新增关键模块 `<link rel="modulepreload">`、`api.js` 真实 LRU + 分级 TTL（历史 5 分钟 / 实时 60 秒）+ `ETag 304` + `/api/status` 并发合并、`charts.js` 调色板缓存与高密度（>120 点）快渲染及主题原地 `update('none')`、`sleep.js` 增量 `insertAdjacentHTML` 与视图退出内存释放、`components.css` 表格行 `content-visibility: auto`。
- **深度对抗审查缺陷修复（18 项边界修复）**：
  - **存储与日内守恒**：修复跨日主键迁移在旧日同时含单流更新时漏算旧日汇总的问题；将全零卡路里无操作判定前移至跨日主键清理之前，防止无操作日误删邻日样本；修复步数单流覆盖陈旧 `distance_m` 并在 `(dist=0, kcal=0)` 时保留既有独立热量、且仅对 `calories_source='calories'` 保留热量；`storage/sleep.py` 校验 `stage_mismatch` 防止分期损坏旧行阻挡正常重同步；修复 `activity_samples_page(include_total=True)` 游标末页遗漏 `total_available`；`db.top()` 增加 `typeof(col) IN ('integer', 'real')` 过滤损坏文本。
  - **同步、云端解析、分析与 MCP**：`heart_rate`、`resting_heart_rate` 与 `body_measurements` 拒绝 `time<=0` 或缺失时间戳，阻止静默写入 `1970-01-01` 记录；非 CN 区域将字段与时间戳解析整体纳入 `InvalidRecordError` 范围保护（且仅在异常时延迟计算 `_item_day_if_known`），防止扩展窗外脏记录污染合法分片；修复 `_rc4_crypt_async` / `_decrypt_and_parse_json_async` 在无原生 `cryptography` 时未卸载至工作线程的问题；修复 `SyncService` `gaps_only=True` 末分片失败时构造越界 `unprocessed_range` 的问题；修复 `get_health_context(compare="none", include_baseline=True)` 遗漏 `weight` `metric_periods`、`_slice_group_part` 遗漏运动覆盖率字段及 `summarize_sleep_days` 多日 `overlap_note` 句子重复；修复 MCP `query_sleep(detail="summary")` 过滤计数与 `get_personal_records` 步数证据包含纯热量日的问题。
  - **API 与前端健壮性**：`/api/dashboard` 纳入统一 SQLite 快照与版本固定，`_cached_json` 在并发写库触发版本漂移时跳过缓存写入杜绝撕裂快照；`_SelectiveGZipMiddleware` 尊重 `Accept-Encoding: gzip;q=0`；修复 `_weak_etag_for_file` 未绑定调用方 `asset_version`、`_STATIC_VERSION_CACHE` 遗漏 `templates/index.html` 与 `annual/renderer.py`、`_bind_session_key` 凭据存储失败仍绑定 Key；修复前端 `app.js` `refreshCalendar` 误将 DOM `Event` 视为 `force=true` 绕过 `document.hidden`、清除 Key 后身份变更检测失明、`report.js` 零宽度除零与未知 `dataset.report` 守卫、`overview.js` 全 `null` 序列空态判定。

## 1.1.2（大规模历史回填加固、高并发锁安全与全链路对抗审查修复，2026-12-28）

**从 1.1.0 / 1.1.1 升级**：沿用 **SQLite v13**，零表结构迁移、零新增依赖。如准备为多年历史数据补拉日内活动明细（`mi-fitness-mcp sync --type daily_activity --start-date ... --force`），请先升级至 **`1.1.2`** 并提前备份 SQLite 文件。

- **大规模历史回填与活动数据守恒加固（P0/P1）**：
  - **跨分片跨偏移防偷行与双算**：`cloud_activity.py` 改为在整段扩展抓取窗口内先完成跨偏移确定性收敛（涵盖跨 7 天分片边界的跨日偏移与同日非整半小时偏移），再按请求区间裁剪，杜绝跨分片主键被后分片「偷走」导致前一日日汇总与日内明细失衡；独立同步若触发跨日迁移，同事务清理旧日占位并重算旧日汇总。
  - **全零卡路里单流零破坏与防毒化**：`daily_activity` UPSERT 与 `upsert_activity_bundle` 保护已有正热量不被仅含 `0.0` 的独立卡路里流清零，且不再因 `0.0` 行毒化后续步数流补传；无步数纯距离步数流保留既有步数明细并保持步数、距离、热量三项严格一致；相同步数在已有独立热量日无变化重同步不再误报 `updated=1`。
  - **分页去重与数值安全**：同一 `(sid, raw_ts)` 分页重复条目按最新/最完整条目去重而非累加，避免分页边界双算；扩展窗外异常大时间戳纳入 `out_of_range` 跳过；步数/距离/热量累加实施 `MAX_SQLITE_LIMIT` 与 `isfinite` 校验，阻止 `OverflowError` 或 `Infinity` 写入 SQLite；`steps_recorded` 仅由胜出 `sid` 决定；`collected_at` 改用 `julianday` 跨偏移比较。
  - **同步稳定性**：远古未解决 `sync_failures` 不再拖垮后续增量同步（兼顾近期失败游标回退契约）；失败标记写入卸载至工作线程，不再阻塞 asyncio 事件循环。
- **高并发观测器锁安全与云端鉴权加固（P0/P1）**：
  - **消除 `touch_api_key_last_used` 死锁与事件循环阻塞**：将 `begin_write(obs)` 移入 `try/except` 保证任意异常（如外部升库）必定 `rollback()`；观测器连接启用 `PRAGMA synchronous=NORMAL` 并在更新 `last_used_at` 时使用 `busy_timeout=0` 非阻塞尝试，外部进程同步写库时立即跳过而非冻结事件循环与并发读 30 秒；API 鉴权路径捕获异常并修复容器开机前 60 秒跳过更新的问题。
  - **小米云鉴权与冷却加固**：修复 `_login_with_token` Cookie 暂存直接复用原对象导致失败时未回滚的问题，改为独立 `httpx.Cookies()` 暂存；STS 跳转补齐 429/503 `Retry-After` 处理；`_LONG_COOLDOWNS` 合并取最大截止时间，短冷却不再覆盖长冷却；过期后清除残留 `retry_after_truncated`；`_recent_cloud_sync` 直接复用真实适配器剩余冷却时间，不再重复叠加已逝时间。
- **日内查询、导出、覆盖率、睡眠去重与诊断全链路修复（P1/P2）**：
  - **防 `OverflowError` 500**：`activity_samples_page` 保护 `limit=MAX_SQLITE_LIMIT` 不再 `target + 1` 溢出；`decode_activity_cursor` 严格校验日期合法性与 64 位有符号整数 epoch 范围。
  - **导出 DST 时序与覆盖率修复**：`export_rows("activity_samples")` 按 `date` 与 UTC epoch 排序，修复夏令时回拨导出乱序；`get_data_coverage` 查询 `activity_samples` 同步状态复用同事务写入的 `daily_activity` 同步日记录，MCP schema 同步开放 `activity_samples`。
  - **大库分页性能与口径优化**：`hour` 计数预聚 `(date, bucket_start)` 使 50 万行统计提速约 4×，末页跳过冗余计数；`minute` 总数纳入同快照事务；MCP `query_activity_samples` 按粒度校验 `fields` 并修复 `MI_FITNESS_DEFAULT_SAMPLE_LIMIT=0` 矛盾输出；REST `/api/activity-samples` 接入 `query_deadline(15s)`；规范化亚秒与空格时间戳的 `hour` 分桶；前端 `data.js` 改用服务端 `has_more`/`total_available` 并标注夏令时偏移。
  - **睡眠去重与 Schema 诊断**：补全 `storage/sleep.py` 与 `sleep_metrics.py` 的完整决定性 tie-breaker，消除输入顺序依赖；未合并的疑似跨时区重复不再输出自相矛盾的「已合并去重」提示；`missing_table_columns` 覆盖全部健康表与元数据表（含 `created_at`/`updated_at`）并在升库后、`read_only` 打开及 `doctor --offline` 中统一校验，`diagnose_data_type` 新增 `missing_columns` 精确诊断与列名输出。

## 1.1.1（日内活动稳定性、全粒度有界分页与复审边界修复，2026-12-28）

**从 1.1.0 升级**：沿用 **SQLite v13**，无表结构迁移、无新增依赖；如为既往日期曾遇到步数/热量单流混算、夏令时回拨日或无步数纯距离记录，按需对相应日期重同步 `daily_activity` 即可自动修正。

- **日内活动数据守恒与边界修复**：
  - **日汇与日内热量严格守恒**：当某日已存在独立卡路里流（`calories_source='calories'`）而后续仅同步步数流时，新写入步数分钟不再混入步数内嵌热量，并在同一事务内对齐 `daily_activity.active_kcal` 与 `SUM(activity_samples.active_kcal)`。
  - **纯距离记录保护**：区分活动流存在与步数存在，修复仅有 `distance`（无 `steps`）的步数流 payload 未落盘日内样本的问题；后续纯热量流补传时保护已有距离观测（同时保留 `daily_activity.distance_m` 与 `activity_samples` 中的距离行）。
  - **夏令时回拨与跨偏移一致性**：30 分钟多设备去重改用物理 UTC 桶起始时刻，防止回拨重叠半小时内不同设备被误合并；同一物理秒在单批响应中携带冲突本地偏移（如 `UTC` 与 `+08:00`）时，先确定性归属至单一本地日期再写入，杜绝跨日双算与 `(user_id, id)` 主键冲突。
  - **无抖动差量 Upsert**：`upsert_activity_bundle` 改为按日差量清理失效 ID 并执行带 `IS NOT` 守卫的 `ON CONFLICT DO UPDATE`，相同数据重同步不再批量 `DELETE + INSERT`，保持 `rowid` 稳定与零写放大。
- **全粒度 DST 时序、有界分页与 1,469 天内存治理**：
  - **按日索引推进 + 全粒度游标**：`Database.activity_samples_page()` 对 `minute`、`30m`、`hour` 三种粒度统一按物理 UTC 顺序排序并使用 `rowid` 无关游标分页；`hour` 聚合保留时区偏移后缀，夏令时回拨的两个同名本地小时不再被误合并；`limit` 生效时仅扫描所需最少天数，大库（1,469 天 / 70,512 行）`30m/hour limit=10` 峰值 Python 内存从 `33.35 MiB` 降至 `0.01–0.02 MiB`。
  - **MCP / REST 默认有界返回**：`query_activity_samples` 与 `GET /api/activity-samples` 对 `30m` 与 `hour` 同样默认每页上限 `500` 并返回 `truncated`、`total_available` 与 `next_cursor`（不再单次返回 10+ MB 无界响应），且跳过缓存 `limit=None` 或超大结果集，避免内存常驻。
- **缓存竞态、覆盖率接口、Schema 完整性与历史遗留修复**：
  - **无竞态的 API Key 活跃时间更新**：`Database.touch_api_key_last_used()` 直接在观测器连接上提交元数据更新，利用 SQLite 同连接提交不递增 `PRAGMA data_version` 的特性，在保持热缓存命中的同时彻底消除并发外部提交被吞掉的竞态。
  - 修复 `GET /api/coverage?data_types=activity_samples&include_fields=true` 引用不存在的 `steps_recorded` 列导致 HTTP 500 的问题。
  - 打开 v13 数据库及运行诊断时校验全部健康表必需列（包括 `activity_samples`），缺列时明确报错 `DatabaseError` / `missing_columns`，绝不静默重建。
  - 修复三项 v1.0.8 遗留边界：诊断不再漏计扩展查询边界日上的非法 `end_at` 睡眠记录；跨时区疑似重复睡眠标记（`suspected_mixed_tz_duplicate`）改为双遍无副作用判定实现严格输入顺序无关；已过期的 `Retry-After` 冷却时间不再在后续无关失败中被误复用。

## 1.1.0（日内步数/热量明细、全栈深度审查修复与性能优化，2026-12-28）

**从 1.0.5–1.0.26 升级**：无新增依赖；首次启动会自动将本地 SQLite 从 **v12 原子升级至 v13**（新增 `activity_samples` 日内明细表与睡眠 `start_at` 索引，不改动已有记录、游标或 API Key 权限）。旧版（≤v12）程序会拒绝打开 v13，升级前请先停服并备份 SQLite 文件（含 `-wal`/`-shm`）。如需为既往日期补齐分钟级日内活动明细，可执行 `mi-fitness-mcp sync --type daily_activity --start-date YYYY-MM-DD --end-date YYYY-MM-DD --force`。

- **日内步数与热量明细（[#17](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/17)）**：
  - **SQLite v13 `activity_samples` 表**：复用 `daily_activity` 同步时的单次云端拉取（零额外小米云请求），按 30 分钟桶对手机/手环多源 `sid` 确定性去重后，在同一事务内原子写入每日汇总与分钟级明细（`date`、`timestamp`、`bucket_start`、`sid`、`steps`、`distance_m`、`active_kcal`、`calories_source`），保证日内明细求和与 `daily_activity` 完全一致，重同步切换优先设备时自动清理旧来源残留且不误删单流数据；主键使用 UTC Epoch 避免夏令时回拨冲突。
  - **全端查询与流式导出**：新增 REST `GET /api/activity-samples`（支持 `granularity=30m|hour|minute`、`minute` 游标分页，受 `read:daily_activity` 作用域保护）、MCP 完整模式第 26 个工具 `query_activity_samples`（只读 `--agent` 仍保持严格的 6 工具边界）、CLI `mi-fitness-mcp export --type activity_samples` 与 REST `/api/export?data_type=activity_samples` 恒定内存流式导出，以及 Web「数据」页「日内活动」标签与演示库日内明细数据。
  - 清理 `config.py` 中误导性的 `store_raw_payloads` 默认值（兼容旧 `config.json` 读取，新写入配置不再输出该废弃项）。
- **深度代码审查缺陷修复**：
  - **API Key 活跃时间不再每 60 秒清空全站缓存（P0）**：新增 `Database.touch_api_key_last_used()` 非阻塞更新并在无并发外部写入时同步推进观测器基线，修复认证热路径频繁触发 `PRAGMA data_version` 递增导致 `QueryService` 与 `api_json` 缓存全部失效的问题。
  - **同步与解析边界修复**：限制 `earliest_failed_sync_day` 自动回溯不超过 `default_lookback_days`，避免远古失败标记引发队头阻塞；`daily_activity` 卡路里单流全为 `0.0` 时不再抹除步数流附带的有效热量，且单流补传不再覆盖既有 `timezone` 与 `collected_at`；补齐压力、异常心跳与体成分解析器对扩展查询窗口外脏记录的防护，避免无辜日期同步失败；同步落盘统一卸载至工作线程并受取消保护。
  - **MCP、诊断与前端修复**：修复 `query_sleep(detail="summary")` 读取不存在的 `session_count` 恒返回 `0` 的缺陷；修复 `find_data_gaps` MCP `data_through` 未剔除 `sync_failures` 且多发 5 次 SQL 的问题；`GET /api/sleep-summary` 传 `include_timeline=true` 自动补全 `daily_breakdown`；`diagnostics.py` 仅查询目标类型覆盖率；`TTLCache.stats()["enabled"]` 尊重 `ignore_env_disable=True`；修复总览页 `primeTrendCache` 遗漏 `total_sleep_evidence`、主睡眠展示口径与详情不一致、后台标签页首屏跳过时区日历刷新及同步页重复拉取 `/api/status` 的问题。
- **全栈性能优化**：
  - **年度健康报告与高频样本查询**：`_extract_vitals()` 对心率、压力与血氧改用 `_indexed_days` 覆盖索引逐日扫描（配合 SQLite `FILTER` 子句），消除大库全表 `TEMP B-TREE` 排序；`export_rows()` 启用 `PRAGMA mmap_size=128MiB`；`sample_mean()` 改用纯 Python `Decimal` 精确 `ROUND_HALF_UP` 省去 SQLite 往返；增量批量写入改为多行 `ON CONFLICT DO UPDATE`；新增 `sleep_sessions(user_id, start_at)` 复合索引。
  - **分析与缓存热路径**：`QueryService` 在复合分析入口引入上下文级 `_pin_cache_version()`，大幅减少单次请求内重复 `PRAGMA data_version` 往返；统一 `get_sleep_sessions` 的 `include_naps` 缓存与 `_validate_sleep_row` 单次 ISO 解析，避免重复扫描与 3× 校验；`get_personal_insights(include_current=False)` 令 `get_health_context` / `get_anomalies` 直接命中上期缓存并消除运动重复查询；`get_connection_status` 改用 `O(log N)` 的 `latest_dates()`；`cache.py` 延迟导入 `asyncio` 缩短 CLI 冷启动，`_static_version_and_sig()` 改为直接摘要 `annual/renderer.py` 避免首个 API 请求导入整个年报模块；仪表盘启动时并行预加载当前视图模块。

## 1.0.26（安全加固、年报边界修复与双语文档焕新，2026-12-27）

- **导出路径安全与防穿透（P0/P1）**：MCP `get_annual_report(save_html=true)` 导出目录严格限定在本机 `<data_dir>/reports/` 内，拒绝目录穿越（`..`）、越界绝对路径及 Windows UNC/网络设备路径（防止 SMB 外联）；`export_annual_html` 与默认导出路径统一拦截活软链、悬空软链与软链父目录，写入后 `fsync` 并复用 Windows 原子替换重试，POSIX 下 `reports/` 权限收紧为 `0700`。
- **年报数据边界与非 UTC 夏令时修复**：
  - `resolve_target_year()` 截断至本机今天并透传 `force_refresh`，避免跨时区或时钟超前记录导致跳过当年与去年。
  - `demo.py` 改用 UTC 真实耗时推进睡眠、运动与异常事件起止时刻，修复非 UTC 时区夏令时切换日睡眠跨度偏差、当日未来醒来过滤及向西切时区重复重建演示库。
  - 活动、运动与体重查询补齐 `_valid_iso_day()` 校验，避免旧库非法日期行触发 `ValueError`；`step_goal` 全端统一上限 `1,000,000` 防止超大整数溢出 `OverflowError`。
  - 统一 `companion_days` 与有效维度集合，零步数据不再生成「步数最多 · 0 步」里程碑或错误人格依据；修复 `format_annual_terminal()` 最晚合眼仍显示醒来日的问题；收紧「深海好眠家」与「逐晨行者」人格评分门槛，杜绝短睡/晚起矛盾标签。
- **前端、API 与 CLI 稳定性**：
  - MCP `get_annual_report(save_html=true)` 与其他非缓存同步查询统一卸载至 `_query_pool` 并受查询超时保护；`GET /api/annual-report/html` 接入异步 Singleflight 合并与查询超时；窄权限 API Key 优先在参数校验前返回 `403`。
  - `_static_version_and_sig()` 纳入年报内联脚本摘要，`api.js` `fetchFile()` 补齐 `X-Asset-Version` 校验，避免服务端升级后已开仪表盘页打开年报预览触发静默 CSP 拦截；`insights.js` 补齐 `AbortController`、`cleanup()` 与会话 Cookie 身份切换拦截，`app.js` 任意模式或账号切换均刷新相关视图；`access.js` 更新为 25 工具 / 5 Prompt 并补列 `/api/annual-report`。
  - 年报浅色主题（`paper`）与打印模式自动加深人格强调色提升对比度；Canvas 海报实现全部 8 枚几何徽章、全文本 `maxWidth` 裁切防溢出、奇数指标卡居中与稀疏维兜底指标；MCP `summary` 去除重复的 `activity.seasons`。
  - CLI `annual` 捕获延迟打开时的 `DatabaseNotReadyError` 与导出 `OSError`、无头环境安全降级 `webbrowser.open_new_tab`、非交互模式启用 `WEB_CREDENTIALS` 并清理凭据缓存。
- **双语 README 焕新与 PyPI 相对链接改写**：重构中英文 [README.md](README.md) 与 [README.en.md](README.en.md)，同步修正 [SECURITY.md](SECURITY.md)、[docs/PRIVACY.md](docs/PRIVACY.md) 与 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)，刷新 `v1.0.25+` 实景图与 `demo.gif`；在 `hatch_build.py` 中新增元数据钩子，打包 PyPI 分发元数据自动将相对图片与文档路径转为绝对 GitHub URL。
- 无新增依赖或 SQLite 迁移（沿用 SQLite v12），无需重新同步。

## 1.0.25（年报可信统计与移动端修复，2026-12-27）

- 修正年报：保留真实零步；按醒来日去重主睡眠，不把小睡计为最长一夜；分期显示实际时长覆盖，季度均值不再对月均值二次取整。心率和实测静息心率分别给出证据，修复只有普通心率时错误的体重卡片。统一年报与区间报告的血氧样本权重、心率舍入、活动距离和体重精度，跨时区称重按实际时刻排序。
- 年度运动汇总复用区间报告的同步证据和字段覆盖。未确认的空窗为 null；实测零距离及小数热量保留。年度演示库跨日自动补齐，不再预填未来年份。
- 只读 Agent 的年度提示词使用已授权的区间报告，不扩展权限。完整模式标明 HTML 导出可能覆盖同名文件；摘要只保留各章首段，可用 full 获取全文。
- 移动端在点击时打开预览，阻止账号切换后展示旧报告；精确绑定年报脚本摘要，修复预览中主题和热力图不响应。年份按输入校验，预览、离线导出改用双列触控布局。切换主题复用年报统计缓存。
- 无新增依赖或 SQLite 迁移，无需重新同步。

## 1.0.24（年度健康报告与液态玻璃，2026-12-27）

**从 1.0.11 升级**：沿用 **SQLite v12**，无表结构迁移、无新增依赖，无需重新同步。执行 `uv tool install --force "mi-fitness-mcp[all]==1.0.24"`，重启 MCP 和仪表盘。运行 `mi-fitness-mcp annual --demo --year 2026 --open` 体验合成数据年报。真实报告及海报包含健康信息，请在分享前检查内容。

- **全新独立模块 `mi_fitness_mcp.annual`**：将年度健康数据挖掘（`metrics.py`）、专属人格推理（`persona.py`）、细腻中文叙事（`narrative.py`）与双主题离线渲染器（`renderer.py`）清晰解耦，预留主题注册表与章节扩展位。
- **真实数据挖掘与更丰沛的内容维度**：
  - 围绕本地 SQLite 真实可达的步数、跨零点睡眠、专项运动、实测静息心率、压力、血氧与体重进行年度聚合，新增**春/夏/秋/冬四季流年对照**、**周一至周日步履节律**、**周末补觉差**、**连续 ≥7 小时好眠**、**运动月度脉动**与**压力三档分布**，缺测绝不补零、无记录维度自然退场。
  - 跨零点睡眠复用统一醒来日去重引擎，并采用 `18:00–06:59` 夜间锚点序计算「最晚合眼」与「零点后入睡夜数」，确保 `02:15` 准确晚于 `23:40`，避免白天睡眠误判熬夜或深夜小睡误判最早晨起；覆盖当年进行中、闰年、未来年份、单日稀疏与空库。
- **8 类真实数据推导的年度健康人格**：守夜观星人、逐晨行者、踏风远行者、丈量大地的人、深海好眠家、静水守心人、四季律动者、初光记录者；附专属几何矢量徽章、诗意短句与可核验数据依据。
- **Apple Liquid Glass 液态玻璃离线单文件前端**：
  - 内置 **「月色液态玻璃（`moonlight`）」** 与 **「晨雾素笺玻璃（`paper`）」** 双主题实时切换、随章节切换的渐变背景、悬浮液态玻璃胶囊导航栏、桌面光标折射高光、**24 小时子夜星盘 SVG**、四季玻璃四象限与打印 PDF 排版。
  - 内置纯本地 Canvas 渲染器，一键生成并下载 `1080 × 1920` 液态玻璃风格竖版纪念海报 PNG，全程零外链、不上传任何健康数据。
- **深度性能优化**：
  - 年度心率、血氧、压力与异常心跳复用 SQLite 聚合和 `AnalyticsService` 单飞 TTL 缓存；实际耗时取决于数据库与设备。
  - 53×7 热力图使用紧凑数据与单一委托监听；2026 年合成演示 HTML 约 79 KB，回归测试上限 84 KB。
- **年度阅读体验**：重排封面、章节数字和「本章手记」，步履双图与睡眠作息钟在手机上改为单列。导航在宽屏置顶、手机置底，支持链接和浏览器返回。图表进入视野才依次展开，数字不再从 0 滚动；主题淡入淡出支持关闭动效和系统减弱动态。更新打印样式、双语 README 与合成演示截图。
- **交互与读数**：点按或用方向键选择月柱，查看累计步数和记录天数；日期游标跟随选择，区分真实零、无记录和未来日期。作息钟只在起止时刻能确定弧线时绘制，中心显示实际平均主睡眠，不用入睡到醒来的跨度替代。
- **全端入口与演示模式**：
  - **CLI**：新增 `mi-fitness-mcp annual`（支持 `--demo` 合成演示（当年仅展示截至报告日的数据）、`--year`、`--theme moonlight|paper`、`--open`、`-o report.html`、`--json`）；本地模式严格只读打开数据库。
  - **MCP**：完整模式新增 `get_annual_report` 工具与 `annual_review` 提示词；默认返回精简结构化 JSON（不塞入大段 HTML 撑爆上下文），传 `save_html=true` 时将单文件 HTML 原子写入本机，并在结果中附加 `html_export` 元数据。只读 `--agent` 仍保持既有 6 工具契约不变。
  - **REST & Web**：新增 `GET /api/annual-report` 与 `GET /api/annual-report/html`（带每请求随机 `nonce` 严格 CSP）；仪表盘「洞察」页新增年度报告沉浸预览与离线导出入口。
- **文档与实景图焕新**：重构中文 [README.md](README.md)，刷新全部 3 张仪表盘实景图并新增 3 张液态玻璃年度报告画廊图，同步更新 [README.en.md](README.en.md) 与 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 1.0.11（终端扫码、个人 Agent 与可信简报，2026-12-27）

**从 1.0.10 升级**：仍为 SQLite v12，无数据迁移或强制同步。新增基础包依赖 Pillow（仅终端扫码时加载），同步更新 uv.lock。用 uv 的用户可执行 `uv tool install --force "mi-fitness-mcp[all]==1.0.11"`，重启 MCP 和仪表盘后刷新页面。已有客户端调用全天睡眠周/月趋势如需原来的合计，请显式传 `aggregation="sum"`。

- **[终端扫码 #16](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/16)**：`setup` 支持扫码、密码和已有凭据；`setup --qr` 直达。与 Web 共用小米取票、区域校验、设备标识、Cookie 参数和确认解析。本地显示官方 PNG，不向第三方转发；拒绝非交互输出；过期或取消清理终端和会话。只有验证运动健康会话与身份后才保存默认登录，不触发同步。
- **[凭据库 #15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15)**：Web、MCP 与终端扫码的非交互检查识别嵌套文件后端和锁定的 Secret Service。只检查现有默认或指定集合，缺失时不调用会创建集合的 API。拒绝明文后端、空主密钥文件和已知不可用的登录存储；修复令牌轮换重试、短暂读取失败缓存及并发吊销问题。
- **扫码与反代**：预检覆盖代理、票据容量、直接登录权限；支持 IPv4 映射地址及双栈回源，反代模式关闭本机快捷解锁。收紧认证接口跨源策略，补齐拒绝响应头。防止误触蒙层关闭，取消中止图片与轮询，并处理超时和迟到确认。
- **统计**：全天睡眠的缺测、已结束日对比与指标口径一致；主睡及全天睡眠周/月趋势默认有效日均，仍可单独选择合计。跨周、月总览按有效日等权。修正心率权重、宽限期运动证据和休息日极值；减少区间报告和睡眠重复计算。
- **MCP / CLI**：完善 `sync_recent` 输出结构，演示模式隐藏该工具；改进文本标签、变化抑制原因和作息信息。修正运动未来记录计数、睡眠摘要重复查询，支持 `brief --sleep-scope total`，补充时区诊断。
- **晨报与分期**：进行中的醒来日无主睡眠时，值为 `null`、观测和缺失均为 0；已结束日才计缺失。晨报拒绝未来日期及不适用的 `--sleep-scope total`，不再忽略参数。全天简报用 `total_stage_days`，主睡眠用 `stage_nights`。只给出全天趋势时，MCP 文本不再断言没有主睡眠记录。
- **只查本期**：`get_period_report` 支持 `compare="none"`，不读上期、不提供上期对比点，默认仍比较等长上期。修正客户端自动填入 `days` 与显式 `start_date` 冲突。含今天的步数报告复用同一次读取计算已结束日均值。非交互 `brief` 避开可能弹窗的凭据后端；CLI 隐式同步截止日会打印日期和时区。
- **Web 与移动端**：修复切换身份时的状态刷新、同步轮询遇 403 不停止、趋势弹层被遮挡、睡眠详情定位和横向选项滚动。分享七日对比只请求勾选的指标组，按选择复用请求，失败可重试。改进已安装包的静态资源缓存。

**已知边界**：终端扫码需交互式 UTF-8 / ANSI 终端；`--allow-unconfirmed-region` 仅适用于区域未知的票据，不放行明确冲突。报表时区默认仍为 UTC，中国用户可为 CLI 和 MCP 宿主同时设置 `MI_FITNESS_TIMEZONE=Asia/Shanghai`。同步成功不代表设备测量了每个字段。跨地区登录、长期令牌轮换和各第三方 Agent 的界面仍需分别验证。

## 1.0.10（扫码凭据库、会话回收与个人 Agent 修复，2026-12-26）

**从 1.0.9 升级**：SQLite 仍为 v12，无需迁移数据库或重新同步。用 uv 安装的用户可执行 `uv tool install --force "mi-fitness-mcp[all]==1.0.10"`，随后重启服务并刷新页面。Web 启动读取已有账号、请求处理和凭据写入均避开包含 `keyrings.alt.file` 的后端链；命令行交互使用原凭据库不变。切换前保留旧配置与凭据库。无桌面服务推荐使用固定的 `MI_FITNESS_SECRET_KEY_FILE`，已有主密钥请复用，不要覆盖。更换后端后可能需要重新扫码。

- **[议题 #15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15) 后续**：扫码预检和直接取票均会提前识别空后端、依赖终端或可能明文保存的 `keyrings.alt.file`、读不通的加密凭据库；向导可复制不含密钥的反代配置，配合 `uv run --extra all --env-file` 重用。不自动改换后端或迁移旧凭据。保留来源、访问密钥和管理员校验。
- **扫码**：新增受原有权限和来源校验保护的 `POST /api/auth/qr/cancel`。关闭、换页及失败重试会尝试释放待确认票据；取消或超过有效宽限期后，迟到的确认不再发放 Key 或切换账号。已提交的登录不会被取消。无效时限、缺少账号或凭据的确认不再当作有效票据或登录成功。
- **登录体验**：已解锁的本机仪表盘识别过期 Key；纠正后台计时漂移，倒计时结束时保留正在返回的最后一次确认，避免丢掉仅返回一次的 Key。
- **统计与个人 Agent**：修正全天睡眠误用主睡眠基线和关联的问题；补足纯文本作息、短睡晚数、配对数及周/月实际区间。趋势工具说明列出个人模式限制，趋势结果增加粒度和周期聚合方式。
- **移动端**：浏览器返回、离开页面、切换本页授权或其他标签更换访问 Key 时关闭旧分享预览；避免成功提示挡住复制操作，修正隐藏按钮抢焦点、扫码弹窗背景滚动及小屏布局。无新增依赖、MCP 工具或数据库迁移。

## 1.0.9（HTTPS 反代扫码登录与接入向导，2026-12-26）

**从 1.0.8 升级**：仍为 SQLite v12，无数据库迁移、无新增项目依赖，不用重新同步。已有账号、Key 权限、MCP 工具和健康数据统计口径不变。更早版本请先阅读对应的备份及迁移说明。

### 扫码登录与反向代理（[议题 #15](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/15)）

- **支持改写 Host 的可信代理**：新增可选 `MI_FITNESS_PUBLIC_ORIGIN`，可固定一个 HTTPS 外部来源（含非默认端口）。仅在明确启用可信反代、连接 IP 符合名单、代理覆盖单个 HTTPS 协议头时使用。配置后，认证接口按外部来源而非内网 Host 校验 Origin，不从转发头推断域名。Host 白名单、跨站检查、访问和管理员鉴权仍然生效。不配置时沿用原来的同源规则。
- **部署与排障**：接入页根据实际浏览器地址生成配置参考，检查代理和密钥是否可用，不自动信任 IP 或修改服务端环境。更新中英文 README、Nginx 示例、Compose 与 `.env.example`。同源访问无需配置 CORS。启动时校验外部地址，启用反代时即便监听回环也提示配置要求。
- **扫码前预检**：新增 `POST /api/auth/qr/preflight`，使用与取票相同的来源和管理员门禁，不联系小米、不生成票据。浏览器自动预检，也可手动检查；旧客户端仍可直接请求 start，后端独立鉴权。远程会话不再被误报为未配置；双密钥填齐后实际检查管理权限。
- **失败恢复**：对 Host 白名单或 Origin 拒绝保留 HTTP 403 和原有 `detail`，补充不回显请求值的 `hint`。区分密钥拒绝、取票、409 区域冲突、上游图片下载、浏览器解码、过期及轮询失败。代理 HTML 不回显。失败时清理定时器与临时图片 URL，支持重新生成。
- **验证**：新增来源解析、未授权拒绝、完整登录、只读权限和前端回归测试。用本机 Nginx HTTPS 反代改写 Host，Edge 移动视口解码页面二维码，模拟小米确认后切换到新 Key、回读隔离凭据库和查询账号状态。未使用真实小米账号，也未接触报告者的服务器。

## 1.0.8（睡眠去重悬崖、分期取整回归、校验与工程加固，2026-12-24）

**从 1.0.7 升级**：仍为 **SQLite v12**，无表结构迁移、无新增依赖，不需要重新同步。由 SQLite v11 或更早版本升级时，仍须按 1.0.5 的说明停服备份并留意既有 Key 默认迁为只读。

### 睡眠统计准确性与去重

- **修复分期取整回归（P1-1）**：`_resolve_overlap` 在最后一段分期结束（`cursor < end`）后显式切换至未知态 `""`，不再将末段 `awake`/`deep` 拉伸到记录结尾；无分钟级分期冲突时仅按 `min(residual_asleep, owned_unknown_min)` 回补净睡，确保 30 段取整缺口近重复记录不再吞掉 29 分钟净睡、不凭空造出分期，也不把真实清醒缺口算作睡眠。
- **消除混合时区 60m→61m 阈值悬崖（P1）**：新增 `_suspected_mixed_tz_overlap`；未满足安全自动合并条件但重叠 ≥ 50% 的 naive/aware 异 ID 记录不再静默双算，改为保留两者并明确标记 `mixed_timezone_detected=true`、`overlap_uncertain=true` 与 `suspected_mixed_tz_duplicate=true`（附中文说明），不为了消除双算强行合并独立睡眠。
- **写入/读取校验一致（P2-1）**：`_SLEEP_COLUMNS` 补齐 `time_awake_minutes`，`write_sleep_sessions` 与 `_stored_candidates` 统一复用完整 `_validate_sleep_row`；损坏的新记录不能覆盖健康旧记录，合法重同步可修复旧库清醒字段损坏。
- **醒来日归属与分段主睡眠评分（P2-2 / P2）**：同 UTC 区间冲突醒来日不再随 `sleep_id` 翻转，并显式标记 `wake_date_conflict=true`、`overlap_uncertain=true`；`aggregate_sleep_days` 按确定性顺序排列分段主睡眠，主睡眠评分不再随输入排列 `99↔30` 翻转；主睡眠与小睡分类冲突时显式输出 `main_sleep_conflict=true`。
- **统一三态 `is_nap`（P2-3）**：新增 `normalize_is_nap`，在聚合分类、时间线与 `get_sleep_sessions` 中统一处理布尔/整数/旧文本（`"false"`/`"0"`/`"no"` 等），移除仅匹配整数 `0` 的 SQL 过滤。

### 诊断、迁移、运动证据与限流冷却

- **`doctor` 非法日期与去重（P2）**：移除依赖 SQLite `julianday()` 的筛选（避免 `2026-02-30` 被静默归一化为 3 月 2 日）；改为用真实 `sleep_sessions.id` 去重并在 Python 中严格 `datetime.fromisoformat` 校验，正确捕获非法日历日期、非法时间、整数与 BLOB（不漏计、不重复计数），同时过滤非字符串 `last_observed_date` 确保严格可 JSON 序列化。
- **旧库缺失必需表拒升（P2）**：`StorageMigrations` 按 `v9` / `v10` / `v11` 历史必需表校验；缺失必需表时回滚并抛 `sqlite3.DatabaseError`，拒绝静默升至 `v12` 以保留原库证据；合法 `v9/v10/v11` 迁移与 0 字节新库初始化不受影响。
- **运动上传宽限期与未来查询语义一致（P2）**：`workout_evidence` 在 `upload_grace` 窗口统一输出 `quality="in_progress"`、`completeness="in_progress"`、`freshness="unknown"`、`stale=True`（不再报为确认为空且新鲜）；`_workout_series` 同步传入 `grace_synced`，使 dashboard、report 与 MCP `query_metric_series` 语义完全一致。
- **`Retry-After` 保留、快速失败与截断声明（P2-4 / P2）**：拆分单次阻塞上限（300 秒）与真实冷却截止（上限 30 天 / 2,592,000 秒）；超长冷却立即抛 `MiFitnessRateLimitError`（不阻塞、不请求上游），`finish_recent_sync` 以 `MAX(retry_until, excluded.retry_until)` 避免短失败缩短长冷却；超过 30 天上限时在 `MiFitnessCloudAdapter.retry_after_truncated` 与 MCP `sync_recent`（含输出 schema）明确返回 `retry_after_truncated=true` 并提示封顶秒数，避免 `OverflowError`。

### 静态资源、双 Key 引导、锁边界与文档

- **悬空软链不再冻结资源哈希（P3）**：`_static_version_and_sig` 改为逐项捕获 `OSError`，跳过无效软链并继续扫描有效资源，避免内容更新后版本号冻结、旧 URL 持续返回 `200`。
- **双 Key 模型与有界锁竞争（P3）**：保持 `MI_FITNESS_API_KEY` + `MI_FITNESS_ADMIN_KEY` 双 Key 模型不变；补齐「仅设置 `MI_FITNESS_ADMIN_KEY`」时的接入页说明；`store_api_key_secret` 实际落盘却返回 `False` 时尽力清理并告警（不输出凭据）；`file_lock` 在 Windows 与 POSIX 上统一支持有界 `timeout`（默认 5s），超时抛 `FileLockBusyError`，`revoke_key` 返回 `503`、轮换回调保留待重试状态。
- **双语文档对齐（P3）**：清晰区分当前 `1.0.8` 行为与历史版本记录，准确说明扫码默认只读与 `grant_sync=true`、睡眠不确定性、`Retry-After` 30 天上限及截断声明、双 Key 模型与 SQLite `v12` 兼容性。
- **回归测试与未验证范围**：新增 [test_v108_adversarial_fixes.py](tests/test_v108_adversarial_fixes.py)（13 项，覆盖全部 11 项对抗断言）与 [test_v108_remaining_stability.py](tests/test_v108_remaining_stability.py)（17 项）。测试均基于隔离临时库、合成数据、`MockTransport` 与模拟凭据完成；**未**在自动化测试中连接真实账号或用户数据库，真实小米长期 `passToken` 轮换、真机扫码及生产 OS keyring 跨进程行为仍未做实机验证。

## 1.0.7（稳定性修复与验收加固，2026-12-24）

**从 1.0.6 升级**：仍为 **SQLite v12**，无表结构迁移、无新增依赖，不需要重新同步。由 SQLite v11 或更早版本升级时，仍须按 1.0.5 的说明停服备份并留意既有 Key 默认迁为只读。

### 睡眠数据与统计口径

- **收紧跨时区与异 ID 去重规则**：`_intervals_match_mixed` 仅在端点对齐（`<= 2` 分钟）且重叠 `>= 50%`，或重叠 `>= 85%` 且两端均在 `60` 分钟内时匹配异 ID 记录，避免任意 `50%` 重叠被误合并为同一记录；移除同 ID 的 14 小时墙钟回退，防止同 ID 远距离小睡误并。
- **校验、重同步修复与排序不变性**：`valid` 候选优先参与去重（保留 `excessive_duration` 重放去重的同时允许合法重同步修复真正损坏的历史记录）；支持秒余数 `< 1` 分钟与分段取整容差，仍排除实质性时长矛盾；夏令时回拨不再凭被拉伸的 naive 节点虚增清醒分钟；主睡眠与小睡冲突时标记 `overlap_uncertain`；主睡眠评分选优与输入排列无关，字符串 `"false"`/`"0"`/`"no"` 正确识别为 `"main"`，越界评分不计入均值。
- **全局脏记录与 MCP 口径统一**：无法解析 `end_at` 的记录不再构造伪日期桶，而在 `summarize_sleep_days` 与 `doctor --diagnose sleep` 中全局计入 `invalid_session_count` 与 `invalid_reason_counts`（含 `invalid_datetime`，诊断结果不重复计数并标记 `invalid_records`）；`query_sleep(detail="summary")` 同步应用 `include_naps`/`include_unknown` 过滤；原始 `stages` 在不一致时保留原样并附加 `stage_mismatch=true`。
- **闭合日与指标证据**：`get_period_report` 在包含进行中今日时额外提供 `evidence.avg_daily_steps.closed_day_mean`；纯未来区间标记 `freshness="future"`，运动上传宽限期标记 `quality="in_progress"`、`freshness="unknown"`；运动趋势非累加统计仅扣除一次已确认无运动日。

### 鉴权、多进程轮换与首次接入

- **跨进程锁与 CAS 轮换**：`_make_rotation_handler` 与 `revoke_key` 统一使用跨进程 `file_lock(<db>.auth.lock)` + `db._write_lock` 锁序；同账号同区域的冷 Key 仅在匹配 `expected_old_token` 时协同更新，隔离独立会话、其他账号与其他区域；部分写入失败返回未全部确认状态并支持重试恢复。
- **凭据发放与参数前置校验**：`_create_key_record` 写入凭据后强制读回校验，失败返回 `503`、清理 secret 且不留孤立数据库行；密码登录在消耗预算、创建验证会话或请求上游前校验 `scopes`、`expires_*` 与 `rate_limit_rpm`；非法 `rate_limit_rpm` 失败关闭（`403`）；`/api/report` 按 `chart_metric` 校验窄指标权限。
- **扫码首次接入完整闭环**：未解锁模式下扫码与密码登录默认严格签发只读 Key（`["read"]`），接入页清晰展示「只读 Key 已就绪」与查看数据入口，不再误导进入 `403` 同步流程；仅当用户显式勾选未默认选中的 `#qr-grant-sync`（`grant_sync=true`）时签发 `["read", "sync"]` 并走通深查连接、选择范围、首次同步与查看总览；本机已解锁会话继续使用 `issue_key=false` 直接登录默认账号。兼容策略：库对象 `Config` 与 `MiFitnessCloudAdapter` 默认 `region="ru"` 保持不变，交互式 CLI/Web 扫码默认 `"cn"`，存量账号显式区域不受影响。

### 诊断、前端、文档与回归测试

- **诊断与启动保护**：`doctor` 安全处理非字符串 `sync_cursor`（标记 `cursor_corrupt=true`）并在 v12 下检查 `api_keys` 缺失策略列（`missing_columns`）；拒绝负 `user_version` 与非空无表旧库，保留 0 字节文件初始化为 v12；裸安装运行 `api`/`dashboard` 均提示安装 `[web]` 或 `[all]`。
- **限流、资源缓存与体验**：Active 冷却期不被较小的 `Retry-After` 覆盖，MCP `_last_recent_retry_after` 不再截断上游等待秒数；静态资源 `racy` 窗口排除未来 `mtime`；前端资源版本失配守卫按 `loaded->target` 区分，支持连续两次升级各重载一次；复用同一响应已有的资源版本；「接入」演示命令、移动端「给 Agent」切换及文档说明（16 项指标、SQLite v12）同步更新。
- **沉淀回归测试**：将外部稳定审查包全部 58 个用例按契约纳入 `tests/test_v107_sleep_stability.py`、`tests/test_v107_auth_and_onboarding.py` 与 `tests/test_v107_diagnostics_and_engineering.py`（无 `xfail` 或放宽断言），并补充真实双子进程 `file_lock` CAS、50% 重叠反例、六排列不变性、扫码三路径 ASGI 闭环与 `v9/v10/v11→v12` WAL 回滚保护。
- **未验证范围**：测试均基于隔离临时库、合成数据与模拟上游完成；**未**验证真实小米云端长期 `passToken` 轮换/过期周期、真实手机扫码登录、生产环境系统 keyring 跨进程行为与真实多进程部署。

### 简报、Agent 文本与资源复用

- 本地 `brief` / `brief --morning` 只读打开已准备好的数据库；库缺失或版本不符时退出 1 并提示离线诊断，不再创建空库或触发迁移（演示库仍可按需生成）。
- 个人 Agent 短文本补齐时区、已请求的上期与基线区间、比较依据和证据不足提示；无裁剪的 MCP 区间摘要保留上期数值；全天睡眠按有分期日期报告覆盖，不再误用主睡眠晚数；工具数量、结构化响应与 JSON 文本兼容模式保留。
- 运动趋势取最新值等非累加统计时，已确认无运动的日期仅扣除一次，避免完整与缺测状态颠倒。
- 「接入」在演示环境默认生成演示命令并新增 CLI 简报选项；移动端「给 Agent」支持对话摘要或原有 JSON、等长比较及滚动七天比较，格式切换无需再次请求并放大触控区域。
- Web 复用同一响应已有的资源版本，避免重复遍历静态文件和在事件循环中计算版本；保留过期资源 410、ETag 与缓存策略；修正中英文文档的安装及数据库版本说明。

## 1.0.6（睡眠统计、凭据续期与只读查询，2026-12-23）

**从 1.0.5 升级**：仍为 SQLite v12，不迁移或重写原始记录，不需要重新同步。旧记录的统计结果可能改变。轮询 `GET /api/status` 的客户端请留意下面的行为变更。由 SQLite v11 或更早版本升级时，仍须按 1.0.5 的说明备份并检查 Key 权限。

### 睡眠数据与诊断

- **时间守恒**：主睡眠与全天汇总共用校验。可校正的记录按实际跨度、声明总时长、净睡加清醒三者的最小值封顶，优先保留已报清醒，标记为不确定。例如跨度 480、净睡 420、清醒 60、声明 360 分钟，统计为净睡 300、清醒 60、合计 360。原始记录不变。
- **零与缺失**：起止时间有跨度但时长各项全零的记录不计为有效睡眠日；明确记录全程清醒时，净睡仍为 0。坏记录由 `doctor` 优先报告 `invalid_records` 和原因计数，不再误报成时区过滤或缺主睡眠。
- **分期可信度**：单条记录、重叠组和被去重的记录都检查分期与净睡、清醒及跨度是否一致。矛盾分期标记 `stage_mismatch` / `overlap_uncertain`，不计入分布与覆盖率。分段取整后略有缺口的手表记录仍可参与来源排序，但不补造分期。
- **主睡眠合计**：`main_sleep_total_minutes` 按实际去重贡献求和；两段各 60 分钟、重叠 17 分钟的主睡眠合计为 103 分钟。`main_sleep_minutes` 和 `main_sleep_mean_minutes` 保留按入选记录求均值的口径。
- **混合时区性能**：按墙钟和 UTC 时间范围二分筛选候选，保留同一时刻、跨日及复用 ID 的判定规则。合成的 100 对记录从 40,000 次跨时区比较降到 400 次；密集重叠组内部仍可能出现二次复杂度。

### 登录、API Key 与自动化客户端

- **登录身份**：云端返回的 `userId` 必须匹配请求账号；不一致时不跟随登录跳转、不提交新会话或 Cookie、不写入凭据。该场景通过模拟响应验证。
- **逐 Key 续期**：默认账号和每把有效 Key 分别校验旧值、写入并读回确认。返回失败、抛异常、写入未生效或确认丢失，都不会被其他 Key 的成功掩盖。部分失败时保留 `last_token_persist_error`，下次登录或刷新重新核对；即使令牌再次变化，也不会覆盖无关的新凭据。重试状态仅保存在当前进程内。
- **状态查询兼容性**：`GET /api/status` 默认 `deep=false`，只返回本地会话状态，`connected: false` 不是凭据失效的证据。主动云探测需显式传 `?deep=true`；数据库签发的 Key 还需 `sync` 权限，只读 Key 深查返回 403。普通 Agent 轮询无需提高权限。
- **过期时间与限流**：签发时非法、空或换算到 UTC 后越界的过期时间返回 400，数据库中无效值按过期拒绝（401）；只有 NULL 表示无到期时间。中英文 README 明确 `rate_limit_rpm` 按 Key、按进程滚动 60 秒，进程重启清零，多副本总限流需统一网关。

新增 18 个回归用例。测试使用隔离数据库、合成记录和模拟云端；未验证真实小米账号的长期轮换行为，也未引入跨进程限流。

## 1.0.5（数据正确性、凭据轮换持久化、SQLite v12 分级权限与版本化资源，2026-12-23）

基于 `v1.0.4.5` 的纯修复加固版，无新增业务功能。本版包含 **SQLite v11 → v12** 结构升级与一项 **API Key 默认只读迁移的破坏性兼容性变更**，升级前请务必阅读下方说明。

### ⚠️ 破坏性兼容性变更与升级须知（SQLite v12）

- **既有 API Key 迁移为只读（`scopes = ["read"]`）**：从 `v11` 及更早版本升级时，数据库 `api_keys` 新增 `scopes`、`expires_at`、`rate_limit_rpm` 三列，**所有既有未吊销 Key 自动默认迁为 `["read"]`**。依赖旧 Key 调用 `POST /api/sync` 或 `GET /api/sync/{id}` 的外部应用升级后会立即收到 HTTP `403`（当前无 `PATCH` 改权接口）；请吊销旧 Key 后使用 `POST /api/auth/keys` 或 `POST /api/auth/keys/from-session` 重新签发带 `["read", "sync"]` 的 Key。扫码登录也仅签发只读 Key。
- **降级回退要求**：`v1.0.4` / `v1.0.4.5`（SQLite v11）会拒绝打开或写入 v12 数据库（包括只读 `serve --agent`）。升级前请停服备份完整数据库快照（含未合并 WAL）、配置与凭据库；回退必须恢复升级前完整快照。
- **数据库维护工具**：`mi-fitness-mcp database check/backup/restore` 现支持 `v7–v12`（含升级前 `v11` 快照检查与备份），`export_rows` 与非只读重连均强制校验 `PRAGMA user_version`。

### 数据正确性与诊断加固

- **混合时区睡眠去重与窗口不变性**：
  - `_intervals_match_mixed` 优先判定精确 UTC 相等，防止 `|offset| < duration` 的旧版 UTC 无时区记录被误移；同 `sleep_id` 匹配限制在合理时区跨度（`<= 14h`），防止复用 ID（如 `"0"`）跨天误合并；异 ID 的显示墙钟匹配要求至少半数最大时长重叠（`2 * wall_ov >= max_dur`），防止短小睡或局部重叠吞并独立主睡眠。
  - `_align_mixed_group` 按确定性顺序锚定遍历（消除输入顺序依赖），将已对齐无时区节点的偏移传播至重叠无时区兄弟节点（避免撕裂双算或假碰撞），并按伴侣的入睡/起床各自偏移对齐夏令时跳变（消除多算 1 小时伪尾）。
  - 仍保留并明确告知数学边界：当无时区记录与带时区记录显示墙钟高度一致且无法得知旧记录原始时区时，仍会保守去重并标记 `mixed_timezone_detected=true`、`overlap_uncertain=true`（并在 `sleep_last_night`、`overlap_note` 及 `dedup_method="mixed_timezone_conservative"` 中透出，跨天被排除日亦不再丢失不确定性标记）。
  - 移除 `_sleep_padded_bounds` 与 `QueryService._daily_values` 对 `pad_end` 的 `today` 截断，保证 `±2d` 去重窗口不变性。
- **记录校验与异常容错**：隔离非法时间、倒置起止、超长时长（`select_main_sleep` 与 `_validate_sleep_row` 统一）、非法数值（文本/NaN/bool/NULL）及守恒违反记录；非法 `end_at` 不再生成伪日期桶；修复未分期与已分期记录重叠冲突的 `overlap_uncertain` 误判与亚分钟边界虚增。
- **存储与诊断保护**：`cache_token()` 首次调用即校验 `PRAGMA user_version`；v12 启动时校验全部必需表及 `api_keys` 策略列；`doctor --diagnose sleep` 准确区分版本不兼容、损坏、缺表、云端异常与真正的空库，并校验 `region` 格式；离线账号探测覆盖 `sync_failures` 和 `api_keys`；`cmd_database` 正确输出 `ValueError` 提示。

### 鉴权、凭据轮换持久化与细粒度 API Key 权限

- **passToken 轮换持久化与 CAS 防覆盖**：
  - `MiFitnessCloudAdapter`、`api`、`server.py` 与 `main.py` 均挂载轮换回调，并携带 `expected_old_token` 执行比较并交换（CAS），防止并发或多进程旧刷新覆盖较新凭据，同时拦截跨账号误写与同一账号重登录后的旧 `default_context` 误写。
  - 配置读取错误不再静默吞掉，适配器通过 `_persisted_token` 记录已落盘凭据以便失败后重试，并在 `GET /api/status` 与 MCP `get_connection_status` 暴露 `last_token_persist_error`。
  - 修复 `revoke_key` 与 `_on_rotated` 的上下文逐出/重插竞态（统一 `db._write_lock -> state.context_lock` 锁序并按 `bound_key_ids` 精确回收），修复 `POST /api/auth/keys/from-session` 快照与绑定 TOCTOU。
- **细粒度权限与安全加固**：支持默认只读 `["read"]`、指标级 `read:<metric>`、`sync`、`expires_at`/`expires_in_days`（拒绝空字符串）及 `rate_limit_rpm`（`deque` + 惰性清理）；`GET /api/status` 对仅含窄指标权限的 Key 禁止 `deep=true` 并精简敏感字段；`LocalSecurityMiddleware` 在 `/docs`、`/redoc`、`/openapi.json` 的 `429` 响应中保留 `Retry-After`；远程未鉴权 `GET /api/auth/session` 最小化部署信息披露；后台周期重试未完成的 WAL `secret_cleanup`。

### 前端版本化资源、统计语义与部署体验

- **内容哈希版本化资源（杜绝新旧 JS/CSS 混用）**：所有静态资源与 `logo.svg` 经 `/static/v/<12-hex>/` 下发并带 `X-Asset-Version`；旧哈希请求返回 **`410 Gone`（`Cache-Control: no-store`）**，不再以旧 URL 返回新版代码；支持 `HEAD`、弱 ETag `If-None-Match` → `304` 与线程安全 TOCTOU 保护；前端检测 `X-Asset-Version` 不匹配或懒加载分片失败时清空 `VIEW_CACHE` 并带防死循环保护单次刷新。
- **趋势页布局与深色模式修复**：修复 `.topbar-tools .seg` Flex 收缩与深色模式双重胶囊背景，修复移动端 `.meta-strip` 圆点换行；保留缺测日期，不把缺失值填成 0。
- **统计语义与工程细节**：区分 `main_sleep_mean_minutes` 与 `main_sleep_total_minutes`；区分含进行中今日的展示均值与 `closed_day_mean`；修正运动宽限期与历史缺测的 `stale` / 完整性语义；异常检测结合个人波动并尊重上游更长 `Retry-After`；裸安装执行 `dashboard` 友好提示安装 `[web]` 或 `[all]`；修复 `.github/workflows/publish.yml` 对 PEP 440 预发布标签（`a`/`b`/`rc`/`.dev`）的 Docker Tag 正则。

### 尚未验证事项与 Issue #9 状态

- **Issue #9 已确认修复并关闭**：报告者 `xinge3787` 已于 `2026-12-23` 确认升级至 `v1.0.4.5` 后睡眠监测恢复正常（可显示短睡眠，总时长可对上小米手环），[Issue #9](https://github.com/HUAYUE1024/mi-fitness-mcp-cn/issues/9) 已关闭。但仍不宣称已在所有机型与小米运动健康 App 版本上完成穷举一致性校验。
- **真实小米云端长期登录与 `passToken` 自动轮换周期**：本轮仅以合成响应与离线测试验证，未在真实账号上进行跨天/跨周长期验证。

## 1.0.4.5（全天睡眠统计口径修复与全端一致性，2026-12-22）

基于 `v1.0.4` 开发，**保留 SQLite v11**（无需再次迁移，完整保留 `v1.0.4` 的同步可靠性、`sync_failures` 单事务原子性、游标连续性、诊断机制与安全修复）。本版重点解决睡眠统计口径仅计主睡眠导致短睡眠漏计或无主睡眠日整天不显示的问题；**不宣称已解决 Issue #9 的全部线上原因，仍保留 Issue #9 待报告者实机复测确认**。

### 核心改进（与 `v1.0.4` 同步可靠性修复区分）

- **统一逐日睡眠聚合引擎（`services/sleep_metrics.py`）**：单源计算并清晰区分三种口径——**全天总睡眠**（按设备本地醒来日汇总主睡眠 + 小睡 + 分类未知的去重净睡眠）、**主睡眠**（沿用既有 `sleep_last_night` / `avg_asleep_minutes` / `sleep_minutes` 语义，保证旧客户端兼容）与**小睡及短睡眠**（独立统计次数与净时长）。当日仅有短睡眠或未知分类记录时，全天总睡眠正常展示，主睡眠允许为空。
- **睡眠分类与重叠去重**：
  - 优先使用上游显式 `is_nap`（`true`/`false`）；当上游省略 `is_nap` 且 `items` 为空、分期总计为 0 且时长 `< 180 分钟` 时，不再仅凭时长断言为小睡，改为保留 `is_nap = null`（`sleep_type = "unknown"`），继续计入全天总睡眠与 `unknown_count`。旧库已有记录不批量猜测或覆盖，可按需重同步指定日期。
  - 全天汇总按实际时间区间去重，跨午夜、跨时区或高度重叠也保留独立首尾。分期完整时，净睡取设备报告的睡眠并集（`stage_interval_union`），清醒取去重跨度扣除净睡后的余量。原始时间线及旧主睡眠口径不变。
  - 分期冲突分钟（`stage_conflict_minutes`）不分配给任何阶段。分期覆盖率（`stage_coverage_ratio`）改按可归类分钟 / 去重跨度计算，占比只统计可归类分钟。全天分期全冲突时，睡眠页不再回填主睡眠占比。
  - 分期不完整且片段被裁剪时，`min(原净睡, 剩余跨度)` 是估计值，并非保证成立的下界（`conservative_non_overlapping_span`）。冲突与估计均标记 `overlap_uncertain=true` 并提供 `overlap_note`。
  - 缺失分期的记录仍保留有效净睡时长，不转换为 0 分钟深睡/浅睡/REM。
- **全端统一（REST / MCP / CLI / Web / 诊断）**：
  - 总览首页主要展示全天总睡眠并列出主睡眠、小睡与分类未知；睡眠详情页展示完整睡眠时间线（区分 `主睡眠`、`小睡`、`分类未知`），分别展示去重后的分期占比与时间覆盖率；趋势页与数据页支持 `total_sleep_minutes` / `nap_sleep_minutes` 及未知分类徽章。
  - MCP `get_health_overview`、`get_sleep_summary`、`get_period_report`、`get_health_context`、`query_metric_series`、`query_sleep` 支持 `total_sleep_minutes`、`nap_sleep_minutes`、`sleep_scope="total"|"main"`、`include_unknown` 与 `include_timeline`，保持现有字段/默认主睡眠语义及 `compact` 低 Token 预算（< 6 KB）。
  - `doctor --diagnose sleep` 补齐全天有效日、主睡眠、小睡、分类未知、重叠排除、重叠不确定天数、分期覆盖率及 `sleep_stat_status`，维持严格只读与脱敏。
- **四段版本号支持**：`1.0.4.5` 符合 PEP 440（`1.0.4 < 1.0.4.5 < 1.0.5`，非预发布）；`.github/workflows/publish.yml` 改用 `type=match` 正则提取四段与三段 Docker 镜像标签，避免 `type=semver` 漏匹配。

### 升级与兼容说明

- **从 `v1.0.4` 升级**：SQLite 仍为 `v11`，无表结构迁移；直接更新程序并重启 Web/MCP 进程即可。
- **从 `v1.0.3` 升级**：仍按下方 `v1.0.4` 步骤停服备份后升至 SQLite `v11`，回退 `v1.0.3` 必须恢复升级前完整快照。

## 1.0.4（睡眠同步可靠性、只读诊断与 SQLite v11，2026-12-22）

本版修复多类可能导致睡眠记录漏同步的问题，新增只读脱敏诊断入口，**SQLite 从 v10 升至 v11**（新增持久 `sync_failures` 表，不改写历史健康记录）。**降级回 1.0.3 必须停服并恢复升级前完整快照**。Issue #9 仍保持打开，待报告者升级后运行诊断命令复测确认。

### 升级到 SQLite v11

1. **停服备份。** 先关闭所有访问数据库的进程，保存一致的完整数据库快照（含未合并的 WAL）、配置与凭据库。
2. **更新并离线检查。** 更新实际运行的 Python 环境或容器后，运行 `mi-fitness-mcp doctor --offline`，核对 `build_commit`、实际与目标库版本。
3. **单进程启动。** 首次正常打开原库会自动离线升至 v11（单事务创建 `sync_failures` 表），不修改已有健康记录、游标或已签发 Key；`v1.0.3`（v10）会拒绝直接打开或写入 v11 库，回退必须恢复升级前备份。

### 接入与仪表盘

- 合并 Antigravity 的本机解锁流程、账号状态、接入页 MCP 配置示例、同步反馈、趋势图和区间报告展示。空读数不补成 0；比较被抑制时显示原因。
- 无静态密钥的本机 dashboard 先绑定端口，再通过启动口令换取浏览器会话。只打开 HTML 不授权；保留来源检查、失败限流、注销和显式密钥门禁。非交互输出不打印口令。浏览器阻止在非安全上下文提交密码、passToken 和解锁口令。
- 本机会话支持扫码、密码和已有凭据直接登录，成功可更新本机默认账号，不额外签发 Key。明确提示重启 MCP；防止已签发的账号 Key 使浏览器继续选中旧账号。修正终端 `--no-browser` 续接验证、扫码票据空区域和受信任 HTTPS 反代的同源判断。

### 查询与 MCP

- 增加晨报、周回顾、睡眠复盘和训练负荷四个 Prompt，不增加工具。晨报分别查询指定醒来日和前一日，不用七天均值代替昨天；校验输入日期、范围和零基线。
- 只读短文本增加趋势首末实测值、单位、分段边界、目标日与基线差异及字段计数。周/月均值的摘要按有效日等权，非均值聚合标明按周期计算。未来记录不参与统计，纯未来不报陈旧或 0/0 覆盖率；REST 拒绝未知覆盖类型。
- 先对重叠主睡眠择优，再精简分期。逐组比较实际重叠的区间，避免多年记录全量两两比对；分期损坏、缺项或总长不符时保留时长、分期按未知处理，不改写明细。

### 同步、存储与验证

- 保留仅有热量更新前的步数及距离；传递同步线程的报告时区，修正空段游标、异常游标回看、限频等待和后台失败反馈。加强 SQLite 只读版本检查、并发连接回收、WAL 清理和缓存容量控制。
- CI 覆盖 Linux（Python 3.11/3.12/3.13）、Windows（Python 3.12）与 **macOS（Python 3.12）**，含前端模块检查及从 sdist 重建 wheel 的独立冒烟；实际 stdio 校验闰日晨报和短文本实测值。发布流程按引用串行并调整镜像标签。

- MCP `get_data_coverage` 与 REST `/api/coverage` 可指定闭区间。只传一个日期或起止倒置报错，避免无意查询全库。逐项区分记录数、字段覆盖和同步凭据；不再用一个类型的日期描述全部类型。
- `get_data_coverage` 的结构化结果和短文本报告运行进程的版本及构建提交，便于发现同版本旧进程，不新增 MCP 工具。
- **睡眠同步可靠性修复与只读脱敏诊断入口**（修复了多类可能导致睡眠记录漏同步的问题，不提前宣称真实用户的特定线上故障已完全解决，保留 Issue #9 待报告者升级并运行诊断后复测确认）：
  - 睡眠拉取窗口前后扩展（`-1d / +2d`）并按醒来日过滤，同时隔离范围外坏记录以免跨分片误伤当前同步区间，避免按入睡日索引的跨午夜睡眠或次日补传在单日/补缺同步中漏拉；海外非 UTC 区域（`sg`/`us`/`de`/`i2`/`ru` 等）的样本与运动/体成分拉取同步增加边界扩展，消除凌晨/晚间漏数及误判 0 运动。
  - 睡眠非空记录出现缺失/无效/倒置时间戳时不再静默跳过并伪装成空响应，改为**在同一 SQLite 事务中原子写入**同分片有效记录与持久失败标记（**SQLite 升至 v11**，正式纳入 `sync_failures` 持久表；`gaps_only` 补缺修复与清除失败标记同样单事务提交，杜绝崩溃窗口）。连续同步游标禁止跨越未解决失败区间，同一天既有有效记录又有坏记录时普通补缺与重启后增量同步仍会精确重试；返回可重试 `incomplete` 状态及脱敏分类统计。`v1.0.3`（v10）会拒绝直接打开/写入 v11 数据库，防止降级忽略 `sync_failures` 后跳过缺口；**回退至 `v1.0.3` 必须停服并恢复升级前完整数据库备份**。修复 `sleep_score = 0` 被转为 `None`、`cloud_samples` 吞掉畸形 `zone_offset`、体重缺失元数据及短时运动时长回退问题。
  - 新增严格只读、不改写数据库、离线不触碰凭据库的单项指标诊断入口：`mi-fitness-mcp doctor --diagnose sleep [--days 14] [--offline] [--json]`，明确标注不使用缓存及在线模式仅执行内存会话登录，区分本地已入库但被筛选（仅小睡或默认 `UTC` 时区导致次日偏移）、云端空响应与云端解析跳过，绝不输出 Cookie、`passToken`、账号 ID 或原始记录。
- **全仓一致性、MCP 可信度与启动韧性**：
  - MCP `get_connection_status` 分离本地库可读性、`local_data_through`（UTC 时区规范化的 `last_sync_at`）与云端连接状态；`get_profile` 支持本地读取；`sync_recent` 分别返回本次同步窗口最新记录日（`window_data_through` / `data_through`，无记录时保持 `null`，绝不用历史数据填充）、全库历史最新记录日（`local_data_through`）、同步执行时间（`synced_at`）与云端验证状态（`cloud_verified`）；只读 Agent 启动后立即清除内存密库快照；静默 `httpx`/`httpcore` 信息级日志以防 URL 票据落盘。
  - 补齐 `get_heart_rate_summary`、`summarize_workouts` 及 MCP 摘要的未来日裁剪，保留 `get_personal_insights` 的运动上传宽限期证据并区分 `future_days`；加固 `decode_cursor` 范围校验与 `TTLCache.get_or_set_async` 的 `ignore_env_disable`。
  - 修复活跃 WAL 读快照下 Web/API 启动期 `Database` 清理崩溃（延迟 WAL 截断重试），为已有/升级库补齐 `0o600` 权限收敛，加锁保护本机解锁限流表；优化 Web 睡眠/同步/趋势页的空状态、诊断提示与覆盖分母展示。

## 1.0.3（睡眠分期、可信比较与个人 Agent，2026-12-22）

本版修正睡眠统计、区间比较、同步限频和登录体验，不增加 MCP 工具。由 1.0.2 升级无需再次迁移 SQLite；历史睡眠需按日期重同步。

### 八项修复及回归

1. **日界比较**：延续 1.0.2 的展示与比较分离，新增 7 天持平、30 天翻倍回归，覆盖总量和亮点。展示进度不参与步数涨跌。
2. **运动**：比较分母排除两个补传日，双方按原周期对应位置比较。30 天截至今天对比 27 天。全在宽限期且无记录返回未知；只有已确认部分可为零，报告、总览和简报携带证据。未同步、晚到与上期为零分别处理。
3. **新鲜度**：结束日早于昨天的区间，`stale=false` 且按结束日计算年龄，不表示覆盖完整；近期仍相对今天判断，运动补传期不制造过期警告。
4. **偏离个人基线**：步数下降 40%、睡眠增减 20% 且 ≥45 分钟、静息心率上升 8% 或 5 bpm；可选血氧下降 2 个百分点、压力上升 10 分、体重增减 2%。窗口均值达标并有两天同向达标，或达到 1.5 倍大幅档。旧 `threshold_pct` 只表示睡眠相对阈值。不是医学诊断。
5. **受限同步**：同库同账号成功后才占用 1 小时配额；失败单独冷却 60 秒，避免重试循环。超频或并发请读取 `retry_after_seconds`。升级前的尝试可能仍需等原限额到期。
6. **管理回源**：Docker 优先用 CLI。启用 `MI_FITNESS_ADMIN_VIA_PROXY=1` 的 HTTP 回源还需实际对端在 `MI_FITNESS_ADMIN_PROXY_IPS`（默认仅回环）并由反代覆盖唯一的 `X-Forwarded-Proto: https`。隔离回源端口，保留访问及管理 Key，非回环监听启动时警告。
7. **密钥清理**：清理历史 API Key 和旧 passToken 使用 `secure_delete`，提交时持久标记。WAL 被占用时关闭其他连接后重启，已为 v10 也会重试；不要删除 WAL。旧备份不受影响。
8. **演示**：`MI_FITNESS_DEMO=1` 与 `--demo` 本机直连默认一致；显式 `MI_FITNESS_TRUST_LOOPBACK=0` 或静态 Key 仍生效。真实账号继续默认要求访问 Key。

### 三组细节

- **数据口径**：门槛按可比日数计算，包括今天已醒主睡眠和已称体重；不同窗口见 `comparison.metric_periods`。两期观测天数之比低于 75% 时不报最低血氧变化。静息日值统一为实测均值，区间与趋势按日等权；普通心率仍按样本。压力均值与基线同权。空证据不称设备实测；晨报未记录主睡眠记缺 1 天。
- **Agent**：偏离短文本含幅度和观测天数，个人洞察默认昨天。Agent 的 `get_health_context` 简版把重复单位和覆盖集中到 `evidence`，共同日历计数在 `period`、新鲜度在 `metrics`，子字段继承相同证据，基线只存摘要；`comparison.full_period_metrics` 按原日期和值对比；要旧层次可用 `detail=full`。普通模式不裁剪。
- **健壮性**：超长 Retry-After 立即失败但进入 300 秒冷却，启用缓存后同进程重建客户端也保留。上游要求更久时仍需等足。补充海外 `dc=ak` 返回 409 时的本机密码登录、非 demo 配置和 uvx/pipx 启动方式。

### 睡眠复核与空记录提示

- 未知分期不再折算为浅睡；有未分类时段的短睡眠不再仅因无可画分期就算作小睡。连续分期按秒累计，只有总跨度、云端净时长和清醒时长互相印证时才补足取整差异。相同记录与时段重同步时可纠正旧的错误分期和时长，保留更完整的有效分期。
- 报告、趋势、总览和个人 Agent 按醒来日择优处理高度重叠的主睡眠，保留不同起点的明细。新增 `stage_nights`、`overlap_excluded`，Web 展示实际分期覆盖，睡眠图表使用汇总同源日值。旧记录需按日期重同步；仍为 SQLite v10。
- CLI 区分可请求类型、同步没有可用记录和已有记录未变。空结果不解释为测量值为零。

### Web 界面

- 顶栏区分连接状态，优化主题按钮、移动端横向选项和按压反馈。报告和指标卡调整边框、表头与悬停反馈；柱形图使用渐变和圆角，缺测、心率分区和基线对照提高可读性。
- 统一接入页密钥表单、扫码框、验证通知与按钮布局；同步任务独立成卡。数据页在导出按钮旁显示预览范围和导出提示，睡眠明细按日期、星期和时间对齐。

### 追加复查：长期使用与登录

- **代理兼容扫码**：默认仍严格检查。Web 或管理端可单次显式允许无区域或单一未知区域标记（如 `dc=ak`），以 `region_verified=false` 提示。必须先验证运动健康服务会话与扫码账号一致才能签发 Key；明确冲突、未受信任的地址仍拒绝。无需关闭代理，不自动拉取健康数据。

- **数据库与凭据**：启动和取得 SQLite 写锁后均核对版本，拒绝写入未来版本。有效凭据迁移失败保留原记录，可在 `doctor --offline`、Web 启动警告和管理员密钥页查看待处理数量。吊销时清除遗留令牌，WAL 忙时重试。
- **只读 Agent**：默认六个工具，发现阶段不打开库；查询和缓存观察器只读打开 v10，可看到其他进程的正常同步。缺库、旧库和未来版本提示先检查，不隐式建库或迁移。显式授权的近期同步仍使用可写连接。
- **登录与诊断**：CLI 密码登录验证运动健康会话后再保存默认账号。交互式 CLI 和 Web 尝试打开受信任的小米验证地址，保留原登录会话供本人确认后重新输入一次密码；Web 续接 5 分钟内、同一进程有效。不会代填验证码。扫码区域冲突、未知及代理错误分别提示。缺凭据或连接失败时在线 `doctor` 退出 1；浏览器调试记录及云端错误不再回显票据或上游正文。
- **日期**：跨日及恢复页面时按报表时区刷新相对范围，保留自选日期和登录、同步表单。无效的旧范围回退到最近 30 天。

### 升级

仍为 **SQLite v10**，按需创建 `secret_cleanup` 和 `agent_sync_failures` 辅助表，不改写健康记录。升级前停服务并备份数据库、配置和凭据库；原 1.0.1/v9 仍按下节升级。用 `doctor --offline` 核对版本及构建提交。数据库回退请恢复匹配快照，不要直接降级打开或删除 WAL。

## 1.0.2（已结束日对比、个人 Agent 与 SQLite v10，2026-12-21）

本版汇总自 1.0.1 以来的改动，包括 `082ea32` 已合入但未发包的更新。**真实 Web / REST 的本机访问默认也要密钥，数据库从 v9 升至 v10**。仅用 CLI 或本地 stdio MCP 不需要 Web 密钥。

### 升级到 SQLite v10

1. **停服和备份。** 停止旧版 Web、MCP、同步任务和其他数据库连接。保留一份一致的完整数据库快照（包括尚未合并的 WAL）、配置及对应凭据库；Docker 保留整个 `/data` 卷和原主密钥。旧备份可能含明文，妥善保管。新版 `database backup` 只复制健康表和同步信息，不含 API Key 和凭据，不能替代降级快照。
2. **先检查再打开。** 安装新版本后，使用原配置运行 `mi-fitness-mcp doctor --offline`，查看构建提交、当前与目标数据库版本；不读取账号凭据、不联网、不执行迁移。已发布的 1.0.1 为 v9；源码 `082ea32` 虽标为 1.0.1，但可能已经是 v10。已有 v10 不重复升级。
3. **单进程升级。** 首次正常打开原库自动执行离线迁移，不要求重新登录或全量同步。保留已有健康记录、游标和已签发 Key，重新打开近期日期的同步确认状态，新增 `agent_sync_limits`。旧明文 Key 转为前缀和摘要，提交后尝试截断 WAL。若提示 WAL 被占用，迁移可能已经提交；关闭其他连接并完成 SQLite 检查点，不要删除 WAL 文件。
4. **验收和回退。** 再运行 `doctor --offline` 或检查 `/api/info` 的 `build_commit`、`schema_version` 和 `target_schema_version`，两项库版本应为 10。可运行 `mi-fitness-mcp database check --source <数据库路径>` 验证完整性。降级时停服并恢复对应的升级前数据库、配置及凭据；不要让旧程序直接打开 v10。

### 报告、图表与数据质量

- **今天只参与展示，不制造下降。** 截至今天的 7 日报告，变化率和亮点取两期对应的前 6 个已结束日。此前每天 100 步，今天暂时 1 步：两日展示均值 50，实际比较 100 对 100，变化 0%。单日未结束不报 −99 步。Web、CLI、REST 和 MCP 标明比较区间与数值；`comparison`、`comparison_value`、`comparison_previous_value` 区别于展示值。历史基线不混入本期。
- **覆盖门槛。** 步数和活动要求两期已结束日完整；睡眠、心率、血氧、压力的门槛为每期天数的一半向上取整，最低 3 天、最高 7 天；体重比较期末观测。无已结束日、含未来、证据不足或上期为零时，`change_pct_suppressed` 解释原因。
- **统一日界。** CLI、Web、REST、MCP 按请求固定时间，缓存区分日期和时区。优先 `MI_FITNESS_TIMEZONE`，其次配置项 `timezone`，默认 UTC；Compose 默认 Asia/Shanghai。演示模式不读真实配置。新增 `tzdata`，历史记录保留设备原有日期，不重新分桶。
- **运动热量缺失不算零。** 一次 60 分钟但没有热量读数的运动返回 1 次、60 分钟、`null` kcal。部分有值仅列已知小计与逐次覆盖，缺项不算变化率。保留明确记录的零热量、距离和步数。已确认无运动的日期合计为 0，「最新一笔」不适用；不拿更早的读数补缺。报告和趋势共用同一份运动记录与同步证据快照。
- **静息心率只用实测。** 无静息样本不回退普通心率。趋势默认按日均，可选 `min`；区间均值按样本加权，周/月趋势按有效日加权，均标注口径。一天三次 60、另一天一次 100，分别为 70 和 80 bpm。旧库丢失的测量信息不凭空补回。

### 个人 Agent、晨报与 MCP

- 完整模式 24 个工具；`serve --agent` 默认 6 个只读工具，不加载云令牌、不提供原始运动明细。增加双语选工具指引、参数纠错、示例配置。Agent 拒绝未知字段，可选 `null` 按省略处理。保留结构化结果和短文本证据，旧宿主可设 `MI_FITNESS_MCP_TEXT=json`。普通模式 `query_workouts` 区分筛选无匹配与确认无运动。
- 个人模式 `get_period_report.chart_metric` 的声明和调用均限每期 31 天，普通模式 366 天。长区间省略图表，或改用 `query_metric_series` 按周／月查（最多 104 周／60 月）或 `detail=summary`。
- `staleness_days` 按报表日计算，`data_through` 是最后记录日，不是同步时间；隔夜允许，超过一天、未知或未来标记 `stale`，历史查询也可能触发。跨日自动更新缓存。
- 新增 `get_anomalies`，默认截至昨天 7 天，步数、主睡眠及实测静息心率按有效日等权。至少覆盖本期一半、此前 30 天至少 7 个观测日且均值非零，绝对偏离达到 20% 才列出。仅描述个人基线，不作诊断。
- `brief --morning` 分别比较醒来日的主睡眠和昨日步数、静息心率。网页「给 Agent」可预览并复制所选指标、证据及等长上期或滚动 7 对 7，不自动发送。
- 仅显式 `serve --agent --allow-recent-sync` 增加 `sync_recent`。含今天 1–7 天，默认 3 天；同库同账号每小时一次尝试（含失败）。按需校验账号，成功只返回新增记录天数和数据截止日。

### 同步与访问控制

- 增量同步回看 3 天，留出两个完整日给设备补传。日期 D 要在 D+3 或之后成功重查才可确认无运动，时间流逝本身不算证据。宽限期内可能暂为未知；更晚补传需手动指定范围。429 和带 `Retry-After` 的 503 最长等待 300 秒，超限快速返回恢复时间，无效值走常规重试。
- Web、数据 API、文档与 OpenAPI 默认要求有效 Key。非回环绑定必须配置 `MI_FITNESS_API_KEY`。仅单人、无代理且无静态 Key 的本机可显式设置 `MI_FITNESS_TRUST_LOOPBACK=1`，仍校验来源、Host 和代理标记。CLI `--demo` 默认允许本机直连。
- 登录与密钥管理还需独立的 `MI_FITNESS_ADMIN_KEY`。Docker 默认用 CLI 登录。仅在 TLS 反代且 HTTP 回源端口完全隔离时才可启用 `MI_FITNESS_ADMIN_VIA_PROXY=1`，1.0.2 不替你验证回源隔离。
- 密码登录按每进程实际对端 IP 与账号摘要限制 15 分钟 5 次失败；成功清零，验证挑战不计。扫码交叉核对票据 dc、链接和主机区域，识别 sgp、in；未知或冲突（包括 ak）返回 409，海外出口请检查区域或改用密码登录。
- 发布流程校验包版本、标签、构建提交和安装后的功能；源码包、wheel 和发布镜像保留构建标识。开发树有改动时带 `-dirty`，来源不明时为 `unknown`。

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
