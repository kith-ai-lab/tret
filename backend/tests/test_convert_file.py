"""`convert_file`: a drafted Markdown or CSV file becomes a Word, PowerPoint or Excel
file, is saved as its own bytes, and carries a formula only from the strict allowlist. Reuses the disposable
sqlite/Graph fakes of test_learning_files and the draft helpers of
test_chat_drafts_and_edits."""
from __future__ import annotations

import io

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from tests.test_chat_drafts_and_edits import (  # noqa: F401 - autouse fixtures must be in this module
    _approver,
    _assistant,
    _ctx,
    _docs,
    _draft,
    _engine,
    _mains,
    _raw_draft,
    _read,
    _save,
    _set_messages,
    _turn,
    _wctx,
    base,
)
from tests import test_workspace_collection_harness as _harness
from tests.test_workspace_collection_harness import _workspace
from tret.api import chat_files, documents
from tret.db.models import Finding, Harness
from tret.engine import tools as tools_module
from tret.engine.tools import ToolError
from tret.services import working_files
from tret.packs.links import chat_harness_for_workspace
from tret.services.workspace import seed_chat_harness

env, conn, graph, db = base.env, base.conn, base.graph, _harness.db

MD = "# Quarterly Plan\n\nIntro paragraph for the plan.\n\n## Risks\n\n- supply\n- demand\n\n## Next steps\n\nShip it.\n"
CSV = (
    "name,zip,amount,id,note\n"
    "Acme,01234,12.5,12345678901234567890,\"=HYPERLINK(\"\"http://x\"\",\"\"hi\"\")\"\n"
    "Beta,90210,-3,7,=1+1\n"
    "Gamma,10001,0,8,@cmd\n"
)


async def _convert(env, name, text, fmt, run_id=None):
    await _draft(env, name, text)
    src = next(d for d in await _docs(env, name) if not d.meta.get("superseded_by"))
    out = await tools_module.convert_file(_ctx(env, run_id), str(src.id), fmt)
    await env.db.flush()
    return src, out


async def _converted(env, name):
    return next(d for d in await _docs(env, name) if not d.meta.get("superseded_by"))


async def test_markdown_becomes_a_word_file_with_its_heading_and_paragraph(env):
    from docx import Document as WordDocument

    src, out = await _convert(env, "plan.md", MD, "docx")
    doc = await _converted(env, "plan.docx")
    assert doc.content_type == working_files.OFFICE_FORMATS["docx"] and doc.source_kind == "generated"
    assert doc.meta["converted_from"] == str(src.id)
    data = await _read(doc)
    assert doc.byte_size == len(data) and doc.sha256
    paragraphs = [p.text for p in WordDocument(io.BytesIO(data)).paragraphs]
    assert "Quarterly Plan" in paragraphs and "Intro paragraph for the plan." in paragraphs
    assert f"document {doc.id}" in out and f"{len(data)} bytes" in out
    (line,) = [ln for ln in out.splitlines() if ln.startswith("Tret measured: ")]
    assert str(len(data)) in line


DECK = "# Quarterly Plan\n\n## Risks\n\n- supply\n- demand\n\n## Next steps\n\nShip it.\n"


def _slide_texts(data: bytes) -> list[str]:
    from pptx import Presentation

    return [
        " ".join(sh.text_frame.text for sh in s.shapes if sh.has_text_frame)
        for s in Presentation(io.BytesIO(data)).slides
    ]


async def test_markdown_becomes_a_powerpoint_with_a_slide_per_heading(env):
    await _convert(env, "deck.md", DECK, "pptx")
    texts = _slide_texts(await _read(await _converted(env, "deck.pptx")))
    # the title slide, then exactly one slide for each level 2 heading (no provenance slides)
    assert len(texts) == 3
    assert "Quarterly Plan" in texts[0] and "Risks" in texts[1] and "Next steps" in texts[2]
    assert not any("Provenance" in t for t in texts)


