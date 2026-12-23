"""Create a new loopback-only local Compose installation."""
import argparse
import base64
import os
from pathlib import Path
import secrets
import socket
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def local_settings(mode):
    values = {key: secrets.token_hex(32) for key in (
        "POSTGRES_PASSWORD", "ADMIN_PASSWORD", "JWT_SECRET", "REDIS_PASSWORD",
        "SENTRY_TOKEN_PEPPER", "SENTRY_PUBSUB_HMAC_KEY",
    )}
    values.update(
        SENTRY_ENCRYPTION_KEY=base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        SKIP_SEED="true" if mode == "empty" else "false",
        COMPOSE_PROJECT_NAME="sentry-local-" + secrets.token_hex(6),
    )
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["demo", "empty"])
    args = parser.parse_args()
    os.chdir(ROOT)
    if os.path.lexists(".env"):
        parser.error("Existing .env left untouched. Use docker compose up -d --wait to resume or use a fresh clone.")
    # Shell variables override .env in Compose, even for a fresh project.
    compose = Path("docker-compose.yml").read_text()
    conflicts = [k for k in os.environ if k.startswith("COMPOSE_") or
                 ("${" + k + ":") in compose]
    if conflicts:
        parser.error("Unset shell overrides before local setup: " + ", ".join(conflicts))
    try:
        subprocess.run(["docker", "info"], stdout=subprocess.DEVNULL, check=True)
        flags = subprocess.check_output(["docker", "compose", "up", "--help"], text=True)
        if "--wait-timeout" not in flags:
            parser.error("Update Docker Compose to a version with up --wait-timeout.")
    except (OSError, subprocess.CalledProcessError):
        parser.error("Install Docker with Compose and start the local Docker daemon.")
    for port in (5432, 5000, 8080):
        with socket.socket() as sock:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", port))
                sock.listen()
            except OSError:
                parser.error(f"Local port {port} unavailable. Free it before starting.")
    settings = local_settings(args.mode)
    with os.fdopen(os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        for key, value in settings.items():
            print(f"{key}={value}", file=out)
    try:
        subprocess.run(["docker", "compose", "up", "--build", "-d", "--wait",
                        "--wait-timeout", "180"], check=True)
    except subprocess.CalledProcessError:
        parser.error("Kept .env and volumes. Check docker compose ps -a and docker compose logs. "
                     "After fixing the cause, retry docker compose up --build -d --wait.")
    print("Open http://localhost:8080 and sign in as admin with ADMIN_PASSWORD from .env.")


if __name__ == "__main__":
    main()
