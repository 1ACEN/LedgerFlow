"""Shadow inference safeguards: no operational actions, provenance and artifact integrity."""

import shutil
from datetime import UTC, datetime, timedelta

import pytest

from scripts.ml import shadow_ops


def test_shadow_artifact_tamper_is_rejected(tmp_path, monkeypatch):
    for name in ["model.onnx", "manifest.json"]:
        shutil.copy(shadow_ops.ARTIFACT_DIR / name, tmp_path / name)
    (tmp_path / "model.onnx").write_bytes(b"corrupt")
    monkeypatch.setattr(shadow_ops, "ARTIFACT_DIR", tmp_path)
    with pytest.raises(ValueError, match="checksum"):
        shadow_ops.ShadowModel()


def test_empty_shadow_waits_and_can_be_disabled(pg_conn, monkeypatch):
    pg_conn.execute(shadow_ops.STATE_SQL)
    result = shadow_ops.run_once(pg_conn, shadow_ops.ShadowModel())
    assert result["status"] == "waiting_for_recent_telemetry"
    assert result["automated_actions"] is False
    assert result["predictions"] == []
    monkeypatch.setenv("DL_SHADOW_ENABLED", "false")
    assert shadow_ops.status(pg_conn)["status"] == "disabled"


def test_shadow_scores_completed_simulated_buckets_without_alert_writes(pg_conn):
    now = datetime(2026, 12, 7, 12, tzinfo=UTC)
    pg_conn.execute(shadow_ops.STATE_SQL)
    pg_conn.execute(
        """INSERT INTO transactions
        (transaction_id,occurred_at,type,status,source,amount,currency,net_amount,provenance)
        VALUES ('shadow_test', %s, 'charge','succeeded','stripe',100,'USD',100,'simulated')""",
        [now - timedelta(hours=3)],
    )
    for i in range(10):
        pg_conn.execute(
            """INSERT INTO ops.payment_attempts
            (attempt_id,transaction_id,rail,stage,latency_ms,success,attempted_at)
            VALUES (%s,'shadow_test','stripe','authorize',150,TRUE,%s)""",
            [f"shadow_{i}", now - timedelta(minutes=15 * (9 - i))],
        )
    model = shadow_ops.ShadowModel()
    result = shadow_ops.run_once(pg_conn, model, now=now)
    assert result["status"] == "scoring"
    assert result["scored_windows"] == 2  # nine completed buckets, sequence length eight
    assert all(datetime.fromisoformat(p["bucket_ts"]) < now for p in result["predictions"])
    assert result["input_provenance"] == {"simulated": 9}
    assert pg_conn.execute("SELECT COUNT(*) FROM ml.ops_anomalies").fetchone()[0] == 0
    assert pg_conn.execute("SELECT COUNT(*) FROM ml.model_versions").fetchone()[0] == 0
    # Processing-time proxies cannot masquerade as measured gateway latency.
    pg_conn.execute("UPDATE transactions SET provenance='observed'")
    assert shadow_ops.run_once(pg_conn, model, now=now)["scored_windows"] == 0
