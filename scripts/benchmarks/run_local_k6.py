"""Run k6 against an isolated local LedgerFlow database and API process."""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import socket
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import urlopen

import numpy as np
import psycopg
from faker import Faker
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from scripts.api.auth_db import init_users_table
from scripts.db.connection import normalize_database_url
from scripts.utils.generate_synthetic import (
    generate_customers,
    generate_merchant_accounts,
    generate_transactions,
    write_to_postgres,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--k6", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("artifacts/local-testing"))
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    base_url = normalize_database_url()
    database = "ledgerflow_k6_" + uuid.uuid4().hex[:10]
    params = conninfo_to_dict(base_url)
    params["dbname"] = database
    test_url = make_conninfo(**params)
    with psycopg.connect(base_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    server = None
    result = {
        "provenance": "local synthetic API load test",
        "transaction_rows": 5000,
        "users": 3,
        "duration_seconds": 30,
        "seed": 42,
        "started_at": datetime.now(UTC).isoformat(),
        "platform": platform.platform(),
        "python": sys.version,
        "cpu_count": os.cpu_count(),
        "git_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
    }
    try:
        random.seed(42)
        np.random.seed(42)
        Faker.seed(42)
        customers = generate_customers(2000)
        merchants = generate_merchant_accounts(5)
        end = datetime.now(UTC)
        frame = generate_transactions(5000, end - timedelta(days=120), end, customers, merchants)
        write_to_postgres(frame, customers, merchants, db_url=test_url, parquet_dir=None)
        with psycopg.connect(test_url, autocommit=True) as conn:
            init_users_table(conn, seed_defaults=True)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        endpoint = f"http://127.0.0.1:{port}"
        env = dict(
            os.environ,
            DATABASE_URL=test_url,
            DEMO_MODE="false",
            ENABLE_DEMO_CREDENTIALS="true",
            LEDGERFLOW_ENV="test",
            PYTHONDONTWRITEBYTECODE="1",
        )
        with (output / "api-server.log").open("w", encoding="utf-8") as log:
            server = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "uvicorn",
                    "scripts.api.webhooks:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            for _ in range(120):
                if server.poll() is not None:
                    raise RuntimeError("Local API exited; inspect api-server.log")
                try:
                    with urlopen(endpoint + "/health", timeout=2) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(0.5)
            else:
                raise RuntimeError("Local API readiness timed out")
            run_env = dict(
                os.environ,
                BASE_URL=endpoint,
                SUMMARY_PATH=str(output / "k6-summary.json"),
                K6_NO_USAGE_REPORT="true",
            )
            with (output / "k6-console.log").open("w", encoding="utf-8") as log:
                completed = subprocess.run(
                    [str(args.k6.resolve()), "run", "scripts/benchmarks/local_api.js"],
                    env=run_env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=120,
                )
            result["k6_exit_code"] = completed.returncode
            result["thresholds_passed"] = completed.returncode == 0
            result["endpoint"] = endpoint
            result["k6_version"] = subprocess.check_output(
                [str(args.k6.resolve()), "version"], text=True
            ).strip()
    finally:
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
        with psycopg.connect(base_url, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
        result["temporary_database_removed"] = True
        result["finished_at"] = datetime.now(UTC).isoformat()
        (output / "k6-manifest.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
    if not result.get("thresholds_passed"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
