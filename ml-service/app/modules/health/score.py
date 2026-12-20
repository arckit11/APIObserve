"""Pure health-score computation (paper §IV-E), shared by the REST endpoint
and by training code that needs the same score as an input feature.

H = 100 · Σ wᵢ·cᵢ / Σ wᵢ over the components actually observed, with every
component normalised to [0, 1] where 1 = healthy. Missing signals (traffic
stability, cpu/memory) are excluded rather than guessed.
"""
from __future__ import annotations

import math

WEIGHTS = {"error": 0.30, "latency": 0.30, "traffic": 0.20, "resource": 0.20}
LATENCY_CEILING_MS = 5000.0
MIN_STABILITY_POINTS = 10  # must match DashboardSignals.MIN_STABILITY_POINTS
# Resource headroom: utilisation up to RESOURCE_OK costs nothing; the component falls
# linearly to 0 at RESOURCE_MAX. (Running at 30% CPU is not "30% unhealthy".)
RESOURCE_OK = 0.60
RESOURCE_MAX = 0.95
# Request-rate jitter is normal: only variation beyond STABILITY_CV_FLOOR counts, reaching
# zero stability STABILITY_CV_SPAN above it. Must match DashboardSignals.
STABILITY_CV_FLOOR = 0.15
STABILITY_CV_SPAN = 0.65


def _present(v: float | None) -> bool:
    return v is not None and not (isinstance(v, float) and math.isnan(v))


def health_components(
    error_rate: float,
    p99_ms: float,
    traffic_stability: float | None = None,
    cpu_pct: float | None = None,
    mem_pct: float | None = None,
) -> dict[str, float | None]:
    resource = None
    if _present(cpu_pct) or _present(mem_pct):
        cpu = (cpu_pct if _present(cpu_pct) else 0.0) / 100.0
        mem = (mem_pct if _present(mem_pct) else 0.0) / 100.0
        resource = max(0.0, min(1.0, (RESOURCE_MAX - max(cpu, mem)) / (RESOURCE_MAX - RESOURCE_OK)))
    return {
        "error": max(0.0, 1.0 - float(error_rate)),
        "latency": max(0.0, 1.0 - min(1.0, float(p99_ms) / LATENCY_CEILING_MS)),
        "traffic": float(traffic_stability) if _present(traffic_stability) else None,
        "resource": resource,
    }


def health_score(components: dict[str, float | None]) -> float:
    active = {k: v for k, v in components.items() if v is not None}
    total_w = sum(WEIGHTS[k] for k in active)
    weighted = sum(WEIGHTS[k] * v for k, v in active.items()) / total_w
    return max(0.0, min(100.0, 100.0 * weighted))


def health_status(score: float) -> str:
    if score >= 90:
        return "healthy"
    if score >= 70:
        return "warning"
    if score >= 50:
        return "degraded"
    return "critical"


def traffic_stability(request_counts) -> float | None:
    """Stability of per-minute request counts in [0, 1]; None if too little data.

    1 - clamp((CV - 0.15) / 0.65), CV = population std / mean. Mirrors
    DashboardSignals.trafficStability.
    """
    vals = [float(v) for v in request_counts if _present(v)]
    if len(vals) < MIN_STABILITY_POINTS:
        return None
    mean = sum(vals) / len(vals)
    if mean <= 0:
        return None
    var = sum((v - mean) ** 2 for v in vals) / len(vals)
    cv = math.sqrt(var) / mean
    return 1.0 - min(1.0, max(0.0, cv - STABILITY_CV_FLOOR) / STABILITY_CV_SPAN)
