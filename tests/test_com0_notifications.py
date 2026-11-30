"""Com0 notification provider: config resolution, alert dispatch, inbox proxy, admin API."""
import json
from types import SimpleNamespace

import pytest

from llm_gateway.services import com0_service


BASE = "https://com0.test"


def _cfg(**over):
    cfg = {
        "COM0_ENABLED": "true", "COM0_BASE_URL": BASE, "COM0_PROJECT_ID": "proj_1",
        "COM0_ALERT_CHANNEL": "EMAIL", "COM0_ALERT_RECIPIENTS": "ops@corp.com",
        "COM0_INBOX_WORKFLOW": "", "COM0_SENDER": "alerts@corp.com",
        "api_key": "com0_live_abc123",
    }
    cfg.update(over)
    return cfg


@pytest.fixture
def calls():
    return []


@pytest.fixture
def mock_http(monkeypatch, calls):
    """Replace com0's _request with a recorder returning canned responses."""
    responses = []

    def set_responses(*rs):
        responses.clear()
        responses.extend(rs)

    async def fake_request(cfg, method, path, *, body=None, bearer=None,
                           idempotency=None, timeout=10.0):
        calls.append({"method": method, "path": path, "body": body,
                      "bearer": bearer, "idempotency": idempotency})
        if responses:
            r = responses.pop(0)
            return r if isinstance(r, tuple) else (200, {})
        return 200, {"id": "msg_1", "status": "QUEUED"}

    monkeypatch.setattr(com0_service, "_request", fake_request)
    return SimpleNamespace(calls=calls, set_responses=set_responses, responses=responses)


@pytest.fixture
def fixed_settings(monkeypatch):
    async def fake_settings():
        return _cfg()

    monkeypatch.setattr(com0_service, "_settings", fake_settings)


# -- config resolution -------------------------------------------------------

def test_public_config_never_exposes_key():
    pub = com0_service.public_config(_cfg())
    assert "com0_live_abc123" not in json.dumps(pub)
    assert pub["has_api_key"] and pub["configured"] and pub["enabled"]


def test_not_configured_without_key():
    assert not com0_service.is_configured(_cfg(api_key=""))


def test_disabled_flag_blocks_dispatch():
    assert not com0_service.is_configured(_cfg(COM0_ENABLED="false"))


def test_key_shape_validated_on_save():
    import asyncio

    with pytest.raises(com0_service.Com0Error, match="com0_live_ or com0_test_"):
        asyncio.run(com0_service.save_settings(
            enabled=True, base_url=BASE, project_id="", alert_channel="EMAIL",
            recipients="a@b.c", inbox_workflow="", sender="",
            api_key="sk-not-a-com0-key", clear_api_key=False, updated_by=None))


def test_base_url_shape_validated_on_save():
    import asyncio

    with pytest.raises(com0_service.Com0Error, match="http"):
        asyncio.run(com0_service.save_settings(
            enabled=True, base_url="not-a-url", project_id="", alert_channel="EMAIL",
            recipients="", inbox_workflow="", sender="",
            api_key=None, clear_api_key=False, updated_by=None))


# -- /v1/messages dispatch -----------------------------------------------------

@pytest.mark.anyio
async def test_alert_sends_whitelisted_message_body(fixed_settings, mock_http):
    ok = await com0_service.send_alert({
        "event": "alert_fired", "severity": "critical", "rule": "GPU hot",
        "summary": "GPU 0 at 95C", "target": "gpu0", "incident_id": 7, "value": 95,
    })
    assert ok is True
    (c,) = mock_http.calls
    assert c["method"] == "POST" and c["path"] == "/v1/messages"
    body = c["body"]
    assert body["channel"] == "EMAIL" and body["to"] == "ops@corp.com"
    assert body["from"] == "alerts@corp.com"
    # nested body object with subject+text; flat text would be rejected server-side
    assert body["body"]["text"] == "GPU 0 at 95C"
    assert body["body"]["subject"] == "[CRITICAL] GPU hot"
    assert body["metadata"]["incident_id"] == 7 and body["metadata"]["source"] == "llm-secure-gateway"
    assert set(body) <= {"channel", "to", "from", "body", "metadata"}
    assert c["idempotency"] and c["idempotency"].startswith("gw-alert-")


