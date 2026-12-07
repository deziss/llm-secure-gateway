"""Spend authority: the single place that decides whether a request may spend money.

`spend_service.check_budget` answers "has this owner/key already crossed its monthly
budget?" — a true statement about the *past*. Under concurrency that is not a decision:
N parallel in-flight requests can each read the same committed total, each compute that
$0.02 more is fine, and collectively blow through a $10 budget by N x $0.02. Nothing in the
DB path can see the other N-1, because a SUM of `spend_records` cannot include rows that
have not been written yet.

This module adds the missing half — **in-flight intent**:

    reserve(est)  ->  a hold is added to the bucket before the upstream call
    settle(actual)->  the hold is replaced by what the request really cost
    refund()      ->  the hold is removed (upstream error, client abort, no usage)

so the ceiling is tested against `committed + sum(holds) + est`, atomically per bucket.

Backends mirror `rate_limit.py`: a Redis implementation (`HINCRBY`-based, so it is correct
across gateway replicas) chosen when ``REDIS_URL`` is set, and an in-process implementation
otherwise. Any Redis error degrades to the in-process limiter rather than failing requests,
and ``SPEND_FAIL_OPEN`` (default true) decides whether even a *local* failure lets the
request through. Fail-open is the default because that is exactly how budgets behaved before
this module existed; flipping it to false makes budgets a hard ceiling at the cost of
rejecting traffic whenever the authority cannot be consulted.

Holds expire (``SPEND_HOLD_TTL_SECONDS``). A request whose process is killed between
reserve and settle must not park a phantom reservation in front of a live budget forever;
the leak direction is deliberately toward "allow", which is the pre-existing behaviour, not
toward a budget locked by a dead worker.

Nothing here changes what is *billed*: `record_spend` still writes the SpendRecord that is
the invoice. Holds are the admission-control view of the same money.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from fastapi import HTTPException

logger = logging.getLogger(__name__)

AUTHORITY_ENV = "SPEND_AUTHORITY"          # "false" disables holds entirely (budget check only)
FAIL_OPEN_ENV = "SPEND_FAIL_OPEN"          # default true: an authority error must not stop traffic
HOLD_TTL_ENV = "SPEND_HOLD_TTL_SECONDS"    # abandoned holds expire after this
DEFAULT_EST_OUTPUT_TOKENS = "SPEND_RESERVE_OUTPUT_TOKENS"

DEFAULT_HOLD_TTL = 600.0        # 10 min: covers a long stream, bounded enough to not lock a budget
DEFAULT_EST_OUTPUT = 1024       # used when the client set no max_tokens
CHARS_PER_TOKEN = 4.0           # the usual rough divisor; the estimate only needs to be sane
SETTLE_GRACE_FACTOR = 1.0       # settle is exact; kept explicit for readability of the math

# Committed-spend reads are cached briefly per bucket. check_budget() already runs a SUM per
# request; caching for a second keeps reserve() from doubling that on a busy box while
# staying close enough to real-time for a monthly ceiling.
COMMITTED_CACHE_SECONDS = 1.0


def authority_enabled() -> bool:
    return os.getenv(AUTHORITY_ENV, "true").strip().lower() != "false"


def fail_open() -> bool:
    return os.getenv(FAIL_OPEN_ENV, "true").strip().lower() != "false"


def hold_ttl() -> float:
    raw = os.getenv(HOLD_TTL_ENV)
    try:
        value = float(raw) if raw else DEFAULT_HOLD_TTL
    except ValueError:
        value = DEFAULT_HOLD_TTL
    return max(30.0, min(value, 86_400.0))


# --------------------------------------------------------------------- estimation
def estimate_body_tokens(body) -> int:
    """Rough prompt-token count from a chat/completions body. Estimate, never a meter."""
    if not isinstance(body, dict):
        return 0
    chars = 0
    messages = body.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, str):
                chars += len(content)
            elif isinstance(content, list):  # content parts (vision, tool results)
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        chars += len(part["text"])
    elif isinstance(body.get("prompt"), str):
        chars += len(body["prompt"])
    return int(chars / CHARS_PER_TOKEN)


def requested_output_cap(body) -> int:
    """The output ceiling the client asked for, or the configured default estimate."""
    default = DEFAULT_EST_OUTPUT
    raw_default = os.getenv(DEFAULT_EST_OUTPUT_TOKENS)
    if raw_default:
        try:
            default = max(1, int(raw_default))
        except ValueError:
            pass
    if not isinstance(body, dict):
        return default
    for key in ("max_completion_tokens", "max_tokens", "max_output_tokens"):
        value = body.get(key)
        if isinstance(value, int) and 0 < value <= 1_000_000:
            return value
    return default


def estimate_cost(pricing: dict, model: str, provider: str, body) -> float:
    """Upper-bound USD estimate of this request, from the live pricing table."""
    from .spend_service import calculate_cost

    return calculate_cost(pricing, model or "unknown", provider or "unknown",
                          estimate_body_tokens(body), requested_output_cap(body))


# ------------------------------------------------------------------------- holds
@dataclass
class Hold:
    """One in-flight reservation, per budget bucket (owner and/or api key)."""

    hold_id: str
    buckets: dict = field(default_factory=dict)   # {"owner:abc": 0.0123, "key:deadbeef": 0.0123}
    placed_at: float = 0.0
    settled: bool = False

    @property
    def is_open(self) -> bool:
        return bool(self.buckets) and not self.settled


class LocalHoldStore:
    """In-process holds. One lock per store; a reserve/settle is a dict update, not a debate."""

    def __init__(self, clock=time.monotonic) -> None:
        self._holds: dict[str, Hold] = {}
        self._lock = asyncio.Lock()
        self._clock = clock

    def _sweep_locked(self) -> None:
        ttl = hold_ttl()
        now = self._clock()
        stale = [hid for hid, hold in self._holds.items() if now - hold.placed_at > ttl]
        for hid in stale:
            self._holds.pop(hid, None)

    async def reserve(self, buckets: dict, ceilings: dict) -> tuple[bool, Optional[Hold]]:
        """Place a hold, or say no and name nothing: the caller only needs the yes/no.

        Every bucket is tested against the current totals *before* anything is written. A
        reservation that fails the per-key ceiling must not leave a mark on the owner bucket.
        """
        async with self._lock:
            self._sweep_locked()
            totals: dict = {}
            for bucket, _ in buckets.items():
                totals[bucket] = sum(h.buckets.get(bucket, 0.0) for h in self._holds.values())
            for bucket, amount in buckets.items():
                ceiling = ceilings.get(bucket)
                if ceiling is not None and totals.get(bucket, 0.0) + amount > ceiling:
                    return False, None
            hold = Hold(hold_id=uuid.uuid4().hex, buckets=dict(buckets), placed_at=self._clock())
            self._holds[hold.hold_id] = hold
            return True, hold

    async def current_held(self, bucket: str) -> float:
        async with self._lock:
            self._sweep_locked()
            return sum(h.buckets.get(bucket, 0.0) for h in self._holds.values())

    async def release(self, hold: Hold) -> None:
        async with self._lock:
            self._holds.pop(hold.hold_id, None)
        hold.settled = True


class RedisHoldStore:
    """Holds in Redis, so several gateway replicas share one view of in-flight spend.

    Each bucket keeps a single float, ``held``, moved with ``HINCRBYFLOAT``. That reply is
    the post-increment total and Redis serialises commands, so a reservation that reads a
    total under its ceiling has already counted every reservation that landed before it:
    concurrent requests can trigger a false *denial*, but never collectively exceed the
    ceiling (which is the whole reason this module exists). When a bucket would go over,
    this request's own increment is undone with the same atomic command, and any bucket it
    already passed is refunded before denying.

    Fails over to the in-process store on any Redis error rather than failing requests.
    """

    PREFIX = "spend:hold"
    FIELD = "held"

    def __init__(self, redis_url: str, fallback: Optional[LocalHoldStore] = None) -> None:
        from redis.asyncio import from_url as redis_from_url  # type: ignore[import-untyped]

        self._redis = redis_from_url(redis_url, decode_responses=True, socket_timeout=1.0)
        self._fallback = fallback if fallback is not None else LocalHoldStore()
        self._clock = time.monotonic
        self._healthy = True

    def _key(self, bucket: str) -> str:
        return f"{self.PREFIX}:{bucket}"

    async def _move(self, bucket: str, amount: float) -> float:
        """Add ``amount`` to the bucket's held total and return the new total."""
        key = self._key(bucket)
        total = await self._redis.hincrbyfloat(key, self.FIELD, amount)
        # A key only touched by dead workers must not gate a live budget forever; the TTL
        # is refresh-on-write, so an actively-used bucket never expires.
        await self._redis.expire(key, int(hold_ttl()) + 60)
        return float(total)

    async def reserve(self, buckets: dict, ceilings: dict) -> tuple[bool, Optional[Hold]]:
        if not self._healthy:
            return await self._fallback.reserve(buckets, ceilings)
        applied: list = []
        try:
            for bucket, amount in buckets.items():
                ceiling = ceilings.get(bucket)
                total = await self._move(bucket, amount)
                applied.append(bucket)
                if ceiling is not None and total > ceiling:
                    await self._move(bucket, -amount)
                    for prev in applied[:-1]:
                        await self._move(prev, -buckets[prev])
                    return False, None
            hold = Hold(hold_id=uuid.uuid4().hex, buckets=dict(buckets), placed_at=self._clock())
            return True, hold
        except Exception as exc:  # noqa: BLE001 - degrade to in-process, never fail traffic
            logger.warning("Redis spend authority failed (%s), using in-process holds", exc)
            self._healthy = False
            return await self._fallback.reserve(buckets, ceilings)

    async def release(self, hold: Hold) -> None:
        hold.settled = True
        if self._healthy:
            try:
                for bucket, amount in hold.buckets.items():
                    await self._move(bucket, -amount)
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis spend release failed (%s)", exc)
                self._healthy = False
        await self._fallback.release(hold)

    async def current_held(self, bucket: str) -> float:
        if not self._healthy:
            return await self._fallback.current_held(bucket)
        try:
            value = await self._redis.hget(self._key(bucket), self.FIELD)
            return float(value) if value else 0.0
        except Exception:  # noqa: BLE001
            return await self._fallback.current_held(bucket)


