---
id: database-slowdown
title: Database query or write slowdown
services: ["*"]
---
# Database query or write slowdown

## Symptoms

- Latency alerts on services that use the database, often with errors unchanged at first.
- Traces show database spans dominating request duration.
- Timeouts or pool-acquisition errors appear once requests queue behind slow statements.
- No application deployment correlates with the onset, or a deploy added a slow query.

## Diagnosis

1. Check `pg_stat_activity` (or the equivalent) for long-running statements, lock waits and
   connection saturation.
2. Look for database-side changes that are not tracked as application releases: dropped or
   missing indexes, triggers, configuration changes, vacuum/backup jobs, storage or network
   latency to the database.
3. If a release preceded the onset, check its diff for new queries, removed filters or N+1
   query patterns.
4. Compare the connection pool size with the number of concurrent slow statements; pool
   exhaustion turns slow queries into queueing latency for every request.

## Remediation

- Remove or roll back the database-side change after approval from the database owner, or roll
  back the release that introduced the query (see `deployment-rollback`).
- Temporarily shed non-critical load if the database is saturated.

## Prevention

- Alert on database statement latency and lock waits directly.
- Record schema and database configuration changes as deployments.
