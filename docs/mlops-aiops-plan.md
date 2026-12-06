# MLOps / AIOps Platform Plan

Positioning: LedgerFlow is not "a dashboard with two models". It becomes a
**model operations platform** for a fintech ledger: versioned models, gated
retraining, drift monitoring, real-time inference, canary rollout, and AIOps
incident detection. That is what an MLOps/AIOps resume needs to show.

The existing `docs/ops-impact-plan.md` is retained as the **AIOps signal
workstream** (cost, latency, recovery, disputes). This document supersedes it as
the primary roadmap.

---

## 1. Resume-ready outcomes (target state)

1. **Model registry + lineage** — every artifact has version, git SHA, dataset
   hash, feature-schema hash, metrics, stage (staging/production/archived), and
   checksum.
2. **Gated retraining pipeline** — extract → validate → train → evaluate →
   compare champion → promote/rollback, with every run persisted.
3. **Drift + performance monitoring** — feature PSI, prediction drift,
   calibration/AUC decay, forecast interval coverage, alerting with dedup and
   MTTA/MTTR.
4. **Real-time model serving** — FastAPI inference endpoints, champion/challenger
   routing, p95 latency SLO, Prometheus metrics, load-test evidence.
5. **Reproducibility** — fixed seeds, dataset/feature hashes, CI-trained
   artifacts, one-command reruns.
6. **AIOps incident engine** — rule-based anomalies across model and payment
   telemetry, deduped alerts, runbook links, incident timeline.

**Resume bullets to aim for (fill measured numbers after implementation):**

- Built end-to-end MLOps platform (Python, FastAPI, PostgreSQL, MLflow, GitHub
  Actions) for two models: versioned registry with dataset/feature/git lineage,
  gated retraining, champion/challenger promotion and rollback.
- Implemented drift and performance monitoring (PSI, calibration, forecast
  interval coverage), reducing model incident detection from days to < 15 min.
- Served models through FastAPI with p95 < 50 ms, Prometheus histograms, canary
  routing and automated rollback; validated with a repeatable load test.
- Automated retraining with data contracts and evaluation gates; cut retrain
  lead time from weekly/manual to < 10 min with 100% reproducible runs.

---

## 2. Current maturity (measured)

| Capability | Today |
|---|---|
| Models | 2 (`cash_forecast` LightGBM quantile, `decline_retry` XGBoost) |
| Artifacts | `models/*.joblib`, overwritten in place |
| Retraining | cron weekly; no validation, no gates, no run log |
| Registry | `ml.model_registry` table exists but is **unused** |
| Tracking | none (console logs only) |
| Validation | none (implicit schema assumptions) |
| Drift monitoring | none |
| Serving | batch inference script only; no inference API |
| Canary / rollback | none |
| Realized labels | `ops.retry_outcomes` now exists (simulated backfill) |
| Ops telemetry | `ops.payment_attempts` + `ops.slo_targets` now exist |
| Retry predictions | 434 rows after retrain (ROC-AUC 0.743, PR-AUC 0.418) |
| CI | Python lint/type/test + frontend; **no ML pipeline job** |

Existing test baseline: 42 Python tests, 67 Vitest tests, both green.

---

## 3. Architecture target

