# syntax=docker/dockerfile:1
#
# llm-gpu-agent: two stages so the published image carries only the agent and
# its two dependencies (psutil, nvidia-ml-py) on a distroless Python base.
#
#   * Distroless, not Alpine: the NVIDIA container runtime injects a glibc
#     libnvidia-ml.so, which a musl image cannot load.
#   * The builder's Python (3.11, Debian 12) matches the distroless runtime's,
#     so psutil's compiled module fits.
#   * No shell, pip or package manager in the final image. Debug with
#     `docker exec <agent> python3 -c '...'`.
ARG BUILD_IMAGE=python:3.11-slim-bookworm
ARG RUNTIME_IMAGE=gcr.io/distroless/python3-debian12

FROM ${BUILD_IMAGE} AS build
WORKDIR /src
COPY pyproject.toml ./
COPY llm_gpu_agent ./llm_gpu_agent
RUN pip install --no-cache-dir --no-compile --target /opt/agent ".[nvidia]" \
 && rm -rf /opt/agent/bin /opt/agent/*.dist-info/RECORD \
 && find /opt/agent -depth \( -type d \( -name tests -o -name __pycache__ \) -o -name '*.pyi' \) -exec rm -rf {} + \
 && python -m compileall -q /opt/agent

FROM ${RUNTIME_IMAGE}
LABEL org.opencontainers.image.title="llm-gpu-agent" \
      org.opencontainers.image.source="https://github.com/deziss/llm-secure-gateway" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/agent \
    GPU_AGENT_PORT=9835
COPY --from=build /opt/agent /opt/agent
WORKDIR /opt/agent
# Same uid as earlier images; distroless needs no passwd entry for a numeric user.
USER 10001:10001

EXPOSE 9835
# Exec form: there is no shell. A failed urlopen raises, so python exits non-zero.
HEALTHCHECK --interval=30s --timeout=3s \
    CMD ["python3", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('GPU_AGENT_PORT','9835')+'/healthz', timeout=2)"]
ENTRYPOINT ["python3", "-m", "llm_gpu_agent"]
