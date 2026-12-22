"""Tests verifying GUARDRAIL_PACKS wiring across proxy paths and admin settings."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient

from llm_gateway import proxy_helpers
from llm_gateway.routers import settings as settings_router
from llm_gateway.services import config_service as global_config_service
from llm_gateway.services.guardrails_service import (
    GuardrailAction,
    GuardrailPhase,
    evaluate_guardrail,
    list_guardrail_packs,
    make_output_guardrail_fn,
    output_guardrail_fn,
)

SQLI_MESSAGES = [{"role": "user", "content": "admin' UNION SELECT password FROM users --"}]
DB_URI_SECRET = "Connect using postgresql://svc:topsecret@10.0.0.5/prod"


class _BeyondGuardrails(Exception):
    """Sentinel raised once execution clears the guardrail stage."""


def _sentinel(*args, **kwargs):
    raise _BeyondGuardrails()


def _mock_async_session():
    from sqlalchemy.ext.asyncio import AsyncSession

    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    scalar_result = MagicMock()
    scalar_result.first.return_value = None
    scalar_result.all.return_value = []
    result.scalars.return_value = scalar_result
    session.execute.return_value = result
    return session


def _request(body: dict) -> MagicMock:
    req = MagicMock(spec=Request)
    req.method = "POST"
    req.url = "http://localhost:8000/v1/chat/completions"
    req.query_params = {}
    req.headers = {"authorization": "Bearer sk-test", "user-agent": "pytest/1.0"}
    req.state = MagicMock()
    req.state.user = MagicMock()
    req.state.user.owner_id = "pack-test-owner"
    req.state.user.key_hash = "khash"
    req.json = AsyncMock(return_value=body)
    req.client = MagicMock()
    req.client.host = "10.0.0.1"
    req.scope = {"state": {}}
    return req


def _config(**overrides):
    defaults = {
        "ENABLE_GUARDRAILS": "true",
        "ENABLE_BUDGET_ENFORCEMENT": "false",
        "GUARDRAIL_SENSITIVITY": "medium",
        "GUARDRAIL_PACKS": "",
    }
    defaults.update(overrides)

    async def get_setting(session, key, default=""):
        return defaults.get(key, default)

    cs = AsyncMock()
    cs.get_setting = AsyncMock(side_effect=get_setting)
    return cs


def _backend(provider: str = "openai"):
    backend = MagicMock()
    backend.name = "pack-backend"
    backend.backend_type = MagicMock()
    backend.backend_type.value = provider
    backend.base_url = "http://upstream.invalid"
    backend.fallback_urls = []
    backend.api_key = "sk-upstream"
    backend.translation_mode = "none"
    return backend


# ---------------------------------------------------------------------------
# Admin settings endpoint: GET /admin/settings/guardrail-packs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_guardrail_packs_endpoint_lists_all_and_enabled():
    app = FastAPI()
    app.include_router(settings_router.router)

    fake_session = _mock_async_session()

    async def _override_session():
        yield fake_session

    app.dependency_overrides[settings_router.get_session] = _override_session
    app.dependency_overrides[settings_router.require_admin] = lambda: MagicMock(email="admin@test.local")

    # Verify OpenAPI schema has unique operation IDs and route exists
    schema = app.openapi()
    assert "/admin/settings/guardrail-packs" in schema["paths"]
    assert "get" in schema["paths"]["/admin/settings/guardrail-packs"]
    op_ids = [
        op["operationId"]
        for path_item in schema["paths"].values()
        for op in path_item.values()
        if isinstance(op, dict) and "operationId" in op
    ]
    assert len(op_ids) == len(set(op_ids))

    with patch.object(
        global_config_service,
        "get_setting",
        AsyncMock(return_value="secrets_and_credentials,sql_nosql_injection"),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/admin/settings/guardrail-packs")
            settings_resp = await client.get("/admin/settings")

    assert resp.status_code == 200
    data = resp.json()
    assert len(data["packs"]) == 10
    assert data["packs"] == list_guardrail_packs()
    assert data["enabled"] == ["secrets_and_credentials", "sql_nosql_injection"]

    assert settings_resp.status_code == 200
    setting_keys = {item["key"] for item in settings_resp.json()}
    assert "GUARDRAIL_PACKS" in setting_keys


# ---------------------------------------------------------------------------
# Guardrails service & proxy_helpers POST_CALL wiring
# ---------------------------------------------------------------------------


def test_make_output_guardrail_fn_forwards_enabled_packs():
    default_fn = make_output_guardrail_fn()
    assert default_fn(DB_URI_SECRET).action == GuardrailAction.ALLOW

    pack_fn = make_output_guardrail_fn(enabled_packs=["secrets_and_credentials"])
    decision = pack_fn(DB_URI_SECRET)
    assert decision.action == GuardrailAction.BLOCK
    assert decision.is_allowed is False
    assert any(m["pack_id"] == "secrets_and_credentials" for m in decision.matches)

    wrapper_fn = output_guardrail_fn(enabled_packs=["secrets_and_credentials"])
    assert wrapper_fn(DB_URI_SECRET).action == GuardrailAction.BLOCK


def test_evaluate_guardrail_pre_and_post_call_with_packs():
    # SQLi is allowed without pack, blocked with sql_nosql_injection
    assert evaluate_guardrail(GuardrailPhase.PRE_CALL, SQLI_MESSAGES).is_allowed is True
    pre_decision = evaluate_guardrail(
        GuardrailPhase.PRE_CALL,
        SQLI_MESSAGES,
        enabled_packs=["sql_nosql_injection"],
    )
    assert pre_decision.action == GuardrailAction.BLOCK
    assert any(m["pack_id"] == "sql_nosql_injection" for m in pre_decision.matches)

    # DB URI secret is allowed without pack, blocked with secrets_and_credentials
    assert evaluate_guardrail(GuardrailPhase.POST_CALL, DB_URI_SECRET).is_allowed is True
    post_decision = evaluate_guardrail(
        GuardrailPhase.POST_CALL,
        DB_URI_SECRET,
        enabled_packs=["secrets_and_credentials"],
    )
    assert post_decision.action == GuardrailAction.BLOCK
    assert any(m["pack_id"] == "secrets_and_credentials" for m in post_decision.matches)


@pytest.mark.asyncio
async def test_proxy_helpers_output_guardrails_use_enabled_packs():
    settings_map = {
        "GUARDRAIL_OUTPUT_ENABLED": "true",
        "GUARDRAIL_OUTPUT_ACTION": "block",
        "GUARDRAIL_PACKS": "secrets_and_credentials",
    }

    async def get_setting(session, key, default=""):
        return settings_map.get(key, default)

    with patch.object(global_config_service, "get_setting", AsyncMock(side_effect=get_setting)):
        kwargs = await proxy_helpers.output_guardrail_kwargs(_mock_async_session(), model="gpt-4o")
        assert kwargs["output_guardrail"](DB_URI_SECRET).action == GuardrailAction.BLOCK

        resp_body = {"choices": [{"message": {"role": "assistant", "content": DB_URI_SECRET}}]}
        redacted = await proxy_helpers.check_response_guardrail(
            _mock_async_session(), resp_body, model="gpt-4o"
        )
        assert redacted is not None
        assert redacted["__guardrail_redacted__"] is True

    settings_map["GUARDRAIL_PACKS"] = ""
    with patch.object(global_config_service, "get_setting", AsyncMock(side_effect=get_setting)):
        kwargs_off = await proxy_helpers.output_guardrail_kwargs(_mock_async_session(), model="gpt-4o")
        assert kwargs_off["output_guardrail"](DB_URI_SECRET).action == GuardrailAction.ALLOW

        resp_body = {"choices": [{"message": {"role": "assistant", "content": DB_URI_SECRET}}]}
        assert (
            await proxy_helpers.check_response_guardrail(
                _mock_async_session(), resp_body, model="gpt-4o"
            )
            is None
        )


# ---------------------------------------------------------------------------
# Live proxy handler wiring: /direct, /provider, OpenAI-compat, Anthropic
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_direct_proxy_enforces_guardrail_packs():
    from llm_gateway.routers.v2_proxy import direct_proxy

    cs_enabled = _config(ENABLE_GUARDRAILS="true", GUARDRAIL_PACKS="sql_nosql_injection")
    cs_enabled.get_backend = AsyncMock(side_effect=_sentinel)

    with patch("llm_gateway.routers.v2_proxy.apply_rate_limit", AsyncMock()):
        with pytest.raises(HTTPException) as exc:
            await direct_proxy(
                "my-backend",
                "chat/completions",
                _request({"model": "gpt-4o", "messages": SQLI_MESSAGES}),
                config_service=cs_enabled,
                session=_mock_async_session(),
            )
    assert exc.value.status_code == 400
    assert "sql_nosql_injection" in str(exc.value.detail)

    cs_no_packs = _config(ENABLE_GUARDRAILS="true", GUARDRAIL_PACKS="")
    cs_no_packs.get_backend = AsyncMock(side_effect=_sentinel)
    with patch("llm_gateway.routers.v2_proxy.apply_rate_limit", AsyncMock()):
        with pytest.raises(_BeyondGuardrails):
            await direct_proxy(
                "my-backend",
                "chat/completions",
                _request({"model": "gpt-4o", "messages": SQLI_MESSAGES}),
                config_service=cs_no_packs,
                session=_mock_async_session(),
            )


@pytest.mark.asyncio
async def test_provider_proxy_enforces_guardrail_packs():
    from llm_gateway.routers.v2_proxy import dynamic_proxy

    with patch("llm_gateway.routers.v2_proxy.apply_rate_limit", AsyncMock()), \
         patch("llm_gateway.services.fallback_service.resolve_alias", AsyncMock(return_value=(None, "gpt-4o", None))), \
         patch("llm_gateway.proxy_helpers.get_target_backend", AsyncMock(return_value=_backend("openai"))), \
         patch("llm_gateway.routers.v2_proxy.get_target_backend", AsyncMock(return_value=_backend("openai"))), \
         patch("llm_gateway.services.prompt_validation_service.validate_prompt", side_effect=_sentinel):
        with pytest.raises(HTTPException) as exc:
            await dynamic_proxy(
                "openai",
                "chat/completions",
                _request({"model": "gpt-4o", "messages": SQLI_MESSAGES}),
                config_service=_config(ENABLE_GUARDRAILS="true", GUARDRAIL_PACKS="sql_nosql_injection"),
                session=_mock_async_session(),
            )
        assert exc.value.status_code == 400
        assert "sql_nosql_injection" in str(exc.value.detail)

        with pytest.raises(_BeyondGuardrails):
            await dynamic_proxy(
                "openai",
                "chat/completions",
                _request({"model": "gpt-4o", "messages": SQLI_MESSAGES}),
                config_service=_config(ENABLE_GUARDRAILS="true", GUARDRAIL_PACKS=""),
                session=_mock_async_session(),
            )


@pytest.mark.asyncio
async def test_proxy_py_routes_enforce_guardrail_packs():
    from llm_gateway.routers.proxy import _proxy_request_core, anthropic_messages_endpoint

    with patch("llm_gateway.routers.proxy.apply_rate_limit", AsyncMock()), \
         patch("llm_gateway.routers.proxy.get_target_backend", AsyncMock(return_value=_backend("openai"))), \
         patch("llm_gateway.routers.proxy.check_owner_permissions", AsyncMock()), \
         patch("llm_gateway.services.prompt_validation_service.validate_prompt", side_effect=_sentinel):
        with pytest.raises(HTTPException) as exc:
            await _proxy_request_core(
                "chat/completions",
                _request({"model": "gpt-4o", "messages": SQLI_MESSAGES}),
                _config(ENABLE_GUARDRAILS="true", GUARDRAIL_PACKS="sql_nosql_injection"),
                _mock_async_session(),
            )
        assert exc.value.status_code == 400
        assert "sql_nosql_injection" in str(exc.value.detail)

    with patch("llm_gateway.routers.proxy.apply_rate_limit", AsyncMock()), \
         patch("llm_gateway.routers.proxy.get_target_backend", AsyncMock(return_value=_backend("anthropic"))), \
         patch("llm_gateway.routers.proxy.check_owner_permissions", AsyncMock()), \
         patch("llm_gateway.services.prompt_validation_service.validate_prompt", side_effect=_sentinel):
        with pytest.raises(HTTPException) as exc:
            await anthropic_messages_endpoint(
                _request({"model": "claude-3-5-sonnet", "messages": SQLI_MESSAGES, "max_tokens": 8}),
                config_service=_config(ENABLE_GUARDRAILS="true", GUARDRAIL_PACKS="sql_nosql_injection"),
                session=_mock_async_session(),
            )
        assert exc.value.status_code == 400
        assert "sql_nosql_injection" in str(exc.value.detail)
