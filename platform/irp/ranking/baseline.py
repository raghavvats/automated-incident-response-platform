"""Naive baseline: blame the most recent deployment before anomaly onset."""

from __future__ import annotations

from datetime import datetime, timedelta

from irp.ranking.types import CandidateCommit


def most_recent_deployment(
    candidates: list[CandidateCommit], onset: datetime, grace_s: float = 15
) -> list[str]:
    """Return candidate SHAs ordered by deployment recency (deployed before onset first)."""
    cutoff = onset + timedelta(seconds=grace_s)
    before = [c for c in candidates if c.deployed_at and c.deployed_at <= cutoff]
    before.sort(key=lambda c: c.deployed_at, reverse=True)
    rest = [c for c in candidates if c not in before]
    return [c.sha for c in before + rest]
