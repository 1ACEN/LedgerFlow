"""Evaluate ML pipelines on an isolated snapshot of the configured dataset."""

from __future__ import annotations

import argparse
import json
import math
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb

from scripts.db.connection import normalize_database_url
from scripts.db.init_db import SCHEMA_SQL
from scripts.ml.pipeline import run_forecast_pipeline, run_retry_pipeline


def required_database_url(name: str) -> str:
    raw = os.environ.get(name, "").strip()
    if not raw:
        raise ValueError(f"Required environment variable {name} is missing or empty")
    return normalize_database_url(raw)


def local_admin_params(admin_url: str) -> dict:
    params = conninfo_to_dict(admin_url)
    if params.get("host") not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Evaluation administrator must point to a local PostgreSQL server")
    if params.get("hostaddr") and params["hostaddr"] not in {"127.0.0.1", "::1"}:
        raise ValueError("Evaluation administrator hostaddr must be loopback")
    return params


def copy_table(source, target, table: str) -> int:
    schema, name = table.split(".") if "." in table else ("public", table)
    columns = [
        r[0]
        for r in source.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s AND is_generated='NEVER' ORDER BY ordinal_position",
            [schema, name],
        ).fetchall()
    ]
    if not columns:
        return 0
    identifier = sql.Identifier(schema, name)
    names = sql.SQL(",").join(map(sql.Identifier, columns))
    count = 0
    with source.cursor(name="evaluation_snapshot") as reader, target.cursor() as writer:
        reader.itersize = 2000
        reader.execute(sql.SQL("SELECT {} FROM {}").format(names, identifier))
        with writer.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(identifier, names)) as stream:
            for row in reader:
                stream.write_row(tuple(Jsonb(v) if isinstance(v, (dict, list)) else v for v in row))
                count += 1
                if count % 10000 == 0:
                    print(f"Copied {count} rows from {table}", flush=True)
    return count


def numeric_metrics(value, prefix=""):
    result = {}
    for key, item in value.items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(item, dict):
            result.update(numeric_metrics(item, name))
        elif isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(item):
            result[name] = float(item)
    return result


