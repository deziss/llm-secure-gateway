# Provider catalog and native adapters

Since 2.7.0 a model server can be created from a **provider preset** instead of a typed URL.
A preset supplies the base URL, the auth header style, default headers, request quirks, model
hints and pricing hints. Pick one in the admin UI (Model servers > Add > *Find a provider*), or
send `provider_id` to the API (see [API_REFERENCE.md](API_REFERENCE.md#provider-presets-270)).

Servers without a `provider_id` behave exactly as before.

## How it works

- **OpenAI-compatible presets** are forwarded as they are. The preset's base URL is the API
  root, so the gateway drops its own `v1/` prefix (`https://api.perplexity.ai` +
  `chat/completions`).
- **Native adapters** (Azure OpenAI, Bedrock, Vertex) are httpx transports chosen in
  `proxy_helpers._get_client`. Every route, bridge, fallback chain and telemetry path still sends
  and reads the OpenAI format. The transport rewrites the request for the provider and maps the
  response back. `/v1/messages` works too: it is translated to chat completions first.
- **Credentials**: the stored API key is sent in the preset's style (see below). Client
  `Authorization`, `x-api-key`, `api-key` and `x-goog-api-key` headers are always removed first.
  A fallback-chain target always gets its own credential, never the primary's.
- **Quirks**: `rename_params` and `drop_params` of the preset are applied in
  `normalize_backend_payload` (for example, Cohere's compatibility API rejects `logit_bias`).
- **Pricing**: spend lookups by provider id use the preset's `pricing_hints`, then the pricing
  table it maps to (`azure-openai` uses OpenAI rates, `vertex` uses Gemini rates).

## Auth styles

| Style | Sent as | Used by |
|---|---|---|
| `bearer` | `Authorization: Bearer <key>` | most presets; Bedrock API keys |
| `x-api-key` | `x-api-key: <key>` (+ `anthropic-version`) | Anthropic |
| `api-key` | `api-key: <key>` | Azure OpenAI, Azure AI Foundry |
| `query` | `?key=<key>` added by the transport | presets that need it |
| `sigv4` | AWS Signature V4, signed per request | Bedrock |
| `gcp-sa` | service-account JWT (RS256) exchanged for an access token | Vertex |
| `gcp-metadata` | token from the GCE/GKE metadata server | Vertex on Google Cloud |
| `azure-entra` | Entra ID client-credentials token | Azure OpenAI |

A preset lists the styles it allows. Choose one with `provider_config.auth_style`.
Tokens (`gcp-*`, `azure-entra`) are cached per server and refreshed 60 s before they expire.
The refresh is single-flight: concurrent requests wait on one fetch. A `401` from the provider
drops the cached token.

## Native adapters

### Azure OpenAI (`azure-openai`)
- `resource` builds `https://{resource}.openai.azure.com`. A custom base URL (APIM, private
  endpoint) is used as-is; only its origin counts.
- `api_mode=v1` (default): `/openai/v1/{op}`, no api-version. The request's `model` is the
  deployment name.
- `api_mode=deployment`: `/openai/deployments/{deployment}/{op}?api-version=...` (default
  `2024-10-21`). `deployments` maps model names to deployment names; an unmapped model is used
  as the deployment name. `GET /v1/models` lists the map.
- Auth: `api-key` (the server's API key) or `azure-entra` (`tenant_id`, `client_id`,
  `client_secret`; scope `https://cognitiveservices.azure.com/.default`, which can be changed
  with `entra_scope`).

### Amazon Bedrock (`bedrock`)
- `region` builds `https://bedrock-runtime.{region}.amazonaws.com`. Chat uses
  **Converse / ConverseStream**: `POST /model/{modelId}/converse[-stream]`.
- **SigV4** is hand-rolled with `hashlib`/`hmac`. The model id is percent-encoded in the path
  (`v1:0` is sent as `v1%3A0` and signed double-encoded). Keys come from `aws_access_key_id`
  (config) and `aws_secret_access_key` / `aws_session_token` (secrets). The `AWS_*` environment
  variables are the fallback. IRSA and IMDS credentials are planned for a later release.
- **Bedrock API key**: set `auth_style=bearer` and put the key in the API key field.
- Request mapping: system and developer messages become `system`. `max_tokens` becomes
  `maxTokens`, plus `temperature`, `topP` and `stopSequences`. `tools` and `tool_choice` become
  `toolConfig` (`required` maps to `any`, a named function to `tool`, and `none` drops the
  tools). Tool results become `toolResult` blocks, and consecutive same-role turns are merged.
- Images: remote URLs are inlined first (`image_inliner`). Data URIs become `image` blocks
  (png, jpeg, gif, webp).
- Reasoning on Anthropic models: `reasoning_effort` sets the `thinking` budget (low 1024, medium
  4096, high 16384). A raw `thinking` object is passed through. Reasoning comes back as
  `reasoning_content`, with `reasoning_signature`. Prior assistant reasoning is sent back only
  when it carries its signature.
- Streaming: an incremental AWS event-stream decoder checks the prelude and message CRC32 and
  emits OpenAI `chat.completion.chunk` SSE: text, `tool_calls` (id/name, then argument deltas)
  and `reasoning_content`. A final chunk carries `usage`. Exception frames, CRC errors and
  truncated frames end the stream with an `{"error": ...}` event and `data: [DONE]`.
- Errors: Bedrock's `{"message"}` plus `x-amzn-ErrorType` become an OpenAI error object with
  the same HTTP status.
- Embeddings: `amazon.titan-embed-*` makes one InvokeModel call per input (`dimensions` is
  honoured on v2). `cohere.embed-*` sends one batch (`input_type` defaults to
  `search_document`).
- Model list: `GET https://bedrock.{region}.amazonaws.com/foundation-models`, signed for the
  `bedrock` service. The health probe uses the same call.

### Google Vertex AI (`vertex`)
- Calls the Vertex OpenAI-compatible endpoint:
  `https://{location}-aiplatform.googleapis.com/v1/projects/{project}/locations/{location}/endpoints/openapi/{op}`.
  For `location=global` the host is `aiplatform.googleapis.com`. Model ids look like
  `google/gemini-2.5-flash`.
- Auth: `gcp-sa` signs a JWT assertion with the service account's key (pyjwt, RS256) and
  exchanges it at the key's `token_uri`. `gcp-metadata` reads the token from the metadata
  server.
- Vertex has no model list. Sync uses the server's models or the preset's hints. The health
  check fetches a token.

## Presets

The catalog currently ships **117 presets** across 7 groups. The original 38 cloud/hyperscaler/platform URLs were checked against each provider's docs on 2026-12-12. Rows marked *unverified* have not yet been confirmed against vendor `/models` listings.

| Group | Presets |
|---|---|
| Cloud APIs (19) | OpenAI, Anthropic, Google Gemini (AI Studio), Groq, Mistral AI, DeepSeek, xAI (Grok), Cohere (compatibility API), Perplexity (Sonar), Moonshot (Kimi), Z.ai (GLM) *(unverified)*, MiniMax, Upstage (Solar), AI21 Labs *(unverified)*, Aleph Alpha *(unverified)*, Arcee AI *(unverified)*, Inflection AI *(unverified)*, Liquid AI *(unverified)*, Writer *(unverified)* |
| Hyperscalers (19) | Azure OpenAI, Azure AI Foundry, Amazon Bedrock, Amazon Bedrock (OpenAI-compatible), Google Vertex AI, Databricks Model Serving, Cloudflare Workers AI, Scaleway Generative APIs, NVIDIA API catalog, Azure AI Foundry (Anthropic) *(unverified)*, Oracle Cloud Generative AI *(unverified)*, IBM watsonx.ai *(unverified)*, OVHcloud AI Endpoints *(unverified)*, IONOS AI Model Hub *(unverified)*, Exoscale AI *(unverified)*, Gcore Inference at the Edge *(unverified)*, Vultr Serverless Inference *(unverified)*, DigitalOcean Gradient AI *(unverified)*, Snowflake Cortex REST API *(unverified)* |
| Inference platforms (31) | Together AI, Fireworks AI, Cerebras, DeepInfra, Nebius Token Factory, SambaNova Cloud, Hyperbolic *(unverified)*, Novita AI, Baseten Model APIs, FriendliAI Serverless, SiliconFlow, Hugging Face Inference Providers, Ollama Cloud, Chutes *(unverified)*, Clarifai *(unverified)*, CoreWeave Inference *(unverified)*, Crusoe Cloud Inference *(unverified)*, DeepBricks *(unverified)*, Featherless AI *(unverified)*, GMI Cloud *(unverified)*, Inference.net *(unverified)*, io.net Intelligence *(unverified)*, Kluster AI *(unverified)*, Modal OpenAI-Compatible Endpoint *(unverified)*, MonsterAPI *(unverified)*, Nscale Serverless Inference *(unverified)*, Parasail *(unverified)*, Predibase *(unverified)*, Replicate *(unverified)*, RunPod Serverless vLLM *(unverified)*, Targon *(unverified)* |
| Aggregators and gateways (12) | OpenRouter, Vercel AI Gateway, AI/ML API *(unverified)*, Abacus.AI RouteLLM *(unverified)*, glhf.chat *(unverified)*, Helicone AI Gateway *(unverified)*, Martian *(unverified)*, OpenPipe *(unverified)*, Poe API *(unverified)*, Portkey AI Gateway *(unverified)*, Requesty *(unverified)*, TensorZero Gateway *(unverified)* |
| Regional (15) | Alibaba Model Studio (DashScope intl), 01.AI (Yi) *(unverified)*, Zhipu AI (CN) *(unverified)*, Baichuan *(unverified)*, Alibaba Model Studio (DashScope CN) *(unverified)*, Volcengine Ark (Doubao) *(unverified)*, Tencent Hunyuan *(unverified)*, Baidu Qianfan *(unverified)*, MiniMax (CN) *(unverified)*, Moonshot Kimi (CN) *(unverified)*, SiliconFlow (CN) *(unverified)*, StepFun *(unverified)*, iFLYTEK Spark *(unverified)*, Sarvam AI *(unverified)*, Ola Krutrim *(unverified)* |
| Self-hosted & local (15) | vLLM *(unverified)*, SGLang *(unverified)*, Ollama (self-hosted) *(unverified)*, llama.cpp Server *(unverified)*, Hugging Face TGI *(unverified)*, Ray Serve LLM *(unverified)*, NVIDIA NIM (self-hosted) *(unverified)*, NVIDIA Triton / TensorRT-LLM *(unverified)*, LMDeploy *(unverified)*, Xinference *(unverified)*, LocalAI *(unverified)*, KServe *(unverified)*, LM Studio *(unverified)*, Jan Local API *(unverified)*, GPUStack *(unverified)* |
| Enterprise & private (6) | LiteLLM Proxy *(unverified)*, Kong AI Gateway *(unverified)*, Envoy AI Gateway *(unverified)*, Bifrost AI Gateway *(unverified)*, SAP AI Core *(unverified)*, Open WebUI (OpenAI API) *(unverified)* |

Left out on purpose because they are retired: GitHub Models (retired 2026-07-30), Lambda
Inference, Lepton, OctoAI and Anyscale Endpoints.

Notes:
- Perplexity is moving Sonar Chat Completions to its Agent API; sync and streaming still work.
- Hyperbolic moved its host to `api.hyperbolic.ai/inference/v1` in 2026.
- Cloudflare Workers AI and Databricks have no OpenAI `/models`; enter model names by hand.
- DashScope keys are region-bound. Workspace-scoped hosts can be set as a custom base URL.

## Adding a preset
Add a `ProviderSpec` to `src/llm_gateway/providers/catalog.py`.
`tests/test_provider_catalog.py` checks it:
- the id is unique and slug-shaped;
- the auth style is known;
- the URL template renders, and every template variable is declared as a `url` field;
- the backend type exists.
