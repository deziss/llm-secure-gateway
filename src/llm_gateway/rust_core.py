"""Optional Rust acceleration bridge with automatic pure-Python fallback.

Tries to import the compiled ``llm_gateway_core`` PyO3 extension (built from
``rust/llm_gateway_core`` via ``Dockerfile.rust-core``). When the extension is
not installed, identical pure-Python implementations are used transparently.
"""
from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Optional, Sequence

try:
    import llm_gateway_core as _rust  # type: ignore[import-not-found]
except Exception:
    _rust = None

RUST_CORE_AVAILABLE: bool = _rust is not None
_MODULE_NAME = "llm_gateway_core"


def backend_name() -> str:
    """Return ``"rust"`` when ``llm_gateway_core`` is loaded, else ``"python"``."""
    return "rust" if RUST_CORE_AVAILABLE else "python"


def _py_blake2b_parts(parts: Sequence[bytes | bytearray | memoryview]) -> str:
    h = hashlib.blake2b(digest_size=16)
    for part in parts:
        data = bytes(part)
        if len(data) > 0xFFFFFFFF:
            raise OverflowError("part length exceeds 4-byte unsigned integer")
        h.update(len(data).to_bytes(4, "big"))
        h.update(data)
    return h.hexdigest()


def _py_rendezvous_rank(key: str, name: str, weight: float) -> float:
    d = hashlib.blake2b(f"{key}|{name}".encode("utf-8"), digest_size=8).digest()
    u = (int.from_bytes(d, "big") + 1) / (2**64 + 1)
    return -weight / math.log(u)


def _py_has_sse_data_line(chunk: bytes | bytearray | memoryview) -> bool:
    data = bytes(chunk)
    if len(data) < 5:
        return False
    return any(line.startswith(b"data:") for line in data.replace(b"\r", b"\n").split(b"\n"))


class _PyRegexSetScanner:
    """Pure-Python fallback mirroring ``llm_gateway_core.RegexSetScanner``."""

    def __init__(self, patterns: Sequence[str], ignore_case: bool = False) -> None:
        flags = re.IGNORECASE if ignore_case else 0
        try:
            self._compiled = [re.compile(p, flags) for p in patterns]
        except re.error as exc:
            raise ValueError(str(exc)) from exc

    def is_match(self, text: str) -> bool:
        return any(rx.search(text) is not None for rx in self._compiled)

    def match_indices(self, text: str) -> list[int]:
        return [i for i, rx in enumerate(self._compiled) if rx.search(text) is not None]

    def __len__(self) -> int:
        return len(self._compiled)


if _rust is not None:
    blake2b_parts = _rust.blake2b_parts
    rendezvous_rank = _rust.rendezvous_rank
    RegexSetScanner = _rust.RegexSetScanner
    has_sse_data_line = _rust.has_sse_data_line
else:
    blake2b_parts = _py_blake2b_parts
    rendezvous_rank = _py_rendezvous_rank
    RegexSetScanner = _PyRegexSetScanner
    has_sse_data_line = _py_has_sse_data_line


def _extension_version() -> Optional[str]:
    if _rust is None:
        return None
    ver_fn = getattr(_rust, "version", None)
    if callable(ver_fn):
        try:
            return str(ver_fn())
        except Exception:
            return None
    return None


def status() -> dict[str, Any]:
    """Return runtime status metadata for diagnostics and health reporting."""
    return {
        "available": RUST_CORE_AVAILABLE,
        "backend": backend_name(),
        "module": _MODULE_NAME,
        "version": _extension_version(),
    }


__all__ = [
    "RUST_CORE_AVAILABLE",
    "backend_name",
    "blake2b_parts",
    "rendezvous_rank",
    "RegexSetScanner",
    "has_sse_data_line",
    "status",
]
