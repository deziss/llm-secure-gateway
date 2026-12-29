"""Configuration loader for the Redis Context Manager (RCM)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from .. import cache_bus, config
from ..cache import TTLCache

logger = logging.getLogger(__name__)

# Cache per-owner and per-key context config overrides (including empty dict
# for negative lookups) so hot proxy requests skip Owner/APIKey SELECTs.
_project_override_cache = TTLCache(ttl_seconds=30.0, max_size=1024)
cache_bus.register("context.project_override", _project_override_cache)

_key_override_cache = TTLCache(ttl_seconds=30.0, max_size=4096)
cache_bus.register("context.key_override", _key_override_cache)

_user_override_cache = TTLCache(ttl_seconds=30.0, max_size=2048)
cache_bus.register("context.user_override", _user_override_cache)

_agent_override_cache = TTLCache(ttl_seconds=30.0, max_size=4096)
cache_bus.register("context.agent_override", _agent_override_cache)


def invalidate_user_override(user_id: Optional[str] = None) -> None:
    if user_id is None:
        _user_override_cache.clear()
    else:
        _user_override_cache.invalidate(str(user_id))
    cache_bus.publish_invalidation("context.user_override", str(user_id) if user_id else None)


def invalidate_agent_override(cache_key: Optional[str] = None) -> None:
    if cache_key is None:
        _agent_override_cache.clear()
    else:
        _agent_override_cache.invalidate(cache_key)
    cache_bus.publish_invalidation("context.agent_override", cache_key)


def invalidate_project_override(owner_id: Optional[str] = None) -> None:
    if owner_id is None:
        _project_override_cache.clear()
    else:
        _project_override_cache.invalidate(owner_id)
    cache_bus.publish_invalidation("context.project_override", owner_id)


def invalidate_key_override(key_hash: Optional[str] = None) -> None:
    if key_hash is None:
        _key_override_cache.clear()
    else:
        _key_override_cache.invalidate(key_hash)
    cache_bus.publish_invalidation("context.key_override", key_hash)

VALID_MODES = ("off", "observe", "clear_tools", "compact", "hybrid")

OVERRIDE_KEYS = (
    "mode",
    "isolate_agents",
    "blob_min_bytes",
    "keep_recent_tool_pairs",
    "keep_recent_turns",
    "bg_summary_pct",
    "compact_trigger_pct",
    "target_pct",
    "summary_model",
    "embedding_model",
    "tokenize_enabled",
)

_BOOL_KEYS = frozenset({"isolate_agents", "tokenize_enabled"})
_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "blob_min_bytes": (256, 1024 * 1024),
    "keep_recent_tool_pairs": (1, 64),
    "keep_recent_turns": (2, 128),
    "bg_summary_pct": (20, 95),
    "compact_trigger_pct": (30, 95),
    "target_pct": (10, 90),
}
_STR_KEYS = frozenset({"summary_model", "embedding_model"})


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    if val is None or val == "":
        return default
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class ContextConfig:
    """Effective context-management settings for a single request."""

    mode: str = "off"
    isolate_agents: bool = True
    redis_url: str = ""
    session_ttl_days: int = 7
    blob_min_bytes: int = 2048
    keep_recent_tool_pairs: int = 4
    keep_recent_turns: int = 8
    bg_summary_pct: int = 55
    compact_trigger_pct: int = 65
    target_pct: int = 45
    summary_model: str = ""
    embedding_model: str = ""
    tokenize_enabled: bool = False
    preserve_recent_errors: bool = True

    @property
    def enabled(self) -> bool:
        return self.mode != "off"


def default_config() -> ContextConfig:
    mode = getattr(config, "CONTEXT_MEMORY_MODE", "off") or "off"
    if mode not in VALID_MODES:
        mode = "off"
    return ContextConfig(
        mode=mode,
        isolate_agents=bool(getattr(config, "CONTEXT_ISOLATE_AGENTS", True)),
        redis_url=(getattr(config, "CONTEXT_REDIS_URL", "") or ""),
        session_ttl_days=_clamp_int(getattr(config, "CONTEXT_SESSION_TTL_DAYS", 7), 7, 1, 365),
        blob_min_bytes=_clamp_int(getattr(config, "CONTEXT_BLOB_MIN_BYTES", 2048), 2048, 256, 1024 * 1024),
        keep_recent_tool_pairs=_clamp_int(getattr(config, "CONTEXT_KEEP_RECENT_TOOL_PAIRS", 4), 4, 1, 64),
        keep_recent_turns=_clamp_int(getattr(config, "CONTEXT_KEEP_RECENT_TURNS", 8), 8, 2, 128),
        bg_summary_pct=_clamp_int(getattr(config, "CONTEXT_BG_SUMMARY_PCT", 55), 55, 20, 95),
        compact_trigger_pct=_clamp_int(getattr(config, "CONTEXT_COMPACT_TRIGGER_PCT", 65), 65, 30, 95),
        target_pct=_clamp_int(getattr(config, "CONTEXT_TARGET_PCT", 45), 45, 10, 90),
        summary_model=(getattr(config, "CONTEXT_SUMMARY_MODEL", "") or "").strip(),
        embedding_model=(getattr(config, "CONTEXT_EMBEDDING_MODEL", "") or "").strip(),
        tokenize_enabled=bool(getattr(config, "CONTEXT_TOKENIZE_ENABLED", False)),
    )


def context_config_to_dict(cfg: ContextConfig) -> dict[str, Any]:
    """Serialize overridable ContextConfig fields to a plain dict."""
    return {key: getattr(cfg, key) for key in OVERRIDE_KEYS}


def validate_context_override(payload: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Validate and normalize a per-project or per-key context_config override.

    Returns ``None`` when ``payload`` is ``None`` or empty after dropping ``None``/``""``
    entries (which clear an override back to inherit). Raises ``ValueError`` for invalid
    types, unknown keys, or out-of-range values.
    """
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise ValueError("context_config must be a JSON object")

    unknown = sorted(set(payload.keys()) - set(OVERRIDE_KEYS))
    if unknown:
        raise ValueError(f"Unknown context_config keys: {', '.join(unknown)}")

    cleaned: dict[str, Any] = {}
    for key, val in payload.items():
        if val is None or (isinstance(val, str) and val.strip() == ""):
            continue
        if key == "mode":
            if not isinstance(val, str):
                raise ValueError("mode must be a string")
            m = val.strip().lower()
            if m not in VALID_MODES:
                raise ValueError(f"Invalid mode {val!r}; expected one of {VALID_MODES}")
            cleaned[key] = m
        elif key in _BOOL_KEYS:
            if not isinstance(val, bool):
                raise ValueError(f"{key} must be a boolean")
            cleaned[key] = val
        elif key in _INT_BOUNDS:
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{key} must be an integer")
            lo, hi = _INT_BOUNDS[key]
            if val < lo or val > hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            cleaned[key] = val
        elif key in _STR_KEYS:
            if not isinstance(val, str):
                raise ValueError(f"{key} must be a string")
            s = val.strip()
            if len(s) > 256:
                raise ValueError(f"{key} must be at most 256 characters")
            cleaned[key] = s

    return cleaned or None


