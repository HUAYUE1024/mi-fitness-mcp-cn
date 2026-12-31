"""CLI for Mi Fitness MCP."""

import argparse
import contextlib
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from mi_fitness_mcp import __version__
from mi_fitness_mcp.constants import (
    DATA_TYPES,
    DEVIATION_RULES,
    HEALTH_CONTEXT_METRICS,
    SINGLE_DAY_FACTOR,
)
from mi_fitness_mcp.reporting import (
    bind_reporting_time,
    local_now,
    local_today_str,
    reporting_time,
    timezone_name,
)

PROGRAM_NAME = "mi-fitness-mcp"
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _today() -> str:
    return local_today_str()


def _days_ago(days: int) -> str:
    return (local_now().date() - timedelta(days=days)).isoformat()


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


@contextlib.contextmanager
def _closing_db(service):
    try:
        yield service
    finally:
        if getattr(service, "_cli_owns_db", False):
            close = getattr(getattr(service, "db", None), "close", None)
            if callable(close):
                close()


def _fail(message: str, hint: str | None = None, *, stream=None) -> None:
    out = sys.stdout if stream is None else stream
    print(f"❌ {message}", file=out)
    if hint:
        print(f"   {hint}", file=out)
    sys.exit(1)


# ------------------------------------------------------------------ context


def _open_service(args, *, read_only: bool | None = None):
    """返回分析服务与数据来源说明。--demo 用合成数据，否则读本机库中当前账号的数据。"""
    from mi_fitness_mcp.services.analytics import AnalyticsService

    if getattr(args, "demo", False):
        from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database

        svc = AnalyticsService(demo_database(), DEMO_USER_ID)
        svc._cli_owns_db = True
        return svc, "演示数据"
    from mi_fitness_mcp.auth import load_default_account
    from mi_fitness_mcp.security import WEB_CREDENTIALS, clear_vault_cache
    from mi_fitness_mcp.storage import Database, DatabaseNotReadyError

    non_interactive = not _interactive_terminal()
    marker = WEB_CREDENTIALS.set(True) if non_interactive else None
    try:
        config, user_id, _ = load_default_account(local_only=True)
    finally:
        clear_vault_cache()
        if marker is not None:
            WEB_CREDENTIALS.reset(marker)
    if not user_id:
        _fail("未找到账号凭据", f"先运行 `{PROGRAM_NAME} setup`，或加 --demo 看看演示数据")
    bind_reporting_time(config.timezone)
    db_path = config.database_path.expanduser()
    use_ro = db_path.exists() if read_only is None else read_only
    try:
        db = Database(db_path, read_only=use_ro)
    except DatabaseNotReadyError as exc:
        _fail(str(exc), f"可运行 `{PROGRAM_NAME} doctor --offline` 检查本地库状态")
    svc = AnalyticsService(db, user_id)
    svc._cli_owns_db = True
    return svc, f"账号 {user_id}"


# ------------------------------------------------------------------ setup / doctor / sync


async def _check_adapter_health(adapter) -> tuple[bool, list[str], str | None]:
    try:
        connected = await adapter.connect()
        data_types = adapter.get_available_data_types() if connected else []
        return connected, data_types, getattr(adapter, "region", None)
    finally:
        await adapter.close()


def _interactive_terminal() -> bool:
    return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())


def _open_verification(url: str | None, *, no_browser: bool) -> None:
    """Only the interactive login command may launch an official challenge page."""
    import webbrowser

    from mi_fitness_mcp.security import xiaomi_https_url

    if not url or not _interactive_terminal():
        _fail("需要二次验证，请在本机交互终端登录，或改用扫码。")
    url = xiaomi_https_url(url)
    if not no_browser:
        with contextlib.suppress(OSError, webbrowser.Error):
            if webbrowser.open_new_tab(url):
                print("请在小米官方页面完成二次验证，然后回到此终端。")
                return
    print("请在浏览器打开小米官方页面完成二次验证，完成后回到此终端重新输入密码：")
    print(f"  {url}")


def _setup_with_password(args) -> None:
    import asyncio
    import getpass

    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.auth import ensure_secret_storage_ready
    from mi_fitness_mcp.auth.password_login import PasswordLoginError, login_with_password

    explicit_region = getattr(args, "region", None)
    if explicit_region is not None:
        explicit_region = MiFitnessCloudAdapter.normalize_region(explicit_region)

    try:
        ensure_secret_storage_ready()
    except RuntimeError as exc:
        _fail(str(exc))

    print(f"{PROGRAM_NAME} - 小米账号密码登录\n{'=' * 50}\n")
    print("说明：密码仅直连小米官方接口换取 passToken，不会落盘或记录日志。\n")
    try:
        username = (getattr(args, "username", None) or "").strip() or input("小米账号（手机号 / 邮箱 / 小米 ID）： ").strip()
        if not username:
            _fail("必须提供小米账号")
        region = explicit_region or MiFitnessCloudAdapter.normalize_region(input("区域 [cn]： ").strip() or "cn")
        continuation = None
        for attempt in range(2):
            prompt = "验证后请重新输入密码（回车退出）： " if attempt else "小米账号密码（输入不可见）： "
            password = getpass.getpass(prompt)
            if not password:
                _fail("已取消登录")
            try:
                result = asyncio.run(login_with_password(username, password, continuation=continuation))
            finally:
                del password
            if result.status != "verification_required":
                break
            if attempt:
                _fail("仍需二次验证，已停止重试。请核对手机确认结果或改用扫码。")
            _open_verification(result.verification_url, no_browser=args.no_browser)
            continuation = result.continuation
    except EOFError:
        _fail("输入已中止（未检测到交互式输入）")
    except PasswordLoginError as exc:
        _fail(exc.message)

    if result.status == "captcha_required":
        _fail(result.message or "小米要求图形验证码", f"请运行 `{PROGRAM_NAME} dashboard` 改用扫码登录")

    if not result.user_id or not result.pass_token:
        _fail("小米登录未返回完整凭据，请稍后重试或改用扫码")
    _verify_and_save_login(result.user_id, result.pass_token, region)


def _verify_and_save_login(user_id: str, pass_token: str, region: str) -> None:
    import asyncio

    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.auth import save_default_account

    adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token=pass_token, region=region)
    connected, _, _ = asyncio.run(_check_adapter_health(adapter))
    if not connected or adapter.user_id != user_id or not adapter.pass_token:
        _fail("未验证运动健康服务会话，原登录未替换", adapter.last_error)
    try:
        save_default_account(user_id, adapter.pass_token, region)
    except (RuntimeError, OSError) as exc:
        _fail(f"保存凭据失败：{exc}")
    print(f"✅ 已连接运动健康服务，配置已保存（区域: {region}），未同步健康数据。")


def _setup_with_qr(args) -> None:
    import asyncio

    from mi_fitness_mcp.adapters.mi_fitness_cloud import KNOWN_REGIONS
    from mi_fitness_mcp.auth import ensure_secret_storage_ready
    from mi_fitness_mcp.auth.qr_login import QRLoginError
    from mi_fitness_mcp.security import WEB_CREDENTIALS

    if not _interactive_terminal() or os.getenv("TERM") == "dumb":
        _fail("扫码需要支持 ANSI 的交互终端，不要重定向输入输出。SSH 请使用 ssh -t。")
    region = (args.region or "cn").strip().lower()
    if region not in KNOWN_REGIONS:
        _fail("扫码区域必须是 cn/de/i2/ru/sg/us 之一")
    from mi_fitness_mcp.auth.terminal_qr import scan

    marker = WEB_CREDENTIALS.set(True)
    try:
        try:
            ensure_secret_storage_ready()
        except RuntimeError as exc:
            _fail(str(exc))
        print(f"正在获取二维码（{region}）。在手机「设置 → 小米账号」扫码确认后，将替换本机默认登录，不会同步数据。")
        try:
            user_id, pass_token = asyncio.run(scan(region, allow_unconfirmed_region=getattr(args, "allow_unconfirmed_region", False)))
        except QRLoginError as exc:
            _fail(str(exc))
        _verify_and_save_login(user_id, pass_token, region)
    finally:
        WEB_CREDENTIALS.reset(marker)


