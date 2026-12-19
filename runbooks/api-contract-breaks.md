---
id: api-contract-breaks
title: Malformed or incompatible API responses between services
services: [orders, inventory, payments]
---
# Malformed or incompatible API responses between services

## Symptoms

- A caller (for example `orders`) raises `KeyError`, `TypeError` or validation errors while
  parsing a response from a dependency (for example `inventory` `/stock/{sku}`).
- The dependency itself looks healthy: low error rate and normal latency.
- Errors start right after the dependency was deployed, not the caller.

## Diagnosis

1. Read the caller's stack trace and identify the field it failed to read (for example
   `KeyError: 'available'`).
2. Fetch a sample response from the dependency and compare it with what the caller expects.
3. Check recent dependency commits for renamed, removed or retyped response fields.
4. Use distributed traces to confirm the failing span is the caller's parsing step after a
   successful downstream call.

## Remediation

- Roll back the dependency that changed its response schema (see `deployment-rollback`).
- Alternatively, deploy a caller change that accepts both the old and new field names.

## Prevention

- Version APIs and keep old fields until all consumers migrate.
- Add consumer-driven contract tests between orders and inventory.