def _order_thresholds(cfg: ContextConfig) -> None:
    """Keep bg_summary_pct, compact_trigger_pct, and target_pct ordered sanely."""
    cfg.bg_summary_pct = min(cfg.bg_summary_pct, cfg.compact_trigger_pct)
    cfg.target_pct = min(
        cfg.target_pct,
        cfg.compact_trigger_pct - 5 if cfg.compact_trigger_pct > 15 else cfg.target_pct,
    )


def _apply_override(
    cfg: ContextConfig,
    data: Optional[dict[str, Any]],
    *,
    allow_mode_off: bool = True,
) -> list[str]:
    """Apply validated/sanitized override fields from ``data`` onto ``cfg``.

    When ``allow_mode_off`` is False (non-global layers: project, api_key, user,
    agent), ``mode="off"`` means "inherit from lower priority layer" rather than
    disabling context management globally. Explicit ``false`` on boolean fields
    (e.g. ``isolate_agents=False``) remains a valid override.
    """
    if not isinstance(data, dict) or not data:
        return []
    applied: list[str] = []
    for key in OVERRIDE_KEYS:
        if key not in data:
            continue
        val = data[key]
        if val is None or (isinstance(val, str) and val.strip() == ""):
            continue
        if key == "mode":
            if isinstance(val, str):
                mode_val = val.strip().lower()
                if mode_val in VALID_MODES and (allow_mode_off or mode_val != "off"):
                    cfg.mode = mode_val
                    applied.append(key)
        elif key in _BOOL_KEYS:
            if isinstance(val, bool):
                setattr(cfg, key, val)
                applied.append(key)
            elif isinstance(val, str) and val.strip().lower() in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                setattr(cfg, key, _bool(val, getattr(cfg, key)))
                applied.append(key)
        elif key in _INT_BOUNDS:
            if isinstance(val, bool):
                continue
            lo, hi = _INT_BOUNDS[key]
            try:
                n = int(val)
            except (TypeError, ValueError):
                continue
            setattr(cfg, key, max(lo, min(hi, n)))
            applied.append(key)
        elif key in _STR_KEYS:
            if isinstance(val, str):
                s = val.strip()[:256]
                if s:
                    setattr(cfg, key, s)
                    applied.append(key)
    return applied


