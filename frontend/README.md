# Frontend — Apex Observability console

Zero-build single-page app: `index.html`, `style.css`, `charts.js` (SVG
charts), `views.js` (the four views) and `app.js` (state, API, sync). It works
offline — no CDN, fonts or icons are fetched — so it is safe to demo without a
network. Talks to the Gateway (`http://<host>:8080` by default) with a JWT kept
in `sessionStorage`.

## Run

`docker compose up -d` serves it on <http://localhost:5173> (nginx, bind-mounted,
so edits are live). Standalone: `cd frontend && python3 -m http.server 5173`.

Local admin (seeded by `V5__seed_admin_user.sql`): `admin` / `admin1234!`
(pre-filled on the login screen).

## Views

| Key | View | What it shows |
|-----|------|---------------|
| `1` | Overview | Fleet health ring, throughput + forecast, worst P99, error rate, open incidents, stacked throughput by service, "needs attention" ranked by the ML models, service cards, incident list (change ML priority / resolve), live activity feed |
| `2` | Services | One service: traffic with 90 % forecast interval, latency (mean/P95/P99) with alert threshold, error rate, CPU/memory, failure risk with SHAP drivers, anomaly score, health breakdown, its incidents |
| `3` | Models | Ingest and insight pipeline with live numbers, links to Kafka UI (:8091) and ML API docs (:8000/docs), one card per ML module with offline evaluation and live model version, data-freshness table |
| `4` | Demo | Fault injection against the live traffic simulator, presenter script, impact monitor |

Other controls: range (30 min / 1 h / 3 h), auto-sync interval, **Present**
(`P`; larger type, hides the footer), refresh (`R`). Every chart has a table
toggle and keyboard-accessible tooltips.

URL parameters: `view=overview|services|pipeline|demo`, `svc=<service-name>`,
`range=<minutes>`, `present=1`, `autologin=1` (signs in with the pre-filled
demo credentials; handy for screenshots).

## Live demo

The **Demo** view calls the simulator's control API (`SIM_CONTROL_PORT`,
default `:8092`, published on loopback only and unauthenticated — never expose
it). Scenarios: latency spike, error burst, hard outage, slow-burn failure.
A typical run: pick a service, click *Hard outage*; within ~1 min the charts
show it, within ~90 s an alert opens (banner + toast + ML priority), health
falls and the failure-risk model reacts. *Clear all faults* ends it and the
alert auto-closes.

If the simulator is not running the Demo view says so; everything else keeps
working.

## Notes

- The gateway's own telemetry (the console polling itself) appears as
  **Platform Gateway**; it is shown in the fleet but excluded from the fleet
  health and throughput aggregates.
- After recreating a backend container (e.g. `docker compose up -d --build
  analytics-service`) restart the gateway too (`docker restart
  iapi-gateway-service`) — it can keep routing to the old container address and
  every call to that service returns 500.
- Colours follow the validated dark categorical palette; status colours are
  always paired with an icon and label.
