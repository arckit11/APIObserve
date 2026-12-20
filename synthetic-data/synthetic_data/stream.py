"""Live traffic simulator.

Publishes one ``api-logs`` event per simulated request to Kafka, in real time,
for every service in ``DEFAULT_PROFILES``. The events take the same path as
gateway telemetry: metrics-collector persists them to ``api_logs``,
analytics-service aggregates them into ``metrics`` windows and raises alerts,
and the dashboard scores them with the ML service.

The per-minute shape (diurnal/weekly load, load-dependent latency and errors,
anomaly / failure / transient episodes) reuses the batch generator, so live
windows look like the history the models were trained on:

* request counts are Poisson with rate ``rpm(t) / 60`` per second;
* latency is lognormal with ``sigma = 0.524`` and ``median = p99 / 3.38``,
  which reproduces the generator's ``mean ≈ 0.34·p99`` and ``p95 ≈ 0.70·p99``;
* a request fails with probability ``error_rate(t)``.

Host resource telemetry (CPU / memory) has no request-level source, so the
simulator also writes it onto each finished 1-minute ``metrics`` row (an
UPDATE after analytics has aggregated the window), playing the part of a
node agent.

On startup it backfills 1-minute windows missed while it was not running
(capped by ``--backfill-hours``), so the ML history has no hole.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import queue
import re
import signal
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import psycopg

from synthetic_data.generator import (
    DEFAULT_PROFILES,
    ServiceProfile,
    _diurnal_multiplier,
    _load_to_error_rate,
    _load_to_latency,
    _weekly_multiplier,
    default_injection_plan,
    simulate_service,
)

log = logging.getLogger("traffic-simulator")

# Lognormal shape: p99 / median = exp(2.326 * sigma) = 3.38.
LATENCY_SIGMA = 0.524
P99_TO_MEDIAN = math.exp(2.3263 * LATENCY_SIGMA)

# Endpoint mix per service: (method, path template, weight).
ENDPOINTS: dict[str, list[tuple[str, str, float]]] = {
    "payments-api": [
        ("POST", "/payments", 0.35),
        ("GET", "/payments/{id}", 0.40),
        ("POST", "/payments/{id}/refund", 0.05),
        ("GET", "/payments/methods", 0.20),
    ],
    "inventory-api": [
        ("GET", "/inventory/items", 0.30),
        ("GET", "/inventory/items/{id}", 0.45),
        ("PATCH", "/inventory/items/{id}/stock", 0.20),
        ("POST", "/inventory/reservations", 0.05),
    ],
    "orders-api": [
        ("POST", "/orders", 0.30),
        ("GET", "/orders/{id}", 0.45),
        ("GET", "/orders", 0.15),
        ("DELETE", "/orders/{id}", 0.10),
    ],
    "user-api": [
        ("GET", "/users/{id}", 0.55),
        ("PUT", "/users/{id}", 0.15),
        ("POST", "/users", 0.10),
        ("GET", "/users/me", 0.20),
    ],
    "notification-api": [
        ("POST", "/notifications", 0.60),
        ("GET", "/notifications/{id}", 0.25),
        ("POST", "/notifications/batch", 0.15),
    ],
}
_DEFAULT_ENDPOINTS = [("GET", "/", 1.0)]

CLIENT_ERRORS = (400, 401, 404, 409, 429)
SERVER_ERRORS = (500, 502, 503, 504)
USER_AGENTS = (
    "Mozilla/5.0 (X11; Linux x86_64)",
    "okhttp/4.12.0",
    "python-requests/2.32",
    "Go-http-client/2.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)",
)
_USER_POOL = [uuid.UUID(int=i * 7919 + 1) for i in range(500)]


# ─── Live fault episodes ───────────────────────────────────────
@dataclass
class LiveEpisode:
    """An anomaly, failure or transient spike in progress on one service."""

    kind: str                 # "anomaly" | "failure" | "transient"
    start: datetime           # onset (for failures, after the precursor)
    end: datetime
    precursor_start: datetime | None = None
    latency_multiplier: float = 1.0
    error_rate_floor: float = 0.0
    p99_floor_ms: float = 0.0

    def active(self, ts: datetime) -> bool:
        begin = self.precursor_start or self.start
        return begin <= ts < self.end


@dataclass
class Conditions:
    """Instantaneous state of one service."""

    rpm: float
    p99_ms: float
    error_rate: float
    cpu_pct: float
    mem_pct: float
    episode: str | None = None


def base_conditions(prof: ServiceProfile, ts: datetime, noise: float, rng: np.random.Generator) -> Conditions:
    """Load-driven conditions with no episode applied (mirrors simulate_service)."""
    hour = np.array([ts.hour + ts.minute / 60.0])
    dow = np.array([float(ts.weekday())])
    rpm = prof.baseline_rpm * _diurnal_multiplier(hour, prof.diurnal_amplitude) \
        * _weekly_multiplier(dow, prof.weekend_factor) * noise
    rpm = np.clip(rpm, 1.0, None)
    _, _, p99 = _load_to_latency(rpm, prof)
    err = _load_to_error_rate(rpm, prof, rng)
    load = float(np.clip(rpm[0] / prof.capacity_rpm, 0.0, 1.5))
    return Conditions(
        rpm=float(rpm[0]),
        p99_ms=float(p99[0]),
        error_rate=float(err[0]),
        cpu_pct=12.0 + load * 60.0 + float(rng.normal(0, 2.5)),
        mem_pct=25.0 + load * 35.0 + float(rng.normal(0, 1.5)),
    )


def apply_episode(c: Conditions, ep: LiveEpisode | None, ts: datetime) -> Conditions:
    """Layer an episode on top of base conditions, as the batch generator does."""
    if ep is None or not ep.active(ts):
        return c
    if ep.kind == "anomaly":
        c.p99_ms *= ep.latency_multiplier
        c.cpu_pct = max(c.cpu_pct, 75.0)
    elif ep.kind == "transient":
        c.p99_ms = max(c.p99_ms, ep.p99_floor_ms)
        c.error_rate = max(c.error_rate, ep.error_rate_floor)
    elif ep.kind == "failure":
        if ep.precursor_start is not None and ts < ep.start:
            total = (ep.start - ep.precursor_start).total_seconds()
            ramp = (ts - ep.precursor_start).total_seconds() / total if total > 0 else 1.0
            c.p99_ms *= 1.0 + 1.5 * ramp
            c.error_rate += 0.06 * ramp
            c.cpu_pct += 20.0 * ramp
            c.episode = "failure-precursor"
            return c
        c.error_rate = max(c.error_rate, ep.error_rate_floor)
        c.p99_ms = max(c.p99_ms, ep.p99_floor_ms)
        c.cpu_pct = max(c.cpu_pct, 90.0)
        c.mem_pct = max(c.mem_pct, 85.0)
    c.episode = c.episode or ep.kind
    return c


def maybe_start_episode(now: datetime, rng: np.random.Generator, fault_rate: float) -> LiveEpisode | None:
    """Per-minute hazard draw using the batch generator's per-day rates."""
    if fault_rate <= 0:
        return None
    per_min = fault_rate / (24 * 60)
    u = rng.random()
    # Rates per service per day: anomaly 1.0, failure 0.6, transient 1.5.
    if u < 1.0 * per_min:
        return LiveEpisode(
            kind="anomaly", start=now,
            end=now + timedelta(minutes=int(rng.integers(5, 20))),
            latency_multiplier=float(rng.uniform(3.0, 6.0)),
        )
    if u < 1.6 * per_min:
        pre = int(rng.integers(10, 31)) if rng.random() < 0.7 else 0
        onset = now + timedelta(minutes=pre)
        return LiveEpisode(
            kind="failure", start=onset,
            end=onset + timedelta(minutes=int(rng.integers(10, 25))),
            precursor_start=now if pre else None,
            error_rate_floor=float(rng.uniform(0.12, 0.40)),
            p99_floor_ms=float(rng.uniform(2200.0, 6000.0)),
        )
    if u < 3.1 * per_min:
        latency_spike = rng.random() < 0.6
        return LiveEpisode(
            kind="transient", start=now,
            end=now + timedelta(minutes=int(rng.integers(1, 5))),
            p99_floor_ms=float(rng.uniform(2100.0, 3500.0)) if latency_spike else 0.0,
            error_rate_floor=0.0 if latency_spike else float(rng.uniform(0.11, 0.25)),
        )
    return None


