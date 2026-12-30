import asyncio
import logging
import os
import pathlib

from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Response
from fastapi.staticfiles import StaticFiles
from .middleware import AuthMiddleware, CSRFMiddleware, PolicyMiddleware, SecurityHeadersMiddleware, LoginRateLimitMiddleware, BackpressureMiddleware, RequestBodyLimitMiddleware, SpendBasisMiddleware
from .tracking import IPTrackingMiddleware
from .database import init_db
from .telemetry import setup_telemetry

logging.basicConfig(level=logging.INFO)

from .observability import VERSION as _VERSION  # noqa: E402  (single source for the version)





async def create_default_admin() -> None:
    from sqlalchemy.ext.asyncio import AsyncSession
    from .database import engine
    from .auth.models import User, Role
    from sqlalchemy import select
    import uuid

    admin_email = os.environ.get("DEFAULT_ADMIN_EMAIL")
    admin_password = os.environ.get("DEFAULT_ADMIN_PASSWORD")

    if not admin_email or not admin_password:
        logging.getLogger(__name__).warning(
            "DEFAULT_ADMIN_EMAIL or DEFAULT_ADMIN_PASSWORD not set — skipping default admin creation."
        )
        return

    async with AsyncSession(engine) as session:
        result = await session.execute(select(User).where(User.email == admin_email))
        admin_user = result.scalars().first()

        from .auth.passwords import password_helper as helper

        if not admin_user:
            hashed = helper.hash(admin_password)
            new_admin = User(
                id=uuid.uuid4(),
                email=admin_email,
                hashed_password=hashed,
                is_active=True,
                is_superuser=True,
                role=Role.ADMIN,
                is_verified=True,
            )
            session.add(new_admin)
            await session.commit()
            logging.getLogger(__name__).info(f"Created default admin user: {admin_email}")
        else:
            # DEFAULT_ADMIN_PASSWORD only seeds a new account. Re-applying it on
            # every boot would undo a password changed in the UI, bringing back
            # a leaked one. Use scripts/reset_admin_password.py to reset it.
            verified, _ = helper.verify_and_update(admin_password, admin_user.hashed_password)
            if not verified:
                logging.getLogger(__name__).info(
                    "Default admin password differs from DEFAULT_ADMIN_PASSWORD; keeping the stored one. "
                    "To apply the environment value run: python scripts/reset_admin_password.py"
                )

async def flush_all_buffers() -> None:
    """Flush every pending in-memory observability buffer to Postgres.

    Called on graceful shutdown so a redeploy/restart doesn't discard the last
    poll window. Each buffer is flushed separately because the poll loop only
    flushes hardware rollups on the leader and agent records on any tick — a
    replica that ingested push-mode agent samples (or proxied LLM steps) as a
    follower would otherwise drop its un-flushed window on exit. Each flush is
    at-least-once (take -> confirm/release), so a failure leaves the data in
    memory rather than destroying it, and one failing buffer never blocks the
    others. The per-flush timeout keeps a hung DB from pushing shutdown past
    the container stop grace period.

    Returns when every flush has been attempted; failures are logged, not
    raised, because shutdown must continue either way.
    """
    from .observability.agents import flush_agent_records
    from .observability.collect.poller import (
        flush_hardware_rollups,
        flush_telemetry_rollups,
    )

    log = logging.getLogger(__name__)
    for name, flush in (
        ("telemetry rollup", flush_telemetry_rollups),
        ("hardware rollup", flush_hardware_rollups),
        ("agent records", flush_agent_records),
    ):
        try:
            await asyncio.wait_for(flush(), timeout=3)
        except Exception as exc:
            log.warning("%s shutdown flush skipped: %s", name, exc)


def gateway_replica_count() -> int:
    """Deployed replica count from GATEWAY_REPLICAS (default 1, minimum 1)."""
    raw = os.getenv("GATEWAY_REPLICAS", "1").strip() or "1"
    try:
        return max(1, int(raw))
    except ValueError:
        logging.getLogger(__name__).warning(
            "GATEWAY_REPLICAS=%r is not an integer; assuming 1 replica", raw
        )
        return 1


