from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "sqlite:///./var/irp.db"))
    prometheus_url: str = field(default_factory=lambda: _env("PROMETHEUS_URL", "http://localhost:9090"))
    loki_url: str = field(default_factory=lambda: _env("LOKI_URL", "http://localhost:3100"))
    jaeger_url: str = field(default_factory=lambda: _env("JAEGER_URL", "http://localhost:16686"))
    demo_repo_path: Path = field(default_factory=lambda: Path(_env("DEMO_REPO_PATH", "../var/demo-repo")))
    runbooks_path: Path = field(default_factory=lambda: Path(_env("RUNBOOKS_PATH", "../runbooks")))
    # Prefix of source paths inside service containers, mapped to the repo-relative path.
    stack_path_prefix: str = field(default_factory=lambda: _env("STACK_PATH_PREFIX", "/app/"))
    repo_path_prefix: str = field(default_factory=lambda: _env("REPO_PATH_PREFIX", "services/"))
    openai_api_key: str = field(default_factory=lambda: _env("OPENAI_API_KEY"))
    openai_model: str = field(default_factory=lambda: _env("OPENAI_MODEL", "gpt-4o-mini"))
    embedding_model: str = field(default_factory=lambda: _env("EMBEDDING_MODEL", "text-embedding-3-small"))
    llm_mode: str = field(default_factory=lambda: _env("LLM_MODE", "auto"))  # auto | openai | fake
    slack_bot_token: str = field(default_factory=lambda: _env("SLACK_BOT_TOKEN"))
    slack_channel: str = field(default_factory=lambda: _env("SLACK_CHANNEL"))
    github_token: str = field(default_factory=lambda: _env("GITHUB_TOKEN"))
    github_repo: str = field(default_factory=lambda: _env("GITHUB_REPO"))
    investigation_delay_s: float = field(default_factory=lambda: float(_env("INVESTIGATION_DELAY_S", "25")))
    # Telemetry after started_at + horizon is ignored, so re-running an old investigation
    # analyses the same window instead of whatever happened since.
    analysis_horizon_s: float = field(default_factory=lambda: float(_env("ANALYSIS_HORIZON_S", "300")))
    correlation_window_s: int = field(default_factory=lambda: int(_env("CORRELATION_WINDOW_S", "600")))
    ranking_config: Path = field(
        default_factory=lambda: Path(_env("RANKING_CONFIG", str(Path(__file__).parent / "ranking" / "ranking.yaml")))
    )
    topology_config: Path = field(
        default_factory=lambda: Path(_env("TOPOLOGY_CONFIG", str(Path(__file__).parent / "topology.yaml")))
    )

    @property
    def use_openai(self) -> bool:
        if self.llm_mode == "fake":
            return False
        if self.llm_mode == "openai":
            return True
        return bool(self.openai_api_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
