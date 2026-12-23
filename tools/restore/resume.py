"""Test a candidate image and an older API in isolated Docker networks."""

import base64
import os
import secrets
import subprocess
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path

from drill import (
    HERE,
    PREVIOUS,
    TARGET,
    dump,
    require,
    restore,
    run,
    server,
    source,
    sql,
)

IMAGE = os.environ["RESTORE_IMAGE"]


def main():
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        run(
            "tar",
            "-xf",
            "-",
            "-C",
            root,
            data=run("git", "archive", PREVIOUS["v1.37.0"], "api", "db/mappings"),
        )
        (root / "db").rename(root / "api" / "db")
        (root / "receiver").mkdir()
        owner_pw = secrets.token_hex(32)
        dispatcher_pw = secrets.token_hex(32)
        values = {
            name: secrets.token_hex(32)
            for name in (
                "JWT_SECRET",
                "SENTRY_TOKEN_PEPPER",
                "SENTRY_PUBSUB_HMAC_KEY",
                "FIXTURE_PASSWORD",
                "FIXTURE_SECRET",
            )
        }
        values.update(
            SENTRY_ENCRYPTION_KEY=base64.urlsafe_b64encode(
                secrets.token_bytes(32)
            ).decode(),
            COMMAND_KEY=str(uuid.uuid4()),
            NEXT_KEY=str(uuid.uuid4()),
            REDIS_URL="redis://127.0.0.1:6379/0",
            PYTHONPATH="/app",
            SENTRY_INBOUND_MAPPINGS_DIR="/app/db/mappings",
        )
        env = root / "test.env"

        def offline_host():
            host = server(stack, owner_pw)
            redis = (
                run(
                    "docker",
                    "run",
                    "--rm",
                    "-d",
                    "--network",
                    "container:" + host,
                    "--tmpfs",
                    "/data",
                    "redis:7-alpine",
                )
                .decode()
                .strip()
            )
            stack.callback(run, "docker", "stop", "-t", "2", redis)
            return host

        def setup(host, name):
            sql(host, "postgres", "CREATE DATABASE " + name + " OWNER warehouse_owner")
            for path in ("schema.sql", "seed-apartment-lab.sql"):
                sql(host, name, source(TARGET, path))
            sql(
                host,
                name,
                "UPDATE users SET password_hash=crypt('"
                + values["FIXTURE_PASSWORD"]
                + "',gen_salt('bf')), must_change_password=false WHERE username='admin'",
            )

        def exercise(host, name, phase):
            values["DATABASE_URL"] = (
                f"postgresql://warehouse_owner:{owner_pw}@127.0.0.1/{name}"
            )
            values["DISPATCHER_DATABASE_URL"] = (
                f"postgresql://sentry_dispatcher:{dispatcher_pw}@127.0.0.1/{name}"
            )
            env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
            # Only the older API case overrides the freshly built candidate.
            mounts = (
                [
                    "-v",
                    f"{root}/api:/app:ro",
                ]
                if phase == "old"
                else []
            )
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "container:" + host,
                    "--user",
                    f"{os.getuid()}:{os.getgid()}",
                    "--env-file",
                    env,
                    *mounts,
                    "-v",
                    f"{root}/receiver:/receiver",
                    "-v",
                    f"{HERE}/runtime.py:/runtime.py:ro",
                    "-w",
                    "/app",
                    IMAGE,
                    "python",
                    "-B",
                    "/runtime.py",
                    phase,
                ],
                check=True,
            )

        src, dst = offline_host(), offline_host()
        setup(src, "old_writer")
        exercise(src, "old_writer", "old")
        setup(src, "legacy")
        exercise(src, "legacy", "legacy")
        setup(src, "original")
        role_script = (
            b"\\set sentry_dispatcher_password "
            + dispatcher_pw.encode()
            + b"\n"
            + source(TARGET, "role-dispatcher.sql")
        )
        sql(src, "original", role_script, admin=True)
        sql(
            src,
            "original",
            """INSERT INTO notification_webhooks
            (warehouse_id,channel_kind,url,event_filter,enabled,created_by,external_id)
            SELECT 1,'teams','synthetic',ARRAY[ev],active,'fixture',gen_random_uuid()
            FROM (VALUES ('dispatcher.dlq_growth',true), ('dispatcher.dlq_growth',false),
                         ('backorder.opened',true)) AS t(ev,active)""",
        )
        exercise(src, "original", "before")
        # The first restore must fail atomically if a grantee is missing.
        sql(dst, "postgres", "CREATE DATABASE missing_role OWNER warehouse_owner")
        backup = dump(src, "original", "-Fc")
        failed = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                dst,
                "pg_restore",
                "--exit-on-error",
                "--single-transaction",
                "-U",
                "postgres",
                "-d",
                "missing_role",
            ],
            input=backup,
            capture_output=True,
            check=False,
        )
        require(
            failed.returncode != 0
            and b'role "sentry_dispatcher" does not exist' in failed.stderr,
            "Expected missing dispatcher role to block recovery",
        )
        require(
            sql(
                dst,
                "missing_role",
                "SELECT count(*) FROM pg_tables WHERE schemaname='public'",
            )
            == "0",
            "Failed restore left partial tables",
        )
        print("Missing dispatcher role rejected. No partial tables.")
        sql(dst, "postgres", "CREATE ROLE sentry_dispatcher LOGIN")
        restore(src, dst, "original", "recovered", backup=backup)
        sql(src, "postgres", "ALTER DATABASE original ALLOW_CONNECTIONS false")
        require(
            sql(
                src,
                "postgres",
                "SELECT count(*) FROM pg_stat_activity WHERE datname='original'",
            )
            == "0",
            "Old source still has open sessions",
        )
        sql(dst, "recovered", role_script, admin=True)
        exercise(dst, "recovered", "after")


if __name__ == "__main__":
    main()
