"""SAML 2.0 Service Provider (SP) primitives using stdlib + cryptography.

Provides:
  * Strict, XXE/billion-laughs-safe XML parsing with original namespace prefix
    preservation (``xml.parsers.expat`` + size/depth/node caps).
  * Pure-Python W3C Exclusive C14N (``xml-exc-c14n#``) and Inclusive C14N
    (``REC-xml-c14n-20010315``) canonicalization with ``InclusiveNamespaces``
    and ``enveloped-signature`` transforms.
  * XMLDSig verification via ``cryptography`` (RSA-SHA256/384/512,
    ECDSA-SHA256/384/512; SHA-1 disabled by default).
  * XSW defenses: unique ID enforcement, single-assertion enforcement,
    single-reference enforcement, exact direct-child signature binding.
  * SP metadata generation and HTTP-Redirect AuthnRequest URL builder.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET
from xml.parsers import expat

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

# --------------------------------------------------------------------------- #
# Constants & XML namespaces
# --------------------------------------------------------------------------- #
NS_SAML = "urn:oasis:names:tc:SAML:2.0:assertion"
NS_SAMLP = "urn:oasis:names:tc:SAML:2.0:protocol"
NS_MD = "urn:oasis:names:tc:SAML:2.0:metadata"
NS_DS = "http://www.w3.org/2000/09/xmldsig#"
NS_EXC_C14N = "http://www.w3.org/2001/10/xml-exc-c14n#"
NS_XML = "http://www.w3.org/XML/1998/namespace"
NS_XMLNS = "http://www.w3.org/2000/xmlns/"

BINDING_HTTP_POST = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
BINDING_HTTP_REDIRECT = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
NAMEID_EMAIL = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"
STATUS_SUCCESS = "urn:oasis:names:tc:SAML:2.0:status:Success"

TRANSFORM_ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
C14N_EXC = "http://www.w3.org/2001/10/xml-exc-c14n#"
C14N_EXC_COMMENTS = "http://www.w3.org/2001/10/xml-exc-c14n#WithComments"
C14N_INC = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"
C14N_INC_COMMENTS = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315#WithComments"

_SUPPORTED_C14N = {
    C14N_EXC: (True, False),
    C14N_EXC_COMMENTS: (True, True),
    C14N_INC: (False, False),
    C14N_INC_COMMENTS: (False, True),
}

_DIGEST_ALGS: dict[str, tuple[str, bool]] = {
    "http://www.w3.org/2001/04/xmlenc#sha256": ("sha256", False),
    "http://www.w3.org/2001/04/xmldsig-more#sha384": ("sha384", False),
    "http://www.w3.org/2001/04/xmlenc#sha512": ("sha512", False),
    "http://www.w3.org/2000/09/xmldsig#sha1": ("sha1", True),
}

_SIG_ALGS: dict[str, tuple[str, Any, bool]] = {
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256": ("rsa", hashes.SHA256, False),
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha384": ("rsa", hashes.SHA384, False),
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha512": ("rsa", hashes.SHA512, False),
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha256": ("ec", hashes.SHA256, False),
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha384": ("ec", hashes.SHA384, False),
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha512": ("ec", hashes.SHA512, False),
    "http://www.w3.org/2000/09/xmldsig#rsa-sha1": ("rsa", hashes.SHA1, True),
}

MAX_B64_BYTES = 512 * 1024
MAX_XML_BYTES = 256 * 1024
MAX_XML_DEPTH = 64
MAX_XML_NODES = 10_000

_FORBIDDEN_DECL_RE = re.compile(
    rb"<!\s*(?:DOCTYPE|ENTITY|ATTLIST|NOTATION)\b|<\?xml-stylesheet\b|\b(?:SYSTEM|PUBLIC)\s+[\"']",
    re.IGNORECASE,
)

_EMAIL_FALLBACK_ATTRS = frozenset(
    {
        "email",
        "mail",
        "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
        "urn:oid:0.9.2342.19200300.100.1.3",
    }
)


# --------------------------------------------------------------------------- #
# Public types
# --------------------------------------------------------------------------- #
class SamlError(Exception):
    """Validation or protocol failure. ``code`` is safe to expose (sso_error=...)."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


@dataclass
class SamlAssertion:
    """Validated claims extracted from a SAML 2.0 Response / Assertion."""

    subject: str
    issuer: str
    email: Optional[str]
    groups: list[str] = field(default_factory=list)
    attributes: dict[str, list[str]] = field(default_factory=dict)
    session_index: Optional[str] = None
    in_response_to: Optional[str] = None
    assertion_id: Optional[str] = None
    signed: bool = False


