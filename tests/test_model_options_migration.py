"""Migration 030_model_options_scrape_counts up/down/up on SQLite (same harness as the 029 test)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

_ROLLUP_TABLES = ("model_telemetry_rollups", "model_telemetry_1h", "model_telemetry_1d")
_COUNTS = ["kv_cache_count", "server_running_count", "server_waiting_count"]

_DRIVER = """
import json, os, sys
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

db_path = sys.argv[1]
cfg = Config(os.path.join(os.getcwd(), "alembic.ini"))
TABLES = ("model_telemetry_rollups", "model_telemetry_1h", "model_telemetry_1d")

def state():
    eng = create_engine(f"sqlite:///{db_path}")
    insp = inspect(eng)
    out = {
        "model_options": "model_options" in {x["name"] for x in insp.get_columns("model_server")},
        "counts": {
            t: sorted(c for c in ("kv_cache_count", "server_running_count", "server_waiting_count")
                      if c in {x["name"] for x in insp.get_columns(t)})
            for t in TABLES
        },
    }
    eng.dispose()
    return out

def exec_(sql):
    eng = create_engine(f"sqlite:///{db_path}")
    with eng.begin() as conn:
        out = conn.execute(text(sql))
        rows = out.fetchall() if out.returns_rows else None
    eng.dispose()
    return rows

command.upgrade(cfg, "029_provider_catalog")
exec_("INSERT INTO model_server (name, base_url, backend_type) VALUES ('m1', 'http://x', 'CUSTOM')")
exec_("INSERT INTO model_telemetry_rollups (bucket_time, server, model, requests, created_at) "
      "VALUES ('2026-12-01 10:00:00', 'm1', 'q', 3, '2026-12-01 10:00:00')")
command.upgrade(cfg, "030_model_options_scrape_counts")
up = state()
defaults = exec_("SELECT kv_cache_count, server_running_count, server_waiting_count "
                 "FROM model_telemetry_rollups WHERE server = 'm1'")[0]
exec_("UPDATE model_server SET model_options = '{\\"q\\": {\\"text_only\\": true}}' WHERE name = 'm1'")
command.downgrade(cfg, "029_provider_catalog")
down = state()
command.upgrade(cfg, "030_model_options_scrape_counts")
reup = state()
print("RESULT=" + json.dumps({"up": up, "down": down, "reup": reup, "defaults": list(defaults)}))
"""


def test_migration_030_upgrade_downgrade_sqlite(tmp_path):
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db = tmp_path / "mig030.db"
    env = {**os.environ, "REDIS_URL": "", "DATABASE_URL": f"sqlite:///{db}"}
    res = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_DRIVER), str(db)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=240,
    )
    assert res.returncode == 0, res.stderr[-3000:]
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("RESULT="))
    data = json.loads(line[len("RESULT="):])

    assert data["up"]["model_options"] is True
    for t in _ROLLUP_TABLES:
        assert data["up"]["counts"][t] == sorted(_COUNTS)
    # Rows written before the migration read the counters as 0 (legacy fallback path).
    assert data["defaults"] == [0, 0, 0]

    assert data["down"]["model_options"] is False
    for t in _ROLLUP_TABLES:
        assert data["down"]["counts"][t] == []

    assert data["reup"]["model_options"] is True
    for t in _ROLLUP_TABLES:
        assert data["reup"]["counts"][t] == sorted(_COUNTS)
