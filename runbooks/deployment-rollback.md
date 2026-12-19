---
id: deployment-rollback
title: Rolling back a service deployment
services: ["*"]
---
# Rolling back a service deployment

## When to use

- A release is the most likely cause of an incident and a forward fix is not immediately available.
- Rollback must be approved by the incident commander; the platform never executes it automatically.

## Procedure

1. Identify the last known-good commit for the service (the deployment before the suspect).
2. Create a revert commit: `git revert <suspect-sha>` (keeps history auditable).
3. Deploy the affected service only: `python -m scenarios deploy <service>` in the demo environment.
4. Watch error ratio and p95 latency for the service and its callers for at least five minutes.

## Verification

- `app_build_info` shows the new version for the service.
- Alerts resolve and the incident moves to `resolved`; then confirm the root cause so the
  postmortem records it.
