"""Reproduce every model number in ``results-section.tex``.

Runs the production trainers on freshly generated synthetic data (no database,
no live traffic), for several generator seeds, and scores a simple baseline on
exactly the same test rows as each model.

From the repository root::

    docker compose build ml-service
    docker run --rm --user "$(id -u):$(id -g)" \
        -v "$PWD/ml-service:/src/ml:ro" -v "$PWD/synthetic-data:/src/syn:ro" \
        -v "$PWD/docs/paper:/paper" -e PYTHONPATH=/src/ml:/src/syn \
        -e ML_RECORD_TRAINING_RUNS=false -w /tmp \
        ai-api-observability-platform-main-ml-service python /paper/evaluate.py

Writes ``results.json`` next to this file and prints mean +/- sample std.
"""
from __future__ import annotations

import json
import tempfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from app.config import settings
from app.features import (
    FEATURE_COLUMNS,
    SNAPSHOT_FEATURE_COLUMNS,
    build_feature_frame,
    build_snapshot_feature_frame,
    required_columns,
)
from app.modules.alerts import train as alerts
from app.modules.anomaly import train as anomaly
from app.modules.failure import train as failure
from app.modules.traffic import train as traffic
from synthetic_data.generator import (
    DEFAULT_PROFILES,
    _diurnal_multiplier,
    _weekly_multiplier,
    default_injection_plan,
    simulate_service,
)

SEEDS = (42, 43, 44, 45, 46)
DAYS = 30
START = datetime(2026, 11, 1, tzinfo=UTC)  # fixed, so hour/weekday do not drift
NAMES = {str(p.service_id): p.name for p in DEFAULT_PROFILES}
PROFILES = {str(p.service_id): p for p in DEFAULT_PROFILES}


def generate(seed: int, precursors: bool = True) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    kwargs = {} if precursors else {"precursor_probability": 0.0}
    plan = default_injection_plan(DEFAULT_PROFILES, START, DAYS, seed=seed, **kwargs)
    df = pd.concat(
        [simulate_service(p, START, DAYS, plan, seed) for p in DEFAULT_PROFILES],
        ignore_index=True,
    )
    for col in ("window_start", "window_end"):
        df[col] = pd.to_datetime(df[col], utc=True)
    labels = df[["service_id", "window_start", "is_anomaly", "is_failure_window"]].copy()
    counts = {
        "rows": len(df),
        "anomaly_episodes": len(plan.anomalies),
        "failure_episodes": len(plan.failures),
        "transient_spikes": len(plan.transients),
    }
    return df.drop(columns=["is_anomaly", "is_failure_window"]), labels, counts


# ─── baselines, each scored on the model's own test rows ───────
def traffic_baselines(df: pd.DataFrame) -> dict:
    eng = traffic._make_targets(build_feature_frame(df), traffic.HORIZONS_MIN)
    targets = [f"target_{h}" for h in traffic.HORIZONS_MIN]
    eng = eng.sort_values(["service_id", "window_start"]).reset_index(drop=True)
    # rpm one day before the target minute
    for h in traffic.HORIZONS_MIN:
        eng[f"seasonal_{h}"] = eng.groupby("service_id")["rpm"].shift(1440 - h)
    eng = eng.dropna(subset=required_columns(FEATURE_COLUMNS) + targets).reset_index(drop=True)
    _, test = traffic._chronological_split(eng)

    out = {}
    base = test["service_id"].map(lambda s: PROFILES[s].baseline_rpm).to_numpy()
    amp = test["service_id"].map(lambda s: PROFILES[s].diurnal_amplitude).to_numpy()
    weekend = test["service_id"].map(lambda s: PROFILES[s].weekend_factor).to_numpy()
    for h in traffic.HORIZONS_MIN:
        y = test[f"target_{h}"].to_numpy()
        at = test["window_start"] + pd.Timedelta(minutes=h)
        noiseless = (
            base
            * _diurnal_multiplier(at.dt.hour.to_numpy(dtype=float), amp)
            * _weekly_multiplier(at.dt.dayofweek.to_numpy(dtype=float), weekend)
        )
        seasonal = test[f"seasonal_{h}"].to_numpy()
        ok = ~np.isnan(seasonal)
        out[f"persistence_mape_h{h}"] = float(np.mean(np.abs(y - test["rpm"].to_numpy()) / y))
        out[f"seasonal_mape_h{h}"] = float(np.mean(np.abs(y[ok] - seasonal[ok]) / y[ok]))
        out[f"noise_floor_mape_h{h}"] = float(np.mean(np.abs(y - noiseless) / y))
    return out


def failure_baseline(df: pd.DataFrame) -> dict:
    """Score a minute by how close it already is to the alert thresholds."""
    eng = build_feature_frame(df)
    eng = eng.join(failure.label_failures(eng))
    eng = eng[~eng["in_failure"]]
    eng = eng.dropna(subset=required_columns(FEATURE_COLUMNS)).reset_index(drop=True)
    full, test = failure._chronological_split(eng, failure.TEST_FRAC)
    _, val = failure._chronological_split(full, failure.VAL_FRAC_OF_TRAIN)

    def score(f: pd.DataFrame) -> np.ndarray:
        return np.maximum(
            f["response_time_p99"].to_numpy() / failure.FAILURE_P99_MS,
            f["error_rate"].to_numpy() / failure.FAILURE_ERROR_RATE,
        )

    y_val, y_test = val["failure_target"].to_numpy(), test["failure_target"].to_numpy()
    s_val, s_test = score(val), score(test)
    grid = np.unique(np.quantile(s_val, np.linspace(0.5, 0.999, 200)))
    best = max(grid, key=lambda t: _fbeta(y_val, s_val >= t, 1.5))
    pred = s_test >= best
    return {
        "prevalence": float(y_test.mean()),
        "precision": float(precision_score(y_test, pred, zero_division=0)),
        "recall": float(recall_score(y_test, pred, zero_division=0)),
        "f1": float(f1_score(y_test, pred, zero_division=0)),
        "roc_auc": float(roc_auc_score(y_test, s_test)),
        "pr_auc": float(average_precision_score(y_test, s_test)),
    }


