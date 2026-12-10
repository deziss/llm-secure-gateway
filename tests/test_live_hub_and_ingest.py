"""Tests for Push Ingest (observability/ingest.py) and Live Hub + Delta Stream (observability/live_hub.py)."""
from __future__ import annotations

import asyncio
import gzip
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from llm_gateway.database import get_session
from llm_gateway.observability import ingest, live_hub, store as store_mod
from llm_gateway.observability.collect import poller


# --------------------------------------------------------------------------- #
# Helpers / fixtures for Ingest
# --------------------------------------------------------------------------- #
class FakeIngestSession:
    def __init__(self, gpu_hosts=None, node_hosts=None):
        self.gpu_hosts = list(gpu_hosts or [])
        self.node_hosts = list(node_hosts or [])
        self.closed = False

    async def execute(self, stmt):
        stmt_text = str(stmt)
        rows = self.node_hosts if "node_hosts" in stmt_text else self.gpu_hosts
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    async def rollback(self):
        pass

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_ingest_and_poller(monkeypatch):
    ingest.reset_ingest_state()
    monkeypatch.setattr(poller, "_hosts", {})
    monkeypatch.setattr(poller, "_nodes", {})
    monkeypatch.setattr(poller, "_servers", {})
    monkeypatch.setattr(poller, "_targets", [])
    monkeypatch.setattr(poller, "_revision", 0)
    yield
    ingest.reset_ingest_state()


def _ingest_app(session: FakeIngestSession) -> FastAPI:
    app = FastAPI()
    app.include_router(ingest.router)

    async def _sess():
        yield session

    app.dependency_overrides[get_session] = _sess
    return app


def _make_sample(seq: int = 1, util: float = 55.0) -> dict:
    return {
        "seq": seq,
        "ts": f"2026-12-08T08:00:{seq % 60:02d}+00:00",
        "gpus": [
            {
                "index": 0,
                "uuid": "GPU-0",
                "name": "NVIDIA A100",
                "vendor": "nvidia",
                "util_pct": util,
                "mem_used_mib": 10240.0,
                "mem_total_mib": 81920.0,
                "temp_c": 62.0,
                "power_w": 210.0,
                "power_limit_w": 400.0,
                "processes": [
                    {
                        "pid": 101,
                        "name": "vllm",
                        "used_mib": 9000.0,
                        "model_hint": "qwen2.5-7b",
                        "container_id": None,
                        "engine": "vllm",
                        "model_hints": ["qwen2.5-7b"],
                    }
                ],
            }
        ],
        "engines": [
            {"kind": "vllm", "name": "vllm-8000", "models": ["qwen2.5-7b"], "pids": [101], "urls": ["http://127.0.0.1:8000"]}
        ],
        "containers": {"enabled": True, "error": None, "items": [{"id": "c1", "name": "vllm"}]},
        "port_access": {"observed_at": "2026-12-08T08:00:00+00:00", "ports": [], "totals": {}, "trusted_ips": []},
    }


def _make_push_body(host: str = "gpu-a", seq: int = 1, samples: list[dict] | None = None) -> bytes:
    payload = {
        "host": host,
        "agent_version": "2.1.0",
        "seq": seq,
        "sent_at": "2026-12-08T08:00:05+00:00",
        "samples": samples if samples is not None else [_make_sample(seq)],
    }
    return gzip.compress(json.dumps(payload).encode("utf-8"))


# --------------------------------------------------------------------------- #
# Part D: Push Ingest tests
# --------------------------------------------------------------------------- #
async def test_ingest_rejects_missing_and_invalid_tokens():
    token_hash = ingest.hash_agent_token("valid-secret")
    sess = FakeIngestSession(gpu_hosts=[SimpleNamespace(name="gpu-a", token_hash=token_hash, enabled=True, source="agent", url="http://gpu-a:9835")])
    app = _ingest_app(sess)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post("/api/v1/agents/ingest", content=_make_push_body())
        assert r1.status_code == 401
        assert r1.json() == {"detail": "Invalid agent token"}

        r2 = await client.post(
            "/api/v1/agents/ingest",
            content=_make_push_body(),
            headers={"Authorization": "Bearer wrong-token", "Content-Encoding": "gzip"},
        )
        assert r2.status_code == 401
        assert r2.json() == {"detail": "Invalid agent token"}


