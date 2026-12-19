# Architecture

This document describes how the Automated Incident Response Platform is put together, how
an incident flows through it, and which design decisions were made (and why). Everything
here runs locally with `docker compose`; nothing in this repository has been deployed to or
evaluated against a production system.

## Components

```mermaid
flowchart LR
  subgraph demo["Simulated environment (demo-only)"]
    traffic[traffic generator] --> gateway
    gateway --> orders
    gateway --> inventory
    orders --> inventory
    orders --> payments
    orders --> pg[(Postgres: shop)]
    repo[(demo Git repo\nvar/demo-repo)] -. bind mount + SIGHUP reload .-> gateway & orders & payments & inventory
    scen[scenarios CLI] -- commits + deploys --> repo
    scen -- fault injection --> pg & inventory
  end

  subgraph obs["Observability"]
    otel[OTel collector] --> jaeger[Jaeger]
    loki[Loki]
    prom[Prometheus] --> am[Alertmanager]
    grafana[Grafana]
  end

  gateway & orders & payments & inventory -- OTLP traces --> otel
  gateway & orders & payments & inventory -- JSON logs (push API) --> loki
  prom -- scrape /metrics --> gateway & orders & payments & inventory

  subgraph platform["Incident platform (FastAPI, read-only)"]
    ingest[alert ingestion\ndedup + correlation] --> agent[investigation agent]
    agent --> tools[typed tools]
    tools --> rank[ranking engine]
    tools --> rb[runbook retrieval\npgvector]
    agent --> report[brief / Slack preview / postmortem]
    db[(Postgres: irp)]
  end

  am -- webhook --> ingest
  scen -- record deployment --> platform
  tools -- PromQL / LogQL / Jaeger API / git --> prom & loki & jaeger & repo
  dash[Next.js dashboard] -- /api proxy --> platform
```

| Component | Where | Notes |
|---|---|---|
| Demo services | `services/` | FastAPI under gunicorn. Each emits OTel traces, JSON logs with `trace_id`, Prometheus metrics (`http_requests_total`, `http_request_duration_seconds`, `app_errors_total`, `app_build_info`). |
| Traffic | `traffic/` | ~8 req/s from 60 synthetic users, 80% checkouts. |
| Scenarios | `scenarios/` | Builds the demo Git repo, replays scenario timelines (distractor commits + one fault), records deployments. |
| Observability | `infra/` | Prometheus rules `HighErrorRate` (5xx ratio > 5% for 20s) and `HighLatency` (p95 > 750ms for 20s) feed Alertmanager. |
| Platform | `platform/irp/` | Ingestion, tools, ranking, agent, runbooks, impact, reporting, HTTP API. |
| Runbooks | `runbooks/` | Markdown runbooks chunked by section and embedded into pgvector. |
| Dashboard | `dashboard/` | Next.js app proxying `/api/platform/*` to the platform. |
| Benchmark | `benchmark/` | Replays scenarios and scores investigations against labels the platform never sees. |

## Incident lifecycle

```mermaid
sequenceDiagram
  participant P as Prometheus
  participant A as Alertmanager
  participant I as Ingestion
  participant G as Agent
  participant T as Tools
  participant R as Reports
  P->>A: HighErrorRate{service=payments} firing
  A->>I: webhook (grouped by alertname, service)
  I->>I: normalize, dedup by fingerprint, correlate within 600s,<br/>pick primary service (deepest in topology)
  I->>G: schedule investigation after INVESTIGATION_DELAY_S
  G->>T: metrics, logs, traces, dependencies, deployments, diffs
  T-->>G: typed outputs with evidence IDs (E1, E2, ...)
  G->>T: rank_suspect_commits, retrieve_runbooks, estimate_user_impact
  G->>R: brief (markdown) + proposed recommendations
  R-->>R: Slack post or preview
  A->>I: resolved
  I->>R: postmortem draft
```

States: `open → investigating → investigated → mitigated → resolved`. An incident resolves
automatically once all of its alerts resolve, or manually through the API/dashboard.

## Investigation agent

Two interchangeable drivers use the same tool registry (`irp/agent/tools.py`):

- **OpenAI tool-calling** when `OPENAI_API_KEY` is set (`LLM_MODE=auto|openai|fake`). The model
  chooses tools for up to 14 turns, records hypotheses with `record_hypothesis`, and must cite
  evidence IDs; IDs that do not exist are dropped. A second call writes the brief narrative.
- **Scripted policy** (the default offline mode, and the test-time fake). It runs a fixed,
  sensible sequence: metrics for the failing and affected services, error logs, slow/error
  traces, dependencies, deployments, diffs, ranking, runbooks, impact.

In both modes the conclusions that matter (commit ranking, verdict, rule-based hypotheses,
impact numbers) come from deterministic code, so the LLM narrates evidence but cannot invent it.
Every tool call, its inputs, outputs, duration and the evidence it produced is stored as an
`InvestigationStep` and shown in the dashboard.

