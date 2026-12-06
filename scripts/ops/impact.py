"""
LedgerFlow: Phase 4 Payment Operations & Measured Impact

Implements:
  - Per-rail economics, eligible-volume routing simulation, conversion-loss
    sensitivity, and break-even analysis with explicit denominators
  - Eligible invoice retry queue with hard-decline exclusions, attempt caps,
    duplicate-payment safeguards, expected net recovery, and CSV export
  - Stable cohort assignment & controlled experiment evaluation with maturity
    and stopping rules
  - Separate per-stage latency percentiles (authorize, webhook, ledger_visibility,
    report_freshness), SLO attainment, error-budget accounting, and breach history
  - Deadline & expected-loss dispute prioritization with explicit sample counts
  - Comparable-period scorecard & single-invoice deduplicated impact ledger
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg.errors import UniqueViolation

from scripts.ml.features import HARD_DECLINE_CODES

RETRY_FEE_RATE = 0.029
RETRY_FEE_FIXED = 0.30
MAX_RETRY_ATTEMPTS = 3
DEFAULT_LOW_SAMPLE_MIN = 30


def compute_rail_economics(
    conn: Any,
    *,
    target_ach_bps: float = 80.0,
    min_eligible_usd: float = 1000.0,
) -> dict[str, Any]:
    """
    Compute per-rail processing economics, eligible volume for ACH/Plaid routing,
    conversion-loss sensitivity, and break-even conversion loss.
    """
    bounds = conn.execute(
        """
        SELECT MIN(occurred_date), MAX(occurred_date)
        FROM transactions
        WHERE type IN ('charge', 'invoice_payment')
        """
    ).fetchone()
    min_d, max_d = bounds[0], bounds[1]
    period_days = max(1, (max_d - min_d).days + 1) if (min_d and max_d) else 0
    annual_factor = (365.0 / period_days) if period_days > 0 else 0.0

    rows = conn.execute(
        """
        WITH attempt_lat AS (
            SELECT rail,
                   ROUND(AVG(EXTRACT(EPOCH FROM (created_at - attempted_at)))::numeric, 2)::double precision AS avg_settle_lag_s
            FROM ops.payment_attempts
            WHERE stage = 'authorize'
            GROUP BY rail
        )
        SELECT
            t.source AS rail,
            COUNT(*) AS total_tx,
            COUNT(*) FILTER (WHERE t.status = 'succeeded') AS succeeded_tx,
            COALESCE(SUM(t.amount_usd) FILTER (WHERE t.status = 'succeeded'), 0.0) AS succeeded_vol_usd,
            COALESCE(SUM(t.fee_amount_usd) FILTER (WHERE t.status = 'succeeded'), 0.0) AS fees_usd,
            COUNT(*) FILTER (WHERE t.type = 'refund') AS refund_cnt,
            COUNT(*) FILTER (WHERE t.dispute_id IS NOT NULL) AS dispute_cnt,
            COALESCE(SUM(t.amount_usd) FILTER (
                WHERE t.source IN ('stripe', 'adyen')
                  AND t.status = 'succeeded'
                  AND (t.is_recurring OR t.amount_usd >= %s)
            ), 0.0) AS eligible_routing_vol_usd,
            al.avg_settle_lag_s
        FROM transactions t
        LEFT JOIN attempt_lat al ON al.rail = t.source
        WHERE t.type IN ('charge', 'invoice_payment', 'refund')
        GROUP BY t.source, al.avg_settle_lag_s
        ORDER BY succeeded_vol_usd DESC
        """,
        [min_eligible_usd],
    ).fetchall()

    rails: list[dict[str, Any]] = []
    total_eligible_vol = 0.0
    card_eligible_fees = 0.0

    for r in rows:
        rail, total_tx, succ_tx, succ_vol, fees_usd, ref_cnt, disp_cnt, elig_vol, settle_lag = r
        succ_vol = float(succ_vol or 0.0)
        fees_usd = float(fees_usd or 0.0)
        elig_vol = float(elig_vol or 0.0)
        total_tx = int(total_tx or 0)
        succ_tx = int(succ_tx or 0)

        bps = (fees_usd / succ_vol * 10000.0) if succ_vol > 0 else None
        cost_per_succ = (fees_usd / succ_tx) if succ_tx > 0 else None
        completion_rate = (succ_tx / total_tx * 100.0) if total_tx > 0 else None
        return_rate = (int(ref_cnt) / succ_tx * 100.0) if succ_tx > 0 else None
        dispute_bps = (int(disp_cnt) / succ_tx * 10000.0) if succ_tx > 0 else None

        if rail in ("stripe", "adyen") and succ_vol > 0:
            total_eligible_vol += elig_vol
            card_eligible_fees += elig_vol * (fees_usd / succ_vol)

        rails.append(
            {
                "rail": rail,
                "total_transactions": total_tx,
                "succeeded_transactions": succ_tx,
                "completion_rate_pct": round(completion_rate, 2)
                if completion_rate is not None
                else None,
                "succeeded_volume_usd": round(succ_vol, 2),
                "total_fees_usd": round(fees_usd, 2),
                "effective_fee_bps": round(bps, 1) if bps is not None else None,
                "net_cost_per_success_usd": round(cost_per_succ, 2)
                if cost_per_succ is not None
                else None,
                "avg_settlement_delay_sec": float(settle_lag) if settle_lag is not None else None,
                "return_rate_pct": round(return_rate, 2) if return_rate is not None else None,
                "dispute_rate_bps": round(dispute_bps, 1) if dispute_bps is not None else None,
                "eligible_routing_volume_usd": round(elig_vol, 2),
            }
        )

    current_card_bps = (
        (card_eligible_fees / total_eligible_vol * 10000.0) if total_eligible_vol > 0 else 0.0
    )
    bps_savings = max(0.0, current_card_bps - target_ach_bps)
    gross_period_savings = total_eligible_vol * (bps_savings / 10000.0)
    annualized_gross_savings = gross_period_savings * annual_factor

    # Conversion-loss sensitivity across 0, 25, 50, 100 bps conversion drop
    sensitivity = []
    for conv_loss_bps in (0, 25, 50, 100):
        conv_drag_usd = total_eligible_vol * (conv_loss_bps / 10000.0) * annual_factor
        net_annual = annualized_gross_savings - conv_drag_usd
        sensitivity.append(
            {
                "conversion_loss_bps": conv_loss_bps,
                "annual_fee_savings_usd": round(annualized_gross_savings, 2),
                "annual_conversion_drag_usd": round(conv_drag_usd, 2),
                "net_annual_impact_usd": round(net_annual, 2),
            }
        )

    return {
        "observation_period_days": period_days,
        "period_start": str(min_d) if min_d else None,
        "period_end": str(max_d) if max_d else None,
        "annualization_factor": round(annual_factor, 4),
        "eligible_volume_denominator_usd": round(total_eligible_vol, 2),
        "current_eligible_card_bps": round(current_card_bps, 1),
        "target_ach_bps": target_ach_bps,
        "break_even_conversion_loss_bps": round(bps_savings, 1),
        "projected_annualized_gross_savings_usd": round(annualized_gross_savings, 2),
        "sensitivity": sensitivity,
        "rails": rails,
    }


def get_eligible_recovery_queue(
    conn: Any,
    *,
    limit: int = 100,
    max_attempts: int = MAX_RETRY_ATTEMPTS,
) -> list[dict[str, Any]]:
    """
    Return actionable decline recovery queue enforcing:
      1) Hard-decline exclusions (`HARD_DECLINE_CODES`)
      2) Attempt cap (`attempt_count < max_attempts`)
      3) Duplicate-payment safeguard (no prior succeeded recovery or customer success
         after the original failure)
    """
    rows = conn.execute(
        """
        WITH attempt_counts AS (
            SELECT transaction_id,
                   COUNT(*) AS attempt_cnt,
                   BOOL_OR(outcome = 'recovered') AS already_recovered
            FROM ops.retry_outcomes
            GROUP BY transaction_id
        )
        SELECT
            dp.transaction_id,
            dp.customer_id,
            dp.decline_code,
            dp.card_brand,
            dp.card_funding,
            dp.amount_usd,
            dp.retry_success_probability,
            dp.recommended_action,
            dp.recommended_retry_at,
            dp.model_version,
            COALESCE(ac.attempt_cnt, 0) AS attempt_cnt,
            COALESCE(ac.already_recovered, FALSE) AS already_recovered,
            t.occurred_at,
            EXISTS (
                SELECT 1 FROM transactions succ
                WHERE succ.customer_id = dp.customer_id
                  AND succ.type IN ('charge', 'invoice_payment')
                  AND succ.status = 'succeeded'
                  AND succ.occurred_at > t.occurred_at
                  AND succ.occurred_at <= t.occurred_at + INTERVAL '7 days'
            ) AS duplicate_risk
        FROM ml.decline_predictions dp
        LEFT JOIN transactions t ON t.transaction_id = dp.transaction_id
        LEFT JOIN attempt_counts ac ON ac.transaction_id = dp.transaction_id
        ORDER BY dp.expected_recovery_usd DESC NULLS LAST
        LIMIT %s
        """,
        [limit * 3],
    ).fetchall()

    queue: list[dict[str, Any]] = []
    for r in rows:
        (
            txn_id,
            cust_id,
            dc,
            brand,
            funding,
            amt,
            prob,
            action,
            retry_at,
            m_ver,
            att_cnt,
            already_rec,
            occ_at,
            dup_risk,
        ) = r
        amt_f = float(amt or 0.0)
        prob_f = float(prob or 0.0)
        att_i = int(att_cnt or 0)
        dc_s = str(dc or "")

        exclusion_reason: str | None = None
        if dc_s in HARD_DECLINE_CODES:
            exclusion_reason = f"hard_decline:{dc_s}"
        elif att_i >= max_attempts:
            exclusion_reason = f"attempt_cap_reached:{att_i}"
        elif already_rec or dup_risk:
            exclusion_reason = "duplicate_payment_safeguard"
        elif action == "do_not_retry":
            exclusion_reason = "policy_suppressed"

        attempt_fee = round(amt_f * RETRY_FEE_RATE + RETRY_FEE_FIXED, 2)
        expected_gross = round(amt_f * prob_f, 2)
        expected_net = round(expected_gross - attempt_fee, 2) if exclusion_reason is None else 0.0

        queue.append(
            {
                "transaction_id": txn_id,
                "customer_id": cust_id,
                "decline_code": dc_s,
                "card_brand": brand,
                "card_funding": funding,
                "amount_usd": round(amt_f, 2),
                "probability_pct": round(prob_f * 100.0, 1),
                "recommended_action": "do_not_retry" if exclusion_reason else action,
                "recommended_retry_at": retry_at.isoformat() if retry_at else None,
                "attempt_count": att_i,
                "eligible": exclusion_reason is None and expected_net > 0.0,
                "exclusion_reason": exclusion_reason,
                "expected_gross_usd": expected_gross,
                "attempt_fee_usd": attempt_fee,
                "expected_net_recovery_usd": max(0.0, expected_net),
                "model_version": m_ver,
                "occurred_at": occ_at.isoformat() if occ_at else None,
            }
        )
        if len(queue) >= limit:
            break

    return queue


def export_recovery_csv(queue: list[dict[str, Any]]) -> str:
    """Serialize eligible recovery queue into RFC-4180 CSV."""
    buf = io.StringIO()
    cols = [
        "transaction_id",
        "customer_id",
        "decline_code",
        "amount_usd",
        "probability_pct",
        "recommended_action",
        "recommended_retry_at",
        "attempt_count",
        "eligible",
        "exclusion_reason",
        "expected_net_recovery_usd",
        "model_version",
    ]
    writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    for row in queue:
        writer.writerow(row)
    return buf.getvalue()


def create_experiment(
    conn: Any,
    *,
    name: str,
    hypothesis: str,
    control_policy: str,
    candidate_policy: str,
    min_sample_size: int = 50,
    maturity_days: int = 7,
    status: str = "running",
    stop_rule: dict[str, Any] | None = None,
) -> dict[str, Any]:
    exp_id = f"exp_{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO ops.experiments (
            experiment_id, name, hypothesis, status, control_policy,
            candidate_policy, min_sample_size, maturity_days, stop_rule_json
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
        """,
        [
            exp_id,
            name,
            hypothesis,
            status,
            control_policy,
            candidate_policy,
            min_sample_size,
            maturity_days,
            json.dumps(stop_rule or {"max_duplicate_payments": 0, "min_net_delta_usd": -100.0}),
        ],
    )
    return {"experiment_id": exp_id, "name": name, "status": status}


