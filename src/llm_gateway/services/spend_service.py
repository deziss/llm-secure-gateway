"""Spend tracking and budget enforcement service.

Tracks per-request costs using a configurable model pricing table,
enforces monthly budget caps per Owner and per API key.
"""

import asyncio
import json
import logging
import os
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import func, select, extract
from sqlalchemy.ext.asyncio import AsyncSession

from .. import cache_bus
from ..cache import TTLCache
from ..models import SpendRecord, Owner, APIKey, SystemSetting, ModelPricing
from .pricing_catalog import (
    PROVIDER_PRICING_CATALOG,
    lookup_catalog_rate,
    auto_seed_pricing_for_provider,
)

logger = logging.getLogger(__name__)

# Pricing table and budget caps change infrequently; caching eliminates 4-6
# redundant SELECTs per warm proxy request while cache_bus keeps replicas coherent.
_PRICING_CACHE_KEY = "__pricing__"
_pricing_cache = TTLCache(ttl_seconds=30.0, max_size=4)
cache_bus.register("spend.pricing", _pricing_cache)

_owner_budget_cache = TTLCache(ttl_seconds=15.0, max_size=1024)
cache_bus.register("spend.owner_budget", _owner_budget_cache)

_key_budget_cache = TTLCache(ttl_seconds=15.0, max_size=4096)
cache_bus.register("spend.key_budget", _key_budget_cache)


def invalidate_pricing() -> None:
    """Clear the cached pricing table locally and across replicas."""
    _pricing_cache.clear()
    cache_bus.publish_invalidation("spend.pricing", None)


def invalidate_owner_budget(owner_id: Optional[str] = None) -> None:
    """Invalidate cached monthly budget for an owner (or all when None)."""
    if owner_id is None:
        _owner_budget_cache.clear()
    else:
        _owner_budget_cache.invalidate(owner_id)
    cache_bus.publish_invalidation("spend.owner_budget", owner_id)


def invalidate_key_budget(api_key_hash: Optional[str] = None) -> None:
    """Invalidate cached monthly budget for an API key (or all when None)."""
    if api_key_hash is None:
        _key_budget_cache.clear()
    else:
        _key_budget_cache.invalidate(api_key_hash)
    cache_bus.publish_invalidation("spend.key_budget", api_key_hash)


async def get_owner_budget(session: AsyncSession, owner_id: str) -> Optional[float]:
    """Return Owner.monthly_budget_usd through the shared TTL cache."""
    hit, budget = _owner_budget_cache.get(owner_id)
    if hit:
        return budget
    result = await session.execute(
        select(Owner.monthly_budget_usd).where(Owner.id == owner_id)
    )
    budget = result.scalar_one_or_none()
    _owner_budget_cache.set(owner_id, budget)
    return budget


async def get_key_budget(session: AsyncSession, api_key_hash: str) -> Optional[float]:
    """Return APIKey.monthly_budget_usd through the shared TTL cache."""
    hit, budget = _key_budget_cache.get(api_key_hash)
    if hit:
        return budget
    result = await session.execute(
        select(APIKey.monthly_budget_usd).where(APIKey.key_hash == api_key_hash)
    )
    budget = result.scalar_one_or_none()
    _key_budget_cache.set(api_key_hash, budget)
    return budget

# Default pricing fallback (USD per 1K tokens) for legacy compatibility.
DEFAULT_PRICING: dict[str, dict[str, float]] = {
    # OpenAI
    "gpt-4o":            {"input": 0.0025, "output": 0.01},
    "gpt-4o-mini":       {"input": 0.00015, "output": 0.0006},
    "gpt-4.1":           {"input": 0.002, "output": 0.008},
    "gpt-4.1-mini":      {"input": 0.0004, "output": 0.0016},
    "gpt-4.1-nano":      {"input": 0.0001, "output": 0.0004},
    "gpt-4-turbo":       {"input": 0.01, "output": 0.03},
    "gpt-3.5-turbo":     {"input": 0.0005, "output": 0.0015},
    "o1":                {"input": 0.015, "output": 0.06},
    "o1-mini":           {"input": 0.0011, "output": 0.0044},
    "o3":                {"input": 0.01, "output": 0.04},
    "o3-mini":           {"input": 0.0011, "output": 0.0044},
    "o4-mini":           {"input": 0.0011, "output": 0.0044},
    # Anthropic
    "claude-sonnet-4-20250514":   {"input": 0.003, "output": 0.015},
    "claude-3-5-sonnet-20241022": {"input": 0.003, "output": 0.015},
    "claude-3-5-haiku-20241022":  {"input": 0.0008, "output": 0.004},
    "claude-3-opus-20240229":     {"input": 0.015, "output": 0.075},
    # Google
    "gemini-2.5-pro":    {"input": 0.00125, "output": 0.01},
    "gemini-2.5-flash":  {"input": 0.00015, "output": 0.0006},
    "gemini-2.0-flash":  {"input": 0.0001, "output": 0.0004},
    # Groq
    "llama-3.3-70b-versatile": {"input": 0.00059, "output": 0.00079},
    # Local (vLLM / Ollama — zero cost)
    "_default_local":    {"input": 0.0, "output": 0.0},
}


