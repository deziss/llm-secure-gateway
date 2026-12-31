# syntax=docker/dockerfile:1
# Admin UI as its own container: the React build served by nginx, every
# non-UI path proxied to the gateway (GATEWAY_UPSTREAM, default gateway:8000).
# Build from the frontend/ directory:  docker build -t llm-secure-gateway-frontend frontend
ARG NODE_IMAGE=node:24-alpine
ARG NGINX_IMAGE=nginx:1.29-alpine

# Static files are the same on every platform, so build them natively: Node under
# arm64 emulation is slow and can crash and hang the whole image build.
FROM --platform=$BUILDPLATFORM ${NODE_IMAGE} AS build
RUN corepack enable
WORKDIR /build
# Manifest + lock first: the install layer is cached until a dependency changes.
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN --mount=type=cache,target=/root/.local/share/pnpm/store \
    pnpm install --frozen-lockfile
COPY . ./
# vite.config.ts writes into the gateway's static dir by default; here the
# bundle goes to /build/dist instead.
RUN pnpm build --outDir /build/dist --emptyOutDir

FROM ${NGINX_IMAGE} AS runtime
# The official image renders /etc/nginx/templates/*.template with envsubst at
# start, substituting only variables that are set (so nginx's own $uri etc. stay).
ENV GATEWAY_UPSTREAM=gateway:8000 \
    CLIENT_MAX_BODY_SIZE=20m
COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY nginx/spa-headers.inc /etc/nginx/conf.d/spa-headers.inc
COPY --from=build /build/dist /usr/share/nginx/html
EXPOSE 80
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD ["wget", "-q", "--spider", "http://127.0.0.1/frontend-health"]
