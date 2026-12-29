"""Deterministic classifier splitting messages/payloads into typed ContextSegments."""
from __future__ import annotations

import csv
import io
import json
import re
from decimal import Decimal
from typing import Any, Mapping, Sequence

from .types import (
    CompactionStrategy,
    ContextSegment,
    SegmentType,
    SourceRef,
    stable_hash,
)

# Default strategy mapping: structured/numerical/relationship/code/error/state
# must never be flattened via lossy semantic LLM summarization.
_DEFAULT_STRATEGIES: dict[SegmentType, CompactionStrategy] = {
    SegmentType.CONVERSATION: CompactionStrategy.SEMANTIC,
    SegmentType.INSTRUCTION: CompactionStrategy.NO_COMPACTION,
    SegmentType.STRUCTURED_DATA: CompactionStrategy.STRUCTURED,
    SegmentType.NUMERICAL_FACT: CompactionStrategy.NO_COMPACTION,
    SegmentType.ENTITY_RELATIONSHIP: CompactionStrategy.NO_COMPACTION,
    SegmentType.RAG_EVIDENCE: CompactionStrategy.EVIDENCE_PRESERVING,
    SegmentType.TOOL_OUTPUT: CompactionStrategy.STRUCTURED,
    SegmentType.DECISION: CompactionStrategy.EVIDENCE_PRESERVING,
    SegmentType.CODE: CompactionStrategy.NO_COMPACTION,
    SegmentType.ERROR: CompactionStrategy.NO_COMPACTION,
    SegmentType.AGENT_STATE: CompactionStrategy.NO_COMPACTION,
}

_FENCE_RE = re.compile(
    r"```(?P<lang>[a-zA-Z0-9_+-]*)\s*\n(?P<body>.*?)```",
    re.DOTALL,
)

_RAG_TAG_RE = re.compile(
    r"<(?P<tag>evidence|document|rag_evidence)(?P<attrs>[^>]*)>(?P<body>.*?)</(?P=tag)>",
    re.DOTALL | re.IGNORECASE,
)

_AGENT_STATE_TAG_RE = re.compile(
    r"<agent_state(?P<attrs>[^>]*)>(?P<body>.*?)</agent_state>",
    re.DOTALL | re.IGNORECASE,
)

_ATTR_RE = re.compile(r'(?P<key>[a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"?(?P<val>[^"\s>]+)"?')

_BRACKET_RAG_HEADER_RE = re.compile(
    r"^\[(?:RAG(?:\s+EVIDENCE)?|EVIDENCE|DOC(?:UMENT)?)(?P<meta>[^\]]*)\]\s*(?P<body>.*)$",
    re.IGNORECASE,
)

_SOURCE_LINE_RE = re.compile(
    r"(?:document_id|doc_id|source|document)\s*[:=]\s*(?P<doc>[^\s|,;\]]+)",
    re.IGNORECASE,
)
_CHUNK_LINE_RE = re.compile(
    r"(?:chunk_id|chunk)\s*[:=]\s*(?P<chunk>[^\s|,;\]]+)",
    re.IGNORECASE,
)
_PAGE_LINE_RE = re.compile(
    r"(?:page|p\.)\s*[:=]?\s*(?P<page>\d+)",
    re.IGNORECASE,
)

_ERROR_RE = re.compile(
    r"(?:^Traceback \(most recent call last\):|"
    r"^(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)|CRITICAL|FATAL)\s*:|"
    r"^\s+File \".+\", line \d+)",
    re.MULTILINE,
)

_DECISION_RE = re.compile(
    r"^(?:DECISION|APPROVED|REJECTED|RESOLVED|ACTION\s+ITEM)\s*:",
    re.IGNORECASE,
)

_NUMERICAL_KV_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9 _\-/.#()]{0,60}:\s*[-+]?(?:[$€£¥₹]\s*)?\d[\d,]*(?:\.\d+)?(?:\s*(?:%|USD|EUR|GBP|INR|JPY|[a-zA-Z]+))?$",
)

_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")

_JSON_LANGS = {"json", "jsonl", "jsonc"}
_CSV_LANGS = {"csv", "tsv"}


def default_strategy_for_segment(segment_type: SegmentType) -> CompactionStrategy:
    """Return the safe default compaction strategy for a segment type."""
    return _DEFAULT_STRATEGIES.get(segment_type, CompactionStrategy.HYBRID)


