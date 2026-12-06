#!/usr/bin/env python3
"""
Phase 1 Reference Financial Cases, Currency/FX Precision, Reconciliation,
Double-Entry Journal, and Honest Report State Tests.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from scripts.api.webhooks import app
from scripts.db.reconciliation import (
    ConflictError,
    confirm_settlement_match,
    correct_settlement_match,
    create_candidate_match,
    get_reconciliation_overview,
    post_journal_entry,
    reverse_journal_entry,
)
from scripts.ingestion.common import _date_fields
from scripts.utils.currency import (
    from_minor_units,
    get_minor_unit_exponent,
    minor_to_usd,
    resolve_fx_rate,
    to_minor_units,
)


class TestCurrencyAndFX:
    """Reference financial tests for USD, EUR, zero-decimal JPY, and 3-decimal KWD."""

    def test_minor_unit_conversions_and_usd_math(self):
        assert get_minor_unit_exponent("USD") == 2
        assert get_minor_unit_exponent("EUR") == 2
        assert get_minor_unit_exponent("JPY") == 0
        assert get_minor_unit_exponent("KWD") == 3

        assert to_minor_units("123.45", "USD") == 12345
        assert to_minor_units("100.00", "EUR") == 10000
        assert to_minor_units("10000", "JPY") == 10000
        assert to_minor_units("10.250", "KWD") == 10250

        assert from_minor_units(10000, "JPY") == Decimal("10000")
        assert minor_to_usd(10000, "USD", "1.0") == Decimal("100.00")
        assert minor_to_usd(10000, "EUR", "1.0870") == Decimal("108.70")
        assert minor_to_usd(10000, "JPY", "0.0067") == Decimal("67.00")
        assert minor_to_usd(10000, "KWD", "3.2500") == Decimal("32.50")

    def test_postgres_generated_columns_usd_eur_jpy_kwd(self, pg_conn):
        """Verify PostgreSQL STORED generated columns compute USD, EUR, JPY, and KWD accurately."""
        pg_conn.execute(
            """
            INSERT INTO transactions
            (transaction_id, idempotency_key, occurred_at, posted_at, type, status, source,
             amount, currency, fx_rate, fx_rate_source, fx_rate_date, net_amount, fee_amount, basis)
            VALUES
            ('ref_usd', 'idem_ref_usd', '2026-05-01', '2026-05-01', 'charge', 'succeeded', 'stripe',
             10000, 'USD', 1.0, 'base_usd', '2026-05-01', 9710, 290, 'cash'),
            ('ref_eur', 'idem_ref_eur', '2026-05-01', '2026-05-01', 'charge', 'succeeded', 'adyen',
             10000, 'EUR', 1.0870, 'ecb_reference', '2026-05-01', 9710, 290, 'cash'),
            ('ref_jpy', 'idem_ref_jpy', '2026-05-01', '2026-05-01', 'charge', 'succeeded', 'stripe',
             10000, 'JPY', 0.0067, 'boj_reference', '2026-05-01', 9710, 290, 'cash'),
            ('ref_kwd', 'idem_ref_kwd', '2026-05-01', '2026-05-01', 'charge', 'succeeded', 'wire',
             10000, 'KWD', 3.2500, 'cbk_reference', '2026-05-01', 10000, 0, 'cash')
            """
        )

        rows = {
            r[0]: (round(r[1], 4), round(r[2], 4), round(r[3], 4))
            for r in pg_conn.execute(
                """
                SELECT transaction_id, amount_usd, net_amount_usd, fee_amount_usd
                FROM transactions
                WHERE transaction_id IN ('ref_usd', 'ref_eur', 'ref_jpy', 'ref_kwd')
                """
            ).fetchall()
        }

        assert rows["ref_usd"] == (100.0, 97.1, 2.9)
        assert rows["ref_eur"] == (108.7, 105.5477, 3.1523)
        assert rows["ref_jpy"] == (67.0, 65.057, 1.943)
        assert rows["ref_kwd"] == (32.5, 32.5, 0.0)

    def test_dated_fx_lookup_rejects_missing_rate_instead_of_defaulting_to_one(self, pg_conn):
        with pytest.raises(ValueError, match="No dated USD FX rate"):
            resolve_fx_rate(pg_conn, "EUR", date(2020, 1, 1))

        rate, source, rdate = resolve_fx_rate(pg_conn, "JPY", date(2026, 5, 1))
        assert rate == pytest.approx(0.0067)
        assert source == "boj_reference"
        assert rdate == date(2025, 1, 1)


class TestReconciliationAndJournal:
    """Settlement matching, competing confirmation prevention, and double-entry accounting."""

    def test_settlement_match_lifecycle_and_competing_confirmation_blocked(self, pg_conn):
        now = datetime.now(UTC)
        txn = {
            "transaction_id": "po_test_001",
            "idempotency_key": "idem_po_001",
            "occurred_at": now,
            "posted_at": now,
            "type": "payout",
            "status": "succeeded",
            "source": "stripe",
            "amount": 50000,
            "currency": "USD",
            "fx_rate": 1.0,
            "net_amount": -50000,
            "fee_amount": 0,
            "basis": "cash",
        }
        txn.update(_date_fields(now))
        # Use direct SQL on pg_conn
        pg_conn.execute(
            """
            INSERT INTO transactions
            (transaction_id, idempotency_key, occurred_at, posted_at, type, status, source,
             amount, currency, fx_rate, net_amount, fee_amount, basis)
            VALUES (%s, %s, %s, %s, 'payout', 'succeeded', 'stripe', 50000, 'USD', 1.0, -50000, 0, 'cash')
            """,
            [txn["transaction_id"], txn["idempotency_key"], now, now],
        )

        c1 = create_candidate_match(
            pg_conn, "po_test_001", "dep_bank_001", 50000, 49850, "USD", notes="Fee diff -$1.50"
        )
        c2 = create_candidate_match(
            pg_conn,
            "po_test_001",
            "dep_bank_002",
            50000,
            50000,
            "USD",
            ambiguity_reason="Two candidate deposits on same date",
        )
        overview_before = get_reconciliation_overview(pg_conn)
        assert len(overview_before["candidate_matches"]) == 1
        assert len(overview_before["ambiguous_matches"]) == 1
        assert len(overview_before["amount_differences"]) == 1
        assert any(
            u["payout_transaction_id"] == "po_test_001"
            for u in overview_before["unmatched_entries"]
        )

        confirmed = confirm_settlement_match(pg_conn, c1["match_id"], "cfo")
        assert confirmed["status"] == "confirmed"

        # Competing confirmation for same payout must fail with ConflictError
        with pytest.raises(ConflictError):
            confirm_settlement_match(pg_conn, c2["match_id"], "cfo")

        # Correction supersedes c1 atomically
        corrected = correct_settlement_match(
            pg_conn, c1["match_id"], "dep_bank_002", 50000, "cfo", "Matched exact deposit"
        )
        assert corrected["status"] == "confirmed"
        overview_after = get_reconciliation_overview(pg_conn)
        assert len(overview_after["confirmed_matches"]) == 1
        assert len(overview_after["corrected_matches"]) == 1
        assert not any(
            u["payout_transaction_id"] == "po_test_001" for u in overview_after["unmatched_entries"]
        )

    def test_one_to_many_split_allocation(self, pg_conn):
        m = create_candidate_match(
            pg_conn,
            "po_split_group",
            "dep_batch_999",
            100000,
            100000,
            "EUR",
            allocation_mode="split_allocation",
        )
        res = confirm_settlement_match(
            pg_conn,
            m["match_id"],
            "cfo",
            allocations=[
                {"payout_transaction_id": "po_part_a", "allocated_amount_minor": 60000},
                {"payout_transaction_id": "po_part_b", "allocated_amount_minor": 40000},
            ],
        )
        assert res["status"] == "confirmed"
        alloc_cnt = pg_conn.execute(
            "SELECT COUNT(*), SUM(allocated_amount_minor) FROM settlement_allocations WHERE match_id = %s",
            [m["match_id"]],
        ).fetchone()
        assert alloc_cnt == (2, 100000)

    def test_balanced_double_entry_journal_and_atomic_reversal(self, pg_conn):
        # Unbalanced entry rejected
        with pytest.raises(ValueError, match="Unbalanced journal entry"):
            post_journal_entry(
                pg_conn,
                "Unbalanced test",
                "EUR",
                date(2026, 5, 1),
                [
                    {"account_code": "1010-checking", "side": "debit", "amount_minor": 10000},
                    {"account_code": "4000-revenue", "side": "credit", "amount_minor": 9900},
                ],
                "cfo",
            )

        entry = post_journal_entry(
            pg_conn,
            "Customer EUR invoice settlement",
            "EUR",
            date(2026, 5, 1),
            [
                {"account_code": "1010-checking", "side": "debit", "amount_minor": 10000},
                {"account_code": "4000-revenue", "side": "credit", "amount_minor": 10000},
            ],
            "cfo",
        )
        assert entry["status"] == "posted"
        assert entry["fx_rate"] == pytest.approx(1.0870)

        rev = reverse_journal_entry(
            pg_conn, entry["entry_id"], "cfo", "Customer chargeback reversal"
        )
        assert rev["reversed_entry_id"] == entry["entry_id"]
        orig_status = pg_conn.execute(
            "SELECT status FROM journal_entries WHERE entry_id = %s", [entry["entry_id"]]
        ).fetchone()[0]
        assert orig_status == "reversed"

        # Double reversal rejected
        with pytest.raises(ConflictError):
            reverse_journal_entry(pg_conn, entry["entry_id"], "cfo", "Duplicate reversal")


class TestHonestReportsAndTraceability:
    """Verify honest report states, zero preservation, and report-to-SQL parity."""

    @pytest.fixture
    def auth_client(self, pg_test_url, monkeypatch):
        monkeypatch.setattr("scripts.api.webhooks.DATABASE_URL", pg_test_url)
        c = TestClient(app)
        login_res = c.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        token = login_res.json()["token"]
        c.headers.update({"Authorization": f"Bearer {token}"})
        return c, pg_test_url

    def test_empty_db_reports_preserve_zeros_and_unavailable_states(self, auth_client):
        client, _ = auth_client

        ops = client.get("/reports/ops")
        assert ops.status_code == 200
        ops_json = ops.json()
        assert ops_json["transaction_monitoring"]["total_transactions"] == 0
        assert ops_json["transaction_monitoring"]["throughput_tps"] is None
        assert ops_json["ai_anomaly_detection"]["system_health_score"] is None
        assert ops_json["ai_anomaly_detection"]["anomalies_flagged"] == []
        assert ops_json["payment_processing_metrics"]["avg_gateway_latency_ms"] is None
        assert ops_json["automation_performance"]["automated_recovery_rate_pct"] is None
        assert ops_json["data_state"]["status"] == "empty"
        assert ops_json["data_state"]["latest_source_event_at"] is None

        ar = client.get("/reports/ar-aging")
        assert ar.status_code == 200
        ar_json = ar.json()
        assert ar_json["summary"]["total_outstanding_usd"] == 0
        assert ar_json["collection_efficiency"]["dso_days"] is None
        assert ar_json["collection_efficiency"]["cei_pct"] is None
        assert all(b["invoice_count"] == 0 for b in ar_json["buckets"])
        assert "Unavailable" in ar_json["collection_efficiency"]["dso_status"]

    def test_manual_jpy_transaction_and_report_sql_parity(self, auth_client, pg_conn):
        client, _ = auth_client
        # Create a 10,000 JPY charge (0-decimal currency -> $67.00 at 0.0067)
        res = client.post(
            "/transactions/manual",
            json={
                "amount": 10000,
                "currency": "JPY",
                "type": "charge",
                "status": "succeeded",
                "source": "stripe",
                "basis": "cash",
                "description": "Tokyo enterprise invoice",
            },
        )
        assert res.status_code == 201
        created = res.json()
        assert created["amount_minor"] == 10000
        assert created["amount_usd"] == 67.0
        assert created["fx_rate_source"] == "boj_reference"

        # Verify SQL parity on /reports/executive
        exec_res = client.get("/reports/executive")
        assert exec_res.status_code == 200
        exec_json = exec_res.json()
        sql_sum = pg_conn.execute(
            "SELECT ROUND(COALESCE(SUM(amount_usd), 0)::numeric, 2)::double precision FROM transactions"
        ).fetchone()[0]
        assert exec_json["total_transactions"] == 1
        assert exec_json["total_revenue_30d"] == sql_sum == 67.0
        assert exec_json["data_state"]["latest_source_event_at"] is not None
        assert exec_json["data_state"]["retrieved_at"] is not None

        # Unsupported currency rejected cleanly
        bad_cur = client.post(
            "/transactions/manual",
            json={"amount": 100, "currency": "ZZZ", "type": "charge"},
        )
        assert bad_cur.status_code == 422
