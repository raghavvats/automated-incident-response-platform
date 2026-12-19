---
id: database-slowdown
title: Database query or write slowdown
services: [orders, postgres]
---
# Database query or write slowdown

## Symptoms

- `HighLatency` on `orders` and `gateway`; error rate mostly unchanged.
- Traces show `db.insert_order` / `db.update_order` spans dominating request duration.
- No recent application deployment correlates with the onset.

## Diagnosis

1. Check `pg_stat_activity` for long-running statements, lock waits and connection saturation.
2. Look for recent database-side changes that are not tracked as application releases:
   triggers, dropped indexes, configuration changes, vacuum/backup jobs, storage issues.
   For example: `SELECT tgname FROM pg_trigger WHERE NOT tgisinternal;`
3. Compare the connection pool size with the number of concurrent slow statements; pool
   exhaustion turns slow queries into queueing latency for every request.

## Remediation

- Remove or roll back the database-side change (for example drop the offending trigger or
  restore the index) after approval from the database owner.
- Temporarily shed non-critical write load if the database is saturated.

## Prevention

- Alert on database statement latency and lock waits directly.
- Record schema and database configuration changes as deployments.
