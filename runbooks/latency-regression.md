---
id: latency-regression
title: Request latency regression after a release
services: ["*"]
---
# Request latency regression after a release

## Symptoms

- p95 latency alerts for a service and its callers, without a matching rise in errors.
- The latency increase is step-like and starts right after a deployment.
- Traces show more spans per request (extra downstream or database calls) or long gaps between
  spans (sleeps, retries, blocking or CPU-heavy work).

## Diagnosis

1. Compare traces from before and after the onset: count downstream and database calls per
   request and look for new sequential loops of calls.
2. Inspect the diff of recent commits on the slow service for sleeps, retry loops, per-item
   network or database calls (N+1 patterns) or expensive work on the request path.
3. Rule out database and dependency slowness by checking database span duration and the
   dependency's own server-side latency.

## Remediation

- Roll back the release that introduced the regression (see `deployment-rollback`).
- If the new behaviour is required, batch the per-item calls and move heavy work off the
  request path.

## Prevention

- Add latency budgets to CI load tests for critical paths.
- Review retry/backoff code on user-facing request paths.