async def test_ingest_updates_host_attribution_metrics_and_redis(monkeypatch):
    token = "host-a-secret"
    token_hash = ingest.hash_agent_token(token)
    sess = FakeIngestSession(
        gpu_hosts=[SimpleNamespace(name="gpu-a", token_hash=token_hash, enabled=True, source="agent", url="http://gpu-a:9835")]
    )
    monkeypatch.setattr(
        poller,
        "_targets",
        [{"name": "vllm-a", "base_url": "http://gpu-a:8000", "gpu_host": "gpu-a", "models": ["qwen2.5-7b"]}],
    )
    monkeypatch.setattr(poller, "_servers", {"vllm-a": {"name": "vllm-a"}})

    recorded_hw = []
    monkeypatch.setattr(
        store_mod,
        "record_gpu_sample",
        lambda host, gpus, ts=None: recorded_hw.append((host, len(gpus), ts)),
        raising=False,
    )

    redis_writes = []

    class FakeRedis:
        async def set(self, key, val, ex=None):
            redis_writes.append((key, json.loads(val), ex))

    async def fake_get_redis():
        return FakeRedis()

    monkeypatch.setattr(poller, "_get_redis", fake_get_redis)

    app = _ingest_app(sess)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/agents/ingest",
            content=_make_push_body("gpu-a", seq=5, samples=[_make_sample(4, 30.0), _make_sample(5, 75.0)]),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Encoding": "gzip",
                "Content-Type": "application/json",
            },
        )

    assert resp.status_code == 200
    assert resp.json() == {"ack_seq": 5, "next_interval_s": 5}
    assert sess.closed is True

    host = poller._hosts["gpu-a"]
    assert host["status"] == "ok"
    assert host["mode"] == "push"
    assert host["agent_version"] == "2.1.0"
    assert host["gpus"][0]["util_pct"] == 75.0
    assert host["gpus"][0]["processes"][0]["server"] == "vllm-a"
    assert poller._revision == 1
    assert len(recorded_hw) == 2  # both samples in batch recorded
    assert len(redis_writes) == 1
    assert redis_writes[0][0] == "obs:push_host:gpu-a"
    assert redis_writes[0][1]["mode"] == "push"


async def test_ingest_idempotent_deduplication_and_hw_stats_fallback(monkeypatch):
    token = "host-a-secret"
    token_hash = ingest.hash_agent_token(token)
    sess = FakeIngestSession(gpu_hosts=[SimpleNamespace(name="gpu-a", token_hash=token_hash, enabled=True)])

    calls = []

    class FakeHwStats:
        def record_gpu_sample(self, host, gpus, ts=None):
            calls.append((host, len(gpus), ts))

    monkeypatch.setattr(store_mod, "get_hw_stats", lambda: FakeHwStats(), raising=False)

    async def no_redis():
        return None

    monkeypatch.setattr(poller, "_get_redis", no_redis)

    app = _ingest_app(sess)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        hdrs = {"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"}
        r1 = await client.post("/api/v1/agents/ingest", content=_make_push_body("gpu-a", seq=10), headers=hdrs)
        assert r1.status_code == 200
        assert r1.json() == {"ack_seq": 10, "next_interval_s": 5}

        # Duplicate seq=10 and stale seq=9 must be deduplicated without double-recording
        r2 = await client.post("/api/v1/agents/ingest", content=_make_push_body("gpu-a", seq=10), headers=hdrs)
        r3 = await client.post("/api/v1/agents/ingest", content=_make_push_body("gpu-a", seq=9), headers=hdrs)

    assert r2.status_code == 200
    assert r2.json() == {"ack_seq": 10, "next_interval_s": 5, "deduplicated": True}
    assert r3.status_code == 200
    assert r3.json() == {"ack_seq": 10, "next_interval_s": 5, "deduplicated": True}
    assert len(calls) == 1
    assert poller._revision == 1


