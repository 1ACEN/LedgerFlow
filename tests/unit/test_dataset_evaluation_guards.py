"""Prevent evaluating the wrong database or creating evaluation DBs remotely."""

import pytest

from scripts.benchmarks.evaluate_dataset import local_admin_params, required_database_url


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_source_never_falls_back_to_local(monkeypatch, value):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/local")
    monkeypatch.delenv("TEST_SOURCE", raising=False)
    if value is not None:
        monkeypatch.setenv("TEST_SOURCE", value)
    with pytest.raises(ValueError, match="missing or empty"):
        required_database_url("TEST_SOURCE")


def test_explicit_source_is_used(monkeypatch):
    monkeypatch.setenv("TEST_SOURCE", "postgres://example.org/source")
    assert required_database_url("TEST_SOURCE") == "postgresql://example.org/source"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://example.org/production",
        "host=localhost hostaddr=203.0.113.1 dbname=production",
    ],
)
def test_remote_evaluation_admin_is_rejected(url):
    with pytest.raises(ValueError):
        local_admin_params(url)


def test_local_evaluation_admin_is_allowed():
    assert local_admin_params("postgresql://localhost/local")["host"] == "localhost"
