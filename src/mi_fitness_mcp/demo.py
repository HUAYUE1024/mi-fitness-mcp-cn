"""Synthetic but realistic demo data, written through the real storage layer.

Lets anyone try the dashboard / MCP tools without a Xiaomi account. Deterministic for a given seed.
"""

import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from platformdirs import user_data_dir

from mi_fitness_mcp.reporting import local_now
from mi_fitness_mcp.storage import TABLES, Database

DEMO_USER_ID = "demo"
_COMMON = {"provider": "mi_fitness", "source_type": "cloud_session", "user_id": DEMO_USER_ID}
SPORTS = (
    ("running", 35, 9000, 8.0, 5.8),
    ("walking", 50, 4000, 3.2, 8.0),
    ("cycling", 60, 16000, 9.0, 3.5),
    ("strength_training", 45, None, 5.0, None),
)


def _stress_level(score: int) -> str:
    return "low" if score < 30 else "medium" if score < 60 else "high"


def _add_elapsed(moment: datetime, delta: timedelta) -> datetime:
    """Advance an aware timestamp by true elapsed UTC duration (DST-safe under PEP 495)."""
    return (moment.astimezone(UTC) + delta).astimezone(moment.tzinfo)


def _build_demo_intraday_samples(
    activity_sample_cls,
    *,
    key: str,
    zone: str,
    midnight: datetime,
    steps: int,
    distance_m: float,
    active_kcal: float,
) -> list:
    """Split a demo day's totals across realistic intraday minutes whose sum matches DailyActivity."""
    if steps <= 0 and distance_m <= 0 and active_kcal <= 0:
        return []
    # 8 representative active minutes across morning, midday, afternoon, and evening.
    slots = (
        (8, 12, 0.14), (8, 35, 0.12),
        (12, 18, 0.14), (12, 42, 0.08),
        (15, 20, 0.10),
        (18, 15, 0.18), (18, 40, 0.14),
        (20, 10, 0.10),
    )
    out = []
    rem_steps = steps
    rem_dist = distance_m
    rem_kcal = active_kcal
    for idx, (hr, mn, weight) in enumerate(slots):
        last = idx == len(slots) - 1
        s_val = rem_steps if last else int(round(steps * weight))
        d_val = round(rem_dist, 1) if last else round(distance_m * weight, 1)
        k_val = round(rem_kcal, 1) if last else round(active_kcal * weight, 1)
        rem_steps -= s_val
        rem_dist = max(0.0, rem_dist - d_val)
        rem_kcal = max(0.0, rem_kcal - k_val)
        ts = _add_elapsed(midnight, timedelta(hours=hr, minutes=mn))
        b_min = 0 if ts.minute < 30 else 30
        b_start = ts.replace(minute=b_min, second=0, microsecond=0).isoformat()
        raw_epoch = int(ts.timestamp())
        out.append(
            activity_sample_cls(
                id=f"demo_act_min_{raw_epoch}",
                timezone=zone,
                collected_at=ts,
                date=key,
                timestamp=ts,
                bucket_start=b_start,
                sid="demo_band",
                steps=max(0, s_val),
                distance_m=max(0.0, d_val),
                active_kcal=max(0.0, k_val),
                calories_source="calories",
                **_COMMON,
            )
        )
    return out


