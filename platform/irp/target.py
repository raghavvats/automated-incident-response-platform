"""Target system profile: how to map the monitored system's telemetry onto its source tree."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from irp.topology import Topology


@dataclass
class TargetProfile:
    name: str
    topology: Topology
    service_dir: str = "services"
    shared_prefixes: list[str] = field(default_factory=list)
    stack_path_prefix: str = ""
    repo_path_prefix: str = ""
    wrapper_exceptions: list[str] = field(default_factory=list)
    rule_for_s: int = 60
    edge_service: str | None = None
    datastores: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> TargetProfile:
        data = yaml.safe_load(Path(path).read_text()) or {}
        edges = [tuple(e) for e in (data.get("topology") or {}).get("edges", [])]
        if not edges:
            raise ValueError(f"{path}: topology.edges is empty")
        src = data.get("source") or {}
        return cls(
            name=data.get("name") or Path(path).stem,
            topology=Topology(edges=edges, source="static"),
            service_dir=src.get("service_dir", "services").strip("/"),
            shared_prefixes=list(src.get("shared_prefixes") or []),
            stack_path_prefix=src.get("stack_path_prefix", ""),
            repo_path_prefix=src.get("repo_path_prefix", ""),
            wrapper_exceptions=list((data.get("exceptions") or {}).get("wrapper_types") or []),
            rule_for_s=int((data.get("alerting") or {}).get("rule_for_s", 60)),
            edge_service=data.get("edge_service"),
            datastores=list(data.get("datastores") or []),
        )

    @property
    def services(self) -> list[str]:
        """Services with HTTP telemetry (topology nodes that are not datastores)."""
        return [s for s in self.topology.services if s not in self.datastores]

    def ranking_overrides(self) -> dict:
        return {
            "source": {"service_dir": self.service_dir, "shared_prefixes": self.shared_prefixes},
            "wrapper_exceptions": self.wrapper_exceptions,
        }
