"""Exercise only a fresh checkout with a disposable local Compose project."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from boot import ROOT, local_settings


def compose(*args):
    return subprocess.check_output(["docker", "compose", *args], text=True).strip()


def sql(query):
    return compose("exec", "-T", "db", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                   "-U", "sentry", "-d", "sentry", "-c", query)


def post(path, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request("http://127.0.0.1:8080/api/" + path,
                                 json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.load(response)


def check(mode, password):
    receipt = {"po_id": 1, "idempotency_key": str(uuid.uuid4()),
               "items": [{"item_id": 1, "bin_id": 1, "quantity": 1}]}
    stock = "SELECT coalesce(sum(quantity_on_hand),0) FROM inventory WHERE bin_id=1 AND item_id=1"
    initial = int(sql(stock))
    assert sql("SELECT count(*) FROM item_receipts") == "0"
    for restart in (False, True):
        if restart:
            compose("down")
            compose("up", "-d", "--wait", "--wait-timeout", "180")
        user = post("auth/login", {"username": "admin", "password": password})
        assert user["token"]
        if mode == "demo":
            result = post("receiving/receive", receipt, user["token"])
            if restart:
                assert result["replayed"] and result["receipt_ids"] == original
            else:
                original = result["receipt_ids"]
                assert len(original) == 1
            assert sql("SELECT count(*) FROM item_receipts") == "1"
            assert int(sql(stock)) == initial + 1
        else:
            for table in ("items", "purchase_orders", "item_receipts", "inventory"):
                assert sql(f"SELECT count(*) FROM {table}") == "0"
        print(mode, "recreated" if restart else "fresh", "login and stock OK", flush=True)
    compose("exec", "-T", "celery-beat", "python", "-c", """
from jobs import celery_app
from pathlib import Path
assert list(Path('/tmp').glob('celerybeat-schedule*'))
tasks = {v['task'] for v in celery_app.conf.beat_schedule.values()}
registered = celery_app.control.inspect(timeout=5).registered()
assert registered and tasks <= set(next(iter(registered.values())))
result = celery_app.send_task('jobs.cleanup_tasks.cleanup_login_attempts')
assert result.get(timeout=20) == {'deleted': 0}
""")
    print(mode, "schedules and worker OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["demo", "empty", "production"])
    mode = parser.parse_args().mode
    os.chdir(ROOT)
    if os.path.lexists(".env") or any(k.startswith("COMPOSE_") for k in os.environ):
        parser.error("Use a clean checkout and no Compose overrides.")
    if mode == "production":
        values = local_settings("empty")
        password = values.pop("ADMIN_PASSWORD")
        values.update(PRODUCTION_ADMIN_PASSWORD=password, POSTGRES_USER="sentry",
                      COMPOSE_FILE="docker-compose.prod.yml", CORS_ORIGINS="http://localhost:8080")
        Path(".env").touch(mode=0o600, exist_ok=False)
        Path(".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        compose("up", "--build", "-d", "--wait", "--wait-timeout", "180")
    else:
        subprocess.run([sys.executable, "tools/boot.py", mode], check=True)
        password = dict(row.split("=", 1) for row in Path(".env").read_text().splitlines())["ADMIN_PASSWORD"]
    try:
        check(mode, password)
    finally:
        compose("down")


if __name__ == "__main__":
    main()