def cmd_login(args):
    _setup_with_password(args)


def cmd_setup(args):
    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.auth import save_default_account

    password_login = getattr(args, "username", None) is not None or getattr(args, "password_login", False)
    qr = getattr(args, "qr", False)
    token_login = args.user_id is not None or args.pass_token is not None
    if qr and (password_login or token_login):
        _fail("--qr 不能与账号密码或 passToken 参数混用")
    if password_login and token_login:
        _fail("账号密码参数不能与 --user-id / --pass-token 混用")
    if getattr(args, "allow_unconfirmed_region", False) and not qr:
        _fail("--allow-unconfirmed-region 仅用于 setup --qr")
    if qr:
        return _setup_with_qr(args)
    if password_login:
        return _setup_with_password(args)
    if not token_login and not args.mode and _interactive_terminal():
        print(f"{PROGRAM_NAME} - 配置向导\n1. 终端扫码（推荐，默认 cn，其他区域请用 --region）\n2. 账号密码\n3. 已有 user_id 和 passToken")
        try:
            method = input("登录方式 [1]： ").strip() or "1"
        except EOFError:
            _fail("输入已中止")
        if method == "1":
            return _setup_with_qr(args)
        if method == "2":
            return _setup_with_password(args)
        if method != "3":
            _fail("请选择 1、2 或 3")

    if args.mode in (None, "mi_fitness_cloud") and args.user_id and args.pass_token:
        user_id, pass_token = args.user_id.strip(), args.pass_token.strip()
        region = MiFitnessCloudAdapter.normalize_region(args.region or "cn")
    else:
        print(f"{PROGRAM_NAME} - 配置向导\n{'=' * 50}\n")
        print(f"提示：如需直接用账号密码登录，请运行 `{PROGRAM_NAME} login`\n")
        try:
            user_id = (args.user_id or input("Mi Fitness user_id： ")).strip()
            # getpass 不回显，passToken 不会留在终端滚动缓冲区里
            import getpass

            pass_token = (args.pass_token or getpass.getpass("Mi Fitness passToken（输入不可见）： ")).strip()
            default_region = args.region or "cn"
            raw_region = args.region or input(f"区域 [{default_region}]： ").strip() or default_region
        except EOFError:
            _fail("输入已中止（未检测到交互式输入）")
        region = MiFitnessCloudAdapter.normalize_region(raw_region)
    if not user_id or not pass_token:
        _fail("必须提供 user_id 和 passToken")
    try:
        save_default_account(user_id, pass_token, region)
    except RuntimeError as exc:
        _fail(f"保存凭据失败：{exc}")
    print(f"✅ 配置已保存（User ID: {user_id}，区域: {region}）")
    print(f"   下一步：{PROGRAM_NAME} doctor  验证连通性")


def _run_doctor_diagnose(args) -> None:
    import asyncio

    from mi_fitness_mcp.auth import load_default_account
    from mi_fitness_mcp.config import Config, get_config_path, load_config
    from mi_fitness_mcp.security import clear_vault_cache
    from mi_fitness_mcp.services.diagnostics import diagnose_data_type

    offline = getattr(args, "offline", False)
    demo = getattr(args, "demo", False)
    as_json = getattr(args, "json", False)
    days = getattr(args, "days", None)
    if days is None:
        days = 14
    adapter = None
    db = None
    db_path = None
    user_id = None
    region = "cn"
    tz = "UTC"

    if demo:
        from mi_fitness_mcp.demo import DEMO_USER_ID, demo_database

        db = demo_database()
        user_id = DEMO_USER_ID
        region = "cn"
        tz = Config().timezone
    else:
        config_path = get_config_path()
        if not config_path.exists():
            config = Config(mode="not_configured")
            db_path = config.database_path
            tz = config.timezone
            region = config.region
        elif offline:
            # True offline mode: never touch OS keyring or encrypted secret vault.
            config = load_config(initialize=False)
            db_path = config.database_path
            tz = config.timezone
            region = config.region
        else:
            config, user_id, pass_token = load_default_account()
            clear_vault_cache()
            db_path = config.database_path
            tz = config.timezone
            region = config.region
            if user_id and pass_token and config.region.strip():
                from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter

                adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token=pass_token, region=config.region)
                adapter.http_timeout = config.http_timeout_seconds
                adapter.request_retries = config.request_retries
                adapter.max_pages = config.max_pages

    try:
        with reporting_time(tz):
            report = asyncio.run(
                diagnose_data_type(
                    data_type=args.diagnose,
                    start_date=getattr(args, "start_date", None),
                    end_date=getattr(args, "end_date", None),
                    days=days,
                    db_path=db_path,
                    db=db,
                    user_id=user_id,
                    region=region,
                    adapter=adapter,
                    demo=demo,
                )
            )
    finally:
        if db is not None:
            db.close()

    if as_json:
        _print_json(report)
        return

    rng = report["requested_range"]
    local = report["local"]
    cloud = report["cloud"]
    print(f"{PROGRAM_NAME} {report['version']} - 指标专项诊断（{report['data_type']}）\n{'=' * 50}")
    print(f"构建提交：{report['build_commit']}  数据库版本：v{local['schema_version']}（目标 v{report['target_schema_version']}）")
    print(f"区域：{report['region']}  报表时区：{report['reporting_timezone']}  今日：{report['local_today']}")
    print(f"诊断范围：{rng['start_date']} ~ {rng['end_date']}  结论：{report['diagnosis']}")
    print(f"\n[本地库] 区间记录数：{local['total_records_in_range']}  最后观测日：{local['last_observed_date'] or '—'}  区间已同步天数：{local['synced_days_in_range']}")
    if local.get("sync_cursor"):
        cur = local["sync_cursor"]
        print(f"  同步游标：最后同步 {cur.get('last_sync_at') or '—'}，最后记录日 {cur.get('last_record_date') or '—'}，完成至 {cur.get('completed_through') or '—'}")
    if report["data_type"] == "sleep" and local.get("readable"):
        print(
            f"  睡眠分布：全天有效日 {local.get('total_sleep_days_in_range', 0)} 天，"
            f"主睡眠 {local.get('main_sleep_records_in_range', 0)} 条，"
            f"小睡 {local.get('nap_records_in_range', 0)} 条，"
            f"分类未知 {local.get('unknown_classification_records_in_range', 0)} 条，"
            f"重叠排除 {local.get('overlap_excluded_records', 0)} 条，"
            f"重叠不确定 {local.get('overlap_uncertain_days', 0)} 天"
        )
        tot_min = local.get("overview_total_sleep_minutes")
        tot_suffix = f"（{tot_min} 分钟）" if tot_min is not None else ""
        print(
            f"  总览睡眠：全天 {'有' if local.get('overview_total_sleep_present') else '无'}{tot_suffix}"
            f" · 主睡眠 {'有' if local.get('overview_sleep_last_night_present') else '无'}"
            f" · 统计状态：{local.get('sleep_stat_status', 'unknown')}"
        )
        if local.get("stored_but_filtered"):
            print(f"  已入库但被筛选：{', '.join(local.get('filtered_reasons') or [])}")
    if cloud.get("checked"):
        print(
            f"\n[云端只读探测] 连接：{'已连接' if cloud.get('connected') else '失败'}  "
            f"分页：{cloud.get('pages_fetched', 0)}  上游返回：{cloud.get('upstream_records', 0)}  "
            f"解析成功：{cloud.get('parsed_records', 0)}  跳过失败：{cloud.get('skipped_records', 0)}"
        )
        if cloud.get("reason_counts"):
            reasons = ", ".join(f"{k}={v}" for k, v in cloud["reason_counts"].items())
            print(f"  分类计数：{reasons}")
        if cloud.get("error_code"):
            print(f"  错误类别：{cloud['error_code']}")
    else:
        print("\n[云端只读探测] 已跳过（离线/演示/未配置凭据）")
    if report["hints"]:
        print("\n建议：")
        for hint in report["hints"]:
            print(f"  - {hint}")
    print("\n说明：诊断结果仅含计数、日期、时区与错误类别，不含 Cookie、passToken、账号 ID 或原始记录。")


