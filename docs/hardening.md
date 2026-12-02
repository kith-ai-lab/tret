# Production Hardening

tret ships with development defaults so `docker compose up` works in one step.
Those defaults are unsafe on a network. This is the checklist for a real
deployment, and an honest account of what each control does and does not
guarantee.

## 1. Turn on the boot checks

```
TRET_ENVIRONMENT=production
```

With `production` set, tret **refuses to start** if:

- `TRET_SECRET_KEY` is still `dev-secret-change-me` (or blank). That key signs
  session cookies and encrypts provider API keys stored through the settings
  UI — a known key means forgeable sessions and readable credentials.
- `TRET_ADMIN_PASSWORD` is still `tret-admin`.

It **warns loudly** (but starts) if `TRET_COOKIE_SECURE` is false.

The check runs in `create_app()` (`tret/config.py::enforce_production_safety`),
before the socket is bound, so a misconfigured deploy fails fast instead of
serving.

```bash
TRET_SECRET_KEY=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
```

Rotating `TRET_SECRET_KEY` invalidates every session **and** makes
DB-stored provider keys undecryptable — re-enter them in the settings UI after
a rotation.

### Published ports are loopback-only

`docker-compose.yml` publishes the backend (`8000`) and frontend (`5180`) as
`127.0.0.1:8000:8000` and `127.0.0.1:5180:80`, so only the machine itself can
reach them. This matters because Docker publishes ports by writing its own
iptables rules, which bypass host firewalls such as ufw: a plain `"8000:8000"`
is reachable from the whole network even when `ufw` says the port is closed.

To expose tret deliberately (a LAN or a server), change the `127.0.0.1:` prefix
to `0.0.0.0:` (or a specific interface address) in both `ports:` entries, and
only do so with real credentials (a generated `TRET_SECRET_KEY` and admin
password, `TRET_ENVIRONMENT=production`) and TLS in front, ideally a reverse
proxy that terminates HTTPS and is the only thing publicly reachable. See the
next section.

## 2. TLS and cookies