def check_replica_topology() -> str | None:
    """Warn when several replicas run without Redis. Returns the warning text, or None.

    Without Redis, rate limits, concurrency caps, spend holds and cross-replica
    cache invalidation are per process. The observability/retention/rotation
    leader lease uses a Postgres advisory lock, which is cluster-wide, so it
    still allows only one leader.
    """
    replicas = gateway_replica_count()
    if replicas <= 1 or os.getenv("REDIS_URL", "").strip():
        return None
    msg = (
        f"GATEWAY_REPLICAS={replicas} but REDIS_URL is not set: rate limits, concurrency "
        "caps, spend holds and cache invalidation are PER REPLICA. A key revoked or "
        "rotated on one replica keeps working on the others until its cache TTL (up to "
        "60s), and each replica enforces the full limit. The leader lease (observability, "
        "retention, rotation sweep) still elects one leader via Postgres advisory lock. "
        "Set REDIS_URL to share limits, holds and invalidations across replicas."
    )
    logging.getLogger(__name__).warning(msg)
    return msg


@asynccontextmanager
async def lifespan(app: FastAPI):
    from .config import ALLOW_INSECURE_HTTP
    if ALLOW_INSECURE_HTTP:
        logging.getLogger(__name__).warning(
            "ALLOW_INSECURE_HTTP=true (dev mode): cookies are sent without the "
            "Secure flag and HSTS is off, so session cookies and passwords travel "
            "UNENCRYPTED over plain HTTP. Do NOT use this in production -- put a "
            "TLS reverse proxy in front of the gateway instead."
        )
    await init_db()
    await create_default_admin()
    check_replica_topology()

    # Response cache entries from an older key format can never be hit: drop them once.
    try:
        from .database import get_session_context
        from .services.cache_service import purge_if_key_changed
        async with get_session_context() as _s:
            await purge_if_key_changed(_s)
    except Exception as exc:
        logging.getLogger(__name__).warning("response cache upgrade purge skipped: %s", exc)

    # Cross-replica cache invalidation (no-op without REDIS_URL).
    from . import cache_bus
    from .background import drain, supervisor
    supervisor.adopt("cache_bus", cache_bus.start_subscriber())

    # Start the background model federation polling loop
    from .services.federation_service import federation_loop
    supervisor.start("federation", federation_loop)

    # Live model-server / GPU poller (observability). Optional: the app boots without it.
    try:
        from .observability.collect.poller import history_1s_publisher_loop, poller_loop
        supervisor.start("poller", poller_loop)
        supervisor.start("history_1s", history_1s_publisher_loop)
    except ImportError as exc:
        logging.getLogger(__name__).warning("observability poller unavailable: %s", exc)
    # Kubernetes clusters registered for read-only inference-workload tracking.
    try:
        from .observability.collect.k8s import k8s_loop
        supervisor.start("k8s", k8s_loop)
    except ImportError as exc:
        logging.getLogger(__name__).warning("k8s workload watcher unavailable: %s", exc)
    # Integrations configured in the admin UI: apply at startup, then follow changes.
    try:
        from .observability.export.manager import integrations_loop
        supervisor.start("integrations", integrations_loop)
    except ImportError as exc:
        logging.getLogger(__name__).warning("integrations manager unavailable: %s", exc)

    # Licencia licensing initialization & periodic check-in loop
    try:
        from .licensing.manager import start_licensing, licencia_checkin_loop
        await start_licensing()
        supervisor.start("licencia", licencia_checkin_loop)
    except Exception as exc:
        logging.getLogger(__name__).warning("Licencia manager startup error: %s", exc)

    # Governance retention cleanup (audit / traces / spend metrics)
    try:
        from .services.retention_service import retention_loop
        supervisor.start("retention", retention_loop)
    except Exception as exc:
        logging.getLogger(__name__).warning("retention service unavailable: %s", exc)

    # API key rotation-due sweep (keys with rotate_interval_days set)
    try:
        from .services.rotation_service import rotation_loop
        supervisor.start("rotation", rotation_loop)
    except Exception as exc:
        logging.getLogger(__name__).warning("rotation service unavailable: %s", exc)

    # Semantic prompt-validation exemplar cache refresh
    try:
        from .services.prompt_validation_service import exemplar_refresh_loop
        supervisor.start("prompt_exemplars", exemplar_refresh_loop)
    except Exception as exc:
        logging.getLogger(__name__).warning("prompt validation service unavailable: %s", exc)

    # Redis Context Manager (RCM) policy check + leader-only background compaction worker
    try:
        from .context.store import check_redis_policy
        await check_redis_policy()
    except Exception as exc:
        logging.getLogger(__name__).debug("context Redis policy check skipped: %s", exc)

    # Load encrypted runtime Conman config overrides from SystemSetting (fail-open).
    try:
        from .database import get_session_context
        from .services.conman_client import load_config_from_db
        async with get_session_context() as _cs:
            await load_config_from_db(_cs)
    except Exception as exc:
        logging.getLogger(__name__).debug("conman DB config load skipped: %s", exc)

    try:
        from .context.compactor import compaction_loop
        supervisor.start("context_compaction", compaction_loop)
    except Exception as exc:
        logging.getLogger(__name__).warning("context compaction worker unavailable: %s", exc)

    # Predictive GPU-aware throttling: leader-only seasonal baseline refresh every 15 min
    try:
        async def _seasonal_baseline_loop() -> None:
            log = logging.getLogger(__name__)
            await asyncio.sleep(15)
            while True:
                try:
                    from .observability.leader import is_leader
                    if is_leader():
                        from .database import get_session_context
                        from .services.gpu_forecaster import get_gpu_forecaster
                        async with get_session_context() as _ts:
                            await get_gpu_forecaster().refresh_seasonal_baselines(_ts)
                except asyncio.CancelledError:
                    raise
                except Exception as _exc:
                    log.warning("throttle seasonal baseline refresh skipped: %s", _exc)
                await asyncio.sleep(900)

        supervisor.start("throttle_baseline", _seasonal_baseline_loop)
    except Exception as exc:
        logging.getLogger(__name__).warning("throttle baseline loop unavailable: %s", exc)

    # Async batched spend queue flush loop (drains when SPEND_ASYNC_FLUSH=true)
    try:
        from .services.spend_service import spend_flush_loop
        supervisor.start("spend_flush", spend_flush_loop)
    except Exception as exc:
        logging.getLogger(__name__).warning("spend flush loop unavailable: %s", exc)

    # Control-plane -> Rust data-plane Redis snapshot sync & usage stream consumer
    try:
        from .services.dataplane_sync import dataplane_sync_loop
        supervisor.start("dataplane_sync", dataplane_sync_loop)
    except Exception as exc:
        logging.getLogger(__name__).warning("dataplane sync loop unavailable: %s", exc)

    try:
        yield
    finally:
        # Wait for the loops to unwind first: one cancelled mid-flush hands its
        # rows back to the buffer, and the final flushes below then persist them.
        await supervisor.stop()
        # Let pending one-off work (emails, webhooks) finish while clients are open.
        await drain()
        try:
            await flush_all_buffers()
        except Exception as exc:
            logging.getLogger(__name__).warning("observability shutdown flush skipped: %s", exc)
        # Batched spend writer: persist any queued billing rows before exit.
        try:
            from .services.spend_service import flush_spend_queue
            await asyncio.wait_for(flush_spend_queue(), timeout=5)
        except Exception as exc:
            logging.getLogger(__name__).warning("spend shutdown flush skipped: %s", exc)
        # Batched audit writer: persist what is still queued before exit.
        try:
            from .audit import get_audit_logger
            await asyncio.wait_for(get_audit_logger().flush(), timeout=5)
        except Exception as exc:
            logging.getLogger(__name__).warning("audit shutdown flush skipped: %s", exc)
        try:
            from .mcp.client import close_upstream_client
            await close_upstream_client()
        except Exception as exc:
            logging.getLogger(__name__).debug("MCP upstream client close error: %s", exc)
        try:
            from .licensing.manager import stop_licensing
            await stop_licensing()
        except Exception as exc:
            logging.getLogger(__name__).debug("Licencia shutdown error: %s", exc)
        try:
            from .context.store import close_redis_client
            await close_redis_client()
        except Exception as exc:
            logging.getLogger(__name__).debug("context Redis client close skipped: %s", exc)
        from .proxy_helpers import close_all_clients
        await close_all_clients()

