#!/usr/bin/env python3
"""
Phase 2 Tests: Durable Event Inbox, Deduplication, Out-of-Order & Delayed
Convergence, Quarantine, Checkpoints, Bounded Replay, Retention, and
Incremental vs Full-Rebuild Recomputation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from scripts.api.webhooks import app
from scripts.ingestion.inbox import (
    _apply_transaction_mutation_atomic,
    enqueue_event,
    is_transition_allowed,
    process_inbox_batch,
    process_inbox_event,
    purge_expired_payloads,
    recompute_full_rebuild,
    recompute_incremental,
    replay_inbox_window,
)


def _stripe_charge_event(
    event_id: str,
    txn_id: str,
    amount: int,
    created_dt: datetime,
    *,
    status: str = "succeeded",
    evt_type: str = "charge.succeeded",
    extra_obj: dict | None = None,
) -> dict:
    obj = {
        "id": txn_id,
        "amount": amount,
        "currency": "usd",
        "status": status,
        "created": int(created_dt.timestamp()),
        "customer": "cus_phase2",
        "metadata": {"product_line": "subscriptions"},
    }
    if extra_obj:
        obj.update(extra_obj)
    return {
        "id": event_id,
        "type": evt_type,
        "created": int(created_dt.timestamp()),
        "data": {"object": obj},
    }


class TestEventInboxAndRetention:
    def test_sensitive_fields_scrubbed_and_retention_purge(self, pg_conn):
        evt = _stripe_charge_event(
            "evt_pii_001",
            "ch_pii_001",
            10000,
            datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            extra_obj={
                "card": {"number": "4242424242424242", "cvc": "999"},
                "access_token": "tok_secret_abc",
            },
        )
        res = enqueue_event(pg_conn, "stripe", "evt_pii_001", evt, retention_days=1)
        assert res["accepted"] is True
        assert res["duplicate"] is False

        stored = pg_conn.execute(
            "SELECT payload_json, payload_sha256 FROM event_inbox WHERE inbox_id = %s",
            [res["inbox_id"]],
        ).fetchone()
        assert stored[0]["data"]["object"]["card"] == "[REDACTED]"
        assert stored[0]["data"]["object"]["access_token"] == "[REDACTED]"

        proc = process_inbox_event(pg_conn, res["inbox_id"])
        assert proc["status"] == "processed"

        # Before expiry, purge deletes nothing
        assert purge_expired_payloads(pg_conn, as_of=datetime.now(UTC)) == 0
        # Past retention window, payload_json cleared while hash preserved
        purged = purge_expired_payloads(pg_conn, as_of=datetime.now(UTC) + timedelta(days=2))
        assert purged == 1
        after = pg_conn.execute(
            "SELECT payload_json, payload_sha256, payload_purged_at FROM event_inbox WHERE inbox_id = %s",
            [res["inbox_id"]],
        ).fetchone()
        assert after[0] is None
        assert after[1] == stored[1]
        assert after[2] is not None

    def test_duplicate_event_deduplicated_no_double_effect(self, pg_conn):
        dt = datetime(2026, 6, 2, 10, 0, tzinfo=UTC)
        evt = _stripe_charge_event("evt_dup_001", "ch_dup_001", 20000, dt)

        r1 = enqueue_event(pg_conn, "stripe", "evt_dup_001", evt)
        r2 = enqueue_event(pg_conn, "stripe", "evt_dup_001", evt)
        assert r1["duplicate"] is False
        assert r2["duplicate"] is True
        assert r1["inbox_id"] == r2["inbox_id"]

        batch = process_inbox_batch(pg_conn)
        assert batch["processed"] == 1
        recomp = recompute_incremental(pg_conn)
        assert recomp["rows_processed"] >= 1

        cnt = pg_conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE transaction_id = 'ch_dup_001'"
        ).fetchone()[0]
        assert cnt == 1


class TestConvergenceQuarantineAndReplay:
    def test_transition_rules_and_reordered_delivery_convergence(self, pg_conn):
        assert is_transition_allowed("pending", "succeeded") is True
        assert is_transition_allowed("succeeded", "pending") is False

        t_early = datetime(2026, 6, 3, 9, 0, tzinfo=UTC)
        t_late = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)

        # Out-of-order: succeeded event arrives first, stale pending arrives second
        e_succeeded = _stripe_charge_event(
            "evt_ooo_2", "ch_ooo_1", 10000, t_late, status="succeeded", evt_type="charge.succeeded"
        )
        e_pending = _stripe_charge_event(
            "evt_ooo_1", "ch_ooo_1", 10000, t_early, status="pending", evt_type="charge.succeeded"
        )

        enqueue_event(pg_conn, "stripe", "evt_ooo_2", e_succeeded, event_time=t_late)
        enqueue_event(pg_conn, "stripe", "evt_ooo_1", e_pending, event_time=t_early)

        batch = process_inbox_batch(pg_conn)
        assert batch["processed"] == 2

        row = pg_conn.execute(
            "SELECT status, amount_usd FROM transactions WHERE transaction_id = 'ch_ooo_1'"
        ).fetchone()
        assert row == ("succeeded", 100.0)

    def test_interrupted_processing_retry_and_quarantine(self, pg_conn):
        dt = datetime(2026, 6, 4, 8, 0, tzinfo=UTC)
        e_flaky = _stripe_charge_event("evt_flaky_1", "ch_flaky_1", 5000, dt)
        e_poison = _stripe_charge_event("evt_poison_1", "ch_poison_1", 5000, dt)

        enqueue_event(pg_conn, "stripe", "evt_flaky_1", e_flaky, max_attempts=3)
        enqueue_event(pg_conn, "stripe", "evt_poison_1", e_poison, max_attempts=2)

        # Simulate crash/failure on both
        r1 = process_inbox_batch(pg_conn, fail_event_ids={"evt_flaky_1", "evt_poison_1"})
        assert r1["failed"] == 2

        # Second failure quarantines evt_poison_1 (max_attempts=2) while evt_flaky_1 succeeds
        r2 = process_inbox_batch(pg_conn, ignore_backoff=True, fail_event_ids={"evt_poison_1"})
        assert r2["processed"] == 1
        assert r2["quarantined"] == 1

        states = dict(
            pg_conn.execute(
                "SELECT provider_event_id, processing_state FROM event_inbox"
            ).fetchall()
        )
        assert states["evt_flaky_1"] == "processed"
        assert states["evt_poison_1"] == "quarantined"

        cp = pg_conn.execute(
            "SELECT last_checkpoint_seq FROM ingestion_checkpoints WHERE checkpoint_name = 'worker:stripe'"
        ).fetchone()
        assert cp is not None and cp[0] >= 1

    def test_delayed_backdated_correction_propagates_cumulative_cash_and_replay_is_idempotent(
        self, pg_conn
    ):
        d1 = datetime(2026, 6, 10, 10, 0, tzinfo=UTC)
        d2 = datetime(2026, 6, 11, 10, 0, tzinfo=UTC)
        d3 = datetime(2026, 6, 12, 10, 0, tzinfo=UTC)

        enqueue_event(
            pg_conn,
            "stripe",
            "evt_d1",
            _stripe_charge_event("evt_d1", "ch_d1", 10000, d1),
            event_time=d1,
        )
        enqueue_event(
            pg_conn,
            "stripe",
            "evt_d2",
            _stripe_charge_event("evt_d2", "ch_d2", 20000, d2),
            event_time=d2,
        )
        enqueue_event(
            pg_conn,
            "stripe",
            "evt_d3",
            _stripe_charge_event("evt_d3", "ch_d3", 30000, d3),
            event_time=d3,
        )
        process_inbox_batch(pg_conn)
        recompute_incremental(pg_conn)

        before_d3_cum = pg_conn.execute(
            "SELECT cumulative_cash_usd FROM analytics.daily_cash_summary WHERE cash_date = '2026-06-12'"
        ).fetchone()[0]

        # Delayed backdated charge arrives for d1 (2026-06-10)
        enqueue_event(
            pg_conn,
            "stripe",
            "evt_d1_late",
            _stripe_charge_event("evt_d1_late", "ch_d1_late", 10000, d1),
            event_time=d1,
        )
        process_inbox_batch(pg_conn)
        inc_stats = recompute_incremental(pg_conn)
        assert inc_stats["mode"] == "incremental"
        assert inc_stats["dirty_dates_count"] == 1
        assert inc_stats["cumulative_rows_updated"] == 3  # d1, d2, d3 propagated

        after_inc_rows = pg_conn.execute(
            "SELECT cash_date, net_flow_usd, cumulative_cash_usd FROM analytics.daily_cash_summary ORDER BY cash_date"
        ).fetchall()
        assert after_inc_rows[-1][2] > before_d3_cum

        # Incremental summary must match full rebuild identically
        full_stats = recompute_full_rebuild(pg_conn)
        assert full_stats["mode"] == "full_rebuild"
        assert inc_stats["rows_processed"] <= full_stats["rows_processed"]
        after_full_rows = pg_conn.execute(
            "SELECT cash_date, net_flow_usd, cumulative_cash_usd FROM analytics.daily_cash_summary ORDER BY cash_date"
        ).fetchall()
        assert after_inc_rows == after_full_rows

        # Bounded replay over completed batch creates NO duplicate financial effects
        replay_res = replay_inbox_window(pg_conn, actor_username="admin", max_events=100)
        assert replay_res["events_scanned"] == 4
        assert replay_res["events_replayed"] == 0
        assert replay_res["events_skipped_idempotent"] == 4
        after_replay_rows = pg_conn.execute(
            "SELECT cash_date, net_flow_usd, cumulative_cash_usd FROM analytics.daily_cash_summary ORDER BY cash_date"
        ).fetchall()
        assert after_replay_rows == after_full_rows


class TestPhase2APIEndpoints:
    def test_admin_replay_inbox_and_recompute_endpoints(self, pg_test_url, monkeypatch):
        monkeypatch.setattr("scripts.api.webhooks.DATABASE_URL", pg_test_url)
        monkeypatch.setattr("scripts.api.webhooks.STRIPE_WEBHOOK_SECRET", None)
        client = TestClient(app)

        # Unauthenticated rejected
        assert client.get("/api/ingestion/inbox").status_code == 401
        assert client.post("/api/admin/recompute/compare").status_code == 401

        login = client.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        headers = {"Authorization": f"Bearer {login.json()['token']}"}

        # Enqueue via Stripe webhook -> durable inbox receipt
        evt = _stripe_charge_event(
            "evt_api_p2_1", "ch_api_p2_1", 15000, datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
        )
        wh = client.post("/webhooks/stripe", json=evt)
        assert wh.status_code == 200
        assert wh.json()["status"] == "accepted"
        assert "inbox_id" in wh.json()

        inbox_status = client.get("/api/ingestion/inbox", headers=headers)
        assert inbox_status.status_code == 200
        assert "counts_by_state" in inbox_status.json()

        replay_res = client.post(
            "/api/admin/replay/trigger",
            headers=headers,
            json={"provider": "stripe", "max_events": 50},
        )
        assert replay_res.status_code == 200
        assert replay_res.json()["status"] == "completed"

        cmp_res = client.post("/api/admin/recompute/compare", headers=headers)
        assert cmp_res.status_code == 200
        assert cmp_res.json()["incremental"]["mode"] == "incremental"
        assert cmp_res.json()["full_rebuild"]["mode"] == "full_rebuild"


class TestPhase2ReviewHardening:
    def test_sql_constraint_error_preserves_retry_and_quarantine_tracking(self, pg_conn):
        # Unified payload with NULL amount violates PostgreSQL NOT NULL constraint inside DB write
        res_enq = enqueue_event(
            pg_conn,
            provider="unified",
            provider_event_id="evt_sql_fail_01",
            payload={
                "transaction_id": "txn_sql_fail_01",
                "occurred_at": datetime(2026, 7, 1, 10, 0, tzinfo=UTC).isoformat(),
                "type": "charge",
                "status": "succeeded",
                "source": "stripe",
                "amount": None,
                "net_amount": None,
                "currency": "USD",
                "fx_rate": 1.0,
            },
            max_attempts=2,
        )
        inbox_id = res_enq["inbox_id"]

        # First attempt fails cleanly on SQL / normalization inside savepoint -> failed (attempt=1)
        r1 = process_inbox_event(pg_conn, inbox_id)
        assert r1["status"] == "failed"
        assert r1["attempt"] == 1

        # Also test a genuine PostgreSQL IntegrityError/CheckViolation inside _apply_transaction_mutation_atomic
        # (non-existent currency or explicit DB NOT NULL breach on currency=None after passing int amount)
        res_enq2 = enqueue_event(
            pg_conn,
            provider="unified",
            provider_event_id="evt_sql_constraint_02",
            payload={
                "transaction_id": "txn_sql_constraint_02",
                "occurred_at": datetime(2026, 7, 1, 11, 0, tzinfo=UTC).isoformat(),
                "type": "charge",
                "status": "succeeded",
                "source": "stripe",
                "amount": 5000,
                "net_amount": 5000,
                "currency": "TOO_LONG_CURRENCY_CODE",  # exceeds CHAR(3) -> psycopg DataError in SQL
                "fx_rate": 1.0,
            },
            max_attempts=2,
        )
        r_a1 = process_inbox_event(pg_conn, res_enq2["inbox_id"])
        assert r_a1["status"] == "failed"
        r_a2 = process_inbox_event(pg_conn, res_enq2["inbox_id"])
        assert r_a2["status"] == "quarantined"

        row = pg_conn.execute(
            "SELECT processing_state, attempt_count, failure_details FROM event_inbox WHERE inbox_id = %s",
            [res_enq2["inbox_id"]],
        ).fetchone()
        assert row[0] == "quarantined"
        assert int(row[1]) == 2
        assert row[2] is not None

    def test_older_same_status_event_does_not_overwrite_newer_correction(self, pg_conn):
        t_older = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
        t_newer = datetime(2026, 7, 10, 14, 0, tzinfo=UTC)

        # Deliver the NEWER succeeded amount ($250.00) first
        with pg_conn.transaction():
            act1, _ = _apply_transaction_mutation_atomic(
                pg_conn,
                {
                    "transaction_id": "txn_ooo_amt_01",
                    "occurred_at": t_older,
                    "posted_at": t_newer,
                    "last_event_time": t_newer,
                    "last_event_version": 2,
                    "type": "charge",
                    "status": "succeeded",
                    "source": "stripe",
                    "amount": 25000,
                    "net_amount": 24500,
                    "fee_amount": 500,
                    "currency": "USD",
                    "fx_rate": 1.0,
                },
            )
            assert act1 == "inserted"

            # Now deliver OLDER same-status event ($100.00, t_older < t_newer)
            act2, _ = _apply_transaction_mutation_atomic(
                pg_conn,
                {
                    "transaction_id": "txn_ooo_amt_01",
                    "occurred_at": t_older,
                    "posted_at": t_older,
                    "last_event_time": t_older,
                    "last_event_version": 1,
                    "type": "charge",
                    "status": "succeeded",
                    "source": "stripe",
                    "amount": 10000,
                    "net_amount": 9800,
                    "fee_amount": 200,
                    "currency": "USD",
                    "fx_rate": 1.0,
                },
            )
            assert act2 == "ignored_stale"

        amt_usd = pg_conn.execute(
            "SELECT amount_usd FROM transactions WHERE transaction_id = 'txn_ooo_amt_01'"
        ).fetchone()[0]
        assert float(amt_usd) == 250.0
