"""Office files made from a drafted working file (the `convert_file` tool).

The analysis sandbox is stdlib-only and writes no files, so a model cannot build a
Word, PowerPoint or Excel file there. It drafts Markdown or CSV with `draft_file`
and the engine converts it here. Word and PowerPoint reuse the deliverable
renderers in `export_office` (without the provenance appendix, which belongs to an
approved deliverable); Excel has its own small writer below.

Pure functions on text and bytes: no database, no I/O, safe to run in a thread.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

from tret.services import export_office
from tret.services.html_sanitize import render_markdown

XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# What the model may ask for, by source extension. Plain text is read as Markdown.
MARKDOWN_EXTENSIONS = frozenset({"md", "markdown", "txt"})
CSV_EXTENSIONS = frozenset({"csv"})
OFFICE_FORMATS = {
    "docx": export_office.DOCX_CONTENT_TYPE,
    "pptx": export_office.PPTX_CONTENT_TYPE,
    "xlsx": XLSX_CONTENT_TYPE,
}
OFFICE_CONTENT_TYPES = frozenset(OFFICE_FORMATS.values())

# One sheet, a header row and data rows. Well inside Excel's own limits; a CSV
# bigger than this is a dataset, not a worksheet a member will open.
XLSX_MAX_ROWS = 100_000
XLSX_MAX_COLUMNS = 256
# The whole sheet, header included. A CSV is parsed in full by the converter, and
# the smallest machine has 1 GB; 200,000 cells is a few tens of MB at most.
XLSX_MAX_CELLS = 200_000
# A source over this is refused on its stored size, before it is read or parsed.
CONVERT_MAX_SOURCE_BYTES = 1024 * 1024
# What `draft_file` refuses to write as text: it would be a corrupt Office/PDF file.
BINARY_DRAFT_EXTENSIONS = frozenset({"docx", "pptx", "xlsx", "doc", "ppt", "xls", "pdf"})
_XLSX_CELL_MAX_CHARS = 32_767  # Excel's own limit for one cell
_XLSX_COLUMN_MAX_WIDTH = 60
_XLSX_COLUMN_MIN_WIDTH = 8

# A clean number: optional minus, no leading zero (except 0 itself), at most 15
# significant digits (the most a spreadsheet number keeps exactly).
_CLEAN_NUMBER_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
# Characters XML (so an .xlsx) cannot hold: C0 controls other than tab/LF/CR,
# lone surrogates and the U+FFFE / U+FFFF non-characters.
_ILLEGAL_XML_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
# Characters that make a spreadsheet read a cell as a formula or command.
_FORMULA_LEADERS = ("=", "+", "-", "@", "\t", "\r")


class ConversionError(ValueError):
    """The text cannot be turned into that file; the message is for the model."""


# ── formulas: a strict allowlist ─────────────────────────────────────────────
# A CSV cell starting with `=` becomes a live formula ONLY when the whole text
# tokenizes and parses inside the small grammar below; anything else (a quote, a
# sheet or workbook reference, a name, any other function, `&`, `%`, ...) is
# stored as text exactly as before. The validator fails closed: every character
# must belong to a token, every function and cell reference is checked, and the
# result is rebuilt from the tokens (uppercase), never copied from the input.
FORMULA_MAX_CHARS = 200
FORMULA_MAX_DEPTH = 20
# function -> (fewest, most) arguments; None = no upper limit
FORMULA_FUNCTIONS: dict[str, tuple[int, int | None]] = {
    "SUM": (1, None), "AVERAGE": (1, None), "MIN": (1, None), "MAX": (1, None),
    "COUNT": (1, None), "COUNTA": (1, None), "SUMPRODUCT": (1, None), "MEDIAN": (1, None),
    "ROUND": (2, 2), "ROUNDUP": (2, 2), "ROUNDDOWN": (2, 2),
    "ABS": (1, 1), "IF": (2, 3),
}
_FORMULA_NUMBER_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_FORMULA_WORD_RE = re.compile(r"[A-Za-z$][A-Za-z0-9$_.]*")
_FORMULA_CELL_RE = re.compile(r"\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6}")
_FORMULA_COMPARISONS = ("<=", ">=", "<>", "=", "<", ">")
# Excel's grid, and how much of it one formula may sweep (a SUMPRODUCT over a whole
# sheet would make the file slow to open).
FORMULA_MAX_COLUMN = 16384  # XFD
FORMULA_MAX_ROW = 1_048_576
FORMULA_MAX_RANGE_CELLS = 1_000_000
FORMULA_MAX_TOTAL_CELLS = 2_000_000
_FORMULA_CELL_PARTS_RE = re.compile(r"\$?([A-Z]{1,3})\$?([0-9]+)")


def _cell_position(ref: str) -> tuple[int, int] | None:
    """`(column, row)` of one cell reference, or None when it lies outside Excel's grid."""
    m = _FORMULA_CELL_PARTS_RE.fullmatch(ref.upper())
    if m is None:
        return None
    column = 0
    for ch in m.group(1):
        column = column * 26 + ord(ch) - 64
    row = int(m.group(2))
    if not 1 <= column <= FORMULA_MAX_COLUMN or not 1 <= row <= FORMULA_MAX_ROW:
        return None
    return column, row


