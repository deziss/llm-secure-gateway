"""Tier 3: Hybrid keyword + metadata + vector memory retrieval with provenance.

Coding agents need exact identifier recall (``shared-lib.git``, file paths,
symbol names, error codes) *as well as* semantic similarity. Pure embedding
search misses exact strings, so retrieval combines:
- Exact identifier matches (paths, symbols, URLs, flags)
- Normalized keyword overlap
- Metadata tag filtering (``repo``, ``branch``, ``kind``, ``paths``)
- Optional cosine similarity when query/item embeddings are provided
- Recency boost

Retrieved items carry MemTrace-style provenance tags (``ref_id``,
``captured_at``, optional ``repo_rev``) so downstream models know to re-verify
code references if the repository may have moved on.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from ..services.body_budget import approx_tokens

_ID_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]+\.[A-Za-z0-9]+")
_ID_URL_RE = re.compile(r"[A-Za-z0-9_.\-]+\.git|https?://[^\s'\"<>]+")
_ID_SYM_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+){1,}\b|\b[A-Z][a-zA-Z0-9]{2,}\b")
_WORD_RE = re.compile(r"[a-z0-9_.\-/]{3,}", re.I)
_STOP = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "have", "has", "had", "not", "but", "you", "your", "can", "will", "all",
    "into", "what", "when", "where", "how", "why", "please", "update", "fix",
})


@dataclass
class RetrievedMemory:
    ref_id: str
    score: float
    snippet: str
    kind: str
    tool_name: Optional[str] = None
    paths: list[str] = field(default_factory=list)
    captured_at: Optional[str] = None
    repo_rev: Optional[str] = None
    token_estimate: int = 0


def extract_identifiers(text: str) -> list[str]:
    """Extract high-signal coding identifiers (paths, git URLs, symbols)."""
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for pat in (_ID_URL_RE, _ID_PATH_RE, _ID_SYM_RE):
        for m in pat.findall(text):
            tok = m.strip()
            low = tok.lower()
            if tok and low not in seen and low not in _STOP:
                seen.add(low)
                out.append(tok)
    return out[:32]


def _keywords(text: str) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(text or "") if w.lower() not in _STOP}


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return max(0.0, dot / (na * nb))


def _best_snippet(text: str, terms: set[str], max_chars: int = 600) -> str:
    """Slice a focused window around the first matching identifier/keyword."""
    if len(text) <= max_chars:
        return text.strip()
    low = text.lower()
    best_pos = 0
    for term in sorted(terms, key=len, reverse=True):
        pos = low.find(term.lower())
        if pos >= 0:
            best_pos = max(0, pos - 120)
            break
    snippet = text[best_pos: best_pos + max_chars].strip()
    if best_pos > 0:
        snippet = "…" + snippet
    if best_pos + max_chars < len(text):
        snippet += "…"
    return snippet


def rank_memories(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    query_embedding: Optional[list[float]] = None,
    filters: Optional[dict[str, str]] = None,
    top_k: int = 5,
    token_budget: int = 2000,
) -> list[RetrievedMemory]:
    """Hybrid-rank candidate archived blobs/memories within ``token_budget``."""
    if not query or not candidates:
        return []
    identifiers = extract_identifiers(query)
    id_low = {i.lower() for i in identifiers}
    q_words = _keywords(query)
    filters = filters or {}

    scored: list[tuple[float, dict[str, Any], str]] = []
    n = max(1, len(candidates))
    for idx, item in enumerate(candidates):
        meta = item.get("meta") or {}
        if filters.get("kind") and item.get("kind") != filters["kind"]:
            continue
        if filters.get("repo") and meta.get("repo") != filters["repo"]:
            continue
        if filters.get("branch") and meta.get("branch") != filters["branch"]:
            continue

        content = str(item.get("content") or item.get("summary_stub") or "")
        low = content.lower()
        paths = [str(p) for p in (meta.get("paths") or [])]

        # Exact identifier & file-path matches carry strong weight for coding agents.
        id_hits = sum(1 for ident in id_low if ident in low or any(ident in p.lower() for p in paths))
        c_words = _keywords(content[:8000])
        kw_overlap = (len(q_words & c_words) / len(q_words)) if q_words else 0.0
        emb = item.get("embedding")
        vec_score = _cosine(query_embedding, emb) if (query_embedding and isinstance(emb, list)) else 0.0
        # Candidates are typically ordered newest-first.
        recency = 1.0 - (idx / n)

        score = (0.45 * min(1.0, id_hits / max(1, len(id_low))) if id_low else 0.0)
        score += 0.30 * kw_overlap
        score += 0.20 * vec_score
        score += 0.05 * recency
        if score <= 0.02:
            continue
        snippet = _best_snippet(content, id_low | q_words)
        scored.append((score, item, snippet))

    scored.sort(key=lambda t: t[0], reverse=True)
    out: list[RetrievedMemory] = []
    used = 0
    for score, item, snippet in scored:
        if len(out) >= top_k:
            break
        tok = approx_tokens(snippet) + 20
        if used + tok > token_budget and out:
            break
        meta = item.get("meta") or {}
        out.append(RetrievedMemory(
            ref_id=str(item.get("ref_id") or ""),
            score=round(score, 4),
            snippet=snippet,
            kind=str(item.get("kind") or "tool_output"),
            tool_name=item.get("tool_name"),
            paths=[str(p) for p in (meta.get("paths") or [])][:6],
            captured_at=item.get("created_at") or meta.get("captured_at"),
            repo_rev=meta.get("repo_rev"),
            token_estimate=tok,
        ))
        used += tok
    return out


def format_retrieved_block(memories: list[RetrievedMemory]) -> str:
    """Render tail-appendable provenance-tagged memory context."""
    if not memories:
        return ""
    lines = [
        "[Retrieved session memories — historical snapshots; verify file/repo details before relying on them]"
    ]
    for m in memories:
        tags = [f"ref={m.ref_id}", f"kind={m.kind}"]
        if m.tool_name:
            tags.append(f"tool={m.tool_name}")
        if m.repo_rev:
            tags.append(f"repo_rev={m.repo_rev}")
        if m.captured_at:
            tags.append(f"captured={m.captured_at}")
        lines.append(f"- ({', '.join(tags)})\n  {m.snippet}")
    return "\n".join(lines)
