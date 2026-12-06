#!/usr/bin/env python3
"""
LedgerFlow: Synthetic Transaction Data Generator

Generates realistic financial transaction data for development and testing.
Produces 50k+ rows covering charges, refunds, payouts, fees, disputes, and more.

Usage:
    python scripts/generate_synthetic.py --rows 50000 --output data/ledgerflow.duckdb
"""

import argparse
import random
import shutil
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import polars as pl
from faker import Faker
from rich.console import Console

# Ensure project root is in sys.path
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

fake = Faker()
console = Console()

# =============================================================================
# CONFIGURATION
# =============================================================================

SOURCES = ["stripe", "adyen", "ach", "wire", "plaid", "manual_journal"]
TYPES = ["charge", "refund", "payout", "fee", "transfer", "invoice_payment", "adjustment"]
STATUSES = ["succeeded", "failed", "pending", "disputed", "canceled"]
CURRENCIES = ["USD", "EUR", "GBP", "CAD", "AUD", "JPY"]
DECLINE_CODES = [
    "insufficient_funds",
    "card_declined",
    "expired_card",
    "incorrect_cvc",
    "processing_error",
    "call_issuer",
    "pickup_card",
    "restricted_card",
    "lost_card",
    "stolen_card",
    "suspected_fraud",
    "velocity_exceeded",
    "do_not_honor",
    "generic_decline",
    "authentication_required",
]
CARD_BRANDS = ["Visa", "Mastercard", "American Express", "Discover", "JCB"]
CARD_FUNDING = ["credit", "debit", "prepaid"]
PRODUCT_LINES = [
    "subscriptions",
    "professional_services",
    "marketplace",
    "ecommerce",
    "platform_fees",
]
DEPARTMENTS = ["engineering", "sales", "marketing", "g&a", "operations", "support"]
ACCOUNT_CODES = {
    "subscriptions": "4000-revenue",
    "professional_services": "4100-revenue",
    "marketplace": "4200-revenue",
    "ecommerce": "4300-revenue",
    "platform_fees": "4400-revenue",
    "refund": "4900-contra_revenue",
    "fee": "6000-payment_processing",
    "payout": "1010-checking",
}
RISK_LEVELS = ["normal", "elevated", "highest"]
DISPUTE_STATUSES = ["warning_needs_response", "warning_under_review", "won", "lost"]
BASIS_TYPES = ["cash", "accrual"]

# Customer pool
N_CUSTOMERS = 2000
N_MERCHANT_ACCOUNTS = 5

# =============================================================================
# HELPERS
# =============================================================================


def random_date(start: datetime, end: datetime) -> datetime:
    """Random datetime between start and end."""
    return start + timedelta(seconds=random.randint(0, int((end - start).total_seconds())))


def weighted_choice(choices: dict) -> str:
    """Choose from dict of {item: weight}."""
    items, weights = zip(*choices.items(), strict=False)
    return random.choices(items, weights=weights, k=1)[0]


def generate_customers(n: int) -> pl.DataFrame:
    """Generate customer dimension table."""
    return pl.DataFrame(
        {
            "customer_id": [f"cus_{i:06d}" for i in range(1, n + 1)],
            "customer_email": [fake.email() for _ in range(n)],
            "customer_name": [fake.company() for _ in range(n)],
            "created_at": [
                fake.date_time_between(start_date="-2y", end_date="-30d") for _ in range(n)
            ],
            "country": [fake.country_code() for _ in range(n)],
            "plan": np.random.choice(
                ["free", "starter", "pro", "enterprise"], n, p=[0.4, 0.3, 0.2, 0.1]
            ),
        }
    )


def generate_merchant_accounts(n: int) -> pl.DataFrame:
    """Generate merchant account dimension."""
    return pl.DataFrame(
        {
            "merchant_account_id": [f"acct_{i:03d}" for i in range(1, n + 1)],
            "account_name": [f"{fake.company()} Account" for _ in range(n)],
            "currency": np.random.choice(CURRENCIES, n, p=[0.6, 0.15, 0.1, 0.05, 0.05, 0.05]),
            "country": [fake.country_code() for _ in range(n)],
        }
    )


# =============================================================================
# MAIN GENERATION
# =============================================================================


