"""Run from a local public Git clone. Only disposable offline PostgreSQL containers."""

import difflib
import re
import secrets
import subprocess as sp
import time
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TARGET = "candidate"
PREVIOUS = {
    "v1.32.0": "1d6ec04bcbcbb1d36e07b7633b4132d7673a7c98",
    "v1.37.0": "9eac4653f6a74fc0631492cdbca23a0e8a45f3dd",
}
RELEASES = [*PREVIOUS, TARGET]
IMAGE = "postgres:16"


def run(*args, data=None):
    return sp.run(args, input=data, check=True, stdout=sp.PIPE).stdout


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def source(rev, path):
    if rev == TARGET:
        return (ROOT / "db" / path).read_bytes()
    return run("git", "show", f"{PREVIOUS[rev]}:db/{path}")


def server(stack, password=None):
    cid = (
        run(
            "docker",
            "run",
            "--rm",
            "-d",
            "--network",
            "none",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "-e",
            "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
            "-e",
            "POSTGRES_PASSWORD=" + secrets.token_hex(32),
            IMAGE,
        )
        .decode()
        .strip()
    )
    stack.callback(run, "docker", "stop", "-t", "2", cid)
    for _ in range(60):
        if (
            sp.call(
                [
                    "docker",
                    "exec",
                    cid,
                    "pg_isready",
                    "-q",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "postgres",
                ]
            )
            == 0
        ):
            password = password or secrets.token_hex(32)
            sql(
                cid,
                "postgres",
                f"CREATE ROLE warehouse_owner LOGIN PASSWORD '{password}'",
            )
            return cid
        time.sleep(1)
    raise RuntimeError("Postgres startup failed")


def sql(host, db, query, reject=None, *, admin=False):
    user = "postgres" if admin or db == "postgres" else "warehouse_owner"
    proc = sp.run(
        [
            "docker",
            "exec",
            "-i",
            host,
            "psql",
            "-XqAt",
            "-U",
            user,
            "-d",
            db,
            "-v",
            "ON_ERROR_STOP=1",
        ],
        check=False,
        input=query if isinstance(query, bytes) else query.encode(),
        capture_output=True,
    )
    if reject:
        require(
            proc.returncode == 3 and reject in proc.stderr.decode(),
            proc.stderr.decode(),
        )
    elif proc.returncode:
        raise RuntimeError(proc.stderr.decode())
    return proc.stdout.decode().strip()


def dump(host, db, *flags):
    return run("docker", "exec", host, "pg_dump", "-U", "postgres", "-d", db, *flags)


def schema(host, db):
    # ALTER TABLE appends columns, so compare column definitions by name.
    s = dump(host, db, "--schema-only").decode()
    s = re.sub(r"^\\(?:un)?restrict .*$", "", s, flags=re.MULTILINE)
    # PostgreSQL 16 expands text[] casts on literal varchar arrays on restore.
    literal = r"'[a-zA-Z0-9_-]+'::character varying"

    def expand(match):
        return (
            "ARRAY["
            + ", ".join("(" + x + ")::text" for x in match[1].split(", "))
            + "]"
        )

    s = re.sub(
        r"\(ARRAY\[(" + literal + r"(?:, " + literal + r")*)\]\)::text\[\]", expand, s
    )

    def ordered(m):
        return m[1] + ",\n".join(sorted(m[2].split(",\n"))) + m[3]

    return re.sub(
        r"(CREATE TABLE public\.\w+ \(\n)(.*?)(\n\);)", ordered, s, flags=re.DOTALL
    )


def compare(a, b):
    if a != b:
        raise RuntimeError(
            "\n".join(list(difflib.unified_diff(a.splitlines(), b.splitlines()))[:45])
        )


def restore(src, dst, db, name, *, backup=None):
    if backup is None:
        backup = dump(src, db, "-Fc")
    sql(dst, "postgres", f"CREATE DATABASE {name} OWNER warehouse_owner")
    run(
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
        name,
        data=backup,
    )
    compare(schema(src, db), schema(dst, name))

    def records(host, database):
        lines = dump(host, database, "--column-inserts").decode().splitlines()
        return "\n".join(
            sorted(
                x
                for x in lines
                if x.startswith(("INSERT INTO ", "SELECT pg_catalog.setval"))
            )
        )

    require(records(src, db) == records(dst, name), "Restored rows or sequences differ")
    print(name, "restored, schema + rows + sequences matched")


