"""
LedgerFlow: Durable Event Inbox, Retryable Worker, Bounded Replay & Incremental Recomputation

Implements Phase 2 requirements:
  - Durable event inbox with provider event ID deduplication, schema version,
    receipt time, event time, processing state, payload reference, and failure details.
  - Sensitive-field scrubbing, payload retention policy (`retain_until`), and purge rules.
  - Allowed transaction state transitions & out-of-order/late-correction guards.
  - Atomic commit of ledger mutations, dirty-period markers, and inbox processing status.
  - Retryable worker with exponential backoff, quarantine, checkpoints, and bounded replay.
  - Incremental recomputation of affected reporting periods and cumulative balances
    compared against full rebuilds (runtime and rows processed).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from scripts.api.auth_db import record_admin_action
from scripts.db.connection import normalize_database_url, open_direct_conn
from scripts.ingestion.common import (
    _date_fields,
    normalize_plaid_transaction,
    normalize_stripe_event,
)

DEFAULT_RETENTION_DAYS = 90
MAX_REPLAY_LIMIT = 5000

SENSITIVE_FIELD_NAMES = frozenset(
    {
        "card",
        "card_number",
        "number",
        "pan",
        "cvc",
        "cvv",
        "ssn",
        "tax_id",
        "bank_account",
        "routing_number",
        "account_number",
        "access_token",
        "secret",
        "password",
        "client_secret",
    }
)

# Allowed transaction status transitions: current_status -> allowed next statuses
ALLOWED_TRANSITIONS: dict[str | None, frozenset[str]] = {
    None: frozenset({"pending", "succeeded", "failed", "disputed", "canceled"}),
    "pending": frozenset({"pending", "succeeded", "failed", "canceled", "disputed", "removed"}),
    "failed": frozenset({"failed", "pending", "succeeded", "canceled"}),
    "succeeded": frozenset({"succeeded", "disputed", "refunded", "removed"}),
    "disputed": frozenset({"disputed", "succeeded", "refunded", "removed"}),
    "canceled": frozenset({"canceled"}),
    "refunded": frozenset({"refunded"}),
    "removed": frozenset({"removed"}),
}


def scrub_sensitive_payload(obj: Any) -> Any:
    """Recursively redact sensitive PCI/PII/secret fields before persisting event bodies."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).strip().lower() in SENSITIVE_FIELD_NAMES:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_sensitive_payload(v)
        return cleaned
    if isinstance(obj, list):
        return [scrub_sensitive_payload(item) for item in obj]
    return obj


def is_transition_allowed(current_status: str | None, next_status: str) -> bool:
    """Return True if transitioning a transaction from current_status to next_status is valid."""
    allowed = ALLOWED_TRANSITIONS.get(current_status, frozenset())
    return next_status in allowed