# --------------------------------------------------------------------------- #
# X.509 Certificate helpers
# --------------------------------------------------------------------------- #
def normalize_pem_cert(cert_str: str) -> str:
    """Accept PEM or bare base64 DER certificate text and return normalized PEM."""
    if not cert_str or not isinstance(cert_str, str):
        raise SamlError("config", "IdP X.509 certificate is required")
    cleaned = cert_str.strip()
    if "-----BEGIN CERTIFICATE-----" in cleaned:
        return cleaned
    b64 = "".join(cleaned.split())
    try:
        raw = base64.b64decode(b64, validate=True)
        cert = x509.load_der_x509_certificate(raw)
    except Exception as exc:
        raise SamlError("config", "Invalid X.509 certificate") from exc
    from cryptography.hazmat.primitives import serialization

    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def load_idp_certificate(cert_str: str) -> x509.Certificate:
    """Parse and return a ``cryptography.x509.Certificate`` from PEM or bare base64."""
    pem = normalize_pem_cert(cert_str)
    try:
        return x509.load_pem_x509_certificate(pem.encode("ascii"))
    except Exception as exc:
        raise SamlError("config", "Invalid X.509 certificate") from exc


# --------------------------------------------------------------------------- #
# Safe XML DOM (prefix- and xmlns-preserving, XXE-proof)
# --------------------------------------------------------------------------- #
@dataclass
class _TextNode:
    data: str


@dataclass
class _CommentNode:
    data: str


@dataclass
class _PINode:
    target: str
    data: str


@dataclass
class _ElementNode:
    tag: str
    prefix: Optional[str]
    local_name: str
    ns_uri: Optional[str]
    attrs: dict[str, str]
    ns_map: dict[Optional[str], str]  # full in-scope namespace map
    children: list[Union["_ElementNode", _TextNode, _CommentNode, _PINode]] = field(default_factory=list)
    parent: Optional["_ElementNode"] = field(default=None, repr=False)

    def get_attr(self, local: str, ns_uri: Optional[str] = None) -> Optional[str]:
        if ns_uri is None:
            return self.attrs.get(local)
        for qname, val in self.attrs.items():
            if qname == "xmlns" or qname.startswith("xmlns:"):
                continue
            if ":" in qname:
                p, loc = qname.split(":", 1)
                if loc == local and self.ns_map.get(p) == ns_uri:
                    return val
        return None

    def child_elements(self, ns_uri: Optional[str] = None, local_name: Optional[str] = None) -> list["_ElementNode"]:
        out = []
        for ch in self.children:
            if not isinstance(ch, _ElementNode):
                continue
            if ns_uri is not None and ch.ns_uri != ns_uri:
                continue
            if local_name is not None and ch.local_name != local_name:
                continue
            out.append(ch)
        return out

    def first_child(self, ns_uri: str, local_name: str) -> Optional["_ElementNode"]:
        for ch in self.children:
            if isinstance(ch, _ElementNode) and ch.ns_uri == ns_uri and ch.local_name == local_name:
                return ch
        return None

    def find_all(self, ns_uri: str, local_name: str) -> list["_ElementNode"]:
        out: list[_ElementNode] = []
        stack: list[_ElementNode] = [self]
        while stack:
            cur = stack.pop()
            if cur.ns_uri == ns_uri and cur.local_name == local_name:
                out.append(cur)
            for ch in reversed(cur.children):
                if isinstance(ch, _ElementNode):
                    stack.append(ch)
        return out

    def text(self) -> str:
        parts: list[str] = []
        for ch in self.children:
            if isinstance(ch, _TextNode):
                parts.append(ch.data)
        return "".join(parts)


def _split_qname(qname: str) -> tuple[Optional[str], str]:
    if ":" in qname:
        prefix, local = qname.split(":", 1)
        return prefix, local
    return None, qname


def _reject_xml_construct(*_args, **_kwargs) -> None:
    raise SamlError("xml_invalid", "DTD, entity, or external declarations are forbidden in SAML XML")


