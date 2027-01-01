"""Pydantic models for Mi Fitness MCP."""

from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from mi_fitness_mcp.constants import DATA_TYPES as DATA_TYPES
from mi_fitness_mcp.constants import MAX_SQLITE_LIMIT


class BaseEntity(BaseModel):
    """Base entity with common fields."""

    id: str = Field(description="Internal UUID")
    provider: Literal["mi_fitness"] = Field(description="Data provider")
    source_type: Literal["cloud_session"] = Field(description="Source of the data")
    source_record_id: str | None = Field(None, description="Provider's native ID")
    user_id: str = Field(description="User identifier")
    device_id: str | None = Field(None, description="Device that recorded the data")
    timezone: str = Field(default="UTC", description="Timezone for the data")
    collected_at: datetime | None = Field(None, description="When data was recorded")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))


class DailyActivity(BaseEntity):
    """Daily activity summary (steps, calories, etc.)."""

    date: str = Field(description="Date in YYYY-MM-DD format")
    steps: int = Field(ge=0, le=MAX_SQLITE_LIMIT, description="Number of steps")
    steps_recorded: bool = Field(True, description="Whether the source actually supplied a step count")
    distance_m: float | None = Field(None, ge=0, allow_inf_nan=False, description="Distance in meters")
    active_kcal: float | None = Field(None, ge=0, allow_inf_nan=False, description="Active calories burned")
    total_kcal: float | None = Field(None, ge=0, allow_inf_nan=False, description="Total calories")
    floors: int | None = Field(None, ge=0, le=MAX_SQLITE_LIMIT, description="Floors climbed")
    active_minutes: int | None = Field(None, ge=0, le=MAX_SQLITE_LIMIT, description="Active minutes")

    @field_validator("date")
    @classmethod
    def _validate_iso_date(cls, value: str) -> str:
        if len(value) != 10 or date.fromisoformat(value).isoformat() != value:
            raise ValueError("date must be canonical YYYY-MM-DD")
        return value


class ActivitySample(BaseEntity):
    """Deduplicated minute-level intraday activity sample (steps, distance, active calories)."""

    date: str = Field(description="Device local measurement date in YYYY-MM-DD format")
    timestamp: datetime = Field(description="Minute-level measurement timestamp with local offset")
    bucket_start: str = Field(description="30-minute local bucket start ISO timestamp")
    sid: str = Field(default="", description="Winning source stream identifier within the 30-minute bucket")
    steps: int | None = Field(None, ge=0, le=MAX_SQLITE_LIMIT, description="Steps recorded in this minute (null when calorie-only)")
    distance_m: float | None = Field(None, ge=0, allow_inf_nan=False, description="Distance in meters for this minute")
    active_kcal: float | None = Field(None, ge=0, allow_inf_nan=False, description="Active calories burned in this minute")
    calories_source: Literal["calories", "steps", "none"] = Field(
        default="steps",
        description="Origin of active_kcal: standalone calories stream, step payload fallback, or none",
    )
    # A winning calorie stream need not be the winning step device.
    calories_sid: str | None = Field(None, exclude=True, repr=False)
    # Transient reconciliation hint: absence after device dedup is not a missing upload.
    discarded_stream: Literal["steps", "calories"] | None = Field(None, exclude=True, repr=False)

    @field_validator("date")
    @classmethod
    def _validate_iso_date(cls, value: str) -> str:
        if len(value) != 10 or date.fromisoformat(value).isoformat() != value:
            raise ValueError("date must be canonical YYYY-MM-DD")
        return value


class SleepStage(BaseModel):
    """Sleep stage information."""

    stage: Literal["deep", "light", "rem", "awake"] = Field(description="Sleep stage")
    minutes: int = Field(ge=0, description="Duration in minutes")


class SleepSession(BaseEntity):
    """Sleep session data."""

    sleep_id: str = Field(description="Unique sleep session ID")
    start_at: datetime = Field(description="Sleep start time")
    end_at: datetime = Field(description="Sleep end time")
    duration_minutes: int = Field(ge=0, description="Total duration")
    time_asleep_minutes: int = Field(ge=0, description="Actual sleep time")
    time_awake_minutes: int = Field(ge=0, description="Time awake during sleep")
    sleep_score: int | None = Field(None, ge=0, le=100, description="Sleep quality score")
    is_nap: bool | None = Field(
        default=False,
        description="True for explicit nap, False for main sleep, None when upstream classification is ambiguous",
    )
    stages: list[SleepStage] = Field(default_factory=list, description="Sleep stages breakdown")
    # Transient resync evidence: unknown stage codes are not a missing payload.
    unclassified_stages: bool = Field(default=False, exclude=True, repr=False)


