---
id: api-contract-breaks
title: Malformed or incompatible API responses between services
services: ["*"]
---
# Malformed or incompatible API responses between services

## Symptoms

- A caller fails while decoding or validating a response from a dependency: decode errors,
  missing or renamed fields, type mismatches, unexpected status codes.
- The dependency itself looks healthy: low error rate and normal latency.
- Errors start right after the dependency (not the caller) was deployed.

## Diagnosis

1. Read the caller's error message and stack trace and identify the field or type it failed on.
2. Fetch a sample response from the dependency and compare it with what the caller expects.
3. Check recent dependency commits for renamed, removed or retyped response fields and for
   changed status codes.
4. Use distributed traces to confirm the downstream call succeeded and the failure happens in
   the caller after it.

## Remediation

- Roll back the dependency that changed its response contract (see `deployment-rollback`).
- Alternatively, deploy a caller change that accepts both the old and new shapes.

## Prevention

- Version APIs and keep old fields until all consumers migrate.
- Add consumer-driven contract tests between services.
