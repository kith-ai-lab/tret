# Disclosure evaluation engine

Experimental, off by default. Stage 1 (`docs/disclosure-collection.md`, "Stage 1 normaliser")
turns each captured report into one Markdown file. Stage 2, described here, finds the passages
of that file that cover a fixed set of **modules**.

Switch: `TRET_DISCLOSURE_EXTRACT=on`. While off, the `disclosure_extract` batch profile refuses to
create or launch batches (409 with the reason) and the `/api/report-extractions` routes are a 404.

## Modules

A module set is a YAML file (`version` must be a quoted string, `"0.1"`; an unquoted `1.10` would be read as the number 1.1 and is refused): `module_set` (slug), `version`, and per module a `slug`, `title`,
`definition` (what counts), `include` and `exclude` bullet lists and `max_words` (default 4000).
`tret/evaluation/modules.py` validates it; a bad file is refused with the reason.

The built-in default (`tret/evaluation/data/modules-v0.1.yaml`, `kith-climate@0.1`) has four modules:

| slug | what it covers |
|---|---|
| `physical_climate_risk` | hazard identification, asset or site specificity, financial impact, physical-risk scenario analysis, adaptation |
| `targets_and_transition` | emissions targets (scope, base year, near and long term, SBTi status), interim milestones, transition plan, decarbonisation levers |
| `governance_and_capex` | board and committee oversight, management responsibility, incentive links, actual capital allocation (CapEx, EU Taxonomy-aligned CapEx and OpEx) |
| `sensitive_framing` | missed or withdrawn targets, restatements of baselines or prior years, boundary exclusions or changes, and how the report explains them |

`TRET_DISCLOSURE_MODULE_SET` names a file to use instead. A private pack can supply a tuned set that
way. The set (not the path) is copied into the batch's settings at creation, and every extraction
records `module_set@version`, so a changed set sits beside earlier results.

## Block ids and verbatim cutting

`tret/evaluation/blocks.py` splits a normalised report deterministically: each `## Page N` (or ESEF
`## Section N`) unit into blocks. A paragraph is a blank-line separated run of lines, a whole
Markdown table is one block, a heading is its own block. A block id is `p{page}.b{n}`
(`s{n}.b{k}` in a section). The model is shown the text with every block prefixed `[p12.b3]` and
answers with ids only. `cut(start, end)` returns the original text of the blocks in between, across
pages, without ids or page markers; blocks are joined with one blank line. Nothing the model
writes ends up in a module. Every id is checked against the segmentation; unknown or reversed spans
are dropped and listed in the extraction's `issues`.

## Windowing

A report larger than one call is cut into page-aligned windows (a page bigger than the window is split at block boundaries; a single block bigger than the window fails that window with an issue). A span or evidence block must lie inside the window the model was shown. Page markers count only when sequential (`## Page N` after page N-1), as in `services/page_check.split_pages` of about `TRET_EXTRACT_WINDOW_TOKENS`
(default 120000, estimated as chars / 4), one model call each. Windows merge deterministically:
frameworks are the union; assurance comes from the window that cites a valid block (the strongest
level wins); the NACE proposal with the highest confidence wins; module spans are concatenated and
a module is present when any window says so and a valid span survives. Overlapping or adjacent
spans are joined. A module above its `max_words` keeps its highest-confidence spans and is flagged
`truncated`. `present=false` is a valid answer. If some windows fail the extraction is `partial`; if
all fail, `failed`.

## Model choice: routing, never pins

Every call goes through the model router (`tret/engine/routed_call.py`) with the batch's **model
policy**, asking for a context window of at least input plus output tokens. A policy that pins a model
is refused. The policy is an auto policy such as `objective=eco,open_weights=prefer`, optionally
`allowed` and `max_cost_tier`, given with `--policy` (JSON, or `key=value` pairs, `allowed` separated by `|`).
The run records the routing decision and its rationale (`Run.routing`, with one entry per call under
`structured_calls`). One retry on a transient provider error or an invalid JSON answer; a context
overflow or a provider refusal fails clearly.

## How it runs: direct batch targets

A batch profile with `direct = True` still gets a `Run` row per target (task type `structured_call`) under the system-managed **Disclosure Extractor** harness (no tools, created on first use per workspace; never the Disclosure Collector),
so cost caps, workspace budgets and credit gates, pause-on-credit, post-run hooks (billing) and the
runs UI work as for any run. `Run.cost_usd` is the catalog price, `Run.reported_cost_usd` the
provider-reported cost when there is one (else the catalog price), and energy and carbon come from
the same accounting the agent harness uses. These runs are excluded from `run_outcomes`, so they are
not evidence for the router until extraction quality is scored.

## Running it

```
tret disclosure normalise --batch <collection batch id>
tret disclosure extract --from-batch <collection batch id> --dry-run --policy objective=eco
tret disclosure extract --from-batch <collection batch id> --policy objective=eco
```

`--dry-run` prints the number of reports, windows, estimated input tokens and a cost range from the
catalog (cheapest to dearest model; the router picks the real one) and calls nothing. Without it a
**draft** batch is created; start it with `POST /api/collections/<id>/start` (or in the UI) so the
running server executes it. `--only-missing` skips reports already extracted at this extractor
version and module set; `--limit N` takes the first N reports.

When a report's company has no `sec_sic` or `manual` classification, the extractor's NACE proposal is
stored as an `extractor` row in `company_classifications` (key: cik, lei or ticker, else the target
slug) with its confidence and evidence `{document_id, page, block}`.

### Normaliser worker queue

`TRET_DISCLOSURE_NORMALISER_WHERE` (`inline` by default, or `worker`) says where a queued report is
converted. `services/normalise.py::enqueue_normalise(session, document, *, force=False, settings=None,
source_kind=None)` creates or reuses the document's `DisclosureReport` with `status="queued"` and converts
nothing in `worker` mode; in `inline` mode it converts at once, as `normalise_document` does. A forced
requeue of a good (`normalised`/`quarantined`) report keeps its status and Markdown and only sets
`metrics.requeue`. `source_kind="pdf"|"esef"` (default `None` keeps detection by filename and
`meta.provenance`) tells the normaliser how to read a document detection would refuse, such as a `.zip` or
`.xbri` ESEF draft uploaded without `esef_filing` provenance. The choice is kept on the report row
(`metrics.source_kind`) so the worker uses it; the document's own `meta.provenance` is never touched.

