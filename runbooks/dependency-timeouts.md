---
id: dependency-timeouts
title: Downstream dependency timeouts
services: [orders, inventory, payments, gateway]
---
# Downstream dependency timeouts

## Symptoms

- Callers log `DownstreamError: <service> timed out after 1.0s`; gateway returns 502/504.
- The dependency shows high latency (p95 above the caller's timeout) but few errors of its own.
- No correlated code deployment, or the dependency's latency increase starts independently of releases.

## Diagnosis

1. Confirm in traces that the client span from the caller ends at the timeout while the
   server span of the dependency is still running or slow.
2. Check the dependency's own latency, saturation (CPU, connection pools) and network path.
3. Check whether the slowness is limited to one endpoint (for example `/stock/{sku}`).

## Remediation

- Restore the dependency's health (restart unhealthy instances, roll back infrastructure or
  network changes) after approval.
- Temporarily raise the caller timeout only if the dependency is healthy but slower, and
  enable graceful degradation where possible.

## Prevention

- Add circuit breakers and retry budgets for dependency calls.
- Alert on dependency latency before callers exhaust their timeouts.
