"""Provider catalog: one ``ProviderSpec`` per upstream API the gateway knows.

A model server row may carry a ``provider_id`` naming one of these specs. The
spec supplies the base URL template, the auth style, default headers, request
quirks and pricing/model hints, so an admin picks "Mistral" instead of typing
URLs and header names. Rows without a ``provider_id`` behave exactly as before.

Base URLs were checked against each provider's own docs on 2026-12-12. Entries
whose URL could only be confirmed by probing (not read in the docs) carry
``verified=False``. Retired providers are deliberately absent: GitHub Models
(retired 2026-07-30), Lambda Inference, Lepton, OctoAI, Anyscale Endpoints.
"""

from __future__ import annotations

import re
import string
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# Every auth style the gateway can apply. ``sigv4``, ``gcp-*`` and
# ``azure-entra`` are applied by the native adapters (providers/adapters),
# the rest as plain headers / query parameters (providers/auth.py).
AUTH_STYLES = frozenset({
    "none", "bearer", "x-api-key", "api-key", "query",
    "sigv4", "gcp-sa", "gcp-metadata", "azure-entra",
})

# Styles applied by an adapter transport rather than a header.
ADAPTER_AUTH_STYLES = frozenset({"sigv4", "gcp-sa", "gcp-metadata", "azure-entra"})

PROTOCOLS = frozenset({"openai", "anthropic", "azure-openai", "bedrock", "vertex"})

GROUPS = ("Cloud APIs", "Hyperscalers", "Inference platforms", "Aggregators and gateways", "Regional")


@dataclass(frozen=True)
class ProviderField:
    """A value the admin fills in. ``target`` says where it is stored:
    ``url`` (template variable), ``config`` (provider_config), ``secret``
    (provider_secrets, encrypted) or ``api_key`` (the api_key column)."""

    name: str
    label: str
    target: str = "config"
    kind: str = "text"          # text | password | textarea | select | json-map
    required: bool = False
    default: str = ""
    placeholder: str = ""
    help: str = ""
    options: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderSpec:
    # Identity and display
    id: str
    label: str
    group: str
    docs_url: str = ""
    # Connection
    protocol: str = "openai"
    backend_type: str = "custom"
    base_url: str = ""
    fields: Tuple[ProviderField, ...] = ()
    models_path: Optional[str] = "/models"   # relative to the API root; None = no listing
    # The gateway forwards paths like ``v1/chat/completions``. When the base URL
    # already is the API root (true for every preset) the leading ``v1/`` is dropped.
    strip_v1: bool = True
    # Auth
    auth_style: str = "bearer"
    auth_param: str = "key"                  # query-string name for auth_style=query
    auth_styles: Tuple[str, ...] = ()        # alternatives the admin may pick
    default_headers: Dict[str, str] = field(default_factory=dict)
    # Request quirks (applied in proxy_helpers.normalize_backend_payload)
    rename_params: Dict[str, str] = field(default_factory=dict)
    drop_params: Tuple[str, ...] = ()
    # Hints
    model_hints: Tuple[str, ...] = ()
    pricing_hints: Dict[str, Dict[str, Optional[float]]] = field(default_factory=dict)
    pricing_key: Optional[str] = None        # PROVIDER_PRICING_CATALOG key to fall back to
    verified: bool = True
    notes: str = ""

    def url_variables(self) -> List[str]:
        return [n for _, n, _, _ in string.Formatter().parse(self.base_url) if n]

    def render_base_url(self, values: Optional[Dict[str, Any]] = None) -> str:
        """Fill ``{var}`` placeholders from ``values`` (falling back to field defaults)."""
        values = dict(values or {})
        defaults = {f.name: f.default for f in self.fields}
        out = self.base_url
        for name in self.url_variables():
            val = str(values.get(name) or defaults.get(name) or "").strip()
            if not val:
                raise ValueError(f"provider '{self.id}' needs '{name}' to build its base URL")
            if not re.fullmatch(r"[A-Za-z0-9._:-]+", val):
                raise ValueError(f"'{name}' contains characters not allowed in a host or path segment")
            out = out.replace("{" + name + "}", val)
        return out.rstrip("/")

    def all_auth_styles(self) -> Tuple[str, ...]:
        return (self.auth_style,) + tuple(s for s in self.auth_styles if s != self.auth_style)

    def to_public(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "group": self.group,
            "docs_url": self.docs_url,
            "protocol": self.protocol,
            "backend_type": self.backend_type,
            "base_url": self.base_url,
            "url_variables": self.url_variables(),
            "fields": [
                {
                    "name": f.name, "label": f.label, "target": f.target, "kind": f.kind,
                    "required": f.required, "default": f.default, "placeholder": f.placeholder,
                    "help": f.help, "options": list(f.options),
                }
                for f in self.fields
            ],
            "models_path": self.models_path,
            "auth_style": self.auth_style,
            "auth_styles": list(self.all_auth_styles()),
            "model_hints": list(self.model_hints),
            "verified": self.verified,
            "notes": self.notes,
        }


