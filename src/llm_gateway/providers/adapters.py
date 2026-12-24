"""Native provider adapters as httpx transports.

``proxy_helpers._get_client(base_url, backend)`` gives a backend that needs one
an ``httpx.AsyncClient`` whose transport is chosen here. Every route, bridge,
fallback and telemetry path keeps sending and reading the OpenAI format; the
transport rewrites the request for the provider and the response back.

- :class:`AzureOpenAITransport` - v1 or deployment URLs, api-key or Entra token.
- :class:`BedrockTransport` - Converse / ConverseStream (SigV4 or Bedrock API key),
  Titan and Cohere embeddings, model listing.
- :class:`VertexTransport` - Vertex OpenAI-compatible endpoint with a cached
  service-account or metadata-server token.
- :class:`QueryAuthTransport` - moves a query-string credential into the URL.

Each transport owns an inner ``httpx.AsyncClient``; tests swap the inner
transport through :data:`INNER_TRANSPORT_FACTORY`.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional
from urllib.parse import quote, urlsplit

import httpx

from . import converse as cv
from .auth import (
    QUERY_AUTH_HEADER,
    auth_style_for,
    backend_spec,
    backend_type_value,
    provider_config,
    provider_secrets,
    raw_api_key,
)
from .eventstream import EventStreamDecoder, EventStreamError
from .sigv4 import AwsCredentials, sign
from .tokens import (
    TokenCache,
    TokenError,
    azure_client_credentials_fetcher,
    gcp_metadata_fetcher,
    gcp_service_account_fetcher,
)

logger = logging.getLogger(__name__)

_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=4.0)
_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT", "120.0"))
_HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "te", "upgrade",
        "proxy-authorization", "proxy-authenticate", "trailers"}


def _default_inner() -> httpx.AsyncBaseTransport:
    return httpx.AsyncHTTPTransport(limits=_LIMITS)


# Swapped by tests to route adapter traffic into an httpx.MockTransport.
INNER_TRANSPORT_FACTORY: Callable[[], httpx.AsyncBaseTransport] = _default_inner


class _Stream(httpx.AsyncByteStream):
    def __init__(self, gen: AsyncIterator[bytes], close: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        self._gen = gen
        self._close = close

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._gen:
            yield chunk

    async def aclose(self) -> None:
        if self._close is not None:
            await self._close()


def _raw_iter(up: httpx.Response) -> AsyncIterator[bytes]:
    """Raw body chunks of ``up``; a body already read (e.g. by a mock transport) is replayed."""
    if up.is_stream_consumed:
        async def once() -> AsyncIterator[bytes]:
            yield up.content
        return once()
    return up.aiter_raw()


def _json_response(status: int, obj: Any, request: Optional[httpx.Request] = None) -> httpx.Response:
    return httpx.Response(status, json=obj, request=request)


def op_path(url: httpx.URL) -> str:
    """The OpenAI operation of a gateway URL: ``.../v1/chat/completions`` -> ``chat/completions``."""
    path = url.path
    idx = path.rfind("/v1/")
    if idx >= 0:
        return path[idx + 4:].strip("/")
    return path.strip("/")


def _origin(base_url: str) -> str:
    p = urlsplit(base_url)
    return f"{p.scheme}://{p.netloc}"


def _forward_headers(request: httpx.Request) -> Dict[str, str]:
    return {k: v for k, v in request.headers.items() if k.lower() not in _HOP}


class ProviderTransport(httpx.AsyncBaseTransport):
    """Base: snapshot of the backend's settings plus an inner HTTP client."""

    def __init__(self, backend: Any, inner: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.name = getattr(backend, "name", "?")
        self.base_url = str(getattr(backend, "base_url", "") or "").rstrip("/")
        self.config = provider_config(backend)
        self.secrets = provider_secrets(backend)
        self.api_key = raw_api_key(backend)
        self.auth_style = auth_style_for(backend)
        self.models: List[str] = list(getattr(backend, "models", None) or [])
        spec = backend_spec(backend)
        self.model_hints: List[str] = list(spec.model_hints) if spec else []
        self.client = httpx.AsyncClient(transport=inner or INNER_TRANSPORT_FACTORY(), timeout=_TIMEOUT)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        try:
            return await self.dispatch(request, op_path(request.url), body)
        except TokenError as e:
            logger.warning("Provider auth failed for %s: %s", self.name, e)
            return _json_response(401, cv.openai_error(401, str(e), "provider_auth_error"), request)

    async def dispatch(self, request: httpx.Request, op: str, body: bytes) -> httpx.Response:
        raise NotImplementedError

    async def passthrough(self, method: str, url: str, headers: Dict[str, str], content: bytes,
                          request: Optional[httpx.Request] = None) -> httpx.Response:
        up_req = self.client.build_request(method, url, headers=headers, content=content or None)
        up = await self.client.send(up_req, stream=True)
        drop = _HOP | ({"content-encoding"} if up.is_stream_consumed else set())
        out_headers = [(k, v) for k, v in up.headers.multi_items() if k.lower() not in drop]
        return httpx.Response(up.status_code, headers=out_headers, stream=_Stream(_raw_iter(up), up.aclose),
                              request=request)

    def synthetic_models(self) -> httpx.Response:
        ids = self.models or self.model_hints
        return _json_response(200, {"object": "list", "data": [
            {"id": m, "object": "model", "owned_by": self.name} for m in ids]})

    # -- used by routers/backends.py -------------------------------------------
    async def list_models(self) -> List[str]:
        req = httpx.Request("GET", f"{self.base_url}/v1/models")
        resp = await self.handle_async_request(req)
        await resp.aread()
        if resp.status_code != 200:
            raise RuntimeError(f"model list failed: HTTP {resp.status_code} {resp.text[:200]}")
        return [m["id"] for m in resp.json().get("data", []) if isinstance(m, dict) and m.get("id")]

    async def health(self) -> Dict[str, Any]:
        models = await self.list_models()
        return {"status": "healthy", "checked_path": "models", "models": models}


class QueryAuthTransport(ProviderTransport):
    async def dispatch(self, request: httpx.Request, op: str, body: bytes) -> httpx.Response:
        headers = _forward_headers(request)
        url = request.url
        cred = headers.pop(QUERY_AUTH_HEADER, None)
        if cred and "=" in cred:
            k, v = cred.split("=", 1)
            url = url.copy_merge_params({k: v})
        return await self.passthrough(request.method, str(url), headers, body, request)


# --------------------------------------------------------------------------- Azure
class AzureOpenAITransport(ProviderTransport):
    def __init__(self, backend: Any, inner: Optional[httpx.AsyncBaseTransport] = None) -> None:
        super().__init__(backend, inner)
        self.mode = str(self.config.get("api_mode") or "v1").lower()
        self.api_version = str(self.config.get("api_version") or "2024-10-21")
        deps = self.config.get("deployments") or {}
        self.deployments: Dict[str, str] = {str(k): str(v) for k, v in deps.items()} if isinstance(deps, dict) else {}
        self._token: Optional[TokenCache] = None

    def build_url(self, op: str, model: Optional[str], query: str = "") -> str:
        origin = _origin(self.base_url)
        if self.mode == "deployment":
            dep = self.deployments.get(model or "", model or "")
            if not dep:
                raise ValueError("deployment mode needs a model (deployment) name")
            return f"{origin}/openai/deployments/{quote(dep, safe='')}/{op}?api-version={quote(self.api_version)}"
        url = f"{origin}/openai/v1/{op}"
        return f"{url}?{query}" if query else url

    def _entra(self) -> TokenCache:
        if self._token is None:
            fetch = azure_client_credentials_fetcher(
                str(self.config.get("tenant_id") or ""), str(self.config.get("client_id") or ""),
                str(self.secrets.get("client_secret") or ""), self.client,
                scope=str(self.config.get("entra_scope") or "https://cognitiveservices.azure.com/.default"))
            self._token = TokenCache(fetch)
        return self._token

    async def dispatch(self, request: httpx.Request, op: str, body: bytes) -> httpx.Response:
        model = None
        if body:
            try:
                model = (json.loads(body) or {}).get("model")
            except (ValueError, AttributeError):
                model = None
        if op == "models" and self.mode == "deployment":
            ids = list(self.deployments) or self.models
            return _json_response(200, {"object": "list", "data": [{"id": m, "object": "model"} for m in ids]}, request)
        try:
            url = self.build_url(op, model, request.url.query.decode("ascii", "replace"))
        except ValueError as e:
            return _json_response(400, cv.openai_error(400, str(e), "invalid_request_error"), request)
        headers = _forward_headers(request)
        if self.auth_style == "azure-entra":
            headers = {k: v for k, v in headers.items() if k.lower() not in ("api-key", "authorization")}
            headers["Authorization"] = f"Bearer {await self._entra().get()}"
        elif not any(k.lower() in ("api-key", "authorization") for k in headers) and self.api_key:
            headers["api-key"] = self.api_key
        resp = await self.passthrough(request.method, url, headers, body, request)
        if resp.status_code == 401 and self._token is not None:
            self._token.invalidate()
        return resp


# --------------------------------------------------------------------------- Bedrock
_REGION_RE = re.compile(r"bedrock(?:-runtime)?(?:-fips)?\.([a-z0-9-]+)\.amazonaws\.com")


class BedrockTransport(ProviderTransport):
    def __init__(self, backend: Any, inner: Optional[httpx.AsyncBaseTransport] = None) -> None:
        super().__init__(backend, inner)
        m = _REGION_RE.search(self.base_url)
        self.region = str(self.config.get("region") or (m.group(1) if m else "") or "us-east-1")
        self.runtime = _origin(self.base_url) if self.base_url else f"https://bedrock-runtime.{self.region}.amazonaws.com"
        self.control = str(self.config.get("control_endpoint") or f"https://bedrock.{self.region}.amazonaws.com")

    def credentials(self) -> AwsCredentials:
        key_id = self.config.get("aws_access_key_id") or os.getenv("AWS_ACCESS_KEY_ID")
        secret = self.secrets.get("aws_secret_access_key") or os.getenv("AWS_SECRET_ACCESS_KEY")
        token = self.secrets.get("aws_session_token") or (
            os.getenv("AWS_SESSION_TOKEN") if not self.config.get("aws_access_key_id") else None)
        if not key_id or not secret:
            raise TokenError("Bedrock SigV4 needs aws_access_key_id and aws_secret_access_key")
        return AwsCredentials(str(key_id), str(secret), str(token) if token else None)

    def _auth(self, method: str, url: str, headers: Dict[str, str], body: bytes, service: str,
              inbound: Optional[httpx.Request]) -> Dict[str, str]:
        if self.auth_style == "bearer":
            # Bedrock API key. with_backend_auth already set it (or an owner key);
            # an inbound header is only trusted in this style.
            bearer = inbound.headers.get("authorization") if inbound is not None else None
            if not bearer and self.api_key:
                bearer = f"Bearer {self.api_key}"
            if not bearer:
                raise TokenError("Bedrock API-key auth needs an API key")
            return {**headers, "Authorization": bearer}
        return sign(method, url, headers, body, self.credentials(), self.region, service)

    async def _send(self, method: str, url: str, body: bytes, inbound: Optional[httpx.Request],
                    service: str = "bedrock", accept: str = "application/json") -> httpx.Response:
        headers = {"content-type": "application/json", "accept": accept} if body else {"accept": accept}
        headers = self._auth(method, url, headers, body, service, inbound)
        req = self.client.build_request(method, url, headers=headers, content=body or None)
        return await self.client.send(req, stream=True)

    @staticmethod
    async def _error(up: httpx.Response, request: Optional[httpx.Request]) -> httpx.Response:
        raw = await up.aread()
        await up.aclose()
        try:
            msg = json.loads(raw).get("message") or raw.decode("utf-8", "replace")
        except (ValueError, AttributeError):
            msg = raw.decode("utf-8", "replace")
        etype = (up.headers.get("x-amzn-errortype") or "upstream_error").split(":")[0]
        return _json_response(up.status_code, cv.openai_error(up.status_code, msg, etype), request)

    def model_url(self, model: str, action: str) -> str:
        return f"{self.runtime}/model/{quote(model, safe='')}/{action}"

    async def dispatch(self, request: httpx.Request, op: str, body: bytes) -> httpx.Response:
        if op == "models":
            return await self._models(request)
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            return _json_response(400, cv.openai_error(400, "body is not JSON", "invalid_request_error"), request)
        if op == "chat/completions":
            return await self._chat(request, data)
        if op == "embeddings":
            return await self._embeddings(request, data)
        return _json_response(404, cv.openai_error(404, f"Bedrock adapter does not support /{op}", "not_found"), request)

    async def _chat(self, request: httpx.Request, data: Dict[str, Any]) -> httpx.Response:
        from ..services.image_inliner import inline_remote_images

        if isinstance(data.get("messages"), list):
            data["messages"] = await inline_remote_images(data["messages"])
        model, conv = cv.openai_to_converse(data)
        if not model:
            return _json_response(400, cv.openai_error(400, "model is required", "invalid_request_error"), request)
        stream = bool(data.get("stream"))
        payload = json.dumps(conv, separators=(",", ":")).encode()
        url = self.model_url(model, "converse-stream" if stream else "converse")
        up = await self._send("POST", url, payload, request,
                              accept="application/vnd.amazon.eventstream" if stream else "application/json")
        if up.status_code >= 400:
            return await self._error(up, request)
        if not stream:
            raw = await up.aread()
            await up.aclose()
            return _json_response(200, cv.converse_to_openai(json.loads(raw), model), request)
        mapper = cv.ConverseStreamMapper(model)
        return httpx.Response(200, headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
                              stream=_Stream(bedrock_sse(_raw_iter(up), mapper), up.aclose), request=request)

    async def _embeddings(self, request: httpx.Request, data: Dict[str, Any]) -> httpx.Response:
        model = str(data.get("model") or "")
        inp = data.get("input")
        texts = [inp] if isinstance(inp, str) else [str(t) for t in (inp or [])]
        if not model or not texts:
            return _json_response(400, cv.openai_error(400, "model and input are required", "invalid_request_error"), request)
        results = []
        for req_body in cv.embeddings_request(model, texts, data):
            up = await self._send("POST", self.model_url(model, "invoke"),
                                  json.dumps(req_body).encode(), request)
            if up.status_code >= 400:
                return await self._error(up, request)
            results.append(json.loads(await up.aread()))
            await up.aclose()
        return _json_response(200, cv.embeddings_response(model, results), request)

    async def _models(self, request: Optional[httpx.Request]) -> httpx.Response:
        url = f"{self.control}/foundation-models"
        up = await self._send("GET", url, b"", request)
        if up.status_code >= 400:
            return await self._error(up, request)
        data = json.loads(await up.aread())
        await up.aclose()
        ids = [m.get("modelId") for m in data.get("modelSummaries", []) if m.get("modelId")]
        return _json_response(200, {"object": "list", "data": [{"id": i, "object": "model", "owned_by": "bedrock"} for i in ids]}, request)


async def bedrock_sse(raw: AsyncIterator[bytes], mapper: cv.ConverseStreamMapper) -> AsyncIterator[bytes]:
    """ConverseStream eventstream bytes -> OpenAI SSE. Errors end the stream with an error event + [DONE]."""
    decoder = EventStreamDecoder()
    try:
        async for chunk in raw:
            try:
                messages = decoder.feed(chunk)
            except EventStreamError as e:
                yield mapper.error(f"Bedrock event stream corrupted: {e}", "stream_decode_error")
                yield cv.DONE
                return
            for msg in messages:
                if msg.message_type in ("exception", "error"):
                    try:
                        text = json.loads(msg.payload or b"{}").get("message")
                    except ValueError:
                        text = None
                    text = text or msg.headers.get(":error-message") or msg.payload.decode("utf-8", "replace")
                    yield mapper.error(text, msg.event_type or str(msg.headers.get(":error-code", "upstream_error")))
                    yield cv.DONE
                    return
                try:
                    payload = json.loads(msg.payload) if msg.payload else {}
                except ValueError:
                    continue
                for out in mapper.map(msg.event_type, payload):
                    yield out
    except httpx.HTTPError as e:
        yield mapper.error(f"Bedrock stream interrupted: {type(e).__name__}", "upstream_error")
        yield cv.DONE
        return
    if decoder.pending:
        yield mapper.error("Bedrock event stream ended mid-frame", "stream_decode_error")
    yield cv.DONE


# --------------------------------------------------------------------------- Vertex
class VertexTransport(ProviderTransport):
    def __init__(self, backend: Any, inner: Optional[httpx.AsyncBaseTransport] = None) -> None:
        super().__init__(backend, inner)
        self.project = str(self.config.get("project") or "")
        self.location = str(self.config.get("location") or "global")
        self.api_version = str(self.config.get("api_version") or "v1")
        self._tokens: Optional[TokenCache] = None

    def host(self) -> str:
        if self.config.get("endpoint_host"):
            return str(self.config["endpoint_host"])
        return "aiplatform.googleapis.com" if self.location == "global" else f"{self.location}-aiplatform.googleapis.com"

    def build_url(self, op: str) -> str:
        if not self.project:
            raise ValueError("Vertex needs a project ID")
        return (f"https://{self.host()}/{self.api_version}/projects/{quote(self.project, safe='')}"
                f"/locations/{quote(self.location, safe='')}/endpoints/openapi/{op}")

    def tokens(self) -> TokenCache:
        if self._tokens is None:
            if self.auth_style == "gcp-metadata":
                fetch = gcp_metadata_fetcher(self.client, str(self.config.get("metadata_url") or "") or
                                             "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token")
            else:
                sa = self.secrets.get("service_account_json")
                if not sa:
                    raise TokenError("Vertex service-account auth needs service_account_json")
                fetch = gcp_service_account_fetcher(sa, self.client)
            self._tokens = TokenCache(fetch)
        return self._tokens

    async def dispatch(self, request: httpx.Request, op: str, body: bytes) -> httpx.Response:
        if op == "models":
            return self.synthetic_models()
        try:
            url = self.build_url(op)
        except ValueError as e:
            return _json_response(400, cv.openai_error(400, str(e), "invalid_request_error"), request)
        headers = {k: v for k, v in _forward_headers(request).items()
                   if k.lower() in ("content-type", "accept", "accept-encoding", "user-agent")}
        headers["Authorization"] = f"Bearer {await self.tokens().get()}"
        resp = await self.passthrough(request.method, url, headers, body, request)
        if resp.status_code == 401:
            self.tokens().invalidate()
        return resp

    async def health(self) -> Dict[str, Any]:
        await self.tokens().get()
        return {"status": "healthy", "checked_path": "token", "models": self.models or self.model_hints}


def _extract_path(obj: Any, path: str) -> Any:
    """Read a dotted/indexed path like ``data.choices[0].text`` from decoded JSON."""
    cur = obj
    for part in path.split("."):
        if not part:
            continue
        m = re.fullmatch(r"([^\[]+)\[(\d+)\]", part)
        if m:
            key, idx = m.group(1), int(m.group(2))
            if not isinstance(cur, dict) or key not in cur:
                return None
            cur = cur[key]
            if not isinstance(cur, list) or idx >= len(cur):
                return None
            cur = cur[idx]
        elif isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            if idx >= len(cur):
                return None
            cur = cur[idx]
        else:
            return None
    return cur


class CustomProviderTransport(ProviderTransport):
    """Declarative HTTP adapter for non-OpenAI upstream APIs (e.g. ``POST /api/generate``).

    Configured via ``backend.provider_config``:
      - ``adapter_protocol``: ``"custom_http"`` (activates this adapter)
      - ``request_path``: e.g. ``"/api/generate"`` (default ``"/api/generate"``)
      - ``prompt_field``: JSON field receiving flattened messages (default ``"prompt"``)
      - ``model_field``: JSON field receiving model id (default ``"model"``; empty omits it)
      - ``response_text_path``: dotted path to reply text (default ``"response"``)
      - ``models_path``: optional GET path for model listing (default ``""`` = synthetic)
      - ``models_list_path``: dotted path to list in models response (default ``"models"``)
      - ``models_id_field``: item key for model id (default ``"name"``)
      - ``extra_body``: optional dict merged into outbound JSON payload
    """

    def _cfg_str(self, key: str, default: str) -> str:
        val = self.config.get(key)
        return str(val).strip() if val is not None and str(val).strip() != "" else default

    def _messages_to_prompt(self, messages: Any) -> str:
        if not isinstance(messages, list):
            return str(messages or "")
        parts: List[str] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user").capitalize()
            content = msg.get("content")
            if isinstance(content, list):
                text = "".join(
                    str(b.get("text") or "") for b in content if isinstance(b, dict)
                )
            else:
                text = str(content or "")
            if text:
                parts.append(f"{role}: {text}")
        return "\n\n".join(parts)

    async def list_models(self) -> List[str]:
        mpath = self._cfg_str("models_path", "")
        if not mpath:
            return list(self.models or self.model_hints)
        url = f"{self.base_url}/{mpath.lstrip('/')}"
        headers: Dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        resp = await self.client.get(url, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"GET {url} -> HTTP {resp.status_code}")
        data = resp.json()
        list_path = self._cfg_str("models_list_path", "models")
        items = data if isinstance(data, list) else (_extract_path(data, list_path) or [])
        id_field = self._cfg_str("models_id_field", "name")
        out: List[str] = []
        for item in items:
            if isinstance(item, str) and item:
                out.append(item)
            elif isinstance(item, dict):
                mid = item.get(id_field) or item.get("id") or item.get("name")
                if mid:
                    out.append(str(mid))
        return out

    async def dispatch(self, request: httpx.Request, op: str, body: bytes) -> httpx.Response:
        if op == "models":
            try:
                ids = await self.list_models()
                return _json_response(
                    200,
                    {"object": "list", "data": [{"id": m, "object": "model"} for m in ids]},
                    request,
                )
            except Exception as exc:
                return _json_response(502, cv.openai_error(502, str(exc), "upstream_error"), request)

        if op != "chat/completions":
            return _json_response(
                400,
                cv.openai_error(400, f"Operation '{op}' is not supported by custom_http adapter", "invalid_request_error"),
                request,
            )

        try:
            payload = json.loads(body or b"{}")
        except ValueError as exc:
            return _json_response(400, cv.openai_error(400, f"Invalid JSON: {exc}", "invalid_request_error"), request)

        req_path = self._cfg_str("request_path", "/api/generate")
        prompt_field = self._cfg_str("prompt_field", "prompt")
        model_field = self.config.get("model_field", "model")
        resp_path = self._cfg_str("response_text_path", "response")

        out_body: Dict[str, Any] = {}
        extra = self.config.get("extra_body")
        if isinstance(extra, dict):
            out_body.update(extra)
        model_name = str(payload.get("model") or (self.models[0] if self.models else ""))
        if model_field:
            out_body[str(model_field)] = model_name
        out_body[prompt_field] = self._messages_to_prompt(payload.get("messages"))
        if payload.get("max_tokens") is not None:
            out_body.setdefault("max_tokens", payload["max_tokens"])
        if payload.get("temperature") is not None:
            out_body.setdefault("temperature", payload["temperature"])

        url = f"{self.base_url}/{req_path.lstrip('/')}"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        up = await self.client.post(url, json=out_body, headers=headers)
        if up.status_code >= 400:
            return _json_response(
                up.status_code,
                cv.openai_error(up.status_code, up.text[:500] or f"HTTP {up.status_code}", "upstream_error"),
                request,
            )
        try:
            up_data = up.json()
        except ValueError as exc:
            return _json_response(502, cv.openai_error(502, f"Non-JSON upstream reply: {exc}", "upstream_error"), request)

        extracted = _extract_path(up_data, resp_path)
        text = "" if extracted is None else str(extracted)
        resp_id = f"chatcmpl-custom-{self.name}"

        if payload.get("stream"):
            async def _sse() -> AsyncIterator[bytes]:
                chunk = {
                    "id": resp_id,
                    "object": "chat.completion.chunk",
                    "model": model_name,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
                }
                end = {
                    "id": resp_id,
                    "object": "chat.completion.chunk",
                    "model": model_name,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                yield f"data: {json.dumps(end)}\n\n".encode("utf-8")
                yield b"data: [DONE]\n\n"

            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                stream=_Stream(_sse()),
                request=request,
            )

        completion = {
            "id": resp_id,
            "object": "chat.completion",
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        return _json_response(200, completion, request)

    async def health(self) -> Dict[str, Any]:
        ids = await self.list_models()
        return {"status": "healthy", "checked_path": self._cfg_str("models_path", "synthetic"), "models": ids}


# --------------------------------------------------------------------------- factory
_ADAPTERS = {
    "azure-openai": AzureOpenAITransport,
    "bedrock": BedrockTransport,
    "vertex": VertexTransport,
    "custom_http": CustomProviderTransport,
}


def adapter_kind(backend: Any) -> Optional[str]:
    """Which transport ``backend`` needs, or None for a plain pooled client."""
    cfg = provider_config(backend)
    if str(cfg.get("adapter_protocol") or "").strip().lower() == "custom_http":
        return "custom_http"
    spec = backend_spec(backend)
    proto = spec.protocol if spec else backend_type_value(backend)
    if proto in _ADAPTERS:
        return proto
    if spec is not None and auth_style_for(backend) == "query":
        return "query"
    return None


def make_transport(backend: Any, inner: Optional[httpx.AsyncBaseTransport] = None) -> ProviderTransport:
    kind = adapter_kind(backend)
    if kind is None:
        raise ValueError(f"backend {getattr(backend, 'name', '?')} needs no adapter")
    cls = _ADAPTERS.get(kind, QueryAuthTransport)
    return cls(backend, inner)
