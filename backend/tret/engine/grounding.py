"""Prose grounding: the same discipline `validation.py`'s cited-values
cross-check holds structured output to, applied to chat/freeform text.

A chat/freeform task's answer *is* its prose — there is no schema and no
`cited_values` array for `validate_cited_values` to check numbers against. A
model can therefore say "the retrieved record shows score 58" in a run where
every `lookup_dataset` call came back empty, and nothing in the loop notices.
This module gives the engine (`engine/harness.py`) a number-level version of
the same check: every number in a reply must trace to something a tool
returned or something the user wrote, or it gets flagged.

It works in two passes. `extract_numbers` finds numeric tokens in one piece of
text and normalises them so `71`, `71.0` and `71.00` (or `1,234` and `1234`)
compare equal. `evidence_numbers` unions that extraction over everything the
model actually saw this run — tool results (minus their own echoed call
arguments — see its docstring), the system prompt, the user's own words, and
prior *user* turns — while carefully excluding the engine's own injected
nudges (they are not evidence; they are the engine talking to the model) and
every assistant-role message, from this run or an earlier one, including the
reply being checked — a rejected draft's own fabricated numbers must not
count as evidence for its rewrite, and neither must a prior run's, which may
itself have shipped one unresolved. `unsupported_numbers` is the diff: a
reply number not in evidence outright still clears if it is evidence rounded,
a percent/fraction of evidence, or arithmetic over other supported reply
numbers (see its docstring for all four rules) — and the whole check is
skipped, not merely passed, on a run with nothing retrieved to contradict
(`run_has_retrieval_evidence`).
"""
from __future__ import annotations

import bisect
import itertools
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import NamedTuple

from tret.engine.calculator import is_neutral_operand, result_depends_on_operands
from tret.providers.base import Msg
from tret.services.transcript import ENGINE_NUDGE_KEY

# The model gets two rewrites after a grounding failure; the third failing
# reply ships as-is, flagged unresolved, rather than being nudged again.
# Mirrors `RunContext.max_repair_attempts`'s shape (engine/tools.py,
# engine/harness.py `_record`): the count of *failed checks* is compared
# against this, not the count of nudges sent — the attempt that meets the
# ceiling is kept rather than retried, so at most `GROUNDING_MAX_REPAIRS - 1`
# nudges are ever sent.
GROUNDING_MAX_REPAIRS = 3

# Two independent lookbehinds, not one combined `[\w.\-]` class, is what lets
# a number preceded by a *digit-only* hyphen through while still excluding a
# letter-coded one:
#   `(?<![\w.])`      — not glued onto a word character or a decimal point.
#   `(?<![A-Za-z]-)`  — not immediately after "<letter>-", which is what a
#                        hazard code's numeric suffix always looks like
#                        (`S-011`, `R-VALLEY`, `COVID-19`) and a numeric range
#                        never does.
# Together these let `2019-2021` and `40-58` yield both operands (the second
# number is preceded by "<digit>-", which neither lookbehind excludes) while
# still refusing a code's suffix (preceded by "<letter>-"). Deliberately does
# not match a leading minus sign either way: a number preceded by `-` with no
# letter before that still fails the first lookbehind if anything else
# preceded it, and where nothing did there simply is no sign to speak of in
# this module's terms (see `_normalize`'s own note on `-0`) — this was already
# true before the split and stays true after it.
#
# The number itself is two alternatives, tried in that order:
#   `dec` — a decimal (`\.\d+` required) with an optional trailing UNIT
#           LETTER SUFFIX (up to three letters: `C`, `bn`, `kWh`) *not* captured
#           into the value, so `1.5C` extracts `1.5` and `$2.5bn` extracts `2.5`
#           rather than failing to match at all (the old single-branch regex
#           would backtrack off the decimal point entirely rather than accept
#           a glued unit, silently dropping the fractional part). The choice
#           to allow this only for decimals, not bare integers, is deliberate
#           and simpler than trying to special-case which trailing letters are
#           "units": a bare integer glued to a letter (`27001a`) is far more
#           likely to be a code than a cited figure with a suffix, so it stays
#           excluded exactly as before.
#   `int` — a plain integer/percent, unchanged from before: no trailing letter
#           tolerated at all.
# `(?![\w])` still closes off both — a trailing digit or underscore right
# after the consumed unit letter (or after a bare integer) still isn't a
# match.
_NUMBER_RE = re.compile(
    r"(?<![\w.])(?<![A-Za-z]-)"
    r"(?:(?P<dec>\d[\d,]*\.\d+%?)(?:[A-Za-z]{1,3})?(?![\w])|(?P<int>\d[\d,]*%?)(?![\w])"
    # `glued` - a bare integer fused to a recognised unit ("4x", "5MW", "3yr"):
    # the unit is not captured, and the figure counts as unit-bearing (R12).
    r"|(?P<glued>\d[\d,]*)(?=(?:x|yrs?|kWh|MWh|GWh|kW|MW|GW|kg|tCO2e|bn|m|k|t)(?![A-Za-z0-9_])))"
)

# `\d{4}-\d{2}-\d{2}` — an ISO date. A date is not a claimed figure ("filed on
# 2026-09-11" is not citing the numbers 2026, 9 and 11 as data), so any
# `_NUMBER_RE` match that falls inside a span this pattern covers is dropped
# in `_scan_tokens` rather than treated as something a reply must ground.
# Evidence keeps the dates it holds apart from its numbers (`extract_dates`,
# `EvidenceSet.dates`): a source that says `2026-09-11` supports "11 September
# 2026" and "2026", never a bare "11%". Only a VALID date counts (month 1-12,
# day 1-31); `1234-56-78` is dropped from evidence altogether. A four-digit year
# on its own (`2026` with no `-09-11` attached) is still a plain number.
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

# Below this, a bare integer (no decimal point) is exempt — "3 tools", "we
# checked 2 datasets". Small counts like these are ordinary English, not the
# kind of figure the trust doctrine cares about, and treating every one as a
# citation would flag prose no one would call fabricated.
_EXEMPT_BELOW = 10


def _normalize(raw: str) -> str:
    """Canonical form of a matched numeric token, `%` and thousands commas
    stripped, so `71`, `71.0`, `71.00` and `1,234` / `1234` compare equal.

    `Decimal.normalize()` strips trailing zeros (and can switch to exponent
    form, e.g. `100` -> `1E+2`); `format(..., 'f')` puts it back in fixed
    notation. Zero is special-cased because `Decimal('0').normalize()` can
    come back as `Decimal('-0')` depending on the input's own sign bit
    (irrelevant here since the regex never captures a leading `-`, but this
    keeps the function correct on its own terms rather than by accident of
    what callers happen to pass it).
    """
    value = Decimal(raw.rstrip("%").replace(",", ""))
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _decimal_places(raw: str) -> int:
    """How many digits follow the decimal point in a token's raw surface
    form, or 0 for an integer — used both to tell the `dec`/`int` regex
    branches apart after the fact and, in `unsupported_numbers`, as the
    precision a rounding comparison must match to.
    """
    core = raw.split("%", 1)[0]
    if "." not in core:
        return 0
    return len(core.split(".", 1)[1])


