"""Backend push ingest endpoint for llm-gpu-agent 2.1.0+.

Receives gzip-compressed telemetry batches on ``POST /api/v1/agents/ingest``,
authenticates per-host SHA-256 token hashes with constant-time comparison,
enforces per-token rate limits and strict compressed/decompressed size caps
(gzip-bomb protection), deduplicates by ``(host, seq)``, updates the live
poller state, records 1m GPU metrics, and optionally publishes host snapshots
to Redis for multi-replica visibility.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import zlib
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..database import get_session
from ..licensing.entitlements import gpu_host_limit
from ..licensing.gate import obs_mode
from ..models import GpuHost, NodeHost
from . import store as store_mod
from .collect import gpu as gpu_mod
from .collect import poller

logger = logging.getLogger(__name__)

router = APIRouter(tags=["observability-ingest"])

MAX_COMPRESSED_BYTES = 256 * 1024        # 256 KB raw body limit
MAX_DECOMPRESSED_BYTES = 1024 * 1024     # 1 MB post-gunzip limit (gzip bomb protection)
MAX_SAMPLES_PER_BATCH = 30
RATE_LIMIT_PER_MIN = 60
MAX_TRACKED_HOSTS = 4096
PUSH_HOST_KEY_PREFIX = poller.PUSH_HOST_KEY_PREFIX
PUSH_NODE_KEY_PREFIX = poller.PUSH_NODE_KEY_PREFIX
PUSH_HOST_TTL_S = poller.PUSH_HOST_TTL_S


def _recommended_interval() -> int:
    try:
        return max(1, int(os.getenv("OBS_PUSH_INTERVAL_S", "5")))
    except ValueError:
        return 5


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Rate limiting + idempotency state
# --------------------------------------------------------------------------- #
class TokenRateLimiter:
    """In-memory per-token token-bucket limiter capped to ``max_keys`` entries."""

    def __init__(
        self,
        rate_per_min: int = RATE_LIMIT_PER_MIN,
        max_keys: int = 8192,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.capacity = max(1.0, float(rate_per_min))
        self.refill_per_sec = self.capacity / 60.0
        self.max_keys = max(1, int(max_keys))
        self.clock = clock
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def allow(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                tokens = self.capacity
            else:
                prev_tokens, last_ts = entry
                elapsed = max(0.0, now - last_ts)
                tokens = min(self.capacity, prev_tokens + elapsed * self.refill_per_sec)
            if tokens < 1.0:
                self._buckets[key] = (tokens, now)
                self._buckets.move_to_end(key)
                return False
            self._buckets[key] = (tokens - 1.0, now)
            self._buckets.move_to_end(key)
            while len(self._buckets) > self.max_keys:
                self._buckets.popitem(last=False)
            return True

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


_rate_limiter = TokenRateLimiter()
_ack_lock = threading.Lock()
_last_ack_seq: OrderedDict[str, int] = OrderedDict()


def reset_ingest_state() -> None:
    """Reset in-memory rate-limiter and idempotency state (primarily for tests)."""
    _rate_limiter.reset()
    with _ack_lock:
        _last_ack_seq.clear()


# Claim a seq cluster-wide: returns the stored seq when it is already covered,
# else stores the new one and returns nil.
_CLAIM_LUA = """
local cur = redis.call('GET', KEYS[1])
if cur and tonumber(ARGV[1]) <= tonumber(cur) then return cur end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
return false
"""
_RELEASE_LUA = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"
_ACK_KEY_PREFIX = "gw:obs:ingest:seq:"
# Seqs are wall-clock milliseconds. A short TTL covers retries, yet lets a host
# whose clock was set back recover instead of being ignored until it catches up.
_ACK_TTL_S = 3600


def _remember_seq(ack_key: str, seq: int) -> None:
    """Store ``seq`` locally, evicting the oldest hosts. Caller holds ``_ack_lock``."""
    _last_ack_seq[ack_key] = seq
    _last_ack_seq.move_to_end(ack_key)
    while len(_last_ack_seq) > MAX_TRACKED_HOSTS:
        _last_ack_seq.popitem(last=False)


async def _ack_redis(script: str, ack_key: str, *args: Any) -> Any:
    """Run an ack script, or return None when Redis is absent or failing."""
    try:
        client = await poller._get_redis()
        if client is None:
            return None
        return await asyncio.wait_for(
            client.eval(script, 1, f"{_ACK_KEY_PREFIX}{ack_key}", *args), timeout=1.0
        )
    except Exception:
        logger.debug("ingest: shared seq check unavailable, using local state", exc_info=True)
        return None


async def _claim_seq(ack_key: str, seq: int) -> Optional[int]:
    """Claim a batch before processing it. Returns the acknowledged seq for a duplicate.

    The claim is taken up front, so two concurrent deliveries of one batch cannot
    both be processed. Redis extends this across replicas and restarts; without it
    the check is per process.
    """
    with _ack_lock:
        prev = _last_ack_seq.get(ack_key)
        if prev is not None and seq <= prev:
            _last_ack_seq.move_to_end(ack_key)
            return prev
        _remember_seq(ack_key, seq)
    held = await _ack_redis(_CLAIM_LUA, ack_key, seq, _ACK_TTL_S)
    if held is None:
        return None
    with _ack_lock:
        _remember_seq(ack_key, max(int(held), _last_ack_seq.get(ack_key, 0)))
    return int(held)


async def _release_seq(ack_key: str, seq: int) -> None:
    """Undo a claim whose batch failed, so the agent's retry is processed."""
    with _ack_lock:
        if _last_ack_seq.get(ack_key) == seq:
            del _last_ack_seq[ack_key]
    await _ack_redis(_RELEASE_LUA, ack_key, seq)


