"""SQLAlchemy models. This schema encodes the trust doctrine:

- datasets/dataset_rows are the deterministic lane — numbers the model may only
  retrieve via tools, never compute.
- findings only reach status='approved' through an approvals row whose approver
  is stamped from the session.
- runs.routing persists the complete model-routing decision for audit.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy import TIMESTAMP
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


@compiles(UUID, "sqlite")
def _compile_uuid_sqlite(type_, compiler, **kw):  # DDL only; PostgreSQL output is unchanged
    # A column declared UUID gets NUMERIC affinity on SQLite, so a uuid4 whose hex is all
    # decimal digits is stored as a number and read back as a float. CHAR gets TEXT affinity.
    return "CHAR(32)"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSONB, list: JSONB, datetime: TIMESTAMP(timezone=True)}


def uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def created_at_col() -> Mapped[datetime]:
    return mapped_column(default=utcnow, nullable=False)


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = uuid_pk()
    email: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str | None] = mapped_column(Text)  # argon2; null once OIDC lands
    # Instance-wide role: gates only /api/auth/users* (instance user management).
    # A user's role *within a workspace* lives on WorkspaceMember instead — see
    # api/auth.py::UserOut, where this becomes `global_role`.
    role: Mapped[str] = mapped_column(Text, nullable=False, default="analyst")  # admin|analyst|approver
    # OIDC subject claim (`sub`), unique per issuer-less-single-IdP deployment.
    # Null for a password-only user; set on first OIDC login/link (Phase B).
    oidc_sub: Mapped[str | None] = mapped_column(Text, unique=True)
    # Bumped to invalidate every outstanding session without touching the
    # credential itself — the `POST /api/auth/users/{id}/revoke-sessions` lever,
    # and the second half of `credential_version` alongside `password_hash`. An
    # OIDC-only user has no password to rotate, so this is that account's only
    # revocation mechanism.
    session_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Whether the account may authenticate at all. Replaces "password_hash is
    # None" as the deactivation signal (see api/auth.py) — an OIDC user can be
    # disabled without ever having had a password to clear.
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Whether the account's email address is known to belong to its holder:
    # tracked from the IdP's `email_verified` claim on every OIDC login, and
    # true for an administrator-created password account (the administrator
    # vouched for the address). Gates handing out the invites addressed to the
    # email (`services/identity.py::account_email_is_verified`).
    email_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    created_at: Mapped[datetime] = created_at_col()


class ExternalIdentity(Base):
    """A sign-in identity at an external provider linked to one tret user —
    today only `provider="entra"` (the Microsoft Teams tab; see
    api/teams_auth.py). Distinct from `User.oidc_sub`, which is the single
    interactive-login subject: this lets a person who signs in with a
    password still be recognised by Teams.

    `(tenant_id, subject)` is the identity — Entra's `tid` and the account's
    object id `oid`, both immutable. `label` (the account name at link time) is
    display-only and never consulted for authentication, since a UPN or email
    can be reassigned. One identity per user per provider; one tret user per
    identity.
    """

    __tablename__ = "external_identities"
    __table_args__ = (
        UniqueConstraint("provider", "tenant_id", "subject", name="uq_external_identities_subject"),
        UniqueConstraint("user_id", "provider", name="uq_external_identities_user_provider"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str | None] = mapped_column(Text)
    # `credential_version(user)` when the identity was linked. A Teams sign-in
    # whose row no longer matches the user's current credential version
    # (password changed, sessions revoked) deletes the row and makes the person
    # connect again — see api/teams_auth.py::exchange_session.
    linked_cv: Mapped[str] = mapped_column(Text, nullable=False)
    # Which Teams notifications this person wants (api/teams_auth.py): any of
    # {"approvals", "batch_finished", "run_finished"} -> bool. Null = the
    # defaults (`teams.prefs.DEFAULT_PREFS`); a key missing from the dict also
    # takes its default.
    notify_prefs: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_at_col()


class TeamsConversation(Base):
    """The one-to-one Teams chat between the tret bot and one Microsoft account
    (`tret/teams/`). Keyed by the Entra identity (`tenant_id`, `user_object_id`),
    NOT by a tret user: a person can install the Teams app before they have
    linked a tret account, and the row has to exist for the card that arrives
    after they do. `service_url` is where Microsoft says to send this
    conversation's activities; it is re-checked against
    `TRET_TEAMS_BOT_SERVICE_HOSTS` before every send. `installed=false` after the
    person removed the app or blocked the bot.
    """

    __tablename__ = "teams_conversations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_object_id", "conversation_type",
            name="uq_teams_conversations_identity",
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    user_object_id: Mapped[str] = mapped_column(Text, nullable=False)
    # The `29:...` Teams user id (display/addressing only; never an identity).
    teams_user_id: Mapped[str | None] = mapped_column(Text)
    conversation_id: Mapped[str] = mapped_column(Text, nullable=False)
    service_url: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_type: Mapped[str] = mapped_column(Text, nullable=False, default="personal")
    installed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The conversational bot (tret/teams/chat.py): the workspace this person
    # chats in, the tret chat session their messages go to, the run being relayed
    # right now (text, no FK: it is only compared), and the Teams activity id of
    # the message that run answers.
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("workspaces.id", ondelete="SET NULL")
    )
    chat_conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL")
    )
    active_run_id: Mapped[str | None] = mapped_column(Text)
    reply_to_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class TeamsCard(Base):
    """One card tret posted into a `TeamsConversation` for one tret user, kept so
    it can be updated in place (an approval card becomes a decided card; a batch
    card is refreshed instead of repeated). `(kind, ref_id, user_id)` is unique:
    the row is created BEFORE the send, so two concurrent notifiers cannot both
    post. `kind`: approval | batch | run | overflow. `state`: open | decided | sent.
    """

    __tablename__ = "teams_cards"
    __table_args__ = (
        UniqueConstraint("kind", "ref_id", "user_id", name="uq_teams_cards_ref_user"),
        Index("ix_teams_cards_kind_ref", "kind", "ref_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    # A finding / batch / run id, as text.
    ref_id: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    teams_conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams_conversations.id", ondelete="CASCADE"), nullable=False
    )
    # The Bot Framework activity id; empty until the send returns it.
    activity_id: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, nullable=False, default="open")
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


# Workspace membership roles, ranked weakest to strongest. Kept here (not just
# in api/workspace.py) because it is schema-adjacent vocabulary the membership
# table's `role` column is constrained to, the same way Run.status values are
# documented beside the column rather than only where they are checked.
WORKSPACE_ROLES = ("analyst", "approver", "admin", "owner")


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = uuid_pk()
    name: Mapped[str] = mapped_column(Text, nullable=False)
    # 'team' (the default — any workspace with >1 potential member) or
    # 'personal' (auto-created per user in multi-tenant mode, permanently
    # single-member by founder decision — see docs/plan). Self-host's sole
    # workspace is 'team' with one member, which is exactly today's shape.
    kind: Mapped[str] = mapped_column(Text, nullable=False, default="team")
    # Set only on a 'personal' workspace: the user it belongs to. UNIQUE enforces
    # one personal workspace per user. Null on every 'team' workspace.
    personal_owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id"), unique=True
    )
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # Soft delete (`POST /api/workspaces/{id}/archive`). An archived workspace
    # is invisible to membership resolution — it is not listed, cannot be
    # switched to or invited to, and its name may be reused — but every row in
    # it is kept. Null while live.
    archived_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = created_at_col()


class WorkspaceMember(Base):
    """Who belongs to a workspace, and at what role.

    Composite PK rather than a surrogate id: membership is the (user, workspace)
    pair itself, there is at most one row per pair, and nothing else ever
    references a membership by its own identity.
    """

    __tablename__ = "workspace_members"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(Text, nullable=False, default="analyst")  # WORKSPACE_ROLES
    created_at: Mapped[datetime] = created_at_col()


class Invite(Base):
    """A pending (or resolved) invitation to join a workspace.

    Phase A ships the table so the migration and the model exist together;
    Phase C (workspaces.py) is what creates, lists, revokes and redeems rows
    here. `token` is the redemption secret — opaque, unguessable, and never the
    row's id, so listing invites never leaks the value a link carries.
    """

    __tablename__ = "invites"
    __table_args__ = (
        Index("ix_invites_workspace_id", "workspace_id"),
        Index("ix_invites_email", "email"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False, default="analyst")  # WORKSPACE_ROLES
    token: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    invited_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    # pending | accepted | revoked | expired
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = created_at_col()


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()


class Pack(Base):
    __tablename__ = "packs"
    __table_args__ = (UniqueConstraint("workspace_id", "slug", "version"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    doctrine_sha: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str | None] = mapped_column(Text)  # sha256 of all pack files (null: legacy)
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    source_path: Mapped[str] = mapped_column(Text, nullable=False)
    installed_at: Mapped[datetime] = created_at_col()


class DraftPack(Base):
    """An in-app-built pack before it is a real, installed `Pack` — the
    workspace-scoped scratch state behind the builder (Plan Phase D, in-app
    pack builder). Never read by the engine at run time: a draft only ever
    becomes a directory on disk (`tret.packs.draft.materialize_draft`) for
    the three actions that need one — validate, test-install, export — and is
    otherwise a plain JSONB row.

    `manifest_json` mirrors `PackManifest.model_dump()` (the same shape
    `pack.yaml` parses to), authored directly by the builder's editors rather
    than read off a file. `methods` must always be empty here — a draft may
    never carry executable method code; `api/pack_builder.py`'s PATCH handler
    is where that is enforced, by rejecting a non-empty `manifest_json["methods"]`.
    That check alone would not be enough, though: `files` maps a pack-relative
    path to its content — a `str` for text (markdown doctrine, JSON schemas,
    CSV datasets) or `{"b64": "..."}` for binary content, `tret.packs.draft`
    is the one place both shapes are read — and a `files["pack.yaml"]` entry
    could otherwise smuggle a whole replacement manifest, methods included,
    straight past the `manifest_json` check. `tret.packs.draft.validate_draft_relpath`
    rejects that key by name (`RESERVED_ROOT_NAMES`) for exactly this reason,
    and `materialize_draft`/`build_draft_archive` refuse to let it win even if
    one somehow reached this row some other way.

    `test_install_seq` is the per-draft counter behind `{version}+draft.{n}`
    (`api/pack_builder.py`'s test-install action) — incremented, not reset,
    on every test-install so two successive ones never collide on the
    `(workspace_id, slug, version)` unique constraint `Pack` already has.
    """

    __tablename__ = "draft_packs"
    __table_args__ = (Index("ix_draft_packs_workspace_id", "workspace_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    manifest_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    files: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    test_install_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class Harness(Base):
    __tablename__ = "harnesses"

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    # Which packs this harness can draw on lives in `harness_packs`, not here —
    # a harness may link zero (generic), one, or several packs. Deliberately no
    # ORM relationship onto that table: every reader goes through
    # `tret.packs.links` (`packs_for_harness`/`pack_map_for_harnesses`), which
    # loads in position order and batches across many harnesses — a lazy
    # relationship here is exactly the per-harness N+1 query that helper exists
    # to prevent, and async SQLAlchemy raises on an unawaited lazy load anyway.
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    system_prompt_extra: Mapped[str | None] = mapped_column(Text)
    task_profile: Mapped[str] = mapped_column(Text, nullable=False, default="freeform")
    # {"mode":"auto","allowed":[...],"max_cost_tier":"standard"} | {"mode":"pinned","model":"..."}
    # Optional "max_run_output_tokens": soft per-run output budget the engine
    # enforces between iterations (see engine/harness.py).
    model_policy: Mapped[dict] = mapped_column(JSONB, nullable=False, default=lambda: {"mode": "auto"})
    tool_names: Mapped[list] = mapped_column(ARRAY(Text), nullable=False, default=list)
    loop_config: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: {"max_iterations": 24, "max_output_tokens": 8192, "temperature": 0.2},
    )
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Set once — the moment `services.workspace.seed_chat_harness` first
    # links any pack to this harness (on creation, or on a one-time
    # backfill) — and never touched again after that. Its presence, not the
    # harness's current link count, is what tells the seed "the default has
    # already been applied here": a NULL means it never has (backfill it),
    # a set value means an operator's own link state — including a
    # deliberate unlink-all — must be left alone. Only meaningful for a
    # `task_profile == "chat"` harness; NULL forever on every other one.
    packs_linked_at: Mapped[datetime | None] = mapped_column()
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class HarnessPack(Base):
    """One (harness, pack) link, ordered. Replaces the old single nullable
    `Harness.pack_id` — a harness may now draw on several packs at once.

    `position` orders the links ascending; position 0 is the harness's
    *primary* pack (`tret.packs.links.resolve_pack_for_task`'s fallback for
    chat/freeform, and what a legacy single-`pack_id` API caller gets back).
    Composite PK rather than a surrogate id: the link itself is the (harness,
    pack) pair, and nothing references a link by its own identity. `ON DELETE
    CASCADE` on `harness_id` so archiving-then-deleting a harness never leaves
    orphaned link rows; a pack delete goes through `api/packs.py`'s own
    reference check instead (a pack still linked by an active harness 409s
    before any row is touched), so there is deliberately no cascade on
    `pack_id`.
    """

    __tablename__ = "harness_packs"
    __table_args__ = (Index("ix_harness_packs_pack_id", "pack_id"),)

    harness_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("harnesses.id", ondelete="CASCADE"), primary_key=True
    )
    pack_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("packs.id"), primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)


class HarnessPolicyHistory(Base):
    """One recorded change to a harness's `model_policy` / `loop_config`: who,
    when, and the value before and after, so an admin can see and revert it.
    `source` is "edit" (the harness PUT), "experiment" (a batch experiment's
    winner promoted) or "revert" (an earlier row's previous value restored);
    `source_id` points at the experiment or the reverted row.
    """

    __tablename__ = "harness_policy_history"
    __table_args__ = (
        Index("ix_harness_policy_history_harness_changed", "harness_id", "changed_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    harness_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("harnesses.id", ondelete="CASCADE"), nullable=False
    )
    changed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    changed_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    previous_model_policy: Mapped[dict] = mapped_column(JSONB, nullable=False)
    previous_loop_config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    new_model_policy: Mapped[dict] = mapped_column(JSONB, nullable=False)
    new_loop_config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class Conversation(Base):
    """A chat thread. Each user turn executes as a Run (task_type='chat');
    messages here are the display/history record, with run ids per turn."""

    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    harness_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("harnesses.id"), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="New conversation")
    # entries: {role, content, run_id?, ts, activity?: [{tool, summary}]}. Note
    # what is NOT here: a delegated tool call's `activity` entry carries only
    # `tool`/`summary` (api/chat.py::_assistant_message) — the child run's id
    # never lands in this JSONB. It exists only in the transient
    # `delegation_started`/`delegation_finished` SSE events and in the
    # delegating run's OWN `runs.messages` (the tool result `run_harness_task`
    # returns, engine/tools.py). Do not add a `child_run_id` field here without
    # also writing it in `_assistant_message` — a doc comment promising a shape
    # nothing writes is how the 9ba228f09f91 migration's dead backfill branch
    # happened.
    messages: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # OneDrive/SharePoint folders attached to this conversation, each
    # {drive_id, item_id, name, path, web_url} as resolved server-side by
    # services/connections.py::resolve_session_folders (never client-supplied
    # names). Non-empty means every connected-file tool in this conversation's
    # runs only sees inside these folders; `[]` leaves the workspace-wide
    # allowlist as the only limit.
    connected_folders: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    # Member-made session group (R21); null = ungrouped. Deleting the group
    # ungroups its sessions (ON DELETE SET NULL), it never deletes them.
    group_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversation_groups.id", ondelete="SET NULL"), index=True
    )
    # Archived sessions (R22) leave the main list; nothing else changes — their
    # runs, emissions and audit trail stay exactly as they were.
    archived_at: Mapped[datetime | None] = mapped_column()
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class ConversationGroup(Base):
    """A member-made group of chat sessions with an editable title (R21).
    New sessions created inside a group start with the folders of the group's
    most recently active session (R20, api/chat.py)."""

    __tablename__ = "conversation_groups"

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="New group", server_default="New group")
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    storage_path: Mapped[str] = mapped_column(Text, nullable=False)
    # The BlobStore key (tret/storage): `<sha256>-<filename>` for documents,
    # `packages/<finding_id>/<name>` for packaged outputs. `storage_path` stays the
    # local file (the local path, or the s3 cache path) for readers that need one.
    # Nullable: rows from before the column derive it (`key_for_document`).
    storage_key: Mapped[str | None] = mapped_column(Text)
    extracted_text: Mapped[str | None] = mapped_column(Text)
    extraction_status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    meta: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    # Where these bytes came from: 'upload' (a human put them here), 'web' (an
    # agent fetched them), 'connected' (read live from a workspace's connected
    # SharePoint/OneDrive), 'package' (a page subset written by the approval-time
    # packager from another document), 'batch_record' (a batch run's record file) or
    # 'shared' (a file copied out of a batch another workspace shared: third-party
    # content reviewed elsewhere, see `meta.shared_from`). A column rather than a key in `meta` because it is a
    # trust tier, and a tier that only exists inside a JSON blob is a tier nobody
    # can filter on, index, or notice. Web documents are third-party text nobody
    # vetted: readable and quotable with attribution, never a source of numbers
    # (they are not registered in `retrieved_values`, so the cited-values check in
    # engine/validation.py still refuses anything that came from one).
    source_kind: Mapped[str] = mapped_column(Text, nullable=False, default="upload")
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = created_at_col()


class DisclosureReport(Base):
    """The Stage 1 normalised form of one captured report (`tret/services/normalise.py`):
    one Markdown file with real tables, kept in the blob store under `markdown_key`
    (never in Postgres), plus its quality `metrics` and a quarantine status.

    `status`: pending | normalised | quarantined | failed. A quarantined report still
    has whatever Markdown was produced; `quarantine_reason` says why it should not be
    trusted (`empty`, `no_text_layer`, `garbled`). `source_kind`: pdf | esef_paged |
    esef_reflow | html | other. One row per (document, normaliser_version), so a rerun
    at the same version is a no-op and a new version sits beside the old one.
    `is_primary` marks the target's main report (most text) when a run fetched several.
    """

    __tablename__ = "disclosure_reports"
    __table_args__ = (
        UniqueConstraint("document_id", "normaliser_version"),
        Index("ix_disclosure_reports_batch_target_id", "batch_target_id"),
        Index("ix_disclosure_reports_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    batch_target_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("collection_targets.id", ondelete="SET NULL")
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    source_kind: Mapped[str] = mapped_column(Text, nullable=False, default="pdf")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    quarantine_reason: Mapped[str | None] = mapped_column(Text)
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    markdown_key: Mapped[str | None] = mapped_column(Text)
    markdown_sha256: Mapped[str | None] = mapped_column(Text)
    markdown_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    normaliser_version: Mapped[str] = mapped_column(Text, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class CompanyClassification(Base):
    """One source's industry classification of one company in a workspace
    (`tret/taxonomy`, `tret/services/peer_taxonomy.py`), on the NACE Rev. 2 ladder
    (group -> division -> cluster -> section).

    A company is identified by `(company_key_type, company_key)`: `lei`, `cik`, `ticker` or
    `target` (a register target slug) with the key normalised by the writer. `source`:
    `sec_sic` (the SEC's SIC code through the curated concordance), `extractor` (proposed by
    a run, a later PR) or `manual` (a workspace admin's override). One row per source; the
    effective classification is manual > sec_sic > extractor (`taxonomy.resolve`).
    `gics_disagrees` flags a cluster the register's GICS sector name does not fit: never
    auto-resolved. `nace_group` is null for a division-level classification.
    """

    __tablename__ = "company_classifications"
    __table_args__ = (
        UniqueConstraint("workspace_id", "company_key_type", "company_key", "source"),
        Index("ix_company_classifications_ws_division", "workspace_id", "nace_division"),
        Index("ix_company_classifications_ws_cluster", "workspace_id", "cluster"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    company_key_type: Mapped[str] = mapped_column(Text, nullable=False)  # lei|cik|ticker|target
    company_key: Mapped[str] = mapped_column(Text, nullable=False)
    company_name: Mapped[str | None] = mapped_column(Text)
    nace_group: Mapped[str | None] = mapped_column(Text)
    nace_division: Mapped[str] = mapped_column(Text, nullable=False)
    cluster: Mapped[str] = mapped_column(Text, nullable=False)
    nace_section: Mapped[str] = mapped_column(Text, nullable=False)
    taxonomy_version: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)  # sec_sic|extractor|manual
    source_code: Mapped[str | None] = mapped_column(Text)  # e.g. the SIC code "2834"
    source_label: Mapped[str | None] = mapped_column(Text)  # e.g. SEC sicDescription
    confidence: Mapped[float | None] = mapped_column()
    match: Mapped[str | None] = mapped_column(Text)  # exact|close|broad (SIC concordance)
    evidence: Mapped[dict | None] = mapped_column(JSONB)  # {document_id, page, url}
    gics_sector: Mapped[str | None] = mapped_column(Text)
    gics_disagrees: Mapped[bool | None] = mapped_column(Boolean)
    reviewed_by: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class ReportExtraction(Base):
    """The Stage 2 extraction of one normalised report (`tret/evaluation/extract.py`): which
    passages cover each module of a module set, plus the report's metadata (document type, year,
    frameworks cited, assurance, a NACE proposal), all with block-id evidence. One row per
    (report, extractor version, module set), so a new version or a tuned module set sits beside
    the old results. `status`: extracted | partial (some windows failed) | failed. The text of
    each module is in the blob store (`ReportModule.text_key`), never here. Workspace-scoped.
    """

    __tablename__ = "report_extractions"
    __table_args__ = (
        UniqueConstraint("disclosure_report_id", "extractor_version", "module_set"),
        Index("ix_report_extractions_ws", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    disclosure_report_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("disclosure_reports.id", ondelete="CASCADE"), nullable=False
    )
    batch_target_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("collection_targets.id", ondelete="SET NULL")
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    extractor_version: Mapped[str] = mapped_column(Text, nullable=False)
    module_set: Mapped[str] = mapped_column(Text, nullable=False)  # slug@version
    model: Mapped[str | None] = mapped_column(Text)  # the model that answered last
    # Every model that answered a window, in order of first use.
    models: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="extracted")
    # The column is called `metadata`; the attribute cannot be (SQLAlchemy reserves it).
    metadata_json: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, default=dict)
    windows: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    issues: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class ReportModule(Base):
    """One module of one extraction: whether the report covers it, where (`spans`:
    `[{start, end, start_page, end_page}]`, block ids), and the verbatim text cut from the report
    (`text_key` in the blob store, `text_sha256`, `word_count`). `truncated` = the module was cut
    to its `max_words`. `present=false` is a valid answer."""

    __tablename__ = "report_modules"
    __table_args__ = (
        UniqueConstraint("extraction_id", "module"),
        Index("ix_report_modules_report_module", "disclosure_report_id", "module"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    extraction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("report_extractions.id", ondelete="CASCADE"), nullable=False
    )
    disclosure_report_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("disclosure_reports.id", ondelete="CASCADE"), nullable=False
    )
    module: Mapped[str] = mapped_column(Text, nullable=False)
    present: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    spans: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    text_key: Mapped[str | None] = mapped_column(Text)
    text_sha256: Mapped[str | None] = mapped_column(Text)
    word_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    confidence: Mapped[float | None] = mapped_column()
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    note: Mapped[str | None] = mapped_column(Text)
    # Claim density of the module text (`tret/evaluation/density.py`); null for an absent
    # module and until computed. `claim_density` is claims per 100 words, `claim_counts` the
    # breakdown by category, `density_version` the rule set that produced them.
    claim_count: Mapped[int | None] = mapped_column(Integer)
    claim_density: Mapped[float | None] = mapped_column()
    claim_counts: Mapped[dict | None] = mapped_column(JSONB)
    density_version: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()


class RoutingFreeze(Base):
    """A model selection frozen for one measurement pass (`tret/evaluation/jury.py`): the jury of
    Engine 1 (k models from distinct families) or the one model of Engine 2's sealed call (k=1).
    Picked once by the router at the start of the pass, recorded with the reason for every pick,
    and reused for every call of the pass; between passes the router picks freely again, so this
    is selection per pass, not a pin. `selection` is the full JurySelection. Workspace-scoped;
    `pass_ref` is unique per (workspace, purpose)."""

    __tablename__ = "routing_freezes"
    __table_args__ = (
        UniqueConstraint("workspace_id", "purpose", "pass_ref"),
        Index("ix_routing_freezes_ws", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    pass_ref: Mapped[str] = mapped_column(Text, nullable=False)
    model_policy: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    k: Mapped[int] = mapped_column(Integer, nullable=False)
    selection: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(Text, default="active", nullable=False)  # active | released
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    released_at: Mapped[datetime | None] = mapped_column()


class PeerPoolSnapshot(Base):
    """The peer pools of one module as they stood when a tournament was created
    (`tret/evaluation/pools.py`): which report modules compete with which, by what rule.
    Immutable once written; a tournament's ratings belong to it. Workspace-scoped."""

    __tablename__ = "peer_pool_snapshots"
    __table_args__ = (Index("ix_peer_pool_snapshots_ws", "workspace_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    # The project the tournament's juror runs are filed under (the first member's extraction).
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    taxonomy_version: Mapped[str] = mapped_column(Text, nullable=False)
    min_n: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    rule: Mapped[str] = mapped_column(Text, nullable=False)
    # {batch_ids, module_set, module, excluded_unclassified, dropped duplicates, ...}
    corpus_filter: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()


class PeerPoolMember(Base):
    """One report module in one pool of a snapshot, and the immutable unit a tournament judges:
    the module's text location, hash, word count and claim density are copied here at snapshot
    time (the text blob is content-addressed), so a re-extraction or a deleted report module never
    changes or removes tournament history. The `report_*` ids are for traceability only (SET NULL).
    `company` is for staff display only: it is never sent to a juror. `mask_names` and
    `mask_domains` are the identity strings to mask in the text (also copied at snapshot time)."""

    __tablename__ = "peer_pool_members"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "report_module_id"),
        Index("ix_peer_pool_members_snapshot_pool", "snapshot_id", "pool_key"),
        Index("ix_peer_pool_members_report_module", "report_module_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("peer_pool_snapshots.id", ondelete="CASCADE"), nullable=False
    )
    report_extraction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("report_extractions.id", ondelete="SET NULL")
    )
    report_module_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("report_modules.id", ondelete="SET NULL")
    )
    disclosure_report_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("disclosure_reports.id", ondelete="SET NULL")
    )
    text_key: Mapped[str | None] = mapped_column(Text)
    text_sha256: Mapped[str | None] = mapped_column(Text)
    word_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    claim_density: Mapped[float | None] = mapped_column()
    company: Mapped[str] = mapped_column(Text, nullable=False, default="")
    mask_names: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    mask_domains: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    pool_key: Mapped[str] = mapped_column(Text, nullable=False)
    pool_level: Mapped[str] = mapped_column(Text, nullable=False)  # division | cluster | section
    regime: Mapped[str] = mapped_column(Text, nullable=False, default="other")
    nace_division: Mapped[str | None] = mapped_column(Text)


