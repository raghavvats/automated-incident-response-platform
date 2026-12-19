---
id: latency-regression
title: Request latency regression after a release
services: [orders, gateway, payments, inventory]
---
# Request latency regression after a release

## Symptoms

- `HighLatency` (p95) firing for a service and the gateway, without a matching rise in errors.
- Latency increase is step-like and starts right after a deployment.
- Traces show more spans per request (extra downstream calls) or long gaps between spans
  (sleeps, retries, blocking work).

## Diagnosis

1. Compare traces from before and after the onset: count downstream calls per request and
   look for new sequential loops of calls.
2. Inspect the diff of recent commits on the slow service for `sleep`, retry loops, extra
   per-item network calls (N+1 patterns) or synchronous work on the request path.
3. Rule out database and dependency slowness by checking database span duration and the
   dependency's own server-side latency.

## Remediation

- Roll back the release that introduced the regression (see `deployment-rollback`).
- If the new behaviour is required, batch the per-item calls and remove fixed sleeps.

## Prevention

- Add latency budgets to CI load tests for the order path.
- Review retry/backoff code for user-facing request paths.
