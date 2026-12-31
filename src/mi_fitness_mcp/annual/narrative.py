"""Refined, restrained literary Chinese narrative composer for the Annual Health Report.

Tone principles:
- Evocative, delicate, warm, and unhurried — turning timestamps and counts into quiet year-end memory.
- Strictly grounded in observed values; gracefully skips missing dimensions without inventing filler.
- No clichés, no internet slang, no pseudo-medical diagnosis.
"""

from __future__ import annotations

from typing import Any


def _fmt_cn_date(iso: str | None) -> str:
    if not isinstance(iso, str) or len(iso) < 10:
        return "那一天"
    try:
        m = int(iso[5:7])
        d = int(iso[8:10])
    except ValueError:
        return iso[:10]
    return f"{m} 月 {d} 日"


def _fmt_hm(minutes: int | None) -> str:
    if minutes is None:
        return "—"
    h, m = divmod(int(minutes), 60)
    return f"{h} 小时 {m} 分钟" if m else f"{h} 小时"


def _distance_echo(km: float | None) -> str | None:
    """Provide a gentle, grounded spatial scale without exaggeration."""
    if km is None or km < 20:
        return None
    if km >= 2000:
        return f"大致相当于沿着海岸线纵行逾 {round(km / 100) * 100:,} 公里"
    if km >= 421.95:
        return f"折合 {km / 42.195:.1f} 场全程马拉松的距离"
    if km >= 100:
        return f"相当于在标准跑道上从容绕行 {round(km / 0.4):,} 圈"
    return f"约合标准跑道 {round(km / 0.4):,} 圈的日常积累"