app = FastAPI(
    title="Secure LLM Gateway",
    description="A secure gateway for Ollama/vLLM with API Key and SPIFFE authentication.",
    version=_VERSION,
    lifespan=lifespan,
    # Disable FastAPI internal HTTP request / dependency / serialization telemetry
    # so Phoenix and OTLP collectors only receive clean LLM model traces without HTTP polling spam.
    telemetry={"tracing": False, "operation_spans": False, "metrics": False, "logs": False},
)

# Setup Telemetry immediately
setup_telemetry(app)

app.add_middleware(SpendBasisMiddleware)  # stamps X-Gateway-Spend-Basis on proxied responses
app.add_middleware(SecurityHeadersMiddleware)  # outermost response transform
app.add_middleware(IPTrackingMiddleware)
app.add_middleware(CSRFMiddleware)
app.add_middleware(LoginRateLimitMiddleware)
_HEALTH_PROBE_PATHS = frozenset({"/health/startup", "/health/live", "/health/ready"})


def _make_probe_bypass(middleware_cls):
    """Bypass auth/policy checks for Kubernetes GET/HEAD health probe paths."""

    class _HealthProbeBypass(middleware_cls):
        async def __call__(self, scope, receive, send):
            if (
                scope["type"] == "http"
                and scope.get("method") in ("GET", "HEAD")
                and scope.get("path") in _HEALTH_PROBE_PATHS
            ):
                await self.app(scope, receive, send)
                return
            await super().__call__(scope, receive, send)

    return _HealthProbeBypass


