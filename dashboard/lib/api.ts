"use client";

import { useCallback, useEffect, useState } from "react";

export const API = "/api/platform";

export type Incident = {
  id: string;
  title: string;
  service: string;
  severity: string;
  status: string;
  triggering_metric: string;
  current_value: number | null;
  baseline_value: number | null;
  started_at: string;
  resolved_at: string | null;
  affected_services: string[];
  alert_count: number;
  confirmed_root_cause: string | null;
  confirmed_commit: string | null;
  alerts?: Alert[];
  events?: { ts: string; kind: string; message: string }[];
};

export type Alert = {
  alertname: string;
  service: string;
  metric: string;
  status: string;
  value: number | null;
  starts_at: string;
  received_count: number;
};

export type Feature = {
  name: string;
  value: number | null;
  weight: number;
  contribution: number;
  explanation: string;
  evidence: string[];
};

export type RankedCommit = {
  rank: number;
  sha: string;
  short_sha: string;
  title: string;
  author: string;
  deployed_at: string | null;
  services: string[];
  score: number;
  coverage: number;
  features: Feature[];
  missing_features: string[];
};

export type Step = {
  seq: number;
  kind: string;
  tool: string | null;
  args: Record<string, unknown>;
  summary: string;
  evidence_ids: string[];
  started_at: string;
  duration_ms: number;
  tokens: number;
};

export type Investigation = {
  id: number;
  status: string;
  llm_mode: string;
  model: string | null;
  started_at: string;
  finished_at: string | null;
  duration_s: number | null;
  prompt_tokens: number;
  completion_tokens: number;
  cost_usd: number;
  error: string | null;
  result: {
    ranking?: { verdict: string; verdict_reason: string; note: string; ranked: RankedCommit[]; onset: string };
    baseline_most_recent?: string[];
    hypotheses?: Hypothesis[];
    gaps?: string[];
  };
  steps: Step[];
  evidence: Record<string, { kind: string; source: string; summary: string; data: any }>;
};

export type Hypothesis = {
  rank: number;
  statement: string;
  category: string;
  support: string;
  reasoning: string;
  evidence_ids: string[];
  source: string;
};

export type Report = { id: number; kind: string; created_at: string; markdown: string; data: any; delivery: any };

export type Recommendation = {
  id: number;
  action: string;
  rationale: string;
  citations: string[];
  status: string;
  decided_by: string | null;
};

export async function post(path: string, body: unknown) {
  const resp = await fetch(`${API}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(await resp.text());
  return resp.json();
}

export function usePoll<T>(path: string | null, intervalMs = 5000) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => {
    if (!path) return;
    try {
      const resp = await fetch(`${API}${path}`, { cache: "no-store" });
      if (!resp.ok) {
        setError(`${resp.status}`);
        if (resp.status === 404) setData(null);
        return;
      }
      setData(await resp.json());
      setError(null);
    } catch (e) {
      setError(String(e));
    }
  }, [path]);
  useEffect(() => {
    load();
    const t = setInterval(load, intervalMs);
    return () => clearInterval(t);
  }, [load, intervalMs]);
  return { data, error, reload: load };
}

export function fmtPct(v: number | null | undefined) {
  return v == null ? "n/a" : `${(v * 100).toFixed(1)}%`;
}

export function fmtMs(v: number | null | undefined) {
  return v == null ? "n/a" : `${Math.round(v * 1000)} ms`;
}

export function fmtTime(iso: string | null | undefined) {
  if (!iso) return "";
  return new Date(iso).toLocaleTimeString([], { hour12: false });
}
