"""
Infrastructure tests for AZMOON (scenarios T-01 to T-08, gate G1 and G12).

Staging only. Every test is skipped unless AZMOON_ENV=staging.
Destructive tests (T-03, T-08) also require AZMOON_ALLOW_DESTRUCTIVE=1.

Required environment variables:
    AZMOON_ENV=staging
    AZMOON_BASE_URL=https://azmoon-staging.example.internal   (public HTTPS URL)
    AZMOON_HOST_INTERNAL=10.0.0.10        Staging server internal IP
    AZMOON_HOST_EXTERNAL=203.0.113.10     Staging server public IP (scan from outside)
    AZMOON_DOMAIN=azmoon.razaviedu.ir     Name expected in the certificate
    AZMOON_DB_NAME=azmoon
    AZMOON_BACKUP_DIR=/var/backups/azmoon
    AZMOON_DATA_ROOT=/var/lib/azmoon
    AZMOON_CELERY_APP=config

Assumptions to confirm before the first run:
    - /health/ returns JSON with keys: database, redis, celery (see T-02).
    - A Celery task named "core.tasks.ping" exists and returns "pong" (see T-04).
    - /protected-media/ is internal in nginx, so direct access must not return 200 (T-07).
"""

from __future__ import annotations

import os
import shutil
import socket
import ssl
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

ENV_STAGING = os.environ.get("AZMOON_ENV") == "staging"
ALLOW_DESTRUCTIVE = os.environ.get("AZMOON_ALLOW_DESTRUCTIVE") == "1"

pytestmark = pytest.mark.skipif(
    not ENV_STAGING,
    reason="Infrastructure tests run only on staging (set AZMOON_ENV=staging)",
)


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        pytest.fail(f"missing required environment variable {name}")
    return value


BASE_URL = _env("AZMOON_BASE_URL").rstrip("/")
HOST_INTERNAL = _env("AZMOON_HOST_INTERNAL")
HOST_EXTERNAL = os.environ.get("AZMOON_HOST_EXTERNAL", "")  # optional: only for a public address test
DOMAIN = _env("AZMOON_DOMAIN", "azmoon.razaviedu.ir")
DB_NAME = _env("AZMOON_DB_NAME", "azmoon")
BACKUP_DIR = Path(_env("AZMOON_BACKUP_DIR", "/var/backups/azmoon"))
DATA_ROOT = Path(_env("AZMOON_DATA_ROOT", "/var/lib/azmoon"))
CELERY_APP = _env("AZMOON_CELERY_APP", "config")
TIMEOUT = 10


def _destructive_guard() -> None:
    if not ALLOW_DESTRUCTIVE:
        pytest.skip("destructive test: set AZMOON_ALLOW_DESTRUCTIVE=1 on staging")