async def test_text_before_the_first_heading_is_an_overview_slide(env):
    _, out = await _convert(env, "plan.md", MD, "pptx")
    texts = _slide_texts(await _read(await _converted(env, "plan.pptx")))
    assert len(texts) == 4 and "Overview" in texts[1]  # title + Overview + Risks + Next steps
    assert "4 slides in total, including the title slide" in out and "an Overview slide" in out


async def test_the_reported_slide_count_is_the_real_count_with_an_overflow_section(env):
    bullets = "\n".join(f"- point number {i}" for i in range(20))
    md = f"# Big Deck\n\n## Only section\n\n{bullets}\n\n## Last\n\nDone.\n"
    ctx = _ctx(env)
    await _draft(env, "big.md", md)
    (src,) = await _docs(env, "big.md")
    out = await tools_module.convert_file(ctx, str(src.id), "pptx")
    texts = _slide_texts(await _read(await _converted(env, "big.pptx")))
    assert len(texts) > 3 and any("(cont.)" in t for t in texts)  # the long section ran over
    n = len(texts)
    assert f"The deck has {n} slides in total, including the title slide" in out
    assert "continuation slide(s) for long sections" in out
    # the same figure goes to the number check as structured meta, never parsed from text
    assert str(n) in ctx.tool_meta["measured"]
    assert working_files.pptx_structure(await _read(await _converted(env, "big.pptx")), md).slides == n


async def test_a_plain_deck_report_has_no_explanation_of_extra_slides(env):
    _, out = await _convert(env, "deck.md", DECK, "pptx")
    assert "3 slides in total, including the title slide." in out and "(of which" not in out


async def test_xlsx_result_reports_rows_columns_and_formulas(env):
    ctx = _ctx(env)
    await _draft(env, "totals.csv", "item,qty\nA,2\nB,3\nTotal,=SUM(B2:B3)\nBad,=HYPERLINK(\"http://x\")\n")
    (src,) = await _docs(env, "totals.csv")
    out = await tools_module.convert_file(ctx, str(src.id), "xlsx")
    assert "5 rows (including the header row) and 2 columns" in out
    assert "1 cells were written as live formulas and 1 cells starting with = were kept as text" in out
    assert {"5", "2", "1"} <= set(ctx.tool_meta["measured"])


async def test_csv_becomes_a_sheet_with_typed_numbers_and_only_allowed_formulas(env):
    from openpyxl import load_workbook

    await _convert(env, "data.csv", CSV, "xlsx")
    doc = await _converted(env, "data.xlsx")
    assert doc.content_type == working_files.XLSX_CONTENT_TYPE
    ws = load_workbook(io.BytesIO(await _read(doc))).active
    assert [c.value for c in ws[1]] == ["name", "zip", "amount", "id", "note"]
    assert ws[1][0].font.bold and ws.freeze_panes == "A2"
    assert ws["C2"].value == 12.5 and ws["C3"].value == -3 and ws["C4"].value == 0  # typed numbers
    assert ws["B2"].value == "01234" and ws["B2"].data_type == "s"  # leading zero kept
    assert ws["D2"].value == "12345678901234567890"  # more than 15 digits stays text
    assert ws["E2"].value.startswith("=HYPERLINK(") and ws["E2"].data_type == "s" and ws["E4"].value == "@cmd"
    assert ws["E3"].value == "=1+1" and ws["E3"].data_type == "f"  # plain arithmetic is allowed
    assert [c.coordinate for row in ws.iter_rows() for c in row if c.data_type == "f"] == ["E3"]


async def test_unsupported_sources_and_formats_are_refused(env):
    await _draft(env, "page.html", "<p>x</p>")
    await _draft(env, "plan.md", MD)
    await _draft(env, "data.csv", CSV)
    ids = {d.filename: str(d.id) for d in await _docs(env)}
    ctx = _ctx(env)
    with pytest.raises(ToolError, match="HTML"):
        await tools_module.convert_file(ctx, ids["page.html"], "docx")
    with pytest.raises(ToolError, match="Markdown file; Excel files from a CSV"):
        await tools_module.convert_file(ctx, ids["plan.md"], "xlsx")
    with pytest.raises(ToolError, match="Markdown file; Excel files from a CSV"):
        await tools_module.convert_file(ctx, ids["data.csv"], "pptx")
    with pytest.raises(ToolError, match="docx, pptx or xlsx"):
        await tools_module.convert_file(ctx, ids["plan.md"], "pdf")
    with pytest.raises(ToolError, match="not a valid document id"):
        await tools_module.convert_file(ctx, "nope", "docx")


