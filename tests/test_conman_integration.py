"""Tests for optional Conman infrastructure & Kubernetes-scope integration."""

from __future__ import annotations

import json
import logging
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel

from llm_gateway.audit import AuditLogger
from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.middleware import CSRFMiddleware
from llm_gateway.models import SystemSetting
from llm_gateway.routers import conman as conman_router
from llm_gateway.services import conman_client
from llm_gateway.services.conman_client import ConmanError

CSRF_COOKIE = {"csrf_token": "test-csrf-token"}
CSRF_HEADER = {"x-csrf-token": "test-csrf-token"}


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(json.loads(record.getMessage()))


@pytest.fixture(autouse=True)
def _clean_conman_env(monkeypatch):
    conman_client.clear_runtime_config_cache()
    for var in (
        "CONMAN_URL",
        "CONMAN_API_KEY",
        "CONMAN_MASTER_KEY",
        "CONMAN_TIMEOUT_S",
        "CONMAN_AUTO_REMEDIATE_ENABLED",
        "CONMAN_REMEDIATE_COOLDOWN_S",
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    conman_client.clear_runtime_config_cache()


def _build_app(
    role: Role | None = Role.ADMIN,
    *,
    db_session: AsyncSession | None = None,
    with_csrf: bool = True,
) -> FastAPI:
    app = FastAPI()
    if with_csrf:
        app.add_middleware(CSRFMiddleware)
    app.include_router(conman_router.router)

    if role is not None:
        user = SimpleNamespace(
            id=uuid.uuid4(),
            email=f"{role.value.lower()}@test.local",
            role=role,
            is_superuser=(role == Role.ADMIN),
            is_active=True,
            is_verified=True,
        )
        app.dependency_overrides[current_active_user] = lambda: user
    if db_session is not None:
        async def _override_session():
            yield db_session

        app.dependency_overrides[get_session] = _override_session

    return app


# ── 1. Unconfigured / inert mode ────────────────────────────────────────────


class TestUnconfiguredInert:
    async def test_unconfigured_client_is_inert(self, respx_mock):
        assert conman_client.is_configured() is False

        status = await conman_client.get_status()
        assert status == {"configured": False, "reachable": False}

        fleet = await conman_client.get_fleet_summary()
        assert fleet == {
            "configured": False,
            "agents": [],
            "scopes": [],
            "replica_groups": [],
        }

        with pytest.raises(ConmanError) as exc_info:
            await conman_client.list_agent_containers("agent-1")
        assert exc_info.value.status_code == 503

        with pytest.raises(ConmanError) as exc_info:
            await conman_client.kubectl_hints("default/vllm")
        assert exc_info.value.status_code == 503

        with pytest.raises(ConmanError) as exc_info:
            await conman_client.container_action("agent-1", "ctr-1", "restart")
        assert exc_info.value.status_code == 503

        with pytest.raises(ConmanError) as exc_info:
            await conman_client.swarm_scale("cluster-1", "svc-1", 2)
        assert exc_info.value.status_code == 503

        assert len(respx_mock.calls) == 0

    async def test_unconfigured_fleet_and_status_endpoints_return_200(self, respx_mock):
        app = _build_app(Role.MANAGER)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as ac:
            r_fleet = await ac.get("/admin/conman/fleet")
            r_status = await ac.get("/admin/conman/status")

        assert r_fleet.status_code == 200
        assert r_fleet.json() == {
            "configured": False,
            "agents": [],
            "scopes": [],
            "replica_groups": [],
        }
        assert r_status.status_code == 200
        assert r_status.json() == {"configured": False, "reachable": False}
        assert len(respx_mock.calls) == 0


# ── 2. SSRF & URL validation ────────────────────────────────────────────────


class TestSSRFAndSchemeGuard:
    @pytest.mark.parametrize(
        "bad_url",
        [
            "ftp://conman:8080",
            "file:///etc/passwd",
            "gopher://127.0.0.1:8080",
            "javascript:alert(1)",
            "http://169.254.169.254",
            "http://169.254.169.254/latest/meta-data",
            "http://[fd00:ec2::254]",
            "http://metadata.google.internal",
            "https://sub.metadata.google.internal",
            "http://[::ffff:169.254.169.254]",
            "http://0xa9fea9fe",
            "http://user:secret@conman:8080",
            "http://conman:8080/#frag",
        ],
    )
    async def test_rejects_bad_schemes_and_metadata_hosts(
        self, monkeypatch, respx_mock, bad_url
    ):
        monkeypatch.setenv("CONMAN_URL", bad_url)
        with pytest.raises(ConmanError) as exc_info:
            await conman_client.get_status()
        assert exc_info.value.status_code == 400
        assert len(respx_mock.calls) == 0

    @pytest.mark.parametrize(
        "good_url",
        [
            "http://conman:8080",
            "https://conman-server.internal:8443",
            "http://10.0.12.5:8080",
            "http://172.18.0.10:8080",
            "http://192.168.1.42:8080",
        ],
    )
    async def test_allows_docker_service_names_and_rfc1918(
        self, monkeypatch, respx_mock, good_url
    ):
        monkeypatch.setenv("CONMAN_URL", good_url)
        base = good_url.rstrip("/")
        respx_mock.get(f"{base}/api/v1/health").mock(
            return_value=httpx.Response(200, json={"status": "ok"})
        )
        status = await conman_client.get_status()
        assert status == {
            "configured": True,
            "reachable": True,
            "health": {"status": "ok"},
        }


# ── 3. Auth headers & secret-free errors ────────────────────────────────────


class TestAuthHeadersAndRedaction:
    async def test_uses_x_api_key_and_master_key_never_bearer(
        self, monkeypatch, respx_mock
    ):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        monkeypatch.setenv("CONMAN_API_KEY", "cm_live_abc123")
        monkeypatch.setenv("CONMAN_MASTER_KEY", "cm_master_xyz789")

        route = respx_mock.get("http://conman:8080/api/v1/health").mock(
            return_value=httpx.Response(200, json={"status": "healthy"})
        )

        res = await conman_client.get_status()
        assert res["reachable"] is True
        assert route.called
        sent_headers = route.calls[0].request.headers
        assert sent_headers.get("x-api-key") == "cm_live_abc123"
        assert sent_headers.get("x-master-key") == "cm_master_xyz789"
        assert "authorization" not in sent_headers

    async def test_error_messages_strip_secrets(self, monkeypatch, respx_mock):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        monkeypatch.setenv("CONMAN_API_KEY", "cm_secret_key_999")
        monkeypatch.setenv("CONMAN_MASTER_KEY", "cm_master_secret_888")

        respx_mock.get("http://conman:8080/api/v1/agents/a1/containers").mock(
            return_value=httpx.Response(
                500,
                json={
                    "detail": (
                        "bad upstream with cm_secret_key_999 and "
                        "cm_master_secret_888 and Bearer cm_other_tok"
                    )
                },
            )
        )

        with pytest.raises(ConmanError) as exc_info:
            await conman_client.list_agent_containers("a1")

        assert exc_info.value.status_code == 502
        assert "cm_secret_key_999" not in exc_info.value.detail
        assert "cm_master_secret_888" not in exc_info.value.detail
        assert "cm_other_tok" not in exc_info.value.detail

    async def test_upstream_401_does_not_leak_401_or_key(self, monkeypatch, respx_mock):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        monkeypatch.setenv("CONMAN_API_KEY", "cm_bad_key")

        respx_mock.get("http://conman:8080/api/v1/health").mock(
            return_value=httpx.Response(401, json={"detail": "invalid cm_bad_key"})
        )

        with pytest.raises(ConmanError) as exc_info:
            await conman_client.get_status()
        assert exc_info.value.status_code == 502
        assert "cm_bad_key" not in exc_info.value.detail


# ── 4. Fleet summary, containers & kubectl-hints ────────────────────────────


class TestFleetAndKubectlHints:
    async def test_get_fleet_summary_and_kubectl_hints(self, monkeypatch, respx_mock):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        monkeypatch.setenv("CONMAN_API_KEY", "cm_test_key")

        respx_mock.get("http://conman:8080/api/v1/agents").mock(
            return_value=httpx.Response(
                200, json={"agents": [{"id": "node-1", "status": "online"}]}
            )
        )
        respx_mock.get("http://conman:8080/api/v1/scopes").mock(
            return_value=httpx.Response(
                200, json=[{"key": "k8s/prod/llm", "namespace": "llm"}]
            )
        )
        respx_mock.get("http://conman:8080/api/v1/replica-groups").mock(
            return_value=httpx.Response(
                200, json={"replica_groups": [{"id": "rg-1", "desired": 2}]}
            )
        )
        hints_route = respx_mock.get("http://conman:8080/api/v1/scopes/kubectl-hints").mock(
            return_value=httpx.Response(
                200,
                json={
                    "key": "k8s/prod/llm",
                    "commands": ["kubectl logs -n llm deploy/vllm"],
                },
            )
        )

        fleet = await conman_client.get_fleet_summary()
        assert fleet == {
            "configured": True,
            "agents": [{"id": "node-1", "status": "online"}],
            "scopes": [{"key": "k8s/prod/llm", "namespace": "llm"}],
            "replica_groups": [{"id": "rg-1", "desired": 2}],
        }

        hints = await conman_client.kubectl_hints(
            "k8s/prod/llm", pod="vllm-0", workload="vllm"
        )
        assert hints["commands"] == ["kubectl logs -n llm deploy/vllm"]
        assert hints_route.calls[0].request.url.params["key"] == "k8s/prod/llm"
        assert hints_route.calls[0].request.url.params["pod"] == "vllm-0"
        assert hints_route.calls[0].request.url.params["workload"] == "vllm"

    async def test_router_read_endpoints_configured(self, monkeypatch, respx_mock):
        monkeypatch.setenv("CONMAN_URL", "http://10.20.0.5:8080")
        monkeypatch.setenv("CONMAN_API_KEY", "cm_ro_key")

        respx_mock.get("http://10.20.0.5:8080/api/v1/agents").mock(
            return_value=httpx.Response(200, json=[{"id": "ag-1"}])
        )
        respx_mock.get("http://10.20.0.5:8080/api/v1/scopes").mock(
            return_value=httpx.Response(200, json=[{"key": "ns/ai"}])
        )
        respx_mock.get("http://10.20.0.5:8080/api/v1/replica-groups").mock(
            return_value=httpx.Response(200, json=[])
        )
        respx_mock.get("http://10.20.0.5:8080/api/v1/agents/ag-1/containers").mock(
            return_value=httpx.Response(200, json=[{"id": "c-1", "state": "running"}])
        )
        respx_mock.get("http://10.20.0.5:8080/api/v1/scopes/kubectl-hints").mock(
            return_value=httpx.Response(200, json={"commands": ["kubectl get pods -n ai"]})
        )

        app = _build_app(Role.MANAGER)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as ac:
            r_fleet = await ac.get("/admin/conman/fleet")
            r_ctrs = await ac.get("/admin/conman/agents/ag-1/containers")
            r_hints = await ac.get("/admin/conman/scopes/kubectl-hints?key=ns/ai&pod=p1")

        assert r_fleet.status_code == 200
        assert r_fleet.json()["configured"] is True
        assert r_fleet.json()["agents"] == [{"id": "ag-1"}]
        assert r_ctrs.status_code == 200
        assert r_ctrs.json()["containers"] == [{"id": "c-1", "state": "running"}]
        assert r_hints.status_code == 200
        assert r_hints.json()["commands"] == ["kubectl get pods -n ai"]


# ── 5. Admin RBAC, CSRF & audit emission ────────────────────────────────────


class TestRBACCSRFAudit:
    async def test_unauthenticated_returns_401(self, monkeypatch):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as s:
            app = _build_app(None, db_session=s)
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                cookies=CSRF_COOKIE,
            ) as ac:
                r1 = await ac.get("/admin/conman/fleet")
                r2 = await ac.post(
                    "/admin/conman/agents/a1/containers/c1/restart",
                    headers=CSRF_HEADER,
                )
        await engine.dispose()
        assert r1.status_code == 401
        assert r2.status_code == 401

    @pytest.mark.parametrize("role", [Role.VIEWER, Role.DEVELOPER])
    async def test_viewer_and_developer_forbidden_403(self, monkeypatch, role):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        app = _build_app(role)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies=CSRF_COOKIE,
        ) as ac:
            assert (await ac.get("/admin/conman/status")).status_code == 403
            assert (await ac.get("/admin/conman/fleet")).status_code == 403
            assert (await ac.get("/admin/conman/agents/a1/containers")).status_code == 403
            assert (
                await ac.get("/admin/conman/scopes/kubectl-hints?key=k1")
            ).status_code == 403
            assert (
                await ac.post(
                    "/admin/conman/agents/a1/containers/c1/restart",
                    headers=CSRF_HEADER,
                )
            ).status_code == 403

    async def test_manager_can_read_but_cannot_mutate_403(self, monkeypatch, respx_mock):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        respx_mock.get("http://conman:8080/api/v1/health").mock(
            return_value=httpx.Response(200, json={"status": "ok"})
        )

        app = _build_app(Role.MANAGER)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies=CSRF_COOKIE,
        ) as ac:
            r_get = await ac.get("/admin/conman/status")
            r_act = await ac.post(
                "/admin/conman/agents/a1/containers/c1/restart",
                headers=CSRF_HEADER,
            )
            r_scale = await ac.post(
                "/admin/conman/swarm/clusters/cl1/services/s1/scale",
                json={"replicas": 3},
                headers=CSRF_HEADER,
            )

        assert r_get.status_code == 200
        assert r_act.status_code == 403
        assert r_scale.status_code == 403

    async def test_admin_post_requires_csrf_403_without_token(self, monkeypatch, respx_mock):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        app = _build_app(Role.ADMIN, with_csrf=True)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as ac:
            r1 = await ac.post("/admin/conman/agents/a1/containers/c1/restart")
            r2 = await ac.post(
                "/admin/conman/swarm/clusters/cl1/services/s1/scale",
                json={"replicas": 2},
            )
        assert r1.status_code == 403
        assert r2.status_code == 403
        assert len(respx_mock.calls) == 0

    async def test_admin_actions_succeed_and_emit_audit_events(
        self, monkeypatch, respx_mock
    ):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        monkeypatch.setenv("CONMAN_API_KEY", "cm_admin_key")

        act_route = respx_mock.post(
            "http://conman:8080/api/v1/agents/a1/containers/c1/restart"
        ).mock(return_value=httpx.Response(200, json={"ok": True, "action": "restart"}))
        scale_route = respx_mock.post(
            "http://conman:8080/api/v1/swarm/clusters/cl1/services/s1/scale"
        ).mock(return_value=httpx.Response(200, json={"ok": True, "replicas": 4}))

        audit_logger = AuditLogger()
        cap = _CaptureHandler()
        audit_logger._log.addHandler(cap)
        monkeypatch.setattr("llm_gateway.audit.get_audit_logger", lambda: audit_logger)

        app = _build_app(Role.ADMIN, with_csrf=True)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                cookies=CSRF_COOKIE,
            ) as ac:
                r_act = await ac.post(
                    "/admin/conman/agents/a1/containers/c1/restart",
                    headers=CSRF_HEADER,
                )
                r_scale = await ac.post(
                    "/admin/conman/swarm/clusters/cl1/services/s1/scale",
                    json={"replicas": 4},
                    headers=CSRF_HEADER,
                )
                r_bad_act = await ac.post(
                    "/admin/conman/agents/a1/containers/c1/kill",
                    headers=CSRF_HEADER,
                )
                r_bad_scale = await ac.post(
                    "/admin/conman/swarm/clusters/cl1/services/s1/scale",
                    json={"replicas": 101},
                    headers=CSRF_HEADER,
                )
        finally:
            audit_logger._log.removeHandler(cap)

        assert r_act.status_code == 200
        assert r_act.json() == {"ok": True, "action": "restart"}
        assert act_route.called
        assert act_route.calls[0].request.headers.get("x-api-key") == "cm_admin_key"
        assert "authorization" not in act_route.calls[0].request.headers

        assert r_scale.status_code == 200
        assert r_scale.json() == {"ok": True, "replicas": 4}
        assert scale_route.called
        assert json.loads(scale_route.calls[0].request.content) == {"replicas": 4}

        assert r_bad_act.status_code == 400
        assert r_bad_scale.status_code == 422

        events = [(r["event"], r["decision"], r["metadata"]) for r in cap.records]
        assert events[0][0] == "conman.container_action"
        assert events[0][1] == "allow"
        assert events[0][2]["agent_id"] == "a1"
        assert events[0][2]["container_id"] == "c1"
        assert events[0][2]["action"] == "restart"

        assert events[1][0] == "conman.swarm_scale"
        assert events[1][1] == "allow"
        assert events[1][2]["cluster_id"] == "cl1"
        assert events[1][2]["service_id"] == "s1"
        assert events[1][2]["replicas"] == 4

        assert events[2][0] == "conman.container_action"
        assert events[2][1] == "deny"
        assert events[2][2]["action"] == "kill"


