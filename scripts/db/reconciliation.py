"""
LedgerFlow: Settlement Reconciliation & Double-Entry Accounting

Provides:
  - Payout-to-deposit candidate matching, ambiguity tracking, confirmation,
    one-to-many split allocations, and correction history while preventing
    competing confirmations of the same settlement.
  - Balanced double-entry journal posting and explicit atomic reversals.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from psycopg.errors import UniqueViolation

from scripts.utils.currency import minor_to_usd, resolve_fx_rate, validate_currency


class ConflictError(ValueError):
    """Raised when a competing settlement confirmation or duplicate reversal is attempted."""


def create_candidate_match(
    conn: Any,
    payout_transaction_id: str,
    settlement_reference: str,
    expected_amount_minor: int,
    matched_amount_minor: int,
    currency: str,
    *,
    allocation_mode: str = "single",
    ambiguity_reason: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Create a candidate or ambiguous payout-to-deposit reconciliation record."""
    code = validate_currency(currency)
    if allocation_mode not in {"single", "split_allocation"}:
        raise ValueError("allocation_mode must be 'single' or 'split_allocation'")
    if expected_amount_minor <= 0 or matched_amount_minor <= 0:
        raise ValueError("Amounts must be positive minor units")

    diff_minor = int(matched_amount_minor) - int(expected_amount_minor)
    status = "ambiguous" if ambiguity_reason else "candidate"
    match_id = f"sm_{uuid.uuid4().hex[:14]}"

    conn.execute(
        """
        INSERT INTO settlement_matches (
            match_id, payout_transaction_id, settlement_reference, allocation_mode,
            expected_amount_minor, matched_amount_minor, amount_difference_minor,
            currency, status, ambiguity_reason, notes
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        [
            match_id,
            payout_transaction_id,
            settlement_reference,
            allocation_mode,
            int(expected_amount_minor),
            int(matched_amount_minor),
            diff_minor,
            code,
            status,
            ambiguity_reason,
            notes,
        ],
    )
    return {
        "match_id": match_id,
        "payout_transaction_id": payout_transaction_id,
        "settlement_reference": settlement_reference,
        "allocation_mode": allocation_mode,
        "expected_amount_minor": int(expected_amount_minor),
        "matched_amount_minor": int(matched_amount_minor),
        "amount_difference_minor": diff_minor,
        "currency": code,
        "status": status,
        "ambiguity_reason": ambiguity_reason,
    }


def confirm_settlement_match(
    conn: Any,
    match_id: str,
    actor_username: str,
    *,
    allocations: list[dict[str, Any]] | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """
    Confirm a candidate/ambiguous settlement match atomically.
    Prevents competing confirmations of the same payout or single-mode settlement.
    """
    now = datetime.now(UTC)
    try:
        with conn.transaction():
            row = conn.execute(
                """
                SELECT match_id, payout_transaction_id, settlement_reference, allocation_mode,
                       expected_amount_minor, matched_amount_minor, amount_difference_minor,
                       currency, status
                FROM settlement_matches
                WHERE match_id = %s
                FOR UPDATE
                """,
                [match_id],
            ).fetchone()

            if not row:
                raise ValueError(f"Settlement match '{match_id}' not found")

            (
                _,
                payout_txn_id,
                settlement_ref,
                alloc_mode,
                expected_minor,
                matched_minor,
                diff_minor,
                currency,
                status,
            ) = row

            if status == "confirmed":
                raise ConflictError(f"Match '{match_id}' is already confirmed")
            if status == "corrected":
                raise ConflictError(f"Match '{match_id}' was already superseded/corrected")

            existing_payout = conn.execute(
                """
                SELECT match_id FROM settlement_matches
                WHERE payout_transaction_id = %s AND status = 'confirmed'
                """,
                [payout_txn_id],
            ).fetchone()
            if existing_payout:
                raise ConflictError(
                    f"Payout '{payout_txn_id}' already has confirmed match '{existing_payout[0]}'"
                )

            if alloc_mode == "single":
                existing_settlement = conn.execute(
                    """
                    SELECT match_id FROM settlement_matches
                    WHERE settlement_reference = %s
                      AND status = 'confirmed'
                      AND allocation_mode = 'single'
                    """,
                    [settlement_ref],
                ).fetchone()
                if existing_settlement:
                    raise ConflictError(
                        f"Settlement '{settlement_ref}' already confirmed by '{existing_settlement[0]}'"
                    )
            else:
                if not allocations:
                    raise ValueError(
                        "split_allocation confirmation requires explicit non-empty allocations"
                    )
                total_alloc = sum(int(a["allocated_amount_minor"]) for a in allocations)
                if total_alloc <= 0 or total_alloc > int(matched_minor):
                    raise ValueError(
                        f"Split allocation total ({total_alloc}) must be > 0 and <= matched_amount_minor ({matched_minor})"
                    )
                for alloc in allocations:
                    alloc_amt = int(alloc["allocated_amount_minor"])
                    if alloc_amt <= 0:
                        raise ValueError("Each allocation amount must be positive")
                    conn.execute(
                        """
                        INSERT INTO settlement_allocations (
                            allocation_id, match_id, settlement_reference,
                            payout_transaction_id, allocated_amount_minor, currency
                        )
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        [
                            f"alloc_{uuid.uuid4().hex[:12]}",
                            match_id,
                            settlement_ref,
                            alloc.get("payout_transaction_id", payout_txn_id),
                            alloc_amt,
                            currency,
                        ],
                    )

            conn.execute(
                """
                UPDATE settlement_matches
                SET status = 'confirmed',
                    confirmed_by = %s,
                    confirmed_at = %s,
                    notes = COALESCE(%s, notes)
                WHERE match_id = %s
                """,
                [actor_username, now, notes, match_id],
            )
    except UniqueViolation as exc:
        raise ConflictError(
            f"Competing confirmation rejected by unique constraint for match '{match_id}'"
        ) from exc

    return {
        "match_id": match_id,
        "payout_transaction_id": payout_txn_id,
        "settlement_reference": settlement_ref,
        "allocation_mode": alloc_mode,
        "expected_amount_minor": int(expected_minor),
        "matched_amount_minor": int(matched_minor),
        "amount_difference_minor": int(diff_minor),
        "currency": currency,
        "status": "confirmed",
        "confirmed_by": actor_username,
        "confirmed_at": now.isoformat(),
    }