# ─── Presenter scenarios + control API ─────────────────────────
SCENARIOS: dict[str, str] = {
    "latency_spike": "Latency spike — P99 ×4.5 for 6 minutes (anomaly)",
    "error_burst": "Error burst — ~25% 5xx for 5 minutes",
    "outage": "Hard outage — errors + multi-second P99 for 8 minutes",
    "slow_burn": "Slow-burn failure — 12 min degradation ramp, then 8 min outage",
}


def build_scenario(kind: str, now: datetime) -> LiveEpisode:
    """Deterministic, demo-sized episodes (the random ones last 10-25 min)."""
    if kind == "latency_spike":
        return LiveEpisode(kind="anomaly", start=now, end=now + timedelta(minutes=6),
                           latency_multiplier=4.5)
    if kind == "error_burst":
        return LiveEpisode(kind="transient", start=now, end=now + timedelta(minutes=5),
                           error_rate_floor=0.25)
    if kind == "outage":
        return LiveEpisode(kind="failure", start=now, end=now + timedelta(minutes=8),
                           error_rate_floor=0.35, p99_floor_ms=4500.0)
    if kind == "slow_burn":
        onset = now + timedelta(minutes=12)
        return LiveEpisode(kind="failure", start=onset, end=onset + timedelta(minutes=8),
                           precursor_start=now, error_rate_floor=0.30, p99_floor_ms=4000.0)
    raise ValueError(f"unknown scenario {kind!r}")


