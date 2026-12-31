"""HTTP GET that can only ever talk to this host, or to a container running on it.

Checking that a URL is loopback is not enough on its own, because ``urllib``'s default opener:

* honours ``http_proxy``: a probe of 127.0.0.1 would be sent to the proxy instead;
* follows redirects: a local service could bounce the agent to any address it likes.

Both are disabled here, and the response body is capped.
"""
from __future__ import annotations

import ipaddress
import urllib.request
from typing import Any, Optional
from urllib.parse import urlsplit

MAX_BODY_BYTES = 4 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turns every 3xx into an HTTPError instead of following it."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def is_loopback(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_container_address(host: str) -> bool:
    """A literal private IP, as Docker hands out on its networks. Names and public IPs are refused."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private and not (ip.is_link_local or ip.is_unspecified or ip.is_multicast)


def get(url: str, timeout: float, max_bytes: int = MAX_BODY_BYTES,
        headers: Optional[dict[str, str]] = None, container: bool = False) -> bytes:
    """Body of a loopback GET. Raises ValueError for a non-loopback URL or an oversized body.

    ``container=True`` also allows a private literal IP. Pass it only for an address the local
    Docker daemon reported for one of its own containers.
    """
    if not is_loopback(url) and not (container and is_container_address(urlsplit(url).hostname or "")):
        raise ValueError("refusing a non-loopback URL")
    request = urllib.request.Request(url, headers={"User-Agent": "llm-gpu-agent", **(headers or {})})
    with _OPENER.open(request, timeout=timeout) as response:
        body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ValueError(f"response larger than {max_bytes} bytes")
    return body