def generate_transactions(
    n_rows: int,
    start_date: datetime,
    end_date: datetime,
    customers: pl.DataFrame,
    merchants: pl.DataFrame,
) -> pl.DataFrame:
    """Generate the main transaction fact table."""

    console.log(f"Generating {n_rows:,} transactions from {start_date.date()} to {end_date.date()}")

    # Pre-generate arrays for speed
    transaction_ids = [f"txn_{i:08d}" for i in range(1, n_rows + 1)]
    idempotency_keys = [f"idem_{uuid.uuid4()}" for _ in range(n_rows)]

    # Type distribution: charges, refunds, payouts, fees, transfers
    type_weights = {
        "charge": 0.60,
        "refund": 0.07,
        "payout": 0.10,
        "fee": 0.12,
        "transfer": 0.04,
        "invoice_payment": 0.05,
        "adjustment": 0.02,
    }
    types = np.random.choice(list(type_weights.keys()), n_rows, p=list(type_weights.values()))

    total_span_sec = max(1.0, (end_date - start_date).total_seconds())
    total_span_days = total_span_sec / 86400.0

    occurred_ats = []
    for t in types:
        if t == "invoice_payment":
            # Calibrated AR aging distribution:
            # ~50% Current (0-30d), ~25% 31-60d, ~15% 61-90d, ~10% 90+d
            bucket = np.random.choice(
                ["current", "days_31_60", "days_61_90", "days_90_plus"],
                p=[0.50, 0.25, 0.15, 0.10],
            )
            if bucket == "current":
                days_back = random.uniform(0.0, min(30.0, total_span_days))
            elif bucket == "days_31_60":
                days_back = random.uniform(min(30.0, total_span_days), min(60.0, total_span_days))
            elif bucket == "days_61_90":
                days_back = random.uniform(min(60.0, total_span_days), min(90.0, total_span_days))
            else:
                days_back = random.uniform(min(90.0, total_span_days), total_span_days)
            oa = end_date - timedelta(days=days_back)
        else:
            # Steady linear business volume growth: p(u) ~ 1 + k * u, u in [0, 1]
            # Exact inverted CDF spans full [0, 1] up to end_date with smooth MoM growth
            k = 0.35
            r = random.random()
            u = (-1.0 + (1.0 + k * (2.0 + k) * r) ** 0.5) / k
            oa = start_date + timedelta(seconds=u * total_span_sec)
        occurred_ats.append(oa)

    # Posted date is 0-2 days after occurred (mostly same-day / next-day), clamped to end_date
    settlement_lags = np.random.choice([0, 1, 2], n_rows, p=[0.75, 0.20, 0.05])
    posted_ats = [
        min(end_date, oa + timedelta(days=int(lag), hours=random.randint(0, 12)))
        for oa, lag in zip(occurred_ats, settlement_lags, strict=False)
    ]

    # Status depends on type
    statuses = []
    for t in types:
        if t in ("payout", "transfer") or t == "fee":
            statuses.append("succeeded")
        elif t == "refund":
            statuses.append(np.random.choice(["succeeded", "failed"], p=[0.97, 0.03]))
        else:  # charge, invoice_payment
            statuses.append(
                np.random.choice(
                    ["succeeded", "failed", "pending", "disputed"], p=[0.92, 0.05, 0.02, 0.01]
                )
            )

    sources = np.random.choice(SOURCES, n_rows, p=[0.5, 0.1, 0.1, 0.05, 0.15, 0.1])

    # Amounts: log-normal distribution for charges
    amounts = []
    currencies = []
    fx_rates = []
    for i in range(n_rows):
        cur = np.random.choice(CURRENCIES, p=[0.65, 0.15, 0.1, 0.03, 0.03, 0.04])
        currencies.append(cur)
        fx_rates.append(
            {"USD": 1.0, "EUR": 1.0870, "GBP": 1.2658, "CAD": 0.73, "AUD": 0.65, "JPY": 0.0067}[cur]
        )

        t = types[i]
        if t == "charge":
            # Log-normal: median ~$50, long tail to $5000+
            amt_cents = int(np.random.lognormal(mean=10.5, sigma=1.2))
            amt_cents = min(max(amt_cents, 50), 500000)  # $0.50 to $5000
        elif t == "refund":
            amt_cents = int(np.random.lognormal(mean=9.5, sigma=1.0))
            amt_cents = min(max(amt_cents, 50), 100000)
        elif t == "payout":
            # Operating outflows: vendor payouts, cloud hosting, payroll, merchant sweeps
            amt_cents = int(np.random.lognormal(mean=10.8, sigma=1.2))
            amt_cents = min(max(amt_cents, 1000), 800000)  # $10 to $8000
        elif t == "fee":
            amt_cents = int(np.random.uniform(30, 4000))
        elif t == "transfer":
            amt_cents = int(np.random.lognormal(mean=10.5, sigma=1.1))
            amt_cents = min(max(amt_cents, 1000), 500000)
        else:
            amt_cents = int(np.random.lognormal(mean=10, sigma=1.0))
            amt_cents = min(max(amt_cents, 100), 100000)
        amounts.append(amt_cents)

    # Net amount: positive for inflows, negative for outflows (payouts, refunds, fees)
    net_amounts = []
    fee_amounts = []
    for i in range(n_rows):
        t = types[i]
        amt = amounts[i]
        if t == "charge" and statuses[i] == "succeeded":
            # Fee: 2.9% + 30c for Stripe-like
            fee = int(amt * 0.029 + 30)
            fee = min(fee, amt)  # Can't exceed amount
            fee_amounts.append(fee)
            net_amounts.append(amt - fee)
        elif t == "refund":
            fee_amounts.append(0)
            net_amounts.append(-amt)  # Cash outflow back to customer
        elif t == "payout":
            fee = int(np.random.choice([0, 25, 100, 250]))  # Wire/ACH disbursement fee
            fee_amounts.append(fee)
            net_amounts.append(-amt)  # Cash outflow
        elif t == "fee":
            fee_amounts.append(amt)
            net_amounts.append(-amt)  # Processing fee cash outflow
        elif t == "transfer":
            fee_amounts.append(0)
            # 60% of transfers are outgoing sweeps / tax reserves (outflows)
            is_outflow = random.random() < 0.6
            net_amounts.append(-amt if is_outflow else amt)
        elif t == "adjustment":
            fee_amounts.append(0)
            is_debit = random.random() < 0.5
            net_amounts.append(-amt if is_debit else amt)
        else:
            fee_amounts.append(0)
            net_amounts.append(amt)

    # Entities
    customer_ids = np.random.choice(customers["customer_id"].to_list(), n_rows)
    merchant_account_ids = np.random.choice(merchants["merchant_account_id"].to_list(), n_rows)

    # Attribution
    product_lines = np.random.choice(PRODUCT_LINES, n_rows, p=[0.4, 0.15, 0.15, 0.15, 0.15])
    departments = np.random.choice(DEPARTMENTS, n_rows, p=[0.25, 0.2, 0.15, 0.15, 0.15, 0.1])
    account_codes = [ACCOUNT_CODES.get(pl, "9999-unknown") for pl in product_lines]
    cc_pool = [f"CC-{fake.bothify('??-###')}" for _ in range(50)]
    cost_centers = list(np.random.choice(cc_pool, n_rows))

    # Basis: payouts and fees are primarily cash movements
    basis = []
    for i in range(n_rows):
        t = types[i]
        if t in ("payout", "fee"):
            basis.append("cash" if random.random() < 0.85 else "accrual")
        else:
            basis.append("cash" if random.random() < 0.70 else "accrual")

    # Risk & decline
    decline_codes = []
    risk_levels = []
    dispute_ids = []
    dispute_statuses = []
    for i in range(n_rows):
        if statuses[i] == "failed" and types[i] in ("charge", "invoice_payment"):
            decline_codes.append(np.random.choice(DECLINE_CODES))
            risk_levels.append(np.random.choice(RISK_LEVELS, p=[0.6, 0.3, 0.1]))
        else:
            decline_codes.append(None)
            risk_levels.append("normal")

        if statuses[i] == "disputed":
            dispute_ids.append(f"dp_{uuid.uuid4().hex[:12]}")
            dispute_statuses.append(np.random.choice(DISPUTE_STATUSES))
        else:
            dispute_ids.append(None)
            dispute_statuses.append(None)

    # Descriptions (pre-generated pools for fast vectorized synthesis)
    bs_pool = [fake.bs() for _ in range(100)]
    company_pool = [fake.company() for _ in range(50)]
    name_pool = [fake.name() for _ in range(50)]
    sentence_pool = [fake.sentence() for _ in range(50)]
    descriptions = []
    for i in range(n_rows):
        t = types[i]
        if t == "charge":
            descriptions.append(
                f"{product_lines[i].replace('_', ' ').title()} - {random.choice(bs_pool)}"
            )
        elif t == "refund":
            descriptions.append(f"Refund for {product_lines[i].replace('_', ' ')}")
        elif t == "payout":
            descriptions.append(
                random.choice(
                    [
                        f"Vendor Payout - {random.choice(company_pool)}",
                        "Cloud Infrastructure - AWS / GCP",
                        f"Merchant Settlement - acct_{random.randint(100, 999)}",
                        f"Contractor Disbursement - {random.choice(name_pool)}",
                        f"Payout to bank account ending in {random.randint(1000, 9999)}",
                        "SaaS Software Subscription & Tooling",
                        "Office Facilities & Operating Expense",
                    ]
                )
            )
        elif t == "fee":
            descriptions.append(f"Payment processing fee - {product_lines[i]}")
        elif t == "transfer":
            descriptions.append(f"Treasury bank sweep - acct_{random.randint(100, 999)}")
        else:
            descriptions.append(random.choice(sentence_pool))

    # Metadata JSON
    card_brands = np.random.choice(CARD_BRANDS, n_rows)
    card_fundings = np.random.choice(["credit", "debit", "prepaid"], n_rows, p=[0.7, 0.25, 0.05])
    metadata_json = [
        f'{{"source_internal_id": "{uuid.uuid4()}", "card_brand": "{card_brands[i]}", "card_funding": "{card_fundings[i]}"}}'
        for i in range(n_rows)
    ]

    # Ingestion metadata
    ingested_at = [datetime.now(UTC) for _ in range(n_rows)]
    batch_ids = [f"batch_{uuid.uuid4().hex[:8]}" for _ in range(n_rows)]

    # Build DataFrame
    df = pl.DataFrame(
        {
            "transaction_id": transaction_ids,
            "idempotency_key": idempotency_keys,
            "occurred_at": occurred_ats,
            "posted_at": posted_ats,
            "type": types,
            "status": statuses,
            "source": sources,
            "amount": amounts,
            "currency": currencies,
            "fx_rate": fx_rates,
            "fx_rate_source": [
                {
                    "USD": "base_usd",
                    "EUR": "ecb_reference",
                    "GBP": "boe_reference",
                    "CAD": "boc_reference",
                    "AUD": "rba_reference",
                    "JPY": "boj_reference",
                }[c]
                for c in currencies
            ],
            "fx_rate_date": [oa.date() for oa in occurred_ats],
            "net_amount": net_amounts,
            "fee_amount": fee_amounts,
            "customer_id": customer_ids,
            "merchant_account_id": merchant_account_ids,
            "product_line": product_lines,
            "department": departments,
            "account_code": account_codes,
            "cost_center": cost_centers,
            "basis": basis,
            "decline_code": decline_codes,
            "risk_level": risk_levels,
            "dispute_id": dispute_ids,
            "dispute_status": dispute_statuses,
            "description": descriptions,
            "metadata_json": metadata_json,
            "provenance": ["simulated"] * n_rows,
            "ingested_at": ingested_at,
            "batch_id": batch_ids,
        }
    )

    # Add derived columns
    df = df.with_columns(
        [
            pl.col("occurred_at").dt.date().alias("occurred_date"),
            pl.col("posted_at").dt.date().alias("posted_date"),
            pl.col("occurred_at").dt.hour().alias("occurred_hour"),
            pl.col("occurred_at").dt.weekday().alias("occurred_dow"),
            pl.col("occurred_at").dt.week().alias("occurred_week"),
            pl.col("occurred_at").dt.month().alias("occurred_month"),
            pl.col("occurred_at").dt.quarter().alias("occurred_quarter"),
            pl.col("occurred_at").dt.year().alias("occurred_year"),
            (pl.col("amount") * pl.col("fx_rate") / 100.0).alias("amount_usd"),
            (pl.col("net_amount") * pl.col("fx_rate") / 100.0).alias("net_amount_usd"),
            (pl.col("fee_amount") * pl.col("fx_rate") / 100.0).alias("fee_amount_usd"),
            # Recurring detection heuristic
            pl.when(
                (pl.col("type") == "charge")
                & (pl.col("status") == "succeeded")
                & (pl.col("product_line").is_in(["subscriptions"]))
                & (pl.col("description").str.contains("(?i)recur|subscription|monthly"))
            )
            .then(True)
            .otherwise(False)
            .alias("is_recurring"),
        ]
    )

    return df


