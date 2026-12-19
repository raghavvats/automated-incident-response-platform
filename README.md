# Automated Incident Response Platform

An AI-assisted incident investigation platform that runs against a small, fully instrumented
microservice environment. When Prometheus alerts fire, the platform ingests them, runs an
investigation agent over metrics, logs, traces, deployments and Git history, ranks the commits
most likely to have caused the failure, retrieves relevant runbooks, estimates user impact, and
produces an evidence-cited incident brief, a Slack message (or preview) and a postmortem draft.

Everything runs locally in Docker. The "production" here is a simulated checkout system with
injected failures; no claims are made about behaviour on real production systems.

**Read-only by design:** the platform proposes remediation (e.g. rollback) but never executes
it. A human approves or rejects each recommendation, and approval is only recorded.

See [docs/architecture.md](docs/architecture.md) for the full design, diagrams and the ranking
algorithm.

## What's inside

| Path | Contents |
|---|---|
| `services/` | Demo services: `gateway`, `orders`, `payments`, `inventory` (FastAPI, OTel traces, JSON logs to Loki, Prometheus metrics) |
| `traffic/` | Synthetic user traffic (~8 req/s) |
| `infra/` | Prometheus + alert rules, Alertmanager, OTel collector, Jaeger, Loki, Grafana, Postgres |
| `scenarios/` | Scenario engine: builds the demo Git repo, replays commits/faults, records deployments |
| `platform/` | Incident platform (FastAPI): ingestion, typed tools, ranking engine, agent, runbooks (pgvector), impact, reports |
| `runbooks/` | Markdown runbooks indexed for retrieval |
| `dashboard/` | Next.js dashboard |
| `benchmark/` | Evaluation harness, ground-truth labels and results |

## Quick start

Requirements: Docker (with Compose), Python 3.12, Node 20+ (only for local dashboard dev), and
roughly 4 GB of free memory for the stack.

```bash
python3.12 -m scenarios bootstrap     # create the demo Git repo in var/demo-repo
docker compose up -d --build          # services, observability, platform, dashboard
```

Then open:

| URL | What |
|---|---|
| http://localhost:3000 | Dashboard (incidents, investigations, services, runbooks) |
| http://localhost:8000/docs | Platform API |
| http://localhost:3001 | Grafana (anonymous admin) |
| http://localhost:16686 | Jaeger |
| http://localhost:9090 / :9093 | Prometheus / Alertmanager |

Trigger an incident:

```bash
python3.12 -m scenarios list
python3.12 -m scenarios run payment_exception
```

A run resets the environment, warms up for 60s (`--warmup`), deploys two unrelated commits 30s apart,
deploys the faulty change (or injects the infrastructure fault), and deploys one more
unrelated commit after the incident starts. Prometheus fires within ~30–40s, and the platform
starts its investigation `INVESTIGATION_DELAY_S` (default 25s) after the alert so that
evidence has time to accumulate. Results appear on the dashboard.

`python3.12 -m scenarios reset` returns everything to baseline. If you re-run
`bootstrap --force` while the stack is up, restart the services
(`docker compose restart gateway orders payments inventory`) so they pick up the fresh repo.

## Scenarios

| Scenario | Fault | Code cause? |
|---|---|---|
| `payment_exception` | Discount-code change calls `.strip()` on a missing value | yes |
| `invalid_config` | Fee rate committed as a percentage (2.9 instead of 0.029) | yes (config) |
| `malformed_response` | Inventory renames a response field; orders fails to parse it | yes |
| `latency_increase` | Orders adds sequential stock re-checks with sleeps | yes |
| `db_slowdown` | Database trigger slows order inserts | no |
| `downstream_timeout` | Inventory network delay; orders times out | no |

Every scenario also deploys realistic unrelated commits (distractors) before and after the
fault, authored by fictitious developers (in `payment_exception` one touches the same file as the
faulty change). `--chase N` moves the post-fault distractor to N seconds after the fault.

## Configuration

Set in the environment of the `platform` service (see `docker-compose.yml`):

| Variable | Default | Effect |
|---|---|---|
| `OPENAI_API_KEY` | unset | Enables the OpenAI tool-calling agent and OpenAI embeddings. Without it the platform uses a deterministic scripted investigator and a local hashing embedder. |
| `LLM_MODE` | `auto` | `auto`, `openai` or `fake` (force the scripted policy) |
| `OPENAI_MODEL` | `gpt-4o-mini` | Chat model |
| `SLACK_BOT_TOKEN`, `SLACK_CHANNEL` | unset | Post briefs to Slack; otherwise a preview is stored and shown |
| `GITHUB_TOKEN`, `GITHUB_REPO` | unset | Use the GitHub API instead of the local demo repo |
| `INVESTIGATION_DELAY_S` | `25` | Delay between incident creation and investigation |
| `ANALYSIS_HORIZON_S` | `300` | Telemetry after `started_at + horizon` is ignored (reproducible re-runs) |
| `CORRELATION_WINDOW_S` | `600` | Alerts within this window join the same incident |