def _clean_stored_override(raw: Any) -> dict[str, Any]:
    """Extract a clean override dict from persisted JSON, failing open on bad entries."""
    if not isinstance(raw, dict):
        return {}
    tmp = default_config()
    applied = _apply_override(tmp, raw)
    return {key: getattr(tmp, key) for key in applied}


async def _load_global_config(config_service: Any = None, session: Any = None) -> ContextConfig:
    """Load global ContextConfig from env defaults overlaid with SystemSetting rows."""
    cfg = default_config()
    if config_service is not None and session is not None:
        try:
            get = config_service.get_setting
            raw_mode = await get(session, "CONTEXT_MEMORY_MODE", None)
            if isinstance(raw_mode, str) and raw_mode.strip().lower() in VALID_MODES:
                cfg.mode = raw_mode.strip().lower()
            raw_min = await get(session, "CONTEXT_BLOB_MIN_BYTES", None)
            if raw_min is not None:
                cfg.blob_min_bytes = _clamp_int(raw_min, cfg.blob_min_bytes, 256, 1024 * 1024)
            raw_pairs = await get(session, "CONTEXT_KEEP_RECENT_TOOL_PAIRS", None)
            if raw_pairs is not None:
                cfg.keep_recent_tool_pairs = _clamp_int(raw_pairs, cfg.keep_recent_tool_pairs, 1, 64)
            raw_turns = await get(session, "CONTEXT_KEEP_RECENT_TURNS", None)
            if raw_turns is not None:
                cfg.keep_recent_turns = _clamp_int(raw_turns, cfg.keep_recent_turns, 2, 128)
            raw_bg = await get(session, "CONTEXT_BG_SUMMARY_PCT", None)
            if raw_bg is not None:
                cfg.bg_summary_pct = _clamp_int(raw_bg, cfg.bg_summary_pct, 20, 95)
            raw_trig = await get(session, "CONTEXT_COMPACT_TRIGGER_PCT", None)
            if raw_trig is not None:
                cfg.compact_trigger_pct = _clamp_int(raw_trig, cfg.compact_trigger_pct, 30, 95)
            raw_tgt = await get(session, "CONTEXT_TARGET_PCT", None)
            if raw_tgt is not None:
                cfg.target_pct = _clamp_int(raw_tgt, cfg.target_pct, 10, 90)
            raw_smodel = await get(session, "CONTEXT_SUMMARY_MODEL", None)
            if isinstance(raw_smodel, str) and raw_smodel.strip():
                cfg.summary_model = raw_smodel.strip()
            raw_emodel = await get(session, "CONTEXT_EMBEDDING_MODEL", None)
            if isinstance(raw_emodel, str) and raw_emodel.strip():
                cfg.embedding_model = raw_emodel.strip()
            raw_tok = await get(session, "CONTEXT_TOKENIZE_ENABLED", None)
            if raw_tok is not None:
                cfg.tokenize_enabled = _bool(raw_tok, cfg.tokenize_enabled)
            raw_iso = await get(session, "CONTEXT_ISOLATE_AGENTS", None)
            if raw_iso is not None:
                cfg.isolate_agents = _bool(raw_iso, cfg.isolate_agents)
        except Exception as exc:
            logger.debug("context settings read skipped: %s", exc)
    return cfg


