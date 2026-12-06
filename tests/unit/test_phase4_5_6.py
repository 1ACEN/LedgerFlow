#!/usr/bin/env python3
"""
Phases 4, 5, 6 & Conditional DL Unit/API Tests:
- Conditional DL feasibility gate & controlled PyTorch CPU LSTM Autoencoder replay
- Phase 4 rail economics, sensitivity, break-even, recovery guardrails, experiments,
  SLOs, dispute prioritization, deduplicated impact ledger, and Ops API endpoints
- Phase 5 online retry scoring, canary/shadow, fallback circuit breaker, PSI/KS/ECE drift
  monitoring + sample/cooldown guards, AIOps incidents + causal correlation, ML RBAC
- Phase 6 logical backup/restore parity and governance metadata export
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from scripts.aiops.incidents import (
    acknowledge_incident,
    correlate_signals_and_hypothesize,
    create_incident,
    resolve_incident,
)
from scripts.api.webhooks import app
from scripts.ingestion.inbox import enqueue_event, process_inbox_batch
from scripts.ml import pipeline as ml_pipeline_mod
from scripts.ml import train_ops_anomaly as ops_anom_mod
from scripts.ml.monitoring import (
    compute_ks_stat,
    compute_psi,
    evaluate_drift_and_monitoring,
    score_retry_online,
)
from scripts.ml.ops_features import audit_anomaly_feasibility
from scripts.ml.pipeline import run_retry_pipeline
from scripts.ml.registry import (
    ModelServingCache,
    promote_model_version,
    register_model_version,
    save_immutable_artifact,
)
from scripts.ml.score_ops_anomaly import score_and_persist_ops_anomalies
from scripts.ml.train_ops_anomaly import (
    run_controlled_dl_comparison,
    train_baseline_from_live_db,
)
from scripts.ops.impact import (
    assign_experiment_cohort,
    compute_rail_economics,
    compute_stage_slos,
    create_experiment,
    evaluate_experiment,
    export_recovery_csv,
    get_eligible_recovery_queue,
    get_ops_scorecard,
    get_prioritized_disputes,
    record_impact_entry,
)
from scripts.utils.phase6_governance import (
    create_logical_backup,
    export_governance_metadata,
    verify_backup_restore_on_temp_db,
)


def _login_client(
    pg_test_url: str, monkeypatch, username: str = "admin", password: str = "admin"
) -> TestClient:
    monkeypatch.setattr("scripts.api.webhooks.DATABASE_URL", pg_test_url)
    client = TestClient(app)
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    client.headers.update({"Authorization": f"Bearer {res.json()['token']}"})
    return client


def _seed_dense_ops_attempts(conn, *, rails=("stripe", "plaid"), buckets=70, step_minutes=15):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    rows = []
    idx = 0
    for rail in rails:
        for b in range(buckets):
            ts = now - timedelta(minutes=(buckets - b) * step_minutes)
            for k in range(3):
                idx += 1
                is_spike = rail == "stripe" and 55 <= b <= 59
                rows.append(
                    (
                        f"att_{idx}",
                        f"txn_ops_{idx}",
                        rail,
                        "authorize",
                        1,
                        1850 if is_spike else 120 + (b % 5) * 15,
                        not (is_spike and k < 2),
                        "timeout" if is_spike and k < 2 else None,
                        ts + timedelta(seconds=k * 30),
                    )
                )
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO ops.payment_attempts (
                attempt_id, transaction_id, rail, stage, attempt_no,
                latency_ms, success, error_code, attempted_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            rows,
        )


def _seed_retry_training_data(conn, n_rows: int = 120):
    now = datetime.now(UTC)
    rng = np.random.default_rng(123)
    txn_rows = []
    out_rows = []
    for i in range(n_rows):
        occ = now - timedelta(days=int(n_rows - i) % 60 + 8, hours=i % 24)
        amt = float(round(20.0 + rng.uniform(5, 500), 2))
        amt_minor = int(round(amt * 100))
        fee_minor = int(round(amt_minor * 0.029)) + 30
        dc = ["insufficient_funds", "processing_error", "card_declined", "stolen_card"][i % 4]
        brand = ["visa", "mastercard", "amex"][i % 3]
        funding = ["credit", "debit"][i % 2]
        cust = f"cus_ml_{i % 25}"
        txn_id = f"txn_ml_{i}"
        recovered = dc in {"insufficient_funds", "processing_error"}
        txn_rows.append(
            (
                txn_id,
                "stripe",
                cust,
                amt_minor,
                amt_minor - fee_minor,
                fee_minor,
                "USD",
                1.0,
                "charge",
                "failed",
                occ,
                occ.date(),
                int(occ.year),
                int(occ.month),
                dc,
                f'{{"card_brand": "{brand}", "card_funding": "{funding}"}}',
            )
        )
        if recovered:
            succ_occ = occ + timedelta(hours=12)
            txn_rows.append(
                (
                    f"{txn_id}_succ",
                    "stripe",
                    cust,
                    amt_minor,
                    amt_minor - fee_minor,
                    fee_minor,
                    "USD",
                    1.0,
                    "charge",
                    "succeeded",
                    succ_occ,
                    succ_occ.date(),
                    int(succ_occ.year),
                    int(succ_occ.month),
                    None,
                    f'{{"card_brand": "{brand}", "card_funding": "{funding}"}}',
                )
            )
        out_rows.append(
            (
                f"out_{i}",
                txn_id,
                "stripe",
                occ + timedelta(hours=12),
                1,
                "recovered" if recovered else "failed",
                amt if recovered else 0.0,
                "seed",
            )
        )
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO transactions (
                transaction_id, source, customer_id, amount, net_amount, fee_amount,
                currency, fx_rate, type, status, occurred_at, occurred_date,
                occurred_year, occurred_month, decline_code, metadata_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            txn_rows,
        )
        cur.executemany(
            """
            INSERT INTO ops.retry_outcomes (
                outcome_id, transaction_id, rail, attempted_at, attempt_no,
                outcome, recovered_usd, model_version
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            out_rows,
        )


