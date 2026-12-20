"""Module 3 — anomaly detection (Isolation Forest).

Isolation Forest scores each observation by the average path length
required to isolate it in random-split trees; shorter path = more
anomalous. We map ``model.score_samples`` (higher = normal) through a logistic centred
on the model's decision threshold into [0, 1]: 1 = most anomalous, 0.5 = the
threshold itself, so the response field name matches intuition.
"""
import math
from datetime import UTC, datetime

from fastapi import APIRouter

from app.features.pipeline import engineer_snapshot_row, to_model_input
from app.kafka import publish_prediction
from app.schemas import AnomalyRequest, AnomalyResponse
from app.training import registry

router = APIRouter(prefix="/predict", tags=["anomaly"])

DEFAULT_CONTAMINATION = 0.05


SCORE_SCALE = 0.1  # raw-score distance from the threshold that maps to ~0.88 / ~0.12


def _score_to_zero_one(raw: float, offset: float, scale: float = SCORE_SCALE) -> float:
    """Logistic anomaly score centred on the model's decision boundary.

    ``raw`` is IsolationForest.score_samples (higher = more normal) and
    ``offset`` its ``offset_`` (the contamination threshold). 0.5 therefore means
    "exactly at the threshold", > 0.5 is flagged anomalous, and a typical normal
    window lands near 0.1-0.2 — so the number reads the way its name suggests.
    """
    z = (offset - raw) / scale
    return float(1.0 / (1.0 + math.exp(-max(-40.0, min(40.0, z)))))


@router.post("/anomaly", response_model=AnomalyResponse)
async def detect_anomaly(req: AnomalyRequest) -> AnomalyResponse:
    bundle = registry.get("anomaly")
    s = req.snapshot

    if bundle is None:
        score = min(1.0, max(s.response_time_p99 / 5000.0, s.error_rate))
        resp = AnomalyResponse(
            service_id=req.service_id,
            anomaly_score=score,
            is_anomaly=score >= (1 - DEFAULT_CONTAMINATION),
            contamination=DEFAULT_CONTAMINATION,
            model_version="stub-0.0.0",
            model_mode="heuristic",
            generated_at=datetime.now(UTC),
        )
        publish_prediction("anomaly", req.service_id, resp.model_dump(mode="json"))
        return resp

    # Canonical snapshot feature pipeline. Missing cpu/memory telemetry is
    # imputed with the training mean, never 0 (which would look anomalous).
    X = to_model_input(engineer_snapshot_row(s), bundle["feature_cols"], bundle["scaler"])

    raw_score = float(bundle["model"].score_samples(X)[0])
    contamination = float(bundle["meta"]["hyperparams"].get("contamination", DEFAULT_CONTAMINATION))
    is_anom = bool(bundle["model"].predict(X)[0] == -1)

    offset = float(getattr(bundle["model"], "offset_", -0.5))
    score01 = _score_to_zero_one(raw_score, offset)

    resp = AnomalyResponse(
        service_id=req.service_id,
        anomaly_score=score01,
        is_anomaly=is_anom,
        contamination=contamination,
        model_version=bundle["meta"]["version"],
        model_mode="trained",
        generated_at=datetime.now(UTC),
    )
    publish_prediction("anomaly", req.service_id, resp.model_dump(mode="json"))
    return resp
