# ML Service

Python FastAPI subsystem serving the five predictive modules described in
Section IV of the paper.

## Modules

| Path | Module | Algorithm |
|---|---|---|
| `POST /predict/traffic` | Traffic forecasting | XGBoost Regressor |
| `POST /predict/failure` | Failure prediction | XGBoost Classifier |
| `POST /predict/anomaly` | Anomaly detection | Isolation Forest |
| `POST /score/health` | Composite health score | Weighted linear combination |
| `POST /alerts/prioritize` | Alert prioritization | Random Forest |

Contract of record: `../docs/api-contracts/ml-service-openapi.yaml`.

## Local dev

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --reload --port 8000
```

## Layout

```
app/
├── main.py                # FastAPI app + router wiring
├── config.py              # pydantic-settings
├── modules/               # one subpackage per predictive module
│   ├── traffic/
│   ├── failure/
│   ├── anomaly/
│   ├── health/
│   └── alerts/
├── features/              # lag / rolling / cyclical encoders
├── kafka/                 # predictions producer
├── clients/               # Analytics Service HTTP client
├── models/                # joblib artifacts (gitignored)
└── schemas.py             # pydantic models mirroring the OpenAPI spec
```

## Training & evaluation

```bash
python -m app.training.cli            # all modules, last 30 days from Postgres
python -m app.training.cli -m alerts  # one module
```

All splits are chronological. Each run is saved to `$ML_MODEL_DIR/<module>.joblib`
and recorded in the `ml_model_results` table (best effort; disable with
`ML_RECORD_TRAINING_RUNS=false`). Train `failure` before `alerts` (the CLI order
does this), because the alert trainer uses the failure model as a feature.

| Module | Target | Evaluation |
|---|---|---|
| traffic | RPM at +15/30/60/360 min | RMSE, MAPE; 90% split-conformal interval, test coverage `coverage90_h*` |
| failure | A failure episode *starts* within 30 min | Level and trend features, shallow XGBoost. Threshold tuned on validation, precision/recall/F1/PR-AUC/ROC-AUC on test. Rows inside an ongoing failure are excluded. At inference an ongoing failure returns `critical` directly. |
| anomaly | Unsupervised (Isolation Forest) | Contamination tuned on validation; test precision/recall/FPR against generator ground truth |
| alerts | Outcome of the alert after it opened (see below) | Accuracy / macro-F1, compared with the rule-based fallback on the same test alerts |

**Alert labels are outcomes, not rules.** Training alerts are produced by
replaying `AlertingJob` over historical metrics. Each one is labelled by what
happened next:
- **low:** self-resolved within 3 minutes.
- **medium:** resolved in under 5 minutes.
- **high:** confirmed failure lasting 5 minutes or more.
- **critical:** outage-grade failure (more than 20% errors or P99 above 4s).
- **Payment/auth services** are escalated one level.

Operator triage (`PATCH /analytics/alerts/{id}`) is added as up-weighted
training examples.

**Missing telemetry.** CPU/memory are optional. Missing values are imputed
with the training mean, never 0. Lag features are aligned on a 1-minute time
grid, so gaps don't shift them.

**Reference numbers** (30 days of synthetic data, mean over generator seeds
42–46; reproduce with [`docs/paper/evaluate.py`](../docs/paper/evaluate.py)):
- traffic: MAPE 7.5–8.7% (noise floor 6.5%), interval coverage 0.90
- failure: precision 0.79, recall 0.39, PR-AUC 0.42 (threshold baseline 0.10), ROC-AUC 0.69 (baseline 0.70); no better than chance without precursor ramps
- anomaly: precision 0.43, recall 0.90, false-positive rate 1.3%
- alerts: accuracy 0.79, macro-F1 0.64 (rule baseline: 0.76 / 0.55)

Anomaly `contamination` is chosen on a validation slice the forest was not
fitted on (68/12/20 fit/validation/test).

Model files are pickles tied to library versions, which is why `scikit-learn` is
pinned. A file that fails to load is skipped and the module serves in
heuristic mode.
