"""Application configuration. Env-only (see .env.example); no telemetry unless an
admin opts in (docs/telemetry.md).

`environment=production` (TRET_ENVIRONMENT) turns the shipped development
defaults into hard startup errors — see `production_config_problems` and
docs/hardening.md.
"""
import copy
import json
import logging
import math
import re
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("tret")

# ── egress modes (tret/net/policy.py) ────────────────────────────────────────
# Kept here, not imported from tret.net, because Settings has to *validate*
# against them and tret.net imports this module. policy.py re-exports the same
# names and remains the place the meaning is written down.
EGRESS_MODES = ("off", "replay", "on")
# Spellings an operator plausibly types for a switch. Mapped rather than rejected
# because `TRET_EGRESS_RESEARCH=true` silently reading as "off" is the worst of
# both worlds: the safe outcome, arrived at by ignoring what they wrote.
_EGRESS_ALIASES = {
    "true": "on", "1": "on", "yes": "on", "enabled": "on",
    "false": "off", "0": "off", "no": "off", "disabled": "off", "": "off",
}

# Microsoft Entra tenant ids are GUIDs.
_GUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# A plain hostname: dotted labels only, no scheme, wildcard, port or path.
_BOT_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
# One CSP host-source: optional https:// scheme, optional leading wildcard label,
# a dotted hostname, optional port. See Settings._parse_frame_ancestors.
_FRAME_ANCESTOR_RE = re.compile(r"(https://)?(\*\.)?[a-z0-9-]+(\.[a-z0-9-]+)+(:\d{1,5})?")

# The values shipped in .env.example / the defaults below. Refused in production.
DEFAULT_SECRET_KEY = "dev-secret-change-me"
DEFAULT_ADMIN_PASSWORD = "tret-admin"

# ── GHG Protocol Scope 2 basis labels ────────────────────────────────────────
# These live here, rather than in tret/services/emissions.py where the rest of
# the emissions vocabulary lives, for one reason: Settings has to *validate*
# against them, and emissions.py imports this module. emissions.py re-exports
# the same names, so it remains the module a reader goes to for the meaning.
#
# location_based describes the physical grid that served the load; market_based
# describes contractual renewable claims (PPAs, RECs, GOs). They answer
# different questions, are not interchangeable, and may never be summed.
GRID_BASIS_LOCATION = "location_based"
GRID_BASIS_MARKET = "market_based"
GRID_BASIS_UNSPECIFIED = "unspecified"
GRID_BASES = (GRID_BASIS_LOCATION, GRID_BASIS_MARKET, GRID_BASIS_UNSPECIFIED)

# Provider names TRET_GRID_FACTORS may be keyed by. Used *only* to warn about a
# probable typo: an unrecognised key is kept, never rejected, because the catalog
# gains providers over time and a hard failure would make tret unbootable on a
# config that was correct yesterday. Kept as a literal rather than read from the
# catalog because providers/catalog.py imports this module.
GRID_FACTOR_PROVIDERS = ("local", "anthropic", "kimi", "openrouter")

# OpenRouter `provider` fields that take a JSON array of provider slugs —
# `ignore` (deny), `only` (allow), and `order` (preference, still filtered by
# availability) — all share the same shape and the same by-hand-JSON mistake
# (a bare string for a single entry), so all three get the same coercion in
# `Settings._coerce_provider_prefs_lists`. Module-level, not a class
# attribute: a plain tuple assigned inside a pydantic `BaseSettings` class
# becomes a `ModelPrivateAttr` placeholder until an instance exists, which
# `_coerce_provider_prefs_lists` (a `@classmethod`, called from a
# `@field_validator` before any instance is built) cannot iterate.
_PROVIDER_PREFS_LIST_FIELDS = ("ignore", "only", "order")

# Shipped default for `Settings.openrouter_provider_prefs` (the OpenRouter
# `provider` request object). Policy from the 2026-10-19 SOC 2 vendor review:
# OpenRouter itself does not train on prompts, but it forwards them to
# downstream providers that may unless the request restricts routing, so every
# call asks for zero-data-retention endpoints (`zdr`) and refuses providers that
# collect data (`data_collection: "deny"`). Moonshot AI's own API terms permit
# using Customer Content to improve its models unless an enterprise agreement
# says otherwise, so `moonshotai` is also ignored: Moonshot models are reachable
# only through the direct `kimi/*` provider, i.e. with the operator's own
# `TRET_MOONSHOT_API_KEY`. Google's unpaid Gemini endpoint ("Google AI Studio")
# retains prompts; ZDR routing drops it and leaves Google Vertex.
# An explicit `TRET_OPENROUTER_PROVIDER_PREFS` object replaces this verbatim
# (`{}` sends no preferences; `{"zdr": false}` is an explicit opt-out).
# Sources: https://openrouter.ai/docs/guides/routing/provider-selection,
# https://openrouter.ai/docs/guides/features/zdr,
# https://platform.kimi.ai/docs/agreement/modeluse (section 4).
# Read it through `default_openrouter_provider_prefs()` so no caller shares the
# mutable dict.
OPENROUTER_DEFAULT_PROVIDER_PREFS: dict = {
    "zdr": True,
    "data_collection": "deny",
    "ignore": ["moonshotai"],
}


def default_openrouter_provider_prefs() -> dict:
    """A fresh deep copy of `OPENROUTER_DEFAULT_PROVIDER_PREFS`."""
    return copy.deepcopy(OPENROUTER_DEFAULT_PROVIDER_PREFS)


# An operator's label is a note next to a number, not a description. Long enough
# for "Ontario grid, IESO 2024" and short enough to render in a table cell.
GRID_FACTOR_LABEL_MAX = 80


