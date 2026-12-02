# tret in Microsoft Teams

This guide shows how to open tret as a tab inside Microsoft Teams. It is
off by default. Nothing here changes how tret behaves for anyone until you
set the settings in step 2.

## What you get

A signed-in Teams user opens tret from the Teams app bar (a personal tab). The
tab is the normal tret web app shown in a frame (an iframe) inside Teams. The
package offers a personal tab only: adding tret as a tab in a channel or group
chat is not supported yet.

Browsers do not send tret's session cookie to a frame that sits on another
site, so the tab signs in differently:

1. The tab asks Teams for a Microsoft Entra ID token. This is Teams single
   sign-on, and it needs no password prompt.
2. The tab posts that token to tret.
3. tret returns a short-lived session token. It lasts 1 hour and is renewed
   silently while the tab is open. The tab keeps it in memory only.

tret never creates accounts from Teams. The first time, the person clicks
**Connect tret account**, signs in to tret in a Teams popup window, signs in
with Microsoft, and tret binds their Microsoft identity (tenant id and object
id) to their existing tret account. They can disconnect in Settings.

## Requirements

- tret served over HTTPS on a public hostname, for example `app.example.com`.
  Teams will not load a tab from `http://` or from `localhost`.
- `TRET_APP_URL` set to that public https URL. tret builds the Microsoft
  redirect URI for the account-link popup from it.
