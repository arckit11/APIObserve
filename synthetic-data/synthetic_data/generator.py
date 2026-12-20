"""Traffic pattern generator.

Models per-service RPM as a superposition of:
  - Baseline traffic level (per-service constant)
  - Diurnal cycle: sinusoid over 24h with configurable amplitude / phase
  - Weekly cycle: weekday (Mon-Fri) traffic > weekend
  - Gaussian noise on top

Latency and error rate are correlated with load: as load approaches a
service's capacity, P99 grows super-linearly and error rate rises.

Anomaly and failure injections layer on top of the baseline signal so the
ML modules have ground-truth labels to evaluate against.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

import numpy as np
import pandas as pd
from statistics import NormalDist


# ─── Service profile ────────────────────────────────────────────
@dataclass
class ServiceProfile:
    """Per-service traffic characteristics."""

    service_id: UUID
    name: str
    baseline_rpm: float = 200.0        # avg requests-per-minute at midday
    diurnal_amplitude: float = 0.6     # peak = baseline * (1 + amp)
    weekend_factor: float = 0.55       # weekend traffic = weekday * factor
    baseline_p99_ms: float = 250.0     # under nominal load
    capacity_rpm: float = 2000.0       # RPM at which the service saturates
    baseline_error_rate: float = 0.008
    noise_std_rpm: float = 0.08        # fractional gaussian noise on RPM


DEFAULT_PROFILES: list[ServiceProfile] = [
    ServiceProfile(
        service_id=UUID("11111111-1111-1111-1111-111111111111"),
        name="payments-api",
        baseline_rpm=350.0,
        capacity_rpm=1800.0,
        baseline_p99_ms=180.0,
    ),
    ServiceProfile(
        service_id=UUID("22222222-2222-2222-2222-222222222222"),
        name="inventory-api",
        baseline_rpm=800.0,
        capacity_rpm=3500.0,
        baseline_p99_ms=140.0,
    ),
    ServiceProfile(
        service_id=UUID("33333333-3333-3333-3333-333333333333"),
        name="orders-api",
        baseline_rpm=250.0,
        capacity_rpm=1200.0,
        baseline_p99_ms=220.0,
    ),
    ServiceProfile(
        service_id=UUID("44444444-4444-4444-4444-444444444444"),
        name="user-api",
        baseline_rpm=180.0,
        capacity_rpm=1500.0,
        baseline_p99_ms=90.0,
    ),
    ServiceProfile(
        service_id=UUID("55555555-5555-5555-5555-555555555555"),
        name="notification-api",
        baseline_rpm=120.0,
        capacity_rpm=800.0,
        baseline_p99_ms=310.0,
    ),
]


# ─── Fault injection ────────────────────────────────────────────
@dataclass
class AnomalyEpisode:
    """A response-time spike lasting ``duration_minutes`` minutes."""

    service_id: UUID
    start: datetime
    duration_minutes: int
    latency_multiplier: float


@dataclass
class FailureEpisode:
    """A sustained failure: elevated error rate + P99 latency."""

    service_id: UUID
    start: datetime
    duration_minutes: int = 15
    error_rate_floor: float = 0.15      # forces error_rate >= 15%
    p99_floor_ms: float = 2500.0        # forces P99 >= 2.5s
    # Sub-threshold degradation ramp before onset (0 = abrupt failure).
    # Real outages are usually preceded by creeping latency / errors /
    # resource pressure; without this the "predict failure 30 min ahead"
    # task has no learnable signal at all.
    precursor_minutes: int = 0


@dataclass
class TransientSpike:
    """A short threshold breach that self-resolves (GC pause, cold cache,
    brief dependency hiccup). Opens an alert that closes within minutes —
    the "auto-resolved" case the alert prioritizer must learn to rank low."""

    service_id: UUID
    start: datetime
    duration_minutes: int
    p99_ms: float
    error_rate: float


@dataclass
class InjectionPlan:
    anomalies: list[AnomalyEpisode] = field(default_factory=list)
    failures: list[FailureEpisode] = field(default_factory=list)
    transients: list[TransientSpike] = field(default_factory=list)


def default_injection_plan(
    profiles: list[ServiceProfile],
    start: datetime,
    days: int,
    seed: int,
    anomaly_rate_per_day: float = 1.0,
    failure_rate_per_day: float = 0.6,
    precursor_probability: float = 0.7,
    transient_rate_per_day: float = 1.5,
) -> InjectionPlan:
    """Generate a plausible mix of anomalies and failures over the window.

    Failure density was bumped from 0.1/day → 0.6/day per service after the
    first training pass — recall was starved at ~0.22 with only ~500
    positives across 216k rows. The XGBoost failure classifier needs ~2-3k
    positives to lift recall into the 0.5+ range without sacrificing precision.
    """
    rng = np.random.default_rng(seed)
    # Separate stream so adding precursors does not shift the timing of
    # anomalies / failures generated for a given seed.
    precursor_rng = np.random.default_rng(seed + 1)
    # Likewise for failure severity and transient spikes.
    extra_rng = np.random.default_rng(seed + 2)
    plan = InjectionPlan()

    for prof in profiles:
        n_anom = rng.poisson(anomaly_rate_per_day * days)
        for _ in range(n_anom):
            offset_min = int(rng.integers(0, days * 24 * 60))
            plan.anomalies.append(
                AnomalyEpisode(
                    service_id=prof.service_id,
                    start=start + timedelta(minutes=offset_min),
                    duration_minutes=int(rng.integers(5, 20)),
                    latency_multiplier=float(rng.uniform(3.0, 6.0)),
                )
            )

        n_fail = rng.poisson(failure_rate_per_day * days)
        for _ in range(n_fail):
            offset_min = int(rng.integers(0, days * 24 * 60))
            plan.failures.append(
                FailureEpisode(
                    service_id=prof.service_id,
                    start=start + timedelta(minutes=offset_min),
                    duration_minutes=int(rng.integers(10, 25)),
                    precursor_minutes=(
                        int(precursor_rng.integers(10, 31))
                        if precursor_rng.random() < precursor_probability
                        else 0
                    ),
                    # Outages differ in severity: most are degradations,
                    # some are hard outages (>20% errors or P99 > 4s).
                    error_rate_floor=float(extra_rng.uniform(0.12, 0.40)),
                    p99_floor_ms=float(extra_rng.uniform(2200.0, 6000.0)),
                )
            )

        n_transient = extra_rng.poisson(transient_rate_per_day * days)
        for _ in range(n_transient):
            latency_spike = extra_rng.random() < 0.6
            plan.transients.append(
                TransientSpike(
                    service_id=prof.service_id,
                    start=start + timedelta(minutes=int(extra_rng.integers(0, days * 24 * 60))),
                    duration_minutes=int(extra_rng.integers(1, 5)),
                    p99_ms=float(extra_rng.uniform(2100.0, 3500.0)) if latency_spike else 0.0,
                    error_rate=0.0 if latency_spike else float(extra_rng.uniform(0.11, 0.25)),
                )
            )

    return plan


# ─── Core simulator ─────────────────────────────────────────────
def _diurnal_multiplier(hour_of_day: np.ndarray, amplitude: float) -> np.ndarray:
    # Peak around 14:00 (hour_of_day = 14).
    phase = 2 * np.pi * (hour_of_day - 14.0) / 24.0
    return 1.0 + amplitude * (np.cos(phase))


def _weekly_multiplier(day_of_week: np.ndarray, weekend_factor: float) -> np.ndarray:
    # day_of_week: 0=Mon .. 6=Sun
    return np.where(day_of_week >= 5, weekend_factor, 1.0)


def _load_to_latency(rpm: np.ndarray, prof: ServiceProfile) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute (mean, p95, p99) latency in ms from instantaneous RPM.

    Below 50% capacity latency is flat; above that it climbs super-linearly.
    """
    load = np.clip(rpm / prof.capacity_rpm, 0.0, 1.5)
    stress = np.where(load < 0.5, 0.0, (load - 0.5) ** 2)
    latency_mean = prof.baseline_p99_ms * 0.35 * (1.0 + 3.0 * stress)
    latency_p95 = prof.baseline_p99_ms * 0.70 * (1.0 + 5.0 * stress)
    latency_p99 = prof.baseline_p99_ms * (1.0 + 8.0 * stress)
    return latency_mean, latency_p95, latency_p99