def generate_demo_data(
    db: Database, days: int = 90, seed: int = 42, end: date | None = None
) -> dict[str, dict[str, int]]:
    """写入 `days` 天的演示数据，返回每类数据的写入统计。"""
    from mi_fitness_mcp.models import (
        AbnormalHeartBeatEvent,
        ActivitySample,
        BodyMeasurement,
        DailyActivity,
        HeartRateSample,
        SleepSession,
        SleepStage,
        SpO2Sample,
        StressSample,
        Workout,
    )

    rng = random.Random(seed)
    explicit_end = end is not None
    now_local = local_now()
    zone = str(now_local.tzinfo)
    end = end or now_local.date()
    batches: dict[str, list] = {t: [] for t in (
        "daily_activity", "activity_samples", "heart_rate", "body_measurements", "sleep",
        "workouts", "spo2", "stress", "abnormal_heart_beat",
    )}
    weight = 74.0 + rng.uniform(-2, 2)

    for offset in range(days - 1, -1, -1):
        day = end - timedelta(days=offset)
        key = day.isoformat()
        weekend = day.weekday() >= 5
        midnight = datetime(day.year, day.month, day.day, tzinfo=now_local.tzinfo)
        # 周末更爱睡懒觉，周中步数多；偶尔整天没戴手环以体现数据缺口
        worn = rng.random() > 0.04

        steps = int(rng.gauss(6200 if weekend else 8300, 2100)) if worn else 0
        steps = max(0, steps)
        if worn:
            dist_val = round(steps * 0.68, 1)
            kcal_val = max(0.0, round(steps * 0.042 + rng.uniform(-20, 20), 1))
            batches["daily_activity"].append(
                DailyActivity(
                    id=f"demo_activity_{key}", timezone=zone, collected_at=midnight + timedelta(hours=23),
                    date=key, steps=steps, distance_m=dist_val,
                    active_kcal=kcal_val, **_COMMON,
                )
            )
            batches["activity_samples"].extend(
                _build_demo_intraday_samples(
                    ActivitySample,
                    key=key,
                    zone=zone,
                    midnight=midnight,
                    steps=steps,
                    distance_m=dist_val,
                    active_kcal=kcal_val,
                )
            )

        bed = midnight + timedelta(hours=23 + (1 if weekend else 0), minutes=rng.randint(-40, 50))
        asleep = max(120, int(rng.gauss(465 if weekend else 420, 40)))
        awake = rng.randint(12, 38)
        wake = _add_elapsed(bed, timedelta(minutes=asleep + awake))
        deep, rem = int(asleep * rng.uniform(0.15, 0.22)), int(asleep * rng.uniform(0.18, 0.25))
        if worn and (explicit_end or wake <= now_local):
            batches["sleep"].append(
                SleepSession(
                    id=f"demo_sleep_{key}", timezone=zone, collected_at=wake, sleep_id=f"demo_{key}",
                    start_at=bed, end_at=wake, duration_minutes=asleep + awake,
                    time_asleep_minutes=asleep, time_awake_minutes=awake,
                    sleep_score=max(40, min(98, int(60 + asleep / 12 + rng.gauss(0, 5)))),
                    stages=[SleepStage(stage="deep", minutes=deep), SleepStage(stage="rem", minutes=rem),
                            SleepStage(stage="light", minutes=asleep - deep - rem),
                            SleepStage(stage="awake", minutes=awake)], **_COMMON,
                )
            )

        if worn:
            batches["heart_rate"].append(
                HeartRateSample(
                    id=f"demo_rhr_{key}", timezone=zone, collected_at=midnight, timestamp=midnight + timedelta(hours=6),
                    bpm=max(40, int(rng.gauss(58, 2))), sample_type="resting", **_COMMON,
                )
            )
            # 每 10 分钟一个被动心率样本：夜里低、白天随活动起伏
            for minute in range(0, 24 * 60, 10):
                hour = minute / 60
                base = 54 if hour < 6.5 else 70 + 8 * (1 if 9 <= hour <= 20 else 0)
                batches["heart_rate"].append(
                    HeartRateSample(
                        id=f"demo_hr_{key}_{minute}", timezone=zone, collected_at=midnight,
                        timestamp=midnight + timedelta(minutes=minute),
                        bpm=max(45, int(rng.gauss(base, 6))), sample_type="passive", **_COMMON,
                    )
                )
            for hour in range(0, 24, 2):
                ts = midnight + timedelta(hours=hour, minutes=rng.randint(0, 59))
                batches["spo2"].append(
                    SpO2Sample(id=f"demo_spo2_{key}_{hour}", timezone=zone, collected_at=ts, timestamp=ts,
                               spo2_pct=min(100, max(90, int(rng.gauss(97, 1.2)))), **_COMMON)
                )
            for hour in range(8, 22, 3):
                ts = midnight + timedelta(hours=hour, minutes=rng.randint(0, 59))
                score = max(5, min(95, int(rng.gauss(52 if not weekend else 35, 14))))
                batches["stress"].append(
                    StressSample(id=f"demo_stress_{key}_{hour}", timezone=zone, collected_at=ts, timestamp=ts,
                                 stress_score=score, level=_stress_level(score), **_COMMON)
                )

        if worn and rng.random() < 0.5:
            sport, minutes, dist, bpm, pace = rng.choice(SPORTS)
            start = midnight + timedelta(hours=rng.choice((7, 18, 19)), minutes=rng.randint(0, 40))
            duration = int(minutes * rng.uniform(0.7, 1.3))
            distance = round(dist * duration / minutes, 1) if dist else None
            avg_hr = max(60, int(rng.gauss(138, 8)))
            max_hr = max(avg_hr + 10, int(rng.gauss(168, 6)))
            batches["workouts"].append(
                Workout(
                    id=f"demo_workout_{key}", timezone=zone, collected_at=start, workout_id=f"demo_w_{key}",
                    activity_type=sport, start_at=start, end_at=_add_elapsed(start, timedelta(minutes=duration)),
                    duration_minutes=duration, distance_m=distance,
                    calories_kcal=round(duration * bpm * rng.uniform(0.9, 1.1), 1),
                    avg_heart_rate_bpm=avg_hr, max_heart_rate_bpm=max_hr,
                    avg_pace_sec_per_km=round(pace * 60 * rng.uniform(0.95, 1.05), 1) if pace else None,
                    total_steps=int(distance / 0.75) if distance and sport != "cycling" else None, **_COMMON,
                )
            )

        if day.weekday() in (0, 3):  # 每周两次称重，体重缓慢下降 + 噪声
            weight = max(45.0, min(110.0, weight + rng.uniform(-0.25, 0.1)))
            ts = midnight + timedelta(hours=7, minutes=rng.randint(0, 30))
            body_fat = max(5.0, min(50.0, round(21.5 + (weight - 74) * 0.6 + rng.uniform(-0.3, 0.3), 1)))
            batches["body_measurements"].append(
                BodyMeasurement(
                    id=f"demo_weight_{key}", timezone=zone, collected_at=ts, timestamp=ts,
                    weight_kg=round(weight, 2), bmi=round(weight / 1.76**2, 1),
                    body_fat_pct=body_fat,
                    muscle_mass_kg=round(55 + rng.uniform(-0.4, 0.4), 1), water_pct=round(56 + rng.uniform(-0.5, 0.5), 1),
                    **_COMMON,
                )
            )

        if worn and rng.random() < 0.03:
            ts = midnight + timedelta(hours=rng.randint(10, 20), minutes=rng.randint(0, 59))
            batches["abnormal_heart_beat"].append(
                AbnormalHeartBeatEvent(id=f"demo_abn_{key}", timezone=zone, collected_at=ts, event_id=f"demo_a_{key}",
                                       start_at=ts, end_at=_add_elapsed(ts, timedelta(seconds=45)), duration_seconds=45, **_COMMON)
            )

    window_start = (end - timedelta(days=max(1, days) - 1)).isoformat()
    window_end = end.isoformat()
    stats = {}
    for data_type, rows in batches.items():
        attr = TABLES[data_type].cursor_attr
        latest = max(getattr(r, attr) for r in rows) if rows else None
        stats[data_type] = db.upsert_with_cursor(
            data_type, rows, DEMO_USER_ID, latest, completed=(window_start, window_end)
        )
    return stats