class EvalTournament(Base):
    """One Engine 1 tournament: pairwise juror matches over the pools of a snapshot, run in Swiss
    rounds, fitted to ratings at the end (`tret/evaluation/tournament.py`). `draft` = a free
    preview (nothing spent); starting it needs a USD budget. The jury is frozen once
    (`freeze_id`), so the instrument does not change under the measurement. A rating belongs to
    this tournament and its snapshot; a rerun is a new tournament. `status`: draft | running |
    paused | cancelled | completed | failed. `lease_owner` / `lease_until` are the runner's
    lease (heartbeat while it plays): a `running` tournament whose lease has expired has no live
    runner and can be resumed."""

    __tablename__ = "eval_tournaments"
    __table_args__ = (Index("ix_eval_tournaments_ws_created", "workspace_id", "created_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    module: Mapped[str] = mapped_column(Text, nullable=False)
    module_set: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("peer_pool_snapshots.id", ondelete="CASCADE"), nullable=False
    )
    judge_prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    # The module's title, definition, include and exclude lists as they were at create time: the
    # instrument is fixed for the pass, whatever happens to the configured module set meanwhile.
    module_def: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    freeze_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("routing_freezes.id", ondelete="SET NULL")
    )
    model_policy: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    current_round: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    spent_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="draft")
    pause_reason: Mapped[str | None] = mapped_column(Text)
    swap_rate: Mapped[float] = mapped_column(nullable=False, default=0.05)
    double_rate: Mapped[float] = mapped_column(nullable=False, default=0.10)
    seed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimates: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    summary: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # Day-1 diagnostics (`tret/evaluation/diagnostics.py`): the gates as of the last finished round,
    # the per-round history and the anchor set this pass used. `dropped_families` are juror
    # families taken off the jury for the rest of the pass (flip rate); `acknowledged_gates` maps
    # a gate key to {by, at, note}: an acknowledged gate does not pause this tournament again.
    diagnostics: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    dropped_families: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    acknowledged_gates: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[datetime | None] = mapped_column()
    created_by: Mapped[str | None] = mapped_column(Text)
    started_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    started_at: Mapped[datetime | None] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class EvalAnchorSet(Base):
    """Fixed anchor pairs for the judge-drift gate (`tret/evaluation/anchors.py`): pairs judged
    once by a frozen jury (the baseline) and re-judged at the start of every later tournament of the
    same module. A pair names its two texts by blob key + sha256 (never by pool member: snapshots
    differ between passes) and copies the masking names. `status`: baseline_pending (judging not
    finished: budget or juror trouble; `resume` continues) | ready | failed (too few usable pairs). The baseline is booked to this
    row's own spend, never to a tournament. `lease_*` is the baseline runner's lease."""

    __tablename__ = "eval_anchor_sets"
    __table_args__ = (Index("ix_eval_anchor_sets_ws_module", "workspace_id", "module", "module_set"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    module: Mapped[str] = mapped_column(Text, nullable=False)
    module_set: Mapped[str] = mapped_column(Text, nullable=False)
    source_tournament_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("eval_tournaments.id", ondelete="SET NULL")
    )
    module_def: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    judge_prompt_version: Mapped[str | None] = mapped_column(Text)
    freeze_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("routing_freezes.id", ondelete="SET NULL"))
    pairs: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="baseline_pending")
    pause_reason: Mapped[str | None] = mapped_column(Text)
    budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    spent_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[datetime | None] = mapped_column()
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class EvalAnchorRun(Base):
    """The ledger of an anchor set's baseline runs, one row per run id: written before the call (so a crash
    leaves a trace), settled once after it with the cost and the verdict. The set's `spent_usd` and the
    votes of its pairs are derived from the settled rows, so a crash or a takeover can neither double- nor
    under-book a call (`tret/evaluation/anchors.py`)."""

    __tablename__ = "eval_anchor_runs"
    __table_args__ = (
        Index("ix_eval_anchor_runs_set", "anchor_set_id"),
        # one vote per juror per pair: a second settled verdict for the same (set, pair, juror) is refused
        Index("uq_eval_anchor_runs_vote", "anchor_set_id", "pair_index", "juror_index", unique=True,
              postgresql_where=text("verdict IS NOT NULL"), sqlite_where=text("verdict IS NOT NULL")),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    anchor_set_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_anchor_sets.id", ondelete="CASCADE"), nullable=False)
    pair_index: Mapped[int] = mapped_column(Integer, nullable=False)
    juror_index: Mapped[int] = mapped_column(Integer, nullable=False)
    family: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    verdict: Mapped[str | None] = mapped_column(Text)
    strength: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    booked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = created_at_col()


class EvalMatch(Base):
    """One juror judgement of two pool members. `a` and `b` are the canonical sides;
    `shown_a_first` is the order the juror saw them in. `kind`: primary | swap (same juror, the
    other order, for the flip rate) | double (another family judges the same pair) | anchor (a pair of
    the anchor set, round 0, for the judge-drift gate; never rated or paired). Its `Run`
    carries the juror marker, so it never becomes router evidence. `status`: pending | running (claimed by
    one runner, `claimed_by`) | done | failed; a failed match does not count. `mask_count_a/b` = how many
    identity strings were masked in each text, for auditing the masking."""

    __tablename__ = "eval_matches"
    __table_args__ = (
        UniqueConstraint("tournament_id", "round", "a_member_id", "b_member_id", "kind", "juror_index"),
        UniqueConstraint("tournament_id", "anchor_set_id", "anchor_index", "juror_index"),
        Index("ix_eval_matches_tournament_status", "tournament_id", "status"),
        Index("ix_eval_matches_a_member", "a_member_id"),
        Index("ix_eval_matches_b_member", "b_member_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    tournament_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("eval_tournaments.id", ondelete="CASCADE"), nullable=False
    )
    pool_key: Mapped[str] = mapped_column(Text, nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    # NULL for an `anchor` match: its texts are the anchor pair's (anchor_set_id, anchor_index)
    a_member_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("peer_pool_members.id", ondelete="CASCADE"), nullable=True
    )
    b_member_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("peer_pool_members.id", ondelete="CASCADE"), nullable=True
    )
    anchor_set_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("eval_anchor_sets.id", ondelete="SET NULL"))
    anchor_index: Mapped[int | None] = mapped_column(Integer)
    shown_a_first: Mapped[bool] = mapped_column(Boolean, nullable=False)
    juror_index: Mapped[int] = mapped_column(Integer, nullable=False)
    juror_family: Mapped[str | None] = mapped_column(Text)
    juror_model: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    verdict: Mapped[str | None] = mapped_column(Text)  # a | b | tie
    strength: Mapped[str | None] = mapped_column(Text)
    rationale: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, nullable=False, default="primary")
    swap_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("eval_matches.id", ondelete="SET NULL"))
    double_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("eval_matches.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    claimed_by: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mask_count_a: Mapped[int | None] = mapped_column(Integer)
    mask_count_b: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = created_at_col()
    judged_at: Mapped[datetime | None] = mapped_column()


class EvalMatchRun(Base):
    """The ledger of runs whose cost has been booked to a tournament, one row per run id (the primary
    key), so a run's spend is added to `eval_tournaments.spent_usd` exactly once however many
    runners, settlements or recoveries see it."""

    __tablename__ = "eval_match_runs"
    __table_args__ = (Index("ix_eval_match_runs_tournament", "tournament_id"),)

    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tournament_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("eval_tournaments.id", ondelete="CASCADE"), nullable=False
    )
    match_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("eval_matches.id", ondelete="SET NULL"))
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    booked_at: Mapped[datetime] = created_at_col()