`tret disclosure normalise-worker [--once] [--poll SECONDS]` is the worker. Claiming is one transaction:
`SELECT ... FOR UPDATE SKIP LOCKED` picks the candidate (first-time `queued` rows before forced reruns, then
oldest first), then a conditional `UPDATE` repeats the claimable condition, so two workers never take one row
(sqlite tests: the loser's `UPDATE` matches nothing and it picks again). The claim writes a random token and
an attempt count into `metrics` and starts the heartbeat in `updated_at`. While a conversion runs no
transaction is open; a heartbeat task refreshes `updated_at` every minute only while its token still holds
the row, and is stopped before the final write, which lands only if the token still holds the row (otherwise
the result is discarded). A claim whose heartbeat is older than 30 minutes goes back to the queue, and a row
claimed three times without finishing ends `failed` ("normaliser crashed 3 times"; a good report just records
`metrics.last_error`). A conversion that raises is recorded as a failure and the loop carries on.

On SIGTERM or SIGINT the worker lets the current conversion finish for up to 20 s, then abandons it: the
conversion child is killed, the row is released back to `queued` (token cleared, attempt not counted) and the
process exits. A claim made while stopping is released at once. While `TRET_DISCLOSURE_NORMALISER` is off the
worker does not exit: it logs one warning and idles (still honouring SIGTERM), so a process group does not
crash-loop; exit code 2 stays for bad arguments. Batch normalisation (`tret disclosure normalise`) is
unchanged and always inline.

### One report outside a batch

`evaluation/extract_one.py::extract_report(db, *, workspace_id, report_id, model_policy=None,
created_by=None, services=None)` runs the same extractor on one normalised report with no batch and no
batch target, as a real `Run` through `engine/direct.execute_direct` (cost caps, the billing pre-run
gate, post-run hooks, energy and the runs UI apply as for a batch). It returns the run id and runs in the
background; poll `extraction_status(db, report_id, run_id=...)` (`running`, `extracted`, `partial`,
`interrupted` (cancelled by a shutdown, safe to retry), `failed`, `none`). One extraction per report at a
time: a second call while one is queued or running is refused with 409. The app's shutdown drains them, then
cancels what is left (run `cancelled`, error `interrupted by shutdown`). The result has no batch target, and the peer pools only read extractions that belong
to one, so such a report (a client draft) is never a pool member and never displaces a peer.

## Tables and API

`report_extractions` (one per report, extractor version and module set: metadata, windows, issues,
status) and `report_modules` (one per module: present, spans with pages, text key and sha256, word
count, confidence, truncated). The text is in the blob store under `extractions/<report>/<version>/<module set>/<module>.md`, so two module sets never share a blob. An ESEF section's number is in `start_section`/`end_section`, never in `start_page`.

A result never replaces a better stored one: a `failed` extraction never overwrites an `extracted` or `partial` one, a `partial` never overwrites an `extracted` one. The attempt is recorded in the kept extraction's `issues` (`later_attempt_not_stored`). `models` lists every model that answered.

* `GET /api/disclosure-reports/{id}/extractions`
* `GET /api/report-extractions/{id}`: with its modules
* `GET /api/report-extractions/{id}/modules/{module}/text`: the verbatim text
* `GET /api/report-extractions/review`, `PUT /api/report-extractions/{id}/review`: the review list (below)

`report_modules` also carries the claim density (`claim_count`, `claim_density`, `claim_counts`,
`density_version`, null for an absent module) and `extraction_reviews` the review decisions.

## Claim density

A word count rewards length: a module that says little in many words scores like one that commits to
numbers, dates and named places. `tret/evaluation/density.py::claim_density(text)` counts the
checkable specifics in a module's text, as a counter-signal to `word_count` for length bias when
Engine 1 compares reports. It is a regex counter with no model call, so the same text always gives the
same numbers. `claim_density` is claims per 100 words, over the same word count as
`report_modules.word_count`; `claim_counts` is the breakdown.

A token is counted once, in this order (a matched span is masked before the next category):

1. **currency**: an amount with a symbol (`€ $ £ ¥`, `US$`) or ISO code before or after it, with an
   optional scale word: `€12.5 million`, `USD 2.3bn`, `50 million euros`.
2. **date**: full dates, day and month, month and year, `Q3 2024`, `H1 2025`, `FY2024`/`FY24`, and
   stand-alone years 1900 to 2100 (a year followed by a unit, `2025 tCO2e`, is a quantity).
3. **unit**: a number or range with `%`, percent, basis points, `tCO2e` and variants, tonnes, `kWh`
   to `TWh`, `kW` to `GW`, `GJ`, `m³`, litres, `ha`, `km`, `°C`, `ppm`, with an optional scale word.
4. **number**: any number left over (`14 suppliers`; `5-10` is one).
5. **site**: one to four capitalised words before a site noun (`Rotterdam refinery`, `Port Hedland
   terminal`), `Gigafactory Berlin`, `Port of Rotterdam`. Leading generic words (`The`, `Our`,
   `Each`...) are dropped, so `Our refinery` is not a site.

So `42% by 2030` is one unit and one date, and `1,234,567 tCO2e` is one unit. Ignored first: page and
section markers, heading numbering (`1.2.3 Title`, `## 4.1 Targets`; a bare `2.5 Million tonnes` is a quantity), list markers (`1.`, `(a)`), footnote markers
(`[12]`) and superscripts, URLs, and cross-references whose number names a place in a document
(`Scope 3`, `Table 4`, `Article 8(1)`, `ISO 14001`, `ESRS E1`, `p. 12`; a year or a `3,400`-style number after one is the next claim, not part of the reference). Known limits: it counts
tokens, not distinct facts (a figure repeated in a table counts every time), it does not read
spelled-out numbers, and a sentence-initial capitalised word before a site noun counts as a site name.

`DENSITY_VERSION` (`claims-1`) changes with any rule. The extractor fills the columns when it stores a
module; `tret disclosure claim-density --from-batch <id> [--force]` fills or refreshes them for
modules at another version (or all, with `--force`). A module whose text is missing from the blob
store is skipped and counted.

## Extraction review list

`tret disclosure review-list --from-batch <id> [--kind K] [--all]` and
`GET /api/report-extractions/review?batch_id=&kind=&include_resolved=` list what a human should look
at, most severe first. The list is computed from the stored extractions on every call (a rule or
threshold change applies at once); only the reviewer's decision is stored.

| kind | when |
|---|---|
| `extraction_failed`, `extraction_partial` | the extraction's status (a failed one lists only this) |
| `nace_low_confidence` | the company's effective classification is the extractor's own, below the confidence floor |
| `nace_missing` | the company has no classification at all |
| `gics_disagrees` | the effective classification is not manual and the register's GICS sector does not fit it |
| `module_low_confidence` | present module below the confidence floor |
| `module_present_no_text` | present but no text or zero words |
| `module_truncated` | cut to the module's `max_words` |
| `module_low_density` | 100+ words and fewer claims per 100 words than the floor: likely boilerplate |
| `span_issues` | one per (issue kind, module) of `invalid_span`, `reversed_span`, `present_without_valid_span`, `invalid_block` |

Floors: `TRET_DISCLOSURE_REVIEW_MIN_CONFIDENCE` (0.6) and `TRET_DISCLOSURE_REVIEW_MIN_DENSITY` (0.5).
Each item has a stable `item_key` (`status`, `module:<slug>:low_confidence`, `nace:low_confidence`,
`issue:invalid_span:<slug>`...). `PUT /api/report-extractions/{id}/review` with
`{item_key, decision: accepted | dismissed | fixed, note}` (approver role) records a decision, and a
decided item is hidden unless `include_resolved` / `--all`. A NACE problem is fixed with
`PUT /api/company-classifications/manual`, then marked `fixed`. The three NACE kinds are about the company, so each is listed once per company, on its most recent non-failed extraction. Status items have the keys `status:failed` and `status:partial`. Re-extracting a report (a result that replaces the stored one) deletes that extraction's decisions, so the new result gets a fresh review. The GET takes `limit` (default 500, max 5000) and `offset` and returns `total`. `batch_id` is the source collection
batch or the extraction batch.

## Jury selection and per-pass freeze

Engine 1 judges pairs of report modules with a jury (one juror per match, rotated across model
families, plus a 10% double-judged sample); Engine 2 makes one sealed call. Both must run on models
chosen by the router, shown before any spend, and held fixed for the whole measurement pass.
Switch: `TRET_EVAL_JURY=on` (the HTTP routes are a 404 while off; the CLI preview is not gated).

**Workspace allowlist.** `TRET_EVAL_WORKSPACES` is a comma-separated list of full workspace UUIDs. Empty
(the default) means every workspace. When it is set, every evaluation HTTP surface (`/api/eval/*`:
tournaments, anchor sets, jury, credibility, divergence; the report extraction and review routes; the
peer taxonomy routes) is a 404 for a workspace outside the list, the same 404 as a feature that is off
(`config.eval_workspace_allowed`, applied by the `require_eval_workspace` router dependency, after the
feature check). The CLI is not restricted.

**Why this is not a pin.** A model is never named: the policy (objective, `allowed`, cost ceiling,
`open_weights`) constrains, a family is a label (`openai`, `google`, `meta`, ...; `router_llm/families.py`),
and the router picks. Within one pass the pick is made once, recorded and frozen, so the instrument
does not change under the measurement; exploration is off inside a pass. The next pass asks the
router again and may pick differently. That is selection per pass.

**How jurors are ranked.** `ModelRouter.route_jury` takes the models the policy permits (the same
filters as normal routing: provider keys, `allowed`, cost ceiling and floor, open-weight preference,
ZDR, context window; a model that cannot hold the prompt is never a best-effort juror), orders them
with the router's evidence-led ordering (`candidate_sort_key` over the pooled priors, ties by model
id), drops models in a provider-error cooldown, and takes the best-ranked model of each distinct
family until k. It makes no model call of any kind, not even the router's own LLM step. Fewer than k
distinct families is an error that says how many there were and why the rest were excluded; it never
returns a short jury. `distinct_authors=false` allows several models of one family.

