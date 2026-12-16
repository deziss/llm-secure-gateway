"""Migration 031_owner_rate_limits up/down/up on SQLite (same harness as the 030 test)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

_TABLE = "owner"
_COLS = ["max_concurrency", "rate_limit_rpm", "rate_limit_tpm"]

_DRIVER = """
import json, os, sys
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

db_path = sys.argv[1]
cfg = Config(os.path.join(os.getcwd(), "alembic.ini"))
LIMITS = ("rate_limit_rpm", "rate_limit_tpm", "max_concurrency")

def cols():
    eng = create_engine(f"sqlite:///{db_path}")
    insp = inspect(eng)
    names = {x["name"] for x in insp.get_columns("owner")} if insp.has_table("owner") else set()
    eng.dispose()
    return sorted(c for c in LIMITS if c in names)

def exec_(sql):
    eng = create_engine(f"sqlite:///{db_path}")
    with eng.begin() as conn:
        out = conn.execute(text(sql))
        rows = out.fetchall() if out.returns_rows else None
    eng.dispose()
    return rows

command.upgrade(cfg, "030_model_options_scrape_counts")
exec_("INSERT INTO owner (id, type, name, block_endpoints, is_active, max_keys, created_at) "
      "VALUES ('p1', 'project', 'P', 1, 1, 5, '2026-12-01 10:00:00')")
before = cols()
command.upgrade(cfg, "031_owner_rate_limits")
up = cols()
exec_("UPDATE owner SET rate_limit_rpm = 1200, rate_limit_tpm = 0, max_concurrency = 8 WHERE id = 'p1'")
stored = exec_("SELECT rate_limit_rpm, rate_limit_tpm, max_concurrency FROM owner WHERE id = 'p1'")[0]
command.downgrade(cfg, "030_model_options_scrape_counts")
down = cols()
# The project row itself survives a downgrade of the limit columns.
kept = exec_("SELECT name, max_keys FROM owner WHERE id = 'p1'")[0]
command.upgrade(cfg, "031_owner_rate_limits")
reup = cols()
print("RESULT=" + json.dumps({
    "before": before, "up": up, "down": down, "reup": reup,
    "stored": list(stored), "kept": list(kept),
}))
"""


def test_migration_031_upgrade_downgrade_sqlite(tmp_path):
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db = tmp_path / "mig031.db"
    env = {**os.environ, "REDIS_URL": "", "DATABASE_URL": f"sqlite:///{db}"}
    res = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_DRIVER), str(db)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=240,
    )
    assert res.returncode == 0, res.stderr[-3000:]
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("RESULT="))
    data = json.loads(line[len("RESULT="):])

    assert data["before"] == []  # 030 and earlier have no project limits
    assert data["up"] == _COLS
    # NULL inherits, 0 is unlimited, a number is a limit: all three fit the column.
    assert data["stored"] == [1200, 0, 8]
    assert data["down"] == []
    assert data["kept"] == ["P", 5]
    assert data["reup"] == _COLS
