from datetime import UTC, datetime

import numpy as np
import pytest

from synthetic_data.generator import (
    DEFAULT_PROFILES,
    InjectionPlan,
    _sample_window_stats,
    simulate_service,
)

START = datetime(2026, 1, 5, tzinfo=UTC)


def test_sampled_stats_are_unbiased_and_noisier_for_small_windows():
    rng = np.random.default_rng(0)
    for n in (50, 1000):
        arr = np.full(4000, n)
        mean, p95, p99, err = _sample_window_stats(arr, np.full(4000, 300.0), np.full(4000, 0.01), rng)
        assert err.mean() == pytest.approx(0.01, abs=0.002)
        assert np.median(p99) == pytest.approx(300.0, rel=0.06)
        assert mean.mean() / 300.0 == pytest.approx(0.34, abs=0.01)
        assert np.median(p95) / 300.0 == pytest.approx(0.70, abs=0.03)
        assert (p95 <= p99).all()
    small = _sample_window_stats(np.full(4000, 50), np.full(4000, 300.0), np.full(4000, 0.01), rng)[3]
    big = _sample_window_stats(np.full(4000, 1000), np.full(4000, 300.0), np.full(4000, 0.01), rng)[3]
    assert small.std() > 2.5 * big.std()


def test_low_traffic_service_error_rate_has_realistic_per_minute_noise():
    prof = next(p for p in DEFAULT_PROFILES if p.name == "notification-api")
    df = simulate_service(prof, START, 2, InjectionPlan(), seed=1)
    quiet = df[df.request_count < 80]
    # ~0.8% true rate on <80 requests: lots of exact zeros and occasional >2% minutes.
    assert (quiet.error_rate == 0).mean() > 0.3
    assert (quiet.error_rate > 0.02).mean() > 0.03
    assert df.error_rate.between(0, 1).all() and (df.success_rate + df.error_rate).round(4).eq(1).all()
