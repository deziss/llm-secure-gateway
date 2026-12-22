"""SCIM 2.0 (RFC 7643 / RFC 7644) helpers for user provisioning.

Pure functions for bearer-token hashing/verification, SCIM JSON formatting,
safe filter parsing (no eval / no SQL interpolation), PatchOp application,
and RFC 7644 error envelopes.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import timezone
from typing import Any, Optional

from ..models import User, _utcnow

SCIM_CONTENT_TYPE = "application/scim+json"
SCHEMA_USER = "urn:ietf:params:scim:schemas:core:2.0:User"
SCHEMA_LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCHEMA_ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
SCHEMA_PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
SCHEMA_SPC = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"
SCHEMA_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Schema"
SCHEMA_RESOURCE_TYPE = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"

SCIM_TOKEN_PREFIX = "gw_scim_"


class ScimError(Exception):
    """RFC 7644 error mapped directly to an HTTP status + SCIM error body."""

    def __init__(self, status: int, detail: str, scim_type: Optional[str] = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.scim_type = scim_type


def scim_error_body(status: int, detail: str, scim_type: Optional[str] = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schemas": [SCHEMA_ERROR],
        "status": str(status),
        "detail": detail,
    }
    if scim_type:
        body["scimType"] = scim_type
    return body


# --------------------------------------------------------------------------- #
# Bearer tokens (SHA-256 hash stored, raw token shown once)
# --------------------------------------------------------------------------- #
def generate_scim_token() -> tuple[str, str]:
    """Return ``(raw_token, sha256_hex_hash)``. Raw token is NEVER stored."""
    raw = SCIM_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return raw, hash_scim_token(raw)


def hash_scim_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def verify_scim_token(raw_token: Optional[str], token_entries: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Constant-time lookup against enabled token hashes in ``SSO_SCIM_TOKENS_JSON``."""
    if not raw_token or not isinstance(raw_token, str):
        return None
    candidate_hash = hash_scim_token(raw_token)
    matched: Optional[dict[str, Any]] = None
    # Iterate all enabled entries to avoid timing leaks on list position.
    for entry in token_entries:
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        stored_hash = entry.get("token_hash")
        if not isinstance(stored_hash, str) or not stored_hash:
            continue
        if hmac.compare_digest(candidate_hash, stored_hash):
            matched = entry
    return matched


# --------------------------------------------------------------------------- #
# User resource serialization
# --------------------------------------------------------------------------- #
def _format_scim_dt(dt: Any) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat() + "Z"
    return dt.isoformat() + "Z"


