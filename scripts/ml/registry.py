"""
LedgerFlow: Extended ML Model Registry, Artifact Validation, Promotion & Rollback

Provides:
  - Immutable versioned artifact storage & SHA-256 verification
  - Feature compatibility & preprocessing bundle validation before serving swap
  - Legacy artifact registration with explicit unknown provenance fields
  - Transactional, concurrency-safe stage promotion (one production per model)
  - Audited rollback preserving working model if replacement validation fails
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import subprocess
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from joblib import dump, load

from scripts.api.auth_db import record_admin_action

VALID_STAGES = frozenset({"candidate", "shadow", "canary", "production", "archived", "retired"})


class ArtifactValidationError(ValueError):
    """Raised when an artifact is missing, corrupt, checksum-mismatched, or incompatible."""


class PromotionError(ValueError):
    """Raised when a promotion or rollback violates lifecycle or gate rules."""


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def get_git_revision() -> str:
    """Return short Git commit hash, or 'unknown' if unavailable."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
        return res.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def get_dependency_versions() -> dict[str, str]:
    """Capture installed ML/data dependency versions for reproducibility."""
    pkgs = ["xgboost", "lightgbm", "scikit-learn", "polars", "numpy", "joblib"]
    versions: dict[str, str] = {}
    for pkg in pkgs:
        try:
            versions[pkg] = importlib.metadata.version(pkg)
        except Exception:
            versions[pkg] = "unknown"
    return versions


def save_immutable_artifact(
    model_name: str,
    version: str,
    bundle: dict[str, Any],
    *,
    base_dir: Path = Path("models/registry"),
) -> tuple[Path, str]:
    """
    Persist a model bundle at an immutable path `base_dir/<model_name>/<version>/model.joblib`.
    Raises FileExistsError if the version path already exists.
    """
    target_dir = base_dir / model_name / version
    target_path = target_dir / "model.joblib"
    if target_path.exists():
        raise FileExistsError(f"Immutable artifact already exists at '{target_path}'")
    target_dir.mkdir(parents=True, exist_ok=True)
    dump(bundle, target_path)
    return target_path, sha256_file(target_path)


def validate_and_load_artifact(
    artifact_path: str | Path,
    *,
    expected_sha256: str | None = None,
    expected_features: list[str] | None = None,
    expected_feature_def_version: str | None = None,
) -> dict[str, Any]:
    """
    Validate artifact existence, SHA-256 checksum, bundle structure, and feature compatibility
    before loading into serving memory.
    """
    path = Path(artifact_path)
    if not path.exists():
        raise ArtifactValidationError(f"Artifact file not found: {path}")

    actual_sha = sha256_file(path)
    if expected_sha256 and actual_sha != expected_sha256:
        raise ArtifactValidationError(
            f"Checksum mismatch for '{path}': expected {expected_sha256}, got {actual_sha}"
        )

    try:
        bundle = load(path)
    except Exception as exc:
        raise ArtifactValidationError(f"Failed to deserialize artifact '{path}': {exc}") from exc

    if not isinstance(bundle, dict):
        raise ArtifactValidationError(f"Artifact '{path}' is not a dict bundle")

    if "feature_columns" not in bundle or not bundle["feature_columns"]:
        raise ArtifactValidationError(f"Artifact '{path}' missing feature_columns")

    if "model" not in bundle and "models" not in bundle:
        raise ArtifactValidationError(f"Artifact '{path}' missing 'model' or 'models'")

    if expected_features is not None and list(bundle["feature_columns"]) != list(expected_features):
        raise ArtifactValidationError(
            f"Feature mismatch for '{path}': expected {expected_features}, got {bundle['feature_columns']}"
        )

    if (
        expected_feature_def_version is not None
        and bundle.get("feature_definition_version") is not None
        and bundle.get("feature_definition_version") != expected_feature_def_version
    ):
        raise ArtifactValidationError(
            f"Feature definition version mismatch: expected {expected_feature_def_version}, got {bundle.get('feature_definition_version')}"
        )

    return bundle


