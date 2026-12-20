# Automated Incident Response Platform

An AI-assisted incident investigation platform for an existing microservice system. When the
system's Prometheus alerts fire, the platform ingests them, runs an LLM tool-calling agent over
the system's metrics, logs, traces, deployments and Git history, ranks the commits most likely to
have caused the failure, retrieves relevant runbooks, estimates user impact, posts an
evidence-cited incident brief to Slack, and drafts a postmortem when the incident resolves.

**Read-only by design:** the platform proposes remediation (e.g. rollback) but never executes
it. A human approves or rejects each recommendation, and approval is only recorded.

**No demo mode:** the platform does nothing until it is connected to a real system. It verifies
an OpenAI key, a Slack bot token and channel, a target repository and a target profile at
startup; until all of them check out, every API route except `/api/setup` returns 503 and the
dashboard shows what is missing.

See [docs/architecture.md](docs/architecture.md) for the design, diagrams and the ranking
algorithm.

## What the target system must provide

| Signal | Requirement |
|---|---|
| Metrics (Prometheus) | `http_requests_total{service,status}` and `http_request_duration_seconds_bucket{service}` |
| Alerts (Alertmanager) | Webhook to `http://<platform>:8000/api/alerts/alertmanager`; alerts labelled `service` and `metric` (`error_rate` or `latency_p95`) |
| Logs (Loki) | JSON lines, stream labels `service` and `level`; request lines carry `status`, `endpoint`, `duration_ms`, `user_id`, `request_id`, `trace_id`; unhandled errors carry `exception` and `stacktrace` (Python or Go format) |
| Traces (Jaeger) | OpenTelemetry spans with `service.name` matching the metric/log `service` label |
| Deployments | `POST /api/deployments` with `{"service", "sha", "version"?, "deployed_by"?, "deployed_at"?}` |
| Source | A Git repository (local clone preferred: enables `git blame` at the running revision) |