def correct_settlement_match(
    conn: Any,
    existing_match_id: str,
    new_settlement_reference: str,
    new_matched_amount_minor: int,
    actor_username: str,
    reason: str,
) -> dict[str, Any]:
    """Supersede a confirmed match with an audited correction match atomically."""
    if new_matched_amount_minor <= 0:
        raise ValueError("new_matched_amount_minor must be positive")

    now = datetime.now(UTC)
    new_match_id = f"sm_{uuid.uuid4().hex[:14]}"
    with conn.transaction():
        row = conn.execute(
            """
            SELECT payout_transaction_id, expected_amount_minor, currency, status, allocation_mode
            FROM settlement_matches
            WHERE match_id = %s
            FOR UPDATE
            """,
            [existing_match_id],
        ).fetchone()
        if not row:
            raise ValueError(f"Match '{existing_match_id}' not found")
        payout_txn_id, expected_minor, currency, status, alloc_mode = row
        if status != "confirmed":
            raise ConflictError(
                f"Only confirmed matches can be corrected (current status: '{status}')"
            )

        diff_minor = int(new_matched_amount_minor) - int(expected_minor)
        conn.execute(
            """
            UPDATE settlement_matches
            SET status = 'corrected',
                superseded_by_match_id = %s
            WHERE match_id = %s
            """,
            [new_match_id, existing_match_id],
        )

        try:
            conn.execute(
                """
                INSERT INTO settlement_matches (
                    match_id, payout_transaction_id, settlement_reference, allocation_mode,
                    expected_amount_minor, matched_amount_minor, amount_difference_minor,
                    currency, status, confirmed_by, confirmed_at, notes
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'confirmed', %s, %s, %s)
                """,
                [
                    new_match_id,
                    payout_txn_id,
                    new_settlement_reference,
                    alloc_mode,
                    int(expected_minor),
                    int(new_matched_amount_minor),
                    diff_minor,
                    currency,
                    actor_username,
                    now,
                    f"Correction of {existing_match_id}: {reason}",
                ],
            )
        except UniqueViolation as exc:
            raise ConflictError(
                f"Settlement '{new_settlement_reference}' is already confirmed by another match"
            ) from exc

    return {
        "superseded_match_id": existing_match_id,
        "new_match_id": new_match_id,
        "payout_transaction_id": payout_txn_id,
        "settlement_reference": new_settlement_reference,
        "amount_difference_minor": diff_minor,
        "currency": currency,
        "status": "confirmed",
        "confirmed_by": actor_username,
        "confirmed_at": now.isoformat(),
    }


