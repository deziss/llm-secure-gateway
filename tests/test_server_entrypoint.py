"""Unit tests for the POSIX ASGI server entrypoint (scripts/entrypoint.sh)."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ENTRYPOINT = Path(__file__).resolve().parent.parent / "scripts" / "entrypoint.sh"
SAFE_PATH = "/usr/bin:/bin"


def _run_entrypoint(
    extra_env: dict[str, str],
    *,
    path: str = SAFE_PATH,
    dry_run: bool = True,
) -> subprocess.CompletedProcess[str]:
    env: dict[str, str] = {"PATH": path}
    if dry_run:
        env["ENTRYPOINT_DRY_RUN"] = "1"
    env.update(extra_env)
    return subprocess.run(
        ["/bin/sh", str(ENTRYPOINT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _make_stub_granian(tmp_path: Path) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "granian"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    return f"{bin_dir}:{SAFE_PATH}"


def test_entrypoint_is_executable_and_valid_sh() -> None:
    mode = os.stat(ENTRYPOINT).st_mode
    assert mode & stat.S_IXUSR, "scripts/entrypoint.sh must be executable"
    check = subprocess.run(
        ["/bin/sh", "-n", str(ENTRYPOINT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check.returncode == 0, check.stderr


def test_default_uses_granian_with_stub_binary(tmp_path: Path) -> None:
    res = _run_entrypoint({}, path=_make_stub_granian(tmp_path))
    assert res.returncode == 0, res.stderr
    assert (
        res.stdout.strip()
        == "granian --interface asgi --host 0.0.0.0 --port 8000 --workers 1 --log-level info llm_gateway.main:app"
    )


def test_default_missing_granian_exits_with_helpful_error() -> None:
    res = _run_entrypoint({}, path=SAFE_PATH)
    assert res.returncode == 1
    assert "granian" in res.stderr
    assert "llm-gateway[rust-server]" in res.stderr
    assert "INSTALL_GRANIAN=true" in res.stderr
    assert "GATEWAY_SERVER=uvicorn" in res.stderr


def test_uvicorn_preserves_env_vars_when_gateway_workers_unset() -> None:
    res = _run_entrypoint(
        {
            "GATEWAY_SERVER": "uvicorn",
            "UVICORN_LOOP": "uvloop",
            "UVICORN_WORKERS": "4",
            "UVICORN_TIMEOUT_KEEP_ALIVE": "75",
        }
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "uvicorn llm_gateway.main:app --host 0.0.0.0 --port 8000"
    assert "--loop" not in res.stdout
    assert "--workers" not in res.stdout


def test_uvicorn_with_empty_gateway_workers_omits_flag() -> None:
    res = _run_entrypoint(
        {
            "GATEWAY_SERVER": "uvicorn",
            "GATEWAY_WORKERS": "",
            "UVICORN_WORKERS": "4",
        }
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "uvicorn llm_gateway.main:app --host 0.0.0.0 --port 8000"


def test_uvicorn_passes_explicit_host_port_and_workers() -> None:
    res = _run_entrypoint(
        {
            "GATEWAY_SERVER": "uvicorn",
            "GATEWAY_HOST": "127.0.0.1",
            "GATEWAY_PORT": "9000",
            "GATEWAY_WORKERS": "3",
        }
    )
    assert res.returncode == 0, res.stderr
    assert (
        res.stdout.strip()
        == "uvicorn llm_gateway.main:app --host 127.0.0.1 --port 9000 --workers 3"
    )


def test_granian_missing_exits_with_helpful_error() -> None:
    res = _run_entrypoint({"GATEWAY_SERVER": "granian"}, path=SAFE_PATH)
    assert res.returncode == 1
    assert "granian" in res.stderr
    assert "llm-gateway[rust-server]" in res.stderr
    assert "INSTALL_GRANIAN=true" in res.stderr
    assert "GATEWAY_SERVER=uvicorn" in res.stderr


def test_granian_defaults_with_stub_binary(tmp_path: Path) -> None:
    res = _run_entrypoint(
        {"GATEWAY_SERVER": "granian"},
        path=_make_stub_granian(tmp_path),
    )
    assert res.returncode == 0, res.stderr
    assert (
        res.stdout.strip()
        == "granian --interface asgi --host 0.0.0.0 --port 8000 --workers 1 --log-level info llm_gateway.main:app"
    )


def test_granian_falls_back_to_uvicorn_workers(tmp_path: Path) -> None:
    res = _run_entrypoint(
        {
            "GATEWAY_SERVER": "granian",
            "UVICORN_WORKERS": "4",
        },
        path=_make_stub_granian(tmp_path),
    )
    assert res.returncode == 0, res.stderr
    assert "--workers 4" in res.stdout


def test_granian_explicit_workers_host_port_and_lowercased_log_level(tmp_path: Path) -> None:
    res = _run_entrypoint(
        {
            "GATEWAY_SERVER": "GRANIAN",
            "GATEWAY_HOST": "127.0.0.1",
            "GATEWAY_PORT": "8081",
            "GATEWAY_WORKERS": "2",
            "UVICORN_WORKERS": "4",
            "LOG_LEVEL": "WARNING",
        },
        path=_make_stub_granian(tmp_path),
    )
    assert res.returncode == 0, res.stderr
    assert (
        res.stdout.strip()
        == "granian --interface asgi --host 127.0.0.1 --port 8081 --workers 2 --log-level warning llm_gateway.main:app"
    )


def test_unknown_gateway_server_exits_nonzero() -> None:
    res = _run_entrypoint({"GATEWAY_SERVER": "gunicorn"})
    assert res.returncode == 1
    assert "gunicorn" in res.stderr
    assert "uvicorn" in res.stderr
    assert "granian" in res.stderr