class _Tok(NamedTuple):
    raw: str
    norm: str
    start: int
    end: int


# What makes a small bare integer a claimed figure after all (R12): a unit
# word or symbol right behind it ("3 yr", "2 months", "4x", "5 MW") or a
# currency symbol right before it ("$5"). "3 datasets" stays exempt.
_UNIT_WORDS = (
    r"yrs?\b|years?\b|months?\b|mos?\b|[kMGT]?Wh?\b|tCO2e?\b|kg\b|lbs?\b"
    r"|tonnes?\b|tons?\b|mt\b|gal(?:lons?)?\b|therms?\b|usd\b|eur\b|bn\b"
)
_UNIT_AFTER_RE = re.compile(
    # spaced or glued: "5 yr", "5%", "5x"; hyphenated words: "5-year", "3-month"
    rf"[ \t]?(?:%|×|x\b|t\b|{_UNIT_WORDS})|-(?:{_UNIT_WORDS})",
    re.IGNORECASE,
)
_CURRENCY_CHARS = "$€£¥"


def _has_unit_or_currency(text: str, start: int, end: int) -> bool:
    if _UNIT_AFTER_RE.match(text, end):
        return True
    i = start - 1
    if i >= 0 and text[i] in " \t":
        i -= 1
    return i >= 0 and text[i] in _CURRENCY_CHARS


def extract_dates(text: str) -> set[tuple[int, int, int]]:
    """`(year, month, day)` of every valid ISO date in `text` (month 1-12, day 1-31)."""
    out: set[tuple[int, int, int]] = set()
    for m in _ISO_DATE_RE.finditer(text or ""):
        year, month, day = (int(p) for p in m.group().split("-"))
        if 1 <= month <= 12 and 1 <= day <= 31:
            out.add((year, month, day))
    return out


def _scan_tokens(text: str, *, lenient: bool = False) -> list[_Tok]:
    """Every numeric token in `text` with its position, in order.

    Exemptions (skipped when `lenient`, which evidence extraction uses — what
    the run saw includes every number, small ones and ordinals too):

    * a markdown list ordinal at the start of its line (`1. `, `2) `);
    * any piece of an ISO date (`_ISO_DATE_RE`), in a reply and in evidence alike
      (evidence keeps valid dates apart: `extract_dates`);
    * a bare integer under `_EXEMPT_BELOW` with no decimal point, no `%`, no
      unit word right behind it and no currency symbol right before it.
    """
    if not text:
        return []
    date_spans = [m.span() for m in _ISO_DATE_RE.finditer(text)]
    out: list[_Tok] = []
    for m in _NUMBER_RE.finditer(text):
        if any(m.start() < de and m.end() > ds for ds, de in date_spans):
            continue  # inside an ISO date — not a claimed figure at all
        # The `dec` branch may have consumed a trailing unit letter (`1.5C`)
        # that is not part of the value, so the raw surface form comes from
        # whichever named branch matched, never from the whole match.
        glued = m.group("glued")
        raw = m.group("dec") or m.group("int") or glued
        # A comma after the number is punctuation, not a thousands separator.
        stripped = raw.rstrip(",")
        end = m.start() + len(stripped) if glued else m.end()
        raw = stripped
        if not lenient:
            line_start = text.rfind("\n", 0, m.start()) + 1
            if text[line_start : m.start()].strip() == "":
                after = text[m.end() : m.end() + 2]
                if after[:1] in (".", ")") and (len(after) < 2 or after[1].isspace()):
                    continue  # markdown list ordinal, e.g. "1. " / "2) "
        try:
            normalized = _normalize(raw)
        except InvalidOperation:  # pragma: no cover - regex shouldn't allow this
            continue
        if not lenient and "." not in raw and "%" not in raw and not glued:
            try:
                small = abs(int(normalized)) < _EXEMPT_BELOW
            except ValueError:  # pragma: no cover
                small = False
            if small and not _has_unit_or_currency(text, m.start(), m.end()):
                continue
        out.append(_Tok(raw, normalized, m.start(), end))
    return out


def _iter_number_tokens(text: str, *, lenient: bool = False) -> list[tuple[str, str]]:
    """`(raw surface form, normalized value)` for every non-exempt numeric
    token in `text`, in the order they appear."""
    return [(t.raw, t.norm) for t in _scan_tokens(text, lenient=lenient)]


def extract_numbers(text: str, *, lenient: bool = False) -> set[str]:
    """The set of normalized numeric values present in `text`."""
    return {t.norm for t in _scan_tokens(text, lenient=lenient)}