def _create_store():
    redis_url = os.getenv("REDIS_URL")
    if not redis_url:
        logger.info("REDIS_URL not set — in-process spend holds")
        return LocalHoldStore()
    try:
        store = RedisHoldStore(redis_url)
        logger.info("Redis spend holds configured (%s)", redis_url.split("@")[-1])
        return store
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to init Redis spend holds (%s), using in-process", exc)
        return LocalHoldStore()


_store = None
_store_lock = threading.Lock()


def get_store():
    """Process-wide hold store, built on first use (no sockets at import time)."""
    global _store
    with _store_lock:
        if _store is None:
            _store = _create_store()
        return _store


def reset_store_for_tests() -> None:
    global _store
    with _store_lock:
        _store = None


# --------------------------------------------------------------- committed-spend cache
# reserve() must know the monthly total to compare against the ceiling. Without a cache
# every request pays a SUM twice (check_budget already paid one). 1s staleness is the
# trade; settle() evicts the affected buckets so the request that just spent gets counted
# immediately by whoever reserves next.
_committed_cache: dict = {}
_bucket_locks: dict = {}


def _bucket_lock(bucket: str) -> "asyncio.Lock":
    # One decision at a time per budget bucket, within this process. The DB read, the
    # effective-ceiling math and the store write have to be one transaction-shaped unit:
    # if two coroutines read committed spend before either places its hold, both compute
    # the same headroom and both fit, which is precisely the race holds exist to close.
    lock = _bucket_locks.get(bucket)
    if lock is None:
        lock = _bucket_locks[bucket] = asyncio.Lock()
    return lock


