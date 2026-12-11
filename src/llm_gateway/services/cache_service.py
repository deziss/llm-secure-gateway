import hashlib
from dataclasses import dataclass
import json
import logging
import math
import os
import re
import time
from collections import Counter
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, Dict, List

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..models import CachedResponse
from ..cache import TTLCache

logger = logging.getLogger(__name__)

# In-memory fallback cache for when Redis is unavailable
_mem_cache = TTLCache(ttl_seconds=3600.0, max_size=512)

# In-memory semantic similarity index:
# List of {"model": str, "prompt": str, "vector": dict, "response": dict, "expires_at": float}
_semantic_index: List[dict] = []

# Redis client (initialized lazily)
_redis_client = None
_redis_healthy = True


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _init_redis():
    """Lazily initialize async Redis client if REDIS_URL is set.

    Uses redis.asyncio so cache lookups never block the event loop. The
    connection pool is lazy — creating the client opens no sockets, so the
    health check happens on first use (fail-open flips _redis_healthy).
    """
    global _redis_client, _redis_healthy
    redis_url = os.getenv("REDIS_URL")
    if not redis_url:
        return None
    try:
        from redis.asyncio import from_url as redis_from_url
        _redis_client = redis_from_url(redis_url, decode_responses=True)
        logger.info("Cache service connected to Redis")
        return _redis_client
    except Exception as exc:
        logger.warning("Redis cache unavailable (%s), using in-memory fallback", exc)
        _redis_healthy = False
        return None


def extract_prompt(messages_or_body) -> str:
    """Extract user prompt text from chat messages or request body."""
    if isinstance(messages_or_body, dict):
        messages = messages_or_body.get("messages", [])
        if not messages and "prompt" in messages_or_body:
            return str(messages_or_body["prompt"]).strip()
    elif isinstance(messages_or_body, list):
        messages = messages_or_body
    elif isinstance(messages_or_body, str):
        return messages_or_body.strip()
    else:
        return ""

    texts = []
    for m in messages:
        if isinstance(m, dict):
            content = m.get("content", "")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        texts.append(part.get("text", ""))
        elif isinstance(m, str):
            texts.append(m)
    return " ".join(texts).strip()


def compute_sparse_embedding(text: str) -> Dict[str, float]:
    """Compute normalized L2 sparse n-gram term vector for cosine similarity matching."""
    if not text:
        return {}
    tokens = re.findall(r"\b\w+\b", text.lower())
    if not tokens:
        return {}

    counts: Counter = Counter(tokens)
    for token in tokens:
        if len(token) >= 3:
            for i in range(len(token) - 2):
                counts[f"_ng_{token[i:i+3]}"] += 0.5

    norm = math.sqrt(sum(v * v for v in counts.values()))
    if norm == 0:
        return {}
    return {k: round(v / norm, 5) for k, v in counts.items()}


def cosine_similarity(vec1: Dict[str, float], vec2: Dict[str, float]) -> float:
    """Compute cosine similarity between two normalized sparse vectors (0.0 to 1.0)."""
    if not vec1 or not vec2:
        return 0.0
    common = set(vec1.keys()) & set(vec2.keys())
    return sum(vec1[k] * vec2[k] for k in common)


def compute_cache_key(model: str, messages: list, temperature: float = 1.0,
                       max_tokens: Optional[int] = None) -> str:
    """Compute a deterministic cache key from request parameters."""
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


KEY_VERSION = "v2"

# Request fields that change the answer. Everything else (stream, stream_options,
# user, metadata, ...) is left out so it does not split the cache.
_KEY_FIELDS = (
    "messages", "prompt", "input", "system", "tools", "tool_choice", "functions", "function_call",
    "parallel_tool_calls", "response_format", "temperature", "top_p", "top_k", "min_p", "seed",
    "stop", "n", "max_tokens", "max_completion_tokens", "presence_penalty", "frequency_penalty",
    "repetition_penalty", "logit_bias", "logprobs", "top_logprobs", "reasoning_effort", "thinking",
    "encoding_format", "dimensions", "modalities", "audio",
)


