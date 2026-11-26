"""
Storage tests for AZMOON (scenarios S-U1 to S-U3, gate G1).

Staging only. Every test is skipped unless AZMOON_ENV=staging.
The filling test (S-U2) also requires AZMOON_ALLOW_DESTRUCTIVE=1.

Environment (defaults match the server layout):
    AZMOON_ENV=staging
    AZMOON_MEDIA_ROOT=/var/lib/azmoon/media
    AZMOON_BASE_URL=https://azmoonstage.razaviedu.ir
    AZMOON_ENV_FILE=/etc/azmoon/azmoon.env
    AZMOON_MIN_MEDIA_GB=50         minimum size expected for the upload volume
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import requests

ENV_STAGING = os.environ.get("AZMOON_ENV") == "staging"
ALLOW_DESTRUCTIVE = os.environ.get("AZMOON_ALLOW_DESTRUCTIVE") == "1"

pytestmark = pytest.mark.skipif(
    not ENV_STAGING,
    reason="Storage tests run only on staging (set AZMOON_ENV=staging)",
)

MEDIA_ROOT = Path(os.environ.get("AZMOON_MEDIA_ROOT", "/var/lib/azmoon/media"))
BASE_URL = os.environ.get("AZMOON_BASE_URL", "https://azmoonstage.razaviedu.ir").rstrip("/")
ENV_FILE = Path(os.environ.get("AZMOON_ENV_FILE", "/etc/azmoon/azmoon.env"))
MIN_MEDIA_GB = int(os.environ.get("AZMOON_MIN_MEDIA_GB", "50"))
TIMEOUT = 10


def _source_of(target: str) -> str:
    out = subprocess.run(["findmnt", "-no", "SOURCE", target], capture_output=True, text=True)
    return out.stdout.strip()


def _fstype_of(target: str) -> str:
    out = subprocess.run(["findmnt", "-no", "FSTYPE", target], capture_output=True, text=True)
    return out.stdout.strip()


def _usage_ratio(path: Path) -> float:
    usage = shutil.disk_usage(path)
    return usage.used / usage.total


def _env_value(name: str) -> str | None:
    if not ENV_FILE.exists():
        return None
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip()
    return None


# ---------- S-U1: upload volume is a separate mount ----------

def test_s_u1_media_is_separate_mount_with_expected_size():
    """
    The media directory must be on its own logical volume, not on the system disk.
    The mount must be ext4 and large enough for the planned upload budget.
    """
    assert MEDIA_ROOT.exists(), f"{MEDIA_ROOT} does not exist"
    assert _source_of(str(MEDIA_ROOT)) != _source_of("/"), (
        "media is on the same filesystem as the system disk; mount the upload volume"
    )
    assert _fstype_of(str(MEDIA_ROOT)) == "ext4", "media volume must be ext4"
    total_gb = shutil.disk_usage(MEDIA_ROOT).total / (1024 ** 3)
    assert total_gb >= MIN_MEDIA_GB, (
        f"media volume is {total_gb:.1f} GB, expected at least {MIN_MEDIA_GB} GB (D-06)"
    )


def test_s_u1_media_is_writable_by_app_user():
    """The application user must be able to write files into the media root."""
    probe = MEDIA_ROOT / ".s-u1-write-probe"
    result = subprocess.run(
        ["sudo", "-u", "azmoon", "bash", "-c", f"touch '{probe}' && rm -f '{probe}'"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, f"azmoon cannot write to {MEDIA_ROOT}: {result.stderr}"


# ---------- S-U2: a full upload volume must not stop the database ----------

@pytest.mark.skipif(not ALLOW_DESTRUCTIVE, reason="fills the media volume: set AZMOON_ALLOW_DESTRUCTIVE=1")
def test_s_u2_full_media_volume_does_not_affect_database():
    """
    Fill the media volume to 90%. The database and the health check must stay healthy,
    because uploads and PostgreSQL are on different filesystems.
    The filler file is always removed.
    """
    pg_data = Path("/var/lib/postgresql")
    assert pg_data.exists(), "PostgreSQL data directory not found"
    assert os.stat(MEDIA_ROOT).st_dev != os.stat(pg_data).st_dev, (
        "media and PostgreSQL data share a filesystem; a full upload disk would stop the database"
    )

    usage = shutil.disk_usage(MEDIA_ROOT)
    target_used = int(usage.total * 0.90)
    filler_size = max(0, target_used - usage.used)
    filler = MEDIA_ROOT / ".s-u2-filler"

    try:
        subprocess.run(["fallocate", "-l", str(filler_size), str(filler)], check=True)
        assert _usage_ratio(MEDIA_ROOT) >= 0.90, "could not bring the media volume to 90%"

        health = requests.get(f"{BASE_URL}/health/", timeout=TIMEOUT)
        assert health.status_code == 200, f"health failed with a 90% full upload volume: {health.text}"
        assert health.json().get("database") == "ok"
    finally:
        filler.unlink(missing_ok=True)


@pytest.mark.skip(reason="upload endpoint is not built yet; add when the upload API exists")
def test_s_u2_upload_rejected_when_volume_is_full():
    """At 90% full, a new upload must be rejected with a clear error, and the exam must continue."""
    pass


# ---------- S-U3: retention and old file versions ----------

def test_s_u3_retention_is_set_by_admin():
    """
    D-05: the retention period is set by the system admin. The application refuses to start
    while it is empty, so the value must be a positive whole number of days.
    """
    value = _env_value("OLD_FILE_VERSION_RETENTION_DAYS")
    assert value is not None, f"OLD_FILE_VERSION_RETENTION_DAYS missing from {ENV_FILE}"
    assert value.isdigit() and int(value) > 0, (
        f"OLD_FILE_VERSION_RETENTION_DAYS must be a positive number of days, got '{value}'"
    )


@pytest.mark.skip(reason="cleanup job is not built yet; add when the retention job exists")
def test_s_u3_expired_old_version_is_deleted_and_marked():
    """
    After the retention period, an old file version is deleted from disk and its record is
    marked 'deleted'. After a backup restore, no record points at a missing file.
    """
    pass