class TestConmanPhase2To4:
    async def test_db_config_encrypts_secrets_preserves_masked_and_clears(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: SQLModel.metadata.create_all(c, tables=[SystemSetting.__table__]))

        from sqlalchemy.ext.asyncio import AsyncSession as _AS
        from sqlalchemy.orm import sessionmaker

        maker = sessionmaker(engine, class_=_AS, expire_on_commit=False)
        async with maker() as db:
            app = _build_app(Role.ADMIN, db_session=db, with_csrf=True)
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                cookies=CSRF_COOKIE,
            ) as ac:
                r_bad = await ac.put(
                    "/admin/conman/config",
                    json={"url": "http://169.254.169.254/latest"},
                    headers=CSRF_HEADER,
                )
                assert r_bad.status_code == 400

                r_save = await ac.put(
                    "/admin/conman/config",
                    json={
                        "url": "http://conman:8080",
                        "api_key": "cm_secret_123",
                        "auto_remediate_enabled": True,
                        "remediate_cooldown_s": 120,
                    },
                    headers=CSRF_HEADER,
                )
                assert r_save.status_code == 200
                body = r_save.json()
                assert body["configured"] is True
                assert body["source"] == "db"
                assert body["has_api_key"] is True
                assert body["auto_remediate_enabled"] is True

                row = await db.get(SystemSetting, "CONMAN_API_KEY")
                assert row is not None and row.value.startswith("enc:v1:")

                # Masked placeholder must not overwrite existing secret.
                r_keep = await ac.put(
                    "/admin/conman/config",
                    json={"url": "http://conman:8080", "api_key": "********"},
                    headers=CSRF_HEADER,
                )
                assert r_keep.status_code == 200
                assert conman_client._api_key() == "cm_secret_123"

                r_clr = await ac.put(
                    "/admin/conman/config",
                    json={"clear": True},
                    headers=CSRF_HEADER,
                )
                assert r_clr.status_code == 200
                assert r_clr.json()["configured"] is False
        await engine.dispose()

    async def test_container_logs_stacks_and_k8s_workload_endpoints(self, monkeypatch, respx_mock):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        monkeypatch.setenv("CONMAN_API_KEY", "cm_secret_token")

        respx_mock.get("http://conman:8080/api/v1/agents/a1/containers/c1/logs").mock(
            return_value=httpx.Response(
                200,
                json={"lines": ["started vllm", "leaked cm_secret_token here"]},
            )
        )
        respx_mock.get("http://conman:8080/api/v1/agents/a1/containers/c1").mock(
            return_value=httpx.Response(200, json={"Id": "c1", "State": {"Status": "running"}})
        )
        respx_mock.get("http://conman:8080/api/v1/stacks").mock(
            return_value=httpx.Response(404, json={"detail": "not found"})
        )
        respx_mock.get("http://conman:8080/api/v1/scopes/detail").mock(
            return_value=httpx.Response(200, json={"key": "ns/vllm", "pods": [{"name": "vllm-0", "status": "Running"}]})
        )
        respx_mock.get("http://conman:8080/api/v1/scopes/logs").mock(
            return_value=httpx.Response(200, json={"lines": ["pod ready"]})
        )
        k8s_route = respx_mock.post("http://conman:8080/api/v1/scopes/workloads/scale").mock(
            return_value=httpx.Response(200, json={"ok": True, "replicas": 3})
        )

        app = _build_app(Role.ADMIN, with_csrf=True)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies=CSRF_COOKIE,
        ) as ac:
            r_logs = await ac.get("/admin/conman/agents/a1/containers/c1/logs?tail=50")
            assert r_logs.status_code == 200
            assert r_logs.json()["lines"] == ["started vllm", "leaked [REDACTED] here"]

            r_insp = await ac.get("/admin/conman/agents/a1/containers/c1/inspect")
            assert r_insp.status_code == 200
            assert r_insp.json()["Id"] == "c1"

            # Unsupported stack route degrades gracefully rather than raising 404/500.
            r_stacks = await ac.get("/admin/conman/stacks")
            assert r_stacks.status_code == 200
            assert r_stacks.json() == {"configured": True, "supported": False, "stacks": []}

            r_detail = await ac.get("/admin/conman/scopes/detail?key=ns/vllm")
            assert r_detail.status_code == 200
            assert r_detail.json()["pods"][0]["name"] == "vllm-0"

            r_plogs = await ac.get("/admin/conman/scopes/logs?key=ns/vllm&pod=vllm-0")
            assert r_plogs.status_code == 200
            assert r_plogs.json()["lines"] == ["pod ready"]

            r_k8s = await ac.post(
                "/admin/conman/scopes/workloads/scale",
                json={"key": "ns/vllm", "workload": "vllm-deploy", "replicas": 3},
                headers=CSRF_HEADER,
            )
            assert r_k8s.status_code == 200
            assert k8s_route.called

    async def test_fleet_links_and_guarded_remediation_cooldown(self, monkeypatch, respx_mock):
        monkeypatch.setenv("CONMAN_URL", "http://conman:8080")
        monkeypatch.setenv("CONMAN_REMEDIATE_COOLDOWN_S", "300")

        links = conman_client.match_fleet_targets(
            servers=[{"name": "160", "url": "http://10.7.10.26:13313/v1", "gpu_host": "Neysa160", "models": ["qwen3.8-flash-next"]}],
            gpu_hosts=[{"name": "Neysa160"}],
            fleet={
                "agents": [{"id": "ag-160", "name": "Neysa160"}],
                "scopes": [{"key": "ai/160", "workload": "vllm-160"}],
            },
            agent_containers={"ag-160": [{"id": "ctr-160", "name": "vllm-160-worker"}]},
        )
        assert len(links) == 1
        assert links[0]["agent_id"] == "ag-160"
        assert links[0]["container_id"] == "ctr-160"
        assert links[0]["scope_key"] == "ai/160"

        # Automatic remediation is skipped when CONMAN_AUTO_REMEDIATE_ENABLED is false.
        auto_res = await conman_client.trigger_remediation(
            target_key="160",
            agent_id="ag-160",
            container_id="ctr-160",
            automatic=True,
        )
        assert auto_res == {"executed": False, "skipped_reason": "auto_remediate_disabled"}

        restart_route = respx_mock.post(
            "http://conman:8080/api/v1/agents/ag-160/containers/ctr-160/restart"
        ).mock(return_value=httpx.Response(200, json={"ok": True}))

        app = _build_app(Role.ADMIN, with_csrf=True)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies=CSRF_COOKIE,
        ) as ac:
            r1 = await ac.post(
                "/admin/conman/remediate",
                json={"target_key": "160", "agent_id": "ag-160", "container_id": "ctr-160", "reason": "wedged"},
                headers=CSRF_HEADER,
            )
            assert r1.status_code == 200
            assert r1.json()["executed"] is True
            assert restart_route.call_count == 1

            # Second attempt within cooldown is skipped cleanly without calling Conman.
            r2 = await ac.post(
                "/admin/conman/remediate",
                json={"target_key": "160", "agent_id": "ag-160", "container_id": "ctr-160", "reason": "wedged"},
                headers=CSRF_HEADER,
            )
            assert r2.status_code == 200
            assert r2.json()["executed"] is False
            assert r2.json()["skipped_reason"] == "cooldown_active"
            assert restart_route.call_count == 1
