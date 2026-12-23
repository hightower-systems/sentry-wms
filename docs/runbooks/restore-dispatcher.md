# Restore receiving and outbound delivery

Use this checklist before allowing writes or starting a dispatcher after a
restore. Keep the recovery database isolated from real destinations until
each outstanding operation has a known disposition.

## Stop and inventory

1. Stop all writers, schedulers, publishers and dispatchers on every host.
   Disable automatic restarts of the old stack. Keep the old database
   inaccessible to replacement clients. Record the cutover time, code
   revision, applied migrations and checksums, consumer cursors and
   client versions.
2. Preserve a full backup and the matching encryption keys separately.
   A database dump includes grants but omits cluster roles. Provision
   the required owner and service roles on the recovery cluster before
   restoring. Use a new empty database and a full custom-format backup.
   Use `pg_restore --exit-on-error --single-transaction`. Preserve the
   source and any failed restore for investigation.
3. Apply outstanding migrations in order. If 080 refuses duplicates,
   retain both observations and reconcile the physical count and any
   related adjustments. If 082 refuses active short picks, reconcile
   custody and the disputed bins before retrying. Never mark tasks
   complete just to unblock a migration.

## Reconcile before restarting

Use a read-only account with access to operational records. Check stock
and allocations per warehouse, bin, item and lot against the frozen source.
Include outstanding picks, count holds, reopened reservations and physical
returns. Review these queries on the upgraded database.

```sql
SELECT subscription_id, event_id, attempt_number, status
FROM webhook_deliveries WHERE status IN ('pending','in_flight','dlq')
ORDER BY subscription_id, event_id, attempt_number;

SELECT subscription_id, last_delivered_event_id FROM webhook_subscriptions;
SELECT consumer_group_id, last_cursor FROM consumer_groups;
SELECT count(*) FROM receiving_commands WHERE response IS NULL;
SELECT count(*) FROM dockd_idempotency WHERE response_body IS NULL;
```

A cursor alone cannot establish what a receiver applied. Compare unresolved
events against its durable records, including events committed after the
backup. Inquire about ambiguous shipment and payment outcomes. Never issue
another external operation based only on a missing acknowledgement.

The dispatcher resets in-flight attempts to pending on startup. A crash
after acceptance can cause a second send. Confirm that the receiver records
each event ID within the correct source and subscription atomically with
its effect and acknowledges matching retries without repeating the effect.
If the same ID has different content, or deduplication cannot be confirmed,
keep delivery paused and investigate. Avoid reusing IDs from an older
backup while downstream systems retain newer events.

## Client order and rollback boundary

- Upgrade the schema and API before enabling keyed clients. The v1.37 API
  rejects `idempotency_key`. Older unkeyed clients can submit a receipt
  but lack retry protection. After a timeout, investigate before resubmitting.
- For an authorized retry, preserve the original PO, key and payload.
  Validate the response and receipt ID against the original result.
  A conflict requires investigation. A key created after the restored
  snapshot may be absent, so reconcile later writes before allowing retries.
- Before new writes, a verified matching backup and old application can be
  restored together if no external outcomes would be lost. Once any new
  operation, physical movement or delivery occurs, stop and reconcile the
  difference first. Keep writers that cannot interpret holds or outstanding
  keyed commands offline.

## Start once

For installations using `sentry_dispatcher`, reapply `db/role-dispatcher.sql`
against the restored database with the existing password from the secret
store. The script sets the cluster role password. Coordinate any change
across databases. Check that the role can read `dispatcher_alert_destinations`
without direct access to the notification table or write access to secrets.

Start one dispatcher only after fencing the previous process. Verify a
known event reaches the intended receiver, its cursor advances, the
receiver reports one effect, and the worker and health checks report no
permission errors. Stop again if any of these checks fail.

## Release check

Before promoting a revision, require a passing **Verify database and dispatcher recovery**
job from the **Upgrade and recovery** workflow on that exact commit. The
workflow runs on pushes (including tags), pull requests and manual dispatch.
Configure the repository's release rules to require the check. Adding a
workflow alone does not prevent a manual release.

To rehearse locally, use a full clone containing v1.32.0 and v1.37.0,
a local Linux Docker engine, Git and Python 3.11 or newer. Run from the
repository root in Bash.

```bash
(
  set -euo pipefail
  python3 -Bu tools/restore/drill.py
  RESTORE_IMAGE=$(docker build --quiet --file api/Dockerfile .)
  export RESTORE_IMAGE
  python3 -Bu tools/restore/resume.py
)
```

The scripts create isolated PostgreSQL and Redis containers without
published ports. They use disposable synthetic data. No application
database URL or production credential is needed. The database drill checks
the current schema and two historical migration paths. The older path
reports two expected column comments from 079 and 081. A changed migration
inventory fails before creating a database. For each new migration,
review its ordering and add its SHA-256 and filename to
`tools/restore/migrations.sha256`. Preserve published files.

The runtime drill exercises a non-superuser database owner and a dedicated
dispatcher. It intentionally omits the dispatcher role on the first restore,
checks for an atomic failure, then restores the same archive into a new
database with the missing role provisioned. It also tests old API source
with the current dependencies. The receiver uses a local ledger in place
of HTTP. No physical scanner, network delivery, or real external service
is tested. Check those separately before cutover.