**What is recorded** (the `JurySelection`, stored whole in `routing_freezes.selection`): per pick the
model, family, rank, the evidence used (tier, runs, quality) and a plain-English `why`, plus the
next-best models of the same family; the families that were eligible but not seated; the models
excluded and why; the policy, k, objective, ranking version (`jury-v1`), router version, priors
version and timestamp. `routed_json_call(..., freeze=selection, juror_index=i)` then calls the frozen
model with no new routing decision (the decision is marked `frozen` with the freeze id); a retry stays
on the same model, and if that model is gone the call fails rather than falling back. Runs made by a
juror or the sealed call carry the `_eval_juror` / `_eval_sealed_call` task-input marker and never
become `run_outcomes` rows or router evidence.

**Policy still applies to a frozen call.** The frozen model skips routing, not the policy: the call's
own policy (cost ceiling and floor, `allowed`, open weights, ZDR, provider key) is checked against it,
and a model outside it fails the call with `frozen_outside_policy`; nothing else is tried. A
frozen model that has left the catalog or lost its key fails with `unroutable`, likewise without a
fallback. Local models are seated on a jury only when their context window is known and holds the
requested `min_context_window` (normal routing exempts local models from that filter). Without a
prompt size, ranking reads the priors of the size band of `min_context_window`.

**Families** are the publisher's lab (`router_llm/families.py`), so a model derived from another
lab's (nemotron on Llama, an R1 distill of Llama) counts as the publisher's family. A family
key for `task_family` priors is scoped to the caller's workspace on the server; the HTTP API takes none.

**Previewing.** No model is called and nothing is stored:

```
tret eval jury-preview --k 3 --policy-json '{"objective":"balanced","open_weights":"prefer"}' --min-context 60000
POST /api/eval/jury/preview   {"model_policy": {...}, "k": 3, "min_context_window": 60000, "purpose": "eval_jury"}
```

Freeze with `POST /api/eval/jury/freezes {"pass_ref": "...", "purpose": "eval_jury" | "sealed_call", ...}`
(workspace approver). Repeating a `pass_ref` (or a concurrent request for it) returns the stored selection and never re-picks; a
`k=1` freeze is Engine 2's one model per pass. `GET /api/eval/jury/freezes/{id}` reads one and
`POST .../release` ends the pass (the record stays; a released `pass_ref` is not reused).