def get_reconciliation_overview(conn: Any, limit: int = 50) -> dict[str, Any]:
    """Return candidate matches, confirmed matches, amount differences, and unmatched payouts separately."""
    rows = conn.execute(
        """
        SELECT match_id, payout_transaction_id, settlement_reference, allocation_mode,
               expected_amount_minor, matched_amount_minor, amount_difference_minor,
               currency, status, ambiguity_reason, confirmed_by, confirmed_at,
               superseded_by_match_id, notes, created_at
        FROM settlement_matches
        ORDER BY created_at DESC
        LIMIT %s
        """,
        [limit * 3],
    ).fetchall()

    candidates = []
    ambiguous = []
    confirmed = []
    corrected = []
    differences = []

    for r in rows:
        item = {
            "match_id": r[0],
            "payout_transaction_id": r[1],
            "settlement_reference": r[2],
            "allocation_mode": r[3],
            "expected_amount_minor": int(r[4]),
            "matched_amount_minor": int(r[5]),
            "amount_difference_minor": int(r[6]),
            "currency": r[7],
            "status": r[8],
            "ambiguity_reason": r[9],
            "confirmed_by": r[10],
            "confirmed_at": r[11].isoformat() if r[11] else None,
            "superseded_by_match_id": r[12],
            "notes": r[13],
        }
        if r[8] == "candidate":
            candidates.append(item)
        elif r[8] == "ambiguous":
            ambiguous.append(item)
        elif r[8] == "confirmed":
            confirmed.append(item)
        elif r[8] == "corrected":
            corrected.append(item)
        if int(r[6]) != 0 and r[8] in {"candidate", "ambiguous", "confirmed"}:
            differences.append(item)

    unmatched_rows = conn.execute(
        """
        SELECT t.transaction_id, t.occurred_at, t.source, t.amount, t.currency, t.amount_usd
        FROM transactions t
        WHERE t.type = 'payout'
          AND t.status = 'succeeded'
          AND NOT EXISTS (
              SELECT 1 FROM settlement_matches sm
              WHERE sm.payout_transaction_id = t.transaction_id
                AND sm.status = 'confirmed'
          )
        ORDER BY t.occurred_at DESC
        LIMIT %s
        """,
        [limit],
    ).fetchall()

    unmatched = [
        {
            "payout_transaction_id": r[0],
            "occurred_at": r[1].isoformat() if r[1] else None,
            "source": r[2],
            "amount_minor": int(r[3]),
            "currency": r[4],
            "amount_usd": round(float(r[5] or 0.0), 2),
        }
        for r in unmatched_rows
    ]

    return {
        "candidate_matches": candidates[:limit],
        "ambiguous_matches": ambiguous[:limit],
        "confirmed_matches": confirmed[:limit],
        "corrected_matches": corrected[:limit],
        "amount_differences": differences[:limit],
        "unmatched_entries": unmatched,
    }


