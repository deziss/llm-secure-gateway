#!/usr/bin/env python3
"""Reproducible loopback latency benchmark for LLM Secure Gateway.

Spins up two isolated local OS processes (avoiding Python GIL interference
between load generator, gateway, and mock upstream) over loopback TCP with
pooled keep-alive HTTP clients:

  1. ``mock``    — minimal ASGI mock vLLM server returning deterministic JSON
                   for ``GET /v1/models`` and ``POST /v1/chat/completions``.
  2. ``gateway`` — the real ``llm_gateway.main:app`` (full FastAPI middleware
                   stack: auth, RBAC, policy, rate limiting, budget check,
                   audit, optional guardrails, adaptive throttle in ``observe``
                   mode) backed by an in-memory SQLite database.

Measures at each configured concurrency level (default ``1,10``):
  - ``GET /health`` (gateway direct)
  - ``GET /v1/models`` (API key auth, rate limit, policy, audit)
  - ``POST /v1/chat/completions`` — direct mock upstream baseline vs through
    the gateway, reporting ``gateway_added_p50_ms`` and ``gateway_added_p95_ms``.

Pass ``--with-guardrails`` to run an additional gateway pass with
``ENABLE_GUARDRAILS=true``.

Usage (inside Docker):
    docker run --rm --entrypoint python -v "$PWD:/work:ro" -w /work \\
      -e PYTHONPATH=/work/src -e DATABASE_URL="sqlite+aiosqlite:///:memory:" \\
      -e REDIS_URL="" -e LICENCIA_COMMUNITY_UNLIMITED="false" \\
      -e AUTH_SECRET="bench-secret-not-for-prod-1234567890" \\
      -e ENCRYPTION_KEY="$(docker run --rm --entrypoint python llm-secure-gateway-gateway:latest -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \\
      llm-secure-gateway-gateway:latest scripts/benchmark_gateway.py --requests 200
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

# Ensure src/ is importable when run directly from the repo root.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


MOCK_MODEL = "bench-model"
MOCK_MODELS_RESPONSE = json.dumps(
    {
        "object": "list",
        "data": [
            {
                "id": MOCK_MODEL,
                "object": "model",
                "created": 1700000000,
                "owned_by": "mock-vllm",
            }
        ],
    }
).encode("utf-8")

MOCK_CHAT_RESPONSE = json.dumps(
    {
        "id": "chatcmpl-bench-0001",
        "object": "chat.completion",
        "created": 1700000000,
        "model": MOCK_MODEL,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "ok",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 8,
            "completion_tokens": 1,
            "total_tokens": 9,
        },
    }
).encode("utf-8")

CHAT_PAYLOAD = {
    "model": MOCK_MODEL,
    "messages": [{"role": "user", "content": "Reply with ok."}],
    "max_tokens": 8,
    "temperature": 0.0,
    "stream": False,
}


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _read_gateway_version() -> str:
    try:
        from llm_gateway.observability import VERSION

        return str(VERSION)
    except Exception:
        pass
    pyproject = _REPO_ROOT / "pyproject.toml"
    if pyproject.is_file():
        match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject.read_text(), re.M)
        if match:
            return match.group(1)
    return "unknown"


def _detect_server_stack() -> dict[str, str]:
    info: dict[str, str] = {}
    for mod_name in ("uvicorn", "httpx", "uvloop", "httptools"):
        try:
            mod = __import__(mod_name)
            info[mod_name] = str(getattr(mod, "__version__", "installed"))
        except ImportError:
            info[mod_name] = "not installed"
    return info


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    return sorted_vals[f] + (k - f) * (sorted_vals[c] - sorted_vals[f])


def _summarize(latencies_ms: list[float], elapsed_s: float) -> dict[str, float]:
    s = sorted(latencies_ms)
    n = len(s)
    return {
        "n": n,
        "min_ms": round(s[0], 3),
        "p50_ms": round(_percentile(s, 50.0), 3),
        "p95_ms": round(_percentile(s, 95.0), 3),
        "p99_ms": round(_percentile(s, 99.0), 3),
        "max_ms": round(s[-1], 3),
        "mean_ms": round(statistics.fmean(s), 3),
        "rps": round(n / elapsed_s, 1) if elapsed_s > 0 else 0.0,
    }


# ---------------------------------------------------------------------------
# Subprocess role: mock vLLM upstream
# ---------------------------------------------------------------------------

async def _mock_asgi_app(scope, receive, send) -> None:
    if scope["type"] == "lifespan":
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return

    path = scope.get("path", "")
    # Drain request body completely so keep-alive connections stay clean.
    more = True
    while more:
        msg = await receive()
        more = bool(msg.get("more_body", False))

    if path.endswith("/models"):
        body = MOCK_MODELS_RESPONSE
        status = 200
    elif path.endswith("/chat/completions"):
        body = MOCK_CHAT_RESPONSE
        status = 200
    elif path == "/health":
        body = b'{"status":"ok"}'
        status = 200
    else:
        body = b'{"error":{"message":"not found"}}'
        status = 404

    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _run_mock_server(port: int, ready_file: str) -> None:
    import uvicorn

    Path(ready_file).write_text(json.dumps({"port": port}), encoding="utf-8")
    uvicorn.run(
        _mock_asgi_app,
        host="127.0.0.1",
        port=port,
        log_level="critical",
        access_log=False,
        loop="auto",
        http="auto",
    )


# ---------------------------------------------------------------------------
# Subprocess role: real llm_gateway server
# ---------------------------------------------------------------------------

def _run_gateway_server(
    port: int,
    mock_url: str,
    ready_file: str,
    guardrails_enabled: bool,
    throttle_mode: str,
) -> None:
    # Ensure safe benchmark defaults before importing llm_gateway.
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    os.environ.setdefault("REDIS_URL", "")
    os.environ.setdefault("LICENCIA_COMMUNITY_UNLIMITED", "false")
    os.environ.setdefault("AUTH_SECRET", "bench-secret-not-for-prod-1234567890")
    if not os.environ.get("ENCRYPTION_KEY"):
        from cryptography.fernet import Fernet

        os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")
    os.environ["THROTTLE_MODE"] = throttle_mode
    os.environ["ENABLE_GUARDRAILS"] = "true" if guardrails_enabled else "false"
    os.environ["GUARDRAIL_OUTPUT_ENABLED"] = "true" if guardrails_enabled else "false"
    os.environ.setdefault("ENABLE_AUDIT_DB", "false")
    os.environ.setdefault("ENABLE_SEMANTIC_CACHE", "false")
    os.environ.setdefault("DEFAULT_RATE_LIMIT_RPM", "1000000")
    os.environ.setdefault("DEFAULT_RATE_LIMIT_TPM", "0")
    os.environ.setdefault("DEFAULT_MAX_CONCURRENCY", "0")

    # Suppress noisy app logs so benchmark stdout stays clean and I/O doesn't skew timings.
    logging.disable(logging.CRITICAL)

    import uvicorn
    from llm_gateway.database import get_session_context, init_db
    from llm_gateway.main import app
    from llm_gateway.models import (
        APIKeyCreate,
        BackendType,
        ModelServer,
        Owner,
        OwnerPermission,
        OwnerType,
        SystemSetting,
    )
    from llm_gateway.services.auth_service import AuthService

    orig_lifespan = app.router.lifespan_context

    async def _seed_bench_data() -> str:
        await init_db()
        async with get_session_context() as session:
            session.add(
                Owner(
                    id="proj-bench",
                    type=OwnerType.PROJECT,
                    name="Benchmark Project",
                    is_active=True,
                    max_keys=10,
                    rate_limit_rpm=1_000_000,
                    rate_limit_tpm=0,
                    max_concurrency=0,
                )
            )
            session.add(
                ModelServer(
                    name="mock-vllm",
                    base_url=mock_url,
                    backend_type=BackendType.VLLM,
                    models=[MOCK_MODEL],
                    allowed_endpoints=["*"],
                    weight=100,
                )
            )
            session.add(
                OwnerPermission(
                    owner_id="proj-bench",
                    backend_name="mock-vllm",
                    allowed_models=["*"],
                    allowed_endpoints=["*"],
                )
            )
            settings = {
                "THROTTLE_MODE": throttle_mode,
                "ENABLE_GUARDRAILS": "true" if guardrails_enabled else "false",
                "GUARDRAIL_OUTPUT_ENABLED": "true" if guardrails_enabled else "false",
                "DEFAULT_RATE_LIMIT_RPM": "1000000",
                "DEFAULT_RATE_LIMIT_TPM": "0",
                "DEFAULT_MAX_CONCURRENCY": "0",
                "ENABLE_AUDIT_DB": "false",
                "ENABLE_SEMANTIC_CACHE": "false",
            }
            for k, v in settings.items():
                session.add(SystemSetting(key=k, value=v))

            raw_key, _api_key = await AuthService().create_api_key(
                session,
                APIKeyCreate(
                    owner="proj-bench",
                    scopes=["llm:*"],
                    rate_limit_rpm=1_000_000,
                    rate_limit_tpm=0,
                    max_concurrency=0,
                ),
            )
            await session.commit()
            return raw_key

    @asynccontextmanager
    async def _bench_lifespan(fastapi_app):
        async with orig_lifespan(fastapi_app):
            raw_key = await _seed_bench_data()
            Path(ready_file).write_text(
                json.dumps({"port": port, "api_key": raw_key}),
                encoding="utf-8",
            )
            yield

    app.router.lifespan_context = _bench_lifespan

    # Benchmark-only SQL query counter (never registered in production app code).
    from sqlalchemy import event as _sa_event
    from llm_gateway.database import engine as _bench_engine

    _sql_counter = [0]

    def _count_sql(conn, cursor, statement, parameters, context, executemany):
        _sql_counter[0] += 1

    _sa_event.listen(_bench_engine.sync_engine, "before_cursor_execute", _count_sql)

    @app.get("/__bench_sql_count", include_in_schema=False)
    async def _get_bench_sql_count():
        return {"sql_count": _sql_counter[0]}

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=port,
        log_level="critical",
        access_log=False,
        loop="auto",
        http="auto",
    )


# ---------------------------------------------------------------------------
# Client harness
# ---------------------------------------------------------------------------

async def _wait_for_ready(
    proc: subprocess.Popen[bytes],
    ready_file: Path,
    health_url: str,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    import httpx

    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if proc.poll() is not None:
            stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            raise RuntimeError(f"Subprocess exited early (rc={proc.returncode}):\n{stderr}")
        if ready_file.is_file():
            try:
                data = json.loads(ready_file.read_text(encoding="utf-8"))
                async with httpx.AsyncClient(timeout=2.0) as client:
                    resp = await client.get(health_url)
                    if resp.status_code == 200:
                        return data
            except Exception:
                pass
        await asyncio.sleep(0.05)
    stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    raise TimeoutError(f"Server at {health_url} did not become ready within {timeout_s}s\n{stderr}")


def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)


async def _run_load(
    client,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None,
    json_body: dict[str, Any] | None,
    requests_count: int,
    concurrency: int,
) -> dict[str, float]:
    sem = asyncio.Semaphore(concurrency)
    latencies_ms: list[float] = []
    errors: list[str] = []

    async def _one() -> None:
        async with sem:
            t0 = time.perf_counter()
            if method == "GET":
                resp = await client.get(url, headers=headers)
            else:
                resp = await client.post(url, headers=headers, json=json_body)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            if resp.status_code != 200:
                if len(errors) < 5:
                    errors.append(f"{resp.status_code}: {resp.text[:200]}")
                return
            latencies_ms.append(dt_ms)

    wall0 = time.perf_counter()
    await asyncio.gather(*(_one() for _ in range(requests_count)))
    wall_s = time.perf_counter() - wall0

    if errors:
        raise RuntimeError(f"Benchmark {method} {url} (c={concurrency}) had errors: {errors}")

    return _summarize(latencies_ms, wall_s)


async def _benchmark_pass(
    *,
    mock_url: str,
    gateway_url: str,
    api_key: str,
    requests_count: int,
    warmup_count: int,
    concurrencies: list[int],
    label: str,
    gw_pid: int | None = None,
) -> list[dict[str, Any]]:
    import httpx

    ps_proc = None
    if gw_pid is not None:
        try:
            import psutil
            ps_proc = psutil.Process(gw_pid)
        except Exception:
            ps_proc = None

    limits = httpx.Limits(
        max_keepalive_connections=max(20, max(concurrencies) * 2),
        max_connections=max(40, max(concurrencies) * 4),
    )
    gw_headers = {"x-api-key": api_key, "content-type": "application/json"}
    direct_headers = {"content-type": "application/json"}

    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(limits=limits, timeout=60.0) as client:
        for conc in concurrencies:
            n_req = max(requests_count, conc)
            n_warm = max(warmup_count, min(conc, 50))
            # 1. GET /health (gateway direct)
            await _run_load(
                client, "GET", f"{gateway_url}/health",
                headers=None, json_body=None,
                requests_count=n_warm, concurrency=conc,
            )
            health_stats = await _run_load(
                client, "GET", f"{gateway_url}/health",
                headers=None, json_body=None,
                requests_count=n_req, concurrency=conc,
            )
            results.append({"suite": label, "route": "GET /health", "concurrency": conc, **health_stats})

            # 2. GET /v1/models (through gateway: API key auth, rate limit, policy, audit)
            await _run_load(
                client, "GET", f"{gateway_url}/v1/models",
                headers=gw_headers, json_body=None,
                requests_count=n_warm, concurrency=conc,
            )
            models_stats = await _run_load(
                client, "GET", f"{gateway_url}/v1/models",
                headers=gw_headers, json_body=None,
                requests_count=n_req, concurrency=conc,
            )
            results.append({"suite": label, "route": "GET /v1/models", "concurrency": conc, **models_stats})

            # 3. POST /v1/chat/completions (direct mock upstream baseline)
            await _run_load(
                client, "POST", f"{mock_url}/v1/chat/completions",
                headers=direct_headers, json_body=CHAT_PAYLOAD,
                requests_count=n_warm, concurrency=conc,
            )
            direct_chat = await _run_load(
                client, "POST", f"{mock_url}/v1/chat/completions",
                headers=direct_headers, json_body=CHAT_PAYLOAD,
                requests_count=n_req, concurrency=conc,
            )
            results.append(
                {
                    "suite": label,
                    "route": "POST /v1/chat/completions (direct mock)",
                    "concurrency": conc,
                    **direct_chat,
                }
            )

            # 4. POST /v1/chat/completions (through gateway)
            await _run_load(
                client, "POST", f"{gateway_url}/v1/chat/completions",
                headers=gw_headers, json_body=CHAT_PAYLOAD,
                requests_count=n_warm, concurrency=conc,
            )
            await asyncio.sleep(0.05)
            sql_before = None
            try:
                sr = await client.get(f"{gateway_url}/__bench_sql_count")
                if sr.status_code == 200:
                    sql_before = sr.json().get("sql_count")
            except Exception:
                sql_before = None
            cpu_before = None
            t_cpu0 = time.perf_counter()
            if ps_proc is not None:
                try:
                    ct = ps_proc.cpu_times()
                    cpu_before = ct.user + ct.system
                except Exception:
                    cpu_before = None

            gw_chat = await _run_load(
                client, "POST", f"{gateway_url}/v1/chat/completions",
                headers=gw_headers, json_body=CHAT_PAYLOAD,
                requests_count=n_req, concurrency=conc,
            )

            cpu_pct = None
            rss_mb = None
            if ps_proc is not None and cpu_before is not None:
                try:
                    ct = ps_proc.cpu_times()
                    dt = max(time.perf_counter() - t_cpu0, 1e-6)
                    cpu_pct = round(((ct.user + ct.system) - cpu_before) / dt * 100.0, 1)
                    rss_mb = round(ps_proc.memory_info().rss / (1024 * 1024), 1)
                except Exception:
                    pass
            sql_per_req = None
            if sql_before is not None:
                try:
                    await asyncio.sleep(0.05)
                    sr2 = await client.get(f"{gateway_url}/__bench_sql_count")
                    if sr2.status_code == 200:
                        sql_after = sr2.json().get("sql_count")
                        if sql_after is not None:
                            sql_per_req = round((sql_after - sql_before) / max(n_req, 1), 2)
                except Exception:
                    pass

            added_p50 = round(gw_chat["p50_ms"] - direct_chat["p50_ms"], 3)
            added_p95 = round(gw_chat["p95_ms"] - direct_chat["p95_ms"], 3)
            row = {
                "suite": label,
                "route": "POST /v1/chat/completions (gateway)",
                "concurrency": conc,
                **gw_chat,
                "gateway_added_p50_ms": added_p50,
                "gateway_added_p95_ms": added_p95,
            }
            if sql_per_req is not None:
                row["sql_per_req"] = sql_per_req
            if cpu_pct is not None:
                row["cpu_pct"] = cpu_pct
            if rss_mb is not None:
                row["rss_mb"] = rss_mb
            results.append(row)

    return results


async def _run_suite(args: argparse.Namespace) -> dict[str, Any]:
    concurrencies = [int(c.strip()) for c in args.concurrency.split(",") if c.strip()]
    throttle_mode = "observe"

    # Build child environment ensuring required vars are populated.
    child_env = os.environ.copy()
    child_env.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    child_env.setdefault("REDIS_URL", "")
    child_env.setdefault("LICENCIA_COMMUNITY_UNLIMITED", "false")
    child_env.setdefault("AUTH_SECRET", "bench-secret-not-for-prod-1234567890")
    if not child_env.get("ENCRYPTION_KEY"):
        from cryptography.fernet import Fernet

        child_env["ENCRYPTION_KEY"] = Fernet.generate_key().decode("ascii")

    passes: list[tuple[str, bool]] = [("default (guardrails=off, throttle=observe)", False)]
    if args.with_guardrails:
        passes.append(("guardrails (guardrails=on, throttle=observe)", True))

    all_results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="gw_bench_") as tmpdir:
        tmp = Path(tmpdir)
        mock_port = _find_free_port()
        mock_ready = tmp / "mock.ready"
        mock_url = f"http://127.0.0.1:{mock_port}"
        mock_proc = subprocess.Popen(
            [
                sys.executable,
                __file__,
                "--_role",
                "mock",
                "--_port",
                str(mock_port),
                "--_ready-file",
                str(mock_ready),
            ],
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            await _wait_for_ready(mock_proc, mock_ready, f"{mock_url}/health")

            for idx, (label, gr_enabled) in enumerate(passes):
                gw_port = _find_free_port()
                gw_ready = tmp / f"gateway_{idx}.ready"
                gw_url = f"http://127.0.0.1:{gw_port}"
                gw_proc = subprocess.Popen(
                    [
                        sys.executable,
                        __file__,
                        "--_role",
                        "gateway",
                        "--_port",
                        str(gw_port),
                        "--_mock-url",
                        mock_url,
                        "--_ready-file",
                        str(gw_ready),
                        "--_throttle-mode",
                        throttle_mode,
                        *(["--_guardrails"] if gr_enabled else []),
                    ],
                    env=child_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                try:
                    gw_meta = await _wait_for_ready(gw_proc, gw_ready, f"{gw_url}/health")
                    pass_results = await _benchmark_pass(
                        mock_url=mock_url,
                        gateway_url=gw_url,
                        api_key=gw_meta["api_key"],
                        requests_count=args.requests,
                        warmup_count=args.warmup,
                        concurrencies=concurrencies,
                        label=label,
                        gw_pid=gw_proc.pid,
                    )
                    all_results.extend(pass_results)
                finally:
                    _terminate_proc(gw_proc)
        finally:
            _terminate_proc(mock_proc)

    stack = _detect_server_stack()
    return {
        "environment": {
            "gateway_version": _read_gateway_version(),
            "python_version": platform.python_version(),
            "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "cpu_count": os.cpu_count(),
            "server_stack": stack,
        },
        "harness": {
            "requests_per_case": args.requests,
            "warmup_per_case": args.warmup,
            "concurrencies": concurrencies,
            "database": "sqlite+aiosqlite:///:memory:",
            "redis": "disabled (in-process rate limiter / cache)",
            "auth": "x-api-key (llm:* scope, warm key cache after warmup)",
            "rate_limit_rpm": 1000000,
            "audit_db": False,
            "semantic_cache": False,
            "throttle_mode": throttle_mode,
            "with_guardrails_pass": bool(args.with_guardrails),
            "process_topology": "3 separate loopback processes (mock vLLM, gateway, httpx client)",
            "http_client": "httpx.AsyncClient with pooled keep-alive",
            "disclosures": [
                "In-memory SQLite and no Redis isolate gateway Python/middleware overhead; production Postgres + Redis adds network RTT.",
                "Structured audit JSON is emitted to stdout (redirected to DEVNULL); ENABLE_AUDIT_DB=false.",
                "Mock upstream returns deterministic JSON immediately over loopback TCP with zero GPU inference time.",
                "gateway_added_p50_ms / p95_ms = gateway chat latency minus direct mock chat latency at the same concurrency.",
            ],
        },
        "results": all_results,
    }


def _render_markdown(report: dict[str, Any]) -> str:
    env = report["environment"]
    h = report["harness"]
    stack_str = ", ".join(f"{k} {v}" for k, v in env["server_stack"].items())

    lines = [
        f"# LLM Secure Gateway v{env['gateway_version']} — Loopback Latency Benchmark",
        "",
        "## Environment",
        "",
        f"- **Gateway version:** `{env['gateway_version']}`",
        f"- **Python:** `{env['python_version']}`",
        f"- **OS:** `{env['os']}`",
        f"- **CPUs:** `{env['cpu_count']}`",
        f"- **Stack:** `{stack_str}`",
        "",
        "## Results",
        "",
        "| Suite | Route | Concurrency | p50 (ms) | p95 (ms) | p99 (ms) | Mean (ms) | RPS | Added p50 (ms) | Added p95 (ms) | SQL/req | CPU % | RSS (MB) |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in report["results"]:
        added_p50 = f"{r['gateway_added_p50_ms']:.3f}" if "gateway_added_p50_ms" in r else "—"
        added_p95 = f"{r['gateway_added_p95_ms']:.3f}" if "gateway_added_p95_ms" in r else "—"
        sql_pr = f"{r['sql_per_req']:.2f}" if "sql_per_req" in r else "—"
        cpu_p = f"{r['cpu_pct']:.1f}" if "cpu_pct" in r else "—"
        rss = f"{r['rss_mb']:.1f}" if "rss_mb" in r else "—"
        lines.append(
            f"| {r['suite']} | `{r['route']}` | {r['concurrency']} | "
            f"{r['p50_ms']:.3f} | {r['p95_ms']:.3f} | {r['p99_ms']:.3f} | "
            f"{r['mean_ms']:.3f} | {r['rps']:.1f} | {added_p50} | {added_p95} | {sql_pr} | {cpu_p} | {rss} |"
        )

    lines.extend(
        [
            "",
            "## Harness & Disclosures",
            "",
            f"- **Requests/case:** `{h['requests_per_case']}` (warmup: `{h['warmup_per_case']}`)",
            f"- **Topology:** {h['process_topology']}",
            f"- **DB / Redis:** `{h['database']}` / {h['redis']}",
            f"- **Auth / Rate limit:** {h['auth']} / `rate_limit_rpm={h['rate_limit_rpm']}`",
            f"- **Throttle / Audit DB / Semantic cache:** `THROTTLE_MODE={h['throttle_mode']}` / `ENABLE_AUDIT_DB={str(h['audit_db']).lower()}` / `ENABLE_SEMANTIC_CACHE={str(h['semantic_cache']).lower()}`",
        ]
    )
    for d in h["disclosures"]:
        lines.append(f"- {d}")

    lines.extend(["", "## JSON Summary", "", "```json", json.dumps(report, indent=2), "```"])
    return "\n".join(lines)


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Benchmark LLM Secure Gateway loopback latency.")
    p.add_argument("--requests", type=int, default=200, help="Timed requests per case (default: 200)")
    p.add_argument("--warmup", type=int, default=20, help="Warmup requests per case (default: 20)")
    p.add_argument("--concurrency", type=str, default="1,10", help="Comma-separated concurrency levels (default: 1,10)")
    p.add_argument("--with-guardrails", action="store_true", help="Run an extra pass with ENABLE_GUARDRAILS=true")
    p.add_argument("--json", action="store_true", help="Output raw JSON only")
    # Internal subprocess roles
    p.add_argument("--_role", choices=("mock", "gateway"), help=argparse.SUPPRESS)
    p.add_argument("--_port", type=int, help=argparse.SUPPRESS)
    p.add_argument("--_mock-url", type=str, help=argparse.SUPPRESS)
    p.add_argument("--_ready-file", type=str, help=argparse.SUPPRESS)
    p.add_argument("--_guardrails", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--_throttle-mode", type=str, default="observe", help=argparse.SUPPRESS)
    return p.parse_args()


def main() -> None:
    args = _parse_args()
    if args._role == "mock":
        _run_mock_server(args._port, args._ready_file)
        return
    if args._role == "gateway":
        _run_gateway_server(
            args._port,
            args._mock_url,
            args._ready_file,
            args._guardrails,
            args._throttle_mode,
        )
        return

    report = asyncio.run(_run_suite(args))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_render_markdown(report))


if __name__ == "__main__":
    main()
