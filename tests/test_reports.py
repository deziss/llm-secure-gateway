"""/admin/reports endpoints: degradation on an empty DB, aggregate math, PDF modes.

Uses a bare FastAPI app + the real router + a real in-memory SQLite session, like
tests/test_observability_api.py, so CSRF/other global middleware stays out of the
picture. The narrative LLM call is always intercepted by respx: no test touches
the network.
"""
import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import respx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel

from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.models import (
    BackendType,
    GpuMetrics1m,
    ModelServer,
    ModelTelemetryRollup,
    NodeMetrics1m,
    SpendRecord,
)
from llm_gateway.routers import reports


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


def _build_app(db_sess: AsyncSession, role=Role.MANAGER) -> FastAPI:
    app = FastAPI()
    app.include_router(reports.router)
    user = SimpleNamespace(id="u-rpt", role=role, is_superuser=(role == Role.ADMIN))
    app.dependency_overrides[current_active_user] = lambda: user

    async def _override_session():
        yield db_sess

    app.dependency_overrides[get_session] = _override_session
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed(db_sess: AsyncSession):
    """Two servers, two models (one shared), 2 GPUs on one host, 1 node, spend."""
    bucket = _now() - timedelta(minutes=5)

    db_sess.add(ModelServer(
        name="vllm-a", base_url="http://vllm-a:8000", backend_type=BackendType.VLLM,
        models=["m1", "m2"], api_key="sk-secret", gpu_host="gpu-host-1", gpu_indices=[0],
    ))
    db_sess.add(ModelServer(
        name="ollama-b", base_url="http://ollama-b:11434", backend_type=BackendType.OLLAMA,
        models=["m2"], gpu_host="gpu-host-1", gpu_indices=None,
    ))
    db_sess.add(ModelServer(
        name="gen-backend", base_url="http://gen-backend:11434",
        backend_type=BackendType.OLLAMA, models=["m1"],
    ))

    # m1 on vllm-a: 100 req / 10 err, ttft 2000ms over 20, duration 40000 over 100,
    # decode 600 over 10, 1000 tokens. p90 = 300 (count 10) and 100 (count 10).
    db_sess.add(ModelTelemetryRollup(
        bucket_time=bucket, server="vllm-a", server_type="vllm", model="m1",
        requests=100, errors=10, prompt_tokens=600, completion_tokens=400,
        total_tokens=1000, ttft_sum_ms=2000.0, ttft_count=20, ttft_p90_ms=300.0,
        duration_sum_ms=40000.0, decode_tps_sum=600.0, decode_n=10, samples_count=5,
    ))
    db_sess.add(ModelTelemetryRollup(
        bucket_time=bucket - timedelta(minutes=1), server="vllm-a", server_type="vllm",
        model="m1", requests=0, errors=0, total_tokens=0, ttft_p90_ms=100.0,
        ttft_count=10, ttft_sum_ms=0.0, samples_count=1,
    ))
    db_sess.add(ModelTelemetryRollup(
        bucket_time=bucket, server="vllm-a", server_type="vllm", model="m2",
        requests=30, errors=0, prompt_tokens=2000, completion_tokens=1000,
        total_tokens=3000, ttft_count=0, samples_count=2,
    ))
    db_sess.add(ModelTelemetryRollup(
        bucket_time=bucket, server="ollama-b", server_type="ollama", model="m2",
        requests=20, errors=4, prompt_tokens=500, completion_tokens=250,
        total_tokens=1000, ttft_count=0, samples_count=1,
    ))

    # Same (host, gpu) twice: weighted util = (100*2 + 40*8) / 10 = 52.
    db_sess.add(GpuMetrics1m(
        bucket_time=bucket, host="gpu-host-1", gpu_index=0, uuid="GPU-0",
        util_avg=100.0, util_max=100.0, mem_pct_avg=50.0, mem_used_mib_avg=20000.0,
        mem_total_mib=40960.0, temp_avg=60.0, power_avg=250.0, sample_count=2,
    ))
    db_sess.add(GpuMetrics1m(
        bucket_time=bucket - timedelta(minutes=1), host="gpu-host-1", gpu_index=0,
        util_avg=40.0, util_max=90.0, mem_pct_avg=25.0, mem_used_mib_avg=10240.0,
        mem_total_mib=40960.0, temp_avg=40.0, power_avg=100.0, sample_count=8,
    ))
    # gpu 1 only belongs to ollama-b (gpu_indices=None attributes all GPUs).
    db_sess.add(GpuMetrics1m(
        bucket_time=bucket, host="gpu-host-1", gpu_index=1, uuid="GPU-1",
        util_avg=10.0, util_max=12.0, mem_pct_avg=5.0, mem_used_mib_avg=512.0,
        mem_total_mib=8192.0, temp_avg=30.0, power_avg=40.0, sample_count=4,
    ))

    db_sess.add(NodeMetrics1m(
        bucket_time=bucket, host="gpu-host-1", cpu_avg=10.0, mem_pct_avg=70.0,
        disk_pct_avg=33.0, load_1m_avg=2.5, sample_count=1,
    ))
    db_sess.add(NodeMetrics1m(
        bucket_time=bucket - timedelta(minutes=1), host="gpu-host-1", cpu_avg=50.0,
        mem_pct_avg=80.0, disk_pct_avg=33.0, load_1m_avg=3.5, sample_count=3,
    ))

    # m1 is served by exactly one server -> its apportioned cost is exact.
    db_sess.add(SpendRecord(owner_id="o1", model="m1", provider="vllm",
                            cost_usd=0.9, created_at=bucket))
    # m2 is shared 3000:1000 tokens -> 0.4 splits 0.3 / 0.1.
    db_sess.add(SpendRecord(owner_id="o1", model="m2", provider="vllm",
                            cost_usd=0.4, created_at=bucket))
    # Unrelated spend outside the model list must not leak into any row.
    db_sess.add(SpendRecord(owner_id="o2", model="m9", provider="other",
                            cost_usd=5.0, created_at=bucket))
    # Spend outside the window must be ignored.
    db_sess.add(SpendRecord(owner_id="o2", model="m1", provider="vllm", cost_usd=99.0,
                            created_at=_now() - timedelta(days=40)))
    await db_sess.commit()