Note: on a self-hosted install with `TRET_LOCAL_PROBE_TOOLS` on and a local model server configured,
the first preview in a fresh process warms the model catalog, which may probe local models for tool
support (a call to your own server, no cost). The probe lives inside catalog discovery and is not
skipped for previews.

## Tournament (Engine 1)

Engine 1 rates how well each company discloses one module (for example physical climate risk)
against its industry peers, by pairwise judgement rather than a score on a scale. Off by default:
`TRET_EVAL_TOURNAMENT=on` (and `TRET_EVAL_JURY=on`, because the jury is seated through the freeze
above). `TRET_EVAL_TOURNAMENT_CONCURRENCY` (default 2, at most 4) is how many juror calls run at
once; they wait on the network, so the small machine copes.

**Pools.** `peer_pool_snapshots` records the corpus a tournament was built from: the extracted
modules of one module slug (`present`, with text, from an `extracted` or `partial` extraction; the
newest usable extraction per report), each company's effective NACE classification (manual, then
SEC SIC, then extractor; unclassified modules are left out and counted). One module is kept per
company and fiscal year (the best, newest extraction; the company key is the register's CIK, LEI,
ticker or target) and none with identical text; what was dropped, and why, is in the snapshot's
`corpus_filter.dropped`. A pool starts at the
division. A division with fewer than `min_n` (15) modules goes up to its cluster, and a cluster
still under `min_n` goes up to its section; a section under `min_n` stays and is flagged `small`
(rated if it has at least two). A pool is split by regime (`csrd` from ESRS/CSRD in the frameworks
cited, else `uk` or `us` from the country, else `other`) only if every part has `min_n`. The same
input gives the same snapshot, and a snapshot is never edited: a rerun builds a new one.

**History is immutable.** A pool member (`peer_pool_members`) is what a tournament judges: it copies
the module's text location, sha256, word count and claim density, the strings to mask and the
company label at snapshot time. Matches and ratings point at members, and the links back to the
report rows are `ON DELETE SET NULL`, so re-extracting a report or deleting a report module never
changes or removes a tournament. Module text is content-addressed in the blob store
(`extractions/<report>/<version>/<set>/<module>-<sha256 prefix>.md`), so a re-extraction writes a new
blob and leaves the old one. A juror reads the member's blob and verifies its hash; a changed or
missing blob fails that match, with the reason, and it does not count. (Old blobs are not garbage
collected.)

**Show before spend.** `tret eval tournament create --workspace ID --module SLUG` (or
`POST /api/eval/tournaments`) writes a `draft` and prints the preview: pools, N, rounds
(`min(8, ceil(log2 n) + 2)`), the estimated matches (primary, plus 5% swaps and 10% doubles) and a
cost range, and the jury the router would seat with the reason for each pick. A preview nobody started
is deleted, with its snapshot, by `DELETE /api/eval/tournaments/{id}` or `tret eval tournament delete`.
It calls no model and
spends nothing. The cost estimate is words x 1.5 tokens for the two texts, plus 700 prompt tokens
and 250 output tokens per match, priced at each previewed juror's catalog price (the jury rotates,
so the range runs from the cheapest juror for every match to the dearest). It is an estimate, not
a quote.

**Start.** `tret eval tournament start ID --budget USD` (or `POST .../start {"budget_usd": ...}`,
approver role) freezes the jury once (`eval_jury`, pass `tournament:<id>`, three models from distinct
families, exploration off) and plays. Nothing is pinned; the policy given at create time constrains
the router. Before each match the runner checks spend plus what in-flight matches are expected to
cost against the budget (the larger of the catalog estimate and what matches have actually cost);
when the next match would not fit, the tournament pauses with `pause_reason: budget`. `resume`
continues, optionally with a larger budget. `cancel` stops scheduling (matches already in flight
finish). The CLI plays in its own process until the tournament completes, pauses or is interrupted
(Ctrl-C pauses it); the API runs it as a background task.

**Rounds and matches.** Each round pairs each pool Swiss-style by wins (+0.5 per tie), avoiding
rematches, with a seeded random generator (the tournament `seed` and the round), so a resumed
tournament never re-pairs a round (scores count the primary and double matches, never swaps). Each
pair is one primary match; the jurors rotate over the three families in a fixed order that depends
only on the plan. After the primaries of a round, 5% are re-judged by the same juror in the opposite shown
order (`swap`, the flip-rate sample) and 10% by a juror of another family (`double`). A juror sees
the module's definition and two texts in a random, recorded order (`shown_a_first`), with the
company name, short name, ticker, aliases, the classification's company name and the target's known
domains masked as "the company" (the number of masked strings per text is kept on the match as
`mask_count_a` / `mask_count_b`, to audit the masking); never the company, a rating or Engine 2
output. The text delimiters cannot be forged from inside a text: `<<<` and `>>>` are replaced by
look-alike characters in both texts. A failed match does not count.

**Pauses, not failures.** A transient error while playing a match (the database, the blob store) puts
the match back to `pending`, books what its run spent, and pauses the tournament with
`pause_reason` `error: <message>`. A match whose snapshot text can never be used (missing or changed
blob) is failed for good with `text_error:`; it does not count toward any failure rate, is never
replayed, and its pair counts as played. A refusal by the pre-run gate (credits or a limit) pauses the tournament
with `pause_reason` `credits`, and a frozen model that cannot be reached pauses it with
`juror_unavailable`; the match goes back to `pending` and is replayed on resume. If more than 20% of the
last 10 or more matches failed, it pauses with `juror_failures`; a round with more than 20% failures
pauses with `match_failures`. Resuming replays the failed matches of the unfinished rounds. Only an
internal error sets `failed`, and a failed tournament can be resumed too (its jury freeze is
released on failure; the selection stays on record and is reused). Every pause can be resumed. The
module definition (title, definition, include and exclude lists) is stored on the tournament at
create time, so a change to the configured module set cannot alter a pass in progress.

