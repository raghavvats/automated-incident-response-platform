---
id: dependency-timeouts
title: Downstream dependency timeouts
services: ["*"]
---
# Downstream dependency timeouts

## Symptoms

- Callers log timeout errors (`deadline exceeded`, `timed out`) for calls to one dependency;
  edge services return 502/504.
- The dependency shows high latency (p95 above the caller's timeout) but few errors of its own,
  or the network path to it is degraded.
- No correlated code deployment, or the latency increase starts independently of releases.

## Diagnosis

1. Confirm in traces that the caller's client span ends at the timeout while the dependency's
   server span is still running, slow, or missing entirely (network or proxy issue).
2. Check the dependency's own latency, saturation (CPU, connection pools) and network path.
3. Check outbound call metrics by peer and outcome to see which caller/peer pair times out.
4. If a release preceded the onset, check whether it changed client timeouts, retry counts or
   backoff for that dependency.

## Remediation

- Restore the dependency's health (restart unhealthy instances, roll back infrastructure or
  network changes) after approval.
- Roll back a release that shortened timeouts or removed retries (see `deployment-rollback`).
- Temporarily raise the caller timeout only if the dependency is healthy but slower.

## Prevention

- Add circuit breakers and retry budgets for dependency calls.
- Alert on dependency latency before callers exhaust their timeouts.
