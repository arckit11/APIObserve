"""Regression tests for ML correctness fixes.

- Failure labels: forecast the *onset*, never label in-episode rows.
- Lag features: time-aligned, robust to missing minutes.
- Missing resource telemetry: imputed with training mean, not 0.
- Health score: missing signals renormalised, full 0-100 range reachable.
- Failure inference: explicit ongoing-failure rule; per-prediction SHAP.
"""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sklearn.preprocessing import StandardScaler

from app.features import (
    FAILURE_FEATURE_COLUMNS,
    FEATURE_COLUMNS,
    SNAPSHOT_FEATURE_COLUMNS,
    build_feature_frame,
    engineer_snapshot_row,
    impute_with_train_means,
    to_model_input,
)
from app.main import app
from app.modules.failure.train import LOOKAHEAD_MIN, label_failures
from app.training import registry

client = TestClient(app)
T0 = datetime(2026, 6, 1, tzinfo=UTC)


def _frame(n: int, bad: set[int] = frozenset(), service: str = "svc", rpm=None) -> pd.DataFrame:
    rows = []
    for i in range(n):
        rows.append({
            "service_id": service,
            "window_start": T0 + timedelta(minutes=i),
            "request_count": 100,
            "rpm": float(i) if rpm is None else rpm(i),
            "response_time_mean": 100.0,
            "response_time_p95": 150.0,
            "response_time_p99": 3000.0 if i in bad else 200.0,
            "error_rate": 0.01,
        })
    return pd.DataFrame(rows)


# ─── Failure labels ─────────────────────────────────────────────
def test_failure_labels_mark_only_lead_up_to_onset():
    episode = set(range(100, 110))  # 10-minute failure starting at minute 100
    df = _frame(200, bad=episode)
    lab = label_failures(df)

    positives = set(np.flatnonzero(lab["failure_target"].to_numpy()))
    assert positives == set(range(100 - LOOKAHEAD_MIN, 100))
    # In-episode rows are flagged (for exclusion) and are never positives.
    assert set(np.flatnonzero(lab["in_failure"].to_numpy())) == episode
    assert not positives & episode


def test_short_blips_are_not_failure_episodes():
    df = _frame(100, bad={50, 51, 52})  # 3 bad minutes < 5 consecutive
    lab = label_failures(df)
    assert lab["failure_target"].sum() == 0
    assert lab["in_failure"].sum() == 0


def test_failure_labels_are_per_service():
    a = _frame(100, bad=set(range(60, 70)), service="a")
    b = _frame(100, service="b")
    lab = label_failures(pd.concat([a, b], ignore_index=True))
    assert lab["failure_target"].iloc[:100].sum() == LOOKAHEAD_MIN
    assert lab["failure_target"].iloc[100:].sum() == 0


# ─── Time-aligned lag features ─────────────────────────────────
def test_lags_are_time_aligned_despite_missing_rows():
    df = _frame(1500)
    # Drop a 30-minute block: row-count shifts would now be off by 30.
    df = df[~df.index.isin(range(700, 730))].reset_index(drop=True)
    out = build_feature_frame(df)
    last = out.iloc[-1]
    # rpm == minute index, so the 60-minute lag of minute 1499 is 1439.
    assert last["rpm_lag_1h"] == pytest.approx(1439.0)
    assert last["rpm_lag_6h"] == pytest.approx(1499.0 - 360)
    assert last["rpm_lag_24h"] == pytest.approx(1499.0 - 1440)


def test_long_gaps_leave_lags_missing_instead_of_wrong():
    df = _frame(200)
    df = df[~df.index.isin(range(100, 150))].reset_index(drop=True)
    out = build_feature_frame(df)
    row = out[out["window_start"] == T0 + timedelta(minutes=190)].iloc[0]
    # 60 min before minute 190 = minute 130 is inside the 50-min gap (> fill limit).
    assert np.isnan(row["rpm_lag_1h"])


# ─── Missing resource telemetry ─────────────────────────────────
def test_snapshot_row_keeps_missing_resources_as_nan():
    snap = {
        "service_id": str(uuid4()), "timestamp": T0.isoformat(), "request_count": 10,
        "response_time_mean": 1.0, "response_time_p95": 1.0, "response_time_p99": 1.0,
        "error_rate": 0.0, "cpu_usage_pct": None, "memory_usage_pct": None,
    }
    row = engineer_snapshot_row(snap)
    assert np.isnan(row["cpu_usage_pct"].iloc[0])
    assert np.isnan(row["memory_usage_pct"].iloc[0])


def test_missing_resources_are_imputed_to_training_mean():
    values = np.random.default_rng(0).normal(50, 10, (200, len(SNAPSHOT_FEATURE_COLUMNS)))
    train = pd.DataFrame(values, columns=SNAPSHOT_FEATURE_COLUMNS)
    train.loc[:20, "cpu_usage_pct"] = np.nan
    impute_with_train_means(train, [], ["cpu_usage_pct", "memory_usage_pct"])
    scaler = StandardScaler().fit(train.to_numpy())

    row = train.iloc[[0]].copy()
    row["cpu_usage_pct"] = np.nan
    row["memory_usage_pct"] = np.nan
    X = to_model_input(row, SNAPSHOT_FEATURE_COLUMNS, scaler)
    cpu_i = SNAPSHOT_FEATURE_COLUMNS.index("cpu_usage_pct")
    mem_i = SNAPSHOT_FEATURE_COLUMNS.index("memory_usage_pct")
    # Neutral after scaling — not the ~-5σ outlier that a literal 0 produced.
    assert X[0, cpu_i] == pytest.approx(0.0, abs=1e-9)
    assert X[0, mem_i] == pytest.approx(0.0, abs=1e-9)