def _references_fit(tokens: list[tuple[str, str]]) -> bool:
    """Every reference is on the grid, every range is at most `FORMULA_MAX_RANGE_CELLS`
    cells (corners in either order) and all ranges together at most `FORMULA_MAX_TOTAL_CELLS`."""
    total = 0
    for kind, text in tokens:
        if kind != "ref":
            continue
        corners = [_cell_position(part) for part in text.split(":")]
        if any(c is None for c in corners):
            return False
        if len(corners) == 2:
            (c1, r1), (c2, r2) = corners  # type: ignore[misc]
            area = (abs(c1 - c2) + 1) * (abs(r1 - r2) + 1)
            if area > FORMULA_MAX_RANGE_CELLS:
                return False
            total += area
    return total <= FORMULA_MAX_TOTAL_CELLS


def _formula_tokens(body: str) -> list[tuple[str, str]] | None:
    """`[(kind, text)]` for the formula body (without the `=`), or None when any
    character is not part of an allowed token. Kinds: num, ref, func, op, lparen,
    rparen, comma."""
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(body)

    def next_non_space(at: int) -> str:
        while at < n and body[at] == " ":
            at += 1
        return body[at] if at < n else ""

    while i < n:
        ch = body[i]
        if ch == " ":
            i += 1
        elif ch.isascii() and (ch.isdigit() or ch == "."):
            m = _FORMULA_NUMBER_RE.match(body, i)
            if m is None or (m.end() < n and (body[m.end()].isalnum() or body[m.end()] in "$_.")):
                return None
            tokens.append(("num", m.group()))
            i = m.end()
        elif ch.isascii() and (ch.isalpha() or ch == "$"):
            m = _FORMULA_WORD_RE.match(body, i)
            if m is None:
                return None
            word = m.group()
            i = m.end()
            if next_non_space(i) == "(":
                if word.upper() not in FORMULA_FUNCTIONS:
                    return None
                tokens.append(("func", word.upper()))
                continue
            if not _FORMULA_CELL_RE.fullmatch(word):
                return None  # a defined name, a column, a bare identifier
            ref = word.upper()
            if i < n and body[i] == ":":  # a range: a second cell reference right after the colon
                m2 = _FORMULA_WORD_RE.match(body, i + 1)
                if m2 is None or not _FORMULA_CELL_RE.fullmatch(m2.group()):
                    return None
                if m2.end() < n and body[m2.end()] == ":":
                    return None
                ref += ":" + m2.group().upper()
                i = m2.end()
            tokens.append(("ref", ref))
        elif ch in "+-*/^":
            tokens.append(("op", ch))
            i += 1
        elif ch == "(":
            tokens.append(("lparen", ch))
            i += 1
        elif ch == ")":
            tokens.append(("rparen", ch))
            i += 1
        elif ch == ",":
            tokens.append(("comma", ch))
            i += 1
        else:
            for op in _FORMULA_COMPARISONS:
                if body.startswith(op, i):
                    tokens.append(("cmp", op))
                    i += len(op)
                    break
            else:
                return None  # quotes, !, [, ], :, ;, |, @, #, &, %, tabs, non-ASCII, ...
    return tokens


