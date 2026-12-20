# Architecture

This document describes how the Automated Incident Response Platform is put together, how an
incident flows through it, and which design decisions were made (and why). The platform
observes an existing system (the *target*); it ships no services, traffic or fault injection
of its own, and it has not been evaluated against a production system.

## Components

```mermaid
flowchart LR
  subgraph target["Target system (external)"]
    svcs[services] -- metrics --> prom[Prometheus] --> am[Alertmanager]
    svcs -- JSON logs --> loki[Loki]
    svcs -- OTLP traces --> jaeger[Jaeger]
    deploy[deploy tooling]
    repo[(Git repository)]
  end

  subgraph platform["Incident platform (FastAPI, read-only)"]
    setup[setup gate\nOpenAI, Slack, repo, profile] --> ingest
    ingest[alert ingestion\ndedup + correlation] --> agent[LLM investigation agent]
    agent --> tools[typed tools]
    tools --> rank[ranking engine]
    tools --> rb[runbook retrieval\npgvector]
    agent --> report[brief / postmortem]
    db[(Postgres + pgvector)]
  end

  am -- webhook --> ingest
  deploy -- POST /api/deployments --> platform
  tools -- PromQL / LogQL / Jaeger API / git --> prom & loki & jaeger & repo
  report -- chat.postMessage --> slack[Slack channel]
  dash[Next.js dashboard] -- /api proxy --> platform
```

| Component | Where | Notes |
|---|---|---|
| Platform | `platform/irp/` | Setup gate, ingestion, tools, ranking, agent, runbooks, impact, reporting, HTTP API. |
| Target profiles | `targets/` | How a target's source tree and telemetry relate (see below). |
| Runbooks | `runbooks/` | Service-agnostic Markdown runbooks, chunked by section and embedded into pgvector. |
| Dashboard | `dashboard/` | Next.js app proxying `/api/platform/*` to the platform; shows setup status until ready. |

## Setup gate

`irp/setup.py` validates every integration at startup and on `POST /api/setup/recheck`:

| Check | Required | How |
|---|---|---|
| OpenAI | yes | key present; the chat and embedding models can be retrieved |
| Slack | yes | token and channel present; `auth.test` succeeds; the bot is a channel member (when `channels:read` is granted) |
| Target repository | yes | local clone is a Git repository, or the GitHub repository is reachable |
| Target profile | yes | profile file exists and parses |
| Prometheus, Loki, Jaeger | no | readiness endpoints; reported but not blocking (missing telemetry shows up as gaps) |

Until every required check passes, an HTTP middleware returns 503 for every `/api/*` route except
`/api/setup`. That includes the alert and deployment webhooks. Backends (telemetry clients, Git,
OpenAI chat/embeddings, Slack client) are only constructed once setup succeeds. There is no
offline, scripted or preview mode.

## Target profile

A YAML file describing what the platform cannot infer from telemetry alone. The included
`targets/distributed-order-fulfillment.yaml` was written from that repository's README,
Dockerfiles, shared libraries and `docs/call_edges.md`:

- `source.service_dir`: per-service code lives in `<service_dir>/<service>/`.
- `source.shared_prefixes`: code compiled into every service (e.g. `libs/`).
- `source.stack_path_prefix` / `repo_path_prefix`: how absolute paths in stack traces map to
  repository paths (Go builds under `/src/` in that repository's Dockerfiles).
- `exceptions.wrapper_types`: error types that only report a failed outbound call (e.g.
  `*httpx.Error`); they are not treated as root causes when the callee's own error is visible.
- `alerting.rule_for_s`, `edge_service`, `datastores`, `topology.edges`.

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
  R-->>R: Slack post (delivery result stored with the brief)
  A->>I: resolved
  I->>R: postmortem draft
```

States: `open → investigating → investigated → mitigated → resolved`. An incident resolves
automatically once all of its alerts resolve, or manually through the API/dashboard.

## Investigation agent

An OpenAI tool-calling loop (`irp/agent/investigator.py`) over the tool registry in
`irp/agent/tools.py`. The system prompt names the target and its call graph. The model chooses
tools for up to 14 turns, records hypotheses with `record_hypothesis` and must cite evidence
IDs; IDs that do not exist are dropped. If the model never ranks commits, the platform runs the
ranking itself so every brief has one. A second call writes the brief narrative.

The conclusions that matter (commit ranking, verdict, rule-based hypotheses, impact numbers)
come from deterministic code, so the LLM narrates evidence but cannot invent it. Every tool
call, its inputs, outputs, duration and the evidence it produced is stored as an
`InvestigationStep` and shown in the dashboard, with token usage and cost per investigation.

Tools: `get_service_metrics`, `search_logs`, `retrieve_distributed_traces`,
`get_service_dependencies`, `get_recent_deployments`, `get_commit_history`, `get_commit_diff`,
`rank_suspect_commits`, `retrieve_runbooks`, `estimate_user_impact`, `generate_incident_brief`,
`publish_slack_notification`.

The agent's input is an `IncidentSnapshot` built from the alerts alone, and telemetry is read
only up to `started_at + ANALYSIS_HORIZON_S` so re-running an investigation later analyses the
same window.

## Commit ranking engine

`irp/ranking/engine.py` is a pure function: `rank_commits(candidates, context, config)`.
Every candidate deployment in the 30 minutes before onset (plus 15s of grace after it) is
scored on five features, each in [0, 1] or *missing*:

| Feature | Weight | Signal |
|---|---|---|
| temporal | 0.15 | `exp(-Δt / 300s)` from deploy to anomaly onset; 0 for deploys after onset. |
| stack_trace | 0.25 | Overlap of the commit's changes with project frames of the incident's exceptions: line (via `git blame` at the revision the logging service was running) 1.0, function 0.8, file 0.4, service directory 0.2; decays for outer frames. |
| service | 0.15 | Changed service vs failing service: same 1.0, 1 hop 0.6, 2 hops 0.3; shared code 0.5. |
| diff | 0.20 | Changed lines contain quoted literals or identifiers (snake_case or camelCase) from error messages, the error type, the failing endpoint, or failure-mode keywords (e.g. `sleep`, `retry` for latency). |
| behavioral | 0.25 | Before/after comparison around the deploy (two-proportion z-score on 5xx ratio, p95 ratio). Windows are bounded by neighbouring deploys, and for deploys during an incident the "before" window only covers the anomalous period. |

`score = weighted mean over present features × (1 − 0.3 × (1 − coverage))`, where coverage is
the share of weight with evidence. Missing features are listed explicitly instead of being
treated as zero. Scores are relative suspicion scores and **not probabilities**.

The verdict is `code_change_suspected` only when the top score is ≥ 0.5 *and* there is
behavioral or function-level stack corroboration ≥ 0.4; otherwise `no_code_change_likely`
(e.g. database or downstream incidents) or `no_candidates`. Weights were chosen a priori.
The result also records the "most recent deployment before onset" baseline for comparison.

Hypotheses (`irp/agent/hypotheses.py`) are rule-based and use support levels
(strong/moderate/weak), again without probabilities: code change, configuration change
(top commit touches config files), database slowdown (slow database spans), downstream
dependency (timeout errors naming a peer service), "no code change likely", and
"undetermined" when nothing stands out.

## Evidence and onset

- **Onset** is detected by scanning back from the alert start on a 15s-window 5xx ratio or
  p95 series. The threshold sits halfway between a low-quantile baseline and the level at
  alert time, which stays robust when the lookback still contains an earlier incident.
- **Exceptions** are grouped from Loki error logs into signatures (type, normalized message,
  parsed frames). Python tracebacks and Go stack traces (errtrace-style `error: ...` traces and
  recovered panics, whose recovery frames are dropped) are both parsed into outermost-first
  frames with paths mapped to the repository.
- **Traces** from Jaeger are summarized by operation (error count, p95). Database spans are
  recognized by `db.system.name` (or the older `db.system`).

## Runbooks

`runbooks/*.md` are split into sections, embedded with OpenAI `text-embedding-3-small` and
stored in a pgvector column (`RunbookChunk.embedding`, cosine distance). Retrieval filters by
the services in the runbook's front matter (`"*"` matches every service) and falls back to
unfiltered search. Results are cited as `runbook-id#section`.

## Impact estimation

`irp/impact.py` reports each number with a provenance tag: *measured* (counted from metrics or
logs on the edge service, e.g. failed requests, distinct affected `user_id`s), *estimated*
(derived or interpolated), or *unavailable* (with the reason).

## Safety model

- The platform only reads telemetry and Git (the repository is mounted read-only). It has no
  credentials or code paths to change services, deploy, or roll back.
- Recommendations (rollback, scale, etc.) are stored as `proposed`. A human can approve or
  reject them; approval is recorded and **not executed**.
- The only outbound write is the Slack message to the configured channel.

## Design notes

- **Schema management** uses SQLAlchemy `create_all` rather than migrations.
- **Git provider**: a local clone mounted read-only is preferred because it enables blame. A
  GitHub REST adapter (`GitHubRepo`) exists; it lacks blame, so stack matching falls back to
  line proximity there.
