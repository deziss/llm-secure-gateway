"""Tests for the oversized-request budgeting primitives.

These are pure-function tests (house style): the splitter is the part that can
silently corrupt an agent's context, so it gets the invariants spelled out.
"""
import json

import pytest

from llm_gateway.services.body_budget import (
    BodyTooLargeError,
    INSTRUCTION_ROLES,
    MAX_INSTRUCTION_BYTES,
    approx_tokens,
    body_size,
    content_to_text,
    drop_non_essential,
    fits,
    messages_from,
    plan_chunks,
    truncate_text,
)


def _msgs(n=20, size=2000, with_system=True):
    msgs = []
    if with_system:
        msgs.append({"role": "system", "content": "You are a coding agent. " * 20})
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": f"turn {i}: " + ("x" * size)})
    msgs.append({"role": "user", "content": "What did we decide about nginx?"})
    return msgs


class TestSizesAndText:
    def test_body_size_uses_raw_bytes_when_given(self):
        assert body_size({"a": 1}, raw=b"12345") == 5

    def test_body_size_serialises_dict(self):
        assert body_size({"a": "b"}) == len('{"a": "b"}')

    def test_body_size_never_raises_on_unserialisable(self):
        assert body_size({"obj": object()}) > 0

    def test_multibyte_measured_in_bytes_not_chars(self):
        assert body_size("é" * 100) == 200

    def test_content_to_text_flattens_multimodal(self):
        content = [{"type": "text", "text": "hello"},
                   {"type": "image_url", "image_url": {"url": "http://x/y.png"}}]
        text = content_to_text(content)
        assert "hello" in text
        assert "http://x/y.png" not in text  # replaced by a placeholder
        assert "non-text" in text

    def test_approx_tokens_is_roughly_quarter(self):
        assert approx_tokens("a" * 400) == 100
        assert approx_tokens("") == 0

    def test_fits_predicate(self):
        assert fits({"m": "x"}, 1024)
        assert not fits({"m": "x" * 5000}, 1024)


class TestTruncate:
    def test_short_text_untouched(self):
        assert truncate_text("hello", 100) == "hello"

    def test_boundary_is_utf8_safe(self):
        out = truncate_text("日本語のテキストです" * 10, 30)
        out.encode("utf-8")  # would raise if a character were cut in half
        assert len(out.encode("utf-8")) <= 30 + len("…[truncated by gateway]".encode())


class TestPlanChunks:
    def test_splits_into_in_budget_pieces(self):
        budget = 8192
        pieces = plan_chunks(_msgs(), budget, max_chunks=0)
        assert len(pieces) > 2
        for p in pieces:
            assert p.size() <= budget, f"{p.kind} piece is {p.size()} > {budget}"

    def test_last_piece_is_final_and_keeps_the_live_question(self):
        pieces = plan_chunks(_msgs(), 8192, max_chunks=0)
        final = pieces[-1]
        assert final.kind == "final"
        assert any("What did we decide about nginx?" in content_to_text(m.get("content"))
                   for m in final.messages)

    def test_instructions_present_in_every_piece(self):
        pieces = plan_chunks(_msgs(), 8192, max_chunks=0)
        for p in pieces:
            roles = [m.get("role") for m in p.messages]
            assert "system" in roles, f"{p.kind} piece lost the system prompt"

    def test_instructions_are_byte_capped(self):
        huge = [{"role": "system", "content": "S" * 200_000},
                {"role": "user", "content": "q"}]
        pieces = plan_chunks(huge, 16_384, max_chunks=0)
        assert body_size(pieces[-1].messages) <= 16_384
        # cap is enforced per instructions block, so no piece can exceed it
        for p in pieces:
            instr_bytes = sum(body_size(m) for m in p.messages
                              if m.get("role") in INSTRUCTION_ROLES)
            assert instr_bytes <= MAX_INSTRUCTION_BYTES + 1024

    def test_all_context_text_survives_when_under_max_chunks(self):
        msgs = _msgs(n=6, size=1500)
        pieces = plan_chunks(msgs, 4096, max_chunks=0)
        joined = "\n".join(content_to_text(m.get("content"))
                           for p in pieces if p.kind == "digest" for m in p.messages)
        for i in range(5):
            assert f"turn {i}:" in joined

    def test_max_chunks_trims_oldest_and_marks_lossy(self):
        pieces = plan_chunks(_msgs(n=80, size=3000), 4096, max_chunks=3)
        digests = [p for p in pieces if p.kind == "digest"]
        assert len(digests) == 3
        assert pieces[-1].lossy is True
        # newest kept, oldest dropped
        joined = "".join(content_to_text(m.get("content")) for p in digests for m in p.messages)
        assert "turn 79:" in joined
        assert "turn 0:" not in joined

    def test_single_oversized_message_is_split_not_dropped(self):
        msgs = [{"role": "user", "content": "log line\n" * 6000},
                {"role": "user", "content": "summarise the log"}]
        pieces = plan_chunks(msgs, 4096, max_chunks=0)
        assert all(p.size() <= 4096 for p in pieces)
        assert pieces[-1].lossy is False

    def test_oversized_live_question_keeps_its_tail_and_flags_lossy(self):
        msgs = [{"role": "user", "content": "old context " * 500},
                {"role": "user", "content": "padding " * 20000 + " ACTUAL QUESTION"}]
        pieces = plan_chunks(msgs, 4096, max_chunks=0)
        final = pieces[-1]
        assert final.lossy is True
        assert "ACTUAL QUESTION" in content_to_text(final.messages[-1]["content"])

    def test_absurd_budget_raises(self):
        with pytest.raises(BodyTooLargeError):
            plan_chunks(_msgs(), 128)

    def test_no_messages_raises(self):
        with pytest.raises(BodyTooLargeError):
            plan_chunks([], 4096)

    def test_multibyte_content_never_yields_invalid_utf8(self):
        msgs = [{"role": "user", "content": "🚀説明テキスト" * 4000},
                {"role": "user", "content": "done?"}]
        pieces = plan_chunks(msgs, 3000, max_chunks=0)
        for p in pieces:
            json.dumps(p.messages, ensure_ascii=False).encode("utf-8")


class TestMessagesFromAndDrop:
    def test_messages_from_chat_body(self):
        assert messages_from({"messages": [{"role": "user", "content": "x"}]})

    def test_messages_from_returns_none_for_prompt_bodies(self):
        assert messages_from({"prompt": "once upon a time"}) is None
        assert messages_from({"messages": []}) is None
        assert messages_from(None) is None

    def test_drop_non_essential_strips_tools_but_keeps_params(self):
        body = {"model": "m", "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                "tools": [{"type": "function", "function": {"name": "x" * 5000}}],
                "response_format": {"type": "json_object"},
                "temperature": 0.3, "stream": True}
        out = drop_non_essential(body)
        assert "tools" not in out and "response_format" not in out
        assert out["temperature"] == 0.3 and out["stream"] is True
        assert out["messages"] == [{"role": "user", "content": "hi"}]
