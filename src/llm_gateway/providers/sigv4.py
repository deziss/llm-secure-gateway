"""AWS Signature Version 4, hand-rolled with hashlib/hmac (no boto3).

Follows https://docs.aws.amazon.com/IAM/latest/UserGuide/create-signed-request.html.
For every service except S3 the canonical URI is the request path with each
segment URI-encoded *again* (so a model id ``a:b`` sent as ``a%3Ab`` is signed
as ``a%253Ab``); ``double_encode=False`` gives the S3 behaviour.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit

ALGORITHM = "AWS4-HMAC-SHA256"
_UNRESERVED = "-_.~"


@dataclass(frozen=True)
class AwsCredentials:
    access_key_id: str
    secret_access_key: str
    session_token: Optional[str] = None


def _uri_encode(value: str) -> str:
    return quote(value, safe=_UNRESERVED)


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _normalize_path(path: str) -> str:
    """RFC 3986 dot-segment removal and duplicate-slash collapse (non-S3)."""
    if not path:
        return "/"
    out: List[str] = []
    for seg in path.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if out:
                out.pop()
            continue
        out.append(seg)
    norm = "/" + "/".join(out)
    if path.endswith("/") and norm != "/":
        norm += "/"
    return norm


def canonical_uri(raw_path: str, double_encode: bool = True) -> str:
    """Canonical URI from the path as sent on the wire (already percent-encoded)."""
    path = raw_path or "/"
    if double_encode:
        path = _normalize_path(path)
        # Each wire segment is encoded once more: '%' becomes '%25'.
        return "/".join(_uri_encode(seg) for seg in path.split("/"))
    return "/".join(_uri_encode(unquote(seg)) for seg in path.split("/"))


def canonical_query(raw_query: str) -> str:
    if not raw_query:
        return ""
    pairs: List[Tuple[str, str]] = []
    for part in raw_query.split("&"):
        if not part:
            continue
        k, _, v = part.partition("=")
        pairs.append((_uri_encode(unquote(k.replace("+", " "))), _uri_encode(unquote(v.replace("+", " ")))))
    pairs.sort()
    return "&".join(f"{k}={v}" for k, v in pairs)


def _canonical_headers(headers: Mapping[str, str]) -> Tuple[str, str]:
    grouped: Dict[str, List[str]] = {}
    for name, value in headers.items():
        grouped.setdefault(name.strip().lower(), []).append(" ".join(str(value).strip().split()))
    names = sorted(grouped)
    canon = "".join(f"{n}:{','.join(grouped[n])}\n" for n in names)
    return canon, ";".join(names)


def signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    k = _hmac(("AWS4" + secret).encode("utf-8"), date)
    k = _hmac(k, region)
    k = _hmac(k, service)
    return _hmac(k, "aws4_request")


def sign(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    creds: AwsCredentials,
    region: str,
    service: str,
    now: Optional[_dt.datetime] = None,
    double_encode: bool = True,
    add_content_sha256: bool = False,
) -> Dict[str, str]:
    """Return ``headers`` plus ``x-amz-date``, ``Authorization`` (and the
    session token / payload hash headers when asked) for the request.

    Every header passed in is signed, so pass only the ones that will be sent
    unchanged (host, content-type, x-amz-*). ``host`` is added when missing.
    """
    parts = urlsplit(url)
    now = now or _dt.datetime.now(_dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    payload_hash = sha256_hex(body or b"")

    out: Dict[str, str] = dict(headers)
    lower = {k.lower() for k in out}
    if "host" not in lower:
        out["host"] = parts.netloc
    if "x-amz-date" not in lower:
        out["x-amz-date"] = amz_date
    else:
        amz_date = next(v for k, v in out.items() if k.lower() == "x-amz-date")
        date = amz_date[:8]
    if creds.session_token and "x-amz-security-token" not in lower:
        out["x-amz-security-token"] = creds.session_token
    if add_content_sha256 and "x-amz-content-sha256" not in lower:
        out["x-amz-content-sha256"] = payload_hash

    canon_headers, signed = _canonical_headers(out)
    creq = "\n".join([
        method.upper(),
        canonical_uri(parts.path, double_encode),
        canonical_query(parts.query),
        canon_headers,
        signed,
        payload_hash,
    ])
    scope = f"{date}/{region}/{service}/aws4_request"
    sts = "\n".join([ALGORITHM, amz_date, scope, sha256_hex(creq.encode("utf-8"))])
    sig = hmac.new(signing_key(creds.secret_access_key, date, region, service),
                   sts.encode("utf-8"), hashlib.sha256).hexdigest()
    out["Authorization"] = (
        f"{ALGORITHM} Credential={creds.access_key_id}/{scope}, SignedHeaders={signed}, Signature={sig}"
    )
    return out


def canonical_request_for_test(method: str, url: str, headers: Mapping[str, str], body: bytes,
                               double_encode: bool = True) -> str:
    parts = urlsplit(url)
    canon_headers, signed = _canonical_headers(headers)
    return "\n".join([method.upper(), canonical_uri(parts.path, double_encode),
                      canonical_query(parts.query), canon_headers, signed, sha256_hex(body or b"")])