def _timezone_hint(region: str, zone: str) -> None:
    if region == "cn" and zone == "UTC":
        print("ℹ️  提示：区域为 cn 但报表时区仍为 UTC；北京时间 00:00–08:00 的睡眠/步数可能被判定为未来日期。建议配置 MI_FITNESS_TIMEZONE=Asia/Shanghai 或 config.json 中的 timezone。")


def cmd_doctor(args):
    if getattr(args, "diagnose", None):
        _run_doctor_diagnose(args)
        return
    import asyncio
    import sqlite3

    from mi_fitness_mcp import build_commit
    from mi_fitness_mcp.config import get_config_path, load_config
    from mi_fitness_mcp.storage import SCHEMA_VERSION
    from mi_fitness_mcp.storage.migrations import pending_credential_migrations

    offline = getattr(args, "offline", False)
    print(f"{PROGRAM_NAME} {__version__} - 诊断\n{'=' * 50}\n")
    print(f"构建提交：{build_commit()}  目标数据库版本：v{SCHEMA_VERSION}")
    if not offline:
        from urllib.request import getproxies

        from mi_fitness_mcp.security import ProxyConfigurationError, build_async_http_client

        try:
            asyncio.run(build_async_http_client().aclose())
            if {"https", "all"}.intersection(getproxies()):
                print("检测到系统或环境代理配置，不代表实际路由。扫码区域不符时请核对代理 / VPN 出口。")
            print("✅ HTTP 客户端与代理配置可加载（未测试网络连通性）")
        except ProxyConfigurationError as exc:
            _fail(str(exc))
    config_path = get_config_path()
    print(f"配置文件： {config_path}")
    if not config_path.exists():
        if offline:
            print("数据库版本：未知（未配置）")
            return
        _fail("未找到配置文件", f"请运行： {PROGRAM_NAME} setup")
    try:
        if offline:
            config = load_config(initialize=False)
        else:
            from mi_fitness_mcp.auth import load_default_account

            config, user_id, pass_token = load_default_account()
        with reporting_time(config.timezone):
            tz_label = timezone_name()
            print(f"✅ 配置已加载（模式 {config.mode}，区域 {config.region}，报表时区 {tz_label}）")
            _timezone_hint(config.region, tz_label)
        db_path = config.database_path.expanduser()
        print(f"\n数据库： {db_path}")
        if db_path.exists():
            # Inspect before opening Database: its constructor migrates the file.
            from mi_fitness_mcp.storage.migrations import (
                missing_required_tables,
                missing_table_columns,
            )

            uri = db_path.resolve().as_uri() + "?mode=ro"
            missing_tbls: list[str] = []
            missing_cols: dict[str, list[str]] = {}
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                actual = conn.execute("PRAGMA user_version").fetchone()[0]
                if actual == SCHEMA_VERSION:
                    missing_tbls = missing_required_tables(conn)
                    if not missing_tbls:
                        missing_cols = missing_table_columns(conn)
                if actual <= SCHEMA_VERSION:
                    if any(row[1] == "pass_token" for row in conn.execute("PRAGMA table_info(api_keys)")):
                        pending = pending_credential_migrations(conn)
                        print(f"待迁移凭据：{pending}")
                        if pending:
                            print("旧凭据仍在数据库中。请检查系统凭据库或加密库配置，重启 Web 服务后复查。")
                    if (conn.execute("SELECT 1 FROM sqlite_schema WHERE name='secret_cleanup'").fetchone()
                            and conn.execute("SELECT 1 FROM secret_cleanup LIMIT 1").fetchone()):
                        print("WAL 清理待重试：请关闭其他连接并重启，不要手动删除 WAL。")
            print(f"当前数据库版本：v{actual}")
            if missing_tbls:
                _fail(
                    f"数据库 v{actual} 缺少必要表：{', '.join(missing_tbls)}",
                    "为保护历史数据，程序不会静默重建；请先备份并从完整备份恢复。",
                )
            if missing_cols:
                details = "; ".join(f"{t}({', '.join(c)})" for t, c in sorted(missing_cols.items()))
                _fail(
                    f"数据库 v{actual} 缺少必要列：{details}",
                    "为保护历史数据，程序不会静默重建；请先备份并从完整备份恢复。",
                )
            if actual < SCHEMA_VERSION:
                print("请先停止旧进程并备份，正常打开时将离线升级；本次诊断不执行迁移。")
            elif actual > SCHEMA_VERSION:
                print("数据库比当前程序更新，请使用匹配版本。")
        else:
            print("ℹ️  数据库尚未创建")
        if offline:
            return
        if user_id and pass_token:
            if not config.region.strip():
                _fail("请先配置账号区域，再检查连接。")
            print("✅ 已找到 Mi Fitness 凭据")
            from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter

            adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token=pass_token, region=config.region)
            connected, data_types, _ = asyncio.run(_check_adapter_health(adapter))
            if not connected:
                _fail(f"连接失败：{adapter.last_error or '小米服务不可用'}", "请核对网络和代理，登录过期时请重新登录。")
            print("   连接状态： ✅ 已连接")
            print(f"   可请求的数据类型（不代表所选日期有记录）： {', '.join(data_types)}")
        else:
            from mi_fitness_mcp.auth import load_mi_fitness_token
            from mi_fitness_mcp.security import secret_vault_configured

            if config.mode == "mi_fitness_cloud" and secret_vault_configured():
                try:
                    load_mi_fitness_token(strict=True)
                except Exception as exc:
                    _fail(
                        f"加密凭据库读取失败（{type(exc).__name__}）",
                        "请核对 MI_FITNESS_SECRET_KEY / MI_FITNESS_SECRET_KEY_FILE 主密钥、文件权限与 secrets.enc。",
                    )
            _fail("未找到 Mi Fitness 凭据", f"请运行： {PROGRAM_NAME} login")
    except Exception as e:
        _fail(f"诊断失败：{type(e).__name__}", "请检查配置文件、数据库和凭据库是否可用。")


async def cmd_sync_async(args):
    import asyncio

    from mi_fitness_mcp.adapters.mi_fitness_cloud import MiFitnessCloudAdapter
    from mi_fitness_mcp.auth import load_default_account, persist_default_token_rotation
    from mi_fitness_mcp.services.sync_service import SyncInProgressError, SyncService
    from mi_fitness_mcp.storage import Database

    print(f"{PROGRAM_NAME} - 同步\n{'=' * 50}\n")
    config, user_id, pass_token = await asyncio.to_thread(load_default_account)
    bind_reporting_time(config.timezone)
    if config.mode == "not_configured":
        _fail("服务尚未配置", f"请运行： {PROGRAM_NAME} setup")
    if not user_id or not pass_token:
        _fail("未找到 Mi Fitness 凭据", f"请运行： {PROGRAM_NAME} setup")
    if args.end_date is None:
        print(f"同步截至 {_today()}（报表时区 {timezone_name()}）")
        _timezone_hint(config.region, timezone_name())

    adapter = MiFitnessCloudAdapter(user_id=user_id, pass_token=pass_token, region=config.region)
    adapter.http_timeout = config.http_timeout_seconds
    adapter.request_retries = config.request_retries
    adapter.max_pages = config.max_pages
    adapter.set_token_rotation_handler(
        lambda new_uid, new_token, *, expected_old_token=None: persist_default_token_rotation(
            new_uid, new_token, expected_old_token=expected_old_token
        ) if new_uid == user_id else False
    )
    db = None
    try:
        if not await adapter.connect():
            _fail("无法连接到 Mi Fitness API", adapter.last_error)
        db = Database(config.database_path)
        service = SyncService(
            adapter, db, config.default_lookback_days, config.sync_chunk_days
        )

        def progress(event: dict) -> None:
            mark = "✓" if event.get("status") == "ok" else "✗"
            print(f"   {mark} {event['data_type']:<20} {event['start_date']} ~ {event['end_date']}", flush=True)

        result = await service.sync_many(
            [args.type] if args.type else None,
            args.start_date,
            args.end_date,
            args.full,
            timeout_seconds=config.sync_type_timeout_seconds,
            on_progress=progress if args.verbose else None,
        )
    except SyncInProgressError as exc:
        _fail(str(exc))
    finally:
        await adapter.close()
        if db is not None:
            db.close()
    for item in result["results"]:
        if item["status"] == "ok":
            empty = item["added"] == item["updated"] == item["skipped"] == 0
            note = "（本次范围无可用记录，不代表测量值为 0）" if empty else ""
            print(f"✅ {item['data_type']}: 新增 {item['added']}，更新 {item['updated']}，未变 {item['skipped']}{note}")
        else:
            diag = item.get("diagnostics") or {}
            reasons = diag.get("reason_counts") or {}
            diag_note = ""
            if diag.get("skipped_records"):
                reason_text = ", ".join(f"{k}={v}" for k, v in reasons.items())
                diag_note = f"（上游 {diag.get('upstream_records', 0)} 条，解析 {diag.get('parsed_records', 0)} 条，跳过 {diag.get('skipped_records', 0)} 条：{reason_text}；已保留有效记录且未推进游标）"
            print(f"❌ {item['data_type']}: {item.get('error', item['status'])}{diag_note}")
    title = {"ok": "同步完成", "partial": "部分完成", "incomplete": "同步不完整"}.get(result["status"], "同步失败")
    print(f"\n{title}：新增 {result['records_added']}，更新 {result['records_updated']}（{result['status']}）")
    if result["status"] != "ok":
        sys.exit(2)


