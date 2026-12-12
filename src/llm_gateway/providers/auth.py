"""Per-provider auth styles and access to a backend's provider fields.

``proxy_helpers.with_backend_auth`` calls :func:`apply_auth` after stripping every
inbound credential header, so the only credential that reaches an upstream is
the one chosen here for that backend.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from .catalog import ADAPTER_AUTH_STYLES, AUTH_STYLES, ProviderSpec, get_spec

logger = logging.getLogger(__name__)

# Every header name any style may set. with_backend_auth strips all of them
# from inbound headers before applying the backend's own credential.
CREDENTIAL_HEADERS = ("authorization", "x-api-key", "api-key", "x-goog-api-key")

# Internal header carrying a query-string credential from with_backend_auth to
# the transport, which moves it into the URL (never sent upstream as a header).
QUERY_AUTH_HEADER = "x-llmgw-query-auth"

# Backend types that have a native adapter even without a provider_id.
ADAPTER_BACKEND_TYPES = frozenset({"azure-openai", "bedrock", "vertex"})


def backend_type_value(backend: Any) -> str:
    bt = getattr(backend, "backend_type", None)
    return str(getattr(bt, "value", bt) or "").lower()


def provider_config(backend: Any) -> Dict[str, Any]:
    cfg = getattr(backend, "provider_config", None)
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError:
            cfg = None
    return dict(cfg) if isinstance(cfg, dict) else {}


def provider_secrets(backend: Any) -> Dict[str, Any]:
    """Decrypted provider_secrets as a dict (the column holds a JSON object string)."""
    return parse_secrets(getattr(backend, "provider_secrets", None), getattr(backend, "name", "?"))


def parse_secrets(raw: Any, owner: str = "?") -> Dict[str, Any]:
    if raw is None:
        return {}
    if hasattr(raw, "get_secret_value"):
        raw = raw.get_secret_value()
    if isinstance(raw, dict):
        return dict(raw)
    try:
        val = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        logger.warning("provider_secrets of backend %s is not a JSON object", owner)
        return {}
    return val if isinstance(val, dict) else {}


def backend_spec(backend: Any) -> Optional[ProviderSpec]:
    spec = get_spec(getattr(backend, "provider_id", None))
    if spec is None:
        # Native adapter types work without picking a preset.
        bt = backend_type_value(backend)
        if bt in ADAPTER_BACKEND_TYPES:
            spec = get_spec(bt)
    return spec


def auth_style_for(backend: Any) -> str:
    """The auth style in force: provider_config.auth_style, else the spec default, else bearer."""
    spec = backend_spec(backend)
    chosen = str(provider_config(backend).get("auth_style") or "").strip().lower()
    if chosen and chosen in AUTH_STYLES and (spec is None or chosen in spec.all_auth_styles()):
        return chosen
    return spec.auth_style if spec else "bearer"


def raw_api_key(backend: Any) -> Optional[str]:
    key = getattr(backend, "api_key", None)
    if key is not None and hasattr(key, "get_secret_value"):
        key = key.get_secret_value()
    return key or None


def apply_auth(out: Dict[str, str], backend: Any, key: Optional[str]) -> Dict[str, str]:
    """Set ``key`` on ``out`` in the backend's auth style, plus the spec's default headers.

    Adapter styles (sigv4, gcp-*, azure-entra) set nothing: the adapter
    transport signs or fetches a token itself.
    """
    spec = backend_spec(backend)
    if spec is not None:
        lower = {k.lower() for k in out}
        for name, value in spec.default_headers.items():
            if name.lower() not in lower:
                out[name] = value
    style = auth_style_for(backend)
    if not key or style in ADAPTER_AUTH_STYLES or style == "none":
        return out
    if style == "x-api-key":
        out["x-api-key"] = key
    elif style == "api-key":
        out["api-key"] = key
    elif style == "query":
        param = spec.auth_param if spec else "key"
        out[QUERY_AUTH_HEADER] = f"{param}={key}"
    else:
        out["Authorization"] = f"Bearer {key}"
    return out
