#!/usr/bin/env python3
"""Compare an upgraded v1.5.1 schema with a fresh install (#217).

Builds two throwaway databases on the server named by the usual libpq
variables (PGHOST, PGPORT, PGUSER, PGPASSWORD):

  upgraded  db/schema.sql as shipped in v1.5.1, then every migration from
            029 on, in filename order
  fresh     the current db/schema.sql

Both are dumped with `pg_dump --schema-only` and the dumps are compared. A
difference means an operator who upgrades and one who installs from scratch
end up with different databases. Both databases are dropped afterwards.

Only these differences are ignored:

  * Column order in CREATE TABLE. ALTER TABLE ADD COLUMN always appends.
  * `--` comments in SQL and PL/pgSQL function bodies.
  * COMMENT ON text.
  * pg_dump's per-run \\restrict token.

Everything else counts, including object names, defaults, constraints,
indexes, triggers, sequence ownership, privileges and function code. There
is deliberately no allowlist: fix drift with a new migration or a
db/schema.sql correction. Rows seeded by migrations are not compared.

Exit status: 0 match, 1 drift, 2 the comparison could not be completed.
"""

import argparse
import difflib
import os
import re
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
# The commit tag v1.5.1 points at. Pinned so a moved tag cannot change the
# baseline.
BASELINE_COMMIT = "f01f6e4c2736d3a1224e379272036ca910fee0b4"
FIRST_MIGRATION = 29

_TOKEN = re.compile(
    r"""
      (?P<line_comment>--[^\n]*)
    | (?P<block_comment>/\*)
    | (?P<estring>(?<![\w$])[eE]'(?:[^'\\]|\\.|'')*')
    | (?P<string>'(?:[^']|'')*')
    | (?P<ident>"(?:[^"]|"")*")
    | (?P<dollar>(?<![\w$])\$(?:[A-Za-z_]\w*)?\$)
    """,
    re.VERBOSE | re.DOTALL,
)
_BLOCK_EDGE = re.compile(r"/\*|\*/")
_CREATE_TABLE = re.compile(r"^CREATE (?:UNLOGGED )?TABLE [^\n]*\($", re.MULTILINE)
_FUNCTION = re.compile(r"^CREATE (?:FUNCTION|PROCEDURE) ", re.MULTILINE)
_FUNCTION_BODY = re.compile(
    r"^    LANGUAGE (?P<language>\S+)[^\n]*\n(?:    [^\n]*\n)*?"
    r"    AS (?P<tag>\$\w*\$)",
    re.MULTILINE,
)
_RESTRICT = re.compile(r"^\\(?:un)?restrict [^\n]*\n", re.MULTILINE)


class CheckError(Exception):
    """The comparison could not be completed."""


def _tokens(sql, start=0):
    """Yield (kind, start, end) for each comment and quoted span."""
    pos = start
    while match := _TOKEN.search(sql, pos):
        kind, end = match.lastgroup, match.end()
        if kind == "block_comment":  # these nest
            depth = 1
            while depth:
                edge = _BLOCK_EDGE.search(sql, end)
                if not edge:
                    raise CheckError("unterminated block comment in dump")
                depth += 1 if edge.group() == "/*" else -1
                end = edge.end()
        elif kind == "dollar":
            close = sql.find(match.group(), end)
            if close < 0:
                raise CheckError("unterminated dollar quote in dump")
            end = close + len(match.group())
        yield kind, match.start(), end
        pos = end


def strip_line_comments(sql):
    """Remove `--` comments, leaving quoted text untouched."""
    out, pos = [], 0
    for kind, start, end in _tokens(sql):
        if kind != "line_comment":
            continue
        # Drop the padding before the comment, and the whole line if the
        # comment was all it held.
        while start > pos and sql[start - 1] in " \t":
            start -= 1
        if (start == 0 or sql[start - 1] == "\n") and sql[end : end + 1] == "\n":
            end += 1
        out.append(sql[pos:start])
        pos = end
    out.append(sql[pos:])
    return "".join(out)


def _strip_function_comments(dump):
    out, pos = [], 0
    while function := _FUNCTION.search(dump, pos):
        body = _FUNCTION_BODY.search(dump, function.end())
        following = _FUNCTION.search(dump, function.end())
        if not body or (following and following.start() < body.start()):
            # No dollar-quoted body (BEGIN ATOMIC, C): compare as dumped.
            out.append(dump[pos : function.end()])
            pos = function.end()
            continue
        close = dump.index(body.group("tag"), body.end())
        text = dump[body.end() : close]
        if body.group("language") in ("plpgsql", "sql"):
            text = strip_line_comments(text)
        out += [dump[pos : body.end()], text]
        pos = close
    out.append(dump[pos:])
    return "".join(out)


