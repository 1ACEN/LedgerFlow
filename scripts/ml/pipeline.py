"""
LedgerFlow: Shared ML Lifecycle Pipeline

Implements the Phase 3 stage machine:
    extract -> validate -> train -> evaluate -> compare -> register -> shadow -> canary -> promote

Includes:
  - Data-quality incident gate and retraining cooldown / concurrency limits
  - Point-in-time feature extraction & immutable feature snapshots
  - Calibration + simple-baseline + champion comparison on identical held-out periods
  - Rolling-origin evaluation for cash forecasting (1w / 4w / 13w cumulative checks)
  - Immutable artifact registration, validation-before-swap, and gated promotion
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import xgboost as xgb
from sklearn.isotonic import IsotonicRegression
from sklearn.model_selection import TimeSeriesSplit

from scripts.db.connection import copy_upsert_dataframe, normalize_database_url, open_direct_conn
from scripts.ml.evaluate import (
    enforce_quantile_ordering,
    evaluate_forecast_series,
    evaluate_retry_predictions,
)
from scripts.ml.features import (
    CARD_BRAND_MAP,
    CARD_FUNDING_MAP,
    DECLINE_CODE_MAP,
    FORECAST_FEATURE_DEF_VERSION,
    HARD_DECLINE_CODES,
    RETRY_FEATURE_COLUMNS,
    RETRY_FEATURE_DEF_VERSION,
    extract_forecast_features_pit,
    extract_retry_dataset_pit,
    persist_feature_snapshot,
    transform_retry_features,
)
from scripts.ml.registry import (
    ArtifactValidationError,
    ModelServingCache,
    promote_model_version,
    register_model_version,
    save_immutable_artifact,
    validate_and_load_artifact,
)


def check_data_quality_gate(
    conn: Any,
    *,
    max_quarantine_ratio: float = 0.15,
) -> tuple[bool, str | None, dict[str, Any]]:
    """
    Evaluate data-quality incidents before triggering retraining.
    Blocks training if transactions contain corrupted amounts/FX or if inbox
    quarantine rate exceeds threshold.
    """
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE amount < 0 OR currency IS NULL OR fx_rate <= 0) AS corrupt_rows
        FROM transactions
        """
    ).fetchone()
    total_tx = int(row[0] or 0) if row else 0
    corrupt_rows = int(row[1] or 0) if row else 0

    inbox_row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_events,
            COUNT(*) FILTER (WHERE processing_state = 'quarantined') AS quarantined_events
        FROM event_inbox
        """
    ).fetchone()
    total_events = int(inbox_row[0] or 0) if inbox_row else 0
    quarantined_events = int(inbox_row[1] or 0) if inbox_row else 0
    quarantine_ratio = (quarantined_events / total_events) if total_events > 0 else 0.0

    details = {
        "total_transactions": total_tx,
        "corrupt_rows": corrupt_rows,
        "inbox_events": total_events,
        "quarantined_events": quarantined_events,
        "quarantine_ratio": round(quarantine_ratio, 4),
    }

    if total_tx == 0:
        return False, "No transactions available in ledger", details
    if corrupt_rows > 0:
        return (
            False,
            f"Data quality gate failed: {corrupt_rows} corrupted transaction rows (negative amount or invalid FX/currency)",
            details,
        )
    if total_events >= 5 and quarantine_ratio > max_quarantine_ratio:
        return (
            False,
            f"Data quality gate failed: event_inbox quarantine ratio {quarantine_ratio:.2%} > {max_quarantine_ratio:.2%}",
            details,
        )

    return True, None, details


def check_retrain_budget(
    conn: Any,
    model_name: str,
    *,
    cooldown_minutes: int = 30,
    max_concurrent: int = 1,
    exclude_run_id: str | None = None,
) -> tuple[bool, str | None]:
    """Enforce concurrency ceilings and cooldowns between retraining runs."""
    running = conn.execute(
        "SELECT COUNT(*) FROM ml.pipeline_runs WHERE model_name = %s AND status = 'running' AND run_id IS DISTINCT FROM %s",
        [model_name, exclude_run_id],
    ).fetchone()[0]
    if int(running or 0) >= max_concurrent:
        return (
            False,
            f"Concurrency limit reached: {running} active pipeline run(s) for '{model_name}'",
        )

    if cooldown_minutes > 0:
        recent = conn.execute(
            """
            SELECT completed_at
            FROM ml.pipeline_runs
            WHERE model_name = %s
              AND status = 'completed'
              AND completed_at >= %s
            ORDER BY completed_at DESC
            LIMIT 1
            """,
            [model_name, datetime.now(UTC) - timedelta(minutes=cooldown_minutes)],
        ).fetchone()
        if recent:
            return False, f"Cooldown active for '{model_name}' (last completed at {recent[0]})"

    return True, None


def _start_pipeline_run(
    conn: Any,
    model_name: str,
    feature_def_version: str,
) -> str:
    run_id = f"run_{model_name}_{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO ml.pipeline_runs (
            run_id, model_name, stage, status, feature_definition_version
        )
        VALUES (%s, %s, 'extract', 'running', %s)
        """,
        [run_id, model_name, feature_def_version],
    )
    return run_id


