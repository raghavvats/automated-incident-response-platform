---
id: errors-after-release
title: Unhandled errors after a release
services: ["*"]
---
# Unhandled errors after a release

## Symptoms

- A service's 5xx ratio rises abruptly, with one dominant error signature in its logs
  (unhandled exception, panic, nil dereference, decode error).
- Callers report failures from that service; unrelated endpoints may be unaffected.
- The onset lines up with a deployment of that service or of shared library code.

## Diagnosis

1. Group the service's error logs by error type and message. A single dominant signature that
   started abruptly usually indicates a code or configuration change.
2. Compare the onset with the latest deployments of the service and of shared code.
3. Check whether only requests of a particular shape fail (optional fields present or absent,
   particular item types, specific users). Partial failure ratios point at input-dependent bugs.
4. Map the stack-trace frames to the diff of the suspect commit (the changed lines or functions
   on the failing path).

## Remediation

- Roll back the service to the previous release (see `deployment-rollback`).
- If rollback is not possible, disable the new code path behind a flag and redeploy.
- After mitigation, confirm the 5xx ratio returns to baseline for the service and its callers.

## Prevention

- Add tests for optional and edge-case request fields.
- Use canary releases with automatic error-rate comparison.
