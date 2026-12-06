"""
LedgerFlow: Dedicated ML Serving, AIOps Incidents & Ops Impact Router (Phases 4 & 5)

Routes:
  ML Registry & Serving:
    - GET  /api/ml/models
    - GET  /api/ml/health
    - GET  /api/ml/pipeline/runs
    - GET  /api/ml/monitoring
    - GET  /api/ml/forecast/cached
    - POST /api/ml/predict/retry
    - POST /api/ml/predict/retry/batch
    - POST /api/ml/models/promote
    - POST /api/ml/models/rollback
  AIOps Incidents:
    - GET  /api/aiops/incidents
    - POST /api/aiops/incidents
    - POST /api/aiops/incidents/correlate
    - POST /api/aiops/incidents/{incident_id}/acknowledge
    - POST /api/aiops/incidents/{incident_id}/resolve
  Ops Impact & Economics (Phase 4):
    - GET  /api/ops/economics
    - GET  /api/ops/recovery/queue
    - GET  /api/ops/recovery/export.csv
    - GET  /api/ops/slos
    - GET  /api/ops/disputes/priority
    - GET  /api/ops/scorecard
    - POST /api/ops/experiments
    - GET  /api/ops/experiments/{experiment_id}
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from scripts.aiops.incidents import (
    acknowledge_incident,
    correlate_signals_and_hypothesize,
    create_incident,
    list_incidents,
    resolve_incident,
)
from scripts.db.connection import get_conn
from scripts.ml.monitoring import evaluate_drift_and_monitoring, score_retry_online
from scripts.ml.registry import (
    ArtifactValidationError,
    ModelServingCache,
    PromotionError,
    promote_model_version,
    register_legacy_artifacts,
    rollback_model_version,
)
from scripts.ops.impact import (
    compute_rail_economics,
    compute_stage_slos,
    create_experiment,
    evaluate_experiment,
    export_recovery_csv,
    get_eligible_recovery_queue,
    get_ops_scorecard,
    get_prioritized_disputes,
)


class RetryPredictItem(BaseModel):
    transaction_id: str | None = None
    decline_code: str = "insufficient_funds"
    card_brand: str = "Visa"
    card_funding: str = "credit"
    amount_usd: float = Field(..., gt=0)
    occurred_hour: int = Field(default=12, ge=0, le=23)
    cust_declines_30d: int = Field(default=0, ge=0)
    cust_successes_30d: int = Field(default=1, ge=0)
    cust_avg_decline_amt_30d: float = Field(default=0.0, ge=0)


class RetryBatchRequest(BaseModel):
    items: list[RetryPredictItem] = Field(..., min_length=1, max_length=500)
    canary_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    force_fallback: bool = False


class PromoteModelRequest(BaseModel):
    model_name: str
    version: str
    target_stage: str = "production"
    reason: str = "manual_promotion"


class RollbackModelRequest(BaseModel):
    model_name: str
    to_version: str | None = None
    reason: str = "manual_rollback"


class CreateIncidentRequest(BaseModel):
    title: str
    severity: str = "medium"
    owner: str | None = None
    rail: str | None = None
    runbook: str | None = None
    source_signal: str = "manual"


class AckIncidentRequest(BaseModel):
    owner: str | None = None
    note: str | None = None


class ResolveIncidentRequest(BaseModel):
    resolution_notes: str


class CreateExperimentRequest(BaseModel):
    name: str
    hypothesis: str
    control_policy: str = "heuristic_soft_decline"
    candidate_policy: str = "xgboost_calibrated"
    min_sample_size: int = Field(default=50, ge=10)
    maturity_days: int = Field(default=7, ge=1)


def build_ml_router(
    get_db_url: Callable[[], str | None],
    require_roles: Callable[..., Any],
) -> APIRouter:
    """Construct the Phase 4 & 5 FastAPI router."""
    router = APIRouter()
    serving_cache = ModelServingCache()

    @router.get("/api/ml/shadow/ops")
    def api_shadow_ops(
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        from scripts.ml.shadow_ops import status

        with get_conn(get_db_url()) as conn:
            return status(conn)

    # -------------------------------------------------------------------------
    # ML REGISTRY, HEALTH, SERVING & MONITORING
    # -------------------------------------------------------------------------

    @router.get("/api/ml/models")
    def api_list_models(
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        with get_conn(get_db_url()) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM ml.model_versions").fetchone()[0]
            if int(cnt or 0) == 0:
                register_legacy_artifacts(conn)

            versions = conn.execute(
                """
                SELECT model_name, version, stage, artifact_path, artifact_sha256,
                       dataset_snapshot_id, feature_definition_version, git_revision,
                       metrics_json, baseline_comparison_json, is_legacy, trained_at, promoted_at
                FROM ml.model_versions
                ORDER BY model_name, created_at DESC
                """
            ).fetchall()
            promotions = conn.execute(
                """
                SELECT promotion_id, model_name, from_version, to_version,
                       from_stage, to_stage, actor_username, reason, created_at
                FROM ml.promotion_history
                ORDER BY created_at DESC
                LIMIT 25
                """
            ).fetchall()

        return {
            "versions": [
                {
                    "model_name": r[0],
                    "version": r[1],
                    "stage": r[2],
                    "artifact_path": r[3],
                    "artifact_sha256": r[4],
                    "dataset_snapshot_id": r[5],
                    "feature_definition_version": r[6],
                    "git_revision": r[7],
                    "metrics": r[8],
                    "baseline_comparison": r[9],
                    "is_legacy": bool(r[10]),
                    "trained_at": r[11].isoformat() if r[11] else None,
                    "promoted_at": r[12].isoformat() if r[12] else None,
                }
                for r in versions
            ],
            "promotion_history": [
                {
                    "promotion_id": p[0],
                    "model_name": p[1],
                    "from_version": p[2],
                    "to_version": p[3],
                    "from_stage": p[4],
                    "to_stage": p[5],
                    "actor": p[6],
                    "reason": p[7],
                    "created_at": p[8].isoformat() if p[8] else None,
                }
                for p in promotions
            ],
        }

    @router.get("/api/ml/health")
    def api_ml_health(
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        checks: dict[str, Any] = {}
        with get_conn(get_db_url()) as conn:
            if int(conn.execute("SELECT COUNT(*) FROM ml.model_versions").fetchone()[0] or 0) == 0:
                register_legacy_artifacts(conn)
            for name in ("decline_retry", "cash_forecast", "ops_anomaly"):
                try:
                    loaded = serving_cache.load_production(conn, name)
                    checks[name] = {"status": "healthy", "version": loaded["version"]}
                except ArtifactValidationError as exc:
                    cached = serving_cache.get_cached(name)
                    checks[name] = {
                        "status": "degraded_using_cache" if cached else "unavailable",
                        "error": str(exc),
                        "cached_version": cached["version"] if cached else None,
                    }
        return {"models": checks}

    @router.get("/api/ml/pipeline/runs")
    def api_pipeline_runs(
        limit: int = 25,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        with get_conn(get_db_url()) as conn:
            rows = conn.execute(
                """
                SELECT run_id, model_name, stage, status, candidate_version,
                       dataset_snapshot_id, feature_definition_version,
                       failure_reason, stage_timings_json, metrics_json,
                       started_at, completed_at
                FROM ml.pipeline_runs
                ORDER BY started_at DESC
                LIMIT %s
                """,
                [limit],
            ).fetchall()
        return {
            "runs": [
                {
                    "run_id": r[0],
                    "model_name": r[1],
                    "stage": r[2],
                    "status": r[3],
                    "candidate_version": r[4],
                    "dataset_snapshot_id": r[5],
                    "feature_definition_version": r[6],
                    "failure_reason": r[7],
                    "stage_timings": r[8],
                    "metrics": r[9],
                    "started_at": r[10].isoformat() if r[10] else None,
                    "completed_at": r[11].isoformat() if r[11] else None,
                }
                for r in rows
            ]
        }

    @router.get("/api/ml/monitoring")
    def api_ml_monitoring(
        refresh: bool = False,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        with get_conn(get_db_url()) as conn:
            latest_report = (
                evaluate_drift_and_monitoring(conn)
                if refresh
                else conn.execute(
                    """
                    SELECT report_id, model_name, sample_size, psi_score, ks_stat, ks_p_value,
                           calibration_ece, scoring_age_hours, breach_sustained, status, details_json, created_at
                    FROM ml.drift_reports
                    ORDER BY created_at DESC
                    LIMIT 1
                    """
                ).fetchone()
            )
            if not refresh and latest_report is None:
                latest_report = evaluate_drift_and_monitoring(conn)
            elif not refresh and latest_report is not None:
                r = latest_report
                details = r[10] or {}
                latest_report = {
                    "report_id": r[0],
                    "model_name": r[1],
                    "sample_size": int(r[2]),
                    "psi_score": float(r[3]) if r[3] is not None else None,
                    "ks_stat": float(r[4]) if r[4] is not None else None,
                    "ks_p_value": float(r[5]) if r[5] is not None else None,
                    "calibration_ece": float(r[6]) if r[6] is not None else None,
                    "scoring_age_hours": float(r[7]) if r[7] is not None else None,
                    "breach_sustained": bool(r[8]),
                    "status": r[9],
                    "forecast_empirical_coverage": details.get("forecast_empirical_coverage"),
                    "data_freshness_hours": details.get("data_freshness_hours"),
                    "created_at": r[11].isoformat() if r[11] else None,
                }

            serving_stats = conn.execute(
                """
                SELECT
                    COUNT(*),
                    COALESCE(ROUND(AVG(latency_ms)::numeric, 2)::double precision, 0.0),
                    COUNT(*) FILTER (WHERE status = 'fallback')
                FROM ml.serving_logs
                """
            ).fetchone()

        return {
            "drift_monitoring": latest_report,
            "serving_summary": {
                "total_requests": int(serving_stats[0] or 0) if serving_stats else 0,
                "avg_latency_ms": float(serving_stats[1] or 0.0) if serving_stats else 0.0,
                "fallback_count": int(serving_stats[2] or 0) if serving_stats else 0,
            },
        }

    @router.get("/api/ml/forecast/cached")
    def api_ml_cached_forecast(
        _actor: dict[str, Any] = Depends(
            require_roles("admin", "ops", "cfo", "executive", "credit")
        ),
    ):
        with get_conn(get_db_url()) as conn:
            rows = conn.execute(
                """
                SELECT forecast_date, prediction_date, horizon_days,
                       p10_net_flow_usd, p50_net_flow_usd, p90_net_flow_usd,
                       p10_cumulative_cash_usd, p50_cumulative_cash_usd, p90_cumulative_cash_usd,
                       model_version, feature_set_version, event_cutoff, created_at
                FROM ml.cash_flow_forecast
                ORDER BY prediction_date ASC
                """
            ).fetchall()
        if not rows:
            return {"status": "empty", "forecast": []}
        return {
            "status": "cached",
            "forecast_date": str(rows[0][0]),
            "model_version": rows[0][9],
            "feature_version": rows[0][10],
            "event_cutoff": rows[0][11].isoformat() if rows[0][11] else None,
            "created_at": rows[0][12].isoformat() if rows[0][12] else None,
            "forecast": [
                {
                    "date": str(r[1]),
                    "horizon_days": int(r[2]),
                    "p10_net_flow_usd": round(float(r[3] or 0), 2),
                    "p50_net_flow_usd": round(float(r[4] or 0), 2),
                    "p90_net_flow_usd": round(float(r[5] or 0), 2),
                    "p10_cumulative_cash_usd": round(float(r[6] or 0), 2),
                    "p50_cumulative_cash_usd": round(float(r[7] or 0), 2),
                    "p90_cumulative_cash_usd": round(float(r[8] or 0), 2),
                }
                for r in rows
            ],
        }

    @router.post("/api/ml/predict/retry")
    def api_predict_retry_single(
        payload: RetryPredictItem,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            res = score_retry_online(conn, serving_cache, [payload.model_dump()])
        return {**res, "prediction": res["predictions"][0]}

    @router.post("/api/ml/predict/retry/batch")
    def api_predict_retry_batch(
        payload: RetryBatchRequest,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            return score_retry_online(
                conn,
                serving_cache,
                [it.model_dump() for it in payload.items],
                canary_pct=payload.canary_pct,
                force_fallback=payload.force_fallback,
            )

    @router.post("/api/ml/models/promote")
    def api_promote_model(
        payload: PromoteModelRequest,
        actor: dict[str, Any] = Depends(require_roles("admin")),
    ):
        try:
            with get_conn(get_db_url()) as conn:
                return promote_model_version(
                    conn,
                    payload.model_name,
                    payload.version,
                    payload.target_stage,
                    actor["username"],
                    reason=payload.reason,
                )
        except (PromotionError, ArtifactValidationError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/api/ml/models/rollback")
    def api_rollback_model(
        payload: RollbackModelRequest,
        actor: dict[str, Any] = Depends(require_roles("admin")),
    ):
        try:
            with get_conn(get_db_url()) as conn:
                return rollback_model_version(
                    conn,
                    payload.model_name,
                    actor["username"],
                    to_version=payload.to_version,
                    reason=payload.reason,
                )
        except (PromotionError, ArtifactValidationError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # -------------------------------------------------------------------------
    # AIOPS INCIDENTS & CAUSAL CORRELATION
    # -------------------------------------------------------------------------

    @router.get("/api/aiops/incidents")
    def api_list_incidents(
        limit: int = 50,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            return {"incidents": list_incidents(conn, limit=limit)}

    @router.post("/api/aiops/incidents", status_code=201)
    def api_create_incident(
        payload: CreateIncidentRequest,
        actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            return create_incident(
                conn,
                title=payload.title,
                severity=payload.severity,
                owner=payload.owner or actor["username"],
                runbook=payload.runbook,
                rail=payload.rail,
                source_signal=payload.source_signal,
                actor=actor["username"],
            )

    @router.post("/api/aiops/incidents/correlate")
    def api_correlate_incidents(
        auto_open: bool = True,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            return correlate_signals_and_hypothesize(conn, auto_open_incidents=auto_open)

    @router.post("/api/aiops/incidents/{incident_id}/acknowledge")
    def api_ack_incident(
        incident_id: str,
        payload: AckIncidentRequest,
        actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        try:
            with get_conn(get_db_url()) as conn:
                return acknowledge_incident(
                    conn, incident_id, actor["username"], owner=payload.owner, note=payload.note
                )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/api/aiops/incidents/{incident_id}/resolve")
    def api_resolve_incident(
        incident_id: str,
        payload: ResolveIncidentRequest,
        actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        try:
            with get_conn(get_db_url()) as conn:
                return resolve_incident(
                    conn, incident_id, actor["username"], payload.resolution_notes
                )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # -------------------------------------------------------------------------
    # PHASE 4 OPS ECONOMICS, RECOVERY QUEUE, SLOS, DISPUTES & IMPACT SCORECARD
    # -------------------------------------------------------------------------

    @router.get("/api/ops/economics")
    def api_ops_economics(
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        with get_conn(get_db_url()) as conn:
            return compute_rail_economics(conn)

    @router.get("/api/ops/recovery/queue")
    def api_ops_recovery_queue(
        limit: int = 100,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            queue = get_eligible_recovery_queue(conn, limit=limit)
        return {"queue": queue, "count": len(queue)}

    @router.get("/api/ops/recovery/export.csv")
    def api_ops_recovery_csv(
        limit: int = 500,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            queue = get_eligible_recovery_queue(conn, limit=limit)
        return PlainTextResponse(
            content=export_recovery_csv(queue),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=recovery_queue.csv"},
        )

    @router.get("/api/ops/slos")
    def api_ops_slos(
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            return compute_stage_slos(conn)

    @router.get("/api/ops/disputes/priority")
    def api_ops_disputes_priority(
        limit: int = 50,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        with get_conn(get_db_url()) as conn:
            return get_prioritized_disputes(conn, limit=limit)

    @router.get("/api/ops/scorecard")
    def api_ops_scorecard(
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        with get_conn(get_db_url()) as conn:
            return get_ops_scorecard(conn)

    @router.post("/api/ops/experiments", status_code=201)
    def api_ops_create_experiment(
        payload: CreateExperimentRequest,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops")),
    ):
        with get_conn(get_db_url()) as conn:
            return create_experiment(
                conn,
                name=payload.name,
                hypothesis=payload.hypothesis,
                control_policy=payload.control_policy,
                candidate_policy=payload.candidate_policy,
                min_sample_size=payload.min_sample_size,
                maturity_days=payload.maturity_days,
            )

    @router.get("/api/ops/experiments/{experiment_id}")
    def api_ops_eval_experiment(
        experiment_id: str,
        _actor: dict[str, Any] = Depends(require_roles("admin", "ops", "cfo")),
    ):
        try:
            with get_conn(get_db_url()) as conn:
                return evaluate_experiment(conn, experiment_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return router