@pytest.mark.anyio
async def test_disabled_provider_skips_without_calling(fixed_settings, mock_http, monkeypatch):
    async def disabled():
        return _cfg(COM0_ENABLED="false")

    monkeypatch.setattr(com0_service, "_settings", disabled)
    ok = await com0_service.send_alert({"event": "alert_fired", "rule": "x", "summary": "y"})
    assert ok is False
    assert mock_http.calls == []


@pytest.mark.anyio
async def test_http_failure_returns_false_not_raise(fixed_settings, mock_http):
    mock_http.set_responses((400, {"message": ["channel not enabled for project"], "statusCode": 400}))
    ok = await com0_service.send_alert({"event": "alert_fired", "rule": "x", "summary": "y",
                                        "severity": "warning", "incident_id": 3})
    assert ok is False


@pytest.mark.anyio
async def test_409_idempotent_replay_counts_delivered(fixed_settings, mock_http):
    mock_http.set_responses((409, {"message": "replay"}))
    ok = await com0_service.send_alert({"event": "alert_fired", "rule": "x",
                                        "summary": "y", "incident_id": 5})
    assert ok is True


@pytest.mark.anyio
async def test_network_error_swallowed(fixed_settings, monkeypatch):
    async def boom(*a, **k):
        raise com0_service.Com0Error("timed out calling com0")

    monkeypatch.setattr(com0_service, "_request", boom)
    ok = await com0_service.send_alert({"event": "alert_fired", "rule": "x", "summary": "y"})
    assert ok is False


@pytest.mark.anyio
async def test_inbox_workflow_uses_fanout_endpoint(fixed_settings, mock_http, monkeypatch):
    async def wf_settings():
        return _cfg(COM0_ALERT_CHANNEL="IN_APP", COM0_INBOX_WORKFLOW="wf_9",
                    COM0_ALERT_RECIPIENTS="user-a, user-b")

    monkeypatch.setattr(com0_service, "_settings", wf_settings)
    mock_http.set_responses((202, {"notificationId": "n_1", "status": "PENDING"}))
    ok = await com0_service.send_alert({"event": "alert_fired", "severity": "warning",
                                        "rule": "r", "summary": "s", "incident_id": 11})
    assert ok is True
    (c,) = mock_http.calls
    assert c["path"] == "/v1/projects/proj_1/inbox/notifications"
    assert c["body"]["workflowKey"] == "wf_9"
    assert c["body"]["recipients"] == ["user-a", "user-b"]
    assert c["body"]["payload"]["severity"] == "WARNING"


@pytest.mark.anyio
async def test_recipients_required_for_message_channels(fixed_settings, mock_http, monkeypatch):
    async def no_to():
        return _cfg(COM0_ALERT_RECIPIENTS="")

    monkeypatch.setattr(com0_service, "_settings", no_to)
    ok = await com0_service.send_alert({"event": "alert_fired", "rule": "x", "summary": "y"})
    assert ok is False and mock_http.calls == []


# -- test_send contract --------------------------------------------------------

@pytest.mark.anyio
async def test_test_send_requires_key(mock_http, monkeypatch):
    async def no_key():
        return _cfg(api_key="")

    monkeypatch.setattr(com0_service, "_settings", no_key)
    r = await com0_service.test_send({})
    assert r["ok"] is False and r["stage"] == "config"


@pytest.mark.anyio
async def test_test_send_happy_path(fixed_settings, mock_http):
    mock_http.set_responses((200, {"status": "ok"}))  # /health probe
    r = await com0_service.test_send({})
    assert r["ok"] is True and r["stage"] == "http" and "latency_ms" in r
    assert mock_http.calls[0]["path"] == "/health"
    assert mock_http.calls[1]["path"] == "/v1/messages"


@pytest.mark.anyio
async def test_test_send_unreachable_api(fixed_settings, mock_http):
    mock_http.set_responses((404, {"message": "not found"}))
    r = await com0_service.test_send({})
    assert r["ok"] is False and r["stage"] == "network" and r["status_code"] == 404


@pytest.mark.anyio
async def test_test_send_inapp_needs_workflow(mock_http, monkeypatch):
    async def inapp():
        return _cfg(COM0_ALERT_CHANNEL="IN_APP", COM0_INBOX_WORKFLOW="")

    monkeypatch.setattr(com0_service, "_settings", inapp)
    mock_http.set_responses((200, {}))
    r = await com0_service.test_send({})
    assert r["ok"] is False and "workflow" in r["message"]


