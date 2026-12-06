# Ops Profile — Business Impact Plan

Goal: turn the **Fintech Ops & AI** tab from a narrative dashboard into a
**payment operations control tower** where every card maps to a decision and a
dollar/latency outcome.

North-star metrics:

1. **Cost per successful payment** (effective bps + $ per settled charge)
2. **Authorization success rate**
3. **p95 authorization latency** and SLO attainment
4. **Recovery rate** on failed charges (involuntary churn saved)
5. **Dispute loss rate** (bps + $ at risk)
6. **Automation coverage** (events handled without manual intervention)

Everything below is computed from the existing ledger or from one new,
attempt-level telemetry table. No vanity metrics.

---

## 1. Measured baseline (current DB, 2026-11-23)

Query basis: `transactions` where `type IN ('charge','invoice_payment')`.

| Metric | Current value | How it is computed |
|---|---:|---|
| Charge attempts | 9,261 | `COUNT(*)` |
| Succeeded | 8,560 (92.4%) | `status='succeeded'` |
| Processed volume | $7,994,317 | `SUM(amount_usd)` |
| Fees paid | $187,247 | `SUM(fee_amount_usd)` |
| Blended take rate | **234 bps** | fees / volume × 10,000 |
| Cost per successful payment | **$21.87** | fees / succeeded |
| Failed charges | 434 / $437,078 | `status='failed'` |
| Avg failed ticket | $1,007 | `AVG(amount_usd)` |
| Retry predictions | **0 rows** | `ml.decline_predictions` is empty |
| Disputes | 27 / $96,657 | `dispute_id IS NOT NULL` |
| Active dispute exposure | 14 / $81,948 | `warning_*` statuses |
| Decided win rate | 6 won / 7 lost (46.2%) | won ÷ (won + lost) |
| p95 latency | **not measured** | no latency field anywhere |
| Anomalies / health score | hardcoded | `98.4`, narrative list in `webhooks.py` |

Data-quality caveat: daily volume is spiky (7,576 rows on 2026-11-15 vs ~26/day
on surrounding days), because historical data was bulk-loaded. All ops rates
must use rolling windows and the generator must be fixed before trend claims.

Annualization assumption for this demo: trailing-period × 4.06. All dollar
savings are illustrative projections on synthetic data.

---

## 2. Initiative A — Payment unit economics + smart routing (cost)

**Business problem:** 234 bps blended take rate is invisible today. Finance
cannot see which rail is expensive, and Ops has no lever to reduce it.

**Changes**

- Backend (`scripts/api/webhooks.py`): add `cost_economics` to `/reports/ops`.
  Per `source`: volume, fees, bps, attempts, auth rate, **cost per successful
  payment**, share of volume. Blended totals plus prior-period delta.
- Routing simulation SQL (configurable assumptions via env):
  `ACH_BPS=80`, `MIN_ELIGIBLE_USD=1000`, eligible = recurring or invoice
  payments on card rails.
  `savings = eligible_volume × (card_bps − ach_bps) / 10000`.
- Frontend: new `CostRoutingCard.tsx` — blended bps vs target gauge, rail table
  sorted by fee drag, and an **eligible-share slider (10–60%)** that recomputes
  monthly savings live. This is the "business case" surface.
- Cross-filter: clicking a rail filters the decline/success charts by `source`.

**Metrics moved:** blended take rate 234 → target 190 bps (≈ $44k/yr saved at
30% eligible volume); cost per successful payment $21.87 → < $18.

**Effort:** 2–3 days. **Impact:** high (cost is a board-level number).

---

## 3. Initiative B — Activate the recovery engine (revenue)

**Business problem:** 434 failed charges worth $437k are stranded, and the ML
retry advisor is empty, so the Ops tab shows $0 recovery.

**Changes**

- Run `scripts.ml.train_retry` (artifacts already exist) and ensure nightly
  refresh; add a startup freshness check (`max(scored_at) < 24h`).
- Extend `ml.decline_predictions` scoring SQL: `priority = p × amount − retry_fee`
  (2.9% + 30¢), grouped by `recommended_action` window
  (`retry_1h/24h/72h/do_not_retry`). Exclude hard declines from the plan.
- New table `ops.retry_outcomes` (attempt result telemetry) so recovery rate is
  measured, not inferred. Demo seeder writes realistic outcomes.
- Frontend: `RecoveryPlanCard.tsx` — funnel (failed → eligible → scheduled →
  net expected), top-20 prioritized queue, and **Export retry plan (CSV)**.
- Guardrail: cap 4 attempts/card, suppress `stolen_card`/`pickup_card`.

**Metrics moved:** recovery rate 0% → 25–35% of failed volume, **$109k–$153k
gross recovered**, ~$100k–$140k net; `decline_predictions > 0`.

**Effort:** 2 days. **Impact:** highest immediate revenue story.

---

## 4. Initiative C — Latency SLO & reliability (latency)

**Business problem:** latency is a hardcoded 114ms and per-rail "142/85/115ms".
There is no SLO, no tail latency, and no error budget. Payment timeouts are
invisible.

**Changes**

- New `ops.payment_attempts` table (attempt-level, supports retries):
  `attempt_id, transaction_id, rail, stage (authorize|capture|settle|webhook),
  attempt_no, latency_ms, success, error_code, attempted_at`.
  Indexes on `(rail, attempted_at)` and `(latency_ms)`.
- New `ops.slo_targets(rail, p95_ms, availability_pct)`; seed card 300ms,
  ACH 1500ms, wire 3000ms.
- Generator (`scripts/utils/generate_synthetic.py`): 1–3 attempts per charge,
  lognormal latency per rail; instrument `_ingest_single` to record
  **webhook→ledger** ingest latency.
