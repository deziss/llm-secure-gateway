"""Port-access observability: who is hitting the port a model is served on.

The GPU agent (``llm-gpu-agent``) watches the TCP ports on a model host that
actually serve a model and counts every connection to them, with the requester
address and timestamps -- whether the request came through the gateway, through
nginx or any other proxy, or straight to ``host:port``. This module joins that
Layer-4 view with two things the agent cannot know:

1. **The gateway's own URL ledger** (:mod:`.url_ledger`) -- the upstream URLs the
   gateway actually routed to, tagged with the calling key, owner, model and the
   requester IP the gateway saw. If the gateway routed a request to
   ``10.0.0.5:8000`` and an agent reports a connection from this process to
   ``10.0.0.5:8000``, that traffic is explained. If it doesn't, the hit happened
   outside the gateway and the panel says so.
2. **Operator allowlists.** ``TRUSTED_PROXY_CIDRS`` /
   ``PORT_ACCESS_TRUSTED_PROXY_CIDRS`` list the reverse proxies *this feature*
   should treat as legitimate front-ends; ``RATE_LIMIT_EXCLUDE_IPS`` is the
   existing admin-exemption knob, shown as evidence only when it is configured.
   The agent's own ``--trusted-ips`` list on each host is honoured too.

Nothing here raises: without a poller snapshot the report is simply empty, and
without a database the identity pass is skipped.

Everything is a correlation **hint**, not proof. The ledger is per-process, so
it is empty right after a restart and multi-replica deployments only share what
Redis carries; the egress probe reads the address this gateway process used and
is meaningless in mesh/SPiffe setups; and a shared NAT egress cannot
distinguish two legitimate callers behind one address.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

from ..cache import TTLCache
from .url_ledger import (
    DEFAULT_WINDOW_SECONDS,
    get_url_ledger,
    host_port_of,
    identity_of,
    key_prefix,
    normalize_ip,
    normalize_ip_list,
)

logger = logging.getLogger(__name__)

# Verdicts, best to worst. ``explained`` is False only for ``unexplained``.
VERDICT_GATEWAY = "gateway"
VERDICT_TRUSTED_PROXY = "trusted_proxy"
VERDICT_TRUSTED_BY_AGENT = "trusted_by_agent"
VERDICT_LOCAL = "local"
VERDICT_UNEXPLAINED = "unexplained"
VERDICTS = (
    VERDICT_GATEWAY,
    VERDICT_TRUSTED_PROXY,
    VERDICT_TRUSTED_BY_AGENT,
    VERDICT_LOCAL,
    VERDICT_UNEXPLAINED,
)

EGRESS_PROBE_TIMEOUT_S = 0.35
MAX_PEERS_PER_PORT = 100
MAX_DIRECT_TRACES = 500
_DIRECT_TRACES_REDIS_KEY = "gw:port_access:traces"


# --------------------------------------------------------------------------- #
# Knobs (all introduced by this feature; unset means "best effort on")
# --------------------------------------------------------------------------- #
def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def report_enabled() -> bool:
    """PORT_ACCESS_ENABLED (default true)."""
    return _env_flag("PORT_ACCESS_ENABLED", True)


def cache_ttl() -> float:
    """PORT_ACCESS_CACHE_TTL: seconds a built report is reused (0 disables)."""
    return _env_float("PORT_ACCESS_CACHE_TTL", 10.0, 0.0, 3600.0)


def window_seconds() -> float:
    """PORT_ACCESS_WINDOW_SECONDS: match agent hits against routed URLs in
    this window. It must be at least the agent's observation horizon."""
    return _env_float("PORT_ACCESS_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS, 30.0, 86_400.0)


def ledger_enabled() -> bool:
    from .url_ledger import ledger_enabled as _enabled

    return _enabled()


_TRUSTED_PROXY_ENVS = ("TRUSTED_PROXY_CIDRS", "PORT_ACCESS_TRUSTED_PROXY_CIDRS")
_RATE_EXCLUDE_ENVS = ("RATE_LIMIT_EXCLUDE_IPS",)


def gateway_allowlist() -> dict[str, Any]:
    """Operator-side allowlists this panel can join against.

    The gateway has no general proxy-trust list of its own, so
    ``TRUSTED_PROXY_CIDRS`` is read straight from the environment each call
    (cheap) and labelled with real provenance in the UI
    rather than presented as a configured allowlist when it is unset.
    """
    out: dict[str, Any] = {}
    for key, envs in (
        ("trusted_proxy_cidrs", _TRUSTED_PROXY_ENVS),
        ("rate_limit_exclude_ips", _RATE_EXCLUDE_ENVS),
    ):
        entries: list[dict[str, str]] = []
        for env in envs:
            raw = os.getenv(env)
            if not raw or not raw.strip():
                continue
            source = env
            for part in raw.split(","):
                ip = normalize_ip(part)
                if _is_ip_or_cidr(ip or ""):
                    entries.append({"ip": ip, "source": source})
        out[key] = entries
    return out


def _entries_by_ip(entries: list[dict[str, str]]) -> list[dict[str, str]]:
    """Merge duplicate IPs so one address from two knobs reports both sources."""
    merged: dict[str, list[str]] = {}
    for entry in entries:
        merged.setdefault(str(entry.get("ip") or ""), []).append(str(entry.get("source") or ""))
    return [
        {"ip": ip, "sources": sorted({s for s in sources if s})}
        for ip, sources in merged.items()
        if ip
    ]


def _env_names(entries: list[dict[str, str]]) -> list[str]:
    names: set[str] = set()
    for entry in entries:
        source = str(entry.get("source") or "")
        if source:
            names.add(source)
    return sorted(names)


# --------------------------------------------------------------------------- #
# IP classification primitives
# --------------------------------------------------------------------------- #
def _is_ip_or_cidr(value: str) -> bool:
    """True for something that really is an address or prefix.

    ``normalize_ip`` deliberately keeps unparseable strings (they may be
    hostnames the ledger matched on), but an allowlist entry or a peer address
    that is neither must not be silently treated as an address.
    """
    if not value:
        return False
    try:
        if "/" in value:
            ipaddress.ip_network(value, strict=False)
            return True
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _networks(cidrs: list[str]) -> list:
    nets = []
    for entry in cidrs:
        ip = normalize_ip(entry)
        if not ip:
            continue
        try:
            nets.append(ipaddress.ip_network(ip if "/" in ip else f"{ip}/32", strict=False))
        except ValueError:
            logger.debug("port_access: ignoring invalid CIDR %r", entry)
    return nets


def in_cidrs(ip: str, cidrs: list[str]) -> bool:
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(normalize_ip(ip))
    except ValueError:
        return False
    return any(addr.version == net.version and addr in net for net in _networks(cidrs))


# --------------------------------------------------------------------------- #
# Egress / local-IP probing
# --------------------------------------------------------------------------- #
_probe_cache: TTLCache = TTLCache(ttl_seconds=300.0, max_size=512)
_local_ips_cache: TTLCache = TTLCache(ttl_seconds=300.0, max_size=8)


def _cache_get(cache: TTLCache, key: str):
    try:
        hit, value = cache.get(key)
    except Exception:  # pragma: no cover - cache must never break the report
        return False, None
    return bool(hit), value


def _cache_set(cache: TTLCache, key: str, value) -> None:
    try:
        cache.set(key, value)
    except Exception:  # pragma: no cover
        logger.debug("port_access: cache write failed", exc_info=True)


def egress_ip_for(host_ip: str, port: Any) -> str | None:
    """Local address this process uses to reach ``host_ip:port``.

    Probing the real serving port (not just a route lookup) means the answer is
    the address the model server will see on an inbound connection. A closed
    port falls back to a connection-less route lookup so the panel still works
    before the model is up. Cached; never raises.
    """
    host_ip = normalize_ip(host_ip)
    if not host_ip or port is None:
        return None
    key = f"{host_ip}:{port}"
    hit, value = _cache_get(_probe_cache, key)
    if hit:
        return value
    ip: str | None = None
    try:
        with socket.create_connection((host_ip, int(port)), timeout=EGRESS_PROBE_TIMEOUT_S) as sock:
            ip = normalize_ip(sock.getsockname()[0]) or None
    except OSError:
        ip = _local_source_for(host_ip)
    except (TypeError, ValueError):
        ip = None
    _cache_set(_probe_cache, key, ip)
    return ip


def _local_source_for(dest: str) -> str | None:
    """Address the kernel would source packets to ``dest`` from, without sending."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(EGRESS_PROBE_TIMEOUT_S)
            sock.connect((dest, 9))
            return normalize_ip(sock.getsockname()[0]) or None
    except OSError:
        return None


def local_interface_ips() -> set[str]:
    """Addresses configured on this host: identifies the agent itself."""
    hit, value = _cache_get(_local_ips_cache, "self")
    if hit:
        return value
    ips: set[str] = {normalize_ip("127.0.0.1"), normalize_ip("::1")}
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None)
        for info in infos:
            ip = normalize_ip(info[4][0])
            if ip:
                ips.add(ip)
    except OSError:
        logger.debug("port_access: local interface enumeration failed")
    _cache_set(_local_ips_cache, "self", ips)
    return ips


# --------------------------------------------------------------------------- #
# Per-peer classification
# --------------------------------------------------------------------------- #
def classify_peer(
    ip: str,
    *,
    egress_ip: str | None = None,
    agent_trusted: bool = False,
    gateway_routed: bool = False,
    port_routed: bool = False,
    allowlist: dict[str, Any] | None = None,
    local_ips: set[str] | None = None,
) -> dict[str, Any]:
    """Decide what a peer address is, in order of decreasing trustworthiness.

    ``peer["reasons"]`` carries every rule that matched. ``explained`` is the
    bit the UI should key on: only an address the agent approved, or one the
    gateway actually saw make a routed request, counts as accounted for.
    ``port_routed`` means the gateway routed *to that port* recently without
    seeing this address, so it explains the port but never the peer, and on its
    own does not set ``explained``.
    """
    allowlist = allowlist if allowlist is not None else gateway_allowlist()
    peer_ip = normalize_ip(ip)
    if not _is_ip_or_cidr(peer_ip or ""):
        # A peer address the agent reported that is not an address at all
        # (hostname, empty, truncated buffer) cannot be accounted for.
        return {"verdict": VERDICT_UNEXPLAINED, "reasons": ["unknown_address"], "explained": False}

    reasons: list[str] = []
    if egress_ip and peer_ip == normalize_ip(egress_ip):
        reasons.append("self")
    if agent_trusted:
        reasons.append("agent_trusted")
    if gateway_routed:
        reasons.append("gateway_ledger")
    elif port_routed:
        reasons.append("gateway_routed_port")

    proxies = _entries_by_ip(allowlist.get("trusted_proxy_cidrs") or [])
    proxy_hit = next((e for e in proxies if in_cidrs(peer_ip, [e["ip"]])), None)
    if proxy_hit:
        reasons.append("gateway_proxy_trust")
        return {
            "verdict": VERDICT_TRUSTED_PROXY,
            "reasons": reasons,
            "explained": True,
            "matched_env": sorted({s for e in proxies if in_cidrs(peer_ip, [e["ip"]]) for s in e["sources"]}),
        }

    if peer_ip in (local_ips if local_ips is not None else local_interface_ips()):
        reasons.append("local_interface")
        return {"verdict": VERDICT_LOCAL, "reasons": reasons, "explained": True}

    # ``local`` is checked first because it is a fact about this machine, while
    # an agent allowlist is a opinion about one host; an operator who trusted an
    # address on the model machine still means it, and both verdicts are
    # ``explained``, so the ordering only changes the label, never the alert.
    if agent_trusted:
        return {"verdict": VERDICT_TRUSTED_BY_AGENT, "reasons": reasons, "explained": True}
    if gateway_routed:
        return {"verdict": VERDICT_GATEWAY, "reasons": reasons, "explained": True}
    return {"verdict": VERDICT_UNEXPLAINED, "reasons": reasons or ["no_rule_matched"], "explained": False}


# --------------------------------------------------------------------------- #
# Ledger joins (pure functions over ledger entries)
# --------------------------------------------------------------------------- #
def ledger_snapshot(window: float | None = None) -> dict[str, list[dict[str, Any]]]:
    """Routed URLs inside the window, grouped by ``host:port``."""
    try:
        snapshot = get_url_ledger().by_host_port(
            window_seconds=float(window) if window is not None else window_seconds()
        )
    except Exception:  # pragma: no cover
        logger.debug("port_access: ledger snapshot failed", exc_info=True)
        return {}
    return {str(k): [dict(e) for e in v] for k, v in snapshot.items()}


def key_for(host_ip: str | None, port: Any) -> str | None:
    """Ledger join key for a model-serving endpoint (``host_port_of`` wants a URL)."""
    ip = normalize_ip(host_ip)
    try:
        p = int(port)
    except (TypeError, ValueError):
        return None
    if not ip or p <= 0 or p > 65535:
        return None
    return f"[{ip}]:{p}" if ":" in ip else f"{ip}:{p}"


def summarize(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Compact token / caller detail for one port's routed requests.

    ``tokens`` is what the user asked for as "other token details": the key
    prefix (never the key), the owner behind it, the model and how often that
    exact tuple was routed here.
    """
    tokens: dict[tuple, dict[str, Any]] = {}
    identities: dict[str, int] = {}
    first_ts: float | None = None
    last_ts: float | None = None
    for entry in entries:
        ts = entry.get("ts")
        if isinstance(ts, (int, float)):
            first_ts = ts if first_ts is None else min(first_ts, ts)
            last_ts = ts if last_ts is None else max(last_ts, ts)
        identities[identity_of(entry)] = identities.get(identity_of(entry), 0) + 1
        tok_key = (
            str(entry.get("api_key_hash") or ""),
            str(entry.get("owner_id") or ""),
            str(entry.get("model") or ""),
        )
        row = tokens.get(tok_key)
        if row is None:
            row = {
                "api_key_hash": tok_key[0] or None,
                "key_prefix": key_prefix(entry.get("api_key_hash")),
                "owner_id": tok_key[1] or None,
                "owner_name": None,
                "owner_email": None,
                "model": tok_key[2] or None,
                "count": 0,
                "last_ts": None,
                "last_seen": None,
            }
            tokens[tok_key] = row
        row["count"] += 1
        if isinstance(ts, (int, float)):
            if row["last_ts"] is None or ts > row["last_ts"]:
                row["last_ts"] = ts
                row["last_seen"] = entry.get("iso")
    return {
        "requests": len(entries),
        "first_ts": first_ts,
        "last_ts": last_ts,
        "first_seen": _iso(first_ts),
        "last_seen": _iso(last_ts),
        "tokens": sorted(tokens.values(), key=lambda r: (-r["count"], str(r["key_prefix"]))),
        "identities": sorted(f"{name}:{n}" for name, n in identities.items()),
    }


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def _latest(*values) -> str | None:
    """ Newest ISO timestamp among ``values`` (``recent`` is a list of ISO strings)."""
    best: str | None = None
    for value in values:
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and (best is None or item > best):
                    best = item
        elif isinstance(value, str) and (best is None or value > best):
            best = value
    return best


def attach_tokens(peers: list[dict], entries: list[dict[str, Any]]) -> list[dict]:
    """Attach token detail per requester IP.

    Exact when the ledger saw the same client address as the agent did (the
    normal single-proxy case). A peer with no ledger IP match gets the port's
    candidates and an explicit ``token_attribution`` marker, so the UI can say
    "candidates for this port" instead of implying an exact join.
    """
    by_ip: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        ip = normalize_ip(entry.get("client_ip") or "")
        if ip:
            by_ip.setdefault(ip, []).append(entry)
    port_detail = summarize(entries)
    for peer in peers:
        ip = normalize_ip(str(peer.get("ip") or ""))
        matched = by_ip.get(ip) or []
        peer["tokens"] = summarize(matched)["tokens"] if matched else list(port_detail["tokens"])
        peer["token_attribution"] = "ip" if matched else ("port" if entries else "none")
    return peers


# --------------------------------------------------------------------------- #
# Building the report (pure: takes the poller snapshot, returns plain data)
# --------------------------------------------------------------------------- #
def _server_models(server: dict[str, Any]) -> list[str]:
    raw = server.get("loaded_models") or server.get("models") or []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or "").strip()
            if mid:
                out.append(mid)
    return out


