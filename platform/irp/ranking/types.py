from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class StackFrame(BaseModel):
    file: str  # repo-relative path, e.g. services/payments/app.py
    line: int
    function: str
    # Commit that last modified this line in the revision that was running (git blame).
    blamed_sha: str | None = None


class ExceptionSignature(BaseModel):
    service: str
    exc_type: str
    message: str
    frames: list[StackFrame] = Field(default_factory=list)  # outermost first, innermost last
    count: int = 1
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    evidence_id: str | None = None


class FileChangeIn(BaseModel):
    path: str
    added_lines: list[int] = Field(default_factory=list)
    removed_lines: list[int] = Field(default_factory=list)
    added_text: list[str] = Field(default_factory=list)
    removed_text: list[str] = Field(default_factory=list)
    functions: list[str] = Field(default_factory=list)


class BehaviorObservation(BaseModel):
    """Metric comparison for one service around one deployment."""

    service: str
    window_before_s: float
    window_after_s: float
    requests_before: float
    requests_after: float
    errors_before: float
    errors_after: float
    p95_before_s: float | None = None
    p95_after_s: float | None = None
    evidence_id: str | None = None


class CandidateCommit(BaseModel):
    sha: str
    title: str
    author: str
    authored_at: datetime
    deployed_at: datetime | None = None
    deployed_services: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    changes: list[FileChangeIn] = Field(default_factory=list)
    behavior: list[BehaviorObservation] = Field(default_factory=list)


class IncidentContext(BaseModel):
    service: str
    onset: datetime
    failure_mode: Literal["error", "latency"] = "error"
    affected_services: list[str] = Field(default_factory=list)
    endpoints: list[str] = Field(default_factory=list)
    exceptions: list[ExceptionSignature] = Field(default_factory=list)
    topology_edges: list[tuple[str, str]] = Field(default_factory=list)


class FeatureScore(BaseModel):
    name: str
    value: float | None  # None = evidence missing
    weight: float
    contribution: float = 0.0
    explanation: str = ""
    evidence: list[str] = Field(default_factory=list)


class RankedCommit(BaseModel):
    rank: int
    sha: str
    short_sha: str
    title: str
    author: str
    deployed_at: datetime | None
    services: list[str]
    score: float
    coverage: float
    features: list[FeatureScore]
    missing_features: list[str]


class RankingResult(BaseModel):
    method: str = "weighted-features-v1"
    onset: datetime
    incident_service: str
    verdict: Literal["code_change_suspected", "no_code_change_likely", "no_candidates"]
    verdict_reason: str
    ranked: list[RankedCommit]
    weights: dict[str, float]
    note: str = "Scores are relative suspicion scores for ordering candidates, not probabilities."