class ModuleRating(Base):
    """One pool member's rating in one tournament (Elo scale, pool mean 1500), with its 90%
    interval and band. Written when the tournament completes (a refit replaces it for that same
    tournament); never touched by another tournament."""

    __tablename__ = "module_ratings"
    __table_args__ = (
        UniqueConstraint("tournament_id", "member_id"),
        Index("ix_module_ratings_tournament_pool", "tournament_id", "pool_key"),
        Index("ix_module_ratings_member", "member_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    tournament_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("eval_tournaments.id", ondelete="CASCADE"), nullable=False
    )
    pool_key: Mapped[str] = mapped_column(Text, nullable=False)
    member_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("peer_pool_members.id", ondelete="CASCADE"), nullable=False
    )
    rating: Mapped[float] = mapped_column(nullable=False)
    se: Mapped[float] = mapped_column(nullable=False)
    lo90: Mapped[float] = mapped_column(nullable=False)
    hi90: Mapped[float] = mapped_column(nullable=False)
    matches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    wins: Mapped[float] = mapped_column(nullable=False, default=0)
    band_kind: Mapped[str | None] = mapped_column(Text)
    band: Mapped[int | None] = mapped_column(Integer)
    word_count: Mapped[int | None] = mapped_column(Integer)
    claim_density: Mapped[float | None] = mapped_column()


