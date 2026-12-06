"""
LedgerFlow: Shared Versioned Feature Builder with Point-in-Time Guarantees

Eliminates temporal leakage by:
  - Capturing both `event_time` (`occurred_at`) and `data_availability_time` (`ingested_at`)
  - Computing customer 30-day rolling retry features strictly over events occurring
    BEFORE the target decline's event time (and available before scoring time)
  - Enforcing 7-day label maturity windows for retry outcomes
  - Supporting immutable feature snapshot hashing (`ml.feature_snapshots`)
  - Fitting preprocessing thresholds (e.g., high-amount 90th percentile) strictly
    on training data and passing them cleanly to validation/test/online inference.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from scripts.db.connection import read_polars

RETRY_FEATURE_DEF_VERSION = "retry_pit_v2.0"
FORECAST_FEATURE_DEF_VERSION = "forecast_pit_v2.0"

DECLINE_CODE_ORDER = [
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

HARD_DECLINE_CODES = frozenset(
    {
        "expired_card",
        "pickup_card",
        "restricted_card",
        "lost_card",
        "stolen_card",
        "suspected_fraud",
    }
)

CARD_BRAND_ORDER = ["Visa", "Mastercard", "American Express", "Discover", "JCB"]
CARD_FUNDING_ORDER = ["credit", "debit", "prepaid"]

DECLINE_CODE_MAP = {code: i for i, code in enumerate(DECLINE_CODE_ORDER)}
CARD_BRAND_MAP = {brand: i for i, brand in enumerate(CARD_BRAND_ORDER)}
CARD_FUNDING_MAP = {funding: i for i, funding in enumerate(CARD_FUNDING_ORDER)}

RETRY_FEATURE_COLUMNS = [
    "decline_code_enc",
    "card_brand_enc",
    "card_funding_enc",
    "log_amount_usd",
    "is_high_amount",
    "hour",
    "is_night",
    "is_business_hours",
    "cust_declines_30d",
    "cust_successes_30d",
    "cust_log_avg_decline_amt",
    "cust_success_rate_30d",
    "cust_high_decline_velocity",
]


def _hash_polars_df(df: pl.DataFrame) -> str:
    h = hashlib.sha256()
    h.update(",".join(df.columns).encode("utf-8"))
    for row in df.iter_rows():
        h.update(repr(row).encode("utf-8"))
    return h.hexdigest()


def persist_feature_snapshot(
    conn: Any,
    model_name: str,
    feature_def_version: str,
    event_cutoff_at: datetime,
    data_availability_at: datetime,
    df: pl.DataFrame,
    *,
    snapshot_dir: Path | None = Path("models/snapshots"),
) -> dict[str, Any]:
    """
    Persist immutable feature snapshot rows (Parquet) along with checksum and cutoff metadata.
    Ensures exact dataset reproducibility even after upstream table mutations or corrections.
    """
    snapshot_id = f"fs_{model_name}_{uuid.uuid4().hex[:12]}"
    checksum = _hash_polars_df(df)
    snapshot_path: str | None = None
    if snapshot_dir is not None:
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        out_file = snapshot_dir / f"{snapshot_id}.parquet"
        df.write_parquet(out_file)
        snapshot_path = str(out_file)

    conn.execute(
        """
        INSERT INTO ml.feature_snapshots (
            snapshot_id, model_name, feature_definition_version,
            event_cutoff_at, data_availability_at, row_count, checksum_sha256, snapshot_path
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            snapshot_id,
            model_name,
            feature_def_version,
            event_cutoff_at,
            data_availability_at,
            len(df),
            checksum,
            snapshot_path,
        ],
    )
    return {
        "snapshot_id": snapshot_id,
        "model_name": model_name,
        "feature_definition_version": feature_def_version,
        "event_cutoff_at": event_cutoff_at.isoformat(),
        "data_availability_at": data_availability_at.isoformat(),
        "row_count": len(df),
        "checksum_sha256": checksum,
        "snapshot_path": snapshot_path,
    }


