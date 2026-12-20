"""Filesystem-backed model registry.

Each module persists a single ``<module>.joblib`` bundle containing:
    {
        "model":         fitted sklearn / xgboost object,
        "scaler":        fitted StandardScaler or None,
        "feature_cols":  list[str] (column order at fit time),
        "meta": {
            "module":         "<name>",
            "version":        "<UTC timestamp>",
            "algorithm":      "xgboost.XGBRegressor" | ...,
            "trained_at":     ISO-8601 UTC,
            "training_rows":  int,
            "metrics":        dict[str, float],
            "hyperparams":    dict[str, Any],
        }
    }

Runtime code loads bundles lazily via :func:`get`; the router modules call
``get("traffic")`` etc. and cache the result.
"""
from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import joblib

from app.config import settings

logger = logging.getLogger(__name__)

_LOCK = threading.RLock()
_CACHE: dict[str, dict] = {}


def _artifact_path(module: str, model_dir: Path | None = None) -> Path:
    d = model_dir or settings.model_dir
    return d / f"{module}.joblib"


def make_version() -> str:
    """UTC timestamp string, resolution: seconds. Stable and sortable."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def save(
    module: str,
    *,
    model: Any,
    scaler: Any | None,
    feature_cols: list[str],
    metrics: dict[str, float],
    hyperparams: dict[str, Any],
    training_rows: int,
    algorithm: str,
    model_dir: Path | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict:
    """Persist a trained bundle and return its metadata dict."""
    version = make_version()
    import sklearn
    import xgboost

    meta = {
        "module": module,
        "version": version,
        "algorithm": algorithm,
        "trained_at": datetime.now(UTC).isoformat(),
        "training_rows": training_rows,
        "metrics": metrics,
        "hyperparams": hyperparams,
        # Pickled estimators are only loadable by compatible library versions;
        # recorded so a load failure can be diagnosed.
        "library_versions": {
            "scikit-learn": sklearn.__version__,
            "xgboost": xgboost.__version__,
        },
        **(extra_meta or {}),
    }
    bundle = {
        "model": model,
        "scaler": scaler,
        "feature_cols": list(feature_cols),
        "meta": meta,
    }
    path = _artifact_path(module, model_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, path)

    with _LOCK:
        _CACHE[module] = bundle
    _record_training_run(meta, path)
    return meta


def _record_training_run(meta: dict, path: Path) -> None:
    """Insert the run into ``ml_model_results`` and mark it the active model.

    Best effort: training must not fail because the DB is unreachable (e.g.
    offline training on a laptop). Disable with ML_RECORD_TRAINING_RUNS=false.
    """
    if not settings.record_training_runs:
        return
    try:
        import json

        import psycopg

        with psycopg.connect(settings.pg_dsn, connect_timeout=3) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE ml_model_results SET is_active = FALSE "
                "WHERE module = %s AND is_active",
                (meta["module"],),
            )
            cur.execute(
                """
                INSERT INTO ml_model_results
                    (module, model_version, algorithm, trained_at, training_rows,
                     hyperparameters, metrics, artifact_path, is_active)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, TRUE)
                """,
                (
                    meta["module"], meta["version"], meta["algorithm"][:64],
                    meta["trained_at"], meta["training_rows"],
                    json.dumps(meta["hyperparams"], default=str),
                    json.dumps(meta["metrics"], default=str),
                    str(path)[:512],
                ),
            )
    except Exception as e:
        logger.warning("Could not record training run for %s in ml_model_results: %s",
                       meta["module"], e)


def get(module: str, model_dir: Path | None = None) -> dict | None:
    """Load (or return cached) bundle for ``module``.

    Returns None if the artifact isn't on disk yet, or can't be unpickled
    (e.g. it was built with an incompatible scikit-learn/xgboost) — routers
    then fall back to heuristic mode instead of the service failing to start.
    """
    with _LOCK:
        if module in _CACHE:
            return _CACHE[module]

    path = _artifact_path(module, model_dir)
    if not path.exists():
        return None

    try:
        bundle = joblib.load(path)
    except Exception as e:
        logger.error(
            "Failed to load model artifact %s (%s: %s); serving '%s' in heuristic "
            "mode. Retrain, or install the library versions it was built with.",
            path, type(e).__name__, e, module,
        )
        return None
    with _LOCK:
        _CACHE[module] = bundle
    return bundle


def reload(module: str, model_dir: Path | None = None) -> dict | None:
    """Force a re-read from disk. Used by the admin reload endpoint."""
    with _LOCK:
        _CACHE.pop(module, None)
    return get(module, model_dir)


def list_loaded() -> list[dict]:
    with _LOCK:
        return [dict(b["meta"]) for b in _CACHE.values()]
