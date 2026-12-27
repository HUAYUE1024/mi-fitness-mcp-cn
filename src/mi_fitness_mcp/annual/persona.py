"""Real-data-driven Annual Health Persona derivation engine.

Every persona is transparently deduced from observed metrics (never random, never fabricated),
with explicit Chinese evidence bullets and graceful fallback for sparse or empty datasets.
"""

from __future__ import annotations

from typing import Any

from .models import PersonaArchetype

PERSONA_ARCHETYPES: dict[str, PersonaArchetype] = {
    "midnight_stargazer": PersonaArchetype(
        id="midnight_stargazer",
        title="守夜观星人",
        english_title="The Nocturnal Chronicler",
        subtitle="在城市熄灯之后，替自己留着一段安静的余白",
        poem=("万籁俱寂的时分，你仍与微光为伴，", "把白日未及安放的思绪，折叠进深夜的星河。"),
        emblem="crescent",
        accent_hex="#9aa8ff",
        secondary_hex="#e8c589",
    ),
    "dawn_walker": PersonaArchetype(
        id="dawn_walker",
        title="逐晨行者",
        english_title="The Dawn Walker",
        subtitle="习惯在微光里启程，把一年走成匀净的节拍",
        poem=("风还带着清晨的微凉，你已先于喧嚣醒来，", "日复一日的克制与守时，悄悄把寻常日子酿成了清朗。"),
        emblem="sunrise",
        accent_hex="#f0a968",
        secondary_hex="#7fd4cb",
    ),
    "wind_chaser": PersonaArchetype(
        id="wind_chaser",
        title="踏风远行者",
        english_title="The Wind Chaser",
        subtitle="用一次次心跳的起伏，丈量四季的风与远方",
        poem=("汗水落进风里，脉搏在胸腔里敲出澄澈的回响，", "每一次出发不为赢过谁，只为听见身体舒展的声音。"),
        emblem="wind",
        accent_hex="#ff8652",
        secondary_hex="#f2cf7e",
    ),
    "earth_measurer": PersonaArchetype(
        id="earth_measurer",
        title="丈量大地的人",
        english_title="The Quiet Wayfarer",
        subtitle="不急于奔跑，却一步一印，把街巷走成了版图",
        poem=("没有声张的誓言，只有落在地面的千万次轻响，", "那些独自穿过的长街与林荫，早已汇成你脚下的辽阔。"),
        emblem="compass",
        accent_hex="#68cfa0",
        secondary_hex="#e8be74",
    ),
    "deep_tide_sleeper": PersonaArchetype(
        id="deep_tide_sleeper",
        title="深海好眠家",
        english_title="The Deep Tide Sleeper",
        subtitle="懂得在夜色深处松开白日的弦，让醒来轻盈如初",
        poem=("夜潮涌来时，你从容交付整日的疲惫，", "在足够深沉的梦境里，把明天的气力一点点蓄满。"),
        emblem="tide",
        accent_hex="#b09eff",
        secondary_hex="#76d8d4",
    ),
    "calm_water_keeper": PersonaArchetype(
        id="calm_water_keeper",
        title="静水守心人",
        english_title="The Still-Water Keeper",
        subtitle="外界喧嚣流转，你的脉搏却始终像微风拂过的深潭",
        poem=("尘世起伏如潮，你自有松弛笃定的呼吸与节律，", "不疾不徐，是将身体照顾得最温柔的一种长情。"),
        emblem="ripple",
        accent_hex="#5fd0dc",
        secondary_hex="#9ab8ff",
    ),
    "season_traveler": PersonaArchetype(
        id="season_traveler",
        title="四季律动者",
        english_title="The Seasonal Rhythm",
        subtitle="有张有弛，顺时而动，与身体温和相伴的一年",
        poem=("忙时步履生风，倦时亦懂停驻留白，", "你没有苛求完美的曲线，却走出了一份最真实的自在。"),
        emblem="seasons",
        accent_hex="#e8a87c",
        secondary_hex="#b2a4ff",
    ),
    "quiet_seed": PersonaArchetype(
        id="quiet_seed",
        title="初光记录者",
        english_title="The First-Light Archivist",
        subtitle="长卷才刚刚落笔，已留下的每一页都值得珍藏",
        poem=("不必等满卷繁华才值得回望，", "第一枚被记下的清晨与夜晚，已是时光给未来的序言。"),
        emblem="seed",
        accent_hex="#dfc79b",
        secondary_hex="#8faec9",
    ),
}


