"""
Update-safety tests for AZMOON (scenarios U-01 to U-04 and U-06).

These tests run the real update script against a STAGING server only.
They never run on production. Every test is skipped unless the
environment is explicitly marked as staging.

Required environment variables:
    AZMOON_ENV=staging                 hard guard, refuses anything else
    AZMOON_SCRIPT=/path/to/server.sh   the script under test
    AZMOON_REPO_URL=...                repo to deploy (staging branch)
    AZMOON_DB_NAME=azmoon              database name (staging copy)
    AZMOON_DATA_ROOT=/var/lib/azmoon   media root
    AZMOON_BACKUP_DIR=/var/backups/azmoon
    AZMOON_ETC_DIR=/etc/azmoon
    AZMOON_APP_ROOT=/opt/azmoon

Optional:
    AZMOON_HEALTH_URL_BAD   a URL that is guaranteed to fail (for U-04)

The script must read these paths from the environment (see the
"script changes required" section in test-plan.md). Without that change,
the tests fail on purpose so the gap is visible.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest

ENV_STAGING = os.environ.get("AZMOON_ENV") == "staging"

pytestmark = pytest.mark.skipif(
    not ENV_STAGING,
    reason="Update tests run only on staging (set AZMOON_ENV=staging)",
)


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        pytest.fail(f"missing required environment variable {name}")
    return value


SCRIPT = Path(_env("AZMOON_SCRIPT"))
DB_NAME = _env("AZMOON_DB_NAME", "azmoon")
DATA_ROOT = Path(_env("AZMOON_DATA_ROOT", "/var/lib/azmoon"))
BACKUP_DIR = Path(_env("AZMOON_BACKUP_DIR", "/var/backups/azmoon"))
ETC_DIR = Path(_env("AZMOON_ETC_DIR", "/etc/azmoon"))
APP_ROOT = Path(_env("AZMOON_APP_ROOT", "/opt/azmoon"))
ENV_FILE = ETC_DIR / "azmoon.env"


# ---------- helpers ----------

def _run_script(command: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    """Run server.sh <command> through sudo, keeping the environment."""
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    # The tests already run as root, and sudo would reset the environment the script needs
    # (AZMOON_ENV, AZMOON_REPO_URL, HEALTH_URL). So the script is called directly.
    # Run through bash so the test does not depend on the executable bit, which git may not keep.
    cmd = ["bash", str(SCRIPT), command] if os.geteuid() == 0 else ["sudo", "-E", "bash", str(SCRIPT), command]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        timeout=900,
    )


def _psql(sql: str) -> str:
    result = subprocess.run(
        ["sudo", "-u", "postgres", "psql", "-d", DB_NAME, "-tAc", sql],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _row_counts() -> dict[str, int]:
    """
    Row counts of the tables that must never lose rows during an update.
    Only tables that exist are counted, so the test works before every app is built.
    """
    candidates = {
        "auth_user": "SELECT count(*) FROM auth_user",
        "exam_attempt": "SELECT count(*) FROM exam_attempt",
        "exam_answer": "SELECT count(*) FROM exam_answer",
        "exam_final_score": "SELECT count(*) FROM exam_final_score",
        "lms_grade_outbox": "SELECT count(*) FROM lms_grade_outbox",
    }
    existing = set(_psql(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
    ).split())
    return {name: int(_psql(sql)) for name, sql in candidates.items() if name in existing}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_fingerprint(root: Path) -> dict[str, str]:
    """Relative path -> sha256 for every file under root (media safety)."""
    if not root.exists():
        return {}
    result = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            result[str(p.relative_to(root))] = _sha256_file(p)
    return result


def _current_release() -> Path:
    return (APP_ROOT / "current").resolve()


def _backup_dumps() -> list[Path]:
    return sorted(BACKUP_DIR.glob(f"{DB_NAME}-*.dump"))


# ---------- U-01: no data loss ----------

def test_u01_update_keeps_all_rows_and_media():
    """Row counts and media files must be identical before and after update."""
    counts_before = _row_counts()
    media_before = _tree_fingerprint(DATA_ROOT / "media")

    result = _run_script("update")

    assert result.returncode == 0, result.stderr
    assert _row_counts() == counts_before, "row counts changed during update"
    assert _tree_fingerprint(DATA_ROOT / "media") == media_before, (
        "media files changed or disappeared during update"
    )


# ---------- U-02: secrets file is never rewritten ----------

def test_u02_env_file_unchanged_by_update():
    """azmoon.env must keep the same checksum across an update."""
    assert ENV_FILE.exists(), "run install first"
    before = _sha256_file(ENV_FILE)

    result = _run_script("update")

    assert result.returncode == 0, result.stderr
    assert _sha256_file(ENV_FILE) == before, "azmoon.env was modified"


# ---------- U-03: backup exists and is older than the migration ----------

def test_u03_backup_created_before_migrations():
    """
    If an update applies new migrations, the dump taken during that update must be
    older than the newest migration applied by it (the backup was taken BEFORE migrate).
    If no new migration ran, the ordering cannot be observed and the test is skipped.
    """
    dumps_before = set(_backup_dumps())
    last_before = _psql("SELECT coalesce(extract(epoch FROM max(applied))::bigint, 0) FROM django_migrations")

    result = _run_script("update")
    assert result.returncode == 0, result.stderr

    new_dumps = [p for p in _backup_dumps() if p not in dumps_before]
    assert new_dumps, "update did not create a database backup"
    latest_dump = max(new_dumps, key=lambda p: p.stat().st_mtime)
    assert Path(str(latest_dump) + ".sha256").exists(), "missing .sha256 for the backup"

    last_after = int(_psql(
        "SELECT coalesce(extract(epoch FROM max(applied))::bigint, 0) FROM django_migrations"
    ))
    if last_after == int(last_before):
        pytest.skip("no new migrations in this update; backup-before-migrate ordering not observable")

    assert int(latest_dump.stat().st_mtime) <= last_after + 1, (
        "backup is newer than the migrations applied by this update; it was not taken before migrate"
    )


# ---------- U-04: failed health check rolls code back ----------

def test_u04_failed_health_check_rolls_back_code():
    """
    If the new release fails its health check, the script must switch
    'current' back to the previous release and exit non-zero.
    The health URL is forced to a bad address for this test only.
    """
    bad_url = os.environ.get("AZMOON_HEALTH_URL_BAD")
    if not bad_url:
        pytest.skip("set AZMOON_HEALTH_URL_BAD to a URL that always fails")

    release_before = _current_release()

    result = _run_script("update", extra_env={"HEALTH_URL": bad_url})

    assert result.returncode != 0, "update must fail when health check fails"
    assert _current_release() == release_before, (
        "code was not rolled back to the previous release"
    )
    combined = result.stdout + result.stderr
    assert re.search(r"rolled back|rolling back", combined, re.IGNORECASE), (
        "rollback was not reported in the output"
    )


# ---------- U-06: cleanup never touches data or backups ----------

def test_u06_prune_keeps_data_and_backups():
    """Old releases may be removed, but media and backups must not shrink."""
    media_before = _tree_fingerprint(DATA_ROOT / "media")
    dumps_before = _backup_dumps()

    result = _run_script("update")

    assert result.returncode == 0, result.stderr
    assert _tree_fingerprint(DATA_ROOT / "media") == media_before
    assert set(dumps_before).issubset(set(_backup_dumps())), (
        "an existing backup was removed"
    )