async def _load_pricing(session: AsyncSession) -> dict:
    """Load pricing table: DB ModelPricing overrides merged on top of defaults."""
    hit, cached = _pricing_cache.get(_PRICING_CACHE_KEY)
    if hit:
        return cached

    merged: dict = dict(DEFAULT_PRICING)

    # 1. First, check legacy SystemSetting key=MODEL_PRICING if present
    try:
        result = await session.execute(
            select(SystemSetting).where(SystemSetting.key == "MODEL_PRICING")
        )
        setting = result.scalars().first()
        if setting and setting.value:
            custom = json.loads(setting.value)
            merged.update(custom)
    except Exception as exc:
        logger.debug("No legacy MODEL_PRICING setting found: %s", exc)

    # 2. Primary: Load all explicit ModelPricing rules from DB
    try:
        res = await session.execute(
            select(ModelPricing).order_by(ModelPricing.id.asc())
        )
        pricing_rows = res.scalars().all()
        for row in pricing_rows:
            entry = {
                "input_per_1m": row.input_cost_per_1m,
                "output_per_1m": row.output_cost_per_1m,
                "cached_input_per_1m": row.cached_input_cost_per_1m,
                "input": row.input_cost_per_1m / 1000.0,
                "output": row.output_cost_per_1m / 1000.0,
                "source": row.source,
                "provider": row.provider,
            }
            # Index by (model, provider) and model
            merged[(row.model, row.provider)] = entry
            # Provider-specific overrides have higher priority than generic
            if row.provider == "*" or row.model not in merged:
                merged[row.model] = entry
    except Exception as exc:
        logger.warning("Failed to load ModelPricing from DB: %s", exc)

    _pricing_cache.set(_PRICING_CACHE_KEY, merged)
    return merged


def _get_model_cost(pricing: dict, model: str, provider: str) -> dict:
    """Resolve token pricing for a model."""
    p_clean = (provider or "").lower().strip()
    if p_clean == "google":
        p_clean = "gemini"

    # 1. Exact (model, provider) match
    if (model, p_clean) in pricing:
        return pricing[(model, p_clean)]

    # 2. Exact (model, "*") match
    if (model, "*") in pricing:
        return pricing[(model, "*")]

    # 3. Model name match
    if model in pricing:
        return pricing[model]

    # 4. Local providers are free
    if p_clean in ("ollama", "vllm", "llamacpp"):
        return {
            "input_per_1m": 0.0,
            "output_per_1m": 0.0,
            "cached_input_per_1m": 0.0,
            "input": 0.0,
            "output": 0.0,
        }

    # 5. Check provider catalog registry
    catalog_rate = lookup_catalog_rate(model, p_clean)
    if catalog_rate:
        return {
            "input_per_1m": catalog_rate["input_cost_per_1m"],
            "output_per_1m": catalog_rate["output_cost_per_1m"],
            "cached_input_per_1m": catalog_rate.get("cached_input_cost_per_1m"),
            "input": catalog_rate["input_cost_per_1m"] / 1000.0,
            "output": catalog_rate["output_cost_per_1m"] / 1000.0,
        }

    # 6. Unknown cloud model — conservative default: $3.00/1M in, $15.00/1M out
    return {
        "input_per_1m": 3.00,
        "output_per_1m": 15.00,
        "cached_input_per_1m": 1.50,
        "input": 0.003,
        "output": 0.015,
    }


