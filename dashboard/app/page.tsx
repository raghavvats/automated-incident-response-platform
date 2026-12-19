"use client";

import Link from "next/link";
import { fmtMs, fmtPct, type Incident, usePoll } from "@/lib/api";

type Health = { service: string; rps: number | null; error_ratio: number | null; p95_s: number | null; version: string | null };

function IncidentTable({ rows }: { rows: Incident[] }) {
  if (rows.length === 0) return <div className="muted">None.</div>;
  return (
    <table>
      <thead>
        <tr>
          <th>Incident</th>
          <th>Status</th>
          <th>Severity</th>
          <th>Service</th>
          <th>Metric</th>
          <th>Started</th>
          <th>Alerts</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((i) => (
          <tr key={i.id}>
            <td>
              <Link href={`/incidents/${i.id}`}>{i.id}</Link>
              <div className="muted small">{i.title}</div>
            </td>
            <td><span className={`badge ${i.status}`}>{i.status}</span></td>
            <td><span className={`badge ${i.severity}`}>{i.severity}</span></td>
            <td>{i.service}</td>
            <td className="small">{i.triggering_metric}</td>
            <td className="small">{new Date(i.started_at).toLocaleString()}</td>
            <td>{i.alert_count}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export default function Home() {
  const { data: incidents, error } = usePoll<Incident[]>("/incidents", 5000);
  const { data: health } = usePoll<Health[]>("/services/health", 5000);
  const active = (incidents ?? []).filter((i) => i.status !== "resolved");
  const resolved = (incidents ?? []).filter((i) => i.status === "resolved");
  return (
    <div className="grid">
      <div className="grid cols-4">
        {(health ?? []).map((h) => {
          const bad = (h.error_ratio ?? 0) > 0.05 || (h.p95_s ?? 0) > 0.75;
          return (
            <div key={h.service} className="panel">
              <div style={{ display: "flex", justifyContent: "space-between" }}>
                <b>{h.service}</b>
                <span className={`badge ${bad ? "bad" : "ok"}`}>{bad ? "degraded" : "healthy"}</span>
              </div>
              <div className="kv small" style={{ marginTop: 6, gridTemplateColumns: "90px 1fr" }}>
                <span className="muted">req/s</span><span>{h.rps?.toFixed(1) ?? "n/a"}</span>
                <span className="muted">5xx ratio</span><span>{fmtPct(h.error_ratio)}</span>
                <span className="muted">p95</span><span>{fmtMs(h.p95_s)}</span>
                <span className="muted">version</span><span><code>{h.version?.slice(0, 8) ?? "?"}</code></span>
              </div>
            </div>
          );
        })}
      </div>
      {error && <div className="panel" style={{ color: "var(--bad)" }}>Platform API error: {error}</div>}
      <div className="panel">
        <h2>Active incidents</h2>
        <IncidentTable rows={active} />
      </div>
      <div className="panel">
        <h2>Resolved incidents</h2>
        <IncidentTable rows={resolved} />
      </div>
    </div>
  );
}
