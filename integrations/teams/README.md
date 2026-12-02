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

Add `--bot-id <bot application id>` to include the notification bot in the
manifest (personal scope). Without it the package has no `bots` entry. The Teams
app id defaults to a value derived from the host; set it with `--manifest-id
<guid>` and put the same value in `TRET_TEAMS_MANIFEST_ID`.

The result is `tret-teams.zip` in the current directory. Upload it to Teams as
a custom app.

`color.png` (192x192) and `outline.png` (32x32) are simple placeholder marks.
Replace them with your own artwork at the same sizes before you publish the
app to your organisation.

The full setup, from the Microsoft Entra app registration to connecting your
account, is in [docs/teams.md](../../docs/teams.md).