def compose_chapters(metrics: dict[str, Any], persona: dict[str, Any]) -> list[dict[str, Any]]:
    """Compose ordered narrative chapters strictly from available real dimensions."""
    year = metrics["year"]
    period = metrics["period"]
    overview = metrics["overview"]
    activity = metrics["activity"]
    sleep = metrics["sleep"]
    workouts = metrics["workouts"]
    vitals = metrics["vitals"]
    chapters: list[dict[str, Any]] = []

    # --- 0. Opening Chapter ---
    companion = overview["companion_days"]
    first_d = overview["first_recorded_date"]
    last_d = overview["last_recorded_date"]
    if companion == 0:
        open_lead = f"{year} 年的时光簿，正静待第一笔落墨"
        open_prose = [
            f"在当前报表时区下，{year} 年尚未检出已同步到本地的健康记录。",
            "当你完成下一次同步，那些晨起、远行与入梦的时刻，都会安静地留存在这里。",
        ]
        open_footnote = "可运行 mi-fitness-mcp sync 同步真实记录，或加 --demo 预览完整年度示例。"
    else:
        span_text = f"从 {_fmt_cn_date(first_d)} 到 {_fmt_cn_date(last_d)}" if first_d and last_d and first_d != last_d else f"在 {_fmt_cn_date(first_d)}"
        open_lead = f"这一年，有 {companion} 个日夜被静静留存"
        if period["is_partial_year"]:
            open_prose = [
                f"{year} 年尚未走至岁尾，但 {span_text}，腕间的微光已替你记下了 {companion} 个真实鲜活的朝暮。",
                "有些数字看似寻常，连缀在一起，便是身体为你写就的半卷流年。",
            ]
        else:
            open_prose = [
                f"{span_text}，在 {year} 年的 {period['calendar_days']} 天里，共有 {companion} 个日夜留下了你的呼吸与步履。",
                "时光从不喧哗，只是把每一次远行、每一次安眠，都悄悄折进这封岁末长信。",
            ]
        open_footnote = (
            f"记录区间 {first_d} 至 {last_d} · 覆盖 {len(overview['available_dimensions'])} 项真实维度"
            if first_d and last_d
            else None
        )

    chapters.append(
        {
            "id": "opening",
            "kicker": f"{year} · 岁序留痕",
            "title": "写给身体的一封长信",
            "lead": open_lead,
            "hero_value": f"{companion:,}" if companion else "0",
            "hero_unit": "个陪伴日夜",
            "prose": open_prose,
            "footnote": open_footnote,
        }
    )

    # --- 1. Footsteps Chapter ---
    if activity["has_data"]:
        total_steps = activity["total_steps"] or 0
        avg_steps = activity["avg_daily_steps"] or 0
        dist_km = activity["total_distance_km"]
        prose: list[str] = []
        echo = _distance_echo(dist_km)
        if dist_km is not None:
            line1 = f"在有步数记录的 {activity['recorded_days']} 天里，你一共走过 {total_steps:,} 步，日均 {avg_steps:,} 步。同期记录的活动距离约 {dist_km:,.1f} 公里。"
            if echo:
                line1 += f"{echo}。"
        else:
            line1 = f"在有步数记录的 {activity['recorded_days']} 天里，你一共走过 {total_steps:,} 步，平均每天 {avg_steps:,} 步。"
        prose.append(line1)

        if activity["peak_day"] and total_steps > 0:
            pd = activity["peak_day"]
            peak_line = f"步数最多的是 {_fmt_cn_date(pd['date'])}，单日落下 {pd['steps']:,} 步"
            if pd.get("distance_km"):
                peak_line += f"（约 {pd['distance_km']:.1f} 公里）"
            peak_line += "——不知那一天，你是穿过了一座城的晚风，还是奔赴了一场久违的相见。"
            prose.append(peak_line)

        if activity["longest_streak_days"] >= 3 and activity["longest_streak_range"]:
            sr = activity["longest_streak_range"]
            prose.append(
                f"{_fmt_cn_date(sr['start_date'])} 至 {_fmt_cn_date(sr['end_date'])}，"
                f"你曾连续 {activity['longest_streak_days']} 天走满 {activity['step_goal']:,} 步，像一段从容不迫的连绵山脊。"
            )
        elif activity["peak_month"] and total_steps > 0:
            pm = activity["peak_month"]
            prose.append(f"四季流转里，你在 {pm['label']} 走得最为轻快，单月累计 {pm['total_steps']:,} 步。")

        wk_avg = activity.get("weekday_avg_steps")
        we_avg = activity.get("weekend_avg_steps")
        if activity.get("most_active_weekday") and total_steps > 0:
            mw = activity["most_active_weekday"]
            prose.append(
                f"一周七日里，你在{mw['label']}走得最轻快，平均留下 {mw['avg_steps']:,} 步的足迹。"
            )
        footnote_parts = []
        if wk_avg is not None and we_avg is not None:
            footnote_parts.append(f"工作日均 {wk_avg:,} 步 · 周末均 {we_avg:,} 步")
        if activity["goal_days"]:
            footnote_parts.append(f"达成 {activity['step_goal']:,} 步目标共 {activity['goal_days']} 天")
        chapters.append(
            {
                "id": "activity",
                "kicker": "第一章 · 步履山河",
                "title": "千万次落足，皆是远方",
                "lead": f"累计 {total_steps:,} 步" + (f" · 约 {dist_km:,.1f} 公里" if dist_km is not None else ""),
                "hero_value": f"{total_steps:,}",
                "hero_unit": "步",
                "prose": prose,
                "footnote": " · ".join(footnote_parts) if footnote_parts else None,
            }
        )

    # --- 2. Sleep Chapter ---
    if sleep["has_data"]:
        total_hours = sleep["total_sleep_hours"] or 0.0
        avg_total = sleep["avg_total_sleep_minutes"]
        avg_main = sleep["avg_main_sleep_minutes"]
        prose = []
        if sleep["main_sleep_nights"] > 0:
            bed_t = sleep.get("avg_bedtime")
            wake_t = sleep.get("avg_wake_time")
            clock_desc = f"，寻常在 {bed_t} 合眼、{wake_t} 醒来" if bed_t and wake_t else ""
            prose.append(
                f"这一年有 {sleep['total_sleep_days']} 个清晨留存着睡眠的痕迹，累计安眠约 {total_hours:,.1f} 小时"
                f"{clock_desc}。"
            )
        else:
            prose.append(
                f"这一年共有 {sleep['total_sleep_days']} 天记录下睡眠，但未识别出主睡眠，累计净睡约 {total_hours:,.1f} 小时。"
            )

        if sleep["latest_bedtime_night"]:
            ln = sleep["latest_bedtime_night"]
            prose.append(
                f"最晚入睡的一夜落在 {_fmt_cn_date(ln['wake_date'])} 醒来之前——时钟走到 {ln['bed_clock']}，你才终于放下灯火。"
                "那一刻四周想必很静，只剩心事与夜色并肩。"
            )
        if sleep["earliest_wake_day"]:
            ew = sleep["earliest_wake_day"]
            prose.append(
                f"最早迎见晨光的是 {_fmt_cn_date(ew['wake_date'])}，{ew['wake_clock']} 你便已起身，比平日更早一步走进清朗的早晨。"
            )
        if sleep["after_midnight_nights"] > 0:
            prose.append(
                f"全年共有 {sleep['after_midnight_nights']} 个夜晚在零点之后入睡"
                + (
                    f"，也有 {sleep['nap_count']} 次白昼里短暂的闭目小憩，替奔波的午后偷来片刻松弛。"
                    if sleep["nap_count"] > 0
                    else "；愿来年的夜色，能更早一些接住你的疲惫。"
                )
            )
        elif sleep["longest_sleep_night"]:
            ls = sleep["longest_sleep_night"]
            prose.append(
                f"{_fmt_cn_date(ls['wake_date'])} 醒来的主睡眠最长，共 {_fmt_hm(ls['asleep_minutes'])}，把所有风尘都洗得柔软。"
            )

        if sleep.get("weekend_catchup_minutes") is not None and abs(sleep["weekend_catchup_minutes"]) >= 15:
            diff = sleep["weekend_catchup_minutes"]
            if diff > 0:
                prose.append(f"周末的清晨总更慷慨些——你平均比工作日多睡了 {diff} 分钟，替奔波的五日慢慢补回气力。")
            else:
                prose.append(f"周末的日均净睡时长比工作日少约 {abs(diff)} 分钟。")

        foot_parts = [f"全天日均 {_fmt_hm(avg_total)}" if avg_total is not None else ""]
        if sleep.get("longest_good_sleep_streak_days", 0) >= 3:
            foot_parts.append(f"最长连续 {sleep['longest_good_sleep_streak_days']} 晚主睡眠 ≥7 小时")
        if avg_main is not None and avg_main != avg_total:
            foot_parts.append(f"主睡眠均值 {_fmt_hm(avg_main)}")
        if sleep.get("bedtime_variability_minutes") is not None:
            foot_parts.append(f"入睡节律 ±{sleep['bedtime_variability_minutes']} 分钟")
        if sleep.get("overlap_uncertain_days"):
            foot_parts.append(f"注：含 {sleep['overlap_uncertain_days']} 天跨设备或混合时区保守去重日")
        chapters.append(
            {
                "id": "sleep",
                "kicker": "第二章 · 夜色与梦境",
                "title": "每一次合眼，都是与白日和解",
                "lead": f"累计安眠 {total_hours:,.1f} 小时 · 跨越 {sleep['total_sleep_days']} 个醒来日",
                "hero_value": f"{total_hours:,.1f}",
                "hero_unit": "小时",
                "prose": prose,
                "footnote": " · ".join(p for p in foot_parts if p) or None,
            }
        )

    # --- 3. Workouts Chapter ---
    if workouts["has_data"]:
        fav = workouts["favorite_sport"]
        prose = [
            f"在日常步履之外，这一年你郑重开启了 {workouts['total_sessions']} 次专项运动，"
            f"一共挥洒了 {workouts['total_hours']:.1f} 小时的热意。"
        ]
        if fav:
            tod = f"，大多选在{workouts['preferred_time_label']}" if workouts.get("preferred_time_label") else ""
            prose.append(
                f"最让你屡屡回头的，是{fav['label']}——全年共 {fav['sessions']} 次、累计 {_fmt_hm(fav['minutes'])}{tod}。"
            )
        if workouts["longest_workout"] and (workouts["longest_workout"].get("duration_minutes") or 0) > 0:
            lw = workouts["longest_workout"]
            dist_part = f"、{lw['distance_km']} 公里" if lw.get("distance_km") is not None else ""
            prose.append(
                f"{_fmt_cn_date(lw['date'])} 的那场{lw['label']}持续了 {lw['duration_minutes']} 分钟{dist_part}，"
                "是这一年里最尽兴的一次长途奔赴。"
            )
        foot_parts = []
        if workouts["total_distance_km"] is not None:
            foot_parts.append(f"专项里程 {workouts['total_distance_km']:,} km")
        if workouts["total_calories_kcal"] is not None:
            if workouts["kcal_recorded_sessions"] < workouts["total_sessions"]:
                foot_parts.append(
                    f"有热量记录的 {workouts['kcal_recorded_sessions']}/{workouts['total_sessions']} 次共消耗 {workouts['total_calories_kcal']:,} kcal"
                )
            else:
                foot_parts.append(f"累计运动消耗 {workouts['total_calories_kcal']:,} kcal")
        chapters.append(
            {
                "id": "workouts",
                "kicker": "第三章 · 炽热时刻",
                "title": "向风奔赴，听见心跳的回响",
                "lead": f"{workouts['total_sessions']} 次专项运动 · 累计 {workouts['total_hours']:.1f} 小时",
                "hero_value": f"{workouts['total_sessions']:,}",
                "hero_unit": "次奔赴",
                "prose": prose,
                "footnote": " · ".join(foot_parts) if foot_parts else None,
            }
        )

    # --- 4. Vitals Chapter (Heart Rate, Stress, SpO2, Body) ---
    if vitals["has_data"]:
        hr = vitals["heart_rate"]
        st = vitals["stress"]
        sp = vitals["spo2"]
        bd = vitals["body"]
        prose = []

        if hr["has_data"]:
            if hr.get("avg_resting_bpm") is not None:
                line = f"全年共录得 {hr['total_samples']:,} 条心率样本，实测静息心率均值为 {hr['avg_resting_bpm']} bpm。"
                if hr.get("lowest_resting_day"):
                    lr = hr["lowest_resting_day"]
                    line += f"{_fmt_cn_date(lr['date'])} 那天，你的静息心率轻缓地落到 {lr['bpm']} bpm，像深潭无波。"
                prose.append(line)
            else:
                prose.append(
                    f"这一年共有 {hr['observed_days']} 天留存了 {hr['total_samples']:,} 条心率记录，"
                    f"按样本平均心率 {hr['avg_all_bpm']} bpm。"
                )
            if hr.get("highest_bpm_moment"):
                hm = hr["highest_bpm_moment"]
                prose.append(
                    f"心跳最热烈的一瞬定格在 {_fmt_cn_date(hm['date'])}，最高跃至 {hm['bpm']} bpm。"
                )

        if st["has_data"]:
            st_line = f"压力曲线覆盖了 {st['observed_days']} 天，日均 {st['avg_stress']} 分。"
            if st.get("calmest_day"):
                cd = st["calmest_day"]
                st_line += f"{_fmt_cn_date(cd['date'])} 是这一年最松弛的一天（均分 {cd['avg_stress']}）。"
            prose.append(st_line)

        if sp["has_data"] and sp.get("avg_spo2") is not None:
            prose.append(
                f"血氧饱和度覆盖 {sp['observed_days']} 个记录日，按样本计算的均值为 {sp['avg_spo2']}%。"
            )

        if bd["has_data"]:
            if bd.get("weight_delta_kg") is not None:
                delta = bd["weight_delta_kg"]
                direction = "轻了" if delta < 0 else "多了" if delta > 0 else "与年初持平，"
                delta_str = f"{direction} {abs(delta)} kg" if delta != 0 else "几乎未曾偏移"
                prose.append(
                    f"这一年共留下 {bd['measurement_count']} 次称重印记，体重从 {bd['start_weight_kg']} kg 行至 {bd['end_weight_kg']} kg（{delta_str}）。"
                )
            else:
                prose.append(f"本年留存了 {bd['measurement_count']} 次体征记录，最近一次体重为 {bd['end_weight_kg']} kg。")

        if hr.get("avg_resting_bpm") is not None:
            hero_val, hero_unit = f"{hr['avg_resting_bpm']}", "bpm 静息均值"
        elif st.get("avg_stress") is not None:
            hero_val, hero_unit = f"{st['avg_stress']}", "分 日均压力"
        elif sp.get("avg_spo2") is not None:
            hero_val, hero_unit = f"{sp['avg_spo2']}%", "平均血氧"
        elif hr.get("avg_all_bpm") is not None:
            hero_val, hero_unit = f"{hr['avg_all_bpm']}", "bpm 心率样本均值"
        else:
            hero_val, hero_unit = f"{bd['end_weight_kg']}", "kg 最近体重"

        foot_parts = ["静息心率与压力均按有效日等权计算", "所有体征汇总仅供个人回顾，不作医学诊断"]
        chapters.append(
            {
                "id": "vitals",
                "kicker": "第四章 · 脉搏与呼吸",
                "title": "静水深流，万物自有节律",
                "lead": f"{hero_val} {hero_unit}",
                "hero_value": hero_val,
                "hero_unit": hero_unit,
                "prose": prose,
                "footnote": " · ".join(foot_parts),
            }
        )

    # --- 5. Seasons & Milestones Chapter (when >= 2 seasons or >= 2 real date memories exist) ---
    active_seasons = [s for s in metrics.get("seasons") or [] if s.get("has_data")]
    show_seasons = len(active_seasons) >= 2
    if len(metrics["milestones"]) >= 2 or show_seasons:
        season_lead = (
            f"走过 {len(active_seasons)} 季流转 · 拾起 {len(metrics['milestones'])} 枚真实时间书签"
            if show_seasons and metrics["milestones"]
            else f"走过 {len(active_seasons)} 季真实流转"
            if show_seasons
            else f"从 {companion} 个日夜里拾起的 {len(metrics['milestones'])} 枚时间书签"
        )
        chapters.append(
            {
                "id": "milestones",
                "kicker": "第五章 · 四季与拾遗",
                "title": "被时光悄悄画下着重号的日子",
                "lead": season_lead,
                "hero_value": f"{len(active_seasons) if show_seasons else len(metrics['milestones'])}",
                "hero_unit": "季流年" if show_seasons else "个难忘时刻",
                "prose": [
                    "春夏秋冬各有脾性，步履与梦境也跟着风物轻轻起伏。许多日常在记忆里渐渐淡去，唯有这些真实落笔的瞬间，替你记得当时的风声、灯火与心境。"
                ],
                "footnote": "四季汇总与日期签均严格对应本地数据库中真实存在的观测记录。",
            }
        )

    # --- 6. Finale: Annual Persona ---
    chapters.append(
        {
            "id": "persona",
            "kicker": f"{year} · 年度健康人格",
            "title": persona["title"],
            "lead": persona["subtitle"],
            "hero_value": persona["title"],
            "hero_unit": persona["english_title"],
            "prose": [persona["reflection"]],
            "footnote": " · ".join(persona["evidence_reasons"]),
        }
    )

    return chapters


