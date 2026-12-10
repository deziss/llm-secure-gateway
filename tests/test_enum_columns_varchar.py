"""2.2.1: enum fields must map to VARCHAR, never a native Postgres enum.

A native enum makes SQLAlchemy cast every bind to ::backendtype / ::ownertype /
::role, which fails on databases built by migrations (no such type) and on old
create_all databases whose enum lacks newer members (RAY_SERVE, SGLANG, ...).
"""
import importlib

import pytest
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from llm_gateway.auth.models import User
from llm_gateway.models import ModelServer, Owner


@pytest.mark.parametrize(
    "table,column",
    [(ModelServer.__table__, "backend_type"), (Owner.__table__, "type"), (User.__table__, "role")],
)
def test_enum_column_is_not_native(table, column):
    col_type = table.c[column].type
    assert isinstance(col_type, SAEnum)
    assert col_type.native_enum is False
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
    assert "VARCHAR(32)" in ddl
    assert "CREATE TYPE" not in ddl


def test_enum_values_stored_as_member_names():
    col_type = ModelServer.__table__.c.backend_type.type
    proc = col_type.bind_processor(postgresql.dialect())
    from llm_gateway.models import BackendType

    value = proc(BackendType.RAY_SERVE) if proc else BackendType.RAY_SERVE.name
    assert value == "RAY_SERVE"


def test_migration_025_default_literal():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "025_enum_columns_to_varchar.py"
    spec = importlib.util.spec_from_file_location("mig025", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._default_literal("'VLLM'::backendtype") == "'VLLM'"
    assert mod._default_literal("'VIEWER'::role") == "'VIEWER'"
    assert mod._default_literal(None) is None
    assert mod._default_literal("nextval('x')") is None
    assert mod.down_revision == "024_backendtype_enum_values"
