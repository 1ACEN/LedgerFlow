"""Export the evaluated PyTorch LSTM into a verified CPU ONNX shadow bundle."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import joblib
import numpy as np
import onnxruntime as ort
import polars as pl
import torch

from scripts.ml.ops_features import OPS_FEATURE_COLUMNS, build_sliding_windows
from scripts.ml.train_ops_anomaly import _build_lstm_autoencoder_class


def main():
    root = Path("artifacts/production-testing/simtest_20261206_v1")
    output = Path("models/ops_lstm_shadow")
    output.mkdir(parents=True, exist_ok=True)
    artifact = joblib.load(root / "lstm_artifact.joblib")
    result = json.loads((root / "results.json").read_text())
    comparison = result["models"]["ops_comparison"]
    net = _build_lstm_autoencoder_class()(artifact["n_features"], artifact["hidden_dim"])
    net.load_state_dict({k: torch.from_numpy(v) for k, v in artifact["state_dict"].items()})
    net.eval()
    path = output / "model.onnx"
    sample = torch.zeros((1, artifact["seq_len"], artifact["n_features"]), dtype=torch.float32)
    torch.onnx.export(
        net,
        sample,
        str(path),
        input_names=["windows"],
        output_names=["reconstruction"],
        dynamic_axes={"windows": {0: "batch"}, "reconstruction": {0: "batch"}},
        opset_version=17,
        dynamo=False,
    )
    frame = pl.read_parquet(root / "hosted_ops_features.parquet")
    windows, _ = build_sliding_windows(frame, seq_len=artifact["seq_len"])
    norm = comparison["normalization_stats"]
    x = (
        (windows - np.asarray(norm["means"], dtype=np.float32))
        / np.asarray(norm["stds"], dtype=np.float32)
    ).astype(np.float32)
    session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    max_error = 0.0
    for start in range(0, len(x), 128):
        batch = x[start : start + 128]
        with torch.no_grad():
            expected = net(torch.from_numpy(batch)).numpy()
        actual = session.run(None, {"windows": batch})[0]
        np.testing.assert_allclose(actual, expected, rtol=1e-4, atol=1e-5)
        expected_scores = np.mean((expected[:, -1] - batch[:, -1]) ** 2, axis=1)
        actual_scores = np.mean((actual[:, -1] - batch[:, -1]) ** 2, axis=1)
        np.testing.assert_array_equal(
            expected_scores >= artifact["threshold"], actual_scores >= artifact["threshold"]
        )
        max_error = max(max_error, float(np.max(np.abs(actual - expected))))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    metadata = {
        "version": "lstm-shadow-" + sha[:12],
        "artifact_sha256": sha,
        "seq_len": artifact["seq_len"],
        "feature_columns": OPS_FEATURE_COLUMNS,
        "normalization": norm,
        "threshold": artifact["threshold"],
        "validation_provenance": "simulated",
        "batch": result["batch"],
        "mlflow_run_id": result["mlflow_run_id"],
        "benchmark": comparison["models"],
        "export_max_abs_error": max_error,
        "export_windows_verified": len(x),
        "supported_rails": ["stripe", "plaid"],
        "supported_stage": "authorize",
        "mode": "shadow",
    }
    (output / "manifest.json").write_text(json.dumps(metadata, indent=2))
    print(
        json.dumps(
            {"version": metadata["version"], "windows_verified": len(x), "max_abs_error": max_error}
        )
    )


if __name__ == "__main__":
    main()