def assign_experiment_cohort(
    conn: Any,
    experiment_id: str,
    invoice_id: str,
    *,
    customer_id: str | None = None,
    maturity_days: int = 7,
) -> str:
    """Deterministic, idempotent cohort assignment (`control` vs `candidate`) persisted in DB."""
    existing = conn.execute(
        "SELECT cohort FROM ops.experiment_assignments WHERE experiment_id = %s AND invoice_id = %s",
        [experiment_id, invoice_id],
    ).fetchone()
    if existing:
        return str(existing[0])

    digest = hashlib.sha256(f"{experiment_id}:{invoice_id}".encode()).digest()
    cohort = "candidate" if (digest[0] % 2 == 1) else "control"
    now = datetime.now(UTC)
    conn.execute(
        """
        INSERT INTO ops.experiment_assignments (
            experiment_id, invoice_id, customer_id, cohort, assigned_at, mature_at
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (experiment_id, invoice_id) DO NOTHING
        """,
        [experiment_id, invoice_id, customer_id, cohort, now, now + timedelta(days=maturity_days)],
    )
    return cohort


def evaluate_experiment(conn: Any, experiment_id: str) -> dict[str, Any]:
    """Evaluate mature cohort outcomes, cohort balance, net recovery delta, and stopping rules."""
    exp = conn.execute(
        """
        SELECT name, status, min_sample_size, stop_rule_json
        FROM ops.experiments
        WHERE experiment_id = %s
        """,
        [experiment_id],
    ).fetchone()
    if not exp:
        raise ValueError(f"Experiment '{experiment_id}' not found")

    rows = conn.execute(
        """
        SELECT
            cohort,
            COUNT(*) AS assigned,
            COUNT(*) FILTER (WHERE mature_at <= NOW()) AS mature_cnt,
            COUNT(*) FILTER (WHERE mature_at <= NOW() AND outcome = 'recovered') AS mature_recovered_cnt,
            COALESCE(SUM(gross_recovered_usd) FILTER (WHERE mature_at <= NOW()), 0.0) AS mature_gross_usd,
            COALESCE(SUM(fees_usd) FILTER (WHERE mature_at <= NOW()), 0.0) AS mature_fees_usd,
            COALESCE(SUM(net_recovered_usd) FILTER (WHERE mature_at <= NOW()), 0.0) AS mature_net_usd,
            COUNT(*) FILTER (WHERE mature_at > NOW()) AS pending_immature_cnt,
            COALESCE(SUM(net_recovered_usd) FILTER (WHERE mature_at > NOW()), 0.0) AS immature_net_usd,
            COALESCE(SUM(attempt_count) FILTER (WHERE mature_at <= NOW()), 0) AS total_attempts,
            COUNT(*) FILTER (WHERE duplicate_prevented) AS dups_prevented
        FROM ops.experiment_assignments
        WHERE experiment_id = %s
        GROUP BY cohort
        """,
        [experiment_id],
    ).fetchall()

    cohorts: dict[str, dict[str, Any]] = {}
    for r in rows:
        mature_n = int(r[2] or 0)
        net_u = float(r[6] or 0.0)
        cohorts[r[0]] = {
            "assigned": int(r[1]),
            "mature": mature_n,
            "recovered": int(r[3]),
            "gross_recovered_usd": round(float(r[4]), 2),
            "fees_usd": round(float(r[5]), 2),
            "net_recovered_usd": round(net_u, 2),
            "net_per_mature_invoice_usd": round(net_u / mature_n, 2) if mature_n > 0 else 0.0,
            "pending_immature": int(r[7] or 0),
            "immature_net_usd": round(float(r[8] or 0.0), 2),
            "attempts": int(r[9]),
            "duplicates_prevented": int(r[10]),
        }

    ctrl = cohorts.get(
        "control",
        {"assigned": 0, "mature": 0, "net_per_mature_invoice_usd": 0.0, "net_recovered_usd": 0.0},
    )
    cand = cohorts.get(
        "candidate",
        {"assigned": 0, "mature": 0, "net_per_mature_invoice_usd": 0.0, "net_recovered_usd": 0.0},
    )
    total_assigned = ctrl["assigned"] + cand["assigned"]
    balance_ratio = (
        round(min(ctrl["assigned"], cand["assigned"]) / max(ctrl["assigned"], cand["assigned"]), 3)
        if max(ctrl["assigned"], cand["assigned"]) > 0
        else 1.0
    )
    inc_per_inv = round(cand["net_per_mature_invoice_usd"] - ctrl["net_per_mature_invoice_usd"], 2)
    stop_rules = exp[3] or {}
    stop_triggered = False
    stop_reason = None
    total_dups = int(ctrl.get("duplicates_prevented", 0)) + int(cand.get("duplicates_prevented", 0))
    if (cand["net_recovered_usd"] - ctrl["net_recovered_usd"]) < float(
        stop_rules.get("min_net_delta_usd", -1e9)
    ):
        stop_triggered = True
        stop_reason = "net_delta_below_stop_threshold"
    elif "max_duplicate_payments" in stop_rules and total_dups > int(
        stop_rules["max_duplicate_payments"]
    ):
        stop_triggered = True
        stop_reason = "duplicate_limit_exceeded"

    return {
        "experiment_id": experiment_id,
        "name": exp[0],
        "status": exp[1],
        "min_sample_size": int(exp[2]),
        "sample_ready": total_assigned >= int(exp[2]),
        "cohort_balance_ratio": balance_ratio,
        "incremental_net_per_invoice_usd": inc_per_inv,
        "stop_triggered": stop_triggered,
        "stop_reason": stop_reason,
        "cohorts": cohorts,
    }