app.add_middleware(BackpressureMiddleware)
app.add_middleware(_make_probe_bypass(PolicyMiddleware))
app.add_middleware(_make_probe_bypass(AuthMiddleware))
# Outside AuthMiddleware so a browser MCP client's preflight and its 401
# (WWW-Authenticate) carry CORS headers. Only /mcp, /.well-known/* and the
# token/revoke endpoints, only for origins in MCP_CORS_ORIGINS (empty = none).
from .middleware import McpCorsMiddleware  # noqa: E402
app.add_middleware(McpCorsMiddleware)
# added last => outermost: oversized bodies are answered here before auth, policy
# or the proxy touch them (RequestBodyLimitMiddleware docstring explains why the
# gateway, not nginx, owns this answer).
app.add_middleware(RequestBodyLimitMiddleware)

# Auth Routes
from .auth.users import fastapi_users, auth_backend_bearer, auth_backend_cookie, auth_backend_cookie_remember
from .auth.schemas import UserRead, UserCreate

app.include_router(
    fastapi_users.get_auth_router(auth_backend_bearer),
    prefix="/auth/jwt",
    tags=["auth"],
)
app.include_router(
    fastapi_users.get_auth_router(auth_backend_cookie),
    prefix="/auth/cookie",
    tags=["auth"],
)
app.include_router(
    fastapi_users.get_auth_router(auth_backend_cookie_remember),
    prefix="/auth/cookie-remember",
    tags=["auth"],
)
# Self-service registration is license-gated (Licencia capability "registration").
# Existing users keep signing in normally; admins can still create users from
# Settings > Users regardless of tier.
from .licensing.gate import require_gate as _require_gate  # noqa: E402

app.include_router(
    fastapi_users.get_register_router(UserRead, UserCreate),
    prefix="/auth",
    tags=["auth"],
    dependencies=[Depends(_require_gate("registration"))],
)

app.include_router(
    fastapi_users.get_reset_password_router(),
    prefix="/auth",
    tags=["auth"],
)


from .routers import (
    admin_router,
    client_snippets_router,
    proxy_router,
    v2_proxy_router,
    backends_router,
    servers_router,
    owners_router,
    users_router,
    settings_router,
    audit_router,
    dashboard_router,
    bots_router,
    aliases_router,
    spend_router,
    alerts_router,
    notifications_router,
    ui_router,
    auth_aux_router,
    spa_router,
)

