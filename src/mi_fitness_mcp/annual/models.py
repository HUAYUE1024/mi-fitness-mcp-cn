"""Typed structures and extensible registry primitives for the Annual Health Report."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

DataRichness = Literal["empty", "sparse", "partial", "rich"]
ThemeId = Literal["moonlight", "paper"]

ANNUAL_REPORT_SCHEMA = "mi-fitness.annual.v1"

SPORT_LABELS_ZH: dict[str, str] = {
    "running": "跑步",
    "outdoor_running": "户外跑",
    "indoor_running": "室内跑",
    "treadmill": "室内跑",
    "walking": "健走",
    "outdoor_walking": "户外健走",
    "indoor_walking": "室内健走",
    "cycling": "骑行",
    "outdoor_cycling": "户外骑行",
    "indoor_cycling": "室内骑行",
    "riding": "骑行",
    "outdoor_riding": "户外骑行",
    "indoor_riding": "室内骑行",
    "strength_training": "力量训练",
    "swimming": "游泳",
    "pool_swimming": "泳池游泳",
    "open_water_swimming": "公开水域游泳",
    "hiking": "徒步",
    "mountaineering": "登山",
    "badminton": "羽毛球",
    "basketball": "篮球",
    "football": "足球",
    "tennis": "网球",
    "table_tennis": "乒乓球",
    "yoga": "瑜伽",
    "pilates": "普拉提",
    "jump_rope": "跳绳",
    "rope_skipping": "跳绳",
    "elliptical": "椭圆机",
    "rowing": "划船机",
    "skiing": "滑雪",
    "skating": "滑冰",
    "climbing": "攀岩",
    "dance": "舞蹈",
    "boxing": "拳击",
    "hiit": "间歇训练",
    "free_training": "自由训练",
    "free_exercise": "自由训练",
    "workout": "综合训练",
}


def sport_label_zh(activity_type: str | None) -> str:
    """Return a clean Chinese display name for a stored workout activity type."""
    if not activity_type:
        return "运动"
    key = str(activity_type).strip().lower().replace("-", "_").replace(" ", "_")
    if key in SPORT_LABELS_ZH:
        return SPORT_LABELS_ZH[key]
    for prefix, label in (
        ("run", "跑步"),
        ("walk", "健走"),
        ("cycl", "骑行"),
        ("rid", "骑行"),
        ("bike", "骑行"),
        ("swim", "游泳"),
        ("hike", "徒步"),
        ("strength", "力量训练"),
        ("yoga", "瑜伽"),
    ):
        if prefix in key:
            return label
    return str(activity_type).strip()


@dataclass(frozen=True)
class ThemeSpec:
    """Declarative visual theme specification for standalone HTML annual reports."""

    id: str
    name: str
    subtitle: str
    color_scheme: Literal["dark", "light"]
    poster_bg_top: str
    poster_bg_bottom: str
    poster_accent: str
    poster_ink: str
    poster_muted: str
    poster_line: str


@dataclass(frozen=True)
class PersonaArchetype:
    """Archetype metadata for a data-derived annual health persona."""

    id: str
    title: str
    english_title: str
    subtitle: str
    poem: tuple[str, str]
    emblem: str
    accent_hex: str
    secondary_hex: str


def compact_report_for_mcp(report: dict[str, Any], *, detail: str = "summary") -> dict[str, Any]:
    """Return a context-friendly view of the annual report without bulky daily arrays."""
    if detail == "full":
        return {
            **report,
            "activity": {
                k: v for k, v in report["activity"].items() if k != "heatmap"
            },
        }
    return {
        "schema": report["schema"],
        "version": report["version"],
        "source": report["source"],
        "generated_at": report["generated_at"],
        "timezone": report["timezone"],
        "year": report["year"],
        "year_resolution": report["year_resolution"],
        "period": report["period"],
        "overview": report["overview"],
        "activity": {
            k: v
            for k, v in report["activity"].items()
            if k not in ("heatmap", "monthly", "weekday_profile", "seasons")
        },
        "sleep": {
            k: v
            for k, v in report["sleep"].items()
            if k not in ("monthly", "bedtime_distribution")
        },
        "workouts": {
            k: v for k, v in report["workouts"].items() if k != "monthly"
        },
        "vitals": {
            k: v for k, v in report["vitals"].items() if k != "monthly_resting_hr"
        },
        "persona": report["persona"],
        "seasons": report.get("seasons", []),
        "milestones": report["milestones"],
        "chapters": [
            {
                "id": ch["id"],
                "kicker": ch["kicker"],
                "title": ch["title"],
                "lead": ch["lead"],
                # Summary preserves each chapter's opening; full returns the entire narrative.
                "prose": ch["prose"][:1],
                "footnote": ch.get("footnote"),
            }
            for ch in report["chapters"]
        ],
        "evidence": report["evidence"],
        "notes": report["notes"],
    }