def cmd_sync(args):
    import asyncio

    asyncio.run(cmd_sync_async(args))


# ------------------------------------------------------------------ read-only commands


def cmd_status(args):
    """本地库概况：每类数据的记录数与覆盖范围，不联网。"""
    service, source = _open_service(args)
    with _closing_db(service):
        coverage = {c["data_type"]: c for c in service.get_data_coverage()}
    if args.json:
        return _print_json({"source": source, "coverage": list(coverage.values())})
    print(f"{PROGRAM_NAME} {__version__} - 本地数据（{source}）\n{'=' * 50}")
    if not coverage:
        print("本地库还是空的。运行同步，或加 --demo 查看演示数据：")
        print(f"   {PROGRAM_NAME} sync --start-date 2026-01-01")
        return
    print(f"{'类型':<22}{'记录数':>10}  {'有数据天数':>8}  覆盖范围")
    for data_type in DATA_TYPES:
        if c := coverage.get(data_type):
            print(f"{data_type:<22}{c['record_count']:>10}  {c['days_with_data']:>8}  {c['first_date']} ~ {c['last_date']}")
        else:
            print(f"{data_type:<22}{'—':>10}")


def _fmt(value, suffix="", empty="—"):
    return empty if value is None else f"{value:,}{suffix}" if isinstance(value, int) else f"{value}{suffix}"


def cmd_overview(args):
    service, source = _open_service(args)
    with _closing_db(service):
        data = service.get_overview(args.date)
    if args.json:
        return _print_json(data)
    today, night, week = data["today"] or {}, data["sleep_last_night"], data["last_7_days"]
    weight = data["latest_weight"]
    print(f"📅 {data['date']} 健康快照（{source}）\n{'=' * 50}")
    dist_km = round(today["distance_m"] / 1000, 2) if today.get("distance_m") is not None else None
    kcal = round(today["active_kcal"]) if today.get("active_kcal") is not None else None
    print(f"👣 步数      {_fmt(today.get('steps'))}   距离 {_fmt(dist_km, ' km')}   活动消耗 {_fmt(kcal, ' kcal')}")
    sleep_day = data.get("sleep_summary") or {}
    if sleep_day.get("has_sleep"):
        tot = sleep_day["total_sleep_minutes"]
        parts = []
        if sleep_day.get("main_sleep_minutes") is not None:
            parts.append(f"主睡眠 {sleep_day['main_sleep_minutes'] // 60}h{sleep_day['main_sleep_minutes'] % 60:02d}m")
        if sleep_day.get("nap_sleep_minutes"):
            parts.append(f"小睡 {sleep_day['nap_sleep_minutes']}m")
        if sleep_day.get("unknown_sleep_minutes"):
            parts.append(f"未知分类 {sleep_day['unknown_sleep_minutes']}m")
        score = f"  评分 {_fmt(sleep_day.get('main_sleep_score'))}" if sleep_day.get("main_sleep_score") is not None else ""
        detail = f"（{' · '.join(parts)}）" if parts else ""
        print(f"😴 全天睡眠  {tot // 60}h{tot % 60:02d}m{detail}{score}")
    elif night:
        print(f"😴 昨晚睡眠  {night['time_asleep_minutes'] // 60}h{night['time_asleep_minutes'] % 60:02d}m   评分 {_fmt(night.get('sleep_score'))}")
    else:
        print("😴 全天睡眠  —")
    print(f"❤️  心率      静息 {_fmt(data['resting_heart_rate'], ' bpm')}   最近 {_fmt(data['latest_heart_rate'], ' bpm')}")
    print(f"🫁 血氧 {_fmt(data['latest_spo2'], '%')}   🧠 压力 {_fmt(data['latest_stress'])}")
    if weight:
        print(f"⚖️  体重      {weight['weight_kg']} kg   BMI {_fmt(weight['bmi'])}   体脂 {_fmt(weight['body_fat_pct'], '%')}")
    print(f"\n近 7 天：日均 {_fmt(week['avg_steps'])} 步，最佳 {_fmt(week['best_steps'])} 步，步数有效 {week['days_with_data']} 天、缺失 {week['missing_days']} 天，运动 {_fmt(week['workouts'])} 次")
    if note := data["evidence"]["workouts"].get("note"):
        print(note)


def _arrow(change):
    if change is None:
        return ""
    return f"  ({'▲' if change > 0 else '▼' if change < 0 else '＝'}{abs(change)}%)"


def cmd_brief(args):
    """Portable aggregate-only JSON. Do not serialize the account label or the entire context."""
    from mi_fitness_mcp.security import WEB_CREDENTIALS
    from mi_fitness_mcp.storage import DatabaseNotReadyError

    marker = WEB_CREDENTIALS.set(WEB_CREDENTIALS.get() or not _interactive_terminal())
    try:
        service, _ = _open_service(args, read_only=True)
        with _closing_db(service):
            _print_brief(args, service)
    except DatabaseNotReadyError as exc:
        _fail(str(exc))
    finally:
        WEB_CREDENTIALS.reset(marker)


def _brief_coverage(ev: dict) -> dict:
    return {k: v for k, v in ev["coverage"].items()
            if k in ("missing_days", "in_progress_days", "future_days", "complete_days",
                     "denominator_days", "grace_days", "provisional_recorded_days")}