def _clock_to_minutes(clock_str: str | None) -> int | None:
    if not isinstance(clock_str, str) or len(clock_str) != 5 or clock_str[2] != ":":
        return None
    try:
        return int(clock_str[:2]) * 60 + int(clock_str[3:])
    except ValueError:
        return None


def derive_annual_persona(metrics: dict[str, Any]) -> dict[str, Any]:
    """Deterministically deduce an annual health persona from observed data."""
    overview = metrics["overview"]
    activity = metrics["activity"]
    sleep = metrics["sleep"]
    workouts = metrics["workouts"]
    vitals = metrics["vitals"]
    richness = overview["data_richness"]

    if richness in ("empty", "sparse"):
        archetype = PERSONA_ARCHETYPES["quiet_seed"]
        days = overview["companion_days"]
        reasons: list[str] = []
        if days > 0:
            reasons.append(f"本年已留存 {days} 个真实记录日")
        else:
            reasons.append(f"{metrics['year']} 年本地暂无已同步的健康记录")
        if activity.get("avg_daily_steps") is not None:
            reasons.append(f"已记录日均 {activity['avg_daily_steps']:,} 步")
        if sleep.get("avg_total_sleep_minutes") is not None:
            m = sleep["avg_total_sleep_minutes"]
            reasons.append(f"已记录日均睡眠 {m // 60} 小时 {m % 60} 分钟")
        traits = ["静候展开", "真实留痕", "细水长流"]
        reflection = (
            f"这一年目前共有 {days} 个日夜落进了本地档案。数据尚未铺满整季，但每一笔被真实留下的步履与脉搏，"
            "都已成为来年回望的起点。"
            if days > 0
            else f"在 {metrics['year']} 年的时间坐标里，本地档案还是一张安静的白纸。等下一次同步落笔，这里就会长出属于你的节律。"
        )
        return _pack_persona(archetype, traits, reasons, reflection, confidence="low")

    # Compute transparent normalized scores across the 7 active archetypes.
    scores: dict[str, float] = {
        "midnight_stargazer": 0.0,
        "dawn_walker": 0.0,
        "wind_chaser": 0.0,
        "earth_measurer": 0.0,
        "deep_tide_sleeper": 0.0,
        "calm_water_keeper": 0.0,
        "season_traveler": 22.0,  # Balanced baseline when multiple dimensions are moderate.
    }
    reasons_by_id: dict[str, list[str]] = {k: [] for k in scores}

    # --- Sleep signals ---
    avg_bed_min = _clock_to_minutes(sleep.get("avg_bedtime"))
    avg_wake_min = _clock_to_minutes(sleep.get("avg_wake_time"))
    after_ratio = sleep.get("after_midnight_ratio")
    bed_var = sleep.get("bedtime_variability_minutes")
    avg_main_sleep = sleep.get("avg_main_sleep_minutes")
    avg_sleep_score = sleep.get("avg_sleep_score")
    deep_pct = (sleep.get("stage_share_pct") or {}).get("deep")

    if sleep.get("main_sleep_nights", 0) >= 7:
        if after_ratio is not None and after_ratio >= 0.30:
            scores["midnight_stargazer"] += 40.0 + min(30.0, (after_ratio - 0.30) * 80.0)
            reasons_by_id["midnight_stargazer"].append(
                f"{round(after_ratio * 100)}% 的夜晚在零点后入睡（共 {sleep['after_midnight_nights']} 夜）"
            )
        if avg_bed_min is not None and (avg_bed_min < 6 * 60 or avg_bed_min >= 23 * 60 + 45):
            scores["midnight_stargazer"] += 22.0 if avg_bed_min < 6 * 60 else 10.0
            reasons_by_id["midnight_stargazer"].append(f"平均入睡时刻在 {sleep['avg_bedtime']}")
        if sleep.get("latest_bedtime_night"):
            ln = sleep["latest_bedtime_night"]
            reasons_by_id["midnight_stargazer"].append(f"最晚一夜合眼于 {ln['bed_date']} {ln['bed_clock']}")

        early_riser = avg_wake_min is not None and 4 * 60 <= avg_wake_min <= 7 * 60 + 20
        if early_riser:
            scores["dawn_walker"] += 32.0
            reasons_by_id["dawn_walker"].append(f"平均在 {sleep['avg_wake_time']} 醒来")
            if avg_bed_min is not None and 20 * 60 <= avg_bed_min <= 23 * 60 + 20:
                scores["dawn_walker"] += 18.0
                reasons_by_id["dawn_walker"].append(f"平均入睡时刻维持在 {sleep['avg_bedtime']}")
            if bed_var is not None and bed_var <= 45:
                scores["dawn_walker"] += 12.0
                reasons_by_id["dawn_walker"].append(f"入睡节律波动仅 ±{bed_var} 分钟")

        adequate_sleep = avg_main_sleep is not None and avg_main_sleep >= 420
        if adequate_sleep:
            if bed_var is not None and bed_var <= 45:
                scores["deep_tide_sleeper"] += 16.0
                reasons_by_id["deep_tide_sleeper"].append(f"作息规律，入睡波动仅 ±{bed_var} 分钟")
            if avg_main_sleep >= 445:
                scores["deep_tide_sleeper"] += 34.0 + min(20.0, (avg_main_sleep - 445) * 0.4)
                reasons_by_id["deep_tide_sleeper"].append(
                    f"平均每晚净睡 {avg_main_sleep // 60} 小时 {avg_main_sleep % 60} 分钟"
                )
            if avg_sleep_score is not None and avg_sleep_score >= 82:
                scores["deep_tide_sleeper"] += 18.0
                reasons_by_id["deep_tide_sleeper"].append(f"年度平均睡眠评分达 {avg_sleep_score} 分")
            if deep_pct is not None and deep_pct >= 20.0:
                scores["deep_tide_sleeper"] += 10.0
                reasons_by_id["deep_tide_sleeper"].append(f"深睡占比达 {deep_pct}%")

    # --- Activity signals ---
    avg_steps = activity.get("avg_daily_steps")
    total_km = activity.get("total_distance_km")
    streak = activity.get("longest_streak_days", 0)
    if activity.get("recorded_days", 0) >= 7 and avg_steps is not None:
        if avg_steps >= 8500:
            scores["earth_measurer"] += 36.0 + min(30.0, (avg_steps - 8500) / 150.0)
            reasons_by_id["earth_measurer"].append(f"全年有效日均 {avg_steps:,} 步")
        if total_km is not None and total_km >= 500:
            scores["earth_measurer"] += min(20.0, total_km / 100.0)
            reasons_by_id["earth_measurer"].append(f"累计行走约 {total_km:,.1f} 公里")
        if streak >= 14:
            scores["earth_measurer"] += min(18.0, streak * 0.6)
            reasons_by_id["earth_measurer"].append(f"最长连续 {streak} 天达成 {activity['step_goal']:,} 步目标")
        if avg_steps >= 6000 and scores["dawn_walker"] >= 32.0:
            scores["dawn_walker"] += 14.0
            reasons_by_id["dawn_walker"].append(f"搭配日均 {avg_steps:,} 步的稳健日常")

    # --- Workout signals ---
    w_sessions = workouts.get("total_sessions") or 0
    w_hours = workouts.get("total_hours") or 0.0
    companion_weeks = max(1.0, overview["companion_days"] / 7.0)
    sessions_per_week = w_sessions / companion_weeks
    if w_sessions >= 12 and sessions_per_week >= 1.5:
        scores["wind_chaser"] += 36.0 + min(32.0, (sessions_per_week - 1.5) * 16.0)
        reasons_by_id["wind_chaser"].append(f"全年记录 {w_sessions} 次专项运动，累计 {w_hours:.1f} 小时")
        if workouts.get("favorite_sport"):
            fav = workouts["favorite_sport"]
            reasons_by_id["wind_chaser"].append(f"最常奔赴的项目是{fav['label']}（{fav['sessions']} 次）")
        if workouts.get("total_distance_km") and workouts["total_distance_km"] >= 80:
            scores["wind_chaser"] += min(16.0, workouts["total_distance_km"] / 35.0)
            reasons_by_id["wind_chaser"].append(f"专项运动里程累计 {workouts['total_distance_km']:,.1f} 公里")

    # --- Vitals signals ---
    rhr = vitals["heart_rate"].get("avg_resting_bpm")
    avg_stress = vitals["stress"].get("avg_stress")
    if rhr is not None and rhr <= 60.0 and vitals["heart_rate"].get("resting_days", 0) >= 7:
        scores["calm_water_keeper"] += 32.0 + min(18.0, (60.0 - rhr) * 2.5)
        reasons_by_id["calm_water_keeper"].append(f"年度平均静息心率 {rhr} bpm")
    if avg_stress is not None and avg_stress <= 42.0 and vitals["stress"].get("observed_days", 0) >= 7:
        scores["calm_water_keeper"] += 26.0 + min(14.0, (42.0 - avg_stress) * 1.0)
        reasons_by_id["calm_water_keeper"].append(f"日均压力维持在柔和的 {avg_stress} 分")

    # --- Balanced / seasonal rhythm signals ---
    if len(overview["available_dimensions"]) >= 4:
        scores["season_traveler"] += 14.0
        reasons_by_id["season_traveler"].append(
            f"在 {overview['companion_days']} 个日夜里均衡留存了 {len(overview['available_dimensions'])} 维身体记录"
        )
    wk_avg = activity.get("weekday_avg_steps")
    we_avg = activity.get("weekend_avg_steps")
    if wk_avg and we_avg and max(wk_avg, we_avg) > 0:
        diff_ratio = abs(wk_avg - we_avg) / max(wk_avg, we_avg)
        if diff_ratio >= 0.18:
            scores["season_traveler"] += 12.0
            more_label = "周末" if we_avg > wk_avg else "工作日"
            reasons_by_id["season_traveler"].append(f"{more_label}步履更活跃，工作与休憩界限分明")
    if activity.get("peak_month") and (activity["peak_month"].get("total_steps") or 0) > 0:
        pm = activity["peak_month"]
        reasons_by_id["season_traveler"].append(f"{pm['label']}走得最热烈，共 {pm['total_steps']:,} 步")

    # Pick highest-scoring archetype deterministically (stable tie-breaker order).
    winner_id = max(scores.keys(), key=lambda pid: (round(scores[pid], 3), -list(scores.keys()).index(pid)))
    archetype = PERSONA_ARCHETYPES[winner_id]
    evidence_reasons = reasons_by_id[winner_id][:3]
    if not evidence_reasons:
        evidence_reasons = [f"基于 {overview['companion_days']} 个真实记录日综合推导"]

    traits = _derive_traits(metrics)
    reflection = _compose_persona_reflection(winner_id, metrics)
    confidence = "high" if richness == "rich" else "medium"
    return _pack_persona(archetype, traits, evidence_reasons, reflection, confidence=confidence)


