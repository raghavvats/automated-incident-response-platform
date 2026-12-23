"""Rule-based root-cause hypotheses derived from gathered evidence.

Hypotheses carry a qualitative support level (strong / moderate / weak), never a probability.
"""

from __future__ import annotations

import re

from irp.agent.context import ToolContext

SUPPORT_ORDER = {"strong": 0, "moderate": 1, "weak": 2}
CONFIG_SUFFIXES = (".yaml", ".yml", ".json", ".toml", ".env", ".ini", ".cfg")
TIMEOUT_RE = re.compile(r"timed out|deadline exceeded|timeout", re.IGNORECASE)


def timeout_peer(message: str, own_service: str, services: list[str]) -> str | None:
    """The service a timeout message is about: the first known peer service it names."""
    if not TIMEOUT_RE.search(message):
        return None
    hits = []
    for svc in services:
        if svc == own_service:
            continue
        m = re.search(rf"(?<![\w-]){re.escape(svc)}(?![\w-])", message)
        if m:
            hits.append((m.start(), svc))
    return min(hits)[1] if hits else None


def build_hypotheses(ctx: ToolContext) -> list[dict]:
    hyps: list[dict] = []
    rank = ctx.results.get("rank_suspect_commits")
    verdict = rank.result.verdict if rank else None
    code_suspected = verdict == "code_change_suspected"

    if rank and rank.result.ranked:
        top = rank.result.ranked[0]
        feats = {f.name: f for f in top.features}
        ev = list(rank.evidence_ids) + [e for f in top.features for e in f.evidence]
        config_files = [p for p in _files(ctx, top.sha) if p.endswith(CONFIG_SUFFIXES)]
        if code_suspected:
            category = "configuration_change" if config_files else "code_change"
            what = "configuration change" if config_files else "code change"
            reasons = [f"{n}: {feats[n].explanation}" for n in ("behavioral", "stack_trace", "diff")
                       if feats[n].value]
            hyps.append({
                "statement": f"{what.capitalize()} {top.short_sha} '{top.title}' "
                             f"(deployed to {', '.join(top.services)}) introduced the failure",
                "category": category,
                "support": "strong" if top.score >= 0.65 else "moderate",
                "reasoning": "; ".join(reasons),
                "evidence_ids": list(dict.fromkeys(ev)),
                "commit": top.sha,
            })
            if len(rank.result.ranked) > 1:
                second = rank.result.ranked[1]
                if second.score >= 0.5 and top.score - second.score < 0.1:
                    hyps.append({
                        "statement": f"Commit {second.short_sha} '{second.title}' is a close alternative suspect",
                        "category": "code_change", "support": "weak",
                        "reasoning": f"score {second.score:.2f} vs {top.score:.2f}",
                        "evidence_ids": list(rank.evidence_ids), "commit": second.sha,
                    })
        else:
            hyps.append({
                "statement": "A recent deployment is unlikely to be the cause",
                "category": "no_code_change",
                "support": "moderate",
                "reasoning": rank.result.verdict_reason,
                "evidence_ids": list(rank.evidence_ids),
            })

    # trace / log driven, non-code hypotheses
    for key, out in ctx.results.items():
        if not key.startswith("traces:"):
            continue
        for finding in out.findings:
            if finding.startswith("database span"):
                hyps.append({
                    "statement": f"Database slowdown: database operations called by {out.service} are slow",
                    "category": "database",
                    "support": "moderate" if code_suspected else "strong",
                    "reasoning": finding,
                    "evidence_ids": list(out.evidence_ids),
                })
    downstream: dict[str, list[str]] = {}
    topo = ctx.results.get("topology") or ctx.backends.static_topology
    for key, out in ctx.results.items():
        if not key.startswith("logs:"):
            continue
        for exc in out.exceptions:
            peer = timeout_peer(exc.signature.message, exc.signature.service, topo.services)
            if peer:
                downstream.setdefault(peer, []).append(exc.evidence_id)
    for svc, ev in downstream.items():
        hyps.append({
            "statement": f"Downstream dependency '{svc}' is timing out, failing callers",
            "category": "downstream_dependency",
            "support": "moderate" if code_suspected else "strong",
            "reasoning": f"timeout exceptions calling {svc}",
            "evidence_ids": ev,
        })

    # generalized non-commit cause ranking (complements specific database/timeout signals)
    cause_rank = ctx.results.get("rank_root_causes")
    if cause_rank and not code_suspected:
        cr = cause_rank.result
        for item in cr.get("ranked", []):
            if item["service"] in cr.get("suspected_services", []):
                cat = item.get("category", "service_fault")
                mapped_cat = "configuration_change" if cat == "runtime_config_or_flag" else "downstream_dependency"
                hyps.append({
                    "statement": f"Service '{item['service']}' ({cat.replace('_', ' ')}) is a primary root cause",
                    "category": mapped_cat,
                    "support": "strong" if item["score"] >= 0.65 else "moderate",
                    "reasoning": "; ".join(f"{f['name']}: {f['explanation']}" for f in item["features"] if f["value"] is not None),
                    "evidence_ids": list(dict.fromkeys(list(cause_rank.evidence_ids) + list(item.get("evidence_ids") or []))),
                })

    if not hyps or all(h["category"] == "no_code_change" for h in hyps):
        hyps.append({
            "statement": "Root cause undetermined from available telemetry",
            "category": "unknown", "support": "weak",
            "reasoning": "no strong code, dependency or database signal; see missing information",
            "evidence_ids": [],
        })
    # de-duplicate by statement, order by support
    seen, out = set(), []
    for h in sorted(hyps, key=lambda h: SUPPORT_ORDER[h["support"]]):
        if h["statement"] not in seen:
            seen.add(h["statement"])
            out.append(h)
    for i, h in enumerate(out):
        h["rank"] = i + 1
        h.setdefault("source", "rules")
    return out


def _files(ctx: ToolContext, sha: str) -> list[str]:
    git = ctx.backends.git
    try:
        return git.commit(sha).files if git else []
    except RuntimeError:
        return []
