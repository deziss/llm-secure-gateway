"""Login-state cookie for the OIDC authorization-code flow.

The state, nonce, PKCE verifier, ``next`` target and remember-me flag travel in
one Fernet token (``gw_sso_state``), scoped to ``/auth/sso`` and valid for 600 s.
Nothing is stored server side, so any replica can finish a login another
replica started. The Fernet key is derived from AUTH_SECRET with HKDF and a
purpose label, so it is never the same key that signs session JWTs.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import asdict, dataclass
from typing import Optional
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

STATE_COOKIE = "gw_sso_state"
STATE_COOKIE_PATH = "/auth/sso"
STATE_TTL_SECONDS = 600
MAX_NEXT_LENGTH = 2048

_fernet: Optional[Fernet] = None


def _get_fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        from ..manager import SECRET

        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=b"llm-gateway/sso-state/v1",
        ).derive(SECRET.encode())
        _fernet = Fernet(base64.urlsafe_b64encode(key))
    return _fernet


class StateError(Exception):
    """The state cookie is missing, expired, tampered with or does not match."""


@dataclass
class LoginState:
    provider_id: str
    state: str
    nonce: str
    verifier: str
    next: str = "/"
    remember: bool = False

    @classmethod
    def new(cls, provider_id: str, next_path: Optional[str], remember: bool) -> "LoginState":
        return cls(
            provider_id=provider_id,
            state=secrets.token_urlsafe(32),
            nonce=secrets.token_urlsafe(32),
            # RFC 7636: 43-128 chars from the unreserved set; token_urlsafe(48) gives 64.
            verifier=secrets.token_urlsafe(48),
            next=safe_next(next_path),
            remember=bool(remember),
        )

    @property
    def code_challenge(self) -> str:
        digest = hashlib.sha256(self.verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def seal(state: LoginState) -> str:
    return _get_fernet().encrypt(json.dumps(asdict(state)).encode()).decode()


def unseal(token: Optional[str], ttl: int = STATE_TTL_SECONDS) -> LoginState:
    if not token:
        raise StateError("missing state cookie")
    try:
        raw = _get_fernet().decrypt(token.encode(), ttl=ttl)
        data = json.loads(raw)
        st = LoginState(**data)
    except (InvalidToken, ValueError, TypeError) as exc:
        raise StateError("invalid or expired state cookie") from exc
    # Re-check on the way out: the cookie can only hold what seal() wrote, but
    # the redirect target is security-relevant enough to validate twice.
    st.next = safe_next(st.next)
    return st


def safe_next(candidate: Optional[str]) -> str:
    """Return ``candidate`` when it is a same-origin relative path, else ``/``.

    Rejects absolute and scheme-relative URLs (``//evil``), backslash tricks
    (``/\\evil`` which browsers normalise to ``//evil``), control characters and
    anything with a scheme or host after parsing. Query strings and fragments
    are kept: MCP consent pages rely on them surviving the SSO round trip.
    """
    if not candidate or not isinstance(candidate, str):
        return "/"
    if len(candidate) > MAX_NEXT_LENGTH:
        return "/"
    if not candidate.startswith("/") or candidate.startswith("//"):
        return "/"
    if "\\" in candidate or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return "/"
    parts = urlsplit(candidate)
    if parts.scheme or parts.netloc:
        return "/"
    return candidate