async def test_ingest_rejects_host_mismatch_disabled_and_rate_limit(monkeypatch):
    token = "host-a-secret"
    token_hash = ingest.hash_agent_token(token)
    sess = FakeIngestSession(gpu_hosts=[SimpleNamespace(name="gpu-a", token_hash=token_hash, enabled=True)])

    async def no_redis():
        return None

    monkeypatch.setattr(poller, "_get_redis", no_redis)
    app = _ingest_app(sess)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        hdrs = {"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"}
        r_mismatch = await client.post("/api/v1/agents/ingest", content=_make_push_body("gpu-other", seq=1), headers=hdrs)
        assert r_mismatch.status_code == 403

    # Disabled host
    sess_disabled = FakeIngestSession(gpu_hosts=[SimpleNamespace(name="gpu-a", token_hash=token_hash, enabled=False)])
    app_disabled = _ingest_app(sess_disabled)
    async with AsyncClient(transport=ASGITransport(app=app_disabled), base_url="http://test") as client:
        r_dis = await client.post(
            "/api/v1/agents/ingest",
            content=_make_push_body("gpu-a", seq=1),
            headers={"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"},
        )
        assert r_dis.status_code == 403

    # Rate limit > 60/min
    now = [100.0]
    monkeypatch.setattr(ingest, "_rate_limiter", ingest.TokenRateLimiter(rate_per_min=3, clock=lambda: now[0]))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        hdrs = {"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"}
        for seq in (1, 2, 3):
            ok = await client.post("/api/v1/agents/ingest", content=_make_push_body("gpu-a", seq=seq), headers=hdrs)
            assert ok.status_code == 200
        limited = await client.post("/api/v1/agents/ingest", content=_make_push_body("gpu-a", seq=4), headers=hdrs)
        assert limited.status_code == 429


async def test_ingest_size_limits_gzip_bomb_and_validation(monkeypatch):
    token = "host-a-secret"
    token_hash = ingest.hash_agent_token(token)
    sess = FakeIngestSession(gpu_hosts=[SimpleNamespace(name="gpu-a", token_hash=token_hash, enabled=True)])

    async def no_redis():
        return None

    monkeypatch.setattr(poller, "_get_redis", no_redis)
    app = _ingest_app(sess)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        hdrs = {"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"}

        # Raw > 256 KB
        oversized_raw = b"x" * (ingest.MAX_COMPRESSED_BYTES + 1)
        r_raw = await client.post("/api/v1/agents/ingest", content=oversized_raw, headers=hdrs)
        assert r_raw.status_code == 413

        # Gzip bomb: small compressed (< 10 KB), > 1 MB decompressed
        bomb = gzip.compress(b"A" * (ingest.MAX_DECOMPRESSED_BYTES + 1024))
        assert len(bomb) < ingest.MAX_COMPRESSED_BYTES
        r_bomb = await client.post("/api/v1/agents/ingest", content=bomb, headers=hdrs)
        assert r_bomb.status_code == 413

        # Corrupt gzip -> 400
        r_bad_gz = await client.post("/api/v1/agents/ingest", content=b"not-gzip", headers=hdrs)
        assert r_bad_gz.status_code == 400

        # > 30 samples -> 422
        too_many = _make_push_body("gpu-a", seq=31, samples=[_make_sample(i) for i in range(1, 32)])
        r_31 = await client.post("/api/v1/agents/ingest", content=too_many, headers=hdrs)
        assert r_31.status_code == 422

        # Malformed JSON -> 422
        r_bad_json = await client.post("/api/v1/agents/ingest", content=gzip.compress(b"{bad"), headers=hdrs)
        assert r_bad_json.status_code == 422