def compute_stage_slos(conn: Any) -> dict[str, Any]:
    """
    Measure authorization, webhook acknowledgement, ledger visibility, and report
    freshness latencies separately, with SLO attainment and error-budget accounting.
    """
    stage_rows = conn.execute(
        """
        SELECT
            a.rail,
            a.stage,
            COUNT(*) AS attempts,
            COUNT(*) FILTER (WHERE a.success) AS ok_cnt,
            ROUND(PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY a.latency_ms)::numeric, 1)::double precision AS p50_ms,
            ROUND(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY a.latency_ms)::numeric, 1)::double precision AS p95_ms,
            ROUND(PERCENTILE_CONT(0.99) WITHIN GROUP (ORDER BY a.latency_ms)::numeric, 1)::double precision AS p99_ms,
            s.p95_target_ms,
            s.availability_target_pct
        FROM ops.payment_attempts a
        LEFT JOIN ops.slo_targets s ON s.rail = a.rail
        GROUP BY a.rail, a.stage, s.p95_target_ms, s.availability_target_pct
        ORDER BY attempts DESC
        """
    ).fetchall()

    stages = []
    for r in stage_rows:
        rail, stage, attempts, ok_cnt, p50, p95, p99, target_p95, target_avail = r
        attempts = int(attempts or 0)
        ok_cnt = int(ok_cnt or 0)
        avail = (ok_cnt / attempts * 100.0) if attempts > 0 else None
        avail_target = float(target_avail) if target_avail is not None else 99.5
        err_budget_total = max(0.01, 100.0 - avail_target)
        err_used = max(0.0, 100.0 - avail) if avail is not None else 0.0
        budget_consumed_pct = round(min(200.0, (err_used / err_budget_total) * 100.0), 1)
        stages.append(
            {
                "rail": rail,
                "stage": stage,
                "attempts": attempts,
                "availability_pct": round(avail, 2) if avail is not None else None,
                "availability_target_pct": avail_target,
                "error_budget_consumed_pct": budget_consumed_pct,
                "p50_ms": float(p50) if p50 is not None else None,
                "p95_ms": float(p95) if p95 is not None else None,
                "p99_ms": float(p99) if p99 is not None else None,
                "p95_target_ms": int(target_p95) if target_p95 is not None else None,
                "slo_met": (
                    (p95 <= target_p95 if (p95 is not None and target_p95 is not None) else True)
                    and (avail >= avail_target if avail is not None else True)
                ),
            }
        )

    vis_row = conn.execute(
        """
        SELECT
            ROUND(PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (ingested_at - occurred_at)))::numeric, 2)::double precision,
            ROUND(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (ingested_at - occurred_at)))::numeric, 2)::double precision,
            MAX(ingested_at),
            MAX(occurred_at)
        FROM transactions
        WHERE ingested_at IS NOT NULL AND occurred_at IS NOT NULL
        """
    ).fetchone()

    breaches = conn.execute(
        """
        SELECT breach_id, rail, stage, window_start, window_end, measured_p95_ms, target_p95_ms, error_budget_consumed_pct
        FROM ops.slo_breaches
        ORDER BY window_end DESC
        LIMIT 20
        """
    ).fetchall()

    now = datetime.now(UTC)
    max_ing = vis_row[2] if vis_row else None
    freshness_sec = round((now - max_ing).total_seconds(), 1) if max_ing else None

    return {
        "stage_percentiles": stages,
        "ledger_visibility_lag_sec": {
            "p50": float(vis_row[0]) if vis_row and vis_row[0] is not None else None,
            "p95": float(vis_row[1]) if vis_row and vis_row[1] is not None else None,
        },
        "report_freshness": {
            "measured_at": now.isoformat(),
            "latest_ingested_at": max_ing.isoformat() if max_ing else None,
            "latest_occurred_at": vis_row[3].isoformat() if vis_row and vis_row[3] else None,
            "staleness_seconds": freshness_sec,
        },
        "breach_history": [
            {
                "breach_id": b[0],
                "rail": b[1],
                "stage": b[2],
                "window_start": b[3].isoformat(),
                "window_end": b[4].isoformat(),
                "measured_p95_ms": float(b[5]),
                "target_p95_ms": int(b[6]),
                "error_budget_consumed_pct": float(b[7]),
            }
            for b in breaches
        ],
    }