class GridFactor(BaseModel):
    """One operator-configured grid carbon intensity, keyed by provider name.

    `extra="forbid"` is deliberate: a mistyped `gCO2e_per_kwh` that was silently
    ignored would leave the operator believing they had configured a factor while
    tret quietly applied the global default. A rejected boot is the kinder
    failure for a typo *inside* an entry, where there is nothing to guess.
    """

    model_config = ConfigDict(extra="forbid")

    # gCO2e per kWh. Must be a positive finite number: zero would claim
    # carbon-free electricity, which no grid delivers and no operator can
    # substantiate from a supplier disclosure, and inf/nan would poison every
    # figure derived from it.
    g_per_kwh: float
    # GHG Protocol basis of the factor above. Defaults to unspecified rather than
    # to location_based: tret does not know what an operator's own number
    # represents, and guessing a basis is the one thing it must not do here.
    basis: str = GRID_BASIS_UNSPECIFIED
    # Free text shown next to the factor in the provenance surfaces — where the
    # number came from, in the operator's own words ("Ontario grid, IESO 2024",
    # "provider PPA disclosure"). Optional; blank means none.
    label: str | None = None
    factor_boundary: Literal[
        "generation", "upstream", "lifecycle", "lifecycle_electricity_generation", "unknown"
    ] = "unknown"
    gas_coverage: Literal["co2", "co2e", "unknown"] = "unknown"
    gwp_horizon_years: int | None = None
    gwp_assessment_basis: Literal["ar4", "ar5", "ar6", "unknown"] = "unknown"
    includes_td_losses: bool | None = None
    electricity_mix_basis: Literal["production", "consumption", "unknown"] = "unknown"
    dataset_version: str | None = None
    observation_year: int | None = None

    @field_validator("g_per_kwh", mode="after")
    @classmethod
    def _positive_and_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("g_per_kwh must be a finite number, not inf or nan")
        if value <= 0:
            raise ValueError(
                f"g_per_kwh must be greater than 0, got {value}. A zero or negative grid "
                "factor would claim electricity with no (or negative) emissions."
            )
        return value

    @field_validator("gwp_horizon_years", mode="after")
    @classmethod
    def _positive_horizon(cls, value: int | None) -> int | None:
        if value is not None and (isinstance(value, bool) or value <= 0):
            raise ValueError("gwp_horizon_years must be a positive integer")
        return value

    @field_validator("basis", mode="before")
    @classmethod
    def _known_basis(cls, value):
        basis = (str(value) if value is not None else "").strip().lower()
        if not basis:
            return GRID_BASIS_UNSPECIFIED
        if basis not in GRID_BASES:
            raise ValueError(
                f"basis must be one of {', '.join(GRID_BASES)}; got {value!r}. "
                "location_based and market_based are not interchangeable, so tret "
                "will not accept a label it cannot interpret."
            )
        return basis

    @field_validator("label", mode="before")
    @classmethod
    def _short_label(cls, value):
        if value is None:
            return None
        label = str(value).strip()
        if not label:
            return None
        if len(label) > GRID_FACTOR_LABEL_MAX:
            raise ValueError(
                f"label must be at most {GRID_FACTOR_LABEL_MAX} characters "
                f"({len(label)} given) — it is rendered in a table cell next to the "
                "factor, not a place for the methodology"
            )
        return label


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TRET_", env_file=".env", extra="ignore")

    # Core
    environment: str = "development"  # development | production (see boot checks)
    database_url: str = "postgresql+asyncpg://tret:tret@localhost:5432/tret"
    secret_key: str = DEFAULT_SECRET_KEY  # signs sessions, encrypts stored provider keys
    storage_dir: str = "./storage"  # uploaded documents; also the spool and cache dir for s3
    # Where document bytes live (docs/storage.md). `local` keeps them under
    # `storage_dir`; `s3` puts them in an S3-compatible bucket (Fly Tigris) with a
    # bounded local cache under `storage_dir/cache`. Credentials are the standard
    # AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY. The three s3 fields below fall
    # back to what `fly storage create` injects: BUCKET_NAME, AWS_ENDPOINT_URL_S3
    # and AWS_REGION.
    storage_backend: str = "local"  # local | s3
    storage_s3_bucket: str = ""
    storage_s3_endpoint_url: str = ""
    storage_s3_region: str = ""
    storage_cache_max_mb: int = 512  # soft cap on the s3 local cache; 0 = unbounded
    cookie_secure: bool = False  # set true behind TLS (any real deployment)
    serve_frontend_dir: str = ""  # if set, serve the built SPA from this dir
    # Skip the boot-time `alembic upgrade head` step (tret/db/migrate.py), for
    # operators who migrate from a separate deploy step under a privileged role.
    # tret then assumes the database is already at head and fails on the first
    # query that needs a missing column — docs/upgrading.md, docs/hardening.md §8.
    skip_migrations: bool = False

    # ── single-instance enforcement (tret/services/instance_lock.py) ──────────
    # fly.toml says "Do NOT scale horizontally" in a comment; this is what
    # actually checks it. Postgres-only: a session-level pg_try_advisory_lock
    # taken at boot and held for the process lifetime, since the run event bus
    # is in-process and a second live instance cannot share it. warn (default)
    # logs at ERROR and keeps booting — self-hosted operators are not all
    # running Postgres in a way that makes this actionable, and a false
    # positive must never take a deployment down. strict refuses to boot
    # instead, for an operator who wants that guaranteed. off skips the check
    # (and the lock query) entirely. See docs/hardening.md.
    instance_lock: str = "warn"  # warn | strict | off
    # How long a losing process retries before deciding the lock is genuinely
    # held rather than a Fly deploy handover's old machine still finishing up.
    # 90s covers a normal handover plus the ~30s the lock connection's own
    # keepalive tuning takes to reap a crashed prior holder's dangling
    # connection (see instance_lock.py's module docstring).
    instance_lock_wait_seconds: float = 90.0

    # ── graceful shutdown (tret/main.py's lifespan) ───────────────────────────
    # How long shutdown waits for whatever runs are still executing
    # (tret.api.runs's own background-task registry) to reach their own
    # terminal state before this process exits, polling once a second. A run
    # that finishes inside this window never sees `reconcile.ORPHAN_ERROR` at
    # all — it reaches completed/failed on its own. Only a run still going
    # once the deadline passes is closed out here as orphaned, the same
    # sweep the next boot would otherwise have to do for it. 45s comfortably
    # covers an ordinary chat turn; pair with a `kill_timeout` (fly.toml, or
    # whatever orchestrator sends the eventual SIGKILL) at least this long,
    # or the process is killed out from under the wait anyway.
    shutdown_drain_seconds: float = 45.0

    @field_validator("instance_lock", mode="before")
    @classmethod
    def _known_instance_lock_mode(cls, value):
        candidate = str(value if value is not None else "").strip().lower() or "standard"
        if candidate not in ("warn", "strict", "off"):
            raise ValueError(f"instance_lock must be one of warn|strict|off, got {value!r}")
        return candidate

    # Multi-tenant SaaS mode (a hosting extension; OIDC login lands in a later phase).
    # False is every open-source/self-hosted deployment: bootstrap seeds one
    # workspace, every user is a member of it, and the demo content (climate
    # pack, sample harnesses) is seeded as it always has been. True changes
    # what bootstrap seeds for a *new* workspace (no demo content — a paying
    # tenant does not want a stranger's sample project) and is the switch OIDC
    # provisioning (Phase B) reads to decide whether a new user gets their own
    # personal workspace or joins the sole one. Tenancy primitives themselves
    # (memberships, workspace-scoped queries, the switch endpoint) are always
    # active — this flag only ever changes bootstrap's seeding choice, never
    # what a self-hosted deployment's single workspace looks like.
    multi_tenant: bool = False

    # Cap on how many *team* workspaces one user may own, via
    # `POST /api/workspaces` (api/workspaces.py::create_team_workspace).
    # 0 (the default) is unlimited — every self-hosted deployment, and a
    # multi-tenant one that hasn't chosen to bound this. Counted by
    # membership `role == 'owner'` in a `kind='team'` workspace, since that
    # is exactly what creating one grants the caller — a user who owns N
    # already and is at the cap gets a 403, not a 500 from an unbounded table
    # scan an operator never asked to allow.
    max_team_workspaces_per_user: int = 0

    # ── delegation (tret/engine/tools.py, tret/engine/harness.py) ─────────────
    # A run may start child runs (`run_harness_task`, `delegate_parallel`).
    # Depth is fixed in code (`MAX_DELEGATION_DEPTH`); these bound *width*.
    # Spend is bounded separately, by the root run's own cost cap.
    #
    # Children one `delegate_parallel` call may start at once.
    max_fanout: int = 4
    # Children one run may start over its whole lifetime, across every
    # delegation tool — a model that keeps re-delegating stops here.
    max_children_per_run: int = 8
    # Delegated child runs executing at once, per delegation depth, across the
    # whole process. Children queue for a slot; runs a person started never do.
    # Keep it well under the database pool below: every executing run holds a
    # session of its own.
    max_concurrent_child_runs: int = 6
    # Wall-clock limit (seconds) for one `delegate_parallel` call. Children
    # still running are cancelled and reported as timed out. The sequential
    # `run_harness_task` is not timed: its child is bounded by its own
    # iteration and cost caps, as it always has been.
    delegation_timeout_seconds: int = 900

    # ── collection runs (tret/services/collections.py) ────────────────────────
    # Target runs one collection executes at once, across the process (clamped
    # 1..6 in code; a collection's own `concurrency` setting is clamped the same
    # way). Each holds a database session, like a delegated child.
    collections_max_concurrent: int = 3
    # Wall-clock limit (seconds) for one target's engine run. A run still going
    # is cancelled and the target marked failed with error "timeout" (retryable).
    collections_run_timeout_seconds: int = 1200
    # Wall-clock limit (seconds) for ONE tool call inside a run (engine/tools.py
    # `execute_tool`). A call still going is cancelled and the model gets a tool
    # error, so one stuck tool (a database call on a dead socket, say) can never
    # hold a run, and the concurrency slot it occupies, forever. 0 disables.
    tool_call_timeout_seconds: int = 600
    # Free space (MB) the local capture store must have per target still to run
    # before a batch starts or releases targets; 409 otherwise. 0 disables the
    # check; it is skipped on the s3 backend (tret/batches/core.py).
    batches_min_free_mb_per_target: int = 50
    # After a restart, a batch that was `running` resumes on its own and a target
    # whose run the restart cut off goes back to `pending` (at most twice per
    # target; later it stays `failed`). False restores the old behaviour: the
    # batch is paused with a note and an operator resumes it and retries the
    # cut-off rows. A batch an operator paused stays paused either way.
    batches_auto_resume: bool = True

    # ── Stage 1 normaliser (tret/services/normalise.py) ───────────────────────
    # Turns a captured report into one clean Markdown file with real Markdown
    # tables, stored in the blob store. `off` (default) disables the service, the
    # CLI and the /api/disclosure-reports routes (404).
    disclosure_normaliser: Literal["off", "on"] = "off"
    # Where `enqueue_normalise` converts a report. `inline` (default): in the caller, straight away.
    # `worker`: only queue it; `tret disclosure normalise-worker` (a separate machine) converts it.
    disclosure_normaliser_where: Literal["inline", "worker"] = "inline"
    # Table pages are converted with docling (the optional `normalise` extra) in
    # short-lived child processes. `auto` uses it when importable and otherwise
    # keeps the pdftotext text with the tables marked unstructured; `off` never
    # starts it.
    normaliser_docling: Literal["auto", "off"] = "auto"
    # A child (docling, pypdf, the ESEF reader) above this resident size (MB) is killed and
    # its pages fall back to the pdftotext text. Measured with 3-page chunks, OCR off, on a
    # 192- and a 408-page report: peak 2.1 and 2.4 GB (5-page chunks: 3.0 and 3.3 GB). 3200
    # leaves room for the server on a 4 GB machine without swap.
    normaliser_max_rss_mb: int = 3200
    # Table pages per docling child process (3: peak child RSS about 2.4 GB; 5 is about 40%
    # faster but peaks near 3.3 GB).
    normaliser_chunk_pages: int = 3
    # Wall-clock limit (seconds) for one docling chunk.
    normaliser_chunk_timeout_seconds: int = 300
    # At most this many table pages of one report go to docling; the rest keep the
    # pdftotext text and the cut is recorded in the metrics.
    normaliser_max_table_pages: int = 150

    # ── peer taxonomy (tret/taxonomy, tret/services/peer_taxonomy.py) ─────────
    # `off` (default) makes the /api/company-classifications routes a 404. The operator
    # CLI (`tret disclosure classify-sec`, `classifications`) works either way.
    peer_taxonomy: Literal["off", "on"] = "off"
    # SEC EDGAR requires a descriptive User-Agent that says who is calling and how to
    # reach them, e.g. "Example Co research ops@example.com". Empty (default): `tret
    # disclosure classify-sec` refuses to run.
    sec_user_agent: str = ""

    # ── Stage 2 module extractor (tret/evaluation, docs/disclosure-evaluation.md) ─
    # `off` (default): the `disclosure_extract` batch profile refuses to create or
    # launch batches and the /api/report-extractions routes are a 404.
    disclosure_extract: Literal["off", "on"] = "off"
    # `off` (default): the /api/eval/jury routes are a 404 (jury preview and per-pass freeze,
    # docs/disclosure-evaluation.md). The operator CLI `tret eval jury-preview` is not gated.
    eval_jury: Literal["off", "on"] = "off"
    # Comma-separated full workspace UUIDs allowed to use the evaluation HTTP surfaces (/api/eval/*, the report
    # extraction and peer taxonomy routes). Empty (default): every workspace. A workspace outside a non-empty
    # list gets the same 404 as a feature that is off. The CLI is not restricted. See `eval_workspace_allowed`.
    eval_workspaces: str = ""
    # `off` (default): the /api/eval/tournaments routes are a 404 (Engine 1 pairwise tournament).
    # A tournament also needs `eval_jury` on: it seats its jury through the same freeze.
    # `eval_tournament_concurrency` is how many juror calls run at once (they wait on the
    # network; the process is small, so keep it low).
    eval_tournament: Literal["off", "on"] = "off"
    eval_tournament_concurrency: int = Field(default=2, ge=1, le=4)
    # Day-1 diagnostics of a tournament (evaluation/diagnostics.py); all live behind `eval_tournament`.
    # A gate that trips pauses the pass (a bad judge stops before it spends the whole budget); the
    # flip-rate gate drops the family instead. Minimums are the sample sizes below which a gate
    # reports `insufficient_data`.
    eval_gate_length_r_warn: float = Field(default=0.4, ge=0, le=1)  # |Spearman| rating vs word count: warn above
    eval_gate_length_r_pause: float = Field(default=0.6, ge=0, le=1)  # ... pause above
    eval_gate_flip_drop: float = Field(default=0.15, ge=0, le=1)  # a family whose swapped re-judgements flip more often is dropped
    eval_gate_kappa_pause: float = Field(default=0.3, ge=-1, le=1)  # Cohen's kappa between families below this pauses
    eval_gate_anchor_changes_pause: int = Field(default=3, ge=0)  # more anchor verdicts changed than this pauses
    eval_gate_agreement_floor: float = Field(default=0.75, ge=0, le=1)  # kappa pauses only when raw agreement is also below this
    eval_gate_min_swaps: int = Field(default=10, ge=1)  # swapped matches per family before its flip rate counts (drops the family)
    eval_gate_min_swaps_pooled: int = Field(default=8, ge=1)  # swapped matches over the whole jury before the position-bias gate counts
    eval_gate_min_doubles: int = Field(default=12, ge=1)  # double-judged matches (pooled) before kappa counts
    eval_gate_min_rated: int = Field(default=30, ge=3)  # rated modules before the length correlation counts
    eval_anchor_pairs: int = Field(default=20, ge=4, le=100)  # pairs in an anchor set
    # Engine 2, the sealed Credibility call (evaluation/credibility.py). `eval_credibility` false (default): the
    # /api/eval/credibility routes are a 404. `eval_credibility_concurrency` is how many whole-report calls
    # run at once; the gates pause a pass: scores clumped in 6..8 (`clumping`, from `min_n` reviews), or too
    # many failed reviews (`failure_rate`).
    eval_credibility: bool = False
    eval_credibility_concurrency: int = Field(default=2, ge=1, le=4)
    eval_credibility_max_output_tokens: int = Field(default=2000, ge=500, le=16000)
    eval_gate_clumping_pause: float = Field(default=0.70, ge=0, le=1)  # share of scores in 6..8 above which the pass pauses
    eval_gate_clumping_warn: float = Field(default=0.60, ge=0, le=1)
    eval_gate_clumping_min_n: int = Field(default=30, ge=1)  # done reviews before the clumping gate counts
    eval_gate_failure_rate_pause: float = Field(default=0.25, ge=0, le=1)  # failed share of attempted reviews (from 10 attempts)
    # PR 9, divergence and human spot checks (evaluation/divergence.py): plain code over the finished results of both
    # engines plus human answers, no model call. `eval_divergence` false (default): the /api/eval/divergence routes
    # are a 404. The parts-vs-whole r is judged from `min_n` complete reports and trips outside [r_low, r_high].
    # A set samples `spot_check_triads` blind triads and `spot_check_critiques` critiques; agreement under
    # `spot_check_agreement_min` means no client use.
    eval_divergence: bool = False
    eval_divergence_min_n: int = Field(default=20, ge=3)
    eval_divergence_r_low: float = Field(default=0.2, ge=-1, le=1)
    eval_divergence_r_high: float = Field(default=0.8, ge=-1, le=1)
    eval_divergence_reading_list: int = Field(default=10, ge=1, le=200)
    eval_spot_check_triads: int = Field(default=15, ge=0, le=200)
    eval_spot_check_critiques: int = Field(default=10, ge=0, le=200)
    eval_spot_check_agreement_min: float = Field(default=0.70, ge=0, le=1)
    # Path of a YAML module-set file (see tret/evaluation/modules.py). Empty (default):
    # the module set shipped in the package (modules-v0.1.yaml).
    disclosure_module_set: str = ""
    # Target size, in estimated tokens (chars / 4), of one extraction window. A report
    # larger than this is cut into page-aligned windows, one model call each.
    extract_window_tokens: int = 120000
    # Extraction review list (tret/evaluation/review.py): a present module or a NACE proposal
    # below this confidence is listed for a human look; a present module of 100+ words with
    # fewer claims per 100 words than the density floor is listed as likely boilerplate.
    disclosure_review_min_confidence: float = 0.6
    disclosure_review_min_density: float = 0.5

    # ── batch evaluator (tret/batches/evaluation.py) ──────────────────────────
    # The judge model a batch's evaluation pass uses unless the request names one,
    # as an ordered, comma-separated preference list: the first model in the catalog
    # whose provider has a key. Fixed for the whole pass so scores are comparable.
    batch_evaluator_judge: str = "anthropic/claude-opus-5-5,openrouter/google/gemini-3.8-flash"
    # Evaluator runs executing at once, process-wide (clamped 1..4 in code).
    batch_evaluator_concurrency: int = 2
    # Wall-clock limit (seconds) for one evaluator run.
    batch_evaluator_run_timeout_seconds: int = 300

    # ── database pool (tret/db/engine.py) ─────────────────────────────────────
    # Stated rather than inherited from SQLAlchemy (whose default is 5 + 10
    # overflow) because parallel delegation makes the pool load-bearing: every
    # executing run holds a session. Check the Postgres server's
    # `max_connections` before raising either.
    db_pool_size: int = 10
    db_max_overflow: int = 10

    # ── login (tret/api/auth.py, tret/api/oidc.py) ────────────────────────────
    # password (default — every self-hosted deployment) | oidc (single sign-on
    # only; POST /api/auth/login and every password-setting endpoint refuse
    # with 403) | both (password stays available alongside SSO, e.g. during a
    # migration window). Setting this to oidc/both with `oidc_issuer` below
    # left blank disables password login with nothing to replace it, so pair
    # the two — nothing here validates that combination, on purpose: this
    # flag and the router mount (main.py) are deliberately independent
    # switches, the same way `multi_tenant` and OIDC are.
    auth_mode: str = "password"  # password | oidc | both

    # Which screens the web UI shows by default: "standard" (everything) or
    # "cohort" (a lean set for a course). A workspace can override it
    # (PUT /api/workspace/settings/edition). It only shapes the UI's
    # navigation; it is not an access control and gates no API route.
    edition: str = "standard"

    # Categories of agent output approved automatically at creation, in every
    # workspace that has not set its own list (TRET_AUTO_APPROVE_DEFAULT,
    # comma-separated; a subset of `services/auto_approve.py::
    # AUTO_APPROVE_CATEGORIES`). Empty (the default) keeps every draft waiting
    # for a human. A workspace overrides it via PUT /api/workspace/settings/
    # auto-approve. `list[str] | None` for the same reason as `extensions`.
    auto_approve_default: list[str] | None = None

    # Generic OIDC login (tret/api/oidc.py) via authlib — deliberately never an
    # Auth0 SDK, so any spec-compliant issuer works (Auth0, Okta, Keycloak,
    # Google...). The router mounts only when this is set (main.py); every
    # self-hosted deployment leaves it blank and gets exactly today's
    # password-only login.
    oidc_issuer: str = ""  # e.g. your-tenant.us.auth0.com — scheme optional
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    # The callback URL tret registers with the IdP, e.g.
    # https://tret.example.com/api/auth/oidc/callback. Preferred over
    # deriving one from the incoming request: tret does not trust
    # X-Forwarded-Proto any more than api/auth.py's login limiter trusts
    # X-Forwarded-For, so behind Fly's TLS-terminating proxy `request.url`
    # alone reports `http://` and the IdP will refuse a redirect_uri mismatch.
    # Left blank, tret falls back to a same-origin guess from the request —
    # fine for a bare local/dev OIDC setup, wrong behind any real proxy.
    oidc_redirect_url: str = ""
    # Where the browser lands after logout, once tret's own session cookie is
    # already cleared. Verbatim if set. Left blank in `oidc` mode, tret builds
    # Auth0's own non-standard `/v2/logout` URL as a convenience fallback (see
    # api/auth.py::_oidc_logout_url) — there is no OIDC-standard end-session
    # endpoint to fall back to, so any other IdP must set this explicitly.
    oidc_logout_url: str = ""
    # Allowlist for who a fresh OIDC sign-in may JIT-provision an account
    # for (services/identity.py::match_or_provision) — comma-separated
    # domains ("kithailab.com,example.org"), matched against the part of the
    # verified email after "@". Empty (the default) means no domain
    # restriction of its own; self-host still falls back to requiring an
    # invitation in that case (see match_or_provision's own docstring) —
    # this is the operator-facing knob for a multi-tenant deployment (or a
    # self-host one) that wants to say "anyone at these domains", instead.
    # Checked before every JIT-provision, never before matching an sub/email
    # already on file — an existing linked account must keep signing in even
    # if this list changes later. Only a verified email counts: an IdP that
    # omits `email_verified` (Microsoft Entra ID tokens do) gets no
    # JIT-provisioning under an allowlist.
    oidc_allowed_email_domains: list[str] | None = None

    # ── OIDC bearer tokens (api/oidc_bearer.py) ───────────────────────────────
    # A second, opt-in way into the API alongside the `tret_session` cookie: an
    # already-signed-in caller's OIDC access token, presented as `Authorization:
    # Bearer <jwt>`, for a non-interactive client (e.g. an external admin
    # console) acting on that human's behalf. This is the "API Identifier" an
    # access token's `aud` must carry — an id_token's `aud` (checked against
    # `oidc_client_id` in api/oidc.py) is a different audience and a different
    # token, so this is deliberately its own setting rather than reusing that
    # one. EMPTY (the default) IS THE ENTIRE SWITCH: bearer verification is
    # skipped and any `Authorization` header is ignored, so every deployment
    # that doesn't set this is completely unaffected — see
    # `oidc_bearer.bearer_auth_enabled`.
    oidc_api_audience: str = ""
    # Name of the claim on a verified access token holding the caller's
    # roles, e.g. a namespaced `https://example.com/roles` (Auth0 access
    # tokens carry custom claims only under a namespaced URI). No vendor
    # default — a generic setting for a generic feature. Its value is
    # expected to be a list of strings; a single bare string is tolerated
    # too, since that's how a token with exactly one role is commonly shaped.
    oidc_roles_claim: str = ""
    # When non-empty, a bearer caller whose `oidc_roles_claim` value contains
    # this string is treated as an instance admin *for that request only* —
    # see `require_admin` in api/auth.py and oidc_bearer.py's module
    # docstring for why this never touches the database. Generic name, no
    # vendor default, same as the claim setting above.
    oidc_admin_role: str = ""
    # Which clients may mint a bearer token this API accepts, comma-separated
    # client ids. Checked against the token's `azp` claim (falling back to
    # `client_id` when `azp` is absent — not every IdP emits it). The
    # interactive login path (api/oidc.py) already pins an id_token's `azp`
    # to `oidc_client_id`; a bearer access token has no equivalent unless this
    # is set, so LEAVING THIS EMPTY MEANS TRUSTING EVERY CLIENT REGISTERED IN
    # THE TENANT: any application authorized for `oidc_api_audience` above,
    # not just the one tret expects, can mint a token this API will accept —
    # and if its holder carries `oidc_admin_role`, that token is instance-
    # admin. That is the decision an operator who leaves this blank is
    # making. No default client id is assumed even when `oidc_client_id` is
    # also set: the login client and the clients allowed to call the API on a
    # user's behalf are not the same thing by default.
    oidc_bearer_client_ids: str = ""

    @field_validator("oidc_allowed_email_domains", mode="before")
    @classmethod
    def _parse_oidc_allowed_email_domains(cls, value):
        """Comma-separated domains, same shape and same None/blank-means-
        empty handling as `extensions` above."""
        if value is None:
            return []
        if isinstance(value, str):
            return [d.strip().lower() for d in value.split(",") if d.strip()]
        return value

    # ── Microsoft Teams tab (api/teams_auth.py) ───────────────────────────────
    # tret can be embedded as a personal tab in Microsoft Teams. The tab signs
    # the user in silently with Teams SSO: the Teams client hands the page an
    # Entra ID token for the Teams app registration, and api/teams_auth.py
    # exchanges it for a short-lived tret session token. This is the Entra app
    # (client) id of that registration. EMPTY (the default) IS THE ENTIRE
    # SWITCH: the router is not mounted and a `tts_` bearer credential is
    # ignored, so a deployment that doesn't set it is unaffected — see
    # `teams_auth.teams_enabled`.
    teams_client_id: str = ""
    # The registration's Application ID URI (e.g.
    # `api://app.example.com/botid-<client id>`). Teams SSO tokens normally
    # carry the client id as `aud`, but an app registration on the v1 token
    # format carries this URI instead; when set it is accepted as a second
    # valid audience.
    teams_app_id_uri: str = ""
    # The delegated scope the token's `scp` claim must contain.
    teams_scope: str = "access_as_user"
    # Comma-separated Entra tenant GUIDs allowed to sign in. None/empty = any
    # tenant (the registration is multi-tenant; tokens still have to be linked
    # to an existing tret account, nothing is provisioned from a token).
    teams_allowed_tenants: list[str] | None = None
    # Comma-separated hosts allowed to embed tret in an iframe (the
    # `frame-ancestors` CSP source list; see main.py::build_security_headers).
    # None/empty = nobody (`frame-ancestors 'none'` plus `X-Frame-Options:
    # DENY`, the default). For Teams: `teams.microsoft.com,*.teams.microsoft.com,
    # *.cloud.microsoft` and friends.
    frame_ancestors: list[str] | None = None
    # Extra Entra client application ids (comma-separated GUIDs) whose tokens
    # the Teams exchange accepts, on top of the built-in Microsoft Teams /
    # Microsoft 365 / Outlook client ids (api/teams_auth.py::KNOWN_CLIENT_IDS).
    # Only needed for a Microsoft host app that is not in that list.
    teams_extra_client_ids: list[str] | None = None

    @field_validator("teams_allowed_tenants", "teams_extra_client_ids", mode="before")
    @classmethod
    def _parse_guid_list(cls, value, info):
        """Comma-separated GUIDs, lowercased; anything else is a configuration
        error rather than a silently ineffective allowlist."""
        if value is None:
            return []
        if isinstance(value, str):
            value = [t.strip().lower() for t in value.split(",") if t.strip()]
        for entry in value:
            if not _GUID_RE.fullmatch(str(entry)):
                raise ValueError(f"{info.field_name} entry {entry!r} is not a GUID")
        return value

    # ── Microsoft Teams bot: notifications and approval cards (tret/teams/) ───
    # The same Entra app as the tab (or its own) also registered as an Azure
    # Bot. ON only when the bot secret, the tab's client id AND `app_url` are all
    # set (`teams_auth.teams_bot_enabled`); with any of them empty no
    # `/api/teams/messages` route exists, no outbound call is made and no
    # notification sink is registered.
    teams_bot_secret: str = ""
    # The bot's Entra app (client) id. Empty = `teams_client_id`.
    teams_bot_app_id: str = ""
    # Tenant the bot's own token request goes to (a single-tenant bot's home
    # tenant). Empty = the literal `botframework.com` authority (legacy
    # multi-tenant bots).
    teams_bot_tenant_id: str = ""
    # The only hosts the bot may call or accept as an activity's `serviceUrl`.
    # Empty = the Teams public-cloud service.
    teams_bot_service_hosts: list[str] | None = Field(default=None, validate_default=True)
    # Development only: let the bot run with a non-https `TRET_APP_URL` on
    # localhost / 127.0.0.1 (compose passes a localhost default through, so the
    # URL alone cannot tell "left at the default" from "chosen").
    teams_bot_allow_local: bool = False
    # The conversational bot: a message to the bot in a one-to-one chat becomes a
    # turn in an ordinary tret chat session. Needs the bot itself enabled. Off:
    # a message gets the short notice reply.
    teams_bot_chat: bool = False
    # The "Send to tret" message action: on any Teams message, "..." > "Send to
    # tret" starts a tret session seeded with it; the answer arrives in the
    # person's one-to-one chat with the bot. Needs the bot AND `teams_bot_chat`.
    teams_bot_message_action: bool = False
    # Hosts (and their subdomains) a Teams file attachment may be downloaded from.
    # Empty = sharepoint.com.
    teams_file_hosts: list[str] | None = Field(default=None, validate_default=True)
    # The Teams app (manifest) id; builds deep links into the personal tab.
    teams_manifest_id: str = ""

    @field_validator("teams_bot_app_id", "teams_bot_tenant_id", "teams_manifest_id", mode="before")
    @classmethod
    def _parse_bot_guid(cls, value, info):
        value = (value or "").strip().lower() if isinstance(value, str) or value is None else value
        if value and not _GUID_RE.fullmatch(str(value)):
            raise ValueError(f"{info.field_name} {value!r} is not a GUID")
        return value

    @field_validator("teams_file_hosts", mode="before")
    @classmethod
    def _parse_file_hosts(cls, value):
        """Comma-separated plain hostnames; each is a trust decision about where
        a download may come from, so anything but a hostname is an error."""
        if value is None:
            value = []
        if isinstance(value, str):
            value = [h.strip().lower() for h in value.split(",") if h.strip()]
        for entry in value:
            if not isinstance(entry, str) or not _BOT_HOST_RE.fullmatch(entry):
                raise ValueError(f"teams_file_hosts entry {entry!r} is not a plain hostname")
        return value or ["sharepoint.com"]

    @field_validator("teams_bot_service_hosts", mode="before")
    @classmethod
    def _parse_bot_service_hosts(cls, value):
        """Comma-separated plain hostnames (no scheme, wildcard, port or path):
        each is a host the bot's bearer token may be sent to, so anything fancier
        is a configuration error rather than something to interpret."""
        if value is None:
            value = []
        if isinstance(value, str):
            value = [h.strip().lower() for h in value.split(",") if h.strip()]
        for entry in value:
            if not isinstance(entry, str) or not _BOT_HOST_RE.fullmatch(entry):
                raise ValueError(
                    f"teams_bot_service_hosts entry {entry!r} is not a plain hostname "
                    "(no scheme, wildcard, port or path)"
                )
        return value or ["smba.trafficmanager.net"]

    @field_validator("frame_ancestors", mode="before")
    @classmethod
    def _parse_frame_ancestors(cls, value):
        """Comma-separated CSP host sources, validated strictly.

        THIS VALUE IS WRITTEN INTO A RESPONSE HEADER (main.py's
        `Content-Security-Policy`), so this validator is the injection
        defence: a `;` would let a value append directives, a space would add
        sources, a quote would let it name `'none'`/`'self'`, and a bare `*`
        or an `http://` source would let any (or any plaintext) page frame
        tret. Only `[https://][*.]host.name[:port]` is accepted; everything
        else fails startup with a clear message instead of being sanitised
        into something the operator did not write.
        """
        if value is None:
            return []
        if isinstance(value, str):
            value = [h.strip().lower() for h in value.split(",") if h.strip()]
        for entry in value:
            if not isinstance(entry, str) or not _FRAME_ANCESTOR_RE.fullmatch(entry):
                raise ValueError(
                    f"frame_ancestors entry {entry!r} is not a valid host source: expected "
                    "comma-separated hosts like 'teams.microsoft.com', '*.teams.microsoft.com' or "
                    "'https://*.cloud.microsoft' (no bare '*', quotes, spaces, ';' or http://)"
                )
        return value

    @field_validator("auth_mode", mode="before")
    @classmethod
    def _known_auth_mode(cls, value):
        candidate = str(value if value is not None else "").strip().lower() or "standard"
        if candidate not in ("password", "oidc", "both"):
            raise ValueError(f"auth_mode must be one of password|oidc|both, got {value!r}")
        return candidate

    @field_validator("auto_approve_default", mode="before")
    @classmethod
    def _parse_auto_approve_default(cls, value):
        """Comma-separated categories; None/blank mean none. An unknown name is
        a boot-time error rather than a silently ignored typo, because a
        misspelt category would leave drafts waiting that the operator meant
        to have approved."""
        from tret.services.auto_approve import AUTO_APPROVE_CATEGORIES

        if value is None:
            return []
        if isinstance(value, str):
            value = [c.strip() for c in value.split(",") if c.strip()]
        unknown = [c for c in value if c not in AUTO_APPROVE_CATEGORIES]
        if unknown:
            raise ValueError(
                f"auto_approve_default has unknown categories {unknown!r}; "
                f"allowed: {', '.join(AUTO_APPROVE_CATEGORIES)}"
            )
        return list(dict.fromkeys(value))

    @field_validator("edition", mode="before")
    @classmethod
    def _known_edition(cls, value):
        candidate = str(value if value is not None else "").strip().lower() or "standard"
        if candidate not in ("standard", "cohort"):
            raise ValueError(f"edition must be one of standard|cohort, got {value!r}")
        return candidate

    # This deployment's own public base URL — the one place it has to be
    # written down for a link that is *emailed out* rather than followed by a
    # browser already on the site (an invite link, api/workspaces.py). Every
    # other cross-origin URL in the app (oidc_redirect_url, static asset URLs)
    # is either same-origin already or a destination tret is *reaching*, not
    # one it is *handing out* — this is the first setting that needs the
    # latter. e.g. https://cloud.tret.kithailab.com.
    app_url: str = "http://localhost:8000"

    # ── invite email (tret/services/mailer.py) ────────────────────────────────
    # off (default) | resend | smtp. Every self-hosted deployment ships off:
    # POST /api/workspaces/{id}/invites still works with nothing configured
    # here — it always returns the invite link itself, so copy-link never
    # depends on this.
    email_mode: str = "off"
    # Resend (https://resend.com): TRET_EMAIL_MODE=resend posts through
    # tret.net, same egress pattern as api/oidc.py — see mailer.py.
    resend_api_key: str = ""
    # The From address every invite email is sent as, either mode. Must be a
    # verified sending domain in Resend for `resend` mode; any address your
    # relay accepts for `smtp`.
    email_from: str = ""
    # Self-hosted SMTP relay. `smtp_tls` issues STARTTLS after connecting —
    # leave it on for any real relay; only a local/dev relay with no TLS
    # support needs it off.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_tls: bool = True
    # Comma-separated operator addresses told about every new sign-up (and, on
    # a billing extension, every payment) — tret/services/mailer.py's
    # `notify_operators_soon`. Empty (default) means off; needs email_mode on.
    operator_notify_to: str = ""

    @field_validator("email_mode", mode="before")
    @classmethod
    def _known_email_mode(cls, value):
        candidate = str(value if value is not None else "").strip().lower() or "standard"
        if candidate not in ("off", "resend", "smtp"):
            raise ValueError(f"email_mode must be one of off|resend|smtp, got {value!r}")
        return candidate

    # In-process extension modules (tret/engine/extensions.py), comma-separated
    # dotted module names, e.g. TRET_EXTENSIONS=tret_billing.extension. Each
    # module's `register(ext)` is called at boot with the shared ExtensionAPI.
    # Empty (the default, and what every open-source deployment ships) means
    # the extension seam is entirely inert: no router mounted, every pre-run
    # gate allowed, no post-run hook run.
    #
    # Typed `list[str] | None` rather than `list[str]` on purpose: pydantic-
    # settings tries to JSON-decode a non-optional complex field's env value and
    # treats a parse failure as fatal, which a plain comma-separated string
    # always is. The union form tolerates the failure and hands the raw string
    # to `_parse_extensions` below instead — the same reason `grid_factors`
    # above is `dict[str, GridFactor] | None` rather than plain `dict`.
    extensions: list[str] | None = None

    # First-boot admin bootstrap (used only if no users exist)
    admin_email: str = "admin@example.com"
    admin_password: str = DEFAULT_ADMIN_PASSWORD

    # Packs auto-installed at boot (colon-separated dirs)
    packs_dir: str = "../packs"

    # Whether every *new* workspace — self-host's boot-time Default workspace,
    # a multi-tenant JIT personal workspace (services/identity.py), or a Phase C
    # team workspace (api/workspaces.py) — gets every pack found in
    # TRET_PACKS_DIR installed. True (the default) is deliberate for every
    # deployment mode, multi-tenant included: a signup should land on a working
    # pack, not an empty shell. This is independent of `seed_demo_content`
    # (services/workspace.py), which is about *sample* content beyond the pack
    # (a "Sample Engagement" project name/description, the premium-tier Climate
    # Analyst harness) and still follows TRET_MULTI_TENANT by default. Set
    # false to ship every new workspace pack-less regardless of mode.
    seed_default_packs: bool = True

    # Base URL of the pack marketplace registry (a hosted deployment's `/api/marketplace`
    # API) that `GET/POST /api/packs/registry/*` (api/packs.py) proxy through
    # to for Find/Install — see that module's own note on the invariant this
    # protects: the RUN path (executing a task with an already-installed pack)
    # never reads this setting at all, only Find/Install/Submit do.
    #
    # OPT-IN, empty by default: unset, the registry client is disabled
    # entirely (those endpoints 503 rather than doing nothing quietly, and
    # the Find tab / update badges degrade to a friendly empty state) and
    # tret makes zero marketplace network calls — no installed-pack slug,
    # search query, or version check ever leaves the deployment. README's
    # "No telemetry unless an admin turns it on" would be false for a
    # self-hoster if this defaulted
    # to Kith's own registry, so it does not: an operator who wants Find/
    # Install sets `TRET_PACK_REGISTRY_URL` themselves, to Kith's registry
    # (https://cloud.tret.kithailab.com/api/marketplace) or a private mirror.
    # A hosted deployment's own configuration sets this for itself — the
    # hosted product opts in on its own behalf, self-host never opts in for
    # the operator.
    pack_registry_url: str = ""

    # ── outbound network (tret/net/) ─────────────────────────────────────────
    # Egress is five classes, not one boolean, because tret must reach an LLM
    # provider to do anything and "no internet" is a different deployment from
    # "no *research* internet". Every switch here narrows: `egress` is the master,
    # each class switch narrows it further, and the settings API can narrow again
    # at runtime but never widen. See tret/net/policy.py and docs/hardening.md §9.
    egress: str = "on"  # on | off — off is the air-gapped deployment (local models only)
    egress_provider: str = "on"  # LLM API calls
    egress_catalog: str = "on"  # OpenRouter model list, provider key validation
    # A self-hosted model server at TRET_LOCAL_BASE_URL. Deliberately NOT
    # narrowed by `egress` above: a call to a model server on your own network
    # never leaves the deployment, and an air-gapped tret that could not reach
    # one would do nothing at all. With TRET_EGRESS=off the local class instead
    # *requires* that host to resolve to a private address, so the exemption is
    # checked rather than taken on the word of a variable name.
    egress_local: str = "on"
    # Web search and page fetch. OFF by default: it is the only class whose
    # destination is chosen by a model, from text that may have come from an
    # uploaded document. `replay` serves fetches from snapshots already taken and
    # refuses new ones, which is how a benchmark or an audit re-runs offline.
    egress_research: str = "off"  # off | replay | on
    # Comma-separated hosts the research class may reach (subdomains included).
    # EMPTY MEANS THE PUBLIC WEB — a general web search cannot work against an
    # allowlist, and pretending otherwise would be worse than saying so. Set it
    # to turn research into a genuine allowlist. The configured search endpoint
    # does NOT need to be listed here — it rides its own `search` egress class
    # (tret/net/policy.py CLASS_SEARCH), not this one.
    egress_research_allow_hosts: str = ""
    egress_research_max_bytes: int = 2_000_000  # per fetched page
    egress_research_timeout_seconds: float = 20.0
    egress_research_max_fetches_per_run: int = 10
    # `web_search` is counted apart from fetches. A search result is only a
    # pointer, so a run that cannot fetch what it finds (the one host that serves
    # the PDF is off the allowlist, say) gets no closer to an answer by searching
    # again, yet nothing else stops it doing so until `max_iterations` — a watched
    # run spent 22 of its 24 iterations that way. The cap turns that loop into a
    # tool error that says to stop, and names any host the allowlist refused.
    egress_research_max_searches_per_run: int = 12
    # `capture_source` is collection work, not reading: it keeps the complete
    # original (an issuer's sustainability report runs to 15 MB) and refuses a file
    # over the limit rather than storing a truncated PDF that looks like the real
    # one and cannot be re-read. That is why it has its own, larger byte ceiling
    # instead of raising `egress_research_max_bytes`, which would let every
    # `fetch_url` page into the prompt-sized lane at 13x the weight. The default is
    # 60 MiB: issuer report sets and workbooks run well past the 25 MiB that
    # uploads (`MAX_DOCUMENT_BYTES`, services/documents.py) accept, so a capture
    # may be larger than an upload of the same file would be.
    egress_capture_max_bytes: int = 62_914_560  # per captured file (60 MiB)
    # When on, `capture_source` (and only it) may fetch originals from any public
    # https host: the research allowlist keeps governing `fetch_url` and
    # `web_search`. DNS/private-address, https-only, standard-port, byte-ceiling,
    # content-type and PDF-magic checks are unchanged. Captured bytes are stored
    # as untrusted documents: the model may read them with read_document, as
    # untrusted text under the unverified banner, and nothing in them becomes a
    # citable fact. Approvals gate packaging and writes.
    # `capture_filing` fetches one ESEF package (a ZIP holding the whole inline-XBRL
    # annual report) from filings.xbrl.org. Packages run 15-60 MB compressed, and
    # like `capture_source` a truncated copy is worse than none, so it has its own
    # ceiling (200 MiB) and refuses a package over it.
    esef_filing_max_bytes: int = 209_715_200
    # Characters of a filing's text kept in `Document.extracted_text` (whole units; the
    # rest are dropped and counted). Larger than the 2,000,000 of ordinary documents
    # because the sustainability statement sits late in a 300-700 page annual report;
    # retrieval raises its chunk ceiling for these documents to match.
    esef_filing_max_chars: int = 8_000_000
    egress_capture_any_public_host: bool = False
    # Its own per-run count for the same reason: captures are rare, deliberate and
    # large, so they must not spend (or be starved by) the fetch budget above.
    egress_capture_max_per_run: int = 40
    # Force every outbound request through one proxy. The app-level allowlist is
    # a deterrent; a proxy that the workload cannot bypass is a boundary.
    egress_proxy: str = ""  # e.g. http://egress-proxy.internal:3128

    # ── opt-in anonymous telemetry (tret/services/telemetry.py) ───────────────
    # admin (DEFAULT) | off | on. Off by default in effect: `admin` leaves the
    # decision to the instance admin (a DB toggle, itself default false), so a
    # fresh install makes zero telemetry requests and holds no instance id
    # until someone opts in from the UI or CLI. `off` locks it off — the DB
    # toggle is ignored, the UI control is disabled. `on` is for a headless
    # install: locked on, no admin has to visit a UI to opt in. Whatever this
    # says, `DO_NOT_TRACK` (read straight from `os.environ`, not a field here —
    # it is the ambient convention every tool checks the same way, not a knob
    # tret owns) and a registered `add_telemetry_override` (a hosting extension
    # forces this off unconditionally) both beat it. See docs/telemetry.md.
    telemetry: str = "admin"
    # Where a report is POSTed (tret.net's `telemetry` egress class). Blank
    # locks telemetry off — there is nowhere to send it — same as the class
    # itself being off. Repointing this at a fork's own collector also widens
    # that egress class's host allowlist to include the new host, alongside
    # the literal `telemetry.kithailab.com` (tret/net/policy.py).
    telemetry_url: str = "https://telemetry.kithailab.com/v1/report"

    @field_validator("telemetry", mode="before")
    @classmethod
    def _known_telemetry_mode(cls, value):
        candidate = str(value if value is not None else "").strip().lower() or "standard"
        if candidate not in ("admin", "off", "on"):
            raise ValueError(f"telemetry must be one of admin|off|on, got {value!r}")
        return candidate

    # Per-run budgets for the connected-source tools (engine/tools.py:
    # list_connected_sources / search_connected_files / read_connected_file),
    # which read live from a workspace's linked SharePoint/OneDrive
    # (services/connections.py). A separate budget from the research limits
    # above: a connected read goes through the workspace's own OAuth grant
    # rather than a URL a model chose off the open internet, but it is still an
    # unbounded resource a tool loop could hammer, so it gets the same per-run
    # ceiling treatment.
    connections_max_reads_per_run: int = 20
    connections_max_bytes_per_run: int = 100 * 1024 * 1024  # 100MB
    connections_max_searches_per_run: int = 30

    # Read-only Postgres / Supabase connections (services/database_connections.py,
    # api/database_connections.py): a workspace admin connects external databases
    # and runs get list_database_tables / describe_database_table /
    # query_database. `db_connect_allow_hosts` is a comma-separated suffix list: a
    # connection's host must equal or be a subdomain of one entry (label-boundary
    # match); `*` allows any PUBLIC host. Typed `list[str] | None` for the same
    # reason as `extensions` above (pydantic-settings JSON-decodes a plain list
    # field's env value); blank/None means the default, never "allow nothing" —
    # switch the feature off with TRET_DB_CONNECTIONS=false instead. Opt-in per
    # deployment: the default is off.
    db_connections: bool = False
    # Default None + validate_default: the validator below turns None/blank into
    # the Supabase suffixes, and compose can pass an empty value through.
    db_connect_allow_hosts: list[str] | None = Field(default=None, validate_default=True)
    db_query_timeout_seconds: int = 10
    db_query_max_rows: int = 200
    # Per-run ceiling on database tool calls (list/describe/query together),
    # spent before the call like the connected-source budgets above.
    db_max_queries_per_run: int = 30
    # PEM text of extra CA certificates trusted for database connections, in
    # addition to the system/certifi store (e.g. Supabase's project CA). A literal
    # `\n` in the value is read as a newline.
    db_connect_ca_pem: str | None = None
    # Only when true may a Supabase host whose certificate chain is not trusted
    # (never a hostname mismatch, never with sslmode=verify-ca/verify-full in the
    # DSN) fall back to an encrypted-but-unverified connection.
    db_connect_allow_unverified_tls: bool = False
    # Refuse (at create/test time) a role that is a superuser, bypasses RLS, can
    # create roles or databases, or is postgres/service_role/supabase_admin.
    db_connect_allow_privileged_roles: bool = False

    # Web search backend (tret/net/search/). Empty = no search: web_search is
    # registered but tells the model it is unconfigured, so a harness that lists
    # the tool still runs. `searxng` is the self-hosted option, which keeps the
    # query itself inside the deployment.
    search_provider: str = ""  # "" | brave | searxng
    search_api_key: str = ""  # Brave: the subscription token
    searxng_base_url: str = ""  # e.g. http://searxng.internal:8080

    # Deterministic method sandbox (tret/services/methods.py)
    # Linux + `unshare` only: run each method in an empty network namespace.
    # Logged-and-ignored elsewhere (e.g. macOS dev machines).
    methods_network_isolation: bool = True

    # Learning edition: the labelled, unvetted analysis lane (tret/services/analysis.py,
    # the `run_analysis` tool). Off by default; even when on it only exists in
    # workspaces whose edition resolves to "cohort". Model-written Python runs in a
    # stricter sandbox than a pack method and its figures can never back a verdict
    # (docs/trust-doctrine.md, "The Learning edition's labelled third lane").
    unvetted_analysis: bool = False
    # The lane's boundary is bubblewrap and it FAILS CLOSED without it. This is the
    # one explicit opt-out, for local development and tests only: the child then runs
    # as a plain process with no filesystem or network isolation. Never set it on a
    # server that holds other people's data.
    unvetted_analysis_allow_weak_sandbox: bool = False
    # Analyses running at once (each child may use 512 MB); callers wait up to 60 s.
    unvetted_analysis_max_concurrent: int = 2

    # Login rate limit. `login_max_attempts` is the per-(source, account) limit;
    # a second, account-wide bucket is allowed ACCOUNT_BURST_MULTIPLE times that,
    # so the limit survives a reverse proxy collapsing every peer into one
    # address. See tret/api/auth.py::_login_buckets.
    login_max_attempts: int = 10
    login_window_seconds: float = 300.0

    # Router
    router_model: str = "anthropic/claude-haiku-4-5"
    router_timeout_seconds: float = 10.0
    # Model-level circuit breaker (2026-09-11): gpt-5.6-luna was demoted by
    # priors for chat shapes but kept getting chosen for extraction/verdict
    # runs and failing there too (the Sept 11 S1) — priors are keyed per
    # (task_shape, objective, size_band), so a model failing at the endpoint
    # rather than the task never demoted itself across shapes. When a model's
    # last two runs within this many minutes both failed at iteration 0 with
    # a provider error, `router_llm.priors.OutcomePriors.cooldown_for`
    # excludes it from every shape and objective for this long — see
    # `router_llm.router._apply_cooldown`. 0 disables the check entirely.
    router_cooldown_minutes: float = 30.0
    # 2026-09-23: with `CANDIDATE_LIMIT` capped at 20 and 17 curated entries,
    # a newly-caught-up OpenRouter model (`providers.catalog.refresh_dynamic`)
    # essentially never sorted high enough to reach the router — see
    # `router_llm.router._candidates_with_fit`'s slot reservation. This many of
    # the 20 slots are reserved for uncurated models released within
    # `router_new_model_window_days`, so a new release becomes usable within a
    # day of shipping without a `models.yaml` edit. Uncurated models reach the
    # router ONLY through these seats or by having earned a track record (see
    # `_candidates_with_fit`); 0 disables the seats. Default raised 3 -> 6
    # (2026-11-06) once Tret Cloud started loading the live catalog.
    router_new_model_slots: int = 6

    @field_validator("router_new_model_slots", mode="after")
    @classmethod
    def _clamp_router_new_model_slots(cls, value: int) -> int:
        """Clamp to `[0, CANDIDATE_LIMIT // 2]` (10, `CANDIDATE_LIMIT` in
        `router_llm.router` is 20 — not imported here to avoid a cycle with
        that module's own `from tret.config import get_settings`).

        An operator-set value at or above `CANDIDATE_LIMIT` would let the new-
        model reservation crowd out every proven, evidence-led candidate
        instead of merely getting one uncurated release a fair chance at
        being seen — the failure mode this field exists to avoid, not
        reproduce at a different setting. `router_llm.router._reserve_new_
        model_slots` clamps identically at read time as a second line of
        defense for a `Settings`-like object built without this validator.
        """
        return max(0, min(value, 10))
    # How recent "new" means for the reservation above (and for the "NEW,
    # unreviewed" marker in the router prompt, `router_llm.prompts`) — a model
    # counts as new if the first day of its `released` (YYYY-MM) month is
    # within this many days of today. An unknown `released` is never new.
    router_new_model_window_days: int = 120
    # Open-weights policy default (`model_policy.open_weights` overrides it per
    # harness): "prefer" orders open-weight models ahead of closed ones (evidence
    # still leads), "require" excludes closed ones, "any" ignores weights.
    router_open_weights: str = "prefer"

    @field_validator("router_open_weights", mode="before")
    @classmethod
    def _validate_router_open_weights(cls, value):
        text = str(value if value is not None else "").strip().lower()
        if text not in ("prefer", "require", "any"):
            raise ValueError(f"router_open_weights must be one of prefer|require|any, got {value!r}")
        return text

    # Per-workspace learning from batch families (E4b): "gated" (default) lets a
    # family's own evidence (outcomes blended with the evaluator's scores) steer
    # routing for that family's runs only once human spot checks agree with the
    # judge (`router_family_gate_min_checks` reviewed rows at
    # `router_family_gate_min_agreement`); "off" never reads family evidence and
    # leaves every routing decision exactly as it was before.
    router_family_priors: Literal["gated", "off"] = "gated"
    router_family_gate_min_checks: int = 15
    router_family_gate_min_agreement: float = 0.8

    # Per-agent scored ranking (docs/architecture.md, "Per-agent routing record").
    # "off" is today's behaviour; "shadow" records beside each routing decision
    # what the scored ranking would have picked and never changes the model that runs;
    # "live" does the same and also routes an agent whose policy sets
    # `adaptive.ranking: scored` by the scored ranking, with no router call.
    router_agent_scoring: Literal["off", "shadow", "live"] = "off"

    @field_validator("router_agent_scoring", mode="before")
    @classmethod
    def _validate_router_agent_scoring(cls, value):
        text = str(value if value is not None else "").strip().lower()
        if text not in ("off", "shadow", "live"):
            raise ValueError(f"router_agent_scoring must be off|shadow|live, got {value!r}")
        return text

    @field_validator("router_family_priors", mode="before")
    @classmethod
    def _validate_router_family_priors(cls, value):
        text = str(value if value is not None else "").strip().lower()
        if text not in ("gated", "off"):
            raise ValueError(f"router_family_priors must be gated|off, got {value!r}")
        return text

    @field_validator("router_family_gate_min_checks")
    @classmethod
    def _validate_family_gate_checks(cls, value):
        if value < 1:
            raise ValueError("router_family_gate_min_checks must be >= 1")
        return value

    @field_validator("router_family_gate_min_agreement")
    @classmethod
    def _validate_family_gate_agreement(cls, value):
        if not 0 < value <= 1:
            raise ValueError("router_family_gate_min_agreement must be in (0, 1]")
        return value

    # Headless CLI ledger (`tret run`, tret/local_run.py). One JSON line is
    # appended here per run: what it cost, what it's estimated to have emitted,
    # which model, which ledger id. Empty means the default, ~/.tret/ledger.jsonl
    # — not written here as a literal default because it must expand the
    # *invoking user's* home directory, not one baked in at import time.
    ledger_path: str = ""

    # ── ecological / emissions accounting (tret/services/emissions.py) ────────
    # Every figure below is an estimate, calibrated against published data where
    # published data exists. Read docs/emissions-methodology.md before quoting
    # anything derived from them; none of it is metered and none of it is
    # audit-grade. Each default's source, date and uncertainty is recorded on
    # every run in `energy_accounting["factors"]`.
    #
    # Every field below is also the bottom rung — `global_default` / `env` — of a
    # taller ladder: `tret/services/emission_factors.py` layers a per-run
    # override, a per-workspace one and a "managed" one (an extension supplies
    # this, e.g. a hosting extension) on top of these settings, most specific first
    # (`run_override > harness > workspace > managed > env > dataset >
    # global_default`; `dataset` is the grid factor's bundled zone table, see
    # tret/services/grid_zones.py),
    # resolved per factor rather than per document. `energy_accounting()` still
    # reads a `Settings` instance exactly as before when nothing above it is in
    # play; nothing here changes on its own. See "Configuration layers" in
    # docs/emissions-methodology.md.
    #
    # Grams of CO2e per kWh of electricity, used to turn a run's estimated energy
    # into an estimated carbon figure. 458.49 is the pinned Ember World 2025
    # lifecycle GHG100 electricity-intensity record. Set your
    # own region's or supplier's figure for a less wrong number — eGRID
    # subregions span more than 10x.
    grid_co2e_g_per_kwh: float = 458.49
    # GHG Protocol Scope 2 basis of the factor above: location_based (the
    # physical grid that served the load), market_based (contractual renewable
    # claims — PPAs, RECs, GOs), or unspecified. The two are not interchangeable
    # and must never be summed, so the label is recorded per run. The shipped
    # default is an Ember production-mix physical-grid average, hence location_based.
    grid_co2e_basis: str = "location_based"
    # Per-provider / per-deployment grid factors, as JSON keyed by tret provider
    # name (local | anthropic | kimi | openrouter):
    #
    #   TRET_GRID_FACTORS='{"local":{"g_per_kwh":42,"basis":"location_based",
    #                                 "label":"Ontario grid, IESO 2024"},
    #                        "anthropic":{"g_per_kwh":120,"basis":"market_based",
    #                                     "label":"provider PPA disclosure"}}'
    #
    # This is CONFIGURATION, never inference. tret does not and will not derive a
    # region from an IP address: for a cloud API call the caller's location says
    # nothing about which data centre served the request, providers do not
    # disclose the serving region, and OpenRouter routes to whichever upstream has
    # capacity. Location is knowable only when the operator knows it — they
    # self-host in a known place, or they pin a provider to a region — so it comes
    # from them. No network call is involved either way.
    #
    # Precedence: this map (by provider) → local_grid_* below when the run is
    # self-hosted → grid_co2e_g_per_kwh. Every run records which of the three
    # applied. An unrecognised provider name warns at startup and is kept; an
    # unknown key *inside* an entry is a hard error (see GridFactor).
    grid_factors: dict[str, GridFactor] | None = None
    # LEGACY, and kept working exactly as it always has: an optional separate
    # factor for self-hosted (local) inference, where the operator buys the power
    # and may have a site- or market-based figure (a supplier mix, a PPA, on-site
    # solar). None falls back to grid_co2e_g_per_kwh. This is the factor that
    # lands in Scope 2. Superseded by grid_factors["local"], which is strictly
    # more expressive (it carries a label); prefer that in new configuration.
    local_grid_co2e_g_per_kwh: float | None = None
    # Basis of the local factor above. Defaults to unspecified because tret
    # cannot know what an operator's own number represents — say which it is.
    local_grid_co2e_basis: str = "unspecified"
    # Power Usage Effectiveness: total facility energy / IT-load energy.
    # 1.2 for hyperscaler cloud sits *above* every self-report (Google 1.09 in
    # its 2025 Environmental Report, AWS 1.15, Microsoft 1.16 FY2024) and well
    # below the 1.56 industry average, i.e. deliberately conservative for a
    # facility tret cannot see.
    datacenter_pue: float = 1.2
    # PUE for a self-hosted workstation. A desktop has almost no facility
    # overhead — 1.05 covers fans and a share of room cooling.
    local_pue: float = 1.05
    # PUE for self-hosted inference in a real machine room: 1.56, the Uptime
    # Institute 2024 Global Data Center Survey industry average across 879
    # operators. An on-prem facility is a small data centre and must not borrow
    # a hyperscaler's number.
    onprem_pue: float = 1.56
    # Which of the two figures above self-hosted runs use: workstation |
    # onprem_datacenter. Anything else falls back to workstation.
    local_deployment_profile: str = "workstation"
    # Amortized embodied (manufacturing) carbon per local run, in grams —
    # GHG Protocol Scope 3 Cat. 2, capital goods. Default 0 means "not counted",
    # which *understates* self-hosted inference: set it from your own hardware's
    # embodied footprint divided by its expected lifetime run count
    # (tret.services.emissions.amortized_embodied_g_per_run computes one from
    # cited constants).
    embodied_g_per_run: float = 0.0
    # Multiplicative uncertainty band around every reported figure: low =
    # central/2.5, high = central x 2.5. A JUDGMENT BAND matching field practice
    # (Green Algorithms claims order-of-magnitude correctness; Boavizta states
    # 30–50%; spec-based estimation validates at -40%/+40%), never a confidence
    # interval and never a standard deviation. Values below 1 are clamped to 1.
    uncertainty_band_low: float = 2.5
    uncertainty_band_high: float = 2.5
    # Model id for the frontier-baseline counterfactual. Empty auto-selects the
    # highest-energy-class curated non-local model. The comparison is a
    # same-token efficiency indicator, never an offset or a reduction claim.
    emissions_baseline_model: str = ""
    # Water accounting (docs/water-methodology.md). All optional: unset, the
    # shipped constants in tret/data/water_factors.json apply. Consumption (not
    # withdrawal) litres per kWh. `site_wue` is cooling water per IT kWh;
    # `grid` is generation water per facility kWh; the band is a judgment band
    # (central x low .. central x high), never a confidence interval.
    water_site_wue_l_per_kwh: float | None = None
    # Cooling water of a local (workstation / on-prem) deployment; the cloud
    # figure above never applies to local runs. Unset = 0, like the local PUE.
    water_local_site_wue_l_per_kwh: float | None = None
    water_grid_l_per_kwh: float | None = None
    water_band_low: float | None = None
    water_band_high: float | None = None

    # ── workspace connections (tret/services/connections.py, tret/api/connections.py) ──
    # OAuth client credentials for the two Phase 0 providers (services/connections.py's
    # provider keys, exactly: "gdrive", "m365"). All optional, all blank by default —
    # every self-hosted deployment ships with connections entirely unconfigured, and
    # `GET /api/connections/providers` reports each as `configured: false` until either
    # these are set or an extension supplies a client via `ext.add_oauth_client_provider`
    # (a hosting extension does this for the hosted product; see engine/extensions.py). Env
    # always wins over the extension hook, same precedence as the provider API keys
    # above.
    gdrive_client_id: str = ""
    gdrive_client_secret: str = ""
    m365_client_id: str = ""
    m365_client_secret: str = ""
    # Google Picker developer key + Cloud project number — handed to the frontend
    # picker verbatim via `GET /api/connections/providers` (never proxied through
    # this backend; the browser talks to Google's picker JS directly). Blank means
    # the gdrive provider's `picker` field is omitted even if a client is configured,
    # so "connect works" and "the in-app picker works" can be set up independently.
    gdrive_picker_api_key: str = ""
    gdrive_app_id: str = ""

    # Providers — keys may also be set per-workspace via the settings UI.
    # Env always wins over DB-stored credentials.
    anthropic_api_key: str = ""
    moonshot_api_key: str = ""
    openrouter_api_key: str = ""

    # Optional dynamic OpenRouter catalog fetch (static models.yaml always wins)
    # The fetch runs only when this is true AND either a global OpenRouter key is
    # set or `openrouter_catalog_public_fetch` is true (a self-hosted install with
    # no key makes no call to openrouter.ai). Routing to a fetched model still
    # needs an OpenRouter key (global, or the workspace's own).
    openrouter_catalog: bool = True
    # Allow the keyless fetch of the public model list. Off by default so an
    # install without an OpenRouter key never contacts openrouter.ai; Tret Cloud
    # (per-workspace keys only) turns it on.
    openrouter_catalog_public_fetch: bool = False
    # How long the fetched catalog (and ZDR endpoint list) is reused; clamped >= 300.
    openrouter_catalog_ttl_seconds: int = 21600

    @field_validator("openrouter_catalog_ttl_seconds", mode="after")
    @classmethod
    def _clamp_openrouter_catalog_ttl(cls, value: int) -> int:
        return max(300, value)

    openrouter_referer: str = "https://github.com/kith-ai-lab/tret"
    openrouter_title: str = "tret"
    # Provider-selection preferences (see `OpenRouterProvider._provider_body`) —
    # a raw JSON object accepting OpenRouter's `provider` fields: order, ignore,
    # only, quantizations, data_collection, zdr, sort, require_parameters.
    # Unset or blank resolves to `OPENROUTER_DEFAULT_PROVIDER_PREFS` (ZDR-only
    # routing, no data collection, Moonshot ignored — see that constant for the
    # reason); any explicit JSON object replaces the default verbatim, so `{}`
    # sends no `provider` object beyond the router's evidence-driven `ignore`
    # list. `validate_default=True` is what makes the unset case run the
    # validator below (pydantic otherwise skips validators on defaults).
    # `require_parameters` is opt-in since 2026-09-11: sent by default it made
    # OpenRouter reject every tool-calling run on the OpenAI models. Gates
    # every OpenRouter call this deployment makes, so malformed JSON is
    # warned about and treated as unset (the safe default) rather than refusing
    # to boot.
    openrouter_provider_prefs: dict | None = Field(default=None, validate_default=True)

    # Local model server (Ollama, LM Studio, vLLM, llama.cpp server — anything
    # exposing an OpenAI-compat /v1). Enabled iff local_base_url is set; no API
    # key is required (has_key treats the configured base_url as the credential).
    local_base_url: str = ""  # e.g. http://localhost:11434/v1 for Ollama
    local_api_key: str = ""  # most local servers ignore this
    local_display_name: str = "Local"
    local_probe_tools: bool = True  # probe each discovered model for real tool support

    # Measured energy for a local model segment (tret/services/energy_meter.py,
    # engine/harness.py). off (default) keeps today's behaviour — every local
    # run priced from the per-token estimate, same as a cloud run. nvidia_smi
    # samples `nvidia-smi --query-gpu=power.draw` on an interval and integrates
    # it into Wh for the run's own `energy_wh`, replacing the estimate exactly
    # as `energy_accounting(measured_energy_wh=...)` always has. It reports
    # GPU-board power, not complete host or per-process power, so on a box running anything
    # else besides the one model server it OVERSTATES this run's own share —
    # every reading is recorded `shared_device: true` and carries the
    # `shared_device_measurement` caveat because of it. Ollama running inside
    # Docker needs the NVIDIA Container Toolkit runtime for nvidia-smi to see
    # the GPU at all; without it (or on a CPU-only box) this degrades to the
    # per-token estimate, logged once, never a failed run. macOS is NOT
    # supported here — `powermetrics` needs sudo, which a server process has
    # no business asking for — meter externally instead and pass the reading
    # through `Router.run`/`arun(measured_energy_wh=...)` or `tret run
    # --measured-wh`, declaring its boundary. nvml uses an optional cumulative
    # GPU counter, with sampled fallback for unsupported initial counters.
    local_energy_meter: str = "off"  # off | nvidia_smi | nvml
    # Sampling interval for nvidia_smi, in seconds. Clamped to a 0.2s floor —
    # see MIN_INTERVAL_S in energy_meter.py for why.
    local_energy_meter_interval_s: float = 1.0
    # Restrict nvidia_smi to one accelerator's power draw rather than summing
    # every GPU the host reports — set this on a shared multi-GPU box where
    # only one card serves this deployment's model.
    local_energy_meter_gpu_index: int | None = None

    @field_validator(
        "egress", "egress_provider", "egress_catalog", "egress_local", "egress_research", mode="before"
    )
    @classmethod
    def _egress_mode(cls, value):
        """Normalize an egress switch, and refuse a spelling with no meaning.

        A typo in a kill switch is the one config error that must not fail quiet:
        `TRET_EGRESS_RESEARCH=of` reading as "off" happens to be safe, while
        `TRET_EGRESS=of` reading as "off" takes the whole deployment down for a
        reason nobody can see. Both fail at boot instead.
        """
        candidate = str(value if value is not None else "").strip().lower()
        candidate = _EGRESS_ALIASES.get(candidate, candidate)
        if candidate not in EGRESS_MODES:
            raise ValueError(
                f"must be one of {', '.join(EGRESS_MODES)} (got {value!r}). "
                "`replay` is meaningful only for TRET_EGRESS_RESEARCH."
            )
        return candidate

    @field_validator("db_connect_allow_hosts", mode="before")
    @classmethod
    def _parse_db_connect_allow_hosts(cls, value):
        """Comma-separated host suffixes, lower-cased. None or blank falls back
        to the default (Supabase) rather than to an empty list."""
        default = ["supabase.co", "pooler.supabase.com"]
        if value is None:
            return default
        if isinstance(value, str):
            parsed = [h.strip().lower() for h in value.split(",") if h.strip()]
            return parsed or default
        return value

    @field_validator("extensions", mode="before")
    @classmethod
    def _parse_extensions(cls, value):
        """Comma-separated module names, matching `egress_research_allow_hosts`
        rather than JSON — there is no nesting here to justify JSON's
        punctuation.

        None (unset) and a blank string both mean "no extensions", not a parse
        error: a blank `${TRET_EXTENSIONS:-}` interpolation in docker-compose.yml
        for an operator who never set the var must boot exactly like the var
        being absent altogether.
        """
        if value is None:
            return []
        if isinstance(value, str):
            return [name.strip() for name in value.split(",") if name.strip()]
        return value

    @field_validator(
        "local_grid_co2e_g_per_kwh", "local_energy_meter_gpu_index",
        "water_site_wue_l_per_kwh", "water_local_site_wue_l_per_kwh",
        "water_grid_l_per_kwh", "water_band_low", "water_band_high",
        mode="before",
    )
    @classmethod
    def _blank_means_unset(cls, value):
        """An empty value means "not set" — fall back to the field's own default
        (grid_co2e_g_per_kwh for the grid factor; every GPU summed for the meter's
        `gpu_index`).

        Environment variables have no way to say None: a blank line in .env, or a
        `${VAR:-}` interpolation in docker-compose.yml for a knob the operator
        never set, both arrive as "". Without this, that empty string is a float
        (or int) parse error and the backend refuses to boot — and hardcoding a
        number in compose instead would silently break the documented fallback
        (local inference would keep reporting 400 g/kWh after the operator set
        their own `TRET_GRID_CO2E_G_PER_KWH`).
        """
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("openrouter_provider_prefs", mode="before")
    @classmethod
    def _parse_openrouter_provider_prefs(cls, value):
        """Blank means "not set" and resolves to the shipped default.

        Malformed JSON is warned about and also falls back to the default —
        the safe behaviour is the default now, so a typo must not silently
        widen routing. Deliberately softer than `_parse_grid_factors`: that
        field is read once at startup and a typo there is worth refusing to
        boot over, but this one gates every OpenRouter call the deployment
        ever makes — failing to boot because an operator fat-fingered a
        provider-routing hint would be a worse outage than the default
        applying. An explicit object (including `{}`) replaces the default
        verbatim. Always returns a fresh dict.
        """
        if value is None:
            return cls._coerce_provider_prefs_lists(default_openrouter_provider_prefs())
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return cls._coerce_provider_prefs_lists(default_openrouter_provider_prefs())
            try:
                value = json.loads(text)
            except ValueError:
                log.warning(
                    "TRET_OPENROUTER_PROVIDER_PREFS is not valid JSON; using the default "
                    "provider preferences. "
                    'Expected a JSON object, e.g. \'{"order": ["anthropic"]}\'.'
                )
                return cls._coerce_provider_prefs_lists(default_openrouter_provider_prefs())
        if not isinstance(value, dict):
            log.warning(
                "TRET_OPENROUTER_PROVIDER_PREFS must be a JSON object, got %s; "
                "using the default provider preferences.",
                type(value).__name__,
            )
            return cls._coerce_provider_prefs_lists(default_openrouter_provider_prefs())
        return cls._coerce_provider_prefs_lists(value)

    @classmethod
    def _coerce_provider_prefs_lists(cls, value: dict) -> dict:
        """Normalize `ignore`, `only`, and `order` — see
        `_coerce_provider_prefs_list_field` for what "normalize" means and why
        it is needed at all.
        """
        for field_name in _PROVIDER_PREFS_LIST_FIELDS:
            value = cls._coerce_provider_prefs_list_field(value, field_name)
        return value

    @staticmethod
    def _coerce_provider_prefs_list_field(value: dict, field_name: str) -> dict:
        """Normalize one list-shaped `provider` field to a list of non-empty,
        stripped provider-slug strings.

        Each of `ignore`/`only`/`order` is a JSON array in OpenRouter's own
        API, but an operator writing `TRET_OPENROUTER_PROVIDER_PREFS` by hand
        naturally reaches for a bare string for a single entry — `{"ignore":
        "deepinfra"}`. Left as a string, `_provider_body`'s `set(... or [])`
        (for `ignore`) or OpenRouter's own array parsing (for `only`/`order`)
        would iterate its *characters* — for `ignore`, silently turning one
        provider name into a denylist of letters. A bare string becomes a
        one-element list; a list (or other iterable) keeps only its
        non-blank string entries — stripped, not just checked for
        non-blankness, so `" deepinfra "` reaches the wire as `"deepinfra"`
        rather than a slug OpenRouter has never heard of — warning about and
        dropping anything else (an int, `None`, a blank string) so one bad
        entry among several doesn't cost the whole preference; any other type
        for the field itself is dropped the same way. The field is omitted
        entirely, not sent as `[]`, once nothing valid is left — matching
        `_provider_body`'s own "no ignore key" convention, extended here to
        `only`/`order` for consistency.
        """
        if field_name not in value:
            return value
        raw = value[field_name]
        if isinstance(raw, str):
            cleaned = [raw.strip()] if raw.strip() else []
        elif isinstance(raw, (list, tuple, set)):
            cleaned = []
            for entry in raw:
                if isinstance(entry, str) and entry.strip():
                    cleaned.append(entry.strip())
                else:
                    log.warning(
                        "TRET_OPENROUTER_PROVIDER_PREFS.%s entry %r is not a non-empty "
                        "string; dropping it.",
                        field_name,
                        entry,
                    )
        else:
            log.warning(
                "TRET_OPENROUTER_PROVIDER_PREFS.%s must be a string or a list of strings, "
                "got %s; dropping it.",
                field_name,
                type(raw).__name__,
            )
            cleaned = []
        value = dict(value)
        if cleaned:
            value[field_name] = cleaned
        else:
            value.pop(field_name, None)
        return value

    @field_validator("grid_factors", mode="before")
    @classmethod
    def _parse_grid_factors(cls, value):
        """Blank means "not set"; a JSON object means one entry per provider.

        pydantic-settings decodes a complex field's env value as JSON before it
        reaches here, so a well-formed `TRET_GRID_FACTORS` arrives already
        parsed. What still arrives as a string is (a) a blank value — the same
        `${VAR:-}` case `_blank_means_unset` exists for, which must mean "not set"
        rather than a parse error, and (b) malformed JSON, which is reported as
        such instead of as pydantic's generic "not a valid dictionary".

        Provider names are lower-cased and stripped so `Anthropic` and
        ` anthropic ` are the same key the catalog uses. A name tret does not
        recognise is KEPT and warned about, not rejected: the catalog gains
        providers over time, and refusing to boot on a stale config would be a
        worse failure than an entry that lies dormant until its provider exists.
        """
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                value = json.loads(text)
            except ValueError as exc:
                raise ValueError(
                    "TRET_GRID_FACTORS must be a JSON object keyed by provider name, e.g. "
                    '\'{"local":{"g_per_kwh":42,"basis":"location_based"}}\' — '
                    f"could not parse it as JSON: {exc}"
                ) from exc
        if not isinstance(value, dict):
            raise ValueError(
                "TRET_GRID_FACTORS must be a JSON object keyed by provider name "
                f"(local | anthropic | kimi | openrouter), got {type(value).__name__}"
            )
        entries: dict = {}
        for key, entry in value.items():
            provider = str(key).strip().lower()
            if not provider:
                raise ValueError("TRET_GRID_FACTORS contains an empty provider name")
            if provider in entries:
                raise ValueError(
                    f"TRET_GRID_FACTORS names provider {provider!r} more than once"
                )
            entries[provider] = entry
        unknown = sorted(set(entries) - set(GRID_FACTOR_PROVIDERS))
        if unknown:
            log.warning(
                "TRET_GRID_FACTORS names provider(s) tret does not recognise: %s. "
                "Known providers: %s. The entries are kept and will apply if the catalog "
                "gains those providers, so check for a typo — until then those factors "
                "are never used and runs fall back to TRET_GRID_CO2E_G_PER_KWH.",
                ", ".join(unknown),
                ", ".join(GRID_FACTOR_PROVIDERS),
            )
        return entries


