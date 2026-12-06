"""
LedgerFlow: AIOps Incident Management & Signal Correlation (Phase 5)

Provides:
  - Incident lifecycle (`open -> acknowledged -> resolved`) with owner, runbook,
    timeline events, and measured MTTD / MTTA / MTTR
  - Signal correlation across payment rails (`ops.payment_attempts`), ingestion
    inbox (`event_inbox`), anomalies (`ml.ops_anomalies`), and ML drift
    (`ml.drift_reports`), presenting causal suggestions explicitly as hypotheses
    with supporting observations.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any


def create_incident(
    conn: Any,
    *,
    title: str,
    severity: str,
    owner: str | None = None,
    runbook: str | None = None,
    rail: str | None = None,
    source_signal: str | None = None,
    hypotheses: list[dict[str, Any]] | None = None,
    onset_at: datetime | None = None,
    detected_at: datetime | None = None,
    actor: str = "aiops_correlator",
) -> dict[str, Any]:
    """Create a new AIOps incident in `open` state with measured detection delay (MTTD)."""
    det = detected_at or datetime.now(UTC)
    onset = onset_at or det
    mttd = max(0.0, (det - onset).total_seconds())
    incident_id = f"inc_{uuid.uuid4().hex[:12]}"
    hyps = hypotheses or []

    with conn.transaction():
        conn.execute(
            """
            INSERT INTO aiops.incidents (
                incident_id, title, severity, state, owner, runbook, rail,
                source_signal, hypotheses_json, onset_at, detected_at, mttd_seconds
            )
            VALUES (%s, %s, %s, 'open', %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
            """,
            [
                incident_id,
                title,
                severity,
                owner,
                runbook
                or "1) Inspect rail SLOs & inbox quarantine; 2) Check model health; 3) Rollback or replay if needed.",
                rail,
                source_signal,
                json.dumps(hyps),
                onset,
                det,
                mttd,
            ],
        )
        conn.execute(
            """
            INSERT INTO aiops.incident_timeline (timeline_id, incident_id, event_type, actor, message)
            VALUES (%s, %s, 'opened', %s, %s)
            """,
            [f"tl_{uuid.uuid4().hex[:12]}", incident_id, actor, f"Incident opened: {title}"],
        )

    return {
        "incident_id": incident_id,
        "title": title,
        "severity": severity,
        "state": "open",
        "mttd_seconds": round(mttd, 2),
        "hypotheses": hyps,
    }


def acknowledge_incident(
    conn: Any,
    incident_id: str,
    actor: str,
    *,
    owner: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Acknowledge an open incident and compute measured MTTA."""
    now = datetime.now(UTC)
    with conn.transaction():
        row = conn.execute(
            "SELECT state, detected_at, owner FROM aiops.incidents WHERE incident_id = %s FOR UPDATE",
            [incident_id],
        ).fetchone()
        if not row:
            raise ValueError(f"Incident '{incident_id}' not found")
        state, detected_at, cur_owner = row
        if state == "resolved":
            raise ValueError(f"Incident '{incident_id}' is already resolved")

        mtta = max(0.0, (now - detected_at).total_seconds())
        new_owner = owner or cur_owner or actor
        conn.execute(
            """
            UPDATE aiops.incidents
            SET state = 'acknowledged',
                owner = %s,
                acknowledged_at = COALESCE(acknowledged_at, %s),
                mtta_seconds = COALESCE(mtta_seconds, %s)
            WHERE incident_id = %s
            """,
            [new_owner, now, mtta, incident_id],
        )
        conn.execute(
            """
            INSERT INTO aiops.incident_timeline (timeline_id, incident_id, event_type, actor, message)
            VALUES (%s, %s, 'acknowledged', %s, %s)
            """,
            [
                f"tl_{uuid.uuid4().hex[:12]}",
                incident_id,
                actor,
                note or f"Acknowledged by {actor}; owner={new_owner}",
            ],
        )

    return {
        "incident_id": incident_id,
        "state": "acknowledged",
        "owner": new_owner,
        "mtta_seconds": round(mtta, 2),
    }


def resolve_incident(
    conn: Any,
    incident_id: str,
    actor: str,
    resolution_notes: str,
) -> dict[str, Any]:
    """Resolve an incident and compute measured MTTR."""
    now = datetime.now(UTC)
    with conn.transaction():
        row = conn.execute(
            "SELECT state, detected_at, acknowledged_at FROM aiops.incidents WHERE incident_id = %s FOR UPDATE",
            [incident_id],
        ).fetchone()
        if not row:
            raise ValueError(f"Incident '{incident_id}' not found")
        state, detected_at, ack_at = row
        if state == "resolved":
            raise ValueError(f"Incident '{incident_id}' is already resolved")

        mttr = max(0.0, (now - detected_at).total_seconds())
        mtta = max(0.0, (now - detected_at).total_seconds()) if ack_at is None else None
        conn.execute(
            """
            UPDATE aiops.incidents
            SET state = 'resolved',
                acknowledged_at = COALESCE(acknowledged_at, %s),
                mtta_seconds = COALESCE(mtta_seconds, %s),
                resolved_at = %s,
                mttr_seconds = %s,
                resolution_notes = %s
            WHERE incident_id = %s
            """,
            [now, mtta, now, mttr, resolution_notes, incident_id],
        )
        conn.execute(
            """
            INSERT INTO aiops.incident_timeline (timeline_id, incident_id, event_type, actor, message)
            VALUES (%s, %s, 'resolved', %s, %s)
            """,
            [
                f"tl_{uuid.uuid4().hex[:12]}",
                incident_id,
                actor,
                f"Resolved: {resolution_notes}",
            ],
        )

    return {
        "incident_id": incident_id,
        "state": "resolved",
        "mttr_seconds": round(mttr, 2),
        "resolution_notes": resolution_notes,
    }


def correlate_signals_and_hypothesize(
    conn: Any,
    *,
    auto_open_incidents: bool = True,
) -> dict[str, Any]:
    """
    Correlate payment rail telemetry, ingestion inbox failures/quarantine,
    ML anomaly flags, and drift alerts into structured causal hypotheses
    with supporting observations.
    """
    observations: dict[str, Any] = {}
    hypotheses: list[dict[str, Any]] = []

    # 1. Ingestion backlog / quarantined events
    inbox_row = conn.execute(
        """
        SELECT
            COUNT(*) FILTER (WHERE processing_state = 'quarantined') AS q_cnt,
            COUNT(*) FILTER (WHERE processing_state = 'failed') AS f_cnt,
            MIN(receipt_time) FILTER (WHERE processing_state IN ('quarantined', 'failed')) AS earliest_err
        FROM event_inbox
        """
    ).fetchone()
    q_cnt = int(inbox_row[0] or 0) if inbox_row else 0
    f_cnt = int(inbox_row[1] or 0) if inbox_row else 0
    observations["inbox"] = {"quarantined": q_cnt, "failed": f_cnt}

    # 2. Rail SLO breaches / high latency
    rail_rows = conn.execute(
        """
        SELECT a.rail,
               COUNT(*) AS attempts,
               ROUND(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY a.latency_ms)::numeric, 1)::double precision AS p95_ms,
               s.p95_target_ms,
               COUNT(*) FILTER (WHERE NOT a.success) * 100.0 / NULLIF(COUNT(*), 0) AS fail_pct
        FROM ops.payment_attempts a
        LEFT JOIN ops.slo_targets s ON s.rail = a.rail
        WHERE a.stage = 'authorize'
          AND a.attempted_at >= (SELECT MAX(attempted_at) FROM ops.payment_attempts) - INTERVAL '24 hours'
        GROUP BY a.rail, s.p95_target_ms
        """
    ).fetchall()
    degraded_rails = []
    for r in rail_rows:
        p95 = float(r[2] or 0.0)
        target = int(r[3]) if r[3] is not None else 1000
        fail_pct = float(r[4] or 0.0)
        if p95 > target or fail_pct > 12.0:
            degraded_rails.append(
                {
                    "rail": r[0],
                    "p95_ms": p95,
                    "target_p95_ms": target,
                    "fail_pct": round(fail_pct, 1),
                }
            )
    observations["degraded_rails_24h"] = degraded_rails

    # 3. Open ML anomalies & drift alerts
    open_anoms = conn.execute(
        "SELECT COUNT(*), MAX(detected_at) FROM ml.ops_anomalies WHERE status = 'open'"
    ).fetchone()
    anom_cnt = int(open_anoms[0] or 0) if open_anoms else 0
    drift_alert = conn.execute(
        "SELECT status, psi_score, ks_stat FROM ml.drift_reports ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    observations["ml"] = {
        "open_anomalies": anom_cnt,
        "latest_drift_status": drift_alert[0] if drift_alert else "none",
    }

    if q_cnt > 0 or f_cnt > 0:
        hypotheses.append(
            {
                "hypothesis": "Ingestion pipeline errors or schema mismatches may delay downstream ledger visibility and distort telemetry features.",
                "confidence": "moderate",
                "supporting_observations": [
                    f"event_inbox has {q_cnt} quarantined and {f_cnt} failed events"
                ],
                "recommended_check": "Inspect /api/ingestion/inbox quarantined events and trigger bounded replay after fix.",
            }
        )
    if degraded_rails:
        rail_names = ", ".join(d["rail"] for d in degraded_rails)
        hypotheses.append(
            {
                "hypothesis": f"Upstream processor latency or issuer degradation on ({rail_names}) is the probable driver of recent SLO pressure.",
                "confidence": "moderate",
                "supporting_observations": [
                    f"{d['rail']}: p95={d['p95_ms']}ms (target {d['target_p95_ms']}ms), fail_rate={d['fail_pct']}%"
                    for d in degraded_rails
                ],
                "recommended_check": "Verify rail gateway status and evaluate smart-routing fallback.",
            }
        )
    if drift_alert and drift_alert[0] in ("alert", "breach_pending"):
        hypotheses.append(
            {
                "hypothesis": "Recent payment population shift may be altering retry score calibration.",
                "confidence": "low_to_moderate",
                "supporting_observations": [
                    f"Latest drift report status={drift_alert[0]}, PSI={drift_alert[1]}, KS={drift_alert[2]}"
                ],
                "recommended_check": "Review feature distributions and evaluate retraining after confirming data quality.",
            }
        )

    opened_incident = None
    if auto_open_incidents and hypotheses:
        primary_rail = degraded_rails[0]["rail"] if degraded_rails else None
        title = f"Correlated Ops Alert: {primary_rail or 'Ingestion/ML'} degradation"
        existing_open = conn.execute(
            "SELECT incident_id FROM aiops.incidents WHERE state != 'resolved' AND title = %s LIMIT 1",
            [title],
        ).fetchone()
        if not existing_open:
            opened_incident = create_incident(
                conn,
                title=title,
                severity="high" if (q_cnt > 0 or len(degraded_rails) > 0) else "medium",
                rail=primary_rail,
                source_signal="correlated_signals",
                hypotheses=hypotheses,
                onset_at=inbox_row[2] if (inbox_row and inbox_row[2]) else datetime.now(UTC),
            )

    return {
        "observations": observations,
        "hypotheses": hypotheses,
        "opened_incident": opened_incident,
    }


def list_incidents(conn: Any, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT incident_id, title, severity, state, owner, runbook, rail,
               source_signal, hypotheses_json, onset_at, detected_at,
               acknowledged_at, resolved_at, mttd_seconds, mtta_seconds,
               mttr_seconds, resolution_notes
        FROM aiops.incidents
        ORDER BY detected_at DESC
        LIMIT %s
        """,
        [limit],
    ).fetchall()
    out = []
    for r in rows:
        tl = conn.execute(
            """
            SELECT timeline_id, event_type, actor, message, created_at
            FROM aiops.incident_timeline
            WHERE incident_id = %s
            ORDER BY created_at ASC
            """,
            [r[0]],
        ).fetchall()
        out.append(
            {
                "incident_id": r[0],
                "title": r[1],
                "severity": r[2],
                "state": r[3],
                "owner": r[4],
                "runbook": r[5],
                "rail": r[6],
                "source_signal": r[7],
                "hypotheses": r[8] or [],
                "onset_at": r[9].isoformat() if r[9] else None,
                "detected_at": r[10].isoformat() if r[10] else None,
                "acknowledged_at": r[11].isoformat() if r[11] else None,
                "resolved_at": r[12].isoformat() if r[12] else None,
                "mttd_seconds": float(r[13]) if r[13] is not None else None,
                "mtta_seconds": float(r[14]) if r[14] is not None else None,
                "mttr_seconds": float(r[15]) if r[15] is not None else None,
                "resolution_notes": r[16],
                "timeline": [
                    {
                        "timeline_id": t[0],
                        "event_type": t[1],
                        "actor": t[2],
                        "message": t[3],
                        "created_at": t[4].isoformat() if t[4] else None,
                    }
                    for t in tl
                ],
            }
        )
    return out
