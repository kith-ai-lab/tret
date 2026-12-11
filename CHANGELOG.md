# Changelog

All notable changes to tret are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). Until 1.0, minor releases may
include breaking changes; [docs/upgrading.md](docs/upgrading.md) covers every
one that needs action on an existing install.

## [Unreleased]

### Security

- **Pack manifest paths are confined to the pack.** `doctrine`, `output_schema`, dataset `file`
  and method `entrypoint` paths must resolve (symlinks included) to a regular file inside the
  pack directory. They are checked at install and again by every reader, so a pack row stored
  earlier cannot serve a file from outside it. Before, a pack could name `/proc/self/environ`
  and the pack viewer returned its contents.
- **Method packs uploaded as an archive need the instance admin** (403 otherwise). Marketplace
  installs allow methods only for versions the registry reports as listed or delisted. The pack
  builder's test install refuses methods, and `POST /api/packs/validate` is instance-admin only.
- **OIDC domain allowlist requires `email_verified`.** With `TRET_OIDC_ALLOWED_EMAIL_DOMAINS`
  set, an unverified email at an allowed domain is no longer JIT-provisioned.
- **Docker install is loopback-only, with generated credentials.** `docker-compose.yml` publishes
  8000 and 5180 on `127.0.0.1`. The installers write a random secret key and admin password into
  a new `.env`, print the password, and warn when an existing `.env` still holds the published
  defaults.
- **Zip-bomb guard checks real sizes.** `.docx` extraction now has the guard `.xlsx` and `.pptx`
  had, and every member is inflated in bounded chunks and refused if it produces more than its
  declared size. Before, an under-declared member passed the check and expanded inside the
  shared process. `.xlsx` dataset imports get the same guard, are refused as soon as they pass the row
  limit, and read rows at most 500 columns wide (a header wider than that is refused). Both
  `.xlsx` readers ignore a sheet's declared `<dimension>`, which used to pad every row to
  16,384 columns.

- **M365 read allowlist enforced when browsing and importing.** With a read allowlist set,
  `GET /api/connections/m365/browse` lists only allowed sites and drives and refuses any other
  `drive_id` (403), and importing from a drive outside the list is refused before anything is
  fetched. Runs already enforced it; the picker did not.
- **Google Drive picker token is approver-only.** `GET /api/connections/gdrive/token` returns a
  `drive.file` token that can modify or trash any file picked through the connected account, so
  it now needs the approver role; the "Google Drive" import item is disabled below approver.
- **Auto-approve needs an approver.** With auto-approve on (`connected_write`, `findings`,
  `draft_section`), a run started by an analyst now leaves a draft for an approver instead of
  approving in the analyst's name.
- **An unverified OIDC sign-up can no longer lock out an email's owner.** On a multi-tenant
  deployment, a verified sign-in now releases the email from an unverified, password-less
  account bound to another identity (it keeps its sign-in and data, under a
  `released-<id>@released.invalid` address) instead of refusing the owner with 409.
- **Login limiter counts attempts atomically, and password hashing runs off the event loop.**
  Parallel guesses beyond the limit are refused; argon2 no longer stalls other requests.
- **Research fetches connect to the address the guard vetted** (no second DNS lookup), with SNI
  and certificate checks against the hostname, on every redirect hop. Behind an egress proxy the
  proxy resolves names and must refuse private ranges itself.
- **`fetch_url` counts every attempt against the per-run cap**, failed and refused ones included,
  and egress audit rows record the length and a SHA-256 prefix of the query string (new nullable
  columns `egress_calls.query_length` and `query_sha256`; new migration). The raw query is never
  stored.

