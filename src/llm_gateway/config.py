import os
import tempfile
import logging

logger = logging.getLogger(__name__)

# Application
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://localhost:8000")

# SMTP Settings
SMTP_HOST = os.getenv("SMTP_HOST", "localhost")
SMTP_PORT = int(os.getenv("SMTP_PORT", 587))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_TLS = os.getenv("SMTP_TLS", "true").lower() == "true"
EMAILS_FROM_EMAIL = os.getenv("EMAILS_FROM_EMAIL", "admin@llmgateway.io")
EMAILS_FROM_NAME = os.getenv("EMAILS_FROM_NAME", "LLM Gateway Admin")

# Admin Alert Email
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "superadmin@example.com")

# Dev mode: serve the admin UI over plain HTTP on a non-localhost address
# (e.g. http://<lan-ip>:6130). Browsers silently drop `Secure` cookies on such
# origins, so login never sticks. When true, cookies lose the Secure flag and
# HSTS is not sent -- session cookies and passwords then travel unencrypted.
# Never enable in production; put a TLS reverse proxy in front instead.
ALLOW_INSECURE_HTTP = os.getenv("ALLOW_INSECURE_HTTP", "false").lower() == "true"


def _remember_days() -> int:
    try:
        return max(1, min(365, int(os.getenv("REMEMBER_ME_DAYS", "30"))))
    except ValueError:
        return 30


# "Remember me" on the login page keeps the session this long (default 30 days).
REMEMBER_ME_DAYS = _remember_days()

# SPIFFE workload identity (service-mesh sidecar) authentication.
# Disabled by default: a plain X-Spiffe-ID header is trivially spoofable by any
# client, so it must NOT authenticate anyone. Only enable when every request
# passes through a trusted sidecar that OVERWRITES the header and sets
# X-Spiffe-Token, and configure a shared SPIFFE_SIDECAR_TOKEN. If trusted-header
# is enabled but the token is unset, SPIFFE auth fails closed.
SPIFFE_TRUSTED_HEADER = os.getenv("SPIFFE_TRUSTED_HEADER", "false").lower() == "true"
SPIFFE_SIDECAR_TOKEN = os.getenv("SPIFFE_SIDECAR_TOKEN", "")

# Licencia Licensing Engine Configuration
LICENCIA_URL = os.getenv("LICENCIA_URL", "https://licencia.deziss.com")
LICENCIA_API_KEY = os.getenv("LICENCIA_API_KEY", "")
LICENCIA_LICENSE_KEY = os.getenv("LICENCIA_LICENSE_KEY", "")
# LICENCIA_LEASE_FILE = os.getenv(...) is set below; default lives in the OS temp dir so
# the same code runs on Windows (Server/11), where a POSIX /tmp default would resolve to a
# drive-relative ".\<cwd-drive>\tmp" path that usually does not exist.
LICENCIA_LEASE_FILE = os.getenv(
    "LICENCIA_LEASE_FILE",
    os.path.join(tempfile.gettempdir(), "gateway_license_lease.json"),
)


# ---------------------------------------------------------------------------
# Observability capture levels & retention tiers (governance)
# ---------------------------------------------------------------------------

def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    """Read an int env var, clamped to [minimum, maximum]; bad values warn and fall back."""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r, using default %s", name, raw, default)
        return default
    if value < minimum or value > maximum:
        logger.warning("%s=%s out of range [%s, %s], clamping", name, value, minimum, maximum)
        value = max(minimum, min(maximum, value))
    return value


def _capture_level() -> str:
    """OBSERVABILITY_CAPTURE_LEVEL: metadata | redacted | full (default metadata)."""
    level = os.getenv("OBSERVABILITY_CAPTURE_LEVEL", "metadata").strip().lower()
    if level not in ("metadata", "redacted", "full"):
        logger.warning(
            "Invalid OBSERVABILITY_CAPTURE_LEVEL=%r, using 'metadata'",
            os.getenv("OBSERVABILITY_CAPTURE_LEVEL"),
        )
        return "metadata"
    return level


