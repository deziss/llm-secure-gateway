# syntax=docker/dockerfile:1
#
# Multi-stage build for the LLM Secure Gateway.
#
#   docker build --target runtime -t llm-gw .     # production image (published)
#   docker build --target ci -t llm-gw:ci .       # pytest-capable image (CI, dev)
#
# `ci` is the LAST stage, so a bare `docker build .` produces the CI image. Every
# consumer (docker-publish.yml, ci.yml, each docker-compose*.yml) therefore states
# `target:` explicitly — never rely on stage order.
#
# Design notes
#   * Dependencies come from the committed `requirements.base.txt` lock and are
#     installed with `uv` into a self-contained venv at /opt/venv, so the whole
#     dependency layer is a single `COPY` into the final stage: editing `src/`
#     never reinstalls a package.
#   * `requirements.base.txt` intentionally excludes the `[test]` and `[evals]`
#     extras: the production image ships neither pytest nor pandas/numpy.
#   * `.dockerignore` keeps `.git`, `.env*`, `tests/` and local tool state out of
#     the build context, so nothing sensitive can be COPYed by accident.
#   * No pip, setuptools, wheel or build tooling survives in the final image.
#   * Size: Alpine (musl) base; every locked Python package ships musllinux
#     wheels for amd64 and arm64. The optional-to-skip `llm_gateway_core` PyO3
#     crate is compiled in `rust-core-builder` and copied as a wheel only; zero
#     Rust compiler ever enters `runtime` or `ci`. The venv is pruned (bundled
#     tests, type stubs, C sources) and its extension modules stripped.
#     Dependencies are not precompiled to .pyc; only the app's own code is.

ARG PYTHON_IMAGE=python:3.14.11-alpine
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.14
ARG NODE_IMAGE=node:24-alpine
ARG RUST_ALPINE_IMAGE=rust:1-alpine
ARG MATURIN_VERSION=1.8.3

# ─────────────────────────────────────────────────────────────────────────────
# uv binary (pinned, so builds don't depend on whatever pip resolves today)
# ─────────────────────────────────────────────────────────────────────────────
FROM ${UV_IMAGE} AS uv

# ─────────────────────────────────────────────────────────────────────────────
# frontend — build the React admin UI (frontend/) to static files
# Node never reaches the final image: only the built bundle is copied out.
# ─────────────────────────────────────────────────────────────────────────────
# Static files are the same on every platform, so build them natively: Node under
# arm64 emulation is slow and can crash and hang the whole image build.
FROM --platform=$BUILDPLATFORM ${NODE_IMAGE} AS frontend
RUN corepack enable
WORKDIR /build/frontend
# Manifest + lock first: the install layer is cached until a dependency changes.
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN --mount=type=cache,target=/root/.local/share/pnpm/store \
    pnpm install --frozen-lockfile
COPY frontend ./
# vite.config.ts writes to ../src/llm_gateway/static/app, i.e. /build/src/...
RUN pnpm build

# ─────────────────────────────────────────────────────────────────────────────
# rust-core-builder — build the `llm_gateway_core` PyO3 wheel (musllinux abi3)
# No Rust toolchain ever reaches `runtime` or `ci`: only `/wheels` is copied.
# Set `--build-arg INSTALL_RUST_CORE=false` to skip compilation (empty /wheels).
# ─────────────────────────────────────────────────────────────────────────────
FROM ${RUST_ALPINE_IMAGE} AS rust-core-builder
ARG INSTALL_RUST_CORE=true
ARG MATURIN_VERSION
WORKDIR /build/rust/llm_gateway_core
COPY rust/llm_gateway_core/Cargo.toml rust/llm_gateway_core/pyproject.toml ./
COPY rust/llm_gateway_core/src ./src
# Forward-compat flag matches Dockerfile.rust-core for Python 3.14 + PyO3 0.23.
ENV PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/build/rust/llm_gateway_core/target \
    mkdir -p /wheels \
 && if [ "$INSTALL_RUST_CORE" = "true" ]; then \
        apk add --no-cache musl-dev patchelf python3 py3-pip \
        && pip3 install --no-cache-dir --break-system-packages "maturin==${MATURIN_VERSION}" \
        && maturin build \
            --release \
            --compatibility musllinux_1_2 \
            --interpreter python3 \
            --out /wheels; \
    fi

