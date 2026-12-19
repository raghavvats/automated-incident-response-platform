"""Investigation orchestration: LLM tool-calling loop or deterministic scripted policy.

Both modes use the same typed tools, record every step in a structured execution trace,
and attach evidence IDs to conclusions.
"""

from __future__ import annotations

import json
import logging
import time
import traceback
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel

from irp.agent.context import AlertSnapshot, Backends, EvidenceItem, IncidentSnapshot, ToolContext
from irp.agent.hypotheses import SUPPORT_ORDER, build_hypotheses
from irp.agent.llm import OpenAIChat
from irp.agent.tools import AGENT_TOOLS, REGISTRY
from irp.ingest.alertmanager import add_event
from irp.models import Evidence, Incident, Investigation, InvestigationStep

log = logging.getLogger("irp.investigator")

SYSTEM_PROMPT = """You are an incident investigation agent for a small e-commerce system
(gateway -> orders -> {inventory, payments, postgres}). You only have read-only tools.

Work iteratively:
1. Inspect metrics, error logs and traces of the failing service and its dependencies.
2. Check recent deployments and commits, then call rank_suspect_commits. Its scores are
   relative suspicion scores from a deterministic engine, NOT probabilities. Do not change them.
3. Inspect diffs of top suspects when useful, retrieve runbooks, and estimate user impact.
4. After each step, state what information is still missing.
5. Record each root-cause hypothesis with record_hypothesis, citing evidence IDs (E1, E2, ...)
   returned by tools. Consider non-code causes (database, downstream dependency, configuration)
   and the possibility that no recent change is responsible.
6. Call finish when the evidence is sufficient. Never execute or claim to execute remediation;
   recommendations require human approval.
"""