```
                ┌──────────────────────────────────────────────┐
                │  GitHub Actions (ML workflow)                │
                │  seed → validate → train → eval gate →       │
                │  register → artifact → smoke-test API        │
                └──────────────────┬───────────────────────────┘
                                   │
   ┌───────────────┐    ┌──────────▼──────────┐    ┌─────────────────────┐
   │ PostgreSQL    │    │ Retraining pipeline │    │ MLflow tracking     │
   │ ledger + ops  │───▶│ + data contracts    │───▶│ params/metrics/     │
   │ telemetry     │    │ + champion compare  │    │ artifacts (optional)│
   └───────┬───────┘    └──────────┬──────────┘    └─────────────────────┘
           │                       │
           │              ┌────────▼────────┐
           │              │ Model registry  │  stage: staging|production
           │              │ (Postgres)      │  lineage: git/dataset/feature
           │              └────────┬────────┘
           │                       │
   ┌───────▼────────┐    ┌─────────▼──────────┐    ┌────────────────────┐
   │ Drift monitor  │    │ Inference service  │    │ Prometheus /metrics│
   │ PSI, AUC, cov. │    │ champion + canary  │───▶│ latency, volume,    │
   │ → ml.alerts    │    │ /predict/*         │    │ drift, errors       │
   └───────┬────────┘    └─────────┬──────────┘    └────────────────────┘
           │                       │
           └───────────┬───────────┘
                       ▼
            ┌──────────────────────┐
            │ ML Platform tab      │
            │ registry, drift,     │
            │ runs, serving, AIOps │
            └──────────────────────┘
```

---

## 4. Initiative 1 — Registry, lineage, and promotion (P0)

**Why it matters:** "model registry with lineage and rollback" is the single
most recognizable MLOps signal.

**Schema changes (`ml.model_registry`):**

```sql
ALTER TABLE ml.model_registry
  ADD COLUMN stage VARCHAR DEFAULT 'staging',        -- staging|production|archived
  ADD COLUMN dataset_hash VARCHAR,
  ADD COLUMN feature_schema_hash VARCHAR,
  ADD COLUMN git_sha VARCHAR,
  ADD COLUMN artifact_sha256 VARCHAR,
  ADD COLUMN dataset_rows INTEGER,
  ADD COLUMN promoted_at TIMESTAMPTZ,
  ADD COLUMN previous_version VARCHAR;
```

**New CLI (`scripts/ml/registry.py`):**

- `register --model cash_forecast --artifact models/... --metrics-json ... --dataset ...`
- `list [--stage production]`
- `promote --model ... --version ...` (atomic: archive current, set new)
- `rollback --model ...` (restore `previous_version`)
- `verify --artifact` (checksum + loadability)

**Acceptance:** both models registered; `list` shows production/staging; rollback
restores the previous artifact and updates `ml.model_registry` in one transaction;
checksums verified on every serve.

---

## 5. Initiative 2 — Data contracts and gated retraining (P0)

**Why it matters:** real MLOps is defined by what blocks a bad model from
shipping.

**Data contracts (`scripts/ml/validation.py`):**

- Row-count floor, freshness (max `occurred_at`), null/range checks, category
  coverage (decline codes, card brands), label balance, duplicate IDs.
- Forecast: ≥ 60 days of cash-basis succeeded data, non-negative variance,
  no gaps > 2 days.
- Output: `ml.data_quality_reports` with pass/fail per check and a blocking
  status.

**Pipeline (`scripts/ml/pipeline.py`):**

Stages: `extract → validate → train → evaluate → gate → register → promote`.
- Persist `ml.pipeline_runs` (run_id, status, git_sha, dataset_hash, metrics,
  gate_status, duration, error).
- **Retry gate:** ROC-AUC ≥ champion − 0.01, PR-AUC ≥ champion − 0.01,
  calibration Brier ≤ 0.25, prediction coverage ≥ 95%.
- **Forecast gate:** pinball loss ≤ champion × 1.05, P10–P90 coverage in
  [0.75, 0.95], MAE not worse than champion.
- No champion (first run) → promote automatically to `staging`, require manual
  promotion to `production`.
- Non-zero exit code on gate failure for CI.

**MLflow (`scripts/ml/tracking.py`):** wrap runs (params, metrics, artifact) when
`MLFLOW_TRACKING_URI` is set; Postgres run log remains the source of truth.
Add `mlflow` to an optional `mlops` dependency group so CI can run without it.

**Acceptance:** a deliberately corrupted dataset fails validation and blocks
training; a worse model fails the gate and does not replace production; run
history is visible with duration and outcome.