class TestConditionalDL:
    def test_sparse_telemetry_fails_dl_feasibility_gate(self, pg_conn):
        # Insert 6 scattered sparse attempts across 30 days
        now = datetime.now(UTC)
        for i in range(6):
            pg_conn.execute(
                """
                INSERT INTO ops.payment_attempts (
                    attempt_id, transaction_id, rail, stage, attempt_no,
                    latency_ms, success, error_code, attempted_at
                ) VALUES (%s, %s, 'stripe', 'authorize', 1, 150, TRUE, NULL, %s)
                """,
                [f"sparse_{i}", f"txn_sp_{i}", now - timedelta(days=i * 5)],
            )
        audit = audit_anomaly_feasibility(pg_conn)
        assert audit["feasible_for_dl"] is False
        assert "sparse" in audit["reason"].lower()

    def test_dense_telemetry_passes_gate_and_trains_and_scores_baseline(
        self, pg_conn, tmp_path: Path
    ):
        _seed_dense_ops_attempts(pg_conn, rails=("stripe", "plaid"), buckets=70, step_minutes=15)
        audit = audit_anomaly_feasibility(pg_conn)
        assert audit["feasible_for_dl"] is True
        assert audit["recommended_bucket_minutes"] in (5, 15, 60)

        train_res = train_baseline_from_live_db(
            pg_conn,
            actor_username="pytest_ml",
            base_registry_dir=tmp_path / "registry",
            promote_baseline=True,
        )
        assert train_res["status"] == "completed"
        assert train_res["selected_family"] == "isolation_forest_baseline"

        cache = ModelServingCache()
        scored = score_and_persist_ops_anomalies(
            pg_conn, cache, lookback_days=7, max_new_anomalies=1
        )
        assert scored["scored_buckets"] >= 100
        assert scored["persisted_anomalies"] >= 1
        assert scored["persisted_anomalies"] == scored["candidate_anomalies"]
        assert scored["notification_candidates"] <= 1
        repeated = score_and_persist_ops_anomalies(pg_conn, cache, lookback_days=7)
        assert repeated["persisted_anomalies"] == 0

    def test_controlled_dl_experiment_runs_cpu_lstm_vs_baselines(self):
        report = run_controlled_dl_comparison(seq_len=6, seed=42, contaminated_ratio=0.05)
        assert report["provenance"] == "synthetic_incident_replay"
        models = report["models"]
        assert {
            "seasonal_threshold",
            "rolling_robust_mad",
            "isolation_forest",
            "lstm_autoencoder_clean",
            "lstm_autoencoder_contaminated_5pct",
        }.issubset(models.keys())
        clean = models["lstm_autoencoder_clean"]
        assert 0.0 <= float(clean["incident_recall"]) <= 1.0
        assert clean["train_ms"] >= 0
        assert isinstance(report["dl_passed_synthetic_gate"], bool)


