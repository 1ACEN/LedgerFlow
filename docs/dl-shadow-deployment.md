# LSTM shadow deployment

The PyTorch-trained LSTM autoencoder is deployed as an immutable ONNX model with a SHA-256 manifest under `models/ops_lstm_shadow`. CPU inference uses ONNX Runtime with one inference thread. Export was checked against PyTorch on 2,674 hosted simulation windows, including identical anomaly flags. The manifest records the benchmark, training provenance and MLflow run.

## Behaviour

The background worker starts with the FastAPI application and polls every 60 seconds. It reads at most two days of supported `stripe`/`plaid` authorization telemetry, ignores the unfinished 15-minute bucket, builds eight-bucket sequences, and scores at most 256 recent windows per cycle. Queries have a 20-second timeout. An advisory lock prevents simultaneous worker writes across replicas. The latest bounded result is stored in `ml.ops_shadow_state`, created additively at startup.

Observed records require explicit `gateway_latency_ms` metadata; generic ingestion-processing time is not treated as gateway latency. Explicitly simulated transactions are also eligible, with provenance counts displayed. No fresh eligible records means waiting for telemetry; the historical synthetic batch is not misrepresented as fresh traffic.

The worker does not modify the production model registry, create operational incidents, send notifications or execute payment actions. The API reads persisted scores through the role-protected `/api/ml/shadow/ops` endpoint. The ML Platform tab displays an experimental banner, runtime status, timestamps, input provenance and the separate historical simulation comparison.

## Operate and roll back

- `DL_SHADOW_ENABLED=true` enables the worker (default when this release is installed).
- Set `DL_SHADOW_ENABLED=false` and restart the service to stop shadow inference. Existing ML decisions remain unchanged.
- `/health` reports the Render Git revision and shadow status/version. Authentication is required for detailed shadow results.
- Worker failures are logged by exception type without connection strings. A result older than five minutes is marked stale. A new version waits for its own scoring cycle.
- Missing telemetry is a data limitation, not model readiness for production decision-making. In particular, with no provider connected and demo mode disabled, waiting is expected.

## Release validation

Run backend tests, frontend type checks/tests/build, lint, formatting, and Python type checks. Export/re-export only from the evaluated local artifact using `python -m scripts.ml.export_shadow` with the `dl` dependency group installed. Do not promote this simulation-trained model into automated decisions based on these four injected incidents.

The deployment is intended for `https://ledgerflow-lot7.onrender.com/`, from `1ACEN/LedgerFlow` main. A successful Git push alone is not confirmation of a successful Render deployment; verify the live `/health` revision and protected route after the rollout.
