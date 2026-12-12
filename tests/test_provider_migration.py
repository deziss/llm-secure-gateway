"""Migration 029_provider_catalog up/down/up on SQLite (same harness as the 027/028 tests)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

COLS = ["provider_config", "provider_id", "provider_secrets"]

_DRIVER = """
import json, os, sys
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

db_path = sys.argv[1]
cfg = Config(os.path.join(os.getcwd(), "alembic.ini"))

def cols():
    eng = create_engine(f"sqlite:///{db_path}")
    c = sorted(x["name"] for x in inspect(eng).get_columns("model_server") if x["name"].startswith("provider_"))
    eng.dispose()
    return c

def exec_(sql):
    eng = create_engine(f"sqlite:///{db_path}")
    with eng.begin() as conn:
        out = conn.execute(text(sql))
        rows = out.fetchall() if out.returns_rows else None
    eng.dispose()
    return rows

command.upgrade(cfg, "029_provider_catalog")
up = cols()
exec_("INSERT INTO model_server (name, base_url, backend_type, provider_id) "
      "VALUES ('b1', 'https://bedrock-runtime.us-east-1.amazonaws.com', 'BEDROCK', 'bedrock')")
command.upgrade(cfg, "029_provider_catalog")
command.downgrade(cfg, "028_mcp_gateway")
down = cols()
btype = exec_("SELECT backend_type FROM model_server WHERE name = 'b1'")[0][0]
command.upgrade(cfg, "029_provider_catalog")
reup = cols()
print("RESULT=" + json.dumps({"up": up, "down": down, "reup": reup, "btype": btype}))
"""


def test_migration_029_upgrade_downgrade_sqlite(tmp_path):
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db = tmp_path / "mig.db"
    env = {**os.environ, "REDIS_URL": "", "DATABASE_URL": f"sqlite:///{db}"}
    res = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_DRIVER), str(db)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=240,
    )
    assert res.returncode == 0, res.stderr[-3000:]
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("RESULT="))
    data = json.loads(line[len("RESULT="):])
    assert data["up"] == COLS
    assert data["down"] == []
    assert data["btype"] == "CUSTOM"
    assert data["reup"] == COLS