def _extract_source_from_text(text: str, fallback: SourceRef | None = None) -> SourceRef | None:
    doc_match = _SOURCE_LINE_RE.search(text)
    chunk_match = _CHUNK_LINE_RE.search(text)
    page_match = _PAGE_LINE_RE.search(text)
    if not doc_match and not chunk_match and not page_match:
        return fallback
    doc_id = doc_match.group("doc").strip() if doc_match else (fallback.document_id if fallback else "unknown")
    chunk_id = chunk_match.group("chunk").strip() if chunk_match else (fallback.chunk_id if fallback else None)
    page = int(page_match.group("page")) if page_match else (fallback.page if fallback else None)
    return SourceRef(
        document_id=doc_id,
        chunk_id=chunk_id,
        page=page,
        message_index=fallback.message_index if fallback else None,
    )


def _parse_attrs(attr_str: str) -> dict[str, str]:
    return {m.group("key").lower(): m.group("val") for m in _ATTR_RE.finditer(attr_str)}


def _is_valid_json(text: str) -> tuple[bool, Any]:
    stripped = text.strip()
    if not stripped or stripped[0] not in ("{", "["):
        return False, None
    try:
        parsed = json.loads(stripped, parse_float=Decimal)
    except (ValueError, TypeError):
        return False, None
    if isinstance(parsed, (dict, list)):
        return True, parsed
    return False, None


def _is_csv_block(lines: list[str]) -> bool:
    if len(lines) < 2:
        return False
    cleaned = [ln.strip() for ln in lines if ln.strip()]
    if len(cleaned) < 2:
        return False
    if any("," not in ln for ln in cleaned):
        return False
    try:
        rows = list(csv.reader(io.StringIO("\n".join(cleaned))))
    except csv.Error:
        return False
    if len(rows) < 2:
        return False
    width = len(rows[0])
    if width < 2:
        return False
    if any(len(r) != width for r in rows):
        return False
    # Avoid misclassifying plain prose sentences with accidental commas:
    # require header cells to look like column names (short tokens, no trailing period)
    header = rows[0]
    if any(len(h.strip()) == 0 or len(h.strip()) > 48 or h.strip().endswith(".") for h in header):
        return False
    # Require at least one numeric or short structured data cell in body rows
    has_structured_cell = any(
        re.fullmatch(r"[-+]?[$€£¥₹]?\d[\d,]*(?:\.\d+)?%?", cell.strip())
        for r in rows[1:]
        for cell in r
    )
    if has_structured_cell:
        return True
    # Otherwise accept if header has identifier-like tokens (snake_case/no multi-word prose)
    return all(len(h.strip().split()) <= 3 for h in header)


def _is_markdown_table(lines: list[str]) -> bool:
    if len(lines) < 2:
        return False
    return "|" in lines[0] and bool(_MD_TABLE_SEP_RE.match(lines[1]))


def _make_segment(
    *,
    content: str,
    segment_type: SegmentType,
    role: str,
    index: int,
    message_index: int | None,
    source: SourceRef | None,
    metadata: dict[str, Any] | None = None,
) -> ContextSegment:
    content_hash = stable_hash(content)
    msg_part = f"m{message_index}" if message_index is not None else "m0"
    seg_id = f"seg_{msg_part}_{index}_{content_hash[:8]}"
    resolved_source = source
    if resolved_source is not None and resolved_source.segment_id is None:
        resolved_source = SourceRef(
            document_id=resolved_source.document_id,
            chunk_id=resolved_source.chunk_id,
            page=resolved_source.page,
            message_index=resolved_source.message_index if resolved_source.message_index is not None else message_index,
            segment_id=seg_id,
            content_hash=content_hash,
        )
    return ContextSegment(
        segment_id=seg_id,
        segment_type=segment_type,
        content=content,
        role=role,
        source=resolved_source,
        recommended_strategy=default_strategy_for_segment(segment_type),
        metadata=dict(metadata) if metadata else {},
        content_hash=content_hash,
    )


def _split_json_span(text: str, start: int) -> int | None:
    """Return end index (exclusive) if a balanced JSON object/array starts at start."""
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return idx + 1
    return None