def register_model_version(
    conn: Any,
    *,
    model_name: str,
    version: str,
    artifact_path: str | Path,
    artifact_sha256: str,
    dataset_snapshot_id: str,
    feature_definition_version: str,
    git_revision: str | None = None,
    dependency_versions: dict[str, str] | None = None,
    training_params: dict[str, Any] | None = None,
    metrics: dict[str, Any] | None = None,
    baseline_comparison: dict[str, Any] | None = None,
    feature_columns: list[str],
    target_column: str | None = None,
    is_legacy: bool = False,
    stage: str = "candidate",
    trained_at: datetime | None = None,
    evaluation_passed: bool | None = None,
) -> dict[str, Any]:
    """Register a model version with full lineage metadata in `ml.model_versions`."""
    if stage not in VALID_STAGES:
        raise ValueError(f"Invalid stage '{stage}'")

    trained = trained_at or datetime.now(UTC)
    git_rev = git_revision or get_git_revision()
    deps = dependency_versions if dependency_versions is not None else get_dependency_versions()
    eval_passed_val = (
        bool(evaluation_passed)
        if evaluation_passed is not None
        else bool((baseline_comparison or {}).get("gate_passed") is True)
    )

    conn.execute(
        """
        INSERT INTO ml.model_versions (
            model_name, version, stage, artifact_path, artifact_sha256,
            dataset_snapshot_id, feature_definition_version, git_revision,
            dependency_versions_json, training_params_json, metrics_json,
            baseline_comparison_json, feature_columns, target_column,
            is_legacy, evaluation_passed, trained_at, promoted_at
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb,
            %s::jsonb, %s, %s, %s, %s, %s, %s
        )
        ON CONFLICT (model_name, version) DO UPDATE SET
            metrics_json = EXCLUDED.metrics_json,
            baseline_comparison_json = EXCLUDED.baseline_comparison_json,
            evaluation_passed = EXCLUDED.evaluation_passed
        """,
        [
            model_name,
            version,
            stage,
            str(artifact_path),
            artifact_sha256,
            dataset_snapshot_id,
            feature_definition_version,
            git_rev,
            json.dumps(deps),
            json.dumps(training_params or {}),
            json.dumps(metrics or {}),
            json.dumps(baseline_comparison or {}),
            list(feature_columns),
            target_column,
            is_legacy,
            eval_passed_val,
            trained,
            trained if stage == "production" else None,
        ],
    )

    if stage == "production":
        _sync_legacy_registry_row(
            conn,
            model_name=model_name,
            version=version,
            artifact_path=str(artifact_path),
            metrics=metrics or {},
            trained_at=trained,
            feature_columns=feature_columns,
            target_column=target_column,
        )

    return {
        "model_name": model_name,
        "version": version,
        "stage": stage,
        "artifact_path": str(artifact_path),
        "artifact_sha256": artifact_sha256,
    }