def enqueue_event(
    conn: Any,
    provider: str,
    provider_event_id: str,
    payload: dict[str, Any],
    *,
    event_time: datetime | None = None,
    schema_version: str = "1.0",
    payload_reference: str | None = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """
    Persist an incoming provider event into `event_inbox` with DB-enforced deduplication.
    Acknowledges acceptance only after durable commit.
    """
    if not provider or not provider_event_id:
        raise ValueError("provider and provider_event_id are required")

    now = datetime.now(UTC)
    ev_time = event_time or now
    retain_until = now + timedelta(days=max(1, int(retention_days)))

    scrubbed = scrub_sensitive_payload(payload)
    serialized = json.dumps(scrubbed, sort_keys=True, default=str)
    sha = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    inbox_id = f"inb_{uuid.uuid4().hex[:16]}"
    ref = payload_reference or f"inbox://{provider}/{provider_event_id}"

    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO event_inbox (
                inbox_id, provider, provider_event_id, schema_version,
                receipt_time, event_time, processing_state, payload_reference,
                payload_json, payload_sha256, retain_until, max_attempts
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'received', %s, %s::jsonb, %s, %s, %s)
            ON CONFLICT (provider, provider_event_id) DO NOTHING
            RETURNING inbox_id, processing_state, checkpoint_seq
            """,
            [
                inbox_id,
                provider,
                provider_event_id,
                schema_version,
                now,
                ev_time,
                ref,
                serialized,
                sha,
                retain_until,
                max_attempts,
            ],
        ).fetchone()

        if row:
            return {
                "inbox_id": row[0],
                "provider": provider,
                "provider_event_id": provider_event_id,
                "accepted": True,
                "duplicate": False,
                "processing_state": row[1],
                "checkpoint_seq": int(row[2]),
                "payload_sha256": sha,
            }

        existing = conn.execute(
            """
            SELECT inbox_id, processing_state, checkpoint_seq, payload_sha256
            FROM event_inbox
            WHERE provider = %s AND provider_event_id = %s
            """,
            [provider, provider_event_id],
        ).fetchone()

    return {
        "inbox_id": existing[0] if existing else None,
        "provider": provider,
        "provider_event_id": provider_event_id,
        "accepted": True,
        "duplicate": True,
        "processing_state": existing[1] if existing else "unknown",
        "checkpoint_seq": int(existing[2]) if existing else None,
        "payload_sha256": existing[3] if existing else sha,
    }


def _normalize_inbox_payload(
    conn: Any,
    provider: str,
    payload: dict[str, Any],
    *,
    stripe_account_id: str = "acct_default",
    event_time: datetime | None = None,
) -> list[dict[str, Any]]:
    """Normalize an inbox event payload into zero or more unified transaction dicts."""
    ev_ver = int(payload.get("event_version") or 1)
    if provider == "stripe":
        norm = normalize_stripe_event(payload, stripe_account_id, conn=conn)
        if norm:
            norm.setdefault("last_event_time", event_time or norm.get("occurred_at"))
            norm.setdefault("last_event_version", ev_ver)
            return [norm]
        return []
    if provider == "plaid":
        acct = payload.get("account_id") or payload.get("item_id") or "plaid_default"
        norm = normalize_plaid_transaction(payload, acct, conn=conn)
        if norm:
            norm.setdefault("last_event_time", event_time or norm.get("occurred_at"))
            norm.setdefault("last_event_version", ev_ver)
            return [norm]
        return []
    if provider == "unified":
        # Direct normalized transaction payload (used for batch/replayed unified events)
        row = dict(payload)
        if isinstance(row.get("occurred_at"), str):
            row["occurred_at"] = datetime.fromisoformat(row["occurred_at"])
        if isinstance(row.get("posted_at"), str):
            row["posted_at"] = datetime.fromisoformat(row["posted_at"])
        if isinstance(row.get("last_event_time"), str):
            row["last_event_time"] = datetime.fromisoformat(row["last_event_time"])
        occ = row.get("occurred_at") or datetime.now(UTC)
        row.setdefault("posted_at", occ)
        row.setdefault("last_event_time", event_time or occ)
        row.setdefault("last_event_version", ev_ver)
        row.update(_date_fields(occ))
        if isinstance(row.get("posted_at"), datetime):
            row["posted_date"] = row["posted_at"].date()
        return [row]
    raise ValueError(f"Unsupported inbox provider '{provider}'")


def _apply_transaction_mutation_atomic(conn: Any, txn: dict[str, Any]) -> tuple[str, date]:
    """
    Apply a single normalized transaction mutation inside an active transaction,
    enforcing allowed state transitions, out-of-order protection, and dirty-period tracking.
    Returns (action: 'inserted'|'updated'|'ignored_stale'|'noop', affected_date).
    """
    t_start = time.perf_counter()
    txn_id = txn["transaction_id"]
    occ_at = txn["occurred_at"]
    ev_time = txn.get("last_event_time") or txn.get("posted_at") or occ_at
    ev_ver = int(txn.get("last_event_version") or 1)
    posted_dt = txn.get("posted_date") or (
        txn["posted_at"].date() if isinstance(txn.get("posted_at"), datetime) else occ_at.date()
    )
    next_status = txn["status"]
    meta_str = (
        txn["metadata_json"]
        if isinstance(txn.get("metadata_json"), str)
        else json.dumps(txn.get("metadata_json") or {})
    )

    existing = conn.execute(
        """
        SELECT status, occurred_at, posted_date, amount, net_amount, fee_amount,
               dispute_id, dispute_status, last_event_time, last_event_version
        FROM transactions
        WHERE transaction_id = %s
        FOR UPDATE
        """,
        [txn_id],
    ).fetchone()

    if existing is None:
        ing_at = txn.get("ingested_at", datetime.now(UTC))
        conn.execute(
            """
            INSERT INTO transactions (
                transaction_id, idempotency_key, occurred_at, posted_at,
                occurred_date, posted_date, occurred_hour, occurred_dow,
                occurred_week, occurred_month, occurred_quarter, occurred_year,
                type, status, source, amount, currency, fx_rate, fx_rate_source, fx_rate_date,
                net_amount, fee_amount, customer_id, merchant_account_id,
                product_line, department, account_code, cost_center, basis,
                decline_code, risk_level, dispute_id, dispute_status, is_recurring,
                description, metadata_json, provenance, ingested_at, batch_id,
                invoice_id, original_transaction_id, last_event_time, last_event_version
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s,
                %s, %s, %s, %s
            )
            """,
            [
                txn_id,
                txn.get("idempotency_key"),
                occ_at,
                txn.get("posted_at", occ_at),
                txn.get("occurred_date", occ_at.date()),
                posted_dt,
                txn.get("occurred_hour"),
                txn.get("occurred_dow"),
                txn.get("occurred_week"),
                txn.get("occurred_month"),
                txn.get("occurred_quarter"),
                txn.get("occurred_year"),
                txn["type"],
                next_status,
                txn["source"],
                int(txn["amount"]),
                txn["currency"],
                float(txn["fx_rate"]),
                txn.get("fx_rate_source"),
                txn.get("fx_rate_date"),
                int(txn["net_amount"]),
                int(txn.get("fee_amount", 0)),
                txn.get("customer_id"),
                txn.get("merchant_account_id"),
                txn.get("product_line"),
                txn.get("department"),
                txn.get("account_code"),
                txn.get("cost_center"),
                txn.get("basis", "cash"),
                txn.get("decline_code"),
                txn.get("risk_level", "normal"),
                txn.get("dispute_id"),
                txn.get("dispute_status"),
                bool(txn.get("is_recurring", False)),
                txn.get("description"),
                meta_str,
                txn.get("provenance", "observed"),
                ing_at,
                txn.get("batch_id"),
                txn.get("invoice_id"),
                txn.get("original_transaction_id"),
                ev_time,
                ev_ver,
            ],
        )
        conn.execute(
            """
            INSERT INTO transactions_history (
                history_id, transaction_id, version_seq, valid_from, valid_to,
                status, amount, net_amount, fee_amount, amount_usd, decline_code, ingested_at
            )
            SELECT %s, transaction_id, 1, ingested_at, NULL, status, amount, net_amount,
                   fee_amount, amount_usd, decline_code, ingested_at
            FROM transactions
            WHERE transaction_id = %s
            """,
            [f"hist_{uuid.uuid4().hex[:14]}", txn_id],
        )
        conn.execute(
            """
            INSERT INTO dirty_periods (affected_date, reason, marked_at, recomputed_at)
            VALUES (%s, 'insert', NOW(), NULL)
            ON CONFLICT (affected_date) DO UPDATE SET
                reason = EXCLUDED.reason, marked_at = NOW(), recomputed_at = NULL
            """,
            [posted_dt],
        )
        _record_telemetry_and_retry_outcome(
            conn, txn, processing_ms=max(1, int((time.perf_counter() - t_start) * 1000.0))
        )
        return "inserted", posted_dt

    (
        cur_status,
        cur_occ,
        cur_posted_date,
        cur_amount,
        cur_net,
        cur_fee,
        cur_disp_id,
        cur_disp_status,
        cur_last_ev_time,
        cur_last_ev_ver,
    ) = existing

    # Out-of-order / stale event check using explicit event_time + event_version,
    # protecting same-status financial corrections from being overwritten by older events.
    cmp_time = cur_last_ev_time or cur_occ
    cmp_ver = int(cur_last_ev_ver or 1)
    if cmp_time is not None and (ev_time < cmp_time or (ev_time == cmp_time and ev_ver < cmp_ver)):
        return "ignored_stale", cur_posted_date or posted_dt

    if not is_transition_allowed(cur_status, next_status):
        raise ValueError(
            f"Disallowed transaction status transition '{cur_status}' -> '{next_status}' for '{txn_id}'"
        )

    new_amt = int(txn["amount"])
    new_net = int(txn["net_amount"])
    new_fee = int(txn.get("fee_amount", 0))
    new_disp_id = txn.get("dispute_id") or cur_disp_id
    new_disp_status = txn.get("dispute_status") or cur_disp_status

    if (
        cur_status == next_status
        and int(cur_amount) == new_amt
        and int(cur_net) == new_net
        and int(cur_fee) == new_fee
        and cur_disp_id == new_disp_id
        and cur_disp_status == new_disp_status
    ):
        return "noop", cur_posted_date or posted_dt

    update_ts = datetime.now(UTC)
    conn.execute(
        """
        UPDATE transactions_history
        SET valid_to = %s
        WHERE transaction_id = %s AND valid_to IS NULL
        """,
        [update_ts, txn_id],
    )
    conn.execute(
        """
        UPDATE transactions
        SET status = %s,
            posted_at = %s,
            posted_date = %s,
            amount = %s,
            net_amount = %s,
            fee_amount = %s,
            dispute_id = %s,
            dispute_status = %s,
            last_event_time = %s,
            last_event_version = %s,
            ingested_at = %s
        WHERE transaction_id = %s
        """,
        [
            next_status,
            txn.get("posted_at", occ_at),
            posted_dt,
            new_amt,
            new_net,
            new_fee,
            new_disp_id,
            new_disp_status,
            ev_time,
            ev_ver,
            update_ts,
            txn_id,
        ],
    )
    next_seq = conn.execute(
        "SELECT COALESCE(MAX(version_seq), 0) + 1 FROM transactions_history WHERE transaction_id = %s",
        [txn_id],
    ).fetchone()[0]
    conn.execute(
        """
        INSERT INTO transactions_history (
            history_id, transaction_id, version_seq, valid_from, valid_to,
            status, amount, net_amount, fee_amount, amount_usd, decline_code, ingested_at
        )
        SELECT %s, transaction_id, %s, %s, NULL, status, amount, net_amount,
               fee_amount, amount_usd, decline_code, ingested_at
        FROM transactions
        WHERE transaction_id = %s
        """,
        [f"hist_{uuid.uuid4().hex[:14]}", int(next_seq), update_ts, txn_id],
    )
    for d in {d for d in (cur_posted_date, posted_dt) if d is not None}:
        conn.execute(
            """
            INSERT INTO dirty_periods (affected_date, reason, marked_at, recomputed_at)
            VALUES (%s, 'late_correction', NOW(), NULL)
            ON CONFLICT (affected_date) DO UPDATE SET
                reason = EXCLUDED.reason, marked_at = NOW(), recomputed_at = NULL
            """,
            [d],
        )
    _record_telemetry_and_retry_outcome(
        conn, txn, processing_ms=max(1, int((time.perf_counter() - t_start) * 1000.0))
    )
    return "updated", posted_dt


def _record_telemetry_and_retry_outcome(
    conn: Any,
    txn: dict[str, Any],
    *,
    processing_ms: int,
) -> None:
    """
    Record genuine observed `ops.payment_attempts` telemetry and explicitly linked
    `ops.retry_outcomes` whenever non-simulated payment events are applied.
    """
    if str(txn.get("provenance") or "observed") == "simulated":
        return
    txn_type = str(txn.get("type") or "")
    if txn_type not in {"charge", "invoice_payment", "payout", "transfer", "ach_debit"}:
        return

    txn_id = txn["transaction_id"]
    rail = str(txn["source"])
    status = str(txn["status"])
    occ_at = txn["occurred_at"]
    raw_meta = txn.get("metadata_json")
    if isinstance(raw_meta, str):
        try:
            meta = json.loads(raw_meta)
        except Exception:
            meta = {}
    elif isinstance(raw_meta, dict):
        meta = raw_meta
    else:
        meta = {}

    if txn_type == "payout":
        stage = "settle"
    elif status == "succeeded":
        stage = "capture"
    else:
        stage = "authorize"

    lat_val = meta.get("gateway_latency_ms")
    latency_ms = max(1, int(lat_val)) if lat_val is not None else max(1, int(processing_ms))
    attempt_no = int(meta.get("attempt_no") or txn.get("last_event_version") or 1)
    attempt_id = f"att_{txn_id}_{stage}_{attempt_no}"

    conn.execute(
        """
        INSERT INTO ops.payment_attempts (
            attempt_id, transaction_id, rail, stage, attempt_no,
            latency_ms, success, error_code, attempted_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (attempt_id) DO NOTHING
        """,
        [
            attempt_id,
            txn_id,
            rail,
            stage,
            attempt_no,
            latency_ms,
            status == "succeeded",
            txn.get("decline_code"),
            occ_at,
        ],
    )

    # Record linked retry outcome when explicitly tied to a prior failed charge/invoice
    orig_txn_id = txn.get("original_transaction_id") or meta.get("original_transaction_id")
    invoice_id = txn.get("invoice_id") or meta.get("invoice_id")
    if not orig_txn_id and invoice_id:
        prior_fail = conn.execute(
            """
            SELECT transaction_id FROM transactions
            WHERE invoice_id = %s
              AND transaction_id != %s
              AND status = 'failed'
              AND decline_code IS NOT NULL
              AND occurred_at <= %s
            ORDER BY occurred_at ASC
            LIMIT 1
            """,
            [invoice_id, txn_id, occ_at],
        ).fetchone()
        if prior_fail:
            orig_txn_id = prior_fail[0]

    if orig_txn_id and orig_txn_id != txn_id and status in {"succeeded", "failed"}:
        amt_row = conn.execute(
            "SELECT amount_usd FROM transactions WHERE transaction_id = %s", [txn_id]
        ).fetchone()
        amt_usd = float(amt_row[0] or 0.0) if amt_row else 0.0
        prev_cnt = conn.execute(
            "SELECT COUNT(*) FROM ops.retry_outcomes WHERE transaction_id = %s", [orig_txn_id]
        ).fetchone()[0]
        outcome_val = "recovered" if status == "succeeded" else "failed"
        rec_usd = amt_usd if outcome_val == "recovered" else 0.0
        conn.execute(
            """
            INSERT INTO ops.retry_outcomes (
                outcome_id, transaction_id, rail, attempted_at, attempt_no,
                outcome, recovered_usd, model_version
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (outcome_id) DO NOTHING
            """,
            [
                f"ro_{txn_id}",
                orig_txn_id,
                rail,
                occ_at,
                int(prev_cnt or 0) + 1,
                outcome_val,
                rec_usd,
                meta.get("retry_model_version"),
            ],
        )


def process_inbox_event(
    conn: Any,
    inbox_id: str,
    *,
    stripe_account_id: str = "acct_default",
    force_error: bool = False,
) -> dict[str, Any]:
    """
    Process a single inbox event atomically with retry/quarantine and checkpoint updates.
    """
    now = datetime.now(UTC)
    with conn.transaction():
        row = conn.execute(
            """
            SELECT inbox_id, provider, provider_event_id, event_time, processing_state,
                   payload_json, attempt_count, max_attempts, checkpoint_seq
            FROM event_inbox
            WHERE inbox_id = %s
            FOR UPDATE
            """,
            [inbox_id],
        ).fetchone()
        if not row:
            raise ValueError(f"Inbox event '{inbox_id}' not found")

        (
            _,
            provider,
            provider_event_id,
            event_time,
            state,
            payload_json,
            attempt_count,
            max_attempts,
            seq,
        ) = row

        if state == "processed":
            return {"inbox_id": inbox_id, "status": "already_processed", "actions": []}
        if state == "quarantined":
            return {"inbox_id": inbox_id, "status": "quarantined", "actions": []}

        next_attempt = int(attempt_count) + 1
        try:
            # Execute ledger mutations inside an isolated savepoint so any SQL/constraint
            # failure rolls back cleanly without aborting failure/quarantine tracking.
            with conn.transaction():
                if force_error:
                    raise RuntimeError("Simulated worker interruption")
                if payload_json is None:
                    raise ValueError(
                        "Event payload has been purged; cannot process without payload"
                    )

                payload = (
                    payload_json if isinstance(payload_json, dict) else json.loads(payload_json)
                )
                txns = _normalize_inbox_payload(
                    conn,
                    provider,
                    payload,
                    stripe_account_id=stripe_account_id,
                    event_time=event_time,
                )
                actions = []
                for txn in txns:
                    act, affected_date = _apply_transaction_mutation_atomic(conn, txn)
                    actions.append(
                        {
                            "transaction_id": txn["transaction_id"],
                            "action": act,
                            "date": str(affected_date),
                        }
                    )

                conn.execute(
                    """
                    UPDATE event_inbox
                    SET processing_state = 'processed',
                        attempt_count = %s,
                        processed_at = %s,
                        next_retry_at = NULL,
                        failure_details = NULL
                    WHERE inbox_id = %s
                    """,
                    [next_attempt, now, inbox_id],
                )
                conn.execute(
                    """
                    INSERT INTO ingestion_checkpoints (checkpoint_name, last_checkpoint_seq, last_event_time, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (checkpoint_name) DO UPDATE SET
                        last_checkpoint_seq = GREATEST(ingestion_checkpoints.last_checkpoint_seq, EXCLUDED.last_checkpoint_seq),
                        last_event_time = GREATEST(COALESCE(ingestion_checkpoints.last_event_time, EXCLUDED.last_event_time), EXCLUDED.last_event_time),
                        updated_at = NOW()
                    """,
                    [f"worker:{provider}", int(seq), event_time],
                )
            return {
                "inbox_id": inbox_id,
                "provider_event_id": provider_event_id,
                "status": "processed",
                "attempt": next_attempt,
                "actions": actions,
            }
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            if next_attempt >= int(max_attempts):
                conn.execute(
                    """
                    UPDATE event_inbox
                    SET processing_state = 'quarantined',
                        attempt_count = %s,
                        quarantined_at = %s,
                        next_retry_at = NULL,
                        failure_details = %s
                    WHERE inbox_id = %s
                    """,
                    [next_attempt, now, err_msg, inbox_id],
                )
                return {
                    "inbox_id": inbox_id,
                    "provider_event_id": provider_event_id,
                    "status": "quarantined",
                    "attempt": next_attempt,
                    "error": err_msg,
                }
            backoff_sec = 2**next_attempt
            conn.execute(
                """
                UPDATE event_inbox
                SET processing_state = 'failed',
                    attempt_count = %s,
                    next_retry_at = %s,
                    failure_details = %s
                WHERE inbox_id = %s
                """,
                [next_attempt, now + timedelta(seconds=backoff_sec), err_msg, inbox_id],
            )
            return {
                "inbox_id": inbox_id,
                "provider_event_id": provider_event_id,
                "status": "failed",
                "attempt": next_attempt,
                "error": err_msg,
            }


def process_inbox_batch(
    conn: Any,
    *,
    limit: int = 100,
    ignore_backoff: bool = False,
    stripe_account_id: str = "acct_default",
    fail_event_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Drain up to `limit` pending/retryable inbox events in checkpoint sequence order."""
    backoff_clause = (
        "" if ignore_backoff else "AND (next_retry_at IS NULL OR next_retry_at <= NOW())"
    )
    rows = conn.execute(
        f"""
        SELECT inbox_id, provider_event_id
        FROM event_inbox
        WHERE processing_state IN ('received', 'failed')
          {backoff_clause}
        ORDER BY checkpoint_seq ASC
        LIMIT %s
        """,
        [limit],
    ).fetchall()

    processed = 0
    failed = 0
    quarantined = 0
    items: list[dict[str, Any]] = []
    for inbox_id, prov_evt_id in rows:
        should_fail = bool(fail_event_ids and prov_evt_id in fail_event_ids)
        res = process_inbox_event(
            conn,
            inbox_id,
            stripe_account_id=stripe_account_id,
            force_error=should_fail,
        )
        items.append(res)
        if res["status"] in ("processed", "already_processed"):
            processed += 1
        elif res["status"] == "quarantined":
            quarantined += 1
        else:
            failed += 1
    return {"processed": processed, "failed": failed, "quarantined": quarantined, "items": items}


def replay_inbox_window(
    conn: Any,
    *,
    actor_username: str,
    actor_role: str = "admin",
    provider: str | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    max_events: int = 500,
    include_processed: bool = True,
    recompute_after: bool = True,
) -> dict[str, Any]:
    """
    Execute a bounded, audited replay over `event_inbox` in event_time order.
    Idempotent on already-applied mutations; creates no duplicate financial effects.
    """
    if max_events <= 0 or max_events > MAX_REPLAY_LIMIT:
        raise ValueError(f"max_events must be between 1 and {MAX_REPLAY_LIMIT}")

    replay_id = f"rpl_{uuid.uuid4().hex[:14]}"
    now = datetime.now(UTC)

    clauses = ["payload_json IS NOT NULL"]
    params: list[Any] = []
    if provider:
        clauses.append("provider = %s")
        params.append(provider)
    if window_start:
        clauses.append("event_time >= %s")
        params.append(window_start)
    if window_end:
        clauses.append("event_time <= %s")
        params.append(window_end)
    if include_processed:
        clauses.append("processing_state IN ('received', 'failed', 'processed')")
    else:
        clauses.append("processing_state IN ('received', 'failed')")

    where_sql = " AND ".join(clauses)

    conn.execute(
        """
        INSERT INTO replay_runs (
            replay_id, requested_by, provider, window_start, window_end, max_events, status, started_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, 'running', %s)
        """,
        [replay_id, actor_username, provider, window_start, window_end, max_events, now],
    )

    scanned = 0
    replayed = 0
    skipped_idempotent = 0
    quarantined = 0

    try:
        candidates = conn.execute(
            f"""
            SELECT inbox_id, provider, provider_event_id, payload_json, event_time
            FROM event_inbox
            WHERE {where_sql}
            ORDER BY event_time ASC, checkpoint_seq ASC
            LIMIT %s
            """,
            [*params, max_events],
        ).fetchall()

        scanned = len(candidates)
        for inbox_id, prov, _prov_evt_id, payload_json, ev_ts in candidates:
            payload = payload_json if isinstance(payload_json, dict) else json.loads(payload_json)
            with conn.transaction():
                txns = _normalize_inbox_payload(conn, prov, payload, event_time=ev_ts)
                mutated = False
                for txn in txns:
                    act, _ = _apply_transaction_mutation_atomic(conn, txn)
                    if act in ("inserted", "updated"):
                        mutated = True
                conn.execute(
                    """
                    UPDATE event_inbox
                    SET processing_state = 'processed',
                        processed_at = COALESCE(processed_at, NOW())
                    WHERE inbox_id = %s
                    """,
                    [inbox_id],
                )
            if mutated:
                replayed += 1
            else:
                skipped_idempotent += 1

        recompute_stats = recompute_incremental(conn) if recompute_after else None

        details = {
            "events_scanned": scanned,
            "events_replayed": replayed,
            "events_skipped_idempotent": skipped_idempotent,
            "events_quarantined": quarantined,
            "recompute": recompute_stats,
        }
        conn.execute(
            """
            UPDATE replay_runs
            SET status = 'completed',
                events_scanned = %s,
                events_replayed = %s,
                events_skipped_idempotent = %s,
                events_quarantined = %s,
                details_json = %s::jsonb,
                completed_at = NOW()
            WHERE replay_id = %s
            """,
            [scanned, replayed, skipped_idempotent, quarantined, json.dumps(details), replay_id],
        )
        record_admin_action(
            conn,
            actor_username=actor_username,
            actor_role=actor_role,
            action_type="bounded_replay",
            target_resource=replay_id,
            details=details,
        )
        return {"replay_id": replay_id, "status": "completed", **details}
    except Exception as exc:
        conn.execute(
            """
            UPDATE replay_runs
            SET status = 'failed',
                details_json = %s::jsonb,
                completed_at = NOW()
            WHERE replay_id = %s
            """,
            [json.dumps({"error": str(exc)}), replay_id],
        )
        raise


def recompute_incremental(conn: Any, from_date: date | None = None) -> dict[str, Any]:
    """
    Recompute `analytics.daily_cash_summary` incrementally from the earliest dirty
    date and propagate cumulative cash balances forward across subsequent dates.
    """
    t0 = time.perf_counter()
    with conn.transaction():
        dirty_rows = conn.execute(
            "SELECT affected_date FROM dirty_periods WHERE recomputed_at IS NULL ORDER BY affected_date ASC"
        ).fetchall()
        dirty_dates = [r[0] for r in dirty_rows]

        earliest_date = from_date
        if dirty_dates:
            earliest_date = (
                dirty_dates[0] if earliest_date is None else min(earliest_date, dirty_dates[0])
            )

        if earliest_date is None:
            # Check if summary is empty while transactions has rows (initial bootstrap)
            summary_cnt = conn.execute(
                "SELECT COUNT(*) FROM analytics.daily_cash_summary"
            ).fetchone()[0]
            txn_cnt = conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE basis = 'cash' AND status = 'succeeded'"
            ).fetchone()[0]
            if summary_cnt == 0 and txn_cnt > 0:
                res = recompute_full_rebuild(conn)
                res["note"] = "bootstrapped_empty_summary"
                return res
            runtime_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "mode": "incremental",
                "dirty_dates_count": 0,
                "rows_processed": 0,
                "cumulative_rows_updated": 0,
                "runtime_ms": runtime_ms,
            }

        # Re-aggregate only dates >= earliest_date? Wait: aggregate dirty_dates (or >= earliest_date)
        # Re-aggregating only the dirty_dates from transactions, then propagating cumulative balance >= earliest_date:
        target_dates = sorted(set(dirty_dates) | ({from_date} if from_date else set()))

        prior_row = conn.execute(
            """
            SELECT cumulative_cash_usd
            FROM analytics.daily_cash_summary
            WHERE cash_date < %s
            ORDER BY cash_date DESC
            LIMIT 1
            """,
            [earliest_date],
        ).fetchone()
        prior_cum = float(prior_row[0]) if prior_row else 0.0

        rows_reaggregated = 0
        for d in target_dates:
            agg = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN net_amount_usd > 0 THEN net_amount_usd ELSE 0 END), 0.0),
                    COALESCE(SUM(CASE WHEN net_amount_usd < 0 THEN -net_amount_usd ELSE 0 END), 0.0),
                    COALESCE(SUM(net_amount_usd), 0.0),
                    COUNT(*)
                FROM transactions
                WHERE basis = 'cash' AND status = 'succeeded' AND posted_date = %s
                """,
                [d],
            ).fetchone()
            inflows, outflows, net_flow, cnt = (
                float(agg[0]),
                float(agg[1]),
                float(agg[2]),
                int(agg[3]),
            )
            if cnt == 0:
                conn.execute("DELETE FROM analytics.daily_cash_summary WHERE cash_date = %s", [d])
            else:
                conn.execute(
                    """
                    INSERT INTO analytics.daily_cash_summary
                        (cash_date, inflows_usd, outflows_usd, net_flow_usd, cumulative_cash_usd, txn_count, recomputed_at)
                    VALUES (%s, %s, %s, %s, 0.0, %s, NOW())
                    ON CONFLICT (cash_date) DO UPDATE SET
                        inflows_usd = EXCLUDED.inflows_usd,
                        outflows_usd = EXCLUDED.outflows_usd,
                        net_flow_usd = EXCLUDED.net_flow_usd,
                        txn_count = EXCLUDED.txn_count,
                        recomputed_at = NOW()
                    """,
                    [d, inflows, outflows, net_flow, cnt],
                )
            rows_reaggregated += cnt

        # Propagate cumulative balances forward from earliest_date
        updated_cum = conn.execute(
            """
            WITH running AS (
                SELECT cash_date,
                       %s + SUM(net_flow_usd) OVER (ORDER BY cash_date ASC ROWS UNBOUNDED PRECEDING) AS new_cum
                FROM analytics.daily_cash_summary
                WHERE cash_date >= %s
            )
            UPDATE analytics.daily_cash_summary s
            SET cumulative_cash_usd = r.new_cum,
                recomputed_at = NOW()
            FROM running r
            WHERE s.cash_date = r.cash_date
            """,
            [prior_cum, earliest_date],
        )
        cum_rows_updated = int(updated_cum.rowcount or 0)

        conn.execute("UPDATE dirty_periods SET recomputed_at = NOW() WHERE recomputed_at IS NULL")

    runtime_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "mode": "incremental",
        "earliest_dirty_date": str(earliest_date),
        "dirty_dates_count": len(target_dates),
        "rows_processed": rows_reaggregated,
        "cumulative_rows_updated": cum_rows_updated,
        "runtime_ms": runtime_ms,
    }


def recompute_full_rebuild(conn: Any) -> dict[str, Any]:
    """Full rebuild of `analytics.daily_cash_summary` from all `transactions` rows."""
    t0 = time.perf_counter()
    with conn.transaction():
        total_txns = int(
            conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE basis = 'cash' AND status = 'succeeded'"
            ).fetchone()[0]
            or 0
        )
        conn.execute("TRUNCATE TABLE analytics.daily_cash_summary")
        conn.execute(
            """
            INSERT INTO analytics.daily_cash_summary
                (cash_date, inflows_usd, outflows_usd, net_flow_usd, cumulative_cash_usd, txn_count, recomputed_at)
            SELECT
                posted_date,
                SUM(CASE WHEN net_amount_usd > 0 THEN net_amount_usd ELSE 0 END) AS inflows_usd,
                SUM(CASE WHEN net_amount_usd < 0 THEN -net_amount_usd ELSE 0 END) AS outflows_usd,
                SUM(net_amount_usd) AS net_flow_usd,
                SUM(SUM(net_amount_usd)) OVER (ORDER BY posted_date ASC ROWS UNBOUNDED PRECEDING) AS cumulative_cash_usd,
                COUNT(*) AS txn_count,
                NOW()
            FROM transactions
            WHERE basis = 'cash' AND status = 'succeeded' AND posted_date IS NOT NULL
            GROUP BY posted_date
            ORDER BY posted_date ASC
            """
        )
        conn.execute("UPDATE dirty_periods SET recomputed_at = NOW() WHERE recomputed_at IS NULL")
    runtime_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "mode": "full_rebuild",
        "rows_processed": total_txns,
        "runtime_ms": runtime_ms,
    }


def purge_expired_payloads(conn: Any, as_of: datetime | None = None) -> int:
    """
    Apply payload retention policy: clear `payload_json` for processed events past `retain_until`
    while keeping `payload_sha256`, `payload_reference`, and audit metadata.
    """
    cutoff = as_of or datetime.now(UTC)
    res = conn.execute(
        """
        UPDATE event_inbox
        SET payload_json = NULL,
            payload_purged_at = NOW()
        WHERE processing_state = 'processed'
          AND payload_json IS NOT NULL
          AND retain_until <= %s
        """,
        [cutoff],
    )
    return int(res.rowcount or 0)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Drain LedgerFlow event_inbox and purge expired payloads"
    )
    parser.add_argument("--db-url", default=None)
    parser.add_argument(
        "--drain", action="store_true", help="Process pending/retryable inbox events"
    )
    parser.add_argument("--limit", type=int, default=250)
    parser.add_argument(
        "--purge-expired", action="store_true", help="Purge expired raw event payloads"
    )
    args = parser.parse_args()

    run_drain = args.drain or (not args.purge_expired)
    conn = open_direct_conn(normalize_database_url(args.db_url))
    try:
        out: dict[str, Any] = {}
        if run_drain:
            batch = process_inbox_batch(conn, limit=args.limit)
            inc = (
                recompute_incremental(conn) if batch["processed"] > 0 else {"dirty_dates_count": 0}
            )
            out["drain"] = {
                "processed": batch["processed"],
                "failed": batch["failed"],
                "quarantined": batch["quarantined"],
            }
            out["incremental_recompute"] = inc
        if args.purge_expired:
            out["purged_payloads"] = purge_expired_payloads(conn)
        conn.commit()
        print(json.dumps(out, indent=2, default=str))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