async def _fetch_project_override(session: Any, owner_id: Optional[str]) -> dict[str, Any]:
    """Read Owner.context_config if present; fail open on older schemas or mocks."""
    if not owner_id or owner_id == "anonymous" or session is None:
        return {}
    hit, cached = _project_override_cache.get(owner_id)
    if hit:
        return cached
    try:
        from ..models import Owner

        owner = await session.get(Owner, owner_id)
        if owner is None:
            _project_override_cache.set(owner_id, {})
            return {}
        override = _clean_stored_override(getattr(owner, "context_config", None))
        _project_override_cache.set(owner_id, override)
        return override
    except Exception as exc:
        logger.debug("context owner override skipped: %s", exc)
        return {}


async def _fetch_key_override(
    session: Any,
    *,
    key_hash: Optional[str] = None,
    key_prefix: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> dict[str, Any]:
    """Read APIKey.context_config by key_hash or key_prefix; fail open on older schemas or mocks."""
    if session is None or (not key_hash and not key_prefix):
        return {}
    cache_key = key_hash if key_hash else None
    if cache_key:
        hit, cached = _key_override_cache.get(cache_key)
        if hit:
            return cached
    try:
        from ..models import APIKey

        api_key = None
        if key_hash:
            api_key = await session.get(APIKey, key_hash)
        if api_key is None and key_prefix:
            from sqlalchemy import select

            stmt = select(APIKey).where(APIKey.prefix == key_prefix)
            if owner_id and owner_id != "anonymous":
                stmt = stmt.where(APIKey.owner_id == owner_id)
            res = await session.execute(stmt)
            api_key = res.scalars().first()
        if api_key is None:
            if cache_key:
                _key_override_cache.set(cache_key, {})
            return {}
        override = _clean_stored_override(getattr(api_key, "context_config", None))
        if cache_key:
            _key_override_cache.set(cache_key, override)
        return override
    except Exception as exc:
        logger.debug("context api key override skipped: %s", exc)
        return {}


async def _fetch_legacy_policy_mode(
    session: Any,
    *,
    owner_id: Optional[str] = None,
    client_id: Optional[str] = None,
) -> Optional[str]:
    """Read legacy PolicyProfile.client_profiles context memory mode override."""
    if not owner_id or owner_id == "anonymous" or session is None:
        return None
    try:
        from ..services.policy_profiles import get_profile

        profile = await get_profile(session, owner_id)
        cp = profile.get("client_profiles") if isinstance(profile, dict) else getattr(profile, "client_profiles", None)
        if isinstance(cp, dict):
            if client_id and isinstance(cp.get(client_id), dict):
                ov = cp[client_id].get("context_memory_mode")
                if isinstance(ov, str) and ov.strip().lower() in VALID_MODES:
                    return ov.strip().lower()
            elif isinstance(cp.get("_context_memory_mode"), str):
                ov = cp["_context_memory_mode"].strip().lower()
                if ov in VALID_MODES:
                    return ov
    except Exception as exc:
        logger.debug("context policy override skipped: %s", exc)
    return None


async def _fetch_user_override(session: Any, user_id: Optional[str]) -> dict[str, Any]:
    """Read User.context_config if present; fail open on older schemas or mocks."""
    if not user_id or session is None:
        return {}
    uid_str = str(user_id)
    hit, cached = _user_override_cache.get(uid_str)
    if hit:
        return cached
    try:
        import uuid as _uuid

        from ..auth.models import User

        lookup_id: Any = uid_str
        try:
            lookup_id = _uuid.UUID(uid_str)
        except (TypeError, ValueError):
            pass
        user = await session.get(User, lookup_id)
        if user is None:
            _user_override_cache.set(uid_str, {})
            return {}
        override = _clean_stored_override(getattr(user, "context_config", None))
        _user_override_cache.set(uid_str, override)
        return override
    except Exception as exc:
        logger.debug("context user override skipped: %s", exc)
        return {}


async def _fetch_agent_override(
    session: Any,
    *,
    owner_id: Optional[str] = None,
    user_id: Optional[str] = None,
    agent_name: Optional[str] = None,
) -> dict[str, Any]:
    """Read AgentContextProfile.context_config scoped to (owner_id, user_id?, agent_name)."""
    if not owner_id or owner_id == "anonymous" or not agent_name or session is None:
        return {}
    uid_str = str(user_id) if user_id else ""
    aname = str(agent_name).strip()[:128]
    if not aname:
        return {}
    ck = f"{owner_id}:{uid_str}:{aname}"
    hit, cached = _agent_override_cache.get(ck)
    if hit:
        return cached
    try:
        from sqlalchemy import select

        from ..models import AgentContextProfile

        # Prefer user-scoped profile first; fall back to project-scoped (user_id IS NULL).
        row = None
        if uid_str:
            res = await session.execute(
                select(AgentContextProfile).where(
                    AgentContextProfile.owner_id == owner_id,
                    AgentContextProfile.user_id == uid_str,
                    AgentContextProfile.agent_name == aname,
                    AgentContextProfile.is_active == True,  # noqa: E712
                )
            )
            row = res.scalars().first()
        if row is None:
            res = await session.execute(
                select(AgentContextProfile).where(
                    AgentContextProfile.owner_id == owner_id,
                    AgentContextProfile.user_id.is_(None),
                    AgentContextProfile.agent_name == aname,
                    AgentContextProfile.is_active == True,  # noqa: E712
                )
            )
            row = res.scalars().first()
        override = _clean_stored_override(getattr(row, "context_config", None)) if row is not None else {}
        _agent_override_cache.set(ck, override)
        return override
    except Exception as exc:
        logger.debug("context agent override skipped: %s", exc)
        return {}


async def _layer_state(applied: list[str], raw: dict[str, Any]) -> str:
    if applied:
        return "partial" if len(applied) < len(OVERRIDE_KEYS) else "active"
    return "inherit"


async def _resolve_context_layers(
    config_service: Any = None,
    session: Any = None,
    *,
    owner_id: Optional[str] = None,
    key_hash: Optional[str] = None,
    key_prefix: Optional[str] = None,
    user_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    client_id: Optional[str] = None,
) -> tuple[
    ContextConfig,
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, str],
    dict[str, str],
]:
    """Resolve global -> legacy policy -> project -> api_key -> user -> agent layers.

    Non-global ``mode="off"`` falls through (inherits) rather than disabling
    context management globally.
    """
    global_cfg = await _load_global_config(config_service, session)
    global_ordered = ContextConfig(**global_cfg.__dict__)
    _order_thresholds(global_ordered)
    global_dict = context_config_to_dict(global_ordered)

    cfg = ContextConfig(**global_cfg.__dict__)
    sources: dict[str, str] = {key: "global" for key in OVERRIDE_KEYS}

    project_override = await _fetch_project_override(session, owner_id)
    project_applied = _apply_override(cfg, project_override, allow_mode_off=False)
    if "mode" not in project_applied:
        legacy_mode = await _fetch_legacy_policy_mode(session, owner_id=owner_id, client_id=client_id)
        if legacy_mode is not None and legacy_mode != "off":
            cfg.mode = legacy_mode
            sources["mode"] = "legacy_policy"

    for key in project_applied:
        sources[key] = "project"

    key_override = await _fetch_key_override(
        session,
        key_hash=key_hash,
        key_prefix=key_prefix,
        owner_id=owner_id,
    )
    key_applied = _apply_override(cfg, key_override, allow_mode_off=False)
    for key in key_applied:
        sources[key] = "api_key"

    user_override = await _fetch_user_override(session, user_id)
    user_applied = _apply_override(cfg, user_override, allow_mode_off=False)
    for key in user_applied:
        sources[key] = "user"

    agent_override = await _fetch_agent_override(
        session,
        owner_id=owner_id,
        user_id=user_id,
        agent_name=agent_id,
    )
    agent_applied = _apply_override(cfg, agent_override, allow_mode_off=False)
    for key in agent_applied:
        sources[key] = "agent"

    _order_thresholds(cfg)
    inheritance = {
        "agent": await _layer_state(agent_applied, agent_override),
        "user": await _layer_state(user_applied, user_override),
        "api_key": await _layer_state(key_applied, key_override),
        "project": await _layer_state(project_applied, project_override),
        "global": "active" if global_cfg.mode != "off" else "off",
    }
    return cfg, global_dict, project_override, key_override, user_override, agent_override, sources, inheritance