def generate_annual_demo_data(
    db: Database, year: int | None = None, seed: int = 1024
) -> dict[str, dict[str, int]]:
    """写入一整年（年初至今日或年末）的合成演示数据，用于预览年度健康报告。"""
    import math

    from mi_fitness_mcp.models import (
        AbnormalHeartBeatEvent,
        ActivitySample,
        BodyMeasurement,
        DailyActivity,
        HeartRateSample,
        SleepSession,
        SleepStage,
        SpO2Sample,
        StressSample,
        Workout,
    )

    now_local = local_now()
    zone = str(now_local.tzinfo)
    target_year = year if year is not None else now_local.year
    start_day = date(target_year, 1, 1)
    end_day = min(date(target_year, 12, 31), now_local.date())
    if start_day > end_day:
        return {}
    total_days = (end_day - start_day).days + 1
    rng = random.Random(seed + target_year)

    batches: dict[str, list] = {
        t: []
        for t in (
            "daily_activity",
            "activity_samples",
            "heart_rate",
            "body_measurements",
            "sleep",
            "workouts",
            "spo2",
            "stress",
            "abnormal_heart_beat",
        )
    }
    weight = 71.8 + rng.uniform(-1.5, 1.5)
    annual_sports = (
        ("running", 40, 7200, 9.2, 5.5),
        ("walking", 48, 3900, 3.4, 8.2),
        ("cycling", 62, 17500, 9.5, 3.3),
        ("hiking", 95, 9200, 6.2, 10.2),
        ("strength_training", 45, None, 5.2, None),
    )

    for idx in range(total_days):
        day = start_day + timedelta(days=idx)
        key = day.isoformat()
        weekend = day.weekday() >= 5
        midnight = datetime(day.year, day.month, day.day, tzinfo=now_local.tzinfo)
        # 四季步履起伏：春秋轻快，盛夏略缓，偶尔 5% 留白体现真实未佩戴日
        season_wave = math.sin((day.month - 2) * math.pi / 6.0)
        worn = rng.random() > 0.05

        if worn:
            base_steps = (7200 if weekend else 8800) + int(season_wave * 1100)
            # 安排若干难忘远行日
            if day.month in (4, 10) and day.day == 18:
                steps = rng.randint(18500, 22400)
            else:
                steps = max(900, int(rng.gauss(base_steps, 2200)))
            dist_val = round(steps * 0.71, 1)
            kcal_val = max(0.0, round(steps * 0.043 + rng.uniform(-18, 18), 1))
            batches["daily_activity"].append(
                DailyActivity(
                    id=f"demo_ann_act_{key}",
                    timezone=zone,
                    collected_at=midnight + timedelta(hours=23),
                    date=key,
                    steps=steps,
                    distance_m=dist_val,
                    active_kcal=kcal_val,
                    **_COMMON,
                )
            )
            batches["activity_samples"].extend(
                _build_demo_intraday_samples(
                    ActivitySample,
                    key=key,
                    zone=zone,
                    midnight=midnight,
                    steps=steps,
                    distance_m=dist_val,
                    active_kcal=kcal_val,
                )
            )

        # 睡眠：前夜入睡 -> 次日（day）醒来，确保跨零点与醒来日归属自然真实（按 UTC 真实耗时推进以兼容夏令时）
        if worn:
            prev_day = day - timedelta(days=1)
            prev_mid = datetime(prev_day.year, prev_day.month, prev_day.day, tzinfo=now_local.tzinfo)
            late_night = rng.random() < (0.34 if weekend else 0.24)
            if day.month == 8 and day.day == 19:
                bed = midnight + timedelta(hours=2, minutes=47)
            elif late_night:
                bed = midnight + timedelta(minutes=rng.randint(5, 115))
            else:
                bed = prev_mid + timedelta(hours=23, minutes=rng.randint(-35, 55))
            asleep = max(210, int(rng.gauss(455 if weekend else 418, 42)))
            awake = rng.randint(10, 34)
            wake = _add_elapsed(bed, timedelta(minutes=asleep + awake))
            if wake.date() == day and (day < now_local.date() or wake <= now_local):
                deep = int(asleep * rng.uniform(0.16, 0.23))
                rem = int(asleep * rng.uniform(0.18, 0.25))
                batches["sleep"].append(
                    SleepSession(
                        id=f"demo_ann_slp_{key}",
                        timezone=zone,
                        collected_at=wake,
                        sleep_id=f"demo_ann_{key}",
                        start_at=bed,
                        end_at=wake,
                        duration_minutes=asleep + awake,
                        time_asleep_minutes=asleep,
                        time_awake_minutes=awake,
                        sleep_score=max(52, min(98, int(62 + asleep / 12 + rng.gauss(0, 4.5)))),
                        stages=[
                            SleepStage(stage="deep", minutes=deep),
                            SleepStage(stage="rem", minutes=rem),
                            SleepStage(stage="light", minutes=asleep - deep - rem),
                            SleepStage(stage="awake", minutes=awake),
                        ],
                        **_COMMON,
                    )
                )
            if rng.random() < 0.09:
                nap_start = midnight + timedelta(hours=13, minutes=rng.randint(0, 45))
                nap_len = rng.randint(20, 45)
                nap_end = _add_elapsed(nap_start, timedelta(minutes=nap_len))
                if day < now_local.date() or nap_end <= now_local:
                    batches["sleep"].append(
                        SleepSession(
                            id=f"demo_ann_nap_{key}",
                            timezone=zone,
                            collected_at=nap_end,
                            sleep_id=f"demo_ann_nap_{key}",
                            start_at=nap_start,
                            end_at=nap_end,
                            duration_minutes=nap_len,
                            time_asleep_minutes=nap_len,
                            time_awake_minutes=0,
                            is_nap=True,
                            **_COMMON,
                        )
                    )

        if worn:
            rhr_bpm = max(44, int(rng.gauss(58 - season_wave * 1.2, 2.2)))
            batches["heart_rate"].append(
                HeartRateSample(
                    id=f"demo_ann_rhr_{key}",
                    timezone=zone,
                    collected_at=midnight,
                    timestamp=midnight + timedelta(hours=6, minutes=15),
                    bpm=rhr_bpm,
                    sample_type="resting",
                    **_COMMON,
                )
            )
            for hour in range(0, 24, 1):
                base = 55 if hour < 6 else 72 + (8 if 9 <= hour <= 20 else 0)
                batches["heart_rate"].append(
                    HeartRateSample(
                        id=f"demo_ann_hr_{key}_{hour}",
                        timezone=zone,
                        collected_at=midnight,
                        timestamp=midnight + timedelta(hours=hour, minutes=10),
                        bpm=max(46, int(rng.gauss(base, 7))),
                        sample_type="passive",
                        **_COMMON,
                    )
                )
            for hour in range(2, 24, 4):
                ts = midnight + timedelta(hours=hour, minutes=rng.randint(0, 40))
                batches["spo2"].append(
                    SpO2Sample(
                        id=f"demo_ann_spo2_{key}_{hour}",
                        timezone=zone,
                        collected_at=ts,
                        timestamp=ts,
                        spo2_pct=min(100, max(92, int(rng.gauss(97.3, 1.1)))),
                        **_COMMON,
                    )
                )
            for hour in range(9, 22, 4):
                ts = midnight + timedelta(hours=hour, minutes=rng.randint(0, 40))
                score = max(8, min(92, int(rng.gauss(34 if weekend else 49, 13))))
                batches["stress"].append(
                    StressSample(
                        id=f"demo_ann_str_{key}_{hour}",
                        timezone=zone,
                        collected_at=ts,
                        timestamp=ts,
                        stress_score=score,
                        level=_stress_level(score),
                        **_COMMON,
                    )
                )

        if worn and rng.random() < (0.34 if weekend else 0.24):
            sport, minutes, dist, kcal_rate, pace = rng.choice(annual_sports)
            hour_choice = rng.choice((7, 18, 19, 20))
            start_ts = midnight + timedelta(hours=hour_choice, minutes=rng.randint(0, 35))
            duration = max(18, int(minutes * rng.uniform(0.72, 1.38)))
            distance = round(dist * duration / minutes, 1) if dist else None
            avg_hr = max(92, int(rng.gauss(142, 9)))
            max_hr = max(avg_hr + 12, int(rng.gauss(172, 7)))
            batches["workouts"].append(
                Workout(
                    id=f"demo_ann_wk_{key}",
                    timezone=zone,
                    collected_at=start_ts,
                    workout_id=f"demo_ann_w_{key}",
                    activity_type=sport,
                    start_at=start_ts,
                    end_at=_add_elapsed(start_ts, timedelta(minutes=duration)),
                    duration_minutes=duration,
                    distance_m=distance,
                    calories_kcal=round(duration * kcal_rate * rng.uniform(0.9, 1.12), 1),
                    avg_heart_rate_bpm=avg_hr,
                    max_heart_rate_bpm=max_hr,
                    avg_pace_sec_per_km=round(pace * 60 * rng.uniform(0.94, 1.06), 1) if pace else None,
                    total_steps=int(distance / 0.76) if distance and sport != "cycling" else None,
                    **_COMMON,
                )
            )

        if day.day in (3, 12, 22):
            weight = max(48.0, min(98.0, weight + rng.uniform(-0.28, 0.16)))
            ts = midnight + timedelta(hours=7, minutes=rng.randint(0, 30))
            body_fat = max(8.0, min(42.0, round(20.8 + (weight - 71.8) * 0.55 + rng.uniform(-0.25, 0.25), 1)))
            batches["body_measurements"].append(
                BodyMeasurement(
                    id=f"demo_ann_wt_{key}",
                    timezone=zone,
                    collected_at=ts,
                    timestamp=ts,
                    weight_kg=round(weight, 2),
                    bmi=round(weight / 1.75**2, 1),
                    body_fat_pct=body_fat,
                    muscle_mass_kg=round(54.8 + rng.uniform(-0.3, 0.3), 1),
                    water_pct=round(56.5 + rng.uniform(-0.4, 0.4), 1),
                    **_COMMON,
                )
            )

        if worn and rng.random() < 0.008:
            ts = midnight + timedelta(hours=rng.randint(10, 21), minutes=rng.randint(0, 50))
            batches["abnormal_heart_beat"].append(
                AbnormalHeartBeatEvent(
                    id=f"demo_ann_abn_{key}",
                    timezone=zone,
                    collected_at=ts,
                    event_id=f"demo_ann_a_{key}",
                    start_at=ts,
                    end_at=_add_elapsed(ts, timedelta(seconds=38)),
                    duration_seconds=38,
                    **_COMMON,
                )
            )

    window_start = start_day.isoformat()
    window_end = end_day.isoformat()
    stats = {}
    for data_type, rows in batches.items():
        attr = TABLES[data_type].cursor_attr
        latest = max(getattr(r, attr) for r in rows) if rows else None
        stats[data_type] = db.upsert_with_cursor(
            data_type, rows, DEMO_USER_ID, latest, completed=(window_start, window_end)
        )
    return stats


