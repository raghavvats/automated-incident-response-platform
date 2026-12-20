---
id: edge-5xx-triage
title: 5xx errors at the user-facing edge
services: ["*"]
---
# 5xx errors at the user-facing edge

## Symptoms

- Error-rate alert on the edge service (gateway, API front end) with 500, 502 or 504 responses.
- Often accompanied by alerts on one or more internal services.

## Diagnosis

1. The edge rarely fails on its own. Use its warning and error logs to find which upstream
   call fails, and with what status or timeout.
2. Follow the dependency graph downstream and find the deepest service whose error rate or
   latency rose first; that service is usually closest to the cause.
3. Use traces with errors to see which span first recorded an error.
4. Only suspect the edge itself if it was deployed shortly before the onset and its own
   handlers raise errors.

## Remediation

- Mitigate the failing downstream service using the runbook that matches its symptoms.
- Roll back the edge only if its own release is implicated (see `deployment-rollback`).