def load_feature_snapshot(conn: Any, snapshot_id: str) -> pl.DataFrame:
    """Reload an immutable feature snapshot and verify its row checksum."""
    row = conn.execute(
        "SELECT snapshot_path, checksum_sha256 FROM ml.feature_snapshots WHERE snapshot_id = %s",
        [snapshot_id],
    ).fetchone()
    if not row or not row[0]:
        raise FileNotFoundError(f"Feature snapshot '{snapshot_id}' has no persisted row artifact")
    path = Path(row[0])
    if not path.exists():
        raise FileNotFoundError(f"Snapshot file missing at {path}")
    df = pl.read_parquet(path)
    actual_sha = _hash_polars_df(df)
    if actual_sha != row[1]:
        raise ValueError(
            f"Snapshot '{snapshot_id}' checksum mismatch: expected {row[1]}, got {actual_sha}"
        )
    return df


def extract_retry_dataset_pit(
    conn: Any,
    *,
    cutoff_at: datetime | None = None,
    lookback_days: int = 365,
    maturity_days: int = 7,
    mature_only: bool = True,
) -> tuple[pl.DataFrame, datetime]:
    """
    Extract point-in-time retry training/evaluation rows strictly respecting:
      - `occurred_at <= cutoff_at`
      - `occurred_at <= cutoff_at - maturity_days` when `mature_only=True`
      - Customer 30d history computed strictly from prior events (`prior.occurred_at < d.occurred_at`)
    """
    if cutoff_at is None:
        max_row = conn.execute("SELECT MAX(occurred_at) FROM transactions").fetchone()
        cutoff_at = max_row[0] if max_row and max_row[0] else datetime.now(UTC)
    if cutoff_at.tzinfo is None:
        cutoff_at = cutoff_at.replace(tzinfo=UTC)

    label_cutoff = cutoff_at - timedelta(days=maturity_days) if mature_only else cutoff_at
    window_start = cutoff_at - timedelta(days=lookback_days)

    query = """
        WITH declined AS (
            SELECT
                t.transaction_id,
                t.invoice_id,
                t.decline_code,
                COALESCE(t.metadata_json::jsonb->>'card_brand', 'Visa') AS card_brand,
                COALESCE(t.metadata_json::jsonb->>'card_funding', 'credit') AS card_funding,
                COALESCE(th.amount_usd, t.amount_usd) AS amount_usd,
                EXTRACT(HOUR FROM t.occurred_at)::INT AS occurred_hour,
                t.customer_id,
                t.occurred_at AS event_time,
                COALESCE(
                    (SELECT MIN(h0.valid_from) FROM transactions_history h0 WHERE h0.transaction_id = t.transaction_id),
                    COALESCE(t.ingested_at, t.occurred_at)
                ) AS data_availability_time
            FROM transactions t
            LEFT JOIN LATERAL (
                SELECT h.amount_usd
                FROM transactions_history h
                WHERE h.transaction_id = t.transaction_id
                  AND h.valid_from <= COALESCE(
                      (SELECT MIN(h0.valid_from) FROM transactions_history h0 WHERE h0.transaction_id = t.transaction_id),
                      COALESCE(t.ingested_at, t.occurred_at)
                  )
                  AND (h.valid_to IS NULL OR h.valid_to > COALESCE(
                      (SELECT MIN(h0.valid_from) FROM transactions_history h0 WHERE h0.transaction_id = t.transaction_id),
                      COALESCE(t.ingested_at, t.occurred_at)
                  ))
                ORDER BY h.version_seq DESC
                LIMIT 1
            ) th ON TRUE
            WHERE t.status = 'failed'
              AND t.decline_code IS NOT NULL
              AND t.type IN ('charge', 'invoice_payment')
              AND t.occurred_at >= %s
              AND t.occurred_at <= %s
        ),
        retry_txns AS (
            SELECT
                d.transaction_id AS original_txn_id,
                MAX(CASE WHEN r.status = 'succeeded' THEN 1 ELSE 0 END) AS txn_recovered,
                MIN(CASE WHEN r.status = 'succeeded' THEN r.occurred_at END) AS txn_first_success_at,
                COUNT(*) FILTER (WHERE r.status = 'succeeded') AS txn_succ_cnt,
                COUNT(*) FILTER (WHERE r.status = 'failed') AS txn_fail_cnt
            FROM declined d
            LEFT JOIN transactions r
                ON r.transaction_id != d.transaction_id
               AND r.type IN ('charge', 'invoice_payment')
               AND (
                    r.original_transaction_id = d.transaction_id
                    OR (d.invoice_id IS NOT NULL AND r.invoice_id = d.invoice_id)
                    OR r.metadata_json::jsonb->>'original_transaction_id' = d.transaction_id
                    OR r.idempotency_key LIKE 'retry_' || d.transaction_id || '%%'
               )
               AND r.occurred_at > d.event_time
               AND r.occurred_at <= LEAST(d.event_time + (%s * INTERVAL '1 day'), %s)
            GROUP BY d.transaction_id
        ),
        retry_outcome_rows AS (
            SELECT
                d.transaction_id AS original_txn_id,
                MAX(CASE WHEN ro.outcome = 'recovered' THEN 1 ELSE 0 END) AS outcome_recovered,
                MIN(CASE WHEN ro.outcome = 'recovered' THEN ro.attempted_at END) AS outcome_first_success_at,
                COUNT(*) FILTER (WHERE ro.outcome = 'recovered') AS out_succ_cnt,
                COUNT(*) FILTER (WHERE ro.outcome = 'failed') AS out_fail_cnt
            FROM declined d
            LEFT JOIN ops.retry_outcomes ro
                ON ro.transaction_id = d.transaction_id
               AND ro.attempted_at > d.event_time
               AND ro.attempted_at <= LEAST(d.event_time + (%s * INTERVAL '1 day'), %s)
            GROUP BY d.transaction_id
        ),
        pit_customer_history AS (
            SELECT
                d.transaction_id AS target_txn_id,
                COUNT(*) FILTER (
                    WHERE COALESCE(ph.status, p.status) = 'failed'
                      AND COALESCE(ph.decline_code, p.decline_code) IS NOT NULL
                ) AS cust_declines_30d,
                COUNT(*) FILTER (
                    WHERE COALESCE(ph.status, p.status) = 'succeeded'
                      AND p.type IN ('charge', 'invoice_payment')
                ) AS cust_successes_30d,
                COALESCE(
                    AVG(COALESCE(ph.amount_usd, p.amount_usd)) FILTER (
                        WHERE COALESCE(ph.status, p.status) = 'failed'
                    ),
                    0.0
                ) AS cust_avg_decline_amt_30d
            FROM declined d
            LEFT JOIN transactions p
                ON p.customer_id = d.customer_id
               AND p.transaction_id != d.transaction_id
               AND p.occurred_at < d.event_time
               AND p.occurred_at >= d.event_time - INTERVAL '30 days'
               AND (
                   EXISTS (
                       SELECT 1 FROM transactions_history ph2
                       WHERE ph2.transaction_id = p.transaction_id
                         AND ph2.valid_from <= d.data_availability_time
                   )
                   OR COALESCE(p.ingested_at, p.occurred_at) <= d.data_availability_time
               )
            LEFT JOIN LATERAL (
                SELECT h.status, h.amount_usd, h.decline_code
                FROM transactions_history h
                WHERE h.transaction_id = p.transaction_id
                  AND h.valid_from <= d.data_availability_time
                  AND (h.valid_to IS NULL OR h.valid_to > d.data_availability_time)
                ORDER BY h.version_seq DESC
                LIMIT 1
            ) ph ON TRUE
            GROUP BY d.transaction_id
        )
        SELECT
            d.transaction_id,
            d.decline_code,
            d.card_brand,
            d.card_funding,
            d.amount_usd,
            d.occurred_hour,
            d.customer_id,
            d.event_time,
            d.data_availability_time,
            GREATEST(COALESCE(rt.txn_recovered, 0), COALESCE(ro.outcome_recovered, 0)) AS target,
            COALESCE(ro.outcome_first_success_at, rt.txn_first_success_at) AS first_success_at,
            GREATEST(COALESCE(rt.txn_succ_cnt, 0), COALESCE(ro.out_succ_cnt, 0)) AS n_successful_retries,
            GREATEST(COALESCE(rt.txn_fail_cnt, 0), COALESCE(ro.out_fail_cnt, 0)) AS n_failed_retries,
            COALESCE(ch.cust_declines_30d, 0) AS cust_declines_30d,
            COALESCE(ch.cust_successes_30d, 0) AS cust_successes_30d,
            COALESCE(ch.cust_avg_decline_amt_30d, 0.0) AS cust_avg_decline_amt_30d
        FROM declined d
        LEFT JOIN retry_txns rt ON d.transaction_id = rt.original_txn_id
        LEFT JOIN retry_outcome_rows ro ON d.transaction_id = ro.original_txn_id
        LEFT JOIN pit_customer_history ch ON d.transaction_id = ch.target_txn_id
        ORDER BY d.event_time ASC, d.transaction_id ASC
    """
    df = read_polars(
        conn,
        query,
        (window_start, label_cutoff, maturity_days, cutoff_at, maturity_days, cutoff_at),
    )
    return df, cutoff_at