def _port_open(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------- T-01: repeatable install ----------

@pytest.mark.manual
def test_t01_install_is_repeatable():
    """
    Manual on a fresh VM, not automated here.
    Procedure: run `server.sh install` on a clean Ubuntu 26 VM, then run it
    a second time. Both runs must finish with exit 0, and the second run
    must not change /etc/azmoon/azmoon.env or the database.
    Record the result in the gate report.
    """
    pytest.skip("manual scenario: see procedure in docstring")


# ---------- T-02: health endpoint ----------

def test_t02_health_reports_all_dependencies():
    """Health must return 200 and report database, redis and celery as ok."""
    resp = requests.get(f"{BASE_URL}/health/", timeout=TIMEOUT)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    for component in ("database", "redis", "celery"):
        assert component in body, f"health is missing '{component}'"
        assert body[component] in ("ok", True, "healthy"), (
            f"{component} is not healthy: {body[component]}"
        )


# ---------- T-03: readiness after PostgreSQL restart ----------

def test_t03_readiness_recovers_after_postgres_restart():
    """
    Stop PostgreSQL briefly. Readiness must report unhealthy while it is
    down, and healthy again after it starts. Destructive: staging only.
    """
    _destructive_guard()
    subprocess.run(["sudo", "systemctl", "stop", "postgresql"], check=True)
    try:
        time.sleep(3)
        down = requests.get(f"{BASE_URL}/health/", timeout=TIMEOUT)
        assert down.status_code != 200 or down.json().get("database") != "ok", (
            "readiness did not report the database as down"
        )
    finally:
        subprocess.run(["sudo", "systemctl", "start", "postgresql"], check=True)

    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            up = requests.get(f"{BASE_URL}/health/", timeout=TIMEOUT)
            if up.status_code == 200 and up.json().get("database") in ("ok", True, "healthy"):
                return
        except requests.RequestException:
            pass
        time.sleep(2)
    pytest.fail("readiness did not recover within 60 seconds")


# ---------- T-04: Celery executes a task ----------

def test_t04_celery_executes_a_task():
    """Send a ping task through the real broker and wait for its result."""
    code = (
        "import os, django; "
        "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings'); "
        "django.setup(); "
        f"from {CELERY_APP}.celery import app; "
        "r = app.send_task('core.tasks.ping').get(timeout=20); "
        "print(r)"
    )
    # sudo -E is not allowed on this system, so the env file is sourced inside the target shell.
    result = subprocess.run(
        [
            "sudo", "-u", "azmoon", "bash", "-c",
            'set -a; . /etc/azmoon/azmoon.env; set +a; exec .venv/bin/python -c "$1"',
            "_", code,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        cwd="/opt/azmoon/current/backend",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("pong"), result.stdout


# ---------- T-05: HTTPS, certificate, redirect ----------

def _san_covers(domain: str, names: list[str]) -> bool:
    """True if one SAN entry is the domain itself or a wildcard that matches it (one label only)."""
    for name in names:
        if name == domain:
            return True
        if name.startswith("*.") and domain.endswith(name[1:]) and domain.count(".") == name.count("."):
            return True
    return False


def test_t05_certificate_matches_domain_and_chain_is_complete():
    context = ssl.create_default_context()
    with socket.create_connection((DOMAIN, 443), timeout=TIMEOUT) as sock:
        with context.wrap_socket(sock, server_hostname=DOMAIN) as tls:
            cert = tls.getpeercert()
    san = [v for k, v in cert.get("subjectAltName", ()) if k == "DNS"]
    assert _san_covers(DOMAIN, san), f"certificate SAN does not cover {DOMAIN}: {san}"
    expires = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(
        tzinfo=timezone.utc
    )
    days_left = (expires - datetime.now(timezone.utc)).days
    assert days_left > 30, f"certificate expires in {days_left} days"


def test_t05_http_redirects_to_https():
    resp = requests.get(f"http://{DOMAIN}/", allow_redirects=False, timeout=TIMEOUT)
    assert resp.status_code == 301, resp.status_code
    assert resp.headers.get("Location", "").startswith("https://"), resp.headers


# ---------- T-06: database and cache are not exposed ----------

@pytest.mark.parametrize("port", [5432, 6432, 6379])
def test_t06_services_listen_on_loopback_only(port):
    """
    Staging is internal-only, so the check is local: PostgreSQL, PgBouncer and
    Redis must listen only on loopback addresses (127.0.0.1 or ::1).
    """
    out = subprocess.run(["ss", "-ltnH"], capture_output=True, text=True, check=True).stdout
    addresses = [
        parts[3]
        for parts in (line.split() for line in out.splitlines())
        if len(parts) >= 4 and parts[3].endswith(f":{port}")
    ]
    assert addresses, f"nothing listens on port {port}; check the service"
    for addr in addresses:
        host = addr.rsplit(":", 1)[0].strip("[]")
        assert host in ("127.0.0.1", "::1"), (
            f"port {port} listens on {addr}; it must be loopback only"
        )


@pytest.mark.parametrize("port", [5432, 6432, 6379])
def test_t06_firewall_does_not_allow_internal_ports(port):
    """ufw must not contain an ALLOW rule for database or Redis ports."""
    out = subprocess.run(["sudo", "ufw", "status"], capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        if line.startswith(f"{port}/") and "ALLOW" in line:
            pytest.fail(f"ufw allows port {port}: {line}")


@pytest.mark.skipif(not HOST_EXTERNAL, reason="set AZMOON_HOST_EXTERNAL to test from a public address")
@pytest.mark.parametrize("port", [5432, 6432, 6379])
def test_t06_closed_from_public_address(port):
    """Only when a public address exists: the port must not answer from outside."""
    assert not _port_open(HOST_EXTERNAL, port), (
        f"port {port} is reachable from {HOST_EXTERNAL}; it must be internal only"
    )


# ---------- T-07: private files are not served directly ----------

def test_t07_private_media_not_directly_accessible():
    """A direct URL to a private file must not return the file."""
    probe = f"{BASE_URL}/protected-media/__probe__.pdf"
    resp = requests.get(probe, timeout=TIMEOUT)
    assert resp.status_code in (403, 404), (
        f"private media answered with {resp.status_code}; expected 403 or 404"
    )


# ---------- T-08: backup and restore (destructive, scratch database only) ----------

def test_t08_backup_restores_to_scratch_database():
    """
    Take a dump, restore it into a SCRATCH database and compare a marker row.
    The live database is never dropped or overwritten by this test.
    """
    _destructive_guard()
    scratch = f"{DB_NAME}_restore_test"
    if scratch == DB_NAME:
        pytest.fail("scratch database name must differ from the live database")

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dump = BACKUP_DIR / f"{DB_NAME}-t08-{int(time.time())}.dump"

    subprocess.run(
        ["sudo", "-u", "postgres", "pg_dump", "-Fc", DB_NAME],
        stdout=open(dump, "wb"),
        check=True,
        timeout=600,
    )
    assert dump.stat().st_size > 0, "backup file is empty"

    live_count = subprocess.run(
        ["sudo", "-u", "postgres", "psql", "-d", DB_NAME, "-tAc",
         "SELECT count(*) FROM auth_user"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    subprocess.run(["sudo", "-u", "postgres", "dropdb", "--if-exists", scratch], check=True)
    subprocess.run(["sudo", "-u", "postgres", "createdb", scratch], check=True)
    try:
        # The dump is root-owned (mode 600) and the postgres user cannot read the directory,
        # so the file is opened here and streamed to pg_restore on stdin.
        with open(dump, "rb") as dump_file:
            subprocess.run(
                ["sudo", "-u", "postgres", "pg_restore", "-d", scratch, "--no-owner"],
                stdin=dump_file, check=True, timeout=900,
            )
        restored_count = subprocess.run(
            ["sudo", "-u", "postgres", "psql", "-d", scratch, "-tAc",
             "SELECT count(*) FROM auth_user"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert restored_count == live_count, (
            f"restored user count {restored_count} differs from live {live_count}"
        )
    finally:
        subprocess.run(["sudo", "-u", "postgres", "dropdb", "--if-exists", scratch], check=False)
