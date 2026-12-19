# Benchmark results: chase12s variant (2026-12-19T23:01:31.088278+00:00)

Variant `standard`: unrelated deploys 30s apart before the fault and one ~40s after it. Variant `chaseNs`: the post-fault deploy lands N seconds after the fault, before alerts fire, so it is the most recent deploy when the incident opens.

Runs: 6 (4 code-caused, 2 non-code). LLM modes: scripted. Repeats per scenario: 1.

| Metric | Ranking engine | Most-recent-deployment baseline |
|---|---|---|
| Top-1 commit accuracy (code-caused) | 1.00 | 0.00 |
| Top-3 commit accuracy (code-caused) | 1.00 | 1.00 |
| Mean reciprocal rank (code-caused) | 1.00 | 0.50 |
| False attribution rate (non-code) | 0.00 | 1.00 |
| Code-cause detection rate (verdict) | 1.00 | n/a |

- Runbook retrieval: top-1 0.83, hit@4 0.83
- Top hypothesis category accuracy: 1.00
- Investigation duration: mean 0.69s, max 0.84s; alert to brief mean 35.70s (includes the configured investigation delay)
- LLM tokens: 0 prompt / 0 completion, cost $0.0

| Scenario | Code cause | Engine rank | Baseline rank | Verdict | Top hypothesis | Runbook hit | Duration s |
|---|---|---|---|---|---|---|---|
| payment_exception | True | 1 | 2 | code_change_suspected | code_change | True | 0.63 |
| invalid_config | True | 1 | 2 | code_change_suspected | configuration_change | True | 0.66 |
| malformed_response | True | 1 | 2 | code_change_suspected | code_change | True | 0.58 |
| latency_increase | True | 1 | 2 | code_change_suspected | code_change | False | 0.84 |
| db_slowdown | False | n/a | n/a | no_code_change_likely | database | True | 0.75 |
| downstream_timeout | False | n/a | n/a | no_code_change_likely | downstream_dependency | True | 0.68 |