def parse_safe_xml(xml_bytes: bytes) -> _ElementNode:
    """Safely parse XML bytes into a namespace-preserving node tree.

    Rejects payloads over ``MAX_XML_BYTES``, DTD/ENTITY/SYSTEM/PUBLIC
    declarations, external entities, excessive nesting depth, and excessive
    node counts.
    """
    if not xml_bytes or not isinstance(xml_bytes, (bytes, bytearray)):
        raise SamlError("xml_invalid", "empty SAML XML")
    raw = bytes(xml_bytes)
    if len(raw) > MAX_XML_BYTES:
        raise SamlError("xml_too_large", f"SAML XML exceeds {MAX_XML_BYTES} bytes")
    if _FORBIDDEN_DECL_RE.search(raw):
        raise SamlError("xml_invalid", "forbidden DTD/entity declaration in SAML XML")

    # namespace_separator=None preserves exact prefixes and xmlns declarations.
    parser = expat.ParserCreate(encoding="utf-8", namespace_separator=None)
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _reject_xml_construct
    parser.EntityDeclHandler = _reject_xml_construct
    parser.UnparsedEntityDeclHandler = _reject_xml_construct
    parser.NotationDeclHandler = _reject_xml_construct
    parser.ExternalEntityRefHandler = _reject_xml_construct
    parser.SkippedEntityHandler = _reject_xml_construct

    root: list[_ElementNode] = []
    stack: list[_ElementNode] = []
    node_count = 0

    def start_element(name: str, attrs: dict[str, str]) -> None:
        nonlocal node_count
        node_count += 1
        if node_count > MAX_XML_NODES:
            raise SamlError("xml_too_large", "SAML XML exceeds maximum element count")
        if len(stack) >= MAX_XML_DEPTH:
            raise SamlError("xml_invalid", "SAML XML exceeds maximum nesting depth")

        parent_ns = stack[-1].ns_map if stack else {}
        ns_map = dict(parent_ns)
        for k, v in attrs.items():
            if k == "xmlns":
                if v:
                    ns_map[None] = v
                else:
                    ns_map.pop(None, None)
            elif k.startswith("xmlns:"):
                pfx = k.split(":", 1)[1]
                if v:
                    ns_map[pfx] = v
                else:
                    ns_map.pop(pfx, None)

        prefix, local = _split_qname(name)
        ns_uri = ns_map.get(prefix)
        node = _ElementNode(
            tag=name,
            prefix=prefix,
            local_name=local,
            ns_uri=ns_uri,
            attrs=dict(attrs),
            ns_map=ns_map,
            parent=stack[-1] if stack else None,
        )
        if stack:
            stack[-1].children.append(node)
        else:
            root.append(node)
        stack.append(node)

    def end_element(_name: str) -> None:
        stack.pop()

    def char_data(data: str) -> None:
        if not stack:
            if data.strip():
                raise SamlError("xml_invalid", "unexpected text outside root element")
            return
        children = stack[-1].children
        if children and isinstance(children[-1], _TextNode):
            children[-1].data += data
        else:
            children.append(_TextNode(data))

    def comment(data: str) -> None:
        if stack:
            stack[-1].children.append(_CommentNode(data))

    def pi(target: str, data: str) -> None:
        if target.lower() == "xml-stylesheet":
            raise SamlError("xml_invalid", "xml-stylesheet processing instructions are forbidden")
        if stack:
            stack[-1].children.append(_PINode(target, data))

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.CharacterDataHandler = char_data
    parser.CommentHandler = comment
    parser.ProcessingInstructionHandler = pi

    try:
        parser.Parse(raw, True)
    except SamlError:
        raise
    except expat.ExpatError as exc:
        raise SamlError("xml_invalid", f"malformed SAML XML: {exc}") from exc

    if len(root) != 1:
        raise SamlError("xml_invalid", "SAML XML must contain exactly one root element")
    return root[0]


# --------------------------------------------------------------------------- #
# W3C Canonical XML (Exclusive C14N & Inclusive C14N)
# --------------------------------------------------------------------------- #
def _esc_text(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\r", "&#xD;")
    )


def _esc_attr(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace('"', "&quot;")
        .replace("\t", "&#x9;")
        .replace("\n", "&#xA;")
        .replace("\r", "&#xD;")
    )