async def test_ingest_supports_node_host_lookup(monkeypatch):
    token = "node-secret"
    token_hash = ingest.hash_agent_token(token)
    sess = FakeIngestSession(
        gpu_hosts=[],
        node_hosts=[SimpleNamespace(name="node-1", token_hash=token_hash, enabled=True, source="linux_agent", url="http://node-1:9100")],
    )

    async def no_redis():
        return None

    monkeypatch.setattr(poller, "_get_redis", no_redis)
    app = _ingest_app(sess)

    body = gzip.compress(json.dumps({
        "host": "node-1",
        "agent_version": "2.1.0",
        "seq": 1,
        "sent_at": "2026-12-08T08:00:00+00:00",
        "samples": [{"seq": 1, "ts": "2026-12-08T08:00:00+00:00", "cpu_pct": 12.5}],
    }).encode())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(
            "/api/v1/agents/ingest",
            content=body,
            headers={"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"},
        )
    assert r.status_code == 200
    assert poller._nodes["node-1"]["mode"] == "push"
    assert poller._nodes["node-1"]["cpu_pct"] == 12.5


# --------------------------------------------------------------------------- #
# Part B: Live Hub & Delta Streams tests
# --------------------------------------------------------------------------- #
def _sample_full_snapshot(rev: int, *, gpu_util: float = 40.0, extra_model: bool = False) -> dict:
    models = [
        {"server": "vllm-a", "model": "qwen2.5-7b", "rps_60s": 1.5, "group": "qwen2.5-7b"},
    ]
    if extra_model:
        models.append({"server": "vllm-b", "model": "llama-3-8b", "rps_60s": 2.0, "group": "llama-3-8b"})
    return {
        "instance": "gw-1",
        "replicas": ["gw-1"],
        "scope": "replica",
        "generated_at": f"2026-12-08T08:00:{rev % 60:02d}+00:00",
        "models": models,
        "groups": [{"group": "qwen2.5-7b", "instances": [], "totals": {"rps_60s": 1.5}}],
        "servers": [{"name": "vllm-a", "status": "ok", "running": 1}],
        "gpus": [{"name": "gpu-a", "status": "ok", "gpus": [{"index": 0, "util_pct": gpu_util}]}],
        "nodes": [{"name": "node-1", "status": "ok", "cpu_pct": 22.0}],
        "sinks": [{"name": "prometheus", "status": "ok"}],
        "process": {"pid": 123, "rss_bytes": 1024 + rev},
        "deployments": {
            "engines": [
                {
                    "server": "vllm-a",
                    "kind": "vllm",
                    "status": "ok",
                    "model_stats": {"huge": [1, 2, 3]},  # must be stripped by LiveHub!
                }
            ],
            "containers": [{"host": "gpu-a", "id": "c1", "name": "vllm", "state": "running"}],
            "docker_errors": [],
            "clusters": [{"name": "prod-k8s", "status": "ok"}],
        },
    }


def test_parse_topics_validation():
    assert live_hub.parse_topics(None) == live_hub.VALID_TOPICS
    assert live_hub.parse_topics([]) == live_hub.VALID_TOPICS
    assert live_hub.parse_topics("") == live_hub.VALID_TOPICS
    assert live_hub.parse_topics("gpus, models") == ("models", "gpus")
    with pytest.raises(ValueError, match="Unknown topic"):
        live_hub.parse_topics("gpus,bogus")


async def test_live_hub_coalesces_100_concurrent_clients_and_filters_topics():
    build_calls = 0

    async def builder(overrides):
        nonlocal build_calls
        build_calls += 1
        await asyncio.sleep(0.02)
        return _sample_full_snapshot(1)

    hub = live_hub.LiveHub(payload_builder=builder, cache_ttl_s=10.0)

    results = await asyncio.gather(
        *[
            hub.get_payload(rev=1, overrides={"q": ["*"]}, topics=("gpus", "nodes") if i % 2 == 0 else None)
            for i in range(100)
        ]
    )

    assert build_calls == 1
    assert len(results) == 100

    filtered = results[0]
    assert set(filtered.keys()) == {"instance", "replicas", "scope", "generated_at", "rev", "gpus", "nodes"}
    assert filtered["rev"] == 1

    full = results[1]
    assert set(full.keys()) == set(live_hub.METADATA_KEYS) | set(live_hub.VALID_TOPICS)
    # model_stats blob stripped from deployments.engines
    assert "model_stats" not in full["deployments"]["engines"][0]
    assert full["deployments"]["engines"][0]["server"] == "vllm-a"