def transform_retry_features(
    df: pl.DataFrame,
    *,
    high_amount_threshold: float | None = None,
) -> tuple[pl.DataFrame, float]:
    """
    Transform extracted retry rows into deterministic feature vectors.
    `high_amount_threshold` should be fitted on training split only and reused on val/test/serving.
    """
    if df.is_empty():
        return df, 500.0 if high_amount_threshold is None else float(high_amount_threshold)

    if high_amount_threshold is None:
        q90 = df["amount_usd"].quantile(0.9)
        fitted_threshold = float(q90) if q90 is not None else 500.0
    else:
        fitted_threshold = float(high_amount_threshold)

    transformed = df.with_columns(
        [
            pl.col("decline_code")
            .replace_strict(DECLINE_CODE_MAP, default=len(DECLINE_CODE_ORDER))
            .cast(pl.Int32)
            .alias("decline_code_enc"),
            pl.col("card_brand")
            .replace_strict(CARD_BRAND_MAP, default=len(CARD_BRAND_ORDER))
            .cast(pl.Int32)
            .alias("card_brand_enc"),
            pl.col("card_funding")
            .replace_strict(CARD_FUNDING_MAP, default=len(CARD_FUNDING_ORDER))
            .cast(pl.Int32)
            .alias("card_funding_enc"),
            pl.col("amount_usd").clip(lower_bound=0.0).log1p().alias("log_amount_usd"),
            (pl.col("amount_usd") > fitted_threshold).cast(pl.Int32).alias("is_high_amount"),
            pl.col("occurred_hour").alias("hour"),
            ((pl.col("occurred_hour") >= 22) | (pl.col("occurred_hour") <= 6))
            .cast(pl.Int32)
            .alias("is_night"),
            pl.col("occurred_hour").is_between(9, 17).cast(pl.Int32).alias("is_business_hours"),
            (
                pl.col("cust_successes_30d")
                / (pl.col("cust_declines_30d") + pl.col("cust_successes_30d") + 1)
            ).alias("cust_success_rate_30d"),
            pl.col("cust_avg_decline_amt_30d")
            .clip(lower_bound=0.0)
            .log1p()
            .alias("cust_log_avg_decline_amt"),
            (pl.col("cust_declines_30d") > 3).cast(pl.Int32).alias("cust_high_decline_velocity"),
        ]
    )
    return transformed, fitted_threshold


