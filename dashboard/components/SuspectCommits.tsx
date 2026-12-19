"use client";

import type { RankedCommit } from "@/lib/api";

const LABELS: Record<string, string> = {
  temporal: "Temporal proximity",
  stack_trace: "Stack-trace overlap",
  service: "Service relevance",
  diff: "Diff relevance",
  behavioral: "Behavioral correlation",
};

export default function SuspectCommits({
  ranked,
  verdict,
  reason,
  baseline,
}: {
  ranked: RankedCommit[];
  verdict: string;
  reason: string;
  baseline?: string[];
}) {
  return (
    <div>
      <div style={{ marginBottom: 8 }}>
        Verdict: <span className={`badge ${verdict === "code_change_suspected" ? "bad" : "ok"}`}>{verdict}</span>{" "}
        <span className="muted small">{reason}</span>
      </div>
      <div className="muted small" style={{ marginBottom: 10 }}>
        Scores are relative suspicion scores from the deterministic engine, not probabilities. Hatched bars mean
        the evidence for that feature was missing.
        {baseline && baseline.length > 0 && (
          <> Most-recent-deployment baseline would pick <code>{baseline[0].slice(0, 8)}</code>.</>
        )}
      </div>
      {ranked.length === 0 && <div className="muted">No candidate deployments in the lookback window.</div>}
      {ranked.map((c) => (
        <div key={c.sha} className="panel" style={{ marginBottom: 10, background: "var(--panel-2)" }}>
          <div style={{ display: "flex", justifyContent: "space-between", gap: 12 }}>
            <div>
              <b>#{c.rank}</b> <code>{c.short_sha}</code> {c.title}
              <div className="muted small">
                {c.author} · deployed {c.deployed_at ? new Date(c.deployed_at).toLocaleTimeString() : "?"} to{" "}
                {c.services.join(", ")}
              </div>
            </div>
            <div style={{ textAlign: "right" }}>
              <div style={{ fontSize: 18, fontWeight: 600 }}>{c.score.toFixed(2)}</div>
              <div className="muted small">coverage {(c.coverage * 100).toFixed(0)}%</div>
            </div>
          </div>
          <table style={{ marginTop: 8 }}>
            <tbody>
              {c.features.map((f) => (
                <tr key={f.name}>
                  <td style={{ width: 170 }}>{LABELS[f.name] ?? f.name}</td>
                  <td style={{ width: 160 }}>
                    <div className={`bar ${f.value == null ? "missing" : ""}`} title={`weight ${f.weight}`}>
                      {f.value != null && <span style={{ width: `${f.value * 100}%` }} />}
                    </div>
                  </td>
                  <td style={{ width: 60 }} className="small">
                    {f.value == null ? "missing" : f.value.toFixed(2)}
                  </td>
                  <td className="small muted">
                    {f.explanation}{" "}
                    {Array.from(new Set(f.evidence)).map((e) => (
                      <span key={e} className="ev">
                        [{e}]{" "}
                      </span>
                    ))}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ))}
    </div>
  );
}