class _FormulaParser:
    """Recursive descent over the tokens: comparison > additive > term > power >
    unary > primary. Only checks the shape; it builds nothing."""

    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.pos = 0

    def _peek(self) -> tuple[str, str]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else ("end", "")

    def _take(self) -> tuple[str, str]:
        tok = self._peek()
        self.pos += 1
        return tok

    def parse(self) -> bool:
        return self._expr(0) and self.pos == len(self.tokens)

    def _expr(self, depth: int) -> bool:
        if depth > FORMULA_MAX_DEPTH or not self._additive(depth):
            return False
        while self._peek()[0] == "cmp":
            self._take()
            if not self._additive(depth):
                return False
        return True

    def _additive(self, depth: int) -> bool:
        if not self._term(depth):
            return False
        while self._peek() in (("op", "+"), ("op", "-")):
            self._take()
            if not self._term(depth):
                return False
        return True

    def _term(self, depth: int) -> bool:
        if not self._power(depth):
            return False
        while self._peek() in (("op", "*"), ("op", "/")):
            self._take()
            if not self._power(depth):
                return False
        return True

    def _power(self, depth: int) -> bool:
        if not self._unary(depth):
            return False
        while self._peek() == ("op", "^"):
            self._take()
            if not self._unary(depth):
                return False
        return True

    def _unary(self, depth: int) -> bool:
        while self._peek() in (("op", "+"), ("op", "-")):
            self._take()
        return self._primary(depth)

    def _primary(self, depth: int) -> bool:
        kind, text = self._take()
        if kind in ("num", "ref"):
            return True
        if kind == "lparen":
            return self._expr(depth + 1) and self._take()[0] == "rparen"
        if kind == "func":
            if self._take()[0] != "lparen":
                return False
            args = 1
            if not self._expr(depth + 1):
                return False
            while self._peek()[0] == "comma":
                self._take()
                args += 1
                if not self._expr(depth + 1):
                    return False
            least, most = FORMULA_FUNCTIONS[text]
            return self._take()[0] == "rparen" and args >= least and (most is None or args <= most)
        return False


def validate_formula(text: str) -> str | None:
    """The formula (`=SUM(B2:B9)`, rebuilt from its tokens, functions and cell
    references uppercase) when `text` is entirely inside the allowlist, else None.
    Only text starting with `=` can pass; a leading `+`, `-`, `@`, tab or CR never
    does, and neither does anything over 200 characters."""
    if not text.startswith("=") or len(text) > FORMULA_MAX_CHARS:
        return None
    tokens = _formula_tokens(text[1:])
    if not tokens or not _FormulaParser(tokens).parse() or not _references_fit(tokens):
        return None
    return "=" + "".join(t for _, t in tokens)


@dataclass(frozen=True)
class XlsxResult:
    """A converted sheet and what is in it. `rows` counts the header row."""

    data: bytes
    rows: int
    columns: int
    formulas: int
    kept_as_text: int  # `=` cells outside the allowlist, stored as text


def markdown_to_docx(markdown_text: str, title: str) -> bytes:
    """A plain (no cover page) Word file from Markdown."""
    return export_office.render_docx(
        render_markdown(markdown_text), title, [], None, theme="plain", provenance=False
    )