async def test_other_documents_are_refused(env):
    upload = await base._stored_doc(env, "up.md", b"# hi")
    upload.source_kind = "upload"
    await env.db.flush()
    with pytest.raises(ToolError, match="only converts working files"):
        await tools_module.convert_file(_ctx(env), str(upload.id), "docx")
    await _draft(env, "plan.md", MD)
    (mine,) = await _docs(env, "plan.md")
    import uuid

    ctx = _ctx(env)
    ctx.project_id = uuid.uuid4()  # a different workspace's project
    with pytest.raises(ToolError, match="not found in this workspace"):
        await tools_module.convert_file(ctx, str(mine.id), "docx")


async def test_a_huge_csv_is_refused_with_a_clear_message():
    rows = "a,b\n" + "1,2\n" * (working_files.XLSX_MAX_ROWS + 1)
    with pytest.raises(working_files.ConversionError, match="at most"):
        working_files.csv_to_xlsx(rows)


async def test_converting_again_supersedes_the_earlier_file(env):
    await _convert(env, "plan.md", MD, "docx")
    first = await _converted(env, "plan.docx")
    await _draft(env, "plan.md", MD + "\nMore.\n")  # a new draft of the source
    src2 = next(d for d in await _docs(env, "plan.md") if not d.meta.get("superseded_by"))
    out = await tools_module.convert_file(_ctx(env), str(src2.id), "docx")
    await env.db.flush()
    both = await _docs(env, "plan.docx")
    assert len(both) == 2 and both[0].id == first.id
    assert both[0].meta["superseded_by"] == str(both[1].id) and not both[1].meta.get("superseded_by")
    assert f"kept as document {first.id}" in out


async def test_the_content_route_serves_the_converted_file(env):
    await _convert(env, "plan.md", MD, "docx")
    doc = await _converted(env, "plan.docx")
    r = await documents.get_document_content(doc.id, env.user, _wctx(env), env.db)
    assert r.body == await _read(doc)
    assert r.headers["content-type"].startswith(working_files.OFFICE_FORMATS["docx"])
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''plan.docx"


async def test_saving_a_converted_file_uploads_its_own_bytes(env, conn, graph):
    await _convert(env, "data.csv", CSV, "xlsx")
    doc = await _converted(env, "data.xlsx")
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(run_id=env.run.id))
    out = await _save(env, message=1, document_id=doc.id)
    assert out["status"] == "uploaded", out
    assert out["filename"] == "plan-v1.xlsx" or out["filename"].endswith(".xlsx")
    assert graph[0]["data"] == await _read(doc)
    finding = (await env.db.execute(select(Finding))).scalars().one()
    assert finding.payload["source"]["kind"] == "document"
    assert finding.payload["content_type"] == working_files.XLSX_CONTENT_TYPE


async def test_saving_still_refuses_a_binary_file_of_another_type(env, conn, graph):
    binary = await _raw_draft(env, "bin.md", b"\xff\xfe\x00")
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(run_id=env.run.id))
    with pytest.raises(HTTPException) as e:
        await _save(env, message=1, document_id=binary.id)
    assert e.value.status_code == 422 and "not a text file" in e.value.detail
    assert graph == []


async def test_a_member_edit_of_an_office_file_is_refused(env, conn, graph):
    await _convert(env, "plan.md", MD, "docx")
    doc = await _converted(env, "plan.docx")
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(run_id=env.run.id))
    with pytest.raises(HTTPException) as e:
        await _save(env, message=1, document_id=doc.id, content="typed text")
    assert e.value.status_code == 422 and graph == []


