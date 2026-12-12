"""Cached OAuth access tokens with single-flight refresh.

Used for Vertex (service-account JWT assertion or the GCE metadata server) and
Azure OpenAI with Entra ID client credentials. Concurrent requests that find
the token expired wait on one refresh instead of each fetching their own.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Awaitable, Callable, Dict, Optional, Tuple

import httpx

GCP_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
GCP_METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
AZURE_SCOPE = "https://cognitiveservices.azure.com/.default"
_SKEW = 60.0  # refresh this many seconds before expiry

Fetcher = Callable[[], Awaitable[Tuple[str, float]]]


class TokenError(RuntimeError):
    pass


class TokenCache:
    """Holds one bearer token; ``get()`` refreshes it in a single flight."""

    def __init__(self, fetch: Fetcher, clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch = fetch
        self._clock = clock
        self._token: Optional[str] = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        self.refreshes = 0

    def _valid(self) -> bool:
        return self._token is not None and self._clock() < self._expires_at - _SKEW

    async def get(self) -> str:
        if self._valid():
            return self._token  # type: ignore[return-value]
        async with self._lock:
            if self._valid():
                return self._token  # type: ignore[return-value]
            token, ttl = await self._fetch()
            self.refreshes += 1
            self._token, self._expires_at = token, self._clock() + float(ttl)
            return token

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0


def _token_from(resp: httpx.Response, who: str) -> Tuple[str, float]:
    if resp.status_code != 200:
        raise TokenError(f"{who} token request failed: HTTP {resp.status_code} {resp.text[:200]}")
    data = resp.json()
    token = data.get("access_token")
    if not token:
        raise TokenError(f"{who} token response has no access_token")
    return token, float(data.get("expires_in") or 3600)


def gcp_service_account_fetcher(sa_json: str, client: httpx.AsyncClient,
                                scope: str = GCP_SCOPE) -> Fetcher:
    """Exchange an RS256-signed JWT assertion for an access token (RFC 7523)."""
    try:
        info: Dict[str, str] = json.loads(sa_json) if isinstance(sa_json, str) else dict(sa_json)
    except ValueError as e:
        raise TokenError("service account JSON is not valid JSON") from e
    for key in ("client_email", "private_key"):
        if not info.get(key):
            raise TokenError(f"service account JSON lacks '{key}'")
    token_uri = info.get("token_uri") or "https://oauth2.googleapis.com/token"

    async def fetch() -> Tuple[str, float]:
        import jwt  # pyjwt (+ cryptography for RS256)

        now = int(time.time())
        claims = {"iss": info["client_email"], "scope": scope, "aud": token_uri,
                  "iat": now, "exp": now + 3600}
        headers = {"kid": info["private_key_id"]} if info.get("private_key_id") else None
        assertion = jwt.encode(claims, info["private_key"], algorithm="RS256", headers=headers)
        resp = await client.post(token_uri, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
        return _token_from(resp, "Google service account")

    return fetch


def gcp_metadata_fetcher(client: httpx.AsyncClient, url: str = GCP_METADATA_TOKEN_URL) -> Fetcher:
    async def fetch() -> Tuple[str, float]:
        resp = await client.get(url, headers={"Metadata-Flavor": "Google"}, timeout=5.0)
        return _token_from(resp, "GCE metadata server")

    return fetch


def azure_client_credentials_fetcher(tenant_id: str, client_id: str, client_secret: str,
                                     client: httpx.AsyncClient, scope: str = AZURE_SCOPE,
                                     authority: str = "https://login.microsoftonline.com") -> Fetcher:
    if not (tenant_id and client_id and client_secret):
        raise TokenError("Entra ID auth needs tenant_id, client_id and client_secret")
    url = f"{authority.rstrip('/')}/{tenant_id}/oauth2/v2.0/token"

    async def fetch() -> Tuple[str, float]:
        resp = await client.post(url, data={"grant_type": "client_credentials", "client_id": client_id,
                                            "client_secret": client_secret, "scope": scope})
        return _token_from(resp, "Entra ID")

    return fetch