class TestPhase4ImpactAndExperiments:
    def test_rail_economics_recovery_guardrails_experiments_and_dedup_ledger(self, pg_conn):
        now = datetime.now(UTC)
        # Seed card & ACH transactions for rail economics + recovery queue + disputes
        txns = [
            # High eligible card & ACH volumes
            (
                "t_econ_1",
                "stripe",
                "c_1",
                1200000,
                34800,
                "charge",
                "succeeded",
                None,
                True,
                None,
                None,
                now - timedelta(days=5),
            ),
            (
                "t_econ_2",
                "stripe",
                "c_2",
                1800000,
                52200,
                "charge",
                "succeeded",
                None,
                False,
                None,
                None,
                now - timedelta(days=4),
            ),
            (
                "t_econ_ach",
                "plaid",
                "c_3",
                1000000,
                2000,
                "ach_debit",
                "succeeded",
                None,
                False,
                None,
                None,
                now - timedelta(days=3),
            ),
            # Failed soft decline eligible for recovery (also has active dispute for priority test)
            (
                "t_rec_ok",
                "stripe",
                "c_rec_1",
                45000,
                0,
                "charge",
                "failed",
                "insufficient_funds",
                False,
                "dp_1",
                "needs_response",
                now - timedelta(days=2),
            ),
            # Failed hard decline -> must be excluded
            (
                "t_rec_hard",
                "stripe",
                "c_rec_2",
                90000,
                0,
                "charge",
                "failed",
                "stolen_card",
                False,
                "dp_hist_won",
                "won",
                now - timedelta(days=2),
            ),
            # Failed soft decline with >=3 prior attempts -> must be excluded
            (
                "t_rec_cap",
                "stripe",
                "c_rec_3",
                50000,
                0,
                "charge",
                "failed",
                "processing_error",
                False,
                None,
                None,
                now - timedelta(days=2),
            ),
            # Failed soft decline whose customer succeeded after failure -> duplicate safeguard!
            (
                "t_rec_dup",
                "stripe",
                "c_rec_dup",
                60000,
                0,
                "charge",
                "failed",
                "insufficient_funds",
                False,
                None,
                None,
                now - timedelta(days=2),
            ),
            (
                "t_rec_dup_succ",
                "stripe",
                "c_rec_dup",
                60000,
                1740,
                "charge",
                "succeeded",
                None,
                False,
                None,
                None,
                now - timedelta(days=1),
            ),
        ]
        for row in txns:
            occ = row[11]
            amt_m = row[3]
            fee_m = row[4]
            pg_conn.execute(
                """
                INSERT INTO transactions (
                    transaction_id, source, customer_id, amount, net_amount, fee_amount,
                    currency, fx_rate, type, status, decline_code, is_recurring,
                    dispute_id, dispute_status, occurred_at, occurred_date,
                    occurred_year, occurred_month
                ) VALUES (%s, %s, %s, %s, %s, %s, 'USD', 1.0, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    row[0],
                    row[1],
                    row[2],
                    amt_m,
                    amt_m - fee_m,
                    fee_m,
                    row[5],
                    row[6],
                    row[7],
                    row[8],
                    row[9],
                    row[10],
                    occ,
                    occ.date(),
                    occ.year,
                    occ.month,
                ],
            )

        # Prior attempts reaching cap=3 for t_rec_cap
        for a in range(3):
            pg_conn.execute(
                """
                INSERT INTO ops.retry_outcomes (outcome_id, transaction_id, rail, attempted_at, attempt_no, outcome, recovered_usd)
                VALUES (%s, 't_rec_cap', 'stripe', %s, %s, 'failed', 0)
                """,
                [f"out_cap_{a}", now - timedelta(hours=12 - a), a + 1],
            )

        # Predictions for queue
        for tid, dc, amt, prob, act in [
            ("t_rec_ok", "insufficient_funds", 450.0, 0.72, "retry_in_24h"),
            ("t_rec_hard", "stolen_card", 900.0, 0.05, "do_not_retry"),
            ("t_rec_cap", "processing_error", 500.0, 0.65, "retry_in_6h"),
            ("t_rec_dup", "insufficient_funds", 600.0, 0.70, "retry_in_24h"),
        ]:
            pg_conn.execute(
                """
                INSERT INTO ml.decline_predictions (
                    transaction_id, customer_id, decline_code, card_brand, card_funding,
                    amount_usd, retry_success_probability, recommended_action,
                    expected_recovery_usd, model_version
                ) VALUES (%s, %s, %s, 'visa', 'credit', %s, %s, %s, %s, 'v_test')
                """,
                [
                    tid,
                    "c_rec_dup" if tid == "t_rec_dup" else f"cust_{tid}",
                    dc,
                    amt,
                    prob,
                    act,
                    round(amt * prob, 2),
                ],
            )

        econ = compute_rail_economics(pg_conn)
        assert econ["eligible_volume_denominator_usd"] > 0
        assert econ["observation_period_days"] >= 1
        assert econ["break_even_conversion_loss_bps"] is not None
        assert len(econ["sensitivity"]) == 4

        queue = get_eligible_recovery_queue(pg_conn, max_attempts=3)
        by_id = {q["transaction_id"]: q for q in queue}
        assert by_id["t_rec_ok"]["eligible"] is True
        assert by_id["t_rec_hard"]["exclusion_reason"] == "hard_decline:stolen_card"
        assert by_id["t_rec_cap"]["exclusion_reason"] == "attempt_cap_reached:3"
        assert by_id["t_rec_dup"]["exclusion_reason"] == "duplicate_payment_safeguard"

        csv_text = export_recovery_csv([q for q in queue if q["eligible"]])
        assert "t_rec_ok" in csv_text
        assert "t_rec_hard" not in csv_text

        # Controlled experiment: deterministic assignment + stop rule check
        exp = create_experiment(
            pg_conn,
            name="Retry timing v2",
            hypothesis="Payday window improves net recovery",
            control_policy="static_24h",
            candidate_policy="ml_window_v2",
            min_sample_size=2,
            maturity_days=0,
            stop_rule={"max_duplicate_payments": 0, "min_net_delta_usd": -500.0},
        )
        c1 = assign_experiment_cohort(pg_conn, exp["experiment_id"], "inv_e1", maturity_days=0)
        c1_repeat = assign_experiment_cohort(
            pg_conn, exp["experiment_id"], "inv_e1", maturity_days=0
        )
        assert c1 == c1_repeat  # idempotent
        for idx in range(2, 8):
            assign_experiment_cohort(pg_conn, exp["experiment_id"], f"inv_e{idx}", maturity_days=0)
        pg_conn.execute(
            """
            UPDATE ops.experiment_assignments
            SET outcome = 'recovered', gross_recovered_usd = 100.0, fees_usd = 3.0,
                net_recovered_usd = 97.0, mature_at = NOW() - INTERVAL '1 hour'
            WHERE experiment_id = %s
            """,
            [exp["experiment_id"]],
        )
        eval_res = evaluate_experiment(pg_conn, exp["experiment_id"])
        assert eval_res["sample_ready"] is True
        assert eval_res["stop_triggered"] is False

        # Verify immature early recoveries stay excluded from mature numerator & denominator
        assign_experiment_cohort(pg_conn, exp["experiment_id"], "inv_immature_1", maturity_days=14)
        pg_conn.execute(
            """
            UPDATE ops.experiment_assignments
            SET outcome = 'recovered', gross_recovered_usd = 500.0, fees_usd = 15.0,
                net_recovered_usd = 485.0
            WHERE experiment_id = %s AND invoice_id = 'inv_immature_1'
            """,
            [exp["experiment_id"]],
        )
        eval_with_immature = evaluate_experiment(pg_conn, exp["experiment_id"])
        assert (
            eval_with_immature["incremental_net_per_invoice_usd"]
            == eval_res["incremental_net_per_invoice_usd"]
        )
        immature_cohort = next(
            c for c in eval_with_immature["cohorts"].values() if c["pending_immature"] > 0
        )
        assert immature_cohort["immature_net_usd"] == 485.0

        # Trigger stop rule via duplicate payment
        pg_conn.execute(
            "UPDATE ops.experiment_assignments SET duplicate_prevented = TRUE WHERE experiment_id = %s AND invoice_id = 'inv_e1'",
            [exp["experiment_id"]],
        )
        eval_stopped = evaluate_experiment(pg_conn, exp["experiment_id"])
        assert eval_stopped["stop_triggered"] is True

        # Deduplicated impact accounting per invoice_id
        e1 = record_impact_entry(
            pg_conn,
            category="recovery",
            description="Recovered inv_unique_1",
            amount_usd=95.0,
            entry_type="observed",
            invoice_id="inv_unique_1",
            evidence_ref=exp["experiment_id"],
        )
        assert e1["amount_usd"] == 95.0
        with pytest.raises(ValueError, match="Duplicate impact entry prevented"):
            record_impact_entry(
                pg_conn,
                category="recovery",
                description="Duplicate count attempt",
                amount_usd=95.0,
                entry_type="observed",
                invoice_id="inv_unique_1",
            )

        # Stage SLOs + Disputes + Scorecard
        _seed_dense_ops_attempts(pg_conn, rails=("stripe",), buckets=10)
        slos = compute_stage_slos(pg_conn)
        assert len(slos["stage_percentiles"]) >= 1

        disputes = get_prioritized_disputes(pg_conn)
        assert disputes["win_rate_sample_count"] == 1
        assert len(disputes["disputes"]) == 2

        scorecard = get_ops_scorecard(pg_conn)
        obs_row = next(
            x
            for x in scorecard["impact_ledger_by_type"]
            if x["entry_type"] == "observed" and x["category"] == "recovery"
        )
        assert obs_row["net_usd"] == 95.0

    def test_ops_api_endpoints_and_rbac(self, pg_test_url, pg_conn, monkeypatch):
        ops_client = _login_client(pg_test_url, monkeypatch, "ops", "ops")
        assert ops_client.get("/api/ops/economics").status_code == 200
        assert ops_client.get("/api/ops/recovery/queue").status_code == 200
        assert ops_client.get("/api/ops/recovery/export.csv").status_code == 200
        assert ops_client.get("/api/ops/slos").status_code == 200
        assert ops_client.get("/api/ops/disputes/priority").status_code == 200
        assert ops_client.get("/api/ops/scorecard").status_code == 200

        credit_client = _login_client(pg_test_url, monkeypatch, "credit", "credit")
        assert credit_client.get("/api/ops/economics").status_code == 403


class TestPhase5ServingMonitoringAndAIOps:
    def test_online_serving_canary_shadow_fallback_drift_and_incidents(
        self, pg_conn, tmp_path: Path
    ):
        _seed_retry_training_data(pg_conn, n_rows=300)
        pipe = run_retry_pipeline(
            pg_conn,
            actor_username="pytest_ml",
            base_registry_dir=tmp_path / "registry",
            target_stage="shadow",
        )
        assert pipe["gate_passed"], str(pipe)
        prod_ver = pipe["version"]
        promote_model_version(
            pg_conn, "decline_retry", prod_ver, "production", "pytest_admin", reason="prod test"
        )

        # Register a second shadow version for shadow/canary testing
        pipe2 = run_retry_pipeline(
            pg_conn,
            actor_username="pytest_ml",
            base_registry_dir=tmp_path / "registry",
            target_stage="shadow",
        )
        assert pipe2["version"] != prod_ver

        cache = ModelServingCache()
        items = [
            {
                "transaction_id": "t_live_soft",
                "customer_id": "cus_pii_1",
                "amount_usd": 180.0,
                "decline_code": "insufficient_funds",
                "card_brand": "visa",
                "card_funding": "debit",
                "retry_count": 1,
            },
            {
                "transaction_id": "t_live_hard",
                "customer_id": "cus_pii_2",
                "amount_usd": 220.0,
                "decline_code": "fraudulent",
                "card_brand": "mastercard",
                "card_funding": "credit",
                "retry_count": 1,
            },
        ]
        res = score_retry_online(pg_conn, cache, items, canary_pct=0.0)
        assert res["status"] == "ok"
        assert res["model_version"] == prod_ver
        assert res["predictions"][1]["recommended_action"] == "do_not_retry"
        assert res["shadow_version"] == pipe2["version"]

        # Verify zero PII in ml.serving_logs (SHA-256 input hash)
        log_row = pg_conn.execute(
            "SELECT input_hash, model_version FROM ml.serving_logs LIMIT 1"
        ).fetchone()
        assert log_row is not None
        assert len(log_row[0]) == 64  # full SHA-256 hex digest

        # Circuit breaker fallback test
        fb = score_retry_online(pg_conn, cache, items, force_fallback=True)
        assert fb["status"] == "fallback"
        assert fb["model_version"] == "rule_fallback_v1"

        # Drift monitoring: insufficient samples guard
        drf_small = evaluate_drift_and_monitoring(pg_conn, min_samples=30)
        assert drf_small["status"] == "insufficient_samples"

        # PSI & KS unit math check
        ref = np.linspace(0.1, 0.4, 50)
        shifted = np.linspace(0.65, 0.95, 50)
        assert compute_psi(ref, shifted) > 0.25
        ks_s, _ = compute_ks_stat(ref, shifted)
        assert ks_s > 0.5

        # Incident lifecycle & correlation
        _seed_dense_ops_attempts(pg_conn, rails=("stripe",), buckets=60, step_minutes=15)
        corr = correlate_signals_and_hypothesize(pg_conn, auto_open_incidents=True)
        assert len(corr["observations"]) >= 1
        assert len(corr["hypotheses"]) >= 1

        inc = corr["opened_incident"] or create_incident(
            pg_conn, title="Gateway spike", severity="high", rail="stripe"
        )
        ack = acknowledge_incident(pg_conn, inc["incident_id"], "oncall_ops", owner="oncall_ops")
        assert ack["state"] == "acknowledged"
        assert ack["mtta_seconds"] >= 0.0

        resolved = resolve_incident(
            pg_conn, inc["incident_id"], "oncall_ops", "Rolled back canary & replayed inbox"
        )
        assert resolved["state"] == "resolved"
        assert resolved["mttr_seconds"] >= 0.0

    def test_ml_and_aiops_rbac_enforcement(self, pg_test_url, pg_conn, monkeypatch):
        ops_client = _login_client(pg_test_url, monkeypatch, "ops", "ops")
        cfo_client = _login_client(pg_test_url, monkeypatch, "cfo", "cfo")

        # ops can score retry & manage incidents, but cannot promote/rollback models
        assert ops_client.get("/api/ml/models").status_code == 200
        assert ops_client.get("/api/ml/health").status_code == 200
        assert ops_client.get("/api/aiops/incidents").status_code == 200
        pred = ops_client.post(
            "/api/ml/predict/retry",
            json={
                "transaction_id": "t_rbac_1",
                "amount_usd": 99.0,
                "decline_code": "insufficient_funds",
            },
        )
        assert pred.status_code == 200

        promote_forbidden = ops_client.post(
            "/api/ml/models/promote",
            json={"model_name": "decline_retry", "version": "v1", "target_stage": "production"},
        )
        assert promote_forbidden.status_code == 403

        # cfo can read cached forecast & health, but cannot trigger retry prediction or create incidents
        assert cfo_client.get("/api/ml/forecast/cached").status_code == 200
        assert (
            cfo_client.post(
                "/api/ml/predict/retry",
                json={
                    "transaction_id": "t_rbac_2",
                    "amount_usd": 50.0,
                    "decline_code": "processing_error",
                },
            ).status_code
            == 403
        )


class TestPhase6GovernanceAndBackup:
    def test_logical_backup_and_restore_parity_and_governance_export(
        self, pg_test_url, pg_conn, tmp_path: Path
    ):
        now = datetime.now(UTC)
        pg_conn.execute(
            """
            INSERT INTO transactions (
                transaction_id, source, amount, net_amount, fee_amount,
                currency, fx_rate, type, status, occurred_at, occurred_date,
                occurred_year, occurred_month
            ) VALUES ('t_bak_1', 'stripe', 25000, 24275, 725, 'USD', 1.0,
                      'charge', 'succeeded', %s, %s, %s, %s)
            """,
            [now, now.date(), now.year, now.month],
        )
        record_impact_entry(
            pg_conn,
            category="routing",
            description="Backup parity check",
            amount_usd=125.5,
            entry_type="observed",
            invoice_id="inv_bak_1",
        )
        pg_conn.commit()

        backup = create_logical_backup(pg_conn)
        assert len(backup["tables"]["transactions"]["rows"]) == 1
        assert len(backup["tables"]["ops.impact_ledger"]["rows"]) == 1

        # Restore into an isolated schema-initialized second temporary DB & verify parity
        verify_res = verify_backup_restore_on_temp_db(pg_test_url)
        assert verify_res["parity_verified"] is True
        assert verify_res["source_transactions"]["count"] == 1
        assert verify_res["restored_transactions"]["count"] == 1

        meta_path = export_governance_metadata(pg_conn, tmp_path / "governance.json")
        assert meta_path.exists()
        assert "retention_policies" in meta_path.read_text(encoding="utf-8")


class TestReviewHardeningAndTelemetryCollection:
    def test_live_inbox_collects_payment_attempts_and_linked_retry_outcomes(self, pg_conn):
        t0 = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
        t_retry = datetime(2026, 8, 2, 10, 0, tzinfo=UTC)

        # 1. Initial failed charge event
        enqueue_event(
            pg_conn,
            provider="stripe",
            provider_event_id="evt_tel_fail_01",
            event_time=t0,
            payload={
                "id": "evt_tel_fail_01",
                "type": "charge.failed",
                "created": int(t0.timestamp()),
                "data": {
                    "object": {
                        "id": "ch_tel_01",
                        "customer": "cus_tel_01",
                        "invoice": "inv_tel_01",
                        "amount": 12000,
                        "currency": "usd",
                        "status": "failed",
                        "failure_code": "insufficient_funds",
                        "metadata": {"gateway_latency_ms": 215, "attempt_no": 1},
                    }
                },
            },
        )
        # 2. Explicitly linked recovery retry charge event on the same invoice & original_transaction_id
        enqueue_event(
            pg_conn,
            provider="stripe",
            provider_event_id="evt_tel_succ_02",
            event_time=t_retry,
            payload={
                "id": "evt_tel_succ_02",
                "type": "charge.succeeded",
                "created": int(t_retry.timestamp()),
                "data": {
                    "object": {
                        "id": "ch_tel_01_retry",
                        "customer": "cus_tel_01",
                        "invoice": "inv_tel_01",
                        "amount": 12000,
                        "currency": "usd",
                        "status": "succeeded",
                        "metadata": {
                            "original_transaction_id": "ch_tel_01",
                            "gateway_latency_ms": 140,
                            "attempt_no": 2,
                            "retry_model_version": "v_tel_test",
                        },
                    }
                },
            },
        )
        res = process_inbox_batch(pg_conn, limit=10, ignore_backoff=True)
        assert res["processed"] == 2

        att_rows = pg_conn.execute(
            "SELECT transaction_id, stage, latency_ms, success FROM ops.payment_attempts ORDER BY attempted_at ASC"
        ).fetchall()
        assert len(att_rows) == 2
        assert att_rows[0] == ("ch_tel_01", "authorize", 215, False)
        assert att_rows[1] == ("ch_tel_01_retry", "capture", 140, True)

        ro_row = pg_conn.execute(
            "SELECT transaction_id, outcome, recovered_usd, model_version FROM ops.retry_outcomes"
        ).fetchone()
        assert ro_row == ("ch_tel_01", "recovered", 120.0, "v_tel_test")

    def test_anomaly_watermark_prevents_old_alerts_crowding_out_new(self, pg_conn, tmp_path: Path):
        _seed_dense_ops_attempts(pg_conn, rails=("stripe", "plaid"), buckets=70, step_minutes=15)
        train_baseline_from_live_db(
            pg_conn,
            actor_username="pytest_wm",
            base_registry_dir=tmp_path / "reg",
            promote_baseline=True,
        )
        cache = ModelServingCache()
        first = score_and_persist_ops_anomalies(
            pg_conn, cache, lookback_days=7, max_new_anomalies=3
        )
        assert first["persisted_anomalies"] >= 1
        assert first["watermark_after"] is not None

        # Second immediate run over identical window scores 0 unseen buckets
        second = score_and_persist_ops_anomalies(
            pg_conn, cache, lookback_days=7, max_new_anomalies=3
        )
        assert second["scored_buckets"] == 0
        assert second["persisted_anomalies"] == 0

        # Inject a brand-new unseen anomaly AFTER the watermark -> must NOT be crowded out
        future_ts = datetime.fromisoformat(first["watermark_after"]) + timedelta(minutes=15)
        for k in range(4):
            pg_conn.execute(
                """
                INSERT INTO ops.payment_attempts (
                    attempt_id, transaction_id, rail, stage, attempt_no,
                    latency_ms, success, error_code, attempted_at
                ) VALUES (%s, %s, 'plaid', 'authorize', 1, 2500, FALSE, 'gateway_timeout', %s)
                """,
                [f"att_unseen_{k}", f"txn_unseen_{k}", future_ts + timedelta(seconds=k * 10)],
            )
        third = score_and_persist_ops_anomalies(
            pg_conn, cache, lookback_days=7, max_new_anomalies=3
        )
        assert third["scored_buckets"] >= 1
        assert third["persisted_anomalies"] >= 1

    def test_promote_endpoint_enforces_evaluation_and_dl_gates(
        self, pg_test_url, pg_conn, monkeypatch, tmp_path: Path
    ):
        client = _login_client(pg_test_url, monkeypatch, "admin", "admin")

        p1, sha1 = save_immutable_artifact(
            "decline_retry",
            "v_fail_gate",
            {"model": "m", "feature_columns": ["a"]},
            base_dir=tmp_path,
        )
        register_model_version(
            pg_conn,
            model_name="decline_retry",
            version="v_fail_gate",
            artifact_path=p1,
            artifact_sha256=sha1,
            dataset_snapshot_id="s1",
            feature_definition_version="f1",
            feature_columns=["a"],
            baseline_comparison={"gate_passed": False},
            stage="candidate",
            evaluation_passed=False,
        )

        p2, sha2 = save_immutable_artifact(
            "ops_anomaly",
            "v_dl_unverified",
            {"model": "dl", "feature_columns": ["a"]},
            base_dir=tmp_path,
        )
        register_model_version(
            pg_conn,
            model_name="ops_anomaly",
            version="v_dl_unverified",
            artifact_path=p2,
            artifact_sha256=sha2,
            dataset_snapshot_id="s2",
            feature_definition_version="f2",
            feature_columns=["a"],
            baseline_comparison={
                "detector_family": "lstm_autoencoder",
                "gate_passed": True,
                "feasible_for_dl": False,
                "shadow_evaluated": False,
            },
            stage="candidate",
            evaluation_passed=True,
        )
        pg_conn.commit()

        r_fail = client.post(
            "/api/ml/models/promote",
            json={
                "model_name": "decline_retry",
                "version": "v_fail_gate",
                "target_stage": "production",
            },
        )
        assert r_fail.status_code == 422

        r_dl = client.post(
            "/api/ml/models/promote",
            json={
                "model_name": "ops_anomaly",
                "version": "v_dl_unverified",
                "target_stage": "production",
            },
        )
        assert r_dl.status_code == 422

    def test_ci_cli_smoke_and_pipeline_gate_failure_exit_code(self, pg_test_url, monkeypatch):
        # 1. Offline CPU anomaly smoke command used by PR CI succeeds with --skip-live-train
        monkeypatch.setattr(
            "sys.argv",
            ["train_ops_anomaly", "--run-synthetic-dl-experiment", "--skip-live-train"],
        )
        ops_anom_mod.main()

        # 2. Governed pipeline CLI exits non-zero when --require-gates is set on insufficient empty DB
        monkeypatch.setattr(
            "sys.argv",
            ["pipeline", "--db-url", pg_test_url, "--model", "retry", "--require-gates"],
        )
        with pytest.raises(SystemExit) as exc_info:
            ml_pipeline_mod.main()
        assert exc_info.value.code != 0
