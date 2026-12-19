"use client";

import DependencyGraph from "@/components/DependencyGraph";
import Sparkline from "@/components/Sparkline";
import { fmtMs, fmtPct, usePoll } from "@/lib/api";

type Health = { service: string; rps: number | null; error_ratio: number | null; p95_s: number | null; version: string | null };
type Series = { error_ratio: [number, string][]; p95_s: [number, string][]; rps: [number, string][] };

function ServiceRow({ h }: { h: Health }) {
  const { data } = usePoll<Series>(`/services/${h.service}/series?minutes=30`, 10000);
  return (
    <tr>
      <td>
        <b>{h.service}</b>
        <div className="muted small">
          <code>{h.version?.slice(0, 8)}</code>
        </div>
      </td>
      <td>
        {h.rps?.toFixed(1)} req/s
        <Sparkline points={data?.rps ?? []} width={220} height={40} color="#8b93a7" />
      </td>
      <td>
        {fmtPct(h.error_ratio)}
        <Sparkline points={data?.error_ratio ?? []} width={220} height={40} color="#ff6b6b" />
      </td>
      <td>
        {fmtMs(h.p95_s)}
        <Sparkline points={data?.p95_s ?? []} width={220} height={40} color="#f5b84b" />
      </td>
    </tr>
  );
}

export default function Services() {
  const { data: health } = usePoll<Health[]>("/services/health", 5000);
  const { data: deps } = usePoll<{ edges: [string, string][]; source: string }>("/services/dependencies", 30000);
  return (
    <div className="grid">
      <div className="panel">
        <h2>Service dependencies</h2>
        <div className="muted small">source: {deps?.source ?? "loading"} (live traces merged with static topology)</div>
        {deps && <DependencyGraph edges={deps.edges} health={health ?? []} />}
      </div>
      <div className="panel">
        <h2>Live service health (last 30 minutes)</h2>
        <table>
          <thead>
            <tr><th>Service</th><th>Throughput</th><th>5xx ratio</th><th>p95 latency</th></tr>
          </thead>
          <tbody>{(health ?? []).map((h) => <ServiceRow key={h.service} h={h} />)}</tbody>
        </table>
      </div>
    </div>
  );
}