class CredibilityPass(Base):
    """One Engine 2 pass: the sealed whole-report Credibility call over a set of reports
    (`tret/evaluation/credibility.py`). Each of 1-4 `arms` (`{key, label, weight, model_policy}`) freezes
    its own model once at start (`routing_freezes`, purpose `sealed_call`), recorded in the arm with the
    router's reason; reports are assigned to arms at creation. `status`: draft | running | paused |
    completed | cancelled | failed. `acknowledged_gates` is a list of `{gate, by, at, note}`. The runner's
    lease (`lease_owner`, `lease_until`; the heartbeat extends it) and `spent_usd` work as on
    `eval_tournaments`. Engine 1 never reads this table."""

    __tablename__ = "credibility_passes"
    __table_args__ = (Index("ix_credibility_passes_ws_created", "workspace_id", "created_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="draft")
    arms: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    selection: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    estimates: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    spent_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    diagnostics: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    acknowledged_gates: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    pause_reason: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[datetime | None] = mapped_column()
    created_by: Mapped[str | None] = mapped_column(Text)
    started_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    started_at: Mapped[datetime | None] = mapped_column()
    finished_at: Mapped[datetime | None] = mapped_column()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class CredibilityReview(Base):
    """One report's sealed Credibility review in a pass. `status`: pending | running (claimed by one
    runner) | done | failed | skipped (`error` says why). Audit: `report_sha256` is the hash
    of the Markdown read, `prompt_sha256` the hash of the exact prompt (system + user), so the payload
    can be rebuilt and compared later. `input_mode`: whole | digest."""

    __tablename__ = "credibility_reviews"
    __table_args__ = (
        UniqueConstraint("pass_id", "disclosure_report_id"),
        Index("ix_credibility_reviews_pass_status", "pass_id", "status"),
        Index("ix_credibility_reviews_report", "disclosure_report_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    pass_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("credibility_passes.id", ondelete="CASCADE"), nullable=False
    )
    disclosure_report_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("disclosure_reports.id", ondelete="CASCADE"), nullable=False
    )
    arm_key: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    credibility_score: Mapped[int | None] = mapped_column(Integer)
    pushbacks: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    story_breaks: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    summary: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    freeze_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("routing_freezes.id", ondelete="SET NULL"))
    input_mode: Mapped[str | None] = mapped_column(Text)
    # the prompt budget this review was built with when it is not its arm's (a retry after a context overflow)
    input_budget: Mapped[int | None] = mapped_column(Integer)
    report_sha256: Mapped[str | None] = mapped_column(Text)
    prompt_sha256: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    claimed_by: Mapped[str | None] = mapped_column(Text)
    claimed_at: Mapped[datetime | None] = mapped_column()
    completed_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = created_at_col()


class CredibilityReviewRun(Base):
    """The ledger of runs whose cost has been booked to a Credibility pass, one row per run id (the
    primary key): a run's spend is added to `credibility_passes.spent_usd` exactly once however many
    runners, settlements or recoveries see it, and whether the call succeeded, failed or was cancelled."""

    __tablename__ = "credibility_review_runs"
    __table_args__ = (Index("ix_credibility_review_runs_pass", "pass_id"),)

    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    pass_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("credibility_passes.id", ondelete="CASCADE"), nullable=False
    )
    review_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("credibility_reviews.id", ondelete="SET NULL"))
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    booked_at: Mapped[datetime] = created_at_col()


class DivergenceSet(Base):
    """One Divergence set (`tret/evaluation/divergence.py`, PR 9): the join of ONE completed Engine 2 pass
    (whole-report Credibility Scores) with 1-4 completed Engine 1 tournaments (module ratings), frozen in
    `computed` (rows, stats, reading list, inputs) because both inputs are completed and immutable and the
    spot-check sample has to stay stable. `status`: open | reviewed. `acknowledged_gates` is a list of
    `{gate, by, at, note}`. The only code that reads both engines' result tables."""

    __tablename__ = "divergence_sets"
    __table_args__ = (Index("ix_divergence_sets_ws_created", "workspace_id", "created_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    credibility_pass_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("credibility_passes.id", ondelete="CASCADE"), nullable=False
    )
    tournament_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    modules: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    arm_key: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="open")
    computed: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    acknowledged_gates: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_col()
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_at: Mapped[datetime | None] = mapped_column()