- tret serving its own web app. This is the single-image deployment, such as
  [Fly.io](deploy-fly.md). In the docker-compose layout a separate nginx
  container serves the web app with fixed headers, and the Teams tab does not
  work there unless you edit that file by hand (see
  [What does not work yet](#what-does-not-work-yet)).
- Permission to register an app in Microsoft Entra ID, and to upload a custom
  app in Teams (or an admin who can do it for you).
- The server must be able to reach `login.microsoftonline.com`, to fetch
  Microsoft's signing keys. With `TRET_EGRESS=off`, Teams sign-in cannot work.
- Existing tret accounts. People who will use the tab need one already.

Microsoft lists its own tab requirements in
[Requirements for tab apps](https://learn.microsoft.com/en-us/microsoftteams/platform/tabs/how-to/tab-requirements).

## Step 1: Register the Entra app

This registration is separate from the one used for the Microsoft 365 file
connection in [connections.md](connections.md). Do not reuse that one. It has
different permissions and a client secret, and this one needs no client secret.

Microsoft's own walkthrough is
[Register your tab app in Microsoft Entra ID](https://learn.microsoft.com/en-us/microsoftteams/platform/tabs/how-to/authentication/tab-sso-register-aad).
The steps below are the same, filled in for tret.

1. In the [Microsoft Entra admin center](https://entra.microsoft.com), go to
   **App registrations** and choose **New registration**. Under supported
   account types, pick **single tenant** if only your own organisation will
   use the tab. Pick **Accounts in any organizational directory** (multitenant)
   if people from other organisations will use it. Note the **Application
   (client) ID** after you save.
2. Open **Expose an API**.
   - Set the **Application ID URI** to `api://<your tret host>/botid-<client id>`,
     for example `api://app.example.com/botid-11111111-2222-3333-4444-555555555555`.
     The `botid-` form is the one we recommend, because it keeps working if a
     bot is added to the app later. Microsoft documents
     `api://<your tret host>/<client id>` for apps that only have tabs, and
     tret accepts that form too if you set it as the App ID URI.
   - Choose **Add a scope**. Name it `access_as_user`, set **Who can consent**
     to **Admins and users**, and fill in the consent display text (for example,
     "Teams can call tret as the signed-in user"). Save it.
3. Under **Authorized client applications**, choose **Add a client
   application** once for each ID below, and tick the `access_as_user` scope
   each time. These are the Teams and Microsoft 365 clients that are allowed to
   ask for a token for your app without a separate consent prompt. tret also
   accepts Teams sign-in tokens only when they were issued to one of these
   seven clients, so no other application can use the scope. If your
   organisation allows it, leave user consent as it is.

   | Client | Application ID |
   | --- | --- |
   | Teams desktop and mobile | `1fec8e78-bce4-4aaf-ab1b-5451cc387264` |
   | Teams web | `5e3ce6c0-2b1f-4285-8d4b-75ee78787346` |
   | Microsoft 365 web | `4765445b-32c6-49b0-83e6-1d93765276ca` |
   | Microsoft 365 desktop | `0ec893e0-5785-4de6-99da-4ed124e5296c` |
   | Microsoft 365 mobile and Outlook desktop | `d3590ed6-52b3-4102-aeff-aad2292ab01c` |
   | Outlook web | `bc59ab01-8403-45c6-8796-ac3ef710b3e3` |
   | Outlook mobile | `27922004-5251-4030-b22d-91ecd9a37ea4` |

4. Open **Manifest** in the registration and set the accepted access token
   version to 2 (`requestedAccessTokenVersion` to `2`, under `api` in the
   current manifest format). tret accepts both v1 and v2 tokens, but v2 is
   recommended.

5. Open **Authentication**, choose **Add a platform**, then **Web**, and set
   the **Redirect URI** to `https://<your tret host>/teams/link`, for example
   `https://app.example.com/teams/link`. Under **Implicit grant and hybrid
   flows**, tick **ID tokens**. The account-link popup uses this to prove which
   Microsoft account someone is.

You do not need a client secret for this registration.

## Step 2: Configure tret

Set these environment variables on the server (on Fly, with `fly secrets set`
or in `fly.toml`). All use the `TRET_` prefix.

| Setting | What it does |
| --- | --- |
| `TRET_TEAMS_CLIENT_ID` | The registration's Application (client) ID. Empty (the default) turns Teams sign-in off, and the `/api/auth/teams/*` routes do not exist. |
| `TRET_TEAMS_APP_ID_URI` | The Application ID URI from step 1. tret accepts it as a second valid token audience. Setting it is recommended. |
| `TRET_TEAMS_SCOPE` | The scope name a token must carry. Default `access_as_user`. |
| `TRET_TEAMS_ALLOWED_TENANTS` | Comma-separated list of Entra tenant IDs (GUIDs) whose users may sign in. Empty means any tenant, and even then only accounts that were linked in tret can get in. **A single-tenant registration must list its one tenant ID here.** With exactly one tenant listed, tret sends the Microsoft sign-in to that tenant. Otherwise it uses the multi-tenant `organizations` endpoint, which a single-tenant registration rejects. |
| `TRET_TEAMS_EXTRA_CLIENT_IDS` | Comma-separated GUIDs of extra client applications whose tokens tret accepts. Default empty. tret accepts only the seven Microsoft clients from step 1, so you rarely need this. |
| `TRET_APP_URL` | An existing setting. Set it to the public https URL of this deployment, for example `https://app.example.com`. The link popup's redirect URI is built from it. |
| `TRET_FRAME_ANCESTORS` | Comma-separated hosts that may show tret in a frame. See below. |

A working example:

```bash
TRET_APP_URL="https://app.example.com"
TRET_TEAMS_CLIENT_ID="11111111-2222-3333-4444-555555555555"
TRET_TEAMS_APP_ID_URI="api://app.example.com/botid-11111111-2222-3333-4444-555555555555"
TRET_TEAMS_ALLOWED_TENANTS="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
TRET_FRAME_ANCESTORS="*.cloud.microsoft,teams.microsoft.com,*.teams.microsoft.com,*.microsoft365.com,*.office.com,outlook.office.com,outlook.office365.com"
```

### Allowing the frame

By default tret refuses to be shown in a frame. It sends
`X-Frame-Options: DENY` and a Content Security Policy of
`frame-ancestors 'none'`. This stops other sites from embedding tret to trick
people into clicking things (clickjacking).

When `TRET_FRAME_ANCESTORS` is set, tret instead sends
`frame-ancestors 'self' <your hosts>` and drops `X-Frame-Options`. Entries are
host sources such as `teams.microsoft.com` or `*.teams.microsoft.com`. A bare
`*` is rejected. The hosts Microsoft documents for Teams and Microsoft 365 are
the ones in the example above. Leave the setting empty on deployments that do
not use Teams, so the default headers stay as they are.

Restart tret after changing any of these. Check that the tab can sign in by
opening `https://app.example.com/` in a browser and confirming it loads as
before.

## Step 3: Build and upload the app package

The package is a zip file with a manifest and two icons. Build it with the
script in `integrations/teams/`. It needs only Python 3, with nothing to
install:

```bash
python integrations/teams/build_package.py \
  --host app.example.com \
  --client-id 11111111-2222-3333-4444-555555555555 \
  --developer-name "Example Org" \
  --website-url https://example.com \
  --privacy-url https://example.com/privacy \
  --terms-url https://example.com/terms
```

The developer name and the three URLs are required because Teams asks for real
ones, and the script does not make them up. Optional flags are `--app-id` (the
Teams app GUID, by default a stable one derived from the host),
`--app-id-uri` (default `api://<host>/botid-<client id>`, so pass it if you
chose the other form in step 1), `--name` (default `tret`, 30 characters at
most), `--version` and `--out` (default `tret-teams.zip`). The script checks
its inputs and stops with a message if one is wrong.

The manifest points Teams at one page that tret serves:

- `https://app.example.com/?inTeams=1` is the tab itself. The `inTeams=1` flag
  lets Teams mobile, which loads tabs as a top-level page rather than in a
  frame, start Teams sign-in.

tret also serves a `/teams/config` page, for adding the tab to a channel or chat.
The manifest does not use it (see "What does not work yet").

A second page, `https://app.example.com/teams/link`, is the account-link popup
from step 4. The tab opens it, not the manifest, which is why it must be a
registered redirect URI in step 1.

The manifest asks for the `identity` permission and nothing else. It has no
bot, message extension or notifications.

To install it for yourself or for testing, open Teams, choose **Apps**,
**Manage your apps**, then **Upload an app**, and pick the zip. To make it
available to your whole organisation, an admin uploads it in the
[Teams admin center](https://admin.teams.microsoft.com) under **Teams apps**,
**Manage apps**. Your Teams admin may need to allow custom apps or
sideloading first. If the upload option is missing, that is the usual reason.

The icons in `integrations/teams/` (`color.png` at 192 by 192 and
`outline.png` at 32 by 32) are simple placeholders. Replace them with your own
artwork at the same sizes, then build the package again.

## Step 4: Connect your account

1. Open the tret app in Teams. The first time, the tab says: "To use tret in
   Microsoft Teams, connect your tret account once. After that, this tab signs
   you in automatically."
2. Click **Connect tret account**. A popup window opens at `/teams/link`. Sign
   in to tret there if you are not already.
3. The popup asks "Connect your Microsoft account to the tret account
   <email>?" Press **Continue with Microsoft**, then pick your Microsoft
   account on Microsoft's sign-in page.
4. The popup says "Connected. You can close this window." and the tab signs
   you in. From now on, opening the tab signs you in without asking.

If you pick a different Microsoft account from the one you are signed in to
Teams with, tret refuses to link it and nothing is linked. The popup says
"That Microsoft account is different from the one signed in to Teams. Pick the
same account and try again." Press **Try again** and pick the right account.

To disconnect, open Settings (in the tab or in a browser). The **Microsoft
Teams** section shows "Connected as <label>" with a **Disconnect** button.
Confirm the dialog titled "Disconnect Microsoft Teams". If the account is not
linked, the section reads "Not connected. Open the tret tab in Microsoft Teams
to connect."

## How sign-in works and what tret trusts

tret checks every Teams token before it issues a session. It verifies:

- the **signature**, against Microsoft's published signing keys;
- the **audience**, which must be your client ID or your Application ID URI;
- the **issuer**, which must match the tenant the token says it came from;
- the **expiry**;
- the **scope**, which must include `TRET_TEAMS_SCOPE`; and
- the **client application** the token was issued to, which must be one of the
  Microsoft Teams or Microsoft 365 clients from step 1, or an ID listed in
  `TRET_TEAMS_EXTRA_CLIENT_IDS`.

Identity comes from the token's tenant ID and object ID. tret never uses a
display name or an email address to decide who someone is, because those can
be changed or repeated. If `TRET_TEAMS_ALLOWED_TENANTS` is set, a token from
any other tenant is refused.

The account link is made by a real Microsoft sign-in in the popup. tret binds
the Microsoft identity it gets back to your tret session on the server, so
nothing secret passes through Teams.

The session token lives in the tab's memory only. It lasts 1 hour and the tab
renews it silently. A Teams sign-in is never given a browser cookie session.
Disconnecting the account (Settings, Microsoft Teams, **Disconnect**) or
disabling it ends access at once.

When the tret account's password is changed, or an administrator revokes its
sessions, every Teams session token for it stops working at once. The stored
Microsoft link is removed the next time the tab tries to sign in, and the
person must then connect again. Until that happens, Settings can still show
"Connected as ..." (see
[hardening.md](hardening.md#credential-lifecycle-and-session-revocation)).

Framing is allowed only for the hosts you list in `TRET_FRAME_ANCESTORS`.

## Notifications and approval cards (bot)

Optional. tret can send approval requests and finished-work notices as cards in
a one-to-one Teams chat. Approvers can approve or reject from the card. It is off
until you set the bot secret.

1. In Azure, create an **Azure Bot** resource. Make it single-tenant: Microsoft
   retired multi-tenant bot creation in 2025. Use the Entra app from step 1 or a
   new one as its identity.
2. Set the bot's **messaging endpoint** to `https://<your host>/api/teams/messages`.
3. In the bot's channels, enable **Microsoft Teams**.
4. In the Entra app, create a **client secret**.
5. Set these in tret (see `.env.example`):
   - `TRET_TEAMS_BOT_SECRET`: the client secret. Empty keeps the bot off.
   - `TRET_TEAMS_BOT_APP_ID`: the bot's application id. Empty uses `TRET_TEAMS_CLIENT_ID`.
   - `TRET_TEAMS_BOT_TENANT_ID`: your tenant id. Empty uses the legacy `botframework.com` authority.
   - `TRET_TEAMS_BOT_SERVICE_HOSTS`: hosts the bot may call. Empty is `smba.trafficmanager.net`.
   - `TRET_TEAMS_MANIFEST_ID`: the Teams app id, so cards open the tab. Use the
     same value you pass to `--manifest-id` when you build the package.
   The bot also needs `TRET_TEAMS_CLIENT_ID` and `TRET_APP_URL`. `TRET_APP_URL` must
   be an `https://` URL. The built-in default (`http://localhost:8000`) does not
   turn the bot on. For local development only, set `TRET_TEAMS_BOT_ALLOW_LOCAL=true`
   to accept a localhost URL.
6. Rebuild the package with `--bot-id <bot application id>` and upload it again.
   Without `--bot-id` the package has no bot.

**What a card contains.** Titles, names, counts and links. Never a finding's text,
document text or model output. Teams keeps cards in your tenant, so tret keeps
them short.

Names and titles in a card are cleaned: Markdown, link syntax and web addresses
are removed, and an invisible zero-width space follows each dot inside a word
(except between digits), so Teams does not turn something like a host name into
a link. The text reads as typed. If you copy it, the invisible character comes
along.

**Who gets a card.** A person gets a card only if they have installed the app
themselves, have connected their Microsoft account in the tab, are active, and
are a current member of the workspace. Approval requests go to approvers and
above, not to the person whose run produced the finding. After three approval
cards for one run, one "more findings are waiting" card is sent and no more.
Batches send one card per person when they first need a look (waiting for
review, or held at the gate). The same card is updated when the batch moves on,
including when it completes, so it stops saying "waiting for review". Cards are
only updated for people who are still members, still linked and still allowed.
The cap counts the whole run, including work delegated to sub-runs.

**Switches.** Each person has three switches in Settings: approval requests,
batch finished, and chat run finished (off by default). A workspace can turn all
Teams notifications off with `teams_notifications: false` in its settings
document; there is no screen for this yet.

**Decisions.** The Approve and Reject buttons run the same code as the app, and
tret checks the person's role in the workspace at the moment of the click.
Holding a card, or forwarding it, grants nothing. A decision made from a card is
marked as made in Teams on the approval record, and the other approvers' cards
are updated.

Only plain records (verdicts and other recorded findings) can be decided from a
card. These cannot, and their cards have only an "Open in tret" link:
- `connected_write`: approving it uploads a file to a connected location.
- `package_map`: approving it starts packaging a document.
- `draft_section`: a drafted document section that should be read first.
- Anything produced by a batch run: batches send one summary card, not one per finding.

If someone replays the click on one of these, tret answers "Open tret to review
this one." and decides nothing.

**Limits.**
- Only one-to-one chats are served. Channels and group chats are ignored.
- The notifier runs inside the tret process, so use a single machine. A restart
  can drop a notification that was being sent.
- A card needs the person to have installed the app for themselves and linked
  their account. Someone who removes the app stops receiving cards.

## Chat with the bot

Optional, on top of the notification bot. Set `TRET_TEAMS_BOT_CHAT=true` (the bot
itself must be enabled). Without it the bot answers a message with a short notice.
Rebuild the package with `--bot-id <id> --chat` so Teams lets people attach files
and shows the commands.

**What a message does.** A linked person writes to the bot in their one-to-one
chat. tret starts a turn in an ordinary tret chat session, owned by that person
and visible in the app's session list, and streams the agent's reply into the
chat. It runs the same checks as sending a message in the app. Someone who has not
connected their account gets only a card asking them to; nothing they wrote is
used. A message that is not from a one-to-one chat is ignored.

**Commands.** Send the word alone: `help`, `new` (start a new session), `workspace`
(pick the workspace from a card), `stop` (stop the reply being written). A person
who belongs to more than one workspace is asked to pick one first, and has to send
the message again afterwards. A message longer than 32,000 characters is refused.

**Files.** Files attached in Teams (up to 5 per message, 25 MB each) are stored as
documents in the chosen workspace and attached to the turn, like an upload in the
app. They are fetched only from hosts in `TRET_TEAMS_FILE_HOSTS` (default
`sharepoint.com`, subdomains included), over https, with no credentials, and are
never fetched through redirects. Pasted images and other attachments are ignored.
A file that cannot be read stops the message: no turn is started.

**Streaming.** The reply appears as it is written, updated about once a second.
Teams closes a stream 10 minutes after it starts, so tret closes it at 8 minutes
with what has been written, and sends the complete answer as a new message when the
run ends. If Teams refuses streaming, the complete answer arrives as one message at
the end. Every answer comes with an "Open in tret" button, and a line saying how
many findings are waiting for review when the run recorded any.

**What goes to Teams.**
- The reply text, sent as the agent wrote it. Teams stores it in your organisation's
  tenant, and Teams may preview links in it.
- Tool activity is not sent: while the agent works the chat only says it is working.
- When a run fails, the chat says "The run failed. Open tret for details." and
  nothing from the error itself. A stopped run says "Stopped."
- Answers over 20,000 characters are cut, with a note to open tret.
- Findings are reviewed in tret or from the approval cards, not from the chat.
- Before the first update, before the final answer and before any message that
  repeats text, and then about every 30 seconds while a reply is streaming (and on
  every keepalive), tret checks again that the person is still linked, active, and
  a member of the workspace, and that the workspace has not been archived or
  switched off. Text can therefore keep streaming for up to about 30 seconds after
  access is lost. When the check fails, the chat only says "Open tret to see this
  answer." The same check also notices a run that has finished without tret seeing
  its end, and delivers its reply.
- The "Send to tret" action passes other people's text to the agent as quoted
  material, marked as not being instructions. That reduces the risk of someone
  steering the agent through a message, but does not remove it: review what the
  agent produces, especially if it can write files or call connected tools.

**One reply at a time.** While a reply from the bot is being written, or while a
message is still being started (downloading its files, say), a new message (or "Send
to tret") is answered with "still working" and, once there is a run, a Stop button. Stop works
on that reply, or on a reply to the same session that the same person started in
the app.

**Messages are handled in the background.** Teams gets its answer at once; files
are downloaded and the run is started afterwards. A message Teams delivers twice is
handled once. All attached files are checked and downloaded before any is stored; if
one fails, none is kept. If the message cannot start a run after the files were
stored (the session is busy, or tret is restarting), the stored copies are deleted
again.

**Limits.**
- Only one-to-one chats are served. Channels and group chats are not.
- Pasted images are not read yet.
- The bridge uses the process's in-process event bus, so use a single machine.
- After a clean shutdown, a person whose reply was being written gets "tret
  restarted while working on this. Send your message again." at shutdown, and
  nothing more after the restart. That is one short attempt (2 seconds); if it
  cannot be sent in time they hear nothing and have to write again.
- After a crash or a kill, tret tells the person after it comes back up that the
  run was interrupted (or delivers the reply, if the run had finished).
- Shutdown takes up to about 11 seconds longer with the bot on (notifications 5,
  messages 1, bridges 2, restart notices 3). Make sure your platform's kill timeout
  (Fly's `kill_timeout`) covers `TRET_SHUTDOWN_DRAIN_SECONDS` plus about 15 seconds.
- Files that were being downloaded when tret was killed leave temporary files in the
  storage directory. tret removes ones older than an hour at start-up.
- Teams file download links currently work without a token. From 1 March 2027
  Microsoft requires a token obtained with a certificate or a managed identity.
  This version does not implement that, so file intake will stop working then
  unless it is updated.

## Send a message to tret

Optional, on top of chat. Set `TRET_TEAMS_BOT_MESSAGE_ACTION=true` (the bot and
`TRET_TEAMS_BOT_CHAT` must be on) and rebuild the package with
`--bot-id <id> --chat --message-action`. On any Teams message, "..." then
"Send to tret" opens a small dialog: pick the workspace, say what tret should do
(or leave it blank for a summary and next steps), and send.

**What it does.** tret starts a new chat session in the workspace you chose,
owned by you, seeded with that message. The answer arrives in your one-to-one chat
with the bot, as a plain message with an "Open in tret" button, and never in the
conversation the message came from. Nothing is posted there. Follow-up messages in
your chat with the bot continue that session.

**What the agent sees.** Your instruction, then the message's text, marked as
quoted material (with the sender's name and the link to the message when Teams
gives one) and not as instructions. The message text is capped at 16,000 characters.

**Requirements and limits.**
- You must have opened a chat with the bot first, because the answer has nowhere to
  go otherwise.
- Your Microsoft account must be connected to tret, as for the other features.
- One reply at a time: while tret is still answering your last message, the dialog
  says so.
- The answer is not streamed. You get a short "working" note, then the answer.
- The message's text is copied into the tret workspace you choose. That is your
  responsibility, the same as pasting it there yourself.

## What does not work yet

- Adding tret as a tab in a team channel or group chat. A manifest with a
  channel or group tab has to declare `supportsChannelFeatures` (tier 1), which the
  manifest schema this package uses does not have, and Teams rejects the upload
  with "We couldn't parse the app manifest". The package therefore has a personal
  tab only.
- Besides the tab, the only Teams surface is the optional notification bot
  (see "Notifications and approval cards (bot)") and, if you turn it on, chat with
  the bot (see "Chat with the bot") and a "Send to tret" message action (see "Send a
  message to tret"). Notifications, cards and chat are for one-to-one chats only.
- Channels and group chats are not served by the bot. Only the message action works
  from them, and its answer goes to your one-to-one chat.
- Pasted images are not read.
- The workspace switch for Teams notifications (`teams_notifications` in the
  workspace settings) has no admin screen yet.
- File intake depends on Teams download links that work without a token. From
  1 March 2027 Microsoft requires a token obtained with a certificate or a managed
  identity, which this version does not implement.
- The bridge and the notifier run inside one tret process: multi-machine
  deployments are not supported.
- The "Send to tret" dialog cannot choose the agent; it uses the workspace's
  default chat agent.
- Billing and credit purchase screens, and connecting file sources, show an
  "Open tret in your browser to use this" note inside the tab. Open tret in a
  browser for these.
- The HTML preview pane shows a simplified inline render inside the tab.
- Teams mobile sign-in is designed to work through the `inTeams=1` flag, but
  it has not been tested on a device.
- The docker-compose layout is not supported as shipped. Its nginx container
  sends its own fixed headers from `frontend/nginx.conf`. To use the tab there
  you must edit the `frame-ancestors` and `X-Frame-Options` lines in that file
  by hand and rebuild the container. `TRET_FRAME_ANCESTORS` does not reach it.
- Creating tret accounts from Teams is not supported, by design. Someone with
  no tret account needs one created first, by an admin or an invite.

## Troubleshooting

- **Teams says "We couldn't parse the app manifest".** That message does not say
  why. Import the same zip in the Developer Portal for Teams ("Apps", then "Import
  app"): it reports the specific errors.

**The tab is blank, or Teams says it refused to connect.** The frame hosts are
not set, or the response still carries the default headers. Check that
`TRET_FRAME_ANCESTORS` is set and tret was restarted. In your browser's
developer tools, look at the response headers for `/`: you should see a
`Content-Security-Policy` with `frame-ancestors 'self'` followed by your hosts,
and no `X-Frame-Options`. If you run the docker-compose layout, this is the
nginx limitation above.

**The "Connect tret account" prompt keeps coming back.** The popup was blocked
by the browser or by Teams, so the link never finished, or a different
Microsoft account was picked in the popup than the one signed in to Teams.
Allow popups for Teams and try again, picking the same Microsoft account. It
also returns after the account was disconnected in Settings.

**Sign-in fails with a 401.** The token was rejected. Check these in order:

- `TRET_TEAMS_CLIENT_ID` matches the registration's Application (client) ID.
- The Application ID URI in the registration, in `TRET_TEAMS_APP_ID_URI` and in
  the manifest (`--app-id-uri`) are all the same string.
- The `access_as_user` scope exists, and its name matches `TRET_TEAMS_SCOPE`.
- The Teams and Microsoft 365 client IDs from step 1 are authorised for that
  scope.
- The user's tenant is in `TRET_TEAMS_ALLOWED_TENANTS`, if you set it.
- The registration's accepted access token version is set as in step 1. v1
  and v2 tokens carry different audience values, so the client ID and the
  Application ID URI settings must both be correct.

**Microsoft shows a redirect URI error.** The redirect URI is missing from the
registration, or `TRET_APP_URL` does not match the host. Add
`https://<your tret host>/teams/link` as a Web redirect URI (step 1) and check
that `TRET_APP_URL` is the same public https URL.

**Microsoft says the application is not found in the directory, or needs a
tenant-specific endpoint.** The registration is single-tenant and
`TRET_TEAMS_ALLOWED_TENANTS` is not set. List its one tenant ID there.

**"Teams sign-in is unavailable".** The server cannot reach Microsoft. Outbound
access is switched off (`TRET_EGRESS=off`) or blocked by a firewall or proxy.
Allow `login.microsoftonline.com`, then try again.
