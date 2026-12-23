"""Backend port access monitor — counts who connects to model-serving ports.

A model port is a control-plane gap. The gateway meters and guards everything that goes
through it, but a vLLM (or any model server) port is a plain HTTP endpoint on the network:
anyone who can open a TCP connection to it gets the model with no authentication, no
budget and no audit trail — whether they come straight to the port or through nginx or
another proxy in front of it.

This module makes that visible without a packet capture and without a proxy: every poll it
reads the kernel's socket table, and any *new* connection to a watched port is counted as
one hit attributed to the peer address and the time it was seen. Peers listed in
``GPU_AGENT_TRUSTED_IPS`` are the approved path (gateway / nginx / sidecar); everything
else is reported as an unapproved hit.

Design constraints:
  * cross-platform by construction — the socket table comes from psutil, so Linux, macOS,
    Windows Server and Windows 11 all report hits (psutil is a declared agent dependency;
    if it is somehow absent the watcher reports ``error="psutil unavailable"`` and GPU and
    engine data is unaffected, which is why the import stays lazy);
  * nothing is ever logged and no payload is read. We see sockets, never HTTP bytes, so this
    module can attribute an IP and a time but can never see a key or a prompt. Which API key
    a hit used is therefore resolved on the gateway, which owns the keys.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

logger = logging.getLogger("llm_gpu_agent")

WATCH_PORTS_ENV = "GPU_AGENT_WATCH_PORTS"
TRUSTED_IPS_ENV = "GPU_AGENT_TRUSTED_IPS"
MAX_PEERS_PER_PORT = 50
MAX_PORTS = 32
TRUSTED_DEFAULT_NOTE = "set GPU_AGENT_TRUSTED_IPS to the gateway/proxy addresses"
ACTIVE_STATUSES = frozenset(("ESTABLISHED",))
TIME_WAIT_STATUSES = frozenset(("TIME_WAIT", "SYN_RECV"))


def coerce_port(value) -> Optional[int]:
    """A usable TCP port number, or None.

    Everything downstream keys sockets by an int, so a ``"8000"`` that survives into the
    watch list silently matches nothing and the port reports zero hits forever.
    """
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _expand_chunk(chunk: str) -> Optional[list[int]]:
    """``"8000"`` -> [8000]; ``"8000-8003"`` -> [8000..8003]; None if invalid."""
    if "-" in chunk:
        lo_s, _, hi_s = chunk.partition("-")
        lo, hi = coerce_port(lo_s), coerce_port(hi_s)
        if lo is None or hi is None or hi < lo:
            return None
        return list(range(lo, min(hi, lo + MAX_PORTS - 1) + 1))
    port = coerce_port(chunk)
    return None if port is None else [port]


def ports_from_env(default: Optional[list] = None) -> list[int]:
    """Extra ports to watch from ``$GPU_AGENT_WATCH_PORTS``.

    Comma or space separated ports and inclusive ranges, e.g. ``13313, 8000-8003``.
    At most ``MAX_PORTS`` in total; the rest are dropped with a warning.
    `default` (the ``--watch-ports`` flag) is parsed the same way as the env var, so a
    command line can't hand the watcher unvalidated strings.
    """
    raw = os.getenv(WATCH_PORTS_ENV, "")
    chunks = raw.replace(",", " ").split() or list(default or [])
    ports: list[int] = []
    for chunk in chunks:
        expanded = _expand_chunk(str(chunk))
        if expanded is None:
            logger.warning("%s is not a port or port range: %r", WATCH_PORTS_ENV, chunk)
            continue
        for port in expanded:
            if port in ports:
                continue
            if len(ports) >= MAX_PORTS:
                logger.warning("%s lists more than %d ports; watching the first %d",
                               WATCH_PORTS_ENV, MAX_PORTS, MAX_PORTS)
                return ports
            ports.append(port)
    return ports


def _parse_net(chunk: str):
    """One IPv4/IPv6 address or CIDR, or None if unparsable."""
    if "/" in chunk:
        return ipaddress.ip_network(chunk, strict=False)
    addr = ipaddress.ip_address(chunk)
    return ipaddress.ip_network(addr)


def trusted_ips_from_env() -> list:
    """Approved source addresses/CIDRs from ``$GPU_AGENT_TRUSTED_IPS``.

    This allowlist is what separates "the gateway did this" from "someone went straight to
    the model". Empty means nothing is trusted, so no hit can be cleared — the safe default;
    the snapshot carries the parsed list back so a typo is visible.
    """
    out = []
    for chunk in os.getenv(TRUSTED_IPS_ENV, "").replace(",", " ").split():
        try:
            out.append(_parse_net(chunk))
        except ValueError:
            logger.warning("%s is not an IP or CIDR: %r", TRUSTED_IPS_ENV, chunk)
    return out


def as_networks(nets) -> list:
    """Accept str / address / network mixtures so callers and tests stay terse."""
    out = []
    for net in nets or []:
        if isinstance(net, (ipaddress.IPv4Network, ipaddress.IPv6Network,
                            ipaddress.IPv4Address, ipaddress.IPv6Address)):
            try:
                out.append(_parse_net(str(net)) if "/" not in str(net)
                           else ipaddress.ip_network(str(net), strict=False))
            except ValueError:
                continue
        elif isinstance(net, str):
            try:
                out.append(_parse_net(net.strip()))
            except ValueError:
                continue
    return out


def normalize_ip(addr: Any) -> Optional[str]:
    """Bare address from a socket address or string, with any ``%eth0`` scope removed.

    IPv4-mapped IPv6 addresses (``::ffff:10.7.10.25``) are unwrapped to their IPv4 form
    so dual-stack Linux sockets match IPv4 entries in ``GPU_AGENT_TRUSTED_IPS``.
    """
    text = str(addr or "").strip()
    if not text:
        return None
    if text.startswith("[") and "]" in text:
        text = text[1:text.index("]")]
    elif "%" in text:
        text = text.split("%", 1)[0]
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped.compressed
    return parsed.compressed


def is_trusted(ip: Optional[str], nets: list) -> Optional[bool]:
    """True/False when an allowlist exists; None when unconfigured, so the UI can say
    "not configured" rather than blaming a legitimate caller."""
    if not nets:
        return None
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in nets)


def ports_from_engines(engines, extra: Optional[list[int]] = None) -> "OrderedDict[int, dict]":
    """Watched ports from discovered engines, plus manually configured ones.

    Engine urls are the only place the agent can learn which ports the model servers listen
    on without being told, so discovery drives the watch list. `extra` covers servers the
    agent cannot see in the process table — a container the agent's host does not own, or a
    remote backend the gateway was configured with.
    """
    ports: "OrderedDict[int, dict]" = OrderedDict()
    for engine in engines or []:
        name = engine.get("name") or ""
        kind = engine.get("kind") or ""
        models = engine.get("models") or []
        for url in engine.get("urls") or []:
            try:
                port = urlsplit(str(url)).port
            except ValueError:
                continue
            if not port:
                continue
            known = ports.get(port)
            if known is not None:
                if name and name not in known["engines"]:
                    known["engines"].append(name)
                for model in models:
                    if model not in known["models"]:
                        known["models"].append(model)
                continue
            ports[port] = {"port": port, "engines": [name] if name else [], "kind": kind,
                           "models": list(models)[:8], "source": "engine"}
    for value in extra or []:
        port = coerce_port(value)
        if port is not None and port not in ports:
            ports[port] = {"port": port, "engines": [], "kind": "", "models": [],
                           "source": "config"}
    return OrderedDict(sorted(ports.items())[:MAX_PORTS])


def connection_identity(conn, port: int) -> Optional[tuple]:
    """What makes one connection itself, or None when it is not a peer of `port`.

    Without an identity a long-lived connection would count as a new hit on every poll,
    turning one request into dozens. So we diff 5-tuples between polls and count only the
    ones that appeared.
    """
    laddr = getattr(conn, "laddr", None)
    raddr = getattr(conn, "raddr", None)
    if not laddr or not raddr:
        return None
    try:
        if int(laddr[1]) != port:
            return None
    except (TypeError, ValueError, IndexError):
        return None
    rip = normalize_ip(raddr[0])
    if not rip:
        return None
    try:
        rport = int(raddr[1] or 0)
    except (TypeError, ValueError):
        rport = 0
    scope = raddr[3] if len(tuple(raddr)) > 3 else 0
    return (rip, rport, scope)


def _is_listen_on(conn, port: int) -> bool:
    """True when `conn` is the LISTEN row for `port` (a row with no peer)."""
    laddr = getattr(conn, "laddr", None)
    if not laddr:
        return False
    try:
        if int(laddr[1]) != port:
            return False
    except (TypeError, ValueError, IndexError):
        return False
    if getattr(conn, "raddr", None):
        return False
    return str(getattr(conn, "status", "") or "").strip().upper() in ("LISTEN", "LISTENING", "LISTEN6")


class Connection:
    """Cheap stand-in so tests (and callers without psutil) can build fake socket rows."""

    __slots__ = ("laddr", "raddr", "status")

    def __init__(self, laddr, raddr, status: str = "ESTABLISHED") -> None:
        self.laddr = tuple(laddr) if laddr is not None else None
        self.raddr = tuple(raddr) if raddr is not None else None
        self.status = status


def default_connections() -> tuple[Optional[list], Optional[str]]:
    """Live inet sockets via psutil: ``(rows, None)`` or ``(None, error)``."""
    try:
        import psutil
    except ImportError:                                            # pragma: no cover
        return None, "psutil unavailable"
    try:
        return psutil.net_connections(kind="inet"), None
    except Exception as exc:                                       # pragma: no cover
        # Reading the socket table can fail for reasons specific to this host (permissions,
        # a namespace we cannot see). It must not cost us the GPU and engine data.
        logger.debug("net_connections failed", exc_info=True)
        return None, type(exc).__name__


class PortWatcher:
    """Counts connections to watched ports per peer and remembers when each was seen.

    The poller calls :meth:`observe` once per tick with the current engine list. Connections
    present now but absent last tick are new hits. The first time a port is watched we record
    whatever is already connected without calling it a hit — those connections predate the
    watcher, and counting them would invent traffic. Per peer we keep a capped ring of recent
    hit timestamps, which is what the gateway needs to say "hit at 14:22:07Z from 10.0.0.5".
    """

    def __init__(self, extra_ports: Optional[list[int]] = None, trusted=None,
                 connections: Optional[Callable[[], tuple[Optional[list], Optional[str]]]] = None,
                 clock: Optional[Callable[[], datetime]] = None, keep_recent: int = 10) -> None:
        self.extra_ports = list(extra_ports or [])
        self.trusted = as_networks(trusted) if trusted is not None else trusted_ips_from_env()
        self._connections = connections or default_connections
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.keep_recent = max(1, int(keep_recent))
        self._lock = threading.Lock()
        self._prev: dict[int, set] = {}
        self._peers: dict[int, "OrderedDict[str, dict]"] = {}
        self._hits: dict[int, int] = {}
        self._unapproved: dict[int, int] = {}
        self._listening: dict[int, bool] = {}
        self._active_peers: dict[int, list[dict]] = {}
        self._active_connections: dict[int, int] = {}
        self._time_wait_peers: dict[int, list[dict]] = {}
        self._recent_time_wait: dict[int, int] = {}
        self._meta: "OrderedDict[int, dict]" = OrderedDict()
        self._observed_at: Optional[str] = None
        self._error: Optional[str] = None
        self.total_hits = 0

    def _group_by_ip(self, idents: set, iso: str) -> list[dict]:
        """Group distinct socket identities by peer IP, newest/busiest first."""
        counts: dict[str, int] = {}
        for ident in idents:
            rip = ident[0]
            counts[rip] = counts.get(rip, 0) + 1
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_PEERS_PER_PORT]
        return [
            {
                "ip": rip,
                "connections": count,
                "trusted": is_trusted(rip, self.trusted),
                "last_seen": iso,
            }
            for rip, count in ranked
        ]

    # ------------------------------------------------------------------ sampling
    def observe(self, engines=None) -> dict:
        """Take one sample and return the ``port_access`` block for the payload."""
        now = self._clock()
        iso = now.isoformat()
        ports = ports_from_engines(engines, self.extra_ports)
        conns: Optional[list] = None
        err: Optional[str] = None
        if ports:
            conns, err = self._connections()
        with self._lock:
            self._observed_at = iso
            self._error = err
            self._meta = ports
            for port, meta in ports.items():
                current: set = set()
                active_idents: set = set()
                time_wait_idents: set = set()
                for conn in conns or []:
                    if _is_listen_on(conn, port):
                        self._listening[port] = True
                    ident = connection_identity(conn, port)
                    if ident is not None:
                        current.add(ident)
                        status = str(getattr(conn, "status", "") or "").strip().upper()
                        if status in ACTIVE_STATUSES:
                            active_idents.add(ident)
                        elif status in TIME_WAIT_STATUSES:
                            time_wait_idents.add(ident)
                seen_before = port in self._prev
                previous = self._prev.get(port, set())
                if seen_before:
                    for ident in current - previous:
                        self._touch(port, ident, iso, new=True)
                else:
                    for ident in current:
                        self._touch(port, ident, iso, new=False)
                self._prev[port] = current
                self._active_connections[port] = len(active_idents)
                self._active_peers[port] = self._group_by_ip(active_idents, iso)
                self._recent_time_wait[port] = len(time_wait_idents)
                self._time_wait_peers[port] = self._group_by_ip(time_wait_idents, iso)
            return self._snapshot(ports, iso)

    def _touch(self, port: int, ident: tuple, iso: str, new: bool) -> None:
        rip = ident[0]
        peers = self._peers.setdefault(port, OrderedDict())
        rec = peers.get(rip)
        if rec is None:
            rec = {"ip": rip, "hits": 0, "first_seen": iso, "last_seen": iso, "recent": [],
                   "connections": 0, "trusted": is_trusted(rip, self.trusted)}
            peers[rip] = rec
            while len(peers) > MAX_PEERS_PER_PORT:
                peers.popitem(last=False)
        rec["last_seen"] = iso
        rec["connections"] += 1
        if new:
            rec["hits"] += 1
            self.total_hits += 1
            self._hits[port] = self._hits.get(port, 0) + 1
            if rec["trusted"] is False:
                self._unapproved[port] = self._unapproved.get(port, 0) + 1
            rec["recent"].append(iso)
            del rec["recent"][:-self.keep_recent]
        peers.move_to_end(rip)

    # ------------------------------------------------------------------ reporting
    def _snapshot(self, ports: "OrderedDict[int, dict]", iso: str) -> dict:
        totals = {"ports_watched": len(ports), "hits_total": 0, "hits_unapproved": 0,
                  "peers": 0, "active_connections": 0, "time_wait_total": 0,
                  "approved_configured": bool(self.trusted)}
        port_rows = []
        for port, meta in ports.items():
            peers = self._peers.get(port, OrderedDict())
            rows = []
            # port totals come from the counters, not from summing peers: a peer can be
            # evicted from the capped list without its counted hits disappearing.
            hits = self._hits.get(port, 0)
            unapproved = self._unapproved.get(port, 0)
            active_conns = int(self._active_connections.get(port, 0))
            active_rows = [dict(r) for r in self._active_peers.get(port, ())]
            recent_tw = int(self._recent_time_wait.get(port, 0))
            tw_rows = [dict(r) for r in self._time_wait_peers.get(port, ())]
            for rec in reversed(list(peers.values())):
                rows.append({"ip": rec["ip"], "hits": rec["hits"],
                             "first_seen": rec["first_seen"], "last_seen": rec["last_seen"],
                             "connections": rec["connections"], "trusted": rec["trusted"],
                             "recent": list(rec["recent"][-self.keep_recent:])})
            port_rows.append({"port": port, "source": meta["source"], "kind": meta["kind"],
                              "engines": list(meta["engines"]), "models": list(meta["models"]),
                              "listening": bool(self._listening.get(port)),
                              "hits": hits, "hits_unapproved": unapproved, "peers": rows,
                              "active_connections": active_conns, "active_peers": active_rows,
                              "recent_time_wait": recent_tw, "time_wait_peers": tw_rows})
            totals["hits_total"] += hits
            totals["hits_unapproved"] += unapproved
            totals["peers"] += len(rows)
            totals["active_connections"] += active_conns
            totals["time_wait_total"] += recent_tw
        totals["hits_cumulative"] = self.total_hits
        out: dict = {"observed_at": iso, "ports": port_rows, "totals": totals,
                     "trusted_ips": [str(n) for n in self.trusted]}
        if self._error:
            out["error"] = self._error
        if ports and not self.trusted:
            out["note"] = TRUSTED_DEFAULT_NOTE
        return out

    def snapshot(self) -> dict:
        """Last observation, for callers that only read state (never sample)."""
        with self._lock:
            return self._snapshot(self._meta, self._observed_at or self._clock().isoformat())


def metric_series(doc: dict) -> dict:
    """Series for ``/metrics`` keyed by name: info, hits, unapproved, per-peer hits."""
    host = doc.get("host", "")
    series: dict[str, list] = {"info": [], "hits": [], "unapproved": [], "peers": []}
    for p in (doc.get("port_access") or {}).get("ports") or []:
        labels = {"host": host, "port": p.get("port"),
                  "engine": ",".join(p.get("engines") or []),
                  "model": ",".join(p.get("models") or [])}
        series["info"].append((dict(labels), 1))
        series["hits"].append((dict(labels), p.get("hits") or 0))
        series["unapproved"].append((dict(labels), p.get("hits_unapproved") or 0))
        for peer in p.get("peers") or []:
            per_peer = dict(labels)
            per_peer["ip"] = peer.get("ip") or ""
            series["peers"].append((per_peer, peer.get("hits") or 0))
    return series


def port_metric_rows(doc: dict) -> tuple[list, list, list, list]:
    """(info, hits, unapproved, per-peer) Prometheus row lists for one agent snapshot."""
    series = metric_series(doc)
    return (series["info"], series["hits"], series["unapproved"], series["peers"])