def write_to_postgres(
    transactions: pl.DataFrame,
    customers: pl.DataFrame,
    merchants: pl.DataFrame,
    db_url: str | None = None,
    *,
    parquet_dir: Path | None = Path("data/transactions"),
    reset: bool = True,
) -> None:
    """
    Initialize PostgreSQL schema and bulk-load generated transactions, customers, and merchants.
    Also optionally writes partitioned Parquet files for analytical backup.
    """
    if parquet_dir is not None:
        parquet_dir.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(parquet_dir, ignore_errors=True)
        transactions.write_parquet(
            parquet_dir,
            partition_by=["occurred_year", "occurred_month"],
            compression="zstd",
        )

    from scripts.db.connection import (
        copy_upsert_dataframe,
        normalize_database_url,
        open_direct_conn,
    )
    from scripts.db.init_db import SCHEMA_SQL
    from scripts.ingestion.common import _INSERT_COLS

    url = normalize_database_url(db_url)
    conn = open_direct_conn(url)
    try:
        conn.execute(SCHEMA_SQL)

        if reset:
            conn.execute("TRUNCATE TABLE transactions, customers, merchants RESTART IDENTITY")

        copy_upsert_dataframe(conn, "customers", customers, conflict_cols=["customer_id"])
        copy_upsert_dataframe(conn, "merchants", merchants, conflict_cols=["merchant_account_id"])

        tx_insert = transactions.select(_INSERT_COLS).sort("occurred_at")
        copy_upsert_dataframe(
            conn,
            "transactions",
            tx_insert,
            conflict_cols=["transaction_id"],
            do_nothing=True,
        )

        count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        console.log(f"[green][OK][/green] Written {count:,} transactions to PostgreSQL")
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Generate synthetic LedgerFlow data")
    parser.add_argument(
        "--rows", type=int, default=50000, help="Number of transactions to generate"
    )
    parser.add_argument("--days", type=int, default=365, help="Days of history to generate")
    parser.add_argument(
        "--db-url",
        dest="db_url",
        default=None,
        help="PostgreSQL connection URL (defaults to DATABASE_URL env var)",
    )
    parser.add_argument(
        "--parquet-dir",
        type=Path,
        default=Path("data/transactions"),
        help="Optional Parquet export directory",
    )
    parser.add_argument("--seed", type=int, default=42, help="Random seed for reproducibility")
    args = parser.parse_args()

    random.seed(args.seed)
    np.random.seed(args.seed)
    Faker.seed(args.seed)

    end_date = datetime.now(UTC).replace(hour=23, minute=59, second=59, microsecond=0)
    # Align to 1st of starting month to ensure a complete baseline month (prevents +438% MoM growth spike)
    base_start = end_date - timedelta(days=args.days)
    start_date = base_start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    console.rule("[bold blue]LedgerFlow Synthetic Data Generator[/bold blue]")

    console.log("Generating customer dimension...")
    customers = generate_customers(N_CUSTOMERS)

    console.log("Generating merchant accounts...")
    merchants = generate_merchant_accounts(N_MERCHANT_ACCOUNTS)

    transactions = generate_transactions(args.rows, start_date, end_date, customers, merchants)

    write_to_postgres(
        transactions,
        customers,
        merchants,
        db_url=args.db_url,
        parquet_dir=args.parquet_dir,
    )

    console.rule("[bold green]Done![/bold green]")
    console.log("Database:     PostgreSQL")
    console.log(f"Transactions: {len(transactions):,}")
    console.log(f"Customers:    {len(customers):,}")
    console.log(f"Merchants:    {len(merchants):,}")


if __name__ == "__main__":
    main()