@pytest.mark.anyio
async def test_test_send_never_leaks_key(fixed_settings, mock_http):
    mock_http.set_responses((200, {}), (401, {"message": "invalid api_key com0_live_abc123"}))
    r = await com0_service.test_send({})
    assert "com0_live_abc123" not in json.dumps(r)


# -- subscriber tokens / inbox proxy -------------------------------------------

@pytest.mark.anyio
async def test_subscriber_token_cached(fixed_settings, mock_http):
    com0_service._TOKEN_CACHE.clear()
    mock_http.set_responses((200, {"token": "jwt-1", "expiresAt": "2099-01-01T00:00:00Z"}))
    t1 = await com0_service._subscriber_token(_cfg(), "gw-admin@corp")
    t2 = await com0_service._subscriber_token(_cfg(), "gw-admin@corp")
    assert t1 == t2 == "jwt-1"
    assert len(mock_http.calls) == 1  # second call served from cache
    assert mock_http.calls[0]["path"] == "/v1/projects/proj_1/inbox/subscriber-tokens"
    com0_service._TOKEN_CACHE.clear()


@pytest.mark.anyio
async def test_subscriber_token_expiry_parses(fixed_settings, mock_http):
    from datetime import datetime, timedelta, timezone

    com0_service._TOKEN_CACHE.clear()
    exp = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    mock_http.set_responses((201, {"token": "jwt-2", "expiresAt": exp}))
    t = await com0_service._subscriber_token(_cfg(), "gw-x")
    assert t == "jwt-2"
    assert com0_service._TOKEN_CACHE["gw-x"][1] - __import__("time").monotonic() < 3300
    com0_service._TOKEN_CACHE.clear()


@pytest.mark.anyio
async def test_inbox_list_uses_subscriber_jwt(fixed_settings, mock_http):
    com0_service._TOKEN_CACHE.clear()
    mock_http.set_responses(
        (200, {"token": "jwt-1", "expiresAt": "2099-01-01T00:00:00Z"}),
        (200, {"data": [{"id": "n1", "subject": "GPU hot", "createdAt": "2026-01-01T00:00:00Z"}]}),
        (200, {"total": 3, "unread": 1, "unseen": 2}),
    )
    user = SimpleNamespace(email="admin@corp")
    data = await com0_service.inbox_list(user, limit=25)
    assert data["configured"] is True
    assert data["items"][0]["id"] == "n1"
    assert data["counts"] == {"total": 3, "unread": 1, "unseen": 2}
    feed = mock_http.calls[1]
    assert feed["bearer"] == "Bearer jwt-1"
    assert "/v1/inbox/notifications" in feed["path"]
    com0_service._TOKEN_CACHE.clear()


@pytest.mark.anyio
async def test_inbox_id_sanitized(fixed_settings, mock_http):
    com0_service._TOKEN_CACHE.clear()
    mock_http.set_responses(
        (200, {"token": "jwt-1", "expiresAt": "2099-01-01T00:00:00Z"}),
        (204, {}),
    )
    user = SimpleNamespace(email="admin@corp")
    await com0_service.inbox_op(user, "n1/../admin", "read")
    assert "../" not in mock_http.calls[1]["path"]
    assert mock_http.calls[1]["path"].endswith("/read")
    com0_service._TOKEN_CACHE.clear()


# -- alert channel validation & admin API --------------------------------------

def test_com0_channel_accepted_by_rule_validator():
    from llm_gateway.routers.alerts import _VALID_CHANNEL_RE_MARKS

    assert "com0" in _VALID_CHANNEL_RE_MARKS


@pytest.mark.anyio
async def test_notify_deliver_routes_com0_channel(monkeypatch):
    from llm_gateway.alerts import notify
    from llm_gateway.models import AlertIncident

    seen = []

    async def fake_send(payload):
        seen.append(payload)
        return True

    monkeypatch.setattr(com0_service, "send_alert", fake_send)
    inc = AlertIncident(rule_id="r1", rule_name="GPU hot", metric="gpu_temp", target="gpu0",
                        severity="critical", value=95, summary="GPU 0 at 95C", state="firing")
    ok = await notify._deliver(inc, ["com0"], "fired")
    assert ok is True and len(seen) == 1 and seen[0]["rule"] == "GPU hot"


