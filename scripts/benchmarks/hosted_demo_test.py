"""Publish an explicitly simulated demo batch, then evaluate its hosted round trip.

Never overwrite existing records or promote models. All generated IDs carry the batch ID.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import joblib
import numpy as np
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from scripts.benchmarks.evaluate_dataset import (
    local_admin_params,
    numeric_metrics,
    required_database_url,
)
from scripts.db.init_db import SCHEMA_SQL
from scripts.ml.ops_features import audit_anomaly_feasibility, extract_ops_bucket_series
from scripts.ml.pipeline import run_forecast_pipeline, run_retry_pipeline
from scripts.ml.train_ops_anomaly import (
    generate_synthetic_incident_replay,
    run_controlled_dl_comparison,
)


def generate_batch(batch: str, seed: int = 2026) -> tuple[dict, list]:
    rng = random.Random(seed)
    start = datetime(2025, 11, 1, tzinfo=UTC)
    rows = {"transactions": [], "ops.payment_attempts": [], "ops.retry_outcomes": []}

    def txn(key, ts, amount, kind="charge", status="succeeded", code=None, original=None):
        tid = f"{batch}_{key}"
        row = {
            "transaction_id": tid,
            "idempotency_key": tid,
            "occurred_at": ts,
            "posted_at": ts,
            "occurred_date": ts.date(),
            "posted_date": ts.date(),
            "occurred_hour": ts.hour,
            "occurred_dow": (ts.weekday() + 1) % 7,
            "occurred_month": ts.month,
            "occurred_year": ts.year,
            "type": kind,
            "status": status,
            "source": "manual_journal",
            "amount": amount,
            "net_amount": -amount if kind == "payout" else amount,
            "currency": "USD",
            "fx_rate": 1.0,
            "fee_amount": 0,
            "basis": "cash",
            "customer_id": f"{batch}_customer_{rng.randrange(100)}",
            "merchant_account_id": f"{batch}_merchant",
            "decline_code": code,
            "provenance": "simulated",
            "batch_id": batch,
            "ingested_at": ts,
            "invoice_id": original or tid,
            "original_transaction_id": original,
            "description": "SIMULATED MODEL TEST - not a real payment",
            "metadata_json": {
                "test_batch": batch,
                "simulated": True,
                "availability_time_is_simulated": True,
                "card_brand": "Visa",
                "card_funding": "debit",
            },
        }
        rows["transactions"].append(row)
        return tid

    for day in range(400):
        ts = start + timedelta(days=day, hours=12)
        season = 1 + 0.18 * np.sin(2 * np.pi * day / 7) + 0.0004 * day
        txn(f"in_{day}", ts, max(100, int(200000 * season + rng.gauss(0, 18000))))
        txn(
            f"out_{day}",
            ts + timedelta(hours=1),
            max(100, int(115000 * season + rng.gauss(0, 12000))),
            "payout",
        )
        if day < 388:
            for j in range(4):
                code = rng.choice(
                    ["insufficient_funds", "processing_error", "card_declined", "expired_card"]
                )
                amount = rng.randint(1500, 25000)
                dt = ts + timedelta(hours=j + 2)
                original = txn(f"decline_{day}_{j}", dt, amount, status="failed", code=code)
                probability = {
                    "insufficient_funds": 0.60,
                    "processing_error": 0.8,
                    "card_declined": 0.25,
                    "expired_card": 0.02,
                }[code]
                recovered = rng.random() < probability
                retry_at = dt + timedelta(days=2)
                rows["ops.retry_outcomes"].append(
                    {
                        "outcome_id": f"{batch}_outcome_{day}_{j}",
                        "transaction_id": original,
                        "rail": "simulated_retry",
                        "attempted_at": retry_at,
                        "attempt_no": 2,
                        "outcome": "recovered" if recovered else "failed",
                        "recovered_usd": amount / 100 if recovered else 0.0,
                        "model_version": "simulation_ground_truth_v1",
                    }
                )
                if recovered:
                    txn(f"recovered_{day}_{j}", retry_at, amount, original=original)

    replay, incidents, _ = generate_synthetic_incident_replay(seed=seed)
    for rail in ["stripe", "plaid"]:
        marker = txn(f"telemetry_{rail}", datetime(2026, 9, 1, tzinfo=UTC), 0)
        for index, r in enumerate(replay.filter(replay["rail"] == rail).iter_rows(named=True)):
            for k in range(int(r["attempt_count"])):
                timeout = rng.random() < r["timeout_rate"]
                success = not timeout and rng.random() >= r["failure_rate"]
                latency = max(1, int(r["latency_p50_ms"] * np.exp(rng.gauss(0, 0.3))))
                rows["ops.payment_attempts"].append(
                    {
                        "attempt_id": f"{batch}_attempt_{rail}_{index}_{k}",
                        "transaction_id": marker,
                        "rail": rail,
                        "stage": "authorize",
                        "attempt_no": 2 if rng.random() < r["retry_frequency"] else 1,
                        "latency_ms": latency,
                        "success": success,
                        "error_code": "timeout" if timeout else (None if success else "declined"),
                        "attempted_at": r["bucket_ts"] + timedelta(seconds=k * 10),
                    }
                )
    return rows, incidents


def digest(rows: list[dict]) -> str:
    ordered = sorted(rows, key=lambda r: str(next(iter(r.values()))))

    def canonical(value):
        return value.astimezone(UTC).isoformat() if isinstance(value, datetime) else str(value)

    return hashlib.sha256(
        json.dumps(ordered, sort_keys=True, default=canonical).encode()
    ).hexdigest()


def insert_rows(conn, table: str, rows: list[dict]) -> None:
    columns = list(rows[0])
    table_id = sql.Identifier(*table.split("."))
    with (
        conn.cursor() as cur,
        cur.copy(
            sql.SQL("COPY {} ({}) FROM STDIN").format(
                table_id, sql.SQL(",").join(map(sql.Identifier, columns))
            )
        ) as stream,
    ):
        for row in rows:
            stream.write_row(
                tuple(Jsonb(row[c]) if isinstance(row[c], dict) else row[c] for c in columns)
            )


def read_batch(conn, table: str, columns: list[str], batch: str) -> list[dict]:
    if table == "transactions":
        predicate = sql.SQL("batch_id=%s")
    else:
        predicate = sql.SQL(
            "transaction_id IN (SELECT transaction_id FROM transactions WHERE batch_id=%s)"
        )
    query = sql.SQL("SELECT {} FROM {} WHERE {}").format(
        sql.SQL(",").join(map(sql.Identifier, columns)),
        sql.Identifier(*table.split(".")),
        predicate,
    )
    result = []
    with conn.cursor(name="hosted_batch_read") as reader:
        reader.itersize = 2000
        reader.execute(query, [batch])
        for row in reader:
            result.append(dict(zip(columns, row, strict=True)))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", required=True)
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Insert the new labelled batch into the hosted source",
    )
    parser.add_argument("--skip-dl", action="store_true")
    args = parser.parse_args()
    if not args.batch.startswith("simtest_") or not args.batch.replace("_", "").isalnum():
        parser.error("Batch must start simtest_ and contain only letters, digits and underscores")
    source_url = required_database_url("PRODUCTION_DATABASE_URL")
    admin_url = required_database_url("DATABASE_URL")
    params = local_admin_params(admin_url)
    rows, incidents = generate_batch(args.batch)
    root = Path("artifacts/production-testing") / args.batch
    root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "batch": args.batch,
        "provenance": "simulated",
        "seed": 2026,
        "business_uplift_verified": False,
        "records": {k: len(v) for k, v in rows.items()},
        "expected_sha256": {k: digest(v) for k, v in rows.items()},
        "incidents": incidents,
    }
    (root / "manifest.json").write_text(json.dumps(manifest, default=str, indent=2))
    if args.publish:
        with psycopg.connect(source_url, connect_timeout=15) as source:
            source.execute("SET LOCAL lock_timeout='5s'")
            source.execute("SET LOCAL statement_timeout='120s'")
            # Fail atomically on collision; never upsert or overwrite existing data.
            exists = source.execute(
                "SELECT COUNT(*) FROM transactions WHERE batch_id=%s", [args.batch]
            ).fetchone()[0]
            if exists:
                raise ValueError("Batch already exists; rerun without --publish to evaluate it")
            for table, data in rows.items():
                insert_rows(source, table, data)
        print("Published simulated batch: " + json.dumps(manifest["records"]), flush=True)
    with psycopg.connect(source_url, connect_timeout=15) as source:
        source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        source.execute("SET LOCAL statement_timeout='120s'")
        for table, data in list(rows.items()):
            actual = read_batch(source, table, list(data[0]), args.batch)
            if digest(actual) != manifest["expected_sha256"][table]:
                raise ValueError(f"Hosted round-trip mismatch for {table}")
            rows[table] = actual
    manifest["hosted_round_trip_verified"] = True
    (root / "manifest.json").write_text(json.dumps(manifest, default=str, indent=2))
    print("Hosted batch read back; all content checksums match", flush=True)
    database = "ledgerflow_eval_" + uuid.uuid4().hex[:10]
    params["dbname"] = database
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    results = {
        "batch": args.batch,
        "provenance": "simulated",
        "hosted_round_trip_verified": True,
        "models": {},
    }
    try:
        with psycopg.connect(make_conninfo(**params), autocommit=True) as target:
            target.execute(SCHEMA_SQL)
            for table, data in rows.items():
                insert_rows(target, table, data)
            for name, runner in [
                ("retry", run_retry_pipeline),
                ("forecast", run_forecast_pipeline),
            ]:
                print("Evaluating " + name, flush=True)
                try:
                    results["models"][name] = runner(
                        target,
                        actor_username="hosted_simulation_test",
                        target_stage="shadow",
                        base_registry_dir=root / "models",
                    )
                except ValueError as exc:
                    results["models"][name] = {"status": "blocked", "reason": str(exc)}
            results["ops_feasibility"] = audit_anomaly_feasibility(target)
            if not args.skip_dl:
                features = extract_ops_bucket_series(target, bucket_minutes=15)
                features.write_parquet(root / "hosted_ops_features.parquet")
                print("Comparing DL and ML on hosted telemetry", flush=True)
                comparison = run_controlled_dl_comparison(
                    seed=2026, replay=(features, incidents, 14.0)
                )
                for key in ["lstm_artifact", "iso_artifact"]:
                    joblib.dump(comparison.pop(key), root / (key + ".joblib"))
                results["models"]["ops_comparison"] = comparison
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
        results["temporary_database_removed"] = True
        (root / "results.json").write_text(json.dumps(results, default=str, indent=2))
    import mlflow

    Path("artifacts/local-testing").mkdir(parents=True, exist_ok=True)
    mlflow.set_tracking_uri(
        "sqlite:///" + Path("artifacts/local-testing/mlflow.db").resolve().as_posix()
    )
    name = "Hosted simulated dataset evaluation"
    client = mlflow.tracking.MlflowClient()
    if client.get_experiment_by_name(name) is None:
        client.create_experiment(
            name, artifact_location=(root.parent / "hosted-mlflow").resolve().as_uri()
        )
    mlflow.set_experiment(name)
    with mlflow.start_run(run_name=args.batch) as run:
        mlflow.set_tags(
            {
                "data_provenance": "simulated",
                "hosted_round_trip_verified": "true",
                "production_promotion": "false",
            }
        )
        for name, result in results["models"].items():
            with mlflow.start_run(run_name=name, nested=True):
                mlflow.log_metrics(
                    numeric_metrics(result.get("test_metrics", result.get("models", {})))
                )
                mlflow.log_dict(result, "evaluation.json")
        results["mlflow_run_id"] = run.info.run_id
        (root / "results.json").write_text(json.dumps(results, default=str, indent=2))
        mlflow.log_artifacts(str(root), artifact_path="hosted-simulation")
    print(
        json.dumps(
            {"report": str(root / "results.json"), "mlflow_run_id": results["mlflow_run_id"]}
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