def get_prioritized_disputes(conn: Any, *, limit: int = 50) -> dict[str, Any]:
    """
    Prioritize active disputes by deadline (`due_by`) and expected loss,
    exposing exact historical win-rate sample counts and low-sample warnings.
    """
    outcome_counts = conn.execute(
        """
        SELECT
            COUNT(*) FILTER (WHERE dispute_status = 'won') AS won_cnt,
            COUNT(*) FILTER (WHERE dispute_status = 'lost') AS lost_cnt
        FROM analytics.disputes
        """
    ).fetchone()
    won = int(outcome_counts[0] or 0) if outcome_counts else 0
    lost = int(outcome_counts[1] or 0) if outcome_counts else 0
    sample_count = won + lost
    win_rate = (won / sample_count) if sample_count > 0 else None
    confidence_note = (
        f"low_sample_confidence (n={sample_count} < {DEFAULT_LOW_SAMPLE_MIN})"
        if sample_count < DEFAULT_LOW_SAMPLE_MIN
        else f"adequate_sample (n={sample_count})"
    )

    rows = conn.execute(
        """
        SELECT d.dispute_id, d.transaction_id, d.customer_id, d.amount_usd,
               d.dispute_status, d.dispute_created_at, d.due_by,
               COALESCE(da.evidence_ready, FALSE) AS evidence_ready,
               da.action_taken,
               COALESCE(da.deadline_breached, FALSE) AS deadline_breached
        FROM analytics.disputes d
        LEFT JOIN ops.dispute_actions da ON da.dispute_id = d.dispute_id
        ORDER BY d.due_by ASC NULLS LAST, d.amount_usd DESC
        LIMIT %s
        """,
        [limit],
    ).fetchall()

    prioritized = []
    effective_loss_factor = (1.0 - win_rate) if win_rate is not None else 1.0
    for r in rows:
        amt = float(r[3] or 0.0)
        exp_loss = round(amt * effective_loss_factor, 2)
        prioritized.append(
            {
                "dispute_id": r[0],
                "transaction_id": r[1],
                "customer_id": r[2],
                "amount_usd": round(amt, 2),
                "status": r[4],
                "created_at": r[5].isoformat() if r[5] else None,
                "due_by": r[6].isoformat() if r[6] else None,
                "evidence_ready": bool(r[7]),
                "action_taken": r[8],
                "deadline_breached": bool(r[9]),
                "expected_loss_usd": exp_loss,
            }
        )

    return {
        "historical_win_rate_pct": round(win_rate * 100.0, 1) if win_rate is not None else None,
        "win_rate_sample_count": sample_count,
        "won_count": won,
        "lost_count": lost,
        "sample_confidence": confidence_note,
        "disputes": prioritized,
    }


