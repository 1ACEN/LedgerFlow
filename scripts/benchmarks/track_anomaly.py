"""Record the existing synthetic anomaly comparison in local MLflow."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

import joblib

from scripts.ml.train_ops_anomaly import (
    generate_synthetic_incident_replay,
    run_controlled_dl_comparison,
)


def collect_comparison(output: Path, seed: int) -> tuple[dict, Path]:
    run_dir = output / f"seed-{seed}"
    run_dir.mkdir(exist_ok=True)
    result_path = run_dir / "comparison.json"
    if result_path.exists():
        provenance = output / "source-manifest.json"
        if not provenance.exists():
            raise RuntimeError("Cached comparison requires source-manifest.json")
        recorded = json.loads(provenance.read_text())["source_files"]
        for name in ["train_ops_anomaly.py", "ops_features.py", "evaluate.py"]:
            path = Path("scripts/ml") / name
            if recorded.get(str(path)) != hashlib.sha256(path.read_bytes()).hexdigest():
                raise RuntimeError(f"Cached comparison source changed: {path}")
        return json.loads(result_path.read_text()), run_dir
    result = run_controlled_dl_comparison(seed=seed)
    for key in ["lstm_artifact", "iso_artifact"]:
        joblib.dump(result.pop(key), run_dir / f"{key}.joblib")
    frame, incidents, _ = generate_synthetic_incident_replay(seed=seed)
    frame.write_parquet(run_dir / "synthetic-series.parquet")
    (run_dir / "incidents.json").write_text(json.dumps(incidents, default=str, indent=2))
    result_path.write_text(json.dumps(result, default=str, indent=2))
    print(f"Collected synthetic model comparison for seed {seed}", flush=True)
    return result, run_dir


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("artifacts/local-testing"))
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44])
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if args.collect_only:
        for seed in args.seeds:
            collect_comparison(output, seed)
        return
    import mlflow

    mlflow.set_tracking_uri("sqlite:///" + (output / "mlflow.db").as_posix())
    name = "LedgerFlow synthetic anomaly comparison"
    client = mlflow.tracking.MlflowClient()
    if client.get_experiment_by_name(name) is None:
        client.create_experiment(name, artifact_location=(output / "mlflow-artifacts").as_uri())
    experiment = mlflow.set_experiment(name)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    source_hash = hashlib.sha256()
    for name in ["train_ops_anomaly.py", "ops_features.py", "evaluate.py"]:
        source_hash.update((Path("scripts/ml") / name).read_bytes())
    all_results = []
    with mlflow.start_run(run_name="local-three-seed-comparison") as parent:
        mlflow.set_tags(
            {
                "git_revision": revision,
                "source_sha256": source_hash.hexdigest(),
                "provenance": "synthetic_incident_replay",
                "production_uplift_verified": "false",
            }
        )
        source_manifest = output / "source-manifest.json"
        if source_manifest.exists():
            mlflow.log_artifact(str(source_manifest))
        for source in Path("scripts/ml").glob("*.py"):
            mlflow.log_artifact(str(source), artifact_path="source/ml")
        mlflow.log_params(
            {
                "seeds": args.seeds,
                "sequence_length": 8,
                "bucket_minutes": 15,
                "incident_count_per_seed": 4,
                "device": "cpu",
            }
        )
        for seed in args.seeds:
            result, run_dir = collect_comparison(output, seed)
            for model_name, metrics in result["models"].items():
                with mlflow.start_run(run_name=f"{model_name}-seed-{seed}", nested=True):
                    mlflow.log_params({"seed": seed, "model_family": model_name})
                    mlflow.log_metrics(
                        {
                            k: float(v)
                            for k, v in metrics.items()
                            if isinstance(v, (int, float)) and not isinstance(v, bool)
                        }
                    )
                    mlflow.set_tags(
                        {
                            "precision_definition": "alert precision",
                            "delay_definition": "bucket timestamp proxy; excludes collection and scheduler delay",
                            "memory_definition": "tracemalloc Python allocations; excludes native tensor memory",
                        }
                    )
                    mlflow.log_artifact(str(run_dir / "comparison.json"))
            mlflow.log_artifacts(str(run_dir), artifact_path=f"seed-{seed}")
            all_results.append(result)
        k6_path = output / "k6-summary.json"
        if k6_path.exists():
            k6 = json.loads(k6_path.read_text())
            mlflow.log_metrics(
                {
                    "k6.http_requests": k6["metrics"]["http_reqs"]["values"]["count"],
                    "k6.http_failure_rate": k6["metrics"]["http_req_failed"]["values"]["rate"],
                    "k6.check_pass_rate": k6["metrics"]["checks"]["values"]["rate"],
                }
            )
            for endpoint in ["health", "ops", "executive", "live"]:
                metric = k6["metrics"][f"http_req_duration{{endpoint:{endpoint}}}"]["values"]
                mlflow.log_metric(f"k6.{endpoint}.p95_ms", metric["p(95)"])
            for name in ["k6-summary.json", "k6-manifest.json", "k6-console.log"]:
                mlflow.log_artifact(str(output / name), artifact_path="k6")
        manifest = {
            "run_id": parent.info.run_id,
            "experiment_id": experiment.experiment_id,
            "git_revision": revision,
            "source_sha256": source_hash.hexdigest(),
            "seeds": args.seeds,
            "results": all_results,
        }
        (output / "mlflow-results.json").write_text(json.dumps(manifest, indent=2, default=str))
        mlflow.log_artifact(str(output / "mlflow-results.json"))
        print(json.dumps({"run_id": parent.info.run_id, "tracking_uri": mlflow.get_tracking_uri()}))


if __name__ == "__main__":
    main()
