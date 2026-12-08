"""Document upload, listing, and the dataset read endpoints.

Uploads are third-party bytes with a third-party filename, so this module treats
both as hostile: the size cap is enforced *while* the body is consumed rather
than after it is in memory, the stored name is derived from the client's only by
sanitisation, and text extraction is bounded in output and in wall time.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import current_user
from tret.api.connections import USE_ACTION, require_connections_gate
from tret.api.workspace import WorkspaceContext, current_project, current_workspace, project_in_workspace
from tret.config import get_settings
from tret.db.engine import get_db
from tret.db.models import Dataset, DatasetRow, Document, Project, User
from tret.services import working_files
from tret.services.connections import (
    GDRIVE,
    M365,
    ConnectionAuthError,
    ConnectionUnavailable,
    IMPORT_MAX_BYTES,
    DownloadTooLargeError,
    download_gdrive_file,
    download_m365_file,
    gdrive_download_content_type,
    gdrive_export_filename,
    gdrive_file_metadata,
    get_access_token,
    m365_item_metadata,
    record_connection_activity,
    restricted_read_sources,
)
from tret.services.blobs import delete_blob_unless_referenced
from tret.services.documents import MAX_DOCUMENT_BYTES, ingest_document
from tret.storage import BlobStore, document_bytes, document_key, get_store

log = logging.getLogger("tret.documents")

router = APIRouter(prefix="/api", tags=["documents"])

# The same cap the provider-import path enforces (`IMPORT_MAX_BYTES`, from
# `services/connections.py`) — see `services/documents.py::MAX_DOCUMENT_BYTES`
# for why one number covers both. Kept under this name, not that one: tests
# monkeypatch `documents.MAX_UPLOAD_BYTES` directly, and the name reads right
# for what this module does with it.
MAX_UPLOAD_BYTES = MAX_DOCUMENT_BYTES
# The body is consumed in chunks this size, so an oversized upload is refused
# after one chunk over the cap rather than after the whole thing is a single
# bytes object in the process.
UPLOAD_CHUNK_BYTES = 1024 * 1024
# A declared body larger than the cap is refused before any hashing or disk
# write. The allowance covers the multipart envelope (boundaries and part
# headers) so a file *at* the cap is not refused for its wrapper.
MULTIPART_OVERHEAD_ALLOWANCE = 64 * 1024

DEFAULT_CONTENT_TYPE = "application/octet-stream"
# Deliberately narrow: word characters in any script (so a German or Japanese
# filename survives intact) plus a short list of punctuation. Path separators,
# quotes, shell metacharacters, control characters, NUL and the bidi overrides
# are all outside it, because none of them belong in a name tret writes to a
# filesystem and renders back to a reviewer.
_UNSAFE_FILENAME_CHARS = re.compile(r"[^\w.() \[\]+&,-]")
_MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}")


def safe_filename(raw: str | None) -> str:
    """A filename that can only ever name a file *inside* the storage directory.

    The client controls this string. `../../etc/cron.d/x`, `C:\\evil`, a name with
    a NUL, an all-dots name and a 4KB name are all things a multipart client can
    send, so the basename is taken first and then everything outside a small
    allowlist is replaced. Leading dots go too: a stored name should not be
    hidden, and `.`/`..` must not survive as a name at all.
    """
    name = PurePosixPath((raw or "").replace("\\", "/")).name
    name = _UNSAFE_FILENAME_CHARS.sub("_", name.replace("\x00", ""))
    name = name.strip(". ")
    if not name:
        return "upload"
    stem, dot, extension = name.rpartition(".")
    if dot and 0 < len(extension) <= 12:
        # Keep the extension: extraction dispatches on it.
        return f"{stem[:100]}.{extension}"
    return name[:120]


def safe_content_type(raw: str | None) -> str:
    """The client's declared type, or the generic one if it is not a media type.

    Never trusted for dispatch (extraction goes by extension) — but it is stored
    and rendered, so it does not get to carry newlines, markup or 4KB of prose.
    """
    candidate = (raw or "").split(";", 1)[0].strip().lower()
    return candidate if _MEDIA_TYPE.fullmatch(candidate) else DEFAULT_CONTENT_TYPE


def _doc_out(d: Document) -> dict:
    return {
        "id": str(d.id),
        "project_id": str(d.project_id),
        "filename": d.filename,
        "content_type": d.content_type,
        "byte_size": d.byte_size,
        # The trust tier, surfaced wherever documents are listed: a reviewer
        # scanning the document list should be able to see that three of these
        # were fetched off the web by an agent, not handed over by a person.
        "source_kind": d.source_kind,
        "extraction_status": d.extraction_status,
        "meta": d.meta,
        "text_chars": len(d.extracted_text or ""),
        "created_at": d.created_at.isoformat() if d.created_at else None,
    }


def _too_large() -> HTTPException:
    return HTTPException(413, f"File too large ({MAX_UPLOAD_BYTES // (1024 * 1024)}MB max)")


async def _spool_upload(file: UploadFile, storage_dir: Path) -> tuple[Path, str, int]:
    """Stream the upload to a temp file under `storage_dir`, hashing as it goes.

    Returns (temp path, sha256 hex, byte count) and enforces the cap mid-stream:
    the process never holds more than one chunk of the body, and an oversized
    upload leaves nothing behind. Callers must move or unlink the temp file.
    """
    digest = hashlib.sha256()
    total = 0
    temp_path = storage_dir / f".incoming-{uuid.uuid4().hex}.part"
    try:
        with temp_path.open("wb") as sink:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise _too_large()
                digest.update(chunk)
                sink.write(chunk)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return temp_path, digest.hexdigest(), total


@router.post("/documents")
async def upload_document(
    request: Request,
    file: UploadFile,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    """Store an uploaded document and extract its text.

    On the size cap: a declared `Content-Length` over the cap is refused before
    any work, and the body is otherwise consumed in chunks so the cap is hit
    mid-stream. What this cannot do is refuse the *transfer*: Starlette parses
    the multipart body (spooling parts to a temp file, not to memory) before this
    function is entered, so a client can still push bytes at the server. A hard
    body limit belongs in the reverse proxy in front of tret — see
    docs/hardening.md. What is guaranteed here is that an oversized upload is
    never materialised in memory, never hashed, and never stored.
    """
    declared = request.headers.get("content-length")
    if declared and declared.isdigit():
        if int(declared) > MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_ALLOWANCE:
            raise _too_large()

    project = await current_project(db, ctx.id)
    if project is None:
        raise HTTPException(500, "No project exists")

    filename = safe_filename(file.filename)
    settings = get_settings()
    get_store(settings)  # a storage misconfiguration fails here, before anything is spooled
    # The spool always lives on local disk (it bounds memory while hashing); the
    # store then takes the file: a rename on the local backend, an upload plus a
    # move into the cache on s3.
    storage_dir = Path(settings.storage_dir).resolve()
    storage_dir.mkdir(parents=True, exist_ok=True)
    temp_path, sha, size = await _spool_upload(file, storage_dir)
    doc = await _store_spooled(
        db, project=project, temp_path=temp_path, sha=sha, size=size, filename=filename,
        content_type=file.content_type, user_id=user.id,
    )
    return _doc_out(doc)


async def _store_spooled(
    db: AsyncSession,
    *,
    project: Project,
    temp_path: Path,
    sha: str,
    size: int,
    filename: str,
    content_type: str | None,
    user_id: uuid.UUID,
) -> Document:
    """Store a spooled temp file as a document and extract its text: the part of
    an upload after the bytes are on disk, shared with `store_document_file`. The
    temp file is moved into the store, or deleted on any failure."""
    try:
        return await _store_spooled_inner(
            db, project=project, temp_path=temp_path, sha=sha, size=size, filename=filename,
            content_type=content_type, user_id=user_id,
        )
    finally:
        temp_path.unlink(missing_ok=True)  # a no-op once the store has moved it


async def _store_spooled_inner(
    db: AsyncSession,
    *,
    project: Project,
    temp_path: Path,
    sha: str,
    size: int,
    filename: str,
    content_type: str | None,
    user_id: uuid.UUID,
) -> Document:
    settings = get_settings()
    store = get_store(settings)
    if size == 0:
        temp_path.unlink(missing_ok=True)
        raise HTTPException(422, "The uploaded file is empty")

    # Belt and braces over safe_filename: if a name ever escapes it, the write
    # still refuses to land outside the storage directory.
    try:
        key = document_key(sha, filename)
    except ValueError:
        temp_path.unlink(missing_ok=True)
        raise HTTPException(400, "Invalid filename") from None
    content_type = safe_content_type(content_type)
    try:
        await store.put(key, temp_path, content_type=content_type, move=True)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    storage_path = await store.local_path(key)

    doc = await ingest_document(
        project_id=project.id,
        filename=filename,
        content_type=content_type,
        storage_path=storage_path,
        storage_key=key,
        sha256=sha,
        byte_size=size,
        data=storage_path.read_bytes(),
        uploaded_by=user_id,
    )
    db.add(doc)
    await db.commit()
    return doc


async def delete_stored_documents(db: AsyncSession, document_ids: list[uuid.UUID]) -> None:
    """Delete documents this process just stored (the Teams bot, when the turn they
    were for could not start): the rows, then each blob that nothing else references."""
    if not document_ids:
        return
    store = get_store(get_settings())
    docs = (await db.execute(select(Document).where(Document.id.in_(document_ids)))).scalars().all()
    keys = {d.storage_key for d in docs if d.storage_key}
    for doc in docs:
        await db.delete(doc)
    await db.commit()
    for key in keys:
        await delete_blob_unless_referenced(db, store, key)
    await db.commit()


async def store_document_file(
    db: AsyncSession,
    *,
    path: Path,
    filename: str | None,
    content_type: str | None,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> Document:
    """Store a file already on local disk exactly like `POST /api/documents`
    (the Teams bot's file intake): the same size cap, filename and content-type
    sanitising, hashing, storage and text extraction. `path` is consumed: it is
    moved into the store, or deleted when anything fails."""
    project = await current_project(db, workspace_id)
    if project is None:
        path.unlink(missing_ok=True)
        raise HTTPException(500, "No project exists")
    safe_name = safe_filename(filename)
    get_store(get_settings())  # fail on a storage misconfiguration before copying anything
    storage_dir = Path(get_settings().storage_dir).resolve()
    storage_dir.mkdir(parents=True, exist_ok=True)
    temp_path = storage_dir / f".incoming-{uuid.uuid4().hex}.part"
    digest = hashlib.sha256()
    total = 0
    try:
        with path.open("rb") as src, temp_path.open("wb") as sink:
            while chunk := await asyncio.to_thread(src.read, UPLOAD_CHUNK_BYTES):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise _too_large()
                digest.update(chunk)
                sink.write(chunk)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    finally:
        path.unlink(missing_ok=True)
    return await _store_spooled(
        db, project=project, temp_path=temp_path, sha=digest.hexdigest(), size=total,
        filename=safe_name, content_type=content_type, user_id=user_id,
    )


class ImportItem(BaseModel):
    id: str
    name: str
    drive_id: str | None = None


class ImportBody(BaseModel):
    provider: str
    # Bound the batch so one request can't queue an unbounded pile of imports.
    items: list[ImportItem] = Field(..., max_length=50)


def _import_too_large(name: str, num_bytes: int) -> ValueError:
    return ValueError(
        f"{name} is {num_bytes // (1024 * 1024)}MB, over the "
        f"{IMPORT_MAX_BYTES // (1024 * 1024)}MB import limit"
    )


async def _find_existing_imported_document(
    db: AsyncSession, project_id: uuid.UUID, *, sha256: str, file_id: str
) -> Document | None:
    """A `Document` this project already imported for exactly this bytes
    content AND this provider item — re-importing the same picked item a
    second time (the obvious thing to do after a first import that silently
    failed, or just a double click) must return the row that already exists
    rather than create an identical duplicate.

    Matched on both `sha256` and `meta.source.file_id`, not either alone: two
    different provider items that happen to contain identical bytes are
    still two distinct imports worth two rows (a template duplicated across
    folders, say), and an item whose content genuinely changed since the
    last import must still create a fresh row rather than silently keeping
    stale text under the old one. Filtered in Python rather than in SQL on
    `meta->'source'->>'file_id'`, same tradeoff `services/connections.py::
    _find_existing_connected_document` makes for its own dedupe check: a
    project's document count is small enough that this costs nothing, and it
    sidesteps the sqlite-vs-Postgres JSON-operator differences elsewhere in
    this codebase work around with `.op("->>")`.
    """
    rows = (
        await db.execute(
            select(Document).where(Document.project_id == project_id, Document.sha256 == sha256)
        )
    ).scalars().all()
    for doc in rows:
        source = (doc.meta or {}).get("source") or {}
        if source.get("file_id") == file_id:
            return doc
    return None


async def _import_one(
    *,
    access_token: str,
    provider: str,
    item: ImportItem,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    uploaded_by: uuid.UUID,
    store: BlobStore,
    imported_at: str,
    db: AsyncSession,
) -> tuple[Document, str | None, bool]:
    """Download one picked item and ingest it exactly like an upload.

    A metadata call precedes the download for both providers: it is where the
    declared size (the "prefer a Content-Length/size check before download"
    half of the cap), the mime type (gdrive: raw vs. `files.export`), and the
    `modified_at` provenance field all come from. `item.name` is the display
    name the picker showed the caller when the file was selected — carried in
    the request body only as a fallback (used below when a provider's own
    metadata omits `name`, and always for the `errors` entry a failure lands
    in) — but the provider's own metadata name (`meta["name"]` for both Drive
    and Graph) is authoritative for the stored filename and for the
    provenance recorded in `meta_extra`, since the request body is exactly
    the sort of caller-supplied string the rest of this module already
    treats as untrusted.

    Returns `(doc, created_key, deduplicated)`: `created_key` is the store key
    this call itself wrote, or `None` if an object already
    sat at that sha-named path (another Document row owns it) or nothing was
    written at all (the dedup branch below) — so a caller whose own
    `db.add`/`commit` fails afterward knows whether it is safe to unlink the
    bytes in the store. `deduplicated` is True when this call resolved to a
    document a previous import of this exact item already created, rather
    than ingesting a new one — see `_find_existing_imported_document`.

    Logs one `ConnectionActivity` row (`action="import"`) via the same
    `record_connection_activity` helper the connected-file read/search tools
    use (`services/connections.py`), on every path that actually reached the
    provider — the dedup hit included, since bytes were still downloaded and
    compared, only `detail="deduplicated"` tells the two apart in the audit
    trail. A metadata-stage failure (too large, a bad drive_id) never
    reaches here, so it never logs one.
    """
    if provider == GDRIVE:
        meta = await gdrive_file_metadata(access_token, file_id=item.id)
        name = meta.get("name") or item.name
        size = meta.get("size")
        if size is not None and int(size) > IMPORT_MAX_BYTES:
            raise _import_too_large(name, int(size))
        mime_type = meta.get("mimeType")
        data = await download_gdrive_file(access_token, file_id=item.id, mime_type=mime_type)
        filename = gdrive_export_filename(name, mime_type)
        content_type = safe_content_type(gdrive_download_content_type(mime_type))
        modified_at = meta.get("modifiedTime")
        drive_id = None
    else:
        drive_id = item.drive_id
        if not drive_id:
            raise ValueError(f"{item.name}: m365 items require a drive_id")
        meta = await m365_item_metadata(access_token, drive_id=drive_id, item_id=item.id)
        name = meta.get("name") or item.name
        size = meta.get("size")
        if size is not None and int(size) > IMPORT_MAX_BYTES:
            raise _import_too_large(name, int(size))
        data = await download_m365_file(access_token, drive_id=drive_id, item_id=item.id)
        filename = name
        content_type = safe_content_type((meta.get("file") or {}).get("mimeType"))
        modified_at = meta.get("lastModifiedDateTime")

    filename = safe_filename(filename)
    sha = hashlib.sha256(data).hexdigest()

    existing = await _find_existing_imported_document(db, project_id, sha256=sha, file_id=item.id)
    if existing is not None:
        await record_connection_activity(
            db,
            workspace_id=workspace_id,
            provider=provider,
            action="import",
            target=name,
            bytes_count=len(data),
            actor_user_id=uploaded_by,
            detail="deduplicated",
        )
        return existing, None, True

    key = document_key(sha, filename)  # ValueError("Invalid filename") if a name escapes
    # Matching what the upload path does with its spool file: an object this
    # import itself creates is deleted if ingestion fails, but a sha-named key
    # that already existed belongs to another Document row (the sha collision
    # *is* the reason that row's own import/upload succeeded) and must survive
    # untouched. `put(exclusive=True)` is create-if-absent in one step (a hard
    # link on disk, `If-None-Match: *` on s3), so of two racing imports exactly one
    # sees `created`. The window that remains is the one the old exclusive-create
    # already had: A creates, B sees it exists and commits a row over it, then A's
    # own ingest fails and A deletes what B's row now references. That is accepted
    # here rather than solved.
    try:
        created = await store.put(key, data, content_type=content_type, exclusive=True)
    except Exception as e:  # noqa: BLE001 - a storage failure fails this item, not the batch
        raise RuntimeError(f"{name}: could not be stored: {e}") from e
    try:
        storage_path = await store.local_path(key)
    except Exception as e:  # noqa: BLE001
        if created:
            await delete_blob_unless_referenced(db, store, key)
        raise RuntimeError(f"{name}: could not be stored: {e}") from e

    try:
        doc = await ingest_document(
            project_id=project_id,
            filename=filename,
            content_type=content_type,
            storage_path=storage_path,
            storage_key=key,
            sha256=sha,
            byte_size=len(data),
            data=data,
            uploaded_by=uploaded_by,
            meta_extra={
                "source": {
                    "provider": provider,
                    "file_id": item.id,
                    "drive_id": drive_id,
                    "name": name,
                    "modified_at": modified_at,
                    "imported_at": imported_at,
                }
            },
        )
    except BaseException:
        if created:
            await delete_blob_unless_referenced(db, store, key)
        raise
    await record_connection_activity(
        db,
        workspace_id=workspace_id,
        provider=provider,
        action="import",
        target=name,
        bytes_count=len(data),
        actor_user_id=uploaded_by,
    )
    return doc, (key if created else None), False


@router.post("/projects/{project_id}/documents/import")
async def import_documents(
    project_id: uuid.UUID,
    body: ImportBody,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    """Import files picked from a connected provider straight into a
    project's documents, without the bytes ever passing through the caller's
    browser: each item is downloaded server-side with the workspace
    connection's own access token and fed into `ingest_document` — the exact
    ingestion the upload endpoint above uses.

    One request shares one provider and one token for every item in it, so a
    connection that cannot refresh (`ConnectionAuthError`) fails the whole
    request with 409 before any item is touched. Once past that, a single
    item failing — too big, gone, an unreadable export, or a per-item DB
    failure (e.g. a NOT NULL or FK violation on the row) — is recorded in
    `errors` and must not fail the rest of the batch. `db.add`/`commit`
    happen inside the same per-item
    guard as the download/ingest for that reason: a failure there is rolled
    back before the loop moves on, so the batch's own AsyncSession is never
    left in the "commit failed, transaction still open" state SQLAlchemy
    would otherwise carry into the next item.

    `require_connections_gate` (from `api/connections.py`) runs with `USE_
    ACTION` right after the provider is validated and before anything else —
    before the project lookup, before the connection's token is touched,
    before any bytes move. Importing is exercising a stored connection, the
    same as minting a token or browsing does, so it asks the same "use" gate
    those routes do: a workspace whose plan lapses after connecting loses
    the ability to import on its very next request, with nothing in this
    route needing to know that happened beyond this one check.

    Each item that reaches the provider — a fresh import or a dedupe hit —
    gets one `ConnectionActivity` row (`_import_one`, via `services/
    connections.py::record_connection_activity`), and re-importing the same
    picked item returns the document that import already created
    (`"deduplicated": true` on that item) instead of a second identical row.
    See docs/connections.md.
    """
    if body.provider not in (GDRIVE, M365):
        raise HTTPException(404, f"unknown provider {body.provider!r}")
    await require_connections_gate(db, ctx.id, USE_ACTION)
    project = await project_in_workspace(db, project_id, ctx.id)
    if project is None:
        raise HTTPException(404, "Project not found")

    if body.provider == M365:
        # The admin's read allowlist binds import exactly as it binds runs and
        # the picker: an item in a drive outside it is refused before any
        # token is fetched or byte moves. `drive_id` is client-supplied, so
        # this cannot be left to the picker having hidden the drive.
        try:
            restrict_to = await restricted_read_sources(db, ctx.id)
        except ConnectionUnavailable as exc:
            raise HTTPException(
                409, f"the {body.provider} connection needs to be reconnected: {exc.reason}"
            ) from exc
        if restrict_to is not None:
            allowed_drives = {s.drive_id for s in restrict_to}
            if any(item.drive_id not in allowed_drives for item in body.items):
                raise HTTPException(
                    403, "One or more items are outside the workspace's allowed sources."
                )

    try:
        access_token = await get_access_token(db, ctx.id, body.provider)
    except ConnectionAuthError as exc:
        raise HTTPException(
            409, f"the {body.provider} connection needs to be reconnected: {exc}"
        ) from exc

    store = get_store(get_settings())
    imported_at = datetime.now(timezone.utc).isoformat()

    # Captured as plain values, not read off `project`/`user`/`ctx` inside the
    # loop below: `db.rollback()` (a per-item DB failure) expires every object
    # still attached to the session, and re-reading an expired ORM attribute
    # (including `ctx.id`, a property that reads `ctx.workspace.id`) from
    # inside an async endpoint outside of an awaited refresh blows up with
    # SQLAlchemy's `MissingGreenlet` rather than transparently reloading it.
    # `project_id` is the path parameter itself — the same value `project.id`
    # already equals, since `project_in_workspace` only returned a row at all
    # if its id matched it.
    uploaded_by = user.id
    workspace_id = ctx.id

    documents = []
    errors = []
    for item in body.items:
        created_key: str | None = None
        try:
            doc, created_key, deduplicated = await _import_one(
                access_token=access_token,
                provider=body.provider,
                item=item,
                project_id=project_id,
                workspace_id=workspace_id,
                uploaded_by=uploaded_by,
                store=store,
                imported_at=imported_at,
                db=db,
            )
            db.add(doc)
            await db.commit()
        except (ValueError, DownloadTooLargeError, RuntimeError, IntegrityError) as exc:
            log.warning("document import failed for %s %r: %s", body.provider, item.id, exc)
            await db.rollback()
            # Matching what `_spool_upload` does with its temp file: a
            # commit failure here (e.g. a per-item DB failure such as a
            # NOT NULL or FK violation on the row) must not leave this
            # import's bytes orphaned on disk. Only the
            # object *this* call wrote — `created_key` is None whenever the
            # sha-named path already belonged to another Document row,
            # which must never be unlinked out from under it.
            if created_key is not None:
                await delete_blob_unless_referenced(db, store, created_key)
            errors.append({"id": item.id, "name": item.name, "detail": str(exc)})
            continue
        out = _doc_out(doc)
        if deduplicated:
            # Response shape is otherwise unchanged — this key only appears
            # on an item that resolved to a document a previous import of
            # the exact same provider item already created.
            out["deduplicated"] = True
        documents.append(out)
    return {"documents": documents, "errors": errors}


@router.get("/documents")
async def list_documents(
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    project = await current_project(db, ctx.id)
    if project is None:
        return []
    docs = (
        (
            await db.execute(
                select(Document)
                .where(Document.project_id == project.id)
                .order_by(Document.created_at.desc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    return [_doc_out(d) for d in docs]


@router.get("/documents/{document_id}")
async def get_document(
    document_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    d = await db.get(Document, document_id)
    if d is None or await project_in_workspace(db, d.project_id, ctx.id) is None:
        raise HTTPException(404, "Document not found")
    return {**_doc_out(d), "extracted_text": (d.extracted_text or "")[:100_000]}


# Names that a browser would render as a page or a script if served as such; a
# drafted file is model-written text, so these always go out as plain text.
_ACTIVE_CONTENT_EXTENSIONS = {"html", "htm", "svg", "xml", "xhtml"}


@router.get("/documents/{document_id}/content")
async def get_document_content(
    document_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    """The stored bytes of a model-drafted file (`source_kind="generated"`), as a
    download. Never a raw-bytes route for uploads, and never HTML served as HTML."""
    d = await db.get(Document, document_id)
    if (
        d is None
        or d.source_kind != "generated"
        or await project_in_workspace(db, d.project_id, ctx.id) is None
    ):
        raise HTTPException(404, "Document not found")
    try:
        data = await document_bytes(d, get_settings())
    except FileNotFoundError:
        raise HTTPException(404, "Document not found") from None
    ext = d.filename.rpartition(".")[2].lower() if "." in d.filename else ""
    # An Office file the engine made (`convert_file`) keeps its own type: its
    # content type contains "xml" ("openxmlformats"), which is not active content.
    office = d.content_type in working_files.OFFICE_CONTENT_TYPES
    media_type = (
        "text/plain; charset=utf-8"
        if not office
        and (ext in _ACTIVE_CONTENT_EXTENSIONS or any(t in (d.content_type or "") for t in ("html", "xml", "svg")))
        else (d.content_type or DEFAULT_CONTENT_TYPE)
    )
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(d.filename, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )


@router.get("/datasets")
async def list_datasets(
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    project = await current_project(db, ctx.id)
    if project is None:
        return []
    datasets = (
        await db.execute(
            select(Dataset).where(Dataset.project_id == project.id).order_by(Dataset.name)
        )
    ).scalars().all()
    return [
        {
            "id": str(ds.id),
            "name": ds.name,
            "columns": ds.schema_json.get("columns", []),
            "row_count": ds.row_count,
            "pack_seeded": ds.pack_id is not None,
        }
        for ds in datasets
    ]


@router.get("/datasets/{dataset_id}/rows")
async def dataset_rows(
    dataset_id: uuid.UUID,
    limit: int = 20,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    ds = await db.get(Dataset, dataset_id)
    if ds is None or await project_in_workspace(db, ds.project_id, ctx.id) is None:
        raise HTTPException(404, "Dataset not found")
    rows = (
        await db.execute(
            select(DatasetRow)
            .where(DatasetRow.dataset_id == dataset_id)
            .order_by(DatasetRow.row_index)
            .limit(min(limit, 200))
        )
    ).scalars().all()
    return [r.data for r in rows]
