"""Module 2 — failure prediction (XGBoost Classifier)."""
from datetime import UTC, datetime

import numpy as np
from fastapi import APIRouter, HTTPException

from app.features import SPEC, engineer_row, to_model_input
from app.kafka import publish_prediction
from app.modules.failure.train import FAILURE_MIN_CONSECUTIVE, is_bad_window
from app.schemas import (
    FailurePredictionRequest,
    FailurePredictionResponse,
    FeatureContribution,
)
from app.training import registry

TOP_K_CONTRIBUTIONS = 5

router = APIRouter(prefix="/predict", tags=["failure"])


def _risk_level(p: float, threshold: float = 0.5) -> str:
    """Risk buckets calibrated around the tuned decision threshold.

    The trained model chooses a recall-weighted threshold at fit time
    (persisted in hyperparams["decision_threshold"]). ``critical`` sits at
    the top decile above threshold, ``high`` above threshold, ``medium``
    just below (probability worth watching), ``low`` otherwise.
    """
    critical = min(0.95, threshold + (1.0 - threshold) * 0.5)
    medium = max(0.05, threshold * 0.6)
    if p >= critical:
        return "critical"
    if p >= threshold:
        return "high"
    if p >= medium:
        return "medium"
    return "low"


def _heuristic_probability(history: list) -> float:
    """Baseline used only when the trained model isn't loaded yet."""
    recent = history[-30:]
    err = sum(s.error_rate for s in recent) / len(recent)
    p99_breaches = sum(1 for s in recent if s.response_time_p99 > 2000) / len(recent)
    return min(1.0, 0.5 * err + 0.5 * p99_breaches)


def ongoing_failure(history: list) -> bool:
    """True when the latest FAILURE_MIN_CONSECUTIVE windows already meet the
    failure definition — the service is failing now, not "about to"."""
    recent = history[-FAILURE_MIN_CONSECUTIVE:]
    if len(recent) < FAILURE_MIN_CONSECUTIVE:
        return False
    bad = is_bad_window(
        [s.response_time_p99 for s in recent], [s.error_rate for s in recent]
    )
    return bool(bad.all())


def _shap_contributions(
    model, X: np.ndarray, feature_cols: list[str]  # noqa: N803
) -> list[FeatureContribution]:
    """Per-prediction SHAP values (log-odds units; positive pushes toward failure)."""
    try:
        from xgboost import DMatrix

        contribs = model.get_booster().predict(DMatrix(X), pred_contribs=True)[0]
    except Exception:
        return []
    pairs = zip(feature_cols, contribs[: len(feature_cols)].tolist(), strict=False)
    top = sorted(pairs, key=lambda x: -abs(x[1]))[:TOP_K_CONTRIBUTIONS]
    return [FeatureContribution(feature=name, contribution=float(v)) for name, v in top]


@router.post("/failure", response_model=FailurePredictionResponse)
async def predict_failure(req: FailurePredictionRequest) -> FailurePredictionResponse:
    bundle = registry.get("failure")

    if ongoing_failure(req.history):
        resp = FailurePredictionResponse(
            service_id=req.service_id,
            failure_probability=1.0,
            risk_level="critical",
            horizon_minutes=30,
            contributing_features=[
                FeatureContribution(feature="ongoing_failure", contribution=1.0)
            ],
            model_version=bundle["meta"]["version"] if bundle else "stub-0.0.0",
            model_mode="trained" if bundle else "heuristic",
            generated_at=datetime.now(UTC),
        )
        publish_prediction("failure", req.service_id, resp.model_dump(mode="json"))
        return resp

    if bundle is None:
        probability = _heuristic_probability(req.history)
        resp = FailurePredictionResponse(
            service_id=req.service_id,
            failure_probability=probability,
            risk_level=_risk_level(probability),
            horizon_minutes=30,
            model_version="stub-0.0.0",
            model_mode="heuristic",
            generated_at=datetime.now(UTC),
        )
        publish_prediction("failure", req.service_id, resp.model_dump(mode="json"))
        return resp

    required_history = SPEC.required_history_minutes()
    if len(req.history) < required_history:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Insufficient history: trained sequence model requires at least {required_history} "
                f"minutes of observation history, but received {len(req.history)}"
            ),
        )

    try:
        history_dicts = [s.model_dump(mode="python") for s in req.history]
        for h in history_dicts:
            h["service_id"] = str(h["service_id"])
        row = engineer_row(history_dicts, columns=bundle["feature_cols"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    X = to_model_input(row, bundle["feature_cols"], bundle["scaler"])
    probability = float(bundle["model"].predict_proba(X)[0, 1])
    threshold = float(bundle["meta"]["hyperparams"].get("decision_threshold", 0.5))
    contributions = _shap_contributions(bundle["model"], X, bundle["feature_cols"])

    resp = FailurePredictionResponse(
        service_id=req.service_id,
        failure_probability=probability,
        risk_level=_risk_level(probability, threshold=threshold),
        horizon_minutes=30,
        contributing_features=contributions,
        model_version=bundle["meta"]["version"],
        model_mode="trained",
        generated_at=datetime.now(UTC),
    )
    publish_prediction("failure", req.service_id, resp.model_dump(mode="json"))
    return resp
