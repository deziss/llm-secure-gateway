"""Com0 notification provider (https://com0.deziss.com).

Outbound alerts and an in-app inbox over plain REST with a shared httpx
client. The `com0` Python SDK is not published to PyPI, and the REST shape is
stable, so we speak the wire directly:

* messages:  ``POST {base}/v1/messages`` with the repo-whitelisted fields
  (``channel,to,from,body,metadata`` + optional idempotency key). ``body`` is
  a nested object (``{"text": ...}``) — flat ``text`` is rejected server-side.
* in-app:    ``POST {base}/v1/projects/{project}/inbox/notifications`` to
  trigger a workflow fan-out, and ``POST .../inbox/subscriber-tokens`` to mint
  a short-lived subscriber JWT we then use (server-side only) to read the
  inbox feed for the *current* gateway admin.

Config lives in SystemSettings (editable from the admin UI, like
``WEBHOOK_URL``) with env fallbacks. The API key is stored Fernet-encrypted
(``enc:v1:``) and is never returned by any API — only ``has_api_key``.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any, Optional

import httpx

logger = logging.getLogger("llm_gateway.services.com0")

DEFAULT_BASE_URL = "https://com0.deziss.com"
_VALID_CHANNELS = ("IN_APP", "EMAIL", "SMS", "WHATSAPP", "PUSH", "VOICE", "RCS")

_SETTING_KEYS = (
    "COM0_ENABLED", "COM0_BASE_URL", "COM0_PROJECT_ID", "COM0_ALERT_CHANNEL",
    "COM0_ALERT_RECIPIENTS", "COM0_INBOX_WORKFLOW", "COM0_SENDER",
)


class Com0Error(Exception):
    """Configuration or upstream error, safe to show to an admin (redacted)."""


def _encrypt(value: str) -> str:
    from .secret_crypto import encrypt_secret

    return encrypt_secret(value)


def _decrypt(value: str) -> str:
    from .secret_crypto import decrypt_secret

    try:
        return decrypt_secret(value or "")
    except Exception:
        logger.warning("com0: stored API key could not be decrypted (encryption key changed?)")
        return ""


async def _settings() -> dict[str, str]:
    """Resolve effective config: SystemSettings rows win over env fallbacks."""
    from ..database import get_session_context
    from . import get_config_service

    out: dict[str, str] = {k: "" for k in _SETTING_KEYS}
    try:
        async with get_session_context() as session:
            svc = get_config_service()
            for key in _SETTING_KEYS:
                out[key] = (await svc.get_setting(session, key, "") or "").strip()
            stored_key = (await svc.get_setting(session, "COM0_API_KEY_ENC", "") or "").strip()
    except Exception as exc:  # settings table unavailable ⇒ env-only
        logger.debug("com0: settings read failed (%s); using env only", exc)
        stored_key = ""

    env = {
        "COM0_ENABLED": os.getenv("COM0_ENABLED", "false"),
        "COM0_BASE_URL": os.getenv("COM0_BASE_URL", ""),
        "COM0_PROJECT_ID": os.getenv("COM0_PROJECT_ID", ""),
        "COM0_ALERT_CHANNEL": os.getenv("COM0_ALERT_CHANNEL", ""),
        "COM0_ALERT_RECIPIENTS": os.getenv("COM0_ALERT_RECIPIENTS", ""),
        "COM0_INBOX_WORKFLOW": os.getenv("COM0_INBOX_WORKFLOW", ""),
        "COM0_SENDER": os.getenv("COM0_SENDER", ""),
    }
    cfg = {k: (v or env.get(k, "")).strip() for k, v in out.items()}
    cfg["COM0_BASE_URL"] = (cfg["COM0_BASE_URL"] or DEFAULT_BASE_URL).rstrip("/")
    cfg["COM0_ALERT_CHANNEL"] = (cfg["COM0_ALERT_CHANNEL"] or "IN_APP").upper()
    cfg["COM0_ENABLED"] = (cfg["COM0_ENABLED"] or "false")
    cfg["api_key"] = _decrypt(stored_key) or os.getenv("COM0_API_KEY", "").strip()
    return cfg


def is_enabled(cfg: dict[str, str]) -> bool:
    return str(cfg.get("COM0_ENABLED", "")).lower() in ("1", "true", "yes", "on")


def is_configured(cfg: dict[str, str]) -> bool:
    return is_enabled(cfg) and bool(cfg.get("api_key"))


def public_config(cfg: dict[str, str]) -> dict[str, Any]:
    """Admin-safe view: everything except the key itself."""
    return {
        "enabled": is_enabled(cfg),
        "base_url": cfg.get("COM0_BASE_URL", DEFAULT_BASE_URL),
        "project_id": cfg.get("COM0_PROJECT_ID", ""),
        "alert_channel": cfg.get("COM0_ALERT_CHANNEL", "IN_APP"),
        "recipients": cfg.get("COM0_ALERT_RECIPIENTS", ""),
        "inbox_workflow": cfg.get("COM0_INBOX_WORKFLOW", ""),
        "sender": cfg.get("COM0_SENDER", ""),
        "has_api_key": bool(cfg.get("api_key")),
        "configured": is_configured(cfg),
        "channels": list(_VALID_CHANNELS),
    }


def _recipients(cfg: dict[str, str]) -> list[str]:
    return [r.strip() for r in (cfg.get("COM0_ALERT_RECIPIENTS") or "").split(",") if r.strip()]


async def _request(cfg: dict[str, str], method: str, path: str, *,
                   body: Optional[dict] = None, bearer: Optional[str] = None,
                   idempotency: Optional[str] = None, timeout: float = 10.0) -> tuple[int, dict]:
    """One API call; raises Com0Error on transport problems, else (status, json)."""
    if not cfg.get("COM0_BASE_URL"):
        raise Com0Error("com0 base URL is not configured")
    headers = {"Accept": "application/json"}
    token = bearer if bearer is not None else f"Bearer {cfg.get('api_key', '')}"
    if token:
        headers["Authorization"] = token
    if body is not None:
        headers["Content-Type"] = "application/json"
    if idempotency:
        # Idempotency keys are unique per project; namespace ours.
        headers["Idempotency-Key"] = idempotency[:128]
    url = cfg["COM0_BASE_URL"].rstrip("/") + path
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            r = await client.request(method, url, json=body, headers=headers)
    except httpx.TimeoutException as exc:
        raise Com0Error(f"timed out calling {cfg['COM0_BASE_URL']}") from exc
    except httpx.HTTPError as exc:
        raise Com0Error(f"{type(exc).__name__} calling com0") from exc
    try:
        data = r.json()
        if not isinstance(data, dict):
            data = {"data": data}
    except Exception:
        data = {"raw": r.text[:200]}
    return r.status_code, data


def _error_detail(status: int, data: dict) -> str:
    msg = data.get("message") or data.get("detail") or data.get("error") or data.get("raw") or ""
    if isinstance(msg, list):
        msg = "; ".join(str(m) for m in msg[:3])
    from ..observability.export.sinks import redact_url

    hints = {401: "API key rejected", 403: "key not allowed for this project/action",
             404: "path or project not found (check project id / base URL)",
             409: "idempotency key conflict", 429: "rate limited, retry later"}
    text = hints.get(status) or (str(msg)[:200] if msg else f"HTTP {status}")
    if msg and hints.get(status):
        text = f"{text}: {str(msg)[:120]}"
    return redact_url(text)


# ------------------------------------------------------------------ outbound

async def send_alert(payload: dict[str, Any]) -> bool:
    """Deliver one alert notification. Never raises (notify.py contract):
    returns True only when com0 actually accepted the notification."""
    try:
        return await deliver(await _settings(), payload)
    except Exception as exc:  # never break the alert tick
        logger.warning("com0: unexpected alert delivery error: %s", exc)
        return False


async def deliver(cfg: dict[str, str], payload: dict[str, Any]) -> bool:
    """Core delivery against an already-resolved config."""
    from ..observability.export.sinks import redact_url

    try:
        if not is_configured(cfg):
            logger.debug("com0: channel selected but provider not configured; skipped")
            return False
        sev = str(payload.get("severity") or "info").upper()
        rule = str(payload.get("rule") or "Alert")
        text = str(payload.get("summary") or f"{rule} on {payload.get('target')}")
        if not text.startswith(f"[{sev}]"):
            subject, body_text = f"[{sev}] {rule}", text
        else:
            subject, body_text = rule, text
        meta = {k: payload.get(k) for k in ("incident_id", "rule_id", "metric", "target", "event")}
        meta = {k: v for k, v in meta.items() if v is not None}
        channel = cfg["COM0_ALERT_CHANNEL"]
        workflow = cfg.get("COM0_INBOX_WORKFLOW", "")
        idem = f"gw-alert-{payload.get('incident_id') or uuid.uuid4().hex}-{payload.get('event', 'fired')}"

        if channel == "IN_APP" and workflow and cfg.get("COM0_PROJECT_ID"):
            # Documented fan-out path: create returns 202; per-recipient delivery is async.
            refs = _recipients(cfg) or ["gateway-admin"]
            status, data = await _request(
                cfg, "POST", f"/v1/projects/{cfg['COM0_PROJECT_ID']}/inbox/notifications",
                body={"workflowKey": workflow, "recipients": refs[:10000],
                      "payload": {"subject": subject, "text": body_text, "severity": sev},
                      "actor": {"ref": "llm-secure-gateway", "name": "LLM Secure Gateway"},
                      "idempotencyKey": idem},
            )
            if status == 202 or status < 300:
                return True
            logger.warning("com0: inbox trigger failed (%s): %s", status, redact_url(_error_detail(status, data)))
            return False

        if channel not in _VALID_CHANNELS:
            logger.warning("com0: unsupported channel %r configured", channel)
            return False
        if not _recipients(cfg):
            logger.warning("com0: no alert recipients configured")
            return False
        ok_any = False
        for i, to in enumerate(_recipients(cfg)):
            body: dict[str, Any] = {"channel": channel, "to": to, "body": {"text": body_text}}
            if cfg.get("COM0_SENDER"):
                body["from"] = cfg["COM0_SENDER"]
            if channel in ("EMAIL", "PUSH"):
                body["body"]["subject"] = subject
            body["metadata"] = {**meta, "source": "llm-secure-gateway"}
            status, data = await _request(cfg, "POST", "/v1/messages", body=body,
                                          idempotency=None if i else idem)
            if status < 300 or status == 409:  # 409 ⇒ same key already queued; counts as delivered
                ok_any = True
            else:
                logger.warning("com0: send to %s via %s failed (%s): %s",
                               to, channel, status, redact_url(_error_detail(status, data)))
        return ok_any
    except Com0Error as exc:
        logger.warning("com0: alert delivery failed: %s", exc)
        return False


async def test_send(overrides: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Run a test notification with *submitted-but-unsaved* values merged over
    stored ones (mirrors the integrations test contract). Never raises."""
    from ..observability.export.sinks import redact_url

    cfg = await _settings()
    o = overrides or {}
    base = (o.get("base_url") or cfg["COM0_BASE_URL"]).rstrip("/")
    api_key = o.get("api_key") or cfg["api_key"]
    project = o.get("project_id") or cfg["COM0_PROJECT_ID"]
    channel = (o.get("alert_channel") or cfg["COM0_ALERT_CHANNEL"]).upper()
    recipients_raw = o.get("recipients") if o.get("recipients") is not None else cfg["COM0_ALERT_RECIPIENTS"]
    workflow = o.get("inbox_workflow") if o.get("inbox_workflow") is not None else cfg["COM0_INBOX_WORKFLOW"]
    probe = dict(cfg)
    probe.update({"COM0_BASE_URL": base, "api_key": api_key, "COM0_PROJECT_ID": project,
                  "COM0_ALERT_CHANNEL": channel, "COM0_ALERT_RECIPIENTS": recipients_raw,
                  "COM0_INBOX_WORKFLOW": workflow,
                  "COM0_SENDER": o.get("sender") if o.get("sender") is not None else cfg["COM0_SENDER"]})
    if not api_key:
        return {"ok": False, "stage": "config", "message": "API key is required"}
    if channel not in _VALID_CHANNELS:
        return {"ok": False, "stage": "config",
                "message": f"channel must be one of {', '.join(_VALID_CHANNELS)}"}
    if channel == "IN_APP" and workflow and not project:
        return {"ok": False, "stage": "config",
                "message": "project id is required when an inbox workflow is set"}
    started = time.perf_counter()
    test_payload = {
        "event": "alert_test", "severity": "info", "rule": "Com0 test",
        "summary": "LLM Secure Gateway test: com0 notification channel check",
        "target": "admin-test", "value": None, "incident_id": None,
    }
    try:
        # Reachability/auth probe: /health is public on the hosted API.
        status, data = await _request(probe, "GET", "/health")
        latency = round((time.perf_counter() - started) * 1000)
        if status >= 400:
            return {"ok": False, "stage": "network", "status_code": status, "latency_ms": latency,
                    "endpoint": redact_url(base + "/health"),
                    "message": f"com0 API unreachable (HTTP {status}); check the base URL"}
        if channel == "IN_APP" and not workflow:
            return {"ok": False, "stage": "config", "latency_ms": latency,
                    "endpoint": redact_url(base + "/v1/messages"),
                    "message": "IN_APP needs an inbox workflow key (com0 Dashboard → Integrations → "
                               "Workflows → New workflow → copy the Workflow key)"}
        ok = await deliver(probe, test_payload)
        latency = round((time.perf_counter() - started) * 1000)
        if ok:
            return {"ok": True, "stage": "http", "latency_ms": latency,
                    "endpoint": redact_url(base + "/v1/messages"),
                    "message": "test notification accepted"}
        return {"ok": False, "stage": "http", "latency_ms": latency,
                "endpoint": redact_url(base + "/v1/messages"),
                "message": "rejected — check recipients, sender and enabled channels (com0 must "
                           "know the destination identity; EMAIL needs a verified sender)"}
    except Com0Error as exc:
        return {"ok": False, "stage": "network",
                "message": redact_url(str(exc))[:300],
                "endpoint": redact_url(base + "/v1/messages")}