# --------------------------------------------------------------------------- #
# Payload schemas
# --------------------------------------------------------------------------- #
class IngestSample(BaseModel):
    """One agent snapshot sample inside a push batch."""

    model_config = ConfigDict(extra="allow")

    seq: Optional[int] = Field(default=None, ge=0)
    ts: Optional[str] = None
    gpus: list[dict[str, Any]] = Field(default_factory=list)
    engines: list[dict[str, Any]] = Field(default_factory=list)
    engines_error: Optional[str] = None
    containers: Optional[dict[str, Any]] = None
    port_access: Optional[dict[str, Any]] = None


class IngestPayload(BaseModel):
    """Batch envelope pushed by ``llm-gpu-agent`` 2.1.0+."""

    model_config = ConfigDict(extra="allow")

    host: str = Field(min_length=1, max_length=128)
    agent_version: str = Field(min_length=1, max_length=32)
    seq: int = Field(ge=0)
    sent_at: str = Field(min_length=1, max_length=64)
    samples: list[IngestSample] = Field(min_length=1, max_length=MAX_SAMPLES_PER_BATCH)

    @field_validator("host", "agent_version", "sent_at")
    @classmethod
    def _strip_non_empty(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("field must not be blank")
        return s


# --------------------------------------------------------------------------- #
# Auth + DB lookup helpers
# --------------------------------------------------------------------------- #
def _extract_bearer_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization") or ""
    if not auth.lower().startswith("bearer "):
        return None
    token = auth[7:].strip()
    return token or None


def hash_agent_token(token: str) -> str:
    """Return the hex SHA-256 digest used to store and match agent push tokens."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def _lookup_host_by_token_hash(
    session: AsyncSession,
    token_hash: str,
) -> Optional[dict[str, Any]]:
    """Find a registered GpuHost or NodeHost matching ``token_hash`` in constant time.

    Compatible both before and after ``token_hash`` / ``mode`` columns are added
    to ``models.py`` by inspecting column availability and falling back to
    ``getattr(row, "token_hash", None)``.
    """
    for kind, model_cls in (("gpu", GpuHost), ("node", NodeHost)):
        has_col = hasattr(model_cls, "token_hash")
        stmt = select(model_cls)
        if has_col:
            stmt = stmt.where(getattr(model_cls, "token_hash") == token_hash)
        try:
            rows = (await session.execute(stmt)).scalars().all()
        except Exception:
            try:
                await session.rollback()
            except Exception:
                pass
            continue

        for row in rows:
            row_hash = getattr(row, "token_hash", None)
            if not row_hash:
                continue
            if hmac.compare_digest(str(row_hash), token_hash):
                return {
                    "kind": kind,
                    "name": row.name,
                    "token_hash": str(row_hash),
                    "enabled": bool(getattr(row, "enabled", True)),
                    "source": getattr(row, "source", "agent"),
                    "url": getattr(row, "url", ""),
                    "mode": getattr(row, "mode", "push"),
                }
    return None


# --------------------------------------------------------------------------- #
# Bounded body reader + gzip-bomb guard
# --------------------------------------------------------------------------- #
async def _read_bounded_body(request: Request, max_bytes: int = MAX_COMPRESSED_BYTES) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
        if declared > max_bytes:
            raise HTTPException(status_code=413, detail="Payload exceeds 256 KB limit")

    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise HTTPException(status_code=413, detail="Payload exceeds 256 KB limit")
    return bytes(buf)


def _decompress_if_gzip(raw: bytes, content_encoding: str) -> bytes:
    is_gzip = "gzip" in (content_encoding or "").lower()
    if not is_gzip:
        return raw

    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decompressor.decompress(raw, MAX_DECOMPRESSED_BYTES + 1)
        if len(out) > MAX_DECOMPRESSED_BYTES or decompressor.unconsumed_tail:
            raise HTTPException(status_code=413, detail="Decompressed payload exceeds 1 MB limit")
        tail = decompressor.flush(MAX_DECOMPRESSED_BYTES + 1 - len(out))
        if len(out) + len(tail) > MAX_DECOMPRESSED_BYTES:
            raise HTTPException(status_code=413, detail="Decompressed payload exceeds 1 MB limit")
        if not decompressor.eof:
            raise HTTPException(status_code=400, detail="Truncated gzip payload")
        return out + tail
    except zlib.error as exc:
        raise HTTPException(status_code=400, detail="Invalid gzip payload") from exc


# --------------------------------------------------------------------------- #
# Live state, Redis, and 1m metrics integration
# --------------------------------------------------------------------------- #
def _parse_sample_ts(raw_ts: Any) -> Optional[datetime | float]:
    """Convert sample ISO timestamp or epoch number into a value accepted by store.py."""
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        return float(raw_ts)
    if isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except ValueError:
            return None
    return None


def _record_hw_samples(host_name: str, samples_with_gpus: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> None:
    """Safely record pushed GPU samples into the 1m GPU metrics aggregator if available."""
    record_fn = getattr(store_mod, "record_gpu_sample", None)
    hw_stats = None
    if not callable(record_fn):
        get_hw = getattr(store_mod, "get_hw_stats", None) or getattr(store_mod, "get_hardware_stats", None)
        if callable(get_hw):
            try:
                hw_stats = get_hw()
            except Exception:
                logger.debug("get_hardware_stats unavailable", exc_info=True)
                return
            record_fn = getattr(hw_stats, "record_gpu_sample", None) or getattr(hw_stats, "record", None)

    if not callable(record_fn):
        return

    for sample, parsed_gpus in samples_with_gpus:
        ts_val = _parse_sample_ts(sample.get("ts"))
        try:
            record_fn(host_name, parsed_gpus, now=ts_val)
        except TypeError:
            try:
                record_fn(host_name, parsed_gpus, ts=sample.get("ts"))
            except TypeError:
                try:
                    record_fn(host_name, parsed_gpus)
                except Exception:
                    logger.debug("record_gpu_sample call failed", exc_info=True)
            except Exception:
                logger.debug("record_gpu_sample call failed", exc_info=True)
        except Exception:
            logger.debug("record_gpu_sample call failed", exc_info=True)


def _record_node_sample(host_name: str, sample: dict[str, Any]) -> None:
    """Safely record a pushed node sample into HardwareStats if available."""
    get_hw = getattr(store_mod, "get_hardware_stats", None) or getattr(store_mod, "get_hw_stats", None)
    if not callable(get_hw):
        return
    try:
        hw_stats = get_hw()
        fn = getattr(hw_stats, "record_node_sample", None)
        if callable(fn):
            fn(host_name, sample, now=_parse_sample_ts(sample.get("ts")))
    except Exception:
        logger.debug("record_node_sample call failed", exc_info=True)


async def _publish_push_host(host_name: str, host_state: dict[str, Any], *, kind: str = "host") -> None:
    """Publish pushed host snapshot to Redis so other gateway replicas observe it."""
    try:
        client = await poller._get_redis()
    except Exception:
        return
    if client is None:
        return
    try:
        await asyncio.wait_for(
            client.set(
                f"{PUSH_NODE_KEY_PREFIX if kind == 'node' else PUSH_HOST_KEY_PREFIX}{host_name}",
                json.dumps(host_state, default=str),
                ex=PUSH_HOST_TTL_S,
            ),
            timeout=2.0,
        )
    except Exception:
        logger.debug("failed publishing push host %s to Redis", host_name, exc_info=True)


async def _over_gpu_quota(session: AsyncSession, name: str) -> bool:
    """True when ``name`` sits beyond the plan's GPU host quota (oldest hosts keep working).

    Mirrors the poller's pull-side rule (``poller.allowed_gpu_hosts``) so a push host over
    the limit is refused here and shows ``plan_limit`` on the boards. Unlimited plans skip
    the query entirely.
    """
    limit = gpu_host_limit()
    if limit is None:
        return False
    rows = (await session.execute(select(GpuHost.name, GpuHost.created_at))).all()
    allowed = poller.allowed_gpu_hosts([{"name": n, "created_at": c} for n, c in rows], limit)
    return name not in allowed


async def _apply_batch(host_record: dict[str, Any], payload: IngestPayload) -> None:
    """Update live state, metrics and the shared host snapshot from one batch."""
    host_name = host_record["name"]
    samples_dicts = [s.model_dump() for s in payload.samples]
    samples_with_gpus = [
        (sample, gpu_mod.parse_agent(sample, host_name))
        for sample in samples_dicts
    ]
    latest_sample, latest_gpus = samples_with_gpus[-1]
    fetched_at = _iso_now()

    if host_record["kind"] == "node":
        # Sample fields first: the gateway-owned identity/status keys below must
        # win, so a pushed sample cannot rename itself or fake its status.
        node_state = {
            **{k: v for k, v in latest_sample.items() if k not in ("seq", "ts")},
            "name": host_name,
            "source": host_record.get("source") or "linux_agent",
            "url": host_record.get("url") or "",
            "enabled": True,
            "status": "ok",
            "error": None,
            "mode": "push",
            "agent_version": payload.agent_version,
            "fetched_at": fetched_at,
        }
        poller._nodes[host_name] = node_state
        poller._revision += 1
        _record_node_sample(host_name, latest_sample)
        await _publish_push_host(host_name, node_state, kind="node")
    else:
        host_state = {
            "name": host_name,
            "source": host_record.get("source") or "agent",
            "url": host_record.get("url") or "",
            "enabled": True,
            "status": "ok",
            "error": None,
            "mode": "push",
            "agent_version": payload.agent_version,
            "fetched_at": fetched_at,
            "gpus": latest_gpus,
            "engines": latest_sample.get("engines") or [],
            "engines_error": latest_sample.get("engines_error"),
            "port_access": latest_sample.get("port_access"),
            "containers": latest_sample.get("containers"),
            "inference": gpu_mod.parse_inference(latest_sample),
        }
        poller._hosts[host_name] = host_state
        if poller._targets:
            gpu_mod.attribute_processes(poller._targets, list(poller._hosts.values()))
            if poller._servers:
                gpu_mod.publish_deploy_flags(poller._targets, list(poller._servers.values()))
                gpu_mod.apply_agent_kv(list(poller._servers.values()), list(poller._hosts.values()))
        poller._revision += 1
        _record_hw_samples(host_name, samples_with_gpus)
        try:
            from ..services import port_access_service

            port_access_service.record_background_snapshot(
                list(poller._hosts.values()),
                list(poller._servers.values()),
            )
        except Exception:
            logger.debug("ingest: port_access background trace recording skipped", exc_info=True)
        await _publish_push_host(host_name, host_state)


# --------------------------------------------------------------------------- #
# Route
# --------------------------------------------------------------------------- #
@router.post("/api/v1/agents/ingest")
async def ingest_agent_push(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Ingest a gzip-compressed telemetry batch pushed by an agent."""
    token = _extract_bearer_token(request)
    if not token:
        await session.close()
        raise HTTPException(status_code=401, detail="Invalid agent token")

    token_hash = hash_agent_token(token)
    over_quota = False
    try:
        host_record = await _lookup_host_by_token_hash(session, token_hash)
        if host_record is not None and host_record["kind"] == "gpu":
            over_quota = await _over_gpu_quota(session, host_record["name"])
    finally:
        await session.close()

    if host_record is None:
        raise HTTPException(status_code=401, detail="Invalid agent token")
    if not host_record.get("enabled", True):
        raise HTTPException(status_code=403, detail="Host is disabled")
    if host_record["kind"] == "node" and obs_mode() != "full":
        # Community's live boards cover model servers and GPU hosts; node telemetry is Pro.
        raise HTTPException(
            status_code=403,
            detail="Node monitoring requires a Licencia license upgrade on this gateway",
        )
    if over_quota:
        raise HTTPException(
            status_code=403,
            detail="GPU host limit for this plan reached; this host is not monitored",
        )

    if not _rate_limiter.allow(token_hash):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded",
            headers={"Retry-After": "1"},
        )

    raw_body = await _read_bounded_body(request, MAX_COMPRESSED_BYTES)
    body_bytes = _decompress_if_gzip(raw_body, request.headers.get("content-encoding") or "")

    try:
        decoded = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="Malformed JSON payload") from exc

    try:
        payload = IngestPayload.model_validate(decoded)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    host_name = host_record["name"]
    if payload.host != host_name:
        raise HTTPException(status_code=403, detail="Token does not match payload host")

    recommended_interval = _recommended_interval()
    # Keyed by kind too: a GPU host and a node host may share a name.
    ack_key = f"{host_record['kind']}:{host_name}"
    acked = await _claim_seq(ack_key, payload.seq)
    if acked is not None:
        return {
            "ack_seq": acked,
            "next_interval_s": recommended_interval,
            "deduplicated": True,
        }

    try:
        await _apply_batch(host_record, payload)
    except BaseException:
        await _release_seq(ack_key, payload.seq)
        raise

    return {
        "ack_seq": payload.seq,
        "next_interval_s": recommended_interval,
    }