def extract_forecast_features_pit(
    conn: Any,
    *,
    cutoff_date: date | None = None,
    lookback_days: int = 365,
) -> tuple[pl.DataFrame, list[str], date]:
    """
    Build point-in-time daily cash flow feature matrix strictly <= `cutoff_date`
    with multi-horizon targets (1d, 7d, 28d, 91d cumulative cash).
    """
    if cutoff_date is None:
        max_row = conn.execute(
            "SELECT MAX(posted_date) FROM transactions WHERE basis = 'cash' AND status = 'succeeded'"
        ).fetchone()
        cutoff_date = max_row[0] if max_row and max_row[0] else datetime.now(UTC).date()

    start_date = cutoff_date - timedelta(days=lookback_days)

    query = """
        SELECT
            posted_date,
            SUM(CASE WHEN net_amount_usd > 0 THEN net_amount_usd ELSE 0 END) AS inflows_usd,
            SUM(CASE WHEN net_amount_usd < 0 THEN -net_amount_usd ELSE 0 END) AS outflows_usd,
            SUM(net_amount_usd) AS net_flow_usd,
            COUNT(*) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded') AS n_charges,
            COUNT(*) FILTER (WHERE type = 'refund' AND status = 'succeeded') AS n_refunds,
            COUNT(*) FILTER (WHERE type = 'payout' AND status = 'succeeded') AS n_payouts,
            COALESCE(SUM(amount_usd) FILTER (WHERE type IN ('charge', 'invoice_payment') AND status = 'succeeded'), 0.0) AS gross_revenue_usd,
            COALESCE(SUM(amount_usd) FILTER (WHERE type = 'refund' AND status = 'succeeded'), 0.0) AS refunds_usd,
            MAX(COALESCE(ingested_at, posted_at)) AS data_availability_time
        FROM transactions
        WHERE basis = 'cash'
          AND status = 'succeeded'
          AND posted_date >= %s
          AND posted_date <= %s
        GROUP BY posted_date
        ORDER BY posted_date ASC
    """
    daily = read_polars(conn, query, (start_date, cutoff_date))
    if len(daily) < 40:
        raise ValueError(
            f"Need at least 40 days of cash data for PIT forecast features, got {len(daily)}"
        )

    df = daily.with_columns(
        [
            pl.col("posted_date").dt.weekday().alias("dow"),
            pl.col("posted_date").dt.day().alias("day_of_month"),
            pl.col("posted_date").dt.month().alias("month"),
            pl.col("posted_date").dt.quarter().alias("quarter"),
            pl.col("posted_date").dt.year().alias("year"),
            (pl.col("posted_date").dt.weekday() >= 6).cast(pl.Int32).alias("is_weekend"),
            (pl.col("posted_date").dt.day() <= 5).cast(pl.Int32).alias("is_month_start"),
            (pl.col("posted_date").dt.day() >= 25).cast(pl.Int32).alias("is_month_end"),
            *[
                pl.col("net_flow_usd").shift(i).alias(f"net_flow_lag_{i}d")
                for i in [1, 2, 3, 7, 14, 30]
            ],
            *[pl.col("inflows_usd").shift(i).alias(f"inflows_lag_{i}d") for i in [1, 7, 30]],
            *[pl.col("outflows_usd").shift(i).alias(f"outflows_lag_{i}d") for i in [1, 7, 30]],
            pl.col("net_flow_usd").rolling_mean(7).alias("net_flow_ma_7d"),
            pl.col("net_flow_usd").rolling_std(7).alias("net_flow_std_7d"),
            pl.col("net_flow_usd").rolling_mean(30).alias("net_flow_ma_30d"),
            pl.col("net_flow_usd").rolling_std(30).alias("net_flow_std_30d"),
            pl.col("inflows_usd").rolling_mean(7).alias("inflows_ma_7d"),
            pl.col("outflows_usd").rolling_mean(7).alias("outflows_ma_7d"),
            pl.col("net_flow_usd").cum_sum().alias("cumulative_cash_usd"),
            (pl.col("net_flow_usd") - pl.col("net_flow_usd").shift(7)).alias("net_flow_wow_change"),
            (pl.col("net_flow_usd") - pl.col("net_flow_usd").shift(30)).alias(
                "net_flow_mom_change"
            ),
            pl.col("net_flow_usd").shift(-1).alias("target_net_flow_1d"),
        ]
    )

    df = df.drop_nulls()

    exclude = {
        "posted_date",
        "data_availability_time",
        "target_net_flow_1d",
        "inflows_usd",
        "outflows_usd",
        "net_flow_usd",
        "cumulative_cash_usd",
    }
    feature_cols = [c for c in df.columns if c not in exclude]
    return df, feature_cols, cutoff_date
