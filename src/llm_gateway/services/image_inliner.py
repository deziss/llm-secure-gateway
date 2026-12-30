"""Remote Image URL-to-Base64 Inlining for Local & Air-Gapped Inference Backends.

Ensures that multimodal requests sent to local vLLM/Ollama nodes without
direct internet egress can process remote image URLs directly.
"""

import base64
import ipaddress
import logging
from urllib.parse import urlparse

import httpx

from ..mcp.ssrf import SSRFError, check_ip, read_capped, resolve_and_vet

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB per inlined image


def _is_blocked_hostname(hostname: str) -> bool:
    low = hostname.rstrip(".").lower()
    return (
        low in ("localhost", "localhost.localdomain", "metadata.google.internal")
        or low.endswith(".localhost")
    )


def is_ssrf_safe(url: str) -> bool:
    """Validate that the target URL is safe and does not target internal/metadata endpoints."""
    try:
        if not isinstance(url, str) or len(url) > 2048:
            return False
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if parsed.username or parsed.password or "@" in parsed.netloc:
            return False
        if parsed.fragment:
            return False
        hostname = (parsed.hostname or "").strip()
        if not hostname or _is_blocked_hostname(hostname):
            return False
        # Verify port is parseable
        _ = parsed.port
        try:
            ip = ipaddress.ip_address(hostname)
            if check_ip(ip, allow_private=False) is not None:
                return False
        except ValueError:
            pass  # Domain name; resolved and vetted before connect in _ImagePinnedTransport
        return True
    except Exception:
        return False


class _ImagePinnedTransport(httpx.AsyncBaseTransport):
    """Resolve + vet every DNS record per request, then connect to the vetted IP.

    Unlike ``mcp.ssrf.PinnedTransport``, allows public ``http://`` image URLs as
    well as ``https://`` while keeping all private, loopback, metadata, reserved,
    and IPv4-embedding IPv6 ranges strictly blocked.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None):
        self._inner = inner or httpx.AsyncHTTPTransport(verify=True, retries=0)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if not is_ssrf_safe(url):
            raise SSRFError(f"Blocked image URL: {url}")
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").strip()
        port = parsed.port or (443 if scheme == "https" else 80)
        ip = await resolve_and_vet(host, port, allow_private=False)
        ip_host = f"[{ip}]" if ":" in ip else ip
        request.url = request.url.copy_with(host=ip)
        if "host" not in request.headers:
            default = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
            request.headers["Host"] = host if default else f"{host}:{port}"
        if scheme == "https":
            request.extensions = {**request.extensions, "sni_hostname": host}
        request.extensions = {**request.extensions, "ssrf_pinned_ip": ip_host}
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def inline_remote_images(messages: list, timeout_sec: float = 5.0) -> list:
    """Inspect and convert remote image URLs in chat messages to inline Base64 data URIs."""
    if not isinstance(messages, list):
        return messages

    has_remote_image = False
    for msg in messages:
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            for part in msg["content"]:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    img_data = part.get("image_url", {})
                    url = img_data.get("url", "") if isinstance(img_data, dict) else ""
                    if url.startswith(("http://", "https://")):
                        has_remote_image = True
                        break

    if not has_remote_image:
        return messages

    # Clone messages deeply enough to modify image URLs safely
    new_messages = []
    async with httpx.AsyncClient(
        timeout=timeout_sec,
        follow_redirects=False,
        transport=_ImagePinnedTransport(),
    ) as client:
        for msg in messages:
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                new_messages.append(msg)
                continue

            new_content = []
            for part in msg["content"]:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    img_data = part.get("image_url", {})
                    url = img_data.get("url", "") if isinstance(img_data, dict) else ""
                    if url.startswith(("http://", "https://")) and is_ssrf_safe(url):
                        try:
                            async with client.stream("GET", url) as resp:
                                if resp.status_code == 200:
                                    content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip().lower()
                                    if not content_type.startswith("image/"):
                                        raise SSRFError(f"Non-image content-type: {content_type}")
                                    raw = await read_capped(resp, MAX_IMAGE_BYTES)
                                    b64 = base64.b64encode(raw).decode("ascii")
                                    data_uri = f"data:{content_type};base64,{b64}"
                                    new_content.append({"type": "image_url", "image_url": {"url": data_uri}})
                                    continue
                        except Exception as e:
                            logger.warning("Failed to inline image '%s': %s", url, e)
                new_content.append(part)

            msg_copy = dict(msg)
            msg_copy["content"] = new_content
            new_messages.append(msg_copy)

    return new_messages
