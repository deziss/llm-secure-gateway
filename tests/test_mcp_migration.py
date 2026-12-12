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


_FK_DRIVER = """
import json, os, sys, uuid
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

db_path = sys.argv[1]
cfg = Config(os.path.join(os.getcwd(), "alembic.ini"))
eng = create_engine(f"sqlite:///{db_path}")

def shape():
    insp = inspect(eng)
    cols = {c["name"]: c["nullable"] for c in insp.get_columns("mcp_upstream_tokens")}
    fks = [(fk["referred_table"], fk["constrained_columns"], (fk.get("options") or {}).get("ondelete"))
           for fk in insp.get_foreign_keys("mcp_upstream_tokens")]
    ixs = sorted(ix["name"] for ix in insp.get_indexes("mcp_upstream_tokens"))
    return {"cols": cols, "fks": sorted(fks, key=str), "indexes": ixs}

command.upgrade(cfg, "028_mcp_gateway")
fresh = shape()

# An earlier beta of 028: subject only (no user_id FK, no token_meta), one real user, one orphan.
good, orphan_user = uuid.uuid4(), uuid.uuid4()
with eng.begin() as c:
    c.exec_driver_sql("DROP TABLE mcp_upstream_tokens")
    c.exec_driver_sql(
        "CREATE TABLE mcp_upstream_tokens (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "server_id INTEGER NOT NULL, "
        "subject VARCHAR(128) NOT NULL, access_token_enc TEXT, refresh_token_enc TEXT, token_type VARCHAR(32), "
        "scopes JSON, expires_at DATETIME, created_at DATETIME NOT NULL, updated_at DATETIME, "
        "CONSTRAINT uq_mcp_upstream_tokens_server_subject UNIQUE (server_id, subject), "
        "CONSTRAINT fk_mcp_upstream_tokens_server_id FOREIGN KEY(server_id) "
        "REFERENCES mcp_servers (id) ON DELETE CASCADE)"
    )
    c.exec_driver_sql(
        "INSERT INTO user (id, email, hashed_password, is_active, is_superuser, is_verified, role, created_at) "
        "VALUES (?, 'u@test.local', 'x', 1, 0, 1, 'VIEWER', '2026-01-01 00:00:00')", (good.hex,))
    for sub in (str(good), str(orphan_user), "not-a-uuid"):
        c.exec_driver_sql(
            "INSERT INTO mcp_upstream_tokens (server_id, subject, created_at) VALUES (1, ?, '2026-01-01 00:00:00')",
            (sub,))
command.stamp(cfg, "027_sso")
command.upgrade(cfg, "028_mcp_gateway")
patched = shape()
with eng.connect() as c:
    rows = [tuple(r) for r in c.exec_driver_sql("SELECT subject, user_id FROM mcp_upstream_tokens").all()]
print("RESULT=" + json.dumps({"fresh": fresh, "patched": patched, "rows": rows, "good": str(good), "good_hex": good.hex}))
"""


def test_migration_028_upstream_tokens_user_fk_sqlite(tmp_path):
    """mcp_upstream_tokens.user_id: FK to user.id ON DELETE CASCADE, fresh and patched from an older beta."""
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db = tmp_path / "fk.db"
    env = {**os.environ, "REDIS_URL": "", "DATABASE_URL": f"sqlite:///{db}"}
    res = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_FK_DRIVER), str(db)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=240,
    )
    assert res.returncode == 0, res.stderr[-3000:]
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("RESULT="))
    data = json.loads(line[len("RESULT="):])
    for key in ("fresh", "patched"):
        shape = data[key]
        assert shape["cols"]["user_id"] is False, (key, shape)
        assert ["user", ["user_id"], "CASCADE"] in [list(fk) for fk in shape["fks"]], (key, shape)
        assert ["mcp_servers", ["server_id"], "CASCADE"] in [list(fk) for fk in shape["fks"]], (key, shape)
        assert "ix_mcp_upstream_tokens_user_id" in shape["indexes"], (key, shape)
    assert "token_meta" in data["patched"]["cols"]
    # Only the row whose subject is an existing user survived, with user_id backfilled.
    assert [(sub, uid) for sub, uid in data["rows"]] == [(data["good"], data["good_hex"])]
