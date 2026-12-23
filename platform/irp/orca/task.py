"""Parse an ORCA Harbor task instruction into the inputs the platform needs.

The instruction follows ORCA's `instruction.md.template`: it states the current time, the time the
issue was reported, and the user-facing issue text. Only those fields are read. The task's expected
answer and any ground truth are never opened.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

CURRENT_RE = re.compile(r"current time is\s+(?P<t>.+?)\.\s", re.IGNORECASE)
REPORTED_RE = re.compile(r"reported at\s+(?P<t>.+?):\s*\n(?P<body>.*)", re.IGNORECASE | re.DOTALL)
ISSUE_END_MARKERS = ("\nNOTE:", "\n## ")

# Styled timestamps in the template are not fixed in the public copy, so several common layouts
# are accepted. Anything else fails loudly rather than guessing a clock.
_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M:%S %p",
    "%B %d %Y %H:%M:%S", "%B %d %Y %H:%M", "%B %d %Y %I:%M %p", "%B %d %Y %I:%M:%S %p",
    "%b %d %Y %H:%M:%S", "%b %d %Y %H:%M", "%b %d %Y %I:%M %p", "%b %d %Y %I:%M:%S %p",
    "%d %B %Y %H:%M:%S", "%d %B %Y %H:%M", "%d %b %Y %H:%M:%S", "%d %b %Y %H:%M",
)


@dataclass(frozen=True)
class TaskSpec:
    current_time: datetime  # the investigation clock (ORCA: "detection" or current time)
    reported_time: datetime  # when the issue was reported; not necessarily the incident start
    issue: str


def parse_time(raw: str) -> datetime:
    """Parse one timestamp from the instruction. Naive times are read as UTC."""
    text = raw.strip().rstrip(".").strip()
    dt: datetime | None = None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        cleaned = re.sub(r"\s*(UTC|GMT|Z)$", "", text).replace(" at ", " ").replace(",", " ")
        cleaned = " ".join(cleaned.split())
        for fmt in _TIME_FORMATS:
            try:
                dt = datetime.strptime(cleaned, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        raise ValueError(f"unrecognised timestamp in ORCA instruction: {raw!r}")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _issue_text(body: str) -> str:
    end = len(body)
    for marker in ISSUE_END_MARKERS:
        idx = body.find(marker)
        if idx != -1:
            end = min(end, idx)
    return body[:end].strip()


def parse_instruction(text: str) -> TaskSpec:
    current = CURRENT_RE.search(text)
    if current is None:
        raise ValueError("ORCA instruction has no 'The current time is ...' sentence")
    reported = REPORTED_RE.search(text)
    if reported is None:
        raise ValueError("ORCA instruction has no 'reported at ...:' line")
    issue = _issue_text(reported.group("body"))
    if not issue:
        raise ValueError("ORCA instruction has an empty issue description")
    return TaskSpec(
        current_time=parse_time(current.group("t")),
        reported_time=parse_time(reported.group("t")),
        issue=issue,
    )