def apply_command(cmd: dict, profiles: list[ServiceProfile],
                  episodes: dict[str, LiveEpisode | None], now: datetime) -> str:
    """Apply one control command to the live episode table; returns a log line."""
    scenario = cmd.get("scenario")
    target = str(cmd.get("service", "")).strip().lower()
    if target in ("all", "*") and scenario == "clear":
        picked = list(profiles)
    else:
        picked = [p for p in profiles if target in (p.name.lower(), str(p.service_id))]
    if not picked:
        raise ValueError(f"unknown service {cmd.get('service')!r}")
    if scenario == "clear":
        for p in picked:
            episodes[str(p.service_id)] = None
        return f"cleared faults on {', '.join(p.name for p in picked)}"
    ep = build_scenario(str(scenario), now)
    episodes[str(picked[0].service_id)] = ep
    return f"injected {scenario} on {picked[0].name}"


def _snapshot(profiles: list[ServiceProfile], episodes: dict[str, LiveEpisode | None]) -> dict:
    now = datetime.now(UTC)
    services = {}
    for p in profiles:
        ep = episodes.get(str(p.service_id))
        active = ep is not None and ep.end > now
        services[p.name] = {
            "service_id": str(p.service_id),
            "episode": (ep.kind if ep.start <= now else "failure-precursor") if active else None,
            "ends_at": _iso(ep.end) if active else None,
        }
    return {"now": _iso(now), "scenarios": SCENARIOS, "services": services}


_ORIGIN_OK = re.compile(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$")


def start_control_server(port: int, profiles: list[ServiceProfile],
                         episodes: dict[str, LiveEpisode | None],
                         commands: "queue.SimpleQueue[dict]") -> ThreadingHTTPServer:
    """Tiny HTTP API for the presenter UI: GET /status, POST /inject.

    No authentication, and only localhost browser origins are allowed (CORS);
    docker-compose publishes the port on the loopback interface only.
    """

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict) -> None:
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            origin = self.headers.get("Origin", "")
            if _ORIGIN_OK.match(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):  # noqa: N802 - http.server API
            self.send_response(204)
            origin = self.headers.get("Origin", "")
            if _ORIGIN_OK.match(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            if self.path.split("?")[0] == "/status":
                self._send(200, _snapshot(profiles, episodes))
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            if self.path.split("?")[0] != "/inject":
                return self._send(404, {"error": "not found"})
            try:
                length = min(int(self.headers.get("Content-Length", "0")), 4096)
                cmd = json.loads(self.rfile.read(length) or b"{}")
                scenario = cmd.get("scenario")
                if scenario != "clear" and scenario not in SCENARIOS:
                    raise ValueError(f"scenario must be one of {sorted(SCENARIOS)} or 'clear'")
                # Validate the target now so the UI gets the error; apply in the main loop.
                apply_command(cmd, profiles, {}, datetime.now(UTC))
                commands.put(cmd)
                self._send(202, {"accepted": True, "scenario": scenario, "service": cmd.get("service")})
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(400, {"error": str(exc)})

        def log_message(self, *_args):  # keep the simulator log clean
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, name="sim-control", daemon=True).start()
    log.info("control API listening on :%d (GET /status, POST /inject)", port)
    return server


