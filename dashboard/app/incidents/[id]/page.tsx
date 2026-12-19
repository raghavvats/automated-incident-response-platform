"use client";

import { use, useState } from "react";
import DependencyGraph from "@/components/DependencyGraph";
import Markdown from "@/components/Markdown";
import Sparkline from "@/components/Sparkline";
import SuspectCommits from "@/components/SuspectCommits";
import {
  fmtMs,
  fmtPct,
  fmtTime,
  type Incident,
  type Investigation,
  post,
  type Recommendation,
  type Report,
  usePoll,
} from "@/lib/api";

const TABS = ["Overview", "Suspect commits", "Agent investigation", "Logs & traces", "Brief", "Postmortem", "Actions"];

function Evidence({ ids, inv }: { ids: string[]; inv: Investigation | null }) {
  return (
    <>
      {ids.map((id) => (
        <span key={id} className="ev" title={inv?.evidence?.[id]?.summary ?? ""}>
          [{id}]{" "}
        </span>
      ))}
    </>
  );
}

function Overview({ incident, inv, brief }: { incident: Incident; inv: Investigation | null; brief: Report | undefined }) {
  const { data: deps } = usePoll<{ edges: [string, string][] }>("/services/dependencies", 60000);
  const { data: health } = usePoll<any[]>("/services/health", 10000);
  const hyps = inv?.result?.hypotheses ?? [];
  const impact: any[] = brief?.data?.impact ?? [];
  const timeline: any[] = brief?.data?.timeline ?? [];
  const events = (incident.events ?? []).map((e) => ({ ts: e.ts, kind: e.kind, text: e.message }));
  const merged = [...timeline.filter((t) => t.kind !== "alert"), ...events].sort((a, b) => a.ts.localeCompare(b.ts));
  const metricEv = Object.values(inv?.evidence ?? {}).find((e) => e.kind === "metric" && e.data?.error_ratio_series);
  const onset = inv?.result?.ranking?.onset;
  const markers = [
    ...(onset ? [{ t: new Date(onset).getTime() / 1000, label: "onset", color: "#ff6b6b" }] : []),
    ...timeline.filter((t) => t.kind === "deployment").map((t) => ({ t: new Date(t.ts).getTime() / 1000, label: t.text })),
  ];
  return (
    <div className="grid cols-2">
      <div className="panel">
        <h2>Root-cause hypotheses</h2>
        {hyps.length === 0 && <div className="muted">Investigation pending.</div>}
        <ol style={{ paddingLeft: 18 }}>
          {hyps.map((h) => (
            <li key={h.rank} style={{ marginBottom: 8 }}>
              <b>{h.statement}</b>{" "}
              <span className={`badge ${h.support === "strong" ? "bad" : h.support === "moderate" ? "warning" : ""}`}>
                {h.support} support
              </span>{" "}
              <span className="muted small">({h.category}, {h.source})</span>
              <div className="small muted">{h.reasoning} <Evidence ids={h.evidence_ids} inv={inv} /></div>
            </li>
          ))}
        </ol>
        {(inv?.result?.gaps?.length ?? 0) > 0 && (
          <>
            <h3>Missing information</h3>
            <ul className="small">{inv!.result.gaps!.map((g) => <li key={g}>{g}</li>)}</ul>
          </>
        )}
      </div>
      <div className="panel">
        <h2>Impact</h2>
        <table>
          <thead><tr><th>Metric</th><th>Value</th><th>Kind</th></tr></thead>
          <tbody>
            {impact.map((m) => (
              <tr key={m.name}>
                <td title={m.method}>{m.name}</td>
                <td>
                  {Array.isArray(m.value)
                    ? m.value.join(", ")
                    : m.unit === "ratio"
                      ? fmtPct(m.value)
                      : `${m.value ?? "n/a"} ${m.unit ?? ""}`}
                </td>
                <td><span className={`badge ${m.kind === "measured" ? "ok" : "warning"}`}>{m.kind}</span></td>
              </tr>
            ))}
          </tbody>
        </table>
        {metricEv && (
          <>
            <h3>{metricEv.data.service} error ratio (onset and deployments marked)</h3>
            <Sparkline points={metricEv.data.error_ratio_series} width={520} height={70} color="#ff6b6b" markers={markers} />
            <h3>{metricEv.data.service} p95 latency</h3>
            <Sparkline points={metricEv.data.p95_series} width={520} height={70} color="#f5b84b" markers={markers} />
          </>
        )}
      </div>
      <div className="panel">
        <h2>Incident timeline</h2>
        <ul className="timeline">
          {merged.map((t, i) => (
            <li key={i}>
              <span className="small">{fmtTime(t.ts)}</span>
              <span className="kind">{t.kind}</span>
              <span className="small">{t.text}</span>
            </li>
          ))}
        </ul>
      </div>
      <div className="panel">
        <h2>Alerts and dependencies</h2>
        <table>
          <thead><tr><th>Alert</th><th>Service</th><th>Status</th><th>Value</th><th>Started</th><th>Seen</th></tr></thead>
          <tbody>
            {(incident.alerts ?? []).map((a, i) => (
              <tr key={i}>
                <td>{a.alertname}</td><td>{a.service}</td>
                <td><span className={`badge ${a.status === "firing" ? "bad" : "ok"}`}>{a.status}</span></td>
                <td>{a.value?.toPrecision(3)}</td><td className="small">{fmtTime(a.starts_at)}</td><td>{a.received_count}x</td>
              </tr>
            ))}
          </tbody>
        </table>
        {deps && <DependencyGraph edges={deps.edges} health={health ?? []} highlight={[incident.service]} height={260} />}
      </div>
    </div>
  );
}

