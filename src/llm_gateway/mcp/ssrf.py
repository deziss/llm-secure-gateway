"""Outbound URL vetting for MCP upstreams (and, later, OAuth discovery URLs).

The gateway calls URLs an operator typed in, and in later milestones URLs a
client supplied (CIMD metadata, authorization servers). Each call:

1. Accepts only ``https`` URLs, or ``http`` when private upstreams are allowed
   for this server; no userinfo, no fragments.
2. Resolves the host and vets **every** address it resolves to. One bad
   record fails the whole name, so a DNS answer mixing a public and a private
   address cannot slip through.
3. Connects to the vetted address itself (:class:`PinnedTransport`) with the
   original ``Host`` header and TLS SNI, so the certificate is still checked
   against the hostname. A second lookup (DNS rebinding) is never made for the
   connection.
4. Never follows redirects, and caps response size and total time.

Always denied, whatever the flags: unspecified (0.0.0.0/8, ::), link-local
(169.254.0.0/16, fe80::/10) including the cloud metadata endpoints
169.254.169.254 and fd00:ec2::254, multicast, broadcast and reserved ranges,
and IPv6 forms that embed an IPv4 address (IPv4-mapped/compatible, 6to4,
NAT64, Teredo), which are the usual way to smuggle a private IPv4 past a
naive check.

Denied unless ``MCP_ALLOW_PRIVATE_UPSTREAMS=true`` **and** the server's own
``allow_private`` flag: loopback, RFC 1918, CGNAT (100.64.0.0/10), IPv6 ULA
(fc00::/7) and site-local.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from typing import Awaitable, Callable, Iterable, Optional
from urllib.parse import urlsplit

import httpx

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[str]]]


class SSRFError(Exception):
    """The URL or one of its addresses is not an allowed outbound target."""


def private_upstreams_enabled() -> bool:
    return os.getenv("MCP_ALLOW_PRIVATE_UPSTREAMS", "false").strip().lower() in ("1", "true", "yes")


def effective_allow_private(server_flag: bool) -> bool:
    """Private targets need both the deployment switch and the per-server flag."""
    return bool(server_flag) and private_upstreams_enabled()


_V4_ALWAYS_DENY = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",          # "this network" / unspecified
        "169.254.0.0/16",     # link-local, incl. 169.254.169.254 metadata
        "192.0.0.0/24",       # IETF protocol assignments
        "192.0.2.0/24",       # TEST-NET-1
        "198.18.0.0/15",      # benchmarking
        "198.51.100.0/24",    # TEST-NET-2
        "203.0.113.0/24",     # TEST-NET-3
        "224.0.0.0/4",        # multicast
        "240.0.0.0/4",        # reserved, incl. 255.255.255.255 broadcast
    )
)
_V4_PRIVATE = tuple(
    ipaddress.ip_network(n)
    for n in (
        "127.0.0.0/8",        # loopback
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",      # CGNAT
    )
)
_V6_ALWAYS_DENY = tuple(
    ipaddress.ip_network(n)
    for n in (
        "::/128",             # unspecified
        "fe80::/10",          # link-local
        "ff00::/8",           # multicast
        "fd00:ec2::254/128",  # AWS IMDS over IPv6
        "::ffff:0:0/96",      # IPv4-mapped
        "::/96",              # IPv4-compatible (deprecated)
        "64:ff9b::/96",       # NAT64
        "64:ff9b:1::/48",     # local-use NAT64
        "2002::/16",          # 6to4
        "2001::/32",          # Teredo
        "2001:db8::/32",      # documentation
        "100::/64",           # discard-only
    )
)
_V6_EMBEDS_V4 = frozenset(
    ipaddress.ip_network(n)
    for n in ("::ffff:0:0/96", "::/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")
)
_V6_PRIVATE = tuple(
    ipaddress.ip_network(n)
    for n in (
        "::1/128",            # loopback
        "fc00::/7",           # unique local
        "fec0::/10",          # site-local (deprecated)
    )
)


def check_ip(ip: str | IPAddress, *, allow_private: bool = False) -> Optional[str]:
    """Return a denial reason for ``ip``, or None when it may be contacted."""
    try:
        addr = ip if isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)) else ipaddress.ip_address(str(ip).split("%", 1)[0])
    except ValueError:
        return "not an IP address"
    if isinstance(addr, ipaddress.IPv6Address):
        # Explicit check first: "::/96" would otherwise also swallow "::1".
        if addr == ipaddress.IPv6Address("::1"):
            return None if allow_private else "loopback address"
        for net in _V6_ALWAYS_DENY:
            if addr in net:
                if net.prefixlen == 128 and net.network_address == ipaddress.IPv6Address("fd00:ec2::254"):
                    return "cloud metadata address"
                if net in _V6_EMBEDS_V4:
                    return "IPv6 address embedding IPv4 (mapped/6to4/NAT64/Teredo)"
                return f"address in denied range {net}"
        for net in _V6_PRIVATE:
            if addr in net:
                return None if allow_private else f"private address ({net})"
        if not addr.is_global:
            return "non-global IPv6 address"
        return None
    if addr == ipaddress.IPv4Address("169.254.169.254"):
        return "cloud metadata address"
    for net in _V4_ALWAYS_DENY:
        if addr in net:
            return f"address in denied range {net}"
    for net in _V4_PRIVATE:
        if addr in net:
            return None if allow_private else f"private address ({net})"
    if not addr.is_global:
        return "non-global IPv4 address"
    return None


def validate_url(url: str, *, allow_private: bool = False) -> tuple[str, str, int]:
    """Static checks (scheme, userinfo, literal IPs). Returns (scheme, host, port)."""
    if not isinstance(url, str) or len(url) > 2048:
        raise SSRFError("URL is missing or too long")
    parts = urlsplit(url.strip())
    scheme = (parts.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise SSRFError("Only https URLs are allowed")
    if scheme == "http" and not allow_private:
        raise SSRFError("Plain http is allowed only for private upstreams (MCP_ALLOW_PRIVATE_UPSTREAMS and the server's flag)")
    if parts.username or parts.password or "@" in parts.netloc:
        raise SSRFError("URLs with credentials are not allowed")
    if parts.fragment:
        raise SSRFError("URLs with a fragment are not allowed")
    host = (parts.hostname or "").strip()
    if not host:
        raise SSRFError("URL has no host")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise SSRFError("URL has an invalid port") from exc
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        reason = check_ip(literal, allow_private=allow_private)
        if reason:
            raise SSRFError(f"Target {host} is not allowed: {reason}")
    elif host.rstrip(".").lower() in ("localhost", "localhost.localdomain") or host.lower().endswith(".localhost"):
        if not allow_private:
            raise SSRFError("Target localhost is not allowed: loopback")
    return scheme, host, port


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def resolve_and_vet(host: str, port: int, *, allow_private: bool = False,
                          resolver: Optional[Resolver] = None, timeout: float = 5.0) -> str:
    """Resolve ``host`` and return one vetted address. Every address must pass."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        reason = check_ip(literal, allow_private=allow_private)
        if reason:
            raise SSRFError(f"Target {host} is not allowed: {reason}")
        return str(literal)
    try:
        addrs = await asyncio.wait_for((resolver or system_resolver)(host, port), timeout)
    except (OSError, asyncio.TimeoutError) as exc:
        raise SSRFError(f"Could not resolve {host}") from exc
    addrs = list(dict.fromkeys(a.split("%", 1)[0] for a in addrs))
    if not addrs:
        raise SSRFError(f"{host} resolved to no addresses")
    for a in addrs:
        reason = check_ip(a, allow_private=allow_private)
        if reason:
            raise SSRFError(f"Target {host} resolves to {a}, which is not allowed: {reason}")
    return addrs[0]