def _fbeta(y: np.ndarray, pred: np.ndarray, beta: float) -> float:
    tp = float(np.sum(pred & (y == 1)))
    if tp == 0:
        return 0.0
    p, r = tp / pred.sum(), tp / y.sum()
    return (1 + beta**2) * p * r / (beta**2 * p + r)


def anomaly_extras(df: pd.DataFrame, labels: pd.DataFrame, bundle: dict) -> dict:
    """Threshold-rule baseline, and where the forest's false positives come from."""
    eng = build_snapshot_feature_frame(df)
    eng = eng.dropna(subset=required_columns(SNAPSHOT_FEATURE_COLUMNS)).reset_index(drop=True)
    eng = eng.merge(labels, on=["service_id", "window_start"], how="left")
    train, test = anomaly._chronological_split(eng, test_frac=anomaly.TEST_FRAC)
    y = test["is_anomaly"].astype(int).to_numpy()

    rule = (
        (test["response_time_p99"] > failure.FAILURE_P99_MS)
        | (test["error_rate"] > failure.FAILURE_ERROR_RATE)
    ).to_numpy()

    x = test[SNAPSHOT_FEATURE_COLUMNS].copy()
    for c in ("cpu_usage_pct", "memory_usage_pct"):
        mean = train[c].mean()
        x[c] = x[c].fillna(0.0 if pd.isna(mean) else mean)
    pred = bundle["model"].predict(bundle["scaler"].transform(x.values)) == -1
    false_pos = pred & (y == 0)
    in_failure = test["is_failure_window"].to_numpy(dtype=bool)
    return {
        "rule_precision": float(precision_score(y, rule, zero_division=0)),
        "rule_recall": float(recall_score(y, rule, zero_division=0)),
        "rule_f1": float(f1_score(y, rule, zero_division=0)),
        "rule_fpr": float((rule & (y == 0)).sum() / (y == 0).sum()),
        "share_of_false_positives_in_failures": float(in_failure[false_pos].mean()),
        "check_precision": float(precision_score(y, pred, zero_division=0)),
    }


# ─── one seed ──────────────────────────────────────────────────
def run_seed(seed: int) -> dict:
    result: dict = {}
    for variant in ("full", "no_cpu_memory", "no_precursors"):
        df, labels, counts = generate(seed, precursors=variant != "no_precursors")
        if variant == "no_cpu_memory":
            df[["cpu_usage_pct", "memory_usage_pct"]] = np.nan

        model_dir = Path(tempfile.mkdtemp())
        settings.model_dir = model_dir
        anomaly._load_labels = lambda labels=labels: labels
        alerts._load_db_context = lambda: (NAMES, pd.DataFrame())

        out = {"counts": counts}
        out["failure"] = failure.train(df, model_dir)["metrics"]
        out["failure_baseline"] = failure_baseline(df)
        if variant != "no_precursors":  # precursors only matter to failure prediction
            out["anomaly"] = anomaly.train(df, model_dir)["metrics"]
        if variant == "full":
            out["anomaly_extras"] = anomaly_extras(
                df, labels, anomaly.registry.get("anomaly", model_dir)
            )
            assert abs(out["anomaly_extras"]["check_precision"]
                       - out["anomaly"]["holdout_precision"]) < 1e-9, "test rows differ"
            out["traffic"] = traffic.train(df, model_dir)["metrics"]
            out["traffic_baselines"] = traffic_baselines(df)
            out["alerts"] = alerts.train(df, model_dir)["metrics"]
        result[variant] = out
        print(f"seed {seed} {variant} done", flush=True)
    return result


def summarise(per_seed: dict) -> dict:
    collected: dict = defaultdict(list)
    for res in per_seed.values():
        for variant, groups in res.items():
            for group, metrics in groups.items():
                for name, value in metrics.items():
                    collected[f"{variant}.{group}.{name}"].append(value)
    return {
        k: {"mean": float(np.mean(v)), "std": float(np.std(v, ddof=1)),
            "min": float(np.min(v)), "max": float(np.max(v))}
        for k, v in collected.items()
    }


def main() -> None:
    per_seed = {seed: run_seed(seed) for seed in SEEDS}
    summary = summarise(per_seed)
    import sklearn
    import xgboost

    out = {
        "seeds": SEEDS,
        "days": DAYS,
        "start": START.isoformat(),
        "library_versions": {"scikit-learn": sklearn.__version__, "xgboost": xgboost.__version__},
        "summary": summary,
        "per_seed": per_seed,
    }
    Path(__file__).with_name("results.json").write_text(json.dumps(out, indent=1))
    for k, v in summary.items():
        print(f"{k:60s} {v['mean']:10.4f} +/- {v['std']:.4f}")


if __name__ == "__main__":
    main()