Ranking weights and thresholds are in `platform/irp/ranking/ranking.yaml`; service topology is
in `platform/irp/topology.yaml`.

## How an investigation works

1. Alertmanager posts to `/api/alerts/alertmanager`. Alerts are normalized, deduplicated by
   fingerprint, and correlated into one incident whose primary service is the deepest failing
   service in the call graph.
2. The agent calls typed tools (`get_service_metrics`, `search_logs`,
   `retrieve_distributed_traces`, `get_service_dependencies`, `get_recent_deployments`,
   `get_commit_history`, `get_commit_diff`, `rank_suspect_commits`, `retrieve_runbooks`,
   `estimate_user_impact`, `generate_incident_brief`, `publish_slack_notification`). Every
   output carries evidence IDs, and every step is stored and visible in the dashboard.
3. The ranking engine scores each candidate deployment on temporal proximity, stack trace
   overlap (via `git blame`), service proximity, diff content and before/after behaviour, and
   explains every feature. Scores are relative and **not probabilities**. Missing evidence is
   reported as missing, and the verdict can be "no code change likely".
4. The brief lists the timeline, impact (each number tagged measured/estimated/unavailable),
   ranked suspects with evidence, hypotheses with support levels, runbook citations, proposed
   actions requiring approval, and the information that was missing.
5. When all alerts resolve, the incident resolves and a postmortem draft is generated.

## Benchmark

```bash
platform/.venv/bin/python -m benchmark.run --repeats 1              # standard variant (or: make benchmark)
platform/.venv/bin/python -m benchmark.run --repeats 1 --chase 12   # harder "chase" variant
```

Two variants exist. In **standard**, unrelated deploys happen 30s apart before the fault and
one more lands ~40s after it, so the faulty change is also the most recent deploy before the
incident. In **chase**, the unrelated post-fault deploy lands 12s after the fault, before
alerts fire, so it is the most recent deploy when the incident opens. That is the situation
where "blame the latest deploy" goes wrong.

The harness replays every scenario, waits for the platform's investigation, and scores it
against `benchmark/labels.yaml`. The labels are read only by the harness after the
investigation finishes; the platform container does not mount `benchmark/` or `var/runs/`, and
`platform/tests/test_label_isolation.py` checks that platform code, commit messages and the
agent's incident snapshot contain no label information.

Metrics: top-1 / top-3 culprit commit accuracy and MRR (code-caused scenarios), false
attribution rate (non-code scenarios), runbook top-1 and hit@k, top-hypothesis category
accuracy, investigation duration, alert-to-brief time, and LLM token usage/cost. All are
compared against a "blame the most recent deployment before onset" baseline.

Results are written to `benchmark/results/` as timestamped JSON and Markdown, plus
`latest-<variant>.md`. See [latest-standard.md](benchmark/results/latest-standard.md) and
[latest-chase12s.md](benchmark/results/latest-chase12s.md) for the most recent recorded runs
and their exact configuration. The numbers come from a small number of runs on six synthetic
scenarios and should be read as a functional check of the pipeline, not as evidence of
real-world accuracy.

Most recent recorded runs (one repeat per scenario, scripted agent, hashing embedder, no LLM):

| Metric | standard: engine | standard: baseline | chase 12s: engine | chase 12s: baseline |
|---|---|---|---|---|
| Top-1 culprit (4 code-caused runs) | 1.00 | 1.00 | 1.00 | 0.00 |
| MRR (code-caused) | 1.00 | 1.00 | 1.00 | 0.50 |
| False attribution (2 non-code runs) | 0.00 | 1.00 | 0.00 | 1.00 |
| Runbook hit@4 (6 runs) | 0.83 | n/a | 0.83 | n/a |

In the standard variant the faulty change is also the most recent deploy, so the naive
baseline matches the engine on code-caused incidents. It differs on non-code incidents,
where the baseline always blames a deploy. The chase variant is where recency alone fails.
The runbook miss in both runs is `latency_increase`, where the local hashing embedder did not
rank `latency-regression` in the top 4. With six runs per variant, each metric moves in steps
of 0.17–0.5, so treat these as smoke-test results.

## Development

```bash
python3.12 -m venv platform/.venv
platform/.venv/bin/pip install -r platform/requirements-dev.txt
cd platform && .venv/bin/pytest -q      # unit, ranking, ingestion, label-isolation and e2e tests
```

The e2e test runs the full investigation against fake Prometheus/Loki/Jaeger backends and a
temporary Git repository built from the scenario catalog, with the scripted agent.

Dashboard development against a running platform:

```bash
cd dashboard && npm install && PLATFORM_URL=http://localhost:8000 npm run dev
```

## Limitations

- Six synthetic scenarios with a single traffic profile; real incidents are messier (partial
  rollouts, feature flags, multiple simultaneous changes).
- Demo timing constants (temporal decay of 5 minutes, 20s alert `for:` windows) are compressed
  for a local demo; production values would be minutes to hours.
- Loki runs without a persistent volume, so recreating the container drops recent logs.
- The GitHub adapter has no blame support; stack matching falls back to line proximity there.
- Ranking weights were set a priori, not learned.
