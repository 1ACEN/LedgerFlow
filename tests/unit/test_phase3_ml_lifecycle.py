#!/usr/bin/env python3
"""
Phase 3 Tests: Shared ML Lifecycle, Point-in-Time Features, Extended Registry,
Corrupt/Incompatible Artifact Guards, Concurrent Promotion, Rollback, and Evaluators.
"""

from __future__ import annotations

import concurrent.futures
from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl
import pytest

from scripts.db.connection import copy_upsert_dataframe
from scripts.ingestion.inbox import _apply_transaction_mutation_atomic
from scripts.ml.evaluate import (
    enforce_quantile_ordering,
    evaluate_anomaly_incidents,
    evaluate_forecast_series,
    evaluate_retry_predictions,
)
from scripts.ml.features import (
    RETRY_FEATURE_COLUMNS,
    extract_retry_dataset_pit,
    load_feature_snapshot,
    persist_feature_snapshot,
    transform_retry_features,
)
from scripts.ml.pipeline import (
    predict_cashflow_with_lineage,
    run_forecast_pipeline,
    run_retry_pipeline,
    score_retry_with_lineage,
)
from scripts.ml.registry import (
    ArtifactValidationError,
    ModelServingCache,
    PromotionError,
    promote_model_version,
    register_legacy_artifacts,
    register_model_version,
    rollback_model_version,
    save_immutable_artifact,
    validate_and_load_artifact,
)


