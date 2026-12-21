"""Feature engineering — Table II of the paper.

Two canonical feature sets:

1. Snapshot features (11 columns) — for point-in-time models (Anomaly Detection, Health Score):
   - Raw metrics: request_count, response_time_mean, response_time_p95, response_time_p99, error_rate
   - Resource metrics: cpu_usage_pct, memory_usage_pct
   - Cyclical time encodings: hour_sin, hour_cos, dow_sin, dow_cos (derived from timestamp)
   Calculated identically in batch via ``build_snapshot_feature_frame(df)`` and at inference via
   ``engineer_snapshot_row(snapshot)``.

2. Sequence features (15 columns) — for time-series forecasting models (Traffic, Failure):
   - All snapshot features plus lag_1h, lag_6h, lag_24h, and rolling_15m RPM.
   Calculated via ``build_feature_frame(df)`` at training time and ``engineer_row(history)`` at inference.

Missing values
--------------
Resource metrics (cpu/memory) are optional: the live Analytics aggregation
never produces them, while the synthetic generator does. They are therefore
kept as NaN here — never silently replaced with 0, which would put live rows
several standard deviations away from the training distribution. Trainers
impute them with the training-split mean before fitting the scaler, so
``scaler.mean_`` holds exactly that value and inference fills NaNs with it
(see :func:`to_model_input`).

Lag / rolling features are computed on a per-service 1-minute time grid, so
a missing minute shifts nothing: a lag of 60 always means "60 minutes ago".
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

# Point-in-time snapshot features (no lag requirements)
SNAPSHOT_FEATURE_COLUMNS: list[str] = [
    "request_count",
    "response_time_mean",
    "response_time_p95",
    "response_time_p99",
    "error_rate",
    "cpu_usage_pct",
    "memory_usage_pct",
    "hour_sin",
    "hour_cos",
    "dow_sin",
    "dow_cos",
]

# Optional signals — may legitimately be NaN (imputed, never required).
RESOURCE_COLUMNS: list[str] = ["cpu_usage_pct", "memory_usage_pct"]

# Short gaps (missed aggregation runs) are forward-filled on the time grid
# before computing lags; longer gaps stay NaN.
MAX_GAP_FILL_MINUTES = 5

# Full sequence features (includes 24h lags + rolling windows)
FEATURE_COLUMNS: list[str] = [
    *SNAPSHOT_FEATURE_COLUMNS,
    "rpm_lag_1h",
    "rpm_lag_6h",
    "rpm_lag_24h",
    "rpm_rolling_15m",
]

# Recent level and rise of the health signals. A gradual failure shows up as a
# trend that no single one-minute snapshot reveals.
TREND_SIGNALS: list[str] = [
    "error_rate",
    "response_time_p99",
    "response_time_mean",
    "cpu_usage_pct",
    "memory_usage_pct",
]
TREND_SHORT_MIN, TREND_LONG_MIN, TREND_BASELINE_MIN = 5, 15, 60
TREND_COLUMNS: list[str] = [
    f"{signal}_{kind}" for signal in TREND_SIGNALS for kind in ("mean5", "mean15", "rise")
]
FAILURE_FEATURE_COLUMNS: list[str] = [*FEATURE_COLUMNS, *TREND_COLUMNS]

# Every column that may be NaN because CPU/memory telemetry is absent.
OPTIONAL_COLUMNS: list[str] = [
    *RESOURCE_COLUMNS,
    *(c for c in TREND_COLUMNS if c.startswith(("cpu_", "memory_"))),
]


@dataclass
class FeatureSpec:
    """Static description of engineered features — for docs and validation."""

    lag_minutes: tuple[int, ...] = (60, 360, 1440)   # 1h, 6h, 24h
    rolling_window_minutes: int = 15
    cyclical: tuple[str, ...] = ("hour_of_day", "day_of_week")

    def required_history_minutes(self) -> int:
        return max(self.lag_minutes) + self.rolling_window_minutes


SPEC = FeatureSpec()


def _add_cyclical_time(df: pd.DataFrame, ts_col: str = "window_start") -> pd.DataFrame:
    ts = pd.to_datetime(df[ts_col], utc=True)
    hour = ts.dt.hour.astype(float)
    dow = ts.dt.dayofweek.astype(float)
    df["hour_sin"] = np.sin(2 * np.pi * hour / 24.0)
    df["hour_cos"] = np.cos(2 * np.pi * hour / 24.0)
    df["dow_sin"] = np.sin(2 * np.pi * dow / 7.0)
    df["dow_cos"] = np.cos(2 * np.pi * dow / 7.0)
    return df


def _ensure_resource_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Guarantee resource columns exist as floats; missing values stay NaN."""
    for col in RESOURCE_COLUMNS:
        if col not in df.columns:
            df[col] = np.nan
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    return df