CACHE_SCOPES = ("project", "key", "shared")
NAMESPACE_HEADER = "x-gateway-cache-namespace"
_NS_RE = re.compile(r"^[A-Za-z0-9._:@/+=-]{1,128}$")


def tenant_scope(owner_id: Optional[str], key_hash: Optional[str] = None,
                 scope: str = "project", namespace: Optional[str] = None) -> str:
    """Cache partition for a request.

    ``project`` (default): one partition per project. ``key``: one per API key
    (a session without a key falls back to its project). ``shared``: one
    partition for everyone, for deliberately public answers. A caller-supplied
    namespace only ever narrows the partition, never widens it.
    """
    if scope == "shared":
        base = "shared"
    elif scope == "key" and key_hash:
        base = f"key:{key_hash}"
    else:
        base = f"owner:{owner_id or 'anonymous'}"
    return f"{base}|ns:{namespace}" if namespace else base


def namespace_from(headers) -> Optional[str]:
    """Sanitized ``X-Gateway-Cache-Namespace`` value, or None."""
    try:
        raw = (headers.get(NAMESPACE_HEADER) or "").strip()
    except Exception:
        return None
    return raw if raw and _NS_RE.match(raw) else None


async def scope_setting(session, config_service) -> str:
    v = str(await config_service.get_setting(session, "CACHE_SCOPE", "project") or "").strip().lower()
    return v if v in CACHE_SCOPES else "project"


def upstream_salt(owner_id: Optional[str], key_hash: Optional[str], scope: str) -> Optional[str]:
    """vLLM ``cache_salt`` for this caller: prefix-cache blocks are reused only
    within the same cache partition. None for the shared scope."""
    if scope == "shared":
        return None
    secret = os.getenv("AUTH_SECRET") or os.getenv("ENCRYPTION_KEY") or "llm-gateway"
    part = tenant_scope(owner_id, key_hash, scope)
    import hmac
    return hmac.new(secret.encode(), f"cache-salt|{part}".encode(), hashlib.sha256).hexdigest()[:32]


