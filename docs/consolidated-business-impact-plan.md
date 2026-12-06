
# LedgerFlow — Consolidated Business Impact and ML Operations Plan

## Decision and scope

Keep XGBoost for retry scoring and LightGBM for cash forecasting as the initial champions. Evaluate deep learning only for a defined business problem with sufficient data. Promote a DL candidate only when it improves a prespecified business outcome against the strongest viable baseline, after operating costs and reliability constraints are accounted for. A failed DL experiment is a valid outcome and leaves the champion in service.

This document consolidates `docs/mlops-aiops-plan.md`, `docs/ops-impact-plan.md`, and the project review discussion. Use this document as the implementation roadmap. Earlier plans provide historical context. Existing row counts and performance figures are historical or supplied snapshots and must be refreshed in Phase 0.

### Success measures

| Outcome | Primary measure | Guardrails |
|---|---|---|
| Payment recovery | Incremental net recovered amount per eligible invoice | Fees, attempts, duplicate payments, eligible-decline policy |
| Payment processing cost | Net cost per successful payment | Completion rate, settlement time, returns and disputes |
| Operational reliability | Incident detection delay and confirmed incident recall | False alerts, operator effort, availability |
| Treasury forecasting | Error in cash balance and usefulness of shortage warnings by horizon | Interval coverage, interval width, missed shortages |
| Financial correctness | Reconciled balances and reproducible report totals | Duplicate events, corrections, currency accuracy |
| Platform efficiency | Compute and storage cost per workload, replay duration | Freshness, error rate, recovery time |

Targets are provisional until the baseline is measured. Before each experiment, record the minimum worthwhile improvement, evaluation window, sample requirements, cost assumptions, and stop conditions. Choose them before inspecting the final test results.

## 1. Model investment decisions

| Use case | Initial approach | DL decision |
|---|---|---|
| Retry probability and prioritization | Existing XGBoost, calibrated and compared with a simple policy | Reconsider sequence models only after enough mature invoice histories exist and a controlled evaluation shows incremental net recovery |
| Cash forecasting | Existing LightGBM quantiles plus seasonal baselines | Evaluate a small sequence forecast challenger only with enough history for multiple independent forecast origins |
| Payment anomaly detection | Seasonal thresholds, robust rolling statistics, and Isolation Forest | First DL experiment, conditional on sequence coverage and a demonstrated detection gap |
| AR delinquency | Explicit aging rules and a tabular baseline when labels exist | Require longitudinal repayment histories and measurable improvement in collection prioritization |
| Fraud and disputes | Rules and interpretable estimates with sample counts | Require sufficient observed outcomes; synthetic augmentation alone cannot establish production value |
| Merchant or payee matching | Exact keys, normalized text, amount/date constraints | Evaluate pretrained embeddings as candidate ranking if measured ambiguity warrants it; confirmation remains constrained and auditable |
| Executive health | Published component formula | Reconsider learned scoring only with a defined outcome, suitable labels, and demonstrated decision value |

Historical attempt counts alone do not establish DL readiness. Audit independent time coverage, rail density, missing intervals, incident diversity, label maturity, and provenance. Overlapping windows share observations. Evaluate synthetic and observed data separately and label all demo outcomes.

## 2. Phase 0 — Establish evidence and ownership

- Refresh database counts, time ranges, per-rail and per-stage volumes, retry label maturity, and dispute outcomes.
- Reconcile historical baselines, including zero versus 434 retry predictions, using snapshot dates and named queries.
- Tag records or datasets as observed, simulated, or backfilled. Record generator versions and seeds.
- Publish metric definitions with numerator, denominator, currency, time window, filters, owner, and source query.
- Freeze dataset snapshots and historical evaluation periods with extraction queries, cutoff timestamps, checksums, and provenance.
- Record the current model, rule, and operational-policy baselines alongside runtime and resource use.
- Define acceptable detection delay, false-alert burden, report freshness, and serving performance from the intended workload.

**Exit criteria** — A reproducible baseline report exists. Each proposed model has an explicit target and enough evidence to decide whether an experiment is feasible.

## 3. Phase 1 — Financial correctness and access control

### Protected operations

Implement server-validated sessions and endpoint authorization for reports, manual transactions, model administration, and replay operations. Restrict privileged role assignment. Gate demo credentials and offline authentication behavior behind explicit development configuration. Record administrative actions.

### Currency and reconciliation