@lru_cache
def get_settings() -> Settings:
    return Settings()


def eval_workspace_allowed(workspace_id) -> bool:
    """True when `workspace_id` may use the evaluation HTTP surfaces: the `eval_workspaces` list is empty
    (every workspace) or names it. Entries are full UUIDs, compared case-insensitively and without dashes."""
    raw = (getattr(get_settings(), "eval_workspaces", "") or "").strip()
    if not raw:
        return True
    norm = lambda v: str(v).strip().lower().replace("-", "")  # noqa: E731
    return norm(workspace_id) in {norm(x) for x in raw.split(",") if x.strip()}


class InsecureConfigError(RuntimeError):
    """Raised at startup when environment=production but dev defaults are in use."""


def is_production(settings: Settings | None = None) -> bool:
    s = settings or get_settings()
    return s.environment.strip().lower() in ("production", "prod")


def production_config_problems(settings: Settings | None = None) -> tuple[list[str], list[str]]:
    """(fatal, warnings) for a production deployment. Empty for non-production."""
    s = settings or get_settings()
    if not is_production(s):
        return [], []
    fatal: list[str] = []
    warnings: list[str] = []
    if s.secret_key == DEFAULT_SECRET_KEY or not s.secret_key.strip():
        fatal.append(
            "TRET_SECRET_KEY is still the shipped default. Sessions would be forgeable and "
            'stored provider keys trivially decryptable. Generate one: python -c "import '
            'secrets; print(secrets.token_urlsafe(32))"'
        )
    if s.admin_password == DEFAULT_ADMIN_PASSWORD:
        fatal.append(
            "TRET_ADMIN_PASSWORD is still the shipped default ('tret-admin'). Set a strong "
            "password before first boot (it seeds the admin user)."
        )
    if s.egress_research == "on" and not s.egress_research_allow_hosts.strip():
        warnings.append(
            "TRET_EGRESS_RESEARCH=on with an empty TRET_EGRESS_RESEARCH_ALLOW_HOSTS: the "
            "agent may fetch any public URL, including URLs it read out of an uploaded "
            "document. Set an allowlist, or put an egress proxy in front (TRET_EGRESS_PROXY) "
            "— docs/hardening.md §9."
        )
    if s.egress_research == "on" and s.egress_capture_any_public_host:
        warnings.append(
            "capture_source may fetch originals from any public host "
            "(TRET_EGRESS_CAPTURE_ANY_PUBLIC_HOST=on); fetch_url and web_search remain "
            "allowlisted."
        )
    if s.egress_research != "off" and not (s.search_provider or "").strip():
        warnings.append(
            "TRET_EGRESS_RESEARCH is enabled but TRET_SEARCH_PROVIDER is empty: fetch_url "
            "works, web_search will tell the model it is unconfigured."
        )
    if not s.cookie_secure:
        warnings.append(
            "TRET_COOKIE_SECURE is false in production: the session cookie will be sent over "
            "plain HTTP. Terminate TLS in front of tret and set TRET_COOKIE_SECURE=true."
        )
    return fatal, warnings


def enforce_production_safety(settings: Settings | None = None, log=None) -> None:
    """Refuse to boot a production deployment that still carries dev defaults."""
    fatal, warnings = production_config_problems(settings)
    for warning in warnings:
        if log is not None:
            log.warning("INSECURE CONFIG: %s", warning)
    if fatal:
        raise InsecureConfigError(
            "Refusing to start with TRET_ENVIRONMENT=production:\n  - "
            + "\n  - ".join(fatal)
            + "\nSee docs/hardening.md."
        )