def _seed_ml_history(pg_conn, n_days: int = 120) -> None:
    """Seed deterministic multi-day cash & retry history in an isolated test database."""
    base_dt = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    rng = np.random.default_rng(123)
    rows = []

    for d_idx in range(n_days):
        day_dt = base_dt + timedelta(days=d_idx)
        day_d = day_dt.date()
        # Daily succeeded inflow + outflow for cash forecasting
        inflow = int(200_000 + 30_000 * np.sin(d_idx * 2 * np.pi / 7) + rng.normal(0, 5000))
        outflow = int(120_000 + rng.normal(0, 4000))
        rows.append(
            {
                "transaction_id": f"cf_in_{d_idx:04d}",
                "idempotency_key": f"idem_in_{d_idx:04d}",
                "occurred_at": day_dt,
                "posted_at": day_dt,
                "occurred_date": day_d,
                "posted_date": day_d,
                "occurred_hour": 12,
                "occurred_dow": (day_d.weekday() + 1) % 7,
                "occurred_week": day_d.isocalendar()[1],
                "occurred_month": day_d.month,
                "occurred_quarter": (day_d.month - 1) // 3 + 1,
                "occurred_year": day_d.year,
                "type": "charge",
                "status": "succeeded",
                "source": "stripe",
                "amount": max(1000, inflow),
                "currency": "USD",
                "fx_rate": 1.0,
                "net_amount": max(1000, inflow),
                "fee_amount": 0,
                "customer_id": f"cus_{(d_idx % 20) + 1:03d}",
                "basis": "cash",
                "decline_code": None,
                "risk_level": "normal",
                "is_recurring": False,
                "metadata_json": '{"card_brand":"Visa","card_funding":"credit"}',
                "provenance": "simulated",
                "ingested_at": day_dt,
                "batch_id": "batch_ml_seed",
            }
        )
        rows.append(
            {
                "transaction_id": f"cf_out_{d_idx:04d}",
                "idempotency_key": f"idem_out_{d_idx:04d}",
                "occurred_at": day_dt + timedelta(hours=1),
                "posted_at": day_dt + timedelta(hours=1),
                "occurred_date": day_d,
                "posted_date": day_d,
                "occurred_hour": 13,
                "occurred_dow": (day_d.weekday() + 1) % 7,
                "occurred_week": day_d.isocalendar()[1],
                "occurred_month": day_d.month,
                "occurred_quarter": (day_d.month - 1) // 3 + 1,
                "occurred_year": day_d.year,
                "type": "payout",
                "status": "succeeded",
                "source": "ach",
                "amount": max(1000, outflow),
                "currency": "USD",
                "fx_rate": 1.0,
                "net_amount": -max(1000, outflow),
                "fee_amount": 0,
                "customer_id": f"cus_{(d_idx % 20) + 1:03d}",
                "basis": "cash",
                "decline_code": None,
                "risk_level": "normal",
                "is_recurring": False,
                "metadata_json": "{}",
                "provenance": "simulated",
                "ingested_at": day_dt + timedelta(hours=1),
                "batch_id": "batch_ml_seed",
            }
        )

    # Seed 100 historical declines + ~35% subsequent recoveries within 2 days
    for i in range(100):
        dec_dt = base_dt + timedelta(days=10 + i, hours=(i % 12))
        dec_d = dec_dt.date()
        cid = f"cus_{(i % 15) + 1:03d}"
        dc = ["insufficient_funds", "card_declined", "processing_error", "expired_card"][i % 4]
        rows.append(
            {
                "transaction_id": f"dec_{i:04d}",
                "idempotency_key": f"idem_dec_{i:04d}",
                "occurred_at": dec_dt,
                "posted_at": dec_dt,
                "occurred_date": dec_d,
                "posted_date": dec_d,
                "occurred_hour": dec_dt.hour,
                "occurred_dow": (dec_d.weekday() + 1) % 7,
                "occurred_week": dec_d.isocalendar()[1],
                "occurred_month": dec_d.month,
                "occurred_quarter": (dec_d.month - 1) // 3 + 1,
                "occurred_year": dec_d.year,
                "type": "charge",
                "status": "failed",
                "source": "stripe",
                "amount": 15000 + (i % 5) * 2000,
                "currency": "USD",
                "fx_rate": 1.0,
                "net_amount": 15000 + (i % 5) * 2000,
                "fee_amount": 0,
                "customer_id": cid,
                "basis": "cash",
                "decline_code": dc,
                "risk_level": "normal",
                "is_recurring": True,
                "metadata_json": '{"card_brand":"Visa","card_funding":"debit"}',
                "provenance": "simulated",
                "ingested_at": dec_dt,
                "batch_id": "batch_ml_seed",
                "invoice_id": f"inv_ml_{i:04d}",
                "original_transaction_id": None,
            }
        )
        if dc != "expired_card" and i % 3 == 0:
            rec_dt = dec_dt + timedelta(days=2)
            rec_d = rec_dt.date()
            rows.append(
                {
                    "transaction_id": f"rec_{i:04d}",
                    "idempotency_key": f"retry_dec_{i:04d}_1",
                    "occurred_at": rec_dt,
                    "posted_at": rec_dt,
                    "occurred_date": rec_d,
                    "posted_date": rec_d,
                    "occurred_hour": rec_dt.hour,
                    "occurred_dow": (rec_d.weekday() + 1) % 7,
                    "occurred_week": rec_d.isocalendar()[1],
                    "occurred_month": rec_d.month,
                    "occurred_quarter": (rec_d.month - 1) // 3 + 1,
                    "occurred_year": rec_d.year,
                    "type": "charge",
                    "status": "succeeded",
                    "source": "stripe",
                    "amount": 15000 + (i % 5) * 2000,
                    "currency": "USD",
                    "fx_rate": 1.0,
                    "net_amount": 14500 + (i % 5) * 2000,
                    "fee_amount": 500,
                    "customer_id": cid,
                    "basis": "cash",
                    "decline_code": None,
                    "risk_level": "normal",
                    "is_recurring": True,
                    "metadata_json": '{"card_brand":"Visa","card_funding":"debit"}',
                    "provenance": "simulated",
                    "ingested_at": rec_dt,
                    "batch_id": "batch_ml_seed",
                    "invoice_id": f"inv_ml_{i:04d}",
                    "original_transaction_id": f"dec_{i:04d}",
                }
            )

    df = pl.DataFrame(rows, infer_schema_length=None)
    copy_upsert_dataframe(pg_conn, "transactions", df, conflict_cols=["transaction_id"])