class Workout(BaseEntity):
    """Workout/exercise session."""

    workout_id: str = Field(description="Unique workout ID")
    activity_type: str = Field(description="Type of activity (running, cycling, etc.)")
    start_at: datetime = Field(description="Workout start time")
    end_at: datetime = Field(description="Workout end time")
    duration_minutes: int = Field(ge=0, le=MAX_SQLITE_LIMIT, description="Duration in minutes")
    distance_m: float | None = Field(None, ge=0, description="Distance in meters")
    calories_kcal: float | None = Field(None, ge=0, description="Calories burned")
    avg_heart_rate_bpm: int | None = Field(None, ge=0, le=MAX_SQLITE_LIMIT, description="Average heart rate")
    max_heart_rate_bpm: int | None = Field(None, ge=0, le=MAX_SQLITE_LIMIT, description="Maximum heart rate")
    avg_pace_sec_per_km: float | None = Field(None, ge=0, description="Average pace")
    max_pace_sec_per_km: float | None = Field(None, ge=0, description="Maximum pace")
    total_steps: int | None = Field(None, ge=0, le=MAX_SQLITE_LIMIT, description="Steps during workout")


class BodyMeasurement(BaseEntity):
    """Body composition measurement (from smart scale)."""

    timestamp: datetime = Field(description="Measurement time")
    weight_kg: float = Field(gt=0, description="Weight in kilograms")
    bmi: float | None = Field(None, gt=0, description="Body mass index")
    body_fat_pct: float | None = Field(None, ge=0, le=100, description="Body fat percentage")
    muscle_mass_kg: float | None = Field(None, ge=0, description="Muscle mass")
    water_pct: float | None = Field(None, ge=0, le=100, description="Body water percentage")
    bone_mass_kg: float | None = Field(None, ge=0, description="Bone mass")
    visceral_fat_score: float | None = Field(None, ge=0, description="Visceral fat level")
    basal_metabolism_kcal: int | None = Field(None, ge=0, le=MAX_SQLITE_LIMIT, description="BMR in kcal")
    metabolic_age: int | None = Field(None, ge=0, le=MAX_SQLITE_LIMIT, description="Metabolic age")


class HeartRateSample(BaseEntity):
    """Heart rate measurement."""

    timestamp: datetime = Field(description="Measurement time")
    bpm: int = Field(gt=0, le=MAX_SQLITE_LIMIT, description="Heart rate in beats per minute")
    sample_type: Literal["resting", "active", "passive", "workout"] = Field(
        default="passive", description="Type of measurement"
    )


class SpO2Sample(BaseEntity):
    """Blood oxygen saturation measurement."""

    timestamp: datetime = Field(description="Measurement time")
    spo2_pct: int = Field(gt=0, le=100, description="SpO2 percentage")


class StressSample(BaseEntity):
    """Stress level measurement."""

    timestamp: datetime = Field(description="Measurement time")
    stress_score: int = Field(ge=0, le=100, description="Stress score")
    level: Literal["low", "medium", "high"] = Field(description="Stress level category")


class AbnormalHeartBeatEvent(BaseEntity):
    """Abnormal heart beat event."""

    event_id: str = Field(description="Unique abnormal heart beat event ID")
    start_at: datetime = Field(description="Event start time")
    end_at: datetime = Field(description="Event end time")
    duration_seconds: int = Field(ge=0, description="Event duration in seconds")


class ConnectionStatus(BaseModel):
    """Connection status response."""

    mode: Literal["mi_fitness_cloud", "not_configured", "demo"]
    connected: bool
    last_sync_at: datetime | None = None
    available_data_types: list[str] = Field(default_factory=list)
    account_id_masked: str | None = None
    sync_health: Literal["healthy", "stale", "error", "unknown"] = "unknown"
    next_action: str | None = None
    message: str | None = None


class QueryResponse(BaseModel):
    """Generic query response envelope."""

    status: Literal["ok", "error"] = "ok"
    source: Literal["mi_fitness_cloud", "cloud_session", "cache", "unknown"]
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))
    timezone: str = "UTC"
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