def _split_columns(sql, start):
    """Split a CREATE TABLE list; return (entries, index of closing paren)."""
    quoted = {begin: end for _, begin, end in _table_tokens(sql, start)}
    entries, depth, pos, entry = [], 0, start, start
    while pos < len(sql):
        if pos in quoted:
            pos = quoted[pos]
            continue
        char = sql[pos]
        if char == ")" and depth == 0:
            entries.append(sql[entry:pos].strip())
            return [e for e in entries if e], pos
        if char == "," and depth == 0:
            entries.append(sql[entry:pos].strip())
            entry = pos + 1
        depth += (char in "([") - (char in ")]")
        pos += 1
    raise CheckError("unterminated CREATE TABLE in dump")


def _table_tokens(sql, start):
    # pg_dump ends every CREATE TABLE before the next object header.
    end = sql.find("\n\n\n--\n-- Name: ", start)
    return _tokens(sql if end < 0 else sql[:end], start)


def _sort_columns(dump):
    out, pos = [], 0
    while table := _CREATE_TABLE.search(dump, pos):
        entries, close = _split_columns(dump, table.end())
        out.append(dump[pos : table.end()])
        out += [f"\n    {entry}," for entry in sorted(entries)]
        out.append("\n")
        pos = close
    out.append(dump[pos:])
    return "".join(out)


def normalize(dump):
    return _sort_columns(_strip_function_comments(_RESTRICT.sub("", dump)))


def schema_diff(upgraded, fresh):
    return list(
        difflib.unified_diff(
            normalize(upgraded).splitlines(),
            normalize(fresh).splitlines(),
            "upgraded (v1.5.1 + migrations)",
            "fresh (db/schema.sql)",
            lineterm="",
            n=4,
        )
    )


def run(*command):
    try:
        result = subprocess.run(command, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise CheckError(f"{command[0]} is not installed") from exc
    if result.returncode:
        raise CheckError(f"{command[0]} failed:\n{result.stderr.strip()}")
    return result.stdout


def psql(database, *args):
    return run("psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", database, *args)


def dump_schema(database):
    return run("pg_dump", "--schema-only", "--no-comments", "-d", database)


@contextmanager
def temporary_database(label, template="template0"):
    # The random name means an existing database is never touched.
    name = f"schema_check_{label}_{uuid.uuid4().hex[:12]}"
    admin = os.environ.get("PGDATABASE", "postgres")
    psql(admin, "-c", f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    try:
        yield name
    finally:
        psql(admin, "-c", f'DROP DATABASE "{name}"')


def find_migrations(directory):
    selected = []
    for path in sorted(directory.glob("*.sql")):
        match = re.match(r"(\d{3})_", path.name)
        if not match:
            raise CheckError(f"migration without a three-digit prefix: {path.name}")
        if int(match.group(1)) >= FIRST_MIGRATION:
            selected.append(path)
    if not selected:
        raise CheckError(f"no migrations from {FIRST_MIGRATION:03} on in {directory}")
    return selected


def baseline_schema():
    try:
        return run("git", "-C", str(REPO), "show", f"{BASELINE_COMMIT}:db/schema.sql")
    except CheckError as exc:
        raise CheckError(
            f"{exc}\nThe v1.5.1 baseline is not in this clone. Fetch it with:\n"
            "  git fetch --no-tags --depth=1 "
            f"https://github.com/hightower-systems/sentry-wms.git {BASELINE_COMMIT}"
        ) from exc


def check(baseline_file, migrations_dir, schema_file):
    migrations = find_migrations(migrations_dir)
    with temporary_database("upgraded") as upgraded, temporary_database("fresh") as fresh:
        psql(upgraded, "-f", str(baseline_file))
        for path in migrations:
            print(f"applying {path.name}", flush=True)
            psql(upgraded, "-f", str(path))
        psql(fresh, "-f", str(schema_file))
        return schema_diff(dump_schema(upgraded), dump_schema(fresh))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--baseline", type=Path, help="default: v1.5.1 from git")
    parser.add_argument("--migrations", type=Path, default=REPO / "db" / "migrations")
    parser.add_argument("--schema", type=Path, default=REPO / "db" / "schema.sql")
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory() as scratch:
            baseline = args.baseline
            if baseline is None:
                baseline = Path(scratch) / "baseline.sql"
                baseline.write_text(baseline_schema(), encoding="utf-8")
            diff = check(baseline, args.migrations, args.schema)
    except CheckError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if diff:
        print("\n".join(diff))
        print(
            "\nERROR: upgrading from v1.5.1 does not produce the db/schema.sql "
            "schema.\nLines marked - exist only after an upgrade, + only on a "
            "fresh install."
        )
        return 1
    print("OK: the upgraded schema matches db/schema.sql")
    return 0


if __name__ == "__main__":
    sys.exit(main())