- Terminate TLS in front of tret (reverse proxy, or the platform's edge).
- Set `TRET_COOKIE_SECURE=true`. The session cookie is already `httponly` and
  `samesite=lax`; `secure` is the part that depends on your deployment.
- The admin user is created on first boot only. Change its password afterwards
  with `POST /api/auth/password` (your own account; the current password is
  required, and the check is rate limited so it cannot be used as an oracle).
  `TRET_ADMIN_PASSWORD` is not a live credential store — it is read only when
  no users exist.

### Credential lifecycle and session revocation

Sessions are stateless signed cookies, so there is no session table to delete
rows from. Revocation is bound to the credential instead: every cookie carries a
short fingerprint of the password hash it was minted against, and a request whose
fingerprint no longer matches is refused (`tret/api/auth.py::credential_version`).
argon2 salts every hash, so **setting a password always invalidates every session
for that account**, immediately:

| Endpoint | Who | Effect |
| --- | --- | --- |
| `POST /api/auth/password` | the account holder, current password required | password changed; every other session for the account ends, the caller's own cookie is re-issued, except that a request authenticated by a Teams tab session is never given a cookie: changing the password from inside the tab ends that Teams session and the person connects again |
| `POST /api/auth/users/{id}/password` | admin | rotation after an incident, or restoring a deactivated account; ends every session that account holds |
| `POST /api/auth/users/{id}/deactivate` | admin | clears the credential entirely — no login, no valid session. The row is kept (approvals and runs point at it); reversible by setting a password. Refused for your own account, and for the last active admin |

Two consequences worth planning for:

- **Upgrading to this behaviour logs everyone out once.** Cookies minted before
  credential-bound sessions carried a bare user id and are refused rather than
  honoured — accepting the old shape would be a way around revocation. The cost
  is one re-login per user, once.
- Password change and deactivation are the revocation primitives. Rotating
  `TRET_SECRET_KEY` also invalidates every session, but it is the blunt
  instrument: it makes DB-stored provider keys undecryptable too (§1).

Framing is off by default: tret sends `X-Frame-Options: DENY` and
`frame-ancestors 'none'`. Setting `TRET_FRAME_ANCESTORS` relaxes that, for the
hosts you list only, and is needed only to show tret as a Microsoft Teams tab.
The findings HTML export stays unframeable either way. See [teams.md](teams.md)
for what that opens up and how those sessions are issued and revoked.

## 3. Login rate limiting

The login endpoint applies an in-memory sliding window over
`TRET_LOGIN_WINDOW_SECONDS` (default 300), and counts each failed attempt in
**two** buckets:

| Key | Limit | What it stops |
| --- | --- | --- |
| `src\|<peer>\|<email>` | `TRET_LOGIN_MAX_ATTEMPTS` (default 10) | one host guessing at one account |
| `acct\|<email>` | 5x that (`ACCOUNT_BURST_MULTIPLE`) | the same account attacked from many source addresses |

Exceeding either yields `429` with `Retry-After`. A successful login clears both
windows for that account.

Why two: `request.client.host` is the *socket* peer, so behind the reverse proxy
this document requires, it is the proxy's address for every request and an
IP-keyed bucket silently collapses into one bucket for the whole internet. The
first key therefore **degrades into a per-account bucket behind a proxy**, which
is the guarantee actually worth keeping; the second is the ceiling the first
loses when an attacker has many addresses.

`X-Forwarded-For` is deliberately **not** consulted. It is client-settable, so
trusting it would let an attacker mint a fresh bucket per attempt by varying a
header — a limiter that can be stepped around is worse than one that is merely
uninformative, and tret has no trusted-proxy configuration with which to tell a
forged hop from a real one.

Limits: the counter is **per process** and in memory — it resets on restart and
does not coordinate across workers (tret pins `workers=1`). Neither key contains
anything the client controls except the email already being attacked, so a
lockout can only ever affect one account. For anything internet-facing, put a
proxy/WAF limit in front as well.

This is one of several places in tret that assume exactly one process is
running — the run event bus (`docs/architecture.md`) is another, and a bigger
one. `TRET_INSTANCE_LOCK` (§8) is what actually checks that assumption instead
of just documenting it.

## 4. Deterministic methods: the actual sandbox

Pack methods (`tret/services/methods.py`) run as short-lived subprocesses:

| Control | Mechanism | Guarantee |
| --- | --- | --- |
| Interpreter isolation | `python -I` | No `PYTHON*` env, no user site-packages, cwd off `sys.path` |
| Secrets | empty `env`, `close_fds=True` | No API keys, no DB URL, no inherited handles |
| CPU | `RLIMIT_CPU` 30s | Hard stop on spin loops |
| Memory | `RLIMIT_AS` 768MB | Where supported (a no-op on macOS) |
| File handles | `RLIMIT_NOFILE` 64 | Where supported |
| Processes | `RLIMIT_NPROC` 16 | Where supported; blunts fork bombs |
| Wall clock | manifest `timeout_seconds` | Process killed on timeout |
| Output | 5MB / 2000 rows | Refused beyond the cap |
| Data access | inputs materialized by the runner | The method gets no DB handle |
| Integrity | pack content hash re-verified | A pack edited since install cannot run |
| Network | `unshare --net` on Linux | **Only** where available (see below) |

### Network isolation

`TRET_METHODS_NETWORK_ISOLATION` (default true) wraps each method in
`unshare --net` when all of these hold: the host is Linux, the `unshare` binary
exists, and the process may create a network namespace (root, `CAP_SYS_ADMIN`,
or unprivileged user namespaces). tret probes this once and logs the result. On
a macOS development machine, or in a container without the capability, you get a
warning and **no network isolation** — methods could open sockets.

If you cannot grant the capability, isolate at the container/pod level instead
(no egress for the tret workload, or a network policy that only allows your LLM
provider).

### What is NOT isolated

**The filesystem.** A method runs as the tret user and can read anything that
user can read — `./storage` uploads, the pack tree, application code — and write
anywhere that user can write. There is no chroot, no mount namespace, no seccomp
filter.

The only real boundary is the one you put around tret: run it in a container or
VM with a minimal filesystem, a non-root user, a read-only root filesystem where
possible, and controlled egress.

## 5. The pack safety scan: a deterrent, not a boundary

Pack validation (`tret/packs/safety.py`, surfaced by `tret packs validate`,
`POST /api/packs/validate`, and the boot-time install) AST-scans every method
entrypoint and **fails the pack** on:

- network modules — `socket`, `ssl`, `http*`, `urllib`, `ftplib`, `smtplib`,
  `poplib`, `imaplib`, `xmlrpc`, `asyncio`, …
- process spawning — `subprocess`, `multiprocessing`, `pty`, `runpy`,
  `os.system`, `os.popen`, `os.exec*`, `os.spawn*`, `os.fork`
- FFI — `ctypes`, `cffi`
- dynamic import and dynamic code — `importlib`, `__import__`, `eval`, `exec`,
  `compile`, `pickle`/`marshal`
- namespace escapes — `__builtins__`, `__subclasses__`, `__globals__`, …

Violations are validation errors with `file:line`, so a pack that trips them is
never installed.

**This is not a security boundary.** Any determined author can defeat an AST
check (`getattr` chains, names built from strings, a C extension reached through
an allowed module, data-driven dispatch). It catches accidents — a method that
quietly fetches a URL and stops being reproducible — and raises the cost of
casual abuse. Treat installing a pack as deploying code you reviewed.

## 6. Pack integrity pinning

At install time tret hashes every entry in the pack directory (sorted by
relative path; regular files contribute their bytes, symlinks contribute their
target string, build artefacts excluded) and stores it on `packs.content_hash`.
Before a method executes, the hash is recomputed and compared; a mismatch fails
the run with a message naming the pack and both hashes, and records a failed
`method_runs` row.

Symlinks are pinned by target and never followed, so adding, removing or
re-pointing one changes the hash. What the pin cannot cover is the *content*
behind a link that leaves the pack directory — keep pack content inside the pack
(docs/pack-authoring.md).

This catches tampering and accidental drift by whoever can write to the pack
directory — it is **not** a signature, since the same person can reinstall to
re-pin. Signed packs remain future work.

Intentional edits — refresh the pin by reinstalling the pack:

- restart tret (boot runs the idempotent pack install), or
- `POST /api/packs/install {"path": "/path/to/pack"}` (admin), or
- inspect first: `tret packs hash /path/to/pack` prints the hash an install
  would store.

Packs installed before this feature have a null hash: tret logs a warning and
runs them, and the next install pins them.

## 7. Guardrail observability

`GET /api/analytics/guardrails?days=30[&project_id=…]` reports whether the
guardrails are firing: method run counts and failure rates by `method_slug`,
recent method errors, and per-harness structured-output validation failures
(including how many exhausted the repair budget). Validation failures are read
out of recent run transcripts, bounded to the last 500 runs.

A rising method failure rate often means a pack integrity or environment
problem; rising validation failures usually mean a doctrine/schema mismatch or a
model that keeps citing values it never retrieved.

The same response carries the window's **estimated energy** — total Wh and
derived gCO2e, plus a per-harness breakdown with Wh per run. Unlike validation
pressure, energy is a grouped `SUM` over every run in the window rather than the
bounded transcript scan, and it counts only runs that carry an estimate (runs
predating ecological accounting store null, and null is not zero). Carbon is
derived by applying the *currently configured* `TRET_GRID_CO2E_G_PER_KWH` to
the summed energy; each run additionally records the factor in force when it ran,
and `energy_basis` in the response says which is which. All of it is estimated —
see [eco-accounting.md](eco-accounting.md).

The response also carries a `checks` block counted over the same bounded scan:
`runs_checked`, the number check's outcomes (`clean`, `repaired`, `unresolved`,
`skipped`, `off`), `unvetted` (replies that used figures from the unvetted
analysis lane), `html_issues` (and how many were `html_repaired`), `truncated`
(cut off at the output limit), `out_of_steps` (subagents that ran out of steps)
and `degenerate` (runs that hit the degenerate-output guard). Runs recorded
before these columns existed count nowhere.