def _load_to_error_rate(rpm: np.ndarray, prof: ServiceProfile, rng: np.random.Generator) -> np.ndarray:
    load = np.clip(rpm / prof.capacity_rpm, 0.0, 1.5)
    stress = np.where(load < 0.7, 0.0, (load - 0.7) * 0.5)
    base = prof.baseline_error_rate + stress
    jitter = rng.normal(0, 0.002, size=rpm.shape)
    return np.clip(base + jitter, 0.0, 1.0)


# ─── Per-window sampling noise ──────────────────────────────────
# A minute with n requests does not show its *true* error probability or latency
# quantiles; it shows a sample of n. Ignoring this makes training data
# unrealistically smooth (error rate ±0.2pp), so a model learns "error rate above
# 1.5% == failure" and then false-alarms on a real low-traffic service whose
# per-minute error rate is 0-5% by chance. Latency is lognormal with the shape
# the live simulator uses: p99 / median = 3.38, mean = 0.34 p99, p95 = 0.70 p99.
LATENCY_SIGMA = 0.524
_Z99 = 2.3263
_PPF = np.vectorize(NormalDist().inv_cdf)


def _sample_window_stats(
    n: np.ndarray, p99_target: np.ndarray, err_prob: np.ndarray, rng: np.random.Generator
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return sampled (mean, p95, p99, error_rate) for windows of ``n`` requests."""
    n = np.maximum(n, 1)
    error_rate = rng.binomial(n, np.clip(err_prob, 0.0, 1.0)) / n
    mu = np.log(np.maximum(p99_target, 1.0)) - _Z99 * LATENCY_SIGMA

    def order_stat(q: float) -> np.ndarray:  # sample quantile q of n lognormal draws
        k = np.clip(np.ceil(q * n).astype(int), 1, n)
        u = np.clip(rng.beta(k, n - k + 1), 1e-9, 1 - 1e-9)
        return np.exp(mu + LATENCY_SIGMA * _PPF(u))

    p99 = order_stat(0.99)
    p95 = np.minimum(order_stat(0.95), p99)
    true_mean = np.exp(mu + LATENCY_SIGMA**2 / 2)
    sd = true_mean * np.sqrt(np.exp(LATENCY_SIGMA**2) - 1.0)
    mean = np.clip(rng.normal(true_mean, sd / np.sqrt(n)), 1.0, None)
    return mean, p95, p99, error_rate


def simulate_service(
    prof: ServiceProfile,
    start: datetime,
    days: int,
    plan: InjectionPlan,
    seed: int,
) -> pd.DataFrame:
    """Produce a DataFrame of 1-minute metric rows for one service.

    Columns: service_id, window_start, window_end, window_size, request_count,
    rpm, response_time_mean, response_time_p95, response_time_p99,
    error_rate, success_rate, is_anomaly (ground truth), is_failure_window.
    """
    rng = np.random.default_rng(seed + hash(prof.service_id) % 100_000)
    total_minutes = days * 24 * 60

    timestamps = pd.date_range(start=start, periods=total_minutes, freq="1min", tz="UTC")
    hour_of_day = timestamps.hour.values.astype(float)
    day_of_week = timestamps.dayofweek.values.astype(float)

    diurnal = _diurnal_multiplier(hour_of_day, prof.diurnal_amplitude)
    weekly = _weekly_multiplier(day_of_week, prof.weekend_factor)
    noise = rng.normal(1.0, prof.noise_std_rpm, total_minutes)

    rpm = prof.baseline_rpm * diurnal * weekly * noise
    rpm = np.clip(rpm, 1.0, None)

    latency_mean, latency_p95, latency_p99 = _load_to_latency(rpm, prof)
    error_rate = _load_to_error_rate(rpm, prof, rng)

    # Realistic load-correlated server resource telemetry
    load = np.clip(rpm / prof.capacity_rpm, 0.0, 1.5)
    cpu_usage = 12.0 + load * 60.0 + rng.normal(0, 2.5, total_minutes)
    mem_usage = 25.0 + load * 35.0 + rng.normal(0, 1.5, total_minutes)

    is_anomaly = np.zeros(total_minutes, dtype=bool)
    is_failure = np.zeros(total_minutes, dtype=bool)

    # ─── Layer anomaly episodes ───────────────────────────────
    for ep in plan.anomalies:
        if ep.service_id != prof.service_id:
            continue
        idx_start = int((ep.start - start).total_seconds() // 60)
        if idx_start < 0 or idx_start >= total_minutes:
            continue
        idx_end = min(total_minutes, idx_start + ep.duration_minutes)
        latency_mean[idx_start:idx_end] *= ep.latency_multiplier
        latency_p95[idx_start:idx_end] *= ep.latency_multiplier
        latency_p99[idx_start:idx_end] *= ep.latency_multiplier
        cpu_usage[idx_start:idx_end] = np.maximum(cpu_usage[idx_start:idx_end], 75.0)
        is_anomaly[idx_start:idx_end] = True

    # ─── Layer transient spikes ───────────────────────────────
    for ep in plan.transients:
        if ep.service_id != prof.service_id:
            continue
        idx_start = int((ep.start - start).total_seconds() // 60)
        if idx_start < 0 or idx_start >= total_minutes:
            continue
        idx_end = min(total_minutes, idx_start + ep.duration_minutes)
        if ep.p99_ms > 0:
            latency_p99[idx_start:idx_end] = np.maximum(latency_p99[idx_start:idx_end], ep.p99_ms)
            latency_p95[idx_start:idx_end] = np.maximum(
                latency_p95[idx_start:idx_end], ep.p99_ms * 0.6
            )
        if ep.error_rate > 0:
            error_rate[idx_start:idx_end] = np.maximum(error_rate[idx_start:idx_end], ep.error_rate)
        is_anomaly[idx_start:idx_end] = True

    # ─── Layer failure episodes ───────────────────────────────
    for ep in plan.failures:
        if ep.service_id != prof.service_id:
            continue
        idx_start = int((ep.start - start).total_seconds() // 60)
        if idx_start < 0 or idx_start >= total_minutes:
            continue
        idx_end = min(total_minutes, idx_start + ep.duration_minutes)

        # Precursor: linear ramp that stays below the failure thresholds
        # (P99 x<=2.5 of a <=310ms baseline, +<=6pp errors, +<=20pp CPU).
        if ep.precursor_minutes > 0:
            pre_start = max(0, idx_start - ep.precursor_minutes)
            n = idx_start - pre_start
            if n > 0:
                ramp = np.linspace(1.0 / n, 1.0, n)
                sl = slice(pre_start, idx_start)
                latency_mean[sl] *= 1.0 + 0.8 * ramp
                latency_p95[sl] *= 1.0 + 1.2 * ramp
                latency_p99[sl] *= 1.0 + 1.5 * ramp
                error_rate[sl] = error_rate[sl] + 0.06 * ramp
                cpu_usage[sl] = cpu_usage[sl] + 20.0 * ramp

        error_rate[idx_start:idx_end] = np.maximum(
            error_rate[idx_start:idx_end], ep.error_rate_floor
        )
        latency_p99[idx_start:idx_end] = np.maximum(
            latency_p99[idx_start:idx_end], ep.p99_floor_ms
        )
        latency_p95[idx_start:idx_end] = np.maximum(
            latency_p95[idx_start:idx_end], ep.p99_floor_ms * 0.7
        )
        cpu_usage[idx_start:idx_end] = np.maximum(cpu_usage[idx_start:idx_end], 90.0)
        mem_usage[idx_start:idx_end] = np.maximum(mem_usage[idx_start:idx_end], 85.0)
        is_failure[idx_start:idx_end] = True

    cpu_usage = np.clip(cpu_usage, 1.0, 99.9)
    mem_usage = np.clip(mem_usage, 5.0, 98.0)

    request_count = np.round(rpm).astype(int)
    # Everything above is the *true* state of the service (incl. injected faults);
    # what the metrics table records is a finite sample of it.
    latency_mean, latency_p95, latency_p99, error_rate = _sample_window_stats(
        request_count, latency_p99, error_rate, rng
    )
    success_rate = 1.0 - error_rate

    window_start = timestamps.tz_convert("UTC").to_pydatetime()
    window_end = [ts + timedelta(minutes=1) for ts in window_start]

    return pd.DataFrame(
        {
            "service_id": [str(prof.service_id)] * total_minutes,
            "window_start": window_start,
            "window_end": window_end,
            "window_size": ["1m"] * total_minutes,
            "request_count": request_count,
            "rpm": rpm.round(2),
            "response_time_mean": latency_mean.round(2),
            "response_time_p95": latency_p95.round(2),
            "response_time_p99": latency_p99.round(2),
            "error_rate": np.round(error_rate, 4),
            "success_rate": np.round(success_rate, 4),
            "cpu_usage_pct": np.round(cpu_usage, 2),
            "memory_usage_pct": np.round(mem_usage, 2),
            "is_anomaly": is_anomaly,
            "is_failure_window": is_failure,
        }
    )