def record_impact_entry(
    conn: Any,
    *,
    category: str,
    description: str,
    amount_usd: float,
    entry_type: str = "observed",
    basis: str = "realized",
    cohort: str | None = None,
    formula_version: str = "v1.0",
    fees_usd: float = 0.0,
    evidence_ref: str | None = None,
    invoice_id: str | None = None,
    period_start: Any = None,
    period_end: Any = None,
) -> dict[str, Any]:
    """
    Record an entry into `ops.impact_ledger`. Enforces single counting per
    `invoice_id` across attempts and initiatives via unique index `ux_ops_impact_invoice_once`.
    """
    if entry_type not in {"simulated", "observed", "incremental_vs_control"}:
        raise ValueError("entry_type must be 'simulated', 'observed', or 'incremental_vs_control'")

    entry_id = f"imp_{uuid.uuid4().hex[:14]}"
    try:
        conn.execute(
            """
            INSERT INTO ops.impact_ledger (
                entry_id, category, description, amount_usd, basis,
                entry_type, cohort, formula_version, fees_usd,
                evidence_ref, invoice_id, period_start, period_end
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                entry_id,
                category,
                description,
                float(amount_usd),
                basis,
                entry_type,
                cohort,
                formula_version,
                float(fees_usd),
                evidence_ref,
                invoice_id,
                period_start,
                period_end,
            ],
        )
    except UniqueViolation as exc:
        raise ValueError(f"Duplicate impact entry prevented for invoice_id='{invoice_id}'") from exc

    return {
        "entry_id": entry_id,
        "invoice_id": invoice_id,
        "entry_type": entry_type,
        "amount_usd": amount_usd,
    }


def get_ops_scorecard(conn: Any) -> dict[str, Any]:
    """
    Return comparable-period deltas (trailing 30d vs prior 30d aligned to MAX(occurred_at))
    plus categorized impact ledger totals (`simulated` vs `observed` vs `incremental_vs_control`).
    """
    comp = conn.execute(
        """
        WITH bounds AS (
            SELECT COALESCE(MAX(occurred_at), NOW()) AS max_at FROM transactions
        ),
        cur AS (
            SELECT
                COUNT(*) AS tx_cnt,
                COUNT(*) FILTER (WHERE status = 'succeeded') * 100.0 / NULLIF(COUNT(*), 0) AS comp_pct,
                COALESCE(SUM(fee_amount_usd) FILTER (WHERE status = 'succeeded'), 0.0) AS fees_usd,
                COALESCE(SUM(amount_usd) FILTER (WHERE status = 'disputed'), 0.0) AS disp_usd
            FROM transactions
            WHERE occurred_at > (SELECT max_at FROM bounds) - INTERVAL '30 days'
              AND occurred_at <= (SELECT max_at FROM bounds)
        ),
        prev AS (
            SELECT
                COUNT(*) AS tx_cnt,
                COUNT(*) FILTER (WHERE status = 'succeeded') * 100.0 / NULLIF(COUNT(*), 0) AS comp_pct,
                COALESCE(SUM(fee_amount_usd) FILTER (WHERE status = 'succeeded'), 0.0) AS fees_usd,
                COALESCE(SUM(amount_usd) FILTER (WHERE status = 'disputed'), 0.0) AS disp_usd
            FROM transactions
            WHERE occurred_at > (SELECT max_at FROM bounds) - INTERVAL '60 days'
              AND occurred_at <= (SELECT max_at FROM bounds) - INTERVAL '30 days'
        )
        SELECT cur.tx_cnt, cur.comp_pct, cur.fees_usd, cur.disp_usd,
               prev.tx_cnt, prev.comp_pct, prev.fees_usd, prev.disp_usd
        FROM cur, prev
        """
    ).fetchone()

    ledger_rows = conn.execute(
        """
        SELECT entry_type, category, COALESCE(SUM(amount_usd), 0.0), COALESCE(SUM(fees_usd), 0.0), COUNT(*)
        FROM ops.impact_ledger
        GROUP BY entry_type, category
        ORDER BY entry_type, category
        """
    ).fetchall()

    cur_comp = float(comp[1]) if comp and comp[1] is not None else None
    prev_comp = float(comp[5]) if comp and comp[5] is not None else None
    comp_delta = (
        round(cur_comp - prev_comp, 2) if (cur_comp is not None and prev_comp is not None) else None
    )

    return {
        "comparable_periods": {
            "current_30d": {
                "transactions": int(comp[0] or 0) if comp else 0,
                "completion_rate_pct": round(cur_comp, 2) if cur_comp is not None else None,
                "fees_usd": round(float(comp[2] or 0.0), 2) if comp else 0.0,
                "dispute_loss_exposure_usd": round(float(comp[3] or 0.0), 2) if comp else 0.0,
            },
            "prior_30d": {
                "transactions": int(comp[4] or 0) if comp else 0,
                "completion_rate_pct": round(prev_comp, 2) if prev_comp is not None else None,
                "fees_usd": round(float(comp[6] or 0.0), 2) if comp else 0.0,
                "dispute_loss_exposure_usd": round(float(comp[7] or 0.0), 2) if comp else 0.0,
            },
            "completion_rate_delta_pct": comp_delta,
        },
        "impact_ledger_by_type": [
            {
                "entry_type": r[0],
                "category": r[1],
                "amount_usd": round(float(r[2]), 2),
                "fees_usd": round(float(r[3]), 2),
                "net_usd": round(float(r[2]) - float(r[3]), 2),
                "entries_count": int(r[4]),
            }
            for r in ledger_rows
        ],
    }
