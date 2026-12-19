from __future__ import annotations

from irp.agent.context import Backends
from irp.config import Settings
from irp.db import session_scope
from irp.gitrepo import GitHubRepo, LocalGitRepo
from irp.ranking.engine import load_config
from irp.runbooks.embedder import get_embedder
from irp.telemetry.clients import JaegerClient, LokiClient, PrometheusClient
from irp.topology import Topology


def build_backends(settings: Settings) -> Backends:
    if settings.github_repo:
        git = GitHubRepo(settings.github_repo, settings.github_token)
    else:
        git = LocalGitRepo(settings.demo_repo_path)
    return Backends(
        settings=settings,
        prom=PrometheusClient(settings.prometheus_url),
        loki=LokiClient(settings.loki_url),
        jaeger=JaegerClient(settings.jaeger_url),
        git=git,
        static_topology=Topology.from_yaml(settings.topology_config),
        ranking_cfg=load_config(settings.ranking_config),
        embedder=get_embedder(settings),
        session_factory=session_scope,
    )