Tools: `get_service_metrics`, `search_logs`, `retrieve_distributed_traces`,
`get_service_dependencies`, `get_recent_deployments`, `get_commit_history`, `get_commit_diff`,
`rank_suspect_commits`, `retrieve_runbooks`, `estimate_user_impact`, `generate_incident_brief`,
`publish_slack_notification`.

The agent never receives scenario names or labels. Its input is an `IncidentSnapshot` built
from the alerts alone, and telemetry is read only up to `started_at + ANALYSIS_HORIZON_S` so
re-running an investigation later analyses the same window.

## Commit ranking engine

`irp/ranking/engine.py` is a pure function: `rank_commits(candidates, context, config)`.
Every candidate deployment in the 30 minutes before onset (plus 15s of grace after it) is
scored on five features, each in [0, 1] or *missing*:

| Feature | Weight | Signal |
|---|---|---|
| temporal | 0.15 | `exp(-Δt / 300s)` from deploy to anomaly onset; 0 for deploys after onset. |
| stack_trace | 0.25 | Overlap of the commit's changes with project frames of the incident's exceptions: line (via `git blame` at the revision that was running) 1.0, function 0.8, file 0.4, service directory 0.2; decays for outer frames. |
| service | 0.15 | Changed service vs failing service: same 1.0, 1 hop 0.6, 2 hops 0.3; shared code 0.5. |
| diff | 0.20 | Changed lines contain quoted literals or identifiers from exception messages, the exception type, the failing endpoint, or failure-mode keywords (e.g. `sleep`, `retry` for latency). |
| behavioral | 0.25 | Before/after comparison around the deploy (two-proportion z-score on 5xx ratio, p95 ratio). Windows are bounded by neighbouring deploys (the "after" window ends at the next deploy, the "before" window starts at the previous one), and for deploys during an incident the "before" window only covers the anomalous period. |

`score = weighted mean over present features × (1 − 0.3 × (1 − coverage))`, where coverage is
the share of weight with evidence. Missing features are listed explicitly instead of being
treated as zero. Scores are relative suspicion scores and **not probabilities**.

The verdict is `code_change_suspected` only when the top score is ≥ 0.5 *and* there is
behavioral or function-level stack corroboration ≥ 0.4; otherwise `no_code_change_likely`
(e.g. database or downstream incidents) or `no_candidates`. Weights were chosen a priori and
not fitted to benchmark outcomes. The benchmark compares against a "most recent deployment
before onset" baseline.

Hypotheses (`irp/agent/hypotheses.py`) are rule-based and use support levels
(strong/moderate/weak), again without probabilities: code change, configuration change
(top commit touches config files), database slowdown (slow database spans), downstream
dependency (timeout exceptions), "no code change likely", and "undetermined" when nothing
stands out.

## Evidence and onset

- **Onset** is detected by scanning back from the alert start on a 15s-window 5xx ratio or
  p95 series. The threshold sits halfway between a low-quantile baseline and the level at
  alert time, which stays robust when the lookback still contains an earlier incident.
- **Exceptions** are grouped from Loki error logs into signatures (type, normalized message,
  parsed frames mapped from container paths to repo paths). Wrapper `DownstreamError`s are
  dropped when a root exception is visible.
- **Traces** from Jaeger are summarized by operation (error count, p95) to find the slowest
  or failing span (e.g. `db.insert_order`, `GET inventory /stock`).

## Runbooks

`runbooks/*.md` are split into sections, embedded with OpenAI `text-embedding-3-small` when a
key is present or a local hashing embedder otherwise, and stored in a pgvector column
(`RunbookChunk.embedding`, cosine distance). Retrieval filters by the services in the runbook's
front matter and falls back to unfiltered search. Results are cited as `runbook-id#section`.

## Impact estimation

`irp/impact.py` reports each number with a provenance tag: *measured* (counted from metrics or
logs, e.g. failed requests, distinct affected users in error logs), *estimated* (derived, e.g.
failed checkouts × average order value), or *unavailable* (with the reason).

## Safety model

- The platform only reads telemetry and Git. It has no credentials or code paths to change
  services, deploy, or roll back.
- Recommendations (rollback, scale, etc.) are stored as `proposed`. A human can approve or
  reject them; approval is recorded and **not executed**.
- Fault injection and reset exist only in the `scenarios` CLI and the demo services
  (`DEMO_FAULTS=1`); the platform's `/api/admin/reset-demo` only clears its own tables and is
  enabled by `ALLOW_DEMO_RESET=1`.
- Slack posts happen only when `SLACK_BOT_TOKEN`/`SLACK_CHANNEL` are set; otherwise a preview is
  stored and shown in the dashboard.

## Deviations from the original plan

- **Logs go straight to Loki's push API** from each service rather than through the OTel
  collector. This avoids a collector logs pipeline and keeps the JSON structure intact as
  queryable fields.
- **Schema management** uses SQLAlchemy `create_all` rather than migrations, which is enough
  for a single-schema demo.
- **Git provider**: the demo uses a local repository mounted read-only. A GitHub REST adapter
  (`GitHubRepo`) exists for real repositories; it lacks blame, so stack matching falls back to
  line proximity there.
