"use client";

import { useState } from "react";
import { API, usePoll } from "@/lib/api";

type Chunk = { citation: string; title: string; section: string; services: string[]; embedding_model: string };
type Hit = { citation: string; runbook_title: string; section: string; similarity: number; content: string; services: string[] };

export default function Runbooks() {
  const { data: chunks } = usePoll<Chunk[]>("/runbooks", 60000);
  const [q, setQ] = useState("");
  const [service, setService] = useState("");
  const [hits, setHits] = useState<Hit[] | null>(null);
  const search = async () => {
    const params = new URLSearchParams({ q, k: "5" });
    if (service) params.set("service", service);
    const resp = await fetch(`${API}/runbooks/search?${params}`);
    setHits(await resp.json());
  };
  return (
    <div className="grid cols-2">
      <div className="panel">
        <h2>Semantic runbook search</h2>
        <div style={{ display: "flex", gap: 8, marginBottom: 10 }}>
          <input placeholder="e.g. KeyError parsing inventory response" value={q} onChange={(e) => setQ(e.target.value)} />
          <input placeholder="service filter" style={{ width: 160 }} value={service} onChange={(e) => setService(e.target.value)} />
          <button className="primary" onClick={search}>Search</button>
        </div>
        {hits?.map((h) => (
          <div key={h.citation} className="panel" style={{ background: "var(--panel-2)", marginBottom: 8 }}>
            <code>{h.citation}</code> <span className="muted small">similarity {h.similarity.toFixed(3)}</span>
            <pre style={{ whiteSpace: "pre-wrap" }}>{h.content}</pre>
          </div>
        ))}
      </div>
      <div className="panel">
        <h2>Indexed sections</h2>
        <div className="muted small">embedding model: {chunks?.[0]?.embedding_model}</div>
        <table>
          <thead><tr><th>Citation</th><th>Services</th></tr></thead>
          <tbody>
            {(chunks ?? []).map((c) => (
              <tr key={c.citation}><td><code>{c.citation}</code></td><td className="small">{c.services.join(", ")}</td></tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