---

## 6. Initiative 3 — Drift and performance monitoring (P0)

**Why it matters:** the "Ops" in MLOps. This is the strongest AIOps story.

**Monitor (`scripts/ml/monitor.py`), run every 15–60 min:**

- **Feature drift:** PSI on `amount_usd`, `occurred_hour`, `decline_code`,
  `card_brand`, `card_funding`, customer decline velocity (top 8 features).
- **Prediction drift:** PSI/KS on retry probabilities (current vs training
  reference distribution persisted at train time).
- **Performance decay:** once `ops.retry_outcomes` labels arrive, compute
  AUC, PR-AUC, Brier score, calibration error, and recovery-rate error.
- **Forecast monitoring:** rolling pinball loss/MAE against realized cash flows;
  P10–P90 empirical coverage.
- **Freshness:** last prediction/scoring age.

Persist to `ml.model_monitoring` and raise deduped `ml.alerts` when:
`PSI > 0.2`, `AUC drop > 0.05`, `coverage < 0.75 or > 0.95`, `scored_at > 24h`.

**AIOps triggers:** drift alert can enqueue a retraining pipeline run
(`monitor.py --trigger-retrain`), closing the loop from detection to retrain.

**Acceptance:** injecting a shifted feature distribution raises a PSI alert with
the right feature and severity; labels produce calibration metrics; alerts dedup
by `(model, metric, window)`.

---

## 7. Initiative 4 — Inference service, canary, latency (P1)

**Why it matters:** model serving is where MLOps meets latency and reliability.

**New `scripts/api/ml_routes.py` (APIRouter):**

- `GET /models` — registry view with stages, metrics, versions.
- `POST /predict/retry` — single decline scoring; returns probability, action,
  expected recovery, `model_version`.
- `POST /predict/retry/batch` — up to 500 rows; p95 measured.
- `GET /predict/cashflow` — next 91 days from champion forecast (cached).
- `GET /reports/mlops` — registry + drift + runs + serving + alerts.
- `POST /models/{name}/promote` and `/rollback` (admin-gated later).

**Serving mechanics:**

- Process-level model cache with a lock; champion + optional challenger loaded
  from the registry and verified by checksum.
- `ML_CANARY_PCT` routes a deterministic hash of `transaction_id` to challenger.
- Log every call to `ml.inference_log` (request_id, version, latency, input hash,
  prediction, canary flag) — no raw PII.
- Prometheus-style `/metrics`: `ml_inference_latency_ms` histogram,
  `ml_predictions_total{model,version,status}`, `model_load_seconds`,
  `ml_drift_psi{feature}`, `ml_alerts_open`.

**Load test (`scripts/utils/load_test_inference.py`):** fixed concurrency,
record p50/p95/p99 and error rate into `ml.serving_benchmarks`.
Target: retry scoring p95 < 50 ms; forecast endpoint < 150 ms (cached).

**Acceptance:** endpoints return the registry version; canary split is
observable; benchmark report persisted; checksum mismatch refuses to serve.

---

## 8. Initiative 5 — ML Platform dashboard (P1)

**Why it matters:** makes the MLOps work visible in the product, not just in CLI.

New tab **ML Platform** (admin + ops; optionally a new `mlops` role):

1. **Model registry** — model, version, stage, primary metric, trained_at,
   git SHA (short), dataset rows; promote/rollback controls.
2. **Pipeline runs** — status, duration, gate result, failure reason; last 20.
3. **Drift monitor** — PSI bars per feature with threshold line, prediction
   drift, AUC/calibration trend.
4. **Serving SLO** — QPS, p50/p95/p99, error rate, canary split, model load time.
5. **Data quality** — pass/fail checks and freshness.
6. **AIOps feed** — alerts with severity, dedup count, runbook, MTTA/MTTR.

