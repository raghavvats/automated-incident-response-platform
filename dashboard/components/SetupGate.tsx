"use client";

import { useState, type ReactNode } from "react";
import { API, usePoll } from "@/lib/api";

type Check = { name: string; required: boolean; ok: boolean; detail: string };
type Setup = { ready: boolean; checked_at?: string; checks: Check[] };

const LABELS: Record<string, string> = {
  openai: "OpenAI API key",
  slack: "Slack bot token and channel",
  target_repository: "Target repository",
  target_profile: "Target profile",
  initialization: "Platform initialization",
  prometheus: "Prometheus",
  loki: "Loki",
  jaeger: "Jaeger",
};

export default function SetupGate({ children }: { children: ReactNode }) {
  const { data, error, reload } = usePoll<Setup>("/setup", 10000);
  const [busy, setBusy] = useState(false);

  if (data?.ready) return <>{children}</>;
  if (!data) {
    return <div className="muted">{error ? `Platform API unreachable (${error})` : "Checking setup..."}</div>;
  }

  const recheck = async () => {
    setBusy(true);
    try {
      await fetch(`${API}/setup/recheck`, { method: "POST" });
      await reload();
    } finally {
      setBusy(false);
    }
  };

  const row = (c: Check) => (
    <tr key={c.name}>
      <td>{c.ok ? "ok" : c.required ? "missing" : "unreachable"}</td>
      <td>{LABELS[c.name] ?? c.name}</td>
      <td className="small">{c.detail}</td>
    </tr>
  );

  return (
    <div className="panel">
      <h2>Setup required</h2>
      <p>
        The platform only operates against a real system. It needs a valid OpenAI key, a Slack bot
        token with a channel to post to, and a target repository with its profile. Set them in{" "}
        <code>.env</code> (see <code>.env.example</code>) and restart the platform.
      </p>
      <table>
        <thead>
          <tr><th>status</th><th>integration</th><th>detail</th></tr>
        </thead>
        <tbody>{data.checks.filter((c) => c.required).map(row)}</tbody>
      </table>
      <h3>Telemetry</h3>
      <table>
        <tbody>{data.checks.filter((c) => !c.required).map(row)}</tbody>
      </table>
      <p className="muted small">
        last checked {data.checked_at ? new Date(data.checked_at).toLocaleString() : "never"}{" "}
        <button onClick={recheck} disabled={busy}>{busy ? "checking..." : "Re-check"}</button>
      </p>
    </div>
  );
}
