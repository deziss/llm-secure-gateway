"""Minimal dependency-free PDF writer used by the read-only Reports download.

The gateway image deliberately carries no PDF library (see pyproject.toml) and
must stay installable without pip access, so the report is rendered here by
hand: A4 portrait pages, base-14 Helvetica text, word-wrapped narrative and
fixed-column tables with header rows and automatic page breaks.

Object layout
-------------
1 catalog, 2 page tree (it owns /Resources so pages inherit both fonts),
3 /Helvetica, 4 /Helvetica-Bold, 5 document info, then every page contributes
exactly two objects in order: its ``/Type /Page`` node and its content stream.
The cross-reference table records real byte offsets: the document is assembled
as ``bytes``, so ``len(buf)`` is exact and never a character count.

Narrative text is reduced to printable ASCII (anything else becomes ``?``)
because base-14 fonts have no glyph beyond Latin-1, and ``(``, ``)`` and
``\\`` are escaped inside every literal string.
"""
from __future__ import annotations

from typing import Iterable, List, Optional, Sequence, Tuple

# ── Page geometry (points; 72 pt = 1 in) ──────────────────────────────────
PAGE_W = 595.28            # A4 portrait width
PAGE_H = 841.89            # A4 portrait height
MARGIN_X = 42.0
MARGIN_TOP = 46.0          # first baseline band, measured top-down
MARGIN_BOTTOM = 44.0
CONTENT_W = PAGE_W - 2 * MARGIN_X
LIMIT_Y = PAGE_H - MARGIN_BOTTOM   # the cursor may not advance past this

# ── Typography ────────────────────────────────────────────────────────────
FONT_REG = "F1"            # /Helvetica
FONT_BOLD = "F2"           # /Helvetica-Bold
TITLE_SIZE = 16.0
SECTION_SIZE = 10.5
TEXT_SIZE = 9.0
META_SIZE = 8.5
TABLE_SIZE = 8.0
LINE_GAP = 3.0             # leading added to every text line
TITLE_GAP = 12.0           # space after the title
SECTION_GAP = 7.0          # space after a heading
WRAP_CHARS = 95            # narrative wrap width, in characters
AVG_CHAR_W = 0.50          # Helvetica mean advance as an em fraction

# ── Table cosmetics ───────────────────────────────────────────────────────
CELL_PAD = 3.0
ROW_H = 11.0
HEADER_FILL = "0.9 0.9 0.9"     # non-stroking (rg) operands for the header band
GRID_LINE = "0.72 0.72 0.72"  # stroking (RG) operands for the table grid
GRID_WIDTH = "0.4"
TABLE_GAP = 8.0
EMPTY_NOTE = "no data in this window"


def sanitize(text: str) -> str:
    """Printable ASCII only, so a base-14 font can never hit a missing glyph."""
    out = []
    for ch in str(text):
        code = ord(ch)
        if ch in "\r\n\t":
            out.append(" ")
        elif 32 <= code < 127:
            out.append(ch)
        else:
            out.append("?")
    return "".join(out)


def _escape(text: str) -> str:
    """Escape what is special inside a PDF literal (``(...)``) string."""
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _num(value: float) -> str:
    text = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-", "-0") else "0"


def wrap(text: str, width: int = WRAP_CHARS) -> List[str]:
    """Greedy word wrap. Words longer than ``width`` are hard-split."""
    lines: List[str] = []
    for para in sanitize(text).split("\n"):
        line = ""
        for word in para.split():
            if line and len(line) + 1 + len(word) > width:
                lines.append(line)
                line = word
            else:
                line = f"{line} {word}".strip()
            while len(line) > width:
                lines.append(line[:width])
                line = line[width:]
        lines.append(line)
    return [ln for ln in lines if ln]


def _truncate(text: str, max_chars: int) -> str:
    if max_chars <= 1 or len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 2)] + ".."


def _cell_chars(width: float, size: float) -> int:
    """How many average-width characters fit into a column of ``width`` pt."""
    return max(3, int((width - 2 * CELL_PAD) / (size * AVG_CHAR_W)))


class Table:
    """Fixed-column table. ``columns`` are ``(header, width_weight, "l"|"r")``."""

    def __init__(self, title: Optional[str], columns: Sequence[Tuple[str, float, str]],
                 rows: Iterable[Sequence[object]]):
        self.title = sanitize(title) if title else None
        self.columns = [(sanitize(h), float(w), a) for h, w, a in columns]
        total = sum(w for _h, w, _a in self.columns) or 1.0
        self.widths = [w * (CONTENT_W / total) for _h, w, _a in self.columns]
        self.rows = [[("" if cell is None else sanitize(str(cell))) for cell in row]
                     for row in rows]


