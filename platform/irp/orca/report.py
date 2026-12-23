"""Render the ORCA `/app/report.md` (Summary, Timeline, 5 Whys, Remediation) from platform evidence.

The platform decides what happened: onset, hypotheses, ranking and evidence come from the
investigation. The model only writes the report in ORCA's format, and is told to cite evidence IDs
and to omit any PromQL, Lucene query or trace ID that the evidence does not contain.
"""

from __future__ import annotations

import json
import re

REQUIRED_SECTIONS = ("Summary", "Timeline", "5 Whys", "Remediation")

RENDER_RULES = """You write an incident root-cause-analysis report for on-call engineers.
Output Markdown only, with exactly these level-2 headings in this order: "## Summary", "## Timeline",
"## 5 Whys", "## Remediation".

Rules:
- Use only facts present in the INPUT JSON. Cite evidence IDs in brackets such as [E1].
  Do not invent numbers, times, services, queries or trace IDs. If a PromQL, Lucene query or
  trace ID is not present in the evidence, leave it out.
- Summary: 2-3 sentences: what happened, when (UTC), the impact, and a one-phrase root cause.
  Describe what did happen. Do not describe the absence of errors.
- Timeline: one line per notable change, in UTC, as "HH:MM UTC - service(s) - what happened".
  Start with the earliest anomaly in the evidence. Only include things that went wrong.
- 5 Whys: start from the observable symptom. Each "Why N" must be grounded in the evidence.
  Stop at an actionable cause or when the evidence runs out, and say what telemetry is missing.
  Finish with "Root cause:" and "Unexplored branches:".
- Remediation: a Markdown table with columns Action | Targets | Type, where Type is one of
  "Root cause fix", "Propagation fix", "Detection fix". Note that changes need human approval.
- If the evidence does not support a root cause, say so plainly instead of guessing.
"""


def build_render_messages(context: dict) -> list[dict]:
    return [
        {"role": "system", "content": RENDER_RULES},
        {"role": "user", "content": "INPUT:\n" + json.dumps(context, default=str, indent=1)[:24000]},
    ]


def missing_sections(markdown: str) -> list[str]:
    headings = {m.group(1).strip() for m in re.finditer(r"^##\s+(.+?)\s*$", markdown, re.MULTILINE)}
    return [s for s in REQUIRED_SECTIONS if not any(h.startswith(s) for h in headings)]


def render_report(chat, context: dict) -> tuple[str, list[str]]:
    """Return (markdown, missing_sections). The caller decides whether missing sections are fatal."""
    reply = chat.chat(build_render_messages(context))
    markdown = (reply.content or "").strip()
    return markdown + "\n", missing_sections(markdown)