def post_journal_entry(
    conn: Any,
    description: str,
    currency: str,
    entry_date: date,
    lines: list[dict[str, Any]],
    created_by: str,
    *,
    reference_txn_id: str | None = None,
) -> dict[str, Any]:
    """
    Post a balanced double-entry journal entry.
    Enforces >= 2 lines, positive amounts, valid sides, dated FX lookup, and
    SUM(debits) == SUM(credits) in integer minor units at the journal boundary.
    """
    code = validate_currency(currency)
    if len(lines) < 2:
        raise ValueError("Double-entry journal requires at least 2 lines")

    debit_total = 0
    credit_total = 0
    normalized_lines = []
    fx_rate, fx_source, fx_date = resolve_fx_rate(conn, code, entry_date)

    for ln in lines:
        side = (ln.get("side") or "").strip().lower()
        if side not in {"debit", "credit"}:
            raise ValueError(f"Invalid journal line side '{side}'; must be 'debit' or 'credit'")
        amt = int(ln["amount_minor"])
        if amt <= 0:
            raise ValueError("Journal line amount_minor must be strictly positive")
        account_code = (ln.get("account_code") or "").strip()
        if not account_code:
            raise ValueError("Journal line account_code is required")

        if side == "debit":
            debit_total += amt
        else:
            credit_total += amt

        amt_usd = float(minor_to_usd(amt, code, fx_rate, precision="0.0001"))
        normalized_lines.append(
            {
                "line_id": f"jl_{uuid.uuid4().hex[:14]}",
                "account_code": account_code,
                "side": side,
                "amount_minor": amt,
                "currency": code,
                "fx_rate": fx_rate,
                "amount_usd": amt_usd,
            }
        )

    if debit_total != credit_total:
        raise ValueError(
            f"Unbalanced journal entry: debits ({debit_total}) != credits ({credit_total}) in {code}"
        )

    entry_id = f"je_{uuid.uuid4().hex[:14]}"
    with conn.transaction():
        conn.execute(
            """
            INSERT INTO journal_entries (
                entry_id, reference_txn_id, description, currency, entry_date, status, created_by
            )
            VALUES (%s, %s, %s, %s, %s, 'posted', %s)
            """,
            [entry_id, reference_txn_id, description, code, entry_date, created_by],
        )
        for ln in normalized_lines:
            conn.execute(
                """
                INSERT INTO journal_lines (
                    line_id, entry_id, account_code, side, amount_minor, currency, fx_rate, amount_usd
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    ln["line_id"],
                    entry_id,
                    ln["account_code"],
                    ln["side"],
                    ln["amount_minor"],
                    ln["currency"],
                    ln["fx_rate"],
                    ln["amount_usd"],
                ],
            )

    return {
        "entry_id": entry_id,
        "reference_txn_id": reference_txn_id,
        "description": description,
        "currency": code,
        "entry_date": entry_date.isoformat(),
        "status": "posted",
        "fx_rate": fx_rate,
        "fx_rate_source": fx_source,
        "fx_rate_date": fx_date.isoformat(),
        "total_minor": debit_total,
        "lines": normalized_lines,
    }


def reverse_journal_entry(
    conn: Any,
    entry_id: str,
    actor_username: str,
    reason: str,
) -> dict[str, Any]:
    """Create an explicit equal-and-opposite reversal entry and mark the original reversed."""
    reversal_id = f"je_{uuid.uuid4().hex[:14]}"
    with conn.transaction():
        orig = conn.execute(
            """
            SELECT entry_id, reference_txn_id, description, currency, entry_date, status
            FROM journal_entries
            WHERE entry_id = %s
            FOR UPDATE
            """,
            [entry_id],
        ).fetchone()
        if not orig:
            raise ValueError(f"Journal entry '{entry_id}' not found")
        if orig[5] == "reversed":
            raise ConflictError(f"Journal entry '{entry_id}' has already been reversed")

        orig_lines = conn.execute(
            """
            SELECT account_code, side, amount_minor, currency, fx_rate, amount_usd
            FROM journal_lines
            WHERE entry_id = %s
            """,
            [entry_id],
        ).fetchall()

        conn.execute(
            "UPDATE journal_entries SET status = 'reversed' WHERE entry_id = %s",
            [entry_id],
        )
        conn.execute(
            """
            INSERT INTO journal_entries (
                entry_id, reference_txn_id, description, currency, entry_date,
                status, reverses_entry_id, created_by
            )
            VALUES (%s, %s, %s, %s, %s, 'posted', %s, %s)
            """,
            [
                reversal_id,
                orig[1],
                f"REVERSAL of {entry_id}: {reason}",
                orig[3],
                datetime.now(UTC).date(),
                entry_id,
                actor_username,
            ],
        )
        reversal_lines = []
        for account_code, side, amt_minor, currency, fx_rate, amt_usd in orig_lines:
            opp_side = "credit" if side == "debit" else "debit"
            line_id = f"jl_{uuid.uuid4().hex[:14]}"
            conn.execute(
                """
                INSERT INTO journal_lines (
                    line_id, entry_id, account_code, side, amount_minor, currency, fx_rate, amount_usd
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    line_id,
                    reversal_id,
                    account_code,
                    opp_side,
                    amt_minor,
                    currency,
                    fx_rate,
                    amt_usd,
                ],
            )
            reversal_lines.append(
                {
                    "line_id": line_id,
                    "account_code": account_code,
                    "side": opp_side,
                    "amount_minor": int(amt_minor),
                    "currency": currency,
                    "fx_rate": float(fx_rate),
                    "amount_usd": float(amt_usd),
                }
            )

    return {
        "reversed_entry_id": entry_id,
        "reversal_entry_id": reversal_id,
        "status": "posted",
        "lines": reversal_lines,
    }
