"""Request-body budgeting and condensation for oversized agent requests.

A coding agent (Copilot CLI, Claude Code, aider, ...) re-sends its whole running
context on every call. That routinely exceeds both a reverse proxy's
``client_max_body_size`` (nginx's default is 1m, and it answers with an HTML 413
page the agent cannot parse) and the target model's own context window.

This module answers two questions and nothing else:

* :func:`body_size` -- how big is this payload on the wire (no JSON re-parse of
  the whole tree needed by callers that already have a byte count).
* :func:`plan_chunks` -- turn a too-large chat payload into an ordered list of
  in-budget pieces: several *digest* pieces that can be summarised, and one
  *final* piece that still contains the real question.

Token counting is deliberately an estimate (chars/4). tiktoken is not a
dependency and the goal is a byte budget, not an exact token budget: being
conservative costs one extra digest call, being optimistic costs a 413.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

# Roles whose content must survive into every piece: they carry the agent's
# instructions, tool descriptions and output contract.
INSTRUCTION_ROLES = ("system", "developer")

# Instructions are re-prepended to each digest piece and to the final piece.
# Cap so a 200 KB system prompt does not eat the whole budget on its own.
MAX_INSTRUCTION_BYTES = 8_192

# Rough chars-per-token divisor for the estimate above.
_CHARS_PER_TOKEN = 4

_TRUNCATION_MARK = "…[truncated by gateway]"
_TRUNCATION_MARK_BYTES = len(_TRUNCATION_MARK.encode("utf-8"))
_PART_MARK = "[continuation {i}/{n} of a large message, gateway-split]"


class BodyTooLargeError(Exception):
    """Raised when a payload cannot be made to fit even after condensing."""


def approx_tokens(text: str) -> int:
    """Cheap token estimate for budget decisions (never for billing)."""
    return max(1, len(text) // _CHARS_PER_TOKEN) if text else 0


def content_to_text(content: Any) -> str:
    """Flatten an OpenAI-style ``content`` (str | list of parts) to plain text.

    Non-text parts (image/audio) are represented by a placeholder so the byte
    budget accounts for them and the summariser knows they were dropped.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, bytes):
        return content.decode("utf-8", errors="replace")
    if isinstance(content, dict):
        return content_to_text(content.get("text") or content.get("content") or "")
    if isinstance(content, (list, tuple)):
        out: list[str] = []
        for part in content:
            if isinstance(part, str):
                out.append(part)
                continue
            if isinstance(part, dict):
                ptype = str(part.get("type") or "")
                if ptype == "text" or "text" in part:
                    out.append(str(part.get("text") or ""))
                elif ptype in ("image_url", "input_audio", "audio", "image"):
                    out.append("[non-text content omitted]")
                elif "content" in part:
                    out.append(content_to_text(part.get("content")))
                else:
                    out.append(json.dumps(part, ensure_ascii=False, default=str))
            else:
                out.append(str(part))
        return "\n".join(x for x in out if x)
    return str(content)


