"""Optional Conman (deziss/conman) Infrastructure & Kubernetes-Scope client.

Disabled/inert when ``CONMAN_URL`` is unset or empty. Environment variables are
read dynamically on every call so runtime or test overrides take effect without
module reloads:

- ``CONMAN_URL``        Base URL of the Conman server (default ``""``).
- ``CONMAN_API_KEY``    API key sent via ``X-API-Key`` (never ``Authorization: Bearer``).
- ``CONMAN_MASTER_KEY`` Master key sent via ``X-Master-Key`` (never ``Authorization: Bearer``).
- ``CONMAN_TIMEOUT_S``  HTTP request timeout in seconds (default ``5.0``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import socket
import threading
import time
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import httpx

logger = logging.getLogger(__name__)

VALID_CONTAINER_ACTIONS = frozenset({"start", "stop", "restart"})
VALID_STACK_ACTIONS = frozenset({"up", "start", "stop", "restart", "down"})
VALID_K8S_ACTIONS = frozenset({"scale", "restart", "delete_pod"})
MAX_SWARM_REPLICAS = 100
MAX_LOG_TAIL = 2000
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_REMEDIATE_COOLDOWN_S = 300.0
MIN_REMEDIATE_COOLDOWN_S = 60.0

CONMAN_SETTING_KEYS = (
    "CONMAN_URL",
    "CONMAN_API_KEY",
    "CONMAN_MASTER_KEY",
    "CONMAN_TIMEOUT_S",
    "CONMAN_AUTO_REMEDIATE_ENABLED",
    "CONMAN_REMEDIATE_COOLDOWN_S",
)
_SECRET_KEYS = frozenset({"CONMAN_API_KEY", "CONMAN_MASTER_KEY"})

_config_lock = threading.RLock()
_runtime_db_cfg: dict[str, str] = {}
_remediate_lock = threading.Lock()
_remediate_last: dict[str, float] = {}

_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata.google",
})

_V4_DENIED_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),       # unspecified / "this network"
    ipaddress.ip_network("169.254.0.0/16"),  # link-local (incl. 169.254.169.254 IMDS)
    ipaddress.ip_network("224.0.0.0/4"),     # multicast
    ipaddress.ip_network("240.0.0.0/4"),     # reserved / broadcast
)

_V6_DENIED_NETS = (
    ipaddress.ip_network("::/128"),          # unspecified
    ipaddress.ip_network("fe80::/10"),       # link-local
    ipaddress.ip_network("ff00::/8"),        # multicast
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IMDS over IPv6
)

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._:@-]+$")
_CM_KEY_RE = re.compile(r"\bcm_[A-Za-z0-9_.-]+\b", re.IGNORECASE)
_BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9_.-]+", re.IGNORECASE)
_KEY_HDR_RE = re.compile(r"X-(?:API|Master)-Key\s*[:=]\s*\S+", re.IGNORECASE)
_USERINFO_RE = re.compile(r"://[^\s/@]+@")


class ConmanError(Exception):
    """Configuration, SSRF validation, or upstream error with secret-free detail."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = int(status_code)
        self.detail = detail
        super().__init__(detail)


def _get_effective_val(key: str, default: str = "") -> str:
    with _config_lock:
        db_val = _runtime_db_cfg.get(key)
    if db_val is not None and str(db_val).strip() != "":
        return str(db_val).strip()
    return os.getenv(key, default).strip()


def _raw_url() -> str:
    return _get_effective_val("CONMAN_URL")


def _api_key() -> str:
    return _get_effective_val("CONMAN_API_KEY")


def _master_key() -> str:
    return _get_effective_val("CONMAN_MASTER_KEY")


def _timeout_s() -> float:
    raw = _get_effective_val("CONMAN_TIMEOUT_S", str(DEFAULT_TIMEOUT_S))
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        val = float(raw)
        return val if val > 0 else DEFAULT_TIMEOUT_S
    except ValueError:
        return DEFAULT_TIMEOUT_S


