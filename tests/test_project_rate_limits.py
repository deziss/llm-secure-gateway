"""Rate limits resolve key → project → gateway default, and the project tier is shared.

Covers what 2.9.0 adds: project-wide RPM/TPM/concurrency on the Owner row, the
gateway defaults that replace the hardcoded 60 RPM, and the shared project
bucket that stops a project spreading load across its keys.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from llm_gateway import proxy_helpers
from llm_gateway.rate_limit import LocalRateLimiter
from llm_gateway.services import limits_service
from llm_gateway.services.limits_service import EffectiveLimits


def _mock_request(rpm=None, tpm=None, conc=None, key_hash="key-1", owner_id="proj-1"):
    req = MagicMock()
    req.state = MagicMock(spec=["user", "spend_hold", "concurrency_acquired", "concurrency_key"])
    req.state.user = SimpleNamespace(
        key_hash=key_hash,
        owner_id=owner_id,
        rate_limit_rpm=rpm,
        rate_limit_tpm=tpm,
        max_concurrency=conc,
    )
    req.state.spend_hold = None
    req.state.concurrency_acquired = False
    req.state.concurrency_key = None
    return req


@pytest.fixture
def limiter(monkeypatch):
    """A real in-process limiter in place of the import-time singleton."""
    lim = LocalRateLimiter()
    monkeypatch.setattr(proxy_helpers, "get_rate_limiter", lambda: lim)
    return lim


@pytest.fixture
def defaults():
    """Pin the gateway tier so tests don't depend on SystemSetting or env."""

    async def _fake(session=None):
        return EffectiveLimits(rpm=60, tpm=0, concurrency=0)

    return _fake


@pytest.fixture
def no_project(monkeypatch):
    async def _none(owner_id, session=None):
        return None

    monkeypatch.setattr(limits_service, "project_only_limits", _none)


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------
class TestResolution:
    @pytest.mark.asyncio
    async def test_unset_inherits_the_gateway_default(self, monkeypatch):
        async def _d(session=None):
            return EffectiveLimits(rpm=60, tpm=0, concurrency=0)

        async def _o(owner_id, session=None):
            return None

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "owner_limits", _o)
        got = await limits_service.resolve_key_limits("p1", SimpleNamespace())
        assert (got.rpm, got.tpm, got.concurrency) == (60, 0, 0)

    @pytest.mark.asyncio
    async def test_key_beats_project_beats_default(self, monkeypatch):
        async def _d(session=None):
            return EffectiveLimits(rpm=60, tpm=0, concurrency=0)

        async def _o(owner_id, session=None):
            return (500, 900_000, 20)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "owner_limits", _o)

        # Own value wins when set...
        key = SimpleNamespace(rate_limit_rpm=100, rate_limit_tpm=50_000, max_concurrency=2)
        got = await limits_service.resolve_key_limits("p1", key)
        assert (got.rpm, got.tpm, got.concurrency) == (100, 50_000, 2)

        # ...the project's when not...
        got = await limits_service.resolve_key_limits("p1", SimpleNamespace())
        assert (got.rpm, got.tpm, got.concurrency) == (500, 900_000, 20)

    @pytest.mark.asyncio
    async def test_zero_means_unlimited_at_every_tier(self, monkeypatch):
        async def _d(session=None):
            return EffectiveLimits(rpm=60, tpm=1000, concurrency=5)

        async def _o(owner_id, session=None):
            return (0, 0, 0)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "owner_limits", _o)

        # Project asks for unlimited (0), which beats the default.
        got = await limits_service.resolve_key_limits("p1", SimpleNamespace())
        assert (got.rpm, got.tpm, got.concurrency) == (0, 0, 0)

        # A key's own 0 also means unlimited, not "fall through to the project".
        key = SimpleNamespace(rate_limit_rpm=0, rate_limit_tpm=None, max_concurrency=None)
        got = await limits_service.resolve_key_limits("p1", key)
        assert got.rpm == 0

    @pytest.mark.asyncio
    async def test_default_used_when_project_rows_are_null(self, monkeypatch):
        async def _d(session=None):
            return EffectiveLimits(rpm=300, tpm=0, concurrency=0)

        async def _o(owner_id, session=None):
            return (None, None, None)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "owner_limits", _o)
        got = await limits_service.resolve_key_limits("p1", SimpleNamespace())
        assert got.rpm == 300

    @pytest.mark.asyncio
    async def test_project_only_limits_none_when_nothing_set(self, monkeypatch):
        async def _o(owner_id, session=None):
            return (None, None, None)

        monkeypatch.setattr(limits_service, "owner_limits", _o)
        assert await limits_service.project_only_limits("p1") is None
        assert await limits_service.project_only_limits(None) is None

    @pytest.mark.asyncio
    async def test_project_only_limits_reports_the_positive_tiers(self, monkeypatch):
        async def _o(owner_id, session=None):
            return (1200, 0, None)

        monkeypatch.setattr(limits_service, "owner_limits", _o)
        got = await limits_service.project_only_limits("p1")
        assert got is not None and got.rpm == 1200 and got.tpm == 0 and got.concurrency == 0


