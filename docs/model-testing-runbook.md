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


## Hosted simulated batch

`scripts/benchmarks/hosted_demo_test.py` publishes a separately identifiable synthetic batch to the hosted demo database. It adds to dashboard totals. Transactions carry `provenance=simulated`, `batch_id`, a SIMULATED description and metadata; attempts/outcomes link back to those transactions. Simulated event/availability times are historical scenarios, not proof that events were observed then.

The generator uses 400 days of cash history, independently sampled retry outcomes and four injected telemetry incidents. Model evaluation reads back only this batch, verifies per-table content checksums, and trains in a temporary local database. Models remain local experimental/shadow candidates. Existing site transactions and active models are not modified.

Publish only once with explicit authorization:

```powershell
.venv\Scripts\python.exe -m scripts.benchmarks.hosted_demo_test --batch simtest_20261206_v1 --publish
```

To repeat evaluation without inserting anything, omit `--publish`. Existing batch IDs are rejected on publication. Reports and local model artifacts live under `artifacts/production-testing/<batch>/`; MLflow uses the local tracking database. Database changes and MLflow writes are separate steps: a model failure after publication leaves the labelled batch available for investigation.

This is a simulation benchmark, not certified results, authentic payment history, or measured revenue uplift. Retry labels follow an explicit simulated response model; success against those labels does not validate real customer behaviour. DL uses four held-out simulated incidents, so its results have limited statistical support. The script does not execute live payments or stress-test the deployed API.

To remove a batch later, delete its linked `ops.payment_attempts` and `ops.retry_outcomes` first, then only `transactions` with the exact batch ID, in a transaction. Do not truncate tables or use the generic force-backfill tool. Review any subsequently derived predictions before cleanup.