def required_columns(feature_cols: list[str]) -> list[str]:
    """Feature columns that must be present (non-NaN) for a row to be usable."""
    return [c for c in feature_cols if c not in OPTIONAL_COLUMNS]


def impute_with_train_means(
    train: pd.DataFrame, others: list[pd.DataFrame], cols: list[str]
) -> dict[str, float]:
    """Fill NaN in ``cols`` with the training-split mean (0.0 if all-NaN).

    Mutates ``train`` and every frame in ``others`` in place. Because the
    fill value equals the column mean, a StandardScaler fitted afterwards
    stores the same value in ``mean_`` — which is what inference uses.
    """
    fills: dict[str, float] = {}
    for c in cols:
        m = train[c].mean()
        fills[c] = 0.0 if pd.isna(m) else float(m)
    for frame in (train, *others):
        for c, v in fills.items():
            frame[c] = frame[c].fillna(v)
    return fills


def to_model_input(row: pd.DataFrame, feature_cols: list[str], scaler: Any | None) -> np.ndarray:
    """Align an engineered row to the model's columns, impute, and scale.

    NaNs (e.g. absent cpu/memory telemetry) are replaced with the scaler's
    training mean, i.e. a neutral value of 0 after standardisation.
    """
    aligned = row.reindex(columns=feature_cols).astype(float)
    if scaler is not None and hasattr(scaler, "mean_"):
        means = dict(zip(feature_cols, scaler.mean_, strict=False))
        aligned = aligned.fillna(value=means)
    aligned = aligned.fillna(0.0)
    values = aligned.to_numpy()
    return scaler.transform(values) if scaler is not None else values


def build_snapshot_feature_frame(
    df: pd.DataFrame,
    ts_col: str = "window_start",
) -> pd.DataFrame:
    """Canonical feature generation for snapshot-level models (Anomaly Detection).

    Extracts raw metrics, ensures resource columns, and calculates cyclical time
    encodings without requiring any historical lag rows.
    """
    if df.empty:
        return df

    out = df.copy()
    out = _ensure_resource_columns(out)
    out = _add_cyclical_time(out, ts_col=ts_col)
    return out


def utc_datetime64(values: Any) -> np.ndarray:
    """Timestamps → tz-naive UTC ``datetime64[ns]`` array (safe for numpy arithmetic;
    tz-aware Series can otherwise come back as object arrays)."""
    return (
        pd.to_datetime(pd.Series(values), utc=True)
        .dt.tz_localize(None)
        .to_numpy(dtype="datetime64[ns]")
    )


def _optional_float(v: Any) -> float:
    return np.nan if v is None else float(v)


def engineer_snapshot_row(snapshot: Any) -> pd.DataFrame:
    """Inference-time feature generator for a single MetricSnapshot.

    Accepts a Pydantic MetricSnapshot instance or a dictionary. Returns a
    single-row DataFrame containing exactly SNAPSHOT_FEATURE_COLUMNS in canonical order.
    """
    if hasattr(snapshot, "model_dump"):
        data = snapshot.model_dump(mode="python")
    elif isinstance(snapshot, dict):
        data = dict(snapshot)
    else:
        data = {
            "request_count": getattr(snapshot, "request_count", 0),
            "response_time_mean": getattr(snapshot, "response_time_mean", 0.0),
            "response_time_p95": getattr(snapshot, "response_time_p95", 0.0),
            "response_time_p99": getattr(snapshot, "response_time_p99", 0.0),
            "error_rate": getattr(snapshot, "error_rate", 0.0),
            "cpu_usage_pct": getattr(snapshot, "cpu_usage_pct", None),
            "memory_usage_pct": getattr(snapshot, "memory_usage_pct", None),
            "timestamp": getattr(snapshot, "timestamp", None),
        }

    ts = pd.to_datetime(data.get("timestamp"), utc=True)
    hour = float(ts.hour)
    dow = float(ts.dayofweek)

    row = {
        "request_count": float(data.get("request_count", 0)),
        "response_time_mean": float(data.get("response_time_mean", 0.0)),
        "response_time_p95": float(data.get("response_time_p95", 0.0)),
        "response_time_p99": float(data.get("response_time_p99", 0.0)),
        "error_rate": float(data.get("error_rate", 0.0)),
        "cpu_usage_pct": _optional_float(data.get("cpu_usage_pct")),
        "memory_usage_pct": _optional_float(data.get("memory_usage_pct")),
        "hour_sin": np.sin(2 * np.pi * hour / 24.0),
        "hour_cos": np.cos(2 * np.pi * hour / 24.0),
        "dow_sin": np.sin(2 * np.pi * dow / 7.0),
        "dow_cos": np.cos(2 * np.pi * dow / 7.0),
    }

    return pd.DataFrame([row])[SNAPSHOT_FEATURE_COLUMNS]


