"""Intelligent Model Optimization (`AI Cost & Capacity Optimizer`).

Selects the optimal ``(backend, model)`` pair for an incoming LLM request by:
1. Enumerating permitted, healthy, non-quarantined ``(backend, model)`` pairs.
2. Enforcing hard constraints:
   - context window capacity (text + multimodal token estimate + output reserve)
   - tool-calling support (when ``tools`` / ``functions`` / tool calls are present)
   - vision support (when image parts are present)
   - remaining tenant budget (excluding paid options that would exceed
     ``remaining_budget_usd`` when cheaper or ``$0.00`` local options exist)
3. Scoring surviving candidates across four normalized dimensions in ``[0, 1]``:
   - cost (via ``routing.cost_aware`` / pricing catalog / local ``$0.00``)
   - latency (via ``LiveStats`` / backend EWMA latency)
   - quality (via ``routing.complexity`` match + ``quality_tier`` 1–5)
   - capacity headroom (via ``kv_cache_pct`` + queue depth)
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from .. import cache_bus
from ..cache import TTLCache
from .complexity import ComplexityTier, classify_complexity, resolve_complexity_model
from .cost_aware import (
    _backend_provider,
    _cost_usd,
    _is_local,
    _lookup_pricing,
    get_pricing_map,
)
from .gpu_aware import QUEUE_FULL_AT, SATURATED_KV, _match_server_stat

logger = logging.getLogger(__name__)

OPTIMIZER_POLICY_SETTING_KEY = "OPTIMIZER_POLICY_JSON"
OPTIMIZER_POLICY_CACHE_BUS_NAME = "optimizer.policy"
OPTIMIZER_HEADER = "X-Gateway-Optimizer"

_POLICY_DB_TIMEOUT_S = 0.25
_DEFAULT_EST_OUTPUT_TOKENS = 512
_LAT_BAD_AT_S = 5.0
_NEUTRAL_SCORE = 0.5
_HEALTHY_STATUSES = frozenset({None, "ok", "unsupported", "disabled"})
_AUTO_MODEL_ALIASES = frozenset({"", "auto", "smart-route", "auto-router", "optimizer", "optimal", "*"})

_policy_cache = TTLCache(ttl_seconds=30.0, max_size=64)
cache_bus.register(OPTIMIZER_POLICY_CACHE_BUS_NAME, _policy_cache)


def invalidate_optimizer_policy(key: Optional[str] = None) -> None:
    """Clear the cached OptimizerPolicy locally and broadcast across replicas."""
    if key is None:
        _policy_cache.clear()
    else:
        _policy_cache.invalidate(key)
    cache_bus.publish_invalidation(OPTIMIZER_POLICY_CACHE_BUS_NAME, key)


class OptimizerWeights(BaseModel):
    """Multi-objective optimization weights across cost, latency, quality, capacity."""

    w_cost: float = 0.25
    w_latency: float = 0.25
    w_quality: float = 0.30
    w_capacity: float = 0.20

    @model_validator(mode="after")
    def _validate_weights(self) -> "OptimizerWeights":
        for name in ("w_cost", "w_latency", "w_quality", "w_capacity"):
            val = getattr(self, name)
            if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(val):
                raise ValueError(f"{name} must be a finite number")
            if val < 0.0:
                raise ValueError(f"{name} must be >= 0")
        total = self.w_cost + self.w_latency + self.w_quality + self.w_capacity
        if total <= 0.0:
            raise ValueError("At least one weight must be > 0")
        return self

    def normalized(self) -> "OptimizerWeights":
        total = self.w_cost + self.w_latency + self.w_quality + self.w_capacity
        return OptimizerWeights(
            w_cost=self.w_cost / total,
            w_latency=self.w_latency / total,
            w_quality=self.w_quality / total,
            w_capacity=self.w_capacity / total,
        )


PRESET_WEIGHTS: Dict[str, OptimizerWeights] = {
    "balanced": OptimizerWeights(w_cost=0.25, w_latency=0.25, w_quality=0.30, w_capacity=0.20),
    "cost_first": OptimizerWeights(w_cost=0.70, w_latency=0.10, w_quality=0.10, w_capacity=0.10),
    "latency_first": OptimizerWeights(w_cost=0.10, w_latency=0.70, w_quality=0.10, w_capacity=0.10),
    "quality_first": OptimizerWeights(w_cost=0.10, w_latency=0.10, w_quality=0.70, w_capacity=0.10),
}
VALID_PRESETS = frozenset(set(PRESET_WEIGHTS.keys()) | {"custom"})


class ModelMetadata(BaseModel):
    """Per-model capability and quality metadata used for constraints & scoring."""

    quality_tier: int = Field(default=3, ge=1, le=5)
    max_context_tokens: Optional[int] = Field(default=None, gt=0)
    supports_tools: bool = True
    supports_vision: bool = True


class ProjectOptimizerOverride(BaseModel):
    """Per-project (owner_id) override merged on top of global OptimizerPolicy."""

    enabled: Optional[bool] = None
    preset: Optional[str] = None
    weights: Optional[OptimizerWeights] = None
    allowed_models: Optional[List[str]] = None
    excluded_models: Optional[List[str]] = None
    max_cost_per_request_usd: Optional[float] = Field(default=None, ge=0.0)
    budget_ceiling_steering: Optional[bool] = None
    model_metadata: Dict[str, ModelMetadata] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _coerce_flat_weights(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        weight_keys = ("w_cost", "w_latency", "w_quality", "w_capacity")
        if any(k in out for k in weight_keys) and "weights" not in out:
            out["weights"] = {k: out.pop(k) for k in weight_keys if k in out}
        return out

    @model_validator(mode="after")
    def _validate_preset(self) -> "ProjectOptimizerOverride":
        if self.preset is not None:
            p = self.preset.strip().lower()
            if p not in VALID_PRESETS:
                raise ValueError(f"Invalid preset '{self.preset}'; must be one of {sorted(VALID_PRESETS)}")
            self.preset = p
            if p == "custom" and self.weights is None:
                raise ValueError("weights must be provided when preset is 'custom'")
        return self


class OptimizerPolicy(BaseModel):
    """Global optimizer policy persisted in SystemSetting(key='OPTIMIZER_POLICY_JSON')."""

    enabled: bool = True
    preset: str = "balanced"
    weights: OptimizerWeights = Field(default_factory=lambda: PRESET_WEIGHTS["balanced"].model_copy())
    budget_ceiling_steering: bool = True
    max_cost_per_request_usd: Optional[float] = Field(default=None, ge=0.0)
    allowed_models: Optional[List[str]] = None
    excluded_models: List[str] = Field(default_factory=list)
    model_metadata: Dict[str, ModelMetadata] = Field(default_factory=dict)
    project_overrides: Dict[str, ProjectOptimizerOverride] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _coerce_flat_weights_and_preset(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        weight_keys = ("w_cost", "w_latency", "w_quality", "w_capacity")
        if any(k in out for k in weight_keys) and "weights" not in out:
            w_dict = {k: out.pop(k) for k in weight_keys if k in out}
            base = PRESET_WEIGHTS["balanced"].model_dump()
            base.update(w_dict)
            out["weights"] = base
            if "preset" not in out:
                out["preset"] = "custom"
        elif "weights" in out and "preset" not in out:
            out["preset"] = "custom"
        return out

    @model_validator(mode="after")
    def _validate_policy(self) -> "OptimizerPolicy":
        p = (self.preset or "balanced").strip().lower()
        if p not in VALID_PRESETS:
            raise ValueError(f"Invalid preset '{self.preset}'; must be one of {sorted(VALID_PRESETS)}")
        self.preset = p
        if p in PRESET_WEIGHTS and "weights" not in self.model_fields_set:
            self.weights = PRESET_WEIGHTS[p].model_copy()
        return self

    def effective_weights(self) -> OptimizerWeights:
        if self.preset in PRESET_WEIGHTS:
            return PRESET_WEIGHTS[self.preset].model_copy()
        return self.weights.model_copy()

    def resolve_for_project(self, owner_id: Optional[str]) -> "OptimizerPolicy":
        """Return an OptimizerPolicy with any project override for ``owner_id`` merged."""
        if not owner_id or owner_id not in self.project_overrides:
            return self
        ovr = self.project_overrides[owner_id]
        merged_meta = {**self.model_metadata, **ovr.model_metadata}
        preset = ovr.preset if ovr.preset is not None else self.preset
        if ovr.weights is not None:
            weights = ovr.weights.model_copy()
            if ovr.preset is None:
                preset = "custom"
        elif preset in PRESET_WEIGHTS:
            weights = PRESET_WEIGHTS[preset].model_copy()
        else:
            weights = self.weights.model_copy()

        return OptimizerPolicy(
            enabled=ovr.enabled if ovr.enabled is not None else self.enabled,
            preset=preset,
            weights=weights,
            budget_ceiling_steering=(
                ovr.budget_ceiling_steering
                if ovr.budget_ceiling_steering is not None
                else self.budget_ceiling_steering
            ),
            max_cost_per_request_usd=(
                ovr.max_cost_per_request_usd
                if ovr.max_cost_per_request_usd is not None
                else self.max_cost_per_request_usd
            ),
            allowed_models=ovr.allowed_models if ovr.allowed_models is not None else self.allowed_models,
            excluded_models=(
                list(ovr.excluded_models)
                if ovr.excluded_models is not None
                else list(self.excluded_models)
            ),
            model_metadata=merged_meta,
            project_overrides={},
        )


async def _fetch_policy_json(session: AsyncSession) -> Optional[str]:
    from sqlmodel import select
    from ..models import SystemSetting

    res = await session.execute(
        select(SystemSetting).where(SystemSetting.key == OPTIMIZER_POLICY_SETTING_KEY)
    )
    row = res.scalars().first()
    return row.value if row is not None else None


async def load_optimizer_policy(
    session: Optional[AsyncSession],
    owner_id: Optional[str] = None,
) -> OptimizerPolicy:
    """Load the TTL-cached OptimizerPolicy (with optional per-project override)."""
    hit, cached = _policy_cache.get("global")
    if hit and isinstance(cached, OptimizerPolicy):
        return cached.resolve_for_project(owner_id)

    policy = OptimizerPolicy()
    use_cache = isinstance(session, AsyncSession)
    if session is not None:
        try:
            raw = await asyncio.wait_for(_fetch_policy_json(session), timeout=_POLICY_DB_TIMEOUT_S)
            if raw:
                policy = OptimizerPolicy.model_validate(json.loads(raw))
        except asyncio.TimeoutError:
            logger.debug("model_optimizer: policy load timed out; using default")
            use_cache = False
        except Exception as exc:
            logger.debug("model_optimizer: policy load failed (%s); using default", exc)
            use_cache = False
    if use_cache:
        _policy_cache.set("global", policy)
    return policy.resolve_for_project(owner_id)


async def save_optimizer_policy(session: AsyncSession, policy: OptimizerPolicy) -> OptimizerPolicy:
    """Persist ``OptimizerPolicy`` to ``SystemSetting`` and invalidate replica caches."""
    from sqlmodel import select
    from ..models import SystemSetting, _utcnow

    validated = OptimizerPolicy.model_validate(policy.model_dump())
    serialized = validated.model_dump_json()

    res = await session.execute(
        select(SystemSetting).where(SystemSetting.key == OPTIMIZER_POLICY_SETTING_KEY)
    )
    row = res.scalars().first()
    if row is None:
        session.add(SystemSetting(key=OPTIMIZER_POLICY_SETTING_KEY, value=serialized))
    else:
        row.value = serialized
        row.updated_at = _utcnow()
        session.add(row)
    await session.commit()

    invalidate_optimizer_policy()
    _policy_cache.set("global", validated)
    return validated


# ---------------------------------------------------------------------------
# Prompt token estimation & capability requirement extraction
# ---------------------------------------------------------------------------

def _approx_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4.0))


def _estimate_image_part_tokens(part: dict) -> int:
    """Estimate vision token overhead for OpenAI / Anthropic image content parts."""
    iu = part.get("image_url")
    detail = None
    if isinstance(iu, dict):
        detail = str(iu.get("detail") or "").lower()
    if detail == "low":
        return 85
    return 512


def _estimate_content_tokens(content: Any) -> int:
    """Estimate tokens for string or multimodal list content."""
    if content is None:
        return 0
    if isinstance(content, str):
        return _approx_text_tokens(content)
    if isinstance(content, dict):
        ptype = str(content.get("type") or "").lower()
        if ptype in ("image_url", "image", "input_image") or "image_url" in content:
            return _estimate_image_part_tokens(content)
        if ptype in ("input_audio", "audio"):
            return 256
        if isinstance(content.get("text"), str):
            return _approx_text_tokens(content["text"])
        if "content" in content:
            return _estimate_content_tokens(content["content"])
        return _approx_text_tokens(json.dumps(content, default=str))
    if isinstance(content, (list, tuple)):
        return sum(_estimate_content_tokens(part) for part in content)
    return _approx_text_tokens(str(content))


def estimate_prompt_tokens(body: Any) -> int:
    """Estimate prompt/input tokens from a chat/completions/responses body.

    Handles plain text messages, OpenAI & Anthropic multimodal content lists
    (text + images + audio + tool_use/tool_result), system prompts, and tool schemas.
    """
    if body is None:
        return 0
    if isinstance(body, str):
        return _approx_text_tokens(body)
    if not isinstance(body, dict):
        return _approx_text_tokens(str(body))

    total = 0

    if body.get("system") is not None:
        total += _estimate_content_tokens(body.get("system"))

    messages = body.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict):
                total += _approx_text_tokens(str(msg))
                continue
            total += 4  # per-message framing overhead
            total += _estimate_content_tokens(msg.get("content"))
            if msg.get("tool_calls"):
                total += _approx_text_tokens(json.dumps(msg["tool_calls"], default=str))
            if msg.get("function_call"):
                total += _approx_text_tokens(json.dumps(msg["function_call"], default=str))

    if body.get("prompt") is not None:
        total += _estimate_content_tokens(body.get("prompt"))

    if body.get("input") is not None:
        inp = body.get("input")
        if isinstance(inp, list):
            for item in inp:
                if isinstance(item, dict) and "content" in item:
                    total += 4 + _estimate_content_tokens(item.get("content"))
                else:
                    total += _estimate_content_tokens(item)
        else:
            total += _estimate_content_tokens(inp)

    for tool_key in ("tools", "functions"):
        if body.get(tool_key):
            total += _approx_text_tokens(json.dumps(body[tool_key], default=str))

    return total


def _requested_output_tokens(body: Any) -> int:
    if not isinstance(body, dict):
        return 0
    for key in ("max_completion_tokens", "max_tokens", "max_output_tokens"):
        val = body.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return 0


def _extract_requirements(body: Any) -> Tuple[bool, bool]:
    """Return ``(requires_tools, requires_vision)`` inferred from request body."""
    if not isinstance(body, dict):
        return False, False

    requires_tools = bool(body.get("tools") or body.get("functions"))
    tool_choice = body.get("tool_choice")
    if tool_choice is not None and str(tool_choice).lower() != "none":
        requires_tools = True

    requires_vision = False

    def _scan_parts(content: Any) -> None:
        nonlocal requires_tools, requires_vision
        if isinstance(content, dict):
            ptype = str(content.get("type") or "").lower()
            if ptype in ("image_url", "image", "input_image") or "image_url" in content:
                requires_vision = True
            elif ptype in ("tool_use", "tool_result"):
                requires_tools = True
            if "content" in content:
                _scan_parts(content["content"])
        elif isinstance(content, (list, tuple)):
            for item in content:
                _scan_parts(item)

    for key in ("messages", "input"):
        seq = body.get(key)
        if isinstance(seq, list):
            for msg in seq:
                if not isinstance(msg, dict):
                    continue
                if msg.get("role") == "tool" or msg.get("tool_calls") or msg.get("function_call"):
                    requires_tools = True
                _scan_parts(msg.get("content"))

    return requires_tools, requires_vision


# ---------------------------------------------------------------------------
# Metadata, Pricing, Health, Budget & Scoring Helpers
# ---------------------------------------------------------------------------

def _clean_model_name(model: str) -> str:
    return model.split("/", 1)[1] if "/" in model else model


def _infer_quality_tier(model: str) -> int:
    m = model.lower()
    if any(tok in m for tok in ("opus", "o1", "o3", "gpt-5", "405b", "sonnet-4", "claude-3-5-sonnet", "gpt-4o", "gpt-4.1", "gemini-2.5-pro")):
        if any(tok in m for tok in ("mini", "nano", "haiku", "flash")):
            return 2
        return 5 if any(tok in m for tok in ("opus", "o1", "o3", "gpt-5", "405b", "sonnet-4")) else 4
    if any(tok in m for tok in ("70b", "72b", "32b", "pro", "sonnet", "large")):
        return 4
    if any(tok in m for tok in ("mini", "haiku", "flash", "nano", "8b", "7b", "3b", "1b", "small", "lite")):
        return 2
    return 3


def _resolve_model_metadata(
    backend: Any,
    model: str,
    policy: OptimizerPolicy,
) -> ModelMetadata:
    """Resolve model metadata from policy overrides -> backend options -> community dataset."""
    clean = _clean_model_name(model)
    bname = getattr(backend, "name", "") or ""
    meta_map = policy.model_metadata or {}

    explicit: Optional[ModelMetadata] = None
    for candidate_key in (f"{bname}/{model}", f"{bname}/{clean}", model, clean):
        if candidate_key in meta_map:
            explicit = meta_map[candidate_key]
            break
    if explicit is None:
        lower_map = {k.lower(): v for k, v in meta_map.items()}
        for candidate_key in (f"{bname}/{model}".lower(), f"{bname}/{clean}".lower(), model.lower(), clean.lower()):
            if candidate_key in lower_map:
                explicit = lower_map[candidate_key]
                break

    if explicit is not None:
        return explicit

    max_ctx: Optional[int] = None
    supports_vision = True
    supports_tools = True

    opts = getattr(backend, "model_options", None)
    if isinstance(opts, dict):
        m_opts = opts.get(model) or opts.get(clean)
        if isinstance(m_opts, dict):
            raw_ctx = m_opts.get("max_context")
            if isinstance(raw_ctx, int) and raw_ctx > 0:
                max_ctx = raw_ctx
            if m_opts.get("text_only") is True:
                supports_vision = False
            if isinstance(m_opts.get("supports_tools"), bool):
                supports_tools = m_opts["supports_tools"]
            if isinstance(m_opts.get("supports_vision"), bool):
                supports_vision = m_opts["supports_vision"]

    try:
        from ..services import model_metadata_service as mms

        if max_ctx is None:
            cw = mms.get_model_context_window(model) or mms.get_model_context_window(clean)
            if isinstance(cw, dict) and isinstance(cw.get("context"), int) and cw["context"] > 0:
                max_ctx = cw["context"]
        if supports_vision:
            # Only flips False when explicitly documented as text-only in dataset
            supports_vision = mms.model_accepts_images(clean)
    except Exception:
        pass

    return ModelMetadata(
        quality_tier=_infer_quality_tier(clean),
        max_context_tokens=max_ctx,
        supports_tools=supports_tools,
        supports_vision=supports_vision,
    )


def _estimate_candidate_cost_usd(
    backend: Any,
    model: str,
    pricing_map: dict,
    est_in: float,
    est_out: float,
) -> Optional[float]:
    provider = _backend_provider(backend)
    clean = _clean_model_name(model)
    pricing = _lookup_pricing(pricing_map, model, provider) or _lookup_pricing(pricing_map, clean, provider)

    if pricing is not None:
        return round(_cost_usd(pricing, est_in, est_out), 8)
    if _is_local(provider):
        return 0.0

    try:
        from ..services.pricing_catalog import lookup_catalog_rate
        from ..services.spend_service import DEFAULT_PRICING

        for cand in (model, clean):
            if cand in DEFAULT_PRICING:
                entry = DEFAULT_PRICING[cand]
                in_1m = float(entry.get("input_per_1m", entry.get("input", 0.0) * 1000.0))
                out_1m = float(entry.get("output_per_1m", entry.get("output", 0.0) * 1000.0))
                return round(_cost_usd((in_1m, out_1m), est_in, est_out), 8)

        cat = lookup_catalog_rate(clean, provider)
        if cat:
            return round(
                _cost_usd(
                    (float(cat["input_cost_per_1m"]), float(cat["output_cost_per_1m"])),
                    est_in,
                    est_out,
                ),
                8,
            )
    except Exception:
        pass

    return None


def _is_circuit_open_for_backend(backend: Any) -> bool:
    try:
        import time
        from ..proxy_helpers import _get_all_urls, get_circuit_breaker

        breaker = get_circuit_breaker()
        urls = _get_all_urls(backend)
        if not urls:
            return False
        now = time.time()
        for url in urls:
            c = breaker._circuits.get(url)
            if not c or c.get("state") != "open" or (now - c.get("last_failure", 0.0)) > breaker.RECOVERY_TIMEOUT:
                return False
        return True
    except Exception:
        return False


def _is_backend_healthy(
    backend: Any,
    snapshot: Dict[str, Any],
    is_circuit_open_fn: Optional[Callable[[Any], bool]] = None,
) -> Tuple[bool, str]:
    stat = _match_server_stat(backend, snapshot)
    if stat is not None:
        status = stat.get("status")
        if status not in _HEALTHY_STATUSES:
            return False, f"unhealthy:{status}"
    circuit_open = (
        is_circuit_open_fn(backend)
        if is_circuit_open_fn is not None
        else _is_circuit_open_for_backend(backend)
    )
    if circuit_open:
        return False, "circuit_open"
    return True, "ok"


def _is_candidate_quarantined(
    backend_name: str,
    model: str,
    is_quarantined_fn: Optional[Callable[[str, str], bool]] = None,
) -> bool:
    clean = _clean_model_name(model)
    if is_quarantined_fn is not None:
        return bool(is_quarantined_fn(backend_name, model) or is_quarantined_fn(backend_name, clean))
    try:
        from ..proxy_helpers import is_model_quarantined

        return bool(is_model_quarantined(backend_name, model) or is_model_quarantined(backend_name, clean))
    except Exception:
        return False


def _perm_allows_pair(
    perms: Optional[Dict[str, List[List[str]]]],
    backend_name: str,
    model: str,
) -> bool:
    if perms is None:
        return True
    model_lists = perms.get(backend_name)
    if not model_lists:
        return False
    clean = _clean_model_name(model)
    return any(("*" in ms) or (model in ms) or (clean in ms) for ms in model_lists)


def _live_stats_lookup(
    live_stats: Any,
    backend_name: str,
    model: str,
) -> Tuple[Optional[float], int]:
    """Extract ``(ttft_p50_s, inflight)`` for ``(backend_name, model)`` from LiveStats."""
    if live_stats is None or not hasattr(live_stats, "snapshot"):
        return None, 0
    try:
        rows = live_stats.snapshot()
    except Exception:
        return None, 0
    if not isinstance(rows, list):
        return None, 0

    clean = _clean_model_name(model)
    matched_lat: Optional[float] = None
    inflight_total = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("server") != backend_name:
            continue
        inflight_total += int(row.get("waiting") or 0) + int(row.get("generating") or 0)
        row_model = row.get("model")
        if row_model in (model, clean):
            ttft_ms = row.get("ttft_p50_ms")
            if isinstance(ttft_ms, (int, float)) and ttft_ms >= 0:
                matched_lat = float(ttft_ms) / 1000.0
    return matched_lat, inflight_total


async def _compute_remaining_budget_usd(
    session: AsyncSession,
    owner_id: Optional[str],
    api_key_hash: Optional[str],
) -> Optional[float]:
    from ..services import spend_service

    remaining_candidates: List[float] = []
    if owner_id and owner_id != "anonymous":
        try:
            budget = await spend_service.get_owner_budget(session, owner_id)
            if budget is not None:
                spent = await spend_service.get_monthly_spend(session, owner_id)
                remaining_candidates.append(max(0.0, float(budget) - float(spent)))
        except Exception as exc:
            logger.debug("model_optimizer: owner budget lookup failed: %s", exc)

    if api_key_hash:
        try:
            key_budget = await spend_service.get_key_budget(session, api_key_hash)
            if key_budget is not None:
                key_spent = await spend_service.get_monthly_spend_by_key(session, api_key_hash)
                remaining_candidates.append(max(0.0, float(key_budget) - float(key_spent)))
        except Exception as exc:
            logger.debug("model_optimizer: key budget lookup failed: %s", exc)

    return min(remaining_candidates) if remaining_candidates else None


def _quality_score(quality_tier: int, complexity: ComplexityTier) -> float:
    tier = max(1, min(5, int(quality_tier)))
    tier_norm = (tier - 1) / 4.0
    required_tier = {
        ComplexityTier.TIER_1_FAST: 1,
        ComplexityTier.TIER_2_STANDARD: 3,
        ComplexityTier.TIER_3_REASONING: 4,
    }[complexity]
    if tier >= required_tier:
        complexity_match = 1.0
    else:
        complexity_match = max(0.0, 1.0 - 0.35 * (required_tier - tier))
    return round(0.65 * tier_norm + 0.35 * complexity_match, 6)


def _capacity_score(kv_cache_pct: Optional[float], queue_depth: int) -> float:
    queue_headroom = 1.0 - min(1.0, max(0.0, float(queue_depth)) / QUEUE_FULL_AT)
    if kv_cache_pct is not None:
        kv_clamped = max(0.0, min(100.0, float(kv_cache_pct)))
        kv_headroom = 1.0 - (kv_clamped / 100.0)
        score = 0.60 * kv_headroom + 0.40 * queue_headroom
        if kv_clamped >= SATURATED_KV:
            score *= 0.5
        return round(score, 6)
    return round(0.60 * 0.70 + 0.40 * queue_headroom, 6)


# ---------------------------------------------------------------------------
# Result dataclasses & header formatting
# ---------------------------------------------------------------------------

@dataclass
class CandidateEvaluation:
    """Evaluation outcome (scored or excluded) for one ``(backend, model)`` pair."""

    backend: Any
    backend_name: str
    model: str
    excluded: bool = False
    exclusion_reason: Optional[str] = None
    estimated_cost_usd: Optional[float] = None
    avg_latency_s: Optional[float] = None
    kv_cache_pct: Optional[float] = None
    queue_depth: int = 0
    quality_tier: int = 3
    max_context_tokens: Optional[int] = None
    supports_tools: bool = True
    supports_vision: bool = True
    cost_score: float = 0.0
    latency_score: float = 0.0
    quality_score: float = 0.0
    capacity_score: float = 0.0
    total_score: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "backend": self.backend_name,
            "model": self.model,
            "excluded": self.excluded,
            "exclusion_reason": self.exclusion_reason,
            "estimated_cost_usd": self.estimated_cost_usd,
            "avg_latency_s": round(self.avg_latency_s, 4) if self.avg_latency_s is not None else None,
            "kv_cache_pct": round(self.kv_cache_pct, 1) if self.kv_cache_pct is not None else None,
            "queue_depth": self.queue_depth,
            "quality_tier": self.quality_tier,
            "max_context_tokens": self.max_context_tokens,
            "supports_tools": self.supports_tools,
            "supports_vision": self.supports_vision,
            "scores": {
                "cost": round(self.cost_score, 4),
                "latency": round(self.latency_score, 4),
                "quality": round(self.quality_score, 4),
                "capacity": round(self.capacity_score, 4),
            },
            "total_score": round(self.total_score, 4),
        }


@dataclass
class OptimizationResult:
    """Winning ``(backend, model)`` selection and full candidate breakdown."""

    backend: Optional[Any]
    backend_name: str
    model: str
    preset: str
    weights: OptimizerWeights
    complexity_tier: str
    estimated_prompt_tokens: int
    estimated_cost_usd: Optional[float]
    remaining_budget_usd: Optional[float]
    total_score: float
    scores: Dict[str, float]
    candidates: List[CandidateEvaluation] = field(default_factory=list)
    excluded: List[CandidateEvaluation] = field(default_factory=list)
    requires_tools: bool = False
    requires_vision: bool = False
    reason: str = ""


def format_optimizer_header(result: OptimizationResult) -> str:
    """Format a safe, compact ``X-Gateway-Optimizer`` diagnostic header string."""
    if not result.model and not result.backend_name:
        return f"none; preset={result.preset}; complexity={result.complexity_tier}"
    cost_str = f"${result.estimated_cost_usd:.6f}" if result.estimated_cost_usd is not None else "unknown"
    safe_model = str(result.model).replace("\r", "").replace("\n", "").replace(";", "_")
    safe_backend = str(result.backend_name).replace("\r", "").replace("\n", "").replace(";", "_")
    safe_preset = str(result.preset).replace("\r", "").replace("\n", "").replace(";", "_")
    return (
        f"model={safe_model}; backend={safe_backend}; preset={safe_preset}; "
        f"complexity={result.complexity_tier}; score={result.total_score:.4f}; cost={cost_str}"
    )


# ---------------------------------------------------------------------------
# Main selection entry point
# ---------------------------------------------------------------------------

def _resolve_effective_weights(
    policy: OptimizerPolicy,
    preset_override: Optional[str],
    weights_override: Optional[OptimizerWeights | Dict[str, float] | Tuple[float, float, float, float]],
) -> Tuple[str, OptimizerWeights]:
    if weights_override is not None:
        if isinstance(weights_override, OptimizerWeights):
            w = weights_override.model_copy()
        elif isinstance(weights_override, dict):
            w = OptimizerWeights.model_validate(weights_override)
        elif isinstance(weights_override, (tuple, list)) and len(weights_override) == 4:
            w = OptimizerWeights(
                w_cost=float(weights_override[0]),
                w_latency=float(weights_override[1]),
                w_quality=float(weights_override[2]),
                w_capacity=float(weights_override[3]),
            )
        else:
            raise ValueError("weights must be OptimizerWeights, dict, or 4-tuple")
        p = (preset_override or "custom").strip().lower()
        return p, w

    if preset_override is not None:
        p = preset_override.strip().lower()
        if p in PRESET_WEIGHTS:
            return p, PRESET_WEIGHTS[p].model_copy()
        if p == "custom":
            return "custom", policy.weights.model_copy()
        raise ValueError(f"Invalid preset '{preset_override}'; must be one of {sorted(VALID_PRESETS)}")

    return policy.preset, policy.effective_weights()


async def select_optimal_model_and_backend(
    *,
    session: Optional[AsyncSession] = None,
    service: Optional[Any] = None,
    backends: Optional[Sequence[Any]] = None,
    body: Optional[Dict[str, Any]] = None,
    messages: Optional[List[Dict[str, Any]]] = None,
    owner_id: Optional[str] = None,
    api_key_hash: Optional[str] = None,
    requested_model: Optional[str] = None,
    restrict_to_requested_model: bool = False,
    policy: Optional[OptimizerPolicy] = None,
    preset: Optional[str] = None,
    weights: Optional[OptimizerWeights | Dict[str, float] | Tuple[float, float, float, float]] = None,
    pricing_map: Optional[dict] = None,
    snapshot: Optional[Dict[str, Any]] = None,
    live_stats: Optional[Any] = None,
    remaining_budget_usd: Optional[float] = None,
    owner_permissions: Optional[Dict[str, List[List[str]]]] = None,
    policy_profile: Optional[Any] = None,
    get_latencies: Optional[Callable[[Any, str], Optional[float]]] = None,
    get_inflight: Optional[Callable[[Any, str], int]] = None,
    is_quarantined_fn: Optional[Callable[[str, str], bool]] = None,
    is_circuit_open_fn: Optional[Callable[[Any], bool]] = None,
    raise_on_empty: bool = True,
) -> OptimizationResult:
    """Enumerate, constrain, score, and select the optimal ``(backend, model)`` pair."""
    req_body: Dict[str, Any] = dict(body) if isinstance(body, dict) else {}
    if messages is not None and "messages" not in req_body:
        req_body["messages"] = messages
    eff_messages = messages if messages is not None else req_body.get("messages")
    if requested_model is None and isinstance(req_body.get("model"), str):
        requested_model = req_body["model"]

    if policy is None:
        policy = await load_optimizer_policy(session, owner_id=owner_id)
    elif owner_id:
        policy = policy.resolve_for_project(owner_id)

    eff_preset, eff_weights = _resolve_effective_weights(policy, preset, weights)
    norm_weights = eff_weights.normalized()

    if backends is None:
        if session is None:
            raise HTTPException(status_code=503, detail="No LLM backend configured")
        if service is None:
            from ..services.config_service import get_config_service
            service = get_config_service()
        backends = await service.list_backends(session)

    if not backends:
        if not raise_on_empty:
            return OptimizationResult(
                backend=None,
                backend_name="",
                model="",
                preset=eff_preset,
                weights=eff_weights,
                complexity_tier=classify_complexity(eff_messages if isinstance(eff_messages, list) else None).value,
                estimated_prompt_tokens=estimate_prompt_tokens(req_body),
                estimated_cost_usd=None,
                remaining_budget_usd=remaining_budget_usd,
                total_score=0.0,
                scores={"cost": 0.0, "latency": 0.0, "quality": 0.0, "capacity": 0.0},
                candidates=[],
                excluded=[],
                requires_tools=_extract_requirements(req_body)[0],
                requires_vision=_extract_requirements(req_body)[1],
                reason="no_backends_configured",
            )
        raise HTTPException(status_code=503, detail="No LLM backend configured")

    if pricing_map is None:
        pricing_map = await get_pricing_map(session) if session is not None else {}

    if snapshot is None:
        try:
            from ..observability.collect.poller import get_snapshot
            snapshot = get_snapshot()
        except Exception:
            snapshot = {}

    if live_stats is None:
        try:
            from ..observability.store import get_live_stats
            live_stats = get_live_stats()
        except Exception:
            live_stats = None

    if owner_permissions is None and session is not None and owner_id and owner_id != "anonymous":
        try:
            from ..proxy_helpers import _get_owner_permissions_map
            loaded_perms = await _get_owner_permissions_map(session, owner_id)
            if loaded_perms:
                owner_permissions = loaded_perms
        except Exception as exc:
            logger.debug("model_optimizer: owner permissions lookup failed: %s", exc)

    if policy_profile is None and session is not None and owner_id and owner_id != "anonymous":
        try:
            from ..services import policy_profiles
            policy_profile = await policy_profiles.get_profile(session, owner_id)
        except Exception:
            policy_profile = None

    if remaining_budget_usd is None and session is not None and (owner_id or api_key_hash):
        remaining_budget_usd = await _compute_remaining_budget_usd(session, owner_id, api_key_hash)

    prompt_tokens = estimate_prompt_tokens(req_body)
    output_reserve = _requested_output_tokens(req_body)
    required_ctx_tokens = prompt_tokens + output_reserve
    est_in = float(max(1, prompt_tokens))
    est_out = float(output_reserve or _DEFAULT_EST_OUTPUT_TOKENS)
    requires_tools, requires_vision = _extract_requirements(req_body)
    complexity_tier = classify_complexity(eff_messages if isinstance(eff_messages, list) else None)

    req_model_clean = _clean_model_name(requested_model) if requested_model else ""
    filter_to_requested = bool(
        restrict_to_requested_model
        and requested_model
        and requested_model.strip().lower() not in _AUTO_MODEL_ALIASES
    )

    excluded: List[CandidateEvaluation] = []
    pre_budget_survivors: List[Tuple[Any, CandidateEvaluation]] = []
    seen_pairs: set[Tuple[str, str]] = set()

    for backend in backends:
        bname = getattr(backend, "name", "") or "unknown"
        models = list(getattr(backend, "models", None) or [])
        if filter_to_requested and "*" in models and requested_model not in models and req_model_clean not in models:
            models = [req_model_clean or requested_model]

        healthy, health_reason = _is_backend_healthy(backend, snapshot, is_circuit_open_fn)
        stat = _match_server_stat(backend, snapshot)

        for model in models:
            if not model or model == "*":
                continue
            if filter_to_requested and model != requested_model and _clean_model_name(model) != req_model_clean:
                continue
            if (bname, model) in seen_pairs:
                continue
            seen_pairs.add((bname, model))

            meta = _resolve_model_metadata(backend, model, policy)
            est_cost = _estimate_candidate_cost_usd(backend, model, pricing_map, est_in, est_out)

            ev = CandidateEvaluation(
                backend=backend,
                backend_name=bname,
                model=model,
                estimated_cost_usd=est_cost,
                quality_tier=meta.quality_tier,
                max_context_tokens=meta.max_context_tokens,
                supports_tools=meta.supports_tools,
                supports_vision=meta.supports_vision,
            )

            def _exclude(reason: str) -> None:
                ev.excluded = True
                ev.exclusion_reason = reason
                excluded.append(ev)

            if not healthy:
                _exclude(health_reason)
                continue

            if _is_candidate_quarantined(bname, model, is_quarantined_fn):
                _exclude("quarantined")
                continue

            if not _perm_allows_pair(owner_permissions, bname, model):
                _exclude("permission_denied")
                continue

            if policy_profile is not None:
                try:
                    from ..services import policy_profiles
                    prof_ok, prof_reason = policy_profiles.evaluate_model_access(policy_profile, model)
                    if not prof_ok:
                        _exclude(f"policy_profile:{prof_reason}")
                        continue
                except Exception:
                    pass

            clean_m = _clean_model_name(model)
            if policy.allowed_models is not None and "*" not in policy.allowed_models:
                if model not in policy.allowed_models and clean_m not in policy.allowed_models:
                    _exclude("policy_model_not_allowed")
                    continue
            if model in policy.excluded_models or clean_m in policy.excluded_models:
                _exclude("policy_model_excluded")
                continue

            if meta.max_context_tokens is not None and required_ctx_tokens > meta.max_context_tokens:
                _exclude(f"context_window_exceeded:{required_ctx_tokens}>{meta.max_context_tokens}")
                continue

            if requires_tools and not meta.supports_tools:
                _exclude("tools_unsupported")
                continue

            if requires_vision and not meta.supports_vision:
                _exclude("vision_unsupported")
                continue

            # Gather latency + capacity signals for surviving candidates
            ls_lat, ls_inflight = _live_stats_lookup(live_stats, bname, model)

            lat_val: Optional[float] = None
            if get_latencies is not None:
                raw_lat = get_latencies(backend, model)
                if raw_lat is not None:
                    lat_val = float(raw_lat)
            if lat_val is None and ls_lat is not None:
                lat_val = ls_lat
            if lat_val is None:
                try:
                    from ..proxy_helpers import get_backend_avg_latency
                    ewma = float(get_backend_avg_latency(getattr(backend, "base_url", "") or "") or 0.0)
                    if ewma > 0.0:
                        lat_val = ewma
                except Exception:
                    pass
            ev.avg_latency_s = lat_val

            kv_pct: Optional[float] = None
            waiting_srv: int = 0
            if stat is not None:
                mstats = (stat.get("model_stats") or {}).get(model) or (stat.get("model_stats") or {}).get(clean_m) or {}
                raw_kv = mstats.get("kv_cache_pct")
                if raw_kv is None:
                    raw_kv = stat.get("kv_cache_pct")
                if raw_kv is not None:
                    kv_pct = float(raw_kv)
                raw_w = mstats.get("waiting")
                if raw_w is None:
                    raw_w = stat.get("waiting")
                if raw_w is not None:
                    waiting_srv = int(raw_w)

            if get_inflight is not None:
                gw_inflight = int(get_inflight(backend, model) or 0)
            else:
                gw_inflight = ls_inflight
                if gw_inflight == 0:
                    try:
                        from ..proxy_helpers import get_backend_in_flight
                        gw_inflight = int(
                            get_backend_in_flight(
                                live_stats,
                                bname,
                                getattr(backend, "base_url", "") or "",
                                getattr(backend, "fallback_urls", None),
                            )
                            or 0
                        )
                    except Exception:
                        gw_inflight = 0

            ev.kv_cache_pct = kv_pct
            ev.queue_depth = max(0, waiting_srv) + max(0, gw_inflight)
            pre_budget_survivors.append((stat, ev))

    # Hard constraint: remaining tenant budget (steer away from paid models that would
    # exceed remaining_budget_usd whenever cheaper or $0.00 local options exist).
    survivors: List[CandidateEvaluation] = [ev for _, ev in pre_budget_survivors]
    if survivors and remaining_budget_usd is not None and policy.budget_ceiling_steering:
        rem = max(0.0, float(remaining_budget_usd))
        affordable_exists = any(
            (ev.estimated_cost_usd is not None and ev.estimated_cost_usd <= rem)
            for ev in survivors
        )
        if affordable_exists:
            kept: List[CandidateEvaluation] = []
            for ev in survivors:
                if ev.estimated_cost_usd is not None and ev.estimated_cost_usd > rem:
                    ev.excluded = True
                    ev.exclusion_reason = f"budget_ceiling_exceeded:{ev.estimated_cost_usd:.6f}>{rem:.6f}"
                    excluded.append(ev)
                elif ev.estimated_cost_usd is None and not _is_local(_backend_provider(ev.backend)):
                    ev.excluded = True
                    ev.exclusion_reason = "budget_ceiling_unknown_paid"
                    excluded.append(ev)
                else:
                    kept.append(ev)
            survivors = kept

    # Optional per-request max cost cap from policy when cheaper alternatives exist
    if survivors and policy.max_cost_per_request_usd is not None:
        cap = float(policy.max_cost_per_request_usd)
        under_cap_exists = any(
            (ev.estimated_cost_usd is not None and ev.estimated_cost_usd <= cap)
            for ev in survivors
        )
        if under_cap_exists:
            kept = []
            for ev in survivors:
                if ev.estimated_cost_usd is not None and ev.estimated_cost_usd > cap:
                    ev.excluded = True
                    ev.exclusion_reason = f"max_cost_per_request_exceeded:{ev.estimated_cost_usd:.6f}>{cap:.6f}"
                    excluded.append(ev)
                else:
                    kept.append(ev)
            survivors = kept

    if not survivors:
        reasons_preview = ", ".join(
            f"{e.backend_name}/{e.model}:{e.exclusion_reason}" for e in excluded[:6]
        )
        if not raise_on_empty:
            return OptimizationResult(
                backend=None,
                backend_name="",
                model="",
                preset=eff_preset,
                weights=eff_weights,
                complexity_tier=complexity_tier.value,
                estimated_prompt_tokens=prompt_tokens,
                estimated_cost_usd=None,
                remaining_budget_usd=remaining_budget_usd,
                total_score=0.0,
                scores={"cost": 0.0, "latency": 0.0, "quality": 0.0, "capacity": 0.0},
                candidates=[],
                excluded=excluded,
                requires_tools=requires_tools,
                requires_vision=requires_vision,
                reason=f"no_eligible_model ({reasons_preview})" if reasons_preview else "no_eligible_model",
            )
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "code": "no_eligible_model",
                    "message": (
                        "No permitted, healthy, compatible model/backend satisfied optimizer constraints"
                        + (f" ({reasons_preview})" if reasons_preview else "")
                    ),
                }
            },
        )

    # Cross-candidate normalization for cost & latency, plus quality & capacity scoring.
    # Cost uses log1p scaling (in units of $0.0001 = 1e-4 USD) because LLM pricing spans
    # multiple orders of magnitude ($0.00 local vs $0.0003 mini vs $0.05 frontier); linear
    # division by max_cost would compress $0.00 vs $0.0003 to near zero.
    known_costs = [ev.estimated_cost_usd for ev in survivors if ev.estimated_cost_usd is not None]
    max_cost = max(known_costs) if known_costs else 0.0
    log_cost_denom = math.log1p(max_cost * 10_000.0) if max_cost > 0.0 else 0.0

    known_lats = [ev.avg_latency_s for ev in survivors if ev.avg_latency_s is not None]
    lat_scale = max([_LAT_BAD_AT_S, *known_lats]) if known_lats else _LAT_BAD_AT_S

    for ev in survivors:
        if ev.estimated_cost_usd is None:
            ev.cost_score = _NEUTRAL_SCORE
        elif max_cost <= 0.0 or log_cost_denom <= 0.0:
            ev.cost_score = 1.0
        else:
            ev.cost_score = max(0.0, 1.0 - (math.log1p(max(0.0, ev.estimated_cost_usd) * 10_000.0) / log_cost_denom))

        if ev.avg_latency_s is None:
            ev.latency_score = _NEUTRAL_SCORE
        else:
            ev.latency_score = max(0.0, 1.0 - min(1.0, max(0.0, ev.avg_latency_s) / lat_scale))

        ev.quality_score = _quality_score(ev.quality_tier, complexity_tier)
        ev.capacity_score = _capacity_score(ev.kv_cache_pct, ev.queue_depth)

        ev.total_score = round(
            norm_weights.w_cost * ev.cost_score
            + norm_weights.w_latency * ev.latency_score
            + norm_weights.w_quality * ev.quality_score
            + norm_weights.w_capacity * ev.capacity_score,
            6,
        )

    ranked = sorted(
        survivors,
        key=lambda e: (
            -e.total_score,
            e.estimated_cost_usd if e.estimated_cost_usd is not None else float("inf"),
            -max(1, int(getattr(e.backend, "weight", 100) or 100)),
            e.backend_name,
            e.model,
        ),
    )
    winner = ranked[0]

    return OptimizationResult(
        backend=winner.backend,
        backend_name=winner.backend_name,
        model=winner.model,
        preset=eff_preset,
        weights=eff_weights,
        complexity_tier=complexity_tier.value,
        estimated_prompt_tokens=prompt_tokens,
        estimated_cost_usd=winner.estimated_cost_usd,
        remaining_budget_usd=remaining_budget_usd,
        total_score=winner.total_score,
        scores={
            "cost": round(winner.cost_score, 4),
            "latency": round(winner.latency_score, 4),
            "quality": round(winner.quality_score, 4),
            "capacity": round(winner.capacity_score, 4),
        },
        candidates=ranked,
        excluded=excluded,
        requires_tools=requires_tools,
        requires_vision=requires_vision,
        reason=(
            f"preset={eff_preset} complexity={complexity_tier.value} "
            f"score={winner.total_score:.4f} ({len(ranked)} surviving, {len(excluded)} excluded)"
        ),
    )


async def resolve_auto_model(
    *,
    request: Optional[Any],
    session: Optional[AsyncSession],
    config_service: Any,
    model: str,
    body: Optional[Dict[str, Any]],
    owner_id: Optional[str] = None,
    api_key_hash: Optional[str] = None,
    provider: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """Resolve ``auto`` / ``smart-route`` / ``auto-router`` models.

    Uses Intelligent Model Optimization when ``OPTIMIZER_POLICY_JSON.enabled`` is
    True, stamping ``request.state.optimizer_header`` and returning
    ``(selected_model, selected_backend_name)``. Falls back cleanly to
    heuristic ``complexity`` routing otherwise or when no optimized candidate
    qualifies.
    """
    msgs_payload = None
    if isinstance(body, dict):
        msgs_payload = body.get("messages")
        if not msgs_payload and body.get("prompt"):
            msgs_payload = [{"role": "user", "content": body.get("prompt")}]

    if session is not None and not provider:
        try:
            policy = await load_optimizer_policy(session, owner_id=owner_id)
            if policy.enabled:
                opt = await select_optimal_model_and_backend(
                    session=session,
                    service=config_service,
                    body=body if isinstance(body, dict) else {"model": model},
                    messages=msgs_payload if isinstance(msgs_payload, list) else None,
                    owner_id=owner_id,
                    api_key_hash=api_key_hash,
                    policy=policy,
                    raise_on_empty=False,
                )
                if opt.backend is not None and opt.model:
                    if request is not None:
                        try:
                            request.state.optimizer_header = format_optimizer_header(opt)
                        except Exception:
                            pass
                    if isinstance(body, dict):
                        body["model"] = opt.model
                    logger.info(
                        "Model optimizer assigned '%s' -> '%s' on '%s' (%s)",
                        model,
                        opt.model,
                        opt.backend_name,
                        opt.reason,
                    )
                    return opt.model, opt.backend_name
        except Exception as exc:
            logger.debug("model_optimizer: auto-route fallback to complexity (%s)", exc)

    tier = classify_complexity(msgs_payload if isinstance(msgs_payload, list) else None)
    resolved_model = resolve_complexity_model(tier)
    logger.info("Complexity router assigned model '%s' -> '%s' (Tier: %s)", model, resolved_model, tier.value)
    if isinstance(body, dict):
        body["model"] = resolved_model
    return resolved_model, provider

