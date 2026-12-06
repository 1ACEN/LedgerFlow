"""
LedgerFlow: Shared ML Evaluation Suite (Retry, Forecast, Anomaly)

Implements Phase 3 evaluation requirements:
  - Retry: ROC-AUC, PR-AUC, Brier score, Expected Calibration Error (ECE),
    policy-level net recovery vs simple soft-decline baseline, bootstrap uncertainty.
  - Forecast: Pinball losses (P10/P50/P90), cash-balance MAE vs 7d seasonal naive
    baseline, quantile ordering checks, daily & cumulative 1/4/13-week horizon
    interval width & coverage, and shortage warning utility.
  - Anomaly: Incident-level precision/recall, detection delay, false alerts per
    rail-day, operator workload, and per-incident-type breakdown.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    mean_pinball_loss,
    roc_auc_score,
)

from scripts.ml.features import HARD_DECLINE_CODES


def compute_ece(y_true: np.ndarray, probas: np.ndarray, n_bins: int = 10) -> float:
    """Compute Expected Calibration Error across uniform probability bins."""
    if len(y_true) == 0:
        return 0.0
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    n = len(y_true)
    for i in range(n_bins):
        if i == n_bins - 1:
            mask = (probas >= bins[i]) & (probas <= bins[i + 1])
        else:
            mask = (probas >= bins[i]) & (probas < bins[i + 1])
        cnt = int(mask.sum())
        if cnt > 0:
            acc = float(y_true[mask].mean())
            conf = float(probas[mask].mean())
            ece += (cnt / n) * abs(acc - conf)
    return float(ece)


def _policy_net_recovery(
    y_true: np.ndarray,
    amounts_usd: np.ndarray,
    retry_mask: np.ndarray,
    *,
    fee_rate: float = 0.029,
    fee_fixed: float = 0.30,
) -> float:
    if len(y_true) == 0:
        return 0.0
    attempts = retry_mask.astype(bool)
    recovered = np.where(attempts & (y_true == 1), amounts_usd, 0.0)
    fees = np.where(attempts, amounts_usd * fee_rate + fee_fixed, 0.0)
    # Only count fee on attempted retries; net recovery = gross recovered - attempt fees
    return float(np.sum(recovered - fees))


def evaluate_retry_predictions(
    y_true: np.ndarray,
    probas: np.ndarray,
    amounts_usd: np.ndarray,
    decline_codes: list[str] | np.ndarray,
    *,
    prob_threshold: float = 0.35,
    n_bootstrap: int = 200,
    seed: int = 42,
) -> dict[str, Any]:
    """Evaluate retry model calibration, discrimination, policy net recovery, and uncertainty."""
    y_arr = np.asarray(y_true, dtype=int)
    p_arr = np.clip(np.asarray(probas, dtype=float), 0.0, 1.0)
    amt_arr = np.asarray(amounts_usd, dtype=float)
    codes = [str(c or "") for c in decline_codes]
    soft_mask = np.array([c not in HARD_DECLINE_CODES for c in codes], dtype=bool)

    n_samples = len(y_arr)
    n_pos = int(y_arr.sum())
    has_both_classes = n_samples > 0 and 0 < n_pos < n_samples

    roc_auc = float(roc_auc_score(y_arr, p_arr)) if has_both_classes else None
    pr_auc = float(average_precision_score(y_arr, p_arr)) if n_pos > 0 else None
    brier = float(brier_score_loss(y_arr, p_arr)) if n_samples > 0 else None
    ece = compute_ece(y_arr, p_arr)

    model_retry_mask = soft_mask & (p_arr >= prob_threshold)
    model_net = _policy_net_recovery(y_arr, amt_arr, model_retry_mask)
    simple_net = _policy_net_recovery(y_arr, amt_arr, soft_mask)

    rng = np.random.default_rng(seed)
    net_diffs: list[float] = []
    if n_samples >= 5:
        for _ in range(n_bootstrap):
            idx = rng.integers(0, n_samples, size=n_samples)
            m_b = _policy_net_recovery(y_arr[idx], amt_arr[idx], model_retry_mask[idx])
            s_b = _policy_net_recovery(y_arr[idx], amt_arr[idx], soft_mask[idx])
            net_diffs.append(m_b - s_b)
    ci_low, ci_high = (
        (float(np.percentile(net_diffs, 2.5)), float(np.percentile(net_diffs, 97.5)))
        if net_diffs
        else (0.0, 0.0)
    )

    return {
        "sample_size": n_samples,
        "positive_count": n_pos,
        "positive_rate": round(n_pos / n_samples, 4) if n_samples else 0.0,
        "roc_auc": round(roc_auc, 4) if roc_auc is not None else None,
        "pr_auc": round(pr_auc, 4) if pr_auc is not None else None,
        "brier_score": round(brier, 4) if brier is not None else None,
        "ece": round(ece, 4),
        "model_attempts": int(model_retry_mask.sum()),
        "simple_policy_attempts": int(soft_mask.sum()),
        "model_policy_net_recovery_usd": round(model_net, 2),
        "simple_policy_net_recovery_usd": round(simple_net, 2),
        "incremental_net_recovery_usd": round(model_net - simple_net, 2),
        "incremental_net_ci95": [round(ci_low, 2), round(ci_high, 2)],
    }


def enforce_quantile_ordering(
    p10: np.ndarray, p50: np.ndarray, p90: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
    """
    Check quantile ordering (`p10 <= p50 <= p90`) and return sorted quantiles
    alongside count of raw crossing violations.
    """
    raw = np.vstack([p10, p50, p90]).T
    violations = int(np.sum((raw[:, 0] > raw[:, 1]) | (raw[:, 1] > raw[:, 2])))
    sorted_q = np.sort(raw, axis=1)
    return sorted_q[:, 0], sorted_q[:, 1], sorted_q[:, 2], violations


def evaluate_forecast_series(
    actual_net: np.ndarray,
    pred_p10: np.ndarray,
    pred_p50: np.ndarray,
    pred_p90: np.ndarray,
    baseline_p50: np.ndarray,
    *,
    shortage_threshold_usd: float = 0.0,
    horizons: tuple[int, ...] = (7, 28, 91),
) -> dict[str, Any]:
    """
    Evaluate quantile cash forecast against seasonal baseline across daily
    and cumulative 1w (7d), 4w (28d), and 13w (91d) horizons.
    """
    y = np.asarray(actual_net, dtype=float)
    b = np.asarray(baseline_p50, dtype=float)
    p10_raw = np.asarray(pred_p10, dtype=float)
    p50_raw = np.asarray(pred_p50, dtype=float)
    p90_raw = np.asarray(pred_p90, dtype=float)

    p10, p50, p90, crossing_violations = enforce_quantile_ordering(p10_raw, p50_raw, p90_raw)

    n = len(y)
    if n == 0:
        raise ValueError("Cannot evaluate empty forecast series")

    mae_model = float(np.mean(np.abs(y - p50)))
    mae_baseline = float(np.mean(np.abs(y - b)))
    pinball_10 = float(mean_pinball_loss(y, p10, alpha=0.1))
    pinball_50 = float(mean_pinball_loss(y, p50, alpha=0.5))
    pinball_90 = float(mean_pinball_loss(y, p90, alpha=0.9))

    daily_cov = float(np.mean((y >= p10) & (y <= p90)))
    daily_width = float(np.mean(p90 - p10))

    # Cumulative cash interval coverage & error evaluated directly at 1w / 4w / 13w horizons
    horizon_results: dict[str, Any] = {}
    for h in horizons:
        if n < h:
            horizon_results[f"{h}d"] = {"evaluated_windows": 0, "status": "insufficient_history"}
            continue
        actual_cums = []
        p10_cums = []
        p50_cums = []
        p90_cums = []
        base_cums = []
        for start in range(0, n - h + 1):
            end = start + h
            actual_cums.append(float(np.sum(y[start:end])))
            p10_cums.append(float(np.sum(p10[start:end])))
            p50_cums.append(float(np.sum(p50[start:end])))
            p90_cums.append(float(np.sum(p90[start:end])))
            base_cums.append(float(np.sum(b[start:end])))

        a_arr = np.array(actual_cums)
        l_arr = np.array(p10_cums)
        m_arr = np.array(p50_cums)
        u_arr = np.array(p90_cums)
        bs_arr = np.array(base_cums)

        actual_shortages = a_arr < shortage_threshold_usd
        warned_shortages = l_arr < shortage_threshold_usd
        tp = int(np.sum(actual_shortages & warned_shortages))
        fp = int(np.sum((~actual_shortages) & warned_shortages))
        fn = int(np.sum(actual_shortages & (~warned_shortages)))
        shortage_recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else None
        shortage_precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else None

        horizon_results[f"{h}d"] = {
            "evaluated_windows": len(actual_cums),
            "cash_balance_mae_usd": round(float(np.mean(np.abs(a_arr - m_arr))), 2),
            "baseline_balance_mae_usd": round(float(np.mean(np.abs(a_arr - bs_arr))), 2),
            "cumulative_interval_coverage": round(
                float(np.mean((a_arr >= l_arr) & (a_arr <= u_arr))), 4
            ),
            "cumulative_interval_width_usd": round(float(np.mean(u_arr - l_arr)), 2),
            "shortage_events": int(np.sum(actual_shortages)),
            "shortage_warning_recall": shortage_recall,
            "shortage_warning_precision": shortage_precision,
        }

    return {
        "sample_size": n,
        "quantile_crossing_violations": crossing_violations,
        "daily_mae_usd": round(mae_model, 2),
        "seasonal_baseline_mae_usd": round(mae_baseline, 2),
        "pinball_loss_p10": round(pinball_10, 2),
        "pinball_loss_p50": round(pinball_50, 2),
        "pinball_loss_p90": round(pinball_90, 2),
        "daily_interval_coverage": round(daily_cov, 4),
        "daily_interval_width_usd": round(daily_width, 2),
        "horizons": horizon_results,
    }


def evaluate_anomaly_incidents(
    alerts: list[dict[str, Any]],
    incidents: list[dict[str, Any]],
    *,
    total_rail_days: float,
) -> dict[str, Any]:
    """
    Evaluate incident-level precision/recall, median detection delay, false alerts
    per rail-day, operator alert volume, and per-incident-type recall.
    """
    matched_alert_indices: set[int] = set()
    delays_sec: list[float] = []
    detected_incidents = 0
    by_type: dict[str, dict[str, int]] = {}

    for inc in incidents:
        inc_type = str(inc.get("incident_type") or "unknown")
        by_type.setdefault(inc_type, {"total": 0, "detected": 0})
        by_type[inc_type]["total"] += 1

        rail = inc.get("rail")
        onset: datetime = inc["onset_at"]
        end_at: datetime = inc["end_at"]

        matching_delays: list[float] = []
        for idx, al in enumerate(alerts):
            if rail and al.get("rail") and al.get("rail") != rail:
                continue
            det_at: datetime = al["detected_at"]
            if onset <= det_at <= end_at:
                matched_alert_indices.add(idx)
                matching_delays.append((det_at - onset).total_seconds())

        if matching_delays:
            detected_incidents += 1
            by_type[inc_type]["detected"] += 1
            delays_sec.append(min(matching_delays))

    tp_alerts = len(matched_alert_indices)
    fp_alerts = len(alerts) - tp_alerts
    total_inc = len(incidents)

    precision = round(tp_alerts / len(alerts), 4) if alerts else (1.0 if total_inc == 0 else 0.0)
    recall = round(detected_incidents / total_inc, 4) if total_inc > 0 else None
    false_alerts_per_rail_day = (
        round(fp_alerts / total_rail_days, 4) if total_rail_days > 0 else None
    )

    return {
        "total_incidents": total_inc,
        "detected_incidents": detected_incidents,
        "total_alerts": len(alerts),
        "false_alerts": fp_alerts,
        "incident_precision": precision,
        "incident_recall": recall,
        "median_detection_delay_sec": round(float(np.median(delays_sec)), 2)
        if delays_sec
        else None,
        "false_alerts_per_rail_day": false_alerts_per_rail_day,
        "operator_workload_alerts": len(alerts),
        "per_incident_type": {
            k: {
                "total": v["total"],
                "detected": v["detected"],
                "recall": round(v["detected"] / v["total"], 4) if v["total"] else None,
            }
            for k, v in by_type.items()
        },
    }