def _container_ports(container: dict[str, Any]) -> list[int]:
    ports: list[int] = []
    for p in container.get("ports") or []:
        if isinstance(p, int):
            ports.append(p)
        elif isinstance(p, dict):
            for k in ("host_port", "public_port", "container_port", "port"):
                val = p.get(k)
                if val is not None:
                    try:
                        ports.append(int(val))
                    except (TypeError, ValueError):
                        pass
        elif isinstance(p, str):
            head = p.split("/", 1)[0].split("->")[0].rsplit(":", 1)[-1]
            try:
                ports.append(int(head))
            except (TypeError, ValueError):
                pass
    return sorted(set(ports))


def _classify_server_access(url: str, port: int | None, allowlist: dict[str, Any]) -> tuple[str, str]:
    from urllib.parse import urlsplit

    parts = urlsplit(url or "")
    scheme = (parts.scheme or "").lower()
    host = normalize_ip(parts.hostname or "")
    path = (parts.path or "").strip("/")
    proxy_cidrs = [str(e.get("ip") or "") for e in (allowlist.get("trusted_proxy_cidrs") or [])]

    is_proxy_port = port in (80, 443)
    is_https = scheme == "https"
    has_proxy_prefix = bool(path and path not in ("v1", "v2"))
    is_trusted_proxy_ip = bool(host and proxy_cidrs and in_cidrs(host, proxy_cidrs))

    if is_proxy_port or is_https or has_proxy_prefix or is_trusted_proxy_ip:
        return "nginx_proxy", "Nginx / Reverse Proxy"
    return "direct", "Direct Port Access"