def _derive_traits(metrics: dict[str, Any]) -> list[str]:
    """Derive 3–4 short poetic-factual trait tags strictly from observed data."""
    activity = metrics["activity"]
    sleep = metrics["sleep"]
    workouts = metrics["workouts"]
    vitals = metrics["vitals"]
    tags: list[str] = []

    if sleep.get("after_midnight_ratio") is not None and sleep["after_midnight_ratio"] >= 0.30:
        tags.append("夜色常客")
    elif sleep.get("bedtime_variability_minutes") is not None and sleep["bedtime_variability_minutes"] <= 40:
        tags.append("作息匀净")
    elif sleep.get("avg_main_sleep_minutes") and sleep["avg_main_sleep_minutes"] >= 450:
        tags.append("深眠蓄力")

    if activity.get("longest_streak_days", 0) >= 14:
        tags.append(f"连步 {activity['longest_streak_days']} 日")
    elif activity.get("avg_daily_steps") and activity["avg_daily_steps"] >= 8000:
        tags.append("步履生风")

    if workouts.get("favorite_sport"):
        tags.append(f"偏爱{workouts['favorite_sport']['label']}")
    elif (workouts.get("total_sessions") or 0) > 0:
        tags.append("以动舒怀")

    rhr = vitals["heart_rate"].get("avg_resting_bpm")
    if rhr is not None and rhr <= 60:
        tags.append("脉搏从容")
    elif vitals["stress"].get("avg_stress") is not None and vitals["stress"]["avg_stress"] <= 42:
        tags.append("心境松弛")

    if not tags:
        tags = ["真实留痕", "顺时而行", "温柔自持"]
    elif len(tags) < 3:
        for fallback in ("顺时而行", "与身相伴", "细水长流"):
            if fallback not in tags:
                tags.append(fallback)
            if len(tags) == 3:
                break
    return tags[:4]