async def test_autosave_saves_an_office_file_as_its_own_bytes(env, conn, graph):
    run = await _turn(env, "Done, see the files.", drafts=[("data.csv", CSV, "create")])
    src = next(d for d in await _docs(env, "data.csv"))
    await tools_module.convert_file(_ctx(env, run.id), str(src.id), "xlsx")
    await env.db.commit()
    conv_id = env.conv.id
    await chat_files.autosave_reply(conv_id, 0)
    uploads = {c["filename"]: c["data"] for c in graph if not c["filename"].endswith(".audit.json")}
    assert sorted(uploads) == ["data-v1.csv", "data-v1.xlsx"]
    xlsx = await _converted(env, "data.xlsx")
    assert uploads["data-v1.xlsx"] == await _read(xlsx)


async def test_existing_chat_assistants_gain_convert_file(db, monkeypatch):
    ws = await _workspace(db)
    old = Harness(
        workspace_id=ws.id, name="Chat Assistant", task_profile="chat",
        model_policy={"mode": "auto"}, tool_names=["read_document", "draft_file"],
    )
    db.add(old)
    await db.flush()
    await seed_chat_harness(db, ws.id)
    await db.flush()
    assert "convert_file" in old.tool_names and old.tool_names.count("draft_file") == 1
    fresh = await _workspace(db)
    await seed_chat_harness(db, fresh.id)
    await db.flush()
    assert "convert_file" in (await chat_harness_for_workspace(db, fresh.id)).tool_names


async def test_a_source_over_one_mib_is_refused_before_it_is_read(env, monkeypatch):
    await _draft(env, "data.csv", CSV)
    (src,) = await _docs(env, "data.csv")
    src.byte_size = working_files.CONVERT_MAX_SOURCE_BYTES + 1
    await env.db.flush()

    async def boom(*a, **k):
        raise AssertionError("the source must not be read")

    monkeypatch.setattr(tools_module, "document_bytes", boom)
    with pytest.raises(ToolError, match="at most 1048576 bytes"):
        await tools_module.convert_file(_ctx(env), str(src.id), "xlsx")


def test_a_csv_over_the_cell_cap_is_refused_without_reading_the_rest(monkeypatch):
    import csv as csv_module

    row = ",".join(["1"] * 10)
    text = "\n".join([row] * 30_000)  # 300,000 cells
    consumed = []
    real = csv_module.reader

    def counting(f, *a, **k):
        for r in real(f, *a, **k):
            consumed.append(1)
            yield r

    monkeypatch.setattr(working_files.csv, "reader", counting)
    with pytest.raises(working_files.ConversionError, match=r"more than 200000 cells; a sheet takes at most"):
        working_files.csv_to_xlsx(text)
    assert len(consumed) < 20_100  # stopped at the cap, not after 30,000 rows


def test_a_csv_with_xml_illegal_characters_converts_cleanly():
    from openpyxl import load_workbook

    text = "name,note\nAcme,bad\ufffe\x01\x0bchars\n\x00=HYPERLINK(1),\ud800x\n"
    ws = load_workbook(io.BytesIO(working_files.csv_to_xlsx(text))).active
    assert ws["B2"].value == "badchars" and ws["A3"].value == "=HYPERLINK(1)" and ws["B3"].value == "x"
    assert not [c for row in ws.iter_rows() for c in row if c.data_type == "f"]


async def test_an_overlong_csv_field_is_a_clean_error_in_both_places(env):
    text = "a,b\n" + "x" * 140_000 + ",1\n"
    with pytest.raises(working_files.ConversionError, match="could not be read"):
        working_files.csv_to_xlsx(text)
    await _draft(env, "wide.csv", text)
    (doc,) = await _docs(env, "wide.csv")
    with pytest.raises(ToolError, match="could not be read"):
        await tools_module.convert_file(_ctx(env), str(doc.id), "xlsx")
    out = await tools_module.measure_file(_ctx(env), str(doc.id))
    assert "could not be parsed" in out