def user_to_scim(
    user: User,
    base_url: str,
    meta_extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Convert a gateway ``User`` row to an RFC 7643 SCIM User resource."""
    uid = str(user.id)
    base = base_url.rstrip("/")
    extra = meta_extra or {}
    created = _format_scim_dt(user.created_at)
    last_mod_dt = user.updated_at or user.created_at
    last_mod = _format_scim_dt(last_mod_dt)

    raw_name = extra.get("name")
    name_obj = dict(raw_name) if isinstance(raw_name, dict) else {}
    display_name = extra.get("displayName")

    res: dict[str, Any] = {
        "schemas": [SCHEMA_USER],
        "id": uid,
        "userName": user.email,
        "active": bool(user.is_active),
        "emails": [
            {
                "value": user.email,
                "type": "work",
                "primary": True,
            }
        ],
        "name": name_obj,
        "meta": {
            "resourceType": "User",
            "created": created,
            "lastModified": last_mod,
            "location": f"{base}/scim/v2/Users/{uid}",
        },
    }
    if extra.get("externalId"):
        res["externalId"] = extra["externalId"]
    if display_name is not None:
        res["displayName"] = display_name
    return res


# --------------------------------------------------------------------------- #
# Safe SCIM filter parser (RFC 7644 subset)
# --------------------------------------------------------------------------- #
_FILTER_RE = re.compile(
    r'^\s*(?P<attr>[A-Za-z][A-Za-z0-9._]*)\s+(?P<op>[A-Za-z]+)\s+"(?P<val>(?:\\.|[^"\\])*)"\s*$'
)
_SUPPORTED_FILTER_ATTRS = {
    "username": "userName",
    "externalid": "externalId",
    "emails.value": "emails.value",
    "email": "emails.value",
}


def parse_user_filter(expr: Optional[str]) -> Optional[tuple[str, str]]:
    """Parse ``<attr> eq "<value>"`` into ``(canonical_attr, value)``.

    Supports ``userName``, ``externalId``, and ``emails.value`` (case-insensitive).
    Returns ``None`` when ``expr`` is empty/whitespace. Raises ``ScimError(400)``
    on unsupported or malformed filter syntax.
    """
    if expr is None or not str(expr).strip():
        return None
    m = _FILTER_RE.match(str(expr))
    if not m:
        raise ScimError(400, f"Unsupported or invalid SCIM filter: {expr[:120]}", scim_type="invalidFilter")
    raw_attr = m.group("attr").lower()
    op = m.group("op").lower()
    if op != "eq":
        raise ScimError(400, f"Unsupported filter operator '{op}'; only 'eq' is supported", scim_type="invalidFilter")
    canonical = _SUPPORTED_FILTER_ATTRS.get(raw_attr)
    if canonical is None:
        raise ScimError(
            400,
            f"Unsupported filter attribute '{m.group('attr')}'; supported: userName, externalId, emails.value",
            scim_type="invalidFilter",
        )
    # Unescape \" and \\ in a single pass so \\" becomes \" instead of ".
    val = re.sub(r'\\(["\\])', r"\1", m.group("val"))
    return canonical, val


# --------------------------------------------------------------------------- #
# PatchOp application (RFC 7644 Section 3.5.2)
# --------------------------------------------------------------------------- #
_EMAILS_FILTER_PATH_RE = re.compile(r"^emails\[[^\]]+\]\.value$", re.IGNORECASE)


def _extract_email_from_value(value: Any) -> Optional[str]:
    if isinstance(value, str):
        candidate = value.strip().lower()
        return candidate if "@" in candidate else None
    if isinstance(value, list):
        # Prefer primary=True, else first entry with a valid email.
        primary = [e for e in value if isinstance(e, dict) and e.get("primary")]
        for entry in primary + [e for e in value if isinstance(e, dict) and not e.get("primary")]:
            v = entry.get("value")
            if isinstance(v, str) and "@" in v:
                return v.strip().lower()
    if isinstance(value, dict) and isinstance(value.get("value"), str) and "@" in value["value"]:
        return value["value"].strip().lower()
    return None


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    raise ScimError(400, "active must be a boolean", scim_type="invalidValue")


def apply_patch_operations(
    user: User,
    ops: list[dict[str, Any]],
    meta_extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Apply SCIM PatchOp operations (``add``, ``replace``, ``remove``) to ``user``.

    Updates ``user`` fields in place and returns the updated ``meta_extra`` dict
    (for ``externalId``, ``displayName``, and ``name.*``). Raises ``ScimError`` on
    unsupported operations/paths or invalid values.
    """
    if not isinstance(ops, list):
        raise ScimError(400, "Operations must be a list", scim_type="invalidSyntax")
    meta = dict(meta_extra or {})
    name_obj = dict(meta["name"]) if isinstance(meta.get("name"), dict) else {}

    def _apply_kv(op_name: str, path: str, value: Any) -> None:
        p = path.strip().lower()
        if p == "active":
            if op_name == "remove":
                user.is_active = False
            else:
                user.is_active = _coerce_bool(value)
        elif p == "username":
            if op_name == "remove":
                raise ScimError(400, "userName cannot be removed", scim_type="mutability")
            email = _extract_email_from_value(value)
            if not email:
                raise ScimError(400, "userName must be a valid email address", scim_type="invalidValue")
            user.email = email
        elif p == "emails" or p == "emails.value" or _EMAILS_FILTER_PATH_RE.match(p):
            if op_name == "remove":
                raise ScimError(400, "primary email cannot be removed", scim_type="mutability")
            email = _extract_email_from_value(value)
            if not email:
                raise ScimError(400, "emails value must contain a valid email address", scim_type="invalidValue")
            user.email = email
        elif p == "displayname":
            if op_name == "remove":
                meta.pop("displayName", None)
            else:
                meta["displayName"] = str(value) if value is not None else ""
        elif p == "externalid":
            if op_name == "remove":
                meta.pop("externalId", None)
            else:
                meta["externalId"] = str(value) if value is not None else ""
        elif p == "name":
            if op_name == "remove":
                name_obj.clear()
            elif isinstance(value, dict):
                if op_name == "replace":
                    name_obj.clear()
                for k, v in value.items():
                    if k in ("formatted", "familyName", "givenName", "middleName", "honorificPrefix", "honorificSuffix"):
                        if v is not None:
                            name_obj[k] = str(v)
            else:
                raise ScimError(400, "name must be an object", scim_type="invalidValue")
        elif p.startswith("name."):
            sub = path.strip().split(".", 1)[1]
            canon_map = {
                "formatted": "formatted",
                "familyname": "familyName",
                "givenname": "givenName",
                "middlename": "middleName",
                "honorificprefix": "honorificPrefix",
                "honorificsuffix": "honorificSuffix",
            }
            canon = canon_map.get(sub.lower())
            if canon is None:
                raise ScimError(400, f"Unsupported name sub-attribute: {sub}", scim_type="invalidPath")
            if op_name == "remove":
                name_obj.pop(canon, None)
            else:
                name_obj[canon] = str(value) if value is not None else ""
        else:
            raise ScimError(400, f"Unsupported patch path: {path}", scim_type="noTarget")

    for op_item in ops:
        if not isinstance(op_item, dict):
            raise ScimError(400, "Each patch operation must be an object", scim_type="invalidSyntax")
        op_name = str(op_item.get("op", "")).strip().lower()
        if op_name not in ("add", "replace", "remove"):
            raise ScimError(400, f"Unsupported patch op: {op_name}", scim_type="invalidSyntax")
        path = op_item.get("path")
        value = op_item.get("value")

        if path is None or str(path).strip() == "":
            # Pathless PatchOp (common from Entra ID / Okta): value must be a dict of attributes.
            if op_name == "remove" or not isinstance(value, dict):
                raise ScimError(400, "Pathless patch requires an object value", scim_type="invalidSyntax")
            for k, v in value.items():
                _apply_kv(op_name, str(k), v)
        else:
            _apply_kv(op_name, str(path), value)

    if name_obj:
        meta["name"] = name_obj
    else:
        meta.pop("name", None)
    user.updated_at = _utcnow()
    return meta
