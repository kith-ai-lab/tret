# tret in Microsoft Teams

This directory builds the Microsoft Teams app package that opens tret as a
tab in Teams. It holds a manifest template, two icons, and a script that fills
in the template and zips it.

The script uses only the Python 3 standard library. Build the package with:

```bash
python integrations/teams/build_package.py \
  --host app.example.com --client-id <Entra application (client) ID> \
  --developer-name "Example Org" --website-url https://example.com \
  --privacy-url https://example.com/privacy --terms-url https://example.com/terms
```

The package has a personal tab only. Adding tret as a tab in a channel or group
chat is not supported yet, because a manifest with a channel or group tab must
declare `supportsChannelFeatures`, which the manifest schema used here does not
have. If Teams only says "We couldn't parse the app manifest" when you upload a
package, import it in the Developer Portal for Teams ("Apps", then "Import app"),
which reports the specific errors.

Optional flags:

- `--bot-id <bot application id>`: include the bot in the manifest (personal
  scope), for notifications and approval cards. Without it the package has no
  `bots` entry.
- `--manifest-id <guid>` (also spelled `--app-id`): the Teams app id. It defaults
  to a value derived from the host. Put the same value in
  `TRET_TEAMS_MANIFEST_ID` so cards can open the tab.
- `--chat`: for the conversational bot (`TRET_TEAMS_BOT_CHAT`). Lets the bot
  receive files and lists its commands (`help`, `new`, `workspace`, `stop`). Needs
  `--bot-id`.
- `--message-action`: adds the "Send to tret" message action
  (`TRET_TEAMS_BOT_MESSAGE_ACTION`). Needs `--bot-id` and `--chat`.

The result is `tret-teams.zip` in the current directory. Upload it to Teams as
a custom app.

`color.png` (192x192) and `outline.png` (32x32) are simple placeholder marks.
Replace them with your own artwork at the same sizes before you publish the
app to your organisation.

The full setup, from the Microsoft Entra app registration to connecting your
account, is in [docs/teams.md](../../docs/teams.md).
