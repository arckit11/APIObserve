"""Train the Alert Prioritization module (Random Forest).

Goal: at the moment an alert opens, predict how much it will matter.

Alerts
------
Training alerts are produced by replaying the Analytics Service's
``AlertingJob`` over historical 1-minute metrics, so they have the same
semantics as live alerts: one alert per (service, trigger) while open,
latency taking precedence over error rate, closed by the first window with
traffic that is back under both thresholds.

Features (known at open time — identical to what the Dashboard sends)
--------------------------------------------------------------------
- triggering metric (one-hot)
- UTC hour the alert opened
- alerts on the same service opened in the preceding 24h
- current health score (Module 4 formula, traffic stability from the last
  hour; no resource telemetry, which live metrics do not carry)
- failure prediction active: the trained failure model, evaluated one
  minute before the alert, is at/above its decision threshold
- payment/auth service (by name)

Labels (outcome-based, paper §IV-F — observed AFTER open, never a feature)
--------------------------------------------------------------------------
- low:      auto-resolved within 3 minutes
- medium:   resolved before becoming a confirmed failure (< 5 minutes)
- high:     confirmed failure (breach sustained >= 5 consecutive minutes)
- critical: confirmed failure that is outage-grade (peak error rate > 20%
            or peak P99 > 4s)
- payment/auth services are escalated one level (business impact).

Because labels come from the future, the model must genuinely predict them;
it cannot just re-learn a rule over its own inputs. Operator-assigned
priorities (``alerts.metadata.priority_source = 'operator'``) are added as
extra, up-weighted training examples when available.
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, f1_score, precision_score, recall_score
from sklearn.preprocessing import LabelEncoder

from app.features import utc_datetime64
from app.modules.health.score import health_components, health_score, traffic_stability
from app.training import registry

logger = logging.getLogger(__name__)

# Feature columns — match AlertContext in the OpenAPI spec; stable order shared
# by training and inference (router._context_to_row).
ALERT_FEATURES = [
    "triggering_metric_latency",
    "triggering_metric_error_rate",
    "triggering_metric_availability",
    "hour_of_day",
    "alert_frequency_24h",
    "current_health_score",
    "failure_prediction_active",
    "service_is_payment_or_auth",
]

PRIORITY_LABELS = ["low", "medium", "high", "critical"]
PAYMENT_AUTH_KEYWORDS = ("payment", "pay", "auth", "billing")

# AlertingJob thresholds (AlertingJob.java).
P99_THRESHOLD_MS = 2000.0
ERROR_RATE_THRESHOLD = 0.10

# Outcome thresholds.
TRANSIENT_MAX_MINUTES = 3
CONFIRMED_FAILURE_MINUTES = 5
OUTAGE_ERROR_RATE = 0.20
OUTAGE_P99_MS = 4000.0

STABILITY_WINDOW = 60          # minutes of history the Dashboard uses
OPERATOR_LABEL_WEIGHT = 5.0


def _is_payment_or_auth(service_name: str | None) -> bool:
    n = (service_name or "").lower()
    return any(k in n for k in PAYMENT_AUTH_KEYWORDS)


# ─── Alert replay ───────────────────────────────────────────────
def simulate_alerts(group: pd.DataFrame) -> list[dict]:
    """Replay AlertingJob over one service's rows (sorted by window_start).

    Returns one dict per opened alert with ``open_pos`` / ``close_pos``
    (positional indexes into ``group``; close_pos = len(group) if never
    closed) and ``trigger``.
    """
    p99 = group["response_time_p99"].to_numpy(dtype=float)
    err = group["error_rate"].to_numpy(dtype=float)
    traffic = group["request_count"].to_numpy(dtype=float) > 0

    alerts: list[dict] = []
    open_by_trigger: dict[str, dict] = {}
    for i in range(len(group)):
        if not traffic[i]:
            continue  # AlertingJob only evaluates windows with traffic
        if p99[i] > P99_THRESHOLD_MS:
            trigger = "latency"
        elif err[i] > ERROR_RATE_THRESHOLD:
            trigger = "error_rate"
        else:
            trigger = None
            for a in open_by_trigger.values():
                a["close_pos"] = i
            open_by_trigger.clear()
        if trigger and trigger not in open_by_trigger:
            a = {"open_pos": i, "close_pos": len(group), "trigger": trigger}
            open_by_trigger[trigger] = a
            alerts.append(a)
    return alerts


def outcome_label(
    duration_min: int, peak_err: float, peak_p99: float, payment_or_auth: bool
) -> str:
    if duration_min <= TRANSIENT_MAX_MINUTES:
        base = "low"
    elif duration_min < CONFIRMED_FAILURE_MINUTES:
        base = "medium"
    elif peak_err > OUTAGE_ERROR_RATE or peak_p99 > OUTAGE_P99_MS:
        base = "critical"
    else:
        base = "high"
    if payment_or_auth:
        return PRIORITY_LABELS[min(PRIORITY_LABELS.index(base) + 1, len(PRIORITY_LABELS) - 1)]
    return base


def _failure_active_flags(df: pd.DataFrame) -> pd.Series | None:
    """Per-row "failure model says high risk" flag, or None if no model."""
    bundle = registry.get("failure")
    if bundle is None:
        return None
    from app.features import build_feature_frame, required_columns, to_model_input

    feats = build_feature_frame(df)
    cols = bundle["feature_cols"]
    ok = feats[required_columns(cols)].notna().all(axis=1)
    flags = pd.Series(False, index=feats.index)
    if ok.any():
        X = to_model_input(feats.loc[ok, cols], cols, bundle["scaler"])
        proba = bundle["model"].predict_proba(X)[:, 1]
        threshold = float(bundle["meta"]["hyperparams"].get("decision_threshold", 0.5))
        flags.loc[ok] = proba >= threshold
    # Key by (service_id, window_start) so callers can look rows up.
    return pd.Series(
        flags.to_numpy(),
        index=pd.MultiIndex.from_arrays([feats["service_id"], feats["window_start"]]),
    )


def _context_at(group: pd.DataFrame, pos: int, service_name: str | None) -> dict:
    """Features available when an alert opens at positional index ``pos``."""
    row = group.iloc[pos]
    lo = max(0, pos - STABILITY_WINDOW + 1)
    comps = health_components(
        error_rate=row["error_rate"],
        p99_ms=row["response_time_p99"],
        traffic_stability=traffic_stability(group["request_count"].iloc[lo : pos + 1]),
    )
    return {
        "service_id": row["service_id"],
        "window_start": row["window_start"],
        "hour_of_day": int(pd.Timestamp(row["window_start"]).tz_convert("UTC").hour),
        "current_health_score": health_score(comps),
        "service_is_payment_or_auth": _is_payment_or_auth(service_name),
    }


def build_alert_dataset(
    df: pd.DataFrame, service_names: dict[str, str] | None = None
) -> pd.DataFrame:
    """Replay alerting over ``df`` and return one feature+label row per alert."""
    service_names = service_names or {}
    df = df.sort_values(["service_id", "window_start"]).reset_index(drop=True)
    failure_flags = _failure_active_flags(df)

    rows: list[dict] = []
    for sid, group in df.groupby("service_id", sort=False):
        group = group.reset_index(drop=True)
        name = service_names.get(str(sid))
        if name is None and "service_name" in group.columns:
            name = group["service_name"].iloc[0]
        p99 = group["response_time_p99"].to_numpy(dtype=float)
        err = group["error_rate"].to_numpy(dtype=float)
        for a in simulate_alerts(group):
            o, c = a["open_pos"], a["close_pos"]
            if c >= len(group):
                continue  # outcome not yet observed — can't label
            ctx = _context_at(group, o, name)
            ctx["triggering_metric"] = a["trigger"]
            prev_ts = group["window_start"].iloc[o - 1] if o > 0 else None
            ctx["failure_prediction_active"] = bool(
                failure_flags is not None
                and prev_ts is not None
                and failure_flags.get((str(sid), prev_ts), False)
            )
            ctx["priority"] = outcome_label(
                duration_min=c - o,
                peak_err=float(err[o:c].max()),
                peak_p99=float(p99[o:c].max()),
                payment_or_auth=ctx["service_is_payment_or_auth"],
            )
            rows.append(ctx)

    alerts = pd.DataFrame(rows)
    if alerts.empty:
        return alerts
    alerts["alert_frequency_24h"] = _rolling_alert_frequency(alerts)
    alerts["source"] = "replay"
    return alerts


def _rolling_alert_frequency(alerts: pd.DataFrame) -> pd.Series:
    """Alerts on the same service opened in the preceding 24h (excluding self)."""
    out = pd.Series(0, index=alerts.index, dtype=int)
    for _, g in alerts.groupby("service_id", sort=False):
        ts = utc_datetime64(g["window_start"])
        order = np.argsort(ts, kind="stable")
        ts_sorted = ts[order]
        lo = np.searchsorted(ts_sorted, ts_sorted - np.timedelta64(24, "h"), side="left")
        counts = np.arange(len(ts_sorted)) - lo
        out.loc[g.index[order]] = counts
    return out


def _one_hot(alerts: pd.DataFrame) -> pd.DataFrame:
    for metric in ("latency", "error_rate", "availability"):
        alerts[f"triggering_metric_{metric}"] = (alerts["triggering_metric"] == metric).astype(int)
    return alerts


# ─── DB context (service names, operator labels) ───────────────
def _load_db_context() -> tuple[dict[str, str], pd.DataFrame]:
    """Service names and operator-labelled alerts; empty if the DB is unreachable."""
    try:
        import psycopg

        from app.config import settings

        with psycopg.connect(settings.pg_dsn, connect_timeout=5) as conn, conn.cursor() as cur:
            cur.execute("SELECT id, name FROM services")
            names = {str(r[0]): r[1] for r in cur.fetchall()}
            cur.execute(
                """
                SELECT service_id, triggering_metric, opened_at, priority
                FROM alerts
                WHERE priority IS NOT NULL
                  AND metadata->>'priority_source' = 'operator'
                """
            )
            labelled = pd.DataFrame(
                cur.fetchall(),
                columns=["service_id", "triggering_metric", "opened_at", "priority"],
            )
        labelled["service_id"] = labelled["service_id"].astype(str)
        return names, labelled
    except Exception as e:
        logger.warning("Alert trainer: DB context unavailable (%s); using replay labels only", e)
        return {}, pd.DataFrame()


def _operator_examples(df: pd.DataFrame, labelled: pd.DataFrame,
                       names: dict[str, str], replay: pd.DataFrame) -> pd.DataFrame:
    """Rebuild open-time features for operator-labelled alerts."""
    if labelled.empty:
        return pd.DataFrame()
    df = df.sort_values(["service_id", "window_start"]).reset_index(drop=True)
    rows = []
    for _, lab in labelled.iterrows():
        group = df[df["service_id"] == lab["service_id"]].reset_index(drop=True)
        if group.empty:
            continue
        opened = pd.Timestamp(lab["opened_at"]).tz_convert("UTC").floor("min")
        pos = int(group["window_start"].searchsorted(opened, side="right")) - 1
        if pos < 0:
            continue
        ctx = _context_at(group, pos, names.get(lab["service_id"]))
        ctx["triggering_metric"] = lab["triggering_metric"]
        ctx["failure_prediction_active"] = False
        ctx["priority"] = lab["priority"]
        ctx["window_start"] = opened
        prior = replay[(replay["service_id"] == lab["service_id"])
                       & (replay["window_start"] < opened)
                       & (replay["window_start"] >= opened - pd.Timedelta(hours=24))]
        ctx["alert_frequency_24h"] = len(prior)
        ctx["source"] = "operator"
        rows.append(ctx)
    return pd.DataFrame(rows)


def _rule_baseline(alerts: pd.DataFrame) -> np.ndarray:
    """The heuristic fallback used when no model is loaded (router._heuristic)."""
    from app.modules.alerts.router import _heuristic
    from app.schemas import AlertContext

    out = []
    for _, r in alerts.iterrows():
        ctx = AlertContext(
            service_id=r["service_id"],
            triggering_metric=r["triggering_metric"],
            hour_of_day=int(r["hour_of_day"]),
            alert_frequency_24h=int(r["alert_frequency_24h"]),
            current_health_score=float(r["current_health_score"]),
            failure_prediction_active=bool(r["failure_prediction_active"]),
            service_is_payment_or_auth=bool(r["service_is_payment_or_auth"]),
        )
        out.append(_heuristic(ctx)[0])
    return np.array(out)


def train(df: pd.DataFrame, model_dir: Path) -> dict:
    names, labelled = _load_db_context()
    alerts = build_alert_dataset(df, names)
    if alerts.empty:
        raise RuntimeError(
            "No alerts in the training window. Extend --days or increase "
            "fault-injection rates in the synthetic generator."
        )
    operator = _operator_examples(df, labelled, names, alerts)
    if not operator.empty:
        alerts = pd.concat([alerts, operator], ignore_index=True)
    alerts = _one_hot(alerts)

    # Chronological split.
    alerts = alerts.sort_values("window_start").reset_index(drop=True)
    cut = int(len(alerts) * 0.8)
    train_df = alerts.iloc[:cut]
    test_df = alerts.iloc[cut:] if cut < len(alerts) else alerts.iloc[:0]

    le = LabelEncoder().fit(PRIORITY_LABELS)
    X_train = train_df[ALERT_FEATURES].to_numpy(dtype=float)
    y_train = le.transform(train_df["priority"])
    weights = np.where(train_df["source"] == "operator", OPERATOR_LABEL_WEIGHT, 1.0)

    hyperparams = dict(
        n_estimators=300,
        max_depth=10,
        min_samples_leaf=3,
        class_weight="balanced",
        n_jobs=-1,
        random_state=42,
    )
    model = RandomForestClassifier(**hyperparams)
    model.fit(X_train, y_train, sample_weight=weights)

    metrics: dict[str, float] = {
        "n_train_alerts": float(len(train_df)),
        "n_test_alerts": float(len(test_df)),
        "n_operator_labels": float(len(operator)),
    }
    for label in PRIORITY_LABELS:
        metrics[f"count_{label}"] = float((train_df["priority"] == label).sum())
    if not test_df.empty:
        y_test = test_df["priority"].to_numpy()
        preds = le.inverse_transform(model.predict(test_df[ALERT_FEATURES].to_numpy(dtype=float)))
        rules = _rule_baseline(test_df)
        macro = {"average": "macro", "zero_division": 0}
        metrics.update({
            "accuracy": float(accuracy_score(y_test, preds)),
            "precision_macro": float(precision_score(y_test, preds, **macro)),
            "recall_macro": float(recall_score(y_test, preds, **macro)),
            "f1_macro": float(f1_score(y_test, preds, **macro)),
            # Same test alerts, scored by the rule-based fallback — the bar
            # the model has to clear to be worth deploying.
            "rule_baseline_accuracy": float(accuracy_score(y_test, rules)),
            "rule_baseline_f1_macro": float(f1_score(y_test, rules, **macro)),
        })

    meta = registry.save(
        module="alerts",
        model={"clf": model, "label_encoder": le},
        scaler=None,
        feature_cols=ALERT_FEATURES,
        metrics=metrics,
        hyperparams=hyperparams,
        training_rows=len(train_df),
        algorithm="sklearn.ensemble.RandomForestClassifier",
        model_dir=model_dir,
    )
    return {
        "model_version": meta["version"],
        "training_rows": meta["training_rows"],
        "metrics": metrics,
    }
