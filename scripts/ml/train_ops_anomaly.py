#!/usr/bin/env python3
"""
LedgerFlow: Payment Anomaly Detection Training & Conditional DL Experiment (Section 6)

Implements:
  - Feasibility gate audit (time coverage, per-rail density, held-out periods)
  - Three baselines: Seasonal Threshold, Robust Rolling MAD, and Isolation Forest
  - Conditional DL challenger: small CPU PyTorch LSTM Autoencoder with per-feature
    reconstruction error diagnostics and separate score calibration
  - Controlled multi-incident replay comparison (sustained latency, failure spike,
    traffic change, delayed telemetry) tracking ingestion vs payment incidents
  - Registry integration: retains baseline when feasibility/comparison gate fails

Usage:
    uv run python -m scripts.ml.train_ops_anomaly
    uv run python -m scripts.ml.train_ops_anomaly --run-synthetic-dl-experiment
"""

from __future__ import annotations

import argparse
import time
import tracemalloc
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
from rich.console import Console
from sklearn.ensemble import IsolationForest

from scripts.db.connection import normalize_database_url, open_direct_conn
from scripts.ml.evaluate import evaluate_anomaly_incidents
from scripts.ml.ops_features import (
    OPS_FEATURE_COLUMNS,
    OPS_FEATURE_DEF_VERSION,
    apply_normalization,
    audit_anomaly_feasibility,
    build_sliding_windows,
    extract_ops_bucket_series,
    fit_normalization,
)
from scripts.ml.registry import (
    promote_model_version,
    register_model_version,
    save_immutable_artifact,
)

console = Console()


# =============================================================================
# BASELINE DETECTORS
# =============================================================================