TOP_KEYS = {"summary", "period_start", "period_end", "servers", "models", "gpus", "nodes", "generators"}


@pytest.mark.asyncio
async def test_report_data_degrades_on_empty_database(db_session):
    """Every range answers 200 with the full envelope on a fresh install."""
    app = _build_app(db_session)
    async with _client(app) as client:
        for range_key in ("1h", "24h", "7d", "30d"):
            resp = await client.get("/admin/reports/data", params={"range": range_key})
            assert resp.status_code == 200, range_key
            body = resp.json()
            assert set(body) == TOP_KEYS, range_key
            assert body["summary"]["range"] == range_key
            assert body["servers"] == [] and body["models"] == []
            assert body["gpus"] == [] and body["nodes"] == []
            assert body["generators"] == []
            # no data -> nulls, never NaN/Infinity, and cost is null not 0
            assert body["summary"]["cost_usd"] is None
            assert body["summary"]["requests"] == 0
            assert body["summary"]["error_rate"] is None
            assert body["summary"]["gpu_mem_used"] == {"mib": None, "gib": None,
                                                      "label": "—"}
            assert body["summary"]["node_mem_used"]["mib"] is None
            assert "NaN" not in resp.text and "Infinity" not in resp.text


@pytest.mark.asyncio
async def test_report_data_unknown_range_falls_back_to_24h(db_session):
    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.get("/admin/reports/data", params={"range": "99x"})
        assert resp.status_code == 200
        assert resp.json()["summary"]["range"] == "24h"
        default = await client.get("/admin/reports/data")
        assert default.json()["summary"]["range"] == "24h"


@pytest.mark.asyncio
async def test_report_data_custom_range(db_session):
    """range=custom honours start/end, clamps a future end, and reports the period."""
    app = _build_app(db_session)
    now = _now()
    start = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    async with _client(app) as client:
        resp = await client.get("/admin/reports/data",
                                params={"range": "custom", "start": start,
                                        "end": now.strftime("%Y-%m-%dT%H:%M:%S")})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert set(body) == TOP_KEYS
        assert body["summary"]["range"].startswith(start[:10])
        assert body["period_start"].startswith(start[:10])

    # A date-only *start* is midnight; a future date-only *end* clamps to now.
    day = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    async with _client(app) as client:
        resp = await client.get("/admin/reports/data",
                                params={"range": "custom", "start": day,
                                        "end": (now + timedelta(days=3)).strftime("%Y-%m-%d")})
        assert resp.status_code == 200
        body = resp.json()
        assert body["period_start"] == f"{day}T00:00:00"
        assert "now" not in body["summary"]["range"]  # label is a concrete window


