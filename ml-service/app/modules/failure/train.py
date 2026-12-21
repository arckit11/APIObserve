"""Train the Failure Prediction module.

Target: will a failure episode START within the next 30 minutes?

Failure definition (paper §IV-C): P99 latency > 2s OR error rate > 10% for
5+ consecutive one-minute windows. The episode *onset* is the first window
of such a run.

Labelling
---------
- Positive: a healthy row whose timestamp is within LOOKAHEAD_MIN minutes
  before an onset.
- Rows *inside* a failure episode are dropped from training and evaluation:
  "will a failure start soon?" is undefined while one is ongoing, and keeping
  them lets the model score well by detecting the current failure instead of
  forecasting it. Inference handles ongoing failures with an explicit rule
  (see ``ongoing_failure`` in the router).

Evaluation
----------
Chronological split: fit (68%) → validation (12%) → test (20%). The
recall-weighted decision threshold is tuned on validation only; test
metrics are reported at that threshold, so they are an unbiased estimate.

Features are the sequence features plus the recent level and rise of the
health signals (``TREND_COLUMNS``).

XGBoost Classifier with ``scale_pos_weight`` = sqrt(|neg| / |pos|) to handle
the class imbalance introduced by rare failure events.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    fbeta_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.preprocessing import StandardScaler
from xgboost import XGBClassifier

from app.features import (
    FAILURE_FEATURE_COLUMNS,
    OPTIONAL_COLUMNS,
    build_feature_frame,
    impute_with_train_means,
    required_columns,
    utc_datetime64,
)
from app.training import registry

FAILURE_P99_MS = 2000.0
FAILURE_ERROR_RATE = 0.10
FAILURE_MIN_CONSECUTIVE = 5
# 30-min lead-up aligned with API schema horizon_minutes=30
LOOKAHEAD_MIN = 30

TEST_FRAC = 0.20
VAL_FRAC_OF_TRAIN = 0.15
THRESHOLD_GRID = np.round(np.arange(0.05, 0.951, 0.05), 2)


def is_bad_window(p99: np.ndarray | pd.Series, error_rate: np.ndarray | pd.Series) -> np.ndarray:
    return (np.asarray(p99, dtype=float) > FAILURE_P99_MS) | (
        np.asarray(error_rate, dtype=float) > FAILURE_ERROR_RATE
    )


def _episode_mask(bad: np.ndarray) -> np.ndarray:
    """True for rows that belong to a run of >= FAILURE_MIN_CONSECUTIVE bad rows."""
    if len(bad) == 0:
        return bad.astype(bool)
    run_id = np.concatenate([[0], np.cumsum(bad[1:] != bad[:-1])])
    run_len = np.bincount(run_id)[run_id]
    return bad & (run_len >= FAILURE_MIN_CONSECUTIVE)


def label_failures(df: pd.DataFrame) -> pd.DataFrame:
    """Return ``failure_target`` and ``in_failure`` columns aligned to ``df.index``.

    ``df`` must contain service_id, window_start, response_time_p99 and
    error_rate. Rows need not be sorted.
    """
    target = pd.Series(0, index=df.index, dtype=int, name="failure_target")
    in_failure = pd.Series(False, index=df.index, dtype=bool, name="in_failure")
    lookahead = np.timedelta64(LOOKAHEAD_MIN, "m")

    for _, group in df.groupby("service_id", sort=False):
        group = group.sort_values("window_start")
        ts = utc_datetime64(group["window_start"])
        bad = is_bad_window(group["response_time_p99"], group["error_rate"])
        episode = _episode_mask(bad)
        onset = episode & ~np.concatenate([[False], episode[:-1]])

        onset_ts = ts[onset]
        if len(onset_ts):
            # Next onset strictly after each row.
            nxt = np.searchsorted(onset_ts, ts, side="right")
            has_next = nxt < len(onset_ts)
            delta = np.full(len(ts), np.timedelta64(10**9, "m"), dtype="timedelta64[m]")
            delta[has_next] = (onset_ts[nxt[has_next]] - ts[has_next]).astype("timedelta64[m]")
            positive = has_next & (delta <= lookahead) & ~episode
            target.loc[group.index] = positive.astype(int)
        in_failure.loc[group.index] = episode

    return pd.DataFrame({"failure_target": target, "in_failure": in_failure})


def _chronological_split(df: pd.DataFrame, test_frac: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    df = df.sort_values("window_start").reset_index(drop=True)
    cut = int(len(df) * (1.0 - test_frac))
    return df.iloc[:cut].copy(), df.iloc[cut:].copy()


def _tune_threshold(y: np.ndarray, proba: np.ndarray) -> float:
    """Pick the threshold maximising F1.5 (recall-weighted, paper §IV-C)."""
    if y.sum() == 0:
        return 0.5
    best_threshold, best_score = 0.5, -1.0
    for t in THRESHOLD_GRID:
        preds = (proba >= t).astype(int)
        if preds.sum() == 0:
            continue
        score = fbeta_score(y, preds, beta=1.5, zero_division=0)
        if score > best_score:
            best_score, best_threshold = score, float(t)
    return best_threshold


def train(df: pd.DataFrame, model_dir: Path) -> dict:
    engineered = build_feature_frame(df)
    engineered = engineered.join(label_failures(engineered))

    n_in_failure = int(engineered["in_failure"].sum())
    engineered = engineered[~engineered["in_failure"]]
    engineered = engineered.dropna(subset=required_columns(FAILURE_FEATURE_COLUMNS)).reset_index(drop=True)
    if engineered.empty:
        raise RuntimeError(
            "No usable rows after feature engineering. Extend the history "
            "window (--days) so that lag_24h features are populated."
        )

    train_full, test_df = _chronological_split(engineered, TEST_FRAC)
    fit_df, val_df = _chronological_split(train_full, VAL_FRAC_OF_TRAIN)
    impute_with_train_means(fit_df, [val_df, test_df], OPTIONAL_COLUMNS)

    X_fit = fit_df[FAILURE_FEATURE_COLUMNS].to_numpy(dtype=float)
    X_val = val_df[FAILURE_FEATURE_COLUMNS].to_numpy(dtype=float)
    X_test = test_df[FAILURE_FEATURE_COLUMNS].to_numpy(dtype=float)
    y_fit = fit_df["failure_target"].to_numpy()
    y_val = val_df["failure_target"].to_numpy()
    y_test = test_df["failure_target"].to_numpy()

    scaler = StandardScaler()
    X_fit_s = scaler.fit_transform(X_fit)
    X_val_s = scaler.transform(X_val)
    X_test_s = scaler.transform(X_test)

    n_pos = max(1, int(y_fit.sum()))
    n_neg = max(1, int(len(y_fit) - n_pos))
    # Full inverse-frequency weighting over-predicts badly; sqrt of the ratio
    # keeps probabilities usable for threshold tuning.
    scale_pos_weight = float(np.sqrt(n_neg / n_pos))

    # Deliberately shallow and regularised: there are only ~1-2k positive
    # minutes, and deep trees memorise them.
    hyperparams = dict(
        n_estimators=200,
        max_depth=3,
        learning_rate=0.03,
        subsample=0.8,
        colsample_bytree=0.8,
        min_child_weight=10,
        reg_lambda=5,
        objective="binary:logistic",
        eval_metric="logloss",
        scale_pos_weight=scale_pos_weight,
        tree_method="hist",
        n_jobs=-1,
        random_state=42,
    )
    model = XGBClassifier(**hyperparams)
    model.fit(X_fit_s, y_fit)

    threshold = _tune_threshold(y_val, model.predict_proba(X_val_s)[:, 1])

    proba_test = model.predict_proba(X_test_s)[:, 1]
    preds = (proba_test >= threshold).astype(int)

    metrics: dict[str, float] = {
        "n_positives_train": float(int(y_fit.sum())),
        "n_positives_val": float(int(y_val.sum())),
        "n_positives_test": float(int(y_test.sum())),
        "n_rows_excluded_in_failure": float(n_in_failure),
        "threshold": threshold,
        "precision": float(precision_score(y_test, preds, zero_division=0)),
        "recall": float(recall_score(y_test, preds, zero_division=0)),
        "f1": float(f1_score(y_test, preds, zero_division=0)),
    }
    if len(np.unique(y_test)) > 1:
        metrics["roc_auc"] = float(roc_auc_score(y_test, proba_test))
        metrics["pr_auc"] = float(average_precision_score(y_test, proba_test))
    # Pack the threshold with the model so inference uses the tuned cutoff.
    hyperparams["decision_threshold"] = threshold

    meta = registry.save(
        module="failure",
        model=model,
        scaler=scaler,
        feature_cols=FAILURE_FEATURE_COLUMNS,
        metrics=metrics,
        hyperparams=hyperparams,
        training_rows=len(fit_df),
        algorithm="xgboost.XGBClassifier",
        model_dir=model_dir,
    )
    return {
        "model_version": meta["version"],
        "training_rows": meta["training_rows"],
        "metrics": metrics,
    }
