---
id: payments-5xx
title: Payment service returning 5xx errors
services: [payments, orders]
---
# Payment service returning 5xx errors

## Symptoms

- `HighErrorRate` firing for `payments`, usually followed by `orders` (wrapped as
  `DownstreamError: payments returned 500`) and `gateway` (502 on `/api/checkout`).
- Checkout requests fail for a subset or all of users; catalog browsing is unaffected.
- Unhandled exceptions such as `AttributeError`, `KeyError` or `TypeError` in
  `services/payments/app.py` (`compute_charge` and helpers).

## Diagnosis

1. Open the payments error logs and group by exception type. A single dominant exception
   signature that started abruptly almost always indicates a code or configuration change.
2. Compare the onset time with the latest payments deployment (`app_build_info`).
3. Check whether only requests with a particular shape fail (for example requests with or
   without an optional `discount_code`). Partial failure ratios point at input-dependent bugs
   such as calling a method on an optional value that can be `None`.
4. Inspect the stack trace frames and compare them with the diff of the suspect commit.

## Remediation

- Roll back the payments service to the previous release (see `deployment-rollback`).
- If rollback is not possible, disable the new code path behind a flag and redeploy.
- After mitigation, confirm the 5xx ratio for payments, orders and gateway returns to baseline.

## Prevention

- Add tests for optional request fields (missing, `null`, empty string).
- Use canary releases with automatic error-rate comparison for payments.
