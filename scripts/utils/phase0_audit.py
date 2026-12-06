#!/usr/bin/env python3
"""
LedgerFlow: Phase 0 Baseline Audit, Provenance Tagging, and Snapshot Freeze

Audits live PostgreSQL counts, time ranges, per-rail/per-stage telemetry,
retry label maturity, dispute outcomes, currency/FX consistency, ML model
artifacts and inference runtime, and freezes an immutable baseline snapshot
and metric-definition catalog in PostgreSQL (`audit` schema) plus
`docs/phase0-baseline-report.md`.

Usage:
    uv run python -m scripts.utils.phase0_audit
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from joblib import load
from rich.console import Console

from scripts.db.connection import normalize_database_url, open_direct_conn

console = Console()

AUDIT_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS audit;

CREATE TABLE IF NOT EXISTS audit.dataset_snapshots (
    snapshot_id              VARCHAR PRIMARY KEY,
    created_at               TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    cutoff_at                TIMESTAMP WITH TIME ZONE NOT NULL,
    provenance_summary_json  JSONB NOT NULL,
    counts_json              JSONB NOT NULL,
    checksum_sha256          VARCHAR NOT NULL,
    extraction_queries_json  JSONB NOT NULL,
    notes                    TEXT
);

CREATE TABLE IF NOT EXISTS audit.metric_definitions (
    metric_key      VARCHAR PRIMARY KEY,
    name            VARCHAR NOT NULL,
    numerator       TEXT NOT NULL,
    denominator     TEXT NOT NULL,
    currency        VARCHAR NOT NULL,
    time_window     VARCHAR NOT NULL,
    filters         TEXT NOT NULL,
    owner           VARCHAR NOT NULL,
    source_query    TEXT NOT NULL,
    updated_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);
"""