class PinnedTransport(httpx.AsyncBaseTransport):
    """Resolve + vet per request, then connect to that exact address.

    The URL host is replaced by the vetted IP; ``Host`` keeps the original
    name (httpx set it when the request was built) and, for https, the
    ``sni_hostname`` extension makes httpcore send the right SNI and verify
    the certificate against the hostname, not the IP.
    """

    def __init__(self, *, allow_private: bool = False, inner: Optional[httpx.AsyncBaseTransport] = None,
                 resolver: Optional[Resolver] = None, verify: bool | str = True):
        self.allow_private = allow_private
        self._inner = inner or httpx.AsyncHTTPTransport(verify=verify, retries=0)
        self._resolver = resolver

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        scheme, host, port = validate_url(str(request.url), allow_private=self.allow_private)
        ip = await resolve_and_vet(host, port, allow_private=self.allow_private, resolver=self._resolver)
        ip_host = f"[{ip}]" if ":" in ip else ip
        request.url = request.url.copy_with(host=ip)
        if "host" not in request.headers:
            default = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
            request.headers["Host"] = host if default else f"{host}:{port}"
        if scheme == "https":
            request.extensions = {**request.extensions, "sni_hostname": host}
        request.extensions = {**request.extensions, "mcp_pinned_ip": ip_host}
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def read_capped(response: httpx.Response, limit: int) -> bytes:
    """Read a streamed response body, failing once it exceeds ``limit`` bytes."""
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise SSRFError(f"Upstream response is larger than {limit} bytes")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > limit:
            raise SSRFError(f"Upstream response is larger than {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def describe_denials(ips: Iterable[str], *, allow_private: bool = False) -> dict[str, Optional[str]]:
    """Debug helper for the admin test endpoint: reason per address (None = allowed)."""
    return {ip: check_ip(ip, allow_private=allow_private) for ip in ips}
