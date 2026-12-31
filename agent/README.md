# llm-gpu-agent

A small per-host agent for llm-secure-gateway. It reports GPU utilisation, VRAM, temperature
and power, plus which model process uses which GPU. NVIDIA is read through NVML. AMD is read
through `amdsmi`, or through `rocm-smi` when `amdsmi` is not installed.

Hosts that already run **dcgm-exporter**, **nvidia_gpu_exporter** or the **AMD
device-metrics-exporter** do not need this agent. Add those hosts with their source type
instead. Those sources do not report per-process data.

## Endpoints

| Path | Auth | Purpose |
|---|---|---|
| `GET /v1/gpu` | `Authorization: Bearer $GPU_AGENT_TOKEN` | JSON snapshot the gateway reads |
| `GET /metrics` | same | Prometheus text, `llm_gpu_*` with a `host` label |
| `GET /v1/inference` | same | Per-engine KV-cache, prefix-cache, and scheduler metrics |
| `GET /healthz` | none | liveness only |
| `GET /readyz` | none | 200 while GPU samples are fresh, else 503 |

Engine records in the snapshot carry `deploy_flags` for engines whose command line
exposes deployment settings (vLLM: `enable_prefix_caching` from
`--enable/--no-enable-prefix-caching`, `speculative_decoding` from `--speculative-config`
and friends; `null` otherwise). `/metrics` exports the same as
`llm_gpu_engine_prefix_caching_enabled` and `llm_gpu_engine_speculative_decoding_enabled`
gauges, so the gateway can tell "no prefix-cache counters" from "prefix caching was off".

The token is required. Process command lines are sensitive, so the agent refuses to start
without `GPU_AGENT_TOKEN`. The gateway reads the same variable.

## Run

Docker (NVIDIA hosts):

```bash
cd agent
GPU_AGENT_TOKEN=... docker compose up -d --build
```

The compose service runs with `network_mode: host`, so it has no `ports:` mapping and listens on
the host's `GPU_AGENT_PORT` (9835) directly. Engine probes use `127.0.0.1` (and, for
inference containers that publish no port, their private Docker address) and
read the host's listen ports, which only works in the host network namespace. From the gateway
container, reach the agent at `http://host.docker.internal:9835` (the gateway services map
`host-gateway`) or at the host's LAN address.

Bare metal:

```bash
pip install "./agent[nvidia]"          # AMD: install amdsmi from ROCm, or keep rocm-smi
GPU_AGENT_TOKEN=... llm-gpu-agent --port 9835 --interval 2
```

See `llm-gpu-agent.service` for a systemd unit. On **Windows Server / Windows 11** the
same wheel runs as a service or scheduled task — install with
`python -m pip install ".\agent[nvidia]"`, then follow
[`../docs/WINDOWS.md`](../docs/WINDOWS.md). GPU sampling (NVML), engine discovery, the port
watcher and port-hit counting all work there; only cgroup-based container/pod attribution is
Linux-only, and it degrades to naming the host process instead of failing.

## Register the host in the gateway

On the Observability page (GPUs tab), or with the API:

```bash
curl -X POST https://gateway/admin/observability/gpu-hosts \
  -H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"name":"gpu-a","url":"http://gpu-a.internal:9835","source":"agent","enabled":true}'
```

Then bind a model server to the host: `PUT /admin/observability/servers/{name}/gpu` with
`{"gpu_host": "gpu-a", "gpu_indices": null}`. `gpu_indices` pins specific GPUs. When it is
null, the gateway attributes GPUs from the processes it sees.

## Engines and containers

Engine discovery classifies processes by command line and reads each server's own model list
(`/v1/models`, or `/api/tags` for Ollama). Recognised kinds: `vllm`, `sglang`, `tgi`, `trtllm`,
`lmdeploy`, `xinference`, `localai`, `triton`, `ollama`, `llamacpp`, `ray` (see below),
`openai-compatible` (a known OpenAI-style port that answers with a model list). Well-known
listener ports (for example 23333 for LMDeploy, 30000 for SGLang, 9997 for Xinference) are probed
only when they answer with a model list. A bare Triton metrics listener on 8002 never becomes an
engine on its own.

**Ray and Ray Serve.** Ray processes keep `runtime: "ray"`. A Serve deployment (`serve run`,
`serve deploy`, `ray::ServeController`, `ray::ProxyActor`) is reported with the same `ray` kind.
Its models come from `GET /v1/models` on the Serve proxy port, so a Serve app that exposes no
OpenAI-style model list reports no models. Triton model names are not read yet.

**Docker-deployed models.** `GPU_AGENT_DOCKER=auto|on|off` (default `auto`) enables a
read-only query of the Docker Engine API over the socket (`/var/run/docker.sock`, or
`DOCKER_HOST=unix://...`; TCP only for a loopback address). Only `GET` requests are sent. It also
lets the agent read `/metrics` (KV cache, prefix cache, queue) from engines that publish no port, such
as vLLM containers behind a production-stack router. The
agent lists containers, inspects at most 64 inference containers per refresh, and caches the
result (about 20 s). `auto` stays silent when no socket exists. `on` reports `socket_absent`. The agent runs as
uid 10001 and reaches the socket through `group_add: ${DOCKER_GID:-999}`; when the socket's
group differs, the error says which `DOCKER_GID` to set (`stat -c %g /var/run/docker.sock`).
The snapshot's `containers` block carries one record per container:
`id` (12 chars), `name`, `engine`, `image`, `image_tag`, `model`, `state`, `health`,
`restart_count`, `oom_killed`, `exit_code`, `started_at`, `ports`, `gpus`, `compose_project`,
`compose_service`, and `host_pid`. Environment values are never copied out. Only `MODEL_ID` (for
the model name) and `NVIDIA_VISIBLE_DEVICES` (for `gpus`) are read. Command lines are used for
classification and the model name only.

