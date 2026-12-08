"""`convert_file`: a drafted Markdown or CSV file becomes a Word, PowerPoint or Excel
file, is saved as its own bytes, and never carries a formula. Reuses the disposable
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


async def test_markdown_becomes_a_powerpoint_with_a_slide_per_heading(env):
    from pptx import Presentation

    await _convert(env, "plan.md", MD, "pptx")
    data = await _read(await _converted(env, "plan.pptx"))
    slides = Presentation(io.BytesIO(data)).slides
    # the title slide, then one slide for each level 1/2 heading section (no provenance slides)
    texts = [" ".join(sh.text_frame.text for sh in s.shapes if sh.has_text_frame) for s in slides]
    assert len(slides) >= 3 and any("Risks" in t for t in texts) and not any("Provenance" in t for t in texts)


async def test_csv_becomes_a_sheet_with_typed_numbers_and_no_formulas(env):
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
    assert ws["E2"].value.startswith("=HYPERLINK(") and ws["E3"].value == "=1+1" and ws["E4"].value == "@cmd"
    assert not [c for row in ws.iter_rows() for c in row if c.data_type == "f"]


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
    assert sorted(uploads) == ["data-v1.csv", "data-v1.xlsx"] or "data-v1.xlsx" in uploads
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

    text = "name,note\nAcme,bad\ufffe\x01\x0bchars\n\x00=1+1,\ud800x\n"
    ws = load_workbook(io.BytesIO(working_files.csv_to_xlsx(text))).active
    assert ws["B2"].value == "badchars" and ws["A3"].value == "=1+1" and ws["B3"].value == "x"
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
