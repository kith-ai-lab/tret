"""The Microsoft Teams bot: notifications and approval cards.

    connector.py   inbound request verification, outbound token and sends
    cards.py       the Adaptive Cards (pure functions; titles, names, counts, links)
    notify.py      the notification sink: who gets which card, and when
    prefs.py       per-person notification switches

Mounted and registered only when `api/teams_auth.py::teams_bot_enabled` is true.
See docs/teams.md ("Notifications and approval cards (bot)").
"""