def _oa(id: str, label: str, base_url: str, docs: str, group: str = "Inference platforms", **kw) -> ProviderSpec:
    """An OpenAI-compatible preset (Bearer key unless overridden)."""
    return ProviderSpec(id=id, label=label, group=group, base_url=base_url, docs_url=docs,
                        backend_type=kw.pop("backend_type", "custom"), **kw)


_REGION = ProviderField("region", "Region", target="config", required=True, default="us-east-1",
                        placeholder="us-east-1")

PROVIDERS: Tuple[ProviderSpec, ...] = (
    # ---- Existing first-party cloud APIs -------------------------------------
    _oa("openai", "OpenAI", "https://api.openai.com/v1", "https://platform.openai.com/docs/api-reference",
        group="Cloud APIs", backend_type="openai", pricing_key="openai",
        model_hints=("gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-4o-mini")),
    ProviderSpec(
        id="anthropic", label="Anthropic", group="Cloud APIs", protocol="anthropic",
        backend_type="anthropic", base_url="https://api.anthropic.com",
        docs_url="https://docs.anthropic.com/en/api", strip_v1=False, models_path="/v1/models",
        auth_style="x-api-key", default_headers={"anthropic-version": "2023-06-01"},
        pricing_key="anthropic"),
    _oa("gemini", "Google Gemini (AI Studio)", "https://generativelanguage.googleapis.com/v1beta/openai",
        "https://ai.google.dev/gemini-api/docs/openai", group="Cloud APIs", backend_type="google",
        pricing_key="gemini", model_hints=("gemini-2.5-flash", "gemini-2.5-pro")),
    _oa("groq", "Groq", "https://api.groq.com/openai/v1", "https://console.groq.com/docs/openai",
        group="Cloud APIs", backend_type="groq", pricing_key="groq"),
    _oa("mistral", "Mistral AI", "https://api.mistral.ai/v1", "https://docs.mistral.ai/api/",
        group="Cloud APIs", pricing_key="mistral"),
    _oa("deepseek", "DeepSeek", "https://api.deepseek.com", "https://api-docs.deepseek.com/",
        group="Cloud APIs", pricing_key="deepseek",
        # DeepSeek rejects some OpenAI-only fields.
        drop_params=("parallel_tool_calls", "service_tier")),
    _oa("xai", "xAI (Grok)", "https://api.x.ai/v1", "https://docs.x.ai/", group="Cloud APIs"),
    _oa("cohere", "Cohere (compatibility API)", "https://api.cohere.ai/compatibility/v1",
        "https://docs.cohere.com/docs/compatibility-api", group="Cloud APIs", models_path=None,
        # Cohere's compatibility layer rejects these OpenAI fields.
        drop_params=("logit_bias", "top_logprobs", "n", "service_tier", "store", "parallel_tool_calls"),
        rename_params={"max_completion_tokens": "max_tokens"}),
    _oa("perplexity", "Perplexity (Sonar)", "https://api.perplexity.ai", "https://docs.perplexity.ai/",
        group="Cloud APIs", models_path=None,
        notes="Perplexity is moving Sonar Chat Completions to its Agent API; sync and streaming still work."),
    _oa("moonshot", "Moonshot (Kimi)", "https://api.moonshot.ai/v1", "https://platform.kimi.ai/docs",
        group="Cloud APIs"),
    _oa("zai", "Z.ai (GLM)", "https://api.z.ai/api/paas/v4", "https://docs.z.ai/", group="Cloud APIs",
        verified=False, notes="/models listing not confirmed."),
    _oa("minimax", "MiniMax", "https://api.minimax.io/v1", "https://platform.minimax.io/docs",
        group="Cloud APIs"),
    _oa("upstage", "Upstage (Solar)", "https://api.upstage.ai/v1", "https://console.upstage.ai/docs",
        group="Cloud APIs"),

    # ---- Hyperscalers --------------------------------------------------------
    ProviderSpec(
        id="azure-openai", label="Azure OpenAI", group="Hyperscalers", protocol="azure-openai",
        backend_type="azure-openai", base_url="https://{resource}.openai.azure.com",
        docs_url="https://learn.microsoft.com/azure/ai-foundry/openai/reference",
        auth_style="api-key", auth_styles=("azure-entra",), pricing_key="openai",
        fields=(
            ProviderField("resource", "Resource name", target="url", required=True, placeholder="my-resource"),
            ProviderField("api_mode", "API mode", kind="select", default="v1", options=("v1", "deployment"),
                          help="v1: /openai/v1 routes, model = deployment name. deployment: classic "
                               "/openai/deployments/{name} routes with an api-version."),
            ProviderField("api_version", "API version", default="2024-10-21",
                          help="Only used in deployment mode."),
            ProviderField("deployments", "Deployment map", kind="json-map",
                          help="Model name -> deployment name. Unmapped models use their own name."),
            ProviderField("tenant_id", "Entra tenant ID", help="Entra ID (client credentials) only."),
            ProviderField("client_id", "Entra client ID", help="Entra ID (client credentials) only."),
            ProviderField("client_secret", "Entra client secret", target="secret", kind="password"),
        )),
    _oa("azure-ai-foundry", "Azure AI Foundry", "https://{resource}.services.ai.azure.com/openai/v1",
        "https://learn.microsoft.com/azure/ai-foundry/", group="Hyperscalers", auth_style="api-key",
        fields=(ProviderField("resource", "Resource name", target="url", required=True),)),
    ProviderSpec(
        id="bedrock", label="Amazon Bedrock", group="Hyperscalers", protocol="bedrock",
        backend_type="bedrock", base_url="https://bedrock-runtime.{region}.amazonaws.com",
        docs_url="https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html",
        auth_style="sigv4", auth_styles=("bearer",), strip_v1=False,
        fields=(
            ProviderField("region", "Region", target="url", required=True, default="us-east-1"),
            ProviderField("aws_access_key_id", "Access key ID", help="SigV4 only."),
            ProviderField("aws_secret_access_key", "Secret access key", target="secret", kind="password"),
            ProviderField("aws_session_token", "Session token", target="secret", kind="password",
                          help="Only for temporary credentials."),
        ),
        model_hints=("anthropic.claude-3-5-haiku-20241022-v1:0", "amazon.nova-pro-v1:0",
                     "amazon.titan-embed-text-v2:0", "cohere.embed-english-v3"),
        pricing_hints={
            "amazon.nova-micro-v1:0": {"input_cost_per_1m": 0.035, "output_cost_per_1m": 0.14},
            "amazon.nova-lite-v1:0": {"input_cost_per_1m": 0.06, "output_cost_per_1m": 0.24},
            "amazon.nova-pro-v1:0": {"input_cost_per_1m": 0.80, "output_cost_per_1m": 3.20},
            "amazon.titan-embed-text-v2:0": {"input_cost_per_1m": 0.02, "output_cost_per_1m": 0.0},
        }),
    _oa("bedrock-mantle", "Amazon Bedrock (OpenAI-compatible)", "https://bedrock-mantle.{region}.api.aws/v1",
        "https://docs.aws.amazon.com/bedrock/", group="Hyperscalers",
        fields=(ProviderField("region", "Region", target="url", required=True, default="us-east-1"),),
        notes="Uses a Bedrock API key as Bearer."),
    ProviderSpec(
        id="vertex", label="Google Vertex AI", group="Hyperscalers", protocol="vertex",
        backend_type="vertex", base_url="https://aiplatform.googleapis.com",
        docs_url="https://cloud.google.com/vertex-ai/generative-ai/docs/start/openai",
        auth_style="gcp-sa", auth_styles=("gcp-metadata",), models_path=None, pricing_key="gemini",
        fields=(
            ProviderField("project", "Project ID", required=True),
            ProviderField("location", "Location", default="global", placeholder="global or us-central1"),
            ProviderField("service_account_json", "Service account JSON", target="secret", kind="textarea",
                          help="Paste the key file. Leave empty with the metadata-server auth style."),
        ),
        model_hints=("google/gemini-2.5-flash", "google/gemini-2.5-pro")),
    _oa("databricks", "Databricks Model Serving", "https://{workspace}/serving-endpoints",
        "https://docs.databricks.com/machine-learning/model-serving/", group="Hyperscalers",
        models_path=None,
        fields=(ProviderField("workspace", "Workspace host", target="url", required=True,
                              placeholder="dbc-1234.cloud.databricks.com"),)),
    _oa("cloudflare", "Cloudflare Workers AI", "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
        "https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/",
        group="Hyperscalers", models_path=None,
        fields=(ProviderField("account_id", "Account ID", target="url", required=True),)),
    _oa("scaleway", "Scaleway Generative APIs", "https://api.scaleway.ai/v1",
        "https://www.scaleway.com/en/docs/generative-apis/", group="Hyperscalers"),
    _oa("nvidia", "NVIDIA API catalog", "https://integrate.api.nvidia.com/v1",
        "https://docs.api.nvidia.com/", group="Hyperscalers"),

    # ---- Inference platforms --------------------------------------------------
    _oa("together", "Together AI", "https://api.together.ai/v1", "https://docs.together.ai/"),
    _oa("fireworks", "Fireworks AI", "https://api.fireworks.ai/inference/v1", "https://docs.fireworks.ai/"),
    _oa("cerebras", "Cerebras", "https://api.cerebras.ai/v1", "https://inference-docs.cerebras.ai/",
        # Cerebras rejects these OpenAI fields.
        drop_params=("frequency_penalty", "presence_penalty", "logit_bias", "service_tier")),
    _oa("deepinfra", "DeepInfra", "https://api.deepinfra.com/v1/openai", "https://docs.deepinfra.com/"),
    _oa("nebius", "Nebius Token Factory", "https://api.tokenfactory.nebius.com/v1",
        "https://docs.tokenfactory.nebius.com/"),
    _oa("sambanova", "SambaNova Cloud", "https://api.sambanova.ai/v1", "https://docs.sambanova.ai/"),
    _oa("hyperbolic", "Hyperbolic", "https://api.hyperbolic.ai/inference/v1", "https://docs.hyperbolic.ai/",
        verified=False, notes="Host moved from api.hyperbolic.xyz in 2026; /models not confirmed."),
    _oa("novita", "Novita AI", "https://api.novita.ai/openai/v1", "https://novita.ai/docs"),
    _oa("baseten", "Baseten Model APIs", "https://inference.baseten.co/v1", "https://docs.baseten.co/"),
    _oa("friendli", "FriendliAI Serverless", "https://api.friendli.ai/serverless/v1", "https://friendli.ai/docs"),
    _oa("siliconflow", "SiliconFlow", "https://api.siliconflow.com/v1", "https://docs.siliconflow.com/"),
    _oa("hf-router", "Hugging Face Inference Providers", "https://router.huggingface.co/v1",
        "https://huggingface.co/docs/inference-providers"),
    _oa("ollama-cloud", "Ollama Cloud", "https://ollama.com/v1", "https://docs.ollama.com/cloud"),

    # ---- Aggregators and gateways --------------------------------------------
    _oa("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "https://openrouter.ai/docs",
        group="Aggregators and gateways"),
    _oa("vercel", "Vercel AI Gateway", "https://ai-gateway.vercel.sh/v1",
        "https://vercel.com/docs/ai-gateway", group="Aggregators and gateways"),

    # ---- Regional --------------------------------------------------------------
    _oa("dashscope-intl", "Alibaba Model Studio (DashScope intl)",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "https://www.alibabacloud.com/help/en/model-studio/", group="Regional"),
)

_BY_ID: Dict[str, ProviderSpec] = {p.id: p for p in PROVIDERS}


def get_spec(provider_id: Optional[str]) -> Optional[ProviderSpec]:
    if not provider_id:
        return None
    return _BY_ID.get(str(provider_id).strip().lower())


def list_specs() -> List[ProviderSpec]:
    return list(PROVIDERS)


def public_catalog() -> List[Dict[str, Any]]:
    """The catalog as JSON for GET /admin/backends/providers (no secrets anywhere)."""
    return [p.to_public() for p in PROVIDERS]