### Guardrails: what each one is, who can change it

`GET /api/guardrails` lists every guardrail in three tiers; the same list is
Settings → Guardrails in the UI. Any member can read it. `PUT /api/guardrails`
takes a partial object of the member settings below and is limited to workspace
admins and owners (the same rule as auto-approval). Values are validated and
clamped, stored on `Workspace.settings["guardrails"]`, and copied onto every run
as `runs.guardrails["settings"]`, so a run's audit trail shows exactly what was
on when it ran. A workspace that never changes anything behaves as before.

**Always on (locked).** No switch exists, in the UI or the API:

| Guardrail | What it guarantees |
|---|---|
| `numbers_from_lookups_or_methods` | Figures in a deliverable trace to a dataset lookup, a vetted method run or the member's own words. Figures from the cohort unvetted lane are always labelled unvetted and never feed verdict citations. |
| `provenance` | Every run records what it read, which models answered, cost, energy and the guardrail settings in force. |
| `draft_until_approved` | Findings and drafted sections stay drafts until a person, or the workspace's logged auto-approval policy, approves them. |
| `create_only_writes` | Saving to a connected folder creates a new file; an existing file is never overwritten. |

**Member settings (admins can change, can only tighten).**

| Setting | Values | Default | Effect |
|---|---|---|---|
| `number_check` | true / false | true | Check every figure in a reply against what the run retrieved or the member wrote. Off records `grounding.status = "off"`. |
| `repair_attempts` | 0 to 3 | 2 | How many rewrites the number check (and the HTML check) may ask for before the reply ships flagged. 0 ships it flagged straight away. |
| `html_check` | true / false | true | Check HTML in a reply for unclosed tags, stray table cells and a missing `</html>`; one repair request when something is found and the reply was not cut off. |
| `web_research` | true / false | true | Withholds `web_search`, `fetch_url` and `capture_source` when off. Cannot enable what the operator has not allowed (`TRET_EGRESS`, `TRET_EGRESS_RESEARCH`). |
| `spend_cap_usd` | number above 0, or null | null | Per-run spend ceiling; the run takes the lower of this and the harness cap. |
| `max_subagents` | 0 to `TRET_MAX_FANOUT`, or null | null | Most subagents per delegation call; 0 withholds delegation entirely. |

