---
id: resource-saturation
title: CPU, memory or connection-pool saturation
services: ["*"]
---
# CPU, memory or connection-pool saturation

## Symptoms

- Latency rises across most endpoints of one service at once, sometimes followed by timeouts
  in its callers.
- Traces show time spent inside the service's own spans rather than in downstream or
  database calls.
- Container CPU throttling, high memory or exhausted connection pools on the affected service.

## Diagnosis

1. Check container CPU usage and throttling, memory and restarts for the service.
2. Look for noisy neighbours or background jobs on the same host or container.
3. Check whether a release added CPU-heavy work (tight loops, large allocations, expensive
   serialization) or changed pool sizes; otherwise look for traffic or infrastructure changes.

## Remediation

- Scale out or move the noisy workload after approval; stop runaway background jobs.
- Roll back a release that introduced expensive work (see `deployment-rollback`).

## Prevention

- Alert on CPU throttling and pool wait time per service.
- Set resource requests and limits so one workload cannot starve another.