async def resolve_context_policy(
    *,
    agent_id: Optional[str] = None,
    user_id: Optional[str] = None,
    api_key_hash: Optional[str] = None,
    project_id: Optional[str] = None,
    key_prefix: Optional[str] = None,
    client_id: Optional[str] = None,
    config_service: Any = None,
    session: Any = None,
) -> dict[str, Any]:
    """Resolve full 5-tier context policy with per-field sources and inheritance summary."""
    (
        cfg,
        global_dict,
        project_override,
        key_override,
        user_override,
        agent_override,
        sources,
        inheritance,
    ) = await _resolve_context_layers(
        config_service,
        session,
        owner_id=project_id,
        key_hash=api_key_hash,
        key_prefix=key_prefix,
        user_id=user_id,
        agent_id=agent_id,
        client_id=client_id,
    )
    return {
        "global": global_dict,
        "project": project_override,
        "api_key": key_override,
        "key": key_override,
        "user": user_override,
        "agent": agent_override,
        "effective": context_config_to_dict(cfg),
        "sources": sources,
        "inheritance": inheritance,
    }


async def resolve_effective_context_config(
    config_service: Any = None,
    session: Any = None,
    *,
    owner_id: Optional[str] = None,
    key_hash: Optional[str] = None,
    key_prefix: Optional[str] = None,
    user_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    client_id: Optional[str] = None,
) -> dict[str, Any]:
    """Return full resolution breakdown: global, project, key, user, agent, effective, sources, inheritance."""
    return await resolve_context_policy(
        agent_id=agent_id,
        user_id=user_id,
        api_key_hash=key_hash,
        project_id=owner_id,
        key_prefix=key_prefix,
        client_id=client_id,
        config_service=config_service,
        session=session,
    )


async def load_context_config(
    config_service: Any = None,
    session: Any = None,
    *,
    owner_id: Optional[str] = None,
    client_id: Optional[str] = None,
    key_hash: Optional[str] = None,
    user_id: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> ContextConfig:
    """Load effective ContextConfig from SystemSetting -> env fallback -> project/key/user/agent overrides."""
    cfg, *_ = await _resolve_context_layers(
        config_service,
        session,
        owner_id=owner_id,
        key_hash=key_hash,
        user_id=user_id,
        agent_id=agent_id,
        client_id=client_id,
    )
    return cfg