def canonicalize_node(
    node: _ElementNode,
    *,
    exclusive: bool = True,
    with_comments: bool = False,
    inclusive_prefixes: Optional[set[Optional[str]]] = None,
    exclude_nodes: Optional[set[int]] = None,
) -> bytes:
    """Serialize ``node`` according to W3C Exc-C14N 1.0 or Inclusive C14N 1.0."""
    inc = inclusive_prefixes or set()
    excl = exclude_nodes or set()
    out: list[str] = []

    def _emit_element(el: _ElementNode, rendered_ns: dict[Optional[str], str], is_root: bool) -> None:
        if id(el) in excl:
            return

        new_rendered = dict(rendered_ns)
        ns_decls: list[tuple[Optional[str], str]] = []

        if exclusive:
            visibly_used: set[Optional[str]] = {el.prefix}
            for qname in el.attrs:
                if qname == "xmlns" or qname.startswith("xmlns:"):
                    continue
                p, _ = _split_qname(qname)
                if p is not None and p != "xml":
                    visibly_used.add(p)
            for p in inc:
                if p in el.ns_map or (p is None and None in rendered_ns):
                    visibly_used.add(p)

            for p in visibly_used:
                if p == "xml":
                    continue
                cur_uri = el.ns_map.get(p, "")
                prev_uri = rendered_ns.get(p)
                if p is None:
                    if cur_uri:
                        if prev_uri != cur_uri:
                            ns_decls.append((None, cur_uri))
                            new_rendered[None] = cur_uri
                    elif prev_uri:
                        ns_decls.append((None, ""))
                        new_rendered.pop(None, None)
                else:
                    if cur_uri and prev_uri != cur_uri:
                        ns_decls.append((p, cur_uri))
                        new_rendered[p] = cur_uri
        else:
            if is_root:
                for p, uri in el.ns_map.items():
                    if p == "xml" or not uri:
                        continue
                    ns_decls.append((p, uri))
                    new_rendered[p] = uri
            else:
                for qname, uri in el.attrs.items():
                    if qname == "xmlns":
                        prev = rendered_ns.get(None, "")
                        if uri != prev:
                            ns_decls.append((None, uri))
                            if uri:
                                new_rendered[None] = uri
                            else:
                                new_rendered.pop(None, None)
                    elif qname.startswith("xmlns:"):
                        p = qname.split(":", 1)[1]
                        if p == "xml":
                            continue
                        prev = rendered_ns.get(p)
                        if uri and prev != uri:
                            ns_decls.append((p, uri))
                            new_rendered[p] = uri

        # Default namespace comes first, then xmlns:prefix sorted by prefix.
        ns_decls.sort(key=lambda item: ("" if item[0] is None else item[0]))

        # Collect regular attributes (+ inherited xml:* for inclusive C14N root).
        reg_attrs: list[tuple[str, str, str, str]] = []  # (ns_uri, local, qname, value)
        present_xml_attrs: set[str] = set()
        for qname, val in el.attrs.items():
            if qname == "xmlns" or qname.startswith("xmlns:"):
                continue
            p, loc = _split_qname(qname)
            if p == "xml":
                present_xml_attrs.add(qname)
                ns_uri = NS_XML
            elif p is not None:
                ns_uri = el.ns_map.get(p, "")
            else:
                ns_uri = ""
            reg_attrs.append((ns_uri, loc, qname, val))

        if not exclusive and is_root:
            anc = el.parent
            while anc is not None:
                for qname, val in anc.attrs.items():
                    if qname.startswith("xml:") and qname not in present_xml_attrs:
                        present_xml_attrs.add(qname)
                        _, loc = _split_qname(qname)
                        reg_attrs.append((NS_XML, loc, qname, val))
                anc = anc.parent

        reg_attrs.sort(key=lambda item: (item[0], item[1]))

        out.append(f"<{el.tag}")
        for p, uri in ns_decls:
            if p is None:
                out.append(f' xmlns="{_esc_attr(uri)}"')
            else:
                out.append(f' xmlns:{p}="{_esc_attr(uri)}"')
        for _ns_uri, _loc, qname, val in reg_attrs:
            out.append(f' {qname}="{_esc_attr(val)}"')
        out.append(">")

        for ch in el.children:
            if isinstance(ch, _ElementNode):
                _emit_element(ch, new_rendered, False)
            elif isinstance(ch, _TextNode):
                out.append(_esc_text(ch.data))
            elif isinstance(ch, _CommentNode) and with_comments:
                out.append(f"<!--{ch.data}-->")
            elif isinstance(ch, _PINode):
                if ch.data:
                    out.append(f"<?{ch.target} {ch.data}?>")
                else:
                    out.append(f"<?{ch.target}?>")

        out.append(f"</{el.tag}>")

    _emit_element(node, {}, True)
    return "".join(out).encode("utf-8")


# --------------------------------------------------------------------------- #
# XMLDSig verification
# --------------------------------------------------------------------------- #
def _parse_inclusive_prefixes(transform_el: _ElementNode) -> set[Optional[str]]:
    inc = transform_el.first_child(NS_EXC_C14N, "InclusiveNamespaces")
    if inc is None:
        return set()
    plist = inc.attrs.get("PrefixList", "").strip()
    if not plist:
        return set()
    return {None if p == "#default" else p for p in plist.split()}


def _collect_unique_ids(root: _ElementNode) -> dict[str, _ElementNode]:
    """Index all ID/Id/id attributes; reject duplicates (XSW defense)."""
    ids: dict[str, _ElementNode] = {}
    stack = [root]
    while stack:
        node = stack.pop()
        for key in ("ID", "Id", "id"):
            val = node.attrs.get(key)
            if val:
                if val in ids:
                    raise SamlError("signature", f"duplicate XML ID attribute detected: {val[:64]}")
                ids[val] = node
        for ch in node.children:
            if isinstance(ch, _ElementNode):
                stack.append(ch)
    return ids


