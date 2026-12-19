"""Configuration loader for the Redis Context Manager (RCM)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from .. import config

logger = logging.getLogger(__name__)

VALID_MODES = ("off", "observe", "clear_tools", "compact", "hybrid")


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


async def load_context_config(
    config_service: Any = None,
    session: Any = None,
    *,
    owner_id: Optional[str] = None,
    client_id: Optional[str] = None,
) -> ContextConfig:
    """Load effective ContextConfig from SystemSetting -> env fallback -> PolicyProfile override."""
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

    # Optional per-owner / per-client override stored inside PolicyProfile.client_profiles.
    if owner_id and owner_id != "anonymous" and session is not None:
        try:
            from ..models import PolicyProfile
            profile = await session.get(PolicyProfile, owner_id)
            if profile is not None and isinstance(profile.client_profiles, dict):
                cp = profile.client_profiles
                if client_id and isinstance(cp.get(client_id), dict):
                    ov = cp[client_id].get("context_memory_mode")
                    if isinstance(ov, str) and ov.strip().lower() in VALID_MODES:
                        cfg.mode = ov.strip().lower()
                elif isinstance(cp.get("_context_memory_mode"), str):
                    ov = cp["_context_memory_mode"].strip().lower()
                    if ov in VALID_MODES:
                        cfg.mode = ov
        except Exception as exc:
            logger.debug("context policy override skipped: %s", exc)

    # Keep thresholds ordered sanely.
    cfg.bg_summary_pct = min(cfg.bg_summary_pct, cfg.compact_trigger_pct)
    cfg.target_pct = min(cfg.target_pct, cfg.compact_trigger_pct - 5 if cfg.compact_trigger_pct > 15 else cfg.target_pct)
    return cfg