# ── what part of a reply is checked (R11) ────────────────────────────────────
# Code is not prose: a stylesheet's `padding: 5%` is not a claimed figure.
_SKIP_LANGS = frozenset(
    {
        "css", "scss", "sass", "less", "js", "javascript", "jsx", "ts", "typescript", "tsx",
        "python", "py", "sh", "bash", "shell", "zsh", "sql",
    }
)
_HTML_LANGS = frozenset({"html", "htm", "svg", "xml"})
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([\w+#.-]*)")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_HTML_DOC_RE = re.compile(r"\s*(?:<!doctype\s+html|<html\b)", re.IGNORECASE)
_HTML_DROP_RE = re.compile(
    r"<!--.*?(?:-->|\Z)"
    r"|<(style|script)\b[^>]*>.*?(?:</\1\s*>|\Z)"
    r"|<(template|noscript)\b[^>]*>.*?(?:</\2\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(
    r"</?[A-Za-z!](?:\"[^\"]*\"|'[^']*'|[^<>\"'])*(?:>|\Z)|&#?\w+;"
)
_LIST_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")


# Nouns for parts of a file the agent just wrote ("a 12 tab workbook", "14
# sections", "11 slides"): a count like that describes the structure of the
# agent's own output and no source can contain it. Kept short on purpose: rows,
# columns, pages, characters, words, lines and bytes are NOT here (rows, columns
# and pages commonly describe source data, which must still be grounded; the size
# words are measured by `draft_file` / `measure_file`), and neither is "panel", a
# common subject word in climate work ("37 panels installed"). Only a count under
# `_OUTPUT_STRUCTURE_MAX` is exempt: a deck of 120 slides is not a thing to wave
# through.
OUTPUT_STRUCTURE_NOUNS = ("tab", "section", "heading", "slide")
_OUTPUT_STRUCTURE_MAX = 100
_OUTPUT_STRUCTURE_AFTER_RE = re.compile(
    rf"(?:[ \t]+|-)(?:{'|'.join(OUTPUT_STRUCTURE_NOUNS)})s?\b", re.IGNORECASE
)
_PLAIN_INTEGER_RE = re.compile(r"\d[\d,]*")


def _is_output_structure_count(text: str, tok: _Tok) -> bool:
    """A plain integer under `_OUTPUT_STRUCTURE_MAX` (no decimal, no `%`, no
    currency) directly followed by an `OUTPUT_STRUCTURE_NOUNS` word."""
    if not _PLAIN_INTEGER_RE.fullmatch(tok.raw):
        return False
    if int(tok.norm) >= _OUTPUT_STRUCTURE_MAX:
        return False
    i = tok.start - 1
    if i >= 0 and text[i] in " \t":
        i -= 1
    if i >= 0 and text[i] in _CURRENCY_CHARS:
        return False
    return _OUTPUT_STRUCTURE_AFTER_RE.match(text, tok.end) is not None


# ── what evidence can support, beyond the plain number pool ──────────────────
# Two kinds of fact are kept OUT of the general pool because a bare match would
# clear the wrong claim ("23 headings" measured must not clear an invented "23%"):
#
# * measured figures (`EvidenceSet.measured`): what the engine measured about a
#   file the agent wrote. They back only a statement of length, size or count
#   ("14,200 characters", "Rows: 12"), see `_is_measurement_claim`;
# * dates (`EvidenceSet.dates`): `(year, month, day)` of valid ISO dates in the
#   evidence. They back only a written-out date ("28 November 2025") and a year.
class EvidenceSet(set):
    """The plain evidence number set, plus the two restricted kinds above. A
    `set` of normalized numbers first, so every caller that only needs the pool
    (`in`, `|`, `<=`) is unaffected; `measured` and `dates` ride along."""

    measured: frozenset
    dates: frozenset

    def __init__(self, numbers=(), *, measured=(), dates=()):
        super().__init__(numbers)
        self.measured = frozenset(measured)
        self.dates = frozenset(dates)


_MEASURE_NOUNS = (
    r"characters?|chars?|bytes?|KB|MB|words?|lines?|rows?|columns?|headings?|tables?|sections?"
    r"|formulas?|cells?|slides?"
)
_MEASURE_AFTER_RE = re.compile(rf"(?:[ \t]+|-)(?:{_MEASURE_NOUNS})\b", re.IGNORECASE)
_MEASURE_BEFORE_RE = re.compile(
    rf"(?<![\w])(?:{_MEASURE_NOUNS})[ \t]*(?::|=|\bof\b|\bis\b)?[ \t]*$", re.IGNORECASE
)


def _is_measurement_claim(text: str, tok: _Tok) -> bool:
    """An integer or decimal (no `%`, no currency) that states a length, size or
    count: the measurement noun is the next word ("14,200 characters",
    "14,200-character page") or the word right before it ("Characters: 14,200",
    "length of ... " is covered by the next-word form)."""
    if "%" in tok.raw:
        return False
    i = tok.start - 1
    if i >= 0 and text[i] in " \t":
        i -= 1
    if i >= 0 and text[i] in _CURRENCY_CHARS:
        return False
    if _MEASURE_AFTER_RE.match(text, tok.end):
        return True
    return _MEASURE_BEFORE_RE.search(text[max(0, tok.start - 24) : tok.start]) is not None


_MONTHS = {
    name: n
    for n, names in enumerate(
        (
            ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"),
            ("may",), ("june", "jun"), ("july", "jul"), ("august", "aug"),
            ("september", "sept", "sep"), ("october", "oct"), ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DAY_THEN_MONTH_RE = re.compile(
    rf"(?:st|nd|rd|th)?[ \t]+(?:of[ \t]+)?(?P<m>{_MONTH_ALT})\b", re.IGNORECASE
)
_MONTH_THEN_DAY_RE = re.compile(rf"\b(?P<m>{_MONTH_ALT})\.?[ \t]+$", re.IGNORECASE)


def _is_date_claim_supported(text: str, tok: _Tok, dates: frozenset) -> bool:
    """A plain integer (no `%`, unit, currency or decimal point) that a valid
    evidence date backs: a four-digit year equal to that date's year, or a day
    right next to that date's month name ("28 November", "November 28", "28th
    November", "Nov. 28")."""
    if not dates or not _PLAIN_INTEGER_RE.fullmatch(tok.raw) or "," in tok.raw:
        return False
    if _has_unit_or_currency(text, tok.start, tok.end):
        return False
    n = int(tok.norm)
    if len(tok.raw) == 4:
        return any(n == y for y, _m, _d in dates)
    if not 1 <= n <= 31:
        return False
    months: set[int] = set()
    after = _DAY_THEN_MONTH_RE.match(text, tok.end)
    if after:
        months.add(_MONTHS[after.group("m").lower()])
    before = _MONTH_THEN_DAY_RE.search(text[max(0, tok.start - 12) : tok.start])
    if before:
        months.add(_MONTHS[before.group("m").lower()])
    return any((m, n) == (dm, dd) for _y, dm, dd in dates for m in months)


def _supported_by_facts(text: str, tok: _Tok, evidence) -> bool:
    measured = getattr(evidence, "measured", None)
    if measured and tok.norm in measured and _is_measurement_claim(text, tok):
        return True
    return _is_date_claim_supported(text, tok, getattr(evidence, "dates", frozenset()))


def _blank(s: str) -> str:
    """Same length, same newlines, nothing else — so offsets and line numbers
    in the masked text are those of the original."""
    return re.sub(r"[^\n]", " ", s)


def _mask_html(s: str) -> tuple[str, int]:
    """Visible text of an HTML fragment, blanked in place; plus how many
    style/script blocks were dropped."""
    dropped = 0

    def drop(m: re.Match) -> str:
        nonlocal dropped
        if (m.group(1) or "").lower() in ("style", "script"):
            dropped += 1
        return _blank(m.group(0))

    s = _HTML_DROP_RE.sub(drop, s)
    return _HTML_TAG_RE.sub(lambda m: _blank(m.group(0)), s), dropped


def _fence_spans(text: str) -> list[tuple[int, int, int, str]]:
    """`(span_start, body_start, span_end, lang)` for each fenced block. An
    unclosed fence (a truncated reply) runs to the end of the text."""
    spans: list[tuple[int, int, int, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        eol = text.find("\n", pos)
        line_end = n if eol == -1 else eol
        m = _FENCE_OPEN_RE.match(text[pos:line_end])
        if not m:
            pos = line_end + 1
            continue
        marker, lang = m.group(1), m.group(2).lower()
        body_start = min(n, line_end + 1)
        scan = body_start
        end = n
        while scan < n:
            e2 = text.find("\n", scan)
            le = n if e2 == -1 else e2
            stripped = text[scan:le].strip()
            if stripped and set(stripped) == {marker[0]} and len(stripped) >= len(marker):
                end = le
                break
            scan = le + 1
        spans.append((pos, body_start, end, lang))
        pos = min(n, end + 1)
    return spans


_CODE_CHARS_RE = re.compile(r"[{}()\[\]=<>;\\/_@#&|^*+~]|\s-\s|->|:\S|\w:\w|\d\.\d+\.\d")
_CSS_UNIT_RE = re.compile(r"[\d.,]+\s*(?:px|r?em|pt|vh|vw|vmin|vmax|ch|%)", re.IGNORECASE)
# A span that is only a figure: optional currency, the number, optional unit words.
_PLAIN_FIGURE_RE = re.compile(
    r"[$€£¥]?\s*\d[\d,]*(?:\.\d+)?\s*%?\s*(?:[A-Za-z][A-Za-z0-9]{0,11}(?:\s+[A-Za-z][A-Za-z0-9]{0,11})?)?"
)
_IDENT_RE = re.compile(r"[A-Za-z]+[-_.]?\d|\d[-_.]?[A-Za-z]|[a-z][A-Z]|_")


def _looks_like_code(span: str) -> bool:
    """Is an inline `span` code (skipped by the number check) rather than a
    figure the reply wrapped in backticks? Code: an identifier mixing letters and
    digits/underscores (`CW-010`, `run_id`), an operator, a path/URL, braces,
    `=`, or a CSS length (`12px`). A span that is just a number with an optional
    unit or currency (`98765 tCO2e`, `$5`) is a claim and is checked."""
    s = span.strip()
    if _CSS_UNIT_RE.fullmatch(s) or _CODE_CHARS_RE.search(s):
        return True
    if _PLAIN_FIGURE_RE.fullmatch(s):
        return False
    return bool(_IDENT_RE.search(s))


def _mask_reply(text: str) -> tuple[str, list[tuple[int, int]], int]:
    """`(masked text, html spans, skipped code blocks)`.

    Fenced css/js/python/sh/sql blocks and inline code spans are blanked;
    html/svg/xml fences, and a reply that is itself an HTML document, keep only
    their visible text (tags, attributes, style and script are blanked). Other
    fences (json, csv, text, none) are checked as prose.
    """
    if _HTML_DOC_RE.match(text):
        masked, dropped = _mask_html(text)
        return masked, [(0, len(text))], dropped
    out: list[str] = []
    html_spans: list[tuple[int, int]] = []
    skipped = 0
    cursor = 0

    def plain(seg: str) -> str:
        return _INLINE_CODE_RE.sub(
            lambda m: _blank(m.group(0)) if _looks_like_code(m.group(2)) else m.group(0), seg
        )

    for span_start, body_start, span_end, lang in _fence_spans(text):
        out.append(plain(text[cursor:span_start]))
        if lang in _SKIP_LANGS:
            out.append(_blank(text[span_start:span_end]))
            skipped += 1
        elif lang in _HTML_LANGS:
            masked_body, dropped = _mask_html(text[body_start:span_end])
            out.append(text[span_start:body_start] + masked_body)
            html_spans.append((body_start, span_end))
            skipped += dropped
        else:
            out.append(text[span_start:span_end])
        cursor = span_end
    out.append(plain(text[cursor:]))
    return "".join(out), html_spans, skipped


def _line_info(masked: str, html_spans: list[tuple[int, int]]):
    """Per-line starts, block ids and kinds, for `where` and for keeping
    arithmetic inside one block: a whole table (any rows), a whole list, one
    paragraph, or one html line. Unrelated paragraphs never share an id."""
    starts: list[int] = []
    para: list[int] = []
    kinds: list[str] = []
    pid = 0
    pos = 0
    prev_blank = True
    prev_kind = ""  # kind of the previous line, "" after a blank one
    last_kind = ""  # kind of the last non-blank line
    for line in masked.split("\n"):
        starts.append(pos)
        stripped = line.strip()
        in_html = any(s <= pos < e or s < pos + len(line) <= e for s, e in html_spans)
        if not stripped:
            prev_blank = True
            kind = "prose"
            prev_kind = ""
        else:
            if in_html:
                kind = "html"
                pid += 1
            elif stripped.startswith("|"):
                kind = "table"
                if prev_kind != "table":
                    pid += 1
            elif _LIST_LINE_RE.match(line):
                kind = "list"
                # Items of one list (blank lines between them included) are one block.
                if last_kind != "list":
                    pid += 1
            else:
                kind = "prose"
                if prev_blank:
                    pid += 1
            prev_blank = kind in ("html", "table")
            prev_kind = kind
            last_kind = kind
        para.append(pid)
        kinds.append(kind)
        pos += len(line) + 1
    return starts, para, kinds


def _call_arguments_by_id(messages: list[Msg]) -> dict[str, str]:
    """`tool_call_id -> json.dumps(arguments)` for every tool call any
    assistant message in `messages` made, so a matching tool-result message's
    own evidence can be checked against exactly what it was asked for.
    """
    out: dict[str, str] = {}
    for msg in messages:
        if msg.role != "assistant":
            continue
        for call in msg.tool_calls:
            out[call.id] = json.dumps(call.arguments, default=str)
    return out


# A table row whose first cell says it totals other rows: the only table figure
# that cross-row arithmetic may support (R2).
_TOTALS_ROW_RE = re.compile(r"total|subtotal|sum|overall|all companies|portfolio", re.I)

# Tools whose result is another model run's output (a delegated specialist task,
# a sub-agent, a parallel batch of either). One list, shared by the number check
# (a child's flagged figures are not evidence; an earlier turn's delegation
# results are never loaded) and anything else that must tell them apart.
DELEGATION_TOOLS = frozenset({"run_harness_task", "delegate_parallel", "spawn_subagent"})

# What a delegated child's `grounding` object lists as figures it could NOT back.
_CHILD_UNSUPPORTED_KEYS = ("unsupported", "unsupported_detail", "first_unsupported", "flagged")


def _without_child_unsupported(content: str) -> str:
    """A delegation result with the figures its child's grounding check flagged left
    out (`grounding.unsupported` and its siblings, wherever a `grounding` object sits
    in the JSON). The rest of the result is untouched. Text that is not JSON, or has
    no such object, comes back as it was."""
    if '"grounding"' not in content:
        return content
    try:
        data = json.loads(content)
    except ValueError:
        return content

    def strip(node):
        if isinstance(node, dict):
            return {
                k: (
                    {gk: gv for gk, gv in v.items() if gk not in _CHILD_UNSUPPORTED_KEYS}
                    if k == "grounding" and isinstance(v, dict)
                    else strip(v)
                )
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    return json.dumps(strip(data), ensure_ascii=False)


# First line of a read of a document Tret itself wrote: never evidence.
GENERATED_MARKER = "[tret:generated — written by Tret in this workspace; not evidence]"

@dataclass(frozen=True)
class EarlierResult:
    """One tool RESULT from an earlier turn of the same conversation, as stored on
    that turn's run (`engine/earlier_evidence.py` loads them; this module never
    touches the database). Never an assistant message and never a call's
    arguments as evidence: `arguments` is kept only so the result's echoed call
    numbers can be subtracted, exactly as for this run's own results.

    `excluded` is decided by the loader, NOW. The accepted / un-accepted
    re-evaluation applies only to `read_document` and `read_connected_file` reads:
    the result is a read of a file Tret wrote that no member has accepted as a
    source (a read that was marked `GENERATED_MARKER` then but whose file has since
    been accepted is not excluded; one that was unmarked then but whose file is no
    longer accepted is). Every other result keeps what it was.
    `evidence_numbers` applies the rest (measured figures, `calculate`, echoed
    arguments) under the same rules as an in-run result."""

    name: str
    content: str
    arguments: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)
    excluded: bool = False


class EarlierResults(list):
    """A list of `EarlierResult` that remembers what `evidence_numbers` made of it,
    so the repair rounds of one run do not extract the same earlier text again.
    Only a cache: the evidence is the same with a plain list."""

    def __init__(self, items=()):
        super().__init__(items)
        self.memo: dict = {}


# What `draft_file`, `measure_file` and `convert_file` measure about a file. The
# ENGINE-side tool computes the figures and hands them to the harness on
# `RunContext.tool_meta["measured"]` (a list of numbers as text); the harness
# stores them on the tool-result message's `meta[MEASURED_META_KEY]`. Grounding
# reads ONLY that, on a successful result of one of `MEASURING_TOOLS`; the result
# text (which also carries a human-readable `Tret measured:` line) is never
# parsed, so nothing the model writes, in an argument, a file or a file name, or
# that an error message echoes, can become a measured figure.
MEASURED_LINE_PREFIX = "Tret measured: "
MEASURED_META_KEY = "measured"
# `convert_file` writes a file too (an Office copy of a draft): its size is a
# measurement, and the copy is as much Tret's own writing as the draft was.
# `fetch_url` and `capture_source` measure the extracted text of a page they
# fetched (`PAGE_READING_TOOLS`); unlike the file tools, their result text IS
# evidence (it is the page), so it still enters the pool, minus the engine's own
# `Tret measured:` line (`_without_measured_lines`).
PAGE_READING_TOOLS = frozenset({"fetch_url", "capture_source"})
MEASURING_TOOLS = frozenset({"draft_file", "measure_file", "convert_file"}) | PAGE_READING_TOOLS

# The `calculate` tool: pure arithmetic over figures the model already has. It
# hands over `RunContext.tool_meta["calculated"] = {"operands": [literal, ...],
# "result": "..."}`; grounding reads ONLY that (never the result text) and adds
# the result to the evidence when the operands justify it (`_calculated_result`).
CALCULATE_TOOL = "calculate"
CALCULATED_META_KEY = "calculated"
# The id of the document a `read_document` / `read_connected_file` read, put on the
# result message by the engine so a later turn knows which file it was (the loader of
# earlier turns' results, `engine/earlier_evidence.py`) without parsing result text.
DOCUMENT_META_KEY = "document_id"
# Neutral constants (a hundred, a thousand, a million, 1 to 12) may only scale a
# supported figure: see `calculator.NEUTRAL_CONSTANTS`.
# Tools whose success means the run wrote a file of its own.
FILE_WRITING_TOOLS = frozenset({"draft_file", "convert_file"})

_DRAFT_DOC_ID_RE = re.compile(r"document ([0-9a-fA-F]{8}-[0-9a-fA-F-]{27})")


def _calls_by_id(messages: list[Msg]) -> dict[str, tuple[str, dict]]:
    """`tool_call_id -> (tool name, arguments)` for every assistant tool call."""
    out: dict[str, tuple[str, dict]] = {}
    for msg in messages:
        if msg.role != "assistant":
            continue
        for call in msg.tool_calls:
            out[call.id] = (call.name, call.arguments if isinstance(call.arguments, dict) else {})
    return out


def _without_measured_lines(text: str) -> str:
    """`text` minus its `Tret measured:` lines: the engine's own count of a page
    is a measurement (`EvidenceSet.measured`), and must not also sit in the plain
    pool, where "14,200 tonnes" would clear against a page of 14,200 characters."""
    return "\n".join(line for line in text.split("\n") if not line.startswith(MEASURED_LINE_PREFIX))


def _calculated_result(payload: object, evidence: set[str]) -> str | None:
    """The normalized result of a `calculate` call, when it may join the evidence.

    `payload` is the structured `{"operands": [...], "result": "..."}` the tool
    handed the harness. Every operand (a literal as the model wrote it, `%` kept,
    thousands commas dropped) must be a neutral constant (`calculator.NEUTRAL_CONSTANTS`) or
    be supported by `evidence` (what the run gathered BEFORE this call, earlier
    accepted results included) under the same rules a reply figure is held to:
    exact, rounded, percent/fraction (`_supported_by_evidence`). At least one
    operand must be a non-neutral supported figure: otherwise a model could build
    any number out of 12 * 100 + ... and have it accepted. The payload also carries
    the normalised `expression`; it is parsed again (`result_depends_on_operands`)
    and refused unless it gives the same operands and result, neutral constants
    only scale, and the result moves when each non-neutral operand does. Anything
    else returns None and the result stays unsupported.

    The result then enters the pool as a plain number, so a reply claim matches it
    exactly as it would any other evidence: equal, rounded to the claim's own
    decimals (half up), or percent/fraction. The tool rounds its own result to at
    most six decimals; no further looseness is added here."""
    if not isinstance(payload, dict):
        return None
    operands, result, expression = payload.get("operands"), payload.get("result"), payload.get("expression")
    if not isinstance(operands, list) or not operands or not isinstance(result, str) or not isinstance(expression, str):
        return None
    decimals = [d for d in (_as_decimal(v) for v in evidence) if d is not None]
    anchored = False
    for raw in operands:
        if not isinstance(raw, str):
            return None
        try:
            norm = _normalize(raw)
            Decimal(norm)  # must parse
        except (InvalidOperation, ValueError):
            return None
        if is_neutral_operand(raw):
            continue
        if not _supported_by_evidence(raw, norm, evidence, decimals):
            return None
        anchored = True
    if not anchored or not result_depends_on_operands(expression, operands, result):
        return None
    try:
        out = abs(Decimal(result))
        return _normalize(str(out)) if out.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def evidence_numbers(
    *,
    system: str,
    messages: list[Msg],
    task_input: dict,
    retrieved: list[dict] | None = None,
    exclude_document_ids: set[str] | None = None,
    earlier_results: Sequence[EarlierResult] | None = None,
) -> set[str]:
    """Every number the model could honestly have gotten from this run.

    The union of: the system prompt; every tool-result message, MINUS
    whatever numbers that same message's own call arguments echo back (see
    below — errors are otherwise still included, since a tool's own "no rows"
    message can carry numbers a real row actually contains, e.g. through
    `retrieved`); every user-role message except the engine's own nudges
    (`meta[ENGINE_NUDGE_KEY]`) and the wire-only budget line
    (`meta["budget_line"]`, which should never reach `messages` — guarded
    anyway since this is evidence, not the wire); the task's own `message`;
    only the user-role entries of `task_input["_history"]`; and `retrieved`
    (the registry `engine/validation.py`'s own cited-values cross-check
    trusts — `ctx.retrieved_values`, a list of `{..., "value": ...}` dicts).

    A tool result that merely echoes the model's own call arguments back is
    not evidence for those numbers, no matter how the tool phrases it:
    `lookup_dataset`'s "No rows in 'hazard_scores' match {"score": 58}" would
    otherwise launder any number the model cared to ask for into "something
    this run retrieved", the same fabrication the check exists to catch, just
    routed through a tool call instead of stated directly. Each tool-result
    message is matched to the call it answers by `tool_call_id`
    (`_call_arguments_by_id`, above), and that call's own argument numbers are
    subtracted from the result's numbers before the union — a filter value a
    matched row genuinely *contains* is still evidence, but only via
    `retrieved`, which only ever holds values a row actually returned
    (`ctx.retrieved_values` — see `engine/tools.py`'s `lookup_dataset`), never
    a value merely asked for.

    No assistant-role message in `messages` counts as evidence, not even an
    earlier turn of this same run: after a grounding nudge, the rejected
    draft that triggered it is still sitting right there in the transcript,
    and if its own fabricated numbers counted as evidence the rewrite could
    just repeat them and pass. Previous *conversation* turns are still
    evidence — they arrive through the user-role entries of
    `task_input["_history"]`, which this function keeps reading regardless of
    what `messages` holds. The assistant-role entries there are NOT evidence,
    for the same reason as above: `task_input["_history"]` is built from this
    project's own prior *runs*, and a prior run's assistant reply can itself
    have shipped `unresolved` — still carrying a number nothing ever
    supported — precisely because the grounding budget was exhausted rather
    than the number being retracted. Counting it as evidence for the next
    turn would let a fabrication launder itself across turns instead of
    across rewrites.

    `earlier_results` (`EarlierResult`, oldest first) are the tool RESULTS of
    earlier turns of the same conversation, put through the same rules as this
    run's own (measured figures, `calculate` meta, echoed arguments subtracted;
    the loader has already marked reads of files Tret wrote and nobody accepted as
    `excluded`). Earlier assistant text and call arguments never count.

    Documents the model wrote itself are not evidence either (M4): the
    content of a `draft_file` call, and a `read_document` of a document in
    `exclude_document_ids` (the run's `source_kind="generated"` documents; the
    ids `draft_file` reported in this run are added automatically), would let an
    invented figure launder itself through draft -> read. What the engine
    MEASURED about such a file is evidence, though, for one kind of statement
    only: the figures a successful `draft_file`, `measure_file` or `convert_file`
    call hands over (`MEASURED_META_KEY`: bytes, characters, words, rows) go to
    `EvidenceSet.measured`, which backs "this page is 14,200 characters" and
    nothing else (`_is_measurement_claim`). Valid ISO dates in the evidence go to
    `EvidenceSet.dates`, which backs a written-out date or its year, not a bare
    "28%". The returned `EvidenceSet` is a `set` of the plain pool.
    """
    numbers: set[str] = set(extract_numbers(system or "", lenient=True))
    measured: set[str] = set()
    dates: set[tuple[int, int, int]] = set(extract_dates(system or ""))
    call_args = _call_arguments_by_id(messages)
    calls = _calls_by_id(messages)
    generated_ids = {str(d).lower() for d in (exclude_document_ids or ())}
    for msg in messages:
        if msg.role == "tool" and calls.get(msg.tool_call_id, ("", {}))[0] in ("draft_file", "convert_file"):
            generated_ids.update(i.lower() for i in _DRAFT_DOC_ID_RE.findall(msg.content or ""))

    def add(text: str) -> None:
        numbers.update(extract_numbers(text or "", lenient=True))
        dates.update(extract_dates(text or ""))

    # What the user and the registry hold counts from the start, so a `calculate`
    # call is checked against it however early in the run it came.
    add(task_input.get("message") or "")
    for entry in task_input.get("_history") or []:
        if isinstance(entry, dict) and entry.get("role") == "user":
            add(entry.get("content") or "")
    for entry in retrieved or []:
        add(str(entry.get("value", "")))

    def absorb_tool(name: str, args: dict, content: str, meta: dict, call_json: str | None, excluded: bool) -> None:
        nonlocal measured
        if name in MEASURING_TOOLS:
            # The engine's own measurement of a file (bytes, characters,
            # words, rows) or of a fetched page's text, read from structured
            # meta on a SUCCESS result only; never the result text, the
            # file's content or the model's arguments. Deliberately NOT
            # reduced by the call's argument numbers: a measured 4,120 that
            # also happens to appear inside the drafted text is still a true
            # measurement.
            if not meta.get("error"):
                for value in meta.get(MEASURED_META_KEY) or ():
                    measured |= extract_numbers(str(value), lenient=True)
            if name not in PAGE_READING_TOOLS:
                return
        if name == CALCULATE_TOOL:
            # Never through its text. Its result is evidence only when the
            # structured operands are themselves backed by what came before.
            if not meta.get("error"):
                result = _calculated_result(meta.get(CALCULATED_META_KEY), numbers)
                if result is not None:
                    numbers.add(result)
            return
        if excluded:
            return
        content = _without_measured_lines(content) if name in PAGE_READING_TOOLS else content
        if name in DELEGATION_TOOLS:
            content = _without_child_unsupported(content)
        result_numbers = extract_numbers(content, lenient=True)
        result_dates = extract_dates(content)
        if call_json:
            result_numbers -= extract_numbers(call_json, lenient=True)
            result_dates -= extract_dates(call_json)
        numbers.update(result_numbers)
        dates.update(result_dates)

    # Tool results of earlier turns of this conversation, oldest first (the
    # caller's order), under the same rules as this run's own. They go in before
    # this run's messages, so a `calculate` here sees the same pool it did then
    # (plus what is known now) and one in this run sees them.
    if earlier_results:
        # What the earlier results add depends only on the pool they start from
        # (a `calculate` is checked against it), so it is computed once per pool
        # and reused by the next check of the same run when `earlier_results` is an
        # `EarlierResults` (which carries the memo); behaviour is the same without.
        memo = getattr(earlier_results, "memo", None)
        key = (frozenset(numbers), frozenset(dates))
        cached = memo.get(key) if memo is not None else None
        if cached is None:
            start_numbers, start_dates, start_measured = set(numbers), set(dates), set(measured)
            for earlier in earlier_results:
                absorb_tool(
                    earlier.name,
                    earlier.arguments,
                    earlier.content,
                    earlier.meta,
                    json.dumps(earlier.arguments, default=str) if earlier.arguments else None,
                    earlier.excluded,
                )
            cached = (numbers - start_numbers, dates - start_dates, measured - start_measured)
            if memo is not None:
                memo[key] = cached
        else:
            numbers |= cached[0]
            dates |= cached[1]
            measured |= cached[2]

    for msg in messages:
        meta = msg.meta or {}
        if msg.role == "tool":
            name, args = calls.get(msg.tool_call_id, ("", {}))
            excluded = (msg.content or "").lstrip().startswith(GENERATED_MARKER) or (
                name == "read_document" and str(args.get("document_id", "")).lower() in generated_ids
            )
            absorb_tool(name, args, msg.content or "", meta, call_args.get(msg.tool_call_id), excluded)
        elif msg.role == "user":
            if meta.get(ENGINE_NUDGE_KEY) is not None or meta.get("budget_line"):
                continue
            add(msg.content or "")
        # assistant-role messages are never evidence — see docstring.

    return EvidenceSet(numbers, measured=measured, dates=dates)


def run_drafted_file(messages: list[Msg]) -> bool:
    """True when a `draft_file` or `convert_file` call in this run succeeded: the
    run wrote a file, so a count of that file's own tabs, sections or slides is
    not a claim about any source (`OUTPUT_STRUCTURE_NOUNS`)."""
    calls = _calls_by_id(messages)
    return any(
        m.role == "tool"
        and calls.get(m.tool_call_id or "", ("", {}))[0] in FILE_WRITING_TOOLS
        and not (m.meta or {}).get("error")
        for m in messages
    )


def run_has_retrieval_evidence(messages: list[Msg], retrieved: list[dict] | None) -> bool:
    """True once this run has something a reply's numbers could honestly
    trace to: either `retrieved` (`ctx.retrieved_values`) already holds a
    value, or some tool actually ran this run (a `role="tool"` message
    exists — success or error alike, since even a "no rows" answer is proof a
    lookup was attempted).

    False only for a run that never touched a tool at all: a pure-knowledge
    chat answer has nothing retrieved to contradict, so running the check
    against an empty evidence set would flag ordinary prose no one asked to
    be grounded. The caller (`engine/harness.py`) records `checked: False,
    status: "skipped"` for this case rather than either skipping the field
    entirely (indistinguishable from a run that predates this check) or
    reporting `"clean"` (which would claim a check that never happened).
    """
    if retrieved:
        return True
    return any(m.role == "tool" for m in messages)


# Half a unit in a token's last decimal place — the tolerance `unsupported_
# numbers`'s arithmetic rule (d) allows between a reply token and a sum,
# difference, or mean derived from other reply tokens, so that "which are
# themselves supported" arithmetic on already-rounded figures does not fail
# over the rounding itself (58 + 22 = 80 must still clear 79.6 stated as 80).
_ARITHMETIC_TOLERANCE_UNITS = Decimal("0.5")


def _as_decimal(value: str) -> Decimal | None:
    try:
        return Decimal(value)
    except InvalidOperation:  # pragma: no cover - callers only pass normalized/evidence forms
        return None


def _rounds_to_some_evidence(val: Decimal, places: int, evidence_decimals: list[Decimal]) -> bool:
    """Rule (b): some evidence value, rounded to `places` decimal places
    (0 for an integer reply token), equals `val` — a reply that rounds a
    retrieved figure for readability (`58` for a retrieved `58.37`) is not
    fabricating, it is summarizing.
    """
    quant = Decimal(1).scaleb(-places) if places else Decimal(1)
    for ev in evidence_decimals:
        try:
            if ev.quantize(quant, rounding=ROUND_HALF_UP) == val:
                return True
        except InvalidOperation:  # pragma: no cover - fixed, small quant exponents
            continue
    return False


def _percent_or_fraction_match(val: Decimal, is_percent: bool, evidence_decimals: list[Decimal]) -> bool:
    """Rule (c): a `%`-suffixed reply token matches evidence holding the
    equivalent fraction (`71%` clears an evidence `0.71`), and a bare reply
    token matches evidence holding the equivalent fraction the other
    direction (`71` clears an evidence `0.71`) — restricted to evidence
    strictly between 0 and 1 so an unrelated small whole number (evidence
    `71` itself) can never be mistaken for a fraction of something.
    """
    if is_percent:
        target = val / Decimal(100)
        return any(ev == target for ev in evidence_decimals)
    return any(0 < ev < 1 and ev * 100 == val for ev in evidence_decimals)


def _supported_by_evidence(raw: str, normalized: str, evidence: set[str], evidence_decimals: list[Decimal]) -> bool:
    """Rules (a)-(c): exact match, rounding, and percent/fraction — every way
    a reply token can be honestly derived from a single evidence value.
    Arithmetic (d), which draws on *other* reply tokens rather than evidence
    directly, is applied separately in `unsupported_numbers`.
    """
    if normalized in evidence:
        return True
    val = _as_decimal(normalized)
    if val is None:  # pragma: no cover - normalized is always Decimal-parseable
        return False
    if _rounds_to_some_evidence(val, _decimal_places(raw), evidence_decimals):
        return True
    return _percent_or_fraction_match(val, "%" in raw, evidence_decimals)


def _context(reply: str, start: int, end: int) -> str:
    snippet = " ".join(reply[max(0, start - 50) : end + 50].split())
    return snippet if len(snippet) <= 120 else snippet[:119] + "…"


def scan_reply(reply: str, evidence: set[str], *, drafted_file: bool = False) -> dict:
    """The full number check on one reply: `{"details": [...],
    "skipped_code_blocks": int}`; `details` is what `unsupported_details`
    returns. See `unsupported_numbers` for the rules. `drafted_file` is true
    when this run wrote a file (`draft_file` or `convert_file`), which is what lets a count of
    its own tabs, sections or slides pass (`OUTPUT_STRUCTURE_NOUNS`)."""
    masked, html_spans, skipped = _mask_reply(reply or "")
    tokens = _scan_tokens(masked)
    if drafted_file:
        tokens = [t for t in tokens if not _is_output_structure_count(masked, t)]
    if not tokens:
        return {"details": [], "skipped_code_blocks": skipped}

    starts, para, kinds = _line_info(masked, html_spans)
    evidence_decimals = [d for d in (_as_decimal(v) for v in evidence) if d is not None]

    def line_of(pos: int) -> int:
        return bisect.bisect_right(starts, pos) - 1

    masked_lines = masked.split("\n")

    def is_totals_row(li: int) -> bool:
        cells = masked_lines[li].strip().strip("|").split("|")
        return bool(_TOTALS_ROW_RE.search(cells[0])) if cells else False

    info = []  # (token, line index, block key, supported by (a)-(c))
    supported_cache: dict[tuple[str, str], bool] = {}
    pools: dict[object, dict[str, Decimal]] = {}
    for t in tokens:
        li = line_of(t.start)
        if kinds[li] == "html":
            block = ("line", li)
        elif kinds[li] == "table":
            # R2: operands of a table figure share its row, unless it is a totals row.
            block = ("row", li)
        else:
            block = ("para", para[li])
        key = (t.raw, t.norm)
        if key not in supported_cache:
            supported_cache[key] = _supported_by_evidence(t.raw, t.norm, evidence, evidence_decimals)
        ok = supported_cache[key] or _supported_by_facts(masked, t, evidence)
        info.append((t, li, block, ok))
        if ok:
            val = _as_decimal(t.norm)
            if val is not None:
                pools.setdefault(block, {})[t.norm] = val
                if block[0] == "row":
                    pools.setdefault(("para", para[li]), {})[t.norm] = val

    seen: set[str] = set()
    details: list[dict] = []
    for t, li, block, ok in info:
        if ok or t.norm in seen:
            continue
        val = _as_decimal(t.norm)
        if val is None:  # pragma: no cover - normalized is always Decimal-parseable
            continue
        # Rule (d), only over supported figures in the SAME paragraph, list,
        # table (any row) or html line as the claim (R12) - a long reply must
        # not find "support" by pairing numbers from unrelated sections.
        tolerance = _ARITHMETIC_TOLERANCE_UNITS.scaleb(-_decimal_places(t.raw))
        if block[0] == "row" and is_totals_row(li):
            block = ("para", para[li])
        pool = pools.get(block, {})
        if any(
            abs(val - (yv + zv)) <= tolerance
            or abs(val - abs(yv - zv)) <= tolerance
            or abs(val - (yv + zv) / 2) <= tolerance
            for yv, zv in itertools.combinations_with_replacement(pool.values(), 2)
        ):
            continue
        seen.add(t.norm)
        details.append(
            {
                "value": t.raw,
                "where": kinds[li],
                "line": li + 1,
                "context": _context(reply, t.start, t.end),
            }
        )
    return {"details": details, "skipped_code_blocks": skipped}


def unsupported_details(reply: str, evidence: set[str], *, drafted_file: bool = False) -> list[dict]:
    """`unsupported_numbers`, with where each figure sits: `[{value, where
    ("prose"|"table"|"list"|"html"), line (1-based), context (<=120 chars)}]`,
    same rules, same order, first occurrence of each value."""
    return scan_reply(reply, evidence, drafted_file=drafted_file)["details"]


def skipped_code_blocks(reply: str) -> int:
    """How many code blocks (css/js/python/sh/sql fences, html style/script)
    the number check skipped in `reply`."""
    return _mask_reply(reply or "")[2]


def unsupported_numbers(reply: str, evidence: set[str], *, drafted_file: bool = False) -> list[str]:
    """Numbers `reply` states that `evidence` does not support, by any of:

    (a) an exact normalized match (`58` against evidence `58`);
    (b) rounding - see `_rounds_to_some_evidence`;
    (c) percent/fraction - see `_percent_or_fraction_match`;
    (d) arithmetic - the token equals the sum, difference, or mean of two
        OTHER tokens in the same paragraph, list, table (any row) or html line
        that are themselves supported by (a)-(c), within
        `_ARITHMETIC_TOLERANCE_UNITS` of the *claimed* token's own last decimal
        place. Deliberately does not chain, and does not reach across
        unrelated paragraphs.

    What is read: prose, tables, lists, json/csv/text fences, and the visible
    text of html (tags, attributes, style and script are dropped); code
    fences (css, js, python, sh, sql) and inline code are skipped. A bare
    integer under 10 is exempt unless a unit or currency symbol sits next to
    it ("3 yr", "$5" are checked; "3 datasets" is not). When `drafted_file`, a
    plain count under 100 of the output's own tabs, sections, headings or slides
    ("12 tabs") is exempt as well (`OUTPUT_STRUCTURE_NOUNS`).

    Returned as they appeared in `reply`, deduplicated, in order of first
    appearance.
    """
    return [d["value"] for d in unsupported_details(reply, evidence, drafted_file=drafted_file)]


REREAD_TOOLS = ("read_document", "read_connected_file")


def grounding_nudge_message(
    unsupported: list[str],
    *,
    can_measure_file: bool = False,
    can_calculate: bool = False,
    can_reread: bool = False,
) -> str:
    """The message appended to the conversation when a reply cites numbers
    nothing in the run backs up — same shape as the other structural nudges
    in `engine/harness.py` (`NUDGE_EMPTY_REPLY`, `NUDGE_TERMINAL`): plain
    instruction text, with the evidence for *why* carried on `meta` instead
    of parsed back out of the wording (see `services/transcript.py`'s own
    note on textual vs. structural markers).

    Two cases are the right moment to use a tool, and come FIRST so the text
    never reads as "do not call a tool" and "call a tool" at once: a figure about
    the length, size or count of a file written in this conversation or of a page
    fetched in this run (`can_measure_file`: `measure_file` reports it exactly; a
    fetched page's length is already in the `fetch_url` result), and a total or
    other figure worked out from retrieved ones (`can_calculate`: `calculate`).
    Everything else keeps the original rule, except where the run can read a
    source again (`can_reread`: `read_document` / `read_connected_file` are
    offered, and the repair round does keep its tools and re-collects the evidence
    from the new results): the figure may come from a file read in an EARLIER turn
    of this conversation, whose result is not in this turn's data, so the model is
    told to read that source again and not to search for new ones.
    """
    first = []
    if can_measure_file:
        first.append(
            "First: if a flagged figure is the length, size or count of a file you wrote in this "
            "conversation, call `measure_file` now with the `document_id` that `draft_file` or "
            "`convert_file` returned; if it is the length of a page fetched in this run, use the "
            "figure the `fetch_url` result reports. State the measured value. Do not offer to "
            "measure it and do not ask the user to count. (If you wrote no file and fetched no "
            "page, this does not apply.)"
        )
    else:
        first.append(
            "First: if a flagged figure is the length of a page fetched in this run, state the "
            "figure the `fetch_url` result reports; do not ask the user to count."
        )
    if can_calculate:
        first.append(
            "If a flagged figure is a total or other calculation from retrieved figures, compute "
            "it with `calculate` and show the working in your reply; do not withdraw it."
        )
    if can_reread:
        rest = (
            " For every other figure, the data retrieved in this conversation is above. If a "
            "flagged figure comes from a document, connected file or page you read earlier and it "
            "is not in this turn's data, read that source again (`read_document` or "
            "`read_connected_file`; for a long file read the part that holds the figure with "
            "`offset` and `limit`) and then state the figure. Do not search for new sources to "
            "justify a figure. For a value that no source read in this conversation contains, say "
            "plainly that it is not available, and file a data request if the task needs it. Then "
            "rewrite your reply using only values retrieved or given by the user."
        )
    else:
        rest = (
            " For every other figure, the data already retrieved for this turn is in the "
            "conversation above — do not call a tool again to look for it. Rewrite your reply "
            "using only values already retrieved or given by the user. For any value that was "
            "not retrieved, say plainly that it is not available, and file a data request if the "
            "task needs it."
        )
    return (
        "Grounding check: these figures appear in none of the data retrieved in this run "
        f"and nowhere in the conversation: {', '.join(unsupported)}. "
        + " ".join(first)
        + rest
        + " The rewrite must still answer the user's question in full, not just drop the "
        "unsupported figures."
    )
