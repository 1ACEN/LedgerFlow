# LedgerFlow — Architecture Evidence & Governance Ledger

This document maintains the Phase 6 evidence ledger required by [consolidated-business-impact-plan.md](file:///d:/LedgerFlow/docs/consolidated-business-impact-plan.md), tracking architectural decisions (`Adopt`, `Benchmark`, `Defer`), data governance ownership, and external citation verification.

---

## 1. Architecture Proposal Decisions

| Proposal | Decision | Rationale & Measured Evidence | Code Pointer |
|---|---|---|---|
| Durable `event_inbox` + retryable worker + bounded replay | **Adopt** | Required for idempotent webhook receipt, out-of-order convergence, and crash recovery without duplicate ledger mutations. Verified across 6 convergence tests. | [inbox.py](file:///d:/LedgerFlow/scripts/ingestion/inbox.py) |
| Incremental `analytics.daily_cash_summary` + dirty-period cumulative propagation | **Adopt** | Measured **4.77 ms** (16 rows) vs **48.88 ms** (10,302 rows) full rebuild on live PostgreSQL `ledgerflow` with identical totals. | [inbox.py](file:///d:/LedgerFlow/scripts/ingestion/inbox.py) |
| PostgreSQL `GENERATED ALWAYS` minor-unit USD conversion + `fx_rates` | **Adopt** | Fixes inverted `EUR`/`GBP` rates and zero-decimal `JPY` 100x scaling bug across views and manual entry. | [currency.py](file:///d:/LedgerFlow/scripts/utils/currency.py) |
| Extended ML registry (`ml.model_versions`), PIT features, and `ModelServingCache` | **Adopt** | Prevents temporal leakage, rejects corrupt/incompatible artifacts while preserving working production model, and enforces single-production concurrency safety. | [registry.py](file:///d:/LedgerFlow/scripts/ml/registry.py) |
| PyTorch CPU LSTM Autoencoder for Payment Anomaly Detection | **Benchmark → Defer (Live) / Retain Baseline** | Live `ops.payment_attempts` failed the per-rail 5m/15m/60m density gate (`mean_density = 1.97%` at 15m). Baseline Isolation Forest + Rolling MAD remains in production. In controlled dense synthetic replay (`synthetic_incident_replay`), LSTM achieved 1.0 recall and 0.0s median delay vs 1350.0s on Isolation Forest; revisit when live rail density meets gate. | [train_ops_anomaly.py](file:///d:/LedgerFlow/scripts/ml/train_ops_anomaly.py) |
| ONNX Runtime conversion for ML serving | **Defer** | Measured LightGBM 91-day inference (`1.72 ms`) and cached XGBoost online scoring already sit well within serving SLO targets (`< 50 ms` retry, `< 150 ms` forecast) without adding ONNX export parity complexity. | [phase0-baseline-report.md](file:///d:/LedgerFlow/docs/phase0-baseline-report.md) |
| Database sharding / distributed Kafka messaging / analytics DB isolation | **Defer** | Current single PostgreSQL instance handles concurrent burst ingestion, report queries, and ML inference cleanly; defer until measured connection-pool saturation or drain time exceeds SLOs. | [phase6_governance.py](file:///d:/LedgerFlow/scripts/utils/phase6_governance.py) |

---

## 2. Evidence Ledger & External Reference Audit

| Claim | Source | Evidence Grade | Applicability Conditions | Verification / Citation Status | Code / Doc Pointer |
|---|---|---|---|---|---|
| Monzo incident / microservice reliability practices | External architecture discussion | Unverified | Requires primary engineering blog verification & matching scale | **Marked unsuitable for formal citation** until verified against primary Monzo engineering postmortems | N/A (not cited as factual benchmark) |
| Kuda payment ledger scaling claims | External architecture discussion | Unverified | Requires primary engineering documentation | **Marked unsuitable for formal citation** until verified | N/A (not cited as factual benchmark) |
| Stripe idempotency keys & webhook signature semantics | Stripe API design + local implementation | Verified (API contract) | Applies to Stripe webhook receiver & `event_inbox` deduplication | Verified via `stripe.Webhook.construct_event` & `UNIQUE (provider, provider_event_id)` | [webhooks.py](file:///d:/LedgerFlow/scripts/api/webhooks.py), [inbox.py](file:///d:/LedgerFlow/scripts/ingestion/inbox.py) |
| Uber payment/anomaly architecture claims | External architecture discussion | Unverified | High-volume multi-region payment orchestration | **Marked unsuitable for formal citation** until verified against primary Uber engineering sources | N/A (not cited as factual benchmark) |
| Incremental summary faster than full rebuild with parity | Measured local benchmark (`ledgerflow` 14,138 txns) | Measured (Local) | Single-day dirty period update on 10,302 cash rows | Observed `4.77 ms` incremental vs `48.88 ms` full rebuild; exact row parity asserted | [test_phase2_inbox_replay.py](file:///d:/LedgerFlow/tests/unit/test_phase2_inbox_replay.py) |
| Retry baseline ROC-AUC 0.7432 / PR-AUC 0.4179 (`v20261123_144924`) | Measured artifact & Phase 0 audit | Measured (Simulated Data) | Based on 434 declines (152 mature 7d labels) in simulated dataset | Refresh when observed production retry labels accumulate | [phase0-baseline-report.md](file:///d:/LedgerFlow/docs/phase0-baseline-report.md) |

---

## 3. Dataset Ownership, Retention & Contracts

| Dataset / Schema | Owner | Access Policy | Retention & Deletion | Contract / Migration Safety |
|---|---|---|---|---|
| `public.transactions`, `journal_*`, `settlement_*` | CFO / Finance & Platform | Role-gated API (`admin`, `cfo`, `ops`, `executive` read; `admin`/`cfo`/`ops` write) | Immutable ledger; corrections via reversals / superseding matches | Additive migrations (`001`–`014`), minor-unit `BIGINT` + `fx_rate_source` |
| `public.event_inbox` | Platform / Ingestion | `admin` (replay/purge), `ops` (read) | Sensitive fields redacted pre-store; `payload_json` purged after 90 days (`retain_until`), SHA-256 hash retained | `UNIQUE (provider, provider_event_id)` + `schema_version` |
| `ml.*` (`model_versions`, `serving_logs`, `drift_reports`) | ML Lead / Fintech Ops | `admin` (promote/rollback), `ops`/`cfo` (read/score) | Immutable versioned artifact paths; `serving_logs` stores `input_hash` only (zero PII) | SHA-256 + `feature_columns` check before swap |
| `ops.*` & `aiops.*` | Fintech Ops / AIOps | `admin`, `ops`, `cfo` | Resolved `ml.ops_anomalies` pruned after 90 days | Explicit `entry_type` (`simulated` vs `observed` vs `incremental_vs_control`) |