- Backend: `/reports/ops/latency` returning p50/p95/p99 per rail, target,
  attainment %, error-budget remaining, breach count, worst hour.
  Add API request-latency histogram to `/metrics` (Prometheus text).
- Frontend: `LatencySloCard.tsx` — percentiles, SLO gauge, breach list; add
  "latency drag" to the health score.

**Metrics moved:** p95 card < 300ms, ACH < 1.5s, webhook→ledger p95 < 1s,
99.5% SLO attainment; tail latency −30% via retry/backoff tuning.

**Effort:** 3–4 days. **Impact:** credibility + reliability narrative.

---

## 5. Initiative D — Dispute loss prevention (cost/revenue)

**Business problem:** $81.9k sits in active disputes with deadlines, while the
UI shows a flat table with no urgency, expected loss, or action.

**Changes**

- SQL: expected loss per dispute =
  `amount × (1 − win_rate_by_reason) + chargeback_fee($15)`;
  `days_to_deadline = due_by − now`; priority = expected loss × deadline weight.
- Add win-rate by reason/status, auto-evidence eligibility flag (metadata
  completeness), and simulated representment ROI.
- Frontend: replace `DisputesTable` with `DisputeLossQueue.tsx` sorted by
  priority: days left, expected loss, recommended action, one-click
  "simulate auto-representment" summary.
- KPI: loss rate bps, SLA breaches, auto-representment coverage.

**Metrics moved:** preserve ~$27k of the $81.9k active exposure at 60% auto
coverage / 55% win rate; **zero deadline breaches**; loss bps tracked weekly.

**Effort:** 2–3 days. **Impact:** direct P&L protection.

---

## 6. Initiative E — Real anomaly detection + transparent health score

**Business problem:** the anomaly feed, 98.4 health score, 81.4% recovery and
94.2% automation are hardcoded strings. They cannot be defended in a review.

**Changes**

- Detectors over trailing daily series: z-score on volume and auth rate, PSI on
  decline mix, p95 latency breach, dispute bps threshold, recovery-coverage drop.
  Persist to `ml.ops_anomalies` with severity, confidence, rail, runbook.
- Health score becomes a published formula, e.g.
  `100 − 25·auth_gap − 20·slo_breach − 20·dispute_penalty − 15·anomaly_penalty
  − 20·recovery_gap`; expose component breakdown in the response.
- Insights generated from computed values; each has `impact_usd` and
  `confidence`. Remove all hardcoded ops numbers (`98.4`, `81.4`, `94.2`,
  `42.8`, `114`, narrative anomaly list, AR fallbacks if touched).
- Frontend: update `AnomalyDetectionCard` / `AiInsightsCard` to render computed
  fields and show "why this score" expansion.

**Metrics moved:** MTTD < 15 min (3.5s polling on Live, 60s on Ops),
false-positive rate < 10%, 100% of displayed numbers traceable to SQL/ML.

**Effort:** 2–3 days. **Impact:** trust and auditability.

---

## 7. Initiative F — Ops scorecard with deltas and impact ledger

**Changes**

- 6-card scorecard: cost per $100 processed, auth rate, p95 latency, recovery
  rate, dispute loss bps, automation coverage — each with WoW delta and
  sparkline.
- `ops.impact_ledger` table accumulating realized savings
  (routing, recovery, dispute avoidance, latency). Display "value delivered
  this period" with formula and timestamp.
- Trim the "Neural Core / AI Console" language to "Payment Operations Control
  Tower"; keep the visual system.

**Effort:** 1–2 days. **Impact:** makes the business impact legible in 5 seconds.

---

## 8. Sequencing and acceptance criteria

| Phase | Scope | Done when |
|---|---|---|
| 1 (week 1) | A cost economics, B recovery activation, remove hardcoded KPIs, scorecard | `decline_predictions > 0`; `/reports/ops` returns `cost_economics`; no hardcoded ops numbers; Vitest + pytest cover formulas |
| 2 (week 2) | C attempts table + generator + latency endpoint/card | p50/p95/p99 per rail for ≥ 10k attempts; `/metrics` exposes histogram; SLO card renders |
| 3 (week 3) | D dispute queue, E anomaly detectors, F impact ledger | Each alert links to a detection rule; impact ledger totals match SQL; README/SPEC updated |

**Tests per phase:** SQL parity tests (API value == direct SQL), unit tests for
savings/recovery/expected-loss formulas, generator distribution tests (latency
p95 within rail band), and a grep gate that fails CI if ops hardcoded values
reappear.

**Demo story after Phase 1:**
"At 234 bps we pay $21.87 per successful payment. Routing 30% of eligible card
volume to ACH cuts ~$44k/yr. 434 failed charges worth $437k are queued; the
model expects to recover $109k+ net. 14 disputes worth $81.9k have deadlines;
prioritized auto-representment protects ~$27k. p95 latency and SLO attainment
are measured per rail, not asserted."

---

## 9. Guardrails

- Never optimize auth rate by silently retrying hard declines; hard-decline
  suppression prevents scheme fines.
- Recovery savings are net of fees and capped by retry policy.
- Routing savings exclude volume that would lose auth rate; show a
  conversion-loss slider and a break-even table.
- Every displayed number must be reproducible from a named query or model run.

---

## 10. First concrete step

Phase 1, in this order:

1. `uv run python -m scripts.ml.train_retry` to populate predictions.
2. Add `cost_economics` + recovery netting to `/reports/ops`.
3. Replace hardcoded `98.4 / 81.4 / 94.2 / 42.8 / 114` and the narrative
   anomaly list with computed values.
4. Ship `CostRoutingCard.tsx` + `RecoveryPlanCard.tsx` and the 6-metric
   scorecard.