def calculate_cost(
    pricing: dict,
    model: str,
    provider: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
) -> float:
    """Calculate USD cost for a request using 1M-token standard rates."""
    rates = _get_model_cost(pricing, model, provider)

    rate_in_1m = rates.get("input_per_1m")
    if rate_in_1m is None:
        rate_in_1m = rates.get("input", 0.003) * 1000.0

    rate_out_1m = rates.get("output_per_1m")
    if rate_out_1m is None:
        rate_out_1m = rates.get("output", 0.015) * 1000.0

    rate_cached_1m = rates.get("cached_input_cost_per_1m")
    if rate_cached_1m is None:
        rate_cached_1m = rates.get("cached_input_per_1m")
    if rate_cached_1m is None:
        rate_cached_1m = rate_in_1m * 0.5 if cached_tokens > 0 else rate_in_1m

    regular_input = max(0, input_tokens - cached_tokens)
    cost = (
        (regular_input / 1_000_000.0) * rate_in_1m
        + (cached_tokens / 1_000_000.0) * rate_cached_1m
        + (output_tokens / 1_000_000.0) * rate_out_1m
    )
    return round(cost, 8)


def _evict_spend_authority_cache(owner_id: Optional[str], api_key_hash: Optional[str]) -> None:
    # The spend authority caches committed monthly totals for ~1s; a new row changes them.
    try:
        from .spend_authority import evict_committed
        if owner_id:
            evict_committed(f"owner:{owner_id}")
        if api_key_hash:
            evict_committed(f"key:{api_key_hash[:16]}")
    except Exception:  # noqa: BLE001 - invoice correctness never depends on the cache
        pass


def is_async_spend_flush_enabled() -> bool:
    """Return True when SPEND_ASYNC_FLUSH enables buffered async spend writes."""
    return os.getenv("SPEND_ASYNC_FLUSH", "false").strip().lower() in ("1", "true", "yes")


def _spend_queue_max_size() -> int:
    try:
        return max(1, int(os.getenv("SPEND_QUEUE_MAX_SIZE", "10000")))
    except ValueError:
        return 10000


def _spend_flush_interval_s() -> float:
    try:
        return max(0.05, float(os.getenv("SPEND_FLUSH_INTERVAL_S", "1.0")))
    except ValueError:
        return 1.0


def _spend_flush_batch_size() -> int:
    try:
        return max(1, int(os.getenv("SPEND_FLUSH_BATCH_SIZE", "500")))
    except ValueError:
        return 500


@dataclass(frozen=True, slots=True)
class _SpendEvent:
    owner_id: str
    api_key_hash: Optional[str]
    model: str
    provider: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    created_at: datetime


class AsyncSpendWriter:
    """Bounded in-memory batch buffer for SpendRecord inserts.

    At-least-once flush semantics: popped events are put back at the front if
    the DB transaction fails so a transient outage does not drop billing data.
    When the queue is full, ``enqueue`` returns False so the caller falls back
    to a synchronous DB insert rather than silently losing spend records.
    """

    def __init__(self) -> None:
        self._queue: deque[_SpendEvent] = deque()
        self._lock = threading.Lock()
        self.overflow_fallbacks: int = 0
        self.flush_failures: int = 0
        self.flushed_count: int = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._queue)

    def enqueue(self, event: _SpendEvent) -> bool:
        max_size = _spend_queue_max_size()
        with self._lock:
            if len(self._queue) >= max_size:
                self.overflow_fallbacks += 1
                logger.warning(
                    "Spend queue full (%d/%d); falling back to synchronous spend write",
                    len(self._queue),
                    max_size,
                )
                return False
            self._queue.append(event)
        _evict_spend_authority_cache(event.owner_id, event.api_key_hash)
        return True

    def clear(self) -> None:
        with self._lock:
            self._queue.clear()

    async def flush(self, max_batch: Optional[int] = None) -> int:
        limit = max_batch if max_batch is not None else _spend_flush_batch_size()
        batch: list[_SpendEvent] = []
        with self._lock:
            while self._queue and len(batch) < limit:
                batch.append(self._queue.popleft())
        if not batch:
            return 0

        from ..database import get_session_context

        records = [
            SpendRecord(
                owner_id=ev.owner_id,
                api_key_hash=ev.api_key_hash,
                model=ev.model,
                provider=ev.provider,
                input_tokens=ev.input_tokens,
                output_tokens=ev.output_tokens,
                cost_usd=ev.cost_usd,
                created_at=ev.created_at,
            )
            for ev in batch
        ]
        try:
            async with get_session_context() as session:
                session.add_all(records)
                await session.commit()
        except Exception:
            with self._lock:
                self.flush_failures += 1
                for ev in reversed(batch):
                    self._queue.appendleft(ev)
            raise

        with self._lock:
            self.flushed_count += len(batch)
        return len(batch)