`docker-compose.yml` mounts the socket **by default**. Remove this mount if you do not want
container discovery:

```yaml
volumes:
  - /var/run/docker.sock:/var/run/docker.sock:ro
```

**Security:** the Docker socket is root-equivalent on the host. The `:ro` flag does not restrict
the Docker API, so anyone who can reach this agent's container can take over the host through
that socket. The agent only issues GETs, but the mount itself grants full control. Keep it only
on hosts where you accept that.

The image runs as uid 10001. The socket is normally `root:docker` with mode 0660, so the container
needs the host's docker group (`group_add: ["<docker gid>"]`) to connect. Without it the
`containers` block reports `PermissionError`.

Each GPU process in `gpus[].processes[]` carries `container`, which is `{"id", "name"}` when the
process or one of its ancestors is a container's init process, and `null` otherwise.

## Port Access — who hits the model port

The agent can watch the TCP ports that actually serve models and count every
connection to them, with the requester address and timestamp — whether the
request came through the gateway, through nginx or any other proxy, or straight
to `host:port`. This is socket-level only: the agent sees connections, never
payloads, so it can attribute an IP and a time but can never see a key or a
prompt. Which API key a hit used is resolved on the gateway, which owns the
keys (see *Port Access* in `docs/OBSERVABILITY.md`).

| Env / flag | Meaning |
|---|---|
| `--watch-ports` / `GPU_AGENT_WATCH_PORTS` | Extra ports to watch: comma or space separated ports and inclusive ranges, e.g. `13313,8000-8010`. Engine-discovered serving ports are watched even when this is empty; the flag (or env) turns the watcher on explicitly. Caps at 32 ports. |
| `--trusted-ips` / `GPU_AGENT_TRUSTED_IPS` | Approved requester addresses/CIDRs — normally the gateway and any reverse proxy. Empty means every hit is counted *unapproved* (the safe default). |
| `GPU_AGENT_WORKLOAD_METADATA` | `0` disables the per-port container/pod/host annotation (on by default when the watcher runs). |
| `GPU_AGENT_WORKLOAD_LOGS` | `1` attaches a redacted `docker/podman logs --tail 20` excerpt per port (or a kubelet `/var/log/pods` tail for containerd/CRI-O pods on that node). Off by default; log text is untrusted operator data and is sanitized. |
| `GPU_AGENT_WORKLOAD_CMDLINE` | `1` adds a sanitized, length-capped command line for a port whose owner is a *host* process (the usual answer on Windows). Off by default; argv often carries keys. |

## Push Mode (v2.1.0)

By default the agent serves pull endpoints (`/v1/gpu`, `/metrics`, `/healthz`, `/readyz`).
Setting both `GPU_AGENT_PUSH_URL` (`--push-url`) and `GPU_AGENT_PUSH_TOKEN` (`--push-token`)
additionally enables a background push worker that batches samples, gzip-compresses payloads,
and POSTs them to the gateway ingest endpoint while buffering failed batches in a bounded
on-disk spool during outages. Each sample carries a `seq` that starts from
wall-clock milliseconds (2.2.0+), so a restarted agent keeps counting up and the gateway,
which drops batches at or below the last `seq` it acknowledged, does not discard its data:

| Env / flag | Default | Purpose |
|---|---|---|
| `GPU_AGENT_PUSH_URL` / `--push-url` | unset | Gateway ingest URL (e.g. `https://gateway/api/v1/agents/ingest`) |
| `GPU_AGENT_PUSH_TOKEN` / `--push-token` | unset | Per-host Bearer token verified by gateway ingest |
| `GPU_AGENT_PUSH_INTERVAL` / `--push-interval` | `5.0` | Seconds between push batches (server `next_interval_s` overrides) |
| `GPU_AGENT_PUSH_BATCH_MAX` / `--push-batch-max` | `30` | Max samples per POST |
| `GPU_AGENT_SPOOL_DIR` / `--spool-dir` | `<temp dir>/llm-gpu-agent-spool-<uid>` | Bounded FIFO directory for failed batches. Created `0700`, files `0600`; a directory that is a symlink or owned by another user is refused (the agent falls back to a fresh private temp dir) |
| `GPU_AGENT_SPOOL_MAX_BYTES` / `--spool-max-bytes` | `10485760` (10 MB) | Hard size cap for on-disk spool |

Each port row also carries *workload provenance*: what serves the port —
Docker/Podman container (name, image), Kubernetes pod and namespace (via cgroup
ids plus the kubelet `/var/log/pods` dirs when mounted), a host process, or a
`docker-proxy` listener. Probes are budget-bounded and cached; a host without
`/proc` visibility or without the CLI simply reports no metadata, never an
error. Prometheus: `llm_gpu_port_info|hits|hits_unapproved|peer_hits`.

## Known limits

- Process-to-model matching uses the command line (`vllm serve X`, `--served-model-name`,
  llama.cpp `-m` / `--alias`). Ollama runners use a blob path, so they cannot be matched by
  name. Use `gpu_indices` for those servers.
- The vLLM v1 EngineCore child holds the VRAM. The agent walks up to 4 parent processes to
  find the model name.
- AMD per-process lists need `amdsmi`. With `rocm-smi` only device totals are reported.
- AMD metric names in the gateway's exporter reader are unverified. See `AMD_METRICS` in
  `src/llm_gateway/observability/collect/gpu.py`. The agent path does not depend on them.