def markdown_to_pptx(markdown_text: str, title: str) -> bytes:
    """A PowerPoint file from Markdown: each level-1/2 heading starts a slide."""
    return export_office.render_pptx(
        render_markdown(markdown_text), title, [], None, provenance=False
    )


@dataclass(frozen=True)
class PptxStructure:
    """What a rendered deck holds, read back from its own bytes and the Markdown it
    came from. `slides` counts the title slide; `continuation`, `overview` and `notes`
    count only slides the renderer ADDED (a heading the author wrote is not one)."""

    slides: int
    continuation: int
    overview: bool
    notes: bool


_MD_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_MD_RULE_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_MD_FENCE_RE = re.compile(r"^ {0,3}(```|~~~)")


def _source_outline(markdown: str) -> tuple[list[str], bool, bool]:
    """From the Markdown source: the heading texts (markup stripped, as a slide title
    would show them), whether text comes before the first level-1/2 heading (a leading
    level-1 title aside), and whether a `---` rule is followed by content other than a
    level-1/2 heading. Fenced code is skipped."""
    headings: list[str] = []
    preamble = notes = False
    seen_content = seen_split = False  # any non-blank line so far / a level-1/2 heading met
    pending_rule = False
    in_fence = False
    for line in markdown.splitlines():
        if _MD_FENCE_RE.match(line):
            in_fence = not in_fence
            content, level = True, 0
        elif in_fence:
            content, level = True, 0
        elif not line.strip():
            continue
        elif m := _MD_HEADING_RE.match(line):
            level = len(m.group(1))
            headings.append(re.sub(r"[*_`]", "", m.group(2)).strip())
            content = level > 2
            if level == 1 and not seen_content:
                seen_content = True  # the document title
                continue
        elif _MD_RULE_RE.match(line):
            if seen_split:
                pending_rule = True
            seen_content = True
            continue
        else:
            content, level = True, 0
        seen_content = True
        if level in (1, 2):
            seen_split, pending_rule = True, False
            continue
        if content and not seen_split:
            preamble = True
        if content and pending_rule:
            notes, pending_rule = True, False
    return headings, preamble, notes


def pptx_structure(data: bytes, markdown: str) -> PptxStructure:
    """Reopen a deck and count its slides (never an estimate from the Markdown). Which
    of them the renderer added (an Overview for text before the first heading, a Notes
    slide after a `---` rule, "(cont.)" slides for long sections) is decided from the
    Markdown `markdown` the deck was made from, not from titles alone: an author's own
    `## Overview`, `## Notes` or `## Costs (cont.)` is not reported as added. When the
    source cannot settle it, nothing is claimed."""
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    titles = [
        (s.shapes.title.text_frame.text if s.shapes.title is not None else "").strip()
        for s in prs.slides
    ]
    body = titles[1:]  # the first slide is always the title slide
    headings, preamble, notes = _source_outline(markdown)
    written = {h.casefold() for h in headings}
    return PptxStructure(
        slides=len(titles),
        continuation=sum(t.endswith("(cont.)") and t.casefold() not in written for t in body),
        overview="Overview" in body and preamble and "overview" not in written,
        notes="Notes" in body and notes and "notes" not in written,
    )


def _typed_cell(text: str):
    """`(value, is_text)`: a number only when the text is a clean number."""
    if _CLEAN_NUMBER_RE.match(text):
        digits = text.lstrip("-").replace(".", "")
        if len(digits) <= 15:
            return (float(text) if "." in text else int(text)), False
    return text, True


def _cell_text(raw: str) -> str:
    return _ILLEGAL_XML_RE.sub("", raw)[:_XLSX_CELL_MAX_CHARS]


def _read_csv(csv_text: str):
    """Non-empty CSV rows, one at a time. A `csv.Error` (a field over the reader's
    limit, a NUL byte) becomes a `ConversionError`."""
    try:
        for row in csv.reader(io.StringIO(csv_text, newline="")):
            if row:
                yield row
    except csv.Error as e:
        raise ConversionError(f"The CSV could not be read: {e}") from e