def inventory():
    revisions = {}
    for ref in RELEASES:
        if ref == TARGET:
            paths = sorted(p.name for p in (ROOT / "db/migrations").glob("*.sql"))
        else:
            paths = (
                run(
                    "git",
                    "ls-tree",
                    "-r",
                    "--name-only",
                    PREVIOUS[ref] + ":db/migrations",
                )
                .decode()
                .splitlines()
            )
        files = {
            p: sha256(source(ref, "migrations/" + p)).hexdigest()
            for p in paths
            if p.endswith(".sql")
        }
        revisions[ref] = files
        print(ref, len(files), "SQL files")
    pinned = dict(
        line.split("  ")[::-1]
        for line in (HERE / "migrations.sha256").read_text().splitlines()
    )
    require(
        pinned == revisions[TARGET],
        "Migration inventory drift. Review new migrations and their checksums.",
    )
    return revisions


def main():
    versions = inventory()
    with ExitStack() as stack:
        src, dst = server(stack), server(stack)
        print(sql(src, "postgres", "SHOW server_version"))
        for i, ref in enumerate([TARGET, *RELEASES[:2]]):
            db = f"source{i}"
            sql(src, "postgres", f"CREATE DATABASE {db} OWNER warehouse_owner")
            for path in ("schema.sql", "seed-apartment-lab.sql"):
                sql(src, db, source(ref, path))
            sql(src, db, (HERE / "fixture.sql").read_bytes())

            def reconcile(host, name, lines=1):
                compare(
                    f"50|2|2|{lines}|1|1|1|1",
                    sql(host, name, (HERE / "reconcile.sql").read_bytes()),
                )

            reconcile(src, db)
            old, new = versions[ref], versions[TARGET]
            require(old.items() <= new.items(), "published migration changed")
            pending = sorted(new.keys() - old.keys())
            if ref == TARGET:
                baseline = schema(src, db)
            else:
                restore(src, dst, db, f"before{i}")
                reconcile(dst, f"before{i}")
            for index, p in enumerate(pending):
                migration = source(TARGET, "migrations/" + p)
                if p.startswith("080_"):
                    sql(
                        src,
                        db,
                        "INSERT INTO cycle_count_lines(count_id,item_id,expected_quantity,counted_quantity) SELECT count_id,item_id,50,48 FROM cycle_count_lines",
                    )
                    sql(
                        src,
                        db,
                        migration,
                        'could not create unique index "uq_cycle_count_lines_count_item"',
                    )
                    reconcile(src, db, 2)
                    require(
                        sql(
                            src,
                            db,
                            "SELECT count(*) FROM pg_constraint WHERE conname='uq_cycle_count_lines_count_item'",
                        )
                        == "0",
                        "080 partial constraint",
                    )
                    restore(src, dst, db, "quarantine")
                    reconcile(dst, "quarantine", 2)
                    print(
                        "080 rejected duplicates. Both lines preserved. Restarting from clean pre-drill backup."
                    )
                    db = "recovered"
                    restore(dst, src, f"before{i}", db)
                    for prior in pending[:index]:
                        sql(src, db, source(TARGET, "migrations/" + prior))
                sql(src, db, migration)
                print(ref, "applied", p)
            actual = schema(src, db)
            if ref == "v1.32.0":
                # Only these two documented metadata additions are expected.
                for column in ("items.mpn", "sales_orders.status"):
                    marker = f"--\n-- Name: COLUMN {column}; Type: COMMENT; Schema: public; Owner: warehouse_owner\n--\n\n"
                    start = actual.index(marker)
                    end = actual.index("\n\n\n", start) + 3
                    print("Metadata delta: added comment on", column)
                    actual = actual[:start] + actual[end:]
            compare(baseline, actual)
            reconcile(src, db)
            compare(
                "false",
                sql(
                    src,
                    db,
                    "SELECT value FROM app_settings WHERE key='allow_over_receiving'",
                ),
            )
            sql(
                src,
                db,
                "UPDATE inventory SET quantity_count_hold=2,quantity_allocated=2 WHERE item_id=2 AND bin_id=4",
            )
            restore(src, dst, db, f"after{i}")
            reconcile(dst, f"after{i}")
            compare(
                "2|2",
                sql(
                    dst,
                    f"after{i}",
                    "SELECT quantity_count_hold,quantity_allocated FROM inventory WHERE item_id=2 AND bin_id=4",
                ),
            )
            print(ref, "PASS")


if __name__ == "__main__":
    main()