- Handle currency-specific minor units and dated FX rates with source attribution. Validate supported currencies and avoid assigning a universal conversion rate of one.
- Define rounding and precision consistently for persisted monetary values and report calculations.
- Persist payout-to-deposit matches, ambiguity, confirmation history, and correction records.
- Prevent competing confirmations of the same settlement. Support explicit allocations where one-to-many settlement is part of the domain.
- Expose candidate matches, confirmed matches, amount differences, and unmatched entries separately.
- Where double-entry accounting is required, implement balanced journal entries and explicit reversals with checks at the journal boundary.

### Honest report states

Preserve valid zero values. Return explicit missing or stale states. Update the UI timestamp only after successful retrieval and show the latest source event timestamp separately. Replace hardcoded health, recovery, latency, and collection values with measured fields or labelled unavailable states.

**Exit criteria** — Authorization tests and reference financial cases pass. USD, EUR, and zero-decimal currency fixtures produce expected totals. Every key report value can be traced to source transactions and corrections.

## 4. Phase 2 — Durable ingestion, replay, and incremental processing

- Persist an event inbox with provider event ID, schema version, receipt time, event time, processing state, payload reference, and failure details.
- Acknowledge accepted events after durable receipt. Process with retryable workers and database-enforced deduplication.
- Define allowed transaction transitions and late-correction behavior. Atomically commit ledger mutations and processing status where possible.
- Add quarantine, checkpoints, bounded replay, and audit records for replay operations.
- Recompute affected reporting periods, labels, and features after corrections. Propagate changes through subsequent cumulative balances.
- Compare incremental recomputation with full rebuilds using runtime, rows processed, and resource consumption.
- Define payload retention, sensitive-field handling, and deletion rules before storing event bodies.

**Exit criteria** — Duplicate, reordered, delayed, and interrupted processing scenarios converge to expected ledger and report totals. Replaying a completed batch creates no duplicate financial effects.

## 5. Phase 3 — Shared ML lifecycle and evaluation

### Registry and reproducibility

Extend the existing registry to cover immutable artifact paths, model version, dataset snapshot, feature-definition version, Git revision, dependency versions, training parameters, checksums, evaluation results, and promotion history.

Bundle preprocessing, category mappings, scaling, feature order, thresholds, and model configuration with the artifact. Register legacy artifacts with their available provenance and record unknown fields explicitly. Retrain to establish complete lineage.

Use a shared versioned feature builder and immutable snapshots. Materialize feature tables when they reduce extraction cost or improve replay consistency. Capture both event time and data availability time so features reproduce what was known at scoring.

### Pipeline and promotion

Implement extract → validate → train → evaluate → compare → register → shadow → canary → promote, with persisted run status and failure reasons. First production promotion requires an explicit authorized action.

- Compare candidates, champions, and simple baselines on identical periods.
- Maintain one production version per model with transactional and concurrency-safe promotion.
- Load and validate a new artifact before switching serving traffic.
- Verify checksums and feature compatibility on loading. Preserve the working model if replacement loading fails.
- Attach model version, feature version, event cutoff, and scoring time to predictions.
- Use cooldowns, resource budgets, and concurrency limits for retraining.
- Evaluate data-quality incidents before triggering retraining.

### Evaluation by model

| Model | Required evaluation |
|---|---|
| Retry | Point-in-time features, mature outcomes, invoice grouping, calibration, PR-AUC and ROC-AUC where defined, policy-level net recovery |
| Forecast | Rolling origins, seasonal baselines, 1/4/13-week horizon results, pinball loss, cash-balance error, interval width and coverage, shortage warning utility |
| Anomaly | Incident-level precision/recall, detection delay, false alerts per rail-day, operator workload, per-incident-type performance |

Fit transformations on training data. Use time-ordered splits with appropriate gaps for window overlap and outcome horizons. Preserve a final test set for confirmation. Report sample sizes and uncertainty. Check quantile ordering and evaluate cumulative cash intervals directly; daily quantiles do not by themselves establish cumulative interval coverage.

**Exit criteria** — Corrupt data, incompatible artifacts, and failing candidates cannot replace production. Concurrent promotion and rollback tests pass. Runs can be reproduced within documented numerical tolerances.

## 6. Conditional DL experiment — Payment anomaly detection

### Business hypothesis

A sequence model may detect sustained or interacting latency, failure-rate, and volume changes earlier at an acceptable false-alert burden. The experiment must show an operational improvement beyond the strongest evaluated baseline.

### Feasibility gate

Audit time coverage and per-rail density before setting bucket size or sequence length. Require enough separate normal periods and held-out incident periods to evaluate generalization. If the gate fails, improve telemetry and continue operating the baseline detectors.

### Candidate design

