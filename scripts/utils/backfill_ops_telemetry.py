#!/usr/bin/env python3
"""
LedgerFlow: Backfill Operations Telemetry

Builds attempt-level latency, SLO targets, simulated recovery outcomes, and
initial impact-ledger entries from the existing transaction ledger.

Usage:
    python -m scripts.utils.backfill_ops_telemetry
    python -m scripts.utils.backfill_ops_telemetry --force
"""

from __future__ import annotations

import argparse
import math
import random
from datetime import UTC, datetime, timedelta

import polars as pl
from rich.console import Console

from scripts.db.connection import (
    copy_upsert_dataframe,
    normalize_database_url,
    open_direct_conn,
    read_polars,
)

console = Console()

# Median authorization latency (ms) and lognormal sigma per rail.
RAIL_LATENCY = {
    "stripe": (165.0, 0.35),
    "adyen": (185.0, 0.38),
    "plaid": (420.0, 0.45),
    "ach": (850.0, 0.50),
    "wire": (1800.0, 0.55),
    "manual_journal": (70.0, 0.25),
}
DEFAULT_LATENCY = (250.0, 0.40)

RETRY_FEE_RATE = 0.029
RETRY_FEE_FIXED = 0.30
ROUTING_TARGET_BPS = 80.0
ROUTING_MIN_ELIGIBLE_USD = 1000.0
DISPUTE_AUTO_COVERAGE = 0.60
DISPUTE_WIN_RATE = 0.55


def _latency_ms(rail: str, success: bool, rng: random.Random) -> int:
    median, sigma = RAIL_LATENCY.get(rail, DEFAULT_LATENCY)
    value = median * math.exp(rng.gauss(0.0, sigma))
    if not success:
        value *= 1.25
    return max(20, int(round(value)))


def _clear_ops_tables(conn) -> None:
    for table in (
        "ops.payment_attempts",
        "ops.retry_outcomes",
        "ops.impact_ledger",
        "ml.ops_anomalies",
    ):
        conn.execute(f"DELETE FROM {table}")


def backfill_attempts(conn, *, force: bool, seed: int) -> int:
    existing = conn.execute("SELECT COUNT(*) FROM ops.payment_attempts").fetchone()[0]
    if existing and not force:
        console.log(f"[dim]payment_attempts already has {existing:,} rows — skipping[/dim]")
        return int(existing)

    if force:
        conn.execute("DELETE FROM ops.payment_attempts")

    txns = read_polars(
        conn,
        """
        SELECT transaction_id, source, status, decline_code, occurred_at
        FROM transactions
        WHERE type IN ('charge', 'invoice_payment')
        ORDER BY occurred_at
        """,
    )
    if txns.is_empty():
        console.log("[yellow]No charge transactions found — nothing to backfill[/yellow]")
        return 0

    rng = random.Random(seed)
    rows = []
    for row in txns.iter_rows(named=True):
        rail = row["source"] or "stripe"
        success = row["status"] == "succeeded"
        attempted_at = row["occurred_at"]
        latency = _latency_ms(rail, success, rng)
        rows.append(
            {
                "attempt_id": f"att_{row['transaction_id']}",
                "transaction_id": row["transaction_id"],
                "rail": rail,
                "stage": "authorize",
                "attempt_no": 1,
                "latency_ms": latency,
                "success": success,
                "error_code": row["decline_code"],
                "attempted_at": attempted_at,
            }
        )
        # Ingest-stage telemetry for asynchronous rails.
        if rail in ("stripe", "plaid") and isinstance(attempted_at, datetime):
            rows.append(
                {
                    "attempt_id": f"wh_{row['transaction_id']}",
                    "transaction_id": row["transaction_id"],
                    "rail": rail,
                    "stage": "webhook",
                    "attempt_no": 1,
                    "latency_ms": max(25, int(rng.gauss(220, 90))),
                    "success": True,
                    "error_code": None,
                    "attempted_at": attempted_at + timedelta(seconds=1),
                }
            )

    df = pl.DataFrame(rows)
    copy_upsert_dataframe(
        conn,
        "ops.payment_attempts",
        df,
        conflict_cols=["attempt_id"],
        do_nothing=True,
    )
    console.log(f"[green][OK][/green] Inserted {len(rows):,} payment attempts")
    return len(rows)


def backfill_retry_outcomes(conn, *, force: bool, seed: int) -> int:
    existing = conn.execute("SELECT COUNT(*) FROM ops.retry_outcomes").fetchone()[0]
    if existing and not force:
        console.log(f"[dim]retry_outcomes already has {existing:,} rows — skipping[/dim]")
        return int(existing)

    if force:
        conn.execute("DELETE FROM ops.retry_outcomes")

    preds = read_polars(
        conn,
        """
        SELECT transaction_id, amount_usd, retry_success_probability,
               recommended_action, model_version, scored_at
        FROM ml.decline_predictions
        """,
    )
    if preds.is_empty():
        console.log(
            "[yellow]No decline predictions found — run scripts.ml.train_retry first[/yellow]"
        )
        return 0

    rng = random.Random(seed + 7)
    rows = []
    for row in preds.iter_rows(named=True):
        action = row["recommended_action"] or "do_not_retry"
        prob = float(row["retry_success_probability"] or 0.0)
        amount = float(row["amount_usd"] or 0.0)
        if action == "do_not_retry":
            outcome = "suppressed"
            recovered = 0.0
        else:
            recovered_attempt = rng.random() < prob
            outcome = "recovered" if recovered_attempt else "failed"
            recovered = amount if recovered_attempt else 0.0
        rows.append(
            {
                "outcome_id": f"ro_{row['transaction_id']}",
                "transaction_id": row["transaction_id"],
                "rail": None,
                "attempted_at": row["scored_at"] or datetime.now(UTC),
                "attempt_no": 1,
                "outcome": outcome,
                "recovered_usd": round(recovered, 2),
                "model_version": row["model_version"],
            }
        )

    df = pl.DataFrame(rows)
    copy_upsert_dataframe(
        conn,
        "ops.retry_outcomes",
        df,
        conflict_cols=["outcome_id"],
        do_nothing=True,
    )
    console.log(f"[green][OK][/green] Inserted {len(rows):,} simulated retry outcomes")
    return len(rows)