# ---------------------------------------------------------------- inbox proxy
# The gateway proxies the subscriber-scoped inbox API server-side: the com0
# API key never reaches the browser, and subscriber JWTs are cached here.

_TOKEN_CACHE: dict[str, tuple[str, float]] = {}  # ref -> (jwt, expires_at monotonic)


async def _subscriber_token(cfg: dict[str, str], ref: str) -> str:
    if not cfg.get("COM0_PROJECT_ID"):
        raise Com0Error("project id is required to read the inbox")
    now = time.monotonic()
    cached = _TOKEN_CACHE.get(ref)
    if cached and cached[1] - 60 > now:
        return cached[0]
    body: dict[str, Any] = {"subscriberRef": ref}
    status, data = await _request(
        cfg, "POST", f"/v1/projects/{cfg['COM0_PROJECT_ID']}/inbox/subscriber-tokens", body=body)
    if status >= 300:
        raise Com0Error(_error_detail(status, data))
    token = str(data.get("token") or "")
    if not token:
        raise Com0Error("com0 did not return a subscriber token")
    ttl = 600.0
    try:  # expiresAt is ISO8601; be conservative — cache for the smaller of both
        from datetime import datetime, timezone

        exp_raw = str(data.get("expiresAt") or "")
        if exp_raw:
            dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
            ttl = min(max((dt - datetime.now(timezone.utc)).total_seconds(), 60), 3300)
    except Exception:
        pass
    _TOKEN_CACHE[ref] = (token, now + ttl)
    return token