function AgentTimeline({ inv }: { inv: Investigation | null }) {
  if (!inv) return <div className="panel muted">No investigation yet.</div>;
  return (
    <div className="panel">
      <h2>
        Investigation #{inv.id} <span className={`badge ${inv.status}`}>{inv.status}</span>
      </h2>
      <div className="kv small">
        <span className="muted">mode</span><span>{inv.llm_mode}{inv.model ? ` (${inv.model})` : ""}</span>
        <span className="muted">duration</span><span>{inv.duration_s ?? "running"} s</span>
        <span className="muted">LLM tokens</span>
        <span>{inv.prompt_tokens + inv.completion_tokens} (cost ${inv.cost_usd.toFixed(4)})</span>
      </div>
      {inv.error && <pre style={{ color: "var(--bad)" }}>{inv.error}</pre>}
      <table style={{ marginTop: 10 }}>
        <thead><tr><th>#</th><th>Kind</th><th>Tool</th><th>Summary</th><th>Evidence</th><th>ms</th></tr></thead>
        <tbody>
          {inv.steps.map((s) => (
            <tr key={s.seq}>
              <td>{s.seq}</td>
              <td><span className="badge">{s.kind}</span></td>
              <td className="small">
                {s.tool}
                {s.tool && Object.keys(s.args).length > 0 && (
                  <div className="muted" style={{ fontSize: 11 }}>{JSON.stringify(s.args).slice(0, 120)}</div>
                )}
              </td>
              <td className="small">{s.summary}</td>
              <td><Evidence ids={s.evidence_ids} inv={inv} /></td>
              <td className="small muted">{Math.round(s.duration_ms)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function LogsTraces({ incident, inv }: { incident: Incident; inv: Investigation | null }) {
  const [svc, setSvc] = useState(incident.service);
  const { data: logs } = usePoll<any[]>(`/incidents/${incident.id}/logs?service=${svc}&level=error&limit=50`, 15000);
  const exceptions = Object.entries(inv?.evidence ?? {}).filter(([, e]) => e.kind === "exception");
  const traces = Object.entries(inv?.evidence ?? {}).filter(([, e]) => e.kind === "traces");
  return (
    <div className="grid">
      <div className="panel">
        <h2>Exception signatures</h2>
        {exceptions.length === 0 && <div className="muted">No exceptions with stack traces were found.</div>}
        {exceptions.map(([id, e]) => (
          <div key={id} style={{ marginBottom: 10 }}>
            <span className="ev">[{id}]</span> {e.summary}
            <div className="muted small">
              first {fmtTime(e.data.first_seen)} · last {fmtTime(e.data.last_seen)} · sample traces:{" "}
              {(e.data.trace_ids ?? []).slice(0, 3).map((t: string) => (
                <a key={t} href={`http://localhost:16686/trace/${t}`} target="_blank" rel="noreferrer" style={{ marginRight: 6 }}>
                  {t.slice(0, 10)}
                </a>
              ))}
            </div>
            <pre>{e.data.stacktrace_excerpt}</pre>
          </div>
        ))}
      </div>
      <div className="panel">
        <h2>Trace analysis</h2>
        {traces.map(([id, e]) => (
          <div key={id} style={{ marginBottom: 12 }}>
            <span className="ev">[{id}]</span> {e.summary}
            <table>
              <thead><tr><th>Service</th><th>Operation</th><th>Spans</th><th>Errors</th><th>p50 ms</th><th>p95 ms</th></tr></thead>
              <tbody>
                {(e.data.operations ?? []).slice(0, 10).map((o: any, i: number) => (
                  <tr key={i}>
                    <td>{o.service}</td><td className="small">{o.operation}</td><td>{o.count}</td>
                    <td>{o.errors}</td><td>{o.p50_ms}</td><td>{o.p95_ms}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <div className="small muted">
              Slowest:{" "}
              {(e.data.slowest ?? []).map((s: any) => (
                <a key={s.trace_id} href={`http://localhost:16686/trace/${s.trace_id}`} target="_blank" rel="noreferrer" style={{ marginRight: 8 }}>
                  {s.root} {s.duration_ms}ms
                </a>
              ))}
            </div>
          </div>
        ))}
      </div>
      <div className="panel">
        <h2>Recent error logs</h2>
        <div className="tabs">
          {Array.from(new Set([incident.service, ...incident.affected_services])).map((s) => (
            <button key={s} className={s === svc ? "active" : ""} onClick={() => setSvc(s)}>{s}</button>
          ))}
        </div>
        <table>
          <thead><tr><th>Time</th><th>Message</th><th>Request</th><th>User</th><th>Trace</th></tr></thead>
          <tbody>
            {(logs ?? []).map((l, i) => (
              <tr key={i}>
                <td className="small">{l.ts?.slice(11, 23)}</td>
                <td className="small">{l.msg}</td>
                <td className="small"><code>{l.request_id}</code></td>
                <td className="small">{l.user_id}</td>
                <td className="small">
                  {l.trace_id && (
                    <a href={`http://localhost:16686/trace/${l.trace_id}`} target="_blank" rel="noreferrer">{l.trace_id.slice(0, 10)}</a>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Actions({ incident, reload }: { incident: Incident; reload: () => void }) {
  const { data: recs, reload: reloadRecs } = usePoll<Recommendation[]>(`/incidents/${incident.id}/recommendations`, 10000);
  const [who, setWho] = useState("on-call engineer");
  const [cause, setCause] = useState("");
  const [sha, setSha] = useState("");
  const [msg, setMsg] = useState("");
  const decide = async (id: number, decision: string) => {
    await post(`/recommendations/${id}/decision`, { decision, by: who });
    reloadRecs();
  };
  const resolve = async () => {
    const res = await post(`/incidents/${incident.id}/resolve`, {
      root_cause: cause || null,
      commit_sha: sha || null,
      resolved_by: who,
    });
    setMsg(`Postmortem #${res.postmortem_id} generated`);
    reload();
  };
  return (
    <div className="grid cols-2">
      <div className="panel">
        <h2>Recommended remediation</h2>
        <div className="muted small" style={{ marginBottom: 8 }}>
          Approval records a human decision only. The platform is read-only and never executes remediation.
        </div>
        <label className="small muted">Your name</label>
        <input value={who} onChange={(e) => setWho(e.target.value)} style={{ marginBottom: 10 }} />
        {(recs ?? []).map((r) => (
          <div key={r.id} className="panel" style={{ background: "var(--panel-2)", marginBottom: 8 }}>
            <div>{r.action}</div>
            <div className="muted small">{r.rationale} {r.citations.map((c) => <code key={c} style={{ marginRight: 6 }}>{c}</code>)}</div>
            <div style={{ marginTop: 6, display: "flex", gap: 6, alignItems: "center" }}>
              <span className={`badge ${r.status}`}>{r.status}</span>
              {r.status === "proposed" && (
                <>
                  <button onClick={() => decide(r.id, "approved")}>Approve</button>
                  <button onClick={() => decide(r.id, "rejected")}>Reject</button>
                </>
              )}
              {r.decided_by && <span className="muted small">by {r.decided_by}</span>}
            </div>
          </div>
        ))}
      </div>
      <div className="panel">
        <h2>Resolve and confirm root cause</h2>
        <label className="small muted">Confirmed root cause</label>
        <textarea rows={3} value={cause} onChange={(e) => setCause(e.target.value)} />
        <label className="small muted">Responsible commit SHA (optional)</label>
        <input value={sha} onChange={(e) => setSha(e.target.value)} />
        <div style={{ marginTop: 10 }}>
          <button className="primary" onClick={resolve}>
            {incident.status === "resolved" ? "Update root cause and regenerate postmortem" : "Resolve incident"}
          </button>{" "}
          <span className="small">{msg}</span>
        </div>
      </div>
    </div>
  );
}

export default function IncidentPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const [tab, setTab] = useState(TABS[0]);
  const { data: incident, error, reload } = usePoll<Incident>(`/incidents/${id}`, 5000);
  const { data: inv } = usePoll<Investigation>(`/incidents/${id}/investigation`, 4000);
  const { data: reports } = usePoll<Report[]>(`/incidents/${id}/reports`, 8000);
  if (!incident && error === "404")
    return <div className="muted">Incident {id} not found (it may have been cleared by a demo reset). <a href="/">Back to incidents</a></div>;
  if (!incident) return <div className="muted">{error ? `Platform API error: ${error}` : "Loading..."}</div>;
  const brief = reports?.find((r) => r.kind === "brief");
  const postmortem = reports?.find((r) => r.kind === "postmortem");
  const ranking = inv?.result?.ranking;
  const fmtMetric = (v: number | null | undefined) =>
    incident.triggering_metric.startsWith("error") ? fmtPct(v) : fmtMs(v);
  return (
    <div className="grid">
      <div className="panel">
        <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
          <h2 style={{ margin: 0 }}>{incident.id}</h2>
          <span className={`badge ${incident.status}`}>{incident.status}</span>
          <span className={`badge ${incident.severity}`}>{incident.severity}</span>
          <span className="muted">{incident.title}</span>
        </div>
        <div className="small muted" style={{ marginTop: 4 }}>
          failing service <b>{incident.service}</b> · {incident.triggering_metric} {fmtMetric(incident.current_value)} (baseline{" "}
          {fmtMetric(incident.baseline_value)}) · affected {incident.affected_services.join(", ")} · started{" "}
          {new Date(incident.started_at).toLocaleString()}
        </div>
      </div>
      <div className="tabs">
        {TABS.map((t) => (
          <button key={t} className={t === tab ? "active" : ""} onClick={() => setTab(t)}>{t}</button>
        ))}
      </div>
      {tab === "Overview" && <Overview incident={incident} inv={inv} brief={brief} />}
      {tab === "Suspect commits" && (
        <div className="panel">
          {ranking ? (
            <SuspectCommits ranked={ranking.ranked} verdict={ranking.verdict} reason={ranking.verdict_reason}
                            baseline={inv?.result?.baseline_most_recent} />
          ) : <div className="muted">Ranking not available yet.</div>}
        </div>
      )}
      {tab === "Agent investigation" && <AgentTimeline inv={inv} />}
      {tab === "Logs & traces" && <LogsTraces incident={incident} inv={inv} />}
      {tab === "Brief" && (
        <div className="panel">
          {brief ? (
            <>
              <div className="small muted">
                Delivery: {brief.delivery?.mode ?? "none"} · <a href={`/api/platform/reports/${brief.id}.md`}>raw markdown</a>
              </div>
              <Markdown text={brief.markdown} />
              {brief.delivery?.mode === "preview" && (
                <>
                  <h3>Slack preview payload</h3>
                  <pre>{JSON.stringify(brief.delivery.payload, null, 2)}</pre>
                </>
              )}
            </>
          ) : <div className="muted">Brief not generated yet.</div>}
        </div>
      )}
      {tab === "Postmortem" && (
        <div className="panel">
          {postmortem ? <Markdown text={postmortem.markdown} /> : (
            <div className="muted">A postmortem is generated when the incident is resolved (automatically when all alerts resolve, or from the Actions tab).</div>
          )}
        </div>
      )}
      {tab === "Actions" && <Actions incident={incident} reload={reload} />}
    </div>
  );
}