async def test_a_document_outside_the_runs_attached_scope_is_refused_by_both_tools(env):
    import uuid

    await _draft(env, "plan.md", MD)
    (doc,) = await _docs(env, "plan.md")
    env.run.document_ids = [str(uuid.uuid4())]  # an attached-only run that did not draft this
    await env.db.flush()
    ctx = _ctx(env)
    ctx.document_ids = []
    with pytest.raises(ToolError, match="not attached to this run"):
        await tools_module.measure_file(ctx, str(doc.id))
    with pytest.raises(ToolError, match="not attached to this run"):
        await tools_module.convert_file(ctx, str(doc.id), "docx")
    ctx.document_ids = [doc.id]  # once it is in the run's documents, both work
    assert "Tret measured:" in await tools_module.measure_file(ctx, str(doc.id))
    assert "Tret measured:" in await tools_module.convert_file(ctx, str(doc.id), "docx")


async def test_convert_file_hands_its_measured_size_to_the_harness_as_meta(env):
    ctx = _ctx(env)
    await _draft(env, "plan.md", MD)
    (src,) = await _docs(env, "plan.md")
    await tools_module.convert_file(ctx, str(src.id), "docx")
    doc = await _converted(env, "plan.docx")
    assert str(doc.byte_size) in ctx.tool_meta["measured"]


async def _turn_with_converts(env, reply, drafts, converts):
    """One chat turn whose run drafts files and converts them BEFORE the turn is
    recorded (and autosaved), as the real agent does. `converts` is `[(source name, format)]`."""
    import uuid

    from tret.api import chat
    from tret.db.models import Run

    run = Run(
        project_id=env.project.id, harness_id=uuid.uuid4(), task_type="chat",
        conversation_id=env.conv.id, created_by=env.user.id, model_used="m-1",
        status="completed", task_input={}, messages=[{"role": "assistant", "content": reply}],
    )
    env.db.add(run)
    await env.db.commit()
    for name, text in drafts:
        await _draft(env, name, text, "create", run_id=run.id)
    await env.db.commit()
    for name, fmt in converts:
        src = next(d for d in await _docs(env, name) if not d.meta.get("superseded_by"))
        await tools_module.convert_file(_ctx(env, run.id), str(src.id), fmt)
    await env.db.commit()
    await chat._execute_and_record(run.id, env.conv.id)
    import asyncio

    while chat._background_tasks:
        await asyncio.gather(*list(chat._background_tasks))
    await env.db.refresh(env.conv)
    return run


@pytest.mark.parametrize(
    "source, text, fmt",
    [("data.csv", CSV, "xlsx"), ("plan.md", MD, "docx"), ("plan.md", MD, "pptx")],
)
async def test_autosave_uploads_the_converted_office_file_in_the_same_turn(env, conn, graph, source, text, fmt):
    await _turn_with_converts(env, "Done, see the files.", [(source, text)], [(source, fmt)])
    uploads = {c["filename"]: c["data"] for c in graph if not c["filename"].endswith(".audit.json")}
    stem = source.rsplit(".", 1)[0]
    assert sorted(uploads) == sorted([f"{stem}-v1.{source.rsplit('.', 1)[1]}", f"{stem}-v1.{fmt}"])
    converted = await _converted(env, f"{stem}.{fmt}")
    assert uploads[f"{stem}-v1.{fmt}"] == await _read(converted)


# ── live formulas: a strict allowlist, everything else stays text ─────────────
ALLOWED_FORMULAS = [
    ("=SUM(B2:B9)", "=SUM(B2:B9)"),
    ("=sum(b2:b9)", "=SUM(B2:B9)"),
    ("=1+1", "=1+1"),
    ("=A1+B1*2", "=A1+B1*2"),
    ("=$B$2/$B$3", "=$B$2/$B$3"),
    ("=AVERAGE(A2:A10)", "=AVERAGE(A2:A10)"),
    ("=MIN(A1,B1,C1)", "=MIN(A1,B1,C1)"),
    ("=MAX(A2:A5, 10)", "=MAX(A2:A5,10)"),
    ("=COUNT(A:A)".replace("A:A", "A1:A9"), "=COUNT(A1:A9)"),
    ("=COUNTA(A1:A3)", "=COUNTA(A1:A3)"),
    ("=ROUND(A1/3,2)", "=ROUND(A1/3,2)"),
    ("=ROUNDUP(A1,0)", "=ROUNDUP(A1,0)"),
    ("=ROUNDDOWN(A1,1)", "=ROUNDDOWN(A1,1)"),
    ("=ABS(A1-B1)", "=ABS(A1-B1)"),
    ("=IF(A1>=B1,A1,B1)", "=IF(A1>=B1,A1,B1)"),
    ("=IF(A1<>0,1,0)", "=IF(A1<>0,1,0)"),
    ("=SUMPRODUCT(A1:A3,B1:B3)", "=SUMPRODUCT(A1:A3,B1:B3)"),
    ("=MEDIAN(A1:A9)", "=MEDIAN(A1:A9)"),
    ("=(A1+B1)^2", "=(A1+B1)^2"),
    ("=SUM(A1:A3)/COUNT(A1:A3)", "=SUM(A1:A3)/COUNT(A1:A3)"),
    ("=-A1+2", "=-A1+2"),
    ("=1.5*2", "=1.5*2"),
]