def _print_brief(args, service):
    header = {"schema": "mi-fitness.brief.v1", "source": "demo" if args.demo else "local",
              "generated_at": local_now().isoformat(timespec="seconds"), "timezone": timezone_name()}
    sleep_scope = getattr(args, "sleep_scope", "main") or "main"
    if args.morning:
        from mi_fitness_mcp.storage import validate_date

        if sleep_scope != "main":
            raise ValueError("晨报仅支持主睡眠；全天睡眠请用 brief --days 1 --metrics sleep --sleep-scope total")
        anchor = datetime.fromisoformat(validate_date(args.end_date if args.end_date is not None else _today(), "end_date")).date()
        if anchor.isoformat() > _today():
            raise ValueError("晨报日期不能晚于今天")
        if anchor.toordinal() < 32:
            raise ValueError("晨报需要此前 30 天的日期范围")
        yesterday = (anchor - timedelta(days=1)).isoformat()
        selected = args.metrics or ["sleep", "steps", "heart_rate"]
        if set(selected) - {"sleep", "steps", "heart_rate"}:
            raise ValueError("晨报仅支持 sleep、steps、heart_rate")
        metrics, anomalies = {}, []
        for day, names in ((anchor.isoformat(), ["sleep"]), (yesterday, ["steps", "heart_rate"])):
            groups = [name for name in names if name in selected]
            if not groups:
                continue
            result = service.get_anomalies(end_date=day, days=1, metrics=groups)
            for name, item in result["metrics"].items():
                ev = result["evidence"][name]
                metrics[HEALTH_CONTEXT_METRICS[name][0]] = {
                    **item, "date": day, "baseline_period": result["baseline_period"],
                    **_brief_coverage(ev),
                    **({"sleep_scope": "main"} if name == "sleep" else {}),
                    **{key: ev[key] for key in ("quality", "data_through", "staleness_days", "stale")},
                }
            anomalies.extend({**item, "date": day} for item in result["anomalies"])
        dates = {item["date"] for item in metrics.values()}
        return _print_json({
            **header, "period": {"start_date": min(dates), "end_date": max(dates), "days": len(dates)},
            "metrics": metrics, "morning": {
                "date": anchor.isoformat(), "anomalies": anomalies, "threshold_pct": DEVIATION_RULES["sleep"]["percent"],
                "threshold_pct_scope": "legacy_sleep_only", "single_day_factor": SINGLE_DAY_FACTOR,
            },
        })

    context = service.get_health_context(
        start_date=args.start_date, end_date=args.end_date,
        days=7 if args.start_date is None and args.days is None else args.days,
        metrics=args.metrics or ["steps", "sleep"], compare="none", detail="summary",
        sleep_scope=sleep_scope,
    )
    metrics = {}
    for name, entry in context["metrics"].items():
        statistic = HEALTH_CONTEXT_METRICS[name][0]
        ev = context["evidence"][name]
        extra: dict = {}
        if name == "sleep":
            if "sleep_scope" in ev:
                extra["sleep_scope"] = ev["sleep_scope"]
            stages = "total_stage_days" if sleep_scope == "total" else "stage_nights"
            if stages in ev:
                extra[stages] = ev[stages]
            if sleep_scope == "main" and ev.get("avg_total_sleep_minutes") is not None:
                extra["avg_total_sleep_minutes"] = ev["avg_total_sleep_minutes"]
            elif sleep_scope == "total" and ev.get("avg_main_sleep_minutes") is not None:
                extra["avg_main_sleep_minutes"] = ev["avg_main_sleep_minutes"]
        elif name == "workouts":
            kcal_fc = ev.get("fields", {}).get("workout_kcal", {}).get("field_coverage")
            if isinstance(kcal_fc, dict) and kcal_fc.get("missing_records"):
                extra["workout_kcal_field_coverage"] = kcal_fc
        metrics[statistic] = {
            "value": entry["value"],
            **{k: entry[k] for k in ("aggregation", "weighting", "source")
               if k in entry and name in ("sleep", "workouts", "heart_rate")},
            **_brief_coverage(ev),
            **{k: v for k, v in ev.items() if k == "note"},
            **extra,
            **{k: entry[k] for k in ("unit", "observed_days", "data_through", "quality", "stale", "staleness_days")},
        }
    _print_json({
        **header,
        "period": context["period"], "metrics": metrics,
    })


def cmd_report(args):
    service, source = _open_service(args)
    end = args.end_date or _today()
    span_days = 29 if args.period == "month" else 6
    try:
        start = args.start_date or (
            datetime.strptime(end, "%Y-%m-%d") - timedelta(days=span_days)
        ).date().isoformat()
        with _closing_db(service):
            report = service.get_period_report(start, end)
    except OverflowError as exc:
        raise ValueError("报告日期超出可比较范围") from exc
    if args.json:
        return _print_json(report)
    m, c, sleep = report["metrics"], report["change_pct"], report["sleep"]
    p = report["period"]
    print(f"📊 {p['start_date']} ~ {p['end_date']}（{p['days']} 天，{source}）\n   对比上一期 {report['previous_period']['start_date']} ~ {report['previous_period']['end_date']}\n{'=' * 50}")
    comparison = report.get("comparison")
    if comparison:
        left, right = comparison["period"], comparison["previous_period"]
        print(f"变化仅比较已结束日：{left['start_date']} ~ {left['end_date']} "
              f"vs {right['start_date']} ~ {right['end_date']}")
        for group, pair in comparison.get("metric_periods", {}).items():
            print(f"  {group} 单独比较：{pair['period']['start_date']} ~ {pair['period']['end_date']} "
                  f"vs {pair['previous_period']['start_date']} ~ {pair['previous_period']['end_date']}")
    coverage = report["coverage"]
    current, previous = coverage["current"], coverage["previous"]
    print(f"活动记录：本期 {current['activity_days']}/{p['days']} 天，上期 {previous['activity_days']}/{p['days']} 天")
    print(f"步数记录：本期有效 {current['steps_days']} 天、缺失 {current['steps_missing_days']} 天，上期有效 {previous['steps_days']} 天")
    reason = report["change_pct_suppressed"].get("avg_daily_steps")
    if reason == "no_closed_days":
        print("当天尚未结束，暂不比较。")
    elif reason == "future_days":
        print("区间包含未来日期，暂不比较。")
    elif not coverage["activity_comparable"]:
        print("活动记录未覆盖可比较日期，不显示活动指标的变化百分比。")
    elif not coverage.get("steps_comparable", True):
        print("步数记录未覆盖可比较日期，不显示步数指标的变化百分比。")
    rows = [
        ("总步数", m["total_steps"], "", "total_steps"),
        ("日均步数", m["avg_daily_steps"], "", "avg_daily_steps"),
        ("总距离", m["total_distance_km"], " km", "total_distance_km"),
        ("活动消耗", m["total_active_kcal"], " kcal", "total_active_kcal"),
        ("平均睡眠", m["avg_sleep_minutes"], " 分钟", "avg_sleep_minutes"),
        ("平均心率（按样本）", m["avg_heart_rate"], " bpm", "avg_heart_rate"),
        ("平均静息心率（按有效日）", m["avg_resting_heart_rate"], " bpm", "avg_resting_heart_rate"),
        ("平均血氧", m["avg_spo2"], "%", "avg_spo2"),
        ("平均压力（按有效日）", m["avg_stress"], "", "avg_stress"),
        ("运动次数", m["workout_count"], " 次", "workout_count"),
        ("运动时长", m["workout_minutes"], " 分钟", "workout_minutes"),
        ("运动消耗", m["workout_kcal"], " kcal", "workout_kcal"),
        ("体重变化", m["weight_kg_change"], " kg", None),
    ]
    for label, value, suffix, key in rows:
        change = _arrow(c.get(key))
        if comparison and change:
            change += f"  已结束日 {comparison['metrics'][key]} vs {comparison['previous_metrics'][key]}"
        print(f"{label:<10}{_fmt(value, suffix):>14}{change}")
    if note := report["evidence"]["workout_kcal"].get("note"):
        print(f"运动说明：{note.rstrip('。')}。")
    if sleep.get("nights"):
        print(f"\n😴 主睡眠均值 {_fmt(sleep.get('avg_asleep_minutes'), ' 分钟')} · 全天睡眠均值 {_fmt(sleep.get('avg_total_sleep_minutes'), ' 分钟')}（小睡 {sleep.get('nap_count', 0)} 段，未知 {sleep.get('unknown_count', 0)} 段）")
        print(f"   平均 {sleep['avg_bedtime']} 入睡 / {sleep['avg_wake_time']} 起床，入睡时间波动 ±{sleep['bedtime_variability_minutes']} 分钟，{sleep['short_nights_under_6h']} 晚睡不足 6 小时")
    elif sleep.get("total_sleep_days"):
        print(f"\n😴 全天睡眠均值 {_fmt(sleep.get('avg_total_sleep_minutes'), ' 分钟')}（无主睡眠；小睡 {sleep.get('nap_count', 0)} 段，未知 {sleep.get('unknown_count', 0)} 段）")


