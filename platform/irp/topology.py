"""Service dependency graph helpers."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class Topology:
    edges: list[tuple[str, str]] = field(default_factory=list)  # (caller, callee)
    source: str = "static"
    call_counts: dict[tuple[str, str], int] = field(default_factory=dict)

    @classmethod
    def from_yaml(cls, path: Path) -> Topology:
        data = yaml.safe_load(Path(path).read_text())
        return cls(edges=[tuple(e) for e in data.get("edges", [])], source="static")

    @property
    def services(self) -> list[str]:
        return sorted({s for e in self.edges for s in e})

    def callees(self, svc: str) -> list[str]:
        return sorted({b for a, b in self.edges if a == svc})

    def callers(self, svc: str) -> list[str]:
        return sorted({a for a, b in self.edges if b == svc})

    def distance(self, a: str, b: str) -> int | None:
        """Undirected hop distance between two services."""
        if a == b:
            return 0
        adj: dict[str, set[str]] = {}
        for x, y in self.edges:
            adj.setdefault(x, set()).add(y)
            adj.setdefault(y, set()).add(x)
        seen = {a}
        dq = deque([(a, 0)])
        while dq:
            node, d = dq.popleft()
            for nxt in adj.get(node, ()):
                if nxt == b:
                    return d + 1
                if nxt not in seen:
                    seen.add(nxt)
                    dq.append((nxt, d + 1))
        return None

    def depth(self, svc: str) -> int:
        """Longest caller chain above a service (gateway=0); deeper means further downstream."""
        best = 0
        stack = [(svc, 0, {svc})]
        while stack:
            node, d, seen = stack.pop()
            best = max(best, d)
            for caller in self.callers(node):
                if caller not in seen:
                    stack.append((caller, d + 1, seen | {caller}))
        return best

    def merge(self, other: Topology) -> Topology:
        edges = list(dict.fromkeys([*self.edges, *other.edges]))
        counts = {**other.call_counts, **self.call_counts}
        return Topology(edges=edges, source=f"{self.source}+{other.source}", call_counts=counts)
