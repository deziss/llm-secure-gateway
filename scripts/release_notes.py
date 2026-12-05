#!/usr/bin/env python3
"""Generate a GitHub Release title + body for a version tag.

Reads CHANGELOG.md, extracts the section for the tag version, and builds a
release page with three parts:

- TITLE: "vX.Y.Z — <short summary>". Preferred source is the section's
  "Release Notes: <summary>" line; then the annotated tag message
  ("Release vX.Y.Z - <summary>"); then the section's ### headings.
- HIGHLIGHTS: one bullet per change ("**Fixed** <theme>"), built from the
  section's ### headings so the summary always matches the details.
- DETAILS: the changelog section rewritten for readability — bullet lists are
  reflowed into prose paragraphs, nested bullets are flattened inline.
The body never repeats the title: GitHub renders the release name as the
page heading, so a leading "# title" (or italic echo of it) is a duplicate.

CHANGELOG convention for a new section:

    ## [X.Y.Z] - YYYY-MM-DD

    Release Notes: <one-line summary used as the release title>.

    ### 🩹 Fixed: <short theme>

    - <one sentence: what broke and what it looked like>
    - <one sentence: the fix>
    - <optional one sentence: how it was verified>

Usage:
    python3 scripts/release_notes.py v0.17.0 [--title-out T --body-out B]
                                             [--print]
Exit 1 when the changelog has no section for the version.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHANGELOG = REPO / "CHANGELOG.md"
MAX_HIGHLIGHT_CHARS = 110
MAX_TITLE_CHARS = 110
# Heading text that only restates the change kind ("### New") is no theme.
_CATEGORY_WORDS = {"added", "changed", "deprecated", "removed", "fixed",
                   "security", "improved", "docs", "update", "new"}

# "Fixed: something" -> category "Fixed", theme "something".
_CATEGORY_RE = re.compile(
    r"^(Added|Changed|Deprecated|Removed|Fixed|Security|Improved|Docs)\s*[:–—-]\s*",
    re.IGNORECASE,
)
_EMOJI_CATEGORY = {
    "🚀": "Added", "✨": "Added", "🆕": "Added",
    "🐛": "Fixed", "🩹": "Fixed", "🔧": "Fixed",
    "⚡": "Improved", "🎨": "Improved", "♻️": "Improved",
    "📚": "Docs", "📝": "Docs",
    "🔒": "Security", "🛡️": "Security",
    "⚠️": "Changed", "🔄": "Changed", "💥": "Changed",
    "🗑️": "Removed",
}


def _repo_rel(repo_root: Path | None) -> Path:
    """CHANGELOG path; tests pass --repo, default is the real repo root."""
    return (repo_root or REPO) / "CHANGELOG.md"


def extract_section(md: str, version: str) -> str:
    """Markdown between '## [X.Y.Z]' and the next '## [' (or EOF)."""
    pat = re.compile(rf"^## \[{re.escape(version)}\].*?$(.*?)(?=^## \[|\Z)",
                     re.MULTILINE | re.DOTALL)
    m = pat.search(md)
    return m.group(1).strip() if m else ""


def headings_of(section: str) -> list[str]:
    return [h.strip() for h in re.findall(r"^###\s+(.+)$", section, re.MULTILINE)]


def tag_message(tag: str, repo_root: Path | None = None) -> str:
    """The annotated tag message (first line), empty if tag missing/lightweight."""
    try:
        out = subprocess.run(
            ["git", "tag", "-l", "--format=%(contents)", tag],
            cwd=str(repo_root or REPO), capture_output=True, text=True, timeout=10,
        )
        return out.stdout.strip().splitlines()[0] if out.stdout.strip() else ""
    except Exception:
        return ""


def _strip_emoji(heading: str) -> str:
    return re.sub(r"^[^\w]+", "", heading).strip(" —-")


def _theme_from_heading(heading: str) -> str:
    """'🤖 Agent Intelligence (Phase 3)' -> 'Agent Intelligence'."""
    h = _strip_emoji(heading)
    h = re.sub(r"\s*\((Phase|Release)[^)]*\)\s*$", "", h, flags=re.IGNORECASE)
    return h.strip(" —-")


def _category_of(heading: str) -> tuple[str, str]:
    """Return (category, theme) for a '### ' heading.

    The category comes from an explicit "Fixed:" style prefix when present,
    otherwise from the leading emoji, otherwise "Update". The theme is the
    heading without the emoji and category prefix.
    """
    stripped = _strip_emoji(heading)
    m = _CATEGORY_RE.match(stripped)
    if m:
        category = m.group(1).capitalize()
        theme = stripped[m.end():].strip()
    else:
        emoji = re.match(r"^\s*(\S+)", heading)
        category = _EMOJI_CATEGORY.get(emoji.group(1) if emoji else "", "Update")
        theme = stripped
    return category, (theme or stripped)


def release_notes_line(section: str) -> str:
    """The section's 'Release Notes: ...' summary line ('' when absent).

    The summary may wrap across lines; it runs until the first blank line or
    the first '###' heading.
    """
    lines = section.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("Release Notes:"):
            parts = [line.split(":", 1)[1].strip()]
            for nxt in lines[i + 1:]:
                if not nxt.strip() or nxt.lstrip().startswith("#"):
                    break
                parts.append(nxt.strip())
            return " ".join(p for p in parts if p).strip()
    return ""


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit - 1)
    return (text[:cut] if cut > 40 else text[: limit - 1]).rstrip(" ,;:") + "…"


def build_title(version: str, section: str, msg: str) -> str:
    summary = release_notes_line(section)
    if not summary:
        m = re.match(rf"^\s*Release\s+{re.escape('v' + version)}\s*[-–—:]\s*(.+)$",
                     msg, re.IGNORECASE)
        if m:
            summary = m.group(1).strip()
    if not summary:
        themes = (_category_of(h)[1] for h in headings_of(section))
        themes = [t for t in themes if t and t.strip().lower() not in _CATEGORY_WORDS]
        summary = themes[0] if len(themes) == 1 else ", ".join(themes[:3])
    summary = _clip(summary.rstrip("."), MAX_TITLE_CHARS)
    return f"v{version} — {summary}" if summary else f"v{version}"


def build_highlights(section: str) -> list[str]:
    """One 'Label theme' bullet per '###' heading (deduped, order preserved)."""
    out: list[str] = []
    seen: set[str] = set()
    for h in headings_of(section):
        category, theme = _category_of(h)
        # A bare "### ✨ New" heading restates the change kind; when it states a
        # different kind ("🔒 Security" under emoji 'Update'), adopt it instead.
        if (t := theme.strip().lower()) in _CATEGORY_WORDS:
            kind = {"new": "Added", "docs": "Docs"}.get(t, t.capitalize())
            category, line = kind, (f"**{kind}**" if kind != "Update" else f"**{category}**")
        else:
            line = f"**{category}** {_clip(theme, MAX_HIGHLIGHT_CHARS)}"
        line = line.strip()
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


def _reflow_block(lines: list[str]) -> str:
    """Rewrite one block of changelog text for the release page.

    Blank-line-separated chunks (prose, '- ' bullets with folded sub-bullets
    and wrapped lines) each become a single flowing paragraph; fenced code and
    tables pass through untouched.
    """
    out: list[str] = []
    para: list[str] = []
    in_fence = False

    def flush() -> None:
        if para:
            out.append(" ".join(para))
            para.clear()

    for raw in lines:
        line = raw.rstrip()
        if line.lstrip().startswith("```"):
            if in_fence:
                out.append("\n".join(para + [line]) if para else line)
                para.clear()
            else:
                flush()
                para.append(line)
            in_fence = not in_fence
            continue
        if in_fence:
            para.append(line)
            continue
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        if stripped.startswith("|"):
            flush()
            out.append(line)
            continue
        para.append(re.sub(r"^[-*]\s+", "", stripped))
    flush()
    return "\n\n".join(out).strip("\n")


def _reflow_details(section: str) -> str:
    """Split a section at '###' headings and reflow each block's body."""
    parts = re.split(r"(^###\s+.+$)", section, flags=re.MULTILINE)
    out: list[str] = []
    preamble = re.sub(r"^Release Notes:\s*(?:.*(?:\n|$))*?\n", "",
                      parts[0], flags=re.MULTILINE)
    pre = _reflow_block(preamble.splitlines())
    if pre:
        out.append(pre)
    for i in range(1, len(parts), 2):
        body = parts[i + 1] if i + 1 < len(parts) else ""
        out.append(parts[i])                       # keep the '###' heading
        block = _reflow_block(body.splitlines())
        if block:
            out.append(block)
    text = "\n\n".join(p for p in out if p.strip())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def build_body(version: str, section: str) -> str:
    """Release body. GitHub already renders the release name as the page H1,
    so the body must not repeat the title (or an italic echo of it)."""
    highlights = build_highlights(section)
    lines: list[str] = []
    if highlights:
        lines += ["**Highlights**", ""]
        lines += [f"- {h}" for h in highlights[:12]]
        if len(highlights) > 12:
            lines.append(f"- …and {len(highlights) - 12} more — see details below")
        lines += ["", "---", ""]
    lines.append(_reflow_details(section))
    # The image is tagged from the semver without the leading "v"
    # (docker-publish.yml: type=semver,pattern={{version}}), so the pull
    # reference must omit it too or `docker pull` fails with "not found".
    lines += ["", "## Installation", "",
              "```bash",
              f"docker pull ghcr.io/deziss/llm-secure-gateway:{version}",
              "```", "",
              "See `UPGRADE.md` for migration notes; release details are in `CHANGELOG.md`."]
    body = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", body).strip() + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("tag", nargs="?", help="tag name, e.g. v0.17.0")
    ap.add_argument("--latest", action="store_true",
                    help="use the first (newest) version section of CHANGELOG.md")
    ap.add_argument("--repo", type=Path, default=None)
    ap.add_argument("--title-out", type=Path, default=None)
    ap.add_argument("--body-out", type=Path, default=None)
    ap.add_argument("--print", dest="do_print", action="store_true")
    args = ap.parse_args(argv)

    if args.latest or not args.tag:
        md_text = _repo_rel(args.repo).read_text(encoding="utf-8")
        first = re.search(r"^## \[(\d[^\]]+)\]", md_text, re.MULTILINE)
        if not first:
            print("error: no version sections found in CHANGELOG.md", file=sys.stderr)
            return 1
        tag = "v" + first.group(1)
    else:
        tag = args.tag.strip()
    m = re.match(r"^v(\d+\.\d+\.\d+(?:[-.][\w.]+)?)$", tag)
    if not m:
        print(f"error: tag {tag!r} is not of the form vX.Y.Z", file=sys.stderr)
        return 2
    version = m.group(1)

    path = _repo_rel(args.repo)
    if not path.exists():
        print(f"error: {path} not found", file=sys.stderr)
        return 2
    section = extract_section(path.read_text(encoding="utf-8"), version)
    if not section:
        print(f"error: CHANGELOG.md has no section for {version}", file=sys.stderr)
        return 1

    title = build_title(version, section, tag_message(tag, args.repo))
    body = build_body(version, section)
    if args.title_out:
        args.title_out.write_text(title, encoding="utf-8")
    if args.body_out:
        args.body_out.write_text(body, encoding="utf-8")
    if args.do_print or not (args.title_out or args.body_out):
        print("TITLE:", title)
        print()
        print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