app.include_router(spa_router)
app.include_router(ui_router)
app.include_router(auth_aux_router)
app.include_router(admin_router)
app.include_router(client_snippets_router)
app.include_router(backends_router)
app.include_router(servers_router)
app.include_router(owners_router)
app.include_router(users_router)
app.include_router(settings_router)
from .routers.client_profiles import router as client_profiles_router
app.include_router(client_profiles_router)
app.include_router(audit_router)
app.include_router(dashboard_router)
from .routers.reports import router as reports_router
app.include_router(reports_router)
from .routers.context import router as context_router
app.include_router(context_router)
from .routers.throttle import router as throttle_router
app.include_router(throttle_router)
from .routers.kv_events import router as kv_events_router
app.include_router(kv_events_router)
from .routers.inference_kv import router as inference_kv_router
app.include_router(inference_kv_router)
from .routers.provider_verify import router as provider_verify_router
app.include_router(provider_verify_router)
from .routers.dataplane import router as dataplane_router
app.include_router(dataplane_router)
from .routers.conman import router as conman_router
app.include_router(conman_router)
from .routers.secops import router as secops_router
app.include_router(secops_router)
from .routers.optimizer import router as optimizer_router
app.include_router(optimizer_router)
from .routers.agent_steps import router as agent_steps_router
app.include_router(agent_steps_router)
app.include_router(bots_router)
app.include_router(aliases_router)
app.include_router(spend_router)
# Alert center (rules, incidents, notification providers) is license-gated.
_alert_center_gate = [Depends(_require_gate("alert_center"))]
app.include_router(alerts_router, dependencies=_alert_center_gate)
app.include_router(notifications_router, dependencies=_alert_center_gate)
# OIDC single sign-on (capability "sso"): browser flow + admin provider API.
from .auth.sso.router import public_router as sso_public_router, admin_router as sso_admin_router  # noqa: E402
app.include_router(sso_public_router)
app.include_router(sso_admin_router)
# SAML 2.0 SP + SCIM 2.0 provisioning (capability "sso").
from .auth.sso.saml_router import (  # noqa: E402
    saml_public_router,
    saml_admin_router,
    scim_admin_router,
    scim_router,
)
app.include_router(saml_public_router)
app.include_router(saml_admin_router)
app.include_router(scim_admin_router)
app.include_router(scim_router)
# MCP gateway: admin API plus the /mcp endpoints. Must precede the proxy
# catch-all below, which would otherwise swallow POST /mcp.
from .routers.mcp_admin import router as mcp_admin_router, permissions_router as mcp_permissions_router  # noqa: E402
from .mcp.proxy import router as mcp_proxy_router  # noqa: E402
app.include_router(mcp_admin_router)
app.include_router(mcp_permissions_router)
app.include_router(mcp_proxy_router)
# MCP OAuth (M3): discovery, /oauth/*, the consent API and its admin pages.
# Importing oauth_server also installs the /mcp access-token validator.
from .mcp.oauth_server import router as mcp_oauth_router, consent_router as mcp_consent_router  # noqa: E402
from .routers.mcp_oauth_admin import (  # noqa: E402
    clients_router as mcp_clients_router,
    grants_router as mcp_grants_router,
    me_router as mcp_me_router,
)
app.include_router(mcp_oauth_router)
app.include_router(mcp_consent_router)
app.include_router(mcp_clients_router)
app.include_router(mcp_grants_router)
app.include_router(mcp_me_router)
# MCP upstream accounts (M4): per-user oauth_user connect / callback / disconnect.
from .routers.mcp_upstream_accounts import (  # noqa: E402
    auth_router as mcp_upstream_auth_router,
    me_router as mcp_upstream_me_router,
)
app.include_router(mcp_upstream_auth_router)
app.include_router(mcp_upstream_me_router)

app.mount("/static", StaticFiles(directory=str(pathlib.Path(__file__).resolve().parent / "static")), name="static")

# Health and favicon MUST be registered before the proxy catch-all /{path:path}
@app.get("/health")
async def health_check() -> dict:
    """Informational status. Always 200, with ``database: down`` when the DB is unreachable.

    Probes that must fail on a DB outage belong on ``/health/ready``.
    """
    from sqlalchemy import text
    from .database import _async_session

    db_ok = True
    try:
        async with _async_session() as session:
            await asyncio.wait_for(session.execute(text("SELECT 1")), timeout=_HEALTH_CHECK_TIMEOUT_S)
    except Exception:
        db_ok = False

    status = "ok" if db_ok else "degraded"
    return {"status": status, "service": "llm-gateway", "database": "up" if db_ok else "down"}