@pytest.mark.asyncio
async def test_report_data_custom_range_errors(db_session):
    """Unusable custom windows answer 400 with a readable message (GET and PDF)."""
    app = _build_app(db_session)
    async with _client(app) as client:
        for params in (
            {"range": "custom"},                                        # missing bounds
            {"range": "custom", "start": "garbage", "end": "2026-01-02"},
            {"range": "custom", "start": "2026-01-02T10:00", "end": "2026-01-02T10:00:30"},
        ):
            resp = await client.get("/admin/reports/data", params=params)
            assert resp.status_code == 400, params
            assert resp.json()["detail"]
        resp = await client.post("/admin/reports/pdf",
                                 json={"range": "custom", "start": "nope", "end": "also-nope"})
        assert resp.status_code == 400


def test_parse_custom_range_accepts_common_forms():
    now = datetime(2026, 1, 10, 12, 0, 0)
    since, until = reports.parse_custom_range("2026-01-08", "2026-01-09", now=now)
    assert since == datetime(2026, 1, 8, 0, 0, 0)
    assert until == datetime(2026, 1, 9, 23, 59, 59)  # date-only end = end of day
    since, until = reports.parse_custom_range("2026-01-08 06:30", "2026-01-09T06:30:45Z", now=now)
    assert since == datetime(2026, 1, 8, 6, 30) and until == datetime(2026, 1, 9, 6, 30, 45)
    since, until = reports.parse_custom_range("2026-01-08T00:00", "2030-01-01", now=now)
    assert until == now  # future clamp
    with pytest.raises(reports.BadRange):
        reports.parse_custom_range("2026-01-08T00:00", "2026-01-08T00:00:30", now=now)
    with pytest.raises(reports.BadRange):
        reports.parse_custom_range(None, "2026-01-08", now=now)