def backfill_impact_ledger(conn, *, force: bool) -> int:
    if force:
        conn.execute("DELETE FROM ops.impact_ledger")

    row = conn.execute("""
        SELECT MIN(occurred_date), MAX(occurred_date), COUNT(*)
        FROM transactions
        WHERE type IN ('charge', 'invoice_payment')
    """).fetchone()
    period_start, period_end, count = row[0], row[1], int(row[2] or 0)
    if not period_start or not period_end:
        return 0

    period_days = max(1, (period_end - period_start).days + 1)
    annual_factor = 365.0 / period_days

    card = conn.execute("""
        SELECT COALESCE(SUM(amount_usd), 0), COALESCE(SUM(fee_amount_usd), 0)
        FROM transactions
        WHERE type IN ('charge', 'invoice_payment')
          AND source IN ('stripe', 'adyen')
          AND status = 'succeeded'
    """).fetchone()
    card_volume = float(card[0] or 0.0)
    card_fees = float(card[1] or 0.0)
    card_bps = (card_fees / card_volume * 10000.0) if card_volume else 0.0

    eligible = conn.execute(
        """
        SELECT COALESCE(SUM(amount_usd), 0)
        FROM transactions
        WHERE type IN ('charge', 'invoice_payment')
          AND source IN ('stripe', 'adyen')
          AND status = 'succeeded'
          AND (is_recurring OR amount_usd >= %s)
        """,
        [ROUTING_MIN_ELIGIBLE_USD],
    ).fetchone()[0]
    eligible_volume = float(eligible or 0.0)
    routing_annual = (
        eligible_volume * max(0.0, card_bps - ROUTING_TARGET_BPS) / 10000.0 * annual_factor
    )

    recovery = conn.execute("""
        SELECT COALESCE(SUM(expected_recovery_usd), 0), COUNT(*)
        FROM ml.decline_predictions
        WHERE recommended_action IS DISTINCT FROM 'do_not_retry'
    """).fetchone()
    gross_recovery = float(recovery[0] or 0.0)
    recovery_rows = int(recovery[1] or 0)
    retry_fees = recovery_rows * RETRY_FEE_FIXED + gross_recovery * RETRY_FEE_RATE
    net_recovery = max(0.0, gross_recovery - retry_fees)

    disputes = conn.execute("""
        SELECT COALESCE(SUM(amount_usd), 0)
        FROM analytics.disputes
        WHERE dispute_status LIKE 'warning%'
    """).fetchone()[0]
    dispute_protected = float(disputes or 0.0) * DISPUTE_AUTO_COVERAGE * DISPUTE_WIN_RATE

    entries = [
        ("routing", "Eligible card volume routed to lower-cost ACH", routing_annual, "annualized"),
        ("recovery", "Net expected recovery from ML retry queue", net_recovery, "queue"),
        (
            "dispute",
            "Protected active dispute exposure (auto-representment)",
            dispute_protected,
            "queue",
        ),
    ]
    for category, description, amount, basis in entries:
        conn.execute(
            """
            INSERT INTO ops.impact_ledger
                (entry_id, category, description, amount_usd, basis, period_start, period_end)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (entry_id) DO UPDATE SET
                description = EXCLUDED.description,
                amount_usd = EXCLUDED.amount_usd,
                basis = EXCLUDED.basis,
                period_start = EXCLUDED.period_start,
                period_end = EXCLUDED.period_end,
                recorded_at = NOW()
            """,
            [
                f"il_{category}_{period_end.isoformat()}",
                category,
                description,
                round(amount, 2),
                basis,
                period_start,
                period_end,
            ],
        )

    console.log(
        f"[green][OK][/green] Impact ledger: routing ${routing_annual:,.0f}/yr, "
        f"recovery ${net_recovery:,.0f}, disputes ${dispute_protected:,.0f}"
    )
    console.log(
        f"[dim]Period {period_start} → {period_end} ({period_days}d, {count:,} charges)[/dim]"
    )
    return len(entries)


def backfill(db_url: str | None = None, *, force: bool = False, seed: int = 42) -> None:
    url = normalize_database_url(db_url)
    conn = open_direct_conn(url)
    try:
        if force:
            _clear_ops_tables(conn)
        backfill_attempts(conn, force=force, seed=seed)
        backfill_retry_outcomes(conn, force=force, seed=seed)
        backfill_impact_ledger(conn, force=force)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill LedgerFlow operations telemetry")
    parser.add_argument("--db-url", "--db", dest="db_url", default=None)
    parser.add_argument("--force", action="store_true", help="Rebuild ops telemetry tables")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    console.rule("[bold blue]LedgerFlow Ops Telemetry Backfill[/bold blue]")
    backfill(args.db_url, force=args.force, seed=args.seed)
    console.rule("[bold green]Ops telemetry backfill complete![/bold green]")


if __name__ == "__main__":
    main()