# ---------------------------------------------------------------------------
# Enforcement
# ---------------------------------------------------------------------------
class TestEnforcement:
    @pytest.mark.asyncio
    async def test_no_limits_at_all_admits_everything(self, monkeypatch, limiter, defaults, no_project):
        req = _mock_request()
        monkeypatch.setattr(limits_service, "global_defaults", defaults)
        for _ in range(60):
            await proxy_helpers.apply_rate_limit(req)

    @pytest.mark.asyncio
    async def test_project_rpm_blocks_after_its_own_ceiling(self, monkeypatch, limiter):
        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=0)  # key: unlimited

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=3, tpm=0, concurrency=0)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        from fastapi import HTTPException

        for _ in range(3):
            await proxy_helpers.apply_rate_limit(_mock_request())
        with pytest.raises(HTTPException) as exc:
            await proxy_helpers.apply_rate_limit(_mock_request())
        assert exc.value.status_code == 429
        assert "Project" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_project_cap_is_shared_across_a_projects_keys(self, monkeypatch, limiter):
        """Two keys of one project together cannot pass the project ceiling."""
        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=0)

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=2, tpm=0, concurrency=0)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        from fastapi import HTTPException

        await proxy_helpers.apply_rate_limit(_mock_request(key_hash="k1"))
        await proxy_helpers.apply_rate_limit(_mock_request(key_hash="k2"))
        with pytest.raises(HTTPException):
            await proxy_helpers.apply_rate_limit(_mock_request(key_hash="k3"))

    @pytest.mark.asyncio
    async def test_key_rpm_still_applies_below_the_project(self, monkeypatch, limiter):
        async def _d(session=None):
            return EffectiveLimits(rpm=60, tpm=0, concurrency=0)

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=1000, tpm=0, concurrency=0)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        from fastapi import HTTPException

        req = _mock_request(rpm=2)
        await proxy_helpers.apply_rate_limit(req)
        await proxy_helpers.apply_rate_limit(req)
        with pytest.raises(HTTPException) as exc:
            await proxy_helpers.apply_rate_limit(req)
        assert "API key" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_project_concurrency_releases_the_key_slot_when_full(self, monkeypatch, limiter):
        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=2)  # key: 2 slots

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=1)  # project: 1 slot

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        from fastapi import HTTPException

        # Fill the project's single slot with something already in flight.
        assert await limiter.acquire_concurrency_async("owner:proj-1", 1) == (True, 1)

        req = _mock_request()
        with pytest.raises(HTTPException):
            # The project tier is tried after the key tier took a slot; that slot
            # must come back or the key loses capacity for a whole minute.
            await proxy_helpers.apply_rate_limit(req)
        assert limiter._concurrency.get("key-1", 0) == 0
        assert getattr(req.state, "concurrency_acquired", False) is False

    @pytest.mark.asyncio
    async def test_both_concurrency_slots_release(self, monkeypatch, limiter):
        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=4)

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=4)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        req = _mock_request()
        await proxy_helpers.apply_rate_limit(req)
        assert limiter._concurrency.get("key-1") == 1
        assert limiter._concurrency.get("owner:proj-1") == 1

        await proxy_helpers.release_rate_limit_concurrency(req)
        assert limiter._concurrency.get("key-1", 0) == 0
        assert limiter._concurrency.get("owner:proj-1", 0) == 0

    @pytest.mark.asyncio
    async def test_release_is_idempotent(self, monkeypatch, limiter):
        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=4)

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=4)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        req = _mock_request()
        await proxy_helpers.apply_rate_limit(req)
        await proxy_helpers.release_rate_limit_concurrency(req)
        await proxy_helpers.release_rate_limit_concurrency(req)  # handler + response both fire
        assert limiter._concurrency.get("key-1", 0) == 0
        assert limiter._concurrency.get("owner:proj-1", 0) == 0

    @pytest.mark.asyncio
    async def test_project_tpm_counts_the_same_tokens_as_its_keys(self, monkeypatch, limiter):
        from fastapi import HTTPException

        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=0)

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=0, tpm=500, concurrency=0)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        req = _mock_request(key_hash="k1")
        await proxy_helpers.apply_rate_limit(req)
        await proxy_helpers.record_request_tokens(req, 600)  # one reply blows the shared window

        with pytest.raises(HTTPException) as exc:
            await proxy_helpers.apply_rate_limit(_mock_request(key_hash="k2"))
        assert "Project" in str(exc.value.detail)
        # The key that spent them is not itself capped, so this is the project's refusal.
        assert limiter._token_records["owner:proj-1"]

    @pytest.mark.asyncio
    async def test_ui_user_gets_project_limits_but_no_key_bucket(self, monkeypatch, limiter):
        """A logged-in UI session has no key limits, but a project cap still counts it."""
        from fastapi import HTTPException

        async def _d(session=None):
            return EffectiveLimits(rpm=60, tpm=0, concurrency=0)

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=1, tpm=0, concurrency=0)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        req = _mock_request()
        req.state.user = SimpleNamespace(id=7, role="viewer", is_superuser=False)
        await proxy_helpers.apply_rate_limit(req)
        with pytest.raises(HTTPException):
            await proxy_helpers.apply_rate_limit(req)