class SpotCheck(Base):
    """One human spot check of a Divergence set: a blind `triad` (rank three module extracts) or a
    `critique` (judge a whole-report review). Shaped like an approval (`decision`/`decided_by`/`note`,
    `purpose` spot_check) but its own table: an approval needs a finding and a run, and Engine 2 reviews
    have neither. `item` holds the hidden truth and display data, `answer` the human's answer,
    `agreement` the server-computed score (null when skipped). `status`: pending | done | skipped."""

    __tablename__ = "spot_checks"
    __table_args__ = (
        UniqueConstraint("set_id", "kind", "position"),
        Index("ix_spot_checks_set", "set_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    set_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("divergence_sets.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # triad | critique
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    purpose: Mapped[str] = mapped_column(Text, nullable=False, default="spot_check")
    item: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    answer: Mapped[dict | None] = mapped_column(JSONB)
    agreement: Mapped[float | None] = mapped_column()
    note: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None] = mapped_column()


class ExtractionReview(Base):
    """A reviewer's decision on one computed review item of an extraction
    (`tret/evaluation/review.py`): `accepted` (looked at, fine as it is), `dismissed` (not worth
    fixing) or `fixed` (corrected elsewhere, for example a manual NACE classification). The items
    themselves are computed, never stored; `item_key` is the stable key of one, so a decided item
    does not come back. Workspace-scoped."""

    __tablename__ = "extraction_reviews"
    __table_args__ = (
        UniqueConstraint("extraction_id", "item_key"),
        Index("ix_extraction_reviews_ws", "workspace_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    extraction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("report_extractions.id", ondelete="CASCADE"), nullable=False
    )
    item_key: Mapped[str] = mapped_column(Text, nullable=False)
    decision: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)
    created_at: Mapped[datetime] = created_at_col()


class DocumentChunk(Base):
    """One structure-aware retrieval unit sliced out of `Document.extracted_text`
    by `tret.services.retrieval` — the chunked, ranked replacement for scanning
    the whole document with `str.find()`.

    Written lazily by `services/retrieval.py::ensure_chunks` the first time a
    document with no chunks yet is searched — an older document, or one
    ingested moments ago, look identical here. Rows are write-once: nothing is
    ever updated in place, only inserted (and cascade-deleted with their
    document), which is what lets `search_vector` below be populated at insert
    time instead of needing a real trigger-maintained generated column.

    `locator` is what makes a hit resolvable back into the source document
    without re-searching: `{"heading_path": [str, ...], "page": int|None}` for
    prose split on headings, `{"table_index": int, "row_start": int, "row_end":
    int, "page": int|None}` for a table kept whole or split into row blocks,
    `{"sheet": str, "row_start": int, "row_end": int}` for a spreadsheet row
    block. `context` is the short contextual prefix (document title + section/
    sheet/page) prepended per Anthropic's contextual-retrieval pattern, kept as
    its own column rather than baked into `body` so ranking can weight it and a
    citation can show it without repeating it inside the body text. `token_est`
    is a `len(text) // 4`-style estimate, not a real tokenizer count — good
    enough to size a chunk against the ~250-400 target, not for billing.
    """

    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "ordinal", name="uq_document_chunks_document_ordinal"),
        Index("ix_document_chunks_document_id", "document_id"),
        # A plain-column GIN index (not a functional/expression one) so it
        # reflects and autogenerate-compares identically to the JSONB GIN index
        # on `findings.subject` above — `postgresql_using` is a dialect-specific
        # kwarg that other dialects' DDL compiler simply drops, so sqlite's
        # `create_all` (the test/dev fallback) still creates a plain index here.
        Index("ix_document_chunks_search_vector", "search_vector", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # text | table | sheet_block
    locator: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    context: Mapped[str] = mapped_column(Text, nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False)
    token_est: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Postgres only, in effect: `Text` is the type on every other dialect (via
    # `with_variant`) so sqlite's `create_all` never sees a type it cannot
    # create, but it is never read or written outside the postgresql branch of
    # `services/retrieval.py` — sqlite's ranking path is a small in-Python BM25
    # over `context`/`body` instead. Populated at chunk-insert time with
    # `to_tsvector('english', context || ' ' || body)`, not a DDL `GENERATED
    # ALWAYS AS` column: chunk rows are write-once (see class docstring), so an
    # app-populated column can never go stale the way it could on a table with
    # in-place updates, and staying a plain column keeps it fully representable
    # in `Base.metadata` — a real generated column's expression lives only in
    # the database and would show up as permanent drift against the models in
    # tests/test_migrations_postgres.py's autogenerate check.
    search_vector: Mapped[str | None] = mapped_column(Text().with_variant(TSVECTOR(), "postgresql"))
    created_at: Mapped[datetime] = created_at_col()


class Dataset(Base):
    __tablename__ = "datasets"

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    document_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documents.id"))
    pack_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("packs.id"))  # pack-seeded data
    name: Mapped[str] = mapped_column(Text, nullable=False)
    schema_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = created_at_col()


class DatasetRow(Base):
    __tablename__ = "dataset_rows"

    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), primary_key=True
    )
    row_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False)


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        Index("runs_project_created", "project_id", "created_at"),
        # The spend-by-conversation rollup (api/analytics.py::_named_conversation_rows,
        # ::_null_conversation_row, ::_conversation_spend_totals) filters on
        # (project_id, created_at) exactly like the index above and groups by
        # conversation_id — this composite serves the filter and the grouping
        # directly instead of falling back to the bare index above plus a sort.
        # Not an index-only scan: the rollup also selects input_tokens,
        # output_tokens, cost_usd and reported_cost_usd, none of which are in
        # this index, so Postgres still visits the heap for those. Leading on
        # project_id, not conversation_id, because every caller of this rollup
        # already has a project/workspace to scope by and none looks up a
        # conversation's runs without one.
        Index("runs_project_conversation_created", "project_id", "conversation_id", "created_at"),
        # N10: the telemetry payload build (tret/services/telemetry.py's
        # `build_payload`) scopes almost every query to a `created_at` window
        # with no project/workspace to lead on — the two composite indexes
        # above don't serve that, so without this bare index the same scan
        # falls back to a full table seq scan on every sender-loop tick.
        Index("runs_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    harness_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("harnesses.id"), nullable=False)
    pack_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("packs.id"))
    # The chat turn (or delegation chain off one) that produced this run — see
    # Conversation.messages' docstring for how a turn's run_id and a delegated
    # tool call's child_run_id both land here. Nullable *permanently*, not a
    # migration artifact awaiting a backfill-everything follow-up: a workbench
    # run started from `POST /api/runs`, a run kicked off by a scheduled task,
    # and any other run that never began as a chat turn genuinely belongs to no
    # conversation, and NOT NULL would have nothing honest to put there. Do not
    # "tighten" this later — read a null here as "not a chat run", never as
    # missing data. `ondelete="SET NULL"`: nothing deletes a Conversation
    # today, but a run outliving the conversation that caused it is exactly
    # the same "not a chat run" state as never having one — deleting the
    # conversation must not cascade into deleting (or blocking deletion of)
    # the runs it caused.
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL")
    )
    # Lineage for a run spawned by `run_harness_task` (engine/tools.py). Both
    # FKs point back into this same table, so both `ondelete="SET NULL"`: a
    # deleted ancestor must not cascade into deleting (or blocking deletion
    # of) the runs it delegated to — the same "outliving its cause" posture
    # `conversation_id` above takes toward a deleted Conversation. Indexed:
    # both are the join key for "this run's whole delegation tree" (see
    # api/runs.py's `/{run_id}/children` and the `tree` block on run detail).
    #
    # The run whose delegation tool call created this run. Null for a run a
    # person, a schedule, or the plain `POST /api/runs` API started directly.
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL"), index=True
    )
    # The top-level ancestor of a delegated run, denormalized off the parent
    # chain so a whole tree's totals are one indexed query instead of a
    # recursive walk. Null on the root itself — a root's tree is therefore
    # `id == X OR root_run_id == X`, never `root_run_id == X` alone.
    root_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL"), index=True
    )
    # "task" (a specialist pack task) or "subagent" (an ad-hoc brief) — which
    # shape of `run_harness_task` call created this run. Null for a
    # non-delegated run.
    delegation_kind: Mapped[str | None] = mapped_column(Text)
    # Shared by every child spawned from one parallel-delegation call, so
    # those siblings can be grouped without relying on `created_at` proximity.
    # No FK: this identifies a batch, not a row — there is no single `runs`
    # row it points at. Null for a non-delegated run, or a delegation made
    # one at a time rather than in parallel.
    delegation_batch_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    doctrine_sha: Mapped[str | None] = mapped_column(Text)  # snapshot at run time
    task_type: Mapped[str] = mapped_column(Text, nullable=False)
    task_input: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    document_ids: Mapped[list] = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=False, default=list)
    # queued | running | completed | completed_without_output | failed | cancelled.
    # `completed_without_output` is a success of the guardrails, not of the task:
    # the run ended on its own but never recorded the terminal result its task
    # type requires (see engine/harness.py::_completion_status).
    status: Mapped[str] = mapped_column(Text, nullable=False, default="queued")
    routing: Mapped[dict | None] = mapped_column(JSONB)  # full RoutingDecision
    model_used: Mapped[str | None] = mapped_column(Text)
    provider_used: Mapped[str | None] = mapped_column(Text)
    messages: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # input_tokens excludes the cache buckets, matching providers.base.Usage.
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    cache_write_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    # Best-known actual cost, summed per turn: the provider-reported actual
    # where the provider gives one (OpenRouter only today, via its
    # `cost`/`cost_details.upstream_inference_cost` usage fields — see
    # providers/openai_compat.py — including a genuine 0 for :free models),
    # otherwise that turn's catalog price. A run that switches providers
    # mid-run (e.g. starts on OpenRouter, falls back to Anthropic) is not
    # under-counted just because the second provider stays silent. Nullable
    # with no default: null means this run has accrued no cost at all yet,
    # not that the actual was zero. `cost_usd` above remains the pure
    # catalog-priced figure used for routing and cost caps; this column is
    # the one billing should charge against.
    reported_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    # What this run has caused OTHER runs to spend through delegation
    # (`run_harness_task`, engine/tools.py): for each finished child,
    # `child.cost_usd + child.delegated_cost_usd`, added on as that child
    # finishes. Recursive by construction, so it is correct at any delegation
    # depth without walking the tree. Kept as its own column rather than
    # folded into `cost_usd` above because `cost_usd` must stay this run's
    # own model spend and nothing else — `api/analytics.py` sums `cost_usd`
    # straight across every row in a window, and a parent that already
    # carried its children's spend in that column would double-count it the
    # moment analytics scanned both rows. A run's actual budget consumption
    # is `cost_usd + delegated_cost_usd`, checked against `loop_config.
    # max_cost_usd` in the engine.
    delegated_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, default=0, server_default="0"
    )
    # Estimated energy drawn by this run, in watt-hours, with the full derivation
    # in energy_accounting ({"energy_wh","co2e_g","energy_class",
    # "energy_wh_per_mtok","grid_co2e_g_per_kwh","weighted_tokens",...}).
    # Nullable rather than 0: runs that predate ecological accounting have no
    # figure, and a zero would read as "this run was free", which is a lie.
    # Estimates throughout — see docs/eco-accounting.md.
    energy_wh: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    energy_accounting: Mapped[dict | None] = mapped_column(JSONB)
    # Estimated token breakdown of the context assembled at run start:
    # {"estimator","total_est_tokens","total_chars","by_kind","blocks":[...]}.
    # Makes spend legible per component (preamble, each doctrine file, task
    # instructions, output schema, tool specs). See engine/context.py.
    context_composition: Mapped[dict | None] = mapped_column(JSONB)
    # Every time this run had to shrink what it sends the model to stay inside
    # its context window: [{iteration, before_est_tokens, after_est_tokens,
    # elided_messages, elided_tools, summarized, summarizer_model, ...}].
    # `messages` above is always the COMPLETE transcript — compaction changes
    # only what the provider was sent, never what was recorded — so this column
    # is what states the gap between the two. Null for runs that never compacted.
    compactions: Mapped[list | None] = mapped_column(JSONB)
    # Every model this run used, in order: [{model, provider, from_iteration,
    # to_iteration, tokens, cost_usd, energy_wh, energy_accounting, reason}].
    # Null for the ordinary single-model run.
    #
    # `model_used` above therefore means *the model that produced the final
    # answer*, not the only model involved. It has always been read that way by
    # the runs list and the chat chip; this column is what makes the fuller
    # story available, and what keeps `energy_accounting` honest — that block is
    # a roll-up across these segments (services/emissions.combine_accountings),
    # and its per-model factors are null wherever the segments disagreed.
    model_timeline: Mapped[list | None] = mapped_column(JSONB)
    # Model calls this run made *about itself*: choosing its model (the router)
    # and summarizing what compaction elided. Both cost money and electricity and
    # were previously unmetered entirely — `complete_json` discarded the usage
    # block. Deliberately NOT folded into `cost_usd` / `energy_wh` above: these
    # calls run on a different model, often at a different provider, so their
    # energy class and grid basis are their own, and `cost_usd` is already
    # exposed through the runs API, exports and deliverable provenance — changing
    # what it means would rewrite the meaning of every historical value.
    # {"calls": [...], "total_cost_usd": ..., "accounting": {...}}
    overhead: Mapped[dict | None] = mapped_column(JSONB)
    # The prose grounding check's verdict on this run's final reply
    # (engine/grounding.py): {"checked", "status" ("clean"|"repaired"|
    # "unresolved"|"skipped"), "attempts", "unsupported", "first_unsupported"}.
    # "skipped" (checked: False) means the check applies to this task type but
    # never ran: no tool call was made and nothing was retrieved, so there was
    # no evidence to check the reply against (`run_has_retrieval_evidence`) —
    # distinct from "clean", which means it ran and found nothing wrong. Null
    # for any run the check does not apply to at all — anything but a
    # chat/freeform run with no terminal tool (a terminal tool's numbers are
    # already held to engine/validation.py's cited-values cross-check).
    grounding: Mapped[dict | None] = mapped_column(JSONB)
    # Why the loop ended, when that is worth telling apart from `status`:
    # "max_tokens" (the final reply hit the output-token limit and is cut off),
    # "out_of_steps" (iteration cap reached; partial results kept),
    # "degenerate_output" (padding / repeated-token run detected and stopped).
    # Null for an ordinary finish.
    stop_reason: Mapped[str | None] = mapped_column(Text)
    # Guardrail settings in force for this run and the measured overhead of the
    # checks (services/guardrails.py::snapshot + engine/harness.py):
    # {"settings": {...}, "overhead": {"repair_turns", "repair_input_tokens",
    # "repair_output_tokens"}, "html_check": {...}}. Null on runs from before.
    guardrails: Mapped[dict | None] = mapped_column(JSONB)
    iterations: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[datetime | None] = mapped_column()
    finished_at: Mapped[datetime | None] = mapped_column()
    created_at: Mapped[datetime] = created_at_col()


