from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from synthetic_data.generator import DEFAULT_PROFILES
from synthetic_data.stream import (
    Conditions,
    LiveEpisode,
    apply_episode,
    base_conditions,
    build_event,
    events_for_second,
    maybe_start_episode,
    sample_latencies,
)

PAYLOAD_FIELDS = {
    "service_id", "endpoint", "http_method", "status_code", "response_time_ms",
    "user_agent", "client_ip", "user_id", "request_bytes", "response_bytes",
    "timestamp", "dedup_key",
}
T0 = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)  # a Wednesday, diurnal peak


def test_latency_distribution_matches_generator_ratios():
    rng = np.random.default_rng(0)
    lat = sample_latencies(300.0, 200_000, rng)
    assert np.percentile(lat, 99) == pytest.approx(300.0, rel=0.03)
    # simulate_service: mean = 0.35·p99, p95 = 0.70·p99 at nominal load.
    assert lat.mean() / 300.0 == pytest.approx(0.34, abs=0.02)
    assert np.percentile(lat, 95) / 300.0 == pytest.approx(0.70, abs=0.03)


def test_event_matches_api_log_contract():
    rng = np.random.default_rng(1)
    prof = DEFAULT_PROFILES[0]
    ev = build_event(prof, T0, 123, failed=True, server_side=True, rng=rng)
    assert ev["event_type"] == "api-log"
    assert set(ev["payload"]) == PAYLOAD_FIELDS
    p = ev["payload"]
    assert p["service_id"] == str(prof.service_id)
    assert p["status_code"] in (500, 502, 503, 504)
    assert p["http_method"] in {"GET", "POST", "PUT", "PATCH", "DELETE"}
    assert len(p["dedup_key"]) == 64
    assert p["timestamp"].endswith("Z")
    assert "{id}" not in p["endpoint"]


def test_dedup_keys_unique_even_for_identical_requests():
    rng = np.random.default_rng(2)
    prof = DEFAULT_PROFILES[0]
    keys = {build_event(prof, T0, 10, False, False, rng)["payload"]["dedup_key"] for _ in range(500)}
    assert len(keys) == 500


def test_second_volume_and_error_rate_follow_conditions():
    rng = np.random.default_rng(3)
    prof = DEFAULT_PROFILES[1]
    c = Conditions(rpm=600.0, p99_ms=200.0, error_rate=0.2, cpu_pct=40, mem_pct=40)
    events = [e for i in range(120) for e in events_for_second(prof, T0 + timedelta(seconds=i), c, rng)]
    assert len(events) / 2 == pytest.approx(600, rel=0.05)  # 2 minutes
    err = np.mean([e["payload"]["status_code"] >= 400 for e in events])
    assert err == pytest.approx(0.2, abs=0.02)
    assert all(T0 <= datetime.fromisoformat(e["payload"]["timestamp"]) < T0 + timedelta(seconds=120)
               for e in events)


def test_base_conditions_follow_profile_shape():
    rng = np.random.default_rng(4)
    prof = DEFAULT_PROFILES[0]
    peak = base_conditions(prof, T0, 1.0, rng)
    night = base_conditions(prof, T0.replace(hour=2), 1.0, rng)
    assert peak.rpm == pytest.approx(prof.baseline_rpm * (1 + prof.diurnal_amplitude), rel=1e-6)
    assert night.rpm < peak.rpm / 2


def test_failure_episode_precursor_then_outage():
    ep = LiveEpisode(kind="failure", start=T0 + timedelta(minutes=10), end=T0 + timedelta(minutes=25),
                     precursor_start=T0, error_rate_floor=0.3, p99_floor_ms=4000.0)

    def at(minutes):
        c = Conditions(rpm=300, p99_ms=200.0, error_rate=0.01, cpu_pct=30, mem_pct=40)
        return apply_episode(c, ep, T0 + timedelta(minutes=minutes))

    mid = at(5)
    assert mid.episode == "failure-precursor"
    assert 200.0 < mid.p99_ms < 2000.0 and mid.error_rate < 0.1  # below alert thresholds
    out = at(12)
    assert out.episode == "failure" and out.error_rate == 0.3 and out.p99_ms == 4000.0
    after = at(30)
    assert after.episode is None and after.p99_ms == 200.0


def test_episode_hazard_matches_daily_rates():
    rng = np.random.default_rng(5)
    kinds = [e.kind for _ in range(200_000) if (e := maybe_start_episode(T0, rng, 10.0))]
    per_min = 10.0 / 1440
    n = 200_000
    assert kinds.count("anomaly") == pytest.approx(n * per_min * 1.0, rel=0.15)
    assert kinds.count("failure") == pytest.approx(n * per_min * 0.6, rel=0.15)
    assert kinds.count("transient") == pytest.approx(n * per_min * 1.5, rel=0.15)
    assert maybe_start_episode(T0, rng, 0.0) is None


# ─── presenter control API ─────────────────────────────────────
def _profiles_and_table():
    from synthetic_data.stream import LiveEpisode  # noqa: F401
    return DEFAULT_PROFILES, {str(p.service_id): None for p in DEFAULT_PROFILES}


def test_scenarios_are_demo_sized_and_ordered():
    from synthetic_data.stream import SCENARIOS, build_scenario

    for kind in SCENARIOS:
        ep = build_scenario(kind, T0)
        assert timedelta(minutes=5) <= ep.end - (ep.precursor_start or ep.start) <= timedelta(minutes=20)
    sb = build_scenario("slow_burn", T0)
    assert sb.precursor_start == T0 and sb.start == T0 + timedelta(minutes=12)
    with pytest.raises(ValueError):
        build_scenario("meteor", T0)


def test_apply_command_injects_and_clears():
    from synthetic_data.stream import apply_command

    profs, table = _profiles_and_table()
    msg = apply_command({"service": "Payments-API", "scenario": "outage"}, profs, table, T0)
    assert "payments-api" in msg
    assert table[str(profs[0].service_id)].kind == "failure"
    assert sum(e is not None for e in table.values()) == 1
    apply_command({"service": "all", "scenario": "clear"}, profs, table, T0)
    assert all(e is None for e in table.values())
    with pytest.raises(ValueError):
        apply_command({"service": "nope", "scenario": "outage"}, profs, table, T0)


def test_control_server_validates_and_queues():
    import json
    import queue
    import urllib.error
    import urllib.request

    from synthetic_data.stream import start_control_server

    profs, table = _profiles_and_table()
    q: queue.SimpleQueue = queue.SimpleQueue()
    server = start_control_server(0, profs, table, q)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        def post(body, origin="http://localhost:5173"):
            req = urllib.request.Request(f"{base}/inject", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "Origin": origin})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, r.headers.get("Access-Control-Allow-Origin")
            except urllib.error.HTTPError as e:
                return e.code, None

        assert post({"service": "orders-api", "scenario": "outage"}) == (202, "http://localhost:5173")
        assert q.get_nowait()["service"] == "orders-api"
        assert post({"service": "orders-api", "scenario": "meteor"})[0] == 400
        assert post({"service": "nope", "scenario": "outage"})[0] == 400
        assert q.empty()
        # Foreign origins get no CORS grant, so a random web page cannot drive the demo.
        assert post({"service": "orders-api", "scenario": "clear"}, origin="https://evil.example")[1] is None
        with urllib.request.urlopen(f"{base}/status") as r:
            st = json.load(r)
        assert set(st["services"]) == {p.name for p in profs} and "outage" in st["scenarios"]
    finally:
        server.shutdown()