# ─── Event construction ────────────────────────────────────────
def sample_latencies(p99_ms: float, n: int, rng: np.random.Generator) -> np.ndarray:
    median = max(p99_ms, 1.0) / P99_TO_MEDIAN
    return np.maximum(1, np.rint(rng.lognormal(math.log(median), LATENCY_SIGMA, n))).astype(int)


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_event(
    prof: ServiceProfile,
    ts: datetime,
    latency_ms: int,
    failed: bool,
    server_side: bool,
    rng: np.random.Generator,
) -> dict:
    """One api-log envelope, matching ``EventEnvelope<ApiLogPayload>``."""
    endpoints = ENDPOINTS.get(prof.name, _DEFAULT_ENDPOINTS)
    weights = np.array([w for _, _, w in endpoints])
    method, path, _ = endpoints[int(rng.choice(len(endpoints), p=weights / weights.sum()))]
    if "{id}" in path:
        path = path.replace("{id}", str(int(rng.integers(1, 50_000))))
    if failed:
        status = int(rng.choice(SERVER_ERRORS if server_side else CLIENT_ERRORS))
    else:
        status = 201 if method == "POST" else (204 if method == "DELETE" else 200)
    user_id = str(_USER_POOL[int(rng.integers(len(_USER_POOL)))]) if rng.random() < 0.8 else None
    event_id = str(uuid.uuid4())
    ts_iso = _iso(ts)
    dedup = hashlib.sha256(
        f"{event_id}|{prof.service_id}|{path}|{ts_iso}|{status}|{user_id}".encode()
    ).hexdigest()
    return {
        "event_id": event_id,
        "event_type": "api-log",
        "event_version": "1",
        "occurred_at": ts_iso,
        "producer": "traffic-simulator",
        "trace_id": None,
        "payload": {
            "service_id": str(prof.service_id),
            "endpoint": path,
            "http_method": method,
            "status_code": status,
            "response_time_ms": int(latency_ms),
            "user_agent": USER_AGENTS[int(rng.integers(len(USER_AGENTS)))],
            "client_ip": f"10.{int(rng.integers(0, 256))}.{int(rng.integers(0, 256))}."
                         f"{int(rng.integers(1, 255))}",
            "user_id": user_id,
            "request_bytes": int(rng.integers(120, 4096)) if method != "GET" else 0,
            "response_bytes": int(rng.integers(200, 16_384)),
            "timestamp": ts_iso,
            "dedup_key": dedup,
        },
    }


def events_for_second(
    prof: ServiceProfile, second: datetime, c: Conditions, rng: np.random.Generator
) -> list[dict]:
    """All requests a service receives during ``[second, second + 1s)``."""
    n = int(rng.poisson(c.rpm / 60.0))
    if n == 0:
        return []
    latencies = sample_latencies(c.p99_ms, n, rng)
    failed = rng.random(n) < min(max(c.error_rate, 0.0), 1.0)
    # Episodes fail mostly server-side; background errors are a 4xx/5xx mix.
    server_p = 0.9 if c.episode in ("failure", "transient") else 0.5
    server_side = rng.random(n) < server_p
    offsets = np.sort(rng.random(n))
    return [
        build_event(prof, second + timedelta(seconds=float(offsets[i])),
                    int(latencies[i]), bool(failed[i]), bool(server_side[i]), rng)
        for i in range(n)
    ]


# ─── Postgres side: backfill + resource telemetry ──────────────
_METRIC_COLS = [
    "service_id", "window_start", "window_end", "window_size", "request_count", "rpm",
    "response_time_mean", "response_time_p95", "response_time_p99", "error_rate",
    "success_rate", "cpu_usage_pct", "memory_usage_pct",
]


