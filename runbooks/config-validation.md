---
id: config-validation
title: Invalid configuration values
services: [payments, orders, inventory, gateway]
---
# Invalid configuration values

## Symptoms

- Every request on one code path fails immediately after a release, with errors such as
  `ValueError: could not convert string to float`, `KeyError` on a configuration key, or a
  YAML/JSON parse error.
- The failing frames read values from `CONFIG[...]` or a `config.yaml` file.
- Error ratio jumps to near 100% for the affected endpoint rather than a partial increase.

## Diagnosis

1. Search the error logs for conversion errors and note the literal value in the message
   (for example `'2.9%'`).
2. Look for recent commits touching `config.yaml`, `.env`, or other configuration files of
   the failing service and compare the old and new values and their types.
3. Confirm the code that consumes the key expects a different type or unit
   (for example a fraction such as `0.029` instead of a percentage string).

## Remediation

- Revert the configuration change and redeploy the service (see `deployment-rollback`).
- If the new format is intended, ship a code change that parses it before re-applying the config.

## Prevention

- Validate configuration schemas (types, units, ranges) in CI.
- Load and validate configuration at startup so bad values fail the deploy, not user requests.