@pytest.mark.parametrize("text, expected", ALLOWED_FORMULAS)
def test_allowed_formulas_validate_and_are_rebuilt_uppercase(text, expected):
    assert working_files.validate_formula(text) == expected


HOSTILE = [
    '=HYPERLINK("http://x","hi")',
    "=HYPERLINK(A1)",
    "@cmd",
    "=cmd|' /C calc'!A0",
    '=WEBSERVICE("http://x")',
    "=Sheet2!A1",
    "='Sheet 2'!A1",
    "=[1]Sheet1!A1",
    '=SUM(A1:A2)&"x"',
    "=SUM(A1:A2)&A3",
    '=INDIRECT("A1")',
    "=INDIRECT(A1)",
    "+1+1",
    "-2+3",
    "=DDE(\"cmd\",\"x\",\"y\")",
    "=CALL(\"kernel32\",\"WinExec\")",
    "=EXEC(A1)",
    '=IMPORTXML("http://x","//a")',
    "=IMPORTDATA(A1)",
    "=SUM(A1:A2",
    "=SUM(A1:A2))",
    "=(A1",
    "=SUM()",
    "=SUM(,A1)",
    "=ROUND(A1)",
    "=ABS(A1,B1)",
    "=IF(A1)",
    "=A1:",
    "=:A1",
    "=A1:B2:C3",
    "=A1:5",
    "=SUM(A:A)",
    "=SUM(1:3)",
    "=myname+1",
    "=NAME",
    "=A1;B1",
    "=A1|B1",
    "=A1%",
    "=A1#",
    "=@A1",
    "=A1 \t+ B1",
    "=A1\r+B1",
    "=A1\n+B1",
    "=A1\u00a0+B1",
    "=\uff21\uff11+1",
    "=XFDD1+1",
    "=A12345678+1",
    "=A0+1",
    "=\"text\"",
    "='x'",
    "=SUM(A1:A2)'",
    "={1,2}",
    "=A1<>",
    "==A1",
    "=1+",
    "=*2",
    "=1 2",
    "=2A",
    "=1e5",
    "=SUM (A1:A2) x",
    "=LOG10(A1)",
    "=SUM(" * 30 + "A1" + ")" * 30,
    "=" + "1+" * 120 + "1",
    "=",
    "= ",
    "",
    "plain",
    " =SUM(A1)",
]


@pytest.mark.parametrize("text", HOSTILE)
def test_hostile_formula_text_is_never_a_formula(text):
    assert working_files.validate_formula(text) is None


def test_hostile_cells_are_stored_as_text_in_the_workbook():
    from openpyxl import load_workbook

    cells = [t for t in HOSTILE if t.startswith(("=", "+", "-", "@")) and "\n" not in t and "\r" not in t]
    assert len(cells) >= 20
    import csv

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["h"])
    for t in cells:
        writer.writerow([t])
    result = working_files.build_xlsx(buf.getvalue())
    assert result.formulas == 0
    ws = load_workbook(io.BytesIO(result.data)).active
    values = [row[0].value for row in ws.iter_rows(min_row=2)]
    assert values == [working_files._cell_text(t) for t in cells]
    assert not [c for row in ws.iter_rows() for c in row if c.data_type == "f"]