def cmd_annual(args):
    import webbrowser

    from mi_fitness_mcp.annual import (
        build_annual_report,
        compact_report_for_mcp,
        export_annual_html,
        format_annual_terminal,
        validate_step_goal,
        validate_year,
    )
    from mi_fitness_mcp.security import WEB_CREDENTIALS, clear_vault_cache
    from mi_fitness_mcp.services.analytics import AnalyticsService
    from mi_fitness_mcp.storage import Database, DatabaseNotReadyError

    target_year = validate_year(args.year)
    step_goal = validate_step_goal(args.step_goal)
    db = None
    marker = WEB_CREDENTIALS.set(WEB_CREDENTIALS.get() or not _interactive_terminal())
    try:
        try:
            if args.demo:
                from mi_fitness_mcp.demo import DEMO_USER_ID, annual_demo_database

                db = annual_demo_database(year=target_year)
                service = AnalyticsService(db, DEMO_USER_ID)
                source = "demo"
            else:
                from mi_fitness_mcp.auth import load_default_account

                config, user_id, _ = load_default_account(local_only=True)
                clear_vault_cache()
                if not user_id:
                    _fail("未找到账号凭据", f"先运行 `{PROGRAM_NAME} setup`，或加 --demo 预览演示年度报告")
                bind_reporting_time(config.timezone)
                db = Database(config.database_path, read_only=True)
                service = AnalyticsService(db, user_id)
                source = "local"

            report = build_annual_report(
                service,
                year=target_year,
                step_goal=step_goal,
                theme=args.theme,
                source=source,
            )
        except DatabaseNotReadyError as exc:
            _fail(str(exc), f"请先运行 `{PROGRAM_NAME} doctor --offline` 检查本地数据库")
    finally:
        WEB_CREDENTIALS.reset(marker)
        clear_vault_cache()
        if db is not None:
            db.close()

    written = None
    opened = False
    if args.output or args.open:
        try:
            written = export_annual_html(report, args.output, theme=args.theme)
        except OSError as exc:
            _fail(f"无法写入年度报告文件：{exc}")
        if args.open:
            try:
                opened = bool(webbrowser.open_new_tab(written.as_uri()))
            except (OSError, webbrowser.Error):
                opened = False

    if args.json:
        out = compact_report_for_mcp(report, detail="full")
        if written is not None:
            out["html_export"] = {
                "filename": written.name,
                "path": str(written),
                "theme": args.theme,
                "bytes": written.stat().st_size,
            }
        return _print_json(out)

    print(format_annual_terminal(report))
    if written is not None:
        print(f"\n离线单文件年度报告已保存 → {written}")
        if args.open and not opened:
            print("提示：当前环境无法自动拉起浏览器，请手动打开上述 HTML 文件。")


def cmd_records(args):
    service, source = _open_service(args)
    with _closing_db(service):
        data = service.get_personal_records(args.step_goal)
    if args.json:
        return _print_json(data)
    print(f"🏆 个人纪录（{source}）\n{'=' * 50}")
    for label, key, fmt in (
        ("单日最多步数", "most_steps_day", lambda r: f"{r['steps']:,} 步（{r['date']}）"),
        ("最长运动", "longest_workout", lambda r: f"{r['duration_minutes']} 分钟 {r['activity_type']}（{r['start_at'][:10]}）"),
        ("最远运动", "farthest_workout", lambda r: f"{r['distance_m'] / 1000:.2f} km {r['activity_type']}（{r['start_at'][:10]}）"),
        ("最耗能运动", "most_calories_workout", lambda r: f"{r['calories_kcal']:.0f} kcal {r['activity_type']}（{r['start_at'][:10]}）"),
        ("最佳睡眠评分", "best_sleep_score", lambda r: f"{r['sleep_score']} 分（{r['start_at'][:10]}）"),
        ("最低静息心率", "lowest_resting_heart_rate", lambda r: f"{r['bpm']} bpm（{r['timestamp'][:10]}）"),
        ("最低体重", "lowest_weight", lambda r: f"{r['weight_kg']} kg（{r['timestamp'][:10]}）"),
    ):
        print(f"{label:<10}{fmt(data[key]) if data[key] else '—'}")
    print(f"\n步数目标 {data['step_goal']:,}：最长连续 {data['longest_goal_streak_days']} 天，当前连续 {data['current_goal_streak_days']} 天")


def cmd_gaps(args):
    service, source = _open_service(args)
    start, end = args.start_date or _days_ago(29), args.end_date or _today()
    with _closing_db(service):
        report = service.find_data_gaps(start, end, args.type or None)
    if args.json:
        return _print_json(report)
    print(f"🕳️  数据缺口 {start} ~ {end}（{source}）\n{'=' * 50}")
    for item in report:
        status = "✅ 完整" if not item["missing_days"] else f"缺 {item['missing_days']}/{item['days_in_range']} 天"
        print(f"{item['data_type']:<22}{status}")
        for gap in item["gaps"][:8]:
            span = gap["start_date"] if gap["days"] == 1 else f"{gap['start_date']} ~ {gap['end_date']}"
            print(f"    · {span}（{gap['days']} 天）")
        if len(item["gaps"]) > 8:
            print(f"    … 另有 {len(item['gaps']) - 8} 段")


def _write_export(chunks, output):
    if not output:
        with contextlib.suppress(AttributeError, ValueError):
            sys.stdout.reconfigure(encoding="utf-8", newline="")
        sys.stdout.writelines(chunks)
        return

    from tempfile import NamedTemporaryFile

    target = Path(output).resolve()
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=target.parent, prefix=".mi-fitness-export-", suffix=".tmp", delete=False,
            mode="w", encoding="utf-8", newline="",
        ) as stream:
            temporary = Path(stream.name)
            stream.writelines(chunks)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def cmd_export(args):
    from mi_fitness_mcp.services.export import (
        EXPORT_SOURCES,
        _to_csv,
        iter_sample_csv,
        iter_sample_json,
    )
    from mi_fitness_mcp.services.query_service import RAW_SAMPLE_COLUMNS

    service, _ = _open_service(args)
    start, end = args.start_date or _days_ago(29), args.end_date or _today()
    with _closing_db(service):
        if columns := RAW_SAMPLE_COLUMNS.get(args.type):
            with service.db.export_rows(
                args.type, service.user_id, start, end, columns, include_count=bool(args.output),
            ) as (count, cursor):
                serialize = iter_sample_csv if args.format == "csv" else iter_sample_json
                _write_export(serialize(cursor, columns), args.output)
        else:
            rows = EXPORT_SOURCES[args.type](service, start, end)
            count = len(rows)
            text = _to_csv(rows) if args.format == "csv" else json.dumps(rows, ensure_ascii=False, indent=2, default=str)
            _write_export((text,), args.output)
    if args.output:
        print(f"✅ 已导出 {count} 条 → {args.output}", file=sys.stderr)


# ------------------------------------------------------------------ servers


def cmd_database(args):
    import sqlite3

    from mi_fitness_mcp.storage.maintenance import maintain

    if (args.action == "check") != (args.output is None):
        raise ValueError("check 不需要 --output；backup 和 restore 必须指定新的 --output 路径")
    try:
        result = maintain(args.source, args.output)
    except (OSError, sqlite3.Error, ValueError) as exc:
        _fail(f"本地数据库操作失败（{type(exc).__name__}）：{exc}")
    _print_json({"action": args.action, **result})


def cmd_serve(args):
    import asyncio

    from mi_fitness_mcp.server import main as server_main

    asyncio.run(server_main(demo=args.demo, agent=args.agent, allow_recent_sync=args.allow_recent_sync))