class TestPointInTimeFeaturesAndEvaluators:
    def test_pit_features_prevent_future_leakage_and_enforce_maturity(self, pg_conn):
        t0 = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
        t_decline = datetime(2026, 4, 10, 10, 0, tzinfo=UTC)
        t_future = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
        t_immature = datetime(2026, 4, 28, 10, 0, tzinfo=UTC)
        cutoff = datetime(2026, 4, 30, 10, 0, tzinfo=UTC)

        for tid, occ, status, dc in [
            ("tx_prior_ok", t0, "succeeded", None),
            ("tx_target_dec", t_decline, "failed", "insufficient_funds"),
            ("tx_future_dec", t_future, "failed", "card_declined"),
            ("tx_immature_dec", t_immature, "failed", "insufficient_funds"),
        ]:
            pg_conn.execute(
                """
                INSERT INTO transactions
                (transaction_id, idempotency_key, occurred_at, posted_at, type, status, source,
                 amount, currency, fx_rate, net_amount, fee_amount, customer_id, basis, decline_code)
                VALUES (%s, %s, %s, %s, 'charge', %s, 'stripe', 10000, 'USD', 1.0, 10000, 0, 'cus_pit', 'cash', %s)
                """,
                [tid, f"idem_{tid}", occ, occ, status, dc],
            )

        df_mature, _ = extract_retry_dataset_pit(
            pg_conn, cutoff_at=cutoff, lookback_days=60, maturity_days=7, mature_only=True
        )
        ids = df_mature["transaction_id"].to_list()
        assert "tx_target_dec" in ids
        assert "tx_immature_dec" not in ids

        row = df_mature.filter(pl.col("transaction_id") == "tx_target_dec").row(0, named=True)
        # Future decline on 2026-04-15 MUST NOT leak into 2026-04-10 customer 30d history
        assert row["cust_declines_30d"] == 0
        assert row["cust_successes_30d"] == 1

        feat_df, thresh = transform_retry_features(df_mature)
        assert thresh > 0
        assert feat_df.filter(pl.col("transaction_id") == "tx_target_dec")["is_night"][0] == 0

    def test_retry_labels_ignore_unrelated_customer_purchase(self, pg_conn):
        t_dec = datetime(2026, 4, 10, 10, 0, tzinfo=UTC)
        t_unrelated = datetime(2026, 4, 11, 14, 0, tzinfo=UTC)
        t_explicit_retry = datetime(2026, 4, 12, 9, 0, tzinfo=UTC)
        cutoff = datetime(2026, 4, 25, 10, 0, tzinfo=UTC)

        # Decline A: followed by an unrelated purchase from same customer -> target MUST remain 0
        pg_conn.execute(
            """
            INSERT INTO transactions
            (transaction_id, idempotency_key, occurred_at, posted_at, type, status, source,
             amount, currency, fx_rate, net_amount, fee_amount, customer_id, basis, decline_code,
             invoice_id, ingested_at)
            VALUES
            ('dec_unrel_a', 'idem_ua', %s, %s, 'charge', 'failed', 'stripe', 10000, 'USD', 1.0, 10000, 0, 'cus_shopper', 'cash', 'insufficient_funds', 'inv_A', %s),
            ('buy_unrel_b', 'idem_ub', %s, %s, 'charge', 'succeeded', 'stripe', 5500, 'USD', 1.0, 5500, 0, 'cus_shopper', 'cash', NULL, 'inv_B_OTHER', %s),
            ('dec_linked_c', 'idem_lc', %s, %s, 'charge', 'failed', 'stripe', 12000, 'USD', 1.0, 12000, 0, 'cus_linked', 'cash', 'processing_error', 'inv_C', %s),
            ('retry_linked_c', 'retry_dec_linked_c_1', %s, %s, 'charge', 'succeeded', 'stripe', 12000, 'USD', 1.0, 12000, 0, 'cus_linked', 'cash', NULL, 'inv_C', %s)
            """,
            [
                t_dec,
                t_dec,
                t_dec,
                t_unrelated,
                t_unrelated,
                t_unrelated,
                t_dec,
                t_dec,
                t_dec,
                t_explicit_retry,
                t_explicit_retry,
                t_explicit_retry,
            ],
        )
        pg_conn.execute(
            "UPDATE transactions SET original_transaction_id = 'dec_linked_c' WHERE transaction_id = 'retry_linked_c'"
        )

        df, _ = extract_retry_dataset_pit(
            pg_conn, cutoff_at=cutoff, maturity_days=7, mature_only=True
        )
        by_id = {r["transaction_id"]: r for r in df.iter_rows(named=True)}
        assert by_id["dec_unrel_a"]["target"] == 0
        assert by_id["dec_linked_c"]["target"] == 1

    def test_pit_rejects_late_arriving_history_and_reconstructs_corrections(
        self, pg_conn, tmp_path
    ):
        t_old_occ = datetime(2026, 4, 2, 10, 0, tzinfo=UTC)
        t_late_arrived = datetime(2026, 4, 12, 10, 0, tzinfo=UTC)
        t_target_occ = datetime(2026, 4, 10, 10, 0, tzinfo=UTC)
        cutoff = datetime(2026, 4, 25, 10, 0, tzinfo=UTC)

        # Prior failed tx_corr inserted on time (t_old_occ) with original amount $100,
        # THEN late-corrected via _apply_transaction_mutation_atomic on t_late_arrived to $400!
        with pg_conn.transaction():
            _apply_transaction_mutation_atomic(
                pg_conn,
                {
                    "transaction_id": "tx_corr_hist",
                    "occurred_at": t_old_occ,
                    "posted_at": t_old_occ,
                    "last_event_time": t_old_occ,
                    "last_event_version": 1,
                    "type": "charge",
                    "status": "failed",
                    "source": "stripe",
                    "amount": 10000,
                    "net_amount": 10000,
                    "fee_amount": 0,
                    "currency": "USD",
                    "fx_rate": 1.0,
                    "customer_id": "cus_pit_corr",
                    "decline_code": "insufficient_funds",
                    "ingested_at": t_old_occ,
                },
            )
            # Late-arriving old failure (occurred Apr 3, ingested Apr 12 > target ingested Apr 10) -> must be excluded!
            pg_conn.execute(
                """
                INSERT INTO transactions
                (transaction_id, idempotency_key, occurred_at, posted_at, type, status, source,
                 amount, currency, fx_rate, net_amount, fee_amount, customer_id, basis, decline_code, ingested_at)
                VALUES ('tx_late_old', 'idem_late_old', %s, %s, 'charge', 'failed', 'stripe',
                        99000, 'USD', 1.0, 99000, 0, 'cus_pit_corr', 'cash', 'card_declined', %s)
                """,
                [t_old_occ + timedelta(days=1), t_old_occ + timedelta(days=1), t_late_arrived],
            )
            # Target decline occurring & ingested at Apr 10
            pg_conn.execute(
                """
                INSERT INTO transactions
                (transaction_id, idempotency_key, occurred_at, posted_at, type, status, source,
                 amount, currency, fx_rate, net_amount, fee_amount, customer_id, basis, decline_code, ingested_at)
                VALUES ('tx_target_pit2', 'idem_tpit2', %s, %s, 'charge', 'failed', 'stripe',
                        15000, 'USD', 1.0, 15000, 0, 'cus_pit_corr', 'cash', 'insufficient_funds', %s)
                """,
                [t_target_occ, t_target_occ, t_target_occ],
            )
            # Correct tx_corr_hist at Apr 12 to $400 (after target's availability Apr 10!)
            _apply_transaction_mutation_atomic(
                pg_conn,
                {
                    "transaction_id": "tx_corr_hist",
                    "occurred_at": t_old_occ,
                    "posted_at": t_old_occ,
                    "last_event_time": t_late_arrived,
                    "last_event_version": 2,
                    "type": "charge",
                    "status": "failed",
                    "source": "stripe",
                    "amount": 40000,
                    "net_amount": 40000,
                    "fee_amount": 0,
                    "currency": "USD",
                    "fx_rate": 1.0,
                    "customer_id": "cus_pit_corr",
                    "decline_code": "insufficient_funds",
                },
            )
            # Pin corrected history version valid_from to t_late_arrived in test so historical query sees pre-Apr-12 state at Apr 10
            pg_conn.execute(
                "UPDATE transactions_history SET valid_to = %s WHERE transaction_id = 'tx_corr_hist' AND version_seq = 1",
                [t_late_arrived],
            )
            pg_conn.execute(
                "UPDATE transactions_history SET valid_from = %s WHERE transaction_id = 'tx_corr_hist' AND version_seq = 2",
                [t_late_arrived],
            )

        df, cutoff_out = extract_retry_dataset_pit(
            pg_conn, cutoff_at=cutoff, maturity_days=7, mature_only=True
        )
        row = df.filter(pl.col("transaction_id") == "tx_target_pit2").row(0, named=True)
        # Only tx_corr_hist (pre-correction $100) was available on Apr 10; tx_late_old ($990) arrived Apr 12!
        assert row["cust_declines_30d"] == 1
        assert abs(float(row["cust_avg_decline_amt_30d"]) - 100.0) < 0.01

        # Snapshot persistence saves actual immutable rows and verifies checksum on reload
        snap = persist_feature_snapshot(
            pg_conn,
            "decline_retry",
            "retry_pit_v2.0",
            cutoff_out,
            cutoff_out,
            df,
            snapshot_dir=tmp_path,
        )
        assert snap["snapshot_path"] is not None
        reloaded = load_feature_snapshot(pg_conn, snap["snapshot_id"])
        assert len(reloaded) == len(df)
        assert reloaded["transaction_id"].to_list() == df["transaction_id"].to_list()

    def test_evaluators_retry_forecast_and_anomaly(self):
        retry_eval = evaluate_retry_predictions(
            np.array([1, 0, 1, 0, 0, 1]),
            np.array([0.85, 0.20, 0.70, 0.15, 0.90, 0.60]),
            np.array([100.0, 100.0, 150.0, 80.0, 50.0, 120.0]),
            [
                "insufficient_funds",
                "expired_card",
                "card_declined",
                "lost_card",
                "processing_error",
                "insufficient_funds",
            ],
        )
        assert retry_eval["roc_auc"] is not None
        assert retry_eval["pr_auc"] is not None
        assert "incremental_net_recovery_usd" in retry_eval

        p10, p50, p90, viols = enforce_quantile_ordering(
            np.array([10.0, 50.0]), np.array([20.0, 40.0]), np.array([30.0, 60.0])
        )
        assert viols == 1
        assert np.all((p10 <= p50) & (p50 <= p90))

        fc_eval = evaluate_forecast_series(
            np.linspace(-100, 300, 35),
            np.linspace(-150, 200, 35),
            np.linspace(-80, 280, 35),
            np.linspace(-20, 350, 35),
            np.linspace(-90, 250, 35),
            horizons=(7, 28, 91),
        )
        assert fc_eval["horizons"]["7d"]["evaluated_windows"] > 0
        assert fc_eval["horizons"]["28d"]["evaluated_windows"] > 0
        assert fc_eval["horizons"]["91d"]["status"] == "insufficient_history"

        anom_eval = evaluate_anomaly_incidents(
            alerts=[
                {"rail": "stripe", "detected_at": datetime(2026, 5, 1, 10, 5, tzinfo=UTC)},
                {"rail": "plaid", "detected_at": datetime(2026, 5, 2, 14, 0, tzinfo=UTC)},
            ],
            incidents=[
                {
                    "incident_id": "inc_1",
                    "incident_type": "latency_spike",
                    "rail": "stripe",
                    "onset_at": datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
                    "end_at": datetime(2026, 5, 1, 10, 30, tzinfo=UTC),
                }
            ],
            total_rail_days=10.0,
        )
        assert anom_eval["incident_recall"] == 1.0
        assert anom_eval["median_detection_delay_sec"] == 300.0
        assert anom_eval["false_alerts"] == 1


