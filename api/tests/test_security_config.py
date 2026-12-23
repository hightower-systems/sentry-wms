"""Infrastructure-level security regression tests.

These tests assert properties of static config files (Dockerfile,
nginx.conf.template, docker-compose.yml, .env.example, SECURITY.md, seed SQL)
so that fixes to
CRITICAL security findings cannot silently regress.

Each test references the V-id from the Phase 6 audit report.

Run these from a host checkout. The api container only mounts ``./api``
(or nothing at all in production), so the repo-root files these tests
inspect are not reachable from inside the container. The module-level
``pytestmark`` below skips the whole file when that is the case.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    not (REPO_ROOT / "docker-compose.yml").exists(),
    reason="repo-root config files not available (running inside container?)",
)


def _read(path: str) -> str:
    return (REPO_ROOT / path).read_text()


# ---------------------------------------------------------------------------
# V-001 -- Fernet master key must not ship as a default in docker-compose.yml
# ---------------------------------------------------------------------------


class TestV001_FernetKeyNotHardcoded:
    def test_no_default_fernet_value(self):
        compose = _read("docker-compose.yml")
        # The specific committed value must be gone from HEAD.
        assert "CrFAoVpcrJdjJoxrC4vv8RNL0r965VZ4TKkMcD2Zy4k=" not in compose
        # Strict-fail form must be used.
        assert "${SENTRY_ENCRYPTION_KEY:?" in compose

    def test_prod_compose_also_strict(self):
        prod = _read("docker-compose.prod.yml")
        assert "${SENTRY_ENCRYPTION_KEY:?" in prod

    def test_env_example_documents_key(self):
        example = _read(".env.example")
        assert "SENTRY_ENCRYPTION_KEY=" in example


# ---------------------------------------------------------------------------
# V-040 -- API and admin ports bound to loopback by default
# ---------------------------------------------------------------------------


class TestV040_LoopbackOnlyByDefault:
    def test_api_port_binds_loopback(self):
        compose = _read("docker-compose.yml")
        # Must not expose 5000 on all interfaces. The bind host is
        # parametrized via API_BIND_HOST (#64); production deployments
        # that do not set the variable still resolve to 127.0.0.1 via
        # the ${VAR:-127.0.0.1} default. A bare "5000:5000" would be
        # a V-040 regression.
        assert '"5000:5000"' not in compose, (
            "docker-compose.yml binds the API port on all interfaces; "
            "use ${API_BIND_HOST:-127.0.0.1}:5000:5000 (V-040)"
        )
        assert '"${API_BIND_HOST:-127.0.0.1}:5000:5000"' in compose

    def test_admin_port_binds_loopback(self):
        compose = _read("docker-compose.yml")
        assert '"8080:8080"' not in compose, (
            "docker-compose.yml binds the admin port on all interfaces; "
            "use ${ADMIN_BIND_HOST:-127.0.0.1}:8080:8080 (V-040)"
        )
        assert '"${ADMIN_BIND_HOST:-127.0.0.1}:8080:8080"' in compose

    def test_db_port_still_loopback(self):
        # The database port was already loopback-bound pre-V-040. Regression guard.
        compose = _read("docker-compose.yml")
        assert '"127.0.0.1:5432:5432"' in compose


# ---------------------------------------------------------------------------
# V-042 -- pip-audit and npm audit run in CI
# ---------------------------------------------------------------------------


class TestV042_DependencyAuditInCI:
    def test_audit_workflow_exists(self):
        workflow = _read(".github/workflows/audit.yml")
        assert "pip-audit" in workflow
        assert "npm audit" in workflow

    def test_pip_audit_is_strict(self):
        # Require successful dependency collection and an unfiltered scan.
        workflow = _read(".github/workflows/audit.yml")
        assert "--strict" in workflow
        assert "--ignore-vuln" not in workflow

    def test_npm_audit_fails_on_high(self):
        """Every npm job must route through the gate that blocks high/critical.

        This used to assert the literal ``--audit-level=high``. npm audit has
        no ``--ignore-vuln``, so accepting a single unreachable advisory meant
        either dropping the gate entirely or wrapping it; the wrapper is
        ``npm_audit_gate.py``. Assert the wiring here and the enforcement
        rules in TestNpmAuditGate below, so the gate cannot be quietly
        replaced by a weaker command.
        """
        workflow = _read(".github/workflows/audit.yml")
        assert "npm_audit_gate.py" in workflow
        # One invocation per npm job: admin, mobile prod tree, mobile full tree.
        assert workflow.count("npm_audit_gate.py") >= 3
        # The bare npm command must not be the gate any more -- a plain
        # `npm audit` without the wrapper would ignore the allowlist rules.
        assert "run: npm audit" not in workflow

    def test_covers_api_admin_mobile(self):
        workflow = _read(".github/workflows/audit.yml")
        assert "api/requirements.txt" in workflow
        assert "working-directory: admin" in workflow
        assert "working-directory: mobile" in workflow

    def test_runs_on_push_and_schedule(self):
        workflow = _read(".github/workflows/audit.yml")
        assert "push:" in workflow
        assert "schedule:" in workflow


# ---------------------------------------------------------------------------
# V-002 -- JWT_SECRET must be required via strict-fail form everywhere
# ---------------------------------------------------------------------------


class TestNpmAuditGate:
    """Enforcement rules of .github/scripts/npm_audit_gate.py.

    An allowlist is only safe if it stays narrow. These assert the three
    properties that stop it degrading into a blanket bypass: severity
    filtering, per-advisory (not per-package) acceptance, and stale-entry
    detection.
    """

    @staticmethod
    def _gate():
        import importlib.util

        path = REPO_ROOT / ".github" / "scripts" / "npm_audit_gate.py"
        spec = importlib.util.spec_from_file_location("npm_audit_gate", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _audit(*advisories):
        """Synthesise an `npm audit --json` body from (pkg, severity, ghsa)."""
        vulns: dict = {}
        for pkg, severity, ghsa in advisories:
            vulns.setdefault(pkg, {"via": []})["via"].append({
                "severity": severity,
                "title": f"{pkg} advisory",
                "url": f"https://github.com/advisories/{ghsa}",
                "range": "*",
            })
        return {"vulnerabilities": vulns}

    @pytest.mark.parametrize("case", ["clean", "error", "partial", "tool_failure", "missing_details"])
    def test_audit_requires_complete_report(self, case, monkeypatch):
        import json
        from types import SimpleNamespace

        gate = self._gate()
        counts = {"high": 0, "critical": 0, "total": 0}
        report = {"auditReportVersion": 2, "metadata": {"vulnerabilities": counts},
                  "vulnerabilities": {}}
        if case == "error":
            report = {"error": {"code": "EAI_AGAIN"}}
        elif case == "partial":
            del report["metadata"]
        elif case == "missing_details":
            counts.update(high=1, total=1)
            report["vulnerabilities"]["dep"] = {"via": ["missing"]}
        proc = SimpleNamespace(stdout=json.dumps(report), returncode=2 if case == "tool_failure" else 0)
        monkeypatch.setattr(gate.subprocess, "run", lambda *args, **kwargs: proc)
        assert gate.main() == (0 if case == "clean" else 1)

    def test_blocks_unaccepted_high_and_critical(self):
        gate = self._gate()
        data = self._audit(
            ("react-router", "high", "GHSA-aaaa-aaaa-aaaa"),
            ("left-pad", "critical", "GHSA-bbbb-bbbb-bbbb"),
        )
        blocking, accepted, _ = gate.evaluate(data, set())
        assert set(blocking) == {"GHSA-aaaa-aaaa-aaaa", "GHSA-bbbb-bbbb-bbbb"}
        assert accepted == {}

    def test_ignores_moderate_and_low(self):
        gate = self._gate()
        data = self._audit(
            ("postcss", "moderate", "GHSA-cccc-cccc-cccc"),
            ("glob", "low", "GHSA-dddd-dddd-dddd"),
        )
        blocking, _, _ = gate.evaluate(data, set())
        assert blocking == {}, "the gate runs at high; moderate/low must not block"

    def test_allowlisted_advisory_is_accepted(self):
        gate = self._gate()
        data = self._audit(("react-router", "high", "GHSA-aaaa-aaaa-aaaa"))
        blocking, accepted, stale = gate.evaluate(data, {"GHSA-aaaa-aaaa-aaaa"})
        assert blocking == {}
        assert set(accepted) == {"GHSA-aaaa-aaaa-aaaa"}
        assert stale == set()

    def test_acceptance_is_per_advisory_not_per_package(self):
        """The property that makes the allowlist safe: waiving one advisory
        must not mute a NEW one disclosed against the same package."""
        gate = self._gate()
        data = self._audit(
            ("react-router", "high", "GHSA-aaaa-aaaa-aaaa"),
            ("react-router", "high", "GHSA-9999-9999-9999"),
        )
        blocking, accepted, _ = gate.evaluate(data, {"GHSA-aaaa-aaaa-aaaa"})
        assert set(accepted) == {"GHSA-aaaa-aaaa-aaaa"}
        assert set(blocking) == {"GHSA-9999-9999-9999"}

    def test_stale_allowlist_entry_is_reported(self):
        """An id that stops being reported must surface, so a dead exception
        cannot sit there masking whatever is disclosed under it next."""
        gate = self._gate()
        blocking, accepted, stale = gate.evaluate(self._audit(), {"GHSA-eeee-eeee-eeee"})
        assert blocking == {}
        assert accepted == {}
        assert stale == {"GHSA-eeee-eeee-eeee"}

    def test_allowlist_parsing_accepts_commas_and_whitespace(self):
        gate = self._gate()
        assert gate.parse_allow("GHSA-a, GHSA-b\nGHSA-c") == {"GHSA-a", "GHSA-b", "GHSA-c"}
        assert gate.parse_allow("") == set()

    def test_workflow_allowlist_entries_are_documented(self):
        """Every AUDIT_ALLOW id must carry a comment naming why it is waived,
        which is the convention the pip-audit --ignore-vuln lines follow.

        Split with the gate's own parse_allow rather than a second copy of
        the parsing. AUDIT_ALLOW accepts comma- or whitespace-separated ids
        (parse_allow normalises both), and a local `.split()` here treated a
        comma-separated pair as one long id, then looked for a comment
        containing both ids joined by a comma. That can never match a
        per-advisory comment, so the first multi-id entry failed the check
        no matter how well it was documented. Sharing the parser means the
        two cannot drift apart again.
        """
        gate = self._gate()
        workflow = _read(".github/workflows/audit.yml")
        for match in re.finditer(r"AUDIT_ALLOW:\s*(.+)", workflow):
            for ghsa in gate.parse_allow(match.group(1)):
                assert f"# {ghsa}" in workflow, (
                    f"{ghsa} is allowlisted with no comment explaining why it "
                    "does not apply"
                )


# ---------------------------------------------------------------------------
# V-002 -- JWT_SECRET must be required via strict-fail form everywhere
# ---------------------------------------------------------------------------


class TestV002_JwtSecretStrict:
    def test_docker_compose_strict(self):
        compose = _read("docker-compose.yml")
        # Historical defaults must not reappear.
        assert "dev-secret-change-in-production" not in compose
        assert "dev-jwt-secret-do-not-use-in-production" not in compose
        # Strict-fail form must be used.
        assert "${JWT_SECRET:?" in compose

    def test_prod_compose_strict(self):
        prod = _read("docker-compose.prod.yml")
        assert "${JWT_SECRET:?" in prod


# ---------------------------------------------------------------------------
# V-003 -- Admin Dockerfile must be a production nginx build, not Vite dev
# ---------------------------------------------------------------------------


class TestV003_AdminDockerfileProduction:
    def test_dockerfile_is_multistage_nginx(self):
        dockerfile = _read("admin/Dockerfile")
        assert "FROM nginx:" in dockerfile, "admin runtime must be nginx"
        assert "USER nginx" in dockerfile, "admin must not run as root"
        assert "npm run dev" not in dockerfile, "dev-server must not ship to prod"
        assert "vite" not in dockerfile.lower() or "npm run build" in dockerfile

    def test_dockerfile_copies_built_dist(self):
        dockerfile = _read("admin/Dockerfile")
        assert "COPY --from=builder /app/dist" in dockerfile

    def test_nginx_config_blocks_vite_dev_paths(self):
        # Any legacy scanner probing Vite's /@fs/, /@id/, /@vite/, or HMR
        # endpoints should get 404 from nginx.
        nginx_conf = _read("admin/nginx.conf.template")
        for pattern in ("@fs", "@id", "@vite", "__vite_hmr"):
            assert pattern in nginx_conf, f"nginx.conf must reference {pattern}"

    def test_nginx_spa_fallback_present(self):
        nginx_conf = _read("admin/nginx.conf.template")
        assert "try_files $uri" in nginx_conf
        assert "/index.html" in nginx_conf

    def test_compose_admin_listens_on_8080(self):
        # V-040 rebound to 127.0.0.1 by default; #64 parametrized the
        # bind host via ADMIN_BIND_HOST so LAN dev can set 0.0.0.0 in
        # .env. The test accepts any prefix (bare, literal IP, or the
        # parametrized default-fallback form) as long as the port
        # mapping lands on 8080:8080.
        compose = _read("docker-compose.yml")
        assert re.search(r'"(\S*:)?8080:8080"', compose), (
            "compose must publish admin on port 8080"
        )

    def test_compose_admin_bind_host_defaults_to_loopback(self):
        # #64: LAN dev can override ADMIN_BIND_HOST; the DEFAULT must
        # still be 127.0.0.1 so a production deploy that does not set
        # the variable stays V-040-safe.
        compose = _read("docker-compose.yml")
        assert re.search(
            r'"\$\{ADMIN_BIND_HOST:-127\.0\.0\.1\}:8080:8080"', compose
        ), "admin port binding must default to 127.0.0.1"

    def test_compose_api_bind_host_defaults_to_loopback(self):
        # #64: same invariant for the api service.
        compose = _read("docker-compose.yml")
        assert re.search(
            r'"\$\{API_BIND_HOST:-127\.0\.0\.1\}:5000:5000"', compose
        ), "api port binding must default to 127.0.0.1"

    def test_compose_admin_no_bind_mount(self):
        # The prod compose must not bind-mount ./admin into the container;
        # that would reintroduce the live-reload surface.
        compose = _read("docker-compose.yml")
        # The admin service block starts at "admin:" and continues until
        # the next top-level service or end of file. We just assert the
        # source mount pattern does not appear alongside admin anywhere.
        assert "./admin:/app" not in compose, "source bind-mount belongs in docker-compose.dev.yml only"

    def test_dockerignore_excludes_noise(self):
        ignored = _read("admin/.dockerignore")
        for token in ("node_modules", "dist", ".git", ".env"):
            assert token in ignored, f".dockerignore missing {token}"

    def test_dev_overlay_exists_for_local_hot_reload(self):
        # A separate dev compose must exist so devs can still run Vite
        # locally without touching the production compose.
        assert (REPO_ROOT / "docker-compose.dev.yml").exists()


class TestV111_AdminNginxHsts:
    """V-111: nginx must emit Strict-Transport-Security when the connection
    was TLS-terminated (by nginx directly, or by an upstream proxy that set
    X-Forwarded-Proto). Must NOT emit over plain HTTP: V-048 accepted-risk
    LAN deployments run cleartext and HSTS would brick them."""

    def test_nginx_adds_hsts_header(self):
        nginx_conf = _read("admin/nginx.conf.template")
        assert "Strict-Transport-Security" in nginx_conf, (
            "nginx.conf must emit Strict-Transport-Security over HTTPS"
        )

    def test_nginx_hsts_is_conditional_not_unconditional_literal(self):
        # If HSTS were emitted unconditionally with a literal max-age, this
        # would pass: "max-age=" appears in the conf. The real guard is that
        # the add_header uses a variable whose value comes from a map keyed
        # on $scheme / $http_x_forwarded_proto.
        nginx_conf = _read("admin/nginx.conf.template")
        assert re.search(
            r"add_header\s+Strict-Transport-Security\s+\$", nginx_conf
        ), "HSTS must be driven by a variable, not an unconditional literal"

    def test_nginx_hsts_gated_on_https(self):
        nginx_conf = _read("admin/nginx.conf.template")
        # Map on $scheme must have an "https" -> max-age=... entry.
        assert re.search(
            r"map\s+\$scheme\s+\$\w+\s*\{[^}]*\"https\"\s*\"max-age=",
            nginx_conf,
            re.DOTALL,
        ), "nginx.conf must map $scheme=https to an HSTS header value"

    def test_nginx_hsts_respects_x_forwarded_proto(self):
        nginx_conf = _read("admin/nginx.conf.template")
        # Must ALSO honor X-Forwarded-Proto: https from an upstream TLS
        # terminator (mirrors api/app.py).
        assert re.search(
            r"map\s+\$http_x_forwarded_proto\s+\$\w+\s*\{[^}]*\"https\"\s*\"max-age=",
            nginx_conf,
            re.DOTALL,
        ), "nginx.conf must map X-Forwarded-Proto=https to HSTS so proxied TLS terminations still trigger the header"

    def test_nginx_hsts_uses_one_year_includesubdomains(self):
        nginx_conf = _read("admin/nginx.conf.template")
        assert "max-age=31536000" in nginx_conf, "HSTS max-age must be 1 year"
        assert "includeSubDomains" in nginx_conf


# ---------------------------------------------------------------------------
# V-004 -- Redis broker must require a password
# ---------------------------------------------------------------------------


class TestV004_RedisRequirePass:
    def test_compose_requires_password(self):
        compose = _read("docker-compose.yml")
        assert "--requirepass" in compose, "redis must start with --requirepass"
        assert "${REDIS_PASSWORD:?" in compose, "REDIS_PASSWORD must be required"

    def test_compose_broker_url_has_auth(self):
        compose = _read("docker-compose.yml")
        # The URL form redis://:<pass>@redis:6379/0 must be used; bare
        # redis://redis:6379/0 leaves the broker unauthenticated.
        assert "redis://:${REDIS_PASSWORD" in compose
        assert "CELERY_BROKER_URL: redis://redis:6379" not in compose
        assert "CELERY_RESULT_BACKEND: redis://redis:6379" not in compose

    def test_compose_healthcheck_uses_auth(self):
        compose = _read("docker-compose.yml")
        # The ping healthcheck must pass -a so it actually authenticates;
        # otherwise Redis could reject pings but the healthcheck would
        # still pass on the unauthenticated error response.
        assert "redis-cli -a" in compose

    def test_prod_compose_requires_password(self):
        prod = _read("docker-compose.prod.yml")
        assert "--requirepass" in prod
        assert "redis://:${REDIS_PASSWORD" in prod

    def test_env_example_documents_redis_password(self):
        example = _read(".env.example")
        assert "REDIS_PASSWORD=" in example

    def test_redis_port_not_exposed_to_host(self):
        # Defense in depth: even authenticated Redis should not be
        # reachable from the host network.
        compose = _read("docker-compose.yml")
        # There should be no "6379:" line under the redis service block.
        redis_block = compose[compose.find("  redis:"):compose.find("  celery-worker:")]
        assert "6379:" not in redis_block


# ---------------------------------------------------------------------------
# V-005 -- No key material in application logs
# ---------------------------------------------------------------------------


class TestV069_NoSeedAdminHash:
    def test_seed_sql_has_no_bcrypt_hash(self):
        # The specific published hash must be gone from every SQL file.
        for sql_path in (REPO_ROOT / "db").glob("*.sql"):
            body = sql_path.read_text()
            assert "$2b$12$zDGRKFLmc6v/A4mVhxOzb.7uoW1ulnXn0AisK5uJ5iWk33vC2EpSK" not in body, (
                f"{sql_path.name} still contains the known bcrypt hash of 'admin'"
            )
            # No generic bcrypt hash literal (prefix $2a$/$2b$/$2y$) should
            # appear in the public SQL. Hashes belong to runtime scripts only.
            for prefix in ("$2a$", "$2b$", "$2y$"):
                assert prefix not in body, (
                    f"{sql_path.name} contains a bcrypt hash literal ({prefix})"
                )

    def test_seed_sql_uses_placeholder(self):
        seed = _read("db/seed-apartment-lab.sql")
        assert "SEED_SCRIPT_WILL_REPLACE_THIS" in seed, (
            "seed-apartment-lab.sql must insert the placeholder the setup script overwrites"
        )

    def test_seed_script_rewrites_admin_password(self):
        # seed.sh is responsible for replacing the placeholder with a real
        # bcrypt hash at setup time. Verify the rewrite step is present.
        script = _read("db/seed.sh")
        assert "UPDATE users SET password_hash" in script
        assert "crypt(" in script


class TestV005_NoKeyMaterialInLogs:
    def test_credential_vault_does_not_log_key(self):
        vault = _read("api/services/credential_vault.py")
        # The auto-generate + log path is gone; no logger.* call should
        # reference the key variable.
        assert "auto-generated" not in vault
        assert "os.environ[\"SENTRY_ENCRYPTION_KEY\"] =" not in vault
        assert "SENTRY_ENCRYPTION_KEY=%s" not in vault


def test_api_build_context_excludes_local_credentials_and_backups():
    patterns = set(_read(".dockerignore").splitlines())
    assert {"**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/*.p12",
            "**/*.pfx", "**/*.dump", "**/*.sql.gz", "**/.aws", "**/.ssh"} <= patterns
