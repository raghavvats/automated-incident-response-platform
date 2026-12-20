from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "sqlite:///./irp.db"))
    prometheus_url: str = field(default_factory=lambda: _env("PROMETHEUS_URL", "http://localhost:9090"))
    loki_url: str = field(default_factory=lambda: _env("LOKI_URL", "http://localhost:3100"))
    jaeger_url: str = field(default_factory=lambda: _env("JAEGER_URL", "http://localhost:16686"))
    # Target repository: a local clone (preferred: enables git blame) or GitHub owner/name.
    target_repo_path: str = field(default_factory=lambda: _env("TARGET_REPO_PATH"))
    github_repo: str = field(default_factory=lambda: _env("GITHUB_REPO"))
    github_token: str = field(default_factory=lambda: _env("GITHUB_TOKEN"))
    # Profile file path, or a profile name resolved as <TARGETS_DIR>/<name>.yaml
    target_profile: str = field(default_factory=lambda: _env("TARGET_PROFILE"))
    targets_dir: Path = field(default_factory=lambda: Path(_env("TARGETS_DIR", "../targets")))
    runbooks_path: Path = field(default_factory=lambda: Path(_env("RUNBOOKS_PATH", "../runbooks")))
    openai_api_key: str = field(default_factory=lambda: _env("OPENAI_API_KEY"))
    openai_model: str = field(default_factory=lambda: _env("OPENAI_MODEL", "gpt-4o-mini"))
    embedding_model: str = field(default_factory=lambda: _env("EMBEDDING_MODEL", "text-embedding-3-small"))
    slack_bot_token: str = field(default_factory=lambda: _env("SLACK_BOT_TOKEN"))
    slack_channel: str = field(default_factory=lambda: _env("SLACK_CHANNEL"))
    dashboard_url: str = field(default_factory=lambda: _env("DASHBOARD_URL", "http://localhost:3000"))
    investigation_delay_s: float = field(default_factory=lambda: float(_env("INVESTIGATION_DELAY_S", "25")))
    # Telemetry after started_at + horizon is ignored, so re-running an old investigation
    # analyses the same window instead of whatever happened since.
    analysis_horizon_s: float = field(default_factory=lambda: float(_env("ANALYSIS_HORIZON_S", "300")))
    correlation_window_s: int = field(default_factory=lambda: int(_env("CORRELATION_WINDOW_S", "600")))
    ranking_config: Path = field(
        default_factory=lambda: Path(_env("RANKING_CONFIG", str(Path(__file__).parent / "ranking" / "ranking.yaml")))
    )

    @property
    def target_profile_path(self) -> Path | None:
        if not self.target_profile:
            return None
        if "/" in self.target_profile or self.target_profile.endswith((".yaml", ".yml")):
            return Path(self.target_profile)
        return self.targets_dir / f"{self.target_profile}.yaml"


@lru_cache
def get_settings() -> Settings:
    return Settings()