_HEALTH_CHECK_TIMEOUT_S = 2.0


@app.get("/health/startup")
async def health_startup() -> dict:
    """Kubernetes startup probe: confirms the application process is serving."""
    return {"status": "ok", "probe": "startup"}


@app.get("/health/live")
async def health_live() -> dict:
    """Kubernetes liveness probe: stays 200 even during DB/Redis outages."""
    return {"status": "ok", "probe": "live"}


@app.get("/health/ready")
async def health_ready() -> Response:
    """Kubernetes readiness probe: verifies DB (and optional Redis) connectivity."""
    from fastapi.responses import JSONResponse
    from sqlalchemy import text
    from .database import _async_session

    checks: dict[str, dict[str, str]] = {}

    db_ok = True
    try:
        async with _async_session() as session:
            await asyncio.wait_for(
                session.execute(text("SELECT 1")),
                timeout=_HEALTH_CHECK_TIMEOUT_S,
            )
        checks["database"] = {"status": "up"}
    except Exception as exc:
        db_ok = False
        checks["database"] = {"status": "down", "error": type(exc).__name__}

    redis_ok = True
    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        client = None
        try:
            import redis.asyncio as aioredis  # type: ignore[import-untyped]

            client = aioredis.from_url(
                redis_url,
                socket_connect_timeout=_HEALTH_CHECK_TIMEOUT_S,
                socket_timeout=_HEALTH_CHECK_TIMEOUT_S,
            )
            await asyncio.wait_for(client.ping(), timeout=_HEALTH_CHECK_TIMEOUT_S)
            checks["redis"] = {"status": "up"}
        except Exception as exc:
            redis_ok = False
            checks["redis"] = {"status": "down", "error": type(exc).__name__}
        finally:
            if client is not None:
                try:
                    aclose = getattr(client, "aclose", None)
                    if aclose is not None:
                        await aclose()
                    else:
                        await client.close()
                except Exception:
                    pass
    else:
        checks["redis"] = {"status": "skipped"}

    # Informational: a crashed loop is restarted in-process, so it must not pull
    # the replica out of rotation.
    from .background import supervisor

    failing = supervisor.failing()
    if failing:
        checks["background_loops"] = {"status": "restarting", "loops": ", ".join(failing)}

    ready = db_ok and redis_ok
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ok" if ready else "not_ready",
            "probe": "ready",
            "checks": checks,
        },
    )

@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon_ico() -> Response:
    from fastapi.responses import FileResponse
    logo_path = os.path.join(os.path.dirname(__file__), "static", "img", "logo.png")
    if os.path.exists(logo_path):
        return FileResponse(logo_path, media_type="image/png")
    return Response(status_code=204)

# Observability: /metrics (Prometheus pull) and the admin live/GPU API. Both optional at import
# so a missing optional package never stops the gateway from booting.
# Prometheus pull scraping is intentionally NEVER license-gated: /metrics above,
# plus the gateway-metrics card in the integrations UI (see observability/api.py).
from .licensing.gate import require_any_gate as _require_any_gate_obs  # noqa: E402
from .observability.export.prometheus import router as metrics_router  # noqa: E402

app.include_router(metrics_router)
try:
    from .observability.api import router as observability_router
    # Community gets the live-only subset (observability_live); the Pro-only routes carry their
    # own Depends(require_gate("observability")) in observability/api.py.
    app.include_router(
        observability_router,
        dependencies=[Depends(_require_any_gate_obs("observability", "observability_live"))],
    )
    from .observability.ingest import router as ingest_router
    app.include_router(
        ingest_router,
        dependencies=[Depends(_require_any_gate_obs("observability", "observability_live"))],
    )
except ImportError as exc:
    logging.getLogger(__name__).warning("observability admin API unavailable: %s", exc)

# Proxy catch-all routes last — they match /{path:path}
app.include_router(v2_proxy_router)
app.include_router(proxy_router)