def auto_remediate_enabled() -> bool:
    return _get_effective_val("CONMAN_AUTO_REMEDIATE_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def remediate_cooldown_s() -> float:
    raw = _get_effective_val("CONMAN_REMEDIATE_COOLDOWN_S", str(DEFAULT_REMEDIATE_COOLDOWN_S))
    try:
        val = float(raw)
        return max(MIN_REMEDIATE_COOLDOWN_S, val)
    except ValueError:
        return DEFAULT_REMEDIATE_COOLDOWN_S


def clear_runtime_config_cache() -> None:
    """Clear DB-loaded override cache and remediation cooldowns (tests/invalidations)."""
    with _config_lock:
        _runtime_db_cfg.clear()
    with _remediate_lock:
        _remediate_last.clear()


async def load_config_from_db(session: Any) -> dict[str, Any]:
    """Load persisted Conman SystemSetting overrides into the runtime cache and summarize."""
    if session is None:
        return _config_summary(source_map={})
    try:
        from sqlalchemy import select

        from ..models import SystemSetting
        from .secret_crypto import decrypt_secret

        rows = (
            await session.execute(
                select(SystemSetting).where(SystemSetting.key.in_(list(CONMAN_SETTING_KEYS)))
            )
        ).scalars().all()
    except Exception as exc:
        logger.debug("conman config load from DB skipped: %s", exc)
        return _config_summary(source_map={})

    loaded: dict[str, str] = {}
    for row in rows:
        val = str(row.value or "").strip()
        if not val:
            continue
        if row.key in _SECRET_KEYS:
            try:
                val = decrypt_secret(val)
            except ValueError:
                logger.warning("conman: failed to decrypt %s; ignoring DB secret", row.key)
                continue
        loaded[row.key] = val

    with _config_lock:
        _runtime_db_cfg.clear()
        _runtime_db_cfg.update(loaded)
    return _config_summary(source_map=loaded)


def _config_summary(*, source_map: Optional[dict[str, str]] = None) -> dict[str, Any]:
    db_map = source_map if source_map is not None else dict(_runtime_db_cfg)
    url = _raw_url()
    has_api = bool(_api_key())
    has_master = bool(_master_key())
    if db_map.get("CONMAN_URL"):
        source = "db"
    elif os.getenv("CONMAN_URL", "").strip():
        source = "env"
    else:
        source = "unset"
    return {
        "configured": bool(url),
        "url": url,
        "has_api_key": has_api,
        "has_master_key": has_master,
        "timeout_s": _timeout_s(),
        "auto_remediate_enabled": auto_remediate_enabled(),
        "remediate_cooldown_s": remediate_cooldown_s(),
        "source": source,
    }


async def save_config_to_db(
    session: Any,
    *,
    url: Optional[str] = None,
    api_key: Optional[str] = None,
    master_key: Optional[str] = None,
    timeout_s: Optional[float] = None,
    auto_remediate_enabled_flag: Optional[bool] = None,
    remediate_cooldown: Optional[float] = None,
    clear: bool = False,
) -> dict[str, Any]:
    """Validate, encrypt secrets, and persist Conman runtime configuration to DB."""
    from sqlalchemy import delete, select

    from .. import cache_bus
    from ..models import SystemSetting, _utcnow
    from .config_service import _settings_cache
    from .secret_crypto import encrypt_secret, is_masked

    if clear:
        await session.execute(
            delete(SystemSetting).where(SystemSetting.key.in_(list(CONMAN_SETTING_KEYS)))
        )
        await session.commit()
        clear_runtime_config_cache()
        for k in CONMAN_SETTING_KEYS:
            _settings_cache.invalidate(k)
            cache_bus.publish_invalidation("config.settings", k)
        return _config_summary(source_map={})

    updates: dict[str, Optional[str]] = {}
    if url is not None:
        clean_url = url.strip()
        if clean_url:
            updates["CONMAN_URL"] = _validate_base_url(clean_url)
        else:
            updates["CONMAN_URL"] = None

    if api_key is not None and not is_masked(api_key):
        clean_ak = api_key.strip()
        updates["CONMAN_API_KEY"] = encrypt_secret(clean_ak) if clean_ak else None

    if master_key is not None and not is_masked(master_key):
        clean_mk = master_key.strip()
        updates["CONMAN_MASTER_KEY"] = encrypt_secret(clean_mk) if clean_mk else None

    if timeout_s is not None:
        if timeout_s <= 0 or timeout_s > 60:
            raise ConmanError(400, "timeout_s must be between 0.1 and 60 seconds")
        updates["CONMAN_TIMEOUT_S"] = str(float(timeout_s))

    if auto_remediate_enabled_flag is not None:
        updates["CONMAN_AUTO_REMEDIATE_ENABLED"] = "true" if auto_remediate_enabled_flag else "false"

    if remediate_cooldown is not None:
        if remediate_cooldown < MIN_REMEDIATE_COOLDOWN_S or remediate_cooldown > 86400:
            raise ConmanError(400, "remediate_cooldown_s must be between 60 and 86400 seconds")
        updates["CONMAN_REMEDIATE_COOLDOWN_S"] = str(int(remediate_cooldown))

    for key, val in updates.items():
        existing = (
            await session.execute(select(SystemSetting).where(SystemSetting.key == key))
        ).scalar_one_or_none()
        if val is None:
            if existing is not None:
                await session.delete(existing)
        elif existing is None:
            session.add(SystemSetting(key=key, value=val))
        else:
            existing.value = val
            existing.updated_at = _utcnow()
            session.add(existing)

    await session.commit()
    for k in updates:
        _settings_cache.invalidate(k)
        cache_bus.publish_invalidation("config.settings", k)
    return await load_config_from_db(session)


def is_configured() -> bool:
    """Return True when ``CONMAN_URL`` is set to a non-empty value."""
    return bool(_raw_url())


def _scrub_secrets(text: str) -> str:
    """Remove any configured keys, ``cm_...`` tokens, and bearer credentials."""
    if not text:
        return ""
    cleaned = str(text)
    for secret in (_api_key(), _master_key()):
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _CM_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _KEY_HDR_RE.sub("[REDACTED]", cleaned)
    cleaned = _USERINFO_RE.sub("://[REDACTED]@", cleaned)
    return " ".join(cleaned.split())[:300]


def _check_ipv4(addr: ipaddress.IPv4Address) -> None:
    if addr == ipaddress.IPv4Address("169.254.169.254"):
        raise ConmanError(400, "CONMAN_URL points to a disallowed cloud metadata host")
    for net in _V4_DENIED_NETS:
        if addr in net:
            raise ConmanError(400, f"CONMAN_URL points to a disallowed IP range ({net})")


def _check_ip_literal(host: str) -> None:
    """Reject cloud metadata and link-local/reserved IPs; allow RFC1918 & loopback."""
    host_no_zone = host.split("%", 1)[0]
    addr: Optional[ipaddress.IPv4Address | ipaddress.IPv6Address] = None
    try:
        addr = ipaddress.ip_address(host_no_zone)
    except ValueError:
        # Catch decimal/octal/hex IPv4 literals such as 0xa9fea9fe or 2852039166.
        try:
            packed = socket.inet_aton(host_no_zone)
            addr = ipaddress.IPv4Address(packed)
        except OSError:
            return

    if isinstance(addr, ipaddress.IPv6Address):
        if addr == ipaddress.IPv6Address("fd00:ec2::254"):
            raise ConmanError(400, "CONMAN_URL points to a disallowed cloud metadata host")
        if addr.ipv4_mapped is not None:
            _check_ipv4(addr.ipv4_mapped)
            return
        for net in _V6_DENIED_NETS:
            if addr in net:
                raise ConmanError(400, f"CONMAN_URL points to a disallowed IPv6 range ({net})")
        return

    _check_ipv4(addr)


def _validate_base_url(url: str) -> str:
    """Validate ``CONMAN_URL`` against scheme and cloud-metadata SSRF rules.

    Allows Docker service names (e.g. ``http://conman:8080``) and RFC1918 LAN IPs.
    """
    if not url or len(url) > 2048:
        raise ConmanError(400, "CONMAN_URL is missing or too long")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ConmanError(400, "CONMAN_URL contains invalid whitespace or control characters")

    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ConmanError(400, "CONMAN_URL must use http or https scheme")
    if parts.username or parts.password or "@" in parts.netloc:
        raise ConmanError(400, "CONMAN_URL must not contain embedded credentials")
    if parts.fragment:
        raise ConmanError(400, "CONMAN_URL must not contain a fragment")

    try:
        _ = parts.port
    except ValueError:
        raise ConmanError(400, "CONMAN_URL contains an invalid port")

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ConmanError(400, "CONMAN_URL must include a hostname")

    if host in _METADATA_HOSTS or host.endswith(".metadata.google.internal"):
        raise ConmanError(400, "CONMAN_URL points to a disallowed cloud metadata host")

    _check_ip_literal(host)

    base_path = parts.path.rstrip("/")
    return f"{scheme}://{parts.netloc}{base_path}"


def _auth_headers() -> dict[str, str]:
    """Build Conman auth headers. Never sends ``Authorization: Bearer``."""
    headers: dict[str, str] = {"Accept": "application/json"}
    api_key = _api_key()
    master_key = _master_key()
    if api_key:
        headers["X-API-Key"] = api_key
    if master_key:
        headers["X-Master-Key"] = master_key
    return headers


def _safe_segment(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value in (".", "..")
        or ".." in value
        or not _SAFE_SEGMENT_RE.match(value)
    ):
        raise ConmanError(400, f"Invalid {label}")
    return quote(value, safe="")


def _extract_error_detail(resp: httpx.Response) -> str:
    msg = ""
    try:
        data = resp.json()
        if isinstance(data, dict):
            raw = data.get("detail") or data.get("error") or data.get("message")
            if isinstance(raw, str):
                msg = raw
            elif isinstance(raw, dict):
                msg = str(raw.get("message") or raw.get("detail") or "")
    except Exception:
        msg = (resp.text or "")[:200]

    cleaned = _scrub_secrets(msg)
    if resp.status_code in (401, 403):
        return "Conman upstream authentication failed"
    if cleaned:
        return f"Conman upstream error ({resp.status_code}): {cleaned}"
    return f"Conman upstream error (HTTP {resp.status_code})"


async def _request(
    method: str,
    path: str,
    *,
    params: Optional[dict[str, str]] = None,
    json_body: Optional[dict[str, Any]] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> Any:
    if not is_configured():
        raise ConmanError(503, "Conman integration is not configured")

    base_url = _validate_base_url(_raw_url())
    url = f"{base_url}{path}"
    headers = _auth_headers()
    timeout = _timeout_s()

    async def _send(c: httpx.AsyncClient) -> httpx.Response:
        return await c.request(
            method,
            url,
            params=params,
            json=json_body,
            headers=headers,
        )

    try:
        if client is not None:
            resp = await _send(client)
        else:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as own_client:
                resp = await _send(own_client)
    except httpx.TimeoutException as exc:
        raise ConmanError(504, "Conman upstream request timed out") from exc
    except httpx.RequestError as exc:
        raise ConmanError(502, "Failed to reach Conman upstream") from exc

    if resp.status_code >= 400:
        if resp.status_code in (405, 501):
            raise ConmanError(
                501,
                "Conman server does not support this capability on its current API version",
            )
        mapped_status = (
            resp.status_code
            if resp.status_code in (400, 404, 409, 422)
            else 502
        )
        raise ConmanError(mapped_status, _extract_error_detail(resp))

    if resp.status_code == 204 or not resp.content:
        return {}

    content_type = (resp.headers.get("content-type") or "").lower()
    if "application/json" not in content_type and "text/plain" in content_type:
        return {"text": resp.text}

    try:
        return resp.json()
    except ValueError as exc:
        if resp.text:
            return {"text": resp.text}
        raise ConmanError(502, "Conman upstream returned invalid JSON") from exc


def _extract_list(payload: Any, *keys: str) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in (*keys, "items", "data", "results"):
            val = payload.get(key)
            if isinstance(val, list):
                return val
    return []


async def get_status() -> dict[str, Any]:
    """Check Conman health (`GET /api/v1/health`). Inert when unconfigured."""
    if not is_configured():
        return {"configured": False, "reachable": False}

    health = await _request("GET", "/api/v1/health")
    return {
        "configured": True,
        "reachable": True,
        "health": health if isinstance(health, dict) else {"raw": health},
    }


async def get_fleet_summary() -> dict[str, Any]:
    """Fetch agents, scopes, and replica groups. Inert when unconfigured."""
    if not is_configured():
        return {
            "configured": False,
            "agents": [],
            "scopes": [],
            "replica_groups": [],
        }

    base_url = _validate_base_url(_raw_url())
    timeout = _timeout_s()
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        # Validate once and reuse one AsyncClient across the three read endpoints.
        _ = base_url
        agents_raw, scopes_raw, groups_raw = await asyncio.gather(
            _request("GET", "/api/v1/agents", client=client),
            _request("GET", "/api/v1/scopes", client=client),
            _request("GET", "/api/v1/replica-groups", client=client),
        )

    return {
        "configured": True,
        "agents": _extract_list(agents_raw, "agents"),
        "scopes": _extract_list(scopes_raw, "scopes"),
        "replica_groups": _extract_list(groups_raw, "replica_groups", "groups"),
    }


async def list_agent_containers(agent_id: str) -> dict[str, Any]:
    """List containers managed by a Conman agent (`GET /api/v1/agents/{id}/containers`)."""
    safe_agent = _safe_segment(agent_id, "agent_id")
    payload = await _request("GET", f"/api/v1/agents/{safe_agent}/containers")
    if isinstance(payload, dict):
        return {
            **payload,
            "agent_id": payload.get("agent_id", agent_id),
            "containers": _extract_list(payload, "containers"),
        }
    return {
        "agent_id": agent_id,
        "containers": _extract_list(payload, "containers"),
    }


async def get_scope_detail(key: str) -> dict[str, Any]:
    """Fetch detailed scope info (`GET /api/v1/scopes/detail?key=...`)."""
    if not isinstance(key, str) or not key.strip():
        raise ConmanError(400, "Scope key is required")
    payload = await _request("GET", "/api/v1/scopes/detail", params={"key": key.strip()})
    return payload if isinstance(payload, dict) else {"scope": payload}


async def kubectl_hints(
    key: str,
    pod: Optional[str] = None,
    workload: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch kubectl troubleshooting hints (`GET /api/v1/scopes/kubectl-hints`)."""
    if not isinstance(key, str) or not key.strip():
        raise ConmanError(400, "Scope key is required")
    params: dict[str, str] = {"key": key.strip()}
    if pod is not None and pod.strip():
        params["pod"] = pod.strip()
    if workload is not None and workload.strip():
        params["workload"] = workload.strip()

    payload = await _request("GET", "/api/v1/scopes/kubectl-hints", params=params)
    return payload if isinstance(payload, dict) else {"hints": payload}


async def container_action(agent_id: str, container_id: str, action: str) -> dict[str, Any]:
    """Execute start/stop/restart on a container (`POST /api/v1/agents/{id}/containers/{cid}/{action}`)."""
    if action not in VALID_CONTAINER_ACTIONS:
        raise ConmanError(400, "action must be one of: start, stop, restart")
    safe_agent = _safe_segment(agent_id, "agent_id")
    safe_container = _safe_segment(container_id, "container_id")
    payload = await _request(
        "POST",
        f"/api/v1/agents/{safe_agent}/containers/{safe_container}/{action}",
    )
    return payload if isinstance(payload, dict) else {"result": payload}


async def swarm_scale(cluster_id: str, service_id: str, replicas: int) -> dict[str, Any]:
    """Scale a Swarm service (`POST /api/v1/swarm/clusters/{cid}/services/{sid}/scale`)."""
    if isinstance(replicas, bool) or not isinstance(replicas, int) or not (0 <= replicas <= MAX_SWARM_REPLICAS):
        raise ConmanError(400, f"replicas must be an integer between 0 and {MAX_SWARM_REPLICAS}")
    safe_cluster = _safe_segment(cluster_id, "cluster_id")
    safe_service = _safe_segment(service_id, "service_id")
    payload = await _request(
        "POST",
        f"/api/v1/swarm/clusters/{safe_cluster}/services/{safe_service}/scale",
        json_body={"replicas": replicas},
    )
    return payload if isinstance(payload, dict) else {"result": payload}


def _scrub_log_lines(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines[:MAX_LOG_TAIL]:
        cleaned = str(line)
        for secret in (_api_key(), _master_key()):
            if secret:
                cleaned = cleaned.replace(secret, "[REDACTED]")
        cleaned = _CM_KEY_RE.sub("[REDACTED]", cleaned)
        cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
        cleaned = _KEY_HDR_RE.sub("[REDACTED]", cleaned)
        out.append(cleaned)
    return out


async def get_container_logs(
    agent_id: str,
    container_id: str,
    *,
    tail: int = 200,
    since: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch bounded stdout/stderr container logs via Conman."""
    safe_agent = _safe_segment(agent_id, "agent_id")
    safe_container = _safe_segment(container_id, "container_id")
    bounded_tail = max(1, min(int(tail), MAX_LOG_TAIL))
    params: dict[str, str] = {"tail": str(bounded_tail)}
    if since and since.strip():
        params["since"] = since.strip()

    try:
        payload = await _request(
            "GET",
            f"/api/v1/agents/{safe_agent}/containers/{safe_container}/logs",
            params=params,
        )
    except ConmanError as exc:
        if exc.status_code in (404, 405, 501):
            raise ConmanError(
                501,
                "Container log streaming is not exposed by this Conman server version",
            ) from exc
        raise

    raw_lines: list[str] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("lines"), list):
            raw_lines = [str(x) for x in payload["lines"]]
        elif isinstance(payload.get("logs"), list):
            raw_lines = [str(x) for x in payload["logs"]]
        elif isinstance(payload.get("logs"), str):
            raw_lines = payload["logs"].splitlines()
        elif isinstance(payload.get("text"), str):
            raw_lines = payload["text"].splitlines()
    elif isinstance(payload, list):
        raw_lines = [str(x) for x in payload]
    return {
        "agent_id": agent_id,
        "container_id": container_id,
        "tail": bounded_tail,
        "lines": _scrub_log_lines(raw_lines),
    }


async def inspect_container(agent_id: str, container_id: str) -> dict[str, Any]:
    """Fetch container runtime inspection details via Conman."""
    safe_agent = _safe_segment(agent_id, "agent_id")
    safe_container = _safe_segment(container_id, "container_id")
    try:
        payload = await _request(
            "GET",
            f"/api/v1/agents/{safe_agent}/containers/{safe_container}",
        )
    except ConmanError as exc:
        if exc.status_code in (404, 405, 501):
            raise ConmanError(
                501,
                "Container inspection is not exposed by this Conman server version",
            ) from exc
        raise
    return payload if isinstance(payload, dict) else {"container": payload}


async def list_stacks(agent_id: Optional[str] = None) -> dict[str, Any]:
    """List Compose / runtime stacks reported by Conman (degrades cleanly if unsupported)."""
    if not is_configured():
        return {"configured": False, "supported": False, "stacks": []}

    path = (
        f"/api/v1/agents/{_safe_segment(agent_id, 'agent_id')}/stacks"
        if agent_id
        else "/api/v1/stacks"
    )
    try:
        payload = await _request("GET", path)
    except ConmanError as exc:
        if exc.status_code in (404, 405, 501):
            return {"configured": True, "supported": False, "stacks": []}
        raise
    return {
        "configured": True,
        "supported": True,
        "stacks": _extract_list(payload, "stacks"),
    }


async def stack_action(agent_id: str, stack_name: str, action: str) -> dict[str, Any]:
    """Execute up/start/stop/restart/down on a stack via Conman."""
    if action not in VALID_STACK_ACTIONS:
        raise ConmanError(400, f"Invalid stack action; must be one of {sorted(VALID_STACK_ACTIONS)}")
    safe_agent = _safe_segment(agent_id, "agent_id")
    safe_stack = _safe_segment(stack_name, "stack_name")
    try:
        payload = await _request(
            "POST",
            f"/api/v1/agents/{safe_agent}/stacks/{safe_stack}/{action}",
        )
    except ConmanError as exc:
        if exc.status_code in (404, 405, 501):
            raise ConmanError(
                501,
                "Stack lifecycle actions are not supported by this Conman server version",
            ) from exc
        raise
    return payload if isinstance(payload, dict) else {"result": payload}


async def get_scope_pod_logs(
    key: str,
    pod: str,
    *,
    tail: int = 200,
    container: Optional[str] = None,
) -> dict[str, Any]:
    """Fetch bounded Kubernetes pod logs via Conman."""
    if not isinstance(key, str) or not key.strip():
        raise ConmanError(400, "Scope key is required")
    if not isinstance(pod, str) or not pod.strip():
        raise ConmanError(400, "Pod name is required")
    bounded_tail = max(1, min(int(tail), MAX_LOG_TAIL))
    params: dict[str, str] = {
        "key": key.strip(),
        "pod": pod.strip(),
        "tail": str(bounded_tail),
    }
    if container and container.strip():
        params["container"] = container.strip()
    try:
        payload = await _request("GET", "/api/v1/scopes/logs", params=params)
    except ConmanError as exc:
        if exc.status_code in (404, 405, 501):
            raise ConmanError(
                501,
                "Kubernetes pod log streaming is not exposed by this Conman server version",
            ) from exc
        raise
    raw_lines: list[str] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("lines"), list):
            raw_lines = [str(x) for x in payload["lines"]]
        elif isinstance(payload.get("logs"), str):
            raw_lines = payload["logs"].splitlines()
        elif isinstance(payload.get("text"), str):
            raw_lines = payload["text"].splitlines()
    return {"key": key, "pod": pod, "tail": bounded_tail, "lines": _scrub_log_lines(raw_lines)}


async def k8s_workload_action(
    key: str,
    workload: str,
    action: str,
    *,
    replicas: Optional[int] = None,
) -> dict[str, Any]:
    """Run scale/restart/delete_pod on a Kubernetes workload via Conman."""
    if not isinstance(key, str) or not key.strip():
        raise ConmanError(400, "Scope key is required")
    if not isinstance(workload, str) or not workload.strip():
        raise ConmanError(400, "Workload name is required")
    if action not in VALID_K8S_ACTIONS:
        raise ConmanError(400, f"Invalid Kubernetes action; must be one of {sorted(VALID_K8S_ACTIONS)}")
    body: dict[str, Any] = {"key": key.strip(), "workload": workload.strip()}
    if action == "scale":
        if isinstance(replicas, bool) or not isinstance(replicas, int) or not (0 <= replicas <= MAX_SWARM_REPLICAS):
            raise ConmanError(400, f"replicas must be an integer between 0 and {MAX_SWARM_REPLICAS}")
        body["replicas"] = replicas
    try:
        payload = await _request(
            "POST",
            f"/api/v1/scopes/workloads/{action}",
            json_body=body,
        )
    except ConmanError as exc:
        if exc.status_code in (404, 405, 501):
            raise ConmanError(
                501,
                "Kubernetes workload mutation actions are not exposed by this Conman server version",
            ) from exc
        raise
    return payload if isinstance(payload, dict) else {"result": payload}


def match_fleet_targets(
    servers: list[dict[str, Any]],
    gpu_hosts: list[dict[str, Any]],
    fleet: dict[str, Any],
    agent_containers: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> list[dict[str, Any]]:
    """Cross-link gateway model servers & GPU hosts with Conman agents/containers/K8s scopes."""
    agents = list(fleet.get("agents") or [])
    scopes = list(fleet.get("scopes") or [])
    by_host: dict[str, dict[str, Any]] = {}
    for ag in agents:
        for candidate in (ag.get("name"), ag.get("hostname"), ag.get("host"), ag.get("ip")):
            if candidate:
                by_host[str(candidate).strip().lower()] = ag

    links: list[dict[str, Any]] = []
    for srv in servers or []:
        if not isinstance(srv, dict):
            continue
        srv_name = str(srv.get("name") or "")
        srv_url = str(srv.get("url") or srv.get("base_url") or "")
        gpu_host = str(srv.get("gpu_host") or "")
        url_host = (urlsplit(srv_url).hostname or "").strip().lower() if srv_url else ""

        matched_agent = None
        for key in (gpu_host.lower(), url_host):
            if key and key in by_host:
                matched_agent = by_host[key]
                break

        matched_container = None
        agent_id = (
            str(matched_agent.get("id") or matched_agent.get("agent_id") or matched_agent.get("name") or "")
            if matched_agent
            else ""
        )
        if agent_id and agent_containers:
            for ctr in agent_containers.get(agent_id, []):
                c_name = str(ctr.get("name") or "").lower()
                if srv_name and srv_name.lower() in c_name:
                    matched_container = ctr
                    break
                for m in srv.get("models") or []:
                    if str(m).lower() in c_name:
                        matched_container = ctr
                        break
                if matched_container:
                    break

        matched_scope = None
        for sc in scopes:
            w = str(sc.get("workload") or sc.get("name") or "").lower()
            if srv_name and srv_name.lower() in w:
                matched_scope = sc
                break

        if matched_agent or matched_container or matched_scope:
            links.append({
                "server": srv_name,
                "gpu_host": gpu_host or None,
                "agent_id": agent_id or None,
                "container_id": (
                    str(matched_container.get("id") or matched_container.get("container_id") or matched_container.get("name"))
                    if matched_container
                    else None
                ),
                "container_name": matched_container.get("name") if matched_container else None,
                "scope_key": (
                    str(matched_scope.get("key") or matched_scope.get("id") or matched_scope.get("name"))
                    if matched_scope
                    else None
                ),
                "scope_workload": matched_scope.get("workload") if matched_scope else None,
            })
    return links


async def trigger_remediation(
    *,
    target_key: str,
    agent_id: Optional[str] = None,
    container_id: Optional[str] = None,
    scope_key: Optional[str] = None,
    workload: Optional[str] = None,
    reason: str = "",
    automatic: bool = False,
) -> dict[str, Any]:
    """Cooldown-guarded restart via Conman container or K8s workload rollout."""
    if automatic and not auto_remediate_enabled():
        return {"executed": False, "skipped_reason": "auto_remediate_disabled"}
    if not is_configured():
        return {"executed": False, "skipped_reason": "conman_not_configured"}

    now = time.monotonic()
    cd = remediate_cooldown_s()
    with _remediate_lock:
        last = _remediate_last.get(target_key)
        if last is not None and (now - last) < cd:
            return {
                "executed": False,
                "skipped_reason": "cooldown_active",
                "retry_after_s": int(cd - (now - last)) + 1,
            }
        _remediate_last[target_key] = now

    if agent_id and container_id:
        res = await container_action(agent_id, container_id, "restart")
        return {"executed": True, "kind": "container_restart", "reason": reason, "result": res}
    if scope_key and workload:
        res = await k8s_workload_action(scope_key, workload, "restart")
        return {"executed": True, "kind": "k8s_rollout_restart", "reason": reason, "result": res}
    raise ConmanError(400, "Remediation requires either (agent_id, container_id) or (scope_key, workload)")
