"""Setup validation. The platform only operates when every required integration is verified."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import httpx

from irp.config import Settings
from irp.target import TargetProfile


def _check(name: str, required: bool, fn) -> dict:
    try:
        ok, detail = fn()
    except Exception as exc:  # noqa: BLE001 - any failure is reported, not raised
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    return {"name": name, "required": required, "ok": ok, "detail": detail}


def check_openai(s: Settings) -> tuple[bool, str]:
    if not s.openai_api_key:
        return False, "OPENAI_API_KEY is not set"
    from openai import OpenAI

    client = OpenAI(api_key=s.openai_api_key, timeout=15)
    client.models.retrieve(s.openai_model)
    client.models.retrieve(s.embedding_model)
    return True, f"key valid; chat model {s.openai_model}, embeddings {s.embedding_model}"


def check_slack(s: Settings) -> tuple[bool, str]:
    missing = [n for n, v in (("SLACK_BOT_TOKEN", s.slack_bot_token), ("SLACK_CHANNEL", s.slack_channel)) if not v]
    if missing:
        return False, f"{' and '.join(missing)} not set"
    from slack_sdk import WebClient
    from slack_sdk.errors import SlackApiError

    client = WebClient(token=s.slack_bot_token, timeout=15)
    auth = client.auth_test()
    try:
        info = client.conversations_info(channel=s.slack_channel)
        ch = info["channel"]
        if not ch.get("is_member", True):
            return False, f"bot {auth['user']} is not a member of #{ch.get('name')}; invite it to the channel"
        where = f"#{ch.get('name', s.slack_channel)}"
    except SlackApiError as exc:
        if exc.response.get("error") != "missing_scope":
            return False, f"channel {s.slack_channel}: {exc.response.get('error')}"
        where = f"{s.slack_channel} (membership not verifiable without channels:read scope)"
    return True, f"authenticated as {auth['user']} in {auth['team']}; posting to {where}"


def check_repo(s: Settings) -> tuple[bool, str]:
    if s.target_repo_path:
        from irp.gitrepo import LocalGitRepo

        repo = LocalGitRepo(Path(s.target_repo_path))
        if not repo.available():
            return False, f"{s.target_repo_path} is not a Git repository"
        head = repo._git("rev-parse", "--short", "HEAD").strip()
        return True, f"local clone at {s.target_repo_path} (HEAD {head})"
    if s.github_repo:
        headers = {"Authorization": f"Bearer {s.github_token}"} if s.github_token else {}
        resp = httpx.get(f"https://api.github.com/repos/{s.github_repo}", headers=headers, timeout=15)
        if resp.status_code != 200:
            return False, f"GitHub {s.github_repo}: HTTP {resp.status_code}"
        return True, f"GitHub {s.github_repo} (no git blame: stack-trace matching uses line proximity)"
    return False, "set TARGET_REPO_PATH (local clone) or GITHUB_REPO"


def check_profile(s: Settings) -> tuple[bool, str]:
    path = s.target_profile_path
    if path is None:
        return False, "TARGET_PROFILE is not set"
    if not path.exists():
        return False, f"profile {path} not found"
    p = TargetProfile.load(path)
    return True, f"{p.name}: {len(p.services)} services, {len(p.topology.edges)} call edges"


def _http_ok(url: str) -> tuple[bool, str]:
    resp = httpx.get(url, timeout=5)
    return resp.status_code < 400, f"{url} -> HTTP {resp.status_code}"


def check_setup(s: Settings) -> dict:
    checks = [
        _check("openai", True, lambda: check_openai(s)),
        _check("slack", True, lambda: check_slack(s)),
        _check("target_repository", True, lambda: check_repo(s)),
        _check("target_profile", True, lambda: check_profile(s)),
        _check("prometheus", False, lambda: _http_ok(s.prometheus_url.rstrip("/") + "/-/ready")),
        _check("loki", False, lambda: _http_ok(s.loki_url.rstrip("/") + "/ready")),
        _check("jaeger", False, lambda: _http_ok(s.jaeger_url.rstrip("/") + "/api/services")),
    ]
    return {
        "ready": all(c["ok"] for c in checks if c["required"]),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
    }
