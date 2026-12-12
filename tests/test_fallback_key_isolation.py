"""A fallback-chain target receives its own credential, never the primary backend's."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from llm_gateway import proxy_helpers as ph


def _backend(name, key):
    return SimpleNamespace(name=name, api_key=key, base_url=f"http://{name}", fallback_urls=[])


@pytest.mark.asyncio
async def test_with_backend_auth_replaces_every_credential():
    owner_service = MagicMock(get_decrypted_key=AsyncMock(return_value=None))
    with patch("llm_gateway.services.get_owner_service", return_value=owner_service):
        out = await ph.with_backend_auth(
            {"Authorization": "Bearer primary-key", "x-api-key": "client", "x-trace": "1"},
            _backend("b", "b-key"), session=None, owner_id="o", provider_id="b")
    assert out == {"x-trace": "1", "Authorization": "Bearer b-key"}


@pytest.mark.asyncio
async def test_with_backend_auth_no_key_sends_none():
    owner_service = MagicMock(get_decrypted_key=AsyncMock(return_value=None))
    with patch("llm_gateway.services.get_owner_service", return_value=owner_service):
        out = await ph.with_backend_auth({"authorization": "Bearer primary-key"}, _backend("local", None),
                                         session=None, owner_id=None, provider_id="local")
    assert "authorization" not in {k.lower() for k in out}


@pytest.mark.asyncio
async def test_chain_target_gets_own_key_not_primarys():
    ph._model_quarantines.clear()
    primary, other = _backend("openai-main", "sk-primary"), _backend("groq-fb", "gsk-fallback")
    seen = []

    async def fake_try(backend, path, method, headers, body, raw_body, **kw):
        seen.append((backend.name, headers.get("Authorization")))
        status = 503 if backend is primary else 200
        return httpx.Response(status, json={}), backend.base_url, None

    service = MagicMock(list_backends=AsyncMock(return_value=[primary, other]))
    owner_service = MagicMock(get_decrypted_key=AsyncMock(return_value=None))
    with patch.object(ph, "try_backend_with_fallback", fake_try), \
         patch("llm_gateway.services.fallback_service.get_chain_targets",
               AsyncMock(return_value=[{"backend_name": "groq-fb", "model": "llama"}])), \
         patch("llm_gateway.services.fallback_service.rank_fallback_targets", lambda t: t), \
         patch("llm_gateway.services.get_owner_service", return_value=owner_service):
        r, _, served, _ = await ph.try_with_cross_provider_fallback(
            primary, "v1/chat/completions", "POST", {"Authorization": "Bearer sk-primary"},
            {"model": "gpt"}, None, session=None, service=service, fallback_chain_id=1, owner_id="o")
    ph._model_quarantines.clear()
    assert served is other and r.status_code == 200
    assert seen == [("openai-main", "Bearer sk-primary"), ("groq-fb", "Bearer gsk-fallback")]


@pytest.mark.asyncio
async def test_session_cookie_and_csrf_never_forwarded():
    owner_service = MagicMock(get_decrypted_key=AsyncMock(return_value=None))
    with patch("llm_gateway.services.get_owner_service", return_value=owner_service):
        out = await ph.with_backend_auth(
            {"Cookie": "fastapiusersauth=jwt", "X-CSRF-Token": "t", "x-llm-gateway-session-id": "s"},
            _backend("b", "k"), session=None, owner_id=None, provider_id="b")
    assert {k.lower() for k in out} == {"x-llm-gateway-session-id", "authorization"}


@pytest.mark.asyncio
async def test_chain_target_uses_owners_key_for_its_provider_type():
    """BYOK keys are stored per provider type, so the lookup must use the type, not the backend name."""
    ph._model_quarantines.clear()
    primary = SimpleNamespace(name="openai-main", api_key="sk-primary", base_url="http://p", fallback_urls=[],
                              backend_type=SimpleNamespace(value="openai"))
    other = SimpleNamespace(name="groq-fb", api_key="gsk-shared", base_url="http://g", fallback_urls=[],
                            backend_type=SimpleNamespace(value="groq"))
    seen = []

    async def fake_try(backend, path, method, headers, body, raw_body, **kw):
        seen.append((backend.name, headers.get("Authorization")))
        return httpx.Response(503 if backend is primary else 200, json={}), backend.base_url, None

    async def owner_key(_session, owner_id, provider):
        return {"groq": "gsk-owner"}.get(provider)

    service = MagicMock(list_backends=AsyncMock(return_value=[primary, other]))
    owner_service = MagicMock(get_decrypted_key=AsyncMock(side_effect=owner_key))
    with patch.object(ph, "try_backend_with_fallback", fake_try), \
         patch("llm_gateway.services.fallback_service.get_chain_targets",
               AsyncMock(return_value=[{"backend_name": "groq-fb", "model": "llama"}])), \
         patch("llm_gateway.services.fallback_service.rank_fallback_targets", lambda t: t), \
         patch("llm_gateway.services.get_owner_service", return_value=owner_service):
        await ph.try_with_cross_provider_fallback(
            primary, "v1/chat/completions", "POST", {"Authorization": "Bearer sk-primary"},
            {"model": "gpt"}, None, session=None, service=service, fallback_chain_id=1, owner_id="o")
    ph._model_quarantines.clear()
    assert seen[-1] == ("groq-fb", "Bearer gsk-owner")
