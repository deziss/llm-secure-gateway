"""Migration 028_mcp_gateway up/down/up on SQLite (same harness as the 027 SSO test)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

MCP_TABLES = [
    "mcp_oauth_clients", "mcp_oauth_consents", "mcp_oauth_grants", "mcp_oauth_refresh_tokens",
    "mcp_oauth_transients", "mcp_servers", "mcp_signing_keys", "mcp_tool_permissions", "mcp_tools",
    "mcp_upstream_tokens",
]

_DRIVER = """
import json, os, sys
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

db_path = sys.argv[1]
names = set(json.loads(sys.argv[2]))
cfg = Config(os.path.join(os.getcwd(), "alembic.ini"))

def tables():
    eng = create_engine(f"sqlite:///{db_path}")
    t = set(inspect(eng).get_table_names())
    eng.dispose()
    return sorted(x for x in t if x in names)

command.upgrade(cfg, "028_mcp_gateway")
up = tables()
command.upgrade(cfg, "028_mcp_gateway")
command.downgrade(cfg, "027_sso")
down = tables()
command.upgrade(cfg, "028_mcp_gateway")
reup = tables()
print("RESULT=" + json.dumps({"up": up, "down": down, "reup": reup}))
"""


def test_migration_028_upgrade_downgrade_sqlite(tmp_path):
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db = tmp_path / "mig.db"
    env = {**os.environ, "REDIS_URL": "", "DATABASE_URL": f"sqlite:///{db}"}
    res = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_DRIVER), str(db), json.dumps(MCP_TABLES)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=240,
    )
    assert res.returncode == 0, res.stderr[-3000:]
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("RESULT="))
    data = json.loads(line[len("RESULT="):])
    assert data["up"] == MCP_TABLES
    assert data["down"] == []
    assert data["reup"] == MCP_TABLES