def _subscriber_ref(user) -> str:
    email = getattr(user, "email", "") or "admin"
    return f"gw-{email}"


async def inbox_list(user, limit: int = 25) -> dict[str, Any]:
    cfg = await _settings()
    if not is_configured(cfg):
        return {"configured": False, "items": [], "counts": {}}
    token = await _subscriber_token(cfg, _subscriber_ref(user))
    status, data = await _request(cfg, "GET",
                                  f"/v1/inbox/notifications?limit={max(1, min(int(limit or 25), 100))}",
                                  bearer=f"Bearer {token}")
    if status >= 300:
        raise Com0Error(_error_detail(status, data))
    counts = {}
    c_status, c_data = await _request(cfg, "GET", "/v1/inbox/counts", bearer=f"Bearer {token}")
    if c_status < 300:
        counts = {k: c_data.get(k) for k in ("total", "unread", "unseen") if k in c_data}
    items = data.get("data") if isinstance(data.get("data"), list) else data.get("items") or []
    page = data.get("page") or {}
    return {"configured": True, "items": items, "counts": counts,
            "next_cursor": page.get("after"), "realtime": False}


async def inbox_op(user, notification_id: str, op: str) -> dict[str, Any]:
    """Per-item inbox operations: read|unread|seen|archive|snooze."""
    cfg = await _settings()
    if not is_configured(cfg):
        raise Com0Error("com0 is not configured")
    token = await _subscriber_token(cfg, _subscriber_ref(user))
    nid = "".join(c for c in notification_id if c.isalnum() or c in "_-.")[:128]
    status, data = await _request(cfg, "POST", f"/v1/inbox/notifications/{nid}/{op}",
                                  bearer=f"Bearer {token}")
    if status >= 300:
        raise Com0Error(_error_detail(status, data))
    return data


