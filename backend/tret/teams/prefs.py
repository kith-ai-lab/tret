"""Per-person Teams notification switches, stored on `ExternalIdentity.notify_prefs`."""
from __future__ import annotations

from tret.db.models import ExternalIdentity

PREF_KEYS = ("approvals", "batch_finished", "run_finished")
DEFAULT_PREFS: dict[str, bool] = {"approvals": True, "batch_finished": True, "run_finished": False}


def effective_prefs(identity: ExternalIdentity) -> dict[str, bool]:
    """The identity's switches with defaults filled in. A null column, or a key
    missing from it, means the default; anything that is not a bool is ignored."""
    stored = identity.notify_prefs if isinstance(identity.notify_prefs, dict) else {}
    return {k: stored[k] if isinstance(stored.get(k), bool) else DEFAULT_PREFS[k] for k in PREF_KEYS}
