"""Local checks requiring the Docker Compose CLI only, with no running database."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import boot


class BootTests(unittest.TestCase):
    def test_existing_file_survives_mode_switch(self):
        here = Path.cwd()
        with tempfile.TemporaryDirectory() as temp:
            try:
                path = Path(temp) / ".env"
                path.write_text("existing")
                with patch.object(boot, "ROOT", Path(temp)), patch("sys.argv", ["boot", "empty"]):
                    with self.assertRaises(SystemExit):
                        boot.main()
                self.assertEqual(path.read_text(), "existing")
            finally:
                os.chdir(here)

    def test_compose_requires_secrets(self):
        for production in (False, True):
            settings = boot.local_settings("demo")
            keys = set(settings) - {"COMPOSE_PROJECT_NAME", "SKIP_SEED", "POSTGRES_PASSWORD", "ADMIN_PASSWORD"}
            file = "docker-compose.yml"
            if production:
                file = "docker-compose.prod.yml"
                settings.update(POSTGRES_USER="sentry", CORS_ORIGINS="http://localhost:8080",
                                PRODUCTION_ADMIN_PASSWORD="production-only")
                keys.update(("POSTGRES_USER", "POSTGRES_PASSWORD", "PRODUCTION_ADMIN_PASSWORD", "CORS_ORIGINS"))
            for missing in [None, *sorted(keys)]:
                with self.subTest(file=file, missing=missing):
                    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **settings}
                    if missing:
                        del env[missing]
                    result = subprocess.run(
                        ["docker", "compose", "--env-file", os.devnull, "-f", file, "config", "-q"],
                        cwd=boot.ROOT, env=env, capture_output=True, text=True,
                    )
                    if missing:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(missing, result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)

    def test_production_seed_rejects_demo_or_default_password_before_sql(self):
        for password, skip in [("", "true"), ("admin", "true"), ("custom", "false")]:
            result = subprocess.run(
                ["bash", "db/seed.sh"], cwd=boot.ROOT, capture_output=True, text=True,
                env={"SENTRY_PRODUCTION": "true", "SKIP_SEED": skip, "ADMIN_PASSWORD": password},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Production requires", result.stderr)


if __name__ == "__main__":
    unittest.main()