def build_feature_frame(
    df: pd.DataFrame,
    group_col: str = "service_id",
    rpm_col: str = "rpm",
    ts_col: str = "window_start",
) -> pd.DataFrame:
    """Batch sequence feature engineering.

    Expects raw metric columns from the ``metrics`` table plus
    ``service_id`` and ``window_start``. Returns a new DataFrame that keeps
    the original identifiers and adds FEATURE_COLUMNS.
    """
    if df.empty:
        return df

    df = df.sort_values([group_col, ts_col]).reset_index(drop=True)
    df = _ensure_resource_columns(df)
    df = _add_cyclical_time(df, ts_col=ts_col)

    history = _rpm_history_features(df, group_col=group_col, rpm_col=rpm_col, ts_col=ts_col)
    trends = _trend_features(df, group_col=group_col, ts_col=ts_col)
    return df.join(history).join(trends)


def _trend_features(df: pd.DataFrame, group_col: str, ts_col: str) -> pd.DataFrame:
    """Time-based rolling level and rise per service, one row per input row.

    Uses only the current and earlier minutes, so training and inference agree.
    """
    parts: list[pd.DataFrame] = []
    for _, g in df.groupby(group_col, sort=False):
        values = g.reindex(columns=TREND_SIGNALS).apply(pd.to_numeric, errors="coerce")
        values.index = pd.DatetimeIndex(pd.to_datetime(g[ts_col], utc=True))
        short = values.rolling(f"{TREND_SHORT_MIN}min").mean()
        long = values.rolling(f"{TREND_LONG_MIN}min").mean()
        rise = short - values.rolling(f"{TREND_BASELINE_MIN}min").mean()
        feats = pd.concat(
            [short.add_suffix("_mean5"), long.add_suffix("_mean15"), rise.add_suffix("_rise")],
            axis=1,
        )[TREND_COLUMNS]
        feats.index = g.index
        parts.append(feats)
    return pd.concat(parts)


def _rpm_history_features(
    df: pd.DataFrame, group_col: str, rpm_col: str, ts_col: str
) -> pd.DataFrame:
    """Time-aligned lag / rolling RPM features, one row per input row.

    Each service's series is placed on a complete 1-minute grid (short gaps
    forward-filled up to MAX_GAP_FILL_MINUTES) so ``shift(60)`` is exactly
    one hour regardless of missing rows.
    """
    lag_names = {60: "rpm_lag_1h", 360: "rpm_lag_6h", 1440: "rpm_lag_24h"}
    parts: list[pd.DataFrame] = []
    for _, g in df.groupby(group_col, sort=False):
        ts = pd.to_datetime(g[ts_col], utc=True).dt.floor("min")
        series = pd.Series(pd.to_numeric(g[rpm_col], errors="coerce").to_numpy(dtype=float),
                           index=ts.to_numpy())
        series = series[~series.index.duplicated(keep="last")]
        grid = pd.date_range(series.index.min(), series.index.max(), freq="1min")
        full = series.reindex(grid).ffill(limit=MAX_GAP_FILL_MINUTES)

        feats = pd.DataFrame(
            {name: full.shift(minutes) for minutes, name in lag_names.items()}
        )
        feats["rpm_rolling_15m"] = full.rolling(
            SPEC.rolling_window_minutes, min_periods=1
        ).mean()
        aligned = feats.reindex(ts.to_numpy())
        aligned.index = g.index
        parts.append(aligned)
    return pd.concat(parts) if parts else pd.DataFrame(index=df.index)


def engineer_row(
    history: list[dict],
    group_col: str = "service_id",
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """Inference-time feature engineering for sequence models (Traffic, Failure).

    ``history`` is a list of MetricSnapshot-shaped dicts (chronologically
    ordered). Returns the latest observation with ``columns`` (default:
    FEATURE_COLUMNS).
    """
    required = SPEC.required_history_minutes()
    if len(history) < required:
        raise ValueError(
            f"Insufficient history: sequence models require at least {required} "
            f"minutes of observation history, but received {len(history)}"
        )

    df = pd.DataFrame(history)
    if "rpm" not in df.columns:
        df["rpm"] = df["request_count"].astype(float)
    if "window_start" not in df.columns:
        df["window_start"] = df["timestamp"]
    if group_col not in df.columns:
        df[group_col] = df.get("service_id", "unknown")

    engineered = build_feature_frame(df, group_col=group_col)
    cols = columns or FEATURE_COLUMNS
    latest = engineered.iloc[[-1]][cols].copy()
    if latest[required_columns(cols)].isna().any().any():
        raise ValueError(
            "engineer_row produced NaN feature values; check for missing time windows"
        )
    return latest