async def inbox_read_all(user) -> dict[str, Any]:
    cfg = await _settings()
    if not is_configured(cfg):
        raise Com0Error("com0 is not configured")
    token = await _subscriber_token(cfg, _subscriber_ref(user))
    status, data = await _request(cfg, "POST", "/v1/inbox/notifications/read-all",
                                  bearer=f"Bearer {token}")
    if status >= 300:
        raise Com0Error(_error_detail(status, data))
    return data


async def save_settings(*, enabled: bool, base_url: str, project_id: str,
                        alert_channel: str, recipients: str, inbox_workflow: str,
                        sender: str, api_key: Optional[str], clear_api_key: bool,
                        updated_by: Optional[str]) -> dict[str, Any]:
    """Upsert config rows. Blank api_key keeps the stored value (integrations
    convention). Returns the public view after a forced settings-cache refresh."""
    from ..database import get_session_context
    from ..models import SystemSetting, _utcnow
    from sqlalchemy import select

    values = {
        "COM0_ENABLED": "true" if enabled else "false",
        "COM0_BASE_URL": (base_url or DEFAULT_BASE_URL).strip().rstrip("/"),
        "COM0_PROJECT_ID": (project_id or "").strip(),
        "COM0_ALERT_CHANNEL": (alert_channel or "IN_APP").strip().upper(),
        "COM0_ALERT_RECIPIENTS": (recipients or "").strip(),
        "COM0_INBOX_WORKFLOW": (inbox_workflow or "").strip(),
        "COM0_SENDER": (sender or "").strip(),
    }
    if base_url is not None and (base_url or "").strip():
        try:
            _check_url(values["COM0_BASE_URL"])
        except ValueError as exc:
            raise Com0Error(str(exc)) from exc
    if values["COM0_ALERT_CHANNEL"] not in _VALID_CHANNELS:
        raise Com0Error(f"channel must be one of {', '.join(_VALID_CHANNELS)}")
    if api_key:
        api_key = api_key.strip()
        if not api_key.startswith(("com0_live_", "com0_test_")):
            raise Com0Error("API key must start with com0_live_ or com0_test_")
    async with get_session_context() as session:
        for key, value in values.items():
            row = (await session.execute(
                select(SystemSetting).where(SystemSetting.key == key))).scalar_one_or_none()
            if row is None:
                row = SystemSetting(key=key, value=value)
            else:
                row.value = value
                row.updated_at = _utcnow()
            session.add(row)
        if clear_api_key or api_key:
            row = (await session.execute(
                select(SystemSetting).where(SystemSetting.key == "COM0_API_KEY_ENC"))).scalar_one_or_none()
            if row is None:
                row = SystemSetting(key="COM0_API_KEY_ENC", value="")
            row.value = "" if clear_api_key else _encrypt(api_key)
            row.updated_at = _utcnow()
            session.add(row)
        await session.commit()
    _invalidate_settings_cache()
    cfg = await _settings()
    return public_config(cfg)


def _check_url(v: str) -> str:
    from urllib.parse import urlparse

    v = (v or "").strip()
    parsed = urlparse(v)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base URL must be an http(s) URL")
    return v


def _invalidate_settings_cache() -> None:
    try:
        from .config_service import _settings_cache

        _settings_cache.clear()
        from .. import cache_bus

        cache_bus.publish_invalidation("config.settings", None)
    except Exception:
        pass  # cache TTL (30 s) is the fallback
