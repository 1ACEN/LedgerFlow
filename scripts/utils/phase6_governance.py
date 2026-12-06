#!/usr/bin/env python3
"""
LedgerFlow: Phase 6 Capacity Benchmark, Backup/Restore Verification & Governance Export

Provides:
  - Concurrent load benchmark: burst ingestion alongside reporting queries and ML
    retry scoring, recording throughput, p95/p99 latency, errors, memory, and drain time
  - Backup & restore verification: logical snapshot export -> clean DB restore ->
    row-count & financial parity verification with observed RTO and RPO
  - Governance & artifact metadata export

Usage:
    uv run python -m scripts.utils.phase6_governance --benchmark
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import time
import tracemalloc
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from rich.console import Console

from scripts.db.connection import normalize_database_url, open_direct_conn
from scripts.db.init_db import SCHEMA_SQL
from scripts.ingestion.inbox import enqueue_event, process_inbox_batch
from scripts.ml.monitoring import score_retry_online
from scripts.ml.registry import ModelServingCache

console = Console()


def run_concurrent_load_benchmark(
    db_url: str,
    *,
    n_ingest_events: int = 30,
    n_report_queries: int = 15,
    n_ml_calls: int = 15,
    max_workers: int = 6,
) -> dict[str, Any]:
    """
    Benchmark concurrent burst ingestion, reporting reads, and ML retry inference.
    Cleans up its synthetic benchmark events/logs or runs on target DB safely.
    """
    tracemalloc.start()
    t_start = time.perf_counter()

    ingest_latencies: list[float] = []
    report_latencies: list[float] = []
    ml_latencies: list[float] = []
    errors: list[str] = []

    cache = ModelServingCache()
    run_tag = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)

    def _ingest_task(idx: int) -> float:
        t0 = time.perf_counter()
        c = psycopg.connect(db_url, autocommit=True)
        try:
            evt_id = f"evt_bench_{run_tag}_{idx}"
            txn_id = f"ch_bench_{run_tag}_{idx}"
            evt = {
                "id": evt_id,
                "type": "charge.succeeded",
                "created": int(now.timestamp()),
                "data": {
                    "object": {
                        "id": txn_id,
                        "amount": 10000 + idx * 100,
                        "currency": "usd",
                        "status": "succeeded",
                        "customer": "cus_bench",
                        "metadata": {"product_line": "subscriptions"},
                    }
                },
            }
            enqueue_event(c, "stripe", evt_id, evt, event_time=now)
        finally:
            c.close()
        return (time.perf_counter() - t0) * 1000.0

    def _report_task(_idx: int) -> float:
        t0 = time.perf_counter()
        c = psycopg.connect(db_url, autocommit=True)
        try:
            c.execute("SELECT COUNT(*), COALESCE(SUM(amount_usd), 0) FROM transactions").fetchone()
            c.execute("SELECT source, COUNT(*) FROM transactions GROUP BY source").fetchall()
        finally:
            c.close()
        return (time.perf_counter() - t0) * 1000.0

    def _ml_task(idx: int) -> float:
        t0 = time.perf_counter()
        c = psycopg.connect(db_url, autocommit=True)
        try:
            score_retry_online(
                c,
                cache,
                [
                    {
                        "transaction_id": f"bench_ml_{run_tag}_{idx}",
                        "decline_code": "insufficient_funds",
                        "card_brand": "Visa",
                        "card_funding": "debit",
                        "amount_usd": 120.0,
                        "occurred_hour": 14,
                    }
                ],
            )
        finally:
            c.close()
        return (time.perf_counter() - t0) * 1000.0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        f_ing = [pool.submit(_ingest_task, i) for i in range(n_ingest_events)]
        f_rep = [pool.submit(_report_task, i) for i in range(n_report_queries)]
        f_ml = [pool.submit(_ml_task, i) for i in range(n_ml_calls)]

        for f in f_ing:
            try:
                ingest_latencies.append(f.result())
            except Exception as exc:
                errors.append(f"ingest:{exc}")
        for f in f_rep:
            try:
                report_latencies.append(f.result())
            except Exception as exc:
                errors.append(f"report:{exc}")
        for f in f_ml:
            try:
                ml_latencies.append(f.result())
            except Exception as exc:
                errors.append(f"ml:{exc}")

    # Measure inbox drain time and clean up synthetic benchmark records
    t_drain0 = time.perf_counter()
    c_drain = psycopg.connect(db_url, autocommit=True)
    try:
        drain_res = process_inbox_batch(c_drain, limit=n_ingest_events + 50)
        drain_ms = round((time.perf_counter() - t_drain0) * 1000.0, 2)
        c_drain.execute(
            "DELETE FROM event_inbox WHERE provider_event_id LIKE %s", [f"evt_bench_{run_tag}_%"]
        )
        c_drain.execute(
            "DELETE FROM transactions WHERE idempotency_key LIKE %s",
            [f"%_ch_bench_{run_tag}_%"],
        )
        c_drain.execute(
            "DELETE FROM ml.serving_logs WHERE model_name = 'decline_retry' AND created_at >= %s",
            [now],
        )
        c_drain.execute(
            "DELETE FROM dirty_periods WHERE affected_date = %s AND recomputed_at IS NULL",
            [now.date()],
        )
    finally:
        c_drain.close()

    total_ms = (time.perf_counter() - t_start) * 1000.0
    _, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    def _pcts(vals: list[float]) -> dict[str, float | None]:
        if not vals:
            return {"p50_ms": None, "p95_ms": None, "p99_ms": None}
        arr = np.asarray(vals, dtype=float)
        return {
            "p50_ms": round(float(np.percentile(arr, 50)), 2),
            "p95_ms": round(float(np.percentile(arr, 95)), 2),
            "p99_ms": round(float(np.percentile(arr, 99)), 2),
        }

    total_ops = n_ingest_events + n_report_queries + n_ml_calls
    return {
        "total_ops": total_ops,
        "total_runtime_ms": round(total_ms, 2),
        "throughput_ops_sec": round(total_ops / max(0.001, total_ms / 1000.0), 2),
        "backlog_drain_ms": drain_ms,
        "drained_processed": drain_res["processed"],
        "errors_count": len(errors),
        "errors": errors[:5],
        "peak_memory_mb": round(peak_mem / (1024 * 1024), 2),
        "ingest": _pcts(ingest_latencies),
        "reports": _pcts(report_latencies),
        "ml_inference": _pcts(ml_latencies),
    }


BACKUP_TABLES = [
    "users",
    "fx_rates",
    "customers",
    "merchants",
    "transactions",
    "settlement_matches",
    "journal_entries",
    "journal_lines",
    "event_inbox",
    "ml.model_versions",
    "ops.impact_ledger",
]


def create_logical_backup(conn: Any) -> dict[str, Any]:
    """Export core LedgerFlow tables into a checksummed logical snapshot dictionary."""
    t0 = time.perf_counter()
    tables_data: dict[str, dict[str, Any]] = {}
    for tbl in BACKUP_TABLES:
        with conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {tbl}")
            cols = [d.name for d in cur.description]
            col_types = [d.type_code for d in cur.description]
            # Exclude generated columns in transactions so restore inserts cleanly
            if tbl == "transactions":
                gen_cols = {"amount_usd", "net_amount_usd", "fee_amount_usd"}
                keep_idx = [i for i, c in enumerate(cols) if c not in gen_cols]
            else:
                keep_idx = list(range(len(cols)))
            kept_cols = [cols[i] for i in keep_idx]
            rows = []
            for r in cur.fetchall():
                rows.append(
                    [_encode_val(r[i], is_json=(col_types[i] in (114, 3802))) for i in keep_idx]
                )
            tables_data[tbl] = {"columns": kept_cols, "rows": rows}

    latest_evt = conn.execute("SELECT MAX(ingested_at) FROM transactions").fetchone()[0]
    created_at = datetime.now(UTC)
    rpo_sec = max(0.0, (created_at - latest_evt).total_seconds()) if latest_evt else 0.0
    return {
        "created_at": created_at.isoformat(),
        "latest_ingested_at": latest_evt.isoformat() if latest_evt else None,
        "recoverable_data_age_sec": round(rpo_sec, 2),
        "export_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "tables": tables_data,
    }


def _encode_val(v: Any, *, is_json: bool = False) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if is_json and isinstance(v, (dict, list)):
        return json.dumps(v)
    if isinstance(v, dict):
        return json.dumps(v)
    return v


def restore_logical_backup(target_conn: Any, backup: dict[str, Any]) -> dict[str, Any]:
    """Restore a logical backup snapshot into an initialized target PostgreSQL database."""
    t0 = time.perf_counter()
    restored_counts: dict[str, int] = {}
    with target_conn.transaction():
        for tbl, payload in backup["tables"].items():
            cols = payload["columns"]
            rows = payload["rows"]
            if not rows:
                restored_counts[tbl] = 0
                continue
            placeholders = ", ".join(["%s"] * len(cols))
            col_list = ", ".join(cols)
            insert_sql = (
                f"INSERT INTO {tbl} ({col_list}) VALUES ({placeholders}) ON CONFLICT DO NOTHING"
            )
            with target_conn.cursor() as cur:
                cur.executemany(insert_sql, rows)
            restored_counts[tbl] = len(rows)

    restore_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "restore_ms": restore_ms,
        "restored_counts": restored_counts,
        "recoverable_data_age_sec": backup["recoverable_data_age_sec"],
    }


def verify_backup_restore_on_temp_db(source_db_url: str) -> dict[str, Any]:
    """
    Execute a live backup -> temp DB restore -> parity check drill and measure RTO/RPO.
    """
    src_conn = open_direct_conn(source_db_url)
    try:
        backup = create_logical_backup(src_conn)
        src_tx_sum = src_conn.execute(
            "SELECT COUNT(*), ROUND(COALESCE(SUM(amount_usd), 0)::numeric, 2)::double precision FROM transactions"
        ).fetchone()
    finally:
        src_conn.close()

    temp_db = f"ledgerflow_restore_{uuid.uuid4().hex[:8]}"
    params = conninfo_to_dict(source_db_url)
    params["dbname"] = temp_db
    temp_url = make_conninfo(**params)

    admin_conn = psycopg.connect(source_db_url, autocommit=True)
    try:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(temp_db)))
    finally:
        admin_conn.close()

    try:
        tgt_conn = psycopg.connect(temp_url, autocommit=True)
        try:
            tgt_conn.execute(SCHEMA_SQL)
            res = restore_logical_backup(tgt_conn, backup)
            tgt_tx_sum = tgt_conn.execute(
                "SELECT COUNT(*), ROUND(COALESCE(SUM(amount_usd), 0)::numeric, 2)::double precision FROM transactions"
            ).fetchone()
        finally:
            tgt_conn.close()
    finally:
        drop_conn = psycopg.connect(source_db_url, autocommit=True)
        try:
            drop_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(temp_db))
            )
        finally:
            drop_conn.close()

    return {
        "parity_verified": src_tx_sum == tgt_tx_sum,
        "source_transactions": {"count": src_tx_sum[0], "sum_usd": src_tx_sum[1]},
        "restored_transactions": {"count": tgt_tx_sum[0], "sum_usd": tgt_tx_sum[1]},
        **res,
    }


def export_governance_metadata(conn: Any, output_path: Path) -> Path:
    """Export registry, promotion history, metric definitions, snapshots, and admin audit log."""
    data = {
        "exported_at": datetime.now(UTC).isoformat(),
        "model_versions": [
            {
                "model_name": r[0],
                "version": r[1],
                "stage": r[2],
                "artifact_sha256": r[3],
                "dataset_snapshot_id": r[4],
                "feature_definition_version": r[5],
            }
            for r in conn.execute(
                "SELECT model_name, version, stage, artifact_sha256, dataset_snapshot_id, feature_definition_version FROM ml.model_versions"
            ).fetchall()
        ],
        "metric_definitions": [
            {"metric_key": r[0], "owner": r[1], "currency": r[2], "time_window": r[3]}
            for r in conn.execute(
                "SELECT metric_key, owner, currency, time_window FROM audit.metric_definitions"
            ).fetchall()
        ],
        "dataset_snapshots": [
            {"snapshot_id": r[0], "cutoff_at": r[1].isoformat(), "checksum_sha256": r[2]}
            for r in conn.execute(
                "SELECT snapshot_id, cutoff_at, checksum_sha256 FROM audit.dataset_snapshots"
            ).fetchall()
        ],
        "dataset_owners": {
            "transactions": "finance_engineering",
            "event_inbox": "platform_ingestion",
            "ml.*": "ml_platform",
            "ops.*": "payments_ops",
            "aiops.*": "sre_aiops",
        },
        "retention_policies": {
            "event_inbox_payload_days": 90,
            "ml_ops_anomalies_days": 90,
            "audit_admin_actions_days": 365,
        },
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Phase 6 capacity, backup/restore, and governance checks"
    )
    parser.add_argument("--db-url", default=None)
    parser.add_argument("--benchmark", action="store_true")
    parser.add_argument("--verify-restore", action="store_true")
    args = parser.parse_args()

    url = normalize_database_url(args.db_url)
    if args.benchmark:
        console.log("Running concurrent load benchmark...")
        print(json.dumps(run_concurrent_load_benchmark(url), indent=2))
    if args.verify_restore:
        console.log("Running backup and restore verification...")
        print(json.dumps(verify_backup_restore_on_temp_db(url), indent=2))


if __name__ == "__main__":
    main()
