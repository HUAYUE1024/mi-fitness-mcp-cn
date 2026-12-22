"""Zero-dependency domain constants shared by CLI, MCP server, models and services."""

MAX_SQLITE_LIMIT = (1 << 63) - 1
# A day can prove absence only after two full subsequent local calendar days.
SYNC_LOOKBACK_DAYS = 3

DATA_TYPES: tuple[str, ...] = (
    "daily_activity",
    "heart_rate",
    "body_measurements",
    "sleep",
    "workouts",
    "spo2",
    "stress",
    "abnormal_heart_beat",
)

# Agent name -> period statistic, baseline series, gap source.
HEALTH_CONTEXT_METRICS = {
    "sleep": ("avg_sleep_minutes", "sleep_minutes", "sleep"),
    "steps": ("avg_daily_steps", "steps", "daily_activity"),
    "heart_rate": ("avg_resting_heart_rate", None, "heart_rate"),
    "stress": ("avg_stress", "stress", "stress"),
    "spo2": ("avg_spo2", None, "spo2"),
    "workouts": ("workout_count", None, "workouts"),
    "weight": ("weight_kg_end", None, "body_measurements"),
}

ANOMALY_SERIES = {
    "sleep": "sleep_minutes", "steps": "steps", "heart_rate": "resting_heart_rate",
    "spo2": "spo2", "stress": "stress", "weight": "weight_kg",
}
# Descriptive notification filters, not clinical cutoffs. Absolute deltas use the series unit.
DEVIATION_RULES = {
    "steps": {"direction": "down", "percent": 40},
    "sleep": {"direction": "both", "percent": 20, "absolute": 45},
    "heart_rate": {"direction": "up", "percent": 8, "absolute": 5, "either": True},
    "spo2": {"direction": "down", "absolute": 2},
    "stress": {"direction": "up", "absolute": 10},
    "weight": {"direction": "both", "percent": 2},
}
SINGLE_DAY_FACTOR = 1.5

BASELINE_SERIES = {
    key: series for key, (_, series, _) in HEALTH_CONTEXT_METRICS.items() if series is not None
}
# Count and minutes must not be compared to one another.
BASELINE_SERIES["workouts"] = "workout_minutes"

REPORT_CHARTS = {
    "steps": "recorded_daily_steps",
    "workout_minutes": "sum_by_start_date",
    "avg_heart_rate": "mean_of_samples",
    "sleep_minutes": "mean_main_sleep_by_wake_date",
}

SERIES_METRICS: dict[str, tuple[str, str, str]] = {
    # metric -> (data_type, column, how the same-day rows combine)
    "steps": ("daily_activity", "steps", "sum"),
    "distance_m": ("daily_activity", "distance_m", "sum"),
    "active_kcal": ("daily_activity", "active_kcal", "sum"),
    "sleep_minutes": ("sleep", "time_asleep_minutes", "avg"),
    "total_sleep_minutes": ("sleep", "time_asleep_minutes", "sum"),
    "nap_sleep_minutes": ("sleep", "time_asleep_minutes", "sum"),
    "workout_minutes": ("workouts", "duration_minutes", "sum"),
    "workout_kcal": ("workouts", "calories_kcal", "sum"),
    "resting_heart_rate": ("heart_rate", "bpm", "avg"),
    "avg_heart_rate": ("heart_rate", "bpm", "avg"),
    "max_heart_rate": ("heart_rate", "bpm", "max"),
    "spo2": ("spo2", "spo2_pct", "avg"),
    "stress": ("stress", "stress_score", "avg"),
    "weight_kg": ("body_measurements", "weight_kg", "latest"),
    "bmi": ("body_measurements", "bmi", "latest"),
    "body_fat_pct": ("body_measurements", "body_fat_pct", "latest"),
}

METRIC_UNITS = {
    "steps": "steps",
    "distance_m": "m",
    "active_kcal": "kcal",
    "sleep_minutes": "min",
    "total_sleep_minutes": "min",
    "nap_sleep_minutes": "min",
    "workout_minutes": "min",
    "workout_kcal": "kcal",
    "resting_heart_rate": "bpm",
    "avg_heart_rate": "bpm",
    "max_heart_rate": "bpm",
    "spo2": "%",
    "stress": "score (0-100)",
    "weight_kg": "kg",
    "bmi": "kg/m^2",
    "body_fat_pct": "%",
}

GRANULARITIES: tuple[str, ...] = ("day", "week", "month")
AGGREGATIONS: tuple[str, ...] = ("sum", "avg", "min", "max", "latest")
HEART_RATE_ZONES: tuple[tuple[str, float, float], ...] = (
    ("rest", 1, 60),
    ("light", 60, 100),
    ("moderate", 100, 140),
    ("vigorous", 140, 1000),
)
OPTIONAL_BODY_FIELDS: tuple[str, ...] = (
    "bmi",
    "body_fat_pct",
    "muscle_mass_kg",
    "water_pct",
    "bone_mass_kg",
    "visceral_fat_score",
    "basal_metabolism_kcal",
    "metabolic_age",
)