**Running safely.** Start and resume are conditional updates (a second one is a 409). A runner holds
a lease (`lease_owner`, `lease_until`, renewed every 30 seconds, valid two minutes); each match is
claimed (`pending` to `running`) before it is played, so two processes never play the same match.
The claim, the result write and the completion are each one statement that also requires the
caller to hold the running tournament's lease, so a runner that lost the lease cannot claim, record
a result or finish. What a run cost is booked to the tournament's spend once per run id
(`eval_match_runs`), whoever settles or recovers it, so a takeover never double-counts or loses a
paid call. A runner replaced in the same process is cancelled; an interrupted one (Ctrl-C,
shutdown) pauses the tournament with `interrupted`. A match whose run is still running (younger than
15 minutes) is not replayed: the new runner waits for it. A
`running` tournament whose lease has expired (`stalled` in the API) can be resumed. Juror calls share
one process-wide limit (`TRET_EVAL_TOURNAMENT_CONCURRENCY`), no database session is held open during
a call, and the text cache is bounded. A match left claimed by a dead runner is replayed; what its
run spent is added to the tournament's spend first. The freeze is released when the tournament
completes or is cancelled.

**Runs.** Every match is a `Run` on the system "Disclosure Jury" harness, executed through
`execute_direct` like an extraction target (pre-run gates, per-run cost cap, credits, energy), calling
the frozen model with no fallback. The run is stamped as a juror run, so it never becomes router
evidence or a `run_outcomes` row.

**Result.** After the last round a Bradley-Terry model is fitted per pool over the primary and
double matches (swaps are used only for the flip rate), giving each module a rating on an Elo scale
(pool mean 1500), a 90% interval and a decile or quintile band, written once to `module_ratings`
with the module's word count and claim density. The tournament `summary` holds per-pool counts, the
flip rate per juror family, the correlation (Pearson and Spearman) of rating with word count and
with claim density per pool and overall, and the jury. A length correlation above 0.6 or a flip
rate above 0.15 is flagged in `summary.flags` of the final fit; during the run the same checks are live gates that pause the pass (see Diagnostics and pause gates). A rating belongs to one
tournament and one snapshot; a rerun is a new tournament and never rewrites an old one.

**Restarts.** All state is in the database. At boot a tournament left `running` whose lease has
expired is marked `paused` (`restart`), never resumed on its own; one whose lease is still live is
left alone (it may be running in another process) and becomes resumable when the lease ends.
Ctrl-C of a CLI run pauses only that tournament.

**Refit.** `POST .../{id}/refit` or `tret eval tournament refit ID` recomputes the ratings and summary
of a completed or failed tournament from its stored matches, with no model call and no spend. The
fits run in a worker thread, outside any open transaction.

