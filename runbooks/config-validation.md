---
id: config-validation
title: Invalid configuration values
services: ["*"]
---
# Invalid configuration values

## Symptoms

- Every request on one code path fails immediately after a release, with parse or conversion
  errors, missing configuration keys, or out-of-range values.
- The failing frames read configuration (environment variables, config files, feature flags).
- The error ratio jumps to near 100% for the affected endpoint rather than rising partially.

## Diagnosis

1. Search the error logs for conversion or validation errors and note the literal value in
   the message.
2. Look for recent commits touching configuration files, environment defaults or flag
   definitions of the failing service, and compare the old and new values, types and units.
3. Confirm the code that consumes the value expects a different type or unit.

## Remediation

- Revert the configuration change and redeploy the service (see `deployment-rollback`).
- If the new format is intended, ship a code change that parses it before re-applying it.

## Prevention

- Validate configuration schemas (types, units, ranges) in CI.
- Load and validate configuration at startup so bad values fail the deploy, not user requests.
