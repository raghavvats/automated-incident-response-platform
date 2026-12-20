"""The API refuses to operate until OpenAI, Slack and the target repository are configured."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from irp.config import Settings, get_settings
from irp.setup import check_profile, check_repo, check_setup

UNSET = ("OPENAI_API_KEY", "SLACK_BOT_TOKEN", "SLACK_CHANNEL", "TARGET_REPO_PATH", "GITHUB_REPO", "TARGET_PROFILE")


@pytest.fixture
def unconfigured(monkeypatch, tmp_path):
    for name in UNSET:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'irp.db'}")
    for name in ("PROMETHEUS_URL", "LOKI_URL", "JAEGER_URL"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_unconfigured_platform_reports_every_missing_integration(unconfigured):
    status = check_setup(Settings())
    assert status["ready"] is False
    checks = {c["name"]: c for c in status["checks"]}
    assert "OPENAI_API_KEY" in checks["openai"]["detail"]
    assert "SLACK_BOT_TOKEN and SLACK_CHANNEL" in checks["slack"]["detail"]
    assert "TARGET_REPO_PATH" in checks["target_repository"]["detail"]
    assert "TARGET_PROFILE" in checks["target_profile"]["detail"]
    assert all(c["required"] is False for n, c in checks.items() if n in ("prometheus", "loki", "jaeger"))


def test_api_is_gated_until_setup_is_ready(unconfigured):
    from irp.main import app, state

    state.clear()
    with TestClient(app) as client:
        assert client.get("/api/setup").json()["ready"] is False
        for method, path in (("get", "/api/incidents"), ("post", "/api/deployments"),
                             ("post", "/api/alerts/alertmanager"), ("get", "/api/services/health")):
            resp = getattr(client, method)(path)
            assert resp.status_code == 503, path
            assert "not set up" in resp.json()["detail"]
        assert client.get("/healthz").json() == {"status": "ok", "ready": False}
    state.clear()


def test_repo_and_profile_checks(go_repo, tmp_path):
    s = Settings()
    s.target_repo_path, s.github_repo = str(go_repo), ""
    ok, detail = check_repo(s)
    assert ok and "HEAD" in detail
    s.target_repo_path = str(tmp_path)
    assert check_repo(s)[0] is False

    s.target_profile = "distributed-order-fulfillment"
    s.targets_dir = Path(__file__).resolve().parents[2] / "targets"
    ok, detail = check_profile(s)
    assert ok and "distributed-order-fulfillment" in detail
    s.target_profile = "nope"
    assert check_profile(s) == (False, f"profile {s.targets_dir / 'nope.yaml'} not found")