# ---------------------------------------------------------------------------
# Limiter refund (project refusal must not eat the key's own allowance)
# ---------------------------------------------------------------------------
class TestRefund:
    @pytest.mark.asyncio
    async def test_local_refund_returns_the_token(self):
        lim = LocalRateLimiter()
        assert lim.check_rate_limit("k", 2)[0] is True
        assert lim.check_rate_limit("k", 2)[0] is True
        assert lim.check_rate_limit("k", 2)[0] is False
        lim.refund_rate_limit("k")
        assert lim.check_rate_limit("k", 2)[0] is True

    @pytest.mark.asyncio
    async def test_project_refusal_refunds_the_key_bucket(self, monkeypatch, limiter):
        async def _d(session=None):
            return EffectiveLimits(rpm=3, tpm=0, concurrency=0)

        async def _p(owner_id, session=None):
            return EffectiveLimits(rpm=1, tpm=0, concurrency=0)

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        from fastapi import HTTPException

        await proxy_helpers.apply_rate_limit(_mock_request())     # key pays, project accepts
        with pytest.raises(HTTPException):                        # project is full
            await proxy_helpers.apply_rate_limit(_mock_request())
        # The refused request must not have cost the key anything: it spent its
        # first request normally and got the second one back, leaving 2 of 3.
        assert 1.9 <= limiter._buckets["key-1"][0] <= 2.1


