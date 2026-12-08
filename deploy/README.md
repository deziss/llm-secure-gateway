# Deploy from GHCR

Images (linux/amd64 + arm64):

- `ghcr.io/deziss/llm-secure-gateway:<version|latest>`: the gateway
- `ghcr.io/deziss/llm-secure-gateway-gpu-agent:<version|latest>`: optional GPU host agent

## Authenticating to GHCR

The gateway package is **private**, so any `docker pull`, `docker compose pull`
or `docker buildx imagetools inspect` against it needs a GitHub token with
`read:packages` scope (a classic PAT, or a fine-grained PAT with *Contents:
Read-only* + *Package: Read-only* granted to the repository's owner):

```bash
echo "$GITHUB_TOKEN" | docker login ghcr.io -u <github-username> --password-stdin
```

Kubernetes needs the same thing as an `imagePullSecret`:

```bash
kubectl create secret docker-registry ghcr \
  --docker-server=ghcr.io --docker-username=<github-username> \
  --docker-password="$GITHUB_TOKEN"
```

Set the package visibility to **Public** on the GHCR package page
(GitHub → your username/org → **Packages** → `llm-secure-gateway` →
Package settings → **Change visibility**) to drop this requirement for the
gateway too. The GPU-agent package is already public and pulls anonymously.

## Gateway

```bash
mkdir llm-gateway && cd llm-gateway
curl -fsSLO https://raw.githubusercontent.com/deziss/llm-secure-gateway/main/deploy/docker-compose.yml
curl -fsSL https://raw.githubusercontent.com/deziss/llm-secure-gateway/main/deploy/.env.example -o .env
# edit .env: fill POSTGRES_PASSWORD, AUTH_SECRET, ENCRYPTION_KEY, DEFAULT_ADMIN_PASSWORD, OBS_METRICS_TOKEN
docker compose pull && docker compose up -d
```

The `migrate` service applies database migrations on every start, then the gateway starts on port 6130.
Open `http://<host>:6130/admin` to reach the admin UI.

To upgrade, run `docker compose pull && docker compose up -d`. To pin a release, set `GATEWAY_TAG=1.2.0` in `.env`.

## GPU agent (on each GPU host)

```bash
curl -fsSLO https://raw.githubusercontent.com/deziss/llm-secure-gateway/main/agent/docker-compose.yml
GPU_AGENT_TOKEN=<same as gateway> docker compose up -d
```

Then add the host on **Admin → Observability → GPUs**, using the URL `http://<gpu-host>:9835` and the source `agent`.
Since 1.2.0 the agent uses host networking (it probes engines on the host's `127.0.0.1`), so it is
reached on the host's own address, or `http://host.docker.internal:9835` from a gateway container on
the same machine. To track Docker-deployed models, see "Docker-deployed models" in
[docs/OBSERVABILITY.md](../docs/OBSERVABILITY.md#docker-deployed-models).

## Kubernetes-deployed models

The gateway can track models running on Kubernetes without being deployed there: register the
cluster on **Admin → Observability → Deployments** with a read-only token (RBAC manifest in
[docs/OBSERVABILITY.md](../docs/OBSERVABILITY.md#kubernetes-deployed-models)).
See [agent/README.md](../agent/README.md) for AMD and systemd installs.