def _update_pipeline_run(
    conn: Any,
    run_id: str,
    *,
    stage: str,
    status: str,
    candidate_version: str | None = None,
    dataset_snapshot_id: str | None = None,
    failure_reason: str | None = None,
    stage_timings: dict[str, float] | None = None,
    metrics: dict[str, Any] | None = None,
    completed: bool = False,
) -> None:
    conn.execute(
        """
        UPDATE ml.pipeline_runs
        SET stage = %s,
            status = %s,
            candidate_version = COALESCE(%s, candidate_version),
            dataset_snapshot_id = COALESCE(%s, dataset_snapshot_id),
            failure_reason = %s,
            stage_timings_json = COALESCE(%s::jsonb, stage_timings_json),
            metrics_json = COALESCE(%s::jsonb, metrics_json),
            completed_at = CASE WHEN %s THEN NOW() ELSE completed_at END
        WHERE run_id = %s
        """,
        [
            stage,
            status,
            candidate_version,
            dataset_snapshot_id,
            failure_reason,
            json.dumps(stage_timings) if stage_timings is not None else None,
            json.dumps(metrics) if metrics is not None else None,
            completed,
            run_id,
        ],
    )


def run_retry_pipeline(
    conn: Any,
    *,
    actor_username: str = "system_pipeline",
    cooldown_minutes: int = 0,
    min_rows: int = 40,
    base_registry_dir: Path = Path("models/registry"),
    target_stage: str = "shadow",
    random_seed: int = 42,
) -> dict[str, Any]:
    """
    Execute full Retry Scoring lifecycle:
    extract -> validate -> train -> evaluate -> compare -> register -> shadow/canary/promote.
    """
    run_id = _start_pipeline_run(conn, "decline_retry", RETRY_FEATURE_DEF_VERSION)
    timings: dict[str, float] = {}

    ok_budget, budget_reason = check_retrain_budget(
        conn, "decline_retry", cooldown_minutes=cooldown_minutes, exclude_run_id=run_id
    )
    if not ok_budget:
        _update_pipeline_run(
            conn,
            run_id,
            stage="validate",
            status="blocked",
            failure_reason=budget_reason,
            completed=True,
        )
        return {"run_id": run_id, "status": "blocked", "reason": budget_reason}

    ok_dq, dq_reason, dq_details = check_data_quality_gate(conn)
    if not ok_dq:
        _update_pipeline_run(
            conn,
            run_id,
            stage="validate",
            status="blocked",
            failure_reason=dq_reason,
            metrics={"data_quality": dq_details},
            completed=True,
        )
        return {
            "run_id": run_id,
            "status": "blocked",
            "reason": dq_reason,
            "data_quality": dq_details,
        }

    try:
        t0 = time.perf_counter()
        raw_df, cutoff_at = extract_retry_dataset_pit(conn, mature_only=True, maturity_days=7)
        snap = persist_feature_snapshot(
            conn,
            "decline_retry",
            RETRY_FEATURE_DEF_VERSION,
            cutoff_at,
            datetime.now(UTC),
            raw_df,
            snapshot_dir=base_registry_dir / "snapshots",
        )
        timings["extract_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

        if len(raw_df) < min_rows:
            reason = f"Insufficient mature retry samples: got {len(raw_df)}, need >= {min_rows}"
            _update_pipeline_run(
                conn,
                run_id,
                stage="validate",
                status="failed",
                dataset_snapshot_id=snap["snapshot_id"],
                failure_reason=reason,
                stage_timings=timings,
                completed=True,
            )
            return {"run_id": run_id, "status": "failed", "reason": reason}

        # Time-ordered split: 60% train, 20% val (calibration + early stop), 20% held-out test
        n = len(raw_df)
        train_end = int(n * 0.6)
        val_end = int(n * 0.8)
        train_raw = raw_df[:train_end]
        val_raw = raw_df[train_end:val_end]
        test_raw = raw_df[val_end:]

        # Fit preprocessing thresholds on train ONLY
        train_df, high_amt_thresh = transform_retry_features(train_raw, high_amount_threshold=None)
        val_df, _ = transform_retry_features(val_raw, high_amount_threshold=high_amt_thresh)
        test_df, _ = transform_retry_features(test_raw, high_amount_threshold=high_amt_thresh)

        X_train = train_df.select(RETRY_FEATURE_COLUMNS).to_numpy()
        y_train = train_df["target"].to_numpy()
        X_val = val_df.select(RETRY_FEATURE_COLUMNS).to_numpy()
        y_val = val_df["target"].to_numpy()
        X_test = test_df.select(RETRY_FEATURE_COLUMNS).to_numpy()
        y_test = test_df["target"].to_numpy()

        if len(np.unique(y_train)) < 2:
            reason = "Training split has single class; cannot fit binary retry classifier"
            _update_pipeline_run(
                conn,
                run_id,
                stage="validate",
                status="failed",
                dataset_snapshot_id=snap["snapshot_id"],
                failure_reason=reason,
                stage_timings=timings,
                completed=True,
            )
            return {"run_id": run_id, "status": "failed", "reason": reason}

        # Train XGBoost candidate
        _update_pipeline_run(
            conn, run_id, stage="train", status="running", dataset_snapshot_id=snap["snapshot_id"]
        )
        t1 = time.perf_counter()
        params = {
            "objective": "binary:logistic",
            "eval_metric": ["auc", "aucpr", "logloss"],
            "eta": 0.05,
            "max_depth": 5,
            "min_child_weight": 5,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "reg_alpha": 0.1,
            "reg_lambda": 1.0,
            "scale_pos_weight": float((y_train == 0).sum() / max((y_train == 1).sum(), 1)),
            "seed": random_seed,
            "nthread": 1,
            "verbosity": 0,
        }
        dtrain = xgb.DMatrix(X_train, label=y_train, feature_names=RETRY_FEATURE_COLUMNS)
        dval = xgb.DMatrix(X_val, label=y_val, feature_names=RETRY_FEATURE_COLUMNS)
        dtest = xgb.DMatrix(X_test, label=y_test, feature_names=RETRY_FEATURE_COLUMNS)

        model = xgb.train(
            params,
            dtrain,
            num_boost_round=400,
            evals=[(dtrain, "train"), (dval, "val")],
            early_stopping_rounds=30,
            verbose_eval=False,
        )

        # Fit probability calibrator on validation split if both classes present
        raw_val_probs = model.predict(dval, iteration_range=(0, model.best_iteration + 1))
        calibrator: IsotonicRegression | None = None
        if len(np.unique(y_val)) >= 2:
            calibrator = IsotonicRegression(out_of_bounds="clip")
            calibrator.fit(raw_val_probs, y_val)

        raw_test_probs = model.predict(dtest, iteration_range=(0, model.best_iteration + 1))
        cal_test_probs = (
            calibrator.predict(raw_test_probs) if calibrator is not None else raw_test_probs
        )
        timings["train_ms"] = round((time.perf_counter() - t1) * 1000.0, 2)

        # Evaluate on preserved held-out test set
        t2 = time.perf_counter()
        test_metrics = evaluate_retry_predictions(
            y_test,
            cal_test_probs,
            test_df["amount_usd"].to_numpy(),
            test_df["decline_code"].to_list(),
        )
        timings["evaluate_ms"] = round((time.perf_counter() - t2) * 1000.0, 2)

        # Compare against strongest baseline & active production champion on identical held-out test set
        champion_net_usd: float | None = None
        champion_version: str | None = None
        prod_row = conn.execute(
            "SELECT version, artifact_path, artifact_sha256, feature_columns FROM ml.model_versions WHERE model_name = 'decline_retry' AND stage = 'production' LIMIT 1"
        ).fetchone()
        if prod_row and list(prod_row[3] or []) == RETRY_FEATURE_COLUMNS:
            try:
                champ_bundle = validate_and_load_artifact(
                    prod_row[1],
                    expected_sha256=prod_row[2],
                    expected_features=RETRY_FEATURE_COLUMNS,
                )
                champ_X_df, _ = transform_retry_features(
                    test_raw,
                    high_amount_threshold=float(champ_bundle.get("high_amount_threshold", 500.0)),
                )
                champ_X = champ_X_df.select(RETRY_FEATURE_COLUMNS).to_numpy()
                champ_dmat = xgb.DMatrix(champ_X, feature_names=RETRY_FEATURE_COLUMNS)
                champ_raw = champ_bundle["model"].predict(champ_dmat)
                champ_cal = champ_bundle.get("calibrator")
                champ_probs = champ_cal.predict(champ_raw) if champ_cal is not None else champ_raw
                champ_metrics = evaluate_retry_predictions(
                    y_test,
                    np.clip(champ_probs, 0.0, 1.0),
                    test_df["amount_usd"].to_numpy(),
                    test_df["decline_code"].to_list(),
                )
                champion_net_usd = float(champ_metrics["model_policy_net_recovery_usd"])
                champion_version = str(prod_row[0])
            except Exception as exc:
                raise ArtifactValidationError(f"Retry champion comparison failed: {exc}") from exc

        beats_simple = (
            test_metrics["model_policy_net_recovery_usd"]
            >= test_metrics["simple_policy_net_recovery_usd"]
        )
        beats_champion = prod_row is None or (
            champion_net_usd is not None
            and test_metrics["model_policy_net_recovery_usd"] >= champion_net_usd
        )
        roc_ok = test_metrics.get("roc_auc") is None or float(test_metrics["roc_auc"]) >= 0.50
        gate_passed = bool(beats_simple and beats_champion and roc_ok)
        baseline_cmp = {
            "simple_policy_net_usd": test_metrics["simple_policy_net_recovery_usd"],
            "champion_version": champion_version,
            "champion_net_usd": champion_net_usd,
            "model_policy_net_usd": test_metrics["model_policy_net_recovery_usd"],
            "incremental_net_usd": test_metrics["incremental_net_recovery_usd"],
            "beats_simple_baseline": beats_simple,
            "beats_champion": beats_champion,
            "gate_passed": gate_passed,
        }

        now_utc = datetime.now(UTC)
        version = f"v{now_utc.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        bundle = {
            "model": model,
            "calibrator": calibrator,
            "feature_columns": RETRY_FEATURE_COLUMNS,
            "feature_definition_version": RETRY_FEATURE_DEF_VERSION,
            "decline_code_mapping": DECLINE_CODE_MAP,
            "card_brand_mapping": CARD_BRAND_MAP,
            "card_funding_mapping": CARD_FUNDING_MAP,
            "high_amount_threshold": high_amt_thresh,
            "thresholds": {"retry_1h": 0.75, "retry_24h": 0.55, "retry_72h": 0.35},
            "metrics": test_metrics,
            "baseline_comparison": baseline_cmp,
            "trained_at": now_utc.isoformat(),
            "version": version,
            "dataset_snapshot_id": snap["snapshot_id"],
            "event_cutoff": cutoff_at.isoformat(),
        }

        artifact_path, artifact_sha = save_immutable_artifact(
            "decline_retry", version, bundle, base_dir=base_registry_dir
        )

        reg = register_model_version(
            conn,
            model_name="decline_retry",
            version=version,
            artifact_path=artifact_path,
            artifact_sha256=artifact_sha,
            dataset_snapshot_id=snap["snapshot_id"],
            feature_definition_version=RETRY_FEATURE_DEF_VERSION,
            training_params=params,
            metrics=test_metrics,
            baseline_comparison=baseline_cmp,
            feature_columns=RETRY_FEATURE_COLUMNS,
            target_column="succeeded_on_retry",
            stage="candidate",
            trained_at=now_utc,
            evaluation_passed=gate_passed,
        )

        promoted = None
        if target_stage in ("shadow", "canary") or (target_stage == "production" and gate_passed):
            promoted = promote_model_version(
                conn,
                "decline_retry",
                version,
                target_stage,
                actor_username,
                reason="Pipeline evaluation complete",
                gate_summary=baseline_cmp,
                expected_features=RETRY_FEATURE_COLUMNS,
            )

        _update_pipeline_run(
            conn,
            run_id,
            stage=target_stage if promoted else "register",
            status="completed",
            candidate_version=version,
            dataset_snapshot_id=snap["snapshot_id"],
            stage_timings=timings,
            metrics={"test": test_metrics, "baseline_comparison": baseline_cmp},
            completed=True,
        )
        return {
            "run_id": run_id,
            "status": "completed",
            "version": version,
            "registry": reg,
            "promoted": promoted,
            "test_metrics": test_metrics,
            "baseline_comparison": baseline_cmp,
            "gate_passed": gate_passed,
        }
    except Exception as exc:
        _update_pipeline_run(
            conn,
            run_id,
            stage="failed",
            status="failed",
            failure_reason=f"{type(exc).__name__}: {exc}",
            stage_timings=timings,
            completed=True,
        )
        raise


