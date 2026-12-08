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
    """One worksheet from CSV text. Header row bold and frozen; clean numbers
    typed; everything else text. Text is never evaluated: a cell that starts
    with `=`, `+`, `-`, `@`, tab or CR is stored as a string, so a CSV cannot
    plant a formula in the member's workbook.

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
                cell = WriteOnlyCell(ws, value=text)
                cell.data_type = "s"  # openpyxl would otherwise store "=..." as a formula
                cells.append(cell)
            else:
                cells.append(text)
        ws.append(cells)
    out = io.BytesIO()
    try:
        wb.save(out)
    except ValueError as e:  # openpyxl refusing a value it cannot store
        raise ConversionError(f"The CSV could not be put in a sheet: {e}") from e
    return out.getvalue()