class Finding(Base):
    __tablename__ = "findings"
    __table_args__ = (Index("findings_subject", "subject", postgresql_using="gin"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    pack_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("packs.id"))
    schema_slug: Mapped[str] = mapped_column(Text, nullable=False)
    schema_version: Mapped[str] = mapped_column(Text, nullable=False, default="1")
    subject: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    provenance: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="draft")
    created_at: Mapped[datetime] = created_at_col()


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[uuid.UUID] = uuid_pk()
    finding_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("findings.id"), nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)  # approve|reject
    # Stamped server-side from the session. There is deliberately no API field for this.
    approver_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    # review|packaging. Only a 'review' decision is quality evidence about the
    # run's model; a 'packaging' approval exists so an approved page map can be
    # packaged (see `APPROVAL_PURPOSES` in tret/api/findings.py).
    purpose: Mapped[str] = mapped_column(
        Text, nullable=False, default="review", server_default="review"
    )
    # Where the decision was made: null = in the tret app (or by an API client),
    # "teams" = from an approval card in Microsoft Teams (tret/api/teams_bot.py).
    channel: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()


class PackLesson(Base):
    """A pack's durable "lessons" memory, scoped per workspace: what an agent
    learned running this pack here, curated by a human before it ever
    reaches a prompt again — the same blessing gate `findings`/`approvals`
    use, applied to the pack's own working notes instead of an output.

    Written two ways: `propose_pack_lesson` (engine/tools.py) inserts a
    `proposed` row tied to the run that suggested it; a workspace approver
    (or higher) then reviews it via `api/lessons.py`, which is the only path
    to `approved` or `rejected` — a model can never bless its own proposal.
    `retired` is a separate, admin-only step for a lesson that was once
    approved but no longer holds; it never reverts to `proposed`.

    Keyed on `(workspace_id, pack_slug)`, not `(workspace_id, pack_id)`: a new
    pack version is a new `Pack` row (`packs.slug`/`version` is the unique
    key), and a harness's link is repointed to it on every install — a lesson
    tied to the old row's id would silently vanish from every run's prompt on
    the next version bump, which defeats the entire point of a *durable*
    memory. `pack_slug` is what a lesson is actually about; `pack_id` is kept
    only as provenance — which install first produced it — and is nullable
    with `ondelete="SET NULL"` so deleting a superseded `Pack` row clears that
    provenance without cascading away the lessons themselves.

    `ordinal` is assignment order within a (workspace, pack_slug) — a
    monotonic counter, not a priority — and is what
    `services/lessons.py::approved_lessons` sorts and caps by, so the
    numbered list a run sees is stable across reads even as later lessons are
    proposed. `text` is capped at 600 characters (enforced in the service,
    not here) to keep the whole memory small enough to stay in the doctrine
    block's stable prefix — see that module's docstring for the cap on the
    assembled list itself.
    """

    __tablename__ = "pack_lessons"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "pack_slug", "ordinal", name="uq_pack_lessons_workspace_slug_ordinal"
        ),
        Index("ix_pack_lessons_workspace_slug", "workspace_id", "pack_slug"),
        # A lesson is scoped to a pack (slug) OR to a harness, never both/neither.
        CheckConstraint(
            "(pack_slug IS NOT NULL) <> (harness_id IS NOT NULL)", name="ck_pack_lessons_one_scope"
        ),
        UniqueConstraint(
            "workspace_id", "harness_id", "ordinal", name="uq_pack_lessons_workspace_harness_ordinal"
        ),
        Index("ix_pack_lessons_workspace_harness", "workspace_id", "harness_id"),
        Index("ix_pack_lessons_proposed_by_evaluation", "proposed_by_evaluation_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    # Exactly one of `pack_slug` / `harness_id` is set (ck_pack_lessons_one_scope).
    pack_slug: Mapped[str | None] = mapped_column(Text)
    # Harness-scoped lesson (batch-review lessons): read into every run of this harness.
    harness_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("harnesses.id", ondelete="CASCADE")
    )
    proposed_by_evaluation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("batch_evaluations.id", ondelete="SET NULL")
    )
    # Provenance only — see the class docstring. Never joined on to resolve
    # "this pack's lessons"; `pack_slug` is what every query keys on.
    pack_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("packs.id", ondelete="SET NULL")
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="proposed")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    proposed_by_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL")
    )
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_at_col()
    reviewed_at: Mapped[datetime | None] = mapped_column()


