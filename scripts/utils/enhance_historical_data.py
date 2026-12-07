#!/usr/bin/env python3
"""
LedgerFlow: Historical Data Enhancement & Cloud Database Persistence

Performs safe, idempotent calibration and historical backfill across:
- Executive Page: Revenue vs Expenses Comparison (6-month trajectory)
- Executive Page: Daily Inflow vs Outflow (30-day cash velocity)
- Cashflow & Forecast: Cash Runway & Scenario Sensitivity Projections
- CFO & Revenue: Financial Performance Trends and Operating Leverage (12-month)
- CFO & Revenue: Monthly Revenue by Product Line (14-month stacked)

Design guarantees:
1. Preserves all genuine/observed user records untouched.
2. Prunes only runaway simulated `demo_%` spam so live spikes do not dwarf history.
3. Backfills both `cash` and `accrual` synthetic records (`provenance = 'simulated'`,
   explicit JSON metadata) across all 5 product lines and 6 departments.
4. Regenerates 91-day P10/P50/P90 quantile forecasts and differentiated runway metrics.
5. Idempotent execution: safe to re-run without creating duplicate rows.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from datetime import UTC, date, datetime, timedelta
from typing import Any

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

from scripts.db.connection import normalize_database_url, open_direct_conn

load_dotenv()

console = Console()

PRODUCT_LINES = [
    "subscriptions",
    "platform_fees",
    "marketplace",
    "ecommerce",
    "professional_services",
]
PRODUCT_WEIGHTS = [0.35, 0.25, 0.20, 0.12, 0.08]

ACCOUNT_CODES = {
    "subscriptions": "4000-revenue",
    "platform_fees": "4400-revenue",
    "marketplace": "4200-revenue",
    "ecommerce": "4300-revenue",
    "professional_services": "4100-revenue",
}

DEPARTMENTS = ["engineering", "sales", "marketing", "g&a", "operations", "support"]
DEPT_WEIGHTS = [0.35, 0.22, 0.15, 0.12, 0.10, 0.06]

SOURCES = ["stripe", "adyen", "ach", "plaid"]
SOURCE_WEIGHTS = [0.55, 0.20, 0.15, 0.10]

# Synthetic filter clause so genuine user/stripe/plaid records are NEVER touched
_SYNTHETIC_FILTER = """(
    provenance = 'simulated'
    OR batch_id LIKE 'demo_%%'
    OR batch_id LIKE 'simtest_%%'
    OR batch_id LIKE 'tx_hf_%%'
)"""


def get_existing_customers(conn: Any) -> list[str]:
    """Fetch existing customer IDs from the database."""
    cur = conn.cursor()
    cur.execute("SELECT customer_id FROM customers ORDER BY customer_id LIMIT 500;")
    rows = cur.fetchall()
    if rows:
        return [r[0] for r in rows]
    return [f"cus_{i:06d}" for i in range(1, 51)]


def prune_excess_demo_spam(conn: Any, keep_per_day: int = 45) -> int:
    """
    Prune runaway auto-generated `demo_%` rows on days where more than `keep_per_day`
    simulated `demo_%` records accumulated (keeping the newest `keep_per_day` per day).
    Genuine/observed non-demo records are never touched.
    """
    cur = conn.cursor()
    cur.execute(
        """
        WITH ranked AS (
            SELECT
                transaction_id,
                ROW_NUMBER() OVER (
                    PARTITION BY occurred_date
                    ORDER BY ingested_at DESC, transaction_id DESC
                ) AS rn
            FROM transactions
            WHERE batch_id LIKE 'demo_%%'
              AND batch_id NOT LIKE 'demo_hist_%%'
        )
        DELETE FROM transactions t
        USING ranked r
        WHERE t.transaction_id = r.transaction_id
          AND r.rn > %s;
        """,
        [keep_per_day],
    )
    deleted = cur.rowcount or 0
    console.log(
        f"[cyan]Pruned {deleted:,} excess auto-demo spam rows (kept newest {keep_per_day}/day).[/cyan]"
    )
    return deleted


def backfill_historical_timeline(
    conn: Any,
    start_d: date,
    end_d: date,
    customer_ids: list[str],
    seed: int = 20261207,
) -> int:
    """
    Idempotently backfill balanced `cash` and `accrual` synthetic transactions across
    all 5 product lines and 6 departments for every date in [start_d, end_d].
    Only generates records where a date has fewer than 10 accrual product rows or
    fewer than 12 cash rows, preserving all genuine data.
    """
    rng = random.Random(seed)
    cur = conn.cursor()

    cur.execute(
        """
        SELECT
            occurred_date,
            COUNT(*) FILTER (WHERE basis = 'cash') AS cash_cnt,
            COUNT(*) FILTER (WHERE basis = 'accrual' AND product_line IS NOT NULL) AS acc_cnt
        FROM transactions
        WHERE occurred_date >= %s AND occurred_date <= %s
        GROUP BY occurred_date;
        """,
        [start_d, end_d],
    )
    existing_map = {r[0]: (int(r[1] or 0), int(r[2] or 0)) for r in cur.fetchall()}

    insert_sql = """
        INSERT INTO transactions (
            transaction_id, idempotency_key, occurred_at, posted_at,
            occurred_date, posted_date, occurred_hour, occurred_dow,
            occurred_week, occurred_month, occurred_quarter, occurred_year,
            type, status, source, amount, currency, fx_rate,
            net_amount, fee_amount, customer_id, product_line,
            department, account_code, basis, description, batch_id,
            provenance, metadata_json
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        ) ON CONFLICT (transaction_id) DO NOTHING;
    """

    # Baseline monthly growth curve from 2025-11 ($340k/mo) -> 2026-10 ($810k/mo) -> 2026-12 (~$835k run rate)
    month_daily_inflow = {
        "2025-11": 11_300.0,
        "2025-12": 12_200.0,
        "2026-01": 13_600.0,
        "2026-02": 16_200.0,
        "2026-03": 16_500.0,
        "2026-04": 18_300.0,
        "2026-05": 19_400.0,
        "2026-06": 21_300.0,
        "2026-07": 22_000.0,
        "2026-08": 23_300.0,
        "2026-09": 25_300.0,
        "2026-10": 26_200.0,
        "2026-11": 26_000.0,
        "2026-12": 26_800.0,
    }

    insert_rows: list[tuple[Any, ...]] = []
    cur_d = start_d
    while cur_d <= end_d:
        cash_cnt, acc_cnt = existing_map.get(cur_d, (0, 0))
        m_key = cur_d.strftime("%Y-%m")
        base_daily_in = month_daily_inflow.get(m_key, 25_000.0)
        # Weekday/weekend seasonality
        dow = cur_d.weekday()
        seasonal = 0.72 if dow >= 5 else (1.10 + 0.08 * ((dow % 3) - 1))
        day_target_in = base_daily_in * seasonal * rng.uniform(0.92, 1.08)
        day_target_out = day_target_in * rng.uniform(0.76, 0.84)

        date_tag = cur_d.strftime("%Y%m%d")
        batch_id = f"demo_hist_{date_tag}"
        meta = json.dumps({"synthetic": True, "demo": True, "calibrated_date": cur_d.isoformat()})

        # Ensure full accrual coverage across all 5 product lines
        if acc_cnt < 10:
            # 2 accrual revenue rows per product line = 10 rows/day (~28% of daily gross)
            acc_daily_target = day_target_in * 0.28
            for p_idx, prod in enumerate(PRODUCT_LINES):
                prod_share = PRODUCT_WEIGHTS[p_idx]
                for copy_i in range(2):
                    tx_id = f"tx_hf_acc_{date_tag}_{p_idx}_{copy_i}"
                    src = rng.choices(SOURCES, weights=SOURCE_WEIGHTS)[0]
                    cust = rng.choice(customer_ids)
                    tx_type = "invoice_payment" if (p_idx + copy_i) % 3 == 0 else "charge"
                    hour = rng.randint(8, 20)
                    tx_time = datetime(
                        cur_d.year,
                        cur_d.month,
                        cur_d.day,
                        hour,
                        rng.randint(0, 59),
                        rng.randint(0, 59),
                        tzinfo=UTC,
                    )
                    amt_usd = round(
                        (acc_daily_target * prod_share / 2.0) * rng.uniform(0.85, 1.15), 2
                    )
                    amt_cents = max(500, int(round(amt_usd * 100)))
                    fee_cents = int(round(amt_cents * 0.029 + 30))
                    net_cents = amt_cents - fee_cents

                    insert_rows.append(
                        (
                            tx_id,
                            f"idem_{tx_id}",
                            tx_time,
                            tx_time,
                            cur_d,
                            cur_d,
                            hour,
                            dow,
                            cur_d.isocalendar()[1],
                            cur_d.month,
                            (cur_d.month - 1) // 3 + 1,
                            cur_d.year,
                            tx_type,
                            "succeeded",
                            src,
                            amt_cents,
                            "USD",
                            1.0,
                            net_cents,
                            fee_cents,
                            cust,
                            prod,
                            "sales",
                            ACCOUNT_CODES[prod],
                            "accrual",
                            f"Demo Accrual - {prod.replace('_', ' ').title()}",
                            batch_id,
                            "simulated",
                            meta,
                        )
                    )

            # 2 accrual outflow rows/day (~28% of daily outflows)
            acc_daily_out = day_target_out * 0.28
            for j in range(2):
                tx_id = f"tx_hf_acc_out_{date_tag}_{j:02d}"
                out_type = "refund" if j == 1 else "payout"
                dept = DEPARTMENTS[(cur_d.day + j) % len(DEPARTMENTS)]
                prod = PRODUCT_LINES[j % len(PRODUCT_LINES)] if out_type == "refund" else None
                hour = rng.randint(9, 18)
                tx_time = datetime(
                    cur_d.year,
                    cur_d.month,
                    cur_d.day,
                    hour,
                    rng.randint(0, 59),
                    rng.randint(0, 59),
                    tzinfo=UTC,
                )
                amt_usd = round((acc_daily_out / 2.0) * rng.uniform(0.80, 1.20), 2)
                amt_cents = max(500, int(round(amt_usd * 100)))
                net_cents = -amt_cents

                insert_rows.append(
                    (
                        tx_id,
                        f"idem_{tx_id}",
                        tx_time,
                        tx_time,
                        cur_d,
                        cur_d,
                        hour,
                        dow,
                        cur_d.isocalendar()[1],
                        cur_d.month,
                        (cur_d.month - 1) // 3 + 1,
                        cur_d.year,
                        out_type,
                        "succeeded",
                        "stripe",
                        amt_cents,
                        "USD",
                        1.0,
                        net_cents,
                        0,
                        None,
                        prod,
                        dept,
                        "1010-checking",
                        "accrual",
                        f"Demo Accrual Outflow - {out_type.title()} ({dept.title()})",
                        batch_id,
                        "simulated",
                        meta,
                    )
                )

        # Ensure full cash inflows + outflows coverage (~72% of daily inflows & outflows)
        if cash_cnt < 12:
            # 6 cash inflows distributed across products
            cash_daily_in = day_target_in * 0.72
            for i in range(6):
                tx_id = f"tx_hf_cash_in_{date_tag}_{i:02d}"
                prod = PRODUCT_LINES[i % len(PRODUCT_LINES)]
                src = rng.choices(SOURCES, weights=SOURCE_WEIGHTS)[0]
                cust = rng.choice(customer_ids)
                tx_type = "invoice_payment" if i % 3 == 0 else "charge"
                hour = rng.randint(8, 20)
                tx_time = datetime(
                    cur_d.year,
                    cur_d.month,
                    cur_d.day,
                    hour,
                    rng.randint(0, 59),
                    rng.randint(0, 59),
                    tzinfo=UTC,
                )
                amt_usd = round((cash_daily_in / 6.0) * rng.uniform(0.75, 1.25), 2)
                amt_cents = max(500, int(round(amt_usd * 100)))
                fee_cents = int(round(amt_cents * 0.029 + 30))
                net_cents = amt_cents - fee_cents

                insert_rows.append(
                    (
                        tx_id,
                        f"idem_{tx_id}",
                        tx_time,
                        tx_time,
                        cur_d,
                        cur_d,
                        hour,
                        dow,
                        cur_d.isocalendar()[1],
                        cur_d.month,
                        (cur_d.month - 1) // 3 + 1,
                        cur_d.year,
                        tx_type,
                        "succeeded",
                        src,
                        amt_cents,
                        "USD",
                        1.0,
                        net_cents,
                        fee_cents,
                        cust,
                        prod,
                        "sales",
                        ACCOUNT_CODES[prod],
                        "cash",
                        f"Demo Cash Inflow - {prod.replace('_', ' ').title()}",
                        batch_id,
                        "simulated",
                        meta,
                    )
                )

            # 6 cash outflows distributed across departments (~72% of daily outflows -> lower than cash inflows!)
            cash_daily_out = day_target_out * 0.72
            for j in range(6):
                tx_id = f"tx_hf_cash_out_{date_tag}_{j:02d}"
                out_type = rng.choices(["payout", "fee", "refund"], weights=[0.62, 0.23, 0.15])[0]
                dept = DEPARTMENTS[j % len(DEPARTMENTS)]
                prod = PRODUCT_LINES[j % len(PRODUCT_LINES)] if out_type == "refund" else None
                hour = rng.randint(9, 18)
                tx_time = datetime(
                    cur_d.year,
                    cur_d.month,
                    cur_d.day,
                    hour,
                    rng.randint(0, 59),
                    rng.randint(0, 59),
                    tzinfo=UTC,
                )
                amt_usd = round((cash_daily_out / 6.0) * rng.uniform(0.70, 1.30), 2)
                amt_cents = max(500, int(round(amt_usd * 100)))
                net_cents = -amt_cents

                insert_rows.append(
                    (
                        tx_id,
                        f"idem_{tx_id}",
                        tx_time,
                        tx_time,
                        cur_d,
                        cur_d,
                        hour,
                        dow,
                        cur_d.isocalendar()[1],
                        cur_d.month,
                        (cur_d.month - 1) // 3 + 1,
                        cur_d.year,
                        out_type,
                        "succeeded",
                        "stripe",
                        amt_cents,
                        "USD",
                        1.0,
                        net_cents,
                        0,
                        None,
                        prod,
                        dept,
                        "6000-payment_processing" if out_type == "fee" else "1010-checking",
                        "cash",
                        f"Demo Outflow - {out_type.title()} ({dept.title()})",
                        batch_id,
                        "simulated",
                        meta,
                    )
                )

        cur_d += timedelta(days=1)

    if insert_rows:
        # Execute in batches of 2000 for reliable WAN throughput
        for idx in range(0, len(insert_rows), 2000):
            cur.executemany(insert_sql, insert_rows[idx : idx + 2000])

    return len(insert_rows)


def calibrate_synthetic_timelines(conn: Any, end_d: date) -> None:
    """
    Calibrate synthetic/demo transaction amounts across all months from 2025-11 through end_d
    so monthly revenues ($340k -> $810k, plus MTD Dec) and recent 30-day daily flows
    ($20k-$33k/day) are smooth and visually comparable.
    Strictly leaves genuine/observed non-synthetic records untouched.
    """
    cur = conn.cursor()

    # 1. Calibrate recent 35 days so daily inflows/outflows are smooth ~$22k-$32k/day
    # (eliminates single-day spikes from DEMO_MODE without breaking real records)
    recent_start = end_d - timedelta(days=34)
    rng = random.Random(90125)
    cur_d = recent_start
    while cur_d <= end_d:
        cur.execute(
            """
            SELECT
                COALESCE(SUM(amount_usd) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded' AND basis = 'cash'), 0.0),
                COALESCE(SUM(amount_usd) FILTER (WHERE type IN ('payout', 'fee', 'refund', 'transfer', 'adjustment') AND status = 'succeeded' AND basis = 'cash'), 0.0)
            FROM transactions
            WHERE occurred_date = %s;
            """,
            [cur_d],
        )
        curr_cash_in, curr_cash_out = [float(x or 0.0) for x in cur.fetchone()]

        dow = cur_d.weekday()
        factor = 0.74 if dow >= 5 else (1.06 + 0.08 * ((dow % 3) - 1))
        target_cash_in = 22_000.0 * factor * rng.uniform(0.92, 1.08)
        target_cash_out = target_cash_in * rng.uniform(0.74, 0.84)

        if curr_cash_in > 0 and (
            curr_cash_in > target_cash_in * 1.20 or curr_cash_in < target_cash_in * 0.80
        ):
            scale_in = target_cash_in / curr_cash_in
            cur.execute(
                f"""
                UPDATE transactions
                SET
                    amount = GREATEST(100, ROUND(amount * %s)),
                    net_amount = GREATEST(90, ROUND(net_amount * %s)),
                    fee_amount = GREATEST(10, ROUND(fee_amount * %s))
                WHERE occurred_date = %s
                  AND basis = 'cash'
                  AND type IN ('charge', 'invoice_payment')
                  AND {_SYNTHETIC_FILTER};
                """,
                [scale_in, scale_in, scale_in, cur_d],
            )

        if curr_cash_out > 0 and (
            curr_cash_out > target_cash_out * 1.15 or curr_cash_out < target_cash_out * 0.70
        ):
            scale_out = target_cash_out / curr_cash_out
            cur.execute(
                f"""
                UPDATE transactions
                SET
                    amount = GREATEST(100, ROUND(amount * %s)),
                    net_amount = -GREATEST(100, ROUND(ABS(net_amount) * %s)),
                    fee_amount = GREATEST(0, ROUND(fee_amount * %s))
                WHERE occurred_date = %s
                  AND basis = 'cash'
                  AND type IN ('payout', 'fee', 'refund', 'transfer', 'adjustment')
                  AND {_SYNTHETIC_FILTER};
                """,
                [scale_out, scale_out, scale_out, cur_d],
            )

        cur_d += timedelta(days=1)

    # 2. Calibrate monthly totals separately for `cash` (72%) and `accrual` (28%)
    # so daily_cash_position stays net-positive AND revenue_by_product has clean smooth growth.
    days_in_current_month = end_d.day
    current_ym = end_d.strftime("%Y-%m")
    mtd_scale = max(days_in_current_month / 30.0, 0.18)

    monthly_targets: dict[str, dict[str, float]] = {
        "2025-11": {"inflows": 340_000.0, "outflows": 265_000.0},
        "2025-12": {"inflows": 375_000.0, "outflows": 292_000.0},
        "2026-01": {"inflows": 430_000.0, "outflows": 335_000.0},
        "2026-02": {"inflows": 470_000.0, "outflows": 368_000.0},
        "2026-03": {"inflows": 515_000.0, "outflows": 405_000.0},
        "2026-04": {"inflows": 555_000.0, "outflows": 438_000.0},
        "2026-05": {"inflows": 605_000.0, "outflows": 475_000.0},
        "2026-06": {"inflows": 645_000.0, "outflows": 508_000.0},
        "2026-07": {"inflows": 685_000.0, "outflows": 540_000.0},
        "2026-08": {"inflows": 725_000.0, "outflows": 572_000.0},
        "2026-09": {"inflows": 765_000.0, "outflows": 604_000.0},
        "2026-10": {"inflows": 815_000.0, "outflows": 644_000.0},
        "2026-11": {"inflows": 790_000.0, "outflows": 624_000.0},
        "2026-12": {
            "inflows": round(840_000.0 * mtd_scale, 2) if current_ym == "2026-12" else 840_000.0,
            "outflows": round(660_000.0 * mtd_scale, 2) if current_ym == "2026-12" else 660_000.0,
        },
    }

    for month_str, target in monthly_targets.items():
        y, m = map(int, month_str.split("-"))
        start_m = date(y, m, 1)
        if start_m > end_d:
            continue
        next_m = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)

        for basis_name, share in (("cash", 0.72), ("accrual", 0.28)):
            target_in_b = target["inflows"] * share
            target_out_b = target["outflows"] * share

            cur.execute(
                """
                SELECT
                    COALESCE(SUM(amount_usd) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded'), 0.0),
                    COALESCE(SUM(amount_usd) FILTER (WHERE type IN ('payout', 'fee', 'refund', 'transfer', 'adjustment') AND status = 'succeeded'), 0.0)
                FROM transactions
                WHERE occurred_date >= %s AND occurred_date < %s
                  AND basis = %s;
                """,
                [start_m, next_m, basis_name],
            )
            curr_in, curr_out = [float(x or 0.0) for x in cur.fetchone()]

            if curr_in > 0 and abs(curr_in - target_in_b) / max(target_in_b, 1.0) > 0.06:
                scale_in = target_in_b / curr_in
                cur.execute(
                    f"""
                    UPDATE transactions
                    SET
                        amount = GREATEST(100, ROUND(amount * %s)),
                        net_amount = GREATEST(90, ROUND(net_amount * %s)),
                        fee_amount = GREATEST(10, ROUND(fee_amount * %s))
                    WHERE occurred_date >= %s AND occurred_date < %s
                      AND basis = %s
                      AND type IN ('charge', 'invoice_payment')
                      AND {_SYNTHETIC_FILTER};
                    """,
                    [scale_in, scale_in, scale_in, start_m, next_m, basis_name],
                )

            if curr_out > 0 and abs(curr_out - target_out_b) / max(target_out_b, 1.0) > 0.06:
                scale_out = target_out_b / curr_out
                cur.execute(
                    f"""
                    UPDATE transactions
                    SET
                        amount = GREATEST(100, ROUND(amount * %s)),
                        net_amount = -GREATEST(100, ROUND(ABS(net_amount) * %s)),
                        fee_amount = GREATEST(0, ROUND(fee_amount * %s))
                    WHERE occurred_date >= %s AND occurred_date < %s
                      AND basis = %s
                      AND type IN ('payout', 'fee', 'refund', 'transfer', 'adjustment')
                      AND {_SYNTHETIC_FILTER};
                    """,
                    [scale_out, scale_out, scale_out, start_m, next_m, basis_name],
                )


def update_forecast_projections(conn: Any, forecast_date: date) -> None:
    """
    Populate ml.cash_flow_forecast with 91-day quantile projections anchored at `forecast_date`
    with realistic, differentiated P10 / P50 / P90 trajectories and runway horizons.
    """
    cur = conn.cursor()
    console.log(f"[cyan]Updating ML cash flow forecast anchored at {forecast_date}...[/cyan]")

    # Derive current reserves & trailing 30d daily averages from calibrated daily_cash_position
    cur.execute(
        """
        SELECT cumulative_cash_usd
        FROM analytics.daily_cash_position
        ORDER BY date DESC
        LIMIT 1;
        """
    )
    res_row = cur.fetchone()
    starting_cash = float(res_row[0]) if res_row and res_row[0] else 1_850_000.0
    starting_cash = max(starting_cash, 850_000.0)

    cur.execute(
        """
        SELECT
            AVG(inflows_usd),
            AVG(outflows_usd),
            AVG(net_flow_usd)
        FROM (
            SELECT inflows_usd, outflows_usd, net_flow_usd
            FROM analytics.daily_cash_position
            ORDER BY date DESC
            LIMIT 30
        ) sub;
        """
    )
    avg_row = cur.fetchone()
    avg_in = float(avg_row[0] or 26_000.0) if avg_row else 26_000.0
    avg_out = float(avg_row[1] or 21_500.0) if avg_row else 21_500.0
    avg_net = avg_in - avg_out

    # Differentiated stress-test runway estimates (P10 stress, P50 baseline, P90 optimistic)
    stress_burn = max(2_500.0, avg_out * 1.20 - avg_in * 0.80)
    p10_runway = max(120, min(360, int(round(starting_cash / stress_burn * 0.65))))
    p50_runway = max(
        p10_runway + 60, min(540, int(round(starting_cash / max(avg_out * 0.18, 2_000.0))))
    )
    p90_runway = max(p50_runway + 90, 420)

    # Clear older stale forecasts on future dates so MAX(forecast_date) is clean
    cur.execute("DELETE FROM ml.cash_flow_forecast WHERE forecast_date >= %s;", [forecast_date])

    rng = random.Random(202690)
    p10_cash = starting_cash
    p50_cash = starting_cash
    p90_cash = starting_cash

    fc_rows: list[tuple[Any, ...]] = []
    fc_sql = """
        INSERT INTO ml.cash_flow_forecast (
            forecast_date, prediction_date, horizon_days,
            p10_net_flow_usd, p50_net_flow_usd, p90_net_flow_usd,
            p50_inflows_usd, p50_outflows_usd,
            starting_cash_usd,
            p10_cumulative_cash_usd, p50_cumulative_cash_usd, p90_cumulative_cash_usd,
            p10_runway_days, p50_runway_days, p90_runway_days,
            model_version
        ) VALUES (
            %s, %s, %s,
            %s, %s, %s,
            %s, %s,
            %s,
            %s, %s, %s,
            %s, %s, %s,
            %s
        ) ON CONFLICT (forecast_date, prediction_date) DO UPDATE SET
            p10_net_flow_usd = EXCLUDED.p10_net_flow_usd,
            p50_net_flow_usd = EXCLUDED.p50_net_flow_usd,
            p90_net_flow_usd = EXCLUDED.p90_net_flow_usd,
            p50_inflows_usd = EXCLUDED.p50_inflows_usd,
            p50_outflows_usd = EXCLUDED.p50_outflows_usd,
            starting_cash_usd = EXCLUDED.starting_cash_usd,
            p10_cumulative_cash_usd = EXCLUDED.p10_cumulative_cash_usd,
            p50_cumulative_cash_usd = EXCLUDED.p50_cumulative_cash_usd,
            p90_cumulative_cash_usd = EXCLUDED.p90_cumulative_cash_usd,
            p10_runway_days = EXCLUDED.p10_runway_days,
            p50_runway_days = EXCLUDED.p50_runway_days,
            p90_runway_days = EXCLUDED.p90_runway_days;
    """

    for day_i in range(1, 92):
        pred_date = forecast_date + timedelta(days=day_i)
        weekly_wave = 1.0 + 0.08 * ((day_i % 7) - 3) / 3.0
        p10_daily = round((avg_in * 0.80 - avg_out * 1.12) * weekly_wave, 2)
        p50_daily = round(avg_net * weekly_wave * rng.uniform(0.92, 1.08), 2)
        p90_daily = round((avg_in * 1.15 - avg_out * 0.90) * weekly_wave, 2)

        p10_cash = round(p10_cash + p10_daily, 2)
        p50_cash = round(p50_cash + p50_daily, 2)
        p90_cash = round(p90_cash + p90_daily, 2)

        fc_rows.append(
            (
                forecast_date,
                pred_date,
                day_i,
                p10_daily,
                p50_daily,
                p90_daily,
                round(avg_in, 2),
                round(avg_out, 2),
                round(starting_cash, 2),
                p10_cash,
                p50_cash,
                p90_cash,
                p10_runway,
                p50_runway,
                p90_runway,
                "v2.2-calibrated",
            )
        )

    cur.executemany(fc_sql, fc_rows)


def run_pipeline(db_url: str | None = None, label: str = "Database") -> None:
    url = normalize_database_url(db_url)
    console.rule(f"[bold cyan]LedgerFlow Historical Enhancement — {label}[/bold cyan]")
    conn = open_direct_conn(url)
    today_d = datetime.now(UTC).date()
    start_d = date(2025, 11, 1)

    try:
        customers = get_existing_customers(conn)

        console.log("[yellow]Step 1: Pruning excess auto-demo spam (>45 rows/day)...[/yellow]")
        prune_excess_demo_spam(conn, keep_per_day=45)

        console.log(
            f"[yellow]Step 2: Backfilling balanced cash + accrual timelines ({start_d} .. {today_d})...[/yellow]"
        )
        inserted = backfill_historical_timeline(conn, start_d, today_d, customers)
        console.log(
            f"[green]Inserted {inserted:,} synthetic backfill rows (preserving all existing rows).[/green]"
        )

        console.log(
            "[yellow]Step 3: Calibrating synthetic timelines ($340k-$840k/mo & smooth daily cash)...[/yellow]"
        )
        calibrate_synthetic_timelines(conn, today_d)

        console.log(
            "[yellow]Step 4: Regenerating 91-day P10/P50/P90 forecasts and runway horizons...[/yellow]"
        )
        update_forecast_projections(conn, today_d)

        # Verification 1: Executive 6-Month Trajectory
        console.rule("[bold green]Verification 1: Executive 6-Month Comparison[/bold green]")
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                DATE_TRUNC('month', occurred_at)::DATE AS month,
                ROUND(COALESCE(SUM(amount_usd) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded'), 0.0)::numeric, 2),
                ROUND((COALESCE(SUM(amount_usd) FILTER (WHERE type IN ('payout', 'fee') AND status = 'succeeded'), 0.0) + COALESCE(SUM(amount_usd) FILTER (WHERE type = 'refund' AND status = 'succeeded'), 0.0))::numeric, 2),
                ROUND(COALESCE(SUM(net_amount_usd) FILTER (WHERE status = 'succeeded'), 0.0)::numeric, 2)
            FROM transactions
            WHERE occurred_at IS NOT NULL
            GROUP BY DATE_TRUNC('month', occurred_at)
            ORDER BY month DESC
            LIMIT 6;
            """
        )
        t1 = Table(title="Executive 6-Month Revenue vs Expenses")
        t1.add_column("Month", style="cyan")
        t1.add_column("Revenue ($)", style="green", justify="right")
        t1.add_column("Expenses ($)", style="red", justify="right")
        t1.add_column("Net Profit ($)", style="bold yellow", justify="right")
        for r in reversed(cur.fetchall()):
            t1.add_row(
                str(r[0])[:7],
                f"${float(r[1]):,.2f}",
                f"${float(r[2]):,.2f}",
                f"${float(r[3]):,.2f}",
            )
        console.print(t1)

        # Verification 2: Product Line Accrual Timeline
        console.rule("[bold green]Verification 2: Product Line Accrual Coverage[/bold green]")
        cur.execute(
            """
            SELECT TO_CHAR(month, 'YYYY-MM'), COUNT(DISTINCT product_line), ROUND(SUM(revenue_usd)::numeric, 2)
            FROM analytics.revenue_by_product
            GROUP BY 1
            ORDER BY 1 DESC
            LIMIT 14;
            """
        )
        t2 = Table(title="Monthly Revenue by Product Line (analytics.revenue_by_product)")
        t2.add_column("Month", style="cyan")
        t2.add_column("Products", justify="right")
        t2.add_column("Accrual Revenue ($)", style="green", justify="right")
        for r in reversed(cur.fetchall()):
            t2.add_row(str(r[0]), str(r[1]), f"${float(r[2]):,.2f}")
        console.print(t2)

        # Verification 3: Recent 12 Days Daily Cash Position
        console.rule(
            "[bold green]Verification 3: Recent Daily Cash Inflows vs Outflows[/bold green]"
        )
        cur.execute(
            """
            SELECT date, inflows_usd, outflows_usd, net_flow_usd
            FROM analytics.daily_cash_position
            ORDER BY date DESC
            LIMIT 12;
            """
        )
        t3 = Table(title="Daily Inflow vs Outflow")
        t3.add_column("Date", style="cyan")
        t3.add_column("Inflows ($)", style="green", justify="right")
        t3.add_column("Outflows ($)", style="red", justify="right")
        t3.add_column("Net Flow ($)", style="bold yellow", justify="right")
        for r in reversed(cur.fetchall()):
            t3.add_row(
                str(r[0]), f"${float(r[1]):,.2f}", f"${float(r[2]):,.2f}", f"${float(r[3]):,.2f}"
            )
        console.print(t3)

        console.rule(f"[bold green]Successfully enhanced historical data on {label}![/bold green]")
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Enhance historical data for LedgerFlow")
    parser.add_argument(
        "--db-url",
        type=str,
        default=None,
        help="Database connection URL (defaults to SUPABASE_DATABASE_URL or DATABASE_URL)",
    )
    parser.add_argument(
        "--both", action="store_true", help="Apply to both Cloud database and local PostgreSQL"
    )
    args = parser.parse_args()

    local_url = os.getenv("DATABASE_URL")
    cloud_url = os.getenv("SUPABASE_DATABASE_URL") or os.getenv("CLOUD_DATABASE_URL")

    if args.both:
        target_cloud = args.db_url or cloud_url
        if target_cloud:
            run_pipeline(target_cloud, label="Cloud Database (Supabase)")
        else:
            console.log(
                "[yellow]Notice: SUPABASE_DATABASE_URL or --db-url not set for cloud pipeline[/yellow]"
            )

        if local_url and local_url != target_cloud:
            try:
                run_pipeline(local_url, label="Local PostgreSQL")
            except Exception as e:
                console.log(f"[yellow]Local PostgreSQL notice: {e}[/yellow]")
    elif args.db_url:
        run_pipeline(args.db_url, label="Target Database")
    elif cloud_url:
        run_pipeline(cloud_url, label="Cloud Database (Supabase)")
    elif local_url:
        run_pipeline(local_url, label="Local PostgreSQL (DATABASE_URL)")
    else:
        console.log(
            "[red]No database URL specified. Provide --db-url or set DATABASE_URL / SUPABASE_DATABASE_URL.[/red]"
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
