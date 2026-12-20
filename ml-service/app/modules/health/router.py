"""Module 4 — composite health score.

Paper §IV-E: H = 100 · (0.30·ê + 0.30·l̂ + 0.20·t̂ + 0.20·r̂). All four
inputs are normalised to [0, 1] with the convention that 1 = healthy.
Missing signals (traffic stability, cpu/memory) are excluded and the
remaining weights renormalised, so a service without a host agent or
traffic history still spans the full 0-100 range.
"""
from datetime import UTC, datetime

from fastapi import APIRouter

from app.kafka import publish_prediction
from app.modules.health.score import health_components, health_score, health_status
from app.schemas import (
    HealthComponents,
    HealthScoreRequest,
    HealthScoreResponse,
)

router = APIRouter(prefix="/score", tags=["score"])


@router.post("/health", response_model=HealthScoreResponse)
async def score_health(req: HealthScoreRequest) -> HealthScoreResponse:
    s = req.snapshot
    components = health_components(
        error_rate=s.error_rate,
        p99_ms=s.response_time_p99,
        traffic_stability=req.traffic_stability,
        cpu_pct=s.cpu_usage_pct,
        mem_pct=s.memory_usage_pct,
    )
    score = health_score(components)
    resp = HealthScoreResponse(
        service_id=req.service_id,
        score=score,
        status=health_status(score),
        components=HealthComponents(**components),
        generated_at=datetime.now(UTC),
    )
    publish_prediction("health", req.service_id, resp.model_dump(mode="json"))
    return resp