def _classify_plain_chunk(
    chunk: str,
    *,
    role: str,
    message_index: int | None,
    source: SourceRef | None,
    counter: list[int],
) -> list[ContextSegment]:
    """Classify a text chunk that contains no fenced blocks or XML-style tags."""
    segments: list[ContextSegment] = []
    text = chunk.strip()
    if not text:
        return segments

    # Whole-chunk JSON check first (handles pretty-printed multi-line JSON).
    is_json, parsed = _is_valid_json(text)
    if is_json:
        seg_type = SegmentType.AGENT_STATE if (
            isinstance(parsed, dict) and ("agent_state" in parsed or "handoff_state" in parsed)
        ) else SegmentType.STRUCTURED_DATA
        segments.append(
            _make_segment(
                content=text,
                segment_type=seg_type,
                role=role,
                index=counter[0],
                message_index=message_index,
                source=source,
                metadata={"format": "json"},
            )
        )
        counter[0] += 1
        return segments

    # Line-by-line deterministic scan preserving order.
    lines = text.splitlines()
    i = 0
    prose_buf: list[str] = []

    def flush_prose() -> None:
        body = "\n".join(prose_buf).strip()
        prose_buf.clear()
        if not body:
            return
        if _ERROR_RE.search(body):
            seg_type = SegmentType.ERROR
            meta: dict[str, Any] = {"format": "error"}
        elif _DECISION_RE.match(body):
            seg_type = SegmentType.DECISION
            meta = {}
        elif role in ("system", "developer"):
            seg_type = SegmentType.INSTRUCTION
            meta = {}
        elif role == "tool":
            seg_type = SegmentType.TOOL_OUTPUT
            meta = {}
        else:
            seg_type = SegmentType.CONVERSATION
            meta = {}
        segments.append(
            _make_segment(
                content=body,
                segment_type=seg_type,
                role=role,
                index=counter[0],
                message_index=message_index,
                source=source,
                metadata=meta,
            )
        )
        counter[0] += 1

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Blank line acts as a boundary between blocks.
        if not stripped:
            flush_prose()
            i += 1
            continue

        # 1. Bracketed RAG header line: [RAG doc_id=... chunk_id=... page=...] ...
        rag_m = _BRACKET_RAG_HEADER_RE.match(stripped)
        if rag_m:
            flush_prose()
            block_lines = [line]
            j = i + 1
            while j < len(lines) and lines[j].strip() and not _BRACKET_RAG_HEADER_RE.match(lines[j].strip()):
                block_lines.append(lines[j])
                j += 1
            block_text = "\n".join(block_lines).strip()
            rag_src = _extract_source_from_text(block_text, fallback=source)
            segments.append(
                _make_segment(
                    content=block_text,
                    segment_type=SegmentType.RAG_EVIDENCE,
                    role=role,
                    index=counter[0],
                    message_index=message_index,
                    source=rag_src,
                    metadata={"format": "rag_evidence"},
                )
            )
            counter[0] += 1
            i = j
            continue

        # 2. Markdown table starting at line i.
        if i + 1 < len(lines) and _is_markdown_table(lines[i : i + 2]):
            flush_prose()
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                j += 1
            table_text = "\n".join(lines[i:j]).strip()
            segments.append(
                _make_segment(
                    content=table_text,
                    segment_type=SegmentType.STRUCTURED_DATA,
                    role=role,
                    index=counter[0],
                    message_index=message_index,
                    source=source,
                    metadata={"format": "markdown_table"},
                )
            )
            counter[0] += 1
            i = j
            continue

        # 3. Embedded JSON object/array starting on this line.
        if stripped[0] in ("{", "["):
            joined_rest = "\n".join(lines[i:])
            end_offset = _split_json_span(joined_rest, 0)
            if end_offset is not None:
                candidate = joined_rest[:end_offset]
                ok, parsed_obj = _is_valid_json(candidate)
                if ok:
                    flush_prose()
                    seg_type = SegmentType.AGENT_STATE if (
                        isinstance(parsed_obj, dict) and ("agent_state" in parsed_obj or "handoff_state" in parsed_obj)
                    ) else SegmentType.STRUCTURED_DATA
                    segments.append(
                        _make_segment(
                            content=candidate.strip(),
                            segment_type=seg_type,
                            role=role,
                            index=counter[0],
                            message_index=message_index,
                            source=source,
                            metadata={"format": "json"},
                        )
                    )
                    counter[0] += 1
                    consumed_lines = candidate.count("\n") + 1
                    i += consumed_lines
                    continue

        # 4. CSV block starting at line i.
        if "," in stripped:
            j = i
            while j < len(lines) and lines[j].strip() and "," in lines[j]:
                j += 1
            candidate_lines = lines[i:j]
            if _is_csv_block(candidate_lines):
                flush_prose()
                csv_text = "\n".join(candidate_lines).strip()
                segments.append(
                    _make_segment(
                        content=csv_text,
                        segment_type=SegmentType.STRUCTURED_DATA,
                        role=role,
                        index=counter[0],
                        message_index=message_index,
                        source=source,
                        metadata={"format": "csv"},
                    )
                )
                counter[0] += 1
                i = j
                continue

        # 5. Stack trace / error block.
        if line.startswith("Traceback (most recent call last):") or _ERROR_RE.match(stripped):
            flush_prose()
            j = i + 1
            while j < len(lines) and lines[j].strip():
                j += 1
            err_text = "\n".join(lines[i:j]).strip()
            segments.append(
                _make_segment(
                    content=err_text,
                    segment_type=SegmentType.ERROR,
                    role=role,
                    index=counter[0],
                    message_index=message_index,
                    source=source,
                    metadata={"format": "error"},
                )
            )
            counter[0] += 1
            i = j
            continue

        # 6. Decision line.
        if _DECISION_RE.match(stripped):
            flush_prose()
            segments.append(
                _make_segment(
                    content=stripped,
                    segment_type=SegmentType.DECISION,
                    role=role,
                    index=counter[0],
                    message_index=message_index,
                    source=source,
                )
            )
            counter[0] += 1
            i += 1
            continue

        # 7. Standalone numerical key: value statement.
        if _NUMERICAL_KV_RE.match(stripped):
            flush_prose()
            segments.append(
                _make_segment(
                    content=stripped,
                    segment_type=SegmentType.NUMERICAL_FACT,
                    role=role,
                    index=counter[0],
                    message_index=message_index,
                    source=source,
                )
            )
            counter[0] += 1
            i += 1
            continue

        prose_buf.append(line)
        i += 1

    flush_prose()
    return segments


