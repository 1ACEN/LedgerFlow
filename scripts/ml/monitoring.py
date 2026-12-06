"""
LedgerFlow: Online Model Serving, Shadow/Canary Rollout, Fallback & Drift Monitoring (Phase 5)

Provides:
  - Bounded online/batch retry scoring with deterministic canary assignment,
    shadow comparison, and automatic rule-based fallback on model failure
  - Privacy-safe serving audit logging (`input_hash`, `model_version`, `latency_ms`)
  - Feature/prediction PSI & KS drift, realized calibration ECE, forecast coverage,
    scoring age, and data freshness monitoring with sample-size, sustained-breach,
    deduplication, and cooldown guards.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import xgboost as xgb

from scripts.aiops.incidents import correlate_signals_and_hypothesize
from scripts.db.connection import normalize_database_url, open_direct_conn
from scripts.ml.evaluate import compute_ece
from scripts.ml.features import (
    CARD_BRAND_MAP,
    CARD_BRAND_ORDER,
    CARD_FUNDING_MAP,
    CARD_FUNDING_ORDER,
    DECLINE_CODE_MAP,
    DECLINE_CODE_ORDER,
    HARD_DECLINE_CODES,
    RETRY_FEATURE_COLUMNS,
)
from scripts.ml.registry import (
    ArtifactValidationError,
    ModelServingCache,
    validate_and_load_artifact,
)


def compute_psi(expected: np.ndarray, actual: np.ndarray, *, bins: int = 10) -> float:
    """Compute Population Stability Index between reference and current score/feature arrays."""
    if len(expected) == 0 or len(actual) == 0:
        return 0.0
    quantiles = np.linspace(0.0, 1.0, bins + 1)
    edges = np.quantile(expected, quantiles)
    edges[0] = -np.inf
    edges[-1] = np.inf
    # Deduplicate identical bin edges
    edges = np.unique(edges)
    if len(edges) < 3:
        return 0.0
    exp_cnt, _ = np.histogram(expected, bins=edges)
    act_cnt, _ = np.histogram(actual, bins=edges)
    exp_pct = np.clip(exp_cnt / max(1, len(expected)), 1e-4, 1.0)
    act_pct = np.clip(act_cnt / max(1, len(actual)), 1e-4, 1.0)
    return float(np.sum((act_pct - exp_pct) * np.log(act_pct / exp_pct)))


def compute_ks_stat(expected: np.ndarray, actual: np.ndarray) -> tuple[float, float]:
    """Compute two-sample Kolmogorov-Smirnov statistic and asymptotic p-value."""
    n1 = len(expected)
    n2 = len(actual)
    if n1 == 0 or n2 == 0:
        return 0.0, 1.0
    data_all = np.sort(np.concatenate([expected, actual]))
    cdf1 = np.searchsorted(np.sort(expected), data_all, side="right") / n1
    cdf2 = np.searchsorted(np.sort(actual), data_all, side="right") / n2
    d = float(np.max(np.abs(cdf1 - cdf2)))
    en = math.sqrt(n1 * n2 / (n1 + n2))
    p_val = float(min(1.0, 2.0 * math.exp(-2.0 * (en * d) ** 2))) if d > 0 else 1.0
    return round(d, 4), round(p_val, 4)


def _featurize_retry_items(items: list[dict[str, Any]], high_amount_thresh: float) -> np.ndarray:
    rows = []
    for it in items:
        dc = str(it.get("decline_code") or "generic_decline")
        brand = str(it.get("card_brand") or "Visa")
        funding = str(it.get("card_funding") or "credit")
        amt = max(0.0, float(it.get("amount_usd") or 0.0))
        hr = int(it.get("occurred_hour") if it.get("occurred_hour") is not None else 12)
        c_dec = int(it.get("cust_declines_30d") or 0)
        c_suc = int(it.get("cust_successes_30d") or 0)
        c_avg = max(0.0, float(it.get("cust_avg_decline_amt_30d") or 0.0))
        rows.append(
            [
                float(DECLINE_CODE_MAP.get(dc, len(DECLINE_CODE_ORDER))),
                float(CARD_BRAND_MAP.get(brand, len(CARD_BRAND_ORDER))),
                float(CARD_FUNDING_MAP.get(funding, len(CARD_FUNDING_ORDER))),
                math.log1p(amt),
                1.0 if amt > high_amount_thresh else 0.0,
                float(hr),
                1.0 if (hr >= 22 or hr <= 6) else 0.0,
                1.0 if 9 <= hr <= 17 else 0.0,
                float(c_dec),
                float(c_suc),
                math.log1p(c_avg),
                c_suc / (c_dec + c_suc + 1.0),
                1.0 if c_dec > 3 else 0.0,
            ]
        )
    return np.asarray(rows, dtype=np.float32)


def _predict_bundle_probs(bundle: dict[str, Any], items: list[dict[str, Any]]) -> np.ndarray:
    thresh = float(bundle.get("high_amount_threshold", 500.0))
    X = _featurize_retry_items(items, thresh)
    dmat = xgb.DMatrix(X, feature_names=list(bundle["feature_columns"]))
    raw = bundle["model"].predict(dmat)
    cal = bundle.get("calibrator")
    probs = cal.predict(raw) if cal is not None else raw
    return np.clip(probs, 0.0, 1.0)


def _rule_fallback_probs(items: list[dict[str, Any]]) -> np.ndarray:
    out = []
    for it in items:
        dc = str(it.get("decline_code") or "")
        out.append(0.02 if dc in HARD_DECLINE_CODES else 0.45)
    return np.asarray(out, dtype=float)


def _action_for_prob(dc: str, prob: float, amt: float) -> tuple[str, float]:
    if dc in HARD_DECLINE_CODES or prob < 0.35:
        return "do_not_retry", 0.0
    if prob >= 0.75:
        return "retry_1h", round(amt * prob, 2)
    if prob >= 0.55:
        return "retry_24h", round(amt * prob, 2)
    return "retry_72h", round(amt * prob, 2)


def score_retry_online(
    conn: Any,
    cache: ModelServingCache,
    items: list[dict[str, Any]],
    *,
    canary_pct: float = 0.0,
    force_fallback: bool = False,
) -> dict[str, Any]:
    """
    Score 1..500 decline items online with:
      - Validated production model (and optional canary/shadow)
      - Automatic fallback to deterministic rule policy if artifact fails
      - Privacy-safe serving audit logs in `ml.serving_logs`
    """
    if not items or len(items) > 500:
        raise ValueError("Batch size must be between 1 and 500")

    t0 = time.perf_counter()
    input_hash = hashlib.sha256(
        json.dumps(items, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    rollout = "production"
    model_version = "rule_fallback_v1"
    status = "ok"
    shadow_version: str | None = None
    shadow_diff: float | None = None
    fallback_reason: str | None = None

    try:
        if force_fallback:
            raise ArtifactValidationError("Simulated model serving failure")

        # Check optional canary/shadow versions
        canary_row = conn.execute(
            "SELECT version, artifact_path, artifact_sha256 FROM ml.model_versions WHERE model_name = 'decline_retry' AND stage = 'canary' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        shadow_row = conn.execute(
            "SELECT version, artifact_path, artifact_sha256 FROM ml.model_versions WHERE model_name = 'decline_retry' AND stage = 'shadow' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()

        bucket_pct = (int(input_hash[:4], 16) % 10000) / 100.0
        if canary_row and canary_pct > 0 and bucket_pct < canary_pct:
            canary_bundle = validate_and_load_artifact(
                canary_row[1],
                expected_sha256=canary_row[2],
                expected_features=RETRY_FEATURE_COLUMNS,
            )
            probs = _predict_bundle_probs(canary_bundle, items)
            model_version = canary_row[0]
            rollout = "canary"
        else:
            loaded = cache.load_production(
                conn, "decline_retry", expected_features=RETRY_FEATURE_COLUMNS
            )
            probs = _predict_bundle_probs(loaded["bundle"], items)
            model_version = loaded["version"]
            rollout = "production"

        if shadow_row:
            try:
                sh_bundle = validate_and_load_artifact(
                    shadow_row[1],
                    expected_sha256=shadow_row[2],
                    expected_features=RETRY_FEATURE_COLUMNS,
                )
                sh_probs = _predict_bundle_probs(sh_bundle, items)
                shadow_version = shadow_row[0]
                shadow_diff = round(float(np.mean(np.abs(probs - sh_probs))), 4)
            except Exception:
                shadow_version = f"{shadow_row[0]}_failed"
    except Exception as exc:
        probs = _rule_fallback_probs(items)
        status = "fallback"
        rollout = "fallback"
        model_version = "rule_fallback_v1"
        fallback_reason = f"{type(exc).__name__}: {exc}"

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    predictions = []
    for idx, it in enumerate(items):
        p = float(probs[idx])
        dc = str(it.get("decline_code") or "")
        amt = float(it.get("amount_usd") or 0.0)
        action, exp_rec = _action_for_prob(dc, p, amt)
        predictions.append(
            {
                "transaction_id": it.get("transaction_id"),
                "retry_success_probability": round(p, 4),
                "recommended_action": action,
                "expected_recovery_usd": exp_rec,
                "model_version": model_version,
                "rollout_assignment": rollout,
            }
        )

    conn.execute(
        """
        INSERT INTO ml.serving_logs (
            log_id, model_name, model_version, rollout_assignment,
            input_hash, latency_ms, status, shadow_version, shadow_diff
        )
        VALUES (%s, 'decline_retry', %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            f"srv_{uuid.uuid4().hex[:14]}",
            model_version,
            rollout,
            input_hash,
            latency_ms,
            status,
            shadow_version,
            shadow_diff,
        ],
    )

    return {
        "predictions": predictions,
        "model_version": model_version,
        "rollout_assignment": rollout,
        "status": status,
        "fallback_reason": fallback_reason,
        "shadow_version": shadow_version,
        "shadow_mean_abs_diff": shadow_diff,
        "latency_ms": latency_ms,
        "scored_at": datetime.now(UTC).isoformat(),
    }