def test_compute_patch_deterministic_ids_and_removals():
    prev = _sample_full_snapshot(1, gpu_util=40.0, extra_model=True)
    curr = _sample_full_snapshot(2, gpu_util=85.0, extra_model=False)
    curr["nodes"] = [{"name": "node-1", "status": "ok", "cpu_pct": 22.0}, {"name": "node-2", "status": "ok", "cpu_pct": 10.0}]
    curr["deployments"]["containers"] = [{"host": "gpu-a", "id": "c2", "name": "sglang", "state": "running"}]

    patch = live_hub.compute_patch(prev, curr)
    assert patch["models"] == {"upsert": [], "remove": ["vllm-b|llama-3-8b"]}
    assert patch["gpus"]["upsert"][0]["name"] == "gpu-a"
    assert patch["gpus"]["remove"] == []
    assert patch["nodes"]["upsert"][0]["name"] == "node-2"
    assert patch["deployments"]["containers"] == {
        "upsert": [{"host": "gpu-a", "id": "c2", "name": "sglang", "state": "running"}],
        "remove": ["gpu-a|c1"],
    }
    assert "servers" not in patch  # unchanged
    assert "sinks" not in patch    # unchanged
    assert patch["process"] == curr["process"]

    # Topic-scoped compute_patch ignores changes in unsubscribed topics
    scoped = live_hub.compute_patch(prev, curr, topics=("servers", "sinks"))
    assert scoped == {}


class FakeStreamRequest:
    def __init__(self, disconnect_after: int = 100, headers: dict | None = None):
        self.headers = headers or {}
        self.checks = 0
        self.disconnect_after = disconnect_after

    async def is_disconnected(self) -> bool:
        self.checks += 1
        return self.checks > self.disconnect_after


def _parse_sse_frame(raw: str) -> dict:
    frame: dict = {}
    for line in raw.strip().splitlines():
        if line.startswith(":"):
            frame["comment"] = line[1:].strip()
        elif ":" in line:
            k, v = line.split(":", 1)
            frame[k.strip()] = v.strip()
    return frame


async def test_stream_events_retry_snapshot_patch_heartbeat_and_periodic_snapshot():
    rev_box = [1]
    now_box = [0.0]

    async def builder(overrides):
        r = rev_box[0]
        return _sample_full_snapshot(r, gpu_util=20.0 + r * 10.0)

    hub = live_hub.LiveHub(
        payload_builder=builder,
        rev_fn=lambda: rev_box[0],
        overrides_fn=lambda: None,
        cache_ttl_s=0.1,
        poll_interval_s=0.01,
        full_snapshot_interval_s=30.0,
        heartbeat_interval_s=15.0,
        clock=lambda: now_box[0],
    )

    req = FakeStreamRequest(disconnect_after=50)
    gen = hub.stream_events(req, overrides={}, topics=("gpus",))

    # 1. retry: 2000 at start
    f0 = await anext(gen)
    assert f0.startswith("retry: 2000\n")

    # 2. initial snapshot
    f1 = _parse_sse_frame(await anext(gen))
    assert f1["event"] == "snapshot"
    assert f1["id"] == hub.event_id(1)
    snap_data = json.loads(f1["data"])
    assert "gpus" in snap_data and "models" not in snap_data

    # 3. rev advances -> emits patch
    rev_box[0] = 2
    now_box[0] = 1.0
    f2 = _parse_sse_frame(await anext(gen))
    assert f2["event"] == "patch"
    assert f2["id"] == hub.event_id(2)
    patch_data = json.loads(f2["data"])
    assert patch_data["rev"] == 2
    assert patch_data["patches"]["gpus"]["upsert"][0]["gpus"][0]["util_pct"] == 40.0

    # 4. idle for 15s -> emits : ping heartbeat
    now_box[0] = 17.0
    f3 = _parse_sse_frame(await anext(gen))
    assert f3.get("comment") == "ping"

    # 5. 30s elapsed -> emits periodic full snapshot
    now_box[0] = 31.0
    f4 = _parse_sse_frame(await anext(gen))
    assert f4["event"] == "snapshot"
    assert f4["id"] == hub.event_id(2)

    await gen.aclose()