How the source tree and telemetry relate (service directory layout, path prefix inside stack
traces, shared-library directories, wrapper error types, call graph) is described by a **target
profile** in `targets/`. The included profile is for
[distributed-order-fulfillment](https://github.com/raghavvats/distributed-order-fulfillment).

## Quick start (with distributed-order-fulfillment)

Requirements: Docker with Compose and a few GB of free memory for both stacks.

1. Start the target system (from its own checkout):

   ```bash
   cd ../distributed-order-fulfillment
   make up            # or `make sim-up` for the Toxiproxy overlay its network scenarios need
   ```

   It publishes Prometheus (9090), Alertmanager (9093), Loki (3100), Jaeger (16686) and
   Grafana (3000), and sends alert and deploy webhooks to `host.docker.internal:8000` by default.

2. Create a Slack app with a bot token (`chat:write`; add `channels:read` so setup can verify
   channel membership), install it to your workspace and invite the bot to the incident channel.

3. Configure this platform:

   ```bash
   cp .env.example .env
   # OPENAI_API_KEY, SLACK_BOT_TOKEN, SLACK_CHANNEL,
   # TARGET_REPO_DIR=/absolute/path/to/distributed-order-fulfillment
   # TARGET_PROFILE=distributed-order-fulfillment
   ```

4. Start it and check setup:

   ```bash
   make up
   make setup        # re-validates every integration and prints the result
   ```

| URL | What |
|---|---|
| http://localhost:3001 | Dashboard (setup status, incidents, investigations, services, runbooks) |
| http://localhost:8000/docs | Platform API |

Deployments and alerts sent while the platform is not set up are rejected (503), so finish
setup before deploying or replaying incidents on the target.

## Configuration

All settings come from `.env` (see `.env.example`).

| Variable | Required | Effect |
|---|---|---|
| `OPENAI_API_KEY` | yes | Tool-calling agent, brief narrative and runbook embeddings |
| `SLACK_BOT_TOKEN`, `SLACK_CHANNEL` | yes | Where briefs are posted |
| `TARGET_REPO_DIR` | yes* | Host path of a local clone, mounted read-only |
| `GITHUB_REPO`, `GITHUB_TOKEN` | yes* | Alternative to `TARGET_REPO_DIR` (no blame over the REST API) |
| `TARGET_PROFILE` | yes | Profile name in `targets/` (or a path) |
| `OPENAI_MODEL` | no | Chat model, default `gpt-4o-mini` |
| `PROMETHEUS_URL`, `LOKI_URL`, `JAEGER_URL` | no | Default to the host ports published by the target stack |
| `DASHBOARD_PORT`, `DASHBOARD_URL` | no | Dashboard port (default 3001) and the link used in Slack messages |
| `INVESTIGATION_DELAY_S` | no | Delay between incident creation and investigation (default 25s) |
| `ANALYSIS_HORIZON_S` | no | Telemetry after `started_at + horizon` is ignored, so re-runs are reproducible (default 300s) |
| `CORRELATION_WINDOW_S` | no | Alerts within this window join the same incident (default 600s) |

\* one of the two.

Ranking weights and thresholds are in `platform/irp/ranking/ranking.yaml`.

### Onboarding another system

Write a profile in `targets/<name>.yaml` (copy the existing one): where per-service code lives
(`services/<name>/`), shared-code prefixes, the path prefix of source files inside stack traces
and what it maps to in the repository, error types that merely wrap downstream failures, the
alert rules' `for:` duration, the user-facing edge service, datastores, and the call graph.
Then set `TARGET_PROFILE=<name>`.

## How an investigation works

1. Alertmanager posts to `/api/alerts/alertmanager`. Alerts are normalized, deduplicated by
   fingerprint, and correlated into one incident whose primary service is the deepest failing
   service in the call graph.
2. The agent calls typed tools (`get_service_metrics`, `search_logs`,
   `retrieve_distributed_traces`, `get_service_dependencies`, `get_recent_deployments`,
   `get_commit_history`, `get_commit_diff`, `rank_suspect_commits`, `retrieve_runbooks`,
   `estimate_user_impact`). Every output carries evidence IDs, and every step is stored and
   visible in the dashboard.
3. The ranking engine scores each candidate deployment on temporal proximity, stack-trace
   overlap (via `git blame` at the revision the service was running), service proximity, diff
   content and before/after behaviour, and explains every feature. Scores are relative and
   **not probabilities**. Missing evidence is reported as missing, and the verdict can be
   "no code change likely".
4. The brief lists the timeline, impact (each number tagged measured/estimated/unavailable),
   ranked suspects with evidence, hypotheses with support levels, runbook citations, proposed
   actions requiring approval, and the information that was missing. It is posted to Slack.
5. When all alerts resolve, the incident resolves and a postmortem draft is generated.

## Evaluation

There are no recorded accuracy results for this version. Measure it against the target's own
scenarios: replay them, then compare the platform's verdicts and suspect commits with the
target's ground truth, which the platform never reads.

## Development

```bash
python3.12 -m venv platform/.venv
platform/.venv/bin/pip install -r platform/requirements-dev.txt
cd platform && .venv/bin/pytest -q
```

The tests run without network access. They use a small Go repository built in a temp
directory, SQLite, and test-only fakes for Prometheus, Loki, Jaeger, the chat model,
embeddings and Slack (`platform/tests/fakes.py`). These fakes are not reachable from the
running platform.

Dashboard development against a running platform:

```bash
cd dashboard && npm install && PLATFORM_URL=http://localhost:8000 npm run dev
```

## Limitations

- Timing constants (temporal decay of 5 minutes, 30-minute candidate window) suit systems that
  deploy every few minutes; slower-moving systems need longer windows.
- The GitHub adapter has no blame support; stack matching falls back to line proximity there.
- Ranking weights were set a priori, not learned.
- Stack-trace parsing understands Python tracebacks and Go stack traces only.
