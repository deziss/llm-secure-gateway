"""Provider catalog (2.7.0): catalog lint, auth styles, path rewrite, quirks, pricing, registry view."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from llm_gateway.providers import catalog as cat
from llm_gateway.providers.auth import CREDENTIAL_HEADERS, QUERY_AUTH_HEADER, apply_auth, auth_style_for
from llm_gateway.providers.runtime import apply_param_quirks, needs_adapter, rewrite_path


# ---------------------------------------------------------------- catalog lint
def test_ids_unique_and_slug_shaped():
    ids = [p.id for p in cat.PROVIDERS]
    assert len(ids) == len(set(ids))
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9-]*", i) for i in ids)
    assert len(ids) >= 35


def test_every_spec_is_well_formed():
    from llm_gateway.models import BackendType

    for p in cat.PROVIDERS:
        assert p.auth_style in cat.AUTH_STYLES, p.id
        assert all(s in cat.AUTH_STYLES for s in p.all_auth_styles()), p.id
        assert p.protocol in cat.PROTOCOLS, p.id
        assert p.group in cat.GROUPS, p.id
        BackendType(p.backend_type)  # must be a real backend type
        assert p.base_url.startswith("https://"), p.id
        assert p.docs_url.startswith("https://"), p.id
        field_names = [f.name for f in p.fields]
        assert len(field_names) == len(set(field_names)), p.id
        for f in p.fields:
            assert f.target in ("url", "config", "secret", "api_key"), (p.id, f.name)
        # every URL variable is declared as a url field
        url_fields = {f.name for f in p.fields if f.target == "url"}
        assert set(p.url_variables()) <= url_fields, p.id


def test_templates_render():
    for p in cat.PROVIDERS:
        values = {v: "example-1" for v in p.url_variables()}
        url = p.render_base_url(values)
        assert "{" not in url and url.startswith("https://"), p.id
        assert not url.endswith("/")


def test_template_rejects_injection_and_missing_values():
    spec = cat.get_spec("azure-openai")
    with pytest.raises(ValueError):
        spec.render_base_url({"resource": "evil.com/x?"})
    with pytest.raises(ValueError):
        spec.render_base_url({})
    assert spec.render_base_url({"resource": "acme"}) == "https://acme.openai.azure.com"


def test_retired_providers_absent_and_public_view_has_no_secrets():
    assert cat.get_spec("github-models") is None
    pub = cat.public_catalog()
    assert {p["id"] for p in pub} == {p.id for p in cat.PROVIDERS}
    assert "secret" not in str([p.get("default_headers") for p in pub])


# ---------------------------------------------------------------- auth styles
def _b(**kw):
    base = dict(name="b", api_key=None, base_url="https://x", backend_type="custom",
                provider_id=None, provider_config={}, provider_secrets=None, models=[])
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.parametrize("pid,style,expect", [
    ("mistral", None, {"Authorization": "Bearer k-1"}),
    ("anthropic", None, {"x-api-key": "k-1", "anthropic-version": "2023-06-01"}),
    ("azure-ai-foundry", None, {"api-key": "k-1"}),
    ("azure-openai", "api-key", {"api-key": "k-1"}),
    ("azure-openai", "azure-entra", {}),
    ("bedrock", None, {}),
    ("bedrock", "bearer", {"Authorization": "Bearer k-1"}),
    ("vertex", None, {}),
    ("vertex", "gcp-metadata", {}),
    (None, None, {"Authorization": "Bearer k-1"}),
])
def test_header_per_auth_style(pid, style, expect):
    cfg = {"auth_style": style} if style else {}
    out = apply_auth({}, _b(provider_id=pid, provider_config=cfg), "k-1")
    assert out == expect


def test_query_style_uses_internal_header():
    spec = cat.ProviderSpec(id="qtest", label="Q", group="Cloud APIs", base_url="https://q",
                            auth_style="query", auth_param="key")
    with patch.dict(cat._BY_ID, {"qtest": spec}):
        b = _b(provider_id="qtest")
        assert apply_auth({}, b, "k-1") == {QUERY_AUTH_HEADER: "key=k-1"}
        assert needs_adapter(b)


def test_auth_style_not_offered_by_spec_falls_back():
    assert auth_style_for(_b(provider_id="mistral", provider_config={"auth_style": "sigv4"})) == "bearer"


@pytest.mark.asyncio
async def test_with_backend_auth_strips_every_credential_carrier():
    from llm_gateway import proxy_helpers as ph

    owner_service = MagicMock(get_decrypted_key=AsyncMock(return_value=None))
    inbound = {h: "client-secret" for h in CREDENTIAL_HEADERS}
    inbound[QUERY_AUTH_HEADER] = "key=client"
    inbound["x-trace"] = "1"
    with patch("llm_gateway.services.get_owner_service", return_value=owner_service):
        out = await ph.with_backend_auth(inbound, _b(provider_id="anthropic", api_key="sk-ant"),
                                         session=None, owner_id="o", provider_id="b")
    assert out == {"x-trace": "1", "x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}
    assert "client-secret" not in out.values()


@pytest.mark.asyncio
async def test_with_backend_auth_owner_key_wins_in_provider_style():
    from llm_gateway import proxy_helpers as ph

    owner_service = MagicMock(get_decrypted_key=AsyncMock(return_value="owner-key"))
    with patch("llm_gateway.services.get_owner_service", return_value=owner_service):
        out = await ph.with_backend_auth({}, _b(provider_id="azure-ai-foundry", api_key="stored"),
                                         session=None, owner_id="o", provider_id="b")
    assert out == {"api-key": "owner-key"}


# ---------------------------------------------------------------- path + quirks
def test_rewrite_path_only_for_openai_presets():
    assert rewrite_path(_b(provider_id="perplexity"), "v1/chat/completions") == "chat/completions"
    assert rewrite_path(_b(provider_id="gemini"), "/v1/models") == "models"
    assert rewrite_path(_b(provider_id="anthropic"), "/v1/messages") == "/v1/messages"
    assert rewrite_path(_b(provider_id="bedrock"), "v1/chat/completions") == "v1/chat/completions"
    assert rewrite_path(_b(), "v1/chat/completions") == "v1/chat/completions"


def test_param_quirks_in_normalize_backend_payload():
    from llm_gateway.proxy_helpers import normalize_backend_payload

    body = {"model": "command-a", "max_completion_tokens": 9, "logit_bias": {"1": 2}, "n": 1,
            "messages": [{"role": "user", "content": "x"}]}
    out = normalize_backend_payload(body, "custom", provider_id="cohere")
    assert out["max_tokens"] == 9 and "max_completion_tokens" not in out
    assert "logit_bias" not in out and "n" not in out
    # untouched without a provider
    assert normalize_backend_payload(body, "custom") == {**body}
    assert apply_param_quirks({"a": 1}, "nope") == {"a": 1}


# ---------------------------------------------------------------- pricing + registry
def test_pricing_lookup_by_provider_id():
    from llm_gateway.services.pricing_catalog import lookup_catalog_rate

    nova = lookup_catalog_rate("amazon.nova-pro-v1:0", "bedrock")
    assert nova["input_cost_per_1m"] == 0.80
    # azure-openai maps to the OpenAI table
    assert lookup_catalog_rate("gpt-4o", "azure-openai")["input_cost_per_1m"] == 2.50


def test_registry_is_a_view_over_catalog():
    import llm_gateway.provider_registry as reg

    reg._register_defaults()
    assert reg.get_provider("bedrock").name == "Amazon Bedrock"
    assert reg.get_provider("openai").name == "OpenAI"
    assert reg.catalog_spec("vertex").auth_style == "gcp-sa"
    assert reg.get_model("bedrock", "amazon.nova-pro-v1:0").pricing["input"] == pytest.approx(0.0008)
    assert len(reg.catalog_specs()) == len(cat.PROVIDERS)


def test_backend_type_aliases():
    from llm_gateway.models import BackendType

    assert BackendType("azure") is BackendType.AZURE_OPENAI
    assert BackendType("aws_bedrock") is BackendType.BEDROCK
    assert BackendType("vertex-ai") is BackendType.VERTEX