spend_writer = AsyncSpendWriter()


async def enqueue_spend(
    session: Optional[AsyncSession],
    owner_id: str,
    api_key_hash: Optional[str],
    model: str,
    provider: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
) -> bool:
    """Compute cost and enqueue a SpendRecord for batched async flush.

    Returns True when queued; False when SPEND_ASYNC_FLUSH is disabled or the
    bounded queue is full so the caller can fall back to ``record_spend``.
    """
    if not is_async_spend_flush_enabled():
        return False
    hit, pricing = _pricing_cache.get(_PRICING_CACHE_KEY)
    if not hit:
        if session is None:
            from ..database import get_session_context
            async with get_session_context() as db_sess:
                pricing = await _load_pricing(db_sess)
        else:
            pricing = await _load_pricing(session)
    cost = calculate_cost(
        pricing, model, provider, input_tokens, output_tokens, cached_tokens=cached_tokens
    )
    event = _SpendEvent(
        owner_id=owner_id,
        api_key_hash=api_key_hash,
        model=model,
        provider=provider,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    return spend_writer.enqueue(event)


async def flush_spend_queue(max_batch: Optional[int] = None) -> int:
    """Flush all currently queued spend events in bounded batches."""
    total = 0
    limit = max_batch if max_batch is not None else _spend_flush_batch_size()
    while True:
        flushed = await spend_writer.flush(max_batch=limit)
        total += flushed
        if flushed < limit:
            break
    return total


async def spend_flush_loop() -> None:
    """Periodically drain buffered spend events to the database."""
    while True:
        await asyncio.sleep(_spend_flush_interval_s())
        if not spend_writer:
            continue
        try:
            await flush_spend_queue()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Async spend flush failed (will retry): %s", exc)


async def record_spend(
    session: AsyncSession,
    owner_id: str,
    api_key_hash: Optional[str],
    model: str,
    provider: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
) -> SpendRecord:
    """Record a spend event and return the record."""
    pricing = await _load_pricing(session)
    cost = calculate_cost(
        pricing, model, provider, input_tokens, output_tokens, cached_tokens=cached_tokens
    )

    record = SpendRecord(
        owner_id=owner_id,
        api_key_hash=api_key_hash,
        model=model,
        provider=provider,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost,
    )
    session.add(record)
    # (Don't commit here — let the caller manage the transaction.)
    _evict_spend_authority_cache(owner_id, api_key_hash)

    return record


async def get_monthly_spend(session: AsyncSession, owner_id: str) -> float:
    """Sum cost_usd for the current calendar month for an owner."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    result = await session.execute(
        select(func.coalesce(func.sum(SpendRecord.cost_usd), 0.0)).where(
            SpendRecord.owner_id == owner_id,
            extract("year", SpendRecord.created_at) == now.year,
            extract("month", SpendRecord.created_at) == now.month,
        )
    )
    return float(result.scalar_one())


async def get_monthly_spend_by_key(session: AsyncSession, key_hash: str) -> float:
    """Sum cost_usd for the current calendar month for an API key."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    result = await session.execute(
        select(func.coalesce(func.sum(SpendRecord.cost_usd), 0.0)).where(
            SpendRecord.api_key_hash == key_hash,
            extract("year", SpendRecord.created_at) == now.year,
            extract("month", SpendRecord.created_at) == now.month,
        )
    )
    return float(result.scalar_one())


BUDGET_WARN_FRACTION = 0.8  # emit budget_warning audit event once spend crosses 80% of budget


def _emit_budget_warning(identity: str, scope: str, spent: float, budget: float) -> None:
    try:
        from ..audit import get_audit_logger
        get_audit_logger().log(
            "budget_warning", None, f"budget:{scope}:{identity}", "warn",
            {"spent_usd": round(spent, 4), "budget_usd": round(budget, 2),
             "used_pct": round(spent / budget * 100, 1) if budget else None},
        )
    except Exception:  # noqa: BLE001 - governance telemetry must never break the request path
        pass


