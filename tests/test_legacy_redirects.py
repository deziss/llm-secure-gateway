"""Old admin-UI URLs keep working: each redirects to its /app route, query intact."""

import pytest

from llm_gateway.routers.ui import LEGACY_REDIRECTS


@pytest.mark.asyncio
@pytest.mark.parametrize("old,new", sorted(LEGACY_REDIRECTS.items()))
async def test_legacy_url_redirects(client, old, new):
    r = await client.get(old, follow_redirects=False)
    assert r.status_code == 302, old
    assert r.headers["location"] == new


@pytest.mark.asyncio
async def test_query_string_survives(client):
    r = await client.get("/auth/reset-password?token=abc.def", follow_redirects=False)
    assert r.headers["location"] == "/app/reset-password?token=abc.def"
    r = await client.get("/auth/login?next=/app/servers", follow_redirects=False)
    assert r.headers["location"] == "/app/login?next=/app/servers"


def test_reset_email_links_to_the_app():
    from pathlib import Path

    import llm_gateway.services.email_service as es

    src = Path(es.__file__).read_text()
    assert "/app/reset-password?token=" in src
    assert "/auth/reset_password" not in src


def test_traces_endpoint_needs_manager():
    """Traces carry prompts' metadata; the endpoint must not be open to every signed-in user."""
    import inspect

    from llm_gateway.observability import api as obs_api

    sig = inspect.signature(obs_api.list_recent_traces)
    assert "user" in sig.parameters
    assert sig.parameters["user"].default.dependency is obs_api.require_manager
