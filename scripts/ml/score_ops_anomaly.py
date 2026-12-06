#!/usr/bin/env python3
"""
LedgerFlow: Bounded, Replayable Ops Anomaly Scoring

Scores recent `ops.payment_attempts` buckets using the validated production
`ops_anomaly` detector (`ModelServingCache`) outside API request handling and
persists detected anomalies into `ml.ops_anomalies` with retention pruning.

Usage:
    uv run python -m scripts.ml.score_ops_anomaly
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from rich.console import Console

from scripts.db.connection import normalize_database_url, open_direct_conn
from scripts.ml.ops_features import (
    OPS_FEATURE_COLUMNS,
    NormalizationStats,
    apply_normalization,
    extract_ops_bucket_series,
)
from scripts.ml.registry import ModelServingCache
from scripts.ml.train_ops_anomaly import RollingRobustDetector

console = Console()


def score_and_persist_ops_anomalies(
    conn: Any,
    cache: ModelServingCache,
    *,
    lookback_days: int = 30,
    max_new_anomalies: int = 25,
    retain_days: int = 90,
    prune_expired: bool = True,
) -> dict[str, Any]:
    """
    Run bounded anomaly scoring over recent `ops.payment_attempts` buckets and
    persist findings into `ml.ops_anomalies` idempotently per `(rail, metric, bucket)`.
    """
    loaded = cache.load_production(conn, "ops_anomaly", expected_features=OPS_FEATURE_COLUMNS)
    bundle = loaded["bundle"]
    model = bundle["model"]
    threshold = float(bundle["threshold"])
    std = float(bundle.get("train_score_std", 1.0))
    norm_stats = NormalizationStats.from_dict(bundle["normalization"])

    df = extract_ops_bucket_series(conn, bucket_minutes=15, lookback_days=lookback_days)
    if df.is_empty():
        return {"scored_buckets": 0, "persisted_anomalies": 0, "model_version": loaded["version"]}

    # Score only non-missing buckets so sparse empty 15m slots don't generate false alerts
    active_df = df.filter(df["is_missing_bucket"] < 0.5)
    if active_df.is_empty():
        return {"scored_buckets": 0, "persisted_anomalies": 0, "model_version": loaded["version"]}

    wm_row = conn.execute(
        "SELECT last_event_time FROM ingestion_checkpoints WHERE checkpoint_name = 'ops_anomaly_scorer'"
    ).fetchone()
    watermark_ts = wm_row[0] if wm_row and wm_row[0] is not None else None

    X_norm = apply_normalization(active_df.select(OPS_FEATURE_COLUMNS).to_numpy(), norm_stats)
    iso_scores = -model.decision_function(X_norm)
    rolling_scores, rolling_flags = RollingRobustDetector(window=8, mad_threshold=3.5).score(
        active_df
    )

    candidates: list[dict[str, Any]] = []
    unseen_count = 0
    max_bucket_ts: datetime | None = None
    for idx, row in enumerate(active_df.iter_rows(named=True)):
        bts = row["bucket_ts"]
        if max_bucket_ts is None or bts > max_bucket_ts:
            max_bucket_ts = bts
        # Filter unseen buckets BEFORE applying notification limit so older historical
        # alerts cannot repeatedly crowd out fresh incidents.
        if watermark_ts is not None and bts <= watermark_ts:
            continue
        unseen_count += 1
        sc = float(iso_scores[idx])
        r_sc = float(rolling_scores[idx])
        if sc >= threshold or bool(rolling_flags[idx]):
            z_equiv = max(r_sc, (sc - threshold) / std + 2.5)
            severity = "high" if z_equiv >= 4.5 or row["failure_rate"] >= 0.35 else "medium"
            score_display = round(
                float(min(99.9, 50.0 + 50.0 * (1.0 / (1.0 + np.exp(-max(0.0, z_equiv - 2.0)))))), 1
            )
            bucket_str = bts.strftime("%Y%m%d%H%M")
            anom_id = f"anom_{row['rail']}_{row['stage']}_{bucket_str}"
            metric = "latency_and_failure" if row["failure_rate"] > 0.1 else "latency_tail"
            candidates.append(
                {
                    "anomaly_id": anom_id,
                    "detected_at": bts,
                    "metric": metric,
                    "rail": row["rail"],
                    "severity": severity,
                    "title": f"{row['rail'].title()} {row['stage']} anomaly ({metric.replace('_', ' ')})",
                    "description": (
                        f"Measured p95={row['latency_p95_ms']:.0f}ms, failure_rate={row['failure_rate']:.1%}, "
                        f"attempts={int(row['attempt_count'])} in 15m bucket."
                    ),
                    "confidence_pct": score_display,
                    "status": "open",
                    "z_score": round(z_equiv, 2),
                    "metadata_json": json.dumps(
                        {
                            "model_version": loaded["version"],
                            "detector_family": bundle.get(
                                "detector_family", "isolation_forest_baseline"
                            ),
                            "stage": row["stage"],
                            "iso_score": round(sc, 4),
                            "rolling_mad_z": round(r_sc, 2),
                            "anomaly_score_0_100": score_display,
                            "probability_calibrated": False,
                            "attempt_count": int(row["attempt_count"]),
                            "is_low_volume": bool(row["is_low_volume"] > 0.5),
                        }
                    ),
                }
            )

    # Bound persisted alerts over unseen buckets by severity then chronological recency
    candidates.sort(key=lambda x: (x["z_score"], x["detected_at"]), reverse=True)
    bounded = candidates[:max_new_anomalies]

    # Persist every detection before advancing the watermark. The notification
    # budget must never discard evidence from scored buckets.
    for item in candidates:
        conn.execute(
            """
            INSERT INTO ml.ops_anomalies (
                anomaly_id, detected_at, metric, rail, severity, title,
                description, confidence_pct, status, z_score, metadata_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (anomaly_id) DO UPDATE SET
                z_score = EXCLUDED.z_score,
                confidence_pct = EXCLUDED.confidence_pct,
                metadata_json = EXCLUDED.metadata_json
            """,
            [
                item["anomaly_id"],
                item["detected_at"],
                item["metric"],
                item["rail"],
                item["severity"],
                item["title"],
                item["description"],
                item["confidence_pct"],
                item["status"],
                item["z_score"],
                item["metadata_json"],
            ],
        )

    if max_bucket_ts is not None and (watermark_ts is None or max_bucket_ts > watermark_ts):
        conn.execute(
            """
            INSERT INTO ingestion_checkpoints (checkpoint_name, last_checkpoint_seq, last_event_time, updated_at)
            VALUES ('ops_anomaly_scorer', 0, %s, NOW())
            ON CONFLICT (checkpoint_name) DO UPDATE SET
                last_event_time = GREATEST(
                    COALESCE(ingestion_checkpoints.last_event_time, EXCLUDED.last_event_time),
                    EXCLUDED.last_event_time
                ),
                updated_at = NOW()
            """,
            [max_bucket_ts],
        )

    pruned = 0
    if prune_expired:
        cutoff = datetime.now(UTC) - timedelta(days=retain_days)
        res = conn.execute(
            "DELETE FROM ml.ops_anomalies WHERE detected_at < %s AND status = 'resolved'",
            [cutoff],
        )
        pruned = int(res.rowcount or 0)

    return {
        "scored_buckets": unseen_count,
        "total_active_buckets": len(active_df),
        "watermark_before": watermark_ts.isoformat() if watermark_ts else None,
        "watermark_after": max_bucket_ts.isoformat() if max_bucket_ts else None,
        "candidate_anomalies": len(candidates),
        "persisted_anomalies": len(candidates),
        "notification_candidates": len(bounded),
        "pruned_resolved": pruned,
        "model_version": loaded["version"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Score ops anomalies with validated baseline/challenger"
    )
    parser.add_argument("--db-url", default=None)
    parser.add_argument("--lookback-days", type=int, default=30)
    args = parser.parse_args()

    conn = open_direct_conn(normalize_database_url(args.db_url))
    try:
        cache = ModelServingCache()
        res = score_and_persist_ops_anomalies(conn, cache, lookback_days=args.lookback_days)
        console.log(f"[green][OK][/green] Scored ops anomalies: {res}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
