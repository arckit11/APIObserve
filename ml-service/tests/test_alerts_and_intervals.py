"""Alert prioritizer training (replay + outcome labels) and traffic intervals."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest

from app.modules.alerts.train import (
    _rolling_alert_frequency,
    build_alert_dataset,
    outcome_label,
    simulate_alerts,
)
from app.modules.health.score import health_components, health_score, traffic_stability
from app.modules.traffic.train import apply_interval, relative_residuals

T0 = datetime(2026, 6, 1, tzinfo=UTC)
SID = "11111111-1111-1111-1111-111111111111"


def _service(n: int, p99: dict[int, float] | None = None, err: dict[int, float] | None = None,
             zero_traffic: set[int] = frozenset()) -> pd.DataFrame:
    p99 = p99 or {}
    err = err or {}
    return pd.DataFrame({
        "service_id": SID,
        "window_start": [T0 + timedelta(minutes=i) for i in range(n)],
        "request_count": [0 if i in zero_traffic else 100 for i in range(n)],
        "rpm": [0.0 if i in zero_traffic else 100.0 for i in range(n)],
        "response_time_mean": 50.0,
        "response_time_p95": 100.0,
        "response_time_p99": [p99.get(i, 200.0) for i in range(n)],
        "error_rate": [err.get(i, 0.01) for i in range(n)],
    })


# ─── Replay mirrors AlertingJob ─────────────────────────────────
def test_replay_opens_one_alert_per_breach_and_closes_on_recovery():
    df = _service(30, p99={i: 2500.0 for i in range(10, 17)})
    alerts = simulate_alerts(df)
    assert alerts == [{"open_pos": 10, "close_pos": 17, "trigger": "latency"}]


def test_latency_takes_precedence_and_error_alert_opens_separately():
    df = _service(30, p99={10: 2500.0, 11: 2500.0}, err={10: 0.3, 11: 0.3, 12: 0.3})
    alerts = simulate_alerts(df)
    assert [(a["trigger"], a["open_pos"], a["close_pos"]) for a in alerts] == [
        ("latency", 10, 13),
        ("error_rate", 12, 13),
    ]


def test_zero_traffic_windows_neither_open_nor_close():
    df = _service(30, p99={10: 2500.0, 12: 2500.0}, zero_traffic={11})
    alerts = simulate_alerts(df)
    assert len(alerts) == 1 and alerts[0]["close_pos"] == 13


# ─── Outcome labels ─────────────────────────────────────────────
@pytest.mark.parametrize(
    ("duration", "peak_err", "peak_p99", "pay", "expected"),
    [
        (2, 0.15, 2500, False, "low"),
        (4, 0.15, 2500, False, "medium"),
        (8, 0.15, 2500, False, "high"),
        (8, 0.30, 2500, False, "critical"),
        (8, 0.15, 4500, False, "critical"),
        (2, 0.15, 2500, True, "medium"),      # payment/auth escalates one level
        (8, 0.30, 2500, True, "critical"),    # capped at critical
    ],
)
def test_outcome_labels(duration, peak_err, peak_p99, pay, expected):
    assert outcome_label(duration, peak_err, peak_p99, pay) == expected


def test_labels_come_from_the_future_not_the_features():
    # Two alerts that look identical when they open, but one self-resolves
    # and one becomes an outage — they must get different labels.
    short = _service(60, p99={20: 2500.0, 21: 2500.0})
    long = _service(60, p99={20: 2500.0, **{i: 4500.0 for i in range(21, 35)}})
    a = build_alert_dataset(short).iloc[0]
    b = build_alert_dataset(long).iloc[0]
    assert a["current_health_score"] == pytest.approx(b["current_health_score"])
    assert (a["priority"], b["priority"]) == ("low", "critical")


def test_unresolved_alerts_are_not_labelled():
    df = _service(30, p99={i: 2500.0 for i in range(25, 30)})
    assert build_alert_dataset(df).empty


def test_alert_frequency_counts_prior_24h_on_same_service():
    other = str(uuid4())
    alerts = pd.DataFrame({
        "service_id": [SID, SID, SID, other],
        "window_start": [T0 + timedelta(hours=h) for h in (0, 5, 30, 6)],
    })
    assert _rolling_alert_frequency(alerts).tolist() == [0, 1, 0, 0]


# ─── Health scoring shared with training ───────────────────────
def test_traffic_stability_matches_dashboard_definition():
    assert traffic_stability([100] * 10) == pytest.approx(1.0)
    assert traffic_stability([100] * 5) is None
    assert traffic_stability([100, 108, 92, 105, 97] * 2) == pytest.approx(1.0)   # normal jitter is free
    spiky = [10, 200] * 5
    assert traffic_stability(spiky) == pytest.approx(0.0)
    mid = [60, 140] * 5                                                       # CV = 0.4
    assert traffic_stability(mid) == pytest.approx(1 - (0.4 - 0.15) / 0.65)


def test_health_score_ignores_nan_resources():
    comps = health_components(0.0, 0.0, None, float("nan"), None)
    assert comps["resource"] is None
    assert health_score(comps) == pytest.approx(100.0)


# ─── Traffic prediction intervals ──────────────────────────────
def test_interval_is_relative_and_non_negative():
    lo, hi = apply_interval(200.0, -0.1, 0.15)
    assert (lo, hi) == pytest.approx((180.0, 230.0))
    assert apply_interval(0.5, -2.0, 0.1)[0] == 0.0


def test_conformal_quantiles_reach_nominal_coverage():
    rng = np.random.default_rng(0)
    y_pred = rng.uniform(100, 1000, 20_000)
    y = y_pred * (1 + rng.normal(0, 0.1, y_pred.size))
    cal, test = slice(0, 10_000), slice(10_000, None)
    rel = relative_residuals(y[cal], y_pred[cal])
    q_lo, q_hi = np.quantile(rel, 0.05), np.quantile(rel, 0.95)
    inside = (y[test] >= y_pred[test] * (1 + q_lo)) & (y[test] <= y_pred[test] * (1 + q_hi))
    assert inside.mean() == pytest.approx(0.90, abs=0.01)


def test_anomaly_label_free_retrain_keeps_previous_contamination(tmp_path, monkeypatch):
    from app.modules.anomaly import train as anomaly_train

    monkeypatch.setattr(
        anomaly_train.registry, "get",
        lambda module, model_dir=None: {"meta": {"hyperparams": {"contamination": 0.02}}},
    )
    assert anomaly_train._previous_contamination(tmp_path) == 0.02
    monkeypatch.setattr(anomaly_train.registry, "get", lambda module, model_dir=None: None)
    assert anomaly_train._previous_contamination(tmp_path) is None
    monkeypatch.setattr(
        anomaly_train.registry, "get",
        lambda module, model_dir=None: {"meta": {"hyperparams": {"contamination": "auto"}}},
    )
    assert anomaly_train._previous_contamination(tmp_path) is None


def test_anomaly_contamination_is_not_tuned_on_fit_rows():
    """Labels only in the fit slice leave nothing to tune on."""
    import numpy as np
    import pandas as pd

    from app.modules.anomaly import train as anomaly_train

    rng = np.random.default_rng(0)
    n = 1000
    frame = pd.DataFrame(rng.normal(size=(n, len(anomaly_train.SNAPSHOT_FEATURE_COLUMNS))),
                         columns=anomaly_train.SNAPSHOT_FEATURE_COLUMNS)
    frame["window_start"] = pd.date_range("2026-01-01", periods=n, freq="1min", tz="UTC")

    frame["is_anomaly"] = 0
    frame.loc[:99, "is_anomaly"] = 1  # fit slice only (first 85%)
    assert anomaly_train._tune_contamination(frame) is None

    frame.loc[900:949, "is_anomaly"] = 1  # now the validation slice has some
    contamination, f1 = anomaly_train._tune_contamination(frame)
    assert contamination in anomaly_train.CONTAMINATION_GRID
    assert 0.0 <= f1 <= 1.0


def test_anomaly_score_is_centred_on_the_decision_boundary():
    from app.modules.anomaly.router import _score_to_zero_one

    offset = -0.6
    assert _score_to_zero_one(offset, offset) == pytest.approx(0.5)
    assert _score_to_zero_one(-0.4, offset) < 0.2      # typical normal window
    assert _score_to_zero_one(-0.8, offset) > 0.8      # clearly anomalous
    assert _score_to_zero_one(-0.3, offset) < _score_to_zero_one(-0.5, offset)  # monotone
    assert 0.0 <= _score_to_zero_one(-50, offset) <= 1.0


def test_resource_component_ignores_normal_utilisation():
    assert health_components(0, 0, None, 30.0, 25.0)["resource"] == pytest.approx(1.0)
    assert health_components(0, 0, None, 60.0, 10.0)["resource"] == pytest.approx(1.0)
    assert health_components(0, 0, None, 95.0, 10.0)["resource"] == pytest.approx(0.0)
    mid = health_components(0, 0, None, 10.0, 77.5)["resource"]
    assert mid == pytest.approx(0.5)