async def check_budget(
    session: AsyncSession, owner_id: str, api_key_hash: Optional[str]
) -> None:
    """Raise HTTP 429 if monthly budget is exceeded for owner or key.

    Also emits a budget_warning audit event when spend crosses
    BUDGET_WARN_FRACTION of the budget, so admins can react from the Audit
    page before the hard stop.
    """
    # Check owner budget
    if owner_id and owner_id != "anonymous":
        hit, budget = _owner_budget_cache.get(owner_id)
        if not hit:
            result = await session.execute(
                select(Owner.monthly_budget_usd).where(Owner.id == owner_id)
            )
            budget = result.scalar_one_or_none()
            _owner_budget_cache.set(owner_id, budget)
        if budget is not None:
            spent = await get_monthly_spend(session, owner_id)
            if spent >= budget:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error": {
                            "code": "budget_exceeded",
                            "message": f"Monthly budget exceeded: ${spent:.2f} / ${budget:.2f}",
                            "param": "budget",
                        }
                    },
                    headers={"X-Budget-Spent": f"{spent:.4f}", "X-Budget-Limit": f"{budget:.2f}", "X-Budget-Status": "exceeded"},
                )
            if budget and spent >= budget * BUDGET_WARN_FRACTION:
                _emit_budget_warning(owner_id, "owner", spent, budget)

    # Check API key budget
    if api_key_hash:
        hit, budget = _key_budget_cache.get(api_key_hash)
        if not hit:
            result = await session.execute(
                select(APIKey.monthly_budget_usd).where(APIKey.key_hash == api_key_hash)
            )
            budget = result.scalar_one_or_none()
            _key_budget_cache.set(api_key_hash, budget)
        if budget is not None:
            spent = await get_monthly_spend_by_key(session, api_key_hash)
            if spent >= budget:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error": {
                            "code": "budget_exceeded",
                            "message": f"API key monthly budget exceeded: ${spent:.2f} / ${budget:.2f}",
                            "param": "budget",
                        }
                    },
                    headers={"X-Budget-Spent": f"{spent:.4f}", "X-Budget-Limit": f"{budget:.2f}", "X-Budget-Status": "exceeded"},
                )
            if budget and spent >= budget * BUDGET_WARN_FRACTION:
                _emit_budget_warning(api_key_hash[:12], "api_key", spent, budget)


async def get_spend_summary(session: AsyncSession) -> list[dict]:
    """Monthly spend summary grouped by owner."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    result = await session.execute(
        select(
            SpendRecord.owner_id,
            func.sum(SpendRecord.cost_usd).label("total_cost"),
            func.sum(SpendRecord.input_tokens).label("total_input"),
            func.sum(SpendRecord.output_tokens).label("total_output"),
            func.count(SpendRecord.id).label("request_count"),
        ).where(
            extract("year", SpendRecord.created_at) == now.year,
            extract("month", SpendRecord.created_at) == now.month,
        ).group_by(SpendRecord.owner_id)
    )
    return [
        {
            "owner_id": row.owner_id,
            "total_cost": round(float(row.total_cost), 4),
            "total_input_tokens": int(row.total_input),
            "total_output_tokens": int(row.total_output),
            "request_count": int(row.request_count),
        }
        for row in result.fetchall()
    ]


async def get_spend_by_model(session: AsyncSession) -> list[dict]:
    """Monthly spend summary grouped by model."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    result = await session.execute(
        select(
            SpendRecord.model,
            SpendRecord.provider,
            func.sum(SpendRecord.cost_usd).label("total_cost"),
            func.count(SpendRecord.id).label("request_count"),
        ).where(
            extract("year", SpendRecord.created_at) == now.year,
            extract("month", SpendRecord.created_at) == now.month,
        ).group_by(SpendRecord.model, SpendRecord.provider)
    )
    return [
        {
            "model": row.model,
            "provider": row.provider,
            "total_cost": round(float(row.total_cost), 4),
            "request_count": int(row.request_count),
        }
        for row in result.fetchall()
    ]


