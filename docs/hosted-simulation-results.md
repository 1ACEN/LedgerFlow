# Hosted simulation test results ? 6 December 2026

Batch: `simtest_20261206_v1`. MLflow run: `866de2a443e54e888728739760ba7c82` in experiment **Hosted simulated dataset evaluation**.

## What was tested

Added 3,001 explicitly simulated transactions covering 400 calendar days, 1,552 simulated retry outcomes and 106,291 payment attempts to the configured Supabase database. Existing records were not overwritten. These additions affect the site's aggregate dashboard totals. Stripe/Plaid rail labels here are simulated scenarios, not connections to provider accounts.

Read the batch back from Supabase in a read-only repeatable transaction and verified SHA-256 checksums for all three tables. Evaluated only those records in an isolated local database, then removed that database. Model artifacts and MLflow records remain local. Production serving models were not replaced; shadow registrations occurred only in the disposable local evaluation database.

## Results

| Evaluation | Result | Interpretation |
|---|---|---|
| Retry XGBoost | ROC AUC 0.8473; PR AUC 0.7536; Brier 0.1494; 284 held-out examples | Predictive discrimination alone does not prove financial value. |
| Retry policy proxy | Model $12,818.98 vs simple policy $15,026.97 net recovery; difference -$2,207.99 | Failed the improvement gate. These are simulated policy estimates, not money recovered. |
| Forecast latest 28-day holdout | Daily MAE $309.22 vs seasonal baseline $308.19; P10?P90 coverage 57.14% | Failed the improvement gate; intervals under-cover relative to nominal 80%. |
| Forecast rolling origins | Mean MAE $231.89 vs $310.16 across 3 origins | Better on these windows, but the latest holdout fails; do not select only favourable results. |
| LSTM autoencoder | 4/4 incidents detected; 24 false alerts; 60 total alerts | Passed the existing synthetic comparison gate; experimental only. |
| Isolation Forest | 3/4 incidents detected; 12 false alerts; 27 total alerts | Lower alert burden, but missed the delayed-telemetry scenario. |
| Rolling MAD | 4/4 incidents detected; 76 false alerts | DL matched recall with fewer false alerts than this baseline. |
| Contaminated LSTM training | 3/4 detected; 26 false alerts with 5% contaminated training windows | Demonstrates sensitivity to training-data contamination. |

LSTM CPU training took approximately 15.8 seconds; inference over the full held-out window batch took 15.9 milliseconds. This is not single-request API latency. The benchmark reported 67.62 MB peak memory; consult its measurement implementation before comparing with process/container memory.

## Limits and decision

Only four injected incidents and one fixed seed were used for this hosted round trip. Thresholds use the existing comparison configuration rather than a matched false-alert budget. Report the trade-off: LSTM improves coverage over Isolation Forest but doubles false alerts. Do not claim statistically established superiority or actual business uplift.

Forecast evaluation includes only one 28-day cumulative window and no 91-day held-out window, despite the longer overall training history. No cash-shortage events were present. Retry labels were sampled from declared synthetic response probabilities, not observed customer behaviour or randomized production treatments.

Keep the existing serving models. The appropriate resume claim is that you implemented and benchmarked a PyTorch LSTM autoencoder against ML/statistical baselines on a labelled synthetic payment-incident dataset stored in Supabase, with isolated evaluation and MLflow tracking. Do not describe it as verified production revenue impact.

Detailed local evidence: `artifacts/production-testing/simtest_20261206_v1/manifest.json`, `results.json`, `hosted_ops_features.parquet`, and model artifacts. Rerun with `python -m scripts.benchmarks.hosted_demo_test --batch simtest_20261206_v1` (omit `--publish`). See `docs/model-testing-runbook.md` for permissions and selective cleanup.
