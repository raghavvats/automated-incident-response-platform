"""Evidence-backed incident brief: structured data plus a markdown rendering."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete

from irp.agent.context import ToolContext
from irp.models import Recommendation, Report

FEATURE_LABELS = {
    "temporal": "Temporal proximity",
    "stack_trace": "Stack-trace overlap",
    "service": "Service relevance",
    "diff": "Diff relevance",
    "behavioral": "Behavioral correlation",
}


def _fmt_val(v, unit: str = "") -> str:
    if v is None:
        return "n/a"
    if isinstance(v, list):
        return ", ".join(map(str, v)) or "none"
    if unit == "ratio" and isinstance(v, float):
        return f"{v:.1%}"
    return f"{v} {unit}".strip()


def _fmt_metric(metric: str, v) -> str:
    if not isinstance(v, (int, float)):
        return "n/a"
    return f"{v:.1%}" if metric.startswith("error") else f"{v * 1000:.0f}ms"


def build_timeline(ctx: ToolContext) -> list[dict]:
    items = []
    deps = ctx.results.get("get_recent_deployments")
    if deps:
        for d in deps.deployments:
            items.append({"ts": d.deployed_at.isoformat(), "kind": "deployment",
                          "text": f"Deployed {d.service} @ {d.sha[:8]}", "evidence_ids": deps.evidence_ids})
    onset = ctx.onset()
    items.append({"ts": onset["onset"].isoformat(), "kind": "onset",
                  "text": f"Anomaly onset (estimated: {onset['method']})",
                  "evidence_ids": [onset["evidence_id"]] if onset.get("evidence_id") else []})
    for a in ctx.incident.alerts:
        items.append({"ts": a.starts_at.isoformat(), "kind": "alert",
                      "text": f"{a.alertname} fired on {a.service} ({a.metric} {_fmt_metric(a.metric, a.value)})",
                      "evidence_ids": []})
    items.append({"ts": ctx.now.isoformat(), "kind": "investigation", "text": "Automated investigation started",
                  "evidence_ids": []})
    items.sort(key=lambda i: i["ts"])
    return items


def commit_explanation(commit) -> str:
    parts = [f"{FEATURE_LABELS[f.name]}: {f.explanation}" for f in commit.features if f.value]
    return "; ".join(parts) or "no supporting signals"


def build_remediation(ctx: ToolContext, hypotheses: list[dict], runbooks: list[dict]) -> list[dict]:
    recs = []
    top = hypotheses[0] if hypotheses else None
    # Only the best-matching runbook (or a dedicated rollback runbook) backs actions;
    # weaker matches are listed as references.
    top_runbook = runbooks[0]["runbook_id"] if runbooks else None
    rollback_refs = sorted(
        (r for r in runbooks if "rollback" in r["content"].lower()
         and (r["runbook_id"] == top_runbook or "rollback" in r["runbook_id"])),
        key=lambda r: "rollback" not in r["runbook_id"],
    )
    rollback_refs = [r["citation"] for r in rollback_refs][:2]
    if top and top.get("commit"):
        rank = ctx.results["rank_suspect_commits"].result
        commit = next(c for c in rank.ranked if c.sha == top["commit"])
        recs.append({
            "action": f"Roll back {', '.join(commit.services)} to the release before {commit.short_sha} "
                      f"(git revert {commit.short_sha}) and redeploy",
            "rationale": top["statement"],
            "citations": rollback_refs,
            "evidence_ids": top["evidence_ids"][:4],
        })
    for r in runbooks:
        if r["runbook_id"] == top_runbook and r["section"].lower().startswith(("remediation", "mitigation")):
            body = [ln.strip("-* ").strip() for ln in r["content"].split("\n\n", 1)[-1].splitlines()
                    if ln.strip().startswith(("-", "*", "1", "2", "3"))]
            if body:
                recs.append({
                    "action": body[0],
                    "rationale": f"From runbook '{r['runbook_title']}' ({r['section']})",
                    "citations": [r["citation"]],
                    "evidence_ids": [],
                })
    seen, out = set(), []
    for rec in recs:
        if rec["action"] not in seen:
            seen.add(rec["action"])
            out.append({**rec, "requires_approval": True})
    return out[:5]


def build_brief(ctx: ToolContext) -> dict:
    inc = ctx.incident
    rank = ctx.results.get("rank_suspect_commits")
    impact = ctx.results.get("estimate_user_impact")
    runbooks = ctx.results.get("retrieve_runbooks")
    narrative = ctx.results.get("narrative", {})
    hypotheses = ctx.hypotheses
    runbook_list = runbooks.results if runbooks else []

    suspects = []
    if rank:
        for c in rank.result.ranked[:3]:
            diff_key = f"diff:{c.sha}"
            suspects.append({
                "rank": c.rank, "sha": c.sha, "short_sha": c.short_sha, "title": c.title, "author": c.author,
                "deployed_at": c.deployed_at.isoformat() if c.deployed_at else None,
                "services": c.services, "score": c.score, "coverage": c.coverage,
                "features": [f.model_dump() for f in c.features],
                "missing_features": c.missing_features,
                "explanation": narrative.get("commit_explanations", {}).get(c.sha) or commit_explanation(c),
                "explanation_source": "llm" if narrative.get("commit_explanations", {}).get(c.sha) else "rules",
                "diff_excerpt": ctx.results[diff_key].diff[:1500] if diff_key in ctx.results else None,
            })

    telemetry = [
        {"evidence_id": e.id, "kind": e.kind, "source": e.source, "summary": e.summary}
        for e in ctx.evidence.values()
        if e.kind in ("metric", "exception", "traces", "behavior", "deployments", "topology")
    ]
    remediation = build_remediation(ctx, hypotheses, runbook_list)
    top = hypotheses[0] if hypotheses else None
    impact_summary = impact.summary if impact else "impact not estimated"
    default_summary = (
        f"{inc.severity.upper()} incident on {inc.service}: {inc.triggering_metric} is "
        f"{_fmt_metric(inc.triggering_metric, inc.current_value)} "
        f"(baseline {_fmt_metric(inc.triggering_metric, inc.baseline_value)}). "
        + (f"Leading hypothesis ({top['support']} support): {top['statement']}. " if top else "")
        + f"Impact so far: {impact_summary}. "
        + (f"Suggested next step (requires human approval): {remediation[0]['action']}." if remediation else "")
    )
    return {
        "incident_id": inc.id,
        "title": inc.title,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "severity": inc.severity,
        "primary_service": inc.service,
        "affected_services": inc.affected_services,
        "triggering_metric": inc.triggering_metric,
        "executive_summary": narrative.get("executive_summary") or default_summary,
        "executive_summary_source": "llm" if narrative.get("executive_summary") else "template",
        "impact": [m.model_dump() for m in impact.metrics] if impact else [],
        "impact_evidence_ids": impact.evidence_ids if impact else [],
        "timeline": build_timeline(ctx),
        "hypotheses": hypotheses,
        "ranking": {
            "verdict": rank.result.verdict if rank else None,
            "verdict_reason": rank.result.verdict_reason if rank else None,
            "note": rank.result.note if rank else None,
            "weights": rank.result.weights if rank else {},
            "evidence_ids": rank.evidence_ids if rank else [],
        },
        "suspect_commits": suspects,
        "telemetry": telemetry,
        "remediation": remediation,
        "runbooks": [{k: r[k] for k in ("citation", "runbook_title", "section", "similarity")} for r in runbook_list],
        "missing_information": ctx.gaps,
        "evidence": {e.id: e.summary for e in ctx.evidence.values()},
    }


def render_markdown(b: dict) -> str:
    L = [f"# Incident brief: {b['incident_id']}", "", f"**{b['title']}**", "",
         "## Executive summary", "", b["executive_summary"], "",
         "## Severity and affected services", "",
         f"- Severity: **{b['severity']}**",
         f"- Failing service: **{b['primary_service']}** (`{b['triggering_metric']}`)",
         f"- Affected services: {', '.join(b['affected_services'])}", "",
         "## Estimated impact", "", "| Metric | Value | Kind | Method |", "|---|---|---|---|"]
    for m in b["impact"]:
        L.append(f"| {m['name']} | {_fmt_val(m['value'], m['unit'])} | {m['kind']} | {m['method']} |")
    L += ["", "## Timeline (UTC)", ""]
    for t in b["timeline"]:
        refs = f" [{', '.join(t['evidence_ids'])}]" if t["evidence_ids"] else ""
        L.append(f"- `{t['ts'][11:19]}` **{t['kind']}**: {t['text']}{refs}")
    L += ["", "## Root-cause hypotheses (ranked)", ""]
    for h in b["hypotheses"]:
        refs = f" [{', '.join(h['evidence_ids'][:5])}]" if h["evidence_ids"] else ""
        L.append(f"{h['rank']}. **{h['statement']}** (support: {h['support']}, source: {h['source']}){refs}")
        if h.get("reasoning"):
            L.append(f"   - {h['reasoning']}")
    r = b["ranking"]
    L += ["", "## Suspected commits", "",
          f"Verdict: **{r['verdict']}**: {r['verdict_reason']}", "", f"_{r['note']}_", ""]
    for c in b["suspect_commits"]:
        L.append(f"### #{c['rank']} `{c['short_sha']}` {c['title']} (score {c['score']:.2f}, "
                 f"coverage {c['coverage']:.0%})")
        L.append(f"Author {c['author']}; deployed {c['deployed_at']} to {', '.join(c['services'])}")
        L += ["", "| Feature | Value | Weight | Contribution | Explanation |", "|---|---|---|---|---|"]
        for f in c["features"]:
            val = "missing" if f["value"] is None else f"{f['value']:.2f}"
            L.append(f"| {FEATURE_LABELS[f['name']]} | {val} | {f['weight']} | {f['contribution']:.3f} | "
                     f"{f['explanation']} |")
        L += ["", f"{c['explanation']} _(explanation source: {c['explanation_source']})_", ""]
        if c.get("diff_excerpt"):
            L += ["```diff", c["diff_excerpt"].rstrip(), "```", ""]
    L += ["## Supporting telemetry", ""]
    for t in b["telemetry"]:
        L.append(f"- [{t['evidence_id']}] ({t['source']}) {t['summary']}")
    L += ["", "## Recommended remediation (requires human approval; nothing has been executed)", ""]
    for i, rec in enumerate(b["remediation"], 1):
        cites = f" (see {', '.join(rec['citations'])})" if rec["citations"] else ""
        L.append(f"{i}. {rec['action']}{cites}")
        L.append(f"   - Rationale: {rec['rationale']}")
    L += ["", "## Relevant runbooks", ""]
    for rb in b["runbooks"]:
        L.append(f"- `{rb['citation']}`: {rb['runbook_title']} / {rb['section']} (similarity {rb['similarity']:.2f})")
    if b["missing_information"]:
        L += ["", "## Missing information", ""]
        L += [f"- {g}" for g in b["missing_information"]]
    return "\n".join(L) + "\n"


def save_brief(ctx: ToolContext, data: dict) -> tuple[int, str]:
    md = render_markdown(data)
    with ctx.backends.session_factory() as s:
        report = Report(incident_id=ctx.incident.id, kind="brief", markdown=md, data=data)
        s.add(report)
        s.execute(delete(Recommendation).where(Recommendation.incident_id == ctx.incident.id,
                                               Recommendation.status == "proposed"))
        for rec in data["remediation"]:
            s.add(Recommendation(incident_id=ctx.incident.id, action=rec["action"], rationale=rec["rationale"],
                                 citations=rec["citations"]))
        s.flush()
        return report.id, md
