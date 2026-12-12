"""SSRF guard for MCP upstreams: address table, URL rules, mixed/rebinding DNS, pinned connect."""

from __future__ import annotations

import httpx
import pytest

from llm_gateway.mcp import ssrf
from llm_gateway.mcp.ssrf import PinnedTransport, SSRFError, check_ip, resolve_and_vet, validate_url

ALWAYS_DENIED = [
    "0.0.0.0", "0.1.2.3", "169.254.169.254", "169.254.1.1", "224.0.0.1", "255.255.255.255", "240.0.0.1",
    "::", "fe80::1", "ff02::1", "fd00:ec2::254",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:8.8.8.8", "::127.0.0.1", "64:ff9b::a00:1",
    "2002:7f00:1::", "2001:0:4136:e378::1", "198.51.100.7", "2001:db8::1",
]
PRIVATE = ["127.0.0.1", "127.8.8.8", "10.0.0.1", "172.16.5.4", "172.31.255.255", "192.168.1.1",
           "100.64.0.1", "100.127.255.254", "::1", "fd12:3456::1", "fc00::1"]
PUBLIC = ["8.8.8.8", "93.184.216.34", "1.1.1.1", "2606:4700:4700::1111", "172.32.0.1", "100.128.0.1"]


@pytest.mark.parametrize("ip", ALWAYS_DENIED)
def test_always_denied_even_with_private_allowed(ip):
    assert check_ip(ip, allow_private=False) is not None
    assert check_ip(ip, allow_private=True) is not None


@pytest.mark.parametrize("ip", PRIVATE)
def test_private_needs_the_flag(ip):
    assert check_ip(ip, allow_private=False) is not None
    assert check_ip(ip, allow_private=True) is None


@pytest.mark.parametrize("ip", PUBLIC)
def test_public_allowed(ip):
    assert check_ip(ip) is None


def test_metadata_reason_is_explicit():
    assert "metadata" in check_ip("169.254.169.254", allow_private=True)
    assert "metadata" in check_ip("fd00:ec2::254", allow_private=True)
    assert "IPv4" in check_ip("::ffff:169.254.169.254", allow_private=True)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/mcp", "file:///etc/passwd", "http://example.com/mcp", "https://user:pw@example.com/mcp",
        "https://example.com/mcp#frag", "https://127.0.0.1/mcp", "https://[::1]/mcp", "https://localhost/mcp",
        "https://169.254.169.254/latest", "https://[::ffff:7f00:1]/mcp", "https:///nohost",
    ],
)
def test_bad_urls(url):
    with pytest.raises(SSRFError):
        validate_url(url)


def test_http_and_loopback_only_with_private_allowed():
    assert validate_url("http://10.1.2.3:8080/mcp", allow_private=True) == ("http", "10.1.2.3", 8080)
    assert validate_url("https://mcp.example.com/mcp") == ("https", "mcp.example.com", 443)


def _resolver(*answers):
    calls = {"n": 0}

    async def _r(host, port):
        i = min(calls["n"], len(answers) - 1)
        calls["n"] += 1
        return list(answers[i])

    _r.calls = calls
    return _r


async def test_every_resolved_address_must_pass():
    # A DNS answer mixing a public and a private record is refused outright.
    with pytest.raises(SSRFError):
        await resolve_and_vet("mixed.example.com", 443, resolver=_resolver(["93.184.216.34", "10.0.0.5"]))
    with pytest.raises(SSRFError):
        await resolve_and_vet("meta.example.com", 443, resolver=_resolver(["169.254.169.254"]), allow_private=True)
    assert await resolve_and_vet("ok.example.com", 443, resolver=_resolver(["93.184.216.34"])) == "93.184.216.34"


async def test_unresolvable_host_fails_closed():
    async def boom(host, port):
        raise OSError("nxdomain")

    with pytest.raises(SSRFError):
        await resolve_and_vet("nope.invalid", 443, resolver=boom)


async def test_pinned_transport_connects_to_vetted_ip_with_host_and_sni():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url_host"] = request.url.host
        seen["host"] = request.headers["host"]
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, json={"ok": True})

    t = PinnedTransport(inner=httpx.MockTransport(handler), resolver=_resolver(["93.184.216.34"]))
    async with httpx.AsyncClient(transport=t) as c:
        r = await c.post("https://mcp.example.com/mcp", json={})
    assert r.status_code == 200
    assert seen == {"url_host": "93.184.216.34", "host": "mcp.example.com", "sni": "mcp.example.com"}


async def test_dns_rebinding_second_answer_is_vetted_too():
    # First lookup public, second (rebinding) private: the second request is refused,
    # and the connection never goes to an unvetted address.
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(200)

    res = _resolver(["93.184.216.34"], ["127.0.0.1"])
    t = PinnedTransport(inner=httpx.MockTransport(handler), resolver=res)
    async with httpx.AsyncClient(transport=t) as c:
        assert (await c.get("https://rebind.example.com/")).status_code == 200
        with pytest.raises(SSRFError):
            await c.get("https://rebind.example.com/")
    assert hosts == ["93.184.216.34"]


async def test_ipv6_target_is_bracketed():
    seen = {}

    def handler(request):
        seen["host"] = request.url.host
        return httpx.Response(200)

    t = PinnedTransport(inner=httpx.MockTransport(handler), resolver=_resolver(["2606:4700:4700::1111"]))
    async with httpx.AsyncClient(transport=t) as c:
        await c.get("https://v6.example.com/")
    assert seen["host"] == "2606:4700:4700::1111"


def test_private_needs_env_and_server_flag(monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_UPSTREAMS", "false")
    assert ssrf.effective_allow_private(True) is False
    monkeypatch.setenv("MCP_ALLOW_PRIVATE_UPSTREAMS", "true")
    assert ssrf.effective_allow_private(True) is True
    assert ssrf.effective_allow_private(False) is False


async def test_read_capped_enforces_size():
    big = httpx.Response(200, content=b"x" * 2048)
    with pytest.raises(SSRFError):
        await ssrf.read_capped(big, 1024)