async def list_model_pricing(session: AsyncSession) -> list[ModelPricing]:
    """List all model pricing rules from DB. Auto-seeds defaults if empty."""
    res = await session.execute(
        select(ModelPricing).order_by(ModelPricing.model.asc(), ModelPricing.provider.asc())
    )
    rows = list(res.scalars().all())
    if not rows:
        # Seed default catalog pricing for popular providers
        for p in ["openai", "anthropic", "gemini", "groq", "deepseek"]:
            await auto_seed_pricing_for_provider(session, p)
        res = await session.execute(
            select(ModelPricing).order_by(ModelPricing.model.asc(), ModelPricing.provider.asc())
        )
        rows = list(res.scalars().all())
    return rows


_UNSET: Any = object()


async def upsert_model_pricing(
    session: AsyncSession,
    model: str,
    provider: str,
    input_cost_per_1m: float,
    output_cost_per_1m: float,
    cached_input_cost_per_1m: Optional[float] = _UNSET,
    description: Optional[str] = _UNSET,
) -> ModelPricing:
    """Create or manually override pricing for a model.

    ``cached_input_cost_per_1m`` and ``description`` left as ``_UNSET`` keep the
    existing row's value; an explicit ``None`` clears it.
    """
    m_clean = model.strip()
    p_clean = (provider or "*").strip().lower()

    res = await session.execute(
        select(ModelPricing).where(
            ModelPricing.model == m_clean,
            ModelPricing.provider == p_clean,
        )
    )
    existing = res.scalars().first()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    if existing:
        existing.input_cost_per_1m = float(input_cost_per_1m)
        existing.output_cost_per_1m = float(output_cost_per_1m)
        if cached_input_cost_per_1m is not _UNSET:
            existing.cached_input_cost_per_1m = float(cached_input_cost_per_1m) if cached_input_cost_per_1m is not None else None
        if description is not _UNSET:
            existing.description = description
        existing.source = "manual"
        existing.updated_at = now
        session.add(existing)
        await session.commit()
        await session.refresh(existing)
        invalidate_pricing()
        return existing

    if cached_input_cost_per_1m is _UNSET:
        cached_input_cost_per_1m = None
    if description is _UNSET:
        description = None
    new_rule = ModelPricing(
        model=m_clean,
        provider=p_clean,
        input_cost_per_1m=float(input_cost_per_1m),
        output_cost_per_1m=float(output_cost_per_1m),
        cached_input_cost_per_1m=float(cached_input_cost_per_1m) if cached_input_cost_per_1m is not None else None,
        source="manual",
        description=description,
        created_at=now,
        updated_at=now,
    )
    from sqlalchemy.exc import IntegrityError

    session.add(new_rule)
    try:
        await session.commit()
        await session.refresh(new_rule)
    except IntegrityError:
        await session.rollback()
        retry = await session.execute(
            select(ModelPricing).where(
                ModelPricing.model == m_clean,
                ModelPricing.provider == p_clean,
            )
        )
        existing = retry.scalars().first()
        if not existing:
            raise
        existing.input_cost_per_1m = float(input_cost_per_1m)
        existing.output_cost_per_1m = float(output_cost_per_1m)
        existing.cached_input_cost_per_1m = (
            float(cached_input_cost_per_1m) if cached_input_cost_per_1m is not None else None
        )
        existing.description = description
        existing.source = "manual"
        existing.updated_at = now
        session.add(existing)
        await session.commit()
        await session.refresh(existing)
        new_rule = existing
    invalidate_pricing()
    return new_rule


async def delete_model_pricing(session: AsyncSession, pricing_id: int) -> bool:
    """Delete a model pricing rule by ID."""
    res = await session.execute(
        select(ModelPricing).where(ModelPricing.id == pricing_id)
    )
    item = res.scalars().first()
    if not item:
        return False
    await session.delete(item)
    await session.commit()
    invalidate_pricing()
    return True


async def sync_all_catalog_pricing(session: AsyncSession, provider: Optional[str] = None) -> list[ModelPricing]:
    """Sync standard catalog rates for one or all providers."""
    providers_to_sync = [provider] if provider else list(PROVIDER_PRICING_CATALOG.keys())
    all_seeded = []
    for p in providers_to_sync:
        if p in PROVIDER_PRICING_CATALOG:
            seeded = await auto_seed_pricing_for_provider(session, p)
            all_seeded.extend(seeded)
    invalidate_pricing()
    return all_seeded