def _cache_get(bucket: str):
    entry = _committed_cache.get(bucket)
    if entry and (time.monotonic() - entry[0]) < COMMITTED_CACHE_SECONDS:
        return entry[1]
    return None


def _cache_put(bucket: str, value: float) -> None:
    if len(_committed_cache) > 4096:  # bounded; monthly buckets churn slowly
        _committed_cache.clear()
    _committed_cache[bucket] = (time.monotonic(), value)


def evict_committed(bucket: str) -> None:
    _committed_cache.pop(bucket, None)


# ------------------------------------------------------------------------ decisions
def _denied(bucket: str, spent: float, ceiling: float) -> "HTTPException":
    """429 with the exact shape check_budget() always returned."""
    scope, identity = bucket.split(":", 1)
    label = "API key" if scope == "key" else "Monthly"
    from ..audit import get_audit_logger
    try:
        get_audit_logger().log(
            "spend_denied", None, f"spend:{scope}:{identity}", "warn",
            {"spent_plus_inflight_usd": round(spent, 4), "budget_usd": round(ceiling, 2),
             "reason": "would_exceed_with_inflight"},
        )
    except Exception:  # noqa: BLE001 - audit must never break the deny path
        pass
    return HTTPException(
        status_code=429,
        detail={
            "error": {
                "code": "budget_exceeded",
                "message": f"{label} budget exceeded: ${spent:.2f} / ${ceiling:.2f}",
                "param": "budget",
            }
        },
        headers={
            "X-Budget-Spent": f"{spent:.4f}",
            "X-Budget-Limit": f"{ceiling:.2f}",
            "X-Budget-Status": "exceeded",
        },
    )


