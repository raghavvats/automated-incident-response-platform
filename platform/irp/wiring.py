from __future__ import annotations

from pathlib import Path

from irp.agent.context import Backends
from irp.agent.llm import OpenAIChat
from irp.config import Settings
from irp.db import session_scope
from irp.gitrepo import GitHubRepo, LocalGitRepo
from irp.ranking.engine import load_config
from irp.runbooks.embedder import OpenAIEmbedder
from irp.target import TargetProfile
from irp.telemetry.clients import JaegerClient, LokiClient, PrometheusClient


def build_git(settings: Settings) -> LocalGitRepo | GitHubRepo:
    if settings.target_repo_path:
        return LocalGitRepo(Path(settings.target_repo_path))
    return GitHubRepo(settings.github_repo, settings.github_token)


def build_backends(settings: Settings) -> Backends:
    from slack_sdk import WebClient

    target = TargetProfile.load(settings.target_profile_path)
    return Backends(
        settings=settings,
        target=target,
        prom=PrometheusClient(settings.prometheus_url),
        loki=LokiClient(settings.loki_url),
        jaeger=JaegerClient(settings.jaeger_url),
        git=build_git(settings),
        ranking_cfg=load_config(settings.ranking_config, target.ranking_overrides()),
        embedder=OpenAIEmbedder(settings.openai_api_key, settings.embedding_model),
        chat_factory=lambda: OpenAIChat(settings.openai_api_key, settings.openai_model),
        slack=WebClient(token=settings.slack_bot_token),
        session_factory=session_scope,
    )