def request_cache_key(body: dict, model: str, tenant: str) -> str:
    """Exact-match key: tenant, model and every request field that changes the answer."""
    fields = {k: body[k] for k in _KEY_FIELDS if k in body}
    payload = json.dumps({"v": KEY_VERSION, "tenant": tenant, "model": model, "req": fields},
                         sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def semantic_eligible(body: dict) -> bool:
    """Similarity matching only for plain chat: never tool turns or structured output."""
    if any(body.get(k) for k in ("tools", "functions", "tool_choice", "response_format")):
        return False
    for m in body.get("messages") or []:
        if isinstance(m, dict) and (m.get("role") in ("tool", "function") or m.get("tool_calls")):
            return False
    return True


@dataclass
class CacheLookup:
    """What the store side needs to write the answer under the lookup's key."""
    key: Optional[str] = None
    tenant: Optional[str] = None
    prompt: Optional[str] = None
    hit: Optional[dict] = None
    headers: Optional[dict] = None

    @property
    def active(self) -> bool:
        return self.key is not None


async def lookup(body, model: Optional[str], owner_id: Optional[str], session, config_service, *,
                 key_hash: Optional[str] = None, namespace: Optional[str] = None) -> CacheLookup:
    """Exact then semantic lookup, scoped to the caller's partition (``CACHE_SCOPE``).

    Call it only after auth, model permission and input guardrails have passed.
    """
    exact_on = str(await config_service.get_setting(session, "ENABLE_EXACT_CACHE", "false")).lower() == "true"
    sem_on = str(await config_service.get_setting(session, "ENABLE_SEMANTIC_CACHE", "false")).lower() == "true"
    if not (exact_on or sem_on) or not isinstance(body, dict) or not is_cacheable(body):
        return CacheLookup()
    tenant = tenant_scope(owner_id, key_hash, await scope_setting(session, config_service), namespace)
    m = model or "unknown"
    out = CacheLookup(key=request_cache_key(body, m, tenant), tenant=tenant)
    if exact_on:
        hit = await get_cached(out.key, session)
        if hit:
            out.hit, out.headers = hit, {"X-Cache": "HIT"}
            return out
    if sem_on and semantic_eligible(body):
        out.prompt = extract_prompt(body) or None
        if out.prompt:
            try:
                threshold = float(await config_service.get_setting(session, "SEMANTIC_CACHE_THRESHOLD", "0.85"))
            except (ValueError, TypeError):
                threshold = 0.85
            res = await get_semantic_cached(m, out.prompt, threshold=threshold, session=session, tenant=tenant)
            if res:
                out.hit = res[0]
                out.headers = {"X-Cache": "SEMANTIC-HIT", "X-Cache-Similarity": str(res[1])}
    return out


def is_cacheable(body: dict) -> bool:
    """Determine if a request is cacheable (non-streaming, deterministic)."""
    if not isinstance(body, dict):
        return False
    # Don't cache streaming requests
    if body.get("stream", False):
        return False
    # Only cache with temperature <= 0.1 (deterministic)
    temp = body.get("temperature", 1.0)
    if temp is not None and temp > 0.1:
        return False
    return True


async def get_cached(cache_key: str, session: Optional[AsyncSession] = None) -> Optional[dict]:
    """Try to retrieve a cached response by exact match key."""
    # 1. Try Redis
    global _redis_client, _redis_healthy
    if _redis_client is None and _redis_healthy:
        _init_redis()
    if _redis_client and _redis_healthy:
        try:
            data = await _redis_client.get(f"llmcache:{cache_key}")
            if data:
                logger.info("Cache HIT (Redis): %s", cache_key[:16])
                return json.loads(data)
        except Exception:
            _redis_healthy = False

    # 2. Try in-memory
    hit, val = _mem_cache.get(cache_key)
    if hit:
        logger.info("Cache HIT (memory): %s", cache_key[:16])
        return val

    # 3. Try DB
    if session:
        try:
            result = await session.execute(
                select(CachedResponse).where(
                    CachedResponse.cache_key == cache_key,
                    CachedResponse.expires_at > _utcnow(),
                )
            )
            entry = result.scalars().first()
            if entry:
                logger.info("Cache HIT (DB): %s", cache_key[:16])
                entry.hit_count += 1
                session.add(entry)
                resp = json.loads(entry.response_json)
                _mem_cache.set(cache_key, resp)
                return resp
        except Exception as exc:
            logger.warning("DB cache lookup failed: %s", exc)

    return None


def store_semantic_cache(
    model: str, prompt: str, response: dict, ttl_seconds: int = 3600, tenant: Optional[str] = None
) -> None:
    """Index prompt and response for semantic similarity lookups."""
    if not prompt or not response:
        return
    vec = compute_sparse_embedding(prompt)
    if not vec:
        return

    now = time.time()
    global _semantic_index
    _semantic_index = [e for e in _semantic_index if e["expires_at"] > now]

    _semantic_index.append({
        "tenant": tenant,
        "model": model,
        "prompt": prompt,
        "vector": vec,
        "response": response,
        "expires_at": now + ttl_seconds,
    })
    if len(_semantic_index) > 500:
        _semantic_index.pop(0)


async def get_semantic_cached(
    model: str, prompt: str, threshold: float = 0.85, session: Optional[AsyncSession] = None,
    tenant: Optional[str] = None,
) -> Optional[Tuple[dict, float]]:
    """Semantic cache lookup using Cosine Similarity threshold against previously cached prompts.

    Returns (response, similarity_score) if similarity >= threshold, else None.
    """
    if not prompt:
        return None

    query_vec = compute_sparse_embedding(prompt)
    if not query_vec:
        return None

    now = time.time()
    best_match = None
    best_sim = 0.0

    for entry in _semantic_index:
        if entry["model"] != model or entry.get("tenant") != tenant:
            continue
        if entry["expires_at"] <= now:
            continue
        sim = cosine_similarity(query_vec, entry["vector"])
        if sim > best_sim:
            best_sim = sim
            best_match = entry["response"]

    if best_match and best_sim >= threshold:
        logger.info("Semantic Cache HIT: similarity=%.3f >= %.2f for model '%s'", best_sim, threshold, model)
        return best_match, round(best_sim, 3)

    return None


async def store_cached(
    cache_key: str, response: dict, model: str,
    input_tokens: int = 0, output_tokens: int = 0,
    ttl_seconds: int = 3600,
    session: Optional[AsyncSession] = None,
    prompt: Optional[str] = None,
    tenant: Optional[str] = None,
) -> None:
    """Store a response in all available cache tiers (Exact + Semantic)."""
    response_json = json.dumps(response, separators=(",", ":"))

    # 1. Redis
    global _redis_client, _redis_healthy
    if _redis_client and _redis_healthy:
        try:
            await _redis_client.setex(f"llmcache:{cache_key}", ttl_seconds, response_json)
        except Exception:
            _redis_healthy = False

    # 2. In-memory exact
    _mem_cache.set(cache_key, response, ttl=float(ttl_seconds))

    # 3. Semantic similarity index
    if prompt:
        store_semantic_cache(model, prompt, response, ttl_seconds, tenant=tenant)

    # 4. DB (for persistence across restarts)
    if session:
        try:
            entry = CachedResponse(
                cache_key=cache_key,
                model=model,
                response_json=response_json,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                expires_at=_utcnow() + timedelta(seconds=ttl_seconds),
            )
            await session.merge(entry)
        except Exception as exc:
            logger.warning("DB cache store failed: %s", exc)


# ── purge ────────────────────────────────────────────────────────────────

class _LocalCaches:
    """Cache-bus target: a purge on one replica clears every replica's local tiers."""

    def clear(self) -> None:
        _mem_cache.clear()
        _semantic_index.clear()

    def invalidate(self, _key: str) -> None:
        self.clear()


BUS_NAME = "response.cache"
_local_caches = _LocalCaches()
try:
    from .. import cache_bus as _cache_bus

    _cache_bus.register(BUS_NAME, _local_caches)
except Exception:  # pragma: no cover - bus is optional
    _cache_bus = None


async def purge(session: Optional[AsyncSession] = None) -> dict:
    """Delete every cached response: Redis, this replica's memory, the DB table.

    Other replicas drop their in-memory copies through the cache bus.
    """
    counts = {"memory": len(_semantic_index), "redis": 0, "db": 0}
    _local_caches.clear()
    if _cache_bus is not None:
        _cache_bus.publish_invalidation(BUS_NAME, None)
    if _redis_client is None and _redis_healthy:
        _init_redis()
    if _redis_client and _redis_healthy:
        try:
            batch = []
            async for k in _redis_client.scan_iter(match="llmcache:*", count=500):
                batch.append(k)
                if len(batch) >= 500:
                    counts["redis"] += await _redis_client.delete(*batch)
                    batch = []
            if batch:
                counts["redis"] += await _redis_client.delete(*batch)
        except Exception as exc:
            logger.warning("Redis cache purge failed: %s", exc)
    if session is not None:
        from sqlalchemy import delete
        res = await session.execute(delete(CachedResponse))
        await session.commit()
        counts["db"] = res.rowcount or 0
    logger.info("Response cache purged: %s", counts)
    return counts


VERSION_SETTING = "CACHE_KEY_VERSION"


async def purge_if_key_changed(session: AsyncSession) -> Optional[dict]:
    """On upgrade: drop entries written under an older key format, once.

    They can never be hit again, so they only take space until they expire.
    """
    from ..models import SystemSetting

    row = (await session.execute(select(SystemSetting).where(SystemSetting.key == VERSION_SETTING))).scalars().first()
    if row is not None and row.value == KEY_VERSION:
        return None
    counts = await purge(session)
    if row is None:
        session.add(SystemSetting(key=VERSION_SETTING, value=KEY_VERSION))
    else:
        row.value = KEY_VERSION
        session.add(row)
    await session.commit()
    return counts
