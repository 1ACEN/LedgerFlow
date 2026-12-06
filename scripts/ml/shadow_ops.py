"""Experimental LSTM shadow inference. Never creates incidents or payment actions."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
import psycopg
from psycopg.types.json import Jsonb

from scripts.ml.ops_features import (
    OPS_FEATURE_COLUMNS,
    build_sliding_windows,
    extract_ops_bucket_series,
)

ARTIFACT_DIR = Path(__file__).resolve().parents[2] / "models" / "ops_lstm_shadow"
STATE_SQL = """CREATE TABLE IF NOT EXISTS ml.ops_shadow_state (
    model_name VARCHAR PRIMARY KEY, payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)"""
MODEL_NAME = "ops_lstm_shadow"
logger = logging.getLogger(__name__)


def enabled() -> bool:
    return os.getenv("DL_SHADOW_ENABLED", "true").lower() == "true"


def manifest() -> dict[str, Any]:
    data = json.loads((ARTIFACT_DIR / "manifest.json").read_text())
    if data["feature_columns"] != OPS_FEATURE_COLUMNS or data["mode"] != "shadow":
        raise ValueError("Incompatible shadow feature contract")
    return data


class ShadowModel:
    def __init__(self):
        import onnxruntime as ort

        self.metadata = manifest()
        path = ARTIFACT_DIR / "model.onnx"
        if hashlib.sha256(path.read_bytes()).hexdigest() != self.metadata["artifact_sha256"]:
            raise ValueError("Shadow artifact checksum mismatch")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(path), sess_options=options, providers=["CPUExecutionProvider"]
        )

    def score(self, frame: pl.DataFrame) -> list[dict[str, Any]]:
        if frame.is_empty():
            return []
        frame = frame.filter(
            pl.col("rail").is_in(self.metadata["supported_rails"])
            & (pl.col("stage") == self.metadata["supported_stage"])
        )
        windows, meta = build_sliding_windows(frame, seq_len=self.metadata["seq_len"])
        if len(windows) == 0:
            return []
        # Retain recent windows across both supported series, with bounded CPU/memory work.
        indices = sorted(range(len(meta)), key=lambda i: meta[i]["bucket_ts"])[-256:]
        windows = windows[indices]
        norm = self.metadata["normalization"]
        x = (
            (windows - np.asarray(norm["means"], dtype=np.float32))
            / np.asarray(norm["stds"], dtype=np.float32)
        ).astype(np.float32)
        if not np.isfinite(x).all():
            raise ValueError("Non-finite shadow features")
        output = self.session.run(None, {"windows": x})[0]
        scores = np.mean((output[:, -1] - x[:, -1]) ** 2, axis=1)
        return [
            {
                **meta[i],
                "bucket_ts": meta[i]["bucket_ts"].isoformat(),
                "score": float(score),
                "anomaly": bool(score >= self.metadata["threshold"]),
            }
            for i, score in zip(indices, scores, strict=True)
        ]


def run_once(conn: Any, model: ShadowModel, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    boundary = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    # Ignore the current, still incomplete aggregation bucket.
    cutoff = boundary - timedelta(microseconds=1)
    frame = extract_ops_bucket_series(
        conn,
        bucket_minutes=15,
        cutoff_at=cutoff,
        lookback_days=2,
        stage_filter="authorize",
        require_gateway_latency=True,
    )
    t0 = time.perf_counter()
    predictions = model.score(frame)
    inference_ms = round((time.perf_counter() - t0) * 1000, 2)
    recent = [
        p for p in predictions if datetime.fromisoformat(p["bucket_ts"]) >= now - timedelta(hours=1)
    ]
    source_time = max((p["bucket_ts"] for p in predictions), default=None)
    counts = conn.execute(
        """SELECT COALESCE(t.provenance, 'unknown'), COUNT(*)
        FROM ops.payment_attempts a JOIN transactions t USING (transaction_id)
        WHERE a.attempted_at >= %s AND a.attempted_at <= %s
          AND a.stage='authorize' AND a.rail IN ('stripe','plaid')
          AND (t.provenance='simulated' OR t.metadata_json::jsonb->>'gateway_latency_ms' IS NOT NULL)
        GROUP BY t.provenance""",
        [now - timedelta(days=2), cutoff],
    ).fetchall()
    payload = {
        "status": "scoring" if recent else "waiting_for_recent_telemetry",
        "model_version": model.metadata["version"],
        "mode": "shadow",
        "experimental": True,
        "validation_provenance": "simulated",
        "automated_actions": False,
        "checked_at": now.isoformat(),
        "latest_bucket_at": source_time,
        "inference_ms": inference_ms,
        "scored_windows": len(predictions),
        "recent_windows": len(recent),
        "recent_anomalies": sum(p["anomaly"] for p in recent),
        "input_provenance": {r[0]: r[1] for r in counts},
        "predictions": predictions[-32:],
    }
    conn.execute(
        """INSERT INTO ml.ops_shadow_state (model_name,payload) VALUES (%s,%s)
        ON CONFLICT (model_name) DO UPDATE SET payload=EXCLUDED.payload, updated_at=NOW()""",
        [MODEL_NAME, Jsonb(payload)],
    )
    return payload


def status(conn: Any) -> dict[str, Any]:
    metadata = manifest()
    payload: dict[str, Any] = {"status": "starting" if enabled() else "disabled"}
    if conn.execute("SELECT to_regclass('ml.ops_shadow_state')").fetchone()[0]:
        row = conn.execute(
            "SELECT payload, updated_at FROM ml.ops_shadow_state WHERE model_name=%s", [MODEL_NAME]
        ).fetchone()
        if row:
            payload = row[0]
            if payload.get("model_version") != metadata["version"]:
                payload = {"status": "starting_new_version"}
            if row[1] < datetime.now(UTC) - timedelta(minutes=5):
                payload = {**payload, "status": "stale_worker"}
    if not enabled():
        payload = {**payload, "status": "disabled"}
    return {
        **payload,
        "enabled": enabled(),
        "mode": "shadow",
        "experimental": True,
        "automated_actions": False,
        "validation_provenance": "simulated",
        "model_version": metadata["version"],
        "benchmark": metadata["benchmark"],
        "mlflow_run_id": metadata["mlflow_run_id"],
    }


def start_worker(database_url: str | None) -> tuple[threading.Event, threading.Thread] | None:
    if not enabled() or not database_url:
        return None
    stop = threading.Event()

    def loop():
        model = None
        while not stop.is_set():
            try:
                if model is None:
                    model = ShadowModel()
                with psycopg.connect(database_url, connect_timeout=10, autocommit=True) as conn:
                    conn.execute("SET statement_timeout='20s'")
                    conn.execute("CREATE SCHEMA IF NOT EXISTS ml")
                    conn.execute(STATE_SQL)
                    if conn.execute("SELECT pg_try_advisory_lock(78164209)").fetchone()[0]:
                        run_once(conn, model)
            except Exception as exc:
                # Keep baseline/API alive; never log database credentials from exception text.
                logger.error("Shadow worker failed (%s)", type(exc).__name__)
            stop.wait(60)

    thread = threading.Thread(target=loop, name="ops-lstm-shadow", daemon=True)
    thread.start()
    return stop, thread