def _ensure_allowed_hosts_for_bind(host: str) -> None:
    """For non-loopback binds, preserve loopback hosts alongside any specific LAN host."""
    from mi_fitness_mcp.security import public_origin_from_env

    public_origin = public_origin_from_env()
    if public_origin and os.getenv("MI_FITNESS_ADMIN_VIA_PROXY") != "1":
        raise ValueError("MI_FITNESS_PUBLIC_ORIGIN 仅用于已隔离的可信反代，需 MI_FITNESS_ADMIN_VIA_PROXY=1")
    if os.getenv("MI_FITNESS_ADMIN_VIA_PROXY") == "1":
        print("警告：已启用反代管理。可信代理须终止 TLS、保留外部 Host 或配置 MI_FITNESS_PUBLIC_ORIGIN，"
              "覆盖 X-Forwarded-Proto: https，"
              "限制 MI_FITNESS_ADMIN_PROXY_IPS 并禁止公网访问 HTTP 回源端口。", file=sys.stderr)
        if not (os.environ.get("MI_FITNESS_API_KEY", "").strip() and os.environ.get("MI_FITNESS_ADMIN_KEY", "").strip()):
            print("警告：反代模式下请同时配置 MI_FITNESS_API_KEY 和 MI_FITNESS_ADMIN_KEY，否则远程管理/扫码请求会被拒绝。", file=sys.stderr)
    if host in LOOPBACK:
        from mi_fitness_mcp.api._context import local_dashboard_token

        trust = os.getenv("MI_FITNESS_TRUST_LOOPBACK", os.getenv("MI_FITNESS_DEMO", "0"))
        if not local_dashboard_token() and not os.environ.get("MI_FITNESS_API_KEY", "").strip() and trust != "1":
            print("本机 API 默认也要密钥：配置 MI_FITNESS_API_KEY 或使用已签发的 Key。", file=sys.stderr)
        return
    if not os.environ.get("MI_FITNESS_API_KEY", "").strip():
        raise ValueError("非本机监听必须先配置 MI_FITNESS_API_KEY")
    if host not in ("0.0.0.0", "::"):
        os.environ.setdefault("MI_FITNESS_ALLOWED_HOSTS", f"127.0.0.1,localhost,::1,[::1],{host}")


def cmd_api(args):
    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ModuleNotFoundError:
        _fail(
            "缺少 REST API 服务依赖（fastapi / uvicorn）",
            '请安装扩展：pip install "mi-fitness-mcp[web]" 或 "mi-fitness-mcp[all]"',
        )

    if args.demo:
        os.environ["MI_FITNESS_DEMO"] = "1"
    _ensure_allowed_hosts_for_bind(args.host)
    # 关闭访问日志：查询串中的日期等参数不再落入终端/日志
    try:
        uvicorn.run("mi_fitness_mcp.api:app", host=args.host, port=args.port, access_log=False, proxy_headers=False)
    except ModuleNotFoundError as exc:
        if exc.name in ("fastapi", "uvicorn"):
            _fail(
                "缺少 REST API 服务依赖（fastapi / uvicorn）",
                '请安装扩展：pip install "mi-fitness-mcp[web]" 或 "mi-fitness-mcp[all]"',
            )
        raise


def cmd_web(args):
    if args.backend_url and args.backend_url != "http://127.0.0.1:8321":
        print(
            "提示：v0.7.0 起仪表盘已整合进 FastAPI 单进程（默认端口 8321），不再需要反向代理。",
            file=sys.stderr,
        )
    cmd_dashboard(args)


def cmd_dashboard(args):
    """单进程启动 FastAPI（同时提供 Web 仪表盘 + REST API），并按需打开浏览器。"""
    import threading
    import webbrowser

    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ModuleNotFoundError:
        _fail(
            "缺少 Web 仪表盘依赖（fastapi / uvicorn）",
            '请安装扩展：pip install "mi-fitness-mcp[web]" 或 "mi-fitness-mcp[all]"',
        )

    from mi_fitness_mcp.api._context import (
        clear_local_dashboard_session,
        enable_local_dashboard_session,
    )

    if getattr(args, "demo", False):
        os.environ["MI_FITNESS_DEMO"] = "1"
    host = getattr(args, "host", "127.0.0.1")
    is_demo = os.getenv("MI_FITNESS_DEMO") == "1"
    explicit_keys = bool(
        os.environ.get("MI_FITNESS_API_KEY", "").strip()
        or os.environ.get("MI_FITNESS_ADMIN_KEY", "").strip()
    )
    use_session = (
        host in LOOPBACK
        and not is_demo
        and not explicit_keys
        and os.getenv("MI_FITNESS_ADMIN_VIA_PROXY") != "1"
        and os.getenv("MI_FITNESS_DASHBOARD_NO_SESSION") != "1"
    )
    session_token = enable_local_dashboard_session() if use_session else None
    open_browser = not getattr(args, "no_browser", False)
    timer = sock = None
    try:
        _ensure_allowed_hosts_for_bind(host)
        app = "mi_fitness_mcp.api:app"
        options = {"host": host, "port": args.port, "access_log": False, "proxy_headers": False}
        browse_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        if session_token and open_browser:
            # Bind first: never hand a launch secret to another service occupying our port.
            server = uvicorn.Server(uvicorn.Config(app, **options))
            sock = server.config.bind_socket()
            browse_host = sock.getsockname()[0]
        if ":" in browse_host and not browse_host.startswith("["):
            browse_host = f"[{browse_host}]"
        port = sock.getsockname()[1] if sock else args.port
        url = f"http://{browse_host}:{port}/"
        print(f"📊 仪表盘 & API：{url}  （{'演示数据' if is_demo else '本机数据'}，Ctrl+C 退出）", flush=True)
        if session_token and sys.stdout.isatty():
            print(f"🔐 本机解锁口令（仅本次启动有效，请勿转发）：{session_token}", flush=True)
        elif session_token and not open_browser:
            print("未向重定向输出写入口令；请在交互终端启动，或配置访问和管理密钥。", file=sys.stderr)
        if open_browser:
            open_url = f"{url}#unlock={session_token}" if session_token else url
            timer = threading.Timer(1.0, webbrowser.open, args=(open_url,))
            timer.start()
        if sock:
            server.run(sockets=[sock])
        else:
            uvicorn.run(app, **options)
    finally:
        if timer:
            timer.cancel()
        if sock:
            sock.close()
        if session_token:
            clear_local_dashboard_session()


# ------------------------------------------------------------------ parser


