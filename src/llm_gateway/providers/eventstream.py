"""Incremental decoder for the AWS event-stream framing (application/vnd.amazon.eventstream).

Frame layout (all integers big-endian):
    total_length u32 | headers_length u32 | prelude_crc u32 (CRC32 of the 8 bytes before)
    headers ...      | payload ...        | message_crc u32 (CRC32 of everything before)

Feed arbitrary chunks to :meth:`EventStreamDecoder.feed`; it returns every
complete message so far and keeps the remainder buffered. A CRC mismatch or an
impossible length raises :class:`EventStreamError` (the stream is unusable after).
"""

from __future__ import annotations

import struct
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, List

_PRELUDE = 12
_MIN_MESSAGE = 16
_MAX_MESSAGE = 24 * 1024 * 1024
_MAX_HEADERS = 128 * 1024


class EventStreamError(ValueError):
    pass


@dataclass
class EventMessage:
    headers: Dict[str, Any] = field(default_factory=dict)
    payload: bytes = b""

    @property
    def message_type(self) -> str:
        return str(self.headers.get(":message-type", "event"))

    @property
    def event_type(self) -> str:
        return str(self.headers.get(":event-type") or self.headers.get(":exception-type") or "")


def _crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _parse_headers(data: bytes) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    i, n = 0, len(data)
    try:
        while i < n:
            name_len = data[i]
            i += 1
            name = data[i:i + name_len].decode("utf-8")
            i += name_len
            htype = data[i]
            i += 1
            if htype == 0:
                val: Any = True
            elif htype == 1:
                val = False
            elif htype == 2:
                val = struct.unpack_from(">b", data, i)[0]
                i += 1
            elif htype == 3:
                val = struct.unpack_from(">h", data, i)[0]
                i += 2
            elif htype == 4:
                val = struct.unpack_from(">i", data, i)[0]
                i += 4
            elif htype in (5, 8):
                val = struct.unpack_from(">q", data, i)[0]
                i += 8
            elif htype in (6, 7):
                vlen = struct.unpack_from(">H", data, i)[0]
                i += 2
                raw = data[i:i + vlen]
                if len(raw) != vlen:
                    raise EventStreamError("truncated header value")
                i += vlen
                val = raw.decode("utf-8") if htype == 7 else raw
            elif htype == 9:
                val = str(uuid.UUID(bytes=data[i:i + 16]))
                i += 16
            else:
                raise EventStreamError(f"unknown header type {htype}")
            out[name] = val
    except (IndexError, struct.error, UnicodeDecodeError) as e:
        raise EventStreamError(f"malformed headers: {e}") from e
    return out


class EventStreamDecoder:
    def __init__(self) -> None:
        self._buf = bytearray()

    @property
    def pending(self) -> int:
        return len(self._buf)

    def feed(self, chunk: bytes) -> List[EventMessage]:
        self._buf.extend(chunk)
        out: List[EventMessage] = []
        while len(self._buf) >= _PRELUDE:
            total, hlen, pcrc = struct.unpack_from(">III", self._buf, 0)
            if _crc(bytes(self._buf[:8])) != pcrc:
                raise EventStreamError("prelude CRC mismatch")
            if total < _MIN_MESSAGE or total > _MAX_MESSAGE or hlen > _MAX_HEADERS or hlen > total - _MIN_MESSAGE:
                raise EventStreamError(f"invalid frame lengths total={total} headers={hlen}")
            if len(self._buf) < total:
                break
            frame = bytes(self._buf[:total])
            del self._buf[:total]
            (mcrc,) = struct.unpack_from(">I", frame, total - 4)
            if _crc(frame[:-4]) != mcrc:
                raise EventStreamError("message CRC mismatch")
            headers = _parse_headers(frame[_PRELUDE:_PRELUDE + hlen])
            out.append(EventMessage(headers=headers, payload=frame[_PRELUDE + hlen:total - 4]))
        return out


def encode_message(headers: Dict[str, str], payload: bytes) -> bytes:
    """Encode one frame with string headers (used by tests and fixtures)."""
    hbytes = bytearray()
    for name, value in headers.items():
        nb, vb = name.encode("utf-8"), str(value).encode("utf-8")
        hbytes += bytes([len(nb)]) + nb + b"\x07" + struct.pack(">H", len(vb)) + vb
    total = _PRELUDE + len(hbytes) + len(payload) + 4
    prelude = struct.pack(">II", total, len(hbytes))
    prelude += struct.pack(">I", _crc(prelude))
    body = prelude + bytes(hbytes) + payload
    return body + struct.pack(">I", _crc(body))