@pytest.mark.asyncio
async def test_report_data_aggregates_servers_models_gpus_nodes(db_session):
    await _seed(db_session)
    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.get("/admin/reports/data", params={"range": "24h"})
        assert resp.status_code == 200
        body = resp.json()

    models = {(r["server"], r["model"]): r for r in body["models"]}
    servers = {r["server"]: r for r in body["servers"]}
    gpus = {(g["host"], g["gpu_index"]): g for g in body["gpus"]}

    # ── model rows: sums -> rates and averages ────────────────────────────
    m1 = models[("vllm-a", "m1")]
    assert m1["requests"] == 100 and m1["errors"] == 10
    assert m1["error_rate"] == 0.1                    # 10/100
    assert m1["avg_ttft_ms"] == 66.7                  # 2000/(20+10)
    assert m1["avg_duration_ms"] == 400.0             # 40000/100
    assert m1["decode_tps"] == 60.0                   # 600/10
    assert m1["p90_ttft_ms"] == 233.3                 # (300*20 + 100*10)/30
    assert m1["cost_usd"] == 0.9                      # single server -> exact
    assert m1["total_tokens"] == 1000

    # m2 is shared: 0.4 USD splits by the tokens share 3000:1000
    m2a = models[("vllm-a", "m2")]
    m2b = models[("ollama-b", "m2")]
    assert m2a["cost_usd"] == 0.3 and m2b["cost_usd"] == 0.1
    assert m2b["error_rate"] == 0.2 and m2b["decode_tps"] is None
    assert m2a["avg_ttft_ms"] is None                 # ttft_count == 0

    # rows sorted by requests desc
    assert [r["requests"] for r in body["models"]] == sorted(
        (r["requests"] for r in body["models"]), reverse=True)

    # ── server rows ───────────────────────────────────────────────────────
    a = servers["vllm-a"]
    assert a["server_type"] == "vllm"
    assert a["requests"] == 130 and a["errors"] == 10
    assert a["error_rate"] == round(10 / 130, 4)
    assert a["total_tokens"] == 4000
    assert a["cost_usd"] == pytest.approx(1.2, abs=1e-9)   # 0.9 + 0.3
    # pinned to GPU 0 only: weighted util (100*2 + 40*8)/10 = 52
    assert a["gpu_util_avg_pct"] == 52.0
    assert a["gpu_mem_used"]["mib"] == 12192.0        # (20000*2 + 10240*8)/10
    assert a["gpu_mem_used"]["gib"] == 11.91
    assert a["gpu_mem_used"]["label"] == "11.91 GiB"  # label switches at >=1024 MiB
    assert a["gpu_mem_total"] == {"mib": 40960.0, "gib": 40.0, "label": "40.00 GiB"}

    b = servers["ollama-b"]
    assert b["server_type"] == "ollama"
    assert b["cost_usd"] == 0.1
    # gpu_indices null -> every GPU of the host, so util mixes in GPU 1 (weight 4)
    assert b["gpu_util_avg_pct"] == round((100 * 2 + 40 * 8 + 10 * 4) / 14, 2)
    assert b["gpu_mem_used"]["mib"] == round((20000 * 2 + 10240 * 8 + 512 * 4) / 14, 1)
    assert b["gpu_mem_total"]["mib"] == 40960.0 + 8192.0
    # node row for the server's gpu_host; node memory totals are not stored -> nulls
    assert b["node_mem_used"] == {"mib": None, "gib": None, "label": "—"}
    # gen-backend has no telemetry and no gpu_host -> zeroes and nulls, still listed
    g = servers["gen-backend"]
    assert g["requests"] == 0 and g["cost_usd"] is None
    assert g["gpu_util_avg_pct"] is None and g["gpu_mem_used"]["mib"] is None

    # ── gpu rows: sample_count weighted, sorted by host then index ────────
    gpu0 = gpus[("gpu-host-1", 0)]
    assert gpu0["util_avg_pct"] == 52.0               # not the naive mean 70.0
    assert gpu0["util_max_pct"] == 100.0
    assert gpu0["mem_used"]["label"] == "11.91 GiB"
    assert gpu0["mem_pct_avg"] == 30.0                # (50*2 + 25*8)/10
    assert gpu0["temp_avg_c"] == 44.0                 # (60*2 + 40*8)/10
    assert gpu0["power_avg_w"] == 130.0
    assert gpu0["samples"] == 10
    gpu1 = gpus[("gpu-host-1", 1)]
    assert gpu1["mem_used"]["label"] == "512 MiB"     # stays MiB below 1024
    assert [ (x["host"], x["gpu_index"]) for x in body["gpus"] ] == [
        ("gpu-host-1", 0), ("gpu-host-1", 1)]

    # ── node rows ─────────────────────────────────────────────────────────
    assert len(body["nodes"]) == 1
    node = body["nodes"][0]
    assert node["host"] == "gpu-host-1"
    assert node["cpu_avg_pct"] == 40.0                # (10*1 + 50*3)/4
    assert node["mem_pct_avg"] == 77.5                # (70*1 + 80*3)/4
    assert node["load_1m_avg"] == 3.25
    assert node["disk_pct_avg"] == 33.0
    assert node["samples"] == 4
    # node memory totals are not stored in the DB -> reported as nulls
    assert node["mem_used"]["mib"] is None and node["mem_total"]["mib"] is None

    # ── summary ───────────────────────────────────────────────────────────
    s = body["summary"]
    assert s["requests"] == 150 and s["errors"] == 14
    assert s["total_tokens"] == 5000
    assert s["prompt_tokens"] == 3100 and s["completion_tokens"] == 1650
    assert s["cost_usd"] == pytest.approx(6.3, abs=1e-9)   # exact SpendRecord sum
    assert s["avg_ttft_ms"] == 66.7                   # 2000/30 ttft samples
    assert s["avg_duration_ms"] == round(40000 / 150, 1)
    assert s["servers"] == 3 and s["models"] == 2
    assert s["gpu_util_avg_pct"] == round((100 * 2 + 40 * 8 + 10 * 4) / 14, 2)
    assert s["node_cpu_avg_pct"] == 40.0
    assert s["gpu_mem_total"]["mib"] == 49152.0
    assert s["node_mem_used"]["mib"] is None
    assert s["generated_at"]

    # ── generators ────────────────────────────────────────────────────────
    assert body["generators"] == [
        {"server": "gen-backend", "model": "m1"},
        {"server": "ollama-b", "model": "m2"},
        {"server": "vllm-a", "model": "m1"},
        {"server": "vllm-a", "model": "m2"},
    ]