# ─────────────────────────────────────────────────────────────────────────────
# base — shared runtime configuration
# ─────────────────────────────────────────────────────────────────────────────
FROM ${PYTHON_IMAGE} AS base
# Keep idle connections open longer than the proxy in front (nginx.conf keeps
# upstream keepalives for 60 s). uvicorn's 5 s default closes them first, nginx then
# reuses a closed socket ("Connection reset by peer") and retries on the other
# replica, so the admin UI briefly reads another replica's in-memory live stats.
ENV UVICORN_TIMEOUT_KEEP_ALIVE=75
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src \
    PATH=/opt/venv/bin:$PATH \
    PYTHONFAULTHANDLER=1 \
    # Never let uv fetch a different interpreter than the base image's.
    UV_PYTHON_DOWNLOADS=never \
    # Dependencies stay as .py (saves ~30 MB); the app's own code is compiled
    # in the runtime stage.
    UV_COMPILE_BYTECODE=0 \
    # Cross-layer copies of the venv must not use hardlinks.
    UV_LINK_MODE=copy
WORKDIR /app

# ─────────────────────────────────────────────────────────────────────────────
# builder — resolve + install production dependencies only
# ─────────────────────────────────────────────────────────────────────────────
FROM base AS builder
COPY --from=uv /uv /usr/local/bin/uv
# binutils for `strip` only; the builder stage is discarded.
RUN apk add --no-cache binutils
# Lock first: this layer is cached until a dependency genuinely changes.
COPY requirements.base.txt pyproject.toml README.md ./
# --only-binary: a package without a musllinux wheel fails here, loudly, instead
# of needing a compiler.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv /opt/venv \
 && uv pip install --python /opt/venv/bin/python --no-deps --only-binary :all: -r requirements.base.txt \
 # The project itself, with --no-deps so uv does not re-resolve: deps above win.
 && uv pip install --python /opt/venv/bin/python --no-deps . \
 # Prune what nothing imports at runtime, then strip extension modules.
 && find /opt/venv -depth \( -type d \( -name tests -o -name __pycache__ \) \
        -o -type f \( -name '*.pyi' -o -name '*.pyx' -o -name '*.pxd' -o -name '*.c' -o -name '*.h' \) \) \
        -exec rm -rf {} + \
 && find /opt/venv -name '*.so' -type f -exec strip --strip-unneeded {} +

# Rust ASGI server (Granian) — installed and selected by default. Pass
# `--build-arg INSTALL_GRANIAN=false` to opt out (runtime fallback:
# `GATEWAY_SERVER=uvicorn`).
ARG INSTALL_GRANIAN=true
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$INSTALL_GRANIAN" = "true" ]; then \
        uv pip install --python /opt/venv/bin/python --no-deps --only-binary :all: "granian>=2.8.10" \
        && find /opt/venv/lib -path '*/site-packages/granian*' -name '*.so' -type f -exec strip --strip-unneeded {} +; \
    fi

# Rust PyO3 acceleration crate (`llm_gateway_core`) — built and installed by
# default. Pass `--build-arg INSTALL_RUST_CORE=false` to skip it (runtime falls
# back to pure Python automatically).
ARG INSTALL_RUST_CORE=true
COPY --from=rust-core-builder /wheels /tmp/rust-wheels
RUN if [ "$INSTALL_RUST_CORE" = "true" ] && ls /tmp/rust-wheels/*.whl >/dev/null 2>&1; then \
        uv pip install --python /opt/venv/bin/python --no-deps /tmp/rust-wheels/*.whl \
        && find /opt/venv/lib -path '*/site-packages/llm_gateway_core*' -name '*.so' -type f -exec strip --strip-unneeded {} +; \
    fi \
 && rm -rf /tmp/rust-wheels