def backfill(conn: psycopg.Connection, profiles: list[ServiceProfile], until: datetime,
             max_hours: int, seed: int) -> int:
    """Fill 1-minute windows between the last non-empty window and ``until``.

    Only missing rows and empty (request_count = 0) rows are written, so real
    aggregates are never overwritten.
    """
    if max_hours <= 0:
        return 0
    ids = [str(p.service_id) for p in profiles]
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(window_start) FROM metrics WHERE window_size = '1m' "
            "AND request_count > 0 AND service_id = ANY(%s::uuid[])",
            (ids,),
        )
        last = cur.fetchone()[0]
    floor = until - timedelta(hours=max_hours)
    start = floor if last is None else max(last + timedelta(minutes=1), floor)
    start = start.replace(second=0, microsecond=0)
    if start >= until:
        return 0
    minutes = int((until - start).total_seconds() // 60)
    days = max(1, math.ceil(minutes / 1440))
    plan = default_injection_plan(profiles, start, days, seed=seed)
    df = pd.concat([simulate_service(p, start, days, plan, seed) for p in profiles],
                   ignore_index=True)
    df = df[pd.to_datetime(df["window_start"], utc=True) < pd.Timestamp(until)]
    if df.empty:
        return 0
    buf = io.StringIO()
    df[_METRIC_COLS].to_csv(buf, header=False, index=False, na_rep="\\N")
    buf.seek(0)
    cols = ", ".join(_METRIC_COLS)
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in _METRIC_COLS[4:])
    with conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE _bf (LIKE metrics INCLUDING DEFAULTS) ON COMMIT DROP")
        with cur.copy(f"COPY _bf ({cols}) FROM STDIN WITH (FORMAT csv, NULL '\\N')") as cp:
            cp.write(buf.read())
        cur.execute(
            f"INSERT INTO metrics ({cols}) SELECT {cols} FROM _bf "
            f"ON CONFLICT (service_id, window_size, window_start) DO UPDATE SET {updates} "
            f"WHERE metrics.request_count = 0"
        )
        written = cur.rowcount
    conn.commit()
    return written


def write_resources(conn: psycopg.Connection, window_start: datetime,
                    samples: dict[str, tuple[float, float]]) -> int:
    """Attach CPU / memory to the already-aggregated 1-minute rows."""
    if not samples:
        return 0
    n = 0
    with conn.cursor() as cur:
        for sid, (cpu, mem) in samples.items():
            cur.execute(
                "UPDATE metrics SET cpu_usage_pct = %s, memory_usage_pct = %s "
                "WHERE service_id = %s AND window_size = '1m' AND window_start = %s",
                (round(min(max(cpu, 1.0), 99.9), 2), round(min(max(mem, 5.0), 98.0), 2),
                 sid, window_start),
            )
            n += cur.rowcount
    conn.commit()
    return n


# ─── Main loop ─────────────────────────────────────────────────
class _Stop:
    flag = False


def _wait_for_topic(producer, topic: str, timeout_s: float = 120.0) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            md = producer.list_topics(topic=topic, timeout=5)
            t = md.topics.get(topic)
            if t is not None and t.error is None and t.partitions:
                return
        except Exception as exc:  # noqa: BLE001 - broker not up yet
            log.info("waiting for Kafka: %s", exc)
        if time.monotonic() > deadline:
            raise RuntimeError(f"Kafka topic {topic!r} not available after {timeout_s:.0f}s")
        time.sleep(2)


def _connect_pg(dsn: str, attempts: int = 30) -> psycopg.Connection:
    for i in range(attempts):
        try:
            return psycopg.connect(dsn, autocommit=False)
        except psycopg.OperationalError as exc:
            if i == attempts - 1:
                raise
            log.info("waiting for Postgres: %s", exc)
            time.sleep(2)
    raise RuntimeError("unreachable")