@pytest.mark.asyncio
async def test_report_data_uses_hourly_rollups_for_long_ranges(db_session):
    """7d/30d read gpu_metrics_1h/node_metrics_1h; 1h/24h read the _1m tables."""
    from llm_gateway.models import GpuMetrics1h, NodeMetrics1h

    bucket = _now() - timedelta(hours=3)
    db_session.add(GpuMetrics1h(
        bucket_time=bucket, host="h1", gpu_index=0, util_avg=77.0, util_max=88.0,
        mem_pct_avg=11.0, mem_used_mib_avg=1024.0, mem_total_mib=2048.0,
        temp_avg=5.0, power_avg=6.0, sample_count=3,
    ))
    db_session.add(NodeMetrics1h(
        bucket_time=bucket, host="h1", cpu_avg=21.0, mem_pct_avg=31.0,
        disk_pct_avg=41.0, load_1m_avg=1.5, sample_count=3,
    ))
    await db_session.commit()

    app = _build_app(db_session)
    async with _client(app) as client:
        wide = (await client.get("/admin/reports/data", params={"range": "7d"})).json()
        narrow = (await client.get("/admin/reports/data", params={"range": "24h"})).json()

    assert wide["gpus"][0]["util_avg_pct"] == 77.0
    assert wide["nodes"][0]["cpu_avg_pct"] == 21.0
    assert wide["gpus"][0]["mem_used"]["label"] == "1.00 GiB"
    assert narrow["gpus"] == [] and narrow["nodes"] == []
    assert narrow["summary"]["gpu_util_avg_pct"] is None


@pytest.mark.asyncio
async def test_pdf_without_generator_is_table_mode_and_multi_page(db_session):
    """No generator -> table-only PDF; many rows -> several /Type /Page objects."""
    bucket = _now() - timedelta(minutes=2)
    for i in range(160):
        db_session.add(ModelTelemetryRollup(
            bucket_time=bucket, server="vllm-a", server_type="vllm", model=f"model-{i}",
            requests=10 + i, errors=1, prompt_tokens=100, completion_tokens=50,
            total_tokens=150, ttft_sum_ms=200.0, ttft_count=5, ttft_p90_ms=300.0,
            duration_sum_ms=2000.0, decode_tps_sum=50.0, decode_n=5, samples_count=1,
        ))
    await db_session.commit()

    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post("/admin/reports/pdf", json={"range": "7d",
                                                            "title": "Weekly Report!"})
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"filename", "bytes", "content_type", "generated_by", "mode"}
        assert body["mode"] == "table"
        assert body["generated_by"] is None
        assert body["content_type"] == "application/pdf"
        assert body["filename"] == "weekly-report-7d.pdf"

        pdf = base64.b64decode(body["bytes"])
        assert pdf.startswith(b"%PDF-")
        assert pdf.rstrip().endswith(b"%%EOF")
        assert b"/Type /Pages" in pdf
        # 160 model rows cannot fit on one A4 page
        assert pdf.count(b"/Type /Page /Parent") > 1
        assert b"model-159" in pdf
        assert b"/BaseFont /Helvetica" in pdf
        # xref offsets must be byte-exact, so every offset lands on "N 0 obj"
        startxref = int(pdf.rsplit(b"startxref", 1)[1].split(b"%%EOF")[0].strip())
        assert pdf[startxref:startxref + 4] == b"xref"
        table = pdf[startxref:].split(b"\n")
        assert table[0] == b"xref" and table[2].endswith(b"65535 f ")
        for index, line in enumerate(table[3:6], start=1):
            offset = int(line[:10])
            assert pdf[offset:offset + 20].startswith(f"{index} 0 obj".encode())


