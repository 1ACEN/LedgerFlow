# LedgerFlow — Phase 0 Baseline Audit Report

- **Snapshot ID:** `snap_phase0_20261204_055927`
- **Generated At (UTC):** `2026-12-04T05:59:27.842723+00:00`
- **Data Cutoff (`MAX(occurred_at)`):** `2026-11-17T00:10:04.201007+05:30`
- **Snapshot Checksum (SHA-256):** `8c3bc069a50e36af06a49e2dd83ba39ce6839fe6fda0dcb8bab03ddbd45c6dfb`

## 1. Database Counts & Time Coverage

- **`transactions` total rows:** 14,138
- **`occurred_at` range:** `2025-11-01T07:00:54.629078+05:30` → `2026-11-17T00:10:04.201007+05:30`
- **`ingested_at` range:** `2026-11-07T13:56:01.614723+05:30` → `2026-11-17T00:10:04.201007+05:30`
- **Distinct currencies:** 6

### Per-Rail Volumes (`transactions`)

| Rail | Total | Succeeded | Failed | Pending | Disputed | Date Range |
|---|---:|---:|---:|---:|---:|---|
| `stripe` | 8,063 | 7,655 | 262 | 99 | 14 | `2025-11-01` → `2026-11-16` |
| `plaid` | 2,579 | 2,427 | 98 | 36 | 7 | `2025-11-01` → `2026-11-16` |
| `ach` | 2,276 | 2,150 | 66 | 44 | 1 | `2025-11-01` → `2026-11-16` |
| `adyen` | 508 | 486 | 16 | 4 | 2 | `2025-11-01` → `2026-11-10` |
| `manual_journal` | 500 | 483 | 11 | 3 | 3 | `2025-11-02` → `2026-11-07` |
| `wire` | 212 | 200 | 9 | 3 | 0 | `2025-11-01` → `2026-11-04` |

### Per-Rail & Per-Stage Telemetry (`ops.payment_attempts`)

| Rail | Stage | Attempts | Succeeded | P50 (ms) | P95 (ms) | P99 (ms) |
|---|---|---:|---:|---:|---:|---:|
| `stripe` | `webhook` | 5,180 | 5,180 | 219.0 | 367.1 | 429.0 |
| `stripe` | `authorize` | 5,180 | 4,798 | 167.0 | 300.0 | 380.2 |
| `plaid` | `webhook` | 1,743 | 1,743 | 223.0 | 369.0 | 423.0 |
| `plaid` | `authorize` | 1,743 | 1,595 | 433.0 | 863.8 | 1094.6 |
| `ach` | `authorize` | 1,516 | 1,393 | 828.5 | 1966.0 | 2613.2 |
| `adyen` | `authorize` | 347 | 325 | 184.0 | 348.8 | 485.8 |
| `manual_journal` | `authorize` | 335 | 319 | 71.0 | 108.0 | 140.0 |
| `wire` | `authorize` | 140 | 130 | 1748.0 | 4921.1 | 6001.6 |

## 2. Provenance Audit

| `batch_id` Prefix | Provenance Class | Rows | Min `occurred_at` | Max `occurred_at` |
|---|---|---:|---|---|
| `demo` | `simulated_demo_stream` | 8,983 | `2026-11-02T14:10:13+05:30` | `2026-11-17T00:10:04.201007+05:30` |
| `batch` | `simulated_generator` | 5,155 | `2025-11-01T07:00:54.629078+05:30` | `2026-11-07T22:41:44.152480+05:30` |

- `ops.payment_attempts`: backfilled from `transactions` via `scripts/utils/backfill_ops_telemetry.py` (`seed=42`).
- `ops.retry_outcomes`: simulated from `ml.decline_predictions` via `scripts/utils/backfill_ops_telemetry.py` (`seed=49`).
- `ops.impact_ledger`: modelled baseline estimates via `scripts/utils/backfill_ops_telemetry.py`.

## 3. Currency & FX Audit (Phase 1 Action Items Identified)

| Currency | Rows | Min FX Rate | Max FX Rate | Current `SUM(amount_usd)` |
|---|---:|---:|---:|---:|
| `USD` | 12,338 | 1.0 | 1.0 | $10,325,392.43 |
| `EUR` | 782 | 0.92 | 0.92 | $2,049,284.11 |
| `GBP` | 477 | 0.79 | 0.79 | $996,912.80 |
| `JPY` | 237 | 0.0067 | 0.0067 | $4,487.68 |
| `CAD` | 162 | 0.73 | 0.73 | $398,186.76 |
| `AUD` | 142 | 0.65 | 0.65 | $250,186.41 |

> **Audit finding:** `EUR` (`0.92`) and `GBP` (`0.79`) use USD-per-foreign inverted rates relative to `amount * fx_rate / 100.0`, and `JPY` (`0.0067`) is divided by `100.0` in the generated column despite being a zero-decimal currency. Phase 1 fixes minor-unit exponents and dated FX rate attribution.