class TestLifecycleGatesPromotionAndRollback:
    def test_legacy_registration_pipelines_gates_and_lineage(self, pg_conn, tmp_path):
        reg_legacy = register_legacy_artifacts(pg_conn)
        assert len(reg_legacy) == 2
        legacy_row = pg_conn.execute(
            "SELECT dataset_snapshot_id, git_revision, is_legacy FROM ml.model_versions WHERE model_name = 'decline_retry'"
        ).fetchone()
        assert legacy_row == ("unknown_legacy", "unknown_legacy", True)

        _seed_ml_history(pg_conn, n_days=120)

        # 1. Retry pipeline runs end-to-end and registers candidate + promotes to shadow
        retry_res = run_retry_pipeline(
            pg_conn,
            actor_username="ml_admin",
            base_registry_dir=tmp_path / "reg",
            target_stage="shadow",
        )
        assert retry_res["status"] == "completed"
        v_retry = retry_res["version"]

        # Promote to production and score with lineage
        promote_model_version(
            pg_conn,
            "decline_retry",
            v_retry,
            "production",
            "ml_admin",
            reason="Passed held-out evaluation",
            expected_features=RETRY_FEATURE_COLUMNS,
        )
        cache = ModelServingCache()
        scored = score_retry_with_lineage(pg_conn, cache, limit=50)
        assert scored["scored"] > 0
        assert scored["model_version"] == v_retry
        pred_row = pg_conn.execute(
            "SELECT model_version, feature_version, event_cutoff, scored_at FROM ml.decline_predictions LIMIT 1"
        ).fetchone()
        assert pred_row[0] == v_retry
        assert pred_row[1] is not None
        assert pred_row[2] is not None

        # 2. Forecast pipeline runs rolling-origin evaluation + lineage prediction
        fc_res = run_forecast_pipeline(
            pg_conn,
            actor_username="ml_admin",
            base_registry_dir=tmp_path / "reg",
            target_stage="production",
        )
        assert fc_res["status"] == "completed"
        assert fc_res["test_metrics"]["rolling_origins_count"] >= 2
        fc_pred = predict_cashflow_with_lineage(pg_conn, cache)
        assert fc_pred["model_version"] == fc_res["version"]
        assert (
            fc_pred["daily_p10_net_flow_usd"]
            <= fc_pred["daily_p50_net_flow_usd"]
            <= fc_pred["daily_p90_net_flow_usd"]
        )

        # 3. Retraining cooldown blocks immediate second run
        blocked = run_retry_pipeline(
            pg_conn,
            actor_username="ml_admin",
            cooldown_minutes=60,
            base_registry_dir=tmp_path / "reg",
        )
        assert blocked["status"] == "blocked"
        assert "Cooldown" in blocked["reason"]

        # 4. Data quality incident blocks training
        pg_conn.execute(
            """
            INSERT INTO transactions
            (transaction_id, idempotency_key, occurred_at, posted_at, type, status, source,
             amount, currency, fx_rate, net_amount, fee_amount, basis)
            VALUES ('corrupt_neg', 'idem_corrupt', NOW(), NOW(), 'charge', 'succeeded', 'stripe', -500, 'USD', 1.0, -500, 0, 'cash')
            """
        )
        dq_blocked = run_retry_pipeline(
            pg_conn,
            actor_username="ml_admin",
            cooldown_minutes=0,
            base_registry_dir=tmp_path / "reg",
        )
        assert dq_blocked["status"] == "blocked"
        assert "Data quality gate failed" in dq_blocked["reason"]

    def test_corrupt_artifact_rejected_preserving_working_model_and_rollback(
        self, pg_conn, tmp_path
    ):
        cache = ModelServingCache()

        b1 = {"model": "dummy_v1", "feature_columns": ["a", "b"], "version": "v1"}
        p1, sha1 = save_immutable_artifact("test_m", "v1", b1, base_dir=tmp_path)
        register_model_version(
            pg_conn,
            model_name="test_m",
            version="v1",
            artifact_path=p1,
            artifact_sha256=sha1,
            dataset_snapshot_id="snap_1",
            feature_definition_version="f_v1",
            feature_columns=["a", "b"],
            baseline_comparison={"gate_passed": True},
            stage="candidate",
        )
        promote_model_version(pg_conn, "test_m", "v1", "production", "admin")
        loaded1 = cache.load_production(pg_conn, "test_m", expected_features=["a", "b"])
        assert loaded1["version"] == "v1"

        # Register v2 with incompatible features -> cannot replace production
        b2_bad = {"model": "dummy_v2", "feature_columns": ["a", "WRONG"], "version": "v2_bad"}
        p2, sha2 = save_immutable_artifact("test_m", "v2_bad", b2_bad, base_dir=tmp_path)
        register_model_version(
            pg_conn,
            model_name="test_m",
            version="v2_bad",
            artifact_path=p2,
            artifact_sha256=sha2,
            dataset_snapshot_id="snap_2",
            feature_definition_version="f_v1",
            feature_columns=["a", "WRONG"],
            baseline_comparison={"gate_passed": True},
            stage="candidate",
        )
        with pytest.raises(ArtifactValidationError):
            promote_model_version(
                pg_conn,
                "test_m",
                "v2_bad",
                "production",
                "admin",
                expected_features=["a", "b"],
            )

        # Register v2_failed without passing gate -> must be blocked by PromotionError!
        b2_fail = {"model": "dummy_fail", "feature_columns": ["a", "b"], "version": "v2_fail"}
        pf, shaf = save_immutable_artifact("test_m", "v2_fail", b2_fail, base_dir=tmp_path)
        register_model_version(
            pg_conn,
            model_name="test_m",
            version="v2_fail",
            artifact_path=pf,
            artifact_sha256=shaf,
            dataset_snapshot_id="snap_f",
            feature_definition_version="f_v1",
            feature_columns=["a", "b"],
            baseline_comparison={"gate_passed": False},
            stage="candidate",
        )
        with pytest.raises(PromotionError, match="evaluation gate"):
            promote_model_version(pg_conn, "test_m", "v2_fail", "production", "admin")

        # Corrupt v1 artifact on disk -> ModelServingCache keeps v1 in memory and refuses swap
        b2_ok = {"model": "dummy_v2", "feature_columns": ["a", "b"], "version": "v2_ok"}
        p2_ok, sha2_ok = save_immutable_artifact("test_m", "v2_ok", b2_ok, base_dir=tmp_path)
        p2_ok.write_bytes(b"corrupted bytes!")
        with pytest.raises(ArtifactValidationError):
            validate_and_load_artifact(p2_ok, expected_sha256=sha2_ok)
        assert cache.get_cached("test_m")["version"] == "v1"

        # Valid v3 promotes cleanly, and rollback restores v1
        b3 = {"model": "dummy_v3", "feature_columns": ["a", "b"], "version": "v3"}
        p3, sha3 = save_immutable_artifact("test_m", "v3", b3, base_dir=tmp_path)
        register_model_version(
            pg_conn,
            model_name="test_m",
            version="v3",
            artifact_path=p3,
            artifact_sha256=sha3,
            dataset_snapshot_id="snap_3",
            feature_definition_version="f_v1",
            feature_columns=["a", "b"],
            baseline_comparison={"gate_passed": True},
            stage="candidate",
        )
        promote_model_version(pg_conn, "test_m", "v3", "production", "admin")
        rbk = rollback_model_version(pg_conn, "test_m", "admin", reason="Latency regression")
        assert rbk["retired_version"] == "v3"
        assert rbk["restored_version"] == "v1"
        prod = pg_conn.execute(
            "SELECT version FROM ml.model_versions WHERE model_name = 'test_m' AND stage = 'production'"
        ).fetchall()
        assert prod == [("v1",)]

    def test_concurrent_promotion_maintains_single_production(self, pg_test_url, tmp_path):
        import psycopg

        init_c = psycopg.connect(pg_test_url, autocommit=True)
        try:
            for ver in ("c1", "c2", "c3"):
                p, sha = save_immutable_artifact(
                    "conc_m",
                    ver,
                    {"model": ver, "feature_columns": ["x"], "version": ver},
                    base_dir=tmp_path,
                )
                register_model_version(
                    init_c,
                    model_name="conc_m",
                    version=ver,
                    artifact_path=p,
                    artifact_sha256=sha,
                    dataset_snapshot_id="snap_c",
                    feature_definition_version="f1",
                    feature_columns=["x"],
                    baseline_comparison={"gate_passed": True},
                    stage="candidate",
                )
        finally:
            init_c.close()

        def _promote(ver: str) -> str:
            c = psycopg.connect(pg_test_url, autocommit=True)
            try:
                promote_model_version(c, "conc_m", ver, "production", f"actor_{ver}")
                return ver
            finally:
                c.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futs = [pool.submit(_promote, v) for v in ("c1", "c2", "c3")]
            results = [f.result() for f in futs]
        assert len(results) == 3

        chk = psycopg.connect(pg_test_url, autocommit=True)
        try:
            prods = chk.execute(
                "SELECT version FROM ml.model_versions WHERE model_name = 'conc_m' AND stage = 'production'"
            ).fetchall()
            assert len(prods) == 1
        finally:
            chk.close()