def classify_text(
    text: str,
    *,
    role: str = "user",
    message_index: int | None = None,
    source: SourceRef | None = None,
) -> list[ContextSegment]:
    """Deterministically split a single text payload into typed ContextSegments."""
    if not text or not text.strip():
        return []

    effective_source = source or SourceRef(
        document_id=f"msg_{message_index if message_index is not None else 0}",
        message_index=message_index,
    )
    counter = [0]

    # Collect non-overlapping high-priority spans: fenced blocks, RAG tags, agent_state tags.
    spans: list[tuple[int, int, str, Any]] = []
    for match in _FENCE_RE.finditer(text):
        spans.append((match.start(), match.end(), "fence", match))
    for match in _RAG_TAG_RE.finditer(text):
        spans.append((match.start(), match.end(), "rag_tag", match))
    for match in _AGENT_STATE_TAG_RE.finditer(text):
        spans.append((match.start(), match.end(), "agent_state", match))

    spans.sort(key=lambda item: (item[0], -item[1]))

    non_overlapping: list[tuple[int, int, str, Any]] = []
    last_end = 0
    for start, end, kind, match in spans:
        if start < last_end:
            continue
        non_overlapping.append((start, end, kind, match))
        last_end = end

    segments: list[ContextSegment] = []
    cursor = 0

    for start, end, kind, match in non_overlapping:
        if start > cursor:
            segments.extend(
                _classify_plain_chunk(
                    text[cursor:start],
                    role=role,
                    message_index=message_index,
                    source=effective_source,
                    counter=counter,
                )
            )

        if kind == "fence":
            lang = (match.group("lang") or "").strip().lower()
            body = match.group("body").strip()
            if lang in _JSON_LANGS:
                seg_type = SegmentType.STRUCTURED_DATA
                meta = {"format": "json", "language": lang}
            elif lang in _CSV_LANGS:
                seg_type = SegmentType.STRUCTURED_DATA
                meta = {"format": "csv", "language": lang}
            elif lang == "" and _is_valid_json(body)[0]:
                seg_type = SegmentType.STRUCTURED_DATA
                meta = {"format": "json"}
            elif lang == "" and _is_csv_block(body.splitlines()):
                seg_type = SegmentType.STRUCTURED_DATA
                meta = {"format": "csv"}
            elif lang in ("traceback", "error", "log") and _ERROR_RE.search(body):
                seg_type = SegmentType.ERROR
                meta = {"format": "error", "language": lang}
            else:
                seg_type = SegmentType.CODE
                meta = {"language": lang or "text"}
            segments.append(
                _make_segment(
                    content=body,
                    segment_type=seg_type,
                    role=role,
                    index=counter[0],
                    message_index=message_index,
                    source=effective_source,
                    metadata=meta,
                )
            )
            counter[0] += 1

        elif kind == "rag_tag":
            attrs = _parse_attrs(match.group("attrs") or "")
            body = match.group("body").strip()
            doc_id = attrs.get("document_id") or attrs.get("doc_id") or effective_source.document_id
            chunk_id = attrs.get("chunk_id") or attrs.get("chunk")
            page_raw = attrs.get("page")
            page = int(page_raw) if (page_raw and page_raw.isdigit()) else None
            rag_src = SourceRef(
                document_id=doc_id,
                chunk_id=chunk_id,
                page=page,
                message_index=message_index,
            )
            segments.append(
                _make_segment(
                    content=body,
                    segment_type=SegmentType.RAG_EVIDENCE,
                    role=role,
                    index=counter[0],
                    message_index=message_index,
                    source=rag_src,
                    metadata={"format": "rag_evidence", **attrs},
                )
            )
            counter[0] += 1

        elif kind == "agent_state":
            attrs = _parse_attrs(match.group("attrs") or "")
            body = match.group("body").strip()
            segments.append(
                _make_segment(
                    content=body,
                    segment_type=SegmentType.AGENT_STATE,
                    role=role,
                    index=counter[0],
                    message_index=message_index,
                    source=effective_source,
                    metadata={"format": "agent_state", **attrs},
                )
            )
            counter[0] += 1

        cursor = end

    if cursor < len(text):
        segments.extend(
            _classify_plain_chunk(
                text[cursor:],
                role=role,
                message_index=message_index,
                source=effective_source,
                counter=counter,
            )
        )

    return segments