API (all 404 while off; creating and starting also need `TRET_EVAL_JURY`): `POST
/api/eval/tournaments`, `GET /api/eval/tournaments[/{id}]`, `POST .../{id}/start|cancel|resume`
(approver), `GET .../{id}/matches` (staff view, with each juror's model and rationale) and
`GET .../{id}/ratings`; also `POST .../{id}/refit` and `DELETE .../{id}` (a draft only), both approver.

## Diagnostics and pause gates

Every tournament computes its day-1 diagnostics (`tret/evaluation/diagnostics.py`) and evaluates the
gates after each round, so a bad judge stops before it spends the whole budget. All of it lives behind
`TRET_EVAL_TOURNAMENT`; the thresholds are settings (`TRET_EVAL_GATE_*`, below). `GET
/api/eval/tournaments/{id}/diagnostics` (any member) or `tret eval tournament diagnostics ID` shows the
gates with their evidence; the tournament itself carries `gates` (key and state), `dropped_families`
and `acknowledged_gates`.

| Gate | What it measures | Threshold | Action |
|---|---|---|---|
| `length_bias` | Spearman (and Pearson) r between a module's word count and its rating, per pool and overall; claim density alongside for contrast | warn above 0.4, trip above 0.6 (absolute, overall Spearman); needs 30 rated modules | pause, `length_bias` |
| `flip_rate` | The 5% swapped re-judgements (same juror, other order): share whose verdict flips, per juror family | above 0.15 with 10 swaps for the family | the family is dropped from the jury for the rest of the pass; fewer than two families left pauses, `jury_degraded` |
| `position_bias` | The same flip rate pooled over the swaps of the families still on the jury | above 0.15 with 8 swaps in all | pause, `position_bias` |
| `juror_agreement` | Cohen's kappa pooled over all double-judged matches (a, b, tie), on oriented pairs (below); the per-pair table is in the response | kappa below 0.3 AND raw agreement below 0.75, with 12 doubles | pause, `low_agreement` (the module prompt is too vague) |
| `anchor_drift` | The anchor set re-judged at the start of the pass (below): verdicts that changed against the baseline | more than 3 changed | pause, `anchor_drift`, before the first round |
| `parts_vs_whole`, `score_clumping` | Not computed here: the Divergence page (below) judges `parts_vs_whole`, each credibility pass shows `score_clumping` | none | reported `not_applicable` |

A gate is `ok`, `warn`, `tripped`, `insufficient_data` (below its sample minimum) or `not_applicable`. On
a completed tournament a gate that never left `insufficient_data` is shown as `warn` ("not evaluated:
only n samples"), so silence is never read as a pass. At N=48 a whole pass has about 8 swaps and 16
doubles, which is why the pooled gates exist; the create preview carries `estimates.gate_coverage`
(expected swaps and doubles against the minimums) so you see before spending whether the gates can fire.
Length bias during a run uses PROVISIONAL ratings: the Bradley-Terry fit over the matches done so far,
fitted in a worker thread with no session open and never written to `module_ratings`; only members that
have played count. Anchor matches never take part in ratings, pairing or the other diagnostics.

**Kappa and the prevalence paradox.** Swiss pairing makes the higher-scored member canonical `a`, so verdicts
lean `a`, and two jurors who agree on "a" nearly every time would score kappa near 0. Before kappa is
computed each (primary, double) pair is oriented: both verdicts are flipped (a and b swapped, tie kept) when a
deterministic hash of the two member ids is odd, which balances the categories without looking at a verdict.
The gate also needs the raw agreement below `TRET_EVAL_GATE_AGREEMENT_FLOOR` (0.75): a low kappa with the
jurors mostly agreeing only warns. The history's `min_kappa` is this pooled kappa.

**Dropped families.** A family that trips the flip gate stays out of the rotation of every later
primary and double (swaps keep the juror of the match they re-judge). The drop is stored
(`dropped_families`) and survives a resume. With one family left, acknowledging `flip_rate` continues
on that family alone (doubles are skipped, and `diagnostics.notes` says so); if every family was
dropped, `required_acknowledgements` is `jury_restore` (a different situation from `flip_rate`, and its
own acknowledgement): the resume seats all the original frozen jurors again and the acknowledgement is
used up (noted, with who and why). Flip drops stay on: the restored jurors are judged on the swaps they
play from then on, and if they flip they are dropped and the pass pauses again, needing a new
`jury_restore`. An old `flip_rate` acknowledgement never restores anything. `jury` on the tournament lists the frozen jurors
(`index`, `family`, `model`, `dropped`).

**Acknowledging a trip.** A paused tournament resumes with `POST .../{id}/resume` body
`{"acknowledge_gates": ["length_bias"], "note": "..."}` or `tret eval tournament resume ID --acknowledge
length_bias --note "..."`. The tournament lists what blocks it in `required_acknowledgements`: the
tripped pausing gates nobody acknowledged yet (`length_bias`, `position_bias`, `juror_agreement`,
`anchor_drift`, and `flip_rate` after `jury_degraded`). Only those can be acknowledged (422 otherwise),
a non-empty `note` is required with any acknowledgement (422), and resuming without acknowledging one
is a 409 naming the gate(s). The acknowledgement (who, when, note) is stored in `acknowledged_gates`;
an acknowledged gate still shows as tripped but no longer pauses that tournament.

**Stored diagnostics.** After each round the runner stores the whole computed block on the tournament;
`GET .../diagnostics` serves it while the tournament is running or paused (acknowledgements and drops
are overlaid), computes live for a draft or before the first round, and computes a completed tournament
once and caches it on the row.

**Refit and cancel.** `refit` also works for paused and cancelled tournaments (never starts a runner,
never spends; it counts only non-anchor matches, and with none the answer is 409 "nothing to fit"). It
writes only if the tournament is exactly as it read it (status and `updated_at`, no live lease), so a
refit can never lay stale partial ratings over a tournament that finished meanwhile (409); the ratings of an unfinished tournament carry `partial: true` in the ratings response and
the summary. Cancel works from paused.

**Anchor sets (judge drift).** `POST /api/eval/tournaments/{id}/anchor-set` (approver, `budget_usd`) or
`tret eval anchors create ID --budget N` takes `TRET_EVAL_ANCHOR_PAIRS` (20) completed primary matches
of a COMPLETED tournament, stratified across rating-gap quantiles (mostly decisive verdicts, about 15%
ties when there are any), and judges each once with every juror of a frozen jury (the source
tournament's freeze if still active, else a new k=3 freeze, pass `anchors:<set id>`). The calls are Runs
exactly like matches (same direct path, frozen model, no fallback, stamped as juror runs so they never
become router evidence) booked to the set's own spend through a run-id ledger (`eval_anchor_runs`: the
trace is written before the call and settled once after it, spend and votes are derived from it, a
takeover books an unsettled run once; a run whose cost could not be read stays unbooked until recovery
reads it from the run, and the database allows one settled vote per juror per pair). The baseline holds a
lease with a heartbeat and gives it back at once if cancelled. A pair whose text
can never be read as anchored is marked unusable and left out; the set is `ready` with at least 15 of 20
usable pairs, else `failed` with the reason. The baseline of a pair is the majority verdict
(tie when there is none); the set is `ready` when every pair has every vote. If the budget runs out the
set stays `baseline_pending` with what was judged, and `POST /api/eval/anchor-sets/{id}/resume` (or
`tret eval anchors resume ID`) continues it. A pair names its texts by blob key and sha256 plus the
masking names, never by pool member, so a later snapshot cannot change it. `GET /api/eval/anchor-sets`
and `GET .../{id}` read them.

The create preview includes the anchors: with a ready set, `estimates.anchor_set` is `{id, pairs, matches}`
and its matches (pairs x jurors) are in `estimates.matches.anchor`, the totals, the tokens and the cost range;
without one it is `null`. The set a tournament will use is chosen at start (the previewed one if it is still
ready, else the latest ready) and recorded in `diagnostics.anchor_set_id`; the runner uses exactly that.

When a tournament starts and a `ready` set exists for its workspace, module and module set (the latest
wins; the choice is recorded in `diagnostics.anchor_set_id`), the anchors are judged first by every
frozen juror (matches of kind `anchor`, round 0, counted in the tournament's spend). The current verdict
of a pair is the majority across this pass's jurors; more changes against the baseline than
`TRET_EVAL_GATE_ANCHOR_CHANGES_PAUSE` pause the pass before round 1.

Settings (all default to the values above): `TRET_EVAL_GATE_LENGTH_R_WARN`, `_LENGTH_R_PAUSE`,
`_FLIP_DROP`, `_KAPPA_PAUSE`, `_AGREEMENT_FLOOR`, `_ANCHOR_CHANGES_PAUSE`, `_MIN_SWAPS`, `_MIN_SWAPS_POOLED`, `_MIN_DOUBLES`, `_MIN_RATED`, and
`TRET_EVAL_ANCHOR_PAIRS`.

## Credibility (Engine 2)

Engine 2 reads ONE whole report and answers the question an investor asks: would I trust this
company's leadership and risk management with real capital? It returns a holistic **Credibility
Score** from 1 to 10, the **3 sharpest pushbacks** (each with the quote or section it rests on),
the places where the story breaks down and a short summary. It is a single model call with a fixed
JSON schema (`credibility-v1`): no tools, no harness, no lessons, no row memory. Off by default:
`TRET_EVAL_CREDIBILITY=true` (the HTTP routes are a 404 otherwise), and `TRET_EVAL_JURY=on`
because each arm's model is frozen through the jury freeze (creating or starting is a 409 without it).

**The firewall.** The model never sees a peer, a rating, a module extract or company metadata. Five
layers keep it that way, enforced in code and tested (`tests/test_eval_credibility_firewall.py`):

1. *No tools or harness.* The pass never imports the agent engine; each call goes through
   `execute_direct` (a `Run` for cost, billing and the runs UI) into `routed_json_call`.
2. *One input builder.* `evaluation/sealed.py::credibility_payload(db, report_id, max_input_tokens=...)`
   is the only place the model input is built; its signature has no argument through which anything
   else could enter. A test allows it only a short import allowlist, and the pass runner is
   import-linted with a denylist (tournament, ratings, pools, extraction, register, harness, tools).
3. *Payload audit.* Each review stores the sha256 of the exact prompt and of the report text.
   `verify` rebuilds both from the report and compares them (a changed report or a different prompt
   shows as a mismatch with the reason).
4. *Blind both ways.* Engine 1 never imports Engine 2 or reads its tables (linted).
5. *No learning leak.* The run is stamped as a sealed call, so it never becomes router evidence or a
   `run_outcomes` row.

**Whole or digest.** A report that fits the frozen model's window (less a 15% safety margin) is
sent whole (`input_mode` `whole`). A longer one is cut by code into a proportional structural digest
(`input_mode` `digest`): the heading outline with the words and share of the report under each
section, so proportion stays visible, then the verbatim text of the sections that matter most to an
investor (executive summary or CEO letter, risk, governance, capital allocation or financials),
filled to the budget in that order, the last one truncated cleanly and said so. The digest reads only
the report's own Markdown.

**Arms and freeze.** A pass has 1 to 4 weighted arms `{key, label, weight, model_policy}`. A policy
constrains and the router picks (`objective`, `allowed`, `open_weights`: `require`, `prefer` or
`any`, `max_cost_tier`); naming a model, or an `allowed` list of one, is a 422. Reports are assigned
to arms when the pass is created, deterministically by weight (seeded by the pass and report ids). The
default experiment is two equal arms: open weights required against any model. When the pass starts,
each arm freezes its own model once, with the router's reason, so the instrument does not change
under the measurement; the freezes are released when the pass completes, is cancelled or fails.

**Preview, create, start.** `preview` is free (it writes nothing and calls no model): the reports
read, what is skipped and why, whole against digest counts per arm, the estimated cost (low, high,
expected) against the budget, and what each arm would pick with the router's reason. `create` writes
a draft. `start` takes a USD budget and an approver. For a first read, take a seeded sample of a batch
(`--limit 50 --sample-seed 1`) that a person then reads.

**Running safely.** State lives in the database. A runner holds a lease (120 s, 30 s heartbeat) and
each review is claimed before its call, so two runners never play the same one. Spend stops at the
budget (the pass pauses, reason `budget`); the cost of every call, including a failed or cancelled
one, is booked once. Credits, an unreachable frozen model or a provider outage pause the pass; only an
internal error fails it. A pass whose runner is gone is paused (`restart`) at boot only once its 120-second lease has expired; one whose lease is still live is left alone and shows as stalled until the lease runs out, after which it can be resumed.

**Gates.** `score_clumping` (the share of done reviews scoring 6 to 8: warn above 60%, pause above
70%, counted from 30 done reviews) shows a judge that gives most reports the middle score, and
`failure_rate` (failed share of reviews run to an end, from 10 attempts: pause above 25%). A tripped
gate pauses the pass; resuming needs it acknowledged with a note (`required_acknowledgements`), and
resuming without that is a 409 naming the gates (422 without a note). A completed pass shows a gate
that never got its samples as `warn`, not as a quiet pass. Per-arm statistics (mean, median, a
1 to 10 histogram, cost) are computed live.

Settings: `TRET_EVAL_CREDIBILITY`, `TRET_EVAL_CREDIBILITY_CONCURRENCY` (default 2, at most 4),
`TRET_EVAL_CREDIBILITY_MAX_OUTPUT_TOKENS` (default 2000), `TRET_EVAL_GATE_CLUMPING_PAUSE` (0.70),
`_CLUMPING_WARN` (0.60), `_CLUMPING_MIN_N` (30) and `TRET_EVAL_GATE_FAILURE_RATE_PAUSE` (0.25).

**API** (`/api/eval/credibility`, writes need the workspace approver role):

* `POST /preview`, `POST ""` (same body plus `name`): `disclosure_report_ids` (at most 2000) or
  `batch_id` with optional `limit` and `sample_seed`, `arms`, optional `budget_usd`
* `GET ""`, `GET /{id}` (arms with the frozen model and why, gates, per-arm statistics,
  `required_acknowledgements`), `DELETE /{id}` (a draft or cancelled pass)
* `POST /{id}/start` (`budget_usd`), `/{id}/cancel`, `/{id}/resume` (`budget_usd`, `acknowledge_gates`, `note`)
* `GET /{id}/reviews` (filters `arm`, `status`, `score`, `min_score`, `max_score`; paged),
  `GET /reviews/{review_id}`, `POST /reviews/{review_id}/verify`

**CLI.** `tret eval credibility preview|create|start|status|reviews|show|verify|cancel|resume`.
`preview` and `create` take `--workspace`, `--batch` or `--report` (repeatable), `--limit`,
`--sample-seed`, `--arms-json` or `--experiment` (the open-weights-against-any default), `--budget`;
`start --budget USD`, `resume --budget --acknowledge GATE,GATE --note`, `reviews --arm --status --score`.

**UI.** The Evaluation page has a Credibility tab (shown where the routes are on): a list of passes,
a new-pass form with a free preview, and per pass the arms with their frozen models, the gates, the
score histogram per arm, a filterable reviews table and, per review, the pushbacks with evidence, the
hashes and a "Verify payload" button.

## Divergence and spot checks (PR 9)

Engine 1 rates report modules against peers; Engine 2 scores each whole report. The two never read each
other (linted), so the one step that compares them is plain code in `evaluation/divergence.py`: no model
call, nothing sealed to break, deterministic. Behind `TRET_EVAL_DIVERGENCE` (off: every
`/api/eval/divergence` route is a 404).

**The join.** A divergence set takes ONE completed credibility pass (optionally one arm: scores from different
arms come from different models, and the page warns when they are mixed) and 1 to 4 completed tournaments, one
per module, from the same workspace and project. Per report it holds the mean module decile (the *parts*; a
quintile band counts as `2*band - 0.5` on the 1 to 10 scale) and the Credibility Score (the *whole*), both as
mid-rank percentiles over the reports rated in every selected module, and `delta = whole_pct - parts_pct`. A
report rated in only some modules is shown but left out of r, the quadrants and the reading list. The result
is frozen in the set (both inputs are completed and immutable), so the sample below stays stable.

**Quadrants.** `both_strong`, `both_weak`, `parts_over_whole` (strong modules, weak whole: the briefing's
"8/10 modules that hides a major supply-chain exposure behind 15 pages of office recycling") and
`whole_over_parts` (weak modules, strong whole). The reading list is the top `TRET_EVAL_DIVERGENCE_READING_LIST`
(10) reports by `abs(delta)`: read them by hand.

**Gates.**

| Gate | Measures | Rule |
|---|---|---|
| `parts_vs_whole` | Pearson r between the mean decile and the score over the complete reports | `insufficient_data` below `TRET_EVAL_DIVERGENCE_MIN_N` (20); `tripped` outside 0.2 to 0.8 (read the extremes before going on); `warn` outside the briefing's 0.4 to 0.6 |
| `spot_check_agreement` | The human's agreement with the machines over the set's spot checks | `insufficient_data` while any check is pending; `tripped` when triad or critique agreement is under 70%: no client use; `warn` when over a third of a kind was skipped |

A tripped gate must be acknowledged (with a note) before the set can be marked reviewed. Low agreement does
not stop "reviewed": it is recorded and the set keeps showing "no client use".

**Spot checks.** Sampled once at creation, seeded from the set id. `TRET_EVAL_SPOT_CHECK_TRIADS` (15) blind
triads: three module extracts from one pool (one from the bottom, middle and top third of its ratings),
round-robin over the selected modules; the human ranks them best to worst and the agreement is the share of
the three pairs ordered as Engine 1 ordered them. `TRET_EVAL_SPOT_CHECK_CRITIQUES` (10) critiques: half from
the top of the reading list, the rest random; the human reads one whole-report review and says agree, partly or
disagree (agreement 1, 0.5, 0), and whether each of the three pushbacks is sharp enough to raise in an
investor meeting. A check can be skipped, and re-answered while the set is open. Answers are stamped with the
session's user, never with one named in the request.

**Blindness.** A pending triad shows the letters and the module extracts only, masked with the same name
masking the jurors get (every member's company, aliases and domains); no rating, band, company, report id or
pool, nothing from Engine 2. A pending critique shows the review on its own, without any module band. Both
reveal the truth after the answer. If an extract's blob is missing or no longer matches its snapshot hash the
text is `null` with `error: "text unavailable"`.

**Reveal only when everything is answered.** Nothing about Engine 1 leaves the server while any spot check of the
set is pending: every `revealed` block, the per-check `agreement` and the running agreement figure stay null
(skipped checks included), `/rows` and `/reading-list` answer 409, and the plot data (`scatter`) is empty;
`spot_checks.locked` says which state the set is in. A pending critique does not even say whether it came from the
reading list. While something is pending any answer can be changed and a skipped check answered; once nothing
is pending everything is revealed and answers lock (409). An answer and a review are serialised by a conditional
row touch on the set (`UPDATE ... WHERE status = 'open'`), so they cannot interleave. A short sample (fewer
triads drawn than wanted, or a kind with none) makes the agreement gate `warn`, not `ok`.

**Stale sets.** Each set stores a fingerprint of every tournament's ratings and of the pass's done reviews; a
refit or a changed score makes `GET /{id}` report `stale: true` with `stale_tournaments`. The frozen rows stay as they were.

**Limits of the blinding.** Spot checks are blind only if the checker doesn't open the Tournaments ratings for that
pool while checking; Tret does not hide those. Checks are per pass, not per set: the first set on a pass to have
any check answered or skipped holds the record, and it can't be deleted (so a failed set can't be thrown away and
re-rolled). A later set on the same pass gets no spot checks of its own, points to that set
(`stats.spot_checks_from_set`), shows `spot_check_agreement` as `not_applicable` and is open to read at once. A
set whose checks are all still pending can be deleted. If every check of a kind is skipped the gate trips
("No triad was answered; agreement can't be shown") and needs an acknowledgement before review.

**Why not rows in `approvals`.** An approval needs a finding, and a finding needs a run. An Engine 2 review
is a sealed call with neither. Spot checks are therefore rows of their own table (`spot_checks`) with the
approval's shape: a decision, `decided_by` from the session, a note and `purpose = spot_check`. `approvals`,
`APPROVAL_PURPOSES` and the outcomes service are untouched.

**API** (prefix `/api/eval/divergence`; writes need a workspace approver): `GET /inputs`; `POST /preview`
(`pass_id`, `tournament_ids`, `arm_key`; writes nothing); `POST ""` (plus `name`); `GET ""`; `GET /{id}`;
`GET /{id}/rows` (`quadrant`, `complete`, `limit`, `offset`); `GET /{id}/reading-list`; `GET /{id}/spot-checks`;
`POST /spot-checks/{check_id}/answer` (`answer`, `note`); `POST /{id}/acknowledge` (`gate`, `note`);
`POST /{id}/review` (`note`); `DELETE /{id}` (an open set only).

**CLI.** `tret eval divergence inputs|preview|create|show|reading-list|spot-checks`. Answering is UI-only.

**Settings.** `TRET_EVAL_DIVERGENCE` (false), `TRET_EVAL_DIVERGENCE_MIN_N` (20), `_R_LOW` (0.2), `_R_HIGH` (0.8),
`_READING_LIST` (10), `TRET_EVAL_SPOT_CHECK_TRIADS` (15), `_CRITIQUES` (10), `_AGREEMENT_MIN` (0.70).

## The 30-report hand check

1. Pick 30 reports across document types and sizes (include several multi-window ones).
2. For each, open `/api/disclosure-reports/{id}/markdown` beside each module's text endpoint.
3. Per module, check: **present** is right (the report really covers it, or really does not); the text
   starts and ends at the right passage; nothing important in the report was left out; nothing
   unrelated was included; `truncated` modules lost nothing essential.
4. Check the metadata: type, year, frameworks, assurance block, NACE division.
5. Read `issues`: many `invalid_span` entries mean the model is losing track of ids (try another policy).
6. Record the verdicts per module; false negatives (a covered module marked absent) matter most.