## 4. Retry Label Maturity & Historical Baseline Reconciliation

- **Total eligible decline events:** 434
- **Mature (>= 7 days before cutoff):** 152 (positive 7d recoveries: 5, negative: 147)
- **Immature (< 7 days before cutoff):** 282
- **`ml.decline_predictions` rows:** 434 (`actionable`: 286, `expected_recovery_usd`: $53,238.09, `scored_at`: `2026-11-23T20:19:25.421173+05:30`)

### Historical Baseline Reconciliation (`0` vs `434` retry predictions & registry gaps)

- **Why 0 vs 434:** Prior snapshots before `scripts/ml/train_retry.py` ran on `2026-11-23` had `0` rows in `ml.decline_predictions`. Running `train_retry.py` (with `limit` raised from `100` to `2000`) scored all `434` recent unrecovered declines.
- **`ml.model_registry`:** `0` rows currently registered; model metadata lives only inside `.joblib` bundles.
- **`ml.cash_flow_forecast` vs `.joblib`:** DB contains `91` rows for `forecast_date=2026-11-16` with `model_version=v2.1-calibrated` (`feature_set_version=None`), whereas `models/cash_forecast.joblib` carries version `v20261112_081114`.
- **`ml.ops_anomalies`:** `0` rows in DB — current `/reports/ops` returns 3 hardcoded placeholder anomalies.

## 5. Dispute Outcomes (`analytics.disputes`)

| Status | Count | Exposure (USD) |
|---|---:|---:|
| `warning_under_review` | 9 | $36,245.82 |
| `lost` | 7 | $8,741.40 |
| `won` | 6 | $5,967.38 |
| `warning_needs_response` | 5 | $45,702.16 |

## 6. Model Baselines & Measured Runtime

- **`decline_retry` (XGBoost):** version `v20261123_144924`, trained `2026-11-23T14:49:24.839230+00:00`, size `49,933` B, SHA-256 `d2791e26c40f6697...`
  - Validation metrics: `ROC-AUC = 0.7432`, `PR-AUC = 0.4179` (val support = 73)
  - Measured load: `3299.76 ms`; 100-row batch predict: `61.94 ms`
- **`cash_forecast` (LightGBM Quantile):** version `v20261112_081114`, trained `2026-11-12T08:11:14.670827+00:00`, size `374,116` B, SHA-256 `451e5e570f4f8d27...`
  - Validation metrics: P10 MAE `$16,339.68` (pinball `2,207.57`), P50 MAE `$8,489.11`, P90 MAE `$9,994.94`
  - Measured load: `69.57 ms`; 91-day predict: `1.72 ms`

## 7. Workload Targets & DL Experiment Feasibility Gate

| Target | Threshold / Budget |
|---|---|
| Retry scoring serving latency | p95 < 50 ms (batch <= 500 rows) |
| Cash forecast endpoint | p95 < 150 ms (cached DB read) |
| Report freshness | Explicit `retrieved_at` + `latest_source_event_at`; stale alert > 15 min in live mode |
| Anomaly detection false-alert budget | <= 1.0 false alert per rail-day; median detection delay < 15 min on sustained incidents |
| Conditional DL (LSTM Autoencoder) gate | Requires verified per-rail bucket density and held-out incident replays; must beat seasonal + rolling + Isolation Forest baselines |

## 8. Published Metric Definitions (`audit.metric_definitions`)

| Metric Key | Owner | Currency | Time Window | Source |
|---|---|---|---|---|
| `payment_recovery_net_per_eligible_invoice` | Fintech Ops / ML Lead | USD | 7-day post-decline maturity window | `ops.retry_outcomes JOIN ml.decline_predictions` |
| `payment_processing_net_cost_per_success` | Fintech Ops / CFO | USD | Trailing 30 days (aligned to MAX(occurred_at)) | `transactions` |
| `gateway_authorization_success_rate` | Fintech Ops | N/A (Percentage) | Trailing 24h / daily per rail | `analytics.success_rate_daily` |
| `rail_p95_authorization_latency_ms` | Platform / Fintech Ops | N/A (Milliseconds) | Trailing 30 days / full backfill | `ops.payment_attempts` |
| `treasury_cash_balance_forecast_error` | CFO / Treasury & ML Lead | USD | Rolling 7d, 28d, 91d horizons | `ml.cash_flow_forecast JOIN analytics.daily_cash_position` |
| `ar_dso_days` | Credit & Risk Lead | USD (Days) | Trailing 90 days | `analytics.ar_aging JOIN transactions` |
| `ops_incident_detection_delay_recall` | AIOps / Platform Lead | N/A (Seconds / Rate) | Per evaluation replay / rolling 30 days | `ml.ops_anomalies` |