def evaluate_drift_and_monitoring(
    conn: Any,
    *,
    min_samples: int = 30,
    psi_threshold: float = 0.25,
    cooldown_hours: int = 12,
) -> dict[str, Any]:
    """
    Monitor prediction drift (PSI & KS), realized calibration (ECE), forecast
    coverage, scoring age, and data freshness with sample-size, sustained-breach,
    and cooldown guards.
    """
    now = datetime.now(UTC)
    pred_rows = conn.execute(
        """
        SELECT dp.retry_success_probability, dp.scored_at, ro.outcome
        FROM ml.decline_predictions dp
        LEFT JOIN ops.retry_outcomes ro ON ro.transaction_id = dp.transaction_id
        WHERE dp.retry_success_probability IS NOT NULL
        ORDER BY dp.scored_at ASC
        """
    ).fetchall()

    sample_size = len(pred_rows)
    if sample_size < min_samples:
        report_id = f"drf_{uuid.uuid4().hex[:12]}"
        conn.execute(
            """
            INSERT INTO ml.drift_reports (
                report_id, model_name, sample_size, breach_sustained, status, details_json
            )
            VALUES (%s, 'decline_retry', %s, FALSE, 'insufficient_samples', %s::jsonb)
            """,
            [report_id, sample_size, json.dumps({"min_samples": min_samples})],
        )
        return {
            "report_id": report_id,
            "model_name": "decline_retry",
            "status": "insufficient_samples",
            "sample_size": sample_size,
            "min_samples_required": min_samples,
            "retrain_recommended": False,
        }

    probs = np.array([float(r[0]) for r in pred_rows], dtype=float)
    mid = sample_size // 2
    ref_probs = probs[:mid]
    cur_probs = probs[mid:]

    psi = round(compute_psi(ref_probs, cur_probs), 4)
    ks_stat, ks_p = compute_ks_stat(ref_probs, cur_probs)

    realized_pairs = [
        (float(r[0]), 1 if r[2] == "recovered" else 0)
        for r in pred_rows
        if r[2] in ("recovered", "failed")
    ]
    cal_ece = (
        round(
            compute_ece(
                np.array([p[1] for p in realized_pairs]),
                np.array([p[0] for p in realized_pairs]),
            ),
            4,
        )
        if len(realized_pairs) >= 10
        else None
    )

    max_scored = max((r[1] for r in pred_rows if r[1] is not None), default=None)
    scoring_age_hours = (
        round((now - max_scored).total_seconds() / 3600.0, 2) if max_scored else None
    )

    breach_now = psi >= psi_threshold or ks_stat >= 0.25
    prev_report = conn.execute(
        """
        SELECT status, created_at
        FROM ml.drift_reports
        WHERE model_name = 'decline_retry'
        ORDER BY created_at DESC
        LIMIT 1
        """
    ).fetchone()
    prev_breached = bool(prev_report and prev_report[0] in ("alert", "breach_pending"))

    # Deduplicate / cooldown check
    recent_alert = conn.execute(
        """
        SELECT 1 FROM ml.drift_reports
        WHERE model_name = 'decline_retry'
          AND status = 'alert'
          AND created_at >= %s
        LIMIT 1
        """,
        [now - timedelta(hours=cooldown_hours)],
    ).fetchone()

    if breach_now and prev_breached and not recent_alert:
        status = "alert"
        sustained = True
    elif breach_now and recent_alert:
        status = "cooldown"
        sustained = True
    elif breach_now:
        status = "breach_pending"
        sustained = False
    else:
        status = "ok"
        sustained = False

    # Forecast empirical coverage where actual daily cash exists
    fc_cov_row = conn.execute(
        """
        SELECT
            COUNT(*) AS overlapped_days,
            COUNT(*) FILTER (
                WHERE d.cumulative_cash_usd BETWEEN f.p10_cumulative_cash_usd AND f.p90_cumulative_cash_usd
            ) AS covered_days
        FROM ml.cash_flow_forecast f
        JOIN analytics.daily_cash_position d ON d.date = f.prediction_date
        WHERE f.forecast_date = (SELECT MAX(forecast_date) FROM ml.cash_flow_forecast)
        """
    ).fetchone()
    fc_overlap = int(fc_cov_row[0] or 0) if fc_cov_row else 0
    fc_coverage = round(int(fc_cov_row[1]) / fc_overlap, 4) if fc_overlap > 0 else None

    tx_fresh = conn.execute("SELECT MAX(ingested_at) FROM transactions").fetchone()[0]
    data_freshness_hours = round((now - tx_fresh).total_seconds() / 3600.0, 2) if tx_fresh else None

    report_id = f"drf_{uuid.uuid4().hex[:12]}"
    details = {
        "psi_threshold": psi_threshold,
        "realized_outcome_samples": len(realized_pairs),
        "forecast_overlap_days": fc_overlap,
        "forecast_empirical_coverage": fc_coverage,
        "data_freshness_hours": data_freshness_hours,
    }

    conn.execute(
        """
        INSERT INTO ml.drift_reports (
            report_id, model_name, sample_size, psi_score, ks_stat, ks_p_value,
            calibration_ece, scoring_age_hours, breach_sustained, status, details_json
        )
        VALUES (%s, 'decline_retry', %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
        """,
        [
            report_id,
            sample_size,
            psi,
            ks_stat,
            ks_p,
            cal_ece,
            scoring_age_hours,
            sustained,
            status,
            json.dumps(details),
        ],
    )

    return {
        "report_id": report_id,
        "model_name": "decline_retry",
        "status": status,
        "breach_sustained": sustained,
        "retrain_recommended": status == "alert",
        "sample_size": sample_size,
        "psi_score": psi,
        "ks_stat": ks_stat,
        "ks_p_value": ks_p,
        "calibration_ece": cal_ece,
        "scoring_age_hours": scoring_age_hours,
        "forecast_empirical_coverage": fc_coverage,
        "data_freshness_hours": data_freshness_hours,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run ML drift monitoring and AIOps signal correlation"
    )
    parser.add_argument("--db-url", default=None)
    parser.add_argument("--run-drift", action="store_true")
    parser.add_argument("--correlate-incidents", action="store_true")
    args = parser.parse_args()

    do_drift = args.run_drift or (not args.correlate_incidents)
    conn = open_direct_conn(normalize_database_url(args.db_url))
    out: dict[str, Any] = {}
    try:
        if do_drift:
            out["drift"] = evaluate_drift_and_monitoring(conn)
        if args.correlate_incidents:
            out["correlation"] = correlate_signals_and_hypothesize(conn, auto_open_incidents=True)
        conn.commit()
    finally:
        conn.close()
    print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
