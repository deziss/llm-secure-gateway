"""Unit tests for scripts/pg_backup_and_migrate.sh."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "pg_backup_and_migrate.sh"


def test_script_exists_executable_and_valid_sh():
    assert SCRIPT.is_file()
    mode = SCRIPT.stat().st_mode
    assert mode & stat.S_IXUSR
    res = subprocess.run(["sh", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_unknown_subcommand_exits_nonzero(tmp_path: Path):
    env = {**os.environ, "BACKUP_DIR": str(tmp_path)}
    res = subprocess.run(["sh", str(SCRIPT), "bogus"], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "Usage:" in res.stderr


def test_dump_skips_when_sentinel_present(tmp_path: Path):
    (tmp_path / ".pg18_dumped_for_v19").write_text("2026-12-24T00:00:00Z\n", encoding="utf-8")
    env = {**os.environ, "BACKUP_DIR": str(tmp_path), "FORCE_PG_DUMP": "false"}
    res = subprocess.run(["sh", str(SCRIPT), "dump"], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "Already dumped" in res.stderr


def test_migrate_skips_when_sentinel_present(tmp_path: Path):
    (tmp_path / ".pg18_to_19_migrated").write_text("migrated_at=2026-12-24T00:00:00Z\n", encoding="utf-8")
    env = {**os.environ, "BACKUP_DIR": str(tmp_path), "FORCE_PG_MIGRATE": "false"}
    res = subprocess.run(["sh", str(SCRIPT), "migrate-18-to-19"], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "already completed" in res.stderr


def test_status_reports_sentinels_and_manifest(tmp_path: Path):
    (tmp_path / ".pg18_dumped_for_v19").write_text("2026-12-24T00:00:00Z\n", encoding="utf-8")
    (tmp_path / "pg18_manifest.json").write_text('{"alembic_version": "035_throttle_policy"}\n', encoding="utf-8")
    env = {**os.environ, "BACKUP_DIR": str(tmp_path)}
    res = subprocess.run(["sh", str(SCRIPT), "status"], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "dump_sentinel=present" in res.stdout
    assert "migrate_sentinel=absent" in res.stdout
    assert "035_throttle_policy" in res.stdout


def test_verify_fails_on_missing_archive(tmp_path: Path):
    env = {**os.environ, "BACKUP_DIR": str(tmp_path)}
    res = subprocess.run(
        ["sh", str(SCRIPT), "verify", str(tmp_path / "missing.dump")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    assert "missing or empty" in res.stderr