See docs/upgrading.md, [security fixes](docs/upgrading.md#2026-11-24--security-fixes) and
[access, sign-in and egress fixes](docs/upgrading.md#2026-11-24--access-sign-in-and-egress-fixes),
for what to check on an existing install.

### Added

- **Operator email on every new sign-up.** With `TRET_OPERATOR_NOTIFY_TO` set (comma-separated
  addresses) and email sending on, the operator gets one plain-text email for each account created
  through OIDC sign-in: email, name, sign-in method, workspace and time. Returning and email-linked
  users send nothing, and a failed send never fails the login. The mailer gains a generic
  `send_email` and `notify_operators_soon` that a billing extension can reuse.
- **"Create account" on the sign-in page.** When OIDC is configured the page offers "Create account"
  beside the sign-in button. It goes to the same login with `signup=1`, which becomes Auth0's
  `screen_hint=signup`. In the cohort edition the page shows only the two buttons ("Log in or
  create an account"). The password form, kept for the bootstrap admin, opens at
  `/login?password` and nothing links to it. Auth0's Classic login page opens on Sign Up only if
  its template sets Lock's `initialScreen` from `config.extraParams.screen_hint`.
- **Continue after the step limit.** A chat reply that stopped at its step limit offers Continue,
  which runs the same task again with its tools and the conversation so far (unlike the output-limit
  Continue, which has no tools). Two steps before the limit a chat run is told to write its answer
  and draft the deliverable, and cohort autosave saves an out-of-steps reply's drafts.

- **A `calculate` tool makes totals traceable.** Plain arithmetic (`+ - * / **`, `sum`, `min`,
  `max`, `abs`, `round`, `mean`) on exact decimals, with no code execution. The number check
  accepts the result only when every operand is a figure already retrieved or given in the run
  (100, 1000, 1,000,000 and 1 to 12 may scale a figure), and only when the result depends on
  each of them, so a total can be stated with its working and an invented number cannot be passed
  through it. The tool is added to agents that have `measure_file`.
- **Live formulas in Excel files.** In a CSV passed to `convert_file`, a cell such as
  `=SUM(B2:B9)` becomes a formula when it uses only numbers, cells and ranges of the same sheet
  (inside Excel's grid, with a cap on range size), basic arithmetic and SUM, AVERAGE, MIN, MAX,
  COUNT, COUNTA, ROUND, ROUNDUP, ROUNDDOWN, ABS, IF, SUMPRODUCT or MEDIAN. Every other cell that
  starts with `=`, `+`, `-` or `@` is stored as text, as before.
- **Word, PowerPoint and Excel files from chat.** A new `convert_file` tool turns a file the agent
  drafted with `draft_file` into an Office file: Markdown to `.docx` or `.pptx` (a level 1 or 2
  heading starts each slide), CSV to `.xlsx` (one sheet, bold frozen header, clean numbers typed,
  leading-zero and long digit strings kept as text; a cell starting with `=`, `+`, `-` or `@` is
  stored as text, never a formula). The analysis sandbox is unchanged. The file shows under the
  reply with a Download button, saves to the session folder like any draft (as its own bytes, not
  text), and a re-conversion replaces the earlier file. Added to existing Chat Assistants.
- **Chat: files Tret drafts show under its reply.** Files written with `draft_file` used to stay
  out of sight. Each reply now lists them under "Files Tret drafted", with Open (HTML only in the
  sandboxed preview), Copy, Download, Save and Edit. `GET /api/chat/{id}` gives each assistant
  message `drafted_files`, and the new `GET /api/documents/{id}/content` returns a drafted file's
  bytes (generated documents only, always as an attachment, HTML as `text/plain`). `POST
  /api/chat/{id}/files` takes `document_id` to save a draft, and cohort autosave saves a reply's
  drafts too (unless that version is already saved or proposed). A second `create` with the same
  name now starts a new draft version and keeps the earlier one, instead of replacing it.
- **Chat: edit a file and save it as the next version.** An Edit button on file blocks and drafted
  files opens the text in an editor. "Save as new version" sends it with `content` (plus `fence` or
  `document_id`), approver role required, and it is always saved as the next `-vN`, never over the
  original. The finding and the audit file next to it say a member edited it (the audit's grounding
  is "not checked"). Later chat runs in that conversation are told which files the member edited
  and to start from that version; the file names in that note never count as number-check evidence.

- **"Send to tret" message action for Teams. Off by default.** With `TRET_TEAMS_BOT_MESSAGE_ACTION=true`
  (and the chat bot on), "..." > "Send to tret" on any Teams message opens a dialog; submitting starts
  a new tret session seeded with that message (quoted as material, not instructions), answered in the
  person's one-to-one chat with the bot and never in the source conversation. `build_package.py
  --message-action` adds it to the manifest. `start_chat_turn` gained an `on_created` hook so the bot
  records a run as started from Teams before it can settle.
- **Chat with the Teams bot. Off by default.** With `TRET_TEAMS_BOT_CHAT=true`, a linked person's
  message to the bot in a one-to-one chat becomes a turn in an ordinary tret chat session, and the
  reply is streamed back (commands `help`, `new`, `workspace`, `stop`; attached files become
  documents, from hosts in `TRET_TEAMS_FILE_HOSTS`). The chat routes' logic moved into shared
  functions (`create_chat_session`, `start_chat_turn`, `store_document_file`, `cancel_run_for`); the
  routes behave as before. One migration (`teams_conversations` gains workspace, session, active run).
  `build_package.py --chat` adds file support and the command list. See [docs/teams.md](docs/teams.md).
- **Teams notifications and approval cards. Off by default.** With an Azure Bot registered, tret
  sends approval requests, batch results and (optionally) chat run results as Adaptive Cards in a
  one-to-one Teams chat, and approvers can approve or reject from the card; their role is checked at
  click time and the decision is recorded as made from Teams. Cards carry titles, names, counts and
  links only. Five new settings, `TRET_TEAMS_BOT_SECRET` (empty keeps the bot and its
  `/api/teams/messages` route off), `TRET_TEAMS_BOT_APP_ID`, `TRET_TEAMS_BOT_TENANT_ID`,
  `TRET_TEAMS_BOT_SERVICE_HOSTS` and `TRET_TEAMS_MANIFEST_ID`; per-person switches in Settings; one
  migration (`teams_conversations`, `teams_cards`, `external_identities.notify_prefs`,
  `approvals.channel`). Core announces events through a new `services/notifications.py` seam that
  extensions can use with `add_notification_sink`. `build_package.py` gains `--bot-id` and
  `--manifest-id`. See [docs/teams.md](docs/teams.md).
- **tret as a Microsoft Teams tab, with Teams single sign-on. Off by default.** The tab is the normal
  web app in a frame. It trades a Microsoft Entra token for a 1-hour session token kept in memory,
  so no cookie is needed. tret creates no accounts from Teams: the first time, **Connect tret
  account** opens a popup where the person signs in to tret, then signs in with Microsoft, and tret
  binds that Microsoft tenant id and object id to the existing account. It can be disconnected in
  Settings. Six new settings, `TRET_TEAMS_CLIENT_ID` (empty keeps the feature and its
  `/api/auth/teams/*` routes off), `TRET_TEAMS_APP_ID_URI`, `TRET_TEAMS_SCOPE`,
  `TRET_TEAMS_ALLOWED_TENANTS`, `TRET_TEAMS_EXTRA_CLIENT_IDS` and `TRET_FRAME_ANCESTORS`.
  `integrations/teams/` holds the app manifest template, icons and a standard-library
  `build_package.py` that writes the upload zip, and [docs/teams.md](docs/teams.md) covers the
  setup. With `TRET_FRAME_ANCESTORS` unset, the default security headers (`X-Frame-Options: DENY`,
  `frame-ancestors 'none'`) are unchanged, and the findings HTML export now always sends
  `frame-ancestors 'none'`.
- **Cohort: web search in chat.** The cohort chat assistant gets `web_search` and `fetch_url`
  (cohort workspaces only, added once per workspace so an admin can remove them). The deployment
  egress switch and the `web_research` guardrail still decide whether they run. The standard
  chat assistant still has no web tools.
- **Save buttons on Markdown, CSV, JSON and text blocks** in chat replies (Copy, Download, Save to
  folder), and **Save all** when a reply holds several files. `POST .../files` takes a `fence`
  index for any fenced block; the extension and content type come from the fence language.
- **Cohort Footprint page** (`/footprint`): credits, energy, carbon and water for the workspace,
  by session, run and model, plus what each reply check found, in plain words. It replaces Runs,
  Analytics and Emissions in the cohort nav (their pages stay reachable by URL). Backed by
  `GET /api/footprint?days=`, workspace-scoped and capped.
- **New sessions start with your last folders.** A new session outside a group (or in a group
  with no folders) starts with the folders of your own most recent session. The start screen shows
  them and you can remove them; they pass the same connections check as folders you pick.
- **Cohort: accept a saved file as a source.** Files Tret saved are never evidence for the number
  check, so a later report could not use figures from an earlier one. A workspace approver can now
  mark a saved file "Use as a source" (`GET/POST/DELETE /api/accepted-files[/{finding_id}]`,
  cohort only for changes, with an accept/un-accept history); its figures then count as evidence
  in later sessions of that workspace.
- **Cohort: autosave with versions.** Every file in a cohort reply is saved to the session folder
  automatically as `<name>-vN` (never overwritten), through the same path as Save, when the sender
  may save (approver role) and the session has a folder; at most 10 files per reply. Manual saves
  in the cohort are versioned the same way. New member guardrail "Save files automatically" (on by
  default in the cohort).
- **Cohort chat screen:** a light progress line while Tret works ("Working · step N · credits so
  far", Stop, the steps in plain words), plain tool names, a compact reply footer (model, credits,
  CO₂e, Details) and a "Session summary" panel (credits and balance left, saving against a top
  model, emissions, energy, water, context used, files saved and read).
- **Chat runs know their model.** A short runtime note in the system prompt names the model
  answering, updated if the engine switches model mid-run, and is recorded in the context
  composition.

- **Triad mechanism for client drafts (experimental, off by default), PR 10 of the disclosure
  evaluation engine.** `tret.evaluation.triad` ranks one private draft module against two public peers
  at a time (A/B/C order random) through the tournament's frozen jury, never a pinned model, with
  company names and domains masked in all three texts. It refits the draft's rating with the peers'
  ratings held fixed (the tournament's Elo scale) and places the rating and its 90% interval in the
  pool's deciles or quintiles as a floor and ceiling band. Each triad is a billed `Run` through
  `execute_direct`, marked `_eval_triad`, and pauses rather than fails on a credit gate or provider
  outage. The runtime, draft intake and API live in Tret Cloud; core holds the mechanism and the
  **Drafts** section of the Evaluation page, which appears only where `/api/triad/drafts` answers.
  The firewall lint treats `triad` as Engine 1.
- **`TRET_EVAL_WORKSPACES`:** a comma-separated list of workspace ids that may use the evaluation
  features. Every evaluation route (tournaments, anchor sets, jury, credibility, divergence, report
  extractions and review, peer taxonomy) answers 404 for any other workspace. Empty means all.
- **Normaliser work queue (`TRET_DISCLOSURE_NORMALISER_WHERE=worker`).** `enqueue_normalise` queues a
  document's report and `tret disclosure normalise-worker` converts it on a separate machine. Claims use
  `FOR UPDATE SKIP LOCKED` with a claim token and heartbeat; a lost claim's result is discarded, a row
  that crashes the worker three times ends `failed`, a forced rerun never replaces a good report with a
  failure, and SIGTERM releases the row after a 20 s grace. With the normaliser off the worker idles
  instead of exiting. `source_kind="esef"` normalises an uploaded ESEF zip. `inline` (the default) keeps
  today's behaviour.
- **Single-report extraction:** `tret.evaluation.extract_one.extract_report` runs the Stage 2 extractor
  on one standalone report as a billed run, refuses batch reports and peer-pool members, allows one
  extraction per report at a time, and reports a shutdown-interrupted run as `interrupted` so it can be
  retried. Extractions without a batch target never enter a peer pool (before, one could push a real
  peer with the same text out of the pool).
- **Divergence and human spot checks (experimental, `TRET_EVAL_DIVERGENCE`, off by default), PR 9 of the
  disclosure evaluation engine.** Joins one completed credibility pass (Engine 2, whole report) with 1 to 4
  completed tournaments (Engine 1, modules) per report: the mean module decile against the Credibility Score,
  a quadrant per report, the Pearson r with a `parts_vs_whole` gate (trips outside 0.2 to 0.8; the briefing
  targets 0.4 to 0.6), and a reading list of the 10 biggest divergences. Each set samples 15 blind triads
  (rank three masked module extracts) and 10 critiques of whole-report reviews for a human to answer;
  agreement under 70% trips `spot_check_agreement` ("no client use"), and a tripped gate must be
  acknowledged with a note before the set is marked reviewed. Plain code over existing results: no model
  call, and the firewall lint keeps both engines from importing it. Spot checks are rows of their own
  `spot_checks` table, not `approvals` (an Engine 2 review has no finding or run). Migration
  `e3a9c5d1b784`; `/api/eval/divergence`; `tret eval divergence inputs|preview|create|show|reading-list|spot-checks`;
  settings `TRET_EVAL_DIVERGENCE*` and `TRET_EVAL_SPOT_CHECK_*`. The Engine 1 diagnostics now point
  `parts_vs_whole` and `score_clumping` to where they are computed. See
  [docs/disclosure-evaluation.md](docs/disclosure-evaluation.md).

- **Credibility, Engine 2 of the disclosure evaluation engine (experimental, `TRET_EVAL_CREDIBILITY`,
  off by default; needs `TRET_EVAL_JURY`), PR 8.** One whole report goes to one model call with a fixed
  schema and comes back as a 1 to 10 Credibility Score, the 3 sharpest pushbacks with their evidence, the
  places the story breaks down and a summary. A five-layer firewall keeps peers, ratings, extracts and
  company metadata out of the call (no tools or harness, one input builder, a sha256 payload audit with
  `verify`, Engine 1 blind to it, no router-evidence leak), all linted and tested. A report too long for the
  model's window is cut by code into a proportional structural digest. A pass has 1 to 4 weighted arms
  (for example open weights required against any model); each arm constrains the router, never names a
  model, and freezes its pick when the pass starts. Preview is free; start takes a USD budget and spend
  stops at it. Gates `score_clumping` and `failure_rate` pause the pass and need an acknowledgement with a
  note to resume. `tret eval credibility preview|create|start|status|reviews|show|verify|cancel|resume`,
  `/api/eval/credibility`, and a Credibility tab on the Evaluation page. Settings
  `TRET_EVAL_CREDIBILITY_*` and `TRET_EVAL_GATE_CLUMPING_*`, `TRET_EVAL_GATE_FAILURE_RATE_PAUSE`. See
  [docs/disclosure-evaluation.md](docs/disclosure-evaluation.md).

- **Engine 1 diagnostics and pause gates** (disclosure evaluation engine, PR 7), behind
  `TRET_EVAL_TOURNAMENT`. Every tournament computes the day-1 gates after each round: rating vs word
  count (Pearson and Spearman, per pool and overall, claim density alongside; warn above 0.4, pause
  above 0.6), the position-flip rate per juror family (a family above 0.15 is dropped from the jury;
  fewer than two left pauses as `jury_degraded`), Cohen's kappa between families on the double-judged
  sample (below 0.3 pauses as `low_agreement`), a pooled position-bias gate (`position_bias`) and judge drift. `GET /api/eval/tournaments/{id}/diagnostics`
  and `tret eval tournament diagnostics ID` show them; `resume` takes `acknowledge_gates` and `note`
  (`--acknowledge`, `--note`), and resuming past an unacknowledged tripped gate is a 409. Anchor sets
  (`POST /api/eval/tournaments/{id}/anchor-set`, `GET/POST /api/eval/anchor-sets`, `tret eval anchors
  create|list|resume`) fix 20 pairs of a completed tournament with a majority baseline from a frozen
  jury; each later tournament of the module re-judges them first and pauses (`anchor_drift`) when more
  than 3 verdicts changed. Settings `TRET_EVAL_GATE_*` and `TRET_EVAL_ANCHOR_PAIRS`. Migration
  `c5d1a8f3e726` (`eval_anchor_sets`, three columns on `eval_tournaments`, anchor columns on
  `eval_matches`, plus the `eval_anchor_runs` spend ledger). `GET .../ratings` pools also carry `pool_key`, `level`, `n`, `band_kind` and `rows`, and a `partial` flag. Only a tripped, blocking gate (`required_acknowledgements`) can be acknowledged, with a note; refit works for paused and cancelled tournaments; the tournament shows its frozen `jury`; the create preview reports `gate_coverage` and the anchor matches; kappa is computed on oriented pairs and trips only with raw agreement below `TRET_EVAL_GATE_AGREEMENT_FLOOR`; a jury with no family left needs a fresh `jury_restore` acknowledgement.

- **Tournament, Engine 1 of the disclosure evaluation engine (experimental, `TRET_EVAL_TOURNAMENT`,
  off by default; needs `TRET_EVAL_JURY`).** Report modules are compared in pairs, only against peers:
  a peer-pool snapshot cuts pools on the NACE ladder (division, then cluster, then section when a
  pool has fewer than 15 modules; split by regime only when every part still has 15) and the
  tournament plays Swiss rounds of blind pairwise judgements by a frozen three-family jury, then fits
  a Bradley-Terry rating with a 90% interval and a decile or quintile band per module. Creating a
  tournament is a free preview (pools, rounds, estimated matches and cost range, the jury with its
  reasons); starting it takes a USD budget and an approver, and spend stops at the budget (the
  tournament pauses, resume with `--budget` to continue). Jurors see the module definition and two
  texts with company names masked, in a recorded random order; 5% of matches are re-judged in the
  other order (flip rate) and 10% by a second family. Each match is a `Run` on the system "Disclosure
  Jury" harness, stamped as a juror run so it is never router evidence. New tables (migration
  `b3f8c2a6d914`): `peer_pool_snapshots`, `peer_pool_members`, `eval_tournaments`, `eval_matches`,
  `module_ratings`. Matches and ratings point at pool members that copy the module text hash and
  location, and module text blobs are now content-addressed, so a re-extraction never changes or
  removes a tournament. A credit or model outage pauses a tournament instead of failing it; a lease
  and claimed matches keep two processes from playing the same one. `tret eval
  tournament create|start|status|cancel|resume|ratings|refit|delete`, `/api/eval/tournaments`.
  Tournaments whose runner is gone are paused, not resumed, at boot; an interrupted runner pauses its own tournament, and a failed tournament can be resumed. See
  [docs/disclosure-evaluation.md](docs/disclosure-evaluation.md).
- **Jury selection and per-pass freeze (experimental, `TRET_EVAL_JURY`, off by default).** The router
  can now seat a jury of k models from distinct model families (`ModelRouter.route_jury`) with no
  model call, recording each pick's family, rank, evidence and a plain-English reason; a pass freezes
  its selection once (`routing_freezes`, new migration) and `routed_json_call` can call the frozen
  model without a new routing decision. Nothing is pinned: the policy constrains, the router picks,
  and the next pass picks again. Juror and sealed-call runs are never router performance samples.
  `tret eval jury-preview`, `POST /api/eval/jury/preview`, `/api/eval/jury/freezes`. See
  [docs/disclosure-evaluation.md](docs/disclosure-evaluation.md).
- **Claim density and an extraction review list (experimental, with the Stage 2 extractor).** Each
  extracted module now carries a deterministic claim density (`claim_count`, `claim_density` per 100
  words, `claim_counts` by category: currency, date, unit, number, site; `density_version`
  `claims-1`), a counter-signal to word count for length bias; `tret disclosure claim-density
  --from-batch <id> [--force]` fills it for older rows. The new review list (`tret disclosure
  review-list --from-batch <id>`, `GET /api/report-extractions/review`) computes what a human should
  check: failed or partial extractions, low-confidence, truncated, empty or boilerplate-looking
  modules, rejected spans and doubtful NACE classifications; `PUT /api/report-extractions/{id}/review`
  stores a decision so a dismissed item does not come back. New migration (`report_modules` density
  columns, `extraction_reviews`), settings `TRET_DISCLOSURE_REVIEW_MIN_CONFIDENCE` and
  `TRET_DISCLOSURE_REVIEW_MIN_DENSITY`. See [docs/disclosure-evaluation.md](docs/disclosure-evaluation.md).
- **Stage 2 module extractor (experimental, off by default).** `TRET_DISCLOSURE_EXTRACT=on` enables
  the `disclosure_extract` batch profile and `tret disclosure extract --from-batch <id> [--limit N]
  [--only-missing] [--policy ...] [--dry-run]`, which finds, in each normalised report, the passages
  for four modules (physical climate risk, targets and transition, governance and capex, sensitive
  framing; module sets are YAML, `TRET_DISCLOSURE_MODULE_SET`) plus metadata (document type, year,
  frameworks, assurance, a NACE proposal). The model only names block ids (`p12.b3`); the text of
  each module is cut verbatim from the report and kept in the blob store. New direct batch path: a
  profile with `direct = True` gets a normal `Run` per target (task type `structured_call`, so
  cost, budgets, credit gates, post-run hooks and billing all apply) but executes one or more
  routed structured calls (`tret/engine/routed_call.py`, never a pinned model) instead of the agent
  loop; such runs are kept out of the router's outcome priors. New tables `report_extractions` and
  `report_modules` (new migration, workspace-scoped); read-only routes under
  `/api/report-extractions` (404 while off). See [docs/disclosure-evaluation.md](docs/disclosure-evaluation.md).
- **Peer taxonomy (experimental).** Peer pools for the disclosure evaluation engine are built on
  an open ladder, NACE Rev. 2 (Eurostat: 21 sections, 88 divisions, 272 groups) with 29 Tret
  industry clusters on top (`tret/taxonomy/`, `TAXONOMY_VERSION` `nace2-tret-1`), never on
  licensed GICS. A curated SIC to NACE table (not an official concordance; each row graded
  exact, close or broad) classifies companies from their SEC SIC code, and the register's GICS
  sector name is only a flag (`gics_disagrees`). New table `company_classifications` (new
  migration, workspace-scoped, one row per source: manual > sec_sic > extractor).
  `tret disclosure classify-sec --batch <id>` reads SIC codes from `data.sec.gov` (through `tret/net`: needs
  `TRET_EGRESS=on` and `TRET_EGRESS_RESEARCH=on`, honours `TRET_EGRESS_PROXY`; at most 8 requests a
  second; refuses to run unless `TRET_SEC_USER_AGENT` names who is calling) and
  `tret disclosure classifications --batch <id>` lists each target's effective classification.
  `TRET_PEER_TAXONOMY=on` enables `GET /api/company-classifications`, `.../effective` and an
  admin-only `PUT .../manual` override (404 while off). See
  [docs/disclosure-collection.md](docs/disclosure-collection.md).
- **Stage 1 normaliser (experimental, off by default).** `TRET_DISCLOSURE_NORMALISER=on` enables
  `tret disclosure normalise --batch <id>`, which turns each PDF and ESEF package a collection run
  fetched into one Markdown file with real tables (`pdftotext -layout` over every page, uncapped,
  then docling on the table pages only, in guarded child processes), with quality metrics and a
  quarantine status (`empty`, `no_text_layer`, `garbled`). Markdown is stored in the blob store;
  `disclosure_reports` (new migration) records it, one row per document and normaliser version.
  `tret disclosure normalise-file` runs the converter on a local file with no database, and
  read-only `GET /api/disclosure-reports` routes serve the results. docling is the optional
  `normalise` extra and is not installed in the images. New settings `TRET_NORMALISER_DOCLING`,
  `TRET_NORMALISER_MAX_RSS_MB`, `TRET_NORMALISER_CHUNK_PAGES`,
  `TRET_NORMALISER_CHUNK_TIMEOUT_SECONDS` and `TRET_NORMALISER_MAX_TABLE_PAGES`. See
  [docs/disclosure-collection.md](docs/disclosure-collection.md).
- **Tret Learning testing round (R01–R28, 2026-11-20).** Fixes and additions from a
  test of the cohort edition. Request IDs are stable.
  - *Long replies (R01).* The seeded chat harness may write 16,384 output tokens (was 4,096;
    subagents 8,192). Each call is capped at the model's own limit when the catalog knows it. A
    reply that still hits the limit is recorded (`runs.stop_reason = "max_tokens"`, SSE
    `reply_truncated`), and the chat shows "This reply was cut off" with a Continue button. A new
    `draft_file` tool builds a long file in pieces.
  - *Saving deliverables (R02, R19, R24).* In the cohort edition every folder attached to a
    session is a write target. Files go to its `tret/` subfolder, are never overwritten, and have
    the sha256 of the uploaded bytes recorded. Each saved file gets a `<name>.audit.json` next to
    it covering files read, runs, models, method and analysis runs (vetted or not), grounding,
    guardrail settings, cost, energy, CO2e and producer. HTML blocks in replies get Preview, Open
    in new tab, Download and Save to folder. The preview is served by
    `GET /api/chat/{id}/preview` under a sandbox CSP, so a deck's scripts run in an opaque
    origin. New `GET /api/chat/{id}/write-targets` and `POST /api/chat/{id}/files`.
  - *Reading files (R03, R05, R06).* Connected and uploaded `.html`/`.htm` read as visible text
    and `.svg`/`.xml`/`.css` as source (`raw=true` returns HTML source). An empty or failed
    extraction is now an error naming the file and the reason, not "chars 0-0 of 0". Failed reads
    no longer use the per-run read budget. `.zip` files list their members and
    `read_connected_file(member=...)` reads one.
  - *Step limit (R04).* Subagents get 30 steps (was 12). A run that hits its cap records
    `stop_reason = "out_of_steps"`, and its parent receives the partial results rather than a
    bare error.
  - *Numbers (R07, R08).* A cohort-only pack `kith-cohort` adds the vetted `facility_inventory`
    method (Scope 1 + location-based Scope 2 per facility and portfolio company, from the Northwood
    carbon template and a factor dataset). `import_table` loads a member's CSV/XLSX as a dataset,
    `run_method` accepts an `inputs` mapping, and `tret.services.dataset_import` imports
    normalised factor tables with provenance on every row. Behind `TRET_UNVETTED_ANALYSIS` (cohort
    only, default off), `run_analysis` runs model-written Python in a locked-down sandbox and
    records each run in the new `analysis_runs` table. Its figures are labelled unvetted and can
    never satisfy a verdict's cited values. See docs/trust-doctrine.md §6 and
    docs/learning-edition.md.
  - *Checks (R10–R13).* A degenerate-output guard stops runs of padding or repeated tokens,
    retries once on another model, and otherwise fails the run (`stop_reason =
    "degenerate_output"`). The prose number check skips code and CSS, reads only the visible
    text of HTML, records where each unverified figure sits, and now checks small numbers that
    carry a unit or currency ("3 yr", "$5"). Arithmetic support needs operands in the same
    paragraph or table row. Generated HTML is checked for unclosed tags, truncation and stray
    table cells, with one repair attempt.
  - *Sessions and runs (R15–R18, R20–R23).* A send lock stops double-sends from creating two
    sessions. The composer accepts the next message while Tret works and sends it when the run
    ends. Auto-scroll follows only when you are at the bottom. The delegated-work card counts
    done, failed and running separately, shows elapsed time, total cost and why a subagent
    failed. Sessions can be grouped (editable titles; a new session in a group starts with the
    group's folders), renamed and archived (archive keeps runs, emissions and the audit trail).
    The Runs page filters and groups by session (`GET /api/runs?conversation_id=`).
  - *Guardrails (R25–R28).* New `GET/PUT /api/guardrails` and a Settings panel list every
    guardrail by tier: locked, member-adjustable (number check, repair attempts 0–3, HTML check,
    web research, per-run spend cap, subagents per call) and operator-only. Each shows its
    measured 30-day overhead. Every run records the settings in force (`runs.guardrails`). Replies
    show one badge per check. The cohort new-session screen has a plain Priority control
    (Balanced, Lower climate impact, Lower cost, Best quality). Cohort Analytics replaces the
    method sections with a Guardrails summary (`checks` on `GET /api/analytics/guardrails`).
  - Migration `f4c1a8e93d27` adds `conversation_groups`, `conversations.group_id` and
    `archived_at`, `runs.stop_reason` and `guardrails`, and `analysis_runs`.
- **OneDrive and SharePoint folders on a chat.** The composer's paperclip is now a "+" menu:
  "Upload files" as before, and "Add OneDrive folder", which opens a folder picker over the
  workspace's Microsoft 365 connection (or "Connect OneDrive…" when there is none). A
  conversation can carry up to 10 folders, shown as chips above the message box. While it has
  folders, the connected-file tools in its runs, and in any run they delegate to, only see
  items inside them: search hits and reads are checked against the folder's ancestry in
  Microsoft Graph, and a new `list_connected_folder` tool lists what is inside. Folders must
  sit in drives the workspace's read allowlist permits. A chat without folders behaves as
  before. New `PUT /api/chat/{id}/folders`, optional `folders` on `POST /api/chat`, and
  `folders` on every conversation; migration `e5b8c2d7f013` adds
  `conversations.connected_folders`. Personal Microsoft accounts, which have no SharePoint,
  can now browse their OneDrive and use it as a connected source.
- **The cohort edition calls chat "Sessions".** Its sidebar item, "New session" button and
  related labels use the word session; the standard edition is unchanged.
- **"Connect OneDrive…" in the "+" menu signs in directly.** It starts the Microsoft 365
  sign-in from the chat and returns to the chat afterwards, instead of sending you to
  Settings > Connections first. A refusal (not configured, no plan, not an admin) still lands
  on Connections, which explains it.
- **ESEF filing fallback for the Disclosure Collector.** When an issuer's own PDF is refused
  (or does not exist for the year) and the target carries a `source_filing_url`, the Collector
  can now capture the regulated ESEF filing with the new `capture_filing` tool (one package
  from filings.xbrl.org, ceiling `TRET_ESEF_FILING_MAX_BYTES`, default 200 MiB), page-map it
  by filing page or section (page maps gain an optional `unit`; absent means PDF pages) and
  package the selected units as `.extract.html`, `.layout.md`, `.page_map.json`,
  `.extraction_stats.json` and `.package.json`, with no PDF. The issuer's PDF stays first.
  The review screens, pending-review list and written-file viewer show the unit and a
  "From the regulated ESEF filing (not the issuer's PDF)" label, the evaluator's evidence names
  the unit, and filing units stay out of the page-count metrics. The Collector's doctrine
  text changed, so its recorded doctrine hash changes with it.
- **Results open beside the chat.** Each drafted section, finding, verdict or connected-drive
  write a chat turn produces shows as a card under the reply; opening one shows it in a pane
  next to the conversation, where an approver can approve or reject it and download an
  approved section's deliverable, without leaving chat. `GET /api/findings` rows now carry
  `approval_purpose`.
- **Word and PowerPoint exports, and a choice of style.** Deliverables export as `.docx` and
  `.pptx` as well as Markdown, HTML and PDF, and the Deliverables page has a Style choice
  (Plain or Report). `GET /api/deliverables/{slug}/export` takes `theme` and `accent`; with
  no `theme` it is `report` in the cohort edition and `plain` otherwise. The assistant can
  write `.docx` and `.pptx` deliverables to a connected drive, with an optional `theme`.
  Download filenames are now sent safely for any deliverable name.
- **Read-only database connections (Postgres / Supabase), off by default.** With
  `TRET_DB_CONNECTIONS=true`, a workspace admin can connect up to five databases in
  Settings > Connections and the assistant gets `list_database_tables`,
  `describe_database_table` and `query_database`. Hosts must sit under
  `TRET_DB_CONNECT_ALLOW_HOSTS` (default: Supabase) and resolve to public addresses; TLS is
  verified (extra CA certificates via `TRET_DB_CONNECT_CA_PEM`); every query runs in a
  read-only transaction with a timeout, server-side size limits and a per-run budget;
  superuser and other privileged roles are refused unless the operator allows them. The
  connection string is stored encrypted and never shown again. Not yet exercised against a
  live Supabase project.
- **Editions: a lean, chat-first interface for courses.** `TRET_EDITION=cohort` (default
  `standard`, unchanged) shows only Chat, Approvals, Deliverables, Documents and Settings,
  hides the harness and model pickers in the chat composer, and sends the hidden pages back
  to Chat. A global admin can override it for one workspace
  (`PUT /api/workspace/settings/edition`). It shapes the interface only; it is not an
  access control. `/api/auth/config` and `/api/auth/me` now carry `edition`.
- **Automatic approvals.** A workspace admin can have drafted sections, writes to a
  connected drive, and findings and verdicts approved as they are created (Settings,
  or `PUT /api/workspace/settings/auto-approve`; deployment default
  `TRET_AUTO_APPROVE_DEFAULT`, empty). They are recorded with approval purpose `auto`,
  stamped with the member who started the run, never count as review evidence for
  routing, and are labelled as automatic in the approval history and in a deliverable's
  provenance. Page maps are never approved automatically, the public approval routes
  refuse the `auto` purpose, and a run started by someone no longer an active member
  leaves its drafts for a person.
- **A `report` theme for deliverable exports** (renderer only; not yet selectable in the
  interface): cover page, running header and page numbers, styled tables and callouts.
  The existing output is the `plain` theme and is unchanged.
- **Company identifiers on register targets, and an ESEF register importer.** A disclosure
  register can carry optional `lei`, `cik`, `ticker` and `source_filing_url` columns, kept in
  a new nullable `identifiers` column on the target (migration `d3a7b1c6e904`), returned by
  the API and shown to a recipient of a shared batch. When present, the run's task names
  them and the filing of record; without them the task is unchanged. `tret batch
  register-esef --year 2024 --out register.csv` builds a register of EU and UK companies from
  the filings.xbrl.org index (one row per LEI, optionally ranked by revenue from each
  filing's xBRL-JSON, rate-limited and cached) and writes a `.ranking.csv` beside it. It needs
  no server. ESEF reports are inline XBRL, so the Collector still finds the PDF.
- **Share a batch with another workspace, read-only.** An approver can share a batch with a
  person by email (pending until they accept it from a workspace) or with a workspace they
  belong to (approver role there); the recipient sees the rows, statuses, evaluation scores,
  what was reported for each row and the written files, can view or download them, download
  one zip of the whole batch (streamed) and copy the files into its own document library,
  where they are marked Shared. It never sees transcripts, costs, models, settings,
  review findings, the batch record files or SharePoint links (a row's own package record,
  one of its written files, does say which pages were kept and why), and the shared batch stays out of its own batch list,
  families and router evidence. Revoking takes effect at once. New table `batch_shares`
  (migration `c8d2f5a1b9e3`); new routes under `/api/batches/{id}/shares`,
  `/api/batch-shares` and `/api/shared-batches`; the owner can also download a batch as a
  zip (`GET /api/batches/{id}/archive`). A stored document file is now deleted by the
  import cleanup paths only when no other document row refers to it.
- **PDF preview in the written-file viewer.** The content security policy now allows `blob:` in
  `frame-src` (API and nginx), so the viewer's PDF iframe is no longer blocked and blank.
- **Weighted arms for split experiments.** Each arm of a split experiment can carry a
  `weight`; rows are dealt in proportion (smooth weighted round-robin within market and
  category, deterministic), so one arm can be a small challenger share. Every arm or none
  must have a weight, and every arm must get at least one row. The result reports each
  arm's `weight` and `share`, the experiment form has a Share field per arm and a button
  that fills an arm's model with the router's next untried candidate, and `start_batch`
  accepts weights. Replicate experiments are unchanged.
- **Exploration runs are marked on batch pages.** A target's JSON carries `explored`, the
  targets table shows an "exploration" chip, and the pending-reviews panel says that a
  success on such a run counts toward the model's record only after a review approval,
  not after a packaging-only approval or a judge score.

- Exploration share for agents on the scored ranking. A share of such an agent's runs equal to
  its policy's `adaptive.exploration` (default 0.05; 0 turns it off) goes to the most promising
  model it has not tried, within `adaptive.exploration_max_cost_tier`, and the run is marked in
  `runs.routing.exploration`. An exploration failure counts at once. An exploration success
  that has findings does not count toward the model's record or its cautious rate until one of
  them is approved in review, so unreviewed trial runs cannot promote a model. A batch run with
  a review rejection and no review approval now counts as a failure in the per-agent record.
  No migration.
- Scored ranking, live for agents that opt in. With `TRET_ROUTER_AGENT_SCORING=live`, an agent
  whose policy sets `adaptive.ranking: scored` is routed by the per-agent ranking: the ranked
  pick runs with no router call, and the decision stores its numbers in `runs.routing.scored`.
  With no record on the agent, an unscored objective (`quality`, `token_conservation`), learning
  off, or nothing fitting the context window, today's router decides. Every other agent is as
  under `shadow`, and the exploration share is recorded but not acted on yet.
  `token_conservation` no longer gets a shadow score, because recorded token counts leave out
  cache reads. No migration.
- Per-agent routing record, shadow only. With `TRET_ROUTER_AGENT_SCORING=shadow` each routing
  decision also stores, in `runs.routing.shadow`, what a ranking built on the agent's own
  results would have picked: expected cost, Wh or tokens per acceptable result on a cautious
  acceptable rate, a reliability floor measured against the best tried model, and a 10%
  exploration share for models the agent has not run. The routing preview returns the same
  block. It never changes the model that runs, and the default `off` is identical to before.
  No migration. See docs/architecture.md, "Per-agent routing record (shadow)".
- Router learning per batch family, behind a human-agreement gate: run outcomes gain
  `task_family` (derived from the batch, per workspace; never stamped) and an
  evaluator-blended `evaluated_quality_score`. Once 15 spot checks agree at 80% the family
  only re-ranks the models it has compared (two or more with five evaluated rows each, shift
  at most 0.25); until then, and with `TRET_ROUTER_FAMILY_PRIORS=off`, routing and
  `quality_score` are unchanged. `router_gate` on the family page and the scorecard.
  `TRET_ROUTER_FAMILY_PRIORS`, `TRET_ROUTER_FAMILY_GATE_MIN_CHECKS`,
  `TRET_ROUTER_FAMILY_GATE_MIN_AGREEMENT`. Approvals now drop the priors cache.

- **Batch experiments.** Compare two or three arms (a model, an objective, an iteration limit)
  as one batch per arm over the same rows or one batch split across arms, read the comparison
  with intervals, and let an admin make the winning arm the harness default. A batch also
  accepts an `objective`. Every harness policy or loop change (edit, experiment, revert) is now
  recorded with who, when and the previous value, and an admin can revert it. New
  `/api/batches/experiments` routes, `GET /api/harnesses/{id}/policy-history`, and an
  `experiment` option on `start_batch`. See docs/batch-runs.md.
- **Batch-review lessons with a harness scope.** A batch review's lessons are proposed
  (never approved) as harness-scoped lessons for the batch's harness; once a person approves
  them they are added to every later run of that harness, with or without a pack, except
  evaluator runs. New `GET /api/harnesses/{id}/lessons` and review/retire endpoints; lesson
  rows gain `harness_id`, `scope` and `proposed_by_evaluation_id`; the evaluation detail gains
  `lesson_proposals` (one entry per review lesson, with its outcome and the lesson's current status)
  and `lessons_harness_id`. Proposals go to the harness the batch ran on, retired and rejected
  lessons are not re-proposed, and invisible characters are stripped from lesson text. Migration
  `d9e4b7a1c2f8`.
- **Advice at batch creation, a per-target cost cap and opt-in row memory.**
  `POST /api/batches/advice` recommends a model, iteration limit, cost cap and concurrency
  from the family's earlier evaluated batches (a model needs 5 scored rows; read-only), and
  `start_batch` returns the same suggestion as `advice`. New batch settings: `max_cost_usd`
  (per-target cap, stamped as `_cost_cap_usd`, only ever narrows the harness cap) and
  `row_memory` (off by default; appends a short, labelled block of earlier attempts at the
  same row to each task, from structured fields only: failures appear as one fixed
  category, never error text, and only for the targets being launched). The suggested cost
  cap is never below $0.01; advice can carry a concurrency suggestion with no recommended
  model; advice for an unknown or archived harness is a 422. No migration.
- **A blind pairwise judge, a family leaderboard and a `batch_compare` tool.** Two
  quality-comparable batches can be judged head to head on the rows the rubric cannot
  separate: `POST /api/batches/compare/pairwise` runs one judge twice per pair (outputs
  scrubbed of model, provider, cost and batch identity, order swapped) and records a
  verdict (`a`, `b`, `tie`, `inconsistent`; clear or lean) beside the rubric scores, never
  instead of them. `GET /api/batches/compare` adds `pairwise` per row and
  `summary.pairwise`. New table `pairwise_judgments` (migration `c7d2e9a4b6f1`), new
  evaluator tool `submit_pairwise`; pairwise runs write no `run_outcomes`.
  `GET /api/batches/families` and `/family?key=` serve a per-family leaderboard with a
  per-model aggregate (yield, quality with interval, cost and Wh per acceptable result,
  p95, Pareto). The chat harness gains the read-only `batch_compare` tool, offered once
  to existing chat harnesses that still have the other batch tools.
  The pairwise task is cut at 12,000 characters (rubric 8,000); a second start for a pair
  already in flight is a 409; a judgment whose rubric version is gone fails with "the rubric
  changed; start the pairwise judge again"; an unedited Batch Evaluator doctrine is upgraded
  to mention `submit_pairwise` and an edited one is left alone.

### Changed

- **Footprint anchors updated for OpenAI's measured figures.** OpenAI's December 2026 report
  (median 0.33 Wh, mean 2.9 Wh per ChatGPT or Codex query, July 2026) is added to
  `EXTERNAL_ANCHORS` and to the anchor tables in `docs/emissions-methodology.md` and
  `docs/water-methodology.md`, replacing the unsourced 0.34 Wh "average query" from June 2025.
  The training exclusion note now cites their 2.43 Wh per query pretraining figure. No factor or
  default changes: the report's implied PUE, site WUE and grid factors sit inside tret's bands,
  and it gives no per-token data to test the class ladder.

- **Chat step limit 16 → 24.** New chat agents start at 24 steps, and boot moves an existing chat
  agent from exactly 16 to 24 (any other value an admin set is left alone).
- **Cohort guidance: fewer helpers, re-read earlier turns.** Helpers are for work with three or more
  independent parts, one narrow brief each; a single lookup or short question is done without them.
  Chat history carries earlier replies but not their tool results, so the model is told to re-read
  a file or page before relying on a finding from an earlier turn, and to correct an earlier reply
  no source supports.

- **Cohort: long deliverables are built in parts.** The cohort guidance now says anything over about
  1,500 words or with several sections is written with `draft_file` (create, then one section per
  append) and never into the reply, and that helpers (`delegate_parallel`) gather the facts for
  separate parts first. Helpers return text and cannot write files.

- **Cohort: datasets and vetted methods are off.** Cohort runs no longer get `lookup_dataset` or
  `run_method` (nor `import_table` when the analysis lane is off), and the cohort prompts and
  capability list say numbers come from the member's files, a cited web page, or Tret's own
  calculation with its steps saved. Standard edition unchanged.
- **Cohort plain words.** Check badges read "Numbers: N need a source", "Calculations: your own
  method", "Page: valid" and open a short explanation; Settings guardrails and the run page use
  everyday labels ("Fix attempts", "Limit per task", "Helpers at once", "Details: what you asked,
  what Tret read, what it cost"). Standard wording unchanged.
- **Saving a file that already exists writes a second file next to it** (OneDrive rename)
  instead of failing; the reply shows the name actually written.
- **Continue after a cut-off finishes the text.** `POST /api/chat/{id}/messages` takes
  `continuation: true`: that turn runs with no tools, is told to carry on exactly where the reply
  stopped, ignores attachments, and both stored messages carry `"continuation": true`. The chat
  shows the continued reply joined to the original (one block, each part's cost line kept), and
  preview and save address the joined text, crediting a block to the run that wrote it.
- **HTML deliverables open on the rendered preview.** The block's toolbar now has a
  Preview | Code switch; the source is shown only under Code. The sandboxed frame is unchanged,
  and it loads lazily, so a long session does not fetch every preview at once.
- **Cohort composer: Priority and the model sit next to Send.** The full-width Priority select
  above the message box is replaced by a small "Balanced ⌄" menu at the bottom right of the box
  (one-line description per option, tooltip on hover), with the text on its own row above. Beside
  it, the model that answered the session's latest reply (a harness's pinned model if it has one,
  "Auto" before the first reply); it never guesses the router's next pick. The standard edition's
  composer is unchanged.
- **The compose backend runs as uid 10001**, like the Fly image: the shared entrypoint fixes the
  storage volume's ownership as root, then drops privileges.
- **Telemetry ingest limits each sender** to 3 reports a minute (Workers Rate Limiting, keyed on
  the client IP, an IPv6 sender by its /64; no IP is written to the Worker's database). Needs a `wrangler deploy` of the ingest Worker.
- **A leaner cohort edition.** The sidebar is now Sessions, Runs, Analytics, Emissions and
  Settings; Approvals, Deliverables and Documents are hidden alongside Workbench, Batches,
  Packs and Harnesses, so the edition assumes automatic approval is on (the cohort deploy sets
  `TRET_AUTO_APPROVE_DEFAULT=draft_section,connected_write,findings`). A new session shows
  only the message box and the "+" menu: no example prompts and no objective picker, and a
  saved objective is not sent. Settings shows only Connections, credits, the billed footprint
  and emissions factors. Links to hidden pages (a finding's "Open in Approvals", a document's
  "Open in Deliverables", a batch card) render as plain text or are left off. As before, the
  edition shapes the UI only and gates no API route; the standard edition is unchanged.
- **Batches resume on their own after a restart.** A batch that was `running` when the server
  restarted now starts launching again at boot instead of pausing, and a row whose run the
  restart cut off goes back to `pending` (at most twice per row, the attempt archived in its
  history; after that it stays `failed`). A batch a person paused stays paused, and a batch
  that is restarted three times in a row with no row finishing in between is paused with a
  note rather than resumed again. The batch
  detail carries `last_resumed_at` and `last_resume_note`. Set `TRET_BATCHES_AUTO_RESUME=false`
  for the old behaviour (pause with a note, resume and retry by hand).
- **Each model's most recent batch is shown beside its pooled figure.** Family models and
  the advice evidence carry `latest_batch` (the model's most recent batch with at least five
  scored rows for it, so a tiny check batch does not displace a large one), and the advice
  adds a note when that batch lies outside the model's pooled interval. The recommendation rule is unchanged. The
  advice response also returns the family's `harness_id`.

- **Approvals now carry a purpose, and only a review counts as quality evidence.** An
  approval is `review` (the default) or `packaging`; a page map approved only so it can be
  packaged is recorded with `purpose: "packaging"` (`tret batch approve --packaging-only`) and
  no longer counts toward `quality_score` or the human term of `evaluated_quality_score`.
  Rejections are always reviews. Existing approvals default to `review`, so re-scoring changes
  existing scores only for runs whose approvals you re-mark with
  `tret approvals mark-packaging --batch <id> [--dry-run]`. Migration `a7c3e1d94b62`.
- The batch scorecard's `human.decided_reviews` now counts reviews only; page maps approved
  only so they could be packaged are counted separately as `human.packaging_approvals`.
- Experiments never pin a model. Make default applies only an arm's objective and iteration
  limit; an arm's model stays with the router, its evaluated runs being evidence for the
  family gate, and a model-only arm is not promotable. Experiment results gain
  `experiment.router_gate`, and `POST /api/routing/preview` accepts an optional `family_key`
  (workspace taken from the caller) and returns `family_priors` when family evidence applied.
- **The batch comparison has a both-delivered view, and a gap is cross-checked against
  other runs.** `GET /batches/compare` adds `summary.delivered` (wins, ties, mean quality
  and delta over the rows both batches delivered, so low yield no longer drags the
  quality comparison), `both_delivered` and `disputed_gap` per row and
  `disputed_gaps_a` / `disputed_gaps_b`. When the judge scores a gap in a disclosure
  batch, its evidence pack now lists acceptable deliveries of the same company in other
  batches of the family (no batch or model names) so a gap reason that the issuer's own
  site contradicts is caught; the judge still decides. The scorecard adds
  `quality.gaps_disputed` / `gaps_rechecked`, target briefs `delivered_elsewhere` /
  `gap_rechecked`, and "Only unscored" re-judges a scored gap when a new delivery elsewhere
  appears or a shown one stops qualifying. No rubric change.

- **A delivered row is cross-checked against the main documents other runs packaged.** A
  run that packaged only companion PDFs (an index, a scorecard, a glossary) was scored 93
  like runs that packaged the real report, because a register note said no main PDF
  existed. When the judge scores a delivered target of a disclosure batch, its evidence
  pack now lists main documents (`primary_disclosure`, `embedded_statement_and_assurance`)
  that acceptable deliveries in other batches of the family packaged and this run did not
  (by sha256 or normalised URL; no batch or model names) and tells the judge to cap
  right_document at 2 with `missed_primary` when only companions were packaged; the
  register notes are labelled as possibly out of date. A main-role source under 25% of
  the pages of this run's largest main-role source and under 20 pages is not counted. The judge still
  decides. The scorecard adds `quality.primaries_disputed` / `primaries_rechecked`
  (delivered rows, not documents), target briefs
  `primary_elsewhere` / `primary_rechecked`, the comparison `disputed_primary` per row and
  `disputed_primaries_a` / `_b`, and "Only unscored" re-judges a scored delivery when
  a new document appears or a shown one stops qualifying (not when another run delivers a
  document already shown; a document is the same while its hash or normalised URL
  overlaps). No rubric change.

- **Routing prefers open-weight models and sees the live OpenRouter catalog.** Every
  model carries `open_weights` (from OpenRouter's `hugging_face_id`, or `models.yaml`;
  local models are open) and a harness policy can say `open_weights: prefer | require |
  any` (default `TRET_ROUTER_OPEN_WEIGHTS=prefer`: evidence first, then open before
  closed, then the objective; `any` is the old ordering byte for byte; an invalid
  value now stops startup). The live OpenRouter catalog can load without a global
  key when `TRET_OPENROUTER_CATALOG_PUBLIC_FETCH=true` (default false, so a keyless
  self-hosted install still never calls openrouter.ai), refreshes in the background
  every 6 hours (`TRET_OPENROUTER_CATALOG_TTL_SECONDS`, one shared download), and
  brings OpenRouter's zero-data-retention endpoint list: under ZDR provider prefs a
  model with no ZDR tool-capable endpoint (after `ignore`/`only`) is not routed to,
  and a list that matches too few curated models is treated as unknown. Uncurated models reach the router only
  through the new-model seats (6, newest per lab, 120 days, specialist variants
  skipped, open-weight first, same context-window check as everything else), by
  being named in the harness's `allowed` list, or by earning a non-poor record;
  exploration now runs under `balanced` and `eco` on extraction and freeform tasks
  (never for the SDK or `tret run`, which keep no outcome record). Routing prompt
  `route-v7`. See [docs/upgrading.md](docs/upgrading.md).
- The Disclosure Collector harness no longer seeds a `min_cost_tier: standard` floor
  (eco objective, standard ceiling kept; an unedited harness is upgraded at boot).
  The per-run web-search cap now stops the search loop the floor guarded against, and
  price tiers excluded nearly every open-weight model regardless of capability.
- **A run stuck on one failing call now stops early.** When a model makes the same
  failing tool call, with the same arguments and the same error, N times in a row, the
  run ends with `stopped: N identical failing calls to <tool>` instead of running on to
  `max_iterations`. The call before the stop warns the model. A model switch starts the
  count again, a run that already recorded its terminal result keeps it, and a disclosure
  target that already has a package map is still settled by its maps.
  `loop_config.max_identical_failures` sets N (default 3, minimum 2; 0 turns it off).
  Outcome records classify the stop as `repeated_failing_call`. A batch-evaluator judge
  stopped this way gets one relaunch, as one that ran out of turns already did. In the
  2026-11-09 open-weight comparison, Kimi K3 ran 15 of 48 disclosure targets to the
  40-iteration cap this way.
- **`propose_package_map` explains `keep_ranges` with an example.** A malformed value
  now gets an error that shows a valid one (`[[12, 40], [96, 98]]`) and says what was
  received. A flat, even-length list of integers, which some hosts produce by flattening
  the nested list, is read as consecutive pairs. The tool result says how it was read,
  and the draft still waits for a reviewer's approval.
- **`propose_package_map` shows what the chosen pages hold.** A model that copies the
  page numbers printed in a report's contents page into `keep_ranges` selects the wrong
  pages, because those are printed numbers and the ranges are positions in the PDF. The
  result now quotes the opening words of the first and last page of every range and,
  where the page's own text carries one, its printed number. It recognises a constant
  shift between printed and physical numbering and files laid out as two printed pages
  per PDF page, and says so. A range that runs past the end of the file is told the
  number is probably a printed one. The tool still never corrects pages itself: every
  number it states is read from a page's text. The Disclosure Collector's procedure
  carries the same warning.

### Fixed

- **"Save to folder: problem" no longer shows when a retry saved the file.** A failed save attempt
  counts only if no later attempt at the same file or block uploaded. A failed attempt's path is
  shown in the folder's `tret/` subfolder, where every save goes, not at the folder root.
- **Streamed text no longer runs together across steps.** Text before and after a tool call is
  separated by a blank line in the live reply ("folder.Let me look" before).

- **The number check counts sources read earlier in the conversation.** Tool results from earlier
  turns of the same conversation (up to 20 turns, 1,000,000 characters) are evidence under the
  same rules as results from the current turn. The agent's own earlier replies still never count,
  and neither do helper results from earlier turns. A file Tret wrote counts only once a member
  has accepted that exact version as a source. `run.grounding.from_earlier_turns` lists the
  figures backed this way, and the rewrite request now allows reading such a source again.
  Figures a helper's own check flagged are no longer evidence for its parent.
- **Autosave status keeps up.** After a reply the chat keeps checking every 10 seconds, for up to
  two minutes, while a save is still uploading, and a manual Save during that time says "Still
  saving" instead of "Already saved". A chat save with no result after two minutes shows as failed.
- **Helpers: the agent is told its limits and plans to fit.** The `delegate_parallel` and
  `spawn_subagent` descriptions state the run's limits (tasks per call, delegated runs per run),
  refusals say how many remain and what to do next, and each result reports how many are left.
  Before, the agent learned the limits only by being refused part-way through.
- **Saving the same content twice no longer makes a second version.** A chat save whose content
  matches the latest save of that file in the same folder returns that save marked `unchanged`
  (manual saves and autosave). A save to another folder, or changed content, is written as before.
- **`convert_file` reports what it made.** The slide count of a PowerPoint (a title slide is
  always first, so N slides need N-1 `##` sections) and the rows, columns and formulas of an Excel
  file, in the result and as measured figures for the number check.
- **The number check measures instead of offering to.** The rewrite request tells the agent to
  call `measure_file`, or use the length `fetch_url` and `capture_source` now report for a page,
  and not to ask the user to count. The chat badge names the figures the check questioned.
- **The number check no longer strips true facts about a file Tret drafted.** New `measure_file`
  tool (seeded on the Chat Assistant, backfilled on existing workspaces) reports a drafted file's
  characters, words, lines and bytes, plus CSV rows and columns and HTML visible text and
  headings. `draft_file` now reports characters as well as bytes (and KB), and `measure_file`,
  `draft_file` and `convert_file` pass their measured figures to the engine as data. They back only
  a statement of length, size or count ("14,200 characters", "Rows: 12"), never another figure such
  as "23%", and never the file's content or name. Counts under 100 of the output's own tabs,
  sections, headings and slides pass once a run has drafted or converted a file ("panels" does
  not). A valid ISO date in a source (`2026-09-11`) supports "11 September 2026" and its year, not
  a bare "11%". The rewrite request points to `measure_file` when it is available. `draft_file`
  refuses Word, PowerPoint, Excel and PDF names (use `convert_file`); `convert_file` takes a source
  of at most 1 MiB and a CSV of at most 200,000 cells, and measure and convert follow the same
  document scope as `read_document`.
- **Teams display fixes.** The bot's `help` reply is now a card with one line per command (the text had been run together). The welcome card names the tret account ("Connected to tret as ...") instead of the Microsoft sign-in name, and says whether the bot sends notifications only or chats. Inside dark-mode Teams the tab now follows the host theme, including on the Kith Climate build, whose light-only brand layer is set aside while the host is dark.
- **Stop ends a run promptly.** Cancelling used to take effect only between model calls, so a
  reply already streaming ran to its output limit and its tool calls still executed. The engine
  now checks inside the stream and before each tool call; remaining calls are recorded as not run,
  and the usage already incurred is booked (the provider's figure, or an estimate when Stop lands
  before any usage arrives). Delegated helper runs stop too.
- **Save buttons work right after you attach a folder** (no reload), and with no folder attached
  Save opens the folder picker instead of staying greyed out.
- **The chat stays pinned to the newest message** while content below it finishes loading.
- **Cancelling a credibility pass no longer leaves a review stuck as `running`.** A review the
  runner had claimed but not yet started a call for, when the cancel landed, stayed `running` in
  the cancelled pass for good: cancel leaves the live runner's reviews to it, and the runner
  stopped without handing it back. The runner now marks it `skipped` (no call was made, nothing is
  booked). Found as an intermittent CI failure in `test_cancel_books_in_flight_spend_once`.
- **A workspace's out-of-credit failure no longer cools a model for every workspace.** Billing
  failures are recorded as `outcome_class='billing_failed'` and excluded from the router's shared
  cooldown and its quality priors.
- **Batches pause on Anthropic's and OpenAI's out-of-credit errors** ("credit balance is too low",
  `insufficient_quota`), not only OpenRouter's, and an `insufficient_quota` 429 is no longer
  retried as a rate limit.
- **A provider error inside a stream, or a stream cut off before any `finish_reason`, now fails
  the run** instead of completing it with zero usage; output already streamed is metered as an
  estimate.
- **The v3 emissions preview honours operator grid factors** (run, harness, workspace, managed
  and env layers) and records which applied, instead of falling back to the World average.
- **The cloud PUE record no longer cites Google for 1.2**: the note describes the value that
  applied and its basis (tret's conservative default, a setting, or an upstream disclosure), and
  AWS is cited once, at 1.15.
- **Grid factors from Ember are labelled Ember (CC BY 4.0)** in the UI, not Electricity Maps.
- **The calculator's "treat the split as unreliable" warning no longer fires on rounding noise.**
- **Uploads over 1 MB work through the compose frontend** (`client_max_body_size 26m`).
- **The batch list, batch detail, scorecard and cost roll-up no longer load run transcripts.**
  The UI polls the list and detail every 5 s while a batch is live, and each poll read every
  run's full `messages`. They now read run summaries without the transcript, and the list
  reads only the cost columns.
- **A workspace or harness `pue.local_profile` now applies that profile's PUE.** With
  `{"pue": {"local_profile": "onprem_datacenter"}}` and no explicit value, runs used the
  environment profile's figure (1.05 for a workstation) while recording the on-prem source
  (1.56). The figure now follows the profile it reports. The reverse case is fixed too.
- **`capture_filing` finds the package when its file name differs from the report directory.**
  The package URL was guessed from the report URL, which returned 404 for filings such as
  Iberdrola's. The tool now asks the filings.xbrl.org API for the filings of the report's LEI
  and period end and picks the right one (accepting only a `.zip` or `.xbri` package under the
  same LEI, period and `/ESEF/` path on that host), falls back to the guess if the lookup fails,
  and retries the lookup once after a 404. XBRL Report Packages (`.xbri`), which the site serves
  without a Content-Type, are accepted on the evidence of the ZIP header. The stored document
  records `package_url` and `package_url_source` (`register`, `lookup` or `derived`).
  `capture_source` now refuses filings.xbrl.org URLs and points to `capture_filing`, which keeps
  the filing page-mappable.
- **A NUL character in a tool result no longer fails the run.** Postgres refuses `\u0000`
  in JSONB, and extracted PDF text can carry one, so saving the run's messages raised
  `UntranslatableCharacterError` and the run (and its batch row) ended as failed. NUL
  characters are now removed from the persisted copy of the messages.
- **Two causes of flaky tests.** The PostgreSQL `UUID` column type now compiles to
  `CHAR(32)` on SQLite (tests only): the type name `UUID` got NUMERIC affinity there, so a
  uuid4 made only of digits came back as a float. And `tests/conftest.py` restores the
  batch module's bound app after every test, so a lifespan test no longer leaves later
  tests with a draining app that refuses to launch targets.

- **A search-backend outage no longer counts against the model.** `web_search` now reads
  SearXNG's `unresponsive_engines`: when a query returns nothing and two or more engines did
  not respond, the tool tells the model the backend may be unavailable, and each call's audit
  row records which case it was (`search_results`, `search_empty`, `search_degraded`,
  `search_unavailable`, `search_unconfigured`). A batch target whose run delivered nothing
  while every search that reached the backend failed this way (at least two) is marked
  `search backend unavailable: ...` at settlement and classed `infra`: out of the yield,
  never judged, retried like other infrastructure failures. The model's own report of
  "blocked" does not decide this, a timed-out target stays `timeout`, and a search that was
  never configured is not an outage. The batch page says how many targets were affected
  (`search_outage_targets`). `tret batch search-outages` lists earlier runs whose every
  search returned nothing and marks the ones an operator names; a marked row that was
  already judged stops counting, and a human review on it is kept.

- **`MissingGreenlet` in runs that searched documents another run was chunking.**
  `ensure_chunks` rolled back the run's whole session when a concurrent run won the
  `UNIQUE(document_id, ordinal)` race, expiring the run row mid-loop. Chunks are now
  inserted under a savepoint (a lost race is "already chunked"), and the harness
  reloads an expired run after a successful tool.
- **Thinking models lost their reasoning between tool turns.** OpenRouter
  `reasoning_details` (or the `reasoning` string; `reasoning_content` on the Kimi
  adapter) is kept on the assistant turn and replayed unmodified on later requests to
  the same model, as Kimi K3 and DeepSeek V4 require for tool loops.
- **Tool argument errors name the accepted parameters.** An unknown argument gets a
  did-you-mean and the full accepted list (required marked), unparseable JSON
  arguments say so, and the same failing call repeated three times gets a pointed
  reminder that also counts toward supervisor escalation. A live Kimi K3 run had
  repeated one misnamed argument 36 times. Non-object arguments are a tool error,
  not a crashed run, and a provider that rejects replayed reasoning gets the call
  once more without it.

- The Disclosure Collector harness now seeds routing objective `eco` within its standard-tier floor (an unedited harness is upgraded at boot): on the same 12 registers, `eco` (GPT-5.6 Luna, low effort) wrote 12/12 like `balanced` (GPT-5.6 Terra) at about a quarter of the cost and energy.

### Added

- **Batch scorecards, comparison and an evaluator.** Every batch gets a scorecard (yield,
  cost and Wh per acceptable result, reliability, outliers; infrastructure failures and
  timeouts never count against the model) and two batches of the same task can be compared
  row by row (`GET /api/batches/{id}/scorecard`, `GET /api/batches/compare`). Optionally a
  judge model scores each finished target against a rubric from a blind evidence pack, with
  a budget, relative scores, a batch review and human spot checks (`evaluation` on create,
  `POST /api/batches/{id}/evaluate`). The judge is named per batch or is the first entry of
  `TRET_BATCH_EVALUATOR_JUDGE` whose provider has a key (default Claude Opus 5.5, then
  Gemini 3.8 Flash for installs with only an OpenRouter key). See
  [docs/batch-runs.md](docs/batch-runs.md#scorecards-comparison-and-the-evaluator).

- **View a batch target's written files in the app.** On the Batches page, each file under
  a target's **Written files** opens in a large in-app viewer (previous/next across the
  target's files, Download, link to SharePoint): Markdown rendered with a source toggle,
  PDFs embedded, JSON as a collapsible tree with table views for `page_map.json`,
  `package.json`, `extraction_stats.json` and `links.json`. Served by the new
  `GET /api/batches/{id}/targets/{target_id}/files?path=` from the stored copy; `path`
  must match one of the target's `written_files` exactly, and text over 5 MB is
  download-only. See [docs/batch-runs.md](docs/batch-runs.md#viewing-written-files).
- **Attach documents from the chat composer.** A paperclip button and drag-and-drop
  on the composer upload files to the project's documents and attach them to the next
  turn (`document_ids` on `POST /api/chat/{id}/messages`); the model's user turn lists
  each attachment's id and filename so `read_document`, `search_documents` and
  `start_batch`'s `register_document_id` can use them, and the user message shows the
  attachments as chips linking to the Documents page. A turn with attachments is
  attached-only for document tools; the next turn without any is project-wide again.
- **Batches from chat and the command line.** The chat harness gains `start_batch`,
  `batch_status` and `batch_results`: a turn can start a durable prompt batch over
  inline rows or a CSV document, read how it is going and synthesise its results later,
  with a card in the chat linking to the batch. The batch's spend is added to the
  starting run's `delegated_cost_usd` as its targets settle; starting one from a chat
  needs the approver role. `tret batch create | start | status [--watch] | release |
  approve | finalize | list` drives the same API from a shell
  (`--url`/`TRET_URL`, `--token` or `--email`/`--password`, `--workspace`, `--json`). See
  [docs/batch-runs.md](docs/batch-runs.md).
- **Batches, with a generic prompt profile.** The Collections page and API are now
  Batches (`/api/batches`; `/api/collections` stays as a deprecated alias for one
  release). A new `prompt` profile runs any non-archived harness over the rows of a
  CSV: a template with `{column}` placeholders, one run per row, review off by
  default (or pause each target at its first draft finding of a chosen type), and
  three record files (`manifest.json`, `results.jsonl`, `results_summary.md`) that go
  to a SharePoint write target when one is set and are otherwise kept as Documents
  with a download route. Starting or releasing a batch now checks free space on the
  local capture store (`TRET_BATCHES_MIN_FREE_MB_PER_TARGET`, default 50 MB per
  target; 0 disables). The disclosure collection behaves as before. See
  [docs/batch-runs.md](docs/batch-runs.md).
- **Object storage for document bytes.** `TRET_STORAGE_BACKEND=s3` keeps uploads,
  fetched snapshots, imported SharePoint/Drive files and packaged page subsets in an
  S3-compatible bucket (Fly Tigris, AWS S3, MinIO) with a bounded local cache, so
  they survive a restart, a redeploy and a full volume. The default `local` backend
  is unchanged on disk. New `documents.storage_key` column (migration backfills it),
  `tret storage status` and the resumable `tret storage migrate --to s3`, and an
  optional `tret[s3]` extra (boto3). See [docs/storage.md](docs/storage.md).
- **Disclosure collection.** A run can now collect a public sustainability
  disclosure and keep a verified page subset of it, with a person approving every
  page decision. See [docs/disclosure-collection.md](docs/disclosure-collection.md).
  - `capture_source` stores the complete original of a public file (an issuer PDF,
    a workbook) as a `source_kind='web'` Document with its SHA-256, retrieval time,
    redirects, headers and a changed-source warning when `expected_sha256` does not
    match. A file over `TRET_EGRESS_CAPTURE_MAX_BYTES` (60 MiB) is refused rather
    than truncated, and `TRET_EGRESS_CAPTURE_MAX_PER_RUN` bounds attempts per run.
  - `propose_package_map` records a draft `package_map` finding: which physical
    pages of a captured PDF form the disclosure, with explicit ranges for embedded
    statements, incorporated sections recorded and retained in full, and exclusions
    with reasons. It packages nothing.
  - Approving a `package_map` runs the deterministic packager (Poppler `pdftotext`,
    with a `pypdf` fallback recorded as such): the retained PDF, a page map, a link
    audit, layout and raw page-referenced text, extraction stats and a package
    record, each registered as a `source_kind='package'` Document. The source is
    re-hashed first, output is verified before it is published, a failure leaves
    nothing behind, and `POST /api/findings/{id}/package-retry` reruns a failed
    package. `poppler-utils` is now in the Docker images.
  - `propose_connected_write` accepts a `document_id`, uploading a stored Document
    unchanged (up to 25 MB) to a relative path under the target's `tret/` folder,
    pinned to the SHA-256 the approver saw.
  - **Collection runs.** A register of target companies (CSV or JSON, up to 500
    rows, with warnings when the sample is thinner than the briefing asks) is
    collected one engine run per target on the Disclosure Collector harness.
    New `collections` and `collection_targets` tables hold the register and each
    target's run, outcome, page-map findings and uploaded files; the target
    status is re-derived from those facts, never set by hand. `/api/collections`
    (create, list, detail, start, pause, resume, release, per-target retry and
    retry-write, a records preview, finalize) is read-open to members and
    approver-only for every change, and the Collections page drives it: a
    first-batch gate with Release, a review queue of draft page maps, and a
    per-target table. New tool `report_collection_outcome` is how a target's run
    scores itself (captured, substituted, gap or blocked, with the dates,
    framework and URLs it established). `POST /api/findings/decide-batch`
    approves or rejects several findings in one request, each decided as the
    single approval would be. With auto-write on, approving a map uploads that
    package's files under the write target's `tret/` folder; finalize writes
    `manifest.json`, `execution.json`, `exception_log.json`,
    `target_register.json`, `SHA256SUMS.txt` and `results_summary.md`.
    Uploads replace, attributed to
    each map's approver; finalize can be repeated (it overwrites the six files,
    `SHA256SUMS.txt` last) and is refused while targets are busy or maps are
    undecided. Retry covers `failed`, `gap`, `rejected` and `write_failed`, keeps
    earlier attempts and their cost in `history`, and a run that failed but proposed
    maps is judged by them. Collection status: running, then review, then gate, then
    completed. Settings `TRET_COLLECTIONS_MAX_CONCURRENT` (3) and
    `TRET_COLLECTIONS_RUN_TIMEOUT_SECONDS` (1200). A restart re-settles in-flight
    targets (a killed run becomes failed) and pauses a collection that still has
    pending targets for an operator to resume; no target launches during shutdown. See
    [docs/disclosure-collection.md](docs/disclosure-collection.md#6-collection-runs-batches).
  - `TRET_EGRESS_CAPTURE_ANY_PUBLIC_HOST` (default off): `capture_source`, and
    only it, may fetch an original from any public https host, because issuers
    serve reports from CDNs nobody can allowlist ahead of time. `fetch_url` and
    `web_search` stay behind the allowlist; the address, https, port, size and
    PDF checks are unchanged.
  - The capture ceiling `TRET_EGRESS_CAPTURE_MAX_BYTES` now defaults to 60 MiB
    (was 25 MiB).
  - `upload_connected_file` takes an optional `max_bytes`; a collection uploads
    package files under the capture ceiling instead of the 25 MB import cap.
- **Archive a team.** `POST /api/workspaces/{id}/archive` (owner only, team
  workspaces only, the workspace name typed back as confirmation) soft-deletes
  a workspace: `workspaces.archived_at` is set, pending invites are revoked,
  the workspace drops out of every membership list, switch and invite links
  to it refuse, and its name may be reused. Every row in it is kept.
  Settings gains an "Archive this team" panel for owners. Extensions may
  refuse through the workspace gate with action `"archive"`.
- **`users.email_verified`.** A real column replaces the "has a password
  hash" stopgap that gated pending-invite listing and invite redemption. It
  follows the IdP's `email_verified` claim on every OIDC login, is true for
  administrator-created password accounts, and the migration backfills true
  for existing password accounts.
- **Stop works on a wedged run.** The engine now knows which runs this
  process is executing. Cancelling a run that is queued or running with no
  live task behind it (crashed task, missed by the startup sweep) marks it
  failed after a 30-second grace period, ends any open event stream, and
  frees the conversation it was blocking. The cancel response reports
  `{ok, live, marked}`.
- **Error boundary.** A render error in one view shows "This page hit an
  error" with Try again and Reload, leaving the sidebar and workspace
  switcher usable, instead of blanking the whole app.

### Changed

- **Disclosure collections from chat; large-PDF extraction and packaging limits;
  Disclosure Collector cap $8.** `start_batch` takes `profile: "disclosure"` with a
  register CSV (inline or an attached document) and a write target, and the chat card
  shows the profile and any register warnings. The text-extraction budget's cap rises to
  600 s (a 600-page registration document is no longer cut off), and packaging's source
  check reads only the retained page ranges and is skipped with a recorded warning when
  Poppler fails on the source, instead of failing the target. The seeded Disclosure Collector's per-run
  cost cap is now $8 (was the $5 engine default); an unedited harness is upgraded at boot,
  an edited one keeps its own. See [docs/batch-runs.md](docs/batch-runs.md).
- **Collection runs now sit on a generic batch orchestrator** (`tret/batches/`,
  with a `BatchProfile` seam; the disclosure code moved to `profiles/disclosure.py`).
  `/api/collections`, prompts and record files are unchanged; a migration adds
  `profile`, `harness_id`, `parent_run_id` and per-target `label` / `task_input`.
  Finalize now returns 409 while a target failed on an I/O or storage error (send
  `{"force": true}` to override), and create warns about known-URL hosts the
  research allowlist would make `fetch_url` refuse.
- **Collection runs stop searching when they cannot fetch.** `web_search` is capped
  per run (`TRET_EGRESS_RESEARCH_MAX_SEARCHES_PER_RUN`, default 12), and a fetch or
  capture refused by the research allowlist now says the host is not allowlisted,
  that searching again will not help, and that an operator must add it; the search-cap
  error names the hosts refused that run.
- **Routing floor.** `model_policy.min_cost_tier` (default none) excludes models
  below a tier on every automatic routing path, the mirror of `max_cost_tier`. The
  seeded Disclosure Collector now requires the standard tier, and an unedited
  collector with the previous seed policy is upgraded at boot.
- Energy figures are labelled by what they are: the headline **Energy** is
  facility energy (IT energy × PUE, the basis for the carbon figure); **IT
  energy (before PUE)** is shown as the secondary figure; a run still
  streaming shows **live estimate**, a finished run **final**. The Emissions
  dashboard uses the same labels. No computation or stored value changed.
- **OpenRouter requests are zero-data-retention by default.** With
  `TRET_OPENROUTER_PROVIDER_PREFS` unset or blank, every OpenRouter call now
  sends `provider: {"zdr": true, "data_collection": "deny", "ignore":
  ["moonshotai"]}`, and the deterministic fallback table no longer lists
  `openrouter/moonshotai/kimi-k3`. An explicit value replaces the default
  (`{}` sends nothing). Direct `kimi/*` models still run, on your own
  `TRET_MOONSHOT_API_KEY`. See [docs/hardening.md](docs/hardening.md) §10 and
  [docs/upgrading.md](docs/upgrading.md).

### Fixed

- **Confirmation prompts no longer depend on `window.confirm`,** which some embedded
  browsers (such as the Claude desktop app's browser pane) suppress, so Finalize, Clear
  overrides and the pack-builder deletes silently did nothing there. They now open an
  in-app dialog: Enter confirms, Escape cancels, and focus returns to the button.
- **S3 cache eviction thrash.** With the cache cap below the never-evicted floor, every
  `put` or `local_path` unlinked every other blob older than 60 s and concurrent readers
  lost files ("The stored source file is missing"). Packager outputs under `packages/`
  are now ordinary cache after the run (pinned only while it runs), eviction accounts
  the cap over evictable files and re-checks each file before unlinking, writers
  re-create a pruned directory, `local_path` re-downloads a file that vanished
  underneath it, and `tret storage status` reports the pinned/in-progress floor.
- **Collections page: Max iterations field.** The New collection form now sends
  `max_iterations` (1–50) as the docs described, and the collection header shows the cap.
- The OAuth connection callback refuses a workspace that was archived after
  the authorize step.
- The public-address check on outbound requests now refuses carrier-grade NAT
  addresses (100.64.0.0/10), which the earlier private-range list missed. It
  applies to every egress class, not only captures.
- **Lessons from the first live 12-company collection run.** `propose_package_map`
  refuses a stem another map in the same run already uses, the collection prompt
  asks for `<slug>-container-<topic>` stems, and a collection refuses to write two
  packages whose file names collide (three HSBC methodology documents had shared one
  stem and replaced each other on SharePoint). A captured file is written atomically
  and an existing content-addressed copy is kept rather than rewritten (a copy owned
  by another user had made the capture fail). Text extraction of a captured PDF over
  2 MB keeps its 180 s wait and grows beyond it with size (30 s plus 4 s per MiB,
  at most 240 s), and Poppler is now allowed the same time instead of being
  stopped at 120 s while the caller was still waiting, which is what left 15 MB and
  48 MB annual reports with no text. Upload-session chunks
  to Microsoft Graph get 180 s instead of 60 s, and a transport error without a
  message is named by its type. Target slugs transliterate ø, æ, ß and friends and
  drop a trailing "and" (Ørsted, "& Co."). `results_summary.md` carries the blocked
  or gap reason the run reported.

## [0.2.0] — 2026-10-15

### Added

- **Verdicts you can read.** Approvals and the run page render a
  `divergence_verdict` as a card: verdict, reason code, confidence, the
  methodology note and the cited dataset values, with the raw payload behind
  a fold and every retrieved value behind another. The run page lists each
  finding a run recorded with its status. `record_verdict` now tells the
  model what it recorded and asks it to state the verdict in its answer.
- **One verdict per case.** A new draft `divergence_verdict` for the same
  site and peril supersedes the older draft in the same project (status
  `superseded`, cross-linked through `supersedes` / `superseded_by` on the
  finding). Approved and rejected findings are never touched. Verdicts of
  `insufficient_data` are stored with status `noted`: they stay on the run
  and in `GET /api/findings`, but leave the approval queue, since the data
  request filed with them is the actionable item. The portfolio divergence
  rollup skips superseded rows.
- **Chat stop and resume.** A Stop button cancels the reply in flight.
  `GET /api/chat/{id}` reports `active_run_id` (the newest live top-level run
  on the conversation, under an hour old); the page re-attaches to it after a
  reload instead of forgetting the run, and a second send while a reply is
  live is refused with 409 rather than starting a second paid run.
- **Invites that explain themselves.** `POST /api/auth/invites/{token}/accept`
  returns 200 and switches to the team when the caller already redeemed that
  invite (it used to say "invalid or expired"), 410 with a reason for a
  revoked or expired invite, and 404 only for an unknown token or someone
  else's invite. `GET /api/auth/invites/pending` lists the caller's own open
  invites, and the first-run screen offers to accept one, or to switch to a
  team the user already belongs to, before it offers credits.
- **Routing errors that say why.** "No candidate models" now reports how
  many catalog models were considered and why each was excluded (no provider
  key per provider, above the policy's cost tier, not in the allowed list,
  no tool support), and logs the same breakdown.

- **Water consumption.** Every new run records an estimated water figure next
  to its carbon: on-site cooling water (IT energy × site WUE, default 0.375
  L/kWh from LBNL 2024; 0 for local runs) plus power-generation water
  (facility energy × grid water factor, default 4.81 L/kWh, the WRI 2020 world
  average, hydro evaporation included). Consumption basis only, with a ÷3/×3
  judgment band. Stored as `energy_accounting.water`; returned by
  `GET /api/analytics/emissions`, the what-if endpoint and deliverable exports;
  configurable through a `water` block in the workspace emissions settings and
  `TRET_WATER_*` env vars; shown on the run page, the Emissions dashboard
  (Water view), the what-if drawer and the settings. Runs recorded earlier
  show "Not recorded", never 0. Method and sources:
  [docs/water-methodology.md](docs/water-methodology.md).
- **Per-upstream water disclosures.** A settings layer may carry
  `water.upstreams.<google|aws>` cooling-water figures, selected per call by
  the same `served_by` identity as per-upstream PUE. Entries must declare
  `water_basis: "consumption"` and `denominator: "it_energy"`, so a
  withdrawal-basis WUE cannot be entered as one. What-if scenarios that name no
  water keys now keep each run's recorded water factors.
- **Method v3 preview.** Every server-side run now also records a parallel
  emissions estimate under the revised `facility_v3` method (Kith method lab,
  2026-10-01), stored additively in `runs.routing["method_v3"]` and returned as
  a new optional `method_v3` field on run detail (`GET /api/runs/{id}`, slim;
  `?v3=full` for the whole block) and on the chat turn payload, null for runs
  that predate it. It is labelled a preview and never replaces `co2e_g`,
  `energy_accounting`, cost, analytics or exports, none of which change; the
  run `routing` field is returned without it. The run receipt shows it as a
  small secondary line.
- **New optional evidence keys.** Overhead (router / compaction) call records
  gain `served_by`, and per-call records in `model_timeline` gain
  `reasoning_requested`; both are additive and absent or null on older runs.
  Curated catalog entries may carry an `openrouter_id`.

- **TypeScript SDK (`@tret/sdk`, `sdk/typescript/`).** A zero-dependency
  client for a running tret server, for Node ≥ 18, Electron and the browser
  (ESM + CJS + types). It covers auth (bearer token, session cookie or none),
  harnesses, packs, documents, runs, findings and `version()`. `runs.events()`
  streams a run as a typed `AsyncIterable` of every event the engine
  publishes, with its own SSE parser over `fetch` that reconnects on its own.
  `runs.complete()` creates a run, streams it to the end and returns the run,
  its findings and a `Receipt` with the Python SDK's fields; `null` there
  means unavailable, never zero. Errors are typed: `TretAuthError`,
  `TretNotFound`, `TretRateLimited`, and `TretBudgetRefused` for gate
  refusals, including a run refused by the pre-run gate. Request/response
  types are generated from a committed OpenAPI snapshot, which CI regenerates
  (`backend/scripts/dump_openapi.py`, no database needed) and diffs. Not on
  npm yet; [docs/embedding.md](docs/embedding.md#typescript) and the package
  README cover installing it from a checkout. A reconnect always goes back to
  the stream before it reads the run record, so a run that finished while
  the connection was down still delivers its trailing events. A 2xx that is
  not JSON (an SPA shell) is a `TretError`, not a parse crash.
  `complete()` asks for up to 500 findings, the server's cap.
- **`GET /api/version`** returns `{version, git_sha}`. It is unauthenticated,
  like `/api/healthz`. The sha comes from `TRET_GIT_SHA` (set it when
  building an image), else from `git rev-parse HEAD`, else `null`. The `git`
  answer is used only when the repository's top level is the tret checkout
  itself, and it is read off the event loop, once per process.
- The OpenAPI schema now lists the two accepted `action` values on
  `POST /api/findings/{id}/approval`. The body (`{action, note}`) and its
  validation are unchanged.

### Changed

- **A session always has a workspace.** A browser session for a user with
  several memberships lands on a default workspace (the cookie's workspace if
  still a membership, else the most recently joined team, else the first
  membership) instead of a 409 that left every workspace call failing until
  the user picked one. Bearer (API) callers keep the explicit contract: a
  missing or wrong `X-Tret-Workspace` header is still a 409.
- Password login redeems pending invites the way OIDC login does.
- Creating a team whose name matches one the caller already owns is a 409.
- Switching, creating or joining a workspace updates the UI in place; it no
  longer needs a reload.
- Findings carry two new statuses, `noted` and `superseded`, next to `draft`,
  `approved` and `rejected`. Clients that filter by status should expect
  them; neither can be approved.

### Fixed

- Saving the emissions settings form no longer deletes settings the form does
  not show (`energy_strategy`, `model_overrides`, `pue.upstreams`, grid rows for
  other providers or regions, the embodied GPU model). The form previously
  rebuilt the whole document on save.
- Tenancy isolation tests now also cover run children, run events, method
  runs and deliverable exports.

## [0.1.0] — 2026-09-29 — first public release

tret, an open-source AI workbench: a harness platform for running LLM agents
against real work with an audit trail, approvals, and an honest cost line.

### Added

- **Workbench and chat.** Chat-first UI with runs, run audit, approvals,
  delegated sub-runs, and a harness builder; harnesses link one or more domain
  packs.
- **Multi-provider routing.** OpenRouter, Anthropic, OpenAI-compatible and
  local model servers behind one interface, with an LLM router, routing
  preview (model choice and cost range before a run starts), bounded
  exploration, prompt caching, and per-run budgets.
- **Delegation.** `delegate_parallel` and `spawn_subagent` tools with limits,
  retries, and cancellation, shown as child runs in the UI.
- **One door to the internet.** A single egress chokepoint (`TRET_EGRESS`),
  optional web research through a bundled SearXNG, and zero-cloud operation
  with a local model.
- **Ecological cost line.** Per-run energy and emissions estimates with a
  layered factor model (workspace overrides, grid zones, what-if recompute);
  methodology in [docs/emissions-methodology.md](docs/emissions-methodology.md).
- **Grounding check.** Chat replies flag numbers that don't trace to retrieved
  data or the conversation.
- **Domain packs.** Pack format, validator, archive import/export, an in-app
  pack builder, and a registry client; ships a climate-risk pack.
- **Connections.** Microsoft 365 and Google Drive connectors
  ([docs/connections.md](docs/connections.md)).
- **Security and operations.** OIDC and password login, workspaces and roles,
  production boot checks, security headers, single-instance lock, non-root
  container image, and a hardening guide ([docs/hardening.md](docs/hardening.md)).
- **Install and deploy.** One-command installer, Docker Compose stack, and
  templates for Fly.io and Render.
- **Telemetry, off by default.** Optional anonymous aggregate usage reports
  that an admin must opt in to ([docs/telemetry.md](docs/telemetry.md)).
- **Approve all sections.** Deliverables, and the Approvals page for a drafted
  section, offer "Approve all N draft sections" for one deliverable after an
  inline confirm. Each section still gets its own named approval, tagged as
  coming from the batch action. Only each section's latest draft is approved,
  and a section whose draft changed after you confirmed is skipped.
- **Pending counts in the sidebar.** Approvals shows how many findings are
  waiting for a decision, and Deliverables how many deliverables have sections
  still awaiting approval. Both refresh every 30 seconds and immediately after
  a decision.

[Unreleased]: https://github.com/kith-ai-lab/tret/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/kith-ai-lab/tret/releases/tag/v0.2.0
[0.1.0]: https://github.com/kith-ai-lab/tret/releases/tag/v0.1.0