def preflight(source_url: str) -> dict:
    """Read source readiness without creating tables, training, or copying records."""
    report = {"checked_at": datetime.now(UTC).isoformat(), "tables": {}, "models": {}}
    with psycopg.connect(source_url, autocommit=True, connect_timeout=15) as conn:
        conn.execute("SET default_transaction_read_only=on")
        conn.execute("SET statement_timeout='20000ms'")
        for table in [
            "transactions",
            "transactions_history",
            "ops.retry_outcomes",
            "ops.payment_attempts",
        ]:
            exists = conn.execute("SELECT to_regclass(%s)", [table]).fetchone()[0]
            readable = (
                bool(exists)
                and conn.execute(
                    "SELECT has_table_privilege(current_user, %s, 'SELECT')", [table]
                ).fetchone()[0]
            )
            report["tables"][table] = {"exists": bool(exists), "select_allowed": readable}
        if not report["tables"]["transactions"]["select_allowed"]:
            report["models"]["all"] = {
                "status": "blocked",
                "reason": "transactions missing or SELECT unavailable",
            }
            return report
        count, first, last, days = conn.execute("""
            SELECT COUNT(*), MIN(occurred_at), MAX(occurred_at),
                   COUNT(DISTINCT posted_date) FILTER (WHERE basis='cash' AND status='succeeded')
            FROM transactions
        """).fetchone()
        report["transactions"] = {
            "rows": count,
            "first_event": first,
            "last_event": last,
            "cash_days": days,
        }
        mature = conn.execute("""
            SELECT COUNT(*) FROM transactions
            WHERE status='failed' AND decline_code IS NOT NULL
              AND type IN ('charge','invoice_payment')
              AND occurred_at <= (SELECT MAX(occurred_at) - INTERVAL '7 days' FROM transactions)
        """).fetchone()[0]
        report["models"]["cash_forecast"] = {
            "status": "history_minimum_met" if days >= 40 else "blocked",
            "cash_days": days,
            "required_cash_days": 40,
            "note": "Passing this count still requires successful feature extraction and temporal evaluation",
        }
        report["models"]["decline_retry"] = {
            "status": "check_labels" if mature >= 40 else "blocked",
            "mature_declines": mature,
            "required_mature_samples": 40,
            "outcome_table_available": report["tables"]["ops.retry_outcomes"]["select_allowed"],
            "note": "Training requires linked, mature outcomes and both classes in the training split",
        }
        if report["tables"]["ops.payment_attempts"]["select_allowed"]:
            from scripts.ml.ops_features import audit_anomaly_feasibility

            report["models"]["ops_anomaly"] = audit_anomaly_feasibility(conn)
        else:
            report["models"]["ops_anomaly"] = {
                "status": "blocked",
                "reason": "payment-attempt telemetry missing or unreadable",
            }
        report["source_read_only"] = conn.execute("SHOW transaction_read_only").fetchone()[0]
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-env", default="PRODUCTION_DATABASE_URL")
    parser.add_argument("--admin-env", default="DATABASE_URL")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("artifacts/live-testing"))
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        source_url = required_database_url(args.source_env)
    except ValueError as exc:
        parser.error(str(exc))
    readiness = preflight(source_url)
    (root / "readiness.json").write_text(json.dumps(readiness, default=str, indent=2))
    print(json.dumps(readiness, default=str, indent=2), flush=True)
    if args.preflight_only:
        return
    try:
        admin_url = required_database_url(args.admin_env)
        params = local_admin_params(admin_url)
    except ValueError as exc:
        parser.error(str(exc))
    import mlflow

    database = "ledgerflow_eval_" + uuid.uuid4().hex[:10]
    params["dbname"] = database
    isolated_url = make_conninfo(**params)
    report = {
        "started_at": datetime.now(UTC).isoformat(),
        "scope": "retrained candidates on isolated dataset snapshot",
        "provenance": "configured source dataset; authenticity not verified by this assessment",
        "champion_comparison": "simple policy and seasonal baselines; deployed artifacts were not evaluated",
        "source_read_only": True,
        "copied_rows": {},
        "results": {},
    }
    with psycopg.connect(admin_url, autocommit=True, connect_timeout=15) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    try:
        with (
            psycopg.connect(source_url, autocommit=True, connect_timeout=15) as source,
            psycopg.connect(isolated_url, autocommit=True) as target,
        ):
            source.execute("SET default_transaction_read_only=on")
            source.execute("SET statement_timeout='120000ms'")
            target.execute(SCHEMA_SQL)
            with source.transaction():
                source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                for table in [
                    "transactions",
                    "transactions_history",
                    "ops.retry_outcomes",
                    "ops.payment_attempts",
                ]:
                    report["copied_rows"][table] = copy_table(source, target, table)
            from scripts.ml.ops_features import audit_anomaly_feasibility

            report["results"]["ops_anomaly_feasibility"] = audit_anomaly_feasibility(target)
            for name, runner in [
                ("decline_retry", run_retry_pipeline),
                ("cash_forecast", run_forecast_pipeline),
            ]:
                print(f"Evaluating {name} on isolated snapshot", flush=True)
                try:
                    result = runner(
                        target,
                        actor_username="local_dataset_evaluation",
                        target_stage="shadow",
                        base_registry_dir=root / "models",
                    )
                except ValueError as exc:
                    result = {"status": "blocked", "reason": str(exc), "accuracy_evaluated": False}
                report["results"][name] = result
                print(
                    json.dumps(
                        {
                            "model": name,
                            "status": result.get("status"),
                            "gate_passed": result.get("gate_passed"),
                            "reason": result.get("reason"),
                        }
                    ),
                    flush=True,
                )
    finally:
        with psycopg.connect(admin_url, autocommit=True, connect_timeout=15) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
        report["temporary_database_removed"] = True
        report["finished_at"] = datetime.now(UTC).isoformat()
        (root / "model-evaluation.json").write_text(json.dumps(report, default=str, indent=2))
    Path("artifacts/local-testing").mkdir(parents=True, exist_ok=True)
    mlflow.set_tracking_uri(
        "sqlite:///" + Path("artifacts/local-testing/mlflow.db").resolve().as_posix()
    )
    experiment_name = "LedgerFlow dataset assessment " + args.source_env
    client = mlflow.tracking.MlflowClient()
    if client.get_experiment_by_name(experiment_name) is None:
        client.create_experiment(
            experiment_name, artifact_location=(root / "mlflow-artifacts").as_uri()
        )
    mlflow.set_experiment(experiment_name)
    with mlflow.start_run(run_name="dataset-pipeline-evaluation") as parent:
        mlflow.set_tags(
            {
                "data_provenance": "configured source; inspect dataset audit",
                "source_read_only": "true",
                "deployed_model_scoring": "false",
            }
        )
        for name, result in report["results"].items():
            with mlflow.start_run(run_name=name + "-dataset-evaluation", nested=True):
                mlflow.set_tags(
                    {
                        "pipeline_status": str(result.get("status")),
                        "promotion_gate_passed": str(result.get("gate_passed")),
                    }
                )
                mlflow.log_metrics(numeric_metrics(result.get("test_metrics", {})))
                mlflow.log_dict(result, "evaluation.json")
        report["mlflow_run_id"] = parent.info.run_id
        (root / "model-evaluation.json").write_text(json.dumps(report, default=str, indent=2))
        mlflow.log_artifact(str(root / "model-evaluation.json"))
        mlflow.log_artifact(str(root / "readiness.json"))
        print("MLflow run " + parent.info.run_id, flush=True)


if __name__ == "__main__":
    main()