def csv_to_xlsx(csv_text: str, title: str = "Sheet1") -> bytes:
    """The bytes of `build_xlsx`."""
    return build_xlsx(csv_text, title).data


def build_xlsx(csv_text: str, title: str = "Sheet1") -> XlsxResult:
    """One worksheet from CSV text. Header row bold and frozen; clean numbers
    typed; everything else text. A cell that starts with `+`, `-`, `@`, tab or CR
    is always stored as a string, and so is a cell starting with `=` unless the
    whole text passes `validate_formula` (a small allowlist of arithmetic, same-sheet
    cell references and a few functions): then it is a live formula. A CSV can
    therefore never plant a command, a link or an external reference in the
    member's workbook.

    Two streaming passes, never the whole CSV as a list: the first counts rows,
    cells and column widths and stops at the first limit it passes; the second
    writes a write-only workbook (column widths and the frozen pane must be set
    before the first row is appended, hence the first pass)."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    nrows = ncells = width = 0
    widths: list[int] = []
    for row in _read_csv(csv_text):
        nrows += 1
        ncells += len(row)
        if len(row) > XLSX_MAX_COLUMNS:
            raise ConversionError(
                f"The CSV has a row with more than {XLSX_MAX_COLUMNS} columns; a sheet takes at most "
                f"{XLSX_MAX_COLUMNS} columns. Split it into smaller files."
            )
        if nrows > XLSX_MAX_ROWS:
            raise ConversionError(
                f"The CSV has more than {XLSX_MAX_ROWS} rows; a sheet takes at most {XLSX_MAX_ROWS} rows. "
                "Split it into smaller files."
            )
        if ncells > XLSX_MAX_CELLS:
            raise ConversionError(
                f"The CSV has more than {XLSX_MAX_CELLS} cells; a sheet takes at most {XLSX_MAX_CELLS} cells. "
                "Split it into smaller files."
            )
        width = max(width, len(row))
        widths.extend([0] * (width - len(widths)))
        for c, raw in enumerate(row):
            text = _cell_text(raw)
            length = max((len(line) for line in text.splitlines()), default=0)
            widths[c] = max(widths[c], length)
    if not nrows:
        raise ConversionError("The CSV is empty; there is nothing to put in a sheet.")

    wb = Workbook(write_only=True)
    ws = wb.create_sheet((re.sub(r"[\[\]:*?/\\]", " ", title).strip() or "Sheet1")[:31])
    ws.freeze_panes = "A2"
    for c, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(c)].width = min(
            max(w + 2, _XLSX_COLUMN_MIN_WIDTH), _XLSX_COLUMN_MAX_WIDTH
        )
    bold = Font(bold=True)
    formulas = kept_as_text = 0
    for r, row in enumerate(_read_csv(csv_text), start=1):
        cells = []
        for raw in row:
            text = _cell_text(raw)
            if r == 1:
                cell = WriteOnlyCell(ws, value=text)
                cell.data_type = "s"
                cell.font = bold
                cells.append(cell)
                continue
            value, is_text = _typed_cell(text.strip())
            if not is_text:
                cells.append(value)
            elif text.startswith(_FORMULA_LEADERS):
                formula = validate_formula(text)
                cell = WriteOnlyCell(ws, value=formula or text)
                if formula:
                    cell.data_type = "f"
                    formulas += 1
                else:
                    cell.data_type = "s"  # openpyxl would otherwise store "=..." as a formula
                    kept_as_text += text.startswith("=")
                cells.append(cell)
            else:
                cells.append(text)
        ws.append(cells)
    out = io.BytesIO()
    try:
        wb.save(out)
    except ValueError as e:  # openpyxl refusing a value it cannot store
        raise ConversionError(f"The CSV could not be put in a sheet: {e}") from e
    return XlsxResult(out.getvalue(), nrows, width, formulas, kept_as_text)
