"""Tests for scripts/release_notes.py (release title + highlighted summary)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import release_notes as rn  # noqa: E402

MD = """## [1.2.0] - 2026-01-02

Release Notes: Widgets everywhere, plus the fixes people kept asking for.

### 🚀 Added: Widgets for everyone

Wrapped prose that should flow into
one paragraph.

- detail line
  - nested detail

### 🐛 Fixes section

- fixed a thing

## [1.1.0] - 2026-01-01

### Older

- old
"""


def test_extract_section_stops_at_next_release():
    s = rn.extract_section(MD, "1.2.0")
    assert "Widgets" in s and "Older" not in s
    assert rn.extract_section(MD, "9.9.9") == ""


def test_title_prefers_release_notes_line():
    s = rn.extract_section(MD, "1.2.0")
    assert rn.build_title("1.2.0", s, "Release v1.2.0 - Ignored") == \
        "v1.2.0 — Widgets everywhere, plus the fixes people kept asking for"


def test_title_falls_back_to_tag_message_then_headings():
    no_summary = MD.replace(
        "Release Notes: Widgets everywhere, plus the fixes people kept asking for.\n\n", "\n")
    s = rn.extract_section(no_summary, "1.2.0")
    assert rn.build_title("1.2.0", s, "Release v1.2.0 - Widgets and Gizmos") == "v1.2.0 — Widgets and Gizmos"
    assert rn.build_title("1.2.0", s, "v1.2.0: something else entirely") == "v1.2.0 — Widgets for everyone, Fixes section"


def test_title_clip_is_word_bounded():
    long_summary = "word " * 60
    s = f"Release Notes: {long_summary}\n\n### 🚀 Added: x\n\n- y\n"
    title = rn.build_title("9.9.9", s, "")
    assert len(title) <= rn.MAX_TITLE_CHARS + len("v9.9.9 — ")
    assert title.endswith("…")


def test_body_has_highlights_and_reflowed_details_no_title_echo():
    s = rn.extract_section(MD, "1.2.0")
    title = rn.build_title("1.2.0", s, "")
    body = rn.build_body("1.2.0", s)
    # GitHub renders the release name as the page H1; the body must not repeat it.
    assert not body.startswith("#")
    assert title not in body
    assert "_Widgets everywhere, plus the fixes people kept asking for_" not in body
    assert body.startswith("**Highlights**")
    assert "- **Added** Widgets for everyone" in body
    assert "- **Fixed** Fixes section" in body
    # Bullets and wrapped prose became flowing paragraphs; section included.
    assert "detail line nested detail" in body
    assert "flow into one paragraph" in body
    assert "1.1.0" not in body            # older releases excluded
    assert "docker pull ghcr.io/deziss/llm-secure-gateway:1.2.0" in body  # no "v" prefix
    assert ":v1.2.0" not in body  # CI publishes un-prefixed semver tags


def test_release_notes_line_absent_when_missing():
    assert rn.release_notes_line("### 🚀 x\n\n- y") == ""
    # A summary wrapped across lines joins into one.
    s = "Release Notes: first part\nsecond part.\n\n### 🚀 x\n\n- y"
    assert rn.release_notes_line(s) == "first part second part."


def test_theme_strips_emoji_and_phase_suffix():
    assert rn._theme_from_heading("🤖 Agent Intelligence (Phase 3)") == "Agent Intelligence"
    assert rn._theme_from_heading("Routing & Observability") == "Routing & Observability"


def test_category_from_prefix_and_emoji():
    assert rn._category_of("🩹 Fixed: delete returns 500") == ("Fixed", "delete returns 500")
    assert rn._category_of("📚 Docs: something") == ("Docs", "something")
    assert rn._category_of("🚀 Blazing fast routing") == ("Added", "Blazing fast routing")
    assert rn._category_of("Mystery heading") == ("Update", "Mystery heading")


def test_highlights_skip_headings_that_only_restate_the_kind():
    s = "### ✨ New\n\n- did a thing\n\n### 🔒 Security\n\n- patched a thing\n"
    hl = rn.build_highlights(s)
    assert hl == ["**Added**", "**Security**"]


def test_cli_writes_files(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text(MD, encoding="utf-8")
    t, b = tmp_path / "t.md", tmp_path / "b.md"
    rc = rn.main(["v1.2.0", "--repo", str(tmp_path), "--title-out", str(t), "--body-out", str(b)])
    assert rc == 0
    assert t.read_text().startswith("v1.2.0")
    assert "**Highlights**" in b.read_text()


def test_cli_errors_on_missing_section(tmp_path):
    (tmp_path / "CHANGELOG.md").write_text(MD, encoding="utf-8")
    assert rn.main(["v9.9.9", "--repo", str(tmp_path), "--body-out", str(tmp_path / "x")]) == 1