**Operator settings (visible, not editable by members).** Code sandbox network
isolation (`TRET_METHODS_NETWORK_ISOLATION`), pack integrity pinning, the
unvetted analysis lane (`TRET_UNVETTED_ANALYSIS`, cohort edition only), the
research allowlist (how many hosts), the degenerate-output guard, and the reply
length limit (the chat harness's `max_output_tokens`).

**Overhead.** Each repair request is an extra model turn. The run records its
tokens in `runs.guardrails["overhead"]`
(`repair_turns`, `repair_input_tokens`, `repair_output_tokens`), and the
guardrails API sums the last 30 days per workspace, pro-rating each run's cost
and energy by the share of its tokens spent on repairs, so the panel can show
what the checks cost. Repair turns are not split between the number check and
the HTML check; both items show the same combined figure.

## 8. Database and storage

- Give tret its own Postgres role. Alembic owns the schema and tret brings the
  database to head on boot, including adopting a pre-migrations (v0.1) database —
  see [upgrading.md](upgrading.md). That role therefore needs DDL rights on its
  own schema. To keep DDL out of the app's role instead, run
  `alembic upgrade head` from a deploy step under a privileged role and set
  `TRET_SKIP_MIGRATIONS=true` on the app (documented in `.env.example` and
  passed through by `docker-compose.yml`).
- Back the database up **before** an upgrade that migrates it. A failed migration
  rolls back (Postgres DDL is transactional), but a downgrade discards the columns
  it removes.
- `TRET_STORAGE_DIR` holds uploaded documents in the clear. Put it on an
  encrypted volume with restrictive permissions, and back it up with the DB —
  findings reference documents by id. With `TRET_STORAGE_BACKEND=s3` the bytes
  live in a bucket instead (encrypt and scope it there) — see [storage.md](storage.md).
- tret makes no outbound calls except to the LLM providers you configure (plus
  the optional OpenRouter catalog and zero-data-retention endpoint list fetches,
  which run only when a global `TRET_OPENROUTER_API_KEY` is set or
  `TRET_OPENROUTER_CATALOG_PUBLIC_FETCH=true` opts in to the keyless fetch;
  `TRET_OPENROUTER_CATALOG=false` to disable). No telemetry unless an admin turns it on — see §9 and
  [telemetry.md](telemetry.md).
- **Single-instance enforcement.** The run event bus is in-process
  (`fly.toml.example`'s "Do NOT scale horizontally" comment; `docs/architecture.md`),
  so tret takes a session-level `pg_try_advisory_lock` on Postgres at boot and
  holds it on a dedicated connection for the life of the process
  (`tret/services/instance_lock.py`). Right after opening that connection,
  before even trying the lock, it sets aggressive TCP keepalive timing on the
  session itself (`tcp_keepalives_idle=15`, `_interval=5`, `_count=3`) — best
  effort, tolerated if the server refuses. That matters for the case a Fly
  deploy handover doesn't cover: the *previous* VM crashing outright (host
  failure, OOM kill) rather than shutting down cleanly, which leaves its lock
  connection dangling on the Postgres side with nothing to close it. Without
  the keepalive tuning, Postgres only notices via its own default TCP
  keepalive probing — on the order of two hours — during which a `strict`
  boot fails for no real reason. With it, Postgres starts probing after 15s
  of silence and gives up after 3 failed probes 5s apart, so the dead
  session's advisory lock is reaped in well under a minute. A second process
  retries for `TRET_INSTANCE_LOCK_WAIT_SECONDS` (default 90s — sized to
  outlast a normal Fly deploy handover, where the new machine starts before
  the old one stops, *plus* that reaping window) before deciding the lock is
  genuinely held elsewhere. `TRET_INSTANCE_LOCK` then decides what that
  means: `warn` (default) logs at `ERROR` and boots anyway — a false
  positive must never take a deployment down; `strict` refuses to boot
  instead, for an operator who wants that guaranteed (this is what
  `fly.toml.example` ships, since a single always-on machine makes a second live
  instance always a bug, never an intentional scale-out); `off` skips the
  check. No-op on SQLite, which has no advisory locks and is never the
  deployment this guards against. The keepalive tuning only ever applies to
  the *holder's own* lock connection, set when that connection is opened —
  a machine already running the previous release, holding the lock under
  the old (much slower) default timing, is unaffected by upgrading to a
  release with this tuning until it itself restarts. Treat the first cutover
  to this behavior as a normal rolling deploy: the old machine's handover
  shutdown closes its lock connection cleanly regardless, so there is
  nothing extra to do.

## 9. Outbound network: what tret may talk to

Every request that leaves tret goes through `tret/net/`, tagged with a **class**.
`tests/test_egress_chokepoint.py` fails the build if anything else in `tret/`
imports a connection-opening module or constructs an HTTP client, so the answer
to "can this deployment reach the internet, and what for?" is one directory, not
a grep.

| Class | What it is | Default |
| --- | --- | --- |
| `provider` | cloud model calls (Anthropic, Kimi, OpenRouter) | on |
| `catalog` | the OpenRouter model list, provider key validation | on |
| `local` | a self-hosted model server at `TRET_LOCAL_BASE_URL` | on |
| `research` | `web_search`, `fetch_url` and `capture_source` | **off** |
| `search` | the web search backend itself (`TRET_SEARXNG_BASE_URL` or Brave) | follows research |
| `telemetry` | anonymous, aggregate usage reports to `telemetry.kithailab.com` | **off** (opt-in; see [telemetry.md](telemetry.md)) |

`TRET_TELEMETRY=off` or `DO_NOT_TRACK=1` locks telemetry off regardless of
this class or anything else — see telemetry.md's resolution order.

Every switch narrows and none widens. `TRET_EGRESS` is the master; each
`TRET_EGRESS_<CLASS>` narrows it further; `POST /api/settings/egress` (admin)
narrows again at runtime, in memory, and a restart returns to what the
environment says. Asking that endpoint for a *wider* mode is accepted and does
nothing — the response reports the mode actually in force. That asymmetry is
deliberate: an operator must be able to cut egress in a hurry without a redeploy,
and a compromised admin session must never be able to restore it.

### Severing web access

```
TRET_EGRESS_RESEARCH=off
```

The agent's internet is gone; everything else works. Harnesses that list
`web_search`, `fetch_url` or `capture_source` still run — the tools stay in the registry, the
engine withholds them, and the run emits a `tools_withheld` event naming this
variable. A harness is not broken by a deployment being offline.

`replay` is the third mode: `fetch_url` and `capture_source` serve pages an earlier run already
snapshotted and refuses anything else, which is how a benchmark arm or an audit
re-runs without touching the network.

### The air-gapped deployment

```
TRET_EGRESS=off
TRET_LOCAL_BASE_URL=http://ollama.internal:11434/v1
```

`provider`, `catalog` and `research` all go dark; `local` survives, because a
call to a model server on your own network never leaves the deployment. tret
does not take that on faith — with the master switch off, the `local` class
*requires* that host to resolve to a private address, so a "local" URL that is
secretly on the internet is refused rather than trusted for its name. Every
cloud provider drops out of `available_providers()`, so routing degrades to
local models instead of picking a model it cannot reach and failing the run.

### The search class: trusting the backend, not the model

`research` covers `web_search`, `fetch_url` and `capture_source` as tools, but the search
*backend* those calls hit — a self-hosted SearXNG instance, or Brave's API —
has its own class, `search`, with different rules:

- it has no switch of its own (no `TRET_EGRESS_SEARCH`). The search backend is
  part of the research capability, not a separate one you could leave reachable
  after turning research off, so `search` simply follows `TRET_EGRESS_RESEARCH`
  — narrowed by the master switch and any runtime override exactly like
  `research` is, with one difference: `research`'s `replay` mode serves cached
  pages and makes no new requests, but there is no cache for a search backend to
  serve from, so for `search`, `replay` reads as fully **off**;
- its allowlist holds exactly one host — whichever backend
  `TRET_SEARCH_PROVIDER` names — not the open web `research`'s empty allowlist
  permits, and not `TRET_EGRESS_RESEARCH_ALLOW_HOSTS` either;
- it skips the checks in the next section entirely: no https-only requirement,
  no standard-ports-only requirement, no address resolution. The reason is what
  chooses the destination. `research`'s checks exist because a **model** picks
  the URL for `fetch_url`, from context that can include an uploaded document —
  the classic prompt-injection surface. Nothing chooses the search backend's URL
  except the operator who wrote `TRET_SEARXNG_BASE_URL` into the environment.
  That is the same trust `local` gets for `TRET_LOCAL_BASE_URL` (§9's air-gapped
  section above), extended here to the search endpoint for the same reason: an
  operator-named destination is not the attack surface an SSRF check defends.
  It is what makes `http://searxng:8080` — plain http, a non-standard port, a
  private compose-network address — a normal, working configuration instead of
  three separate denials.

A host that is *not* the configured backend is still refused under `search`: the
allowlist is one host, not a category, so pointing `fetch_url` (which stays on
`research`) at your SearXNG instance is governed by `research`'s own allowlist,
not by this trust.

When the backend answers but its engines are down, `web_search` does not let the
silence read as an answer. SearXNG lists the engines that failed under
`unresponsive_engines`; with zero results and at least two of them failing, the tool
tells the model that the search backend may be unavailable, that this is not evidence
the document does not exist, and to say so in its outcome. Each call's audit row records
which case it was: `search_results: <n>` when there were results, `search_empty` for an
honest empty answer, `search_degraded: <engines>` when the engines were down, denied
`search_unavailable: ...` when the backend could not be reached at all, and denied
`search_unconfigured: ...` when no search provider is set up. One unresponsive engine is
not enough to call an empty answer degraded, so a single flaky engine does not turn an
honest empty result into a suspected outage.

### What the research class checks

`fetch_url` takes a URL a **model** chose, and the model's context includes
uploaded third-party documents — the prompt-injection surface. So:

- https only, no credentials in the URL, no non-standard ports;
- the host must pass the allowlist (`TRET_EGRESS_RESEARCH_ALLOW_HOSTS`);
- the host is **resolved**, and every address it resolves to must be public —
  loopback, RFC1918, link-local and the cloud metadata address are all refused.
  Checking the name rather than the addresses would miss the entire attack;
- redirects are followed by hand, three hops maximum, each re-checked from
  scratch, because a redirect is a second destination chosen by the first;
- the body is capped *while* it streams (`TRET_EGRESS_RESEARCH_MAX_BYTES`), and
  each run has a fetch budget (`..._MAX_FETCHES_PER_RUN`) and a separate search
  budget (`TRET_EGRESS_RESEARCH_MAX_SEARCHES_PER_RUN`, default 12);
- `capture_source` takes the same checks but is for collecting originals, so it
  has its own ceiling (`TRET_EGRESS_CAPTURE_MAX_BYTES`, default 60 MiB) and its own
  per-run count (`TRET_EGRESS_CAPTURE_MAX_PER_RUN`, default 40). A file over the
  ceiling is refused outright, never stored truncated. Report-only subagents are
  not granted `capture_source` by design (`SUBAGENT_ALLOWED_TOOLS` in
  `engine/delegation.py`): collecting an original is the main run's act.

**Capturing originals from any public host.** An issuer's report is often served
from a CDN or document host nobody can list in advance. Set
`TRET_EGRESS_CAPTURE_ANY_PUBLIC_HOST=true` and `capture_source`, and only it,
drops the host allowlist (`capture_policy` in `tret/net/policy.py`); `fetch_url`
and `web_search` keep today's allowlist. Everything else still applies to
captures, on every redirect hop: https only, standard ports, every resolved
address must be public (private, loopback, link-local and CGNAT ranges are
refused), the byte ceiling, the content-type list and the `%PDF-` check. The
mode (`off`/`replay`/`on`) is inherited from research. Captured bytes are stored
as untrusted documents: the model may read them with `read_document`, as
untrusted text under the unverified banner, and nothing in them becomes a
citable fact; approvals gate packaging and writes. That is why this is widened
for captures and not for `fetch_url`, whose page text is the model's working
input for the rest of the run. Boot logs a note when the flag is on.

**An empty allowlist means the public web.** A general web search cannot run
against an allowlist, and an allowlist covering everything would be a comforting
lie. Set the variable and research becomes a real allowlist; leave it empty and
production boot warns you that it is open.

### What is NOT isolated

The same caveat as the pack safety scan (§5), for the same reason. This is an
allowlist enforced by code running inside the process it constrains, so it is a
guard rail, not a sandbox.

DNS rebinding is closed for direct connections: the address `check_url` vetted is
the address the client connects to (`tret/net/pinning.py`), on every redirect hop,
with TLS SNI and certificate checking still done against the hostname. It is not
closed behind a proxy (`TRET_EGRESS_PROXY` or a proxy in the environment): there
the proxy resolves the name, so the proxy must refuse private and link-local
ranges itself.

The boundary is the network around the workload:

```
TRET_EGRESS_PROXY=http://egress-proxy.internal:3128
```

Route the container through a proxy it cannot bypass, or give the pod a network
policy that can reach your LLM provider and nothing else. The controls in
`tret/net/` make the intent legible, catch mistakes, and give you the audit
trail; the network policy is what an attacker actually has to beat.

### The audit trail

Every research-class call — allowed and refused — is a row in `egress_calls`:
run, host, path, status, bytes, and the policy reason for a denial. **Query
strings are never stored**; they carry API keys and the private half of a search
term. Provider and catalog calls are counted in-process rather than per row (a
row per model call would double a run's writes to re-record what the run already
persists in full).

`GET /api/analytics/guardrails` reports it: hosts reached, bytes, and denials
grouped by reason. Rising `host_not_allowed` is usually a misconfigured
allowlist. Rising `private_address` is something steering an agent at your own
network, and is worth reading the run transcript over.

## 10. Model-provider data terms

Vendor review of 2026-10-19 (terms retrieved that day). Tret's shipped default
must not silently send user data to a provider that has not passed review, so
with `TRET_OPENROUTER_PROVIDER_PREFS` unset every OpenRouter call carries
`provider: {"zdr": true, "data_collection": "deny", "ignore": ["moonshotai"]}`
(`OPENROUTER_DEFAULT_PROVIDER_PREFS` in `tret/config.py`; the router's per-call
`ignore` evidence is unioned in). OpenRouter does not train, but forwards
prompts to downstream providers unless routing is restricted; Moonshot's own
terms allow it; Google's unpaid Gemini endpoint retains prompts, which ZDR
routing drops, leaving Google Vertex. Any explicit value replaces the default.

| Vendor | Position on training with API content | Source |
| --- | --- | --- |
| Anthropic | Commercial Terms §B: "Anthropic may not train models on Customer Content from Services". | [commercial-terms](https://www.anthropic.com/legal/commercial-terms) |
| OpenAI | Services Agreement §4.2: will not use Customer Content "to develop or improve the Services" unless agreed. | [services-agreement](https://openai.com/policies/services-agreement/) |
| OpenRouter | Does not train; downstream providers may unless the request restricts them (the default above). | [privacy](https://openrouter.ai/privacy) |
| Moonshot AI | Standard terms permit using Customer Content to improve its models unless agreed in writing. | [modeluse](https://platform.kimi.ai/docs/agreement/modeluse) |
| Google Gemini | Paid tier does not use prompts to improve products; unpaid tier does and allows human review. | [gemini-api/terms](https://ai.google.dev/gemini-api/terms) |

`kimi/*` models call Moonshot directly and run only with the operator's own
`TRET_MOONSHOT_API_KEY`, under Moonshot's terms. Tret ships no Moonshot key and
no `openrouter/moonshotai/*` fallback.

ZDR routing also changes *which host* serves a model. On OpenRouter's ZDR
endpoint list as of 2026-10-19 (`GET /api/v1/endpoints/zdr`), OpenAI models were
ZDR-eligible only through Azure endpoints and Anthropic models only through
Google Vertex and Amazon Bedrock; the first-party OpenAI and Anthropic endpoints
retain prompts for abuse monitoring and are skipped. Kimi models stay reachable
through third-party ZDR hosts (not Moonshot's own). Re-check the list when it
matters: it is OpenRouter's self-reported data, not a contractual guarantee.

ZDR routing can leave an OpenRouter model with no eligible endpoint, which fails
with "no eligible provider". To opt out knowingly, set
`TRET_OPENROUTER_PROVIDER_PREFS={}` (send nothing) or `{"zdr":false}`; see
[upgrading.md](upgrading.md).

## Minimum production checklist

- [ ] `TRET_ENVIRONMENT=production`
- [ ] unique `TRET_SECRET_KEY`, strong `TRET_ADMIN_PASSWORD`
- [ ] TLS in front, `TRET_COOKIE_SECURE=true`
- [ ] container/VM with a non-root user and controlled egress —
      [Dockerfile.fly](../Dockerfile.fly) does this already (a fixed-uid `tret`
      user; `fly-entrypoint.sh` fixes ownership of the mounted volume at boot,
      then drops root before exec'ing uvicorn), so this is a check on your
      deployment only if you built your own image from `backend/Dockerfile`
      instead, which does not set one
- [ ] `unshare` available, or network policy denying method egress
- [ ] packs reviewed as code, installed from a path only operators can write
- [ ] DB and `storage/` backed up, and backed up again before an upgrade
      (tret migrates the schema itself on boot — [upgrading.md](upgrading.md))
- [ ] proxy/WAF rate limit in front of `/api/auth/login`
- [ ] egress decided on purpose (§9): `TRET_EGRESS_RESEARCH` off unless the
      agents are meant to browse, an allowlist or a `TRET_EGRESS_PROXY` if they
      are, and a network policy behind both