# What prompt/response content is stored with observations (agent steps):
#   metadata  - no content at all (default, current behaviour)
#   redacted  - PII-redacted + truncated content (requires PII service; falls back to metadata)
#   full      - raw content, truncated to OBSERVABILITY_MAX_CONTENT_CHARS
OBSERVABILITY_CAPTURE_LEVEL = _capture_level()
# Max characters of prompt/response content stored per observation field.
OBSERVABILITY_MAX_CONTENT_CHARS = _bounded_int("OBSERVABILITY_MAX_CONTENT_CHARS", 2000, 100, 1_000_000)

# Retention windows (days). 0 = keep forever (never purged by the cleanup job).
RETENTION_DAYS_AUDIT = _bounded_int("RETENTION_DAYS_AUDIT", 0, 0, 3650)            # audit_log
RETENTION_DAYS_TRACES = _bounded_int("RETENTION_DAYS_TRACES", 90, 0, 3650)         # agent_runs/steps
RETENTION_DAYS_SPEND_METRICS = _bounded_int("RETENTION_DAYS_SPEND_METRICS", 0, 0, 3650)  # spend_records
# Tiered observability retention windows (days).
OBS_RETENTION_1M_DAYS = _bounded_int("OBS_RETENTION_1M_DAYS", 7, 0, 3650)          # model_telemetry_rollups (1m)
OBS_RETENTION_1H_DAYS = _bounded_int("OBS_RETENTION_1H_DAYS", 90, 0, 3650)         # model_telemetry_1h, gpu/node 1h
OBS_RETENTION_1D_DAYS = _bounded_int("OBS_RETENTION_1D_DAYS", 400, 0, 3650)        # model_telemetry_1d
OBS_RETENTION_GPU_1M_DAYS = _bounded_int("OBS_RETENTION_GPU_1M_DAYS", 3, 0, 3650)  # gpu_metrics_1m, node_metrics_1m
OBS_RETENTION_INCIDENTS_DAYS = _bounded_int("OBS_RETENTION_INCIDENTS_DAYS", 90, 0, 3650)  # resolved alert_incidents
# How often the background retention job runs (seconds, minimum 1h).
RETENTION_INTERVAL_SECONDS = _bounded_int("RETENTION_INTERVAL_SECONDS", 21600, 3600, 604800)

# ---------------------------------------------------------------------------
# Oversized-request handling (services/context_recovery.py)
# ---------------------------------------------------------------------------
#
# Agents resend their whole running context, so a normal agent turn can be
# several megabytes of JSON. Requests bigger than this budget are rejected with
# an OpenAI-shaped JSON error (never an HTML page) instead of being forwarded to
# an upstream that answers with its own opaque 413/400.
MAX_REQUEST_BYTES = _bounded_int("MAX_REQUEST_BYTES", 8 * 1024 * 1024, 32 * 1024, 512 * 1024 * 1024)
# Absolute memory ceiling, checked even when recovery is armed. This is the value
# that must stay at or below nginx's client_max_body_size (see nginx.conf) --
# otherwise nginx rejects first and the gateway never gets the chance to explain
# or compress.
MAX_REQUEST_HARD_BYTES = _bounded_int("MAX_REQUEST_HARD_BYTES", 32 * 1024 * 1024,
                                     MAX_REQUEST_BYTES, 1024 * 1024 * 1024)
# Env fallback for the 413 recovery pipeline. The admin UI can also set
# CONTEXT_RECOVERY_ENABLED as a SystemSetting, which wins over this value; the
# reverse-proxy-facing middleware can only see the environment, so set this one
# when nginx must let oversized bodies through for the gateway to compress.
CONTEXT_RECOVERY_ENABLED = os.getenv("CONTEXT_RECOVERY_ENABLED", "false").lower() == "true"
# Opt-in lossy middle trim when the upstream rejects a prompt as too long
# (services/context_window.middle_trim). Settings row CONTEXT_TRIM_ENABLED wins.
CONTEXT_TRIM_ENABLED = os.getenv("CONTEXT_TRIM_ENABLED", "false").lower() == "true"

# Secret encryption for backend API keys at rest (services/secret_crypto.py).
# A Fernet key; empty = ephemeral fallback (keys won't survive restart).
GATEWAY_SECRET_KEY = os.getenv("GATEWAY_SECRET_KEY", "")
