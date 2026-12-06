# Dataset model testing

These checks evaluate data readiness and candidates on an isolated local snapshot. They do not change production tables, promote models, deploy code, or prove realised revenue impact.

## Configuration and permissions

Keep credentials in ignored `.env`, never in commands or committed files:

- `PRODUCTION_DATABASE_URL`: Supabase source. Needs CONNECT to the database, USAGE on the relevant schemas, and SELECT on `public.transactions`, `public.transactions_history`, `ops.retry_outcomes`, and `ops.payment_attempts` where those tables exist. Row-level policies must allow the intended evaluation dataset; SELECT grants alone do not guarantee visibility. A dedicated read-only role is preferable.
- `DATABASE_URL`: LOCAL PostgreSQL evaluation administrator. Full evaluation needs CREATEDB and permission to drop its own temporary database. The runner rejects remote evaluation administrators. Preflight needs no local database administrator.
- Local report folders must be writable. Supabase must accept network connections from this machine. No deployment, GPU, paid MLflow service, or production write permission is required for these checks.

Schema migrations and real telemetry collection require separate deployment/owner privileges. This runner does not request or perform those changes.

## Run

Use the project virtual environment with project dependencies installed. Full MLflow tracking additionally requires `mlflow==3.18.0` (the version used for these evaluations). Install it into that environment if absent; preflight does not require MLflow.

```powershell
.venv\Scripts\python.exe -m scripts.benchmarks.evaluate_dataset --preflight-only --output artifacts/production-testing
.venv\Scripts\python.exe -m pytest tests/unit/test_dataset_evaluation_guards.py -q
```

Review `artifacts/production-testing/readiness.json`. A successful command means the check completed; a model status of `blocked` means the data cannot support its evaluation. Minimum counts alone never prove a useful model.

Once data is ready, run the full assessment:

```powershell
.venv\Scripts\python.exe -m scripts.benchmarks.evaluate_dataset --source-env PRODUCTION_DATABASE_URL --admin-env DATABASE_URL --output artifacts/production-testing
```

The runner reads a repeatable source snapshot, streams records into its own temporary LOCAL database, evaluates candidates, and drops that database. It writes local model artifacts and `model-evaluation.json`, then logs to `artifacts/local-testing/mlflow.db`. Protect these artifacts as potentially sensitive. If interrupted forcibly, check for leftover `ledgerflow_eval_*` databases before deleting only the database from that run.

## What is still required

The earlier Supabase snapshot had only three days of history and no payment-attempt or retry-outcome tables. Rerun preflight for the current state.

- Forecast: at least 40 observed cash days for feature extraction, then enough chronological held-out history for the evaluated horizons. Compare MAE and interval coverage with seasonal baselines; report each horizon separately.
- Retry: mature, explicitly linked outcomes, both outcome classes in training, and temporal holdouts. Report precision/recall, calibration and recovery estimates with assumptions; observed uplift needs a controlled deployment comparison.
- Ops/DL: genuine timestamped rail latency/error telemetry with sufficient continuous coverage, plus labelled incidents for meaningful precision, false-alert and detection-delay comparisons. An empty table or synthetic augmentation does not establish real performance.

Deploying migrations only creates storage. Ingestion must actually record gateway measurements and linked retry outcomes. Keep simulated/demo data labelled and separate from real validation data.

Compare the DL challenger with the existing ML detector under the same split and alert budget. Keep ML serving unless DL improves the predeclared business proxy at acceptable inference cost. Current synthetic DL experiments demonstrate implementation only, not production uplift.

MLflow records experiments; it does not certify accuracy or business impact. k6 measures API load/latency, not model quality. The earlier k6 run was local and synthetic; live API load testing is outside this dataset-only run.
