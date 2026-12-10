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

import ipaddress
import logging
import os
import socket
import time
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
            ip = normalize_ip(getattr(sock, "sockname", ("", 0))[0]) or None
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
            "cross_check_status": cross_check_status,
        })
    return mapped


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
    return {
        "hosts": sorted_hosts,
        "deployed_servers": build_deployed_servers_map(
            snapshot, allowlist=allowlist, host_rows=sorted_hosts
        ),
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
        "severity": _severity(totals, host_rows),
        "explanation": (
            "Hits are connections the GPU agent observed on ports that serve models. "
            "A hit is 'explained' when the agent's own allowlist approved the address, "
            "when it matches TRUSTED_PROXY_CIDRS, when it is this gateway's own egress "
            "address, or when the gateway recently routed to that port. Everything else "
            "reached the model without going through this gateway."
        ),
    }


def _egress(cache: dict, host_ip: str, port: Any) -> str | None:
    """Cached per port; keeps the port-by-port probe honest but cheap."""
    if port not in cache:
        cache[port] = egress_ip_for(host_ip, port)
    return cache[port]


def _severity(totals: dict, hosts: list[dict]) -> str:
    """Alert only on hits nobody can account for; never label an agent a liar."""
    if totals.get("hosts", 0) == 0:
        return "empty"
    if totals.get("hosts_reporting", 0) == 0:
        return "no_agent_data"
    if totals.get("hits_unexplained", 0) > 0:
        return "unexplained_hits"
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
            "totals": {"hosts": 0, "ports_watched": 0, "hits": 0, "hits_unexplained": 0},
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
            return {**value, "cached": True}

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

    report = build_report(snapshot, window=window)
    try:
        report = await enrich_identities(report)
    except Exception:  # pragma: no cover
        logger.debug("port_access: identity enrichment failed", exc_info=True)
    report["cached"] = False
    if cache_ttl() > 0:
        _cache_set(cache, key, report)
    return report


def clear_cache() -> None:
    """Drop cached reports (used by tests and after allowlist edits)."""
    _report_cache.clear()
    _probe_cache.clear()
    _local_ips_cache.clear()


def explain_key_hash(key: str) -> str:
    """sha256 hex of a key, the way the gateway stores it (for lookups)."""
    import hashlib

    return hashlib.sha256(str(key).encode()).hexdigest()