Start with a small LSTM autoencoder and a constrained tuning budget. Group sequences by rail and payment stage. Candidate features include attempt count, failure and timeout rates, latency summaries, retry frequency, and missingness indicators. Compare 5-minute and 15-minute aggregation only where supported by event density.

Treat low-volume percentiles as uncertain. Fit normalization on training data. Train on suitable normal or robustly filtered periods and evaluate sensitivity to contaminated training data. Record per-feature reconstruction errors as diagnostic clues. Anomaly scores require separate calibration before any probability interpretation.

### Repository integration

| Stage | Planned location or contract |
|---|---|
| Features | `scripts/ml/ops_features.py` with versioned extraction and preprocessing |
| Train | `scripts/ml/train_ops_anomaly.py` with prepare, train, evaluate, and CLI entry points |
| Score | `scripts/ml/score_ops_anomaly.py` with bounded and replayable scoring |
| Register | Extend existing `ml.model_registry`; immutable model/version artifact directories |
| Persist | Inspect and extend `ml.ops_anomalies`; retain evaluation scoring history with retention limits |
| Serve | Dedicated ML router and existing Ops report integration; version fields in responses |
| Display | Existing `AnomalyDetectionCard.tsx` and `AiInsightsCard.tsx` plus ML Platform diagnostics |

Add a locked optional PyTorch dependency group. Begin with CPU training and scheduled scoring outside API request handling. Benchmark memory, runtime, and API contention before deciding on a GPU or separate inference service. Evaluate ONNX only if deployment measurements justify it and prediction parity is verified.

### Experiment and promotion gates

1. Predeclare the target improvement and false-alert budget from Phase 0.
2. Compare against seasonal rules, robust rolling detectors, and Isolation Forest on identical periods.
3. Test several incident types, including sustained latency degradation, failure spikes, traffic changes, and delayed telemetry. Track data-ingestion incidents separately from payment incidents.
4. Use controlled replays with known onset times and independent held-out scenarios. Keep synthetic results labelled.
5. Run shadow scoring and measure disagreements, detection delay, operator review burden, and resource use.
6. Promote only if operational improvement survives held-out evaluation and shadow observation, with acceptable incremental compute and maintenance cost.
7. Retain the baseline in service if the candidate fails. Record the findings and the evidence required to revisit the experiment.

Claims of financial savings from earlier detection require a defensible attribution method. Detection metrics can establish operational benefit while dollar estimates remain explicitly modelled.

## 7. Phase 4 — Payment operations and measured impact

### Cost and routing

Deliver the per-rail economics card, eligible-volume simulation, conversion-loss sensitivity, and break-even analysis. Include fees, completion rate, settlement delay, returns, and disputes where data supports them. Recalculate annualized savings using explicit eligible-volume denominators and observation periods.

### Recovery

Deliver the eligible invoice queue, expected net recovery, retry schedule, and CSV export. Enforce hard-decline exclusions, attempt caps, and duplicate-payment safeguards. Treat probability-based prioritization as a policy input and evaluate timing decisions separately.

Shadow the proposed policy first. For an authorized live experiment, assign invoices consistently to control or candidate policy, retain assignment records, wait for mature outcomes, and compare incremental net recovery per eligible invoice. Record fees, attempts, duplicate payments, cohort balance, uncertainty, and stopping rules.

### Latency and disputes

Measure authorization, webhook acknowledgement, ledger visibility, and report freshness separately. Deliver per-stage percentiles, SLO attainment, error-budget accounting, and breach history.

Prioritize disputes by deadline and expected loss. Show sample counts behind win-rate estimates and avoid overstating confidence for sparse categories. Record evidence readiness, actions, outcomes, and deadline breaches.

### Scorecard and impact ledger

Provide cost, completion, latency, recovery, dispute-loss, and automation metrics with comparable-period deltas. Record each impact entry as simulated, observed, or incremental versus a control, with cohort, period, formula version, fees, and evidence references. Count a recovered invoice once across its attempts. Prevent double counting across initiatives.

**Exit criteria** — Displayed outcomes reconcile to named queries and cohort records. Simulated forecasts and observed outcomes are visibly identified. Controlled experiments have documented assignment and mature evaluation windows.

## 8. Phase 5 — Serving, AIOps, and product integration