def build_deployed_servers_map(
    snapshot: dict[str, Any] | None,
    *,
    allowlist: dict[str, Any],
    host_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Map deployed vLLM/inference ports from added servers and cross-check with Docker/K8s."""
    from urllib.parse import urlsplit

    servers = list((snapshot or {}).get("servers") or [])
    gpu_hosts = list((snapshot or {}).get("gpu_hosts") or [])
    clusters = list((snapshot or {}).get("clusters") or [])
    if not servers:
        return []

    k8s_links: dict[str, Any] = {}
    if clusters:
        try:
            from ..observability.collect import k8s as k8s_mod

            k8s_links = k8s_mod.link_servers(servers, clusters)
        except Exception:
            k8s_links = {}

    docker_containers: list[dict[str, Any]] = []
    for gh in gpu_hosts:
        h_name = str(gh.get("name") or "")
        h_ip = _host_ip(str(gh.get("url") or ""))
        block = gh.get("containers") or {}
        items = block.get("items") or [] if isinstance(block, dict) else []
        for c in items:
            if isinstance(c, dict):
                docker_containers.append({
                    "host": h_name,
                    "host_ip": h_ip,
                    "name": c.get("name") or c.get("id") or "container",
                    "image": c.get("image"),
                    "engine": c.get("engine") or c.get("kind"),
                    "status": c.get("status") or c.get("state"),
                    "ports": _container_ports(c),
                    "models": _server_models(c),
                })

    watched_by_port: dict[int, dict[str, Any]] = {}
    for hr in host_rows:
        for pr in hr.get("ports") or []:
            try:
                pnum = int(pr.get("port"))
            except (TypeError, ValueError):
                continue
            watched_by_port[pnum] = {
                "host": hr.get("host"),
                "listening": bool(pr.get("listening")),
                "hits": _as_int(pr.get("hits")),
            }

    mapped: list[dict[str, Any]] = []
    for srv in servers:
        if not isinstance(srv, dict):
            continue
        name = str(srv.get("name") or "")
        url = str(srv.get("url") or "")
        parts = urlsplit(url)
        scheme = (parts.scheme or "http").lower()
        host = parts.hostname or ""
        port = parts.port if parts.port is not None else (443 if scheme == "https" else 80 if scheme == "http" else None)
        access_mode, access_label = _classify_server_access(url, port, allowlist)
        models = _server_models(srv)
        model_set = set(models)
        srv_ip = _host_ip(url)

        docker_match = None
        for dc in docker_containers:
            port_hit = port is not None and port in dc["ports"]
            host_hit = bool(srv_ip and dc["host_ip"] and srv_ip == dc["host_ip"]) or (host and host == dc["host"])
            model_hit = bool(model_set and model_set.intersection(dc["models"]))
            if (port_hit and (host_hit or not dc["host_ip"])) or (access_mode == "nginx_proxy" and model_hit) or (port_hit and model_hit):
                docker_match = {
                    "host": dc["host"],
                    "container": dc["name"],
                    "image": dc["image"],
                    "engine": dc["engine"],
                    "ports": dc["ports"],
                    "models": dc["models"],
                }
                break

        k8s_match = k8s_links.get(name) if name else None
        watch_info = watched_by_port.get(port) if port is not None else None
        if not watch_info and docker_match:
            for dp in docker_match["ports"]:
                if dp in watched_by_port:
                    watch_info = watched_by_port[dp]
                    break

        if docker_match or k8s_match or watch_info:
            cross_check_status = "matched"
        elif access_mode == "nginx_proxy":
            cross_check_status = "proxy_fronted"
        else:
            cross_check_status = "unverified"

        port_watch_hint: str | None = None
        if not watch_info:
            hint_ports: list[int] = []
            if docker_match and docker_match.get("ports"):
                hint_ports = [int(p) for p in docker_match["ports"] if isinstance(p, int) or str(p).isdigit()]
            elif port is not None:
                hint_ports = [int(port)]
            if hint_ports:
                target_host = (
                    (docker_match or {}).get("host")
                    or srv.get("gpu_host")
                    or host
                    or "the GPU host"
                )
                ports_str = ",".join(str(p) for p in hint_ports)
                port_watch_hint = f"set GPU_AGENT_WATCH_PORTS={ports_str} on {target_host}'s agent"

        mapped.append({
            "server": name,
            "server_type": srv.get("server_type"),
            "kind": srv.get("kind"),
            "status": srv.get("status") or "unknown",
            "url": url,
            "host": host,
            "port": port,
            "access_mode": access_mode,
            "access_label": access_label,
            "models": models,
            "docker_match": docker_match,
            "k8s_match": k8s_match,
            "port_watched": bool(watch_info),
            "port_listening": bool(watch_info and watch_info.get("listening")),
            "port_hits": _as_int(watch_info.get("hits")) if watch_info else 0,
            "port_watch_hint": port_watch_hint,
            "cross_check_status": cross_check_status,
        })
    return mapped


GPU_PEGGED_UTIL_PCT = 80.0
GPU_LOW_GATEWAY_TOK_S = 5.0


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        val = float(value)
    except (TypeError, ValueError):
        return None
    return None if val != val else val


def _enrich_socket_peers(
    raw_peers: Any,
    *,
    egress: str | None,
    agent_trusted: set[str],
    routed_ips: set[str],
    routed_here: list[dict[str, Any]],
    port_routed: bool,
    allowlist: dict[str, Any],
    local_ips: set[str],
    state: str,
) -> list[dict[str, Any]]:
    """Enrich live socket peers (ESTABLISHED / TIME_WAIT) with classify_peer verdicts."""
    if not isinstance(raw_peers, list):
        return []
    out: list[dict[str, Any]] = []
    for raw in raw_peers[:MAX_PEERS_PER_PORT]:
        if isinstance(raw, str):
            row: dict[str, Any] = {"ip": raw, "connections": 1, "state": state}
        elif isinstance(raw, dict):
            row = dict(raw)
        else:
            continue
        ip = normalize_ip(str(row.get("ip") or ""))
        row["ip"] = ip or str(row.get("ip") or "")
        if not row.get("state"):
            row["state"] = state
        raw_trusted = row.get("trusted")
        if raw_trusted is not None:
            peer_trusted = bool(raw_trusted)
        else:
            peer_trusted = bool(ip) and bool(agent_trusted) and in_cidrs(ip, list(agent_trusted))
        peer_routed = bool(ip) and ip in routed_ips
        verdict = classify_peer(
            ip,
            egress_ip=egress,
            agent_trusted=peer_trusted,
            gateway_routed=peer_routed,
            port_routed=port_routed,
            allowlist=allowlist,
            local_ips=local_ips,
        )
        row["trusted"] = peer_trusted
        row["gateway_routed"] = peer_routed
        row["verdict"] = verdict["verdict"]
        row["reasons"] = verdict["reasons"]
        row["explained"] = verdict["explained"]
        if verdict.get("matched_env"):
            row["matched_env"] = verdict["matched_env"]
        out.append(row)
    attach_tokens(out, routed_here)
    out.sort(
        key=lambda p: (
            -_as_int(p.get("connections") if p.get("connections") is not None else p.get("count")),
            -_as_int(p.get("hits")),
            str(p.get("ip")),
        )
    )
    return out


def _proc_model(proc: dict[str, Any]) -> str | None:
    for key in ("model", "model_hint"):
        val = proc.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    hints = proc.get("model_hints")
    if isinstance(hints, list):
        for h in hints:
            if isinstance(h, str) and h.strip():
                return h.strip()
    return None


def _match_server_for_gpu(
    host_name: str,
    host_ip: str | None,
    gpu_index: int | None,
    proc_server: str | None,
    proc_model: str | None,
    servers: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Best-effort server record matching a GPU process or device."""
    from urllib.parse import urlsplit

    if proc_server:
        for srv in servers:
            if str(srv.get("name") or "").strip().lower() == proc_server.strip().lower():
                return srv
    model_norm = proc_model.strip().lower() if proc_model else ""
    for srv in servers:
        srv_host = str(srv.get("gpu_host") or "").strip()
        srv_ip = _host_ip(str(srv.get("url") or ""))
        same_host = (
            (srv_host and host_name and srv_host.lower() == host_name.lower())
            or (srv_ip and host_ip and srv_ip == host_ip)
        )
        if not same_host:
            continue
        srv_indices = srv.get("gpu_indices")
        idx_ok = True
        if gpu_index is not None and isinstance(srv_indices, list) and srv_indices:
            idx_ok = gpu_index in [
                _as_int(i) for i in srv_indices if isinstance(i, int) or str(i).isdigit()
            ]
        srv_models = {m.lower() for m in _server_models(srv)}
        if idx_ok and model_norm and model_norm in srv_models:
            return srv
    for srv in servers:
        srv_host = str(srv.get("gpu_host") or "").strip()
        srv_ip = _host_ip(str(srv.get("url") or ""))
        same_host = (
            (srv_host and host_name and srv_host.lower() == host_name.lower())
            or (srv_ip and host_ip and srv_ip == host_ip)
        )
        if not same_host:
            continue
        srv_indices = srv.get("gpu_indices")
        if gpu_index is not None and isinstance(srv_indices, list) and srv_indices:
            if gpu_index in [_as_int(i) for i in srv_indices if isinstance(i, int) or str(i).isdigit()]:
                return srv
        if not model_norm:
            return srv
    if model_norm:
        for srv in servers:
            if model_norm in {m.lower() for m in _server_models(srv)}:
                return srv
    # Match hostname against server url host as a final fallback
    for srv in servers:
        parts = urlsplit(str(srv.get("url") or ""))
        if host_name and (parts.hostname or "").lower() == host_name.lower():
            return srv
    return None


def _normalize_live_stats_rows(live_stats: Any) -> list[dict[str, Any]]:
    if not live_stats:
        return []
    if isinstance(live_stats, list):
        return [r for r in live_stats if isinstance(r, dict)]
    if isinstance(live_stats, dict):
        rows: list[dict[str, Any]] = []
        for k, v in live_stats.items():
            if not isinstance(v, dict):
                continue
            row = dict(v)
            if isinstance(k, tuple) and len(k) >= 2:
                row.setdefault("server", str(k[0]))
                row.setdefault("model", str(k[-1]))
            elif isinstance(k, str):
                row.setdefault("model", k)
            rows.append(row)
        return rows
    return []


def _gateway_traffic_for(
    *,
    server_name: str | None,
    model_name: str | None,
    servers: list[dict[str, Any]],
    live_rows: list[dict[str, Any]],
) -> tuple[int, float]:
    """Return (gateway_in_flight, gateway_tok_s) for a server/model pair.

    Only uses gateway-side metrics (``live_stats`` and explicit gateway fields),
    never engine-scraped ``out_tok_s`` / ``gen_tok_s`` which include direct bypass
    traffic.
    """
    srv_norm = (server_name or "").strip().lower()
    mod_norm = (model_name or "").strip().lower()

    in_flight = 0
    tok_s_window = 0.0
    tok_s_live = 0.0
    matched_live = False

    for row in live_rows:
        r_srv = str(row.get("server") or "").strip().lower()
        r_mod = str(row.get("model") or "").strip().lower()
        srv_ok = (not srv_norm) or (r_srv == srv_norm) or (not r_srv)
        mod_ok = (not mod_norm) or (r_mod == mod_norm) or (not r_mod)
        if not (srv_ok and mod_ok):
            continue
        if not r_srv and not r_mod:
            continue
        matched_live = True
        row_in_flight = _as_int(row.get("in_flight"))
        wait_gen = _as_int(row.get("waiting")) + _as_int(row.get("generating"))
        in_flight += max(row_in_flight, wait_gen)
        tok_s_window += _as_float(row.get("tok_s_throughput")) or 0.0
        tok_s_live += _as_float(row.get("tok_s_throughput_live")) or 0.0

    # Also honor gateway-side fields attached directly to server / model_stats rows.
    for srv in servers:
        s_name = str(srv.get("name") or "").strip().lower()
        if srv_norm and s_name != srv_norm:
            continue
        if not srv_norm and mod_norm:
            s_models = {m.lower() for m in _server_models(srv)}
            mstats = srv.get("model_stats") if isinstance(srv.get("model_stats"), dict) else {}
            if mod_norm not in s_models and mod_norm not in {str(k).lower() for k in mstats}:
                continue
        mstats = srv.get("model_stats") if isinstance(srv.get("model_stats"), dict) else {}
        if mod_norm and mstats:
            for mk, mv in mstats.items():
                if str(mk).strip().lower() == mod_norm and isinstance(mv, dict):
                    if not matched_live:
                        in_flight += _as_int(mv.get("in_flight"))
                        tok_s_window += _as_float(mv.get("tok_s_throughput")) or 0.0
                        tok_s_live += _as_float(mv.get("tok_s_throughput_live")) or 0.0
        elif not matched_live:
            in_flight += _as_int(srv.get("in_flight"))
            tok_s_window += _as_float(srv.get("tok_s_throughput")) or 0.0
            tok_s_live += _as_float(srv.get("tok_s_throughput_live")) or 0.0

    return in_flight, round(max(tok_s_window, tok_s_live), 2)


def _routed_count_for(
    *,
    host_ip: str | None,
    srv_url: str | None,
    model_name: str | None,
    ledger: dict[str, list[dict[str, Any]]],
    window: float,
) -> int:
    """Count URL ledger hits inside ``window`` attributable to this host/server/model."""
    from urllib.parse import urlsplit

    target_keys: set[str] = set()
    srv_ip: str | None = None
    srv_port: int | None = None
    if srv_url:
        parts = urlsplit(srv_url)
        srv_ip = normalize_ip(parts.hostname or "")
        scheme = (parts.scheme or "http").lower()
        srv_port = parts.port if parts.port is not None else (443 if scheme == "https" else 80 if scheme == "http" else None)
        exact = key_for(srv_ip, srv_port)
        if exact:
            target_keys.add(exact)

    mod_norm = (model_name or "").strip().lower()
    seen_ids: set[tuple] = set()
    count = 0
    for key, entries in ledger.items():
        key_host = key.rsplit(":", 1)[0].strip("[]")
        host_match = (
            (key in target_keys)
            or (bool(srv_ip) and key_host == srv_ip)
            or (bool(host_ip) and key_host == host_ip)
        )
        if not host_match:
            continue
        for entry in entries:
            if not _inside_window(entry, window):
                continue
            e_mod = str(entry.get("model") or "").strip().lower()
            if mod_norm:
                # Avoid letting traffic for a co-located model mask another pegged model.
                if e_mod and e_mod != mod_norm:
                    continue
                if not e_mod and key not in target_keys:
                    continue
            elif target_keys and key not in target_keys:
                continue
            dedupe = (
                entry.get("ts"),
                key,
                entry.get("api_key_hash"),
                entry.get("client_ip"),
                entry.get("model"),
            )
            if dedupe in seen_ids:
                continue
            seen_ids.add(dedupe)
            count += 1
    return count


def _active_peers_for_host_model(
    host_row: dict[str, Any] | None,
    *,
    srv_port: int | None,
    model_name: str | None,
) -> list[dict[str, Any]]:
    if not host_row:
        return []
    ports = host_row.get("ports") or []
    mod_norm = (model_name or "").strip().lower()
    matched_ports: list[dict[str, Any]] = []
    for pr in ports:
        if srv_port is not None and _as_int(pr.get("port")) == srv_port:
            matched_ports.append(pr)
        elif mod_norm and mod_norm in {str(m).strip().lower() for m in (pr.get("models") or [])}:
            matched_ports.append(pr)
    if not matched_ports:
        matched_ports = list(ports)

    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for pr in matched_ports:
        pnum = _as_int(pr.get("port"))
        for peer in pr.get("active_peers") or []:
            ip = str(peer.get("ip") or "")
            if not ip:
                continue
            by_key[(ip, pnum)] = {
                "ip": ip,
                "port": pnum,
                "connections": _as_int(
                    peer.get("connections") if peer.get("connections") is not None else peer.get("count", 1)
                ),
                "verdict": peer.get("verdict"),
                "explained": peer.get("explained"),
                "state": peer.get("state") or "ESTABLISHED",
            }
    return sorted(
        by_key.values(),
        key=lambda p: (bool(p.get("explained", True)), -_as_int(p.get("connections")), str(p.get("ip"))),
    )


def detect_unattributed_gpu_load(
    snapshot: dict[str, Any] | None,
    *,
    host_rows: list[dict[str, Any]] | None = None,
    ledger: dict[str, list[dict[str, Any]]] | None = None,
    window: float | None = None,
    live_stats: Any = None,
    util_threshold: float = GPU_PEGGED_UTIL_PCT,
    tok_s_threshold: float = GPU_LOW_GATEWAY_TOK_S,
) -> list[dict[str, Any]]:
    """Detect GPUs pegged >= 80% while gateway traffic to that server/model is absent."""
    from urllib.parse import urlsplit

    if not snapshot:
        return []
    gpu_hosts = list(snapshot.get("gpu_hosts") or [])
    servers = list(snapshot.get("servers") or [])
    ledger = ledger if ledger is not None else {}
    window = window_seconds() if window is None else window
    live_rows = _normalize_live_stats_rows(
        live_stats if live_stats is not None else snapshot.get("live_stats")
    )
    host_row_by_name = {str(h.get("host") or ""): h for h in (host_rows or [])}

    findings: list[dict[str, Any]] = []
    for gh in gpu_hosts:
        if not isinstance(gh, dict):
            continue
        host_name = str(gh.get("name") or "")
        host_ip = _host_ip(str(gh.get("url") or ""))
        gpus = [g for g in (gh.get("gpus") or []) if isinstance(g, dict)]
        if not gpus:
            continue

        # Collect processes from both gpu["processes"] (agent native) and host["procs"] (flat).
        procs_by_gpu: dict[int, list[dict[str, Any]]] = {}
        seen_gpu_pid: set[tuple[int, int]] = set()
        for g in gpus:
            g_idx = _as_int(g.get("index"))
            for p in g.get("processes") or []:
                if not isinstance(p, dict):
                    continue
                pid = _as_int(p.get("pid"))
                if pid and (g_idx, pid) in seen_gpu_pid:
                    continue
                if pid:
                    seen_gpu_pid.add((g_idx, pid))
                procs_by_gpu.setdefault(g_idx, []).append(p)
        for p in gh.get("procs") or []:
            if not isinstance(p, dict):
                continue
            g_idx_raw = p.get("gpu_index")
            g_idx = _as_int(g_idx_raw) if g_idx_raw is not None else -1
            pid = _as_int(p.get("pid"))
            if pid and (g_idx, pid) in seen_gpu_pid:
                continue
            if pid:
                seen_gpu_pid.add((g_idx, pid))
            procs_by_gpu.setdefault(g_idx, []).append(p)

        # Group pegged GPUs by (server_name, model_name).
        groups: dict[tuple[str | None, str | None], dict[str, Any]] = {}
        for g in gpus:
            util = _as_float(g.get("util_pct"))
            if util is None or util < util_threshold:
                continue
            g_idx = _as_int(g.get("index"))
            power = _as_float(g.get("power_w"))
            g_procs = list(procs_by_gpu.get(g_idx) or [])
            if not g_procs and -1 in procs_by_gpu:
                g_procs = list(procs_by_gpu[-1])

            if not g_procs:
                srv = _match_server_for_gpu(host_name, host_ip, g_idx, None, None, servers)
                s_name = str(srv.get("name")) if srv and srv.get("name") else None
                m_list = _server_models(srv) if srv else []
                m_name = m_list[0] if len(m_list) == 1 else None
                bucket_key = (s_name, m_name)
                bucket = groups.setdefault(
                    bucket_key,
                    {"server_obj": srv, "gpu_indices": set(), "utils": [], "powers": [], "pids": set()},
                )
                bucket["gpu_indices"].add(g_idx)
                bucket["utils"].append(util)
                if power is not None:
                    bucket["powers"].append(power)
                continue

            for p in g_procs:
                proc_server = str(p.get("server") or "").strip() or None
                proc_model = _proc_model(p)
                srv = _match_server_for_gpu(host_name, host_ip, g_idx, proc_server, proc_model, servers)
                s_name = proc_server or (str(srv.get("name")) if srv and srv.get("name") else None)
                m_name = proc_model
                if not m_name and srv:
                    m_list = _server_models(srv)
                    if len(m_list) == 1:
                        m_name = m_list[0]
                bucket_key = (s_name, m_name)
                bucket = groups.setdefault(
                    bucket_key,
                    {"server_obj": srv, "gpu_indices": set(), "utils": [], "powers": [], "pids": set()},
                )
                if bucket["server_obj"] is None and srv is not None:
                    bucket["server_obj"] = srv
                bucket["gpu_indices"].add(g_idx)
                bucket["utils"].append(util)
                if power is not None:
                    bucket["powers"].append(power)
                pid = _as_int(p.get("pid"))
                if pid > 0:
                    bucket["pids"].add(pid)

        host_row = host_row_by_name.get(host_name)
        for (s_name, m_name), bucket in sorted(
            groups.items(), key=lambda kv: (str(kv[0][0] or ""), str(kv[0][1] or ""))
        ):
            srv = bucket["server_obj"]
            srv_url = str(srv.get("url") or "") if isinstance(srv, dict) else None
            srv_port: int | None = None
            if srv_url:
                parts = urlsplit(srv_url)
                scheme = (parts.scheme or "http").lower()
                srv_port = parts.port if parts.port is not None else (
                    443 if scheme == "https" else 80 if scheme == "http" else None
                )
            gw_in_flight, gw_tok_s = _gateway_traffic_for(
                server_name=s_name,
                model_name=m_name,
                servers=servers,
                live_rows=live_rows,
            )
            routed_requests = _routed_count_for(
                host_ip=host_ip,
                srv_url=srv_url,
                model_name=m_name,
                ledger=ledger,
                window=window,
            )
            if gw_in_flight > 0 or gw_tok_s >= tok_s_threshold or routed_requests > 0:
                continue
            max_util = round(max(bucket["utils"]), 1)
            avg_power = (
                round(sum(bucket["powers"]) / len(bucket["powers"]), 1)
                if bucket["powers"]
                else None
            )
            active_peers = _active_peers_for_host_model(
                host_row, srv_port=srv_port, model_name=m_name
            )
            label = m_name or s_name or "GPU workload"
            findings.append({
                "host": host_name,
                "server": s_name,
                "model": m_name,
                "gpu_indices": sorted(bucket["gpu_indices"]),
                "max_util_pct": max_util,
                "avg_power_w": avg_power,
                "pids": sorted(bucket["pids"]),
                "gateway_in_flight": gw_in_flight,
                "gateway_tok_s": gw_tok_s,
                "routed_requests": routed_requests,
                "active_peers": active_peers,
                "reason": (
                    f"{label} pegged at {max_util:g}% GPU util on {host_name} "
                    f"with 0 in-flight gateway requests, {gw_tok_s:g} gateway tok/s, "
                    f"and 0 routed URL ledger hits in window"
                ),
            })
    return findings


NO_PORT_DATA_HINT = (
    "agent is not watching ports: set GPU_AGENT_WATCH_PORTS (e.g. 13313) and "
    "GPU_AGENT_TRUSTED_IPS in this host's agent environment, then recreate it "
    "(docker compose --profile gpu up -d --force-recreate llm-gpu-agent)"
)


def build_report(
    snapshot: dict[str, Any] | None,
    *,
    window: float | None = None,
    allowlist: dict[str, Any] | None = None,
    ledger: dict[str, list[dict[str, Any]]] | None = None,
    live_stats: Any = None,
) -> dict[str, Any]:
    """Join agent port data, allowlists and the URL ledger into one report."""
    hosts = list((snapshot or {}).get("gpu_hosts") or [])
    allowlist = allowlist if allowlist is not None else gateway_allowlist()
    window = window_seconds() if window is None else window
    ledger = ledger if ledger is not None else ledger_snapshot(window)
    local_ips = local_interface_ips()
    proxy_entries = _entries_by_ip(allowlist.get("trusted_proxy_cidrs") or [])
    exclude_entries = _entries_by_ip(allowlist.get("rate_limit_exclude_ips") or [])

    host_rows: list[dict[str, Any]] = []
    totals = {
        "hosts": len(hosts),
        "hosts_reporting": 0,
        "ports_watched": 0,
        "ports_listening": 0,
        "hits": 0,
        "hits_unapproved": 0,
        "hits_unexplained": 0,
        "peers": 0,
        "peers_unexplained": 0,
        "routed_requests": 0,
    }
    verdict_counts = {name: 0 for name in VERDICTS}

    for host in hosts:
        name = str(host.get("name") or "")
        doc = host.get("port_access") if isinstance(host.get("port_access"), dict) else None
        if not doc:
            host_rows.append({
                "host": name,
                "url": host.get("url"),
                "agent_ok": False,
                "reporting": False,
                "error": host.get("error") or NO_PORT_DATA_HINT,
                "ports": [],
                "ports_watched": 0,
                "hits": 0,
                "hits_unapproved": 0,
                "hits_unexplained": 0,
                "gateway_hits": 0,
                "outside_hits": 0,
                "egress_ip": None,
                "trusted_ips": [],
                "approved_configured": False,
                "observed_at": None,
            })
            continue

        host_ip = _host_ip(str(host.get("url") or ""))
        agent_trusted = normalize_ip_list(doc.get("trusted_ips") or [])
        doc_totals = doc.get("totals") if isinstance(doc.get("totals"), dict) else {}
        approved_configured = bool(doc_totals.get("approved_configured"))
        egress_cache: dict[Any, str | None] = {}
        rows: list[dict[str, Any]] = []
        host_hits = host_unapproved = host_unexplained = 0
        host_routed = 0
        seen_keys: set[str] = set()

        for port_row in doc.get("ports") or []:
            if not isinstance(port_row, dict):
                continue
            try:
                port = int(port_row.get("port"))
            except (TypeError, ValueError):
                continue
            key = key_for(host_ip, port)
            routed = [e for e in (ledger.get(key) or []) if _inside_window(e, window)]
            if key:
                seen_keys.add(key)
            # The gateway routes to *this* host, so every ledger entry whose
            # host matches explains this host's traffic; ``peers[].tokens``
            # narrows it per IP.
            # Fallback to host-level entries only when the exact port has none,
            # so a proxy rewriting :8000 to :8111 still shows up as a candidate.
            routed_here = routed or _ledger_for_host(ledger, host_ip, window)
            routed_ips = {normalize_ip(str(e.get("client_ip") or "")) for e in routed_here}
            routed_ips.discard("")
            port_routed = bool(routed_here)
            egress = None if host_ip is None else _egress(egress_cache, host_ip, port)
            port_hits = _as_int(port_row.get("hits"))
            port_hits_unapproved = _as_int(port_row.get("hits_unapproved"))

            peers = []
            for peer in (port_row.get("peers") or [])[:MAX_PEERS_PER_PORT]:
                if not isinstance(peer, dict):
                    continue
                ip = normalize_ip(str(peer.get("ip") or ""))
                peer_trusted = bool(peer.get("trusted"))
                peer_routed = bool(ip) and ip in routed_ips
                # The agent only knows its own allowlist; the gateway's proxy
                # trust is a host-level rule the agent never sees.
                row = dict(peer)
                row["ip"] = ip or str(peer.get("ip") or "")
                verdict = classify_peer(
                    ip,
                    egress_ip=egress,
                    agent_trusted=peer_trusted,
                    gateway_routed=peer_routed,
                    port_routed=port_routed,
                    allowlist=allowlist,
                    local_ips=local_ips,
                )
                hits = _as_int(row.get("hits"))
                if not verdict["explained"]:
                    host_unexplained += hits
                verdict_counts[verdict["verdict"]] = verdict_counts.get(verdict["verdict"], 0) + 1
                row["gateway_routed"] = peer_routed
                row["verdict"] = verdict["verdict"]
                row["reasons"] = verdict["reasons"]
                row["explained"] = verdict["explained"]
                row["last_seen"] = _latest(row.get("last_seen"), row.get("recent"))
                peers.append(row)
            attach_tokens(peers, routed_here)

            active_peers = _enrich_socket_peers(
                port_row.get("active_peers"),
                egress=egress,
                agent_trusted=agent_trusted,
                routed_ips=routed_ips,
                routed_here=routed_here,
                port_routed=port_routed,
                allowlist=allowlist,
                local_ips=local_ips,
                state="ESTABLISHED",
            )
            time_wait_peers = _enrich_socket_peers(
                port_row.get("time_wait_peers"),
                egress=egress,
                agent_trusted=agent_trusted,
                routed_ips=routed_ips,
                routed_here=routed_here,
                port_routed=port_routed,
                allowlist=allowlist,
                local_ips=local_ips,
                state="TIME_WAIT",
            )
            raw_active_conns = port_row.get("active_connections")
            if raw_active_conns is not None:
                active_connections = _as_int(raw_active_conns)
            else:
                active_connections = sum(
                    _as_int(
                        p.get("connections") if p.get("connections") is not None else p.get("count", 1)
                    )
                    for p in active_peers
                )

            host_hits += port_hits
            host_unapproved += port_hits_unapproved
            host_routed += len(routed)
            rows.append({
                "port": port,
                "source": port_row.get("source"),
                "kind": port_row.get("kind"),
                "workload": port_row.get("workload") if isinstance(port_row.get("workload"), dict) else None,
                "engines": list(port_row.get("engines") or []),
                "models": list(port_row.get("models") or []),
                "listening": bool(port_row.get("listening")),
                "hits": port_hits,
                "hits_unapproved": port_hits_unapproved,
                "gateway_routed": port_routed,
                "active_connections": active_connections,
                "active_peers": active_peers,
                "time_wait_peers": time_wait_peers,
                "peers": sorted(peers, key=lambda p: (-_as_int(p.get("hits")), str(p.get("ip")))),
                "routed": summarize(routed),
            })

        totals["hosts_reporting"] += 1
        totals["ports_watched"] += len(rows)
        totals["ports_listening"] += sum(1 for r in rows if r["listening"])
        totals["hits"] += host_hits
        totals["hits_unapproved"] += host_unapproved
        totals["hits_unexplained"] += host_unexplained
        totals["peers"] += sum(len(r["peers"]) for r in rows)
        totals["peers_unexplained"] += sum(
            1 for r in rows for p in r["peers"] if not p.get("explained", True)
        )
        totals["routed_requests"] += host_routed
        host_rows.append({
            "host": name,
            "url": host.get("url"),
            "agent_ok": host.get("status") != "unreachable",
            "reporting": True,
            "error": doc.get("error"),
            "observed_at": doc.get("observed_at"),
            "egress_ip": (egress_cache.get(rows[0]["port"]) if rows else None),
            "egress_ips": {str(k): v for k, v in egress_cache.items() if k is not None},
            "trusted_ips": agent_trusted,
            "approved_configured": approved_configured,
            "ports": rows,
            "ports_watched": len(rows),
            "hits": host_hits,
            "hits_unapproved": host_unapproved,
            "hits_unexplained": host_unexplained,
            "gateway_hits": sum(r["routed"]["requests"] for r in rows),
            "outside_hits": host_unexplained,
            "note": doc.get("note"),
        })

    unexplained_total = totals["hits_unexplained"]
    sorted_hosts = sorted(host_rows, key=lambda h: (-h["hits_unexplained"], str(h["host"])))
    unattributed = detect_unattributed_gpu_load(
        snapshot,
        host_rows=sorted_hosts,
        ledger=ledger,
        window=window,
        live_stats=live_stats,
    )
    totals["unattributed_gpu_load"] = len(unattributed)
    explanation = (
        "Hits are connections the GPU agent observed on ports that serve models. "
        "A hit is 'explained' when the agent's own allowlist approved the address, "
        "when it matches TRUSTED_PROXY_CIDRS, when it is this gateway's own egress "
        "address, or when the gateway recently routed to that port. Everything else "
        "reached the model without going through this gateway."
    )
    if unattributed:
        explanation += (
            f" {len(unattributed)} GPU workload(s) show high utilization (>=80%) "
            "with little or no matching gateway traffic (in_flight=0, tok/s<5, "
            "and no routed URL ledger hits in window)."
        )
    return {
        "hosts": sorted_hosts,
        "deployed_servers": build_deployed_servers_map(
            snapshot, allowlist=allowlist, host_rows=sorted_hosts
        ),
        "unattributed_gpu_load": unattributed,
        "totals": {
            **totals,
            "by_verdict": verdict_counts,
            "hits_cumulative": sum(
                _as_int((h.get("port_access") or {}).get("totals", {}).get("hits_cumulative"))
                for h in hosts if isinstance(h.get("port_access"), dict)
            ),
        },
        "allowlist": {
            "trusted_proxy_cidrs": proxy_entries,
            "rate_limit_exclude_ips": exclude_entries,
            "rate_limit_exclude_configured": bool(exclude_entries),
            "sources": sorted({s for e in proxy_entries for s in e["sources"]}),
        },
        "ledger": {
            "enabled": ledger_enabled(),
            "entries": sum(len(v) for v in ledger.values()),
            "hosts": len(ledger),
            "window_seconds": window,
            "note": (
                "URL ledger is per-process: empty right after a restart, and it "
                "cannot see requests that never went through the gateway."
            ),
        },
        "severity": _severity(totals, host_rows, unattributed),
        "explanation": explanation,
    }


def _egress(cache: dict, host_ip: str, port: Any) -> str | None:
    """Cached per port; keeps the port-by-port probe honest but cheap."""
    if port not in cache:
        cache[port] = egress_ip_for(host_ip, port)
    return cache[port]


def _severity(
    totals: dict,
    hosts: list[dict],
    unattributed_gpu_load: list[dict] | None = None,
) -> str:
    """Alert only on hits nobody can account for; never label an agent a liar."""
    if totals.get("hosts", 0) == 0:
        return "empty"
    if totals.get("hosts_reporting", 0) == 0:
        if unattributed_gpu_load:
            return "unattributed_gpu_load"
        return "no_agent_data"
    if totals.get("hits_unexplained", 0) > 0:
        return "unexplained_hits"
    if unattributed_gpu_load:
        return "unattributed_gpu_load"
    if any(not h.get("approved_configured", True) for h in hosts if h.get("reporting")):
        return "no_allowlist"
    return "clean"


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _inside_window(entry: dict[str, Any], window: float) -> bool:
    ts = entry.get("ts")
    if not isinstance(ts, (int, float)):
        return False
    return (time.time() - ts) <= window


def _host_ip(url: str) -> str | None:
    """Host part of a GPU-agent URL (no scheme/port juggling)."""
    if not url:
        return None
    from urllib.parse import urlparse

    try:
        return normalize_ip(urlparse(url).hostname or "") or None
    except ValueError:
        return None


def _ledger_for_host(
    ledger: dict[str, list[dict[str, Any]]], host_ip: str | None, window: float
) -> list[dict[str, Any]]:
    """Every ledger entry that pointed at this host, any port."""
    if not host_ip:
        return []
    out: list[dict[str, Any]] = []
    for key, entries in ledger.items():
        if key.rsplit(":", 1)[0] != host_ip:
            continue
        out.extend(e for e in entries if _inside_window(e, window))
    return out


# --------------------------------------------------------------------------- #
# Identity enrichment (one short DB read; skipped when no DB / no rows)
# --------------------------------------------------------------------------- #
async def enrich_identities(report: dict[str, Any]) -> dict[str, Any]:
    """Fill ``owner_name`` / ``owner_email`` / ``key_prefix`` on token rows.

    Only key *prefixes* and owner identity are attached -- never a key hash the
    caller did not already have. Never raises: a report without names is still a
    correct report, and this endpoint must not 500 because a DB is busy.
    """
    hashes: set[str] = set()
    owner_ids: set[str] = set()
    for host in report.get("hosts") or []:
        for port in host.get("ports") or []:
            for row in (port.get("routed") or {}).get("tokens") or []:
                if row.get("api_key_hash"):
                    hashes.add(str(row["api_key_hash"]))
                if row.get("owner_id"):
                    owner_ids.add(str(row["owner_id"]))
            for peer in port.get("peers") or []:
                for row in peer.get("tokens") or []:
                    if row.get("api_key_hash"):
                        hashes.add(str(row["api_key_hash"]))
                    if row.get("owner_id"):
                        owner_ids.add(str(row["owner_id"]))
    if not hashes and not owner_ids:
        return report

    try:
        from sqlalchemy import select

        from ..database import get_session_context
        from ..models import APIKey, Owner

        async with get_session_context() as session:
            key_rows = (
                (
                    await session.execute(
                        select(APIKey.key_hash, APIKey.prefix, APIKey.owner_id).where(
                            APIKey.key_hash.in_(list(hashes))
                        )
                    )
                ).all()
                if hashes
                else []
            )
            owner_rows = (
                (
                    await session.execute(
                        select(Owner.id, Owner.name, Owner.email).where(Owner.id.in_(list(owner_ids)))
                    )
                ).all()
                if owner_ids
                else []
            )
    except Exception:  # pragma: no cover - DB optional for this panel
        logger.debug("port_access: identity enrichment skipped", exc_info=True)
        return report

    # APIKey has no display-name column; the prefix is the only human handle.
    by_hash = {str(r[0]): {"prefix": r[1], "owner_id": r[2]} for r in key_rows}
    by_owner = {str(r[0]): {"name": r[1], "email": r[2]} for r in owner_rows}

    def fill(row: dict[str, Any]) -> None:
        hit = by_hash.get(str(row.get("api_key_hash") or ""))
        if hit:
            if not row.get("key_prefix") and hit.get("prefix"):
                row["key_prefix"] = key_prefix(hit["prefix"]) or str(hit["prefix"])[:12]
            owner_id = str(hit.get("owner_id") or row.get("owner_id") or "")
            if owner_id and not row.get("owner_id"):
                row["owner_id"] = owner_id
        owner = by_owner.get(str(row.get("owner_id") or ""))
        if owner:
            row["owner_name"] = owner.get("name")
            row["owner_email"] = owner.get("email")

    for host in report.get("hosts") or []:
        for port in host.get("ports") or []:
            for row in (port.get("routed") or {}).get("tokens") or []:
                fill(row)
            for peer in port.get("peers") or []:
                for row in peer.get("tokens") or []:
                    fill(row)
    return report


# --------------------------------------------------------------------------- #
# Direct Port Access Trace Recorder (in-memory ring + optional Redis mirror)
# --------------------------------------------------------------------------- #
_trace_redis_client: Any = None
_trace_redis_url: str | None = None


def trace_cooldown_seconds() -> float:
    """Cooldown between unchanged continuous direct-access trace records."""
    return _env_float("PORT_ACCESS_TRACE_COOLDOWN_S", 15.0, 0.0, 3600.0)


def _get_trace_redis() -> Any:
    global _trace_redis_client, _trace_redis_url
    url = (os.getenv("REDIS_URL") or "").strip()
    if not url:
        return None
    if _trace_redis_client is None or _trace_redis_url != url:
        try:
            import redis.asyncio as aioredis  # type: ignore[import-untyped]
        except Exception:
            return None
        _trace_redis_client = aioredis.from_url(url, encoding="utf-8", decode_responses=True)
        _trace_redis_url = url
    return _trace_redis_client


async def _push_trace_to_redis(entries: list[dict[str, Any]]) -> None:
    client = _get_trace_redis()
    if client is None or not entries:
        return
    try:
        pipe = client.pipeline(transaction=False)
        for item in entries:
            pipe.lpush(_DIRECT_TRACES_REDIS_KEY, json.dumps(item, default=str))
        pipe.ltrim(_DIRECT_TRACES_REDIS_KEY, 0, MAX_DIRECT_TRACES - 1)
        await pipe.execute()
    except Exception:
        logger.debug("port_access: redis trace publish failed", exc_info=True)


def _schedule_trace_redis_push(entries: list[dict[str, Any]]) -> None:
    if not (os.getenv("REDIS_URL") or "").strip() or not entries:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        loop.create_task(_push_trace_to_redis(entries))
    except Exception:
        logger.debug("port_access: schedule redis trace push failed", exc_info=True)


def _is_gateway_self_trace(item: dict[str, Any]) -> bool:
    """True when a trace represents the gateway's own egress or routed traffic."""
    if not isinstance(item, dict):
        return False
    verdict = str(item.get("verdict") or "")
    reasons = [str(r) for r in (item.get("reasons") or []) if r]
    if verdict == VERDICT_GATEWAY:
        return True
    if "self" in reasons:
        return True
    egress = normalize_ip(str(item.get("egress_ip") or ""))
    peer = normalize_ip(str(item.get("peer_ip") or ""))
    if egress and peer and peer == egress:
        return True
    return False


class DirectPortTraceStore:
    """Thread-safe ring buffer capturing direct/unexplained port & GPU access traces."""

    def __init__(self, max_entries: int = MAX_DIRECT_TRACES) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(1, int(max_entries))
        self._traces: deque[dict[str, Any]] = deque(maxlen=self._max_entries)
        self._peer_watermarks: dict[tuple[str, int, str], dict[str, Any]] = {}
        self._gpu_watermarks: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._last_diagnostics: dict[str, Any] = {
            "hosts_total": 0,
            "hosts_reporting": 0,
            "ports_watched": 0,
            "ports_listening": 0,
            "active_socket_peers": 0,
            "routed_connections": 0,
            "direct_candidates": 0,
            "excluded_trusted": 0,
            "excluded_self_egress": 0,
            "excluded_gpu_noise": 0,
            "cooldown_suppressed": 0,
            "unexplained_connections": 0,
            "recorded_traces": 0,
            "last_snapshot_at": None,
            "redis_replication": "local-only",
        }

    def clear(self) -> None:
        with self._lock:
            self._traces.clear()
            self._peer_watermarks.clear()
            self._gpu_watermarks.clear()

    def get_diagnostics(self) -> dict[str, Any]:
        with self._lock:
            out = dict(self._last_diagnostics)
            out["recorded_traces"] = len(self._traces)
        return out

    def list_traces(
        self,
        *,
        limit: int = 100,
        host: str | None = None,
        unexplained_only: bool = False,
        include_self: bool = False,
    ) -> list[dict[str, Any]]:
        host_filter = (host or "").strip().lower()
        with self._lock:
            items = list(self._traces)
        if not include_self:
            items = [it for it in items if not _is_gateway_self_trace(it)]
        return _filter_trace_items(
            items,
            limit=limit,
            host_filter=host_filter,
            unexplained_only=unexplained_only,
        )

    def get_direct_caller_ips(
        self,
        *,
        window_seconds: int = 300,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate external direct caller IPs seen within window_seconds."""
        ts = float(now_ts if now_ts is not None else time.time())
        cutoff = ts - max(1, int(window_seconds))
        by_ip: dict[str, dict[str, Any]] = {}
        with self._lock:
            items = list(self._traces)
        for item in items:
            if _is_gateway_self_trace(item):
                continue
            item_ts = _as_float(item.get("ts"))
            if item_ts is None or item_ts < cutoff:
                continue
            raw_ips = [item.get("peer_ip")] + list(item.get("peer_ips") or [])
            egress_norm = normalize_ip(str(item.get("egress_ip") or ""))
            seen_ips: set[str] = set()
            for raw in raw_ips:
                norm = normalize_ip(str(raw or ""))
                if not norm or norm == egress_norm or norm in seen_ips:
                    continue
                seen_ips.add(norm)
                entry = by_ip.get(norm)
                hits = max(_as_int(item.get("hits_delta")), _as_int(item.get("active_connections")), 1)
                target = f"{item.get('host') or ''}:{item.get('port')}" if item.get("port") is not None else str(item.get("host") or "")
                models = [str(m) for m in (item.get("models") or []) if m]
                if entry is None:
                    by_ip[norm] = {
                        "ip": norm,
                        "ip_display": norm,
                        "real_ip": None,
                        "last_seen_ts": item_ts,
                        "request_count": hits,
                        "models": list(models),
                        "target": target,
                    }
                else:
                    if item_ts > entry["last_seen_ts"]:
                        entry["last_seen_ts"] = item_ts
                    entry["request_count"] += hits
                    for m in models:
                        if m not in entry["models"]:
                            entry["models"].append(m)
                    if not entry["target"] and target:
                        entry["target"] = target

        out: list[dict[str, Any]] = []
        for entry in sorted(by_ip.values(), key=lambda e: -e["last_seen_ts"]):
            target = entry.get("target") or "model port"
            out.append({
                "ip": entry["ip"],
                "ip_display": entry["ip_display"],
                "real_ip": None,
                "last_seen_seconds_ago": max(0, int(ts - entry["last_seen_ts"])),
                "user_agent": None,
                "client_tool": f"direct · {target}",
                "request_count": entry["request_count"],
                "last_method": None,
                "last_path": None,
                "models": entry["models"],
                "direct": True,
            })
        return out

    def record_from_report(
        self,
        report: dict[str, Any],
        *,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Extract and record direct port access and unattributed GPU load events."""
        if not isinstance(report, dict) or report.get("disabled"):
            return []

        ts = float(now_ts if now_ts is not None else time.time())
        iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        cooldown = trace_cooldown_seconds()
        gpu_cooldown = max(cooldown, 60.0)

        deployed_by_host_port: dict[tuple[str, int], dict[str, Any]] = {}
        for dep in report.get("deployed_servers") or []:
            if not isinstance(dep, dict):
                continue
            d_host = normalize_ip(str(dep.get("host") or "")) or str(dep.get("host") or "")
            d_port = dep.get("port")
            if d_host and isinstance(d_port, int):
                deployed_by_host_port[(d_host, d_port)] = dep

        known_egress_ips: set[str] = set()
        for host_row in report.get("hosts") or []:
            if isinstance(host_row, dict) and host_row.get("egress_ip"):
                norm_eg = normalize_ip(str(host_row.get("egress_ip")))
                if norm_eg:
                    known_egress_ips.add(norm_eg)

        recorded: list[dict[str, Any]] = []
        secops_events: list[dict[str, Any]] = []
        diag = {
            "hosts_total": len(report.get("hosts") or []),
            "hosts_reporting": 0,
            "ports_watched": 0,
            "ports_listening": 0,
            "active_socket_peers": 0,
            "routed_connections": 0,
            "direct_candidates": 0,
            "excluded_trusted": 0,
            "excluded_self_egress": 0,
            "excluded_gpu_noise": 0,
            "cooldown_suppressed": 0,
            "unexplained_connections": 0,
            "last_snapshot_at": iso,
        }

        with self._lock:
            for host_row in report.get("hosts") or []:
                if not isinstance(host_row, dict) or not host_row.get("reporting"):
                    continue
                diag["hosts_reporting"] += 1
                host_name = str(host_row.get("host") or "")
                host_url = host_row.get("url")
                host_ip = _host_ip(str(host_url or "")) or ""
                egress_ip = host_row.get("egress_ip")

                for port_row in host_row.get("ports") or []:
                    if not isinstance(port_row, dict):
                        continue
                    try:
                        port = int(port_row.get("port"))
                    except (TypeError, ValueError):
                        continue
                    diag["ports_watched"] += 1
                    if port_row.get("listening"):
                        diag["ports_listening"] += 1
                    dep = deployed_by_host_port.get((host_ip, port))
                    server_name = dep.get("server") if dep else None
                    access_mode = (dep.get("access_mode") if dep else None) or "direct"
                    models = list(
                        port_row.get("models")
                        or (dep.get("models") if dep else [])
                        or []
                    )
                    port_routed = bool(port_row.get("gateway_routed"))

                    merged_peers = _merge_port_peers(port_row)
                    for peer_ip, info in merged_peers.items():
                        diag["active_socket_peers"] += 1
                        verdict = str(info.get("verdict") or VERDICT_UNEXPLAINED)
                        explained = bool(info.get("explained", True))
                        gateway_routed = bool(info.get("gateway_routed"))
                        reasons = [str(r) for r in (info.get("reasons") or []) if r]
                        # Always exclude the gateway's own egress / self / routed traffic by default.
                        norm_peer = normalize_ip(peer_ip)
                        if verdict == VERDICT_GATEWAY:
                            diag["routed_connections"] += 1
                            diag["excluded_self_egress"] += 1
                            continue
                        if "self" in reasons:
                            diag["excluded_self_egress"] += 1
                            continue
                        if norm_peer and norm_peer in known_egress_ips:
                            diag["excluded_self_egress"] += 1
                            continue
                        # Record unexplained traffic or non-gateway direct/proxy/local hits.
                        if explained and gateway_routed:
                            diag["routed_connections"] += 1
                            continue
                        if explained and any(r in ("allowlist", "trusted_proxy") for r in reasons):
                            diag["excluded_trusted"] += 1
                        diag["direct_candidates"] += 1
                        if not explained:
                            diag["unexplained_connections"] += 1

                        total_hits = _as_int(info.get("hits"))
                        active_conns = _as_int(info.get("active_connections"))
                        tw_conns = _as_int(info.get("recent_time_wait"))
                        total_conns = _as_int(info.get("connections"))
                        if total_hits == 0 and active_conns == 0 and tw_conns == 0 and total_conns == 0:
                            continue

                        wm_key = (host_name, port, peer_ip)
                        prev = self._peer_watermarks.get(wm_key)
                        hits_delta = (
                            max(0, total_hits - int(prev["hits"]))
                            if prev is not None
                            else total_hits
                        )
                        active_increased = prev is None or active_conns > int(prev["active"])
                        tw_increased = prev is None or tw_conns > int(prev["tw"])
                        verdict_changed = prev is None or verdict != str(prev["verdict"])
                        cooled_down = prev is None or (ts - float(prev["ts"])) >= cooldown

                        should_record = False
                        if hits_delta > 0:
                            should_record = True
                        elif prev is None:
                            should_record = True
                        elif (active_conns > 0 and active_increased) or (tw_conns > 0 and tw_increased):
                            should_record = True
                        elif verdict_changed:
                            should_record = True
                        elif not explained and (active_conns > 0 or tw_conns > 0) and cooled_down:
                            should_record = True

                        if not should_record:
                            diag["cooldown_suppressed"] += 1
                            continue

                        self._peer_watermarks[wm_key] = {
                            "hits": total_hits,
                            "active": active_conns,
                            "tw": tw_conns,
                            "verdict": verdict,
                            "ts": ts,
                        }

                        socket_states: list[str] = []
                        if active_conns > 0:
                            socket_states.append("ESTABLISHED")
                        if tw_conns > 0:
                            socket_states.append("TIME_WAIT")
                        if not socket_states and total_hits > 0:
                            socket_states.append("COMPLETED")

                        severity = "high" if not explained else "medium"
                        event_type = "direct_port_hit" if hits_delta > 0 or total_hits > 0 else "active_socket"
                        target_label = f"{host_name}:{port}" if host_name else f":{port}"
                        detail_parts = [f"{peer_ip} -> {target_label}"]
                        if hits_delta > 0:
                            detail_parts.append(f"+{hits_delta} hits (total {total_hits})")
                        elif total_hits > 0:
                            detail_parts.append(f"{total_hits} total hits")
                        if active_conns > 0:
                            detail_parts.append(f"{active_conns} ESTABLISHED")
                        if tw_conns > 0:
                            detail_parts.append(f"{tw_conns} TIME_WAIT")
                        detail_parts.append(f"verdict={verdict}")
                        if models:
                            detail_parts.append(f"models={', '.join(models[:3])}")

                        trace_item = {
                            "trace_id": uuid.uuid4().hex[:16],
                            "timestamp": info.get("last_seen") or iso,
                            "ts": ts,
                            "event_type": event_type,
                            "host": host_name,
                            "host_url": host_url,
                            "port": port,
                            "server": server_name,
                            "models": models,
                            "peer_ip": peer_ip,
                            "verdict": verdict,
                            "explained": explained,
                            "severity": severity,
                            "access_mode": access_mode,
                            "gateway_routed": port_routed,
                            "reasons": reasons,
                            "hits_delta": hits_delta,
                            "total_hits": total_hits,
                            "active_connections": active_conns,
                            "recent_time_wait": tw_conns,
                            "socket_states": socket_states,
                            "worker_pids": [],
                            "gpu_indices": [],
                            "util_pct": None,
                            "power_w": None,
                            "gateway_inflight": None,
                            "gateway_tok_s": None,
                            "routed_requests": _as_int((port_row.get("routed") or {}).get("requests")),
                            "egress_ip": egress_ip,
                            "tokens": list(info.get("tokens") or []),
                            "detail": " · ".join(detail_parts),
                        }
                        self._traces.appendleft(trace_item)
                        recorded.append(trace_item)
                        if not explained:
                            secops_events.append({
                                "event_type": "direct_port_access",
                                "decision": verdict,
                                "ip_address": peer_ip,
                                "resource": f"{host_name}:{port}",
                                "timestamp": trace_item["timestamp"],
                                "metadata": {
                                    "host": host_name,
                                    "port": port,
                                    "server": server_name,
                                    "models": models,
                                    "hits_delta": hits_delta,
                                    "total_hits": total_hits,
                                    "active_connections": active_conns,
                                    "recent_time_wait": tw_conns,
                                    "reasons": reasons,
                                    "trace_id": trace_item["trace_id"],
                                },
                            })

            for finding in report.get("unattributed_gpu_load") or []:
                if not isinstance(finding, dict):
                    continue
                host_name = str(finding.get("host") or "")
                server_name = finding.get("server")
                model_name = finding.get("model")
                pids = sorted(_as_int(p) for p in (finding.get("pids") or []) if _as_int(p) > 0)
                active_peers = [p for p in (finding.get("active_peers") or []) if isinstance(p, dict)]
                active_peer_ips = sorted({
                    norm
                    for p in active_peers
                    for norm in [normalize_ip(str(p.get("ip") or ""))]
                    if norm and norm not in known_egress_ips
                })
                matched_dep = next(
                    (
                        d
                        for d in (report.get("deployed_servers") or [])
                        if isinstance(d, dict) and server_name and d.get("server") == server_name
                    ),
                    None,
                )
                # Ignore self/monitor-only GPU load noise on servers registered in the gateway
                # unless an actual external direct caller IP is connected.
                if matched_dep is not None and not active_peer_ips:
                    diag["excluded_gpu_noise"] += 1
                    continue
                util_pct = _as_float(finding.get("max_util_pct"))
                gpu_key = (host_name, str(server_name or ""), str(model_name or ""))
                prev = self._gpu_watermarks.get(gpu_key)

                sig = (tuple(pids), tuple(active_peer_ips))
                util_jump = (
                    prev is not None
                    and util_pct is not None
                    and prev.get("util_pct") is not None
                    and abs(util_pct - float(prev["util_pct"])) >= 5.0
                )
                cooled_down = prev is None or (ts - float(prev["ts"])) >= gpu_cooldown
                if prev is not None and prev.get("sig") == sig and not util_jump and not cooled_down:
                    continue

                self._gpu_watermarks[gpu_key] = {
                    "sig": sig,
                    "util_pct": util_pct,
                    "ts": ts,
                }

                matched_dep = next(
                    (
                        d
                        for d in (report.get("deployed_servers") or [])
                        if isinstance(d, dict) and server_name and d.get("server") == server_name
                    ),
                    None,
                )
                matched_host = next(
                    (
                        h
                        for h in (report.get("hosts") or [])
                        if isinstance(h, dict) and h.get("host") == host_name
                    ),
                    None,
                )
                models = [model_name] if model_name else list((matched_dep or {}).get("models") or [])
                first_peer_ip = active_peer_ips[0] if active_peer_ips else None
                trace_item = {
                    "trace_id": uuid.uuid4().hex[:16],
                    "timestamp": iso,
                    "ts": ts,
                    "event_type": "unattributed_gpu_load",
                    "host": host_name,
                    "host_url": (matched_host or {}).get("url"),
                    "port": (matched_dep or {}).get("port"),
                    "server": server_name,
                    "models": models,
                    "peer_ip": first_peer_ip,
                    "peer_ips": active_peer_ips,
                    "verdict": "unattributed_gpu_load",
                    "explained": False,
                    "severity": "high",
                    "access_mode": (matched_dep or {}).get("access_mode") or "gpu_process",
                    "gateway_routed": False,
                    "reasons": ["gpu_pegged_without_gateway_traffic"],
                    "hits_delta": 0,
                    "total_hits": 0,
                    "active_connections": sum(
                        _as_int(p.get("connections") if p.get("connections") is not None else p.get("count", 1))
                        for p in active_peers
                    ),
                    "recent_time_wait": 0,
                    "socket_states": ["GPU_ACTIVE"] + (["ESTABLISHED"] if active_peers else []),
                    "worker_pids": pids,
                    "gpu_indices": list(finding.get("gpu_indices") or []),
                    "util_pct": util_pct,
                    "power_w": _as_float(finding.get("avg_power_w")),
                    "gateway_inflight": _as_int(finding.get("gateway_in_flight")),
                    "gateway_tok_s": _as_float(finding.get("gateway_tok_s")),
                    "routed_requests": _as_int(finding.get("routed_requests")),
                    "egress_ip": (matched_host or {}).get("egress_ip"),
                    "tokens": [],
                    "detail": str(finding.get("reason") or "Unattributed GPU load"),
                }
                self._traces.appendleft(trace_item)
                recorded.append(trace_item)
                secops_events.append({
                    "event_type": "unattributed_gpu_load",
                    "decision": "unattributed_gpu_load",
                    "ip_address": first_peer_ip,
                    "resource": f"{host_name}:{server_name or model_name or 'gpu'}",
                    "timestamp": iso,
                    "metadata": {
                        "host": host_name,
                        "server": server_name,
                        "model": model_name,
                        "gpu_indices": trace_item["gpu_indices"],
                        "util_pct": util_pct,
                        "worker_pids": pids,
                        "trace_id": trace_item["trace_id"],
                    },
                })

            self._last_diagnostics = {
                **diag,
                "recorded_traces": len(self._traces),
                "redis_replication": "configured" if _trace_redis_client is not None else "local-only",
            }

        if recorded:
            _schedule_trace_redis_push(recorded)
        for ev in secops_events:
            _emit_secops_trace_event(ev)
        return recorded


def _merge_port_peers(port_row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Combine peer history, ESTABLISHED sockets and TIME_WAIT sockets per peer IP."""
    merged: dict[str, dict[str, Any]] = {}

    def _ensure(ip: str, raw: dict[str, Any]) -> dict[str, Any]:
        slot = merged.get(ip)
        if slot is None:
            slot = {
                "hits": 0,
                "connections": 0,
                "active_connections": 0,
                "recent_time_wait": 0,
                "verdict": raw.get("verdict") or VERDICT_UNEXPLAINED,
                "explained": bool(raw.get("explained", True)),
                "gateway_routed": bool(raw.get("gateway_routed")),
                "reasons": list(raw.get("reasons") or []),
                "last_seen": raw.get("last_seen"),
                "tokens": list(raw.get("tokens") or []),
            }
            merged[ip] = slot
        else:
            if raw.get("verdict") == VERDICT_UNEXPLAINED or not raw.get("explained", True):
                slot["verdict"] = raw.get("verdict") or VERDICT_UNEXPLAINED
                slot["explained"] = False
            if raw.get("gateway_routed"):
                slot["gateway_routed"] = True
            for r in raw.get("reasons") or []:
                if r not in slot["reasons"]:
                    slot["reasons"].append(r)
            slot["last_seen"] = _latest(slot.get("last_seen"), raw.get("last_seen"))
            if not slot["tokens"] and raw.get("tokens"):
                slot["tokens"] = list(raw.get("tokens") or [])
        return slot

    for peer in port_row.get("peers") or []:
        if not isinstance(peer, dict):
            continue
        ip = normalize_ip(str(peer.get("ip") or "")) or str(peer.get("ip") or "").strip()
        if not ip:
            continue
        slot = _ensure(ip, peer)
        slot["hits"] = max(slot["hits"], _as_int(peer.get("hits")))
        slot["connections"] = max(slot["connections"], _as_int(peer.get("connections")))

    for peer in port_row.get("active_peers") or []:
        if not isinstance(peer, dict):
            continue
        ip = normalize_ip(str(peer.get("ip") or "")) or str(peer.get("ip") or "").strip()
        if not ip:
            continue
        slot = _ensure(ip, peer)
        count = _as_int(
            peer.get("connections")
            if peer.get("connections") is not None
            else peer.get("count", peer.get("sockets", 1))
        )
        slot["active_connections"] += count

    for peer in port_row.get("time_wait_peers") or []:
        if not isinstance(peer, dict):
            continue
        ip = normalize_ip(str(peer.get("ip") or "")) or str(peer.get("ip") or "").strip()
        if not ip:
            continue
        slot = _ensure(ip, peer)
        count = _as_int(
            peer.get("connections")
            if peer.get("connections") is not None
            else peer.get("count", peer.get("sockets", 1))
        )
        slot["recent_time_wait"] += count

    return merged


def _filter_trace_items(
    items: list[dict[str, Any]],
    *,
    limit: int = 100,
    host_filter: str = "",
    unexplained_only: bool = False,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cap = max(1, min(int(limit), MAX_DIRECT_TRACES))
    for item in items:
        if host_filter and str(item.get("host") or "").lower() != host_filter:
            continue
        if unexplained_only and bool(item.get("explained", True)):
            continue
        out.append(dict(item))
        if len(out) >= cap:
            break
    return out


def _emit_secops_trace_event(ev: dict[str, Any]) -> None:
    try:
        from .secops_service import get_secops_engine

        get_secops_engine().ingest_event(
            event_type=str(ev["event_type"]),
            decision=str(ev.get("decision") or ""),
            owner_id="system",
            identity="direct-port-access",
            ip_address=ev.get("ip_address"),
            resource=ev.get("resource"),
            timestamp=ev.get("timestamp"),
            metadata=ev.get("metadata") or {},
        )
    except Exception:
        logger.debug("port_access: secops event emit skipped", exc_info=True)


_direct_trace_store = DirectPortTraceStore()


def get_direct_trace_store() -> DirectPortTraceStore:
    """Return the process-wide direct port access trace store."""
    return _direct_trace_store


def get_direct_caller_ips(window_seconds: int = 300) -> list[dict[str, Any]]:
    """Return external direct caller IPs seen within window_seconds."""
    return _direct_trace_store.get_direct_caller_ips(window_seconds=window_seconds)


def get_direct_trace_diagnostics() -> dict[str, Any]:
    """Return diagnostic counters from the last port-access trace pass."""
    return _direct_trace_store.get_diagnostics()


def record_traces_from_report(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Record any new direct port access or unattributed GPU load traces from a report."""
    return _direct_trace_store.record_from_report(report)


def get_direct_traces(
    *,
    limit: int = 100,
    host: str | None = None,
    unexplained_only: bool = False,
) -> list[dict[str, Any]]:
    """Read recently recorded direct port access traces from memory."""
    return _direct_trace_store.list_traces(
        limit=limit,
        host=host,
        unexplained_only=unexplained_only,
    )


async def aget_direct_traces(
    *,
    limit: int = 100,
    host: str | None = None,
    unexplained_only: bool = False,
) -> list[dict[str, Any]]:
    """Read recent direct traces, merging Redis across replicas when configured."""
    local = _direct_trace_store.list_traces(
        limit=MAX_DIRECT_TRACES,
        host=host,
        unexplained_only=unexplained_only,
    )
    client = _get_trace_redis()
    if client is None:
        return local[: max(1, min(int(limit), MAX_DIRECT_TRACES))]

    merged_by_id: dict[str, dict[str, Any]] = {
        str(item.get("trace_id") or ""): item for item in local if item.get("trace_id")
    }
    try:
        raw_items = await client.lrange(_DIRECT_TRACES_REDIS_KEY, 0, MAX_DIRECT_TRACES - 1)
        for raw in raw_items or []:
            try:
                parsed = json.loads(raw)
            except Exception:
                continue
            if not isinstance(parsed, dict):
                continue
            tid = str(parsed.get("trace_id") or "")
            if tid and tid not in merged_by_id:
                merged_by_id[tid] = parsed
    except Exception:
        logger.debug("port_access: redis trace read failed", exc_info=True)

    sorted_items = sorted(
        merged_by_id.values(),
        key=lambda item: float(item.get("ts") or 0.0),
        reverse=True,
    )
    return _filter_trace_items(
        sorted_items,
        limit=limit,
        host_filter=(host or "").strip().lower(),
        unexplained_only=unexplained_only,
    )


def _host_has_traceable_activity(host: dict[str, Any]) -> bool:
    doc = host.get("port_access")
    if isinstance(doc, dict):
        totals = doc.get("totals") if isinstance(doc.get("totals"), dict) else {}
        if (
            _as_int(totals.get("hits_total")) > 0
            or _as_int(totals.get("hits_unapproved")) > 0
            or _as_int(totals.get("active_connections")) > 0
            or _as_int(totals.get("time_wait_total")) > 0
        ):
            return True
        for port_row in doc.get("ports") or []:
            if not isinstance(port_row, dict):
                continue
            if (
                _as_int(port_row.get("hits")) > 0
                or _as_int(port_row.get("active_connections")) > 0
                or _as_int(port_row.get("recent_time_wait")) > 0
                or port_row.get("active_peers")
                or port_row.get("time_wait_peers")
            ):
                return True
            for peer in port_row.get("peers") or []:
                if isinstance(peer, dict) and (
                    _as_int(peer.get("hits")) > 0 or _as_int(peer.get("connections")) > 0
                ):
                    return True
    for g in host.get("gpus") or []:
        if isinstance(g, dict):
            util = _as_float(g.get("util_pct"))
            if util is not None and util >= GPU_PEGGED_UTIL_PCT:
                return True
    return False


def record_background_snapshot(
    gpu_hosts: list[dict[str, Any]],
    servers: list[dict[str, Any]],
    *,
    clusters: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Background hook called from poller/ingest so direct hits record without UI polling."""
    if not report_enabled() or not gpu_hosts:
        return []
    if not any(_host_has_traceable_activity(h) for h in gpu_hosts if isinstance(h, dict)):
        return []
    live_stats: list[dict[str, Any]] = []
    try:
        from ..observability.store import get_live_stats

        live_stats = get_live_stats().snapshot()
    except Exception:
        live_stats = []
    report = build_report(
        {"gpu_hosts": gpu_hosts, "servers": servers, "clusters": clusters or []},
        window=window_seconds(),
        ledger=ledger_snapshot(),
        live_stats=live_stats,
    )
    return record_traces_from_report(report)


# --------------------------------------------------------------------------- #
# Entry point used by the API
# --------------------------------------------------------------------------- #
_report_cache: TTLCache = TTLCache(ttl_seconds=10.0, max_size=8)
_report_cache_ttl_seen: float = -1.0


def _report_cache_for_ttl() -> TTLCache:
    """Honour PORT_ACCESS_CACHE_TTL changes without a restart."""
    global _report_cache, _report_cache_ttl_seen
    ttl = cache_ttl()
    if ttl != _report_cache_ttl_seen:
        _report_cache = TTLCache(ttl_seconds=max(ttl, 0.001), max_size=8)
        _report_cache_ttl_seen = ttl
    return _report_cache


async def get_report(*, use_cache: bool = True, window: float | None = None) -> dict[str, Any]:
    """Build (or reuse) the port-access report for the observability UI.

    ``use_cache=False`` skips the cache read but still refreshes it, so an
    operator pressing "refresh" gets the current ledger instead of a ≤TTL-old
    answer.
    """
    if not report_enabled():
        return {
            "hosts": [],
            "traces": [],
            "totals": {
                "hosts": 0,
                "ports_watched": 0,
                "hits": 0,
                "hits_unexplained": 0,
                "direct_traces": 0,
            },
            "severity": "disabled",
            "disabled": True,
            "allowlist": {"trusted_proxy_cidrs": [], "sources": []},
            "ledger": {"enabled": False, "entries": 0, "hosts": 0},
        }
    cache = _report_cache_for_ttl()
    key = "port-access-report"
    if use_cache:
        hit, value = _cache_get(cache, key)
        if hit and isinstance(value, dict):
            traces = await aget_direct_traces(limit=200)
            totals = dict(value.get("totals") or {})
            totals["direct_traces"] = len(traces)
            return {**value, "totals": totals, "traces": traces, "cached": True}

    hosts: list[dict[str, Any]] = []
    servers: list[dict[str, Any]] = []
    clusters: list[dict[str, Any]] = []
    try:
        from ..observability import leader
        from ..observability.collect import k8s as k8s_mod, poller

        snap = poller.get_snapshot()
        hosts = list(snap.get("gpu_hosts") or [])
        servers = list(snap.get("servers") or [])
        clusters = list(k8s_mod.get_snapshot() or [])
        if not leader.is_leader():
            cluster_targets = await poller.read_cluster_targets()
            if isinstance(cluster_targets, dict):
                servers = list(cluster_targets.get("servers") or servers)
                if cluster_targets.get("gpu_hosts"):
                    by_name = {h.get("name"): h for h in cluster_targets["gpu_hosts"]}
                    for h in hosts:
                        by_name[h.get("name")] = h
                    hosts = list(by_name.values())
    except Exception:  # pragma: no cover - poller import is safe; snapshot may be cold
        logger.debug("port_access: poller snapshot unavailable", exc_info=True)
    snapshot = {"gpu_hosts": hosts, "servers": servers, "clusters": clusters}

    eff_window = window_seconds() if window is None else window
    ledger_map: dict[str, list[dict[str, Any]]] | None = None
    ledger_source = "memory"
    try:
        ledger_map, ledger_source = await get_url_ledger().merged_by_host_port(
            window_seconds=eff_window
        )
    except Exception:  # pragma: no cover - fail open to in-memory snapshot
        logger.debug("port_access: redis ledger merge failed", exc_info=True)

    live_stats: list[dict[str, Any]] = []
    try:
        from ..observability.store import get_live_stats

        live_stats = get_live_stats().snapshot()
    except Exception:  # pragma: no cover - live stats optional
        logger.debug("port_access: live_stats unavailable", exc_info=True)

    report = build_report(snapshot, window=window, ledger=ledger_map, live_stats=live_stats)
    if isinstance(report.get("ledger"), dict):
        report["ledger"]["source"] = ledger_source
        report["ledger"]["shared"] = ledger_source == "redis+memory"
        if ledger_source == "redis+memory":
            report["ledger"]["note"] = (
                "URL ledger is merged across replicas via Redis (gw:url_ledger) "
                "and in-memory state; it cannot see requests that never went "
                "through the gateway."
            )
    try:
        report = await enrich_identities(report)
    except Exception:  # pragma: no cover
        logger.debug("port_access: identity enrichment failed", exc_info=True)
    try:
        record_traces_from_report(report)
    except Exception:  # pragma: no cover
        logger.debug("port_access: trace recording failed", exc_info=True)
    traces = await aget_direct_traces(limit=200)
    report["traces"] = traces
    report["diagnostics"] = get_direct_trace_diagnostics()
    if isinstance(report.get("totals"), dict):
        report["totals"]["direct_traces"] = len(traces)
    report["cached"] = False
    if cache_ttl() > 0:
        _cache_set(cache, key, report)
    return report


def clear_traces() -> None:
    """Drop recorded direct port access traces (used by tests)."""
    _direct_trace_store.clear()


def clear_cache() -> None:
    """Drop cached reports (used by tests and after allowlist edits)."""
    _report_cache.clear()
    _probe_cache.clear()
    _local_ips_cache.clear()


def explain_key_hash(key: str) -> str:
    """sha256 hex of a key, the way the gateway stores it (for lookups)."""
    import hashlib

    return hashlib.sha256(str(key).encode()).hexdigest()
