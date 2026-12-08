# Windows Server & Windows 11

Both halves of the product run on Windows: the **gateway** (FastAPI/uvicorn) and the
**llm-gpu-agent** (GPU + engine + port-hit telemetry). CI runs both suites on
`windows-latest` on every PR to main, so this page describes *how to deploy and service*
Windows hosts, not whether the code works there.

What is different from Linux, and why:

| Concern | Linux | Windows Server / 11 |
|---|---|---|
| Which process owns a model port | `/proc/net/tcp` + `/proc/<pid>/fd` socket inodes | `psutil.net_connections()` (same answer, one OS call) |
| Which container/pod serves a port | cgroup path of the owning pid | not available — reported as a `host` process. Container name/image appear when the `docker` CLI is reachable (Docker Desktop / Mirantis) |
| Kubernetes pod name/namespace | cgroup + kubelet `/var/log/pods` | not available (kubelet on Windows nodes does not write those paths); attribute pod metadata from the gateway side |
| `GPU_AGENT_WORKLOAD_LOGS` | `docker/podman logs --tail`, or kubelet dir tail | `docker logs --tail` when the CLI is present; otherwise no excerpt |
| Offline license lease file | `/tmp/gateway_license_lease.json` | `%TEMP%\gateway_license_lease.json` (override with `LICENCIA_LEASE_FILE`) |
| NVIDIA stats | NVML | NVML — identical (same driver library) |
| AMD stats | `amdsmi` / `rocm-smi` | `rocm-smi` where AMD drivers provide it; probed with `shutil.which`, absent = unused |
| Service manager | systemd unit | Windows service (NSSM) or Task Scheduler |

Nothing else changes: TLS, tokens, ports, API surface, UI, Prometheus metrics and the
Port Access tab behave the same.

---

## 1. GPU agent on a Windows GPU host

PowerShell:

```powershell
py -3.12 -m venv C:\llm-gpu-agent\venv
& C:\llm-gpu-agent\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
# from a clone of this repo:
cd C:\src\llm-secure-gateway
python -m pip install ".\agent[nvidia]"   # AMD hosts: install ROCm, or keep rocm-smi on PATH
```

Run it (the token is mandatory — the agent refuses to start without it):

```powershell
$env:GPU_AGENT_TOKEN = "a-long-random-secret"
$env:GPU_AGENT_TRUSTED_IPS = "10.0.0.5,10.0.0.0/24"   # gateway + proxies
llm-gpu-agent --host 0.0.0.0 --port 9835 --interval 2
```

Verify from the gateway host:

```powershell
curl.exe -H "Authorization: Bearer $env:GPU_AGENT_TOKEN" http://gpu-a:9835/v1/gpu
curl.exe -H "Authorization: Bearer $env:GPU_AGENT_TOKEN" http://gpu-a:9835/metrics
```

Firewall rule, because the agent listens on a TCP port:

```powershell
New-NetFirewallRule -DisplayName "llm-gpu-agent" -Direction Inbound `
  -Protocol TCP -LocalPort 9835 -Action Allow -Profile Domain,Private
```

Engine discovery (vLLM, llama.cpp, Ollama) reads Windows process command lines through
psutil, so it needs no elevation for processes the same user can see. Run the agent as the
user that runs the model server for per-process VRAM attribution, or as SYSTEM (a service)
to see every session's processes.

## 2. Port Access on Windows

The port-hit watcher (`GPU_AGENT_WATCH_PORTS`, the Port Access tab, the `llm_gpu_port_*`
metrics) reads `psutil.net_connections(kind="inet")`, i.e. the Windows TCP table: hits,
requester IP, timestamps and trusted/untrusted attribution all work unchanged.

The honest gap is *workload provenance*: `detected_by` is `process_psutil` rather than
`process_cgroup`, and a row carries `process` + `pid` instead of a container name. With
Docker Desktop (any `docker.exe` on PATH) the container name, image and published-port
mapping resolve exactly as on Linux, because that path goes through the CLI, not `/proc`.

```powershell
$env:GPU_AGENT_WORKLOAD_METADATA = "1"   # on by default when the watcher runs
$env:GPU_AGENT_WORKLOAD_CMDLINE  = "0"   # opt-in: sanitized, length-capped argv per port
```

`GPU_AGENT_WORKLOAD_CMDLINE` exists because a Windows host process has no container id to
show. It is off by default: argv routinely contains API keys, and the value passes through
the same secret-stripping and truncation as log excerpts.

## 3. Run the agent as a Windows service

With [NSSM](https://nssm.cc/):

```powershell
nssm install llm-gpu-agent "C:\llm-gpu-agent\venv\Scripts\llm-gpu-agent.exe" "--port 9835 --interval 2"
nssm set llm-gpu-agent AppDirectory C:\llm-gpu-agent
nssm set llm-gpu-agent AppEnvironmentExtra GPU_AGENT_TOKEN=... GPU_AGENT_TRUSTED_IPS=10.0.0.0/24
nssm set llm-gpu-agent start SERVICE_AUTO_START
nssm start llm-gpu-agent
```

With Task Scheduler (runs whether or not anyone is logged on):

```powershell
$action  = New-ScheduledTaskAction -Execute "C:\llm-gpu-agent\venv\Scripts\llm-gpu-agent.exe" `
                                   -Argument "--port 9835 --interval 2" -WorkingDirectory "C:\llm-gpu-agent"
$trigger = New-ScheduledTaskTrigger -AtStartup
$setting = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                                        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName llm-gpu-agent -Action $action -Trigger $trigger `
  -Settings $setting -User "SYSTEM" -RunLevel Highest
