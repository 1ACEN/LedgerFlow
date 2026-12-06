"""Assess configured deployed data through a read-only database session."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import mlflow
import psycopg

from scripts.db.connection import normalize_database_url
from scripts.ml.ops_features import audit_anomaly_feasibility


def main() -> None:
    root = Path("artifacts/live-testing").resolve()
    root.mkdir(parents=True, exist_ok=True)
    with psycopg.connect(normalize_database_url(), autocommit=True, connect_timeout=15) as conn:
        conn.execute("SET default_transaction_read_only = on")
        conn.execute("SET statement_timeout = '20000ms'")
        assessment = audit_anomaly_feasibility(conn)
        latest = conn.execute("SELECT MAX(attempted_at) FROM ops.payment_attempts").fetchone()[0]
        assessment["assessed_at"] = datetime.now(UTC).isoformat()
        assessment["latest_attempt_at"] = latest.isoformat() if latest else None
        assessment["attempt_age_days"] = (
            (datetime.now(UTC) - latest).total_seconds() / 86400 if latest else None
        )
        assessment["transaction_provenance"] = conn.execute(
            "SELECT provenance,COUNT(*) FROM transactions GROUP BY provenance"
        ).fetchall()
        assessment["attempt_provenance"] = conn.execute(
            "SELECT t.provenance,COUNT(*) FROM ops.payment_attempts a LEFT JOIN transactions t ON t.transaction_id=a.transaction_id GROUP BY t.provenance"
        ).fetchall()
        assessment["registry"] = conn.execute(
            "SELECT model_name,version,stage,evaluation_passed FROM ml.model_versions ORDER BY model_name"
        ).fetchall()
        assessment["database_read_only"] = conn.execute("SHOW transaction_read_only").fetchone()[0]
    assessment["business_uplift_verified"] = False
    assessment["assessment_scope"] = (
        "Configured database; deployed API correspondence could not be verified because API routes return 404"
    )
    (root / "feasibility.json").write_text(json.dumps(assessment, default=str, indent=2))
    tracking = Path("artifacts/local-testing/mlflow.db").resolve()
    mlflow.set_tracking_uri("sqlite:///" + tracking.as_posix())
    name = "LedgerFlow deployed data assessment"
    client = mlflow.tracking.MlflowClient()
    if client.get_experiment_by_name(name) is None:
        client.create_experiment(name, artifact_location=(root / "mlflow-artifacts").as_uri())
    exp = mlflow.set_experiment(name)
    with mlflow.start_run(run_name="read-only-provenance-and-feasibility") as run:
        mlflow.set_tags(
            {
                "scope": assessment["assessment_scope"],
                "database_read_only": "true",
                "production_uplift_verified": "false",
            }
        )
        mlflow.log_params(
            {"data_origin": "configured DATABASE_URL", "url": "https://ledgerflow.onrender.com"}
        )
        mlflow.log_metrics(
            {
                "dl_feasible": int(assessment["feasible_for_dl"]),
                "attempt_age_days": assessment["attempt_age_days"],
            }
        )
        for file in root.glob("*.json"):
            mlflow.log_artifact(str(file))
        print(
            json.dumps(
                {
                    "dl_feasible": assessment["feasible_for_dl"],
                    "reason": assessment["reason"],
                    "attempt_age_days": assessment["attempt_age_days"],
                    "attempt_provenance": assessment["attempt_provenance"],
                    "run_id": run.info.run_id,
                    "experiment_id": exp.experiment_id,
                },
                default=str,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
