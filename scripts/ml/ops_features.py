"""
LedgerFlow: Operational Telemetry Feature Builder for Anomaly Detection (Phase 3 / Conditional DL)

Extracts versioned time-bucketed operational series from `ops.payment_attempts`
grouped by `(rail, stage)` at configurable bucket sizes (`5m`, `15m`, `60m`),
computes missingness indicators, low-volume uncertainty flags, training-only
z-score normalization, and sliding sequence windows for both baseline detectors
and the conditional PyTorch LSTM autoencoder challenger.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import polars as pl

from scripts.db.connection import read_polars

OPS_FEATURE_DEF_VERSION = "ops_seq_v1.0"

OPS_FEATURE_COLUMNS = [
    "attempt_count",
    "failure_rate",
    "timeout_rate",
    "latency_p50_ms",
    "latency_p95_ms",
    "retry_frequency",
    "is_missing_bucket",
    "is_low_volume",
]


@dataclass
class NormalizationStats:
    """Training-split-fitted feature scaling parameters."""

    feature_columns: list[str]
    means: list[float]
    stds: list[float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_columns": self.feature_columns,
            "means": self.means,
            "stds": self.stds,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NormalizationStats:
        return cls(
            feature_columns=list(data["feature_columns"]),
            means=[float(x) for x in data["means"]],
            stds=[float(x) for x in data["stds"]],
        )


def audit_anomaly_feasibility(
    conn: Any,
    *,
    bucket_minutes_list: tuple[int, ...] = (5, 15, 60),
    min_non_empty_buckets_per_rail: int = 50,
    min_density_ratio: float = 0.25,
) -> dict[str, Any]:
    """
    Feasibility gate for Section 6 (Conditional DL Experiment):
    Audits time coverage, per-rail/stage event density, missing intervals,
    and checks whether 5m/15m/60m bucket sizes support sequence modeling.
    """
    summary_rows = conn.execute(
        """
        SELECT rail,
               stage,
               COUNT(*) AS attempts,
               MIN(attempted_at) AS min_at,
               MAX(attempted_at) AS max_at,
               COUNT(*) FILTER (WHERE NOT success) AS failures
        FROM ops.payment_attempts
        GROUP BY rail, stage
        ORDER BY attempts DESC
        """
    ).fetchall()

    if not summary_rows:
        return {
            "feasible_for_dl": False,
            "reason": "ops.payment_attempts has 0 rows",
            "recommended_bucket_minutes": None,
            "series": [],
        }

    series_reports: list[dict[str, Any]] = []
    bucket_summaries: dict[int, dict[str, Any]] = {}

    for bmin in bucket_minutes_list:
        eligible_series = 0
        total_non_empty = 0
        densities: list[float] = []
        for rail, stage, attempts, min_at, max_at, failures in summary_rows:
            span_hours = max(1.0, (max_at - min_at).total_seconds() / 3600.0)
            total_possible_buckets = max(1, int((span_hours * 60.0) / bmin))
            non_empty = conn.execute(
                """
                SELECT COUNT(DISTINCT DATE_TRUNC('minute', attempted_at) -
                       ((EXTRACT(MINUTE FROM attempted_at)::INT %% %s) * INTERVAL '1 minute'))
                FROM ops.payment_attempts
                WHERE rail = %s AND stage = %s
                """,
                [bmin, rail, stage],
            ).fetchone()[0]
            non_empty_cnt = int(non_empty or 0)
            density = non_empty_cnt / total_possible_buckets
            densities.append(density)
            total_non_empty += non_empty_cnt
            if non_empty_cnt >= min_non_empty_buckets_per_rail and density >= min_density_ratio:
                eligible_series += 1

            if bmin == 15:
                series_reports.append(
                    {
                        "rail": rail,
                        "stage": stage,
                        "attempts": int(attempts),
                        "failures": int(failures),
                        "span_days": round(span_hours / 24.0, 1),
                        "non_empty_15m_buckets": non_empty_cnt,
                        "density_15m": round(density, 4),
                    }
                )

        bucket_summaries[bmin] = {
            "bucket_minutes": bmin,
            "eligible_series_count": eligible_series,
            "total_series": len(summary_rows),
            "mean_density": round(float(np.mean(densities)), 4) if densities else 0.0,
            "total_non_empty_buckets": total_non_empty,
        }

    # Recommend finest bucket size that passes eligibility on >= 2 series, else fallback
    recommended: int | None = None
    for bmin in sorted(bucket_minutes_list):
        if bucket_summaries[bmin]["eligible_series_count"] >= 2:
            recommended = bmin
            break

    feasible = recommended is not None
    reason = (
        f"Passed density gate at {recommended}-minute buckets "
        f"({bucket_summaries[recommended]['eligible_series_count']} eligible rail/stage series)"
        if feasible and recommended is not None
        else "Insufficient continuous per-rail density at 5m/15m/60m buckets; telemetry too sparse for sequence DL"
    )

    return {
        "feasible_for_dl": feasible,
        "recommended_bucket_minutes": recommended,
        "reason": reason,
        "bucket_audits": bucket_summaries,
        "series_15m": series_reports,
    }


def extract_ops_bucket_series(
    conn: Any,
    *,
    bucket_minutes: int = 15,
    cutoff_at: datetime | None = None,
    lookback_days: int = 90,
    min_volume_threshold: int = 5,
    rail_filter: str | None = None,
    stage_filter: str | None = None,
    require_gateway_latency: bool = False,
) -> pl.DataFrame:
    """
    Extract time-bucketed features per `(rail, stage)` with contiguous zero-filled
    missingness indicators and low-volume uncertainty flags.
    """
    if cutoff_at is None:
        max_row = conn.execute("SELECT MAX(attempted_at) FROM ops.payment_attempts").fetchone()
        cutoff_at = max_row[0] if max_row and max_row[0] else datetime.now(UTC)
    if cutoff_at.tzinfo is None:
        cutoff_at = cutoff_at.replace(tzinfo=UTC)

    start_at = cutoff_at - timedelta(days=lookback_days)

    clauses = ["attempted_at >= %s", "attempted_at <= %s"]
    params: list[Any] = [start_at, cutoff_at]
    if rail_filter:
        clauses.append("rail = %s")
        params.append(rail_filter)
    if stage_filter:
        clauses.append("stage = %s")
        params.append(stage_filter)

    if require_gateway_latency:
        clauses.append("""transaction_id IN (
            SELECT transaction_id FROM transactions
            WHERE provenance = 'simulated'
               OR metadata_json::jsonb->>'gateway_latency_ms' IS NOT NULL
        )""")
    where_sql = " AND ".join(clauses)
    query = f"""
        SELECT
            rail,
            stage,
            DATE_TRUNC('hour', attempted_at) +
                (FLOOR(EXTRACT(MINUTE FROM attempted_at) / %s) * (%s * INTERVAL '1 minute')) AS bucket_ts,
            COUNT(*) AS attempt_count,
            COALESCE(COUNT(*) FILTER (WHERE NOT success) * 1.0 / NULLIF(COUNT(*), 0), 0.0) AS failure_rate,
            COALESCE(COUNT(*) FILTER (WHERE error_code IN ('processing_error', 'timeout', 'gateway_timeout')) * 1.0 / NULLIF(COUNT(*), 0), 0.0) AS timeout_rate,
            COALESCE(PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY latency_ms), 0.0) AS latency_p50_ms,
            COALESCE(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms), 0.0) AS latency_p95_ms,
            COALESCE(COUNT(*) FILTER (WHERE attempt_no > 1) * 1.0 / NULLIF(COUNT(*), 0), 0.0) AS retry_frequency
        FROM ops.payment_attempts
        WHERE {where_sql}
        GROUP BY rail, stage, bucket_ts
        ORDER BY rail, stage, bucket_ts ASC
    """
    raw = read_polars(conn, query, [bucket_minutes, bucket_minutes, *params])
    if raw.is_empty():
        return pl.DataFrame(
            schema={
                "rail": pl.String,
                "stage": pl.String,
                "bucket_ts": pl.Datetime("us", "UTC"),
                **dict.fromkeys(OPS_FEATURE_COLUMNS, pl.Float64),
            }
        )
    raw = raw.with_columns(pl.col("bucket_ts").dt.convert_time_zone("UTC"))

    # Reindex each (rail, stage) onto a regular grid to preserve missingness indicators
    step = timedelta(minutes=bucket_minutes)
    out_frames: list[pl.DataFrame] = []
    for (rail, stage), grp in raw.group_by(["rail", "stage"], maintain_order=True):
        min_ts_val = grp["bucket_ts"].min()
        max_ts_val = grp["bucket_ts"].max()
        if not isinstance(min_ts_val, datetime) or not isinstance(max_ts_val, datetime):
            continue
        # Cap synthetic grid span if huge gap (> lookback_days) -> keep active window up to max_ts
        if (max_ts_val - min_ts_val).days > lookback_days:
            min_ts_val = max_ts_val - timedelta(days=lookback_days)
        grid = pl.datetime_range(min_ts_val, max_ts_val, interval=step, eager=True, time_zone="UTC")
        grid_df = pl.DataFrame({"bucket_ts": grid}).with_columns(
            [
                pl.lit(str(rail)).alias("rail"),
                pl.lit(str(stage)).alias("stage"),
            ]
        )
        merged = grid_df.join(grp, on=["rail", "stage", "bucket_ts"], how="left")
        merged = merged.with_columns(
            [
                pl.col("attempt_count").is_null().cast(pl.Float64).alias("is_missing_bucket"),
                (pl.col("attempt_count").fill_null(0) < min_volume_threshold)
                .cast(pl.Float64)
                .alias("is_low_volume"),
                pl.col("attempt_count").fill_null(0).cast(pl.Float64),
                pl.col("failure_rate").fill_null(0.0).cast(pl.Float64),
                pl.col("timeout_rate").fill_null(0.0).cast(pl.Float64),
                pl.col("latency_p50_ms").fill_null(0.0).cast(pl.Float64),
                pl.col("latency_p95_ms").fill_null(0.0).cast(pl.Float64),
                pl.col("retry_frequency").fill_null(0.0).cast(pl.Float64),
            ]
        )
        out_frames.append(merged.select(["rail", "stage", "bucket_ts", *OPS_FEATURE_COLUMNS]))

    return pl.concat(out_frames) if out_frames else raw


def fit_normalization(X_train: np.ndarray) -> NormalizationStats:
    """Fit z-score normalization statistics strictly on training data."""
    means = np.mean(X_train, axis=0)
    stds = np.std(X_train, axis=0)
    stds = np.where(stds < 1e-6, 1.0, stds)
    return NormalizationStats(
        feature_columns=list(OPS_FEATURE_COLUMNS),
        means=[float(m) for m in means],
        stds=[float(s) for s in stds],
    )


def apply_normalization(X: np.ndarray, stats: NormalizationStats) -> np.ndarray:
    """Normalize feature array using training-fitted statistics."""
    means = np.asarray(stats.means, dtype=np.float32)
    stds = np.asarray(stats.stds, dtype=np.float32)
    return ((X.astype(np.float32) - means) / stds).astype(np.float32)


def build_sliding_windows(
    df: pl.DataFrame,
    *,
    seq_len: int = 8,
) -> tuple[np.ndarray, list[dict[str, Any]]]:
    """
    Build sliding sequence windows `(N, seq_len, F)` grouped by `(rail, stage)`.
    Returns `(windows_array, window_metadata_list)` where each metadata entry points
    to the window's final bucket timestamp and `(rail, stage)`.
    """
    windows: list[np.ndarray] = []
    meta: list[dict[str, Any]] = []
    for (rail, stage), grp in df.sort("bucket_ts").group_by(["rail", "stage"], maintain_order=True):
        arr = grp.select(OPS_FEATURE_COLUMNS).to_numpy().astype(np.float32)
        ts_list = grp["bucket_ts"].to_list()
        if len(arr) < seq_len:
            continue
        for end_idx in range(seq_len - 1, len(arr)):
            start_idx = end_idx - seq_len + 1
            windows.append(arr[start_idx : end_idx + 1])
            meta.append(
                {
                    "rail": str(rail),
                    "stage": str(stage),
                    "bucket_ts": ts_list[end_idx],
                    "attempt_count": float(arr[end_idx, 0]),
                    "is_low_volume": bool(arr[end_idx, 7] > 0.5),
                }
            )
    if not windows:
        return np.zeros((0, seq_len, len(OPS_FEATURE_COLUMNS)), dtype=np.float32), []
    return np.stack(windows, axis=0), meta