EXTRA_TOOLS = [
    {"type": "function", "function": {
        "name": "record_hypothesis",
        "description": "Record a root-cause hypothesis with supporting evidence IDs.",
        "parameters": {"type": "object", "properties": {
            "statement": {"type": "string"},
            "category": {"type": "string", "enum": ["code_change", "configuration_change", "database",
                                                    "downstream_dependency", "capacity", "unknown"]},
            "support": {"type": "string", "enum": ["strong", "moderate", "weak"]},
            "evidence_ids": {"type": "array", "items": {"type": "string"}},
            "missing_information": {"type": "string"},
        }, "required": ["statement", "category", "support", "evidence_ids"]}}},
    {"type": "function", "function": {
        "name": "finish",
        "description": "End the investigation when enough evidence has been gathered.",
        "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}}},
]
LLM_TOOL_NAMES = [t for t in AGENT_TOOLS if t not in ("generate_incident_brief", "publish_slack_notification")]


def snapshot(incident: Incident) -> IncidentSnapshot:
    def aware(dt):
        return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return IncidentSnapshot(
        id=incident.id, title=incident.title, service=incident.service, severity=incident.severity,
        triggering_metric=incident.triggering_metric, current_value=incident.current_value,
        baseline_value=incident.baseline_value, threshold=incident.threshold,
        started_at=aware(incident.started_at), resolved_at=aware(incident.resolved_at),
        affected_services=list(incident.affected_services or [incident.service]),
        alerts=[AlertSnapshot(alertname=a.alertname, service=a.service, metric=a.metric, severity=a.severity,
                              status=a.status, value=a.value, starts_at=aware(a.starts_at))
                for a in incident.alerts],
    )


def compact(out: BaseModel, limit: int = 6000) -> str:
    data = out.model_dump(mode="json")
    if "result" in data and "ranked" in data.get("result", {}):
        for c in data["result"]["ranked"]:
            c["features"] = {f["name"]: {"value": f["value"], "why": f["explanation"]} for f in c["features"]}
        data["result"]["ranked"] = data["result"]["ranked"][:5]
    for key in ("error_ratio_series", "p95_series", "samples"):
        if key in data:
            data[key] = data[key][-10:]
    text = json.dumps(data, default=str)
    return text if len(text) <= limit else text[:limit] + "...(truncated)"


class Recorder:
    def __init__(self, backends: Backends, investigation_id: int):
        self.backends = backends
        self.inv_id = investigation_id
        self.seq = 0

    def step(self, kind: str, summary: str, tool: str | None = None, args: dict | None = None,
             evidence_ids: list[str] | None = None, duration_ms: float = 0.0, tokens: int = 0) -> None:
        self.seq += 1
        with self.backends.session_factory() as s:
            s.add(InvestigationStep(investigation_id=self.inv_id, seq=self.seq, kind=kind, tool=tool,
                                    args=args or {}, summary=summary[:4000], evidence_ids=evidence_ids or [],
                                    duration_ms=round(duration_ms, 1), tokens=tokens))

    def evidence(self, item: EvidenceItem) -> None:
        with self.backends.session_factory() as s:
            s.add(Evidence(id=f"{self.inv_id}-{item.id}", investigation_id=self.inv_id, kind=item.kind,
                           source=item.source, summary=item.summary[:2000], data=_jsonable(item.data)))


def _jsonable(data):
    return json.loads(json.dumps(data, default=str))


def call_tool(ctx: ToolContext, rec: Recorder, name: str, args: dict | None = None) -> BaseModel | None:
    gaps_before = len(ctx.gaps)
    t0 = time.perf_counter()
    try:
        out = REGISTRY[name].run(ctx, args or {})
    except Exception as exc:  # noqa: BLE001 - a failing tool is recorded, not fatal
        rec.step("tool_error", f"{name} failed: {exc}", tool=name, args=args,
                 duration_ms=(time.perf_counter() - t0) * 1000)
        ctx.note_gap(f"{name} failed: {exc}")
        return None
    rec.step("tool_call", getattr(out, "summary", ""), tool=name, args=args,
             evidence_ids=list(getattr(out, "evidence_ids", [])), duration_ms=(time.perf_counter() - t0) * 1000)
    for gap in ctx.gaps[gaps_before:]:
        rec.step("gap", f"Missing information: {gap}")
    return out


# --- deterministic scripted policy -----------------------------------------------------

def scripted_investigation(ctx: ToolContext, rec: Recorder) -> None:
    inc = ctx.incident
    others = [s for s in inc.affected_services if s != inc.service][:2]
    rec.step("reasoning", f"Start with the failing service {inc.service} ({inc.triggering_metric}); "
                          f"also affected: {others or 'none'}")
    call_tool(ctx, rec, "get_service_metrics", {"service": inc.service})
    for svc in others:
        call_tool(ctx, rec, "get_service_metrics", {"service": svc})
    call_tool(ctx, rec, "search_logs", {"service": inc.service})
    for svc in others:
        call_tool(ctx, rec, "search_logs", {"service": svc})
    call_tool(ctx, rec, "retrieve_distributed_traces",
              {"service": inc.service, "errors_only": inc.failure_mode == "error"})
    deps = call_tool(ctx, rec, "get_service_dependencies", {"service": inc.service})
    if deps and inc.failure_mode == "latency":
        for callee in deps.downstream:
            if callee != "postgres":
                call_tool(ctx, rec, "retrieve_distributed_traces", {"service": callee})
    deployments = call_tool(ctx, rec, "get_recent_deployments", {"lookback_minutes": 30})
    if deployments and not deployments.deployments:
        rec.step("reasoning", "No recent deployments: a code change is unlikely; focus on infrastructure "
                              "and dependency signals")
    call_tool(ctx, rec, "get_commit_history", {"lookback_minutes": 60})
    rank = call_tool(ctx, rec, "rank_suspect_commits", {})
    if rank and rank.result.ranked:
        top = rank.result.ranked[0]
        rec.step("reasoning", f"Ranking verdict {rank.result.verdict}: {rank.result.verdict_reason}. "
                              f"Inspecting the diff of {top.short_sha}.", evidence_ids=rank.evidence_ids)
        call_tool(ctx, rec, "get_commit_diff", {"sha": top.sha})
        if len(rank.result.ranked) > 1 and rank.result.ranked[1].score >= top.score - 0.1:
            call_tool(ctx, rec, "get_commit_diff", {"sha": rank.result.ranked[1].sha})


def runbook_query(ctx: ToolContext) -> str:
    parts = [f"{ctx.incident.service} {ctx.incident.triggering_metric.replace('_', ' ')}"]
    if ctx.hypotheses:
        parts.append(ctx.hypotheses[0]["statement"])
        parts.append(ctx.hypotheses[0]["category"].replace("_", " "))
    for key, out in ctx.results.items():
        if key.startswith("logs:") and out.exceptions:
            sig = out.exceptions[0].signature
            parts.append(f"{sig.exc_type} {sig.message[:120]}")
            break
    for key, out in ctx.results.items():
        if key.startswith("traces:") and out.findings:
            parts.append(out.findings[0])
            break
    return ". ".join(parts)


# --- LLM-driven loop --------------------------------------------------------------------

def llm_investigation(ctx: ToolContext, rec: Recorder, llm: OpenAIChat, max_turns: int = 14) -> None:
    tools = [REGISTRY[n].schema() for n in LLM_TOOL_NAMES] + EXTRA_TOOLS
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Investigate this incident:\n" + ctx.incident.model_dump_json(indent=1)},
    ]
    for _ in range(max_turns):
        t0 = time.perf_counter()
        reply = llm.chat(messages, tools)
        messages.append(reply.raw_message)
        if reply.content:
            rec.step("llm", reply.content, duration_ms=(time.perf_counter() - t0) * 1000, tokens=reply.tokens)
        if not reply.tool_calls:
            break
        done = False
        for tc in reply.tool_calls:
            if tc.name == "record_hypothesis":
                h = {**tc.arguments, "source": "llm"}
                h["evidence_ids"] = [e for e in h.get("evidence_ids", []) if e in ctx.evidence]
                h.setdefault("reasoning", h.pop("missing_information", ""))
                ctx.hypotheses.append(h)
                rec.step("hypothesis", h["statement"], args=h, evidence_ids=h["evidence_ids"])
                result = json.dumps({"recorded": True, "valid_evidence_ids": h["evidence_ids"]})
            elif tc.name == "finish":
                rec.step("reasoning", "LLM finished: " + tc.arguments.get("summary", ""))
                result, done = json.dumps({"ok": True}), True
            elif tc.name in REGISTRY:
                out = call_tool(ctx, rec, tc.name, tc.arguments)
                result = compact(out) if out is not None else json.dumps({"error": "tool failed"})
            else:
                result = json.dumps({"error": f"unknown tool {tc.name}"})
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
        if done:
            break


def llm_narrative(ctx: ToolContext, llm: OpenAIChat, rec: Recorder) -> dict:
    rank = ctx.results.get("rank_suspect_commits")
    payload = {
        "incident": ctx.incident.model_dump(mode="json"),
        "hypotheses": ctx.hypotheses,
        "ranking_verdict": rank.result.verdict if rank else None,
        "top_commits": [
            {"sha": c.sha, "title": c.title, "score": c.score,
             "features": {f.name: [f.value, f.explanation] for f in c.features},
             "diff": ctx.results[f"diff:{c.sha}"].diff[:2500] if f"diff:{c.sha}" in ctx.results else None}
            for c in (rank.result.ranked[:3] if rank else [])
        ],
        "impact": ctx.results["estimate_user_impact"].summary if "estimate_user_impact" in ctx.results else None,
        "evidence": {e.id: e.summary for e in ctx.evidence.values()},
    }
    t0 = time.perf_counter()
    reply = llm.chat([
        {"role": "system", "content": (
            "Write for on-call engineers. Return JSON with keys executive_summary (<=120 words, cite evidence "
            "IDs in brackets, do not invent numbers, do not present scores as probabilities, state that "
            "remediation needs human approval) and commit_explanations (object mapping sha to a 1-3 sentence "
            "explanation of how the change could or could not cause the observed failure).")},
        {"role": "user", "content": json.dumps(payload, default=str)[:24000]},
    ], json_mode=True)
    rec.step("llm", "Generated narrative for brief", duration_ms=(time.perf_counter() - t0) * 1000,
             tokens=reply.tokens)
    try:
        data = json.loads(reply.content or "{}")
    except json.JSONDecodeError:
        return {}
    return {"executive_summary": data.get("executive_summary"),
            "commit_explanations": data.get("commit_explanations") or {}}


# --- entrypoint -------------------------------------------------------------------------

def run_investigation(incident_id: str, backends: Backends) -> int:
    settings = backends.settings
    use_llm = settings.use_openai and bool(settings.openai_api_key)
    with backends.session_factory() as s:
        incident = s.get(Incident, incident_id)
        snap = snapshot(incident)
        inv = Investigation(incident_id=incident_id, llm_mode="openai" if use_llm else "scripted",
                            model=settings.openai_model if use_llm else None)
        s.add(inv)
        if incident.status in ("open", "investigated"):
            incident.status = "investigating"
        add_event(s, incident, "investigation_started", f"automated investigation started ({inv.llm_mode})")
        s.flush()
        inv_id = inv.id
    rec = Recorder(backends, inv_id)
    ctx = ToolContext(incident=snap, backends=backends, investigation_id=inv_id, on_evidence=rec.evidence)
    ctx.now = min(ctx.now, snap.started_at + timedelta(seconds=settings.analysis_horizon_s))
    llm = OpenAIChat(settings.openai_api_key, settings.openai_model) if use_llm else None
    emb_tokens_before = getattr(backends.embedder, "tokens_used", 0)
    t0 = time.perf_counter()
    error = None
    try:
        if llm:
            llm_investigation(ctx, rec, llm)
        else:
            scripted_investigation(ctx, rec)
        if "rank_suspect_commits" not in ctx.results:
            rec.step("reasoning", "rank_suspect_commits not yet run; running it to complete the brief")
            call_tool(ctx, rec, "rank_suspect_commits", {})
        llm_hyps = list(ctx.hypotheses)
        rule_hyps = build_hypotheses(ctx)
        merged = rule_hyps + [h for h in llm_hyps if h["statement"] not in {r["statement"] for r in rule_hyps}]
        merged.sort(key=lambda h: SUPPORT_ORDER.get(h.get("support", "weak"), 2))
        for i, h in enumerate(merged):
            h["rank"] = i + 1
            h.setdefault("source", "rules")
            h.setdefault("reasoning", "")
            h.setdefault("evidence_ids", [])
        ctx.hypotheses = merged
        for h in rule_hyps:
            rec.step("hypothesis", f"[{h['support']}] {h['statement']}", args=h, evidence_ids=h["evidence_ids"])
        if "retrieve_runbooks" not in ctx.results or not llm:
            call_tool(ctx, rec, "retrieve_runbooks", {"query": runbook_query(ctx)})
        if "estimate_user_impact" not in ctx.results:
            call_tool(ctx, rec, "estimate_user_impact", {})
        if llm:
            ctx.results["narrative"] = llm_narrative(ctx, llm, rec)
        call_tool(ctx, rec, "generate_incident_brief", {})
        call_tool(ctx, rec, "publish_slack_notification", {})
        status = "completed"
    except Exception as exc:  # noqa: BLE001
        log.exception("investigation %s failed", inv_id)
        error = f"{exc}\n{traceback.format_exc()}"
        status = "failed"
    duration = time.perf_counter() - t0
    with backends.session_factory() as s:
        inv = s.get(Investigation, inv_id)
        inv.status = status
        inv.finished_at = datetime.now(timezone.utc)
        inv.duration_s = round(duration, 2)
        inv.error = error
        if llm:
            inv.prompt_tokens = llm.usage.prompt_tokens
            inv.completion_tokens = llm.usage.completion_tokens
            inv.cost_usd = round(llm.usage.cost_usd, 6)
        emb_tokens = getattr(backends.embedder, "tokens_used", 0) - emb_tokens_before
        rank = ctx.results.get("rank_suspect_commits")
        inv.result = _jsonable({
            "onset": ctx.onset()["onset"] if ctx._onset else None,
            "ranking": rank.result.model_dump(mode="json") if rank else None,
            "baseline_most_recent": rank.baseline_most_recent if rank else [],
            "hypotheses": ctx.hypotheses,
            "runbooks": [{k: r[k] for k in ("citation", "runbook_id", "section", "similarity")}
                         for r in (ctx.results["retrieve_runbooks"].results
                                   if "retrieve_runbooks" in ctx.results else [])],
            "impact": ctx.results["estimate_user_impact"].model_dump(mode="json")
            if "estimate_user_impact" in ctx.results else None,
            "gaps": ctx.gaps,
            "llm_calls": llm.usage.calls if llm else 0,
            "embedding_tokens": emb_tokens,
            "cost_priced": llm.usage.priced if llm else True,
        })
        incident = s.get(Incident, snap.id)
        if incident.status == "investigating":
            incident.status = "investigated"
        add_event(s, incident, "investigation_finished", f"investigation {status} in {duration:.1f}s")
    return inv_id