def test_trained_anomaly_model_does_not_flag_normal_traffic_without_resources():
    if registry.get("anomaly") is None:
        pytest.skip("no trained anomaly artifact")
    snap = {
        "service_id": str(uuid4()), "timestamp": "2026-06-03T14:00:00+00:00",
        "request_count": 350, "response_time_mean": 60.0, "response_time_p95": 120.0,
        "response_time_p99": 180.0, "error_rate": 0.008,
    }
    r = client.post("/predict/anomaly", json={"service_id": snap["service_id"], "snapshot": snap})
    assert r.status_code == 200
    assert r.json()["is_anomaly"] is False


# ─── Health score ───────────────────────────────────────────────
def _health(**snapshot_overrides):
    snap = {
        "service_id": str(uuid4()), "timestamp": T0.isoformat(), "request_count": 100,
        "response_time_mean": 0.0, "response_time_p95": 0.0, "response_time_p99": 0.0,
        "error_rate": 0.0,
    }
    traffic = snapshot_overrides.pop("traffic_stability", None)
    snap.update(snapshot_overrides)
    body = {"service_id": snap["service_id"], "snapshot": snap}
    if traffic is not None:
        body["traffic_stability"] = traffic
    r = client.post("/score/health", json=body)
    assert r.status_code == 200
    return r.json()


def test_perfect_service_without_optional_signals_is_healthy():
    j = _health()
    assert j["score"] == pytest.approx(100.0)
    assert j["status"] == "healthy"
    assert j["components"]["traffic"] is None
    assert j["components"]["resource"] is None


def test_health_uses_traffic_and_resource_when_present():
    j = _health(traffic_stability=0.5, cpu_usage_pct=77.5, memory_usage_pct=10.0)
    # 0.3*1 + 0.3*1 + 0.2*0.5 + 0.2*0.5  (77.5% sits halfway between "fine" 60% and "full" 95%)
    assert j["score"] == pytest.approx(80.0)
    assert j["components"]["resource"] == pytest.approx(0.5)


# ─── Failure inference ─────────────────────────────────────────
def _history(n: int, bad_tail: int = 0) -> list[dict]:
    sid = str(uuid4())
    out = []
    for i in range(n):
        bad = i >= n - bad_tail
        out.append({
            "service_id": sid,
            "timestamp": (T0 + timedelta(minutes=i)).isoformat(),
            "request_count": 300 + (i % 60),
            "response_time_mean": 80.0, "response_time_p95": 150.0,
            "response_time_p99": 2600.0 if bad else 200.0,
            "error_rate": 0.2 if bad else 0.01,
        })
    return out


def test_ongoing_failure_is_reported_as_critical():
    hist = _history(40, bad_tail=5)
    r = client.post("/predict/failure", json={"service_id": hist[0]["service_id"], "history": hist})
    assert r.status_code == 200
    j = r.json()
    assert j["risk_level"] == "critical"
    assert j["failure_probability"] == 1.0
    assert j["contributing_features"][0]["feature"] == "ongoing_failure"


def test_trained_failure_returns_per_prediction_shap():
    if registry.get("failure") is None:
        pytest.skip("no trained failure artifact")
    hist = _history(1500)
    r = client.post("/predict/failure", json={"service_id": hist[0]["service_id"], "history": hist})
    assert r.status_code == 200, r.text
    contribs = r.json()["contributing_features"]
    assert 0 < len(contribs) <= 5
    assert {c["feature"] for c in contribs} <= set(FAILURE_FEATURE_COLUMNS)
    mags = [abs(c["contribution"]) for c in contribs]
    assert mags == sorted(mags, reverse=True)


def test_trend_features_match_between_training_and_serving():
    """The row built at inference equals the same minute built in training."""
    import pandas as pd

    from app.features import build_feature_frame, engineer_row

    n = 1500
    start = pd.Timestamp("2026-01-01", tz="UTC")
    history = [
        {
            "service_id": "svc",
            "window_start": start + pd.Timedelta(minutes=i),
            "request_count": 100,
            "rpm": 100.0,
            "response_time_mean": 50.0,
            "response_time_p95": 120.0,
            "response_time_p99": 180.0,
            # flat, then a ramp over the last ten minutes
            "error_rate": 0.01 + max(0, i - (n - 10)) * 0.005,
            "cpu_usage_pct": None,
            "memory_usage_pct": None,
        }
        for i in range(n)
    ]
    served = engineer_row(history, columns=FAILURE_FEATURE_COLUMNS)
    trained = build_feature_frame(pd.DataFrame(history)).iloc[[-1]][FAILURE_FEATURE_COLUMNS]
    pd.testing.assert_frame_equal(served.reset_index(drop=True), trained.reset_index(drop=True))
    assert served["error_rate_rise"].iloc[0] > 0.02
    assert pd.isna(served["cpu_usage_pct_rise"].iloc[0])  # optional, not an error
