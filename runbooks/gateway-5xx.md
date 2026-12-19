---
id: gateway-5xx
title: Gateway 5xx triage
services: [gateway]
---
# Gateway 5xx triage

## Symptoms

- `HighErrorRate` on `gateway` with 502 (upstream error) or 504 (upstream timeout).

## Diagnosis

1. The gateway rarely fails on its own. Read the `upstream` field in gateway warning logs to
   find which internal service is failing.
2. Follow the dependency graph downstream (gateway -> orders -> inventory / payments / postgres)
   and find the deepest service whose error rate or latency rose first.
3. Use traces with `error=true` to see which span first recorded an error.

## Remediation

- Mitigate the failing downstream service using its runbook.
- Only roll back the gateway if the gateway itself was deployed shortly before the onset and
  its own handler raises exceptions.