- Add model listing, retry scoring, bounded batch scoring, cached forecast retrieval, model administration, and ML operations reporting through a dedicated router.
- Log model version, input hash, latency, status, and rollout assignment with defined retention and sensitive-data controls.
- Add shadow comparisons, stable canary assignment, explicit rollback conditions, and model loading health checks.
- Monitor feature/prediction drift, calibration, realized performance, forecast coverage, scoring age, and data freshness.
- Require adequate samples, comparable reference distributions, sustained breaches, deduplication, and retraining cooldowns.
- Implement incidents with open, acknowledged, and resolved states, owners, runbooks, timelines, and measured detection/acknowledgement/recovery times.
- Correlate rail, ingestion, and model signals. Present causal suggestions as hypotheses with supporting observations.
- Add an ML Platform tab for registry, run history, quality reports, drift, serving, and incidents. Reuse existing hooks and UI conventions.
- Keep financial health scores transparent with component breakdowns. Add accessible chart labels, contextual tooltips, keyboard flows, and dark/light checks across all tabs.

**Exit criteria** — Timestamped incident replays produce expected alerts and resolution records. Model failures have tested fallback behavior. Every displayed version and metric maps to persisted evidence.

## 9. Phase 6 — Capacity, cost, recovery, and governance

Benchmark burst ingestion concurrently with reports and inference. Record throughput, connection-pool wait, queue depth, p95/p99 latency, errors, memory, and backlog drain time. Use the results to choose query optimization, aggregates, worker queues, read replicas, partitioning, or further scaling.

Evaluate sharding, analytics isolation, and distributed messaging against measured bottlenecks and failure requirements. Set retraining and replay budgets, storage retention, worker limits, and concurrency ceilings. Measure duplicate pipeline work and consolidate feature/metric definitions where behavior remains correct.

Define dataset owners, access policies, retention, migration compatibility, and provider contracts. Test backup restoration and record observed recovery time and recoverable data age. Keep source adapters behind a documented common event contract and support artifact/metadata export.

Maintain an evidence ledger with claim, source, evidence grade, applicability conditions, code pointer, and acceptance measurement. Verify the proposed Monzo, Kuda, Stripe, and Uber examples before citing them. Mark unsupported claims as unsuitable for citation. Record each architecture proposal as adopt, benchmark, or defer with its rationale.

## 10. Verification and release requirements

| Verification | Required evidence |
|---|---|
| Financial correctness | Currency, reconciliation, balances, corrections, and report-to-SQL parity cases |
| Authorization | Protected reads/writes, role assignment, replay, promotion, and rollback checks |
| Replay | Duplicate, late, reordered, crash/restart, and repeated replay scenarios |
| ML correctness | Feature availability, temporal leakage, mature labels, registry transitions, bad-artifact handling |
| DL value | Same-period baseline comparison, frozen test evaluation, shadow results, operational cost |
| Experiment integrity | Stable cohort assignment, net-outcome accounting, maturity, uncertainty, stop rules |
| Product | Browser flows for login, filters, refresh failures, permissions, and model administration |
| Operations | Load benchmark, incident replay, backup restore, rollout and rollback evidence |

Run targeted unit/integration tests and a small CPU training smoke test in pull-request CI. Run fuller evaluation and controlled performance benchmarks on scheduled or explicitly triggered jobs. Extend type checks to changed API code. Configure actionable vulnerability scan failures and dependency pinning according to a documented severity/exception policy.

Use meaningful financial and lifecycle invariants for tests. Code coverage and test pass rate are separate reported measures. Record measured outcomes and qualify projected savings explicitly in project documentation.

## 11. Delivery order and completion criteria

| Milestone | Scope | Completion evidence |
|---|---|---|
| A | Phase 0 and Phase 1 | Audited baseline, protected API, financial reference cases |
| B | Phase 2 | Durable ingestion and replay convergence |
| C | Phase 3 | Reproducible ML pipeline, gates, registry, rollback |
| D | Conditional DL experiment | Feasibility decision and baseline comparison; shadow results if feasible |
| E | Phase 4 | Measured Ops cards, experiment records, impact accounting |
| F | Phase 5 and Phase 6 | Serving, incidents, capacity and restoration evidence |

Estimate effort after the data audit and initial replay implementation. Allow business experiments to run until their declared outcome and sample requirements are met. Deploy independently verifiable milestones as they pass their gates.

The end-to-end acceptance demonstration follows a payment incident through durable receipt, duplicate delivery, delayed settlement, interrupted processing, replay, correct reports, detection, incident handling, model evaluation, and rollback. The model used in production is whichever candidate passes the business and operational gates.

## Reference material

- Existing MLOps plan — `docs/mlops-aiops-plan.md`.
- Existing Ops Impact plan — `docs/ops-impact-plan.md`.
- PyTorch CPU and accelerator installation options — https://docs.pytorch.org/get-started/locally/
- Time-ordered evaluation and gap configuration — https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html

This roadmap is based on repository inspection and discussion. Live database counts, production performance, and business uplift remain to be measured during implementation.