async def test_stream_events_last_event_id_recovery_and_eviction_gap():
    rev_box = [1]

    async def builder(overrides):
        r = rev_box[0]
        return _sample_full_snapshot(r, gpu_util=float(r))

    hub = live_hub.LiveHub(
        payload_builder=builder,
        rev_fn=lambda: rev_box[0],
        overrides_fn=lambda: None,
        history_size=32,
        poll_interval_s=0.01,
    )

    # Populate revisions 1..5 in the history ring
    for r in range(1, 6):
        rev_box[0] = r
        await hub.get_payload(r, {})

    # Reconnect with Last-Event-ID=3 (still in history ring) -> receives patch, not full snapshot
    req_recent = FakeStreamRequest(disconnect_after=1, headers={"last-event-id": hub.event_id(3)})
    frames_recent = [f async for f in hub.stream_events(req_recent, overrides={}, topics=("gpus",))]
    assert frames_recent[0].startswith("retry: 2000\n")
    parsed_recent = _parse_sse_frame(frames_recent[1])
    assert parsed_recent["event"] == "patch"
    assert parsed_recent["id"] == hub.event_id(5)
    assert json.loads(parsed_recent["data"])["patches"]["gpus"]["upsert"][0]["gpus"][0]["util_pct"] == 5.0

    # Push 35 more revisions so rev=3 is evicted from the 32-item history ring
    for r in range(6, 41):
        rev_box[0] = r
        await hub.get_payload(r, {})
    assert hub.get_history_snapshot(3) is None
    assert hub.get_history_snapshot(9) is not None
    assert len(hub._history) == 32

    # Reconnect with evicted Last-Event-ID=3 -> falls back to full snapshot!
    req_gap = FakeStreamRequest(disconnect_after=1, headers={"last-event-id": hub.event_id(3)})
    frames_gap = [f async for f in hub.stream_events(req_gap, overrides={}, topics=("gpus",))]
    parsed_gap = _parse_sse_frame(frames_gap[1])
    assert parsed_gap["event"] == "snapshot"
    assert parsed_gap["id"] == hub.event_id(40)


def test_get_live_hub_singleton():
    h1 = live_hub.get_live_hub()
    h2 = live_hub.get_live_hub()
    assert h1 is h2
    assert isinstance(h1, live_hub.LiveHub)


async def test_stream_events_serves_cached_snapshot_immediately():
    build_calls = 0

    async def builder(overrides):
        nonlocal build_calls
        build_calls += 1
        return _sample_full_snapshot(build_calls, gpu_util=55.0)

    hub = live_hub.LiveHub(
        payload_builder=builder,
        rev_fn=lambda: 2,
        overrides_fn=lambda: None,
        cache_ttl_s=0.1,
        poll_interval_s=0.01,
    )

    # Warm cache at rev=1
    await hub.get_payload(1, {})
    assert build_calls == 1

    # Fresh SSE stream (no Last-Event-ID) should emit the cached snapshot
    # immediately without blocking on a second builder call before frame 1.
    req = FakeStreamRequest(disconnect_after=0)
    gen = hub.stream_events(req, overrides={}, topics=("gpus",))
    f0 = await anext(gen)
    assert f0.startswith("retry: 2000\n")
    assert ": connected\n" in f0
    f1 = _parse_sse_frame(await anext(gen))
    assert f1["event"] == "snapshot"
    assert f1["id"] == hub.event_id(1)
    assert build_calls == 1
    await gen.aclose()


@pytest.mark.asyncio
async def test_last_event_id_from_another_process_gets_snapshot():
    """A rev minted by another replica/process must never be patched against our history."""
    hub = live_hub.LiveHub(payload_builder=lambda *_a, **_k: {"gpus": []}, rev_fn=lambda: 3)
    other = live_hub.LiveHub(payload_builder=lambda *_a, **_k: {"gpus": []}, rev_fn=lambda: 3)
    assert hub._parse_last_event_id(None, hub.event_id(3)) == 3
    assert hub._parse_last_event_id(None, other.event_id(3)) is None
    assert hub._parse_last_event_id(None, "3") is None