def annual_demo_database(year: int | None = None, path: Path | str | None = None) -> Database:
    """打开（并按需生成）整年度演示数据库，专供年度报告离线预览。"""
    target_year = year if year is not None else local_now().year
    db_path = Path(path) if path is not None else Path(user_data_dir("mi-fitness-mcp")) / f"demo_annual_{target_year}.db"
    db = Database(db_path)
    start_str = f"{target_year}-01-01"
    end_str = min(date(target_year, 12, 31), local_now().date()).isoformat()
    if start_str > end_str:
        return db
    # A row-count threshold can reuse a stale snapshot for months. Check the generated window instead.
    state = db.get_sync_state(DEMO_USER_ID, "daily_activity")
    if state and (state.get("completed_through") or "") >= end_str:
        return db
    generate_annual_demo_data(db, year=target_year)
    return db


def demo_database(path: Path | str | None = None, days: int = 90) -> Database:
    """打开（并按需刷新到今天）演示数据库；当日已就绪时直接复用，跳过全量重建。"""
    db = Database(path or Path(user_data_dir("mi-fitness-mcp")) / "demo.db")
    today = local_now().date()
    today_str = today.isoformat()
    state = db.get_sync_state(DEMO_USER_ID, "daily_activity")
    last_ts = state.get("last_record_timestamp") if state else None
    if last_ts and last_ts[:10] >= today_str:
        window_start = (today - timedelta(days=max(1, days) - 1)).isoformat()
        if db.count("daily_activity", DEMO_USER_ID, window_start, today_str) >= max(
            1, int(days * 0.7)
        ):
            return db
    generate_demo_data(db, days=days)
    return db