def _msg_bytes(message: dict) -> int:
    try:
        return len(json.dumps(message, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return len(str(message).encode("utf-8", errors="replace"))


def body_size(body: Any, raw: Optional[bytes] = None) -> int:
    """Size of the request body in bytes.

    ``raw`` is used when the caller already has the exact wire bytes; otherwise
    the serialised dict is measured, which is what gets sent upstream.
    """
    if raw is not None:
        return len(raw)
    if body is None:
        return 0
    if isinstance(body, (bytes, bytearray)):
        return len(body)
    if isinstance(body, str):
        return len(body.encode("utf-8"))
    try:
        return len(json.dumps(body, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return len(str(body).encode("utf-8", errors="replace"))


def truncate_text(text: str, budget_bytes: int) -> str:
    """Keep the *start* of ``text`` within ``budget_bytes`` of UTF-8."""
    encoded = text.encode("utf-8")
    if len(encoded) <= budget_bytes:
        return text
    mark = _TRUNCATION_MARK.encode("utf-8")
    keep = max(0, budget_bytes - len(mark))
    return encoded[:keep].decode("utf-8", errors="ignore") + _TRUNCATION_MARK


def truncate_tail(text: str, budget_bytes: int) -> str:
    """Keep the *end* of ``text``.

    Used for a live question that is itself oversized: the ask is at the end, so
    dropping the head is the only lossy option that still answers the client.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= budget_bytes:
        return text
    mark = _TRUNCATION_MARK.encode("utf-8")
    keep = max(0, budget_bytes - len(mark))
    tail = encoded[-keep:].decode("utf-8", errors="ignore")
    return _TRUNCATION_MARK + tail


def _largest_prefix(text: str, size_of, limit: int) -> int:
    """Longest character prefix of ``text`` whose measured size fits ``limit``.

    ``size_of`` measures the *serialised* candidate (escaping included), which is
    what the byte budget actually applies to -- measuring raw characters would
    under-count newlines and quotes and produce over-budget pieces.
    """
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if size_of(text[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _split_text(text: str, piece_bytes: int) -> list[str]:
    """Cut text into <= ``piece_bytes`` UTF-8 chunks, preferring line breaks."""
    encoded = text.encode("utf-8")
    if len(encoded) <= piece_bytes:
        return [text] if text else []
    pieces: list[str] = []
    remaining = text
    while remaining:
        data = remaining.encode("utf-8")
        if len(data) <= piece_bytes:
            pieces.append(remaining)
            break
        # Decode the boundary defensively so a multi-byte character is not cut.
        cut = piece_bytes
        chunk = data[:cut].decode("utf-8", errors="ignore")
        nl = chunk.rfind("\n")
        # Use a line break only if it keeps the piece reasonably full, else cut
        # mid-line: a mid-line cut is fine for a summariser, an underfull piece
        # just means more calls.
        cut = (nl + 1) if nl > piece_bytes // 2 else len(chunk.encode("utf-8"))
        piece = remaining.encode("utf-8")[:cut].decode("utf-8", errors="ignore")
        if not piece:  # pathological budget; make progress anyway
            piece = remaining[:1]
        pieces.append(piece)
        remaining = remaining[len(piece):]
    return pieces


def _instructions(messages: list[dict]) -> list[dict]:
    """Leading system/developer messages, byte-capped in total."""
    out: list[dict] = []
    used = 0
    for msg in messages:
        role = str(msg.get("role") or "")
        if role not in INSTRUCTION_ROLES:
            break
        budget = MAX_INSTRUCTION_BYTES - used
        if budget <= 0:
            break
        text = truncate_text(content_to_text(msg.get("content")), max(128, budget))
        used += body_size({"role": role, "content": text})
        out.append({"role": role, "content": text})
    return out


@dataclass
class Piece:
    """One in-budget request derived from an oversized payload."""

    messages: list[dict]
    kind: str = "digest"  # "digest" | "final"
    # True when content was dropped (single message too large to keep whole).
    lossy: bool = False
    extras: dict = field(default_factory=dict)

    def size(self) -> int:
        return body_size({"messages": self.messages})


def plan_chunks(
    messages: list[dict],
    budget_bytes: int,
    max_chunks: int = 12,
    summary_reserve_bytes: int = 32_768,
) -> list[Piece]:
    """Split an oversized ``messages`` list into in-budget pieces.

    Invariants:

    * every returned piece serialises to at most ``budget_bytes``;
    * the last piece is ``kind == "final"`` and contains the last message
      verbatim (the live question), so the answer addresses what was actually
      asked;
    * leading system/developer instructions are present in every piece.

    Raises :class:`BodyTooLargeError` only when even a single empty-ish piece
    cannot fit the budget (i.e. the caller passed an absurd budget) or the
    number of digest pieces exceeds ``max_chunks`` with nothing trimmable left.
    """
    if budget_bytes < 512:
        raise BodyTooLargeError(f"budget too small to build a piece: {budget_bytes}")
    if not isinstance(messages, list) or not messages:
        raise BodyTooLargeError("no messages to condense")

    instr = _instructions(messages)
    instr_size = body_size(instr) if instr else 0
    if instr_size >= budget_bytes:
        raise BodyTooLargeError("system instructions alone exceed the budget")

    body = messages[len(instr):]
    # The final message is the live turn; it never goes into a digest piece.
    tail = body[-1] if body else {"role": "user", "content": ""}
    context = body[:-1]

    def user_msg(text: str, lossy: bool = False) -> Piece:
        return Piece(messages=[{"role": "user", "content": text}], kind="digest", lossy=lossy)

    def user(content: str) -> dict:
        return {"role": "user", "content": content}

    def piece_bytes(msgs: list[dict]) -> int:
        return body_size({"messages": msgs})

    def digest_piece(text: str, lossy_flag: bool) -> Piece:
        # Instructions are re-prepended so tool schemas / output contracts
        # survive compression.
        return Piece(messages=list(instr) + [user(text)], kind="digest", lossy=lossy_flag)

    def fits_with(content: str) -> bool:
        return piece_bytes(list(instr) + [user(content)]) <= budget_bytes

    def longest_fitting(content: str) -> str:
        """Largest prefix of ``content`` that makes a whole piece fit the budget."""
        n = _largest_prefix(content, lambda t: piece_bytes(list(instr) + [user(t)]),
                            budget_bytes)
        return content[:n]

    def flush() -> None:
        if buf:
            digest_pieces.append(digest_piece("\n\n".join(buf), lossy))
            buf.clear()

    buf: list[str] = []
    digest_pieces: list[Piece] = []
    lossy = False

    for msg in context:
        role = str(msg.get("role") or "user")
        text = content_to_text(msg.get("content"))
        if not text.strip():
            continue
        rendered = f"[{role}] {text}"

        if not fits_with(rendered):
            # Bigger than a whole piece: cut it into in-budget chunks
            # (splitting loses nothing, so the piece is not marked lossy).
            flush()
            remaining = rendered
            while remaining:
                chunk = longest_fitting(remaining) or remaining[:1]
                digest_pieces.append(digest_piece(chunk, lossy))
                remaining = remaining[len(chunk):]
            continue

        if buf and not fits_with("\n\n".join(buf + [rendered])):
            flush()
        buf.append(rendered)
    flush()

    if max_chunks and len(digest_pieces) > max_chunks:
        # Newest context is the most useful; drop from the oldest end and say so.
        dropped = len(digest_pieces) - max_chunks
        digest_pieces = digest_pieces[dropped:]
        lossy = True
        for piece in digest_pieces:
            piece.lossy = True

    tail = dict(tail)
    final_instr = list(instr)
    base_size = piece_bytes(final_instr + [tail])
    if base_size > budget_bytes:
        # The live question itself is oversized: keep its END (that is where the
        # ask is) and mark the result lossy.
        role = str(tail.get("role") or "user")
        text = content_to_text(tail.get("content"))
        # Measure the whole candidate piece (escaping and JSON framing included)
        # so the result is guaranteed in budget, then keep the END of the text.
        def tail_size(reversed_prefix: str) -> int:
            return piece_bytes(final_instr + [
                {"role": role, "content": _TRUNCATION_MARK + reversed_prefix[::-1]}])
        n = _largest_prefix(text[::-1], tail_size, budget_bytes - _TRUNCATION_MARK_BYTES)
        tail = {"role": role, "content": _TRUNCATION_MARK + text[::-1][:n][::-1]}
        lossy = True
        base_size = piece_bytes(final_instr + [tail])
    # Room left over for the compressed notes; the recovery layer fills it.
    reserve = min(summary_reserve_bytes, max(0, budget_bytes - base_size)) if digest_pieces else 0
    final = Piece(messages=final_instr + [tail], kind="final", lossy=lossy,
                  extras={"needs_summary_slot": bool(digest_pieces),
                          "summary_reserve_bytes": reserve})
    if final.size() > budget_bytes:
        raise BodyTooLargeError(
            f"live request alone is {final.size()} bytes, over the {budget_bytes} byte budget"
        )
    return digest_pieces + [final]


def fits(body: Any, limit_bytes: int, raw: Optional[bytes] = None) -> bool:
    """Convenience predicate used by the router."""
    return body_size(body, raw) <= limit_bytes


def messages_from(body: Any) -> Optional[list[dict]]:
    """The ``messages`` list of a chat payload, or None if it has no usable one.

    Recovery only understands chat payloads. ``prompt``-style bodies (text
    completions) are a single opaque blob: summarising it would destroy the
    thing being completed, so those requests keep failing with a clear error.
    """
    if not isinstance(body, dict):
        return None
    msgs = body.get("messages")
    if isinstance(msgs, list) and msgs and all(isinstance(m, dict) for m in msgs):
        return msgs
    return None


def drop_non_essential(body: dict, keep_keys: Iterable[str] = ()) -> dict:
    """Copy of ``body`` without the fields that make a payload big and useless
    for a summariser (tool schemas, image data, client bookkeeping).

    Used for digest calls only; the final call keeps the client's parameters.
    """
    keep = {"model", "messages", "stream", "temperature", "top_p", "max_tokens",
            "max_completion_tokens", "stop", "user", *keep_keys}
    out = {k: v for k, v in body.items() if k in keep}
    messages = []
    for msg in out.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        clean = {"role": msg.get("role", "user"), "content": content_to_text(msg.get("content"))}
        if msg.get("name"):
            clean["name"] = msg["name"]
        messages.append(clean)
    out["messages"] = messages
    out.pop("tools", None)
    out.pop("tool_choice", None)
    out.pop("response_format", None)
    out.pop("audio", None)
    out.pop("modalities", None)
    return out