Keep the payment-ops cards (cost, recovery, latency) in the Ops tab; the ML
Platform tab consumes the same telemetry for model health.

**Acceptance:** all values come from `ml.*`/`ops.*` tables; no hardcoded
health scores; tab obeys RBAC; mobile layout holds.

---

## 9. Initiative 6 — CI/CD for ML (P1)

New `.github/workflows/ml.yml`:

1. Start PostgreSQL 16, seed synthetic data.
2. Run data validation (fail on error).
3. Train both models with fixed seeds.
4. Run evaluation gates against thresholds.
5. Upload artifacts (`models/*.joblib`, run metadata) and register versions.
6. Start FastAPI, smoke-test `/health`, `/models`, `/predict/retry`.
7. Run a short load test and assert p95 budget.

Add `make ml-pipeline`, `make ml-monitor`, `make ml-bench`, `make ml-registry`.

**Acceptance:** workflow fails if validation or a gate fails; artifacts and run
IDs are attached to the workflow summary.

---

## 10. Initiative 7 — AIOps incident engine (P2)

- Alert rules across model + payment telemetry with severity and runbooks.
- Dedup by `(source, metric, window)`; incident states
  `open → acknowledged → resolved`; timestamps for MTTA/MTTR.
- Root-cause hints: if drift + AUC drop on the same feature, link them; if
  latency breach and error spike coincide, flag the rail.
- Incident timeline endpoint + card.

**Acceptance:** simulated incident opens, dedups repeated triggers, resolves, and
reports MTTA/MTTR.

---

## 11. Sequencing

| Phase | Scope | Definition of done |
|---|---|---|
| 0 (done) | ops telemetry, retry predictions, SLO targets | 434 predictions, attempts table populated |
| 1 (1–2 days) | registry + lineage + validation + pipeline + gates + tests | both models registered; bad data blocked; gate failure keeps champion |
| 2 (1–2 days) | drift/performance monitor + alerts + inference API + Prometheus + load test | PSI alert fires on injected drift; p95 measured and persisted |
| 3 (1 day) | ML Platform tab + AIOps incident engine + ML CI workflow + docs | end-to-end demo from drift → retrain → gate → promote → serve |

**Deliberate non-goals:** Kubernetes, feature store, distributed training. They
add infrastructure without adding resume signal at this scale.

---

## 12. Guardrails and correctness

- Time-based train/validation splits only — never random splits on time series.
- Reference distributions saved at training time; drift compares like with like.
- Promotion is transactional; only one `production` row per model.
- Serving refuses artifacts with a checksum mismatch.
- No raw customer identifiers in inference logs; hash inputs.
- Evaluation on realized labels (`ops.retry_outcomes`, realized cash) not on
  training data.
- Every dashboard number traceable to a named table/query.

---

## 13. Demo script (for interviews)

1. Show registry: two models, versions, git SHA, dataset hash, stage.
2. Inject drift into retry features; monitor raises PSI alert within one cycle.
3. Alert triggers retraining; pipeline validates data and runs.
4. Challenger loses on PR-AUC; gate blocks promotion — production unchanged.
5. Fix data; challenger wins; promote with canary at 10%.
6. Hit `/predict/retry`; show version in response and p95 in `/metrics`.
7. Roll back to the previous version and show the registry update.
8. Open ML Platform tab: runs, drift, serving SLO, AIOps timeline.

That is an MLOps/AIOps story with evidence at every step.

---

## 14. First implementation step

Phase 1 order:

1. Migration `010`: registry columns + `ml.pipeline_runs`, `ml.data_quality_reports`,
   `ml.model_monitoring`, `ml.inference_log`, `ml.alerts`, `ml.serving_benchmarks`.
2. `scripts/ml/registry.py` + register existing two artifacts with lineage.
3. `scripts/ml/validation.py` + contracts.
4. `scripts/ml/pipeline.py` with gates and run ledger.
5. Make targets + tests for promotion/rollback and gate failure.