def format_annual_terminal(report: dict[str, Any]) -> str:
    """Format a refined, quiet terminal edition of the annual report."""
    year = report["year"]
    ov = report["overview"]
    persona = report["persona"]
    source_tag = "演示数据" if report["source"] == "demo" else "本地档案"
    lines = [
        f"━━━  {year} · 年度健康报告（{source_tag} · {report['timezone']}）  ━━━",
        "",
        f"  陪伴日夜：{ov['companion_days']} 天"
        + (
            f"（{ov['first_recorded_date']} — {ov['last_recorded_date']}）"
            if ov["first_recorded_date"]
            else "（暂无记录）"
        ),
    ]
    act = report["activity"]
    if act["has_data"]:
        dist = f" · 约 {act['total_distance_km']:,.1f} km" if act["total_distance_km"] is not None else ""
        lines.append(f"  步履山河：累计 {act['total_steps']:,} 步（日均 {act['avg_daily_steps']:,} 步{dist}）")
        if act["peak_day"] and (act["peak_day"].get("steps") or 0) > 0:
            lines.append(f"            最远一日 {act['peak_day']['date']} · {act['peak_day']['steps']:,} 步")
    slp = report["sleep"]
    if slp["has_data"]:
        bed_wake = f" · 平均 {slp['avg_bedtime']} 入睡 / {slp['avg_wake_time']} 醒来" if slp.get("avg_bedtime") else ""
        lines.append(f"  夜色安眠：累计 {slp['total_sleep_hours']:,.1f} 小时（{slp['total_sleep_days']} 个醒来日{bed_wake}）")
        if slp["latest_bedtime_night"]:
            ln = slp["latest_bedtime_night"]
            bed_date = ln.get("bed_date") or ln["wake_date"]
            lines.append(f"            最晚合眼 {bed_date} · {ln['bed_clock']}")
    wk = report["workouts"]
    if wk["has_data"]:
        fav = f" · 偏爱{wk['favorite_sport']['label']}" if wk.get("favorite_sport") else ""
        lines.append(f"  炽热时刻：{wk['total_sessions']} 次专项运动 · 累计 {wk['total_hours']:.1f} 小时{fav}")
    vt = report["vitals"]
    if vt["heart_rate"].get("avg_resting_bpm") is not None:
        lines.append(f"  脉搏节律：静息心率均值 {vt['heart_rate']['avg_resting_bpm']} bpm")
    if vt["stress"].get("avg_stress") is not None:
        lines.append(f"  心境张弛：日均压力 {vt['stress']['avg_stress']} 分")

    lines.extend(
        [
            "",
            f"  ✦ 年度健康人格 · {persona['title']}（{persona['english_title']}）",
            f"    「{persona['poem'][0]}",
            f"      {persona['poem'][1]}」",
            f"    {persona['reflection']}",
            f"    特征：{' · '.join(persona['traits'])}",
            f"    依据：{'；'.join(persona['evidence_reasons'])}",
            "",
            "  提示：加 --open 可直接生成并打开沉浸式单文件网页版，或在页末一键保存纪念海报 PNG。",
        ]
    )
    return "\n".join(lines)