@pytest.mark.anyio
async def test_notify_false_when_com0_not_configured(monkeypatch):
    from llm_gateway.alerts import notify
    from llm_gateway.models import AlertIncident

    async def fake_send(payload):
        return False

    monkeypatch.setattr(com0_service, "send_alert", fake_send)
    inc = AlertIncident(rule_id="r1", rule_name="r", metric="m", target="t",
                        severity="info", value=1, summary="s", state="firing")
    assert await notify._deliver(inc, ["com0"], "fired") is False


def _db_ctx(monkeypatch, db_session):
    import llm_gateway.database as database

    class _Ctx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(database, "get_session_context", lambda: _Ctx())


@pytest.mark.anyio
async def test_admin_api_get_config_no_secret(client):
    res = await client.get("/admin/notifications/com0")
    assert res.status_code == 200
    body = res.json()
    assert "api_key" not in body  # only has_api_key is exposed, never the key itself
    assert set(body) >= {"enabled", "configured", "has_api_key", "base_url", "channels"}


@pytest.mark.anyio
async def test_admin_api_save_and_roundtrip(client, monkeypatch, db_session):
    _db_ctx(monkeypatch, db_session)
    res = await client.put("/admin/notifications/com0", json={
        "enabled": True, "base_url": "https://com0.test", "project_id": "proj_x",
        "alert_channel": "sms", "recipients": "+91000", "inbox_workflow": "",
        "sender": "", "api_key": "com0_test_zzz",
    }, headers={"x-csrf-token": "test-csrf-token"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["enabled"] and body["configured"] and body["alert_channel"] == "SMS"
    assert "com0_test_zzz" not in json.dumps(body)

    res = await client.get("/admin/notifications/com0")
    assert res.json()["alert_channel"] == "SMS" and res.json()["has_api_key"]

    # blank api_key on next save keeps the stored key
    res = await client.put("/admin/notifications/com0", json={
        "enabled": True, "base_url": "", "project_id": "proj_x", "alert_channel": "sms",
        "recipients": "+91000", "inbox_workflow": "", "sender": "", "api_key": None,
    }, headers={"x-csrf-token": "test-csrf-token"})
    assert res.json()["has_api_key"] is True

    # clear removes it
    res = await client.put("/admin/notifications/com0", json={
        "enabled": True, "base_url": "", "project_id": "proj_x", "alert_channel": "sms",
        "recipients": "+91000", "inbox_workflow": "", "sender": "", "clear_api_key": True,
    }, headers={"x-csrf-token": "test-csrf-token"})
    assert res.json()["has_api_key"] is False


@pytest.mark.anyio
async def test_admin_api_rejects_bad_base_url(client, monkeypatch, db_session):
    _db_ctx(monkeypatch, db_session)
    res = await client.put("/admin/notifications/com0", json={
        "enabled": True, "base_url": "not-a-url", "project_id": "", "alert_channel": "EMAIL",
        "recipients": "", "inbox_workflow": "", "sender": "",
    }, headers={"x-csrf-token": "test-csrf-token"})
    assert res.status_code == 400 and "http(s)" in res.text


@pytest.mark.anyio
async def test_admin_api_rejects_bad_channel(client, monkeypatch, db_session):
    _db_ctx(monkeypatch, db_session)
    res = await client.put("/admin/notifications/com0", json={
        "enabled": True, "base_url": "", "project_id": "", "alert_channel": "CARRIER_PIGEON",
        "recipients": "", "inbox_workflow": "", "sender": "",
    }, headers={"x-csrf-token": "test-csrf-token"})
    assert res.status_code == 400 and "channel" in res.text.lower()


@pytest.mark.anyio
async def test_test_alert_endpoint_accepts_com0(client, monkeypatch):
    async def fake_alert(payload):
        return True

    monkeypatch.setattr(com0_service, "send_alert", fake_alert)
    res = await client.post("/admin/alerts/test-alert", json={"channel": "com0"},
                            headers={"x-csrf-token": "test-csrf-token"})
    assert res.status_code == 200 and res.json()["ok"] is True