def _sync_legacy_registry_row(
    conn: Any,
    *,
    model_name: str,
    version: str,
    artifact_path: str,
    metrics: dict[str, Any],
    trained_at: datetime,
    feature_columns: list[str],
    target_column: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO ml.model_registry (
            model_name, version, file_path, metrics_json, trained_at,
            is_active, feature_columns, target_column
        )
        VALUES (%s, %s, %s, %s::jsonb, %s, TRUE, %s, %s)
        ON CONFLICT (model_name) DO UPDATE SET
            version = EXCLUDED.version,
            file_path = EXCLUDED.file_path,
            metrics_json = EXCLUDED.metrics_json,
            trained_at = EXCLUDED.trained_at,
            is_active = TRUE,
            feature_columns = EXCLUDED.feature_columns,
            target_column = EXCLUDED.target_column
        """,
        [
            model_name,
            version,
            artifact_path,
            json.dumps(metrics),
            trained_at,
            list(feature_columns),
            target_column,
        ],
    )


def register_legacy_artifacts(
    conn: Any,
    *,
    retry_path: Path = Path("models/decline_retry.joblib"),
    forecast_path: Path = Path("models/cash_forecast.joblib"),
) -> list[dict[str, Any]]:
    """
    Register existing legacy `.joblib` artifacts with explicit `unknown_legacy`
    fields for missing historical provenance. Sets stage to `production` only if
    no production version is already registered for that model.
    """
    registered: list[dict[str, Any]] = []
    specs = [
        ("decline_retry", retry_path, "succeeded_on_retry"),
        ("cash_forecast", forecast_path, "target_net_flow_1d"),
    ]
    for model_name, path, target_col in specs:
        if not path.exists():
            continue
        bundle = validate_and_load_artifact(path)
        sha = sha256_file(path)
        version = str(bundle.get("version") or "legacy_unknown")
        trained_raw = bundle.get("trained_at")
        trained_at = (
            datetime.fromisoformat(trained_raw)
            if isinstance(trained_raw, str)
            else datetime.now(UTC)
        )
        has_prod = conn.execute(
            "SELECT 1 FROM ml.model_versions WHERE model_name = %s AND stage = 'production'",
            [model_name],
        ).fetchone()
        stage = "archived" if has_prod else "production"
        reg = register_model_version(
            conn,
            model_name=model_name,
            version=version,
            artifact_path=path,
            artifact_sha256=sha,
            dataset_snapshot_id="unknown_legacy",
            feature_definition_version="unknown_legacy",
            git_revision="unknown_legacy",
            dependency_versions={"provenance": "unknown_legacy"},
            training_params={"provenance": "unknown_legacy"},
            metrics=bundle.get("metrics") or {},
            baseline_comparison={"provenance": "unknown_legacy"},
            feature_columns=list(bundle["feature_columns"]),
            target_column=target_col,
            is_legacy=True,
            stage=stage,
            trained_at=trained_at,
        )
        registered.append(reg)
    return registered


def promote_model_version(
    conn: Any,
    model_name: str,
    version: str,
    target_stage: str,
    actor_username: str,
    *,
    reason: str = "promoted_after_gate",
    gate_summary: dict[str, Any] | None = None,
    expected_features: list[str] | None = None,
) -> dict[str, Any]:
    """
    Atomically promote a registered model version (`shadow`, `canary`, `production`, `archived`).
    Enforces single `production` per `model_name`, artifact validation before swap,
    explicit actor authorization, and audited promotion history.
    """
    if target_stage not in VALID_STAGES:
        raise PromotionError(f"Invalid target_stage '{target_stage}'")
    if target_stage == "production" and not (actor_username or "").strip():
        raise PromotionError("Production promotion requires an explicit authorized actor")

    now = datetime.now(UTC)
    with conn.transaction():
        # Lock all versions for this model_name to guarantee concurrency safety
        rows = conn.execute(
            """
            SELECT version, stage, artifact_path, artifact_sha256, feature_columns,
                   metrics_json, trained_at, target_column, evaluation_passed,
                   baseline_comparison_json
            FROM ml.model_versions
            WHERE model_name = %s
            FOR UPDATE
            """,
            [model_name],
        ).fetchall()

        by_ver = {r[0]: r for r in rows}
        if version not in by_ver:
            raise PromotionError(f"Model '{model_name}' version '{version}' not found")

        target_row = by_ver[version]
        from_stage = target_row[1]
        artifact_path = target_row[2]
        artifact_sha = target_row[3]
        feature_cols = list(target_row[4])
        metrics_json = target_row[5] or {}
        trained_at = target_row[6]
        target_col = target_row[7]
        evaluation_passed = bool(target_row[8])
        baseline_cmp = target_row[9] or {}

        if target_stage == "production":
            if not (evaluation_passed and baseline_cmp.get("gate_passed") is True):
                raise PromotionError(
                    f"Cannot promote '{model_name}:{version}' to production: "
                    "persisted evaluation gate decision is missing or failed."
                )
            if baseline_cmp.get("detector_family") == "lstm_autoencoder" and not (
                baseline_cmp.get("feasible_for_dl") is True
                and baseline_cmp.get("shadow_evaluated") is True
                and baseline_cmp.get("operating_cost_verified") is True
            ):
                raise PromotionError(
                    f"Cannot promote DL model '{model_name}:{version}' to production "
                    "without verified live feasibility, shadow evaluation, and operating cost evidence."
                )

        if target_stage in ("shadow", "canary", "production"):
            # Validate artifact checksum & compatibility BEFORE touching production
            validate_and_load_artifact(
                artifact_path,
                expected_sha256=artifact_sha,
                expected_features=expected_features,
            )

        current_prod = next((r[0] for r in rows if r[1] == "production"), None)

        if target_stage == "production" and current_prod and current_prod != version:
            conn.execute(
                """
                UPDATE ml.model_versions
                SET stage = 'archived'
                WHERE model_name = %s AND version = %s
                """,
                [model_name, current_prod],
            )

        conn.execute(
            """
            UPDATE ml.model_versions
            SET stage = %s,
                promoted_at = CASE WHEN %s = 'production' THEN %s ELSE promoted_at END
            WHERE model_name = %s AND version = %s
            """,
            [target_stage, target_stage, now, model_name, version],
        )

        if target_stage == "production":
            _sync_legacy_registry_row(
                conn,
                model_name=model_name,
                version=version,
                artifact_path=artifact_path,
                metrics=metrics_json,
                trained_at=trained_at,
                feature_columns=feature_cols,
                target_column=target_col,
            )

        prom_id = f"prm_{uuid.uuid4().hex[:14]}"
        conn.execute(
            """
            INSERT INTO ml.promotion_history (
                promotion_id, model_name, from_version, to_version,
                from_stage, to_stage, actor_username, reason, gate_summary_json
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            """,
            [
                prom_id,
                model_name,
                current_prod,
                version,
                from_stage,
                target_stage,
                actor_username,
                reason,
                json.dumps(gate_summary or {}),
            ],
        )
        record_admin_action(
            conn,
            actor_username=actor_username,
            actor_role="ml_admin",
            action_type=f"ml_promote_{target_stage}",
            target_resource=f"{model_name}:{version}",
            details={"from_version": current_prod, "from_stage": from_stage, "reason": reason},
        )

    return {
        "promotion_id": prom_id,
        "model_name": model_name,
        "from_version": current_prod,
        "to_version": version,
        "to_stage": target_stage,
        "promoted_at": now.isoformat(),
    }


def rollback_model_version(
    conn: Any,
    model_name: str,
    actor_username: str,
    *,
    to_version: str | None = None,
    reason: str = "manual_rollback",
    expected_features: list[str] | None = None,
) -> dict[str, Any]:
    """
    Roll back `production` for `model_name` to `to_version` (or the most recent
    prior production version). Validates target artifact before switching.
    """
    now = datetime.now(UTC)
    with conn.transaction():
        rows = conn.execute(
            """
            SELECT version, stage, artifact_path, artifact_sha256, feature_columns,
                   metrics_json, trained_at, target_column
            FROM ml.model_versions
            WHERE model_name = %s
            FOR UPDATE
            """,
            [model_name],
        ).fetchall()
        by_ver = {r[0]: r for r in rows}
        current_prod = next((r[0] for r in rows if r[1] == "production"), None)

        target_ver = to_version
        if target_ver is None:
            hist = conn.execute(
                """
                SELECT from_version
                FROM ml.promotion_history
                WHERE model_name = %s
                  AND to_stage = 'production'
                  AND from_version IS NOT NULL
                  AND from_version != %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                [model_name, current_prod or ""],
            ).fetchone()
            if hist and hist[0] in by_ver:
                target_ver = hist[0]
            else:
                archived = [r[0] for r in rows if r[1] == "archived" and r[0] != current_prod]
                if archived:
                    target_ver = archived[-1]

        if not target_ver or target_ver not in by_ver:
            raise PromotionError(f"No valid rollback target version found for '{model_name}'")

        target_row = by_ver[target_ver]
        # Validate target artifact before retiring current production
        validate_and_load_artifact(
            target_row[2],
            expected_sha256=target_row[3],
            expected_features=expected_features,
        )

        if current_prod and current_prod != target_ver:
            conn.execute(
                "UPDATE ml.model_versions SET stage = 'retired' WHERE model_name = %s AND version = %s",
                [model_name, current_prod],
            )
        conn.execute(
            "UPDATE ml.model_versions SET stage = 'production', promoted_at = %s WHERE model_name = %s AND version = %s",
            [now, model_name, target_ver],
        )
        _sync_legacy_registry_row(
            conn,
            model_name=model_name,
            version=target_ver,
            artifact_path=target_row[2],
            metrics=target_row[5] or {},
            trained_at=target_row[6],
            feature_columns=list(target_row[4]),
            target_column=target_row[7],
        )

        prom_id = f"rbk_{uuid.uuid4().hex[:14]}"
        conn.execute(
            """
            INSERT INTO ml.promotion_history (
                promotion_id, model_name, from_version, to_version,
                from_stage, to_stage, actor_username, reason, gate_summary_json
            )
            VALUES (%s, %s, %s, %s, 'production', 'production', %s, %s, %s::jsonb)
            """,
            [
                prom_id,
                model_name,
                current_prod,
                target_ver,
                actor_username,
                f"ROLLBACK: {reason}",
                "{}",
            ],
        )
        record_admin_action(
            conn,
            actor_username=actor_username,
            actor_role="ml_admin",
            action_type="ml_rollback",
            target_resource=f"{model_name}:{target_ver}",
            details={"retired_version": current_prod, "reason": reason},
        )

    return {
        "promotion_id": prom_id,
        "model_name": model_name,
        "retired_version": current_prod,
        "restored_version": target_ver,
        "promoted_at": now.isoformat(),
    }


class ModelServingCache:
    """
    Thread-safe serving cache that validates replacement artifacts BEFORE
    swapping, preserving the working production model on failure.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cache: dict[str, dict[str, Any]] = {}

    def get_cached(self, model_name: str) -> dict[str, Any] | None:
        with self._lock:
            return self._cache.get(model_name)

    def load_production(
        self,
        conn: Any,
        model_name: str,
        *,
        expected_features: list[str] | None = None,
    ) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT version, artifact_path, artifact_sha256, feature_definition_version
            FROM ml.model_versions
            WHERE model_name = %s AND stage = 'production'
            """,
            [model_name],
        ).fetchone()
        if not row:
            raise ArtifactValidationError(f"No production version registered for '{model_name}'")

        version, path, sha, feat_ver = row
        # Validate and deserialize BEFORE touching self._cache
        bundle = validate_and_load_artifact(
            path,
            expected_sha256=sha,
            expected_features=expected_features,
        )
        entry = {
            "model_name": model_name,
            "version": version,
            "feature_definition_version": feat_ver,
            "artifact_path": path,
            "artifact_sha256": sha,
            "bundle": bundle,
        }
        with self._lock:
            self._cache[model_name] = entry
        return entry