async def authorize_request(
    request,
    session,
    owner_id: Optional[str],
    api_key_hash: Optional[str],
    model: str,
    provider: Optional[str],
    body,
) -> None:
    """Budget check + atomic in-flight reservation. Raises 429 like check_budget used to.

    Replaces the plain `check_budget` call on proxy hot paths: committed spend alone is a
    statement about the past; a decision needs committed + currently-reserved + estimate
    tested against each applicable ceiling in one step.
    """
    from .spend_service import (_load_pricing, get_monthly_spend, get_monthly_spend_by_key,
                                BUDGET_WARN_FRACTION, _emit_budget_warning)
    from sqlalchemy import select
    from ..models import Owner, APIKey

    if not authority_enabled():
        return

    est = estimate_cost(await _load_pricing(session), model or "unknown",
                        provider or "unknown", body)

    buckets: dict = {}
    ceilings: dict = {}
    committed: dict = {}

    if owner_id and owner_id != "anonymous":
        bucket = f"owner:{owner_id}"
        row = await session.execute(
            select(Owner.monthly_budget_usd).where(Owner.id == owner_id)
        )
        budget = row.scalar_one_or_none()
        if budget is not None:
            spent = _cache_get(bucket)
            if spent is None:
                spent = await get_monthly_spend(session, owner_id)
                _cache_put(bucket, spent)
            ceilings[bucket] = float(budget)
            committed[bucket] = spent
            buckets[bucket] = est
            if spent >= budget:
                raise _denied(bucket, spent, float(budget))
            if budget and spent >= budget * BUDGET_WARN_FRACTION:
                _emit_budget_warning(owner_id, "owner", spent, float(budget))

    if api_key_hash:
        bucket = f"key:{api_key_hash[:16]}"
        row = await session.execute(
            select(APIKey.monthly_budget_usd).where(APIKey.key_hash == api_key_hash)
        )
        budget = row.scalar_one_or_none()
        if budget is not None:
            spent = _cache_get(bucket)
            if spent is None:
                spent = await get_monthly_spend_by_key(session, api_key_hash)
                _cache_put(bucket, spent)
            ceilings[bucket] = float(budget)
            committed[bucket] = spent
            buckets[bucket] = est
            if spent >= budget:
                raise _denied(bucket, spent, float(budget))
            if budget and spent >= budget * BUDGET_WARN_FRACTION:
                _emit_budget_warning(api_key_hash[:12], "api_key", spent, float(budget))

    if not buckets:
        return  # no budget configured on either dimension: nothing to reserve against

    # Decisions for one bucket are serialised in this process (the store itself serialises
    # across processes). committed spend is subtracted into an *effective* ceiling because
    # the store only ever sees in-flight holds. settle_request evicts the committed cache
    # after each real charge, so headroom re-reads from the ledger within ~1s.
    locks = [_bucket_lock(b) for b in sorted(buckets)]
    for lk in locks:
        await lk.acquire()
    try:
        # Refresh under lock: settle_request evicts the committed cache, so a cache hit
        # is provably at-least-as fresh as the last ledger change; a miss re-reads the SUM.
        for b in buckets:
            fresh = _cache_get(b)
            if fresh is None:
                fresh = await (get_monthly_spend(session, owner_id) if b.startswith("owner:")
                               else get_monthly_spend_by_key(session, api_key_hash))
                _cache_put(b, fresh)
            committed[b] = fresh
            if fresh >= ceilings[b]:
                raise _denied(b, fresh, ceilings[b])
        effective = {b: max(0.0, ceilings[b] - committed[b]) for b in buckets}
        store = get_store()
        try:
            ok, hold = await store.reserve(buckets, effective)
        except Exception as exc:  # noqa: BLE001 - store already tried internal fallbacks
            if fail_open():
                logger.warning("spend authority unavailable (%s); allowing request (fail-open)", exc)
                return
            raise HTTPException(
                status_code=503,
                detail={"error": {"code": "spend_authority_unavailable",
                                  "message": "Spend authority is unreachable and fail-closed is enabled",
                                  "param": "budget"}},
            ) from exc
    finally:
        for lk in locks:
            lk.release()

    if not ok:
        # Same verdict check_budget would eventually hand out, one request earlier: the
        # ceiling cannot absorb this request plus what is already in flight. Report the
        # tightest bucket (largest committed+inflight relative to its ceiling).
        held_now = {b: await store.current_held(b) for b in buckets}
        worst = max(buckets, key=lambda b: (committed[b] + held_now[b]) / ceilings[b])
        raise _denied(worst, committed[worst] + held_now[worst], ceilings[worst])

    request.state.spend_hold = hold
    basis = {
        "estimated_usd": est,
        "buckets": {b: {"committed": round(committed[b], 6),
                        "ceiling": ceilings[b]} for b in buckets},
    }
    request.state.spend_basis = basis
    # Starlette builds request.state over this exact dict, so the header middleware can
    # see the decision at http.response.start — before the first byte of a streamed body.
    scope_state = getattr(request, "scope", None)
    if isinstance(scope_state, dict):
        scope_state.setdefault("state", {})["spend_basis"] = basis


async def settle_request(request, actual_cost: Optional[float] = None) -> None:
    """Drop this request's hold once its real cost is committed (or known to be zero).

    Order matters: call this AFTER the SpendRecord commit. The window between removing an
    estimate and the new committed total being read double-counts (false denial), never
    double-spends. Evicting the committed cache here means the next reserve re-reads a SUM
    that includes this request's row.
    """
    hold = getattr(request.state, "spend_hold", None)
    if hold is None or hold.settled:
        return
    hold.settled = True
    try:
        await get_store().release(hold)
    finally:
        for bucket in hold.buckets:
            evict_committed(bucket)
    request.state.spend_hold = None
