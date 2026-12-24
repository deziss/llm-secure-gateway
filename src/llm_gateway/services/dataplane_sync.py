"""Phase 3 Control-Plane Redis snapshot publisher & usage stream consumer.

Publishes sanitized snapshots of API keys, model server routes, and gateway
policies to Redis for the optional standalone Rust data-plane proxy, emits
invalidations on ``gw:dp:invalidate``, and consumes billing events from the
``gw:dp:usage`` Redis stream.

Security invariant: raw API keys, upstream ``api_key`` secrets,
``provider_secrets``, and password hashes are NEVER written to Redis.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import config
from ..models import APIKey, ModelServer
from .config_service import config_service
from . import spend_service

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

KEY_META = "gw:dp:meta"
KEY_KEYS = "gw:dp:keys"
KEY_ROUTES = "gw:dp:routes"
KEY_POLICIES = "gw:dp:policies"
KEY_VERSION = "gw:dp:version"
CHANNEL_INVALIDATE = "gw:dp:invalidate"
STREAM_USAGE = "gw:dp:usage"
DEFAULT_USAGE_GROUP = "gw-billing"
DEFAULT_USAGE_CONSUMER = "gw-1"

RUST_ELIGIBLE_BACKENDS = ("vllm", "ollama", "llamacpp", "sglang", "openai_compat")

PASSTHROUGH_PREFIXES = [
    "/admin",
    "/auth",
    "/mcp",
    "/oauth",
    "/.well-known",
    "/api/",
    "/static",
    "/health",
    "/metrics",
    "/docs",
    "/openapi.json",
    "/favicon.ico",
]

_redis_client: Any = None
_redis_url_used: str = ""
_local_version: int = 0

_state: dict[str, Any] = {
    "last_version": 0,
    "last_published_at": None,
    "last_error": None,
    "key_count": 0,
    "route_count": 0,
    "rust_eligible_routes": 0,
    "usage_events_consumed": 0,
}


def _utc_iso_z(dt: Optional[datetime] = None) -> str:
    """Format a datetime (naive UTC or tz-aware) as ISO-8601 ending with 'Z'."""
    value = dt if dt is not None else datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _sync_interval_s() -> float:
    raw = os.getenv("DATAPLANE_SYNC_INTERVAL_S", "30").strip()
    try:
        return max(1.0, float(raw))
    except ValueError:
        return 30.0


def _usage_poll_interval_s() -> float:
    raw = os.getenv("DATAPLANE_USAGE_POLL_S", "1").strip()
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 1.0


def is_dataplane_sync_enabled() -> bool:
    """Return True if control-plane -> Redis data-plane sync is enabled.

    Reads ``DATAPLANE_SYNC_ENABLED``; defaults to ``"true"`` when ``REDIS_URL``
    is non-empty, else ``"false"``.
    """
    redis_configured = bool(os.getenv("REDIS_URL", "").strip())
    return _env_bool("DATAPLANE_SYNC_ENABLED", default=redis_configured)


async def get_redis_client() -> Any:
    """Return a lazily-initialized ``redis.asyncio`` client, or None."""
    global _redis_client, _redis_url_used
    url = os.getenv("REDIS_URL", "").strip()
    if not url:
        return None
    if _redis_client is not None and _redis_url_used == url:
        return _redis_client
    try:
        import redis.asyncio as aioredis  # type: ignore[import-untyped]
    except ImportError:
        logger.warning("dataplane sync: redis package not installed")
        return None
    _redis_client = aioredis.from_url(
        url,
        decode_responses=True,
        socket_timeout=5.0,
        socket_connect_timeout=2.0,
    )
    _redis_url_used = url
    return _redis_client


def _classify_route(server: Any) -> tuple[str, bool, Optional[str]]:
    """Return ``(backend_type_str, requires_python, reason)`` for a ModelServer."""
    bt_raw = getattr(server, "backend_type", "")
    bt_val = bt_raw.value if hasattr(bt_raw, "value") else str(bt_raw or "")
    bt_norm = bt_val.strip().lower()

    if getattr(server, "api_key", None):
        return bt_norm, True, "upstream_auth"
    if getattr(server, "provider_secrets", None):
        return bt_norm, True, "provider_secrets"
    translation_mode = str(getattr(server, "translation_mode", "none") or "none").strip().lower()
    if translation_mode and translation_mode != "none":
        return bt_norm, True, "protocol_translation"
    if bool(getattr(server, "normalize_thinking", False)):
        return bt_norm, True, "normalize_thinking"
    if bt_norm not in RUST_ELIGIBLE_BACKENDS:
        return bt_norm, True, "unsupported_backend_type"
    return bt_norm, False, None


def _serialize_key(key: Any) -> tuple[str, dict[str, Any]]:
    """Serialize one APIKey row into the redacted snapshot format."""
    key_hash = str(getattr(key, "key_hash", "") or "").strip().lower()
    scopes_raw = getattr(key, "scopes", None) or []
    scopes = [str(s) for s in scopes_raw]
    expires_raw = getattr(key, "expires_at", None)
    expires_at = _utc_iso_z(expires_raw) if isinstance(expires_raw, datetime) else None

    rpm = getattr(key, "rate_limit_rpm", None)
    tpm = getattr(key, "rate_limit_tpm", None)
    max_conc = getattr(key, "max_concurrency", None)

    entry = {
        "owner_id": str(getattr(key, "owner_id", "") or ""),
        "scopes": scopes,
        "rate_limit_rpm": int(rpm) if rpm is not None else None,
        "rate_limit_tpm": int(tpm) if tpm is not None else None,
        "max_concurrency": int(max_conc) if max_conc is not None else None,
        "is_active": bool(getattr(key, "is_active", False)),
        "expires_at": expires_at,
    }
    return key_hash, entry


def _serialize_route(server: Any) -> dict[str, Any]:
    """Serialize one ModelServer row into the redacted route snapshot format."""
    bt_norm, requires_python, reason = _classify_route(server)
    models = [str(m) for m in (getattr(server, "models", None) or [])]
    allowed_endpoints = [str(e) for e in (getattr(server, "allowed_endpoints", None) or [])]
    fallback_urls = [str(u) for u in (getattr(server, "fallback_urls", None) or [])]
    weight_raw = getattr(server, "weight", 100)
    try:
        weight = int(weight_raw) if weight_raw is not None else 100
    except (TypeError, ValueError):
        weight = 100

    return {
        "name": str(getattr(server, "name", "") or ""),
        "base_url": str(getattr(server, "base_url", "") or ""),
        "backend_type": bt_norm,
        "models": models,
        "weight": weight,
        "allowed_endpoints": allowed_endpoints,
        "fallback_urls": fallback_urls,
        "requires_python": requires_python,
        "reason": reason,
    }


async def _load_policies(session: AsyncSession) -> dict[str, Any]:
    """Build the ``gw:dp:policies`` snapshot object."""
    rpm_raw = os.getenv("DEFAULT_RATE_LIMIT_RPM", "60")
    guardrails_raw = os.getenv("ENABLE_GUARDRAILS", "false")
    try:
        rpm_raw = await config_service.get_setting(session, "DEFAULT_RATE_LIMIT_RPM", rpm_raw)
    except Exception as exc:
        logger.debug("dataplane sync: DEFAULT_RATE_LIMIT_RPM lookup failed: %s", exc)
    try:
        guardrails_raw = await config_service.get_setting(session, "ENABLE_GUARDRAILS", guardrails_raw)
    except Exception as exc:
        logger.debug("dataplane sync: ENABLE_GUARDRAILS lookup failed: %s", exc)

    try:
        default_rpm = max(0, int(str(rpm_raw).strip() or "60"))
    except ValueError:
        default_rpm = 60

    guardrails_enabled = str(guardrails_raw).strip().lower() in ("1", "true", "yes", "on")

    return {
        "schema_version": SCHEMA_VERSION,
        "max_request_bytes": int(getattr(config, "MAX_REQUEST_BYTES", 8 * 1024 * 1024)),
        "rust_proxy_enabled": _env_bool("RUST_PROXY_ENABLED", False),
        "fallback_to_python": _env_bool("RUST_PROXY_FALLBACK_TO_PYTHON", True),
        "passthrough_prefixes": list(PASSTHROUGH_PREFIXES),
        "default_rate_limit_rpm": default_rpm,
        "guardrails_enabled": guardrails_enabled,
    }


async def build_snapshot(session: AsyncSession, *, version: int | None = None) -> dict[str, Any]:
    """Build the full redacted data-plane snapshot dict from the database."""
    keys_res = await session.execute(select(APIKey))
    key_rows = list(keys_res.scalars().all())
    keys: dict[str, dict[str, Any]] = {}
    for row in key_rows:
        key_hash, entry = _serialize_key(row)
        if key_hash:
            keys[key_hash] = entry

    servers_res = await session.execute(select(ModelServer).order_by(ModelServer.name.asc()))
    server_rows = list(servers_res.scalars().all())
    routes = [_serialize_route(s) for s in server_rows]
    rust_eligible_routes = sum(1 for r in routes if not r["requires_python"])

    policies = await _load_policies(session)

    published_at = _utc_iso_z()
    snap_version = int(version) if version is not None else int(_local_version)
    meta = {
        "schema_version": SCHEMA_VERSION,
        "version": snap_version,
        "published_at": published_at,
        "key_count": len(keys),
        "route_count": len(routes),
        "rust_eligible_routes": rust_eligible_routes,
    }
    return {
        "meta": meta,
        "keys": keys,
        "routes": routes,
        "policies": policies,
    }


async def _next_version(redis_client: Any) -> int:
    global _local_version
    if redis_client is not None and hasattr(redis_client, "incr"):
        version = int(await redis_client.incr(KEY_VERSION))
        _local_version = max(_local_version, version)
        return version
    _local_version += 1
    return _local_version


async def publish_snapshot(
    session: AsyncSession,
    *,
    redis_client: Any = None,
    reason: str = "manual",
) -> dict[str, Any]:
    """Publish a monotonically versioned snapshot to Redis and broadcast invalidation."""
    client = redis_client if redis_client is not None else await get_redis_client()
    if client is None:
        msg = "REDIS_URL is not configured"
        _state["last_error"] = msg
        raise RuntimeError(msg)

    try:
        version = await _next_version(client)
        snapshot = await build_snapshot(session, version=version)
        meta = snapshot["meta"]

        await client.set(KEY_KEYS, json.dumps(snapshot["keys"], separators=(",", ":")))
        await client.set(KEY_ROUTES, json.dumps(snapshot["routes"], separators=(",", ":")))
        await client.set(KEY_POLICIES, json.dumps(snapshot["policies"], separators=(",", ":")))
        await client.set(KEY_META, json.dumps(meta, separators=(",", ":")))

        invalidation = {
            "version": meta["version"],
            "reason": str(reason),
            "published_at": meta["published_at"],
        }
        await client.publish(CHANNEL_INVALIDATE, json.dumps(invalidation, separators=(",", ":")))

        _state["last_version"] = meta["version"]
        _state["last_published_at"] = meta["published_at"]
        _state["last_error"] = None
        _state["key_count"] = meta["key_count"]
        _state["route_count"] = meta["route_count"]
        _state["rust_eligible_routes"] = meta["rust_eligible_routes"]
        return snapshot
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _state["last_error"] = str(exc)
        raise


def _decode_str(val: Any) -> str:
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return "" if val is None else str(val)


def _parse_non_negative_int(raw: Any, field: str) -> int:
    text = _decode_str(raw).strip()
    if text == "":
        raise ValueError(f"missing {field}")
    value = int(text)
    if value < 0:
        raise ValueError(f"{field} must be non-negative")
    return value


def _parse_usage_fields(fields: Any) -> dict[str, Any]:
    """Validate and normalize one ``gw:dp:usage`` stream entry."""
    if not isinstance(fields, dict):
        raise ValueError("stream entry fields must be a mapping")
    norm = {_decode_str(k): v for k, v in fields.items()}

    owner_id = _decode_str(norm.get("owner_id")).strip()
    model = _decode_str(norm.get("model")).strip()
    provider = _decode_str(norm.get("provider")).strip()
    if not owner_id or not model or not provider:
        raise ValueError("missing required owner_id, model, or provider")

    api_key_hash_raw = _decode_str(norm.get("api_key_hash")).strip().lower()
    api_key_hash = api_key_hash_raw or None

    input_tokens = _parse_non_negative_int(norm.get("input_tokens"), "input_tokens")
    output_tokens = _parse_non_negative_int(norm.get("output_tokens"), "output_tokens")
    cached_raw = norm.get("cached_tokens")
    cached_tokens = (
        _parse_non_negative_int(cached_raw, "cached_tokens")
        if cached_raw is not None and _decode_str(cached_raw).strip() != ""
        else 0
    )

    return {
        "owner_id": owner_id,
        "api_key_hash": api_key_hash,
        "model": model,
        "provider": provider,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "status": _decode_str(norm.get("status")).strip(),
        "ts": _decode_str(norm.get("ts")).strip(),
    }


async def consume_usage_stream(
    redis_client: Any,
    *,
    batch_size: int = 200,
    stream_key: str = STREAM_USAGE,
    group: str = DEFAULT_USAGE_GROUP,
    consumer: str = DEFAULT_USAGE_CONSUMER,
    session: Optional[AsyncSession] = None,
) -> int:
    """Drain up to ``batch_size`` usage events from Redis Stream into spend accounting.

    Ensures the consumer group exists (ignoring ``BUSYGROUP``), skips & ACKs
    malformed entries so the stream never stalls, records valid events via
    ``spend_service.enqueue_spend`` (falling back to ``record_spend`` + commit
    when async spend flushing is disabled or full), and ACKs handled IDs.
    """
    if redis_client is None:
        return 0

    try:
        await redis_client.xgroup_create(stream_key, group, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            _state["last_error"] = str(exc)
            raise

    response = await redis_client.xreadgroup(
        group,
        consumer,
        {stream_key: ">"},
        count=max(1, int(batch_size)),
    )
    if not response:
        return 0

    entries: list[tuple[Any, Any]] = []
    for _stream_name, stream_entries in response:
        for entry_id, fields in stream_entries:
            entries.append((entry_id, fields))

    if not entries:
        return 0

    consumed = 0
    ack_ids: list[Any] = []

    async def _persist_entry(db_sess: Optional[AsyncSession], parsed: dict[str, Any]) -> None:
        queued = await spend_service.enqueue_spend(
            db_sess,
            parsed["owner_id"],
            parsed["api_key_hash"],
            parsed["model"],
            parsed["provider"],
            parsed["input_tokens"],
            parsed["output_tokens"],
            cached_tokens=parsed["cached_tokens"],
        )
        if queued:
            return
        if db_sess is not None:
            await spend_service.record_spend(
                db_sess,
                parsed["owner_id"],
                parsed["api_key_hash"],
                parsed["model"],
                parsed["provider"],
                parsed["input_tokens"],
                parsed["output_tokens"],
                cached_tokens=parsed["cached_tokens"],
            )
            await db_sess.commit()
        else:
            from ..database import get_session_context

            async with get_session_context() as own_sess:
                await spend_service.record_spend(
                    own_sess,
                    parsed["owner_id"],
                    parsed["api_key_hash"],
                    parsed["model"],
                    parsed["provider"],
                    parsed["input_tokens"],
                    parsed["output_tokens"],
                    cached_tokens=parsed["cached_tokens"],
                )
                await own_sess.commit()

    for entry_id, fields in entries:
        try:
            parsed = _parse_usage_fields(fields)
        except Exception as exc:
            logger.warning(
                "dataplane usage stream: skipping malformed entry %s: %s",
                entry_id,
                exc,
            )
            ack_ids.append(entry_id)
            continue

        try:
            await _persist_entry(session, parsed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _state["last_error"] = str(exc)
            logger.warning(
                "dataplane usage stream: failed to persist entry %s (leaving unacked): %s",
                entry_id,
                exc,
            )
            if session is not None:
                try:
                    await session.rollback()
                except Exception:
                    pass
            continue

        ack_ids.append(entry_id)
        consumed += 1

    if ack_ids:
        await redis_client.xack(stream_key, group, *ack_ids)

    _state["usage_events_consumed"] = int(_state["usage_events_consumed"]) + consumed
    return consumed


def get_dataplane_status() -> dict[str, Any]:
    """Return an in-memory status summary for ``GET /admin/dataplane/status``."""
    return {
        "enabled": is_dataplane_sync_enabled(),
        "redis_configured": bool(os.getenv("REDIS_URL", "").strip()),
        "last_version": int(_state["last_version"]),
        "last_published_at": _state["last_published_at"],
        "last_error": _state["last_error"],
        "key_count": int(_state["key_count"]),
        "route_count": int(_state["route_count"]),
        "rust_eligible_routes": int(_state["rust_eligible_routes"]),
        "usage_events_consumed": int(_state["usage_events_consumed"]),
    }


async def dataplane_sync_loop() -> None:
    """Leader-only background loop publishing snapshots and draining usage events."""
    last_sync_ts = 0.0
    while True:
        try:
            poll_s = _usage_poll_interval_s()
            interval_s = _sync_interval_s()
            if is_dataplane_sync_enabled():
                from ..observability.leader import is_leader

                if is_leader():
                    client = await get_redis_client()
                    if client is not None:
                        now = time.monotonic()
                        if last_sync_ts == 0.0 or (now - last_sync_ts) >= interval_s:
                            try:
                                from ..database import get_session_context

                                async with get_session_context() as session:
                                    await publish_snapshot(
                                        session,
                                        redis_client=client,
                                        reason="periodic",
                                    )
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                _state["last_error"] = str(exc)
                                logger.warning("dataplane snapshot publish failed: %s", exc)
                            last_sync_ts = now
                        try:
                            await consume_usage_stream(client)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            _state["last_error"] = str(exc)
                            logger.warning("dataplane usage stream consume failed: %s", exc)
            await asyncio.sleep(poll_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _state["last_error"] = str(exc)
            logger.warning("dataplane sync loop error: %s", exc)
            await asyncio.sleep(1.0)
