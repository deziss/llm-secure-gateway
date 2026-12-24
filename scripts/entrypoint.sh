#!/bin/sh
set -eu

SERVER_RAW="${GATEWAY_SERVER:-granian}"
SERVER="$(printf '%s' "$SERVER_RAW" | tr '[:upper:]' '[:lower:]')"
HOST="${GATEWAY_HOST:-0.0.0.0}"
PORT="${GATEWAY_PORT:-8000}"
LOG_LEVEL_VALUE="$(printf '%s' "${LOG_LEVEL:-info}" | tr '[:upper:]' '[:lower:]')"

case "$SERVER" in
    uvicorn)
        # Deliberately omit `--loop` (and `--workers` unless GATEWAY_WORKERS is
        # explicitly set) so uvicorn continues to honour UVICORN_LOOP,
        # UVICORN_WORKERS, and UVICORN_TIMEOUT_KEEP_ALIVE from the environment.
        set -- uvicorn llm_gateway.main:app --host "$HOST" --port "$PORT"
        if [ -n "${GATEWAY_WORKERS:-}" ]; then
            set -- "$@" --workers "$GATEWAY_WORKERS"
        fi
        ;;
    granian)
        if ! command -v granian >/dev/null 2>&1; then
            echo "Error: GATEWAY_SERVER=granian requested, but 'granian' is not installed." >&2
            echo "Install it via 'pip install \"granian>=2.8.10\"' (or 'llm-gateway[rust-server]'), rebuild the image with '--build-arg INSTALL_GRANIAN=true', or pass GATEWAY_SERVER=uvicorn to use the optional Python fallback." >&2
            exit 1
        fi
        WORKERS="${GATEWAY_WORKERS:-${UVICORN_WORKERS:-1}}"
        # Leave --runtime-mode and --workers-kill-timeout unset so Granian uses
        # its defaults and honours GRANIAN_* environment variables if provided.
        set -- granian \
            --interface asgi \
            --host "$HOST" \
            --port "$PORT" \
            --workers "$WORKERS" \
            --log-level "$LOG_LEVEL_VALUE" \
            llm_gateway.main:app
        ;;
    *)
        echo "Error: Unknown GATEWAY_SERVER='${SERVER_RAW}'. Expected 'granian' or 'uvicorn'." >&2
        exit 1
        ;;
esac

if [ "${ENTRYPOINT_DRY_RUN:-0}" = "1" ]; then
    printf '%s\n' "$*"
    exit 0
fi

exec "$@"