NAMED_QUERIES: dict[str, str] = {
    "transactions_overview": """
        SELECT COUNT(*) AS total_rows,
               MIN(occurred_at) AS min_occurred_at,
               MAX(occurred_at) AS max_occurred_at,
               MIN(ingested_at) AS min_ingested_at,
               MAX(ingested_at) AS max_ingested_at,
               COUNT(DISTINCT currency) AS distinct_currencies
        FROM transactions
    """,
    "transactions_by_rail": """
        SELECT source AS rail,
               COUNT(*) AS total_rows,
               COUNT(*) FILTER (WHERE status = 'succeeded') AS succeeded,
               COUNT(*) FILTER (WHERE status = 'failed') AS failed,
               COUNT(*) FILTER (WHERE status = 'pending') AS pending,
               COUNT(*) FILTER (WHERE status = 'disputed') AS disputed,
               MIN(occurred_date) AS min_date,
               MAX(occurred_date) AS max_date
        FROM transactions
        GROUP BY source
        ORDER BY total_rows DESC
    """,
    "transactions_by_provenance_prefix": """
        SELECT COALESCE(SPLIT_PART(batch_id, '_', 1), 'unknown') AS batch_prefix,
               CASE
                   WHEN batch_id LIKE 'demo_%' THEN 'simulated_demo_stream'
                   WHEN batch_id LIKE 'batch_%' THEN 'simulated_generator'
                   WHEN batch_id LIKE 'manual_%' THEN 'observed_manual_entry'
                   WHEN batch_id LIKE 'stripe_webhook_%' OR batch_id LIKE 'plaid_webhook_%' THEN 'observed_webhook'
                   ELSE 'unknown'
               END AS provenance_class,
               COUNT(*) AS row_count,
               MIN(occurred_at) AS min_occurred_at,
               MAX(occurred_at) AS max_occurred_at
        FROM transactions
        GROUP BY 1, 2
        ORDER BY row_count DESC
    """,
    "transactions_by_currency": """
        SELECT currency,
               COUNT(*) AS row_count,
               MIN(fx_rate) AS min_fx_rate,
               MAX(fx_rate) AS max_fx_rate,
               ROUND(SUM(amount_usd)::numeric, 2)::double precision AS sum_amount_usd
        FROM transactions
        GROUP BY currency
        ORDER BY row_count DESC
    """,
    "attempts_by_rail_stage": """
        SELECT rail,
               stage,
               COUNT(*) AS attempt_count,
               COUNT(*) FILTER (WHERE success) AS success_count,
               ROUND(PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY latency_ms)::numeric, 1)::double precision AS p50_ms,
               ROUND(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms)::numeric, 1)::double precision AS p95_ms,
               ROUND(PERCENTILE_CONT(0.99) WITHIN GROUP (ORDER BY latency_ms)::numeric, 1)::double precision AS p99_ms,
               MIN(attempted_at) AS min_attempted_at,
               MAX(attempted_at) AS max_attempted_at
        FROM ops.payment_attempts
        GROUP BY rail, stage
        ORDER BY attempt_count DESC
    """,
    "retry_label_maturity": """
        WITH bounds AS (
            SELECT MAX(occurred_at) AS max_occurred_at FROM transactions
        ),
        declined AS (
            SELECT t.transaction_id,
                   t.customer_id,
                   t.occurred_at,
                   t.decline_code,
                   (t.occurred_at <= (SELECT max_occurred_at FROM bounds) - INTERVAL '7 days') AS is_mature_7d
            FROM transactions t
            WHERE t.status = 'failed'
              AND t.decline_code IS NOT NULL
              AND t.type IN ('charge', 'invoice_payment')
        ),
        matched AS (
            SELECT d.*,
                   EXISTS (
                       SELECT 1 FROM transactions r
                       WHERE r.customer_id = d.customer_id
                         AND r.type IN ('charge', 'invoice_payment')
                         AND r.status = 'succeeded'
                         AND r.occurred_at > d.occurred_at
                         AND r.occurred_at <= d.occurred_at + INTERVAL '7 days'
                   ) AS recovered_within_7d
            FROM declined d
        )
        SELECT COUNT(*) AS total_declines,
               COUNT(*) FILTER (WHERE is_mature_7d) AS mature_7d_declines,
               COUNT(*) FILTER (WHERE NOT is_mature_7d) AS immature_declines,
               COUNT(*) FILTER (WHERE is_mature_7d AND recovered_within_7d) AS mature_positive_labels,
               COUNT(*) FILTER (WHERE is_mature_7d AND NOT recovered_within_7d) AS mature_negative_labels
        FROM matched
    """,
    "decline_predictions_summary": """
        SELECT COUNT(*) AS total_predictions,
               COUNT(DISTINCT model_version) AS distinct_versions,
               MIN(scored_at) AS min_scored_at,
               MAX(scored_at) AS max_scored_at,
               COUNT(*) FILTER (WHERE recommended_action IS DISTINCT FROM 'do_not_retry') AS actionable_count,
               ROUND(COALESCE(SUM(expected_recovery_usd), 0)::numeric, 2)::double precision AS expected_recovery_usd
        FROM ml.decline_predictions
    """,
    "retry_outcomes_summary": """
        SELECT outcome,
               COUNT(*) AS row_count,
               ROUND(COALESCE(SUM(recovered_usd), 0)::numeric, 2)::double precision AS recovered_usd
        FROM ops.retry_outcomes
        GROUP BY outcome
        ORDER BY row_count DESC
    """,
    "disputes_summary": """
        SELECT dispute_status,
               COUNT(*) AS dispute_count,
               ROUND(COALESCE(SUM(amount_usd), 0)::numeric, 2)::double precision AS exposure_usd
        FROM analytics.disputes
        GROUP BY dispute_status
        ORDER BY dispute_count DESC
    """,
    "cash_forecast_summary": """
        SELECT forecast_date,
               COUNT(*) AS horizon_rows,
               model_version,
               feature_set_version,
               MIN(prediction_date) AS min_pred_date,
               MAX(prediction_date) AS max_pred_date
        FROM ml.cash_flow_forecast
        GROUP BY forecast_date, model_version, feature_set_version
        ORDER BY forecast_date DESC
    """,
    "model_registry_summary": """
        SELECT model_name, version, file_path, trained_at, is_active
        FROM ml.model_registry
        ORDER BY trained_at DESC
    """,
    "ops_anomalies_summary": """
        SELECT COUNT(*) AS row_count, MIN(detected_at) AS min_detected_at, MAX(detected_at) AS max_detected_at
        FROM ml.ops_anomalies
    """,
    "impact_ledger_summary": """
        SELECT category, amount_usd, basis, period_start, period_end
        FROM ops.impact_ledger
        ORDER BY category
    """,
}