class _Pdf:
    """Top-down cursor over content streams; one stream is finished per page."""

    def __init__(self) -> None:
        self.pages: List[bytes] = []
        self._ops = bytearray()
        self._y = MARGIN_TOP
        self._started = False

    # -- primitives --------------------------------------------------------
    def _text(self, x: float, y: float, s: str, font: str, size: float) -> None:
        s = sanitize(s)
        if not s:
            return
        self._ops += (
            f"BT /{font} {_num(size)} Tf {_num(x)} {_num(PAGE_H - y)} Td "
            f"({_escape(s)}) Tj ET\n"
        ).encode("ascii")

    def _rect(self, x: float, y: float, w: float, h: float,
              fill: Optional[str] = None, stroke: Optional[str] = None) -> None:
        box = f"{_num(x)} {_num(PAGE_H - y - h)} {_num(w)} {_num(h)} re "
        if fill:
            self._ops += f"{fill} rg ".encode("ascii")
            if stroke:
                self._ops += f"{stroke} RG {_num(GRID_WIDTH)} w ".encode("ascii")
                self._ops += (box + "B\n").encode("ascii")
            else:
                self._ops += (box + "f\n").encode("ascii")
        elif stroke:
            self._ops += f"{stroke} RG {_num(GRID_WIDTH)} w ".encode("ascii")
            self._ops += (box + "S\n").encode("ascii")

    def _new_page(self) -> None:
        self.pages.append(bytes(self._ops) or b" ")
        self._ops = bytearray()
        self._y = MARGIN_TOP

    def _break_if(self, needed: float) -> None:
        """Start a fresh page when the cursor would run into the bottom margin."""
        if self._started and self._y + needed > LIMIT_Y:
            self._new_page()
        self._started = True

    def _line(self, s: str, font: str, size: float, gap: float) -> None:
        height = size + gap
        self._break_if(height)
        self._text(MARGIN_X, self._y + size, s, font, size)
        self._y += height

    # -- blocks ------------------------------------------------------------
    def title(self, s: str) -> None:
        self._line(s, FONT_BOLD, TITLE_SIZE, TITLE_GAP)

    def meta(self, s: str) -> None:
        self._line(s, FONT_REG, META_SIZE, LINE_GAP)

    def heading(self, s: str) -> None:
        self._break_if(SECTION_SIZE + ROW_H)
        self._line(s, FONT_BOLD, SECTION_SIZE, SECTION_GAP)

    def paragraph(self, text: str) -> None:
        for line in wrap(text):
            self._line(line, FONT_REG, TEXT_SIZE, LINE_GAP)

    def block_gap(self) -> None:
        self._y += 6.0

    def table(self, table: Table) -> None:
        if table.title:
            self.heading(table.title)
        widths = table.widths
        self._break_if(ROW_H * 2)
        self._rect(MARGIN_X, self._y, CONTENT_W, ROW_H, fill=HEADER_FILL)
        x = MARGIN_X
        for (header, _w, align), cw in zip(table.columns, widths):
            self._cell(x, cw, align, header, FONT_BOLD)
            x += cw
        self._y += ROW_H
        if not table.rows:
            self._line(EMPTY_NOTE, FONT_REG, META_SIZE, LINE_GAP)
            self._y += TABLE_GAP
            return
        top = self._y
        for row in table.rows:
            self._break_if(ROW_H)
            x = MARGIN_X
            for value, (_h, _w, align), cw in zip(row, table.columns, widths):
                self._cell(x, cw, align, value, FONT_REG)
                x += cw
            self._y += ROW_H
        self._rect(MARGIN_X, top, CONTENT_W, self._y - top, stroke=GRID_LINE)
        self._y += TABLE_GAP

    def _cell(self, x: float, width: float, align: str, value: str, font: str) -> None:
        label = _truncate(value, _cell_chars(width, TABLE_SIZE))
        if align == "r":
            x = x + width - CELL_PAD - len(label) * TABLE_SIZE * AVG_CHAR_W
        else:
            x += CELL_PAD
        self._text(x, self._y + TABLE_SIZE, label, font, TABLE_SIZE)

    # -- serialization -----------------------------------------------------
    def build(self, title: str, producer: str = "llm-gateway reports") -> bytes:
        """Close the last page, then write every object, the xref and trailer."""
        self._new_page()

        objects: List[bytes] = []
        first_page_obj = 6
        kids = " ".join(f"{first_page_obj + 2 * i} 0 R" for i in range(len(self.pages)))
        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")                           # 1
        objects.append((
            f"<< /Type /Pages /Count {len(self.pages)} /Kids [{kids}] "
            f"/MediaBox [0 0 {_num(PAGE_W)} {_num(PAGE_H)}] "
            f"/Resources << /Font << /{FONT_REG} 3 0 R /{FONT_BOLD} 4 0 R >> >> >>"
        ).encode("ascii"))                                                             # 2
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")      # 3
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")  # 4
        objects.append((
            f"<< /Title ({_escape(sanitize(title))}) "
            f"/Producer ({_escape(sanitize(producer))}) >>"
        ).encode("ascii"))                                                             # 5
        for content in self.pages:
            objects.append((
                f"<< /Type /Page /Parent 2 0 R /Contents {len(objects) + 2} 0 R >>"
            ).encode("ascii"))
            objects.append((
                f"<< /Length {len(content)} >>\nstream\n"
            ).encode("ascii") + content + b"endstream")

        buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: List[int] = []
        for i, body in enumerate(objects, start=1):
            offsets.append(len(buf))
            buf += b"%d 0 obj\n" % i + body + b"\nendobj\n"

        xref_at = len(buf)
        buf += b"xref\n0 %d\n" % (len(objects) + 1)
        buf += b"0000000000 65535 f \n"
        for off in offsets:
            buf += b"%010d 00000 n \n" % off
        buf += (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info 5 0 R >>\n"
            f"startxref\n{xref_at}\n%%EOF\n"
        ).encode("ascii")
        return bytes(buf)


def render_report_pdf(title: str, meta_lines: Sequence[str], narrative: Optional[str],
                      tables: Sequence[Table]) -> bytes:
    """Title + metadata + optional narrative + tables -> A4 portrait PDF bytes."""
    doc = _Pdf()
    doc.title(title)
    for line in meta_lines:
        if line:
            doc.meta(line)
    doc.block_gap()
    for para in (narrative or "").split("\n\n"):
        if para.strip():
            doc.paragraph(para)
            doc.block_gap()
    for table in tables:
        doc.table(table)
    return doc.build(title)