class RunOutcome(Base):
    """How a finished run turned out — the evidence the router learns from.

    Derived, never authoritative: every column here is a summary of something
    already recorded on `runs`, `findings` and `approvals`, and this table can be
    dropped and rebuilt from those at any time (`tret outcomes backfill`). It
    exists because routing needs to ask "how has this model done on this shape of
    task" cheaply, and answering that from raw transcripts means parsing every
    run on every route.

    One row per run, written when the run reaches a terminal status and rewritten
    when an approval later lands on one of its findings — a human verdict arrives
    minutes or days after the run ends, and it is the strongest signal there is
    (see router_llm/outcomes.py). Cancelled and still-running runs are not
    recorded at all: an operator pressing stop is not evidence about a model.

    The routing key is denormalised onto the row (shape, objective, cost tier,
    size band, model) rather than read back out of `runs.routing`, because that
    is exactly the tuple the priors group by, and a JSON predicate per group is
    the thing this table exists to avoid.
    """

    __tablename__ = "run_outcomes"
    __table_args__ = (
        Index("run_outcomes_routing_key", "task_shape", "objective", "model_id"),
        Index("run_outcomes_observed", "observed_at"),
        Index(
            "run_outcomes_family",
            "task_family",
            "model_id",
            postgresql_where=text("task_family IS NOT NULL"),
            sqlite_where=text("task_family IS NOT NULL"),
        ),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True
    )
    # One row per model the run used, in order. A run that changed model
    # part-way produced evidence about *both* — and the pair is the strongest
    # label tret can generate, because it is a within-task comparison rather
    # than an average across different tasks: this model stalled on this
    # problem at this iteration, and that one finished it.
    #
    # Keyed on the position rather than on the model id, because a run may
    # return to a model it already used and the two stints are separate
    # evidence.
    segment_index: Mapped[int] = mapped_column(Integer, primary_key=True, default=0)
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("projects.id"))
    harness_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("harnesses.id"))

    # ── the routing key this outcome is evidence about ───────────────────────
    task_type: Mapped[str] = mapped_column(Text, nullable=False)
    task_shape: Mapped[str] = mapped_column(Text, nullable=False)
    objective: Mapped[str] = mapped_column(Text, nullable=False)
    max_cost_tier: Mapped[str] = mapped_column(Text, nullable=False)
    size_band: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str | None] = mapped_column(Text)
    # The upstream endpoint that actually served this segment
    # (`ModelSegment.served_by`, read from OpenRouter's `openrouter_metadata`
    # or, for Anthropic direct, the constant `SERVED_BY = "anthropic"` set on
    # every `TurnComplete`; see engine/harness.py and providers/anthropic.py).
    # Null only for a local run (no upstream to disambiguate) and every row
    # recorded before this column existed — never guessed. Exists so priors
    # can tell a bad quantized endpoint apart from a bad model instead of
    # averaging the two together.
    served_by: Mapped[str | None] = mapped_column(Text)
    # Whether this route came from the LLM router, the deterministic fallback, or
    # an override. A pinned model's record says nothing about the router's
    # judgment, so priors can exclude overrides from what they learn.
    fallback_used: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    override: Mapped[str | None] = mapped_column(Text)  # user_pin | run_override | null

    # ── the verdict ──────────────────────────────────────────────────────────
    # delivered | no_output | failed | billing_failed | handed_off | handed_off_capacity
    outcome_class: Mapped[str] = mapped_column(Text, nullable=False)
    quality_score: Mapped[Decimal] = mapped_column(Numeric(6, 4), nullable=False)
    score_version: Mapped[str] = mapped_column(Text, nullable=False)
    error_kind: Mapped[str | None] = mapped_column(Text)
    components: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # The batch family this run was evidence about, `<family_key>@<workspace_id>`
    # (derived from the run's batch, never stamped: `services.outcomes.task_family_for_run`). The workspace
    # id is part of the key so learning is per workspace. Null for every other run.
    task_family: Mapped[str | None] = mapped_column(Text)
    # `quality_score` blended with the batch evaluator's score of this run
    # (router_llm/outcomes.evaluated_quality). Set only on the run's last segment,
    # only when a current, non-disputed evaluation exists. `quality_score` itself
    # never changes meaning.
    evaluated_quality_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 4))

    # ── what it cost to get there ────────────────────────────────────────────
    # Kept separate from quality_score on purpose: what a route is worth is a
    # trade-off between these and the score, and the routing objective is what
    # makes that trade. Baking cost into the score would take the choice away.
    iterations: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    energy_wh: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # ── the human record ─────────────────────────────────────────────────────
    findings_created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    findings_approved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    findings_rejected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # The run's own creation time, copied so time-decay can weight evidence
    # without joining back to `runs` on every routing decision.
    observed_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class DataRequest(Base):
    __tablename__ = "data_requests"

    id: Mapped[uuid.UUID] = uuid_pk()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id"), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    subject: Mapped[dict] = mapped_column(JSONB, nullable=False)
    what_is_missing: Mapped[str] = mapped_column(Text, nullable=False)
    why_needed: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="open")
    created_at: Mapped[datetime] = created_at_col()


class MethodRun(Base):
    """One execution of a pack-authored deterministic method.

    The manifest of the deterministic lane: params in, code hash, input
    summary, output rows + hash. Findings cite method outputs via row refs
    of the form `method/<slug>/<method_run_id>:<row>` — this table is what
    those references resolve to.
    """

    __tablename__ = "method_runs"

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    pack_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("packs.id"), nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"))  # invoking agent run
    method_slug: Mapped[str] = mapped_column(Text, nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    code_sha: Mapped[str] = mapped_column(Text, nullable=False)
    input_summary: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    output: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    output_hash: Mapped[str | None] = mapped_column(Text)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="completed")  # completed|failed
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()


class AnalysisRun(Base):
    """One execution of model-written code in the cohort-only UNVETTED lane
    (R08, services/analysis.py). Kept apart from `method_runs` on purpose: a
    method run is operator-vetted code, an analysis run is not. Values it
    returns are labelled unvetted everywhere they surface and can never satisfy
    a verdict's cited-values cross-check. Refs: `analysis/<id>:<row>`.
    """

    __tablename__ = "analysis_runs"

    id: Mapped[uuid.UUID] = uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"), index=True)
    purpose: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    code: Mapped[str] = mapped_column(Text, nullable=False)
    code_sha: Mapped[str] = mapped_column(Text, nullable=False)
    # [{name, kind ("dataset"|"document"), ref, sha256, rows}]
    inputs: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    output: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    output_hash: Mapped[str | None] = mapped_column(Text)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="completed", server_default="completed")
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()