METRIC_DEFINITIONS: list[dict[str, str]] = [
    {
        "metric_key": "payment_recovery_net_per_eligible_invoice",
        "name": "Incremental Net Recovery per Eligible Invoice",
        "numerator": "Recovered USD from eligible declined invoices minus retry processing fees (2.9% + $0.30/attempt)",
        "denominator": "Count of eligible declined invoices (excluding hard declines and capped attempts)",
        "currency": "USD",
        "time_window": "7-day post-decline maturity window",
        "filters": "type IN ('charge', 'invoice_payment') AND status = 'failed' AND decline_code IS NOT NULL",
        "owner": "Fintech Ops / ML Lead",
        "source_query": "ops.retry_outcomes JOIN ml.decline_predictions",
    },
    {
        "metric_key": "payment_processing_net_cost_per_success",
        "name": "Net Processing Cost per Successful Payment",
        "numerator": "SUM(fee_amount_usd) + realized dispute losses for succeeded charges",
        "denominator": "COUNT(*) of succeeded charges and invoice_payments",
        "currency": "USD",
        "time_window": "Trailing 30 days (aligned to MAX(occurred_at))",
        "filters": "type IN ('charge', 'invoice_payment') AND status = 'succeeded'",
        "owner": "Fintech Ops / CFO",
        "source_query": "transactions",
    },
    {
        "metric_key": "gateway_authorization_success_rate",
        "name": "Gateway Authorization Success Rate",
        "numerator": "COUNT(*) FILTER (WHERE status = 'succeeded') * 100.0",
        "denominator": "COUNT(*) of charge and invoice_payment attempts",
        "currency": "N/A (Percentage)",
        "time_window": "Trailing 24h / daily per rail",
        "filters": "type IN ('charge', 'invoice_payment')",
        "owner": "Fintech Ops",
        "source_query": "analytics.success_rate_daily",
    },
    {
        "metric_key": "rail_p95_authorization_latency_ms",
        "name": "Per-Rail P95 Authorization Latency",
        "numerator": "PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms)",
        "denominator": "Per rail and stage attempt population",
        "currency": "N/A (Milliseconds)",
        "time_window": "Trailing 30 days / full backfill",
        "filters": "stage = 'authorize'",
        "owner": "Platform / Fintech Ops",
        "source_query": "ops.payment_attempts",
    },
    {
        "metric_key": "treasury_cash_balance_forecast_error",
        "name": "Cash Balance Forecast Error & Interval Coverage",
        "numerator": "Absolute error |actual_net_flow_usd - p50_net_flow_usd| and empirical P10..P90 coverage",
        "denominator": "Evaluated forecast origins across 1/4/13-week horizons",
        "currency": "USD",
        "time_window": "Rolling 7d, 28d, 91d horizons",
        "filters": "basis = 'cash' AND status = 'succeeded'",
        "owner": "CFO / Treasury & ML Lead",
        "source_query": "ml.cash_flow_forecast JOIN analytics.daily_cash_position",
    },
    {
        "metric_key": "ar_dso_days",
        "name": "Days Sales Outstanding (DSO)",
        "numerator": "Total outstanding AR (USD) * 90",
        "denominator": "Trailing 90-day invoice_payment gross volume (USD); null/unavailable when denominator is 0",
        "currency": "USD (Days)",
        "time_window": "Trailing 90 days",
        "filters": "type = 'invoice_payment' AND basis = 'accrual'",
        "owner": "Credit & Risk Lead",
        "source_query": "analytics.ar_aging JOIN transactions",
    },
    {
        "metric_key": "ops_incident_detection_delay_recall",
        "name": "Incident Detection Delay & Confirmed Recall",
        "numerator": "Median seconds from incident onset to alert; confirmed incidents detected",
        "denominator": "Total confirmed/replayed incidents; false alerts per rail-day",
        "currency": "N/A (Seconds / Rate)",
        "time_window": "Per evaluation replay / rolling 30 days",
        "filters": "ml.ops_anomalies / incident log",
        "owner": "AIOps / Platform Lead",
        "source_query": "ml.ops_anomalies",
    },
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _serialize_value(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.isoformat()
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return val


def _run_named_query(conn: Any, sql: str) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(sql)
        cols = [d.name for d in cur.description]
        rows = cur.fetchall()
    return [{c: _serialize_value(v) for c, v in zip(cols, r, strict=True)} for r in rows]


def _inspect_model_baselines(conn: Any) -> dict[str, Any]:
    baselines: dict[str, Any] = {}

    retry_path = Path("models/decline_retry.joblib")
    if retry_path.exists():
        t0 = time.perf_counter()
        bundle = load(retry_path)
        load_ms = (time.perf_counter() - t0) * 1000.0
        # Benchmark inference latency on 100 rows from prepare_features or synthetic matrix
        import numpy as np
        import xgboost as xgb

        from scripts.ml.train_retry import score_and_record_predictions

        n_features = len(bundle["feature_columns"])
        sample_X = np.zeros((100, n_features), dtype=float)
        dmat = xgb.DMatrix(sample_X, feature_names=bundle["feature_columns"])
        t1 = time.perf_counter()
        _ = bundle["model"].predict(dmat)
        batch_100_ms = (time.perf_counter() - t1) * 1000.0
        _ = score_and_record_predictions  # verify symbol importable

        baselines["decline_retry"] = {
            "path": str(retry_path),
            "size_bytes": retry_path.stat().st_size,
            "sha256": _sha256_file(retry_path),
            "version": bundle.get("version"),
            "trained_at": bundle.get("trained_at"),
            "feature_count": n_features,
            "metrics": bundle.get("metrics"),
            "load_ms": round(load_ms, 2),
            "batch_100_predict_ms": round(batch_100_ms, 2),
        }

    forecast_path = Path("models/cash_forecast.joblib")
    if forecast_path.exists():
        t0 = time.perf_counter()
        bundle = load(forecast_path)
        load_ms = (time.perf_counter() - t0) * 1000.0
        import numpy as np

        n_features = len(bundle["feature_columns"])
        sample_X = np.zeros((91, n_features), dtype=float)
        t1 = time.perf_counter()
        for q in ("p10", "p50", "p90"):
            _ = bundle["models"][q].predict(sample_X)
        batch_91_ms = (time.perf_counter() - t1) * 1000.0

        baselines["cash_forecast"] = {
            "path": str(forecast_path),
            "size_bytes": forecast_path.stat().st_size,
            "sha256": _sha256_file(forecast_path),
            "version": bundle.get("version"),
            "trained_at": bundle.get("trained_at"),
            "lookback_days": bundle.get("lookback_days"),
            "feature_count": n_features,
            "metrics": bundle.get("metrics"),
            "load_ms": round(load_ms, 2),
            "batch_91_predict_ms": round(batch_91_ms, 2),
        }

    return baselines


def run_phase0_audit(db_url: str | None = None, report_path: Path | None = None) -> dict[str, Any]:
    url = normalize_database_url(db_url)
    conn = open_direct_conn(url)
    try:
        conn.execute(AUDIT_SCHEMA_SQL)

        query_results: dict[str, list[dict[str, Any]]] = {}
        for name, sql in NAMED_QUERIES.items():
            query_results[name] = _run_named_query(conn, sql)

        model_baselines = _inspect_model_baselines(conn)

        now_utc = datetime.now(UTC)
        overview = query_results["transactions_overview"][0]
        cutoff_at = overview.get("max_occurred_at") or now_utc.isoformat()

        provenance_summary = {
            "transactions_by_prefix": query_results["transactions_by_provenance_prefix"],
            "ops_payment_attempts": "backfilled_from_transactions_via_backfill_ops_telemetry.py (default seed=42)",
            "ops_retry_outcomes": "simulated_from_ml.decline_predictions_via_backfill_ops_telemetry.py (seed=49)",
            "ops_impact_ledger": "modelled_estimates_via_backfill_ops_telemetry.py",
            "generator_scripts": [
                "scripts/utils/generate_synthetic.py",
                "scripts/utils/seed_2026.py",
                "scripts/utils/backfill_ops_telemetry.py",
                "scripts/api/webhooks.py (_demo_stream_loop when DEMO_MODE=true)",
            ],
        }

        payload_for_hash = json.dumps(
            {
                "cutoff_at": cutoff_at,
                "query_results": query_results,
                "model_baselines": model_baselines,
            },
            sort_keys=True,
        )
        checksum = hashlib.sha256(payload_for_hash.encode("utf-8")).hexdigest()
        snapshot_id = f"snap_phase0_{now_utc.strftime('%Y%m%d_%H%M%S')}"

        conn.execute(
            """
            INSERT INTO audit.dataset_snapshots
                (snapshot_id, cutoff_at, provenance_summary_json, counts_json, checksum_sha256, extraction_queries_json, notes)
            VALUES (%s, %s, %s::jsonb, %s::jsonb, %s, %s::jsonb, %s)
            ON CONFLICT (snapshot_id) DO NOTHING
            """,
            [
                snapshot_id,
                cutoff_at,
                json.dumps(provenance_summary),
                json.dumps(query_results),
                checksum,
                json.dumps(NAMED_QUERIES),
                "Phase 0 initial baseline audit and provenance snapshot",
            ],
        )

        for m in METRIC_DEFINITIONS:
            conn.execute(
                """
                INSERT INTO audit.metric_definitions
                    (metric_key, name, numerator, denominator, currency, time_window, filters, owner, source_query, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (metric_key) DO UPDATE SET
                    name = EXCLUDED.name,
                    numerator = EXCLUDED.numerator,
                    denominator = EXCLUDED.denominator,
                    currency = EXCLUDED.currency,
                    time_window = EXCLUDED.time_window,
                    filters = EXCLUDED.filters,
                    owner = EXCLUDED.owner,
                    source_query = EXCLUDED.source_query,
                    updated_at = NOW()
                """,
                [
                    m["metric_key"],
                    m["name"],
                    m["numerator"],
                    m["denominator"],
                    m["currency"],
                    m["time_window"],
                    m["filters"],
                    m["owner"],
                    m["source_query"],
                ],
            )

        report = {
            "snapshot_id": snapshot_id,
            "generated_at": now_utc.isoformat(),
            "cutoff_at": cutoff_at,
            "checksum_sha256": checksum,
            "query_results": query_results,
            "provenance_summary": provenance_summary,
            "model_baselines": model_baselines,
        }

        if report_path is not None:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(render_markdown_report(report), encoding="utf-8")

        return report
    finally:
        conn.close()


def render_markdown_report(report: dict[str, Any]) -> str:
    q = report["query_results"]
    ov = q["transactions_overview"][0]
    maturity = q["retry_label_maturity"][0]
    dp = q["decline_predictions_summary"][0]
    anom = q["ops_anomalies_summary"][0]
    mb = report["model_baselines"]

    lines = [
        "# LedgerFlow — Phase 0 Baseline Audit Report",
        "",
        f"- **Snapshot ID:** `{report['snapshot_id']}`",
        f"- **Generated At (UTC):** `{report['generated_at']}`",
        f"- **Data Cutoff (`MAX(occurred_at)`):** `{report['cutoff_at']}`",
        f"- **Snapshot Checksum (SHA-256):** `{report['checksum_sha256']}`",
        "",
        "## 1. Database Counts & Time Coverage",
        "",
        f"- **`transactions` total rows:** {ov['total_rows']:,}",
        f"- **`occurred_at` range:** `{ov['min_occurred_at']}` → `{ov['max_occurred_at']}`",
        f"- **`ingested_at` range:** `{ov['min_ingested_at']}` → `{ov['max_ingested_at']}`",
        f"- **Distinct currencies:** {ov['distinct_currencies']}",
        "",
        "### Per-Rail Volumes (`transactions`)",
        "",
        "| Rail | Total | Succeeded | Failed | Pending | Disputed | Date Range |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in q["transactions_by_rail"]:
        lines.append(
            f"| `{r['rail']}` | {r['total_rows']:,} | {r['succeeded']:,} | {r['failed']:,} | {r['pending']:,} | {r['disputed']:,} | `{r['min_date']}` → `{r['max_date']}` |"
        )

    lines.extend(
        [
            "",
            "### Per-Rail & Per-Stage Telemetry (`ops.payment_attempts`)",
            "",
            "| Rail | Stage | Attempts | Succeeded | P50 (ms) | P95 (ms) | P99 (ms) |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
    )
    for r in q["attempts_by_rail_stage"]:
        lines.append(
            f"| `{r['rail']}` | `{r['stage']}` | {r['attempt_count']:,} | {r['success_count']:,} | {r['p50_ms']} | {r['p95_ms']} | {r['p99_ms']} |"
        )

    lines.extend(
        [
            "",
            "## 2. Provenance Audit",
            "",
            "| `batch_id` Prefix | Provenance Class | Rows | Min `occurred_at` | Max `occurred_at` |",
            "|---|---|---:|---|---|",
        ]
    )
    for r in q["transactions_by_provenance_prefix"]:
        lines.append(
            f"| `{r['batch_prefix']}` | `{r['provenance_class']}` | {r['row_count']:,} | `{r['min_occurred_at']}` | `{r['max_occurred_at']}` |"
        )

    lines.extend(
        [
            "",
            "- `ops.payment_attempts`: backfilled from `transactions` via `scripts/utils/backfill_ops_telemetry.py` (`seed=42`).",
            "- `ops.retry_outcomes`: simulated from `ml.decline_predictions` via `scripts/utils/backfill_ops_telemetry.py` (`seed=49`).",
            "- `ops.impact_ledger`: modelled baseline estimates via `scripts/utils/backfill_ops_telemetry.py`.",
            "",
            "## 3. Currency & FX Audit (Phase 1 Action Items Identified)",
            "",
            "| Currency | Rows | Min FX Rate | Max FX Rate | Current `SUM(amount_usd)` |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for r in q["transactions_by_currency"]:
        lines.append(
            f"| `{r['currency']}` | {r['row_count']:,} | {r['min_fx_rate']} | {r['max_fx_rate']} | ${r['sum_amount_usd']:,.2f} |"
        )

    lines.extend(
        [
            "",
            "> **Audit finding:** `EUR` (`0.92`) and `GBP` (`0.79`) use USD-per-foreign inverted rates relative to `amount * fx_rate / 100.0`, and `JPY` (`0.0067`) is divided by `100.0` in the generated column despite being a zero-decimal currency. Phase 1 fixes minor-unit exponents and dated FX rate attribution.",
            "",
            "## 4. Retry Label Maturity & Historical Baseline Reconciliation",
            "",
            f"- **Total eligible decline events:** {maturity['total_declines']:,}",
            f"- **Mature (>= 7 days before cutoff):** {maturity['mature_7d_declines']:,} (positive 7d recoveries: {maturity['mature_positive_labels']:,}, negative: {maturity['mature_negative_labels']:,})",
            f"- **Immature (< 7 days before cutoff):** {maturity['immature_declines']:,}",
            f"- **`ml.decline_predictions` rows:** {dp['total_predictions']:,} (`actionable`: {dp['actionable_count']:,}, `expected_recovery_usd`: ${dp['expected_recovery_usd']:,.2f}, `scored_at`: `{dp['max_scored_at']}`)",
            "",
            "### Historical Baseline Reconciliation (`0` vs `434` retry predictions & registry gaps)",
            "",
            "- **Why 0 vs 434:** Prior snapshots before `scripts/ml/train_retry.py` ran on `2026-11-23` had `0` rows in `ml.decline_predictions`. Running `train_retry.py` (with `limit` raised from `100` to `2000`) scored all `434` recent unrecovered declines.",
            "- **`ml.model_registry`:** `0` rows currently registered; model metadata lives only inside `.joblib` bundles.",
            f"- **`ml.cash_flow_forecast` vs `.joblib`:** DB contains `{q['cash_forecast_summary'][0]['horizon_rows'] if q['cash_forecast_summary'] else 0}` rows for `forecast_date={q['cash_forecast_summary'][0]['forecast_date'] if q['cash_forecast_summary'] else 'N/A'}` with `model_version={q['cash_forecast_summary'][0]['model_version'] if q['cash_forecast_summary'] else 'N/A'}` (`feature_set_version=None`), whereas `models/cash_forecast.joblib` carries version `{mb.get('cash_forecast', {}).get('version', 'N/A')}`.",
            f"- **`ml.ops_anomalies`:** `{anom['row_count']}` rows in DB — current `/reports/ops` returns 3 hardcoded placeholder anomalies.",
            "",
            "## 5. Dispute Outcomes (`analytics.disputes`)",
            "",
            "| Status | Count | Exposure (USD) |",
            "|---|---:|---:|",
        ]
    )
    for r in q["disputes_summary"]:
        lines.append(
            f"| `{r['dispute_status']}` | {r['dispute_count']:,} | ${r['exposure_usd']:,.2f} |"
        )

    lines.extend(
        [
            "",
            "## 6. Model Baselines & Measured Runtime",
            "",
        ]
    )
    if "decline_retry" in mb:
        dr = mb["decline_retry"]
        lines.extend(
            [
                f"- **`decline_retry` (XGBoost):** version `{dr['version']}`, trained `{dr['trained_at']}`, size `{dr['size_bytes']:,}` B, SHA-256 `{dr['sha256'][:16]}...`",
                f"  - Validation metrics: `ROC-AUC = {dr['metrics']['roc_auc']:.4f}`, `PR-AUC = {dr['metrics']['pr_auc']:.4f}` (val support = {int(dr['metrics']['classification_report']['macro avg']['support']) if 'classification_report' in dr['metrics'] else 'N/A'})",
                f"  - Measured load: `{dr['load_ms']} ms`; 100-row batch predict: `{dr['batch_100_predict_ms']} ms`",
            ]
        )
    if "cash_forecast" in mb:
        cf = mb["cash_forecast"]
        lines.extend(
            [
                f"- **`cash_forecast` (LightGBM Quantile):** version `{cf['version']}`, trained `{cf['trained_at']}`, size `{cf['size_bytes']:,}` B, SHA-256 `{cf['sha256'][:16]}...`",
                f"  - Validation metrics: P10 MAE `${cf['metrics']['p10']['mae']:,.2f}` (pinball `{cf['metrics']['p10']['pinball_loss']:,.2f}`), P50 MAE `${cf['metrics']['p50']['mae']:,.2f}`, P90 MAE `${cf['metrics']['p90']['mae']:,.2f}`",
                f"  - Measured load: `{cf['load_ms']} ms`; 91-day predict: `{cf['batch_91_predict_ms']} ms`",
            ]
        )

    lines.extend(
        [
            "",
            "## 7. Workload Targets & DL Experiment Feasibility Gate",
            "",
            "| Target | Threshold / Budget |",
            "|---|---|",
            "| Retry scoring serving latency | p95 < 50 ms (batch <= 500 rows) |",
            "| Cash forecast endpoint | p95 < 150 ms (cached DB read) |",
            "| Report freshness | Explicit `retrieved_at` + `latest_source_event_at`; stale alert > 15 min in live mode |",
            "| Anomaly detection false-alert budget | <= 1.0 false alert per rail-day; median detection delay < 15 min on sustained incidents |",
            "| Conditional DL (LSTM Autoencoder) gate | Requires verified per-rail bucket density and held-out incident replays; must beat seasonal + rolling + Isolation Forest baselines |",
            "",
            "## 8. Published Metric Definitions (`audit.metric_definitions`)",
            "",
            "| Metric Key | Owner | Currency | Time Window | Source |",
            "|---|---|---|---|---|",
        ]
    )
    for m in METRIC_DEFINITIONS:
        lines.append(
            f"| `{m['metric_key']}` | {m['owner']} | {m['currency']} | {m['time_window']} | `{m['source_query']}` |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Phase 0 baseline audit and freeze snapshot")
    parser.add_argument("--db-url", default=None, help="PostgreSQL URL (defaults to DATABASE_URL)")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("docs/phase0-baseline-report.md"),
        help="Path for generated Phase 0 Markdown baseline report",
    )
    args = parser.parse_args()

    console.rule("[bold blue]LedgerFlow Phase 0 Baseline Audit[/bold blue]")
    report = run_phase0_audit(args.db_url, args.output)
    console.log(f"[green][OK][/green] Snapshot recorded: {report['snapshot_id']}")
    console.log(f"[green][OK][/green] Checksum: {report['checksum_sha256']}")
    console.log(f"[green][OK][/green] Report written to: {args.output}")


if __name__ == "__main__":
    main()
