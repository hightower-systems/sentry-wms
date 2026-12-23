# Database Migrations

This directory contains database migration files.
Migrations will be added as the schema evolves.

Every schema change needs both a new migration and the matching edit to
`db/schema.sql`. CI upgrades the v1.5.1 schema through migrations 029 and later
and fails if the result differs from a fresh `db/schema.sql`. To run the same
check against a disposable PostgreSQL 16 server:

```sh
export PGHOST=localhost PGUSER=sentry PGPASSWORD=sentry
python3 .github/scripts/schema_upgrade_check.py
```

It creates two temporary databases and drops them when it finishes. Column
order, function comments and `COMMENT ON` text are ignored. Names, constraints,
defaults, indexes, triggers, sequence ownership, privileges and function code
are not. If it reports drift, add a new migration or correct `db/schema.sql`;
do not edit a released migration.