@pytest.mark.asyncio
async def test_pdf_table_mode_on_empty_database(db_session):
    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post("/admin/reports/pdf", json={})
        assert resp.status_code == 200
        body = resp.json()
        assert body["mode"] == "table" and body["generated_by"] is None
        assert body["filename"] == "llm-gateway-report-24h.pdf"
        pdf = base64.b64decode(body["bytes"])
        assert pdf.startswith(b"%PDF-")
        assert pdf.count(b"/Type /Page /Parent") == 1
        # a fresh install has no generators, so nothing can be picked
        resp = await client.post("/admin/reports/pdf", json={
            "generator": {"server": "x", "model": "y"}})
        assert resp.status_code == 400
        assert "none configured" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_pdf_narrative_failure_degrades_to_table_mode(db_session):
    """A configured but unreachable generator must never 500 and never hit the network."""
    await _seed(db_session)
    app = _build_app(db_session)
    async with _client(app) as client:
        with respx.mock(assert_all_called=True) as mock:
            route = mock.post("http://gen-backend:11434/v1/chat/completions").mock(
                side_effect=httpx.ConnectError("connection refused"))
            resp = await client.post("/admin/reports/pdf", json={
                "range": "24h", "title": "GPU Report",
                "generator": {"server": "gen-backend", "model": "m1"},
            })
            assert route.called
        assert resp.status_code == 200
        body = resp.json()
        assert body["mode"] == "table"
        assert body["generated_by"] is None
        assert base64.b64decode(body["bytes"]).startswith(b"%PDF-")
        assert body["filename"] == "gpu-report-24h.pdf"


@pytest.mark.asyncio
async def test_pdf_rejects_non_200_and_empty_generator_replies(db_session):
    await _seed(db_session)
    app = _build_app(db_session)
    payload = {"range": "24h", "generator": {"server": "gen-backend", "model": "m1"}}
    async with _client(app) as client:
        with respx.mock() as mock:
            mock.post("http://gen-backend:11434/v1/chat/completions").mock(
                return_value=httpx.Response(503, json={"error": "upstream down"}))
            resp = await client.post("/admin/reports/pdf", json=payload)
        assert resp.status_code == 200 and resp.json()["mode"] == "table"

        with respx.mock() as mock:
            mock.post("http://gen-backend:11434/v1/chat/completions").mock(
                return_value=httpx.Response(200, json={"choices": []}))
            resp = await client.post("/admin/reports/pdf", json=payload)
        assert resp.status_code == 200 and resp.json()["mode"] == "table"

        with respx.mock() as mock:
            mock.post("http://gen-backend:11434/v1/chat/completions").mock(
                return_value=httpx.Response(200, json={"choices": [
                    {"message": {"content": "   "}}]}))
            resp = await client.post("/admin/reports/pdf", json=payload)
        assert resp.status_code == 200 and resp.json()["mode"] == "table"


@pytest.mark.asyncio
async def test_pdf_with_working_generator_uses_llm_mode(db_session):
    """Happy path: the narrative really lands in the PDF and is attributed."""
    await _seed(db_session)
    narrative = ("Traffic stayed healthy across three servers this window.\n\n"
                 "GPU 0 on gpu-host-1 averaged 52% utilisation (peak 100%), "
                 "with 17.75 GiB of 40.00 GiB in use -- see the escape (check).")
    app = _build_app(db_session)
    async with _client(app) as client:
        with respx.mock() as mock:
            route = mock.post("http://gen-backend:11434/v1/chat/completions").mock(
                return_value=httpx.Response(200, json={"choices": [
                    {"message": {"content": narrative}}]}))
            resp = await client.post("/admin/reports/pdf", json={
                "range": "24h", "generator": {"server": "gen-backend", "model": "m1"}})
            assert route.called
        assert resp.status_code == 200
        body = resp.json()
        assert body["mode"] == "llm"
        assert body["generated_by"] == "gen-backend/m1"
        pdf = base64.b64decode(body["bytes"])
        assert pdf.startswith(b"%PDF-")
        assert b"GPU 0 on gpu-host-1 averaged 52" in pdf
        assert b"\\(" in pdf and b"\\)" in pdf          # literal-string escaping
        # the digest keeps the model honest about what actually happened
        sent = route.calls.last.request.content
        assert b"m2 on vllm-a" in sent and b"Window: 24h" in sent


@pytest.mark.asyncio
async def test_pdf_unknown_generator_is_rejected(db_session):
    await _seed(db_session)
    app = _build_app(db_session)
    async with _client(app) as client:
        resp = await client.post("/admin/reports/pdf", json={
            "range": "24h", "generator": {"server": "vllm-a", "model": "nope"}})
        assert resp.status_code == 400
        assert "vllm-a/nope" in resp.json()["detail"]
        assert "vllm-a/m1" in resp.json()["detail"]     # lists what is available

        resp = await client.post("/admin/reports/pdf", json={
            "range": "24h", "generator": {"server": "ghost", "model": "m1"}})
        assert resp.status_code == 400