def run_forecast_pipeline(
    conn: Any,
    *,
    actor_username: str = "system_pipeline",
    cooldown_minutes: int = 0,
    lookback_days: int = 365,
    base_registry_dir: Path = Path("models/registry"),
    target_stage: str = "shadow",
    random_seed: int = 42,
) -> dict[str, Any]:
    """
    Execute full Cash Forecast lifecycle with rolling-origin TimeSeriesSplit,
    7-day seasonal naive baseline comparison, quantile ordering check, and
    1w/4w/13w cumulative cash interval evaluation.
    """
    run_id = _start_pipeline_run(conn, "cash_forecast", FORECAST_FEATURE_DEF_VERSION)
    timings: dict[str, float] = {}

    ok_budget, budget_reason = check_retrain_budget(
        conn, "cash_forecast", cooldown_minutes=cooldown_minutes, exclude_run_id=run_id
    )
    if not ok_budget:
        _update_pipeline_run(
            conn,
            run_id,
            stage="validate",
            status="blocked",
            failure_reason=budget_reason,
            completed=True,
        )
        return {"run_id": run_id, "status": "blocked", "reason": budget_reason}

    ok_dq, dq_reason, dq_details = check_data_quality_gate(conn)
    if not ok_dq:
        _update_pipeline_run(
            conn,
            run_id,
            stage="validate",
            status="blocked",
            failure_reason=dq_reason,
            metrics={"data_quality": dq_details},
            completed=True,
        )
        return {
            "run_id": run_id,
            "status": "blocked",
            "reason": dq_reason,
            "data_quality": dq_details,
        }

    try:
        t0 = time.perf_counter()
        df, feature_cols, cutoff_date = extract_forecast_features_pit(
            conn, lookback_days=lookback_days
        )
        cutoff_dt = datetime.combine(cutoff_date, datetime.max.time(), tzinfo=UTC)
        snap = persist_feature_snapshot(
            conn,
            "cash_forecast",
            FORECAST_FEATURE_DEF_VERSION,
            cutoff_dt,
            datetime.now(UTC),
            df,
            snapshot_dir=base_registry_dir / "snapshots",
        )
        timings["extract_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

        X_all = df.select(feature_cols).to_numpy()
        y_all = df["target_net_flow_1d"].to_numpy()
        baseline_all = df["net_flow_lag_7d"].to_numpy()

        # Preserve final 28 days as held-out test set
        test_len = min(28, max(7, len(df) // 5))
        dev_len = len(df) - test_len
        X_dev, y_dev = X_all[:dev_len], y_all[:dev_len]
        X_test, y_test = X_all[dev_len:], y_all[dev_len:]
        b_test = baseline_all[dev_len:]

        # Rolling origins across development set
        _update_pipeline_run(
            conn, run_id, stage="train", status="running", dataset_snapshot_id=snap["snapshot_id"]
        )
        t1 = time.perf_counter()
        n_splits = min(3, max(2, dev_len // 15))
        tscv = TimeSeriesSplit(n_splits=n_splits, gap=1)
        rolling_maes: list[float] = []
        rolling_base_maes: list[float] = []

        base_params = {
            "objective": "quantile",
            "metric": "quantile",
            "boosting_type": "gbdt",
            "num_leaves": 31,
            "learning_rate": 0.05,
            "feature_fraction": 0.8,
            "min_child_samples": 10,
            "n_estimators": 300,
            "verbose": -1,
            "random_state": random_seed,
            "n_jobs": 1,
        }

        for tr_idx, va_idx in tscv.split(X_dev):
            p50_cv = lgb.train(
                {**base_params, "alpha": 0.5},
                lgb.Dataset(X_dev[tr_idx], label=y_dev[tr_idx], feature_name=feature_cols),
                num_boost_round=150,
            )
            preds_cv = p50_cv.predict(X_dev[va_idx])
            rolling_maes.append(float(np.mean(np.abs(y_dev[va_idx] - preds_cv))))
            rolling_base_maes.append(float(np.mean(np.abs(y_dev[va_idx] - baseline_all[va_idx]))))

        # Fit final P10 / P50 / P90 models on full dev window (using last 20% of dev as early-stop val)
        es_idx = max(10, int(dev_len * 0.8))
        models: dict[str, lgb.Booster] = {}
        for q_name, alpha in [("p10", 0.1), ("p50", 0.5), ("p90", 0.9)]:
            tr_ds = lgb.Dataset(X_dev[:es_idx], label=y_dev[:es_idx], feature_name=feature_cols)
            va_ds = lgb.Dataset(
                X_dev[es_idx:], label=y_dev[es_idx:], feature_name=feature_cols, reference=tr_ds
            )
            models[q_name] = lgb.train(
                {**base_params, "alpha": alpha},
                tr_ds,
                valid_sets=[va_ds],
                callbacks=[lgb.early_stopping(30), lgb.log_evaluation(0)],
            )
        timings["train_ms"] = round((time.perf_counter() - t1) * 1000.0, 2)

        t2 = time.perf_counter()
        raw_p10 = models["p10"].predict(X_test)
        raw_p50 = models["p50"].predict(X_test)
        raw_p90 = models["p90"].predict(X_test)
        test_metrics = evaluate_forecast_series(
            y_test, raw_p10, raw_p50, raw_p90, b_test, horizons=(7, 28, 91)
        )
        test_metrics["rolling_origin_mae_mean_usd"] = round(float(np.mean(rolling_maes)), 2)
        test_metrics["rolling_origin_baseline_mae_mean_usd"] = round(
            float(np.mean(rolling_base_maes)), 2
        )
        test_metrics["rolling_origins_count"] = len(rolling_maes)
        timings["evaluate_ms"] = round((time.perf_counter() - t2) * 1000.0, 2)

        # Compare against seasonal baseline & active production champion on identical held-out test set
        champion_mae_usd: float | None = None
        champion_version: str | None = None
        prod_row = conn.execute(
            "SELECT version, artifact_path, artifact_sha256, feature_columns FROM ml.model_versions WHERE model_name = 'cash_forecast' AND stage = 'production' LIMIT 1"
        ).fetchone()
        if prod_row and list(prod_row[3] or []) == feature_cols:
            try:
                champ_bundle = validate_and_load_artifact(
                    prod_row[1],
                    expected_sha256=prod_row[2],
                    expected_features=feature_cols,
                )
                champ_p50 = champ_bundle["models"]["p50"].predict(X_test)
                champion_mae_usd = round(float(np.mean(np.abs(y_test - champ_p50))), 2)
                champion_version = str(prod_row[0])
            except Exception as exc:
                raise ArtifactValidationError(
                    f"Forecast champion comparison failed: {exc}"
                ) from exc

        strongest_baseline_mae = float(test_metrics["seasonal_baseline_mae_usd"])
        beats_baseline = float(test_metrics["daily_mae_usd"]) <= strongest_baseline_mae
        beats_champion = prod_row is None or (
            champion_mae_usd is not None
            and float(test_metrics["daily_mae_usd"]) <= champion_mae_usd
        )
        coverage_ok = (
            test_metrics.get("daily_interval_coverage") is not None
            and 0.75 <= float(test_metrics["daily_interval_coverage"]) <= 0.95
        )
        gate_passed = bool(beats_baseline and beats_champion and coverage_ok)
        baseline_cmp = {
            "model_mae_usd": test_metrics["daily_mae_usd"],
            "seasonal_baseline_mae_usd": test_metrics["seasonal_baseline_mae_usd"],
            "champion_version": champion_version,
            "champion_mae_usd": champion_mae_usd,
            "rolling_origin_mae_usd": test_metrics["rolling_origin_mae_mean_usd"],
            "beats_baseline": beats_baseline,
            "beats_champion": beats_champion,
            "gate_passed": gate_passed,
        }

        now_utc = datetime.now(UTC)
        version = f"v{now_utc.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        bundle = {
            "models": models,
            "feature_columns": feature_cols,
            "feature_definition_version": FORECAST_FEATURE_DEF_VERSION,
            "metrics": test_metrics,
            "baseline_comparison": baseline_cmp,
            "trained_at": now_utc.isoformat(),
            "version": version,
            "lookback_days": lookback_days,
            "dataset_snapshot_id": snap["snapshot_id"],
            "event_cutoff": cutoff_dt.isoformat(),
        }

        artifact_path, artifact_sha = save_immutable_artifact(
            "cash_forecast", version, bundle, base_dir=base_registry_dir
        )

        reg = register_model_version(
            conn,
            model_name="cash_forecast",
            version=version,
            artifact_path=artifact_path,
            artifact_sha256=artifact_sha,
            dataset_snapshot_id=snap["snapshot_id"],
            feature_definition_version=FORECAST_FEATURE_DEF_VERSION,
            training_params=base_params,
            metrics=test_metrics,
            baseline_comparison=baseline_cmp,
            feature_columns=feature_cols,
            target_column="target_net_flow_1d",
            stage="candidate",
            trained_at=now_utc,
            evaluation_passed=gate_passed,
        )

        promoted = None
        if target_stage in ("shadow", "canary") or (target_stage == "production" and gate_passed):
            promoted = promote_model_version(
                conn,
                "cash_forecast",
                version,
                target_stage,
                actor_username,
                reason="Pipeline rolling-origin evaluation complete",
                gate_summary=baseline_cmp,
                expected_features=feature_cols,
            )

        _update_pipeline_run(
            conn,
            run_id,
            stage=target_stage if promoted else "register",
            status="completed",
            candidate_version=version,
            dataset_snapshot_id=snap["snapshot_id"],
            stage_timings=timings,
            metrics={"test": test_metrics, "baseline_comparison": baseline_cmp},
            completed=True,
        )
        return {
            "run_id": run_id,
            "status": "completed",
            "version": version,
            "registry": reg,
            "promoted": promoted,
            "test_metrics": test_metrics,
            "baseline_comparison": baseline_cmp,
            "gate_passed": gate_passed,
        }
    except Exception as exc:
        _update_pipeline_run(
            conn,
            run_id,
            stage="failed",
            status="failed",
            failure_reason=f"{type(exc).__name__}: {exc}",
            stage_timings=timings,
            completed=True,
        )
        raise


def score_retry_with_lineage(
    conn: Any,
    cache: ModelServingCache,
    *,
    limit: int = 200,
) -> dict[str, Any]:
    """
    Score recent declines using validated production model from `ModelServingCache`
    and attach `model_version`, `feature_version`, `event_cutoff`, and `scored_at`.
    """
    loaded = cache.load_production(conn, "decline_retry", expected_features=RETRY_FEATURE_COLUMNS)
    bundle = loaded["bundle"]
    model = bundle["model"]
    calibrator = bundle.get("calibrator")
    high_amt_thresh = float(bundle.get("high_amount_threshold", 500.0))

    raw_df, cutoff_at = extract_retry_dataset_pit(conn, mature_only=False)
    if raw_df.is_empty():
        return {"scored": 0, "model_version": loaded["version"]}

    raw_df = raw_df.tail(limit)
    feat_df, _ = transform_retry_features(raw_df, high_amount_threshold=high_amt_thresh)
    X = feat_df.select(RETRY_FEATURE_COLUMNS).to_numpy()
    dmat = xgb.DMatrix(X, feature_names=RETRY_FEATURE_COLUMNS)
    raw_probs = model.predict(dmat)
    probs = calibrator.predict(raw_probs) if calibrator is not None else raw_probs
    probs = np.clip(probs, 0.0, 1.0)

    now = datetime.now(UTC)
    rows = []
    for idx, r in enumerate(feat_df.iter_rows(named=True)):
        p = float(probs[idx])
        dc = str(r["decline_code"] or "")
        amt = float(r["amount_usd"] or 0.0)
        if dc in HARD_DECLINE_CODES or p < 0.35:
            action = "do_not_retry"
            retry_at = None
        elif p >= 0.75:
            action = "retry_1h"
            retry_at = now + timedelta(hours=1)
        elif p >= 0.55:
            action = "retry_24h"
            retry_at = now + timedelta(hours=24)
        else:
            action = "retry_72h"
            retry_at = now + timedelta(hours=72)

        rows.append(
            {
                "transaction_id": r["transaction_id"],
                "decline_code": dc,
                "card_brand": r["card_brand"],
                "card_funding": r["card_funding"],
                "amount_usd": amt,
                "occurred_hour": int(r["occurred_hour"]),
                "customer_id": r["customer_id"],
                "customer_retry_history": json.dumps(
                    {
                        "cust_declines_30d": int(r["cust_declines_30d"]),
                        "cust_successes_30d": int(r["cust_successes_30d"]),
                    }
                ),
                "retry_success_probability": round(p, 4),
                "recommended_action": action,
                "recommended_retry_at": retry_at,
                "expected_recovery_usd": round(amt * p, 2) if action != "do_not_retry" else 0.0,
                "model_version": loaded["version"],
                "feature_version": loaded["feature_definition_version"],
                "event_cutoff": cutoff_at,
                "scored_at": now,
            }
        )

    import polars as pl

    pred_df = pl.DataFrame(rows)
    copy_upsert_dataframe(conn, "ml.decline_predictions", pred_df, conflict_cols=["transaction_id"])
    return {
        "scored": len(rows),
        "model_version": loaded["version"],
        "feature_version": loaded["feature_definition_version"],
        "event_cutoff": cutoff_at.isoformat(),
        "scoring_time": now.isoformat(),
    }


def predict_cashflow_with_lineage(
    conn: Any,
    cache: ModelServingCache,
    *,
    horizon_days: int = 91,
) -> dict[str, Any]:
    """
    Produce quantile-ordered cash forecast predictions with full lineage metadata
    using validated production `cash_forecast` model.
    """
    loaded = cache.load_production(conn, "cash_forecast")
    bundle = loaded["bundle"]
    models = bundle["models"]
    feat_cols = list(bundle["feature_columns"])

    df, _, cutoff_date = extract_forecast_features_pit(
        conn, lookback_days=int(bundle.get("lookback_days", 365))
    )
    latest = df.tail(1)
    X_latest = latest.select(feat_cols).to_numpy()
    p10_d, p50_d, p90_d, _ = enforce_quantile_ordering(
        models["p10"].predict(X_latest),
        models["p50"].predict(X_latest),
        models["p90"].predict(X_latest),
    )

    return {
        "forecast_date": str(cutoff_date),
        "horizon_days": horizon_days,
        "daily_p10_net_flow_usd": round(float(p10_d[0]), 2),
        "daily_p50_net_flow_usd": round(float(p50_d[0]), 2),
        "daily_p90_net_flow_usd": round(float(p90_d[0]), 2),
        "model_version": loaded["version"],
        "feature_version": loaded["feature_definition_version"],
        "event_cutoff": cutoff_date.isoformat(),
        "scoring_time": datetime.now(UTC).isoformat(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Execute LedgerFlow governed ML pipelines")
    parser.add_argument("--db-url", default=None)
    parser.add_argument("--model", choices=["retry", "forecast", "both"], default="both")
    parser.add_argument(
        "--target-stage", choices=["shadow", "canary", "production"], default="shadow"
    )
    parser.add_argument("--actor", default="system_pipeline")
    parser.add_argument("--cooldown-minutes", type=int, default=0)
    parser.add_argument(
        "--require-gates",
        action="store_true",
        help="Exit non-zero if any evaluation gate fails or pipeline is blocked/failed",
    )
    args = parser.parse_args()

    url = normalize_database_url(args.db_url)
    conn = open_direct_conn(url)
    results: dict[str, Any] = {}
    failed = False
    try:
        if args.model in ("retry", "both"):
            res = run_retry_pipeline(
                conn,
                actor_username=args.actor,
                cooldown_minutes=args.cooldown_minutes,
                target_stage=args.target_stage,
            )
            results["decline_retry"] = res
            if (
                res.get("status") in ("blocked", "failed")
                or (args.require_gates or args.target_stage == "production")
                and not res.get("gate_passed")
            ):
                failed = True
        if args.model in ("forecast", "both"):
            res = run_forecast_pipeline(
                conn,
                actor_username=args.actor,
                cooldown_minutes=args.cooldown_minutes,
                target_stage=args.target_stage,
            )
            results["cash_forecast"] = res
            if (
                res.get("status") in ("blocked", "failed")
                or (args.require_gates or args.target_stage == "production")
                and not res.get("gate_passed")
            ):
                failed = True
        conn.commit()
    finally:
        conn.close()

    print(json.dumps(results, indent=2, default=str))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