def _verify_signature_element(
    sig_el: _ElementNode,
    expected_target: _ElementNode,
    idp_cert: x509.Certificate,
    all_ids: dict[str, _ElementNode],
    *,
    allow_sha1: bool = False,
) -> None:
    """Verify a direct-child ``<ds:Signature>`` on ``expected_target``."""
    signed_info = sig_el.first_child(NS_DS, "SignedInfo")
    sig_value_el = sig_el.first_child(NS_DS, "SignatureValue")
    if signed_info is None or sig_value_el is None:
        raise SamlError("signature", "Signature missing SignedInfo or SignatureValue")

    c14n_method_el = signed_info.first_child(NS_DS, "CanonicalizationMethod")
    sig_method_el = signed_info.first_child(NS_DS, "SignatureMethod")
    if c14n_method_el is None or sig_method_el is None:
        raise SamlError("signature", "SignedInfo missing CanonicalizationMethod or SignatureMethod")

    c14n_alg = c14n_method_el.attrs.get("Algorithm", "")
    if c14n_alg not in _SUPPORTED_C14N:
        raise SamlError("signature", f"unsupported CanonicalizationMethod: {c14n_alg}")
    si_exc, si_comments = _SUPPORTED_C14N[c14n_alg]
    si_inc_prefixes = _parse_inclusive_prefixes(c14n_method_el) if si_exc else set()

    sig_alg = sig_method_el.attrs.get("Algorithm", "")
    sig_spec = _SIG_ALGS.get(sig_alg)
    if sig_spec is None:
        raise SamlError("signature", f"unsupported SignatureMethod: {sig_alg}")
    key_kind, hash_cls, is_sha1 = sig_spec
    if is_sha1 and not allow_sha1:
        raise SamlError("signature", "SHA-1 signature algorithm is disallowed")

    refs = signed_info.child_elements(NS_DS, "Reference")
    if len(refs) != 1:
        raise SamlError("signature", "SignedInfo must contain exactly one Reference")
    ref = refs[0]

    uri = ref.attrs.get("URI")
    if uri is None:
        raise SamlError("signature", "Reference missing URI attribute")
    if uri == "":
        ref_target = expected_target
    elif uri.startswith("#"):
        target_id = uri[1:]
        ref_target = all_ids.get(target_id)
        if ref_target is None:
            raise SamlError("signature", "Reference URI target not found")
        if ref_target is not expected_target:
            raise SamlError("signature", "Signature Reference does not match signed element (XSW)")
    else:
        raise SamlError("signature", "external Reference URI is forbidden")

    # Transforms: only enveloped-signature + supported C14N transforms.
    ref_exc = True
    ref_comments = False
    ref_inc_prefixes: set[Optional[str]] = set()
    exclude_nodes: set[int] = set()
    transforms_el = ref.first_child(NS_DS, "Transforms")
    if transforms_el is not None:
        for tr in transforms_el.child_elements(NS_DS, "Transform"):
            talg = tr.attrs.get("Algorithm", "")
            if talg == TRANSFORM_ENVELOPED:
                exclude_nodes.add(id(sig_el))
            elif talg in _SUPPORTED_C14N:
                ref_exc, ref_comments = _SUPPORTED_C14N[talg]
                ref_inc_prefixes = _parse_inclusive_prefixes(tr) if ref_exc else set()
            else:
                raise SamlError("signature", f"unsupported Reference Transform: {talg}")

    # Digest verification
    digest_method_el = ref.first_child(NS_DS, "DigestMethod")
    digest_val_el = ref.first_child(NS_DS, "DigestValue")
    if digest_method_el is None or digest_val_el is None:
        raise SamlError("signature", "Reference missing DigestMethod or DigestValue")
    digest_alg = digest_method_el.attrs.get("Algorithm", "")
    digest_spec = _DIGEST_ALGS.get(digest_alg)
    if digest_spec is None:
        raise SamlError("signature", f"unsupported DigestMethod: {digest_alg}")
    hash_name, d_is_sha1 = digest_spec
    if d_is_sha1 and not allow_sha1:
        raise SamlError("signature", "SHA-1 digest algorithm is disallowed")

    try:
        expected_digest = base64.b64decode("".join(digest_val_el.text().split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SamlError("signature", "invalid base64 in DigestValue") from exc

    canon_ref = canonicalize_node(
        ref_target,
        exclusive=ref_exc,
        with_comments=ref_comments,
        inclusive_prefixes=ref_inc_prefixes,
        exclude_nodes=exclude_nodes,
    )
    actual_digest = hashlib.new(hash_name, canon_ref).digest()
    if not hmac.compare_digest(actual_digest, expected_digest):
        raise SamlError("signature", "Reference digest mismatch")

    # Signature verification on canonicalized SignedInfo
    try:
        sig_bytes = base64.b64decode("".join(sig_value_el.text().split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SamlError("signature", "invalid base64 in SignatureValue") from exc

    canon_si = canonicalize_node(
        signed_info,
        exclusive=si_exc,
        with_comments=si_comments,
        inclusive_prefixes=si_inc_prefixes,
    )

    pub_key = idp_cert.public_key()
    try:
        if key_kind == "rsa":
            if not isinstance(pub_key, rsa.RSAPublicKey):
                raise SamlError("signature", "IdP certificate is not an RSA key")
            pub_key.verify(sig_bytes, canon_si, padding.PKCS1v15(), hash_cls())
        elif key_kind == "ec":
            if not isinstance(pub_key, ec.EllipticCurvePublicKey):
                raise SamlError("signature", "IdP certificate is not an EC key")
            # XMLDSig ECDSA signatures use raw IEEE P1363 (r || s); convert to DER.
            coord_size = (pub_key.curve.key_size + 7) // 8
            if len(sig_bytes) != 2 * coord_size:
                raise SamlError("signature", "invalid ECDSA signature length")
            r = int.from_bytes(sig_bytes[:coord_size], "big")
            s = int.from_bytes(sig_bytes[coord_size:], "big")
            der_sig = encode_dss_signature(r, s)
            pub_key.verify(der_sig, canon_si, ec.ECDSA(hash_cls()))
        else:
            raise SamlError("signature", "unsupported public key algorithm")
    except InvalidSignature as exc:
        raise SamlError("signature", "XML signature verification failed") from exc


# --------------------------------------------------------------------------- #
# Timestamp parsing
# --------------------------------------------------------------------------- #
def _parse_saml_time(value: Optional[str], field_name: str) -> datetime:
    if not value or not isinstance(value, str):
        raise SamlError("conditions", f"missing {field_name}")
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise SamlError("conditions", f"invalid timestamp in {field_name}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _attr_val(provider, name: str, default: Any = None) -> Any:
    if isinstance(provider, dict):
        return provider.get(name, default)
    return getattr(provider, name, default)


# --------------------------------------------------------------------------- #
# SP Metadata & AuthnRequest Builders
# --------------------------------------------------------------------------- #
def build_sp_metadata(provider: Any, acs_url: str, entity_id: str) -> str:
    """Build SAML 2.0 SP EntityDescriptor XML."""
    want_signed = "true" if _attr_val(provider, "want_assertions_signed", True) else "false"
    ed = ET.Element(
        f"{{{NS_MD}}}EntityDescriptor",
        {"entityID": entity_id},
    )
    sp = ET.SubElement(
        ed,
        f"{{{NS_MD}}}SPSSODescriptor",
        {
            "AuthnRequestsSigned": "false",
            "WantAssertionsSigned": want_signed,
            "protocolSupportEnumeration": NS_SAMLP,
        },
    )
    nid = ET.SubElement(sp, f"{{{NS_MD}}}NameIDFormat")
    nid.text = NAMEID_EMAIL
    ET.SubElement(
        sp,
        f"{{{NS_MD}}}AssertionConsumerService",
        {
            "Binding": BINDING_HTTP_POST,
            "Location": acs_url,
            "index": "1",
            "isDefault": "true",
        },
    )
    ET.register_namespace("md", NS_MD)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(ed, encoding="unicode")


def build_authn_request_url(
    provider: Any,
    acs_url: str,
    entity_id: str,
    request_id: str,
    relay_state: str,
) -> str:
    """Build HTTP-Redirect binding URL with raw DEFLATE + base64 ``SAMLRequest``."""
    idp_sso_url = str(_attr_val(provider, "idp_sso_url", "") or "").strip()
    if not idp_sso_url:
        raise SamlError("config", "idp_sso_url is required")
    issue_instant = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    req_el = ET.Element(
        f"{{{NS_SAMLP}}}AuthnRequest",
        {
            "ID": request_id,
            "Version": "2.0",
            "IssueInstant": issue_instant,
            "Destination": idp_sso_url,
            "ProtocolBinding": BINDING_HTTP_POST,
            "AssertionConsumerServiceURL": acs_url,
        },
    )
    iss_el = ET.SubElement(req_el, f"{{{NS_SAML}}}Issuer")
    iss_el.text = entity_id
    ET.SubElement(
        req_el,
        f"{{{NS_SAMLP}}}NameIDPolicy",
        {"Format": NAMEID_EMAIL, "AllowCreate": "true"},
    )
    ET.register_namespace("samlp", NS_SAMLP)
    ET.register_namespace("saml", NS_SAML)
    xml_bytes = ET.tostring(req_el, encoding="utf-8", xml_declaration=False)

    # Raw DEFLATE (wbits=-15) per SAML 2.0 Bindings Section 3.4.4.1
    compressor = zlib.compressobj(level=9, method=zlib.DEFLATED, wbits=-15)
    deflated = compressor.compress(xml_bytes) + compressor.flush()
    b64_req = base64.b64encode(deflated).decode("ascii")

    params = {"SAMLRequest": b64_req}
    if relay_state:
        params["RelayState"] = relay_state
    sep = "&" if urlsplit(idp_sso_url).query else "?"
    return idp_sso_url + sep + urlencode(params)


# --------------------------------------------------------------------------- #
# Response Validation & Parsing
# --------------------------------------------------------------------------- #
def verify_and_parse_response(
    saml_response_b64: str,
    provider: Any,
    *,
    acs_url: str,
    expected_entity_id: str,
    expected_request_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> SamlAssertion:
    """Decode, verify XMLDSig + SAML conditions, and extract assertion claims."""
    if not saml_response_b64 or not isinstance(saml_response_b64, str):
        raise SamlError("saml_response", "missing SAMLResponse")
    b64_clean = "".join(saml_response_b64.split())
    if len(b64_clean) > MAX_B64_BYTES:
        raise SamlError("xml_too_large", "SAMLResponse exceeds maximum allowed size")
    try:
        xml_bytes = base64.b64decode(b64_clean, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SamlError("saml_response", "SAMLResponse is not valid base64") from exc

    root = parse_safe_xml(xml_bytes)
    if root.ns_uri != NS_SAMLP or root.local_name != "Response":
        raise SamlError("xml_invalid", "root element must be samlp:Response")

    # Reject duplicate Assertion elements anywhere in document (XSW defense).
    all_assertions = root.find_all(NS_SAML, "Assertion")
    if len(all_assertions) != 1:
        raise SamlError("assertion", "SAMLResponse must contain exactly one Assertion")
    direct_assertions = root.child_elements(NS_SAML, "Assertion")
    if len(direct_assertions) != 1 or direct_assertions[0] is not all_assertions[0]:
        raise SamlError("assertion", "Assertion must be a direct child of Response (XSW)")
    assertion = direct_assertions[0]

    # Reject any unexpected embedded Signatures (only direct children of Response or Assertion).
    resp_sigs = root.child_elements(NS_DS, "Signature")
    assert_sigs = assertion.child_elements(NS_DS, "Signature")
    if len(resp_sigs) > 1 or len(assert_sigs) > 1:
        raise SamlError("signature", "multiple Signature elements on same node")

    # Collect unique XML IDs across entire document.
    all_ids = _collect_unique_ids(root)

    want_signed = bool(_attr_val(provider, "want_assertions_signed", True))
    allow_sha1 = bool(_attr_val(provider, "allow_sha1", False))
    any_sig = bool(resp_sigs or assert_sigs)
    if want_signed and not any_sig:
        raise SamlError("signature", "SAML response/assertion must be signed")

    # Clock setup
    current_time = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    skew_s = int(_attr_val(provider, "clock_skew_s", 60) or 0)
    skew = timedelta(seconds=max(0, min(skew_s, 300)))

    verified_signed = False
    if any_sig:
        idp_cert = load_idp_certificate(str(_attr_val(provider, "idp_x509_cert", "") or ""))
        if not (idp_cert.not_valid_before_utc <= current_time <= idp_cert.not_valid_after_utc):
            raise SamlError("cert_expired", "IdP X.509 certificate is expired or not yet valid")
        if resp_sigs:
            _verify_signature_element(resp_sigs[0], root, idp_cert, all_ids, allow_sha1=allow_sha1)
            verified_signed = True
        if assert_sigs:
            _verify_signature_element(assert_sigs[0], assertion, idp_cert, all_ids, allow_sha1=allow_sha1)
            verified_signed = True

    # Status check
    status_el = root.first_child(NS_SAMLP, "Status")
    status_code_el = status_el.first_child(NS_SAMLP, "StatusCode") if status_el else None
    status_val = status_code_el.attrs.get("Value") if status_code_el else None
    if status_val != STATUS_SUCCESS:
        raise SamlError("status", f"SAML status was not Success: {status_val!r}")

    # Destination check (when present)
    destination = root.attrs.get("Destination")
    if destination is not None and destination.rstrip("/") != acs_url.rstrip("/"):
        raise SamlError("destination", "Response Destination does not match ACS URL")

    # InResponseTo check
    resp_irt = root.attrs.get("InResponseTo")
    if expected_request_id is not None:
        if resp_irt != expected_request_id:
            raise SamlError("in_response_to", "InResponseTo does not match pending AuthnRequest")

    # Issuer check (Response and/or Assertion; at least one required, all present must match).
    # When Response is not signed, Assertion must carry a verified Issuer.
    expected_issuer = str(_attr_val(provider, "idp_entity_id", "") or "").strip()
    resp_issuer_el = root.first_child(NS_SAML, "Issuer")
    assert_issuer_el = assertion.first_child(NS_SAML, "Issuer")
    resp_issuer = resp_issuer_el.text().strip() if resp_issuer_el else None
    assert_issuer = assert_issuer_el.text().strip() if assert_issuer_el else None
    if not resp_sigs and not assert_issuer:
        raise SamlError("issuer", "missing Issuer in SAML Assertion")
    if not resp_issuer and not assert_issuer:
        raise SamlError("issuer", "missing Issuer in SAML Response and Assertion")
    for iss in (resp_issuer, assert_issuer):
        if iss is not None and iss != expected_issuer:
            raise SamlError("issuer", "Issuer does not match configured IdP entity ID")
    issuer = assert_issuer or resp_issuer or ""

    # Subject & SubjectConfirmationData
    subject_el = assertion.first_child(NS_SAML, "Subject")
    if subject_el is None:
        raise SamlError("subject", "Assertion missing Subject")
    nameid_el = subject_el.first_child(NS_SAML, "NameID")
    subject = nameid_el.text().strip() if nameid_el else ""
    if not subject:
        raise SamlError("subject", "Assertion missing NameID")

    subj_conf_els = subject_el.child_elements(NS_SAML, "SubjectConfirmation")
    if subj_conf_els:
        conf_ok = False
        last_err: Optional[SamlError] = None
        for sc in subj_conf_els:
            scd = sc.first_child(NS_SAML, "SubjectConfirmationData")
            if scd is None:
                continue
            try:
                recipient = scd.attrs.get("Recipient")
                if recipient is not None and recipient.rstrip("/") != acs_url.rstrip("/"):
                    raise SamlError("recipient", "SubjectConfirmationData Recipient mismatch")
                scd_irt = scd.attrs.get("InResponseTo")
                if expected_request_id is not None and scd_irt is not None and scd_irt != expected_request_id:
                    raise SamlError("in_response_to", "SubjectConfirmationData InResponseTo mismatch")
                noa = scd.attrs.get("NotOnOrAfter")
                if noa is not None:
                    noa_dt = _parse_saml_time(noa, "SubjectConfirmationData/@NotOnOrAfter")
                    if current_time >= noa_dt + skew:
                        raise SamlError("expired", "SubjectConfirmationData expired")
                nb = scd.attrs.get("NotBefore")
                if nb is not None:
                    nb_dt = _parse_saml_time(nb, "SubjectConfirmationData/@NotBefore")
                    if current_time + skew < nb_dt:
                        raise SamlError("not_yet_valid", "SubjectConfirmationData not yet valid")
                conf_ok = True
                break
            except SamlError as exc:
                last_err = exc
        if not conf_ok:
            raise last_err or SamlError("subject", "missing SubjectConfirmationData")

    # Conditions & AudienceRestriction
    cond_el = assertion.first_child(NS_SAML, "Conditions")
    if cond_el is None:
        raise SamlError("conditions", "Assertion missing Conditions")
    nb_attr = cond_el.attrs.get("NotBefore")
    if nb_attr is not None:
        nb_dt = _parse_saml_time(nb_attr, "Conditions/@NotBefore")
        if current_time + skew < nb_dt:
            raise SamlError("not_yet_valid", "Assertion is not yet valid")
    noa_attr = cond_el.attrs.get("NotOnOrAfter")
    if noa_attr is not None:
        noa_dt = _parse_saml_time(noa_attr, "Conditions/@NotOnOrAfter")
        if current_time >= noa_dt + skew:
            raise SamlError("expired", "Assertion has expired")

    aud_restrictions = cond_el.child_elements(NS_SAML, "AudienceRestriction")
    audiences: list[str] = []
    for ar in aud_restrictions:
        for aud_el in ar.child_elements(NS_SAML, "Audience"):
            txt = aud_el.text().strip()
            if txt:
                audiences.append(txt)
    if expected_entity_id not in audiences:
        raise SamlError("audience", "AudienceRestriction does not match SP entity ID")

    # Attributes extraction
    attributes: dict[str, list[str]] = {}
    for stmt in assertion.child_elements(NS_SAML, "AttributeStatement"):
        for attr_el in stmt.child_elements(NS_SAML, "Attribute"):
            name = attr_el.attrs.get("Name", "").strip()
            friendly = attr_el.attrs.get("FriendlyName", "").strip()
            vals = [v.text().strip() for v in attr_el.child_elements(NS_SAML, "AttributeValue") if v.text().strip()]
            if name:
                attributes.setdefault(name, []).extend(vals)
            if friendly and friendly != name:
                attributes.setdefault(friendly, []).extend(vals)

    email_attr = str(_attr_val(provider, "email_attr", "email") or "email").strip()
    groups_attr = _attr_val(provider, "groups_attr", "groups")
    groups_attr = str(groups_attr).strip() if groups_attr else ""

    email: Optional[str] = None
    if email_attr in attributes and attributes[email_attr]:
        email = attributes[email_attr][0]
    else:
        # Check common case-insensitive / URI claim aliases.
        lower_map = {k.lower(): v for k, v in attributes.items() if v}
        if email_attr.lower() in lower_map:
            email = lower_map[email_attr.lower()][0]
        else:
            for alias in _EMAIL_FALLBACK_ATTRS:
                if alias in lower_map:
                    email = lower_map[alias][0]
                    break
    if not email and "@" in subject:
        email = subject
    if email:
        email = email.strip().lower()

    groups: list[str] = []
    if groups_attr:
        if groups_attr in attributes:
            groups = list(dict.fromkeys(attributes[groups_attr]))
        else:
            lower_map = {k.lower(): v for k, v in attributes.items()}
            if groups_attr.lower() in lower_map:
                groups = list(dict.fromkeys(lower_map[groups_attr.lower()]))

    authn_stmt = assertion.first_child(NS_SAML, "AuthnStatement")
    session_index = authn_stmt.attrs.get("SessionIndex") if authn_stmt else None

    return SamlAssertion(
        subject=subject,
        issuer=issuer,
        email=email,
        groups=groups,
        attributes=attributes,
        session_index=session_index,
        in_response_to=resp_irt,
        assertion_id=assertion.attrs.get("ID"),
        signed=verified_signed,
    )