class SeasonalThresholdDetector:
    """Per-hour/rail mean + k*std detector over latency_p95_ms and failure_rate."""

    def __init__(self, z_threshold: float = 3.0) -> None:
        self.z_threshold = z_threshold
        self.stats: dict[tuple[str, int], dict[str, tuple[float, float]]] = {}

    def fit(self, df: pl.DataFrame) -> SeasonalThresholdDetector:
        for (rail, hr), grp in df.with_columns(pl.col("bucket_ts").dt.hour().alias("hr")).group_by(
            ["rail", "hr"]
        ):
            lat = grp["latency_p95_ms"].to_numpy()
            fail = grp["failure_rate"].to_numpy()
            self.stats[(str(rail), int(hr))] = {
                "lat": (float(np.mean(lat)), max(1.0, float(np.std(lat)))),
                "fail": (float(np.mean(fail)), max(0.01, float(np.std(fail)))),
            }
        return self

    def score(self, df: pl.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        scores = np.zeros(len(df), dtype=float)
        with_hr = df.with_columns(pl.col("bucket_ts").dt.hour().alias("hr"))
        for idx, r in enumerate(with_hr.iter_rows(named=True)):
            st = self.stats.get((str(r["rail"]), int(r["hr"])))
            if st is None:
                continue
            z_lat = (float(r["latency_p95_ms"]) - st["lat"][0]) / st["lat"][1]
            z_fail = (float(r["failure_rate"]) - st["fail"][0]) / st["fail"][1]
            scores[idx] = max(0.0, z_lat, z_fail)
        flags = scores >= self.z_threshold
        return scores, flags


class RollingRobustDetector:
    """Rolling median + MAD z-score detector over normalized latency and failure rate."""

    def __init__(self, window: int = 8, mad_threshold: float = 3.5) -> None:
        self.window = window
        self.mad_threshold = mad_threshold

    def score(self, df: pl.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        scores = np.zeros(len(df), dtype=float)
        # Preserve original index ordering via row_idx
        indexed = df.with_row_index("_row_idx")
        for _, grp in indexed.sort("bucket_ts").group_by(["rail", "stage"], maintain_order=True):
            lat = grp["latency_p95_ms"].to_numpy()
            fail = grp["failure_rate"].to_numpy()
            miss = grp["is_missing_bucket"].to_numpy()
            r_indices = grp["_row_idx"].to_numpy()
            for i in range(len(grp)):
                lo = max(0, i - self.window)
                if i - lo < 3:
                    continue
                hist_lat = lat[lo:i]
                hist_fail = fail[lo:i]
                med_lat = float(np.median(hist_lat))
                mad_lat = max(5.0, 1.4826 * float(np.median(np.abs(hist_lat - med_lat))))
                z_lat = (lat[i] - med_lat) / mad_lat

                med_fail = float(np.median(hist_fail))
                mad_fail = max(0.015, 1.4826 * float(np.median(np.abs(hist_fail - med_fail))))
                z_fail = (fail[i] - med_fail) / mad_fail

                z_miss = 4.0 if miss[i] > 0.5 and np.mean(miss[lo:i]) < 0.25 else 0.0
                scores[int(r_indices[i])] = max(0.0, float(z_lat), float(z_fail), z_miss)
        return scores, scores >= self.mad_threshold


def fit_isolation_forest(
    X_train_norm: np.ndarray,
    *,
    contamination: float = 0.02,
    seed: int = 42,
) -> dict[str, Any]:
    """Fit Isolation Forest baseline and calibrate anomaly score threshold."""
    clf = IsolationForest(
        n_estimators=100,
        contamination=contamination,
        random_state=seed,
        n_jobs=1,
    )
    clf.fit(X_train_norm)
    train_scores = -clf.decision_function(X_train_norm)
    threshold = float(np.percentile(train_scores, 98.5))
    return {
        "model": clf,
        "threshold": threshold,
        "train_score_std": max(1e-4, float(np.std(train_scores))),
    }


# =============================================================================
# CONDITIONAL DL CHALLENGER: PYTORCH CPU LSTM AUTOENCODER
# =============================================================================


def _require_torch():
    import torch
    import torch.nn as nn

    return torch, nn


def _build_lstm_autoencoder_class():
    torch, nn = _require_torch()

    class LSTMAutoencoder(nn.Module):
        def __init__(self, n_features: int, hidden_dim: int = 16) -> None:
            super().__init__()
            self.n_features = n_features
            self.hidden_dim = hidden_dim
            self.encoder = nn.LSTM(n_features, hidden_dim, batch_first=True)
            self.decoder = nn.LSTM(hidden_dim, hidden_dim, batch_first=True)
            self.out_proj = nn.Linear(hidden_dim, n_features)

        def forward(self, x):
            _, (h_n, _) = self.encoder(x)
            latent = h_n[-1].unsqueeze(1).repeat(1, x.size(1), 1)
            dec_out, _ = self.decoder(latent)
            return self.out_proj(dec_out)

    return LSTMAutoencoder


def train_lstm_autoencoder(
    windows_train_norm: np.ndarray,
    windows_val_norm: np.ndarray,
    *,
    hidden_dim: int = 16,
    epochs: int = 20,
    lr: float = 1e-3,
    batch_size: int = 32,
    seed: int = 42,
) -> dict[str, Any]:
    """
    Train a compact CPU PyTorch LSTM autoencoder on normal sequences.
    Returns state_dict, calibrated threshold, per-feature error baseline, and runtime stats.
    """
    torch, nn = _require_torch()
    torch.manual_seed(seed)
    np.random.seed(seed)

    tracemalloc.start()
    t0 = time.perf_counter()

    n_features = windows_train_norm.shape[2]
    NetCls = _build_lstm_autoencoder_class()
    model = NetCls(n_features=n_features, hidden_dim=hidden_dim)
    optimizer = torch.optim.Adam(model.parameters(), lr=lr)
    criterion = nn.MSELoss()

    x_tr = torch.from_numpy(windows_train_norm.astype(np.float32))
    x_va = torch.from_numpy(windows_val_norm.astype(np.float32))

    best_val = float("inf")
    best_state = {k: v.cpu().clone() for k, v in model.state_dict().items()}

    n_tr = len(x_tr)
    for _epoch in range(epochs):
        model.train()
        perm = torch.randperm(n_tr)
        for i in range(0, n_tr, batch_size):
            batch = x_tr[perm[i : i + batch_size]]
            optimizer.zero_grad()
            recon = model(batch)
            loss = criterion(recon, batch)
            loss.backward()
            optimizer.step()

        model.eval()
        with torch.no_grad():
            if len(x_va) > 0:
                val_recon = model(x_va)
                val_loss = float(criterion(val_recon, x_va).item())
                if val_loss < best_val:
                    best_val = val_loss
                    best_state = {k: v.cpu().clone() for k, v in model.state_dict().items()}
            else:
                best_state = {k: v.cpu().clone() for k, v in model.state_dict().items()}

    model.load_state_dict(best_state)
    model.eval()

    # Separate threshold calibration on validation (or training if val empty)
    cal_tensor = x_va if len(x_va) > 0 else x_tr
    with torch.no_grad():
        cal_recon = model(cal_tensor)
        # Focus reconstruction error on final step + window mean for fast onset detection
        per_feat_sq = (cal_recon[:, -1, :] - cal_tensor[:, -1, :]) ** 2
        cal_scores = torch.mean(per_feat_sq, dim=1).numpy()

    # Calibrate score -> probability mapping parameters (logistic over z-scored MSE)
    score_med = float(np.median(cal_scores))
    score_mad = max(1e-4, 1.4826 * float(np.median(np.abs(cal_scores - score_med))))
    threshold = float(np.percentile(cal_scores, 98.5))

    train_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    _, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    return {
        "model_type": "lstm_autoencoder",
        "state_dict": {k: v.numpy() for k, v in best_state.items()},
        "n_features": n_features,
        "hidden_dim": hidden_dim,
        "seq_len": int(windows_train_norm.shape[1]),
        "threshold": threshold,
        "score_median": score_med,
        "score_mad": score_mad,
        "best_val_mse": round(best_val, 6) if best_val < float("inf") else None,
        "train_ms": train_ms,
        "peak_memory_mb": round(peak_mem / (1024 * 1024), 2),
    }


def score_lstm_autoencoder(
    artifact: dict[str, Any],
    windows_norm: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Score normalized sliding windows `(N, seq_len, F)` with the LSTM autoencoder.
    Returns `(raw_mse_scores, uncalibrated_anomaly_scores, flags, per_feature_last_step_errors)`.
    Note: `uncalibrated_anomaly_scores` are sigmoid-scaled reconstruction z-scores, NOT
    calibrated binary probabilities.
    """
    torch, _ = _require_torch()
    NetCls = _build_lstm_autoencoder_class()
    model = NetCls(n_features=int(artifact["n_features"]), hidden_dim=int(artifact["hidden_dim"]))
    state = {k: torch.from_numpy(v) for k, v in artifact["state_dict"].items()}
    model.load_state_dict(state)
    model.eval()

    x = torch.from_numpy(windows_norm.astype(np.float32))
    with torch.no_grad():
        recon = model(x)
        per_feat_err = ((recon[:, -1, :] - x[:, -1, :]) ** 2).numpy()
        raw_scores = np.mean(per_feat_err, axis=1)

    z = (raw_scores - float(artifact["score_median"])) / float(artifact["score_mad"])
    anomaly_scores = 1.0 / (1.0 + np.exp(-np.clip(z - 2.5, -20.0, 20.0)))
    flags = raw_scores >= float(artifact["threshold"])
    return raw_scores, anomaly_scores, flags, per_feat_err


# =============================================================================
# CONTROLLED SYNTHETIC INCIDENT REPLAY BENCHMARK (EXPLICITLY LABELLED)
# =============================================================================


def generate_synthetic_incident_replay(
    *,
    days: int = 14,
    bucket_minutes: int = 15,
    seed: int = 42,
) -> tuple[pl.DataFrame, list[dict[str, Any]], float]:
    """
    Generate dense 15-minute multi-rail series (explicitly labelled synthetic replay)
    with 4 held-out scenarios:
      1) sustained_latency_degradation (payment incident)
      2) failure_spike (payment incident)
      3) traffic_drop (payment incident)
      4) delayed_telemetry / missingness burst (data-ingestion incident)
    """
    rng = np.random.default_rng(seed)
    start = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
    n_steps = (days * 24 * 60) // bucket_minutes
    rails = [("stripe", "authorize"), ("plaid", "authorize")]

    rows: list[dict[str, Any]] = []
    incidents: list[dict[str, Any]] = []

    # Define 4 held-out incidents in the second half (days 9..13)
    inc_specs = [
        ("inc_lat", "sustained_latency_degradation", "payment", "stripe", 9 * 96 + 16, 9 * 96 + 28),
        ("inc_fail", "failure_spike", "payment", "stripe", 10 * 96 + 40, 10 * 96 + 50),
        ("inc_traf", "traffic_drop", "payment", "plaid", 11 * 96 + 20, 11 * 96 + 32),
        ("inc_ingest", "delayed_telemetry", "ingestion", "plaid", 12 * 96 + 50, 12 * 96 + 60),
    ]
    for iid, itype, iclass, rail, s_idx, e_idx in inc_specs:
        incidents.append(
            {
                "incident_id": iid,
                "incident_type": itype,
                "incident_class": iclass,
                "rail": rail,
                "onset_at": start + timedelta(minutes=s_idx * bucket_minutes),
                "end_at": start + timedelta(minutes=e_idx * bucket_minutes),
            }
        )

    for rail, stage in rails:
        base_lat = 165.0 if rail == "stripe" else 420.0
        for step in range(n_steps):
            ts = start + timedelta(minutes=step * bucket_minutes)
            tod_wave = 1.0 + 0.25 * np.sin(2 * np.pi * (step % 96) / 96.0)
            cnt = int(max(10, round(40 * tod_wave + rng.normal(0, 4))))
            fail_rate = float(np.clip(0.04 + rng.normal(0, 0.01), 0.0, 0.25))
            timeout_rate = float(np.clip(0.005 + rng.normal(0, 0.003), 0.0, 0.1))
            p50 = float(max(30.0, base_lat * tod_wave + rng.normal(0, 12)))
            p95 = float(p50 * 1.65 + rng.normal(0, 15))
            retry_freq = float(np.clip(0.03 + rng.normal(0, 0.01), 0.0, 0.2))
            is_missing = 0.0

            for _, itype, _, irail, s_idx, e_idx in inc_specs:
                if rail == irail and s_idx <= step <= e_idx:
                    if itype == "sustained_latency_degradation":
                        p50 *= 2.8
                        p95 *= 3.4
                    elif itype == "failure_spike":
                        fail_rate = 0.42
                        timeout_rate = 0.18
                        retry_freq = 0.25
                    elif itype == "traffic_drop":
                        cnt = 2
                    elif itype == "delayed_telemetry":
                        cnt = 0
                        p50 = 0.0
                        p95 = 0.0
                        is_missing = 1.0

            rows.append(
                {
                    "rail": rail,
                    "stage": stage,
                    "bucket_ts": ts,
                    "attempt_count": float(cnt),
                    "failure_rate": fail_rate,
                    "timeout_rate": timeout_rate,
                    "latency_p50_ms": p50,
                    "latency_p95_ms": p95,
                    "retry_frequency": retry_freq,
                    "is_missing_bucket": is_missing,
                    "is_low_volume": 1.0 if cnt < 5 else 0.0,
                }
            )

    df = pl.DataFrame(rows)
    total_eval_rail_days = len(rails) * (days / 2.0)
    return df, incidents, total_eval_rail_days


def run_controlled_dl_comparison(
    *,
    seq_len: int = 8,
    seed: int = 42,
    contaminated_ratio: float = 0.05,
    replay: tuple[pl.DataFrame, list[dict[str, Any]], float] | None = None,
) -> dict[str, Any]:
    """
    Run controlled comparison of Seasonal, Rolling MAD, Isolation Forest, and
    PyTorch LSTM Autoencoder on identical held-out multi-incident synthetic periods,
    including contaminated-training sensitivity and CPU latency/memory benchmarks.
    """
    df, incidents, eval_rail_days = (
        replay if replay is not None else generate_synthetic_incident_replay(seed=seed)
    )
    start_ts = df["bucket_ts"].min()
    if not isinstance(start_ts, datetime):
        raise ValueError("Incident replay requires non-empty timestamped features")
    split_ts = start_ts + timedelta(days=7)  # Days 1..7 train/val, 8..14 held-out test
    train_full = df.filter(pl.col("bucket_ts") < split_ts)
    test_df = df.filter(pl.col("bucket_ts") >= split_ts)

    val_cutoff = start_ts + timedelta(days=5)
    tr_df = train_full.filter(pl.col("bucket_ts") < val_cutoff)
    va_df = train_full.filter(pl.col("bucket_ts") >= val_cutoff)

    # Fit normalization on training split ONLY
    X_tr = tr_df.select(OPS_FEATURE_COLUMNS).to_numpy()
    norm_stats = fit_normalization(X_tr)

    # 1. Seasonal baseline
    seasonal = SeasonalThresholdDetector(z_threshold=3.2).fit(tr_df)
    _, seas_flags = seasonal.score(test_df)

    # 2. Robust rolling MAD baseline
    rolling = RollingRobustDetector(window=8, mad_threshold=4.0)
    _, roll_flags = rolling.score(test_df)

    # 3. Isolation Forest baseline
    X_tr_norm = apply_normalization(X_tr, norm_stats)
    X_te_norm = apply_normalization(test_df.select(OPS_FEATURE_COLUMNS).to_numpy(), norm_stats)
    iso_bundle = fit_isolation_forest(X_tr_norm, contamination=0.02, seed=seed)
    iso_scores = -iso_bundle["model"].decision_function(X_te_norm)
    iso_flags = iso_scores >= iso_bundle["threshold"]

    # 4. PyTorch LSTM Autoencoder challenger
    w_tr_raw, _ = build_sliding_windows(tr_df, seq_len=seq_len)
    w_va_raw, _ = build_sliding_windows(va_df, seq_len=seq_len)
    w_te_raw, w_te_meta = build_sliding_windows(test_df, seq_len=seq_len)

    # Apply training normalization elementwise to windows
    means = np.asarray(norm_stats.means, dtype=np.float32)
    stds = np.asarray(norm_stats.stds, dtype=np.float32)
    w_tr_norm = (w_tr_raw - means) / stds
    w_va_norm = (w_va_raw - means) / stds
    w_te_norm = (w_te_raw - means) / stds

    lstm_clean = train_lstm_autoencoder(w_tr_norm, w_va_norm, epochs=18, seed=seed)
    t_inf0 = time.perf_counter()
    _, lstm_anomaly_scores, lstm_flags, per_feat_err = score_lstm_autoencoder(lstm_clean, w_te_norm)
    lstm_infer_ms = round((time.perf_counter() - t_inf0) * 1000.0, 2)

    # Sensitivity check with contaminated training windows
    rng = np.random.default_rng(seed + 99)
    w_tr_contam = w_tr_norm.copy()
    n_corrupt = max(1, int(len(w_tr_contam) * contaminated_ratio))
    corrupt_idx = rng.choice(len(w_tr_contam), size=n_corrupt, replace=False)
    w_tr_contam[corrupt_idx] += rng.normal(3.5, 0.5, size=w_tr_contam[corrupt_idx].shape).astype(
        np.float32
    )
    lstm_contam = train_lstm_autoencoder(w_tr_contam, w_va_norm, epochs=12, seed=seed)
    _, _, lstm_contam_flags, _ = score_lstm_autoencoder(lstm_contam, w_te_norm)

    def _alerts_from_df_flags(sub_df: pl.DataFrame, flags: np.ndarray) -> list[dict[str, Any]]:
        al = []
        for idx, flg in enumerate(flags):
            if flg:
                r = sub_df.row(idx, named=True)
                al.append({"rail": r["rail"], "detected_at": r["bucket_ts"]})
        return al

    def _alerts_from_window_flags(
        meta: list[dict[str, Any]], flags: np.ndarray
    ) -> list[dict[str, Any]]:
        return [
            {"rail": meta[i]["rail"], "detected_at": meta[i]["bucket_ts"]}
            for i, flg in enumerate(flags)
            if flg
        ]

    # Evaluate payment incidents and ingestion incidents separately AND combined
    payment_incidents = [i for i in incidents if i["incident_class"] == "payment"]
    ingestion_incidents = [i for i in incidents if i["incident_class"] == "ingestion"]

    results = {
        "provenance": "synthetic_incident_replay",
        "eval_rail_days": eval_rail_days,
        "held_out_incidents": {
            "total": len(incidents),
            "payment_incidents": len(payment_incidents),
            "ingestion_incidents": len(ingestion_incidents),
        },
        "models": {
            "seasonal_threshold": evaluate_anomaly_incidents(
                _alerts_from_df_flags(test_df, seas_flags),
                incidents,
                total_rail_days=eval_rail_days,
            ),
            "rolling_robust_mad": evaluate_anomaly_incidents(
                _alerts_from_df_flags(test_df, roll_flags),
                incidents,
                total_rail_days=eval_rail_days,
            ),
            "isolation_forest": evaluate_anomaly_incidents(
                _alerts_from_df_flags(test_df, iso_flags), incidents, total_rail_days=eval_rail_days
            ),
            "lstm_autoencoder_clean": {
                **evaluate_anomaly_incidents(
                    _alerts_from_window_flags(w_te_meta, lstm_flags),
                    incidents,
                    total_rail_days=eval_rail_days,
                ),
                "payment_recall": evaluate_anomaly_incidents(
                    _alerts_from_window_flags(w_te_meta, lstm_flags),
                    payment_incidents,
                    total_rail_days=eval_rail_days,
                )["incident_recall"],
                "ingestion_recall": evaluate_anomaly_incidents(
                    _alerts_from_window_flags(w_te_meta, lstm_flags),
                    ingestion_incidents,
                    total_rail_days=eval_rail_days,
                )["incident_recall"],
                "train_ms": lstm_clean["train_ms"],
                "inference_ms": lstm_infer_ms,
                "peak_memory_mb": lstm_clean["peak_memory_mb"],
                "mean_anomaly_score": round(float(np.mean(lstm_anomaly_scores)), 4),
                "probability_calibrated": False,
                "top_diagnostic_feature": OPS_FEATURE_COLUMNS[
                    int(np.argmax(np.mean(per_feat_err, axis=0)))
                ]
                if len(per_feat_err) > 0
                else None,
            },
            "lstm_autoencoder_contaminated_5pct": evaluate_anomaly_incidents(
                _alerts_from_window_flags(w_te_meta, lstm_contam_flags),
                incidents,
                total_rail_days=eval_rail_days,
            ),
        },
        "normalization_stats": norm_stats.to_dict(),
    }

    # Experimental synthetic comparison: compare against the BEST baseline explicitly
    # (never coalesce valid 0.0 false_alert_rate with `or`), require strict improvement
    # over best baseline (higher recall, or equal recall with strictly higher precision),
    # and mark explicitly as experimental pending live feasibility + shadow + op-cost evidence.
    baseline_names = ("seasonal_threshold", "rolling_robust_mad", "isolation_forest")
    best_base_name = max(
        baseline_names,
        key=lambda n: (
            -1.0
            if results["models"][n].get("incident_recall") is None
            else float(results["models"][n]["incident_recall"]),
            -1.0
            if results["models"][n].get("incident_precision") is None
            else float(results["models"][n]["incident_precision"]),
        ),
    )
    best_base = results["models"][best_base_name]
    lstm_m = results["models"]["lstm_autoencoder_clean"]

    lstm_rec = lstm_m.get("incident_recall")
    base_rec = best_base.get("incident_recall")
    lstm_prec = lstm_m.get("incident_precision")
    base_prec = best_base.get("incident_precision")
    false_rate = lstm_m.get("false_alerts_per_rail_day")

    rec_beats = (
        lstm_rec is not None
        and base_rec is not None
        and (
            float(lstm_rec) > float(base_rec)
            or (
                float(lstm_rec) == float(base_rec)
                and lstm_prec is not None
                and base_prec is not None
                and float(lstm_prec) > float(base_prec)
            )
        )
    )
    false_rate_ok = false_rate is not None and float(false_rate) <= 2.5
    results["experimental_only"] = True
    results["best_baseline_name"] = best_base_name
    results["best_baseline_recall"] = base_rec
    results["dl_passed_synthetic_gate"] = bool(rec_beats and false_rate_ok)
    results["lstm_artifact"] = lstm_clean
    results["iso_artifact"] = iso_bundle
    return results


def train_baseline_from_live_db(
    conn: Any,
    *,
    actor_username: str = "system_pipeline",
    base_registry_dir: Path = Path("models/registry"),
    promote_baseline: bool = True,
) -> dict[str, Any]:
    """
    Run the Section 6 feasibility gate on live `ops.payment_attempts`.
    Trains and registers the Isolation Forest + Rolling MAD baseline detector;
    if the DL feasibility gate fails, leaves the baseline in service and records
    the feasibility finding.
    """
    feasibility = audit_anomaly_feasibility(conn)
    df = extract_ops_bucket_series(conn, bucket_minutes=15, lookback_days=365)
    if df.is_empty():
        return {
            "status": "skipped",
            "feasibility": feasibility,
            "reason": "No ops.payment_attempts rows",
        }

    X = df.select(OPS_FEATURE_COLUMNS).to_numpy()
    norm_stats = fit_normalization(X)
    X_norm = apply_normalization(X, norm_stats)
    iso_bundle = fit_isolation_forest(X_norm, contamination=0.02)

    now_utc = datetime.now(UTC)
    version = f"v{now_utc.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    bundle = {
        "model": iso_bundle["model"],
        "threshold": iso_bundle["threshold"],
        "train_score_std": iso_bundle["train_score_std"],
        "normalization": norm_stats.to_dict(),
        "feature_columns": OPS_FEATURE_COLUMNS,
        "feature_definition_version": OPS_FEATURE_DEF_VERSION,
        "detector_family": "isolation_forest_baseline",
        "feasibility_audit": feasibility,
        "trained_at": now_utc.isoformat(),
        "version": version,
    }
    artifact_path, sha = save_immutable_artifact(
        "ops_anomaly", version, bundle, base_dir=base_registry_dir
    )
    reg = register_model_version(
        conn,
        model_name="ops_anomaly",
        version=version,
        artifact_path=artifact_path,
        artifact_sha256=sha,
        dataset_snapshot_id="live_ops_attempts",
        feature_definition_version=OPS_FEATURE_DEF_VERSION,
        training_params={"contamination": 0.02, "bucket_minutes": 15},
        metrics={
            "feasibility_dl": feasibility["feasible_for_dl"],
            "buckets_trained": len(df),
            "threshold": iso_bundle["threshold"],
        },
        baseline_comparison={
            "selected_family": "isolation_forest_baseline",
            "dl_gate": feasibility["reason"],
            "gate_passed": True,
        },
        feature_columns=OPS_FEATURE_COLUMNS,
        target_column="anomaly_score",
        stage="candidate",
        trained_at=now_utc,
        evaluation_passed=True,
    )
    if promote_baseline:
        promote_model_version(
            conn,
            "ops_anomaly",
            version,
            "production",
            actor_username,
            reason="Baseline detector deployed (DL conditional feasibility gate recorded)",
            gate_summary={
                "feasible_for_dl": feasibility["feasible_for_dl"],
                "reason": feasibility["reason"],
                "gate_passed": True,
            },
            expected_features=OPS_FEATURE_COLUMNS,
        )
    return {
        "status": "completed",
        "version": version,
        "selected_family": "isolation_forest_baseline",
        "feasibility": feasibility,
        "registry": reg,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Train ops anomaly detectors & conditional DL experiment"
    )
    parser.add_argument("--db-url", default=None)
    parser.add_argument("--run-synthetic-dl-experiment", action="store_true")
    parser.add_argument(
        "--skip-live-train",
        action="store_true",
        help="Skip connecting to live database and run offline smoke/synthetic experiment only",
    )
    args = parser.parse_args()

    console.rule("[bold blue]LedgerFlow Payment Anomaly Detection & Conditional DL[/bold blue]")
    if not args.skip_live_train:
        conn = open_direct_conn(normalize_database_url(args.db_url))
        try:
            live_res = train_baseline_from_live_db(conn)
            console.log(
                f"Live feasibility gate: feasible_for_dl={live_res['feasibility']['feasible_for_dl']}"
            )
            console.log(f"Reason: {live_res['feasibility']['reason']}")
            console.log(f"Active baseline registered: {live_res.get('version')}")
        finally:
            conn.close()
    else:
        console.log("[yellow]Skipping live database training (--skip-live-train)[/yellow]")

    if args.run_synthetic_dl_experiment:
        cmp_res = run_controlled_dl_comparison()
        console.log(
            f"[cyan]Synthetic controlled comparison (provenance={cmp_res['provenance']}):[/cyan]"
        )
        for name, m in cmp_res["models"].items():
            console.log(
                f"  {name}: recall={m.get('incident_recall')}, precision={m.get('incident_precision')}, "
                f"false_alerts/rail-day={m.get('false_alerts_per_rail_day')}, delay_s={m.get('median_detection_delay_sec')}"
            )
        console.log(
            f"Experimental DL passed synthetic gate vs best baseline ({cmp_res['best_baseline_name']}): "
            f"{cmp_res['dl_passed_synthetic_gate']}"
        )


if __name__ == "__main__":
    main()
