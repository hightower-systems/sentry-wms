# Merchant isolation and emergency recovery

Use a separate deployment for each independent merchant. Warehouse permissions
scope operations within a merchant. Two merchants can have the same warehouse
ID, usernames, bin codes and SKUs.

## Before an incident

- Give each merchant its own application and worker identities, PostgreSQL
  database and roles, broker, Redis, object storage and backup destination.
  Separate the networks and credentials. Keep test and production separate.
- Issue distinct JWT signing secrets, machine token peppers, vault keys and
  signing material. Record the merchant, environment and key version for each
  backup. Protect the recovery keys separately from the encrypted backup.
- Grant backup writers only the access needed to create backups. Limit restore
  and key access to designated recovery operators for the approved merchant
  and recovery window. Log approvals, reads, key use, destination and outcome
  outside the restored database. Remove temporary access after the exercise.
- Keep a current access and revocation record outside the backup. Include user
  and machine grants, identity provider changes, connector and webhook status,
  and external delivery checkpoints. Avoid recording credential values.

## Isolate one merchant

1. Confirm the merchant and environment against the deployment inventory.
   Record the last known good time. Block affected ingress and outbound sends,
   pause schedulers, workers, publishers and dispatchers, and quarantine
   pending work. Preserve in-flight job IDs and the original queue.
2. Revoke affected tokens, disable accounts and suspend related provider
   credentials. Verify committed state from a separate connection. Check
   denial on every API instance. An already authorized operation can finish
   after revocation. Reconcile its outcome before retrying.
3. Confirm unaffected deployments still accept their own requests and reject
   the affected identities. Check a known stock balance and queue on each.

## Restore while traffic is blocked

1. Verify backup ownership, integrity, recovery point and key version. Restore
   into a fresh isolated database with no running application or outbound
   processes. Retain the original environment for evidence. Use an empty
   broker and keep the old queue quarantined.
2. Compare the restored merchant, warehouse and item identities to an
   independent record. Check stock on hand, allocations, count holds, open
   receipts, audit history and event checkpoints. Account for changes since
   the backup. Escalate discrepancies before reopening stock writes.
3. A backup predating a revocation can restore an active identity. Reapply
   current restrictions before startup. Keep restored users and machine
   grants disabled until reviewed. Leave subscriptions paused. If current
   access records are unavailable, keep access closed and provision only
   newly approved identities through a trusted recovery channel.
4. Replace affected signing material and credentials. Preserve access to
   required historical vault keys under recovery controls until encrypted
   records have been reissued or migrated and verified. Changing an
   environment variable alone does not re-encrypt stored values. See
   [token pepper rotation](token-pepper-rotation.md) and
   [webhook secret recovery](webhook-secret-compromise.md).

## Reopen in stages

Start an isolated API first. Test old passwords, sessions and tokens for
denial. Verify replacement identities can perform only approved operations.
Check another merchant's identities are denied. Restore ingress only after
these checks pass. Resume outbound work by integration after reconciling
provider receipts and [event cursors](event-commit-order.md). Never resend
an uncertain payment, label purchase or shipment based on a missing local
result. Record the recovery point, time to restore, exclusions and sign-off.

If verification fails, block traffic again, preserve both environments and
return to the last verified recovery point in a fresh target. Keep revocations
in force throughout rollback.