def run(
    bootstrap: str,
    topic: str,
    dsn: str,
    fault_rate: float = 1.0,
    backfill_hours: int = 48,
    seed: int | None = None,
    profiles: list[ServiceProfile] | None = None,
    resource_offset_s: int = 20,
    control_port: int = 0,
) -> None:
    from confluent_kafka import Producer  # local import: optional for batch use

    profiles = profiles or DEFAULT_PROFILES
    rng = np.random.default_rng(seed)
    producer = Producer({
        "bootstrap.servers": bootstrap,
        "client.id": "traffic-simulator",
        "linger.ms": 50,
        "compression.type": "lz4",
        "enable.idempotence": True,
    })
    _wait_for_topic(producer, topic)

    conn = _connect_pg(dsn)
    now_min = datetime.now(UTC).replace(second=0, microsecond=0)
    try:
        filled = backfill(conn, profiles, now_min, backfill_hours, seed=int(rng.integers(1 << 30)))
        if filled:
            log.info("backfilled %d one-minute windows up to %s", filled, now_min.isoformat())
    except Exception as exc:  # noqa: BLE001 - backfill is best effort
        conn.rollback()
        log.warning("backfill skipped: %s", exc)

    def _stop(*_):
        _Stop.flag = True
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    episodes: dict[str, LiveEpisode | None] = {str(p.service_id): None for p in profiles}
    commands: queue.SimpleQueue[dict] = queue.SimpleQueue()
    if control_port:
        start_control_server(control_port, profiles, episodes, commands)
    noise: dict[str, float] = {}
    resources: dict[datetime, dict[str, tuple[float, float]]] = {}
    delivery_errors = [0]

    def _on_delivery(err, _msg):
        if err is not None:
            delivery_errors[0] += 1

    current_minute: datetime | None = None
    sent_this_minute = 0
    second = datetime.now(UTC).replace(microsecond=0)
    log.info("streaming %d services → %s (fault rate ×%.2f)", len(profiles), topic, fault_rate)

    while not _Stop.flag:
        # Emit the second that has just elapsed, so timestamps are never in the future.
        wake = (second + timedelta(seconds=1)).timestamp()
        delay = wake - time.time()
        if delay > 0:
            time.sleep(delay)
        minute = second.replace(second=0)

        while True:  # presenter commands, applied at the next second boundary
            try:
                cmd = commands.get_nowait()
            except queue.Empty:
                break
            try:
                log.info("control: %s", apply_command(cmd, profiles, episodes, second))
            except ValueError as exc:
                log.warning("control command ignored: %s", exc)

        if minute != current_minute:
            if current_minute is not None:
                active = {p.name: e.kind for p in profiles
                          if (e := episodes[str(p.service_id)]) and e.active(current_minute)}
                log.info("minute %s: %d events%s%s", current_minute.strftime("%H:%M"),
                         sent_this_minute,
                         f" | episodes {active}" if active else "",
                         f" | delivery errors {delivery_errors[0]}" if delivery_errors[0] else "")
            current_minute, sent_this_minute = minute, 0
            resources[minute] = {}
            for p in profiles:
                sid = str(p.service_id)
                noise[sid] = float(rng.normal(1.0, p.noise_std_rpm))
                ep = episodes[sid]
                if ep is not None and minute >= ep.end:
                    log.info("%s: %s episode ended", p.name, ep.kind)
                    episodes[sid] = ep = None
                if ep is None and (ep := maybe_start_episode(minute, rng, fault_rate)):
                    episodes[sid] = ep
                    log.info("%s: %s episode starts (until %s)", p.name, ep.kind,
                             ep.end.strftime("%H:%M"))
                c = apply_episode(base_conditions(p, minute, noise[sid], rng), ep, minute)
                resources[minute][sid] = (c.cpu_pct, c.mem_pct)

        for p in profiles:
            sid = str(p.service_id)
            c = apply_episode(base_conditions(p, second, noise[sid], rng), episodes[sid], second)
            for ev in events_for_second(p, second, c, rng):
                while True:
                    try:
                        producer.produce(topic, key=sid, value=json.dumps(ev).encode(),
                                         on_delivery=_on_delivery)
                        break
                    except BufferError:
                        producer.poll(0.5)
                sent_this_minute += 1
        producer.poll(0)

        # Resource telemetry for the previous minute, once analytics (:15) has aggregated it.
        if second.second == resource_offset_s:
            prev = minute - timedelta(minutes=1)
            if prev in resources:
                try:
                    write_resources(conn, prev, resources.pop(prev))
                except psycopg.Error as exc:
                    log.warning("resource telemetry write failed: %s", exc)
                    try:
                        conn.rollback()
                    except psycopg.Error:
                        conn = _connect_pg(dsn)
            for stale in [m for m in resources if m < prev]:
                resources.pop(stale)

        second += timedelta(seconds=1)
        # If we fell behind (e.g. host paused), skip ahead rather than burst.
        lag = datetime.now(UTC) - second
        if lag > timedelta(seconds=5):
            log.warning("fell %.0fs behind; skipping ahead", lag.total_seconds())
            second = datetime.now(UTC).replace(microsecond=0)

    log.info("stopping; flushing producer")
    producer.flush(10)
    conn.close()