def _common(parser: argparse.ArgumentParser, *, dates: bool = True, demo: bool = True) -> None:
    if dates:
        parser.add_argument("--start-date", help="开始日期（YYYY-MM-DD）")
        parser.add_argument("--end-date", help="结束日期（YYYY-MM-DD）")
    if demo:
        parser.add_argument("--demo", action="store_true", help="使用合成演示数据，无需小米账号")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROGRAM_NAME, description="小米运动健康数据：MCP / REST API / 仪表盘 / 命令行")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", help="可用命令")

    serve = sub.add_parser("serve", help="运行 MCP Server（stdio）")
    serve.add_argument("--demo", action="store_true", help="使用合成演示数据，无需小米账号")
    serve.add_argument("--agent", action="store_true", help="仅开放本地只读查询（含短期逐日趋势），不提供同步、账号或原始记录工具")
    serve.add_argument("--allow-recent-sync", action="store_true",
                       help="仅配合 --agent 显式允许最近 1–7 天同步，每账号每小时最多一次")
    serve.set_defaults(func=cmd_serve)

    login = sub.add_parser("login", help="使用小米账号密码登录并保存凭据（密码不落盘）")
    login.add_argument("-u", "--username", help="小米账号（手机号 / 邮箱 / 小米 ID）")
    login.add_argument("--region", help="云端区域（cn/de/i2/ru/sg/us）")
    login.add_argument("--no-browser", action="store_true", help="二次验证时仅在交互终端显示官方链接")
    login.set_defaults(func=cmd_login)

    setup = sub.add_parser("setup", help="配置小米账号（终端扫码、账号密码或已有 passToken）")
    setup.add_argument("--qr", action="store_true", help="在本机交互终端直接扫码登录（默认区域 cn）")
    setup.add_argument("--allow-unconfirmed-region", action="store_true", help="仅 --qr：允许未知票据区域，仍拒绝明确冲突")
    setup.add_argument("--mode", choices=["mi_fitness_cloud"], help="配置模式")
    setup.add_argument("--user-id", help="Mi Fitness user ID")
    setup.add_argument("--pass-token", help="Mi Fitness passToken")
    setup.add_argument("-u", "--username", help="小米账号（使用账号密码登录换取 passToken）")
    setup.add_argument("--password-login", action="store_true", help="使用交互式小米账号密码登录")
    setup.add_argument("--region", help="云端区域（cn/de/i2/ru/sg/us）")
    setup.add_argument("--no-browser", action="store_true", help="密码登录二次验证时不自动打开浏览器")
    setup.set_defaults(func=cmd_setup)

    doctor = sub.add_parser("doctor", help="检查构建、数据库版本、配置、连接与单项数据诊断")
    doctor.add_argument("--offline", action="store_true", help="仅本地诊断，不读取账号凭据或检查云连接")
    doctor.add_argument("--diagnose", choices=list(DATA_TYPES), help="专项诊断指定指标（例如 sleep），只读不写库、不泄露凭据")
    doctor.add_argument("--days", type=int, default=None, help="专项诊断天数（1–90，默认 14）")
    doctor.add_argument("--start-date", help="专项诊断起始日期（YYYY-MM-DD）")
    doctor.add_argument("--end-date", help="专项诊断截止日期（YYYY-MM-DD）")
    doctor.add_argument("--demo", action="store_true", help="使用合成演示数据运行专项诊断")
    doctor.add_argument("--json", action="store_true", help="专项诊断以脱敏 JSON 输出")
    doctor.set_defaults(func=cmd_doctor)

    sync = sub.add_parser("sync", help="从小米云同步数据到本地")
    sync.add_argument("--type", choices=list(DATA_TYPES), help="只同步某一类数据")
    sync.add_argument("--start-date", help="开始日期；省略则从上次断点续传")
    sync.add_argument("--end-date", help="结束日期，默认今天")
    sync.add_argument("--full", action="store_true", help="忽略断点，按默认回溯天数重拉")
    sync.add_argument("-v", "--verbose", action="store_true", help="逐个时间块打印进度")
    sync.set_defaults(func=cmd_sync)

    status = sub.add_parser("status", help="查看本地库的数据量与覆盖范围（不联网）")
    _common(status, dates=False)
    status.set_defaults(func=cmd_status)

    overview = sub.add_parser("overview", help="今天（或指定日）的健康快照")
    overview.add_argument("--date", help="日期，默认今天")
    _common(overview, dates=False)
    overview.set_defaults(func=cmd_overview)

    brief = sub.add_parser("brief", help="为个人 Agent 输出所选指标的区间摘要 JSON，无账号标识和原始记录")
    span = brief.add_mutually_exclusive_group()
    span.add_argument("--morning", action="store_true", help="晨报：醒来日主睡眠、昨日步数和实测静息心率，含 30 天基线")
    span.add_argument("--days", type=int, help="最近 1–365 天，默认 7 天")
    span.add_argument("--start-date", help="起始日期（YYYY-MM-DD，含）")
    brief.add_argument("--end-date", help="截止日期（YYYY-MM-DD），默认今天")
    brief.add_argument("--metrics", nargs="+", choices=list(HEALTH_CONTEXT_METRICS))
    brief.add_argument("--sleep-scope", choices=["main", "total"], default="main",
                       help="睡眠口径：main（主睡眠，默认）或 total（全天总睡眠，含小睡与未知分类）；晨报仅支持 main")
    brief.add_argument("--demo", action="store_true", help="使用合成演示数据")
    brief.set_defaults(func=cmd_brief)

    report = sub.add_parser("report", help="周报/月报，并与上一期对比")
    report.add_argument("--period", choices=["week", "month"], default="week", help="未给日期时的默认跨度")
    _common(report)
    report.set_defaults(func=cmd_report)

    annual = sub.add_parser("annual", help="生成年度健康报告与专属人格（支持终端摘要与单文件离线 HTML）")
    annual.add_argument("--year", type=int, default=None, help="目标年份 YYYY（默认当年或最近有数据的年份）")
    annual.add_argument("--step-goal", type=int, default=8000, help="每日步数目标（默认 8000）")
    annual.add_argument("--theme", choices=["moonlight", "paper"], default="moonlight", help="网页版主题：moonlight（月色液态玻璃）或 paper（晨雾素笺玻璃）")
    annual.add_argument("-o", "--output", help="导出单文件离线 HTML 路径（必须以 .html 结尾）")
    annual.add_argument("--open", action="store_true", help="生成单文件 HTML 并在默认浏览器中打开")
    _common(annual, dates=False)
    annual.set_defaults(func=cmd_annual)

    records = sub.add_parser("records", help="历史个人纪录与步数目标连续天数")
    records.add_argument("--step-goal", type=int, default=8000, help="每日步数目标（默认 8000）")
    _common(records, dates=False)
    records.set_defaults(func=cmd_records)

    gaps = sub.add_parser("gaps", help="找出缺数据的日期（没戴手环 / 没开监测 / 没同步）")
    gaps.add_argument("--type", action="append", choices=list(DATA_TYPES), help="可重复；默认检查常用 5 类")
    _common(gaps)
    gaps.set_defaults(func=cmd_gaps)

    database = sub.add_parser("database", help="离线检查、备份或恢复所有账号的健康表和同步游标，不复制凭据")
    database.add_argument("action", choices=("check", "backup", "restore"))
    database.add_argument("--source", required=True, type=Path, help="只读 SQLite 来源")
    database.add_argument("--output", type=Path, help="新建 SQLite 文件，不覆盖、不自动切换")
    database.set_defaults(func=cmd_database)

    export = sub.add_parser("export", help="导出本地数据为 CSV / JSON")
    export.add_argument("--type", required=True, choices=[*DATA_TYPES, "activity_samples"], help="数据类型")
    export.add_argument("--format", choices=["csv", "json"], default="csv")
    export.add_argument("-o", "--output", help="输出文件，省略则打印到标准输出")
    export.add_argument("--start-date", help="开始日期，默认 30 天前")
    export.add_argument("--end-date", help="结束日期，默认今天")
    export.add_argument("--demo", action="store_true", help="使用合成演示数据")
    export.set_defaults(func=cmd_export, json=False)

    api = sub.add_parser("api", help="启动 REST API 服务（供其他程序调用）")
    api.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    api.add_argument("--port", type=int, default=8321, help="监听端口（默认 8321）")
    api.add_argument("--demo", action="store_true", help="使用合成演示数据")
    api.set_defaults(func=cmd_api)

    for name, help_text in (("web", "启动 Web 仪表盘 + REST API（dashboard 的别名）"), ("webui", "dashboard 的别名")):
        web = sub.add_parser(name, help=help_text)
        web.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
        web.add_argument("--port", type=int, default=8321, help="监听端口（默认 8321）")
        web.add_argument("--demo", action="store_true", help="使用合成演示数据，无需小米账号")
        web.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
        web.add_argument("--backend-url", default=None, help=argparse.SUPPRESS)
        web.add_argument("--debug", action="store_true", help=argparse.SUPPRESS)
        web.set_defaults(func=cmd_web)

    dash = sub.add_parser("dashboard", help="单进程启动 Web 仪表盘 + REST API（端口 8321）并打开浏览器")
    dash.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    dash.add_argument("--port", type=int, default=8321, help="监听端口（默认 8321，API 与仪表盘同端口）")
    dash.add_argument("--demo", action="store_true", help="使用合成演示数据，无需小米账号")
    dash.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    dash.set_defaults(func=cmd_dashboard)
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        args = parser.parse_args(["serve"])  # 兼容旧行为：不带子命令 = 启动 MCP Server
    # Windows 控制台默认 GBK，输出 emoji/中文前先切到 UTF-8 并启用 replace 防崩溃
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        if args.func in (cmd_status, cmd_overview, cmd_brief, cmd_report, cmd_annual, cmd_records, cmd_gaps, cmd_export):
            with reporting_time():
                args.func(args)
        else:
            args.func(args)
    except KeyboardInterrupt:
        sys.exit(130)
    except ValueError as exc:
        err_stream = sys.stderr if args.func in (cmd_serve, cmd_export) else sys.stdout
        _fail(str(exc), stream=err_stream)


if __name__ == "__main__":
    main()