def _compose_persona_reflection(persona_id: str, metrics: dict[str, Any]) -> str:
    year = metrics["year"]
    days = metrics["overview"]["companion_days"]
    act = metrics["activity"]
    slp = metrics["sleep"]
    wk = metrics["workouts"]
    rhr = metrics["vitals"]["heart_rate"].get("avg_resting_bpm")

    if persona_id == "midnight_stargazer":
        late = slp.get("latest_bedtime_night")
        tail = (
            f"尤其记得 {late['bed_date']}，直到 {late['bed_clock']} 才合上眼。"
            if late
            else ""
        )
        return (
            f"{year} 年的 {days} 个日夜里，你常在零点之后才肯把世界轻轻关上。{tail}"
            "愿新的一年里，深夜依旧有属于你的静谧，也能多几个不必熬到天明的安稳好梦。"
        )
    if persona_id == "dawn_walker":
        rhythm_obj = "把作息与步履都安放得清朗有序" if act.get("has_data") else "把昼夜作息安放得清朗有序"
        return (
            f"在 {year} 年被记录的 {days} 天里，你总在 {slp.get('avg_wake_time') or '清晨'} 迎见第一缕天光，"
            f"{rhythm_obj}。真正动人的自律，从不是紧绷的坚持，而是早已融进呼吸里的日常。"
        )
    if persona_id == "wind_chaser":
        fav = wk.get("favorite_sport", {}).get("label", "运动")
        return (
            f"{year} 年，你一共开启了 {wk['total_sessions']} 次奔赴，把 {wk['total_hours']:.1f} 小时交给了{fav}与风。"
            "每一次微喘与心跳加速，都是你向平淡日子递出的回信。"
        )
    if persona_id == "earth_measurer":
        km_text = f"约 {act['total_distance_km']:,.1f} 公里" if act.get("total_distance_km") else f"{act['total_steps']:,} 步"
        return (
            f"{year} 年的 {days} 个日夜里，你用双脚一步一印走过了 {km_text}。"
            "那些看似微小的每日累积，回头望去，竟已连成了一段足够辽阔的山河。"
        )
    if persona_id == "deep_tide_sleeper":
        mins = slp.get("avg_main_sleep_minutes") or 0
        return (
            f"在快节奏的 {year} 年里，你依然替自己守住了平均 {mins // 60} 小时 {mins % 60} 分钟的安眠。"
            "懂得在夜晚好好松手，本身就是对生活最深沉的善待。"
        )
    if persona_id == "calm_water_keeper":
        rhr_note = f"平均静息心率稳稳停在 {rhr} bpm，" if rhr is not None else ""
        return (
            f"{year} 年的 {days} 天里，{rhr_note}你的身心呈现出难得的清静与余韵。"
            "不必追赶喧哗的浪头，守住自己从容的潮汐，便已十分可贵。"
        )
    return (
        f"{year} 年，手环陪你走过了 {days} 个有迹可循的日夜。"
        "你既有全情奔赴的炽热日子，也懂得在疲惫时慢下来歇一口气；愿来年的四季，依旧温柔待你。"
    )


def _pack_persona(
    archetype: PersonaArchetype,
    traits: list[str],
    evidence_reasons: list[str],
    reflection: str,
    *,
    confidence: str,
) -> dict[str, Any]:
    return {
        "id": archetype.id,
        "title": archetype.title,
        "english_title": archetype.english_title,
        "subtitle": archetype.subtitle,
        "poem": list(archetype.poem),
        "emblem": archetype.emblem,
        "accent_hex": archetype.accent_hex,
        "secondary_hex": archetype.secondary_hex,
        "traits": traits,
        "evidence_reasons": evidence_reasons,
        "reflection": reflection,
        "confidence": confidence,
    }