class ProviderCredential(Base):
    __tablename__ = "provider_credentials"

    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), primary_key=True)
    provider: Mapped[str] = mapped_column(Text, primary_key=True)  # anthropic|kimi|openrouter
    encrypted_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class WorkspaceConnection(Base):
    """A workspace's OAuth link to an external file provider (Google Drive,
    Microsoft 365) — one stored refresh token per (workspace, provider), used
    by `services/connections.py::get_access_token` to mint short-lived access
    tokens for the picker/browse/import surfaces layered on top of this.

    `status='error'` freezes the connection the moment a refresh comes back
    `invalid_grant` (the user revoked access at the provider, or the refresh
    token expired) — `error_detail` carries why, and a workspace admin has to
    reconnect via `POST /api/connections/{provider}/authorize` to clear it,
    the same shape `ProviderCredential`-adjacent flows use elsewhere.
    """

    __tablename__ = "workspace_connections"
    __table_args__ = (UniqueConstraint("workspace_id", "provider"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)  # gdrive | m365
    account_label: Mapped[str | None] = mapped_column(Text)
    encrypted_refresh_token: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    granted_scopes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # Reserved for the import/browse UI (Phase 1): folders/sites the user
    # scoped this connection to. Always {} until that layer writes to it.
    selected_resources: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")  # active | error
    error_detail: Mapped[str | None] = mapped_column(Text)
    connected_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = created_at_col()
    refreshed_at: Mapped[datetime | None] = mapped_column()


class ConnectionActivity(Base):
    """One user-legible event on a workspace's connection: a search, a
    materialize ("read"), a write-back upload (or its failure), a connect/
    disconnect, or an admin's resources change — `services/connections.py::
    record_connection_activity` is the sole writer, called from both the
    read side (`search_connected_files`, `materialize_connected_file`) and
    the write side (`upload_connected_file`), plus `api/connections.py`'s
    callback/disconnect/resources routes.

    Distinct from `EgressCall` below: that table is one row per outbound
    HTTP request in the `research` egress class (including denials) — the
    network-layer audit trail. This is the connections *feature's* own
    activity log, one row per action a person would recognise ("someone
    searched SharePoint", "a run wrote a file back"), regardless of how
    many Graph calls that action took underneath (the tret-subfolder
    list/create calls inside an upload get no row of their own — only the
    upload/upload_failed outcome does). No JSON column here on purpose:
    every field a caller might want to filter or display is its own
    column, not a payload some future reader has to know the shape of.
    """

    __tablename__ = "connection_activity"
    __table_args__ = (
        Index("ix_connection_activity_workspace_id", "workspace_id"),
        Index("ix_connection_activity_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)  # gdrive | m365
    # search | read | upload | upload_failed | connect | disconnect | resources
    action: Mapped[str] = mapped_column(Text, nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    actor_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL")
    )
    target: Mapped[str | None] = mapped_column(Text)
    bytes: Mapped[int | None] = mapped_column(BigInteger)
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()


class EgressCall(Base):
    """One outbound request in the `research` class: what a run reached for.

    Only research-class calls land here. Provider and catalog calls are counted
    in-process instead (`tret/net/audit.py` explains why: a row per model call
    would double a run's write volume to re-record what the run already persists
    in full, and the provider stream has no session to write it with).

    Denials are rows too, and the interesting ones. `reason` is the policy code
    from `tret/net/policy.py` — `host_not_allowed`, `private_address`,
    `class_disabled` — so a rising count of one of them is legible without
    reading prose.

    Query strings are never stored (see audit.py): they carry API keys and the
    private half of a search term. `query_length` and `query_sha256` stand in
    for them so a query used as an exfiltration channel is still visible.
    """

    __tablename__ = "egress_calls"

    id: Mapped[uuid.UUID] = uuid_pk()
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id"))
    project_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("projects.id"))
    egress_class: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    host: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status_code: Mapped[int | None] = mapped_column(Integer)
    byte_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    decision: Mapped[str] = mapped_column(Text, nullable=False)  # allowed | denied
    reason: Mapped[str | None] = mapped_column(Text)
    # Length (characters) and SHA-256 prefix of the URL query / search query this
    # call carried. NULL when the call had no query to speak of (rows written
    # before these columns existed, or a call with no URL); length 0 and a NULL
    # hash when the URL had an empty query.
    query_length: Mapped[int | None] = mapped_column(Integer)
    query_sha256: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()

    __table_args__ = (Index("ix_egress_calls_created_at", "created_at"),)


class InstanceState(Base):
    """The first instance-level (not workspace-, not user-scoped) key/value
    store — small, infrequently-written facts about this deployment as a
    whole, not about anything inside it. Introduced for opt-in telemetry
    (`tret/services/telemetry.py`): `telemetry_enabled` (the admin's DB
    toggle, meaningful only in `TRET_TELEMETRY=admin` mode), the minted
    `telemetry_instance_id` (a bare random UUIDv4 — never derived from
    anything, deleted the moment telemetry turns off), `telemetry_last_sent_at`
    and `telemetry_recent` (the last 10 send attempts, kept locally so an
    admin can see exactly what was — or would be — sent).

    One row per key rather than one wide row: a future instance-level setting
    gets its own key with no migration, the same reasoning `dataset_rows`
    keyed on `(dataset_id, row_index)` rather than a fixed column list. `value`
    is JSONB so a key's shape is whatever that key needs (a bool, a string, a
    list of small objects) without a column per key either.
    """

    __tablename__ = "instance_state"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow, nullable=False)


class Batch(Base):
    """A batch: one register of targets, each handled by its own engine run,
    orchestrated by `tret/batches/core.py`. `profile` names the kind of batch
    (`tret/batches/profiles/`); the first is "disclosure": a register of target
    companies collected on the "Disclosure Collector" harness, tracked from
    proposal through approval, packaging and SharePoint upload. The table keeps
    its original name `collections`; `Collection` is an alias of this class.

    `settings` is the batch's own configuration (write target, concurrency, the
    first-batch gate, fiscal year, auto-write, model override); `warnings` are
    the register validation warnings set at creation; `finalize` records the
    run-level files written by `POST /collections/{id}/finalize`. `harness_id`
    pins the harness (null = the profile's default); `parent_run_id` is the
    run a batch was started from, if any.
    """

    __tablename__ = "collections"
    __table_args__ = (
        UniqueConstraint("workspace_id", "run_slug"),
        Index("ix_collections_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    run_slug: Mapped[str] = mapped_column(Text, nullable=False)
    # draft | running | paused | gate | review | completed | finalized | failed
    status: Mapped[str] = mapped_column(Text, nullable=False, default="draft")
    profile: Mapped[str] = mapped_column(
        Text, nullable=False, default="disclosure", server_default="disclosure"
    )
    harness_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("harnesses.id", ondelete="SET NULL")
    )
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL")
    )
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    warnings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    finalize: Mapped[dict | None] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_at_col()
    started_at: Mapped[datetime | None] = mapped_column()
    finalized_at: Mapped[datetime | None] = mapped_column()


Collection = Batch  # the disclosure collection's original name


class BatchTarget(Base):
    """One target in a batch's register (for the disclosure profile, a company),
    and where its run stands. `label` is the display name (the company for the
    disclosure profile) and `task_input` the profile's variables for the run; the
    typed company columns below are the disclosure profile's.
    `CollectionTarget` is an alias of this class.

    `status`: pending | held | running | review | packaging | written |
    completed | gap | failed | rejected | write_failed (see
    `tret/batches/profiles/disclosure.py::derive_target_status`). `outcome` is what the
    target's run reported through `report_collection_outcome`; `finding_ids`
    are the run's `package_map` findings; `written_files` the package files
    uploaded to SharePoint; `history` the earlier attempts. Cost, model and
    package state of the current attempt are derived on read
    from the Run and Finding rows, never stored here.
    """

    __tablename__ = "collection_targets"
    __table_args__ = (
        UniqueConstraint("collection_id", "slug"),
        Index("ix_collection_targets_collection_position", "collection_id", "position"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    collection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    company: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str] = mapped_column(Text, nullable=False)
    domicile_country: Mapped[str | None] = mapped_column(Text)
    sector: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(Text)
    expected_form: Mapped[str] = mapped_column(Text, nullable=False, default="unknown")
    fiscal_year: Mapped[int | None] = mapped_column(Integer)
    known_urls: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    notes: Mapped[str | None] = mapped_column(Text)
    # Public company identifiers from the register ({lei, cik, ticker, source_filing_url},
    # only the keys that were given); null when none.
    identifiers: Mapped[dict | None] = mapped_column(JSONB)
    label: Mapped[str] = mapped_column(Text, nullable=False, default="")
    task_input: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    finding_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[dict | None] = mapped_column(JSONB)
    written_files: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # Earlier attempts, oldest first: {attempt, run_id, status, error, outcome,
    # cost_usd, model_used, started_at, finished_at}, pushed at each relaunch.
    history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # The experiment arm ("A".."C") a row of a split experiment runs under.
    arm: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column()
    finished_at: Mapped[datetime | None] = mapped_column()


CollectionTarget = BatchTarget  # the disclosure collection's original name


class BatchEvaluation(Base):
    """One evaluation pass over a batch (`tret/batches/evaluation.py`): a frozen
    rubric, a fixed judge model and a budget. The batch's current pass is its
    latest one that was not cancelled or failed. `summary` is the batch review the
    evaluator wrote over the whole pass (`narrative`, `consistency_notes`,
    `lessons`); `cost_usd` is the evaluator runs' spend, never the targets'."""

    __tablename__ = "batch_evaluations"
    __table_args__ = (
        Index("ix_batch_evaluations_collection_created", "collection_id", "created_at"),
        # At most one running pass per batch, whatever races to start it.
        Index(
            "uq_batch_evaluations_one_running",
            "collection_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
            sqlite_where=text("status = 'running'"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    collection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    family_key: Mapped[str] = mapped_column(Text, nullable=False)
    rubric_key: Mapped[str] = mapped_column(Text, nullable=False)
    rubric_version: Mapped[str] = mapped_column(Text, nullable=False)
    rubric: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    judge_model: Mapped[str] = mapped_column(Text, nullable=False)
    # running | completed | cancelled | failed
    status: Mapped[str] = mapped_column(Text, nullable=False, default="running")
    budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    summary: Mapped[dict | None] = mapped_column(JSONB)
    # The batch-review run, recorded when it is launched: `submit_batch_review`
    # accepts a call only from that run.
    summary_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    # Ids of the evaluator runs whose cost is already on `cost_usd`, so booking
    # (normal end, cancel, restart sweep) is idempotent.
    booked_runs: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_col()
    finished_at: Mapped[datetime | None] = mapped_column()


class TargetEvaluation(Base):
    """One target's score within a `BatchEvaluation`. `attempt` and
    `evaluated_run_id` say which run of the target was judged (a retry makes the
    row stale until it is re-armed). `scores` is `{criterion: {score, evidence}}`;
    `relative` and `review` are the pass-level standing and the human spot check."""

    __tablename__ = "target_evaluations"
    __table_args__ = (
        UniqueConstraint("evaluation_id", "target_id"),
        Index("ix_target_evaluations_history", "workspace_id", "row_key", "rubric_key", "family_key"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    evaluation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("batch_evaluations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    collection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collection_targets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    row_key: Mapped[str] = mapped_column(Text, nullable=False)
    rubric_key: Mapped[str] = mapped_column(Text, nullable=False)
    family_key: Mapped[str] = mapped_column(Text, nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    evaluated_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    evaluator_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runs.id", ondelete="SET NULL"), index=True
    )
    # pending | running | scored | skipped | failed | not_evaluated_budget
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    skip_reason: Mapped[str | None] = mapped_column(Text)
    scores: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    quality: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    difficulty: Mapped[int | None] = mapped_column(SmallInteger)
    flags: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    confidence: Mapped[str | None] = mapped_column(Text)
    rationale: Mapped[str | None] = mapped_column(Text)
    relative: Mapped[dict | None] = mapped_column(JSONB)
    review: Mapped[dict | None] = mapped_column(JSONB)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    finished_at: Mapped[datetime | None] = mapped_column()


class PairwiseJudgment(Base):
    """One blind head-to-head judgment of the same register row in two batches of a
    family (`tret/batches/pairwise.py`). The pair is stored once: "low" is the
    target with the smaller `str(id)`, "high" the other, whichever way the caller
    compared them. `calls` holds one entry per judge call (presentation order,
    preferred side, per-criterion preference, confidence, rationale); `verdict` is
    derived from them (low | high | tie | inconsistent) and never rewrites a
    rubric score. A judgment is stale when either target's attempt or run moved on."""

    __tablename__ = "pairwise_judgments"
    __table_args__ = (
        UniqueConstraint("target_low_id", "target_high_id", "judge_model", "rubric_version"),
        Index("ix_pairwise_judgments_batches", "workspace_id", "batch_low_id", "batch_high_id"),
        # Deleting a target cascades through both ids; the unique constraint covers the low one.
        Index("ix_pairwise_judgments_target_high", "target_high_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    family_key: Mapped[str] = mapped_column(Text, nullable=False)
    rubric_key: Mapped[str] = mapped_column(Text, nullable=False)
    rubric_version: Mapped[str] = mapped_column(Text, nullable=False)
    judge_model: Mapped[str] = mapped_column(Text, nullable=False)
    row_key: Mapped[str] = mapped_column(Text, nullable=False)
    batch_low_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"), nullable=False
    )
    batch_high_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"), nullable=False
    )
    target_low_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collection_targets.id", ondelete="CASCADE"), nullable=False
    )
    target_high_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collection_targets.id", ondelete="CASCADE"), nullable=False
    )
    attempt_low: Mapped[int | None] = mapped_column(Integer)
    attempt_high: Mapped[int | None] = mapped_column(Integer)
    run_low_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    run_high_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    # pending | running | judged | failed | skipped
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    # low | high | tie | inconsistent
    verdict: Mapped[str | None] = mapped_column(Text)
    # clear | lean
    strength: Mapped[str | None] = mapped_column(Text)
    calls: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    budget_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_col()
    finished_at: Mapped[datetime | None] = mapped_column()


class BatchExperiment(Base):
    """A person-started comparison of two or three arms (`tret/batches/experiments.py`).
    `replicate` runs one batch per arm over the same rows; `split` runs one batch whose
    rows alternate between arms (`BatchTarget.arm`). `arms` is a list of `{key: "A".."C",
    label, model_override, objective, max_iterations, batch_id}`. `promoted` is
    `{arm, by, by_name, at, history_id}` once a person made an arm the harness default."""

    __tablename__ = "batch_experiments"
    __table_args__ = (Index("ix_batch_experiments_workspace_created", "workspace_id", "created_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)  # replicate | split
    profile: Mapped[str] = mapped_column(Text, nullable=False)
    family_key: Mapped[str] = mapped_column(Text, nullable=False)
    harness_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("harnesses.id", ondelete="SET NULL"))
    arms: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    sample_n: Mapped[int | None] = mapped_column(Integer)
    promoted: Mapped[dict | None] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_col()


class BatchShare(Base):
    """A read-only share of one batch with another workspace (`tret/batches/sharing.py`).
    `workspace_id` is the owner (always the batch's workspace). A share addressed to a
    person starts `pending` with `recipient_email`; accepting it from a workspace binds
    `recipient_workspace_id` and makes it `active`. A share to a workspace the sharer
    belongs to is `active` at once. `declined` and `revoked` shares grant nothing."""

    __tablename__ = "batch_shares"
    __table_args__ = (
        Index("ix_batch_shares_batch", "batch_id"),
        Index("ix_batch_shares_recipient_workspace", "recipient_workspace_id", "status"),
        Index("ix_batch_shares_recipient_email", "recipient_email", "status"),
        # At most one active share of a batch per recipient workspace, whatever the race.
        Index(
            "uq_batch_shares_active",
            "batch_id",
            "recipient_workspace_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
            sqlite_where=text("status = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("collections.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    recipient_email: Mapped[str | None] = mapped_column(Text)
    recipient_workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)  # pending | active | declined | revoked
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_col()
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    accepted_at: Mapped[datetime | None] = mapped_column()
    revoked_at: Mapped[datetime | None] = mapped_column()