```

Prefer machine env vars over embedding a token in the task definition:

```powershell
[Environment]::SetEnvironmentVariable("GPU_AGENT_TOKEN","...","Machine")
[Environment]::SetEnvironmentVariable("GPU_AGENT_TRUSTED_IPS","10.0.0.0/24","Machine")
```

## 4. Gateway on Windows Server / Windows 11

```powershell
py -3.14 -m venv C:\llm-gateway\venv
& C:\llm-gateway\venv\Scripts\Activate.ps1
python -m pip install ".[test]"          # "[evals]" only if you want Phoenix judges
```

Environment variables are the same as on Linux (see `docs/LICENSING.md`,
`docs/DATABASE_MIGRATION.md`), with Windows-appropriate values:

```powershell
$env:DATABASE_URL   = "sqlite+aiosqlite:///C:/llm-gateway/data/gateway.db"
$env:ENCRYPTION_KEY = (python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())")
$env:AUTH_SECRET    = "at-least-32-random-characters-here"
$env:LICENCIA_LEASE_FILE = "C:\llm-gateway\data\license-lease.json"   # optional; %TEMP% otherwise
uvicorn llm_gateway.main:app --host 0.0.0.0 --port 8000
```

Windows specifics worth knowing:

- **Use Postgres for real load.** SQLite on Windows holds a file lock that writers queue
  behind; `postgresql+asyncpg://…` is the production path, unchanged from Linux.
- **One worker.** `uvicorn --workers N` relies on `fork`-style spawning that behaves
  differently on Windows. Run one worker and scale behind a reverse proxy (Caddy, IIS ARR,
  or nginx for Windows) the way `nginx.conf` does on Linux.
- **TLS.** `ssl_certfile`/`ssl_keyfile` take Windows paths; a `win-acme` certificate can be
  exported from the Windows certificate store to PEM.
- **Redis** is supported via WSL2 or Memurai. With `REDIS_URL` empty the gateway uses its
  in-process limiter, whose semantics are identical at one worker.
- **Container route.** `ghcr.io/deziss/llm-secure-gateway:1.2.0` runs on Docker Desktop
  with the WSL2 (Linux containers) backend; `docker compose up -d` from a clone works
  unchanged (the gateway image needs `docker login ghcr.io`, see
  [deploy/README.md](../deploy/README.md#authenticating-to-ghcr)). Windows containers for
  the gateway itself are not published.

## 5. Register a Windows host in the gateway

Identical to Linux — the gateway does not care which OS the agent reports from:

```powershell
curl.exe -X POST "https://gateway/admin/observability/gpu-hosts" `
  -H "Authorization: Bearer $env:ADMIN_KEY" -H "Content-Type: application/json" `
  -d '{\"name\":\"gpu-win-a\",\"url\":\"http://gpu-a:9835\",\"source\":\"agent\",\"enabled\":true}'
```

## 6. What is *not* supported on Windows

- **Kubernetes pod attribution** for a process on a Windows node: the pod appears as a host
  process, because neither cgroups nor `/var/log/pods` exist there.
- **Cross-session GPU process attribution** without running the agent as SYSTEM.
- **podman-style attribution** unless `podman.exe` with a machine connection is on PATH (in
  which case it is used exactly like `docker`).
- **Windows containers** for the published gateway image (Linux amd64/arm64 only).

The detection layers are pluggable per platform, and each module docstring states which
evidence every reported field rests on — so a missing field means "this host cannot tell
us", never a guess.