def test_allowed_formulas_become_formula_cells_and_round_trip():
    from openpyxl import load_workbook

    csv_text = "item,qty\nA,2\nB,3\nTotal,=SUM(B2:B3)\nMean,=average(b2:b3)\nBad,=HYPERLINK(1)\nNeg,-2+3\nPlus,+1+1\n"
    result = working_files.build_xlsx(csv_text)
    assert (result.rows, result.columns, result.formulas, result.kept_as_text) == (8, 2, 2, 1)
    ws = load_workbook(io.BytesIO(result.data)).active
    assert (ws["B4"].data_type, ws["B4"].value) == ("f", "=SUM(B2:B3)")
    assert (ws["B5"].data_type, ws["B5"].value) == ("f", "=AVERAGE(B2:B3)")
    assert (ws["B6"].data_type, ws["B6"].value) == ("s", "=HYPERLINK(1)")
    assert (ws["B7"].data_type, ws["B7"].value) == ("s", "-2+3")
    assert (ws["B8"].data_type, ws["B8"].value) == ("s", "+1+1")
    assert ws["A4"].value == "Total"


def test_a_header_cell_is_never_a_formula():
    from openpyxl import load_workbook

    result = working_files.build_xlsx("=SUM(A1),b\n1,2\n")
    ws = load_workbook(io.BytesIO(result.data)).active
    assert (ws["A1"].data_type, ws["A1"].value) == ("s", "=SUM(A1)") and result.formulas == 0


@pytest.mark.parametrize(
    "text",
    [
        "=ZZZ1", "=A0", "=A1048577", "=XFE1", "=SUM(A1:XFD1048576)", "=SUMPRODUCT(A1:Z99999,A1:Z99999)",
        "=ZZZ9999999", "=SUMPRODUCT(A1:XFD1048576)",
        # each range is under 1,000,000 cells, but together they are over 2,000,000
        "=SUM(A1:J99999,A1:J99999,A1:J99999)",
    ],
)
def test_references_outside_the_grid_or_too_large_stay_text(text):
    assert working_files.validate_formula(text) is None


@pytest.mark.parametrize(
    "text, expected",
    [
        ("=SUM(B2:B9)", "=SUM(B2:B9)"),
        ("=XFD1048576", "=XFD1048576"),
        ("=SUM(A1:J100000)", "=SUM(A1:J100000)"),
        ("=SUM(J100000:A1)", "=SUM(J100000:A1)"),  # corners in either order
        ("=SUM(A1:J99999,A1:J99999)", "=SUM(A1:J99999,A1:J99999)"),
    ],
)
def test_references_inside_the_grid_are_formulas(text, expected):
    assert working_files.validate_formula(text) == expected


async def test_the_authors_own_overview_notes_and_cont_headings_are_not_reported_as_added(env):
    md = "# Deck\n\n## Overview\n\nOne.\n\n## Notes\n\nTwo.\n\n## Costs (cont.)\n\nThree.\n"
    _, out = await _convert(env, "own.md", md, "pptx")
    texts = _slide_texts(await _read(await _converted(env, "own.pptx")))
    assert len(texts) == 4
    deck = working_files.pptx_structure(await _read(await _converted(env, "own.pptx")), md)
    assert (deck.slides, deck.continuation, deck.overview, deck.notes) == (4, 0, False, False)
    assert "4 slides in total, including the title slide." in out and "(of which" not in out


def test_added_overview_notes_and_continuation_are_still_reported():
    from tret.services import working_files as wf

    bullets = "\n".join(f"- point number {i}" for i in range(20))
    md = f"# Deck\n\nIntro text.\n\n## Big\n\n{bullets}\n\n---\n\nSpeaker notes.\n"
    deck = wf.pptx_structure(wf.markdown_to_pptx(md, "Deck"), md)
    assert deck.overview and deck.notes and deck.continuation >= 1
    # a rule followed only by a heading adds nothing
    md2 = "# Deck\n\n## A\n\nx\n\n---\n\n## B\n\ny\n"
    assert wf.pptx_structure(wf.markdown_to_pptx(md2, "Deck"), md2).notes is False