# ─────────────────────────────────────────────────────────────────────────────
# test-builder — builder + the `[test]` extra (CI only, never published)
# ─────────────────────────────────────────────────────────────────────────────
FROM builder AS test-builder
COPY requirements.test.txt ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /opt/venv/bin/python --no-deps --only-binary :all: -r requirements.test.txt

# ─────────────────────────────────────────────────────────────────────────────
# runtime — the published image
# ─────────────────────────────────────────────────────────────────────────────
FROM base AS runtime
LABEL org.opencontainers.image.title="llm-secure-gateway" \
      org.opencontainers.image.description="Secure LLM Gateway for Ollama/vLLM with API keys, SPIFFE identity and observability." \
      org.opencontainers.image.source="https://github.com/deziss/llm-secure-gateway" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"

# Unprivileged runtime user (uid/gid 1000, unchanged from the previous image).
RUN addgroup -g 1000 gateway \
 && adduser -D -u 1000 -G gateway -s /sbin/nologin gateway

COPY --from=builder /opt/venv /opt/venv
# App code. Email templates and static assets live inside the package, so `src`
# covers them; the admin UI bundle comes from the `frontend` stage. `alembic*` and
# `scripts` stay because `deploy/docker-compose.yml` and the dev stack run `python scripts/migrate.py` from this image with no bind mounts.
# `pyproject.toml` is only metadata (the dev stack bind-mounts over it).
COPY --chown=gateway:gateway pyproject.toml README.md ./
COPY --chown=gateway:gateway src ./src
COPY --from=frontend --chown=gateway:gateway /build/src/llm_gateway/static/app ./src/llm_gateway/static/app
COPY --chown=gateway:gateway alembic.ini ./alembic.ini
COPY --chown=gateway:gateway alembic ./alembic
COPY --chown=gateway:gateway scripts ./scripts
# Precompile the app's own code (dependencies stay .py, see `base`).
RUN python -m compileall -q -j 0 src alembic scripts && chmod +x scripts/entrypoint.sh && chown -R gateway:gateway src alembic scripts

USER gateway
EXPOSE 8000

# The slim base has no curl/wget, so probe /health with the stdlib. Same pattern
# as agent/Dockerfile. /health runs `SELECT 1`, i.e. it verifies DB connectivity
# too, which is what load balancers and `depends_on: service_healthy` need.
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

# Select ASGI server via GATEWAY_SERVER (default: granian; optional fallback:
# uvicorn). When GATEWAY_SERVER=uvicorn, the entrypoint omits `--loop` and
# omits `--workers` unless GATEWAY_WORKERS is explicitly set, preserving
# UVICORN_LOOP / UVICORN_WORKERS / UVICORN_TIMEOUT_KEEP_ALIVE behaviour.
CMD ["/app/scripts/entrypoint.sh"]

# ─────────────────────────────────────────────────────────────────────────────
# ci — runtime layout plus test deps, tests/ and the SDK used by the suite
# ─────────────────────────────────────────────────────────────────────────────
FROM base AS ci
COPY --from=test-builder /opt/venv /opt/venv
# pyproject.toml is pytest's config file here ([tool.pytest.ini_options] sets
# asyncio_mode=auto, testpaths and pythonpath) — without it the suite silently
# stops recognising async fixtures.
COPY pyproject.toml README.md ./
COPY src ./src
COPY --from=frontend /build/src/llm_gateway/static/app ./src/llm_gateway/static/app
COPY frontend/index.html frontend/package.json ./frontend/
COPY frontend/src ./frontend/src
COPY alembic.ini ./alembic.ini
COPY alembic ./alembic
COPY scripts ./scripts
COPY tests ./tests
COPY sdk ./sdk
CMD ["python", "-m", "pytest", "tests/", "-v", "--tb=short"]
