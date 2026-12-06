#!/usr/bin/env python3
"""
End-to-End Acceptance Demonstration (Plan Section 11):
Follows a single payment incident lifecycle through:
  1. Durable inbox receipt (with sensitive-field scrubbing)
  2. Duplicate delivery idempotency (incrementing duplicate_count, no double rows)
  3. Delayed settlement + interrupted worker processing + bounded replay convergence
  4. Financial ledger, reconciliation & incremental cash report parity
  5. Anomaly detection & AIOps incident correlation / acknowledge / resolve (MTTD/MTTA/MTTR)
  6. Reproducible ML model evaluation, promotion, online scoring & safe rollback
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from scripts.aiops.incidents import correlate_signals_and_hypothesize
from scripts.api.webhooks import app
from scripts.db.reconciliation import (
    confirm_settlement_match,
    create_candidate_match,
    post_journal_entry,
)
from scripts.ingestion.inbox import (
    enqueue_event,
    process_inbox_batch,
    recompute_incremental,
    replay_inbox_window,
)
from scripts.ml.ops_features import audit_anomaly_feasibility
from scripts.ml.pipeline import run_retry_pipeline
from scripts.ml.registry import ModelServingCache, promote_model_version
from scripts.ml.score_ops_anomaly import score_and_persist_ops_anomalies
from scripts.ml.train_ops_anomaly import train_baseline_from_live_db
from scripts.utils.phase6_governance import create_logical_backup


def test_end_to_end_payment_incident_lifecycle(pg_test_url, pg_conn, monkeypatch, tmp_path: Path):
    monkeypatch.setattr("scripts.api.webhooks.DATABASE_URL", pg_test_url)
    # Allow unsigned synthetic webhook payloads in test mode
    monkeypatch.setattr("scripts.api.webhooks.STRIPE_WEBHOOK_SECRET", "")

    client = TestClient(app)
    login = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
    assert login.status_code == 200
    client.headers.update({"Authorization": f"Bearer {login.json()['token']}"})

    now = datetime.now(UTC).replace(microsecond=0)
    incident_txn_id = "ch_e2e_incident_001"
    provider_evt_fail = "evt_e2e_fail_001"

    # ------------------------------------------------------------------
    # 1 & 2. Durable receipt + Duplicate delivery via Stripe webhook
    # ------------------------------------------------------------------
    fail_event_payload = {
        "id": provider_evt_fail,
        "type": "charge.failed",
        "created": int((now - timedelta(hours=2)).timestamp()),
        "data": {
            "object": {
                "id": incident_txn_id,
                "customer": "cus_e2e_01",
                "amount": 150000,  # $1,500.00
                "currency": "usd",
                "status": "failed",
                "created": int((now - timedelta(hours=2)).timestamp()),
                "last_payment_error": {
                    "code": "insufficient_funds",
                    "payment_method": {
                        "card": {"brand": "visa", "funding": "debit", "token": "tok_secret_123"}
                    },
                },
            }
        },
    }

    r1 = client.post("/webhooks/stripe", json=fail_event_payload)
    assert r1.status_code in (200, 202), r1.text
    assert r1.json()["duplicate"] is False
    r2 = client.post("/webhooks/stripe", json=fail_event_payload)
    assert r2.status_code in (200, 202), r2.text
    assert r2.json()["duplicate"] is True

    inbox_rows = pg_conn.execute(
        """
        SELECT inbox_id, payload_json::text
        FROM event_inbox
        WHERE provider = 'stripe' AND provider_event_id = %s
        """,
        [provider_evt_fail],
    ).fetchall()
    assert len(inbox_rows) == 1
    assert "tok_secret_123" not in inbox_rows[0][1]  # sensitive field scrubbed

    # Process inbox batch if not yet applied
    process_inbox_batch(pg_conn, limit=25, ignore_backoff=True)
    cnt_txns = pg_conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE transaction_id LIKE %s OR idempotency_key LIKE %s",
        [f"%{incident_txn_id}%", f"%{provider_evt_fail}%"],
    ).fetchone()[0]
    assert cnt_txns == 1

    # ------------------------------------------------------------------
    # 3. Simulate interrupted worker & late settlement -> bounded replay
    # ------------------------------------------------------------------
    # Enqueue an event whose worker crashed before applying it to ledger
    enqueue_event(
        pg_conn,
        provider="stripe",
        provider_event_id="evt_e2e_interrupted_001",
        event_time=now - timedelta(hours=1),
        payload={
            "id": "evt_e2e_interrupted_001",
            "type": "charge.failed",
            "created": int((now - timedelta(hours=1)).timestamp()),
            "data": {
                "object": {
                    "id": "ch_e2e_interrupted_001",
                    "customer": "cus_e2e_02",
                    "amount": 50000,
                    "currency": "usd",
                    "status": "failed",
                    "created": int((now - timedelta(hours=1)).timestamp()),
                    "last_payment_error": {"code": "processing_error"},
                }
            },
        },
    )
    pg_conn.execute(
        """
        UPDATE event_inbox
        SET processing_state = 'failed', failure_details = 'Simulated worker interruption'
        WHERE provider = 'stripe' AND provider_event_id IN (%s, 'evt_e2e_interrupted_001')
        """,
        [provider_evt_fail],
    )
    pg_conn.commit()
    replay_res = client.post(
        "/api/admin/replay/trigger",
        json={
            "provider": "stripe",
            "window_start": (now - timedelta(hours=24)).isoformat(),
            "window_end": (now + timedelta(minutes=5)).isoformat(),
            "max_events": 100,
            "include_processed": True,
            "reason": "E2E recovery after worker interruption",
        },
    )
    assert replay_res.status_code == 200, replay_res.text
    replay_body = replay_res.json()
    assert replay_body["events_replayed"] >= 1
    assert replay_body["events_skipped_idempotent"] >= 1

    # Re-enqueue recovered succeeded event + delayed settlement match & balanced journal entry
    succ_payload = {
        "id": "evt_e2e_succ_002",
        "type": "charge.succeeded",
        "created": int(now.timestamp()),
        "data": {
            "object": {
                "id": "ch_e2e_recovered_002",
                "customer": "cus_e2e_01",
                "amount": 150000,
                "currency": "usd",
                "status": "succeeded",
                "created": int(now.timestamp()),
            }
        },
    }
    assert client.post("/webhooks/stripe", json=succ_payload).status_code in (200, 202)
    process_inbox_batch(pg_conn, limit=25, ignore_backoff=True)
    replay_inbox_window(
        pg_conn,
        actor_username="admin",
        provider="stripe",
        window_start=now - timedelta(hours=24),
        window_end=now + timedelta(minutes=5),
    )

    # Reconcile delayed bank settlement + balanced double-entry journal
    match = create_candidate_match(
        pg_conn,
        payout_transaction_id="ch_e2e_recovered_002",
        settlement_reference="bank_settle_e2e_001",
        expected_amount_minor=150000,
        matched_amount_minor=150000,
        currency="USD",
        notes="E2E delayed settlement acceptance match",
    )
    confirm_settlement_match(pg_conn, match["match_id"], "ops")
    post_journal_entry(
        pg_conn,
        description="E2E settlement posting",
        currency="USD",
        entry_date=now.date(),
        created_by="admin",
        reference_txn_id="ch_e2e_recovered_002",
        lines=[
            {"account_code": "1010_bank_clearing", "side": "debit", "amount_minor": 150000},
            {"account_code": "1200_ar_clearing", "side": "credit", "amount_minor": 150000},
        ],
    )
    inc_cash = recompute_incremental(pg_conn, from_date=now.date())
    pg_conn.commit()
    assert int(inc_cash["cumulative_rows_updated"]) >= 1

    # ------------------------------------------------------------------
    # 4. Report-to-SQL convergence check
    # ------------------------------------------------------------------
    cf_res = client.get("/reports/cashflow")
    assert cf_res.status_code == 200
    cf_json = cf_res.json()
    sql_cash = pg_conn.execute(
        """
        SELECT COALESCE(SUM(CASE WHEN type IN ('charge', 'invoice_payment', 'ach_debit') AND status = 'succeeded'
                          THEN net_amount_usd ELSE 0 END), 0)
        FROM transactions
        """
    ).fetchone()[0]
    assert abs(float(cf_json["inflows_30d"]) - float(sql_cash)) < 0.01
    assert cf_json["data_state"]["status"] in ("fresh", "stale")

    # ------------------------------------------------------------------
    # 5. Anomaly detection & AIOps Incident handling (MTTD -> MTTA -> MTTR)
    # ------------------------------------------------------------------
    with pg_conn.cursor() as cur:
        rows = []
        idx = 0
        for rail in ("stripe", "plaid"):
            for b in range(65):
                ts = now - timedelta(minutes=(65 - b) * 15)
                is_spike = rail == "stripe" and b >= 60
                for k in range(3):
                    idx += 1
                    rows.append(
                        (
                            f"e2e_att_{idx}",
                            f"e2e_txn_{idx}",
                            rail,
                            "authorize",
                            1,
                            2100 if is_spike else 110 + (b % 4) * 10,
                            not (is_spike and k < 2),
                            "gateway_timeout" if is_spike and k < 2 else None,
                            ts + timedelta(seconds=k * 20),
                        )
                    )
        cur.executemany(
            """
            INSERT INTO ops.payment_attempts (
                attempt_id, transaction_id, rail, stage, attempt_no,
                latency_ms, success, error_code, attempted_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            rows,
        )

    assert audit_anomaly_feasibility(pg_conn)["feasible_for_dl"] is True
    train_baseline_from_live_db(
        pg_conn, actor_username="e2e_ml", base_registry_dir=tmp_path / "reg", promote_baseline=True
    )
    scored_anom = score_and_persist_ops_anomalies(
        pg_conn, ModelServingCache(), lookback_days=7, max_new_anomalies=10
    )
    assert scored_anom["persisted_anomalies"] >= 1

    pg_conn.commit()
    corr = correlate_signals_and_hypothesize(pg_conn, auto_open_incidents=True)
    assert corr["opened_incident"] is not None
    inc_id = corr["opened_incident"]["incident_id"]
    pg_conn.commit()

    ops_client = TestClient(app)
    ops_tok = ops_client.post(
        "/api/auth/login", json={"username": "ops", "password": "ops"}
    ).json()["token"]
    ops_client.headers.update({"Authorization": f"Bearer {ops_tok}"})

    ack_res = ops_client.post(
        f"/api/aiops/incidents/{inc_id}/acknowledge", json={"note": "Investigating stripe spike"}
    )
    assert ack_res.status_code == 200
    assert ack_res.json()["mtta_seconds"] >= 0.0

    res_res = ops_client.post(
        f"/api/aiops/incidents/{inc_id}/resolve",
        json={"resolution_notes": "Stripe gateway recovered; duplicate inbox events deduplicated."},
    )
    assert res_res.status_code == 200
    assert res_res.json()["state"] == "resolved"
    assert res_res.json()["mttr_seconds"] >= 0.0

    # ------------------------------------------------------------------
    # 6. Model evaluation, promotion, online scoring & rollback
    # ------------------------------------------------------------------
    rng = np.random.default_rng(77)
    t_rows = []
    o_rows = []
    for i in range(90):
        occ = now - timedelta(days=9 + (i % 45))
        amt = float(round(30.0 + rng.uniform(10, 400), 2))
        amt_minor = int(round(amt * 100))
        fee_minor = int(round(amt_minor * 0.029)) + 30
        dc = ["insufficient_funds", "processing_error", "stolen_card"][i % 3]
        tid = f"txn_e2e_ml_{i}"
        t_rows.append(
            (
                tid,
                "stripe",
                f"cus_ml_{i % 15}",
                amt_minor,
                amt_minor - fee_minor,
                fee_minor,
                "USD",
                1.0,
                "charge",
                "failed",
                occ,
                occ.date(),
                occ.year,
                occ.month,
                dc,
                '{"card_brand": "visa", "card_funding": "credit"}',
            )
        )
        rec = dc != "stolen_card"
        if rec:
            succ_occ = occ + timedelta(hours=8)
            t_rows.append(
                (
                    f"{tid}_succ",
                    "stripe",
                    f"cus_ml_{i % 15}",
                    amt_minor,
                    amt_minor - fee_minor,
                    fee_minor,
                    "USD",
                    1.0,
                    "charge",
                    "succeeded",
                    succ_occ,
                    succ_occ.date(),
                    succ_occ.year,
                    succ_occ.month,
                    None,
                    '{"card_brand": "visa", "card_funding": "credit"}',
                )
            )
        o_rows.append(
            (
                f"out_e2e_{i}",
                tid,
                "stripe",
                occ + timedelta(hours=8),
                1,
                "recovered" if rec else "failed",
                amt if rec else 0.0,
                "seed",
            )
        )
    with pg_conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO transactions (
                transaction_id, source, customer_id, amount, net_amount, fee_amount,
                currency, fx_rate, type, status, occurred_at, occurred_date,
                occurred_year, occurred_month, decline_code, metadata_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            t_rows,
        )
        cur.executemany(
            """
            INSERT INTO ops.retry_outcomes (
                outcome_id, transaction_id, rail, attempted_at, attempt_no,
                outcome, recovered_usd, model_version
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            o_rows,
        )

    p1 = run_retry_pipeline(
        pg_conn, actor_username="e2e", base_registry_dir=tmp_path / "ml_reg", target_stage="shadow"
    )
    assert p1["gate_passed"], p1
    promote_model_version(
        pg_conn, "decline_retry", p1["version"], "production", "admin", reason="Initial baseline"
    )
    p2 = run_retry_pipeline(
        pg_conn, actor_username="e2e", base_registry_dir=tmp_path / "ml_reg", target_stage="shadow"
    )
    pg_conn.commit()

    prom_res = client.post(
        "/api/ml/models/promote",
        json={
            "model_name": "decline_retry",
            "version": p2["version"],
            "target_stage": "production",
            "reason": "E2E challenger rollout",
        },
    )
    assert prom_res.status_code == 200, prom_res.text

    score_res = ops_client.post(
        "/api/ml/predict/retry",
        json={
            "transaction_id": incident_txn_id,
            "amount_usd": 1500.0,
            "decline_code": "insufficient_funds",
            "card_brand": "visa",
            "card_funding": "debit",
        },
    )
    assert score_res.status_code == 200
    assert score_res.json()["model_version"] == p2["version"]

    # Rollback to p1
    rb_res = client.post(
        "/api/ml/models/rollback",
        json={"model_name": "decline_retry", "reason": "E2E verified rollback drill"},
    )
    assert rb_res.status_code == 200, rb_res.text
    assert rb_res.json()["restored_version"] == p1["version"]

    # Logical backup snapshot completes cleanly with all entities accounted for
    bak = create_logical_backup(pg_conn)
    assert len(bak["tables"]["transactions"]["rows"]) >= 90
    assert len(bak["tables"]["event_inbox"]["rows"]) >= 3
    assert len(bak["tables"]["settlement_matches"]["rows"]) >= 1
    assert len(bak["tables"]["journal_entries"]["rows"]) >= 1
    assert len(bak["tables"]["ml.model_versions"]["rows"]) >= 3