def classify_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    document_id: str = "conversation",
) -> list[ContextSegment]:
    """Classify a sequence of chat-style message dicts into typed ContextSegments."""
    all_segments: list[ContextSegment] = []
    for idx, message in enumerate(messages):
        role = str(message.get("role", "user")).lower()
        raw_content = message.get("content", "")
        if isinstance(raw_content, list):
            parts = []
            for part in raw_content:
                if isinstance(part, Mapping) and part.get("type") == "text":
                    parts.append(str(part.get("text", "")))
                elif isinstance(part, str):
                    parts.append(part)
            content = "\n".join(parts)
        elif isinstance(raw_content, (dict, list)):
            content = json.dumps(raw_content)
        else:
            content = str(raw_content)

        msg_meta = message.get("metadata") if isinstance(message.get("metadata"), Mapping) else {}
        doc = str(msg_meta.get("document_id") or document_id)
        chunk = str(msg_meta["chunk_id"]) if msg_meta.get("chunk_id") is not None else None
        page_val = msg_meta.get("page")
        page = int(page_val) if isinstance(page_val, (int, str)) and str(page_val).isdigit() else None
        src = SourceRef(document_id=doc, chunk_id=chunk, page=page, message_index=idx)

        if msg_meta.get("segment_type") == SegmentType.RAG_EVIDENCE.value:
            all_segments.append(
                _make_segment(
                    content=content.strip(),
                    segment_type=SegmentType.RAG_EVIDENCE,
                    role=role,
                    index=0,
                    message_index=idx,
                    source=src,
                    metadata=dict(msg_meta),
                )
            )
            continue

        if msg_meta.get("segment_type") == SegmentType.AGENT_STATE.value:
            all_segments.append(
                _make_segment(
                    content=content.strip(),
                    segment_type=SegmentType.AGENT_STATE,
                    role=role,
                    index=0,
                    message_index=idx,
                    source=src,
                    metadata=dict(msg_meta),
                )
            )
            continue

        all_segments.extend(
            classify_text(
                content,
                role=role,
                message_index=idx,
                source=src,
            )
        )
    return all_segments
