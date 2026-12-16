"""413 oversized-request recovery: split, digest, reduce.

Why this exists
---------------
An agent that re-sends its whole running context hits two different ceilings:

* a proxy in front of the gateway (nginx's ``client_max_body_size``, 1m by
  default) which rejects the request with an HTML 413 page before the gateway
  ever sees it -- nothing here can help those, so the deployment must raise
  that limit (see ``nginx.conf``);
* the gateway's own ``MAX_REQUEST_BYTES`` guard, or an upstream that answers
  413 / 400 context-length error. Those *are* recoverable, and this module is
  how.

The recovery is a map-reduce over the conversation, and it is deliberately
lossy -- it is a fallback, not a second tier of quality:

1. ``body_budget.plan_chunks`` cuts the oversized payload into digest pieces
   plus a final piece that still holds the live question.
2. Each digest piece is sent to a *helper* model, which compresses it to
   factual notes (map).
3. The notes are concatenated and sent as the context of the original request,
   so the real model answers the real question with a condensed history
   (reduce).

Operational knobs (``SystemSetting`` rows, editable in the admin UI, or the
same-named env vars):

``CONTEXT_RECOVERY_ENABLED``            default ``false`` -- off unless asked for
``CONTEXT_RECOVERY_MODEL``              helper model; empty = the request's model
``CONTEXT_RECOVERY_MAX_CHUNKS``         digest calls per request (default 12)
``CONTEXT_RECOVERY_SUMMARY_TOKENS``     cap per digest answer (default 512)

The response carries ``X-Gateway-Context-Recovery: split`` plus chunk counts so
operators can see it happened, and the OpenTelemetry span records the split.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional

import httpx

from .. import config
from ..config import _bounded_int  # noqa: PLC2701 (single source of clamping rules)
from .body_budget import (
    BodyTooLargeError,
    Piece,
    approx_tokens,
    content_to_text,
    drop_non_essential,
    messages_from,
    plan_chunks,
    truncate_text,
)

logger = logging.getLogger(__name__)

RECOVERY_HEADER = "X-Gateway-Context-Recovery"

# Env-var fallbacks for the SystemSetting rows (settings win when present).
CONTEXT_RECOVERY_MAX_CHUNKS = _bounded_int("CONTEXT_RECOVERY_MAX_CHUNKS", 12, 1, 64)
CONTEXT_RECOVERY_SUMMARY_TOKENS = _bounded_int("CONTEXT_RECOVERY_SUMMARY_TOKENS", 512, 32, 8192)

DIGEST_SYSTEM = (
    "You are a context compressor inside an LLM gateway. A client's conversation "
    "was too large to send as-is, so it arrives in numbered parts. Rewrite this "
    "part as dense factual notes that let another model continue the task "
    "without seeing the original. Keep: verbatim file paths, symbols, errors and "
    "stack traces, commands and their output results, decisions and constraints, "
    "the user's explicit requirements, and any unfinished work. Drop pleasantries "
    "and prose that carries no facts. Never answer the user and never invent "
    "details. Output only the notes."
)

REDUCE_PREFIX = (
    "Your client's previous context was too large to forward, so the gateway "
    "compressed it into the notes below. Use them as background and answer the "
    "final user message normally; do not mention the compression unless asked.\n\n"
    "--- compressed context ---\n"
)

REDUCE_SUFFIX = "\n--- end of compressed context ---\n"


@dataclass
class RecoveryConfig:
    enabled: bool = False
    helper_model: str = ""
    max_chunks: int = CONTEXT_RECOVERY_MAX_CHUNKS
    summary_tokens: int = CONTEXT_RECOVERY_SUMMARY_TOKENS
    # Byte budget for each generated piece. Derived from MAX_REQUEST_BYTES.
    piece_bytes: int = 0

    def __bool__(self) -> bool:  # pragma: no cover - convenience for callers
        return self.enabled


@dataclass
class RecoveryOutcome:
    """Result of a recovery attempt, for logging, tracing and headers."""

    attempted: bool = False
    succeeded: bool = False
    digests: int = 0
    lossy: bool = False
    reason: str = ""
    helper_model: str = ""
    original_bytes: int = 0
    final_bytes: int = 0

    def headers(self) -> dict:
        if not self.attempted:
            return {}
        return {
            RECOVERY_HEADER: "split" if self.succeeded else "skipped",
            "X-Gateway-Context-Digests": str(self.digests),
            "X-Gateway-Context-Lossy": "true" if self.lossy else "false",
        }


def recovery_view_from_env() -> RecoveryConfig:
    """What the middleware can know without a DB session (env vars only).

    Used to decide whether an oversized body is worth letting through at all and
    to word the 413 error. The router re-reads the SystemSettings, which win.
    """
    return RecoveryConfig(
        enabled=config.CONTEXT_RECOVERY_ENABLED,
        helper_model=os.getenv("CONTEXT_RECOVERY_MODEL", ""),
    )


async def load_recovery_config(config_service, session, request_bytes: int,
                               limit_bytes: int) -> RecoveryConfig:
    """Read the recovery settings, falling back to env values."""
    async def _str(key: str, default: str) -> str:
        try:
            value = await config_service.get_setting(session, key, default)
        except Exception as exc:  # settings table unavailable / DB hiccup
            logger.debug("Recovery setting %s unavailable: %s", key, exc)
            return default
        return (value or default).strip() if isinstance(value, str) else str(value).strip()

    cfg = RecoveryConfig()
    cfg.enabled = (await _str("CONTEXT_RECOVERY_ENABLED", "false")).lower() == "true"
    cfg.helper_model = await _str("CONTEXT_RECOVERY_MODEL", os.getenv("CONTEXT_RECOVERY_MODEL", ""))
    try:
        cfg.max_chunks = int(await _str("CONTEXT_RECOVERY_MAX_CHUNKS",
                                        str(CONTEXT_RECOVERY_MAX_CHUNKS)))
    except ValueError:
        pass
    try:
        cfg.summary_tokens = int(await _str("CONTEXT_RECOVERY_SUMMARY_TOKENS",
                                           str(CONTEXT_RECOVERY_SUMMARY_TOKENS)))
    except ValueError:
        pass
    cfg.max_chunks = max(1, min(64, cfg.max_chunks))
    cfg.summary_tokens = max(32, min(8192, cfg.summary_tokens))
    # One third of the client-facing limit leaves headroom for the reduce
    # prompt's own scaffolding (instructions, digest notes, JSON escaping).
    cfg.piece_bytes = max(2048, int(limit_bytes * 0.33)) if limit_bytes else 0
    _ = request_bytes
    return cfg


def upstream_says_oversized(status_code: int, text: str) -> bool:
    """True when an upstream 4xx actually means "your request was too big".

    413 always counts. A 400 counts only when the error text names a context /
    token / document-length problem, which is how vLLM, OpenAI and Anthropic
    report it; the byte limit here is unrelated to those and the recovery is
    still the right response.
    """
    if status_code == 413:
        return True
    if status_code not in (400, 422):
        return False
    from .context_window import is_context_length_error  # local: avoids import cycles
    if is_context_length_error(status_code, text or ""):
        return True
    low = (text or "").lower()
    needles = (
        "context length", "context_length", "maximum context", "context window",
        "too many tokens", "reduce the length", "input is too long",
        "input length", "prompt is too long", "max_tokens", "token limit",
        "request entity too large", "too large", "exceeds the available space",
        "string too long",
    )
    return any(n in low for n in needles)


def _digest_prompt(piece: Piece) -> list[dict]:
    """Digest call: original instructions + the piece + the compress instruction.

    Keeping the client's own system prompt in the digest call is what preserves
    tool-calling and output-format rules through the compression; without it the
    model would answer in prose and the agent would choke.
    """
    from .body_budget import INSTRUCTION_ROLES

    instr = [m for m in piece.messages if str(m.get("role")) in INSTRUCTION_ROLES]
    rest = [m for m in piece.messages if str(m.get("role")) not in INSTRUCTION_ROLES]
    return instr + rest + [{"role": "user", "content": DIGEST_SYSTEM}]


def build_messages_too_large_error(limit_bytes: int, actual_bytes: int,
                                   recovery: RecoveryConfig,
                                   reason: str) -> dict:
    """OpenAI-shaped error body for an oversized request.

    The message is written for the *agent* that sent it: it states the limit,
    the offending size, what the gateway did or could not do, and the two
    concrete things a well-behaved client can change. A generic
    "413 Request Entity Too Large" is what nginx sends and is what left the user
    staring at an HTML page.
    """
    mb = lambda n: f"{n / (1024 * 1024):.2f} MB"  # noqa: E731
    if reason and not recovery.enabled:
        did = f"Gateway context recovery did not produce a smaller request: {reason}."
    elif recovery.enabled and reason:
        did = f"Gateway context recovery was enabled but did not run: {reason}."
    elif recovery.enabled:
        did = ("Gateway context recovery is enabled and will compress the context "
               "on the next retry.")
    else:
        did = ("Gateway context recovery is disabled, so the request was not "
               "split. Set CONTEXT_RECOVERY_ENABLED=true (admin > Settings) to let "
               "the gateway compress oversized contexts with a helper model.")
    return {
        "error": {
            "message": (
                f"Request body is {mb(actual_bytes)}, over the gateway limit of "
                f"{mb(limit_bytes)}. {did} To avoid this: trim the conversation "
                "history / tool results you resend, or ask an admin to raise "
                "MAX_REQUEST_BYTES and nginx client_max_body_size together."
            ),
            "type": "request_too_large",
            "code": "context_recovery_available" if recovery.enabled else "request_too_large",
            "param": None,
            "limit_bytes": limit_bytes,
            "actual_bytes": actual_bytes,
            "recovery_enabled": recovery.enabled,
            "recovery_model": recovery.helper_model or None,
        }
    }


class ContextRecoverer:
    """Runs the map-reduce recovery for one request."""

    def __init__(self, cfg: RecoveryConfig, send):
        """``send(payload) -> (status_code, response_dict)`` for a non-stream call.

        The caller supplies the transport so recovery rides the gateway's
        existing backend resolution, auth, circuit breaker and retries instead
        of inventing its own.
        """
        self.cfg = cfg
        self._send = send

    async def _digest(self, piece: Piece, model: str, outcome: RecoveryOutcome) -> Optional[str]:
        payload = drop_non_essential({
            "model": model,
            "messages": _digest_prompt(piece),
            "stream": False,
            "temperature": 0.1,
            "max_tokens": self.cfg.summary_tokens,
        })
        try:
            status, data = await self._send(payload)
        except Exception as exc:  # noqa: BLE001 - recovery must never mask the original error
            logger.warning("Context recovery digest call failed: %s", exc)
            outcome.reason = f"digest call failed: {type(exc).__name__}"
            return None
        if status >= 400:
            err = data.get("error") if isinstance(data, dict) else None
            detail = err.get("message") if isinstance(err, dict) else str(data)[:200]
            logger.warning("Context recovery digest rejected (%s): %s", status, detail)
            outcome.reason = f"digest upstream status {status}"
            return None
        text = _text_of(data)
        if not text.strip():
            outcome.reason = "digest returned empty content"
            return None
        return text.strip()

    async def recover(self, body: dict, model: str,
                      outcome: RecoveryOutcome) -> Optional[dict]:
        """Return a reduced payload for ``body``, or None if recovery cannot help."""
        out = outcome
        messages = messages_from(body)
        if not messages:
            out.reason = "payload has no messages array to condense"
            return None
        try:
            pieces = plan_chunks(messages, self.cfg.piece_bytes, max_chunks=self.cfg.max_chunks)
        except BodyTooLargeError as exc:
            out.reason = str(exc)
            return None

        digests = [p for p in pieces if p.kind == "digest"]
        final = pieces[-1]
        out.digests = len(digests)
        out.lossy = any(p.lossy for p in pieces) or out.lossy
        if not digests:
            out.reason = "split produced no digest pieces"
            return None

        helper = self.cfg.helper_model or model
        out.helper_model = helper
        notes: list[str] = []
        for i, piece in enumerate(digests, start=1):
            note = await self._digest(piece, helper, out)
            if note is None:
                out.reason = out.reason or f"digest {i}/{len(digests)} failed"
                return None
            # Bound each note so N digests cannot re-inflate past the budget.
            notes.append(f"[context part {i}/{len(digests)}]\n{note}")

        # Fit the notes into whatever the live piece did not use, so the reduced
        # payload is inside the same budget the pieces were planned against --
        # the client's stream flag and parameters are preserved untouched.
        room = max(512, self.cfg.piece_bytes - final.size())
        summary = truncate_text(REDUCE_PREFIX + "\n\n".join(notes) + REDUCE_SUFFIX, room)
        reduced = dict(body)
        reduced["messages"] = _with_summary(final.messages, summary)
        reduced["model"] = model
        out.succeeded = True
        out.final_bytes = len(json.dumps(reduced, ensure_ascii=False,
                                        default=str).encode("utf-8", errors="ignore"))
        logger.info("Context recovery: %d digest(s) via '%s', %d bytes -> %d bytes%s",
                    out.digests, helper, out.original_bytes, out.final_bytes,
                    " (lossy)" if out.lossy else "")
        return reduced


def _with_summary(pieces_messages: list[dict], summary: str) -> list[dict]:
    """Insert the compressed-context note before the live turn."""
    msgs = list(pieces_messages)
    tail = msgs.pop() if msgs else {"role": "user", "content": ""}
    msgs.append({"role": "user", "content": summary})
    msgs.append(tail)
    return msgs


def _text_of(data: Any) -> str:
    """Answer text out of an OpenAI-shaped (or Ollama/Anthropic-ish) response."""
    if not isinstance(data, dict):
        return ""
    try:
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        text = msg.get("content")
        if isinstance(text, str) and text:
            return text
        if isinstance(text, list):
            return content_to_text(text)
        if isinstance(choice.get("text"), str):
            return choice["text"]
    except (AttributeError, IndexError, TypeError):
        pass
    if isinstance(data.get("response"), str):  # ollama /api/generate
        return data["response"]
    if isinstance(data.get("content"), list):  # anthropic /v1/messages
        return content_to_text(data["content"])
    return ""


def estimate_body_tokens(body: dict) -> int:
    """Approximate prompt tokens of a chat payload (for logging only)."""
    total = 0
    for msg in messages_from(body) or []:
        total += approx_tokens(content_to_text(msg.get("content")))
    return total