# ---------------------------------------------------------------------------
# The v2 routes had apply_rate_limit without any release (proxy.py releases at
# ~35 sites; v2_proxy had none), so a concurrency cap there leaked a slot per
# request for an hour. The decorator pairs them up.
# ---------------------------------------------------------------------------
class TestReleaseDecorator:
    @staticmethod
    def _app_for(handler, limiter, key_hash="key-1"):
        """Mount the handler as a route whose request carries an authed API key."""
        from fastapi import FastAPI, Request
        from httpx import ASGITransport, AsyncClient

        app = FastAPI()

        async def route(request: Request):
            request.state.user = SimpleNamespace(
                key_hash=key_hash, owner_id="proj-1",
                rate_limit_rpm=None, rate_limit_tpm=None, max_concurrency=None,
            )
            return await handler(request)

        app.get("/x")(proxy_helpers.release_rate_limit_on_completion(route))
        return app, AsyncClient

    @pytest.mark.asyncio
    async def test_json_response_releases_after_the_reply(self, monkeypatch, limiter):
        from fastapi.responses import JSONResponse

        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=1)

        async def _p(owner_id, session=None):
            return None

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        seen = {}

        async def handler(request):
            await proxy_helpers.apply_rate_limit(request)
            # Held while the handler works — that is what the cap is for.
            seen["during"] = limiter._concurrency.get("key-1", 0)
            return JSONResponse({"ok": True})

        app, AsyncClient = self._app_for(handler, limiter)
        from httpx import ASGITransport

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://g") as ac:
            r = await ac.get("/x")
            assert r.status_code == 200
        assert seen["during"] == 1
        assert limiter._concurrency.get("key-1", 0) == 0

    @pytest.mark.asyncio
    async def test_plain_dict_response_releases_too(self, monkeypatch, limiter):
        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=1)

        async def _p(owner_id, session=None):
            return None

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        async def handler(request):
            await proxy_helpers.apply_rate_limit(request)
            return {"object": "list", "data": []}

        app, AsyncClient = self._app_for(handler, limiter)
        from httpx import ASGITransport

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://g") as ac:
            r = await ac.get("/x")
        assert r.status_code == 200 and r.json()["object"] == "list"
        assert limiter._concurrency.get("key-1", 0) == 0

    @pytest.mark.asyncio
    async def test_error_releases_the_slot(self, monkeypatch, limiter):
        from fastapi import HTTPException

        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=1)

        async def _p(owner_id, session=None):
            return None

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        async def handler(request):
            await proxy_helpers.apply_rate_limit(request)
            raise HTTPException(status_code=502, detail="upstream down")

        app, AsyncClient = self._app_for(handler, limiter)
        from httpx import ASGITransport

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://g") as ac:
            r = await ac.get("/x")
        assert r.status_code == 502
        assert limiter._concurrency.get("key-1", 0) == 0

    @pytest.mark.asyncio
    async def test_streamed_response_holds_the_slot_until_the_body_ends(
        self, monkeypatch, limiter
    ):
        from fastapi.responses import StreamingResponse

        async def _d(session=None):
            return EffectiveLimits(rpm=0, tpm=0, concurrency=1)

        async def _p(owner_id, session=None):
            return None

        monkeypatch.setattr(limits_service, "global_defaults", _d)
        monkeypatch.setattr(limits_service, "project_only_limits", _p)

        held = {}

        async def gen():
            # Still in flight mid-stream, so the slot must still be taken.
            held["mid"] = limiter._concurrency.get("key-1", 0)
            yield b"data: one\n\n"
            yield b"data: [DONE]\n\n"

        async def handler(request):
            await proxy_helpers.apply_rate_limit(request)
            return StreamingResponse(gen(), media_type="text/event-stream")

        app, AsyncClient = self._app_for(handler, limiter)
        from httpx import ASGITransport

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://g") as ac:
            r = await ac.get("/x")
            assert r.status_code == 200
        assert held["mid"] == 1
        assert limiter._concurrency.get("key-1", 0) == 0
