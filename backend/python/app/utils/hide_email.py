"""``HIDE_EMAIL``, the one install-wide switch that hides members' emails.

Node reads the same variable (``backend/nodejs/apps/src/modules/user_management/utils/hide-email.ts``) and hides an
email only for the exact value ``true``; this reads it the same way, so the two services never disagree on whether an
install shows emails. Read on each call: a test or an operator who changes it needs no restart of this module.
"""

from __future__ import annotations

import os

HIDE_EMAIL = "HIDE_EMAIL"


def emails_hidden() -> bool:
    """Whether the install hides members' emails: ``HIDE_EMAIL`` is exactly ``true``, as Node reads it."""
    return os.environ.get(HIDE_EMAIL) == "true"


__all__ = ["HIDE_EMAIL", "emails_hidden"]
