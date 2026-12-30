# Windows Server & Windows 11

Both the **gateway** and **llm-gpu-agent** run on Windows and are tested on `windows-latest` CI. TLS, tokens, API, UI, metrics, and Port Access behave the same as on Linux.

## Differences from Linux

| Concern | Linux | Windows Server / 11 |
|---|---|---|
| Port owner lookup | `/proc/net/tcp` + `/proc/<pid>/fd` | `psutil.net_connections()` |
| Container/pod mapping | cgroup path | Host process unless `docker` CLI is on PATH (Docker Desktop / Mirantis) |
| Kubernetes pod metadata | cgroup + `/var/log/pods` | Unavailable; attribute from gateway side |
| `GPU_AGENT_WORKLOAD_LOGS` | `docker/podman logs --tail` / kubelet dir | `docker logs --tail` if CLI present |
| Offline license lease | `/tmp/gateway_license_lease.json` | `%TEMP%\gateway_license_lease.json` (`LICENCIA_LEASE_FILE` overrides) |
| NVIDIA / AMD stats | NVML / `amdsmi`, `rocm-smi` | NVML / `rocm-smi` if on PATH |
| Service manager | systemd | NSSM service or Task Scheduler |

## 1. GPU Agent Setup

```powershell
py -3.12 -m venv C:\llm-gpu-agent\venv
& C:\llm-gpu-agent\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
cd C:\src\llm-secure-gateway
python -m pip install ".\agent[nvidia]"   # AMD: install ROCm / rocm-smi on PATH

$env:GPU_AGENT_TOKEN = "a-long-random-secret"
$env:GPU_AGENT_TRUSTED_IPS = "10.0.0.5,10.0.0.0/24"
llm-gpu-agent --host 0.0.0.0 --port 9835 --interval 2

# Verify
curl.exe -H "Authorization: Bearer $env:GPU_AGENT_TOKEN" http://gpu-a:9835/v1/gpu
curl.exe -H "Authorization: Bearer $env:GPU_AGENT_TOKEN" http://gpu-a:9835/metrics

# Firewall
New-NetFirewallRule -DisplayName "llm-gpu-agent" -Direction Inbound `
  -Protocol TCP -LocalPort 9835 -Action Allow -Profile Domain,Private
```

Run as the model-server user for per-process VRAM attribution, or as `SYSTEM` to see all sessions.

## 2. Port Access

`GPU_AGENT_WATCH_PORTS` and `llm_gpu_port_*` use `psutil.net_connections(kind="inet")`. Provenance is `detected_by: process_psutil` (`process` + `pid`) unless `docker.exe` is on PATH.

```powershell
$env:GPU_AGENT_WORKLOAD_METADATA = "1"   # default on
$env:GPU_AGENT_WORKLOAD_CMDLINE  = "0"   # opt-in sanitized/truncated argv
```

## 3. Run as a Service

```powershell
# NSSM (https://nssm.cc/)
nssm install llm-gpu-agent "C:\llm-gpu-agent\venv\Scripts\llm-gpu-agent.exe" "--port 9835 --interval 2"
nssm set llm-gpu-agent AppDirectory C:\llm-gpu-agent
nssm set llm-gpu-agent AppEnvironmentExtra GPU_AGENT_TOKEN=... GPU_AGENT_TRUSTED_IPS=10.0.0.0/24
nssm set llm-gpu-agent start SERVICE_AUTO_START
nssm start llm-gpu-agent

# Or Task Scheduler with machine env vars
[Environment]::SetEnvironmentVariable("GPU_AGENT_TOKEN","...","Machine")
[Environment]::SetEnvironmentVariable("GPU_AGENT_TRUSTED_IPS","10.0.0.0/24","Machine")
$action  = New-ScheduledTaskAction -Execute "C:\llm-gpu-agent\venv\Scripts\llm-gpu-agent.exe" `
  -Argument "--port 9835 --interval 2" -WorkingDirectory "C:\llm-gpu-agent"
$trigger = New-ScheduledTaskTrigger -AtStartup
$setting = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName llm-gpu-agent -Action $action -Trigger $trigger `
  -Settings $setting -User "SYSTEM" -RunLevel Highest
```

## 4. Gateway Setup

```powershell
py -3.14 -m venv C:\llm-gateway\venv
& C:\llm-gateway\venv\Scripts\Activate.ps1
python -m pip install ".[test]"   # add "[evals]" for Phoenix judges

$env:DATABASE_URL        = "sqlite+aiosqlite:///C:/llm-gateway/data/gateway.db"
$env:ENCRYPTION_KEY      = (python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())")
$env:AUTH_SECRET         = "at-least-32-random-characters-here"
$env:LICENCIA_LEASE_FILE = "C:\llm-gateway\data\license-lease.json"
uvicorn llm_gateway.main:app --host 0.0.0.0 --port 8000
```

- Use `postgresql+asyncpg://…` for real load (SQLite locks writers).
- Run **one worker** on Windows and scale behind Caddy, IIS ARR, or nginx for Windows.
- `ssl_certfile`/`ssl_keyfile` accept Windows PEM paths (e.g., exported from `win-acme`).
- Redis works via WSL2 or Memurai; empty `REDIS_URL` uses the in-process limiter.
- Docker: `ghcr.io/deziss/llm-secure-gateway:2.0.0` runs on Docker Desktop WSL2 (Linux containers only; see [deploy/README.md](../deploy/README.md#authenticating-to-ghcr)).

## 5. Register Host

```powershell
curl.exe -X POST "https://gateway/admin/observability/gpu-hosts" `
  -H "Authorization: Bearer $env:ADMIN_KEY" -H "Content-Type: application/json" `
  -d '{\"name\":\"gpu-win-a\",\"url\":\"http://gpu-a:9835\",\"source\":\"agent\",\"enabled\":true}'
```

## Not Supported on Windows

- Kubernetes pod attribution (no cgroups or `/var/log/pods`).
- Cross-session GPU process attribution without running as `SYSTEM`.
- `podman`-style attribution unless `podman.exe` is on PATH.
- Windows containers for the published gateway image (Linux amd64/arm64 only).
