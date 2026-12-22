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

GROUPS = (
    "Cloud APIs",
    "Hyperscalers",
    "Inference platforms",
    "Aggregators and gateways",
    "Regional",
    "Self-hosted & local",
    "Enterprise & private",
)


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
    deprecated: bool = False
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
            "deprecated": self.deprecated,
            "notes": self.notes,
        }


def _oa(id: str, label: str, base_url: str, docs: str, group: str = "Inference platforms", **kw) -> ProviderSpec:
    """An OpenAI-compatible preset (Bearer key unless overridden)."""
    return ProviderSpec(id=id, label=label, group=group, base_url=base_url, docs_url=docs,
                        backend_type=kw.pop("backend_type", "custom"), **kw)


_REGION = ProviderField("region", "Region", target="config", required=True, default="us-east-1",
                        placeholder="us-east-1")
_HOST = ProviderField("host", "Server host", target="url", required=True,
                      placeholder="llm.internal:8000", help="Host and optional port without scheme.")


def _self_hosted(
    id: str,
    label: str,
    docs: str,
    *,
    backend_type: str = "custom",
    default_host: str = "localhost:8000",
    path_suffix: str = "/v1",
    group: str = "Self-hosted & local",
    auth_style: str = "none",
    auth_styles: Tuple[str, ...] = ("bearer",),
    verified: bool = True,
    notes: str = "",
) -> ProviderSpec:
    return ProviderSpec(
        id=id,
        label=label,
        group=group,
        docs_url=docs,
        backend_type=backend_type,
        base_url=f"https://{{host}}{path_suffix}",
        fields=(ProviderField(
            "host", "Server host", target="url", required=True,
            default=default_host, placeholder=default_host,
            help="TLS hostname (and optional port) without scheme.",
        ),),
        auth_style=auth_style,
        auth_styles=auth_styles,
        verified=verified,
        notes=notes,
    )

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
        models_path=None,
        notes="Official docs.z.ai confirms /api/paas/v4 OpenAI-compatible endpoint; no /models listing documented."),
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
        notes="Host moved from api.hyperbolic.xyz in 2026."),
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

    # ---- Additional Cloud APIs -----------------------------------------------
    _oa("ai21", "AI21 Labs", "https://api.ai21.com/studio/v1", "https://docs.ai21.com/",
        group="Cloud APIs"),
    _oa("aleph-alpha", "Aleph Alpha", "https://api.aleph-alpha.com",
        "https://docs.aleph-alpha.com/", group="Cloud APIs", verified=False,
        notes="PhariaInference uses deployment-specific OpenAI-compatible base URLs ending in /v1; api.aleph-alpha.com is legacy."),
    _oa("arcee", "Arcee AI", "https://models.arcee.ai/v1", "https://docs.arcee.ai/",
        group="Cloud APIs",
        notes="Conductor OpenAI-compatible URL; main platform API is https://api.arcee.ai/api/v1."),
    _oa("inflection", "Inflection AI", "https://api.inflection.ai/external/api/inference/openai/v1",
        "https://developers.inflection.ai/", group="Cloud APIs", verified=False,
        notes="OpenAI-compatible path not confirmed in official Inflection docs; enterprise endpoints vary."),
    _oa("liquid", "Liquid AI", "https://api.liquid.ai/openai/v1", "https://docs.liquid.ai/",
        group="Cloud APIs",
        notes="Updated from legacy labs.liquid.ai/api/v1 to api.liquid.ai/openai/v1."),
    _oa("writer", "Writer", "https://api.writer.com/v1", "https://dev.writer.com/",
        group="Cloud APIs", verified=False,
        notes="Official docs confirm GET /v1/models, but native chat endpoint is POST /v1/chat (not /v1/chat/completions)."),

    # ---- Additional Hyperscalers ---------------------------------------------
    ProviderSpec(
        id="azure-anthropic", label="Azure AI Foundry (Anthropic)", group="Hyperscalers",
        protocol="anthropic", backend_type="anthropic",
        base_url="https://{resource}.services.ai.azure.com/anthropic",
        docs_url="https://learn.microsoft.com/azure/ai-foundry/",
        strip_v1=False, models_path="/v1/models", auth_style="api-key",
        auth_styles=("bearer",), default_headers={"anthropic-version": "2023-06-01"},
        fields=(ProviderField("resource", "Resource name", target="url", required=True),),
    ),
    _oa("oci-genai", "Oracle Cloud Generative AI",
        "https://inference.generativeai.{region}.oci.oraclecloud.com/openai/v1",
        "https://docs.oracle.com/en-us/iaas/Content/generative-ai/home.htm",
        group="Hyperscalers", models_path=None,
        fields=(ProviderField("region", "Region", target="url", required=True, default="us-chicago-1"),),
        notes="Updated from /20231130/actions/v1 to OpenAI-compatible /openai/v1."),
    _oa("ibm-watsonx", "IBM watsonx.ai", "https://{region}.ml.cloud.ibm.com/ml/gateway/v1",
        "https://cloud.ibm.com/docs", group="Hyperscalers", models_path=None,
        fields=(ProviderField("region", "Region", target="url", required=True, default="us-south"),),
        notes="Updated to Model Gateway OpenAI-compatible path /ml/gateway/v1."),
    _oa("ovhcloud", "OVHcloud AI Endpoints", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
        "https://help.ovhcloud.com/csm/en-public-cloud-ai-endpoints-getting-started",
        group="Hyperscalers"),
    _oa("ionos", "IONOS AI Model Hub", "https://openai.inference.de-txl.ionos.com/v1",
        "https://docs.ionos.com/cloud/ai/ai-model-hub", group="Hyperscalers"),
    _oa("exoscale", "Exoscale AI", "https://inference.{zone}.exoscale-cloud.com/v1",
        "https://community.exoscale.com/", group="Hyperscalers",
        fields=(ProviderField("zone", "Zone", target="url", required=True, default="ch-gva-2"),),
        notes="Updated from api-{zone}.exoscale.com/ai/v1 to inference.{zone}.exoscale-cloud.com/v1."),
    _oa("gcore", "Gcore Inference at the Edge", "https://{region}.gcore.com/inference/v1",
        "https://gcore.com/docs/cloud/inference-at-the-edge", group="Hyperscalers",
        fields=(ProviderField("region", "Region", target="url", required=True, default="eu-central"),),
        verified=False,
        notes="Everywhere Inference uses per-deployment URLs (model-<name>-<hash>.ai.gcore.dev), not {region}.gcore.com/inference/v1."),
    _oa("vultr-inference", "Vultr Serverless Inference", "https://api.vultrinference.com/v1",
        "https://www.vultr.com/docs/serverless-inference/", group="Hyperscalers"),
    _oa("digitalocean-genai", "DigitalOcean Gradient AI", "https://inference.do-ai.run/v1",
        "https://docs.digitalocean.com/products/gradient-ai-platform/",
        group="Hyperscalers"),
    _oa("snowflake-cortex", "Snowflake Cortex REST API",
        "https://{account}.snowflakecomputing.com/api/v2/cortex/v1",
        "https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-llm-rest-api",
        group="Hyperscalers", models_path=None,
        fields=(ProviderField("account", "Account identifier", target="url", required=True),)),

    # ---- Additional Inference platforms --------------------------------------
    _oa("chutes", "Chutes", "https://llm.chutes.ai/v1", "https://chutes.ai/docs"),
    _oa("clarifai", "Clarifai", "https://api.clarifai.com/v2/ext/openai/v1",
        "https://docs.clarifai.com/", verified=False,
        notes="Confirmed via LiteLLM/Vercel AI SDK; official docs.clarifai.com page not retrieved."),
    _oa("coreweave", "CoreWeave Inference", "https://api.inference.wandb.ai/v1",
        "https://docs.coreweave.com/",
        notes="CoreWeave Serverless Inference via W&B Inference (Forge); updated from {endpoint}.coreweave.cloud/v1."),
    _oa("crusoe", "Crusoe Cloud Inference", "https://api.inference.crusoecloud.com/v1",
        "https://docs.crusoecloud.com/"),
    _oa("deepbricks", "DeepBricks", "https://api.deepbricks.ai/v1",
        "https://deepbricks.ai/docs", verified=False,
        notes="Not directly confirmed from official deepbricks.ai/docs."),
    _oa("featherless", "Featherless AI", "https://api.featherless.ai/v1",
        "https://featherless.ai/docs"),
    _oa("gmicloud", "GMI Cloud", "https://api.gmi-serving.com/v1",
        "https://docs.gmicloud.ai/"),
    _oa("inferencenet", "Inference.net", "https://api.inference.net/v1",
        "https://docs.inference.net/"),
    _oa("io-net", "io.net Intelligence", "https://api.intelligence.io.solutions/api/v1",
        "https://docs.io.net/"),
    _oa("kluster", "Kluster AI", "https://api.kluster.ai/v1",
        "https://docs.kluster.ai/", verified=False, deprecated=True,
        notes="Deprecated/shut down: kluster.ai joined MITO and discontinued its developer LLM inference API."),
    _oa("modal", "Modal OpenAI-Compatible Endpoint", "https://{workspace}.modal.run/v1",
        "https://modal.com/docs",
        fields=(ProviderField("workspace", "Workspace app subdomain", target="url", required=True),)),
    _oa("monsterapi", "MonsterAPI", "https://llm.monsterapi.ai/v1",
        "https://developer.monsterapi.ai/", verified=False,
        notes="Confirmed via LlamaIndex/GitHub; official developer.monsterapi.ai page not retrieved."),
    _oa("nscale", "Nscale Serverless Inference", "https://inference.api.nscale.com/v1",
        "https://docs.nscale.com/"),
    _oa("parasail", "Parasail", "https://api.parasail.io/v1",
        "https://docs.parasail.io/"),
    _oa("predibase", "Predibase", "https://serving.app.predibase.com/{tenant}/deployments/v2/llms/v1",
        "https://docs.predibase.com/",
        fields=(ProviderField("tenant", "Tenant ID", target="url", required=True),),
        verified=False,
        notes="Official docs specify per-deployment URL: .../deployments/v2/llms/{deployment_name}/v1."),
    _oa("replicate", "Replicate", "https://api.replicate.com/v1",
        "https://replicate.com/docs", verified=False,
        notes="Native Replicate API uses /predictions; OpenAI-compatible proxies may wrap this URL."),
    _oa("runpod", "RunPod Serverless vLLM", "https://api.runpod.ai/v2/{endpoint_id}/openai/v1",
        "https://docs.runpod.io/serverless/vllm/openai-compatibility",
        fields=(ProviderField("endpoint_id", "Endpoint ID", target="url", required=True),)),
    _oa("targon", "Targon", "https://api.targon.com/v1",
        "https://docs.targon.com/", verified=False,
        notes="Official docs.targon.com focuses on v3 workload APIs; api.targon.com/v1 not confirmed as active OpenAI-compatible endpoint."),

    # ---- Additional Aggregators and gateways ---------------------------------
    _oa("aimlapi", "AI/ML API", "https://api.aimlapi.com/v1", "https://docs.aimlapi.com/",
        group="Aggregators and gateways"),
    _oa("abacus", "Abacus.AI RouteLLM", "https://routellm.abacus.ai/v1",
        "https://abacus.ai/help", group="Aggregators and gateways"),
    _oa("glhf", "glhf.chat", "https://glhf.chat/api/openai/v1", "https://glhf.chat/api",
        group="Aggregators and gateways", verified=False, deprecated=True,
        notes="Deprecated: rebranded to Synthetic (api.synthetic.new); legacy glhf.chat URL kept for transition only."),
    _oa("helicone", "Helicone AI Gateway", "https://ai-gateway.helicone.ai/v1",
        "https://docs.helicone.ai/", group="Aggregators and gateways"),
    _oa("martian", "Martian", "https://api.withmartian.com/v1",
        "https://docs.withmartian.com/", group="Aggregators and gateways",
        notes="Updated from withmartian.com/api/openai/v1 to api.withmartian.com/v1."),
    _oa("openpipe", "OpenPipe", "https://app.openpipe.ai/api/v1",
        "https://docs.openpipe.ai/", group="Aggregators and gateways", verified=False, deprecated=True,
        notes="Deprecated: acquired by CoreWeave; legacy app.openpipe.ai shut down (2026-07-30). Use coreweave preset (W&B Inference)."),
    _oa("poe", "Poe API", "https://api.poe.com/v1", "https://creator.poe.com/docs",
        group="Aggregators and gateways"),
    _oa("portkey-gateway", "Portkey AI Gateway", "https://api.portkey.ai/v1",
        "https://portkey.ai/docs", group="Aggregators and gateways",
        notes="Also requires x-portkey-api-key and provider headers for routing."),
    _oa("requesty", "Requesty", "https://router.requesty.ai/v1",
        "https://docs.requesty.ai/", group="Aggregators and gateways"),
    _oa("tensorzero", "TensorZero Gateway", "https://{host}/openai/v1",
        "https://www.tensorzero.com/docs", group="Aggregators and gateways",
        fields=(_HOST,), auth_style="none", auth_styles=("bearer",)),

    # ---- Additional Regional -------------------------------------------------
    _oa("yi", "01.AI (Yi)", "https://api.lingyiwanwu.com/v1",
        "https://platform.lingyiwanwu.com/docs", group="Regional", verified=False,
        notes="Not directly confirmed from official platform.lingyiwanwu.com/docs."),
    _oa("zhipu", "Zhipu AI (CN)", "https://open.bigmodel.cn/api/paas/v4",
        "https://open.bigmodel.cn/dev/api", group="Regional", models_path=None,
        notes="Official bigmodel.cn docs confirm /api/paas/v4 OpenAI-compatible endpoint; no public /models listing documented."),
    _oa("baichuan", "Baichuan", "https://api.baichuan-ai.com/v1",
        "https://platform.baichuan-ai.com/docs", group="Regional"),
    _oa("dashscope-cn", "Alibaba Model Studio (DashScope CN)",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "https://help.aliyun.com/zh/model-studio/", group="Regional"),
    _oa("volcengine-ark", "Volcengine Ark (Doubao)",
        "https://ark.cn-beijing.volces.com/api/v3",
        "https://www.volcengine.com/docs/82379", group="Regional"),
    _oa("tencent-hunyuan", "Tencent Hunyuan",
        "https://api.hunyuan.cloud.tencent.com/v1",
        "https://cloud.tencent.com/document/product/1729", group="Regional"),
    _oa("baidu-qianfan", "Baidu Qianfan", "https://qianfan.baidubce.com/v2",
        "https://cloud.baidu.com/doc/WENXINWORKSHOP/", group="Regional"),
    _oa("minimax-cn", "MiniMax (CN)", "https://api.minimax.cn/v1",
        "https://platform.minimaxi.com/document", group="Regional", models_path=None,
        notes="Official platform.minimaxi.com docs confirm https://api.minimax.cn/v1 (updated from legacy api.minimax.chat/v1); no /models listing documented."),
    _oa("moonshot-cn", "Moonshot Kimi (CN)", "https://api.moonshot.cn/v1",
        "https://platform.moonshot.cn/docs", group="Regional"),
    _oa("siliconflow-cn", "SiliconFlow (CN)", "https://api.siliconflow.cn/v1",
        "https://docs.siliconflow.cn/", group="Regional"),
    _oa("stepfun", "StepFun", "https://api.stepfun.com/v1",
        "https://platform.stepfun.com/docs", group="Regional",
        notes="CN endpoint; global endpoint is https://api.stepfun.ai/v1."),
    _oa("spark-iflytek", "iFLYTEK Spark", "https://spark-api-open.xf-yun.com/v1",
        "https://www.xfyun.cn/doc/spark/", group="Regional"),
    _oa("sarvam", "Sarvam AI", "https://api.sarvam.ai/v1",
        "https://docs.sarvam.ai/", group="Regional"),
    _oa("krutrim", "Ola Krutrim", "https://cloud.olakrutrim.com/v1",
        "https://docs.olakrutrim.com/", group="Regional"),

    # ---- Self-hosted & local -------------------------------------------------
    _self_hosted("vllm", "vLLM", "https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html",
                 backend_type="vllm", default_host="localhost:8000"),
    _self_hosted("sglang", "SGLang", "https://docs.sglang.ai/",
                 backend_type="sglang", default_host="localhost:30000"),
    _self_hosted("ollama", "Ollama (self-hosted)", "https://docs.ollama.com/openai",
                 backend_type="ollama", default_host="localhost:11434"),
    _self_hosted("llamacpp", "llama.cpp Server", "https://github.com/ggml-org/llama.cpp/tree/master/tools/server",
                 backend_type="llamacpp", default_host="localhost:8080",
                 notes="Newer llama.cpp releases default to port 9931; pass --port 8080 to override."),
    _self_hosted("tgi", "Hugging Face TGI", "https://huggingface.co/docs/text-generation-inference/",
                 backend_type="tgi", default_host="localhost:8080"),
    _self_hosted("ray-serve", "Ray Serve LLM", "https://docs.ray.io/en/latest/serve/llm/index.html",
                 backend_type="ray-serve", default_host="localhost:8000"),
    _self_hosted("nvidia-nim", "NVIDIA NIM (self-hosted)", "https://docs.nvidia.com/nim/",
                 backend_type="nim", default_host="localhost:8000"),
    _self_hosted("triton-inference", "NVIDIA Triton / TensorRT-LLM",
                 "https://docs.nvidia.com/deeplearning/triton-inference-server/",
                 backend_type="triton", default_host="localhost:9000",
                 notes="OpenAI-compatible frontend defaults to port 9000 (--openai-port), not Triton HTTP port 8000."),
    _self_hosted("lmdeploy", "LMDeploy", "https://lmdeploy.readthedocs.io/",
                 backend_type="lmdeploy", default_host="localhost:23333"),
    _self_hosted("xinference", "Xinference", "https://inference.readthedocs.io/",
                 backend_type="xinference", default_host="localhost:9997"),
    _self_hosted("localai", "LocalAI", "https://localai.io/docs/",
                 backend_type="localai", default_host="localhost:8080"),
    _self_hosted("kserve", "KServe", "https://kserve.github.io/website/",
                 backend_type="kserve", default_host="localhost:8080", path_suffix="/openai/v1"),
    _self_hosted("lmstudio", "LM Studio", "https://lmstudio.ai/docs/api",
                 default_host="localhost:1234"),
    _self_hosted("jan", "Jan Local API", "https://jan.ai/docs",
                 default_host="localhost:1337"),
    _self_hosted("gpustack", "GPUStack", "https://docs.gpustack.ai/",
                 default_host="localhost:8080", path_suffix="/v1-openai",
                 auth_style="bearer", auth_styles=("none",),
                 notes="OpenAI-compatible API uses /v1-openai; /v1/models is GPUStack's management API."),

    # ---- Enterprise & private ------------------------------------------------
    _self_hosted("litellm-proxy", "LiteLLM Proxy", "https://docs.litellm.ai/docs/simple_proxy",
                 group="Enterprise & private", default_host="litellm.internal:4000",
                 auth_style="bearer", auth_styles=("none",)),
    _self_hosted("kong-ai-gateway", "Kong AI Gateway", "https://docs.konghq.com/gateway/latest/ai-gateway/",
                 group="Enterprise & private", default_host="kong.internal:8000",
                 auth_style="bearer", auth_styles=("api-key", "none")),
    _self_hosted("envoy-ai-gateway", "Envoy AI Gateway", "https://aigateway.envoyproxy.io/docs/",
                 group="Enterprise & private", default_host="envoy.internal:8080",
                 auth_style="bearer", auth_styles=("none",)),
    _self_hosted("bifrost-gateway", "Bifrost AI Gateway", "https://docs.getbifrost.ai/",
                 group="Enterprise & private", default_host="bifrost.internal:8080",
                 auth_style="bearer", auth_styles=("none",)),
    _oa("sap-ai-core", "SAP AI Core", "https://{api_host}/v2/inference/deployments/{deployment_id}",
        "https://help.sap.com/docs/sap-ai-core", group="Enterprise & private", models_path=None,
        fields=(
            ProviderField("api_host", "API host", target="url", required=True),
            ProviderField("deployment_id", "Deployment ID", target="url", required=True),
        ),
        notes="Requires AI-Resource-Group header and deployment-specific subpath (e.g. /chat/completions)."),
    _self_hosted("openwebui", "Open WebUI (OpenAI API)", "https://docs.openwebui.com/",
                 group="Enterprise & private", default_host="openwebui.internal:3000",
                 path_suffix="/api", auth_style="bearer", auth_styles=("none",)),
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
