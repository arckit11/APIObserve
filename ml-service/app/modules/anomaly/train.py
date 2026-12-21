"""Train the Anomaly Detection module.

Isolation Forest on snapshot features (request metrics, resources, cyclical time).

Chronological split: fit (68%) -> validation (12%) -> test (20%). When labels
exist, ``contamination`` is the grid value with the best F1 on the validation
slice for a forest fitted on the fit slice only. The deployed forest is then
refitted on fit + validation, and precision, recall, F1 and false-positive rate
are reported on the untouched test slice.
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.metrics import confusion_matrix, f1_score, precision_score, recall_score
from sklearn.preprocessing import StandardScaler

from app.features import (
    RESOURCE_COLUMNS,
    SNAPSHOT_FEATURE_COLUMNS,
    build_snapshot_feature_frame,
    impute_with_train_means,
    required_columns,
)
from app.training import registry

CONTAMINATION_GRID = (0.01, 0.02, 0.03, 0.05, 0.07, 0.10)
DEFAULT_CONTAMINATION = 0.05
TEST_FRAC = 0.20
VAL_FRAC_OF_TRAIN = 0.15
HYPERPARAMS = dict(n_estimators=200, max_samples="auto", n_jobs=-1, random_state=42)

logger = logging.getLogger(__name__)


def _previous_contamination(model_dir: Path) -> float | None:
    """Contamination of the currently deployed model, if any.

    Scheduled retrains (e.g. inside the container) have no ground-truth
    labels to tune against; reusing the last label-tuned value keeps the
    alarm rate stable instead of silently resetting it to the default.
    """
    bundle = registry.get("anomaly", model_dir)
    if not bundle:
        return None
    c = bundle.get("meta", {}).get("hyperparams", {}).get("contamination")
    return float(c) if isinstance(c, (int, float)) and 0 < c <= 0.5 else None


def _load_labels() -> pd.DataFrame | None:
    """Ground-truth anomaly labels from the synthetic-data generator.

    Written to ``synthetic-data/out/labels.csv`` when the generator runs.
    Returns None if unavailable — anomaly detection remains unsupervised.
    """
    candidates = [
        Path("synthetic-data/out/labels.csv"),
        Path("../synthetic-data/out/labels.csv"),
    ]
    for p in candidates:
        if p.exists():
            df = pd.read_csv(p, parse_dates=["window_start"])
            df["window_start"] = pd.to_datetime(df["window_start"], utc=True)
            df["service_id"] = df["service_id"].astype(str)
            return df
    return None


def _chronological_split(df: pd.DataFrame, test_frac: float = 0.2) -> tuple[pd.DataFrame, pd.DataFrame]:
    df = df.sort_values("window_start").reset_index(drop=True)
    cut = int(len(df) * (1.0 - test_frac))
    return df.iloc[:cut], df.iloc[cut:]


def _tune_contamination(train_full: pd.DataFrame) -> tuple[float, float] | None:
    """(contamination, validation F1) chosen on data the forest never saw.

    Returns None when the validation slice holds no labelled anomaly, because
    there is then nothing to tune against.
    """
    fit_df, val_df = _chronological_split(train_full, test_frac=VAL_FRAC_OF_TRAIN)
    y_val = val_df["is_anomaly"].to_numpy()
    if y_val.sum() == 0:
        return None
    fit_df, val_df = fit_df.copy(), val_df.copy()
    impute_with_train_means(fit_df, [val_df], RESOURCE_COLUMNS)
    scaler = StandardScaler()
    X_fit = scaler.fit_transform(fit_df[SNAPSHOT_FEATURE_COLUMNS].values)
    X_val = scaler.transform(val_df[SNAPSHOT_FEATURE_COLUMNS].values)

    scores: list[tuple[float, float]] = []
    for c in CONTAMINATION_GRID:
        model = IsolationForest(contamination=c, **HYPERPARAMS).fit(X_fit)
        preds = (model.predict(X_val) == -1).astype(int)
        scores.append((float(f1_score(y_val, preds, zero_division=0)), c))
    best_f1, best_c = max(scores, key=lambda x: x[0])
    return best_c, best_f1


def train(df: pd.DataFrame, model_dir: Path) -> dict:
    engineered = build_snapshot_feature_frame(df)
    engineered = engineered.dropna(
        subset=required_columns(SNAPSHOT_FEATURE_COLUMNS)
    ).reset_index(drop=True)

    labels_df = _load_labels()
    if labels_df is not None:
        engineered = engineered.merge(
            labels_df[["service_id", "window_start", "is_anomaly"]],
            on=["service_id", "window_start"],
            how="left",
        )
        engineered["is_anomaly"] = engineered["is_anomaly"].fillna(False).astype(int)
    else:
        engineered["is_anomaly"] = 0

    train_df, test_df = _chronological_split(engineered, test_frac=TEST_FRAC)
    tuned = _tune_contamination(train_df)

    train_df, test_df = train_df.copy(), test_df.copy()
    impute_with_train_means(train_df, [test_df], RESOURCE_COLUMNS)

    X_train = train_df[SNAPSHOT_FEATURE_COLUMNS].values
    X_test = test_df[SNAPSHOT_FEATURE_COLUMNS].values
    y_test = test_df["is_anomaly"].values

    scaler = StandardScaler()
    X_train_s = scaler.fit_transform(X_train)
    X_test_s = scaler.transform(X_test)

    if tuned is not None:
        best_contamination = tuned[0]
    else:
        prev = _previous_contamination(model_dir)
        best_contamination = prev if prev is not None else DEFAULT_CONTAMINATION
        logger.info(
            "anomaly: no labelled validation anomalies; using contamination=%s (%s)",
            best_contamination, "previous model" if prev is not None else "default",
        )

    hyperparams = {**HYPERPARAMS, "contamination": best_contamination}
    model = IsolationForest(**hyperparams)
    model.fit(X_train_s)

    metrics: dict[str, float] = {
        "contamination": best_contamination,
        "n_train_rows": float(len(train_df)),
        "n_test_rows": float(len(test_df)),
    }
    if tuned is not None:
        metrics["validation_f1"] = tuned[1]

    # Evaluate on separate chronological holdout period
    if y_test.sum() > 0:
        test_preds = (model.predict(X_test_s) == -1).astype(int)
        prec = float(precision_score(y_test, test_preds, zero_division=0))
        rec = float(recall_score(y_test, test_preds, zero_division=0))
        f1 = float(f1_score(y_test, test_preds, zero_division=0))

        tn, fp, fn, tp = confusion_matrix(y_test, test_preds, labels=[0, 1]).ravel()
        fpr = float(fp / (fp + tn)) if (fp + tn) > 0 else 0.0

        metrics["holdout_precision"] = prec
        metrics["holdout_recall"] = rec
        metrics["holdout_f1"] = f1
        metrics["holdout_false_positive_rate"] = fpr
        metrics["n_injected_holdout"] = float(int(y_test.sum()))
    else:
        metrics["n_injected_holdout"] = 0.0

    meta = registry.save(
        module="anomaly",
        model=model,
        scaler=scaler,
        feature_cols=SNAPSHOT_FEATURE_COLUMNS,
        metrics=metrics,
        hyperparams=hyperparams,
        training_rows=len(train_df),
        algorithm="sklearn.ensemble.IsolationForest",
        model_dir=model_dir,
    )
    return {
        "model_version": meta["version"],
        "training_rows": meta["training_rows"],
        "metrics": metrics,
    }
