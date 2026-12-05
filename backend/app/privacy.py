"""Canonical detection of anonymized (deleted) user accounts.

``users.admin_delete_user`` soft-deletes an account: it keeps the row (so every
foreign key stays valid) but scrubs the profile and stamps two markers on it:

  * the real email is rewritten to the synthetic, non-routable address
    ``deleted+<id>@example.invalid`` (an optional ``-<n>`` collision suffix is
    appended when that address is already taken), and
  * ``banned_reason`` is set to ``"deleted"``.

This module centralizes the recognition of those markers so the vocabulary lives
in exactly one place. It is deliberately free of any SQLAlchemy/HTTP dependency:
users are read duck-typed through attribute access, which keeps it importable
from routers, serializers and unit tests alike.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # pragma: no cover - typing only, no runtime import
    from . import models


# Synthetic address written over a deleted account's real email. Matches
# ``deleted+<id>@example.invalid`` and the ``deleted+<id>-<n>@example.invalid``
# collision form. Compared case-insensitively, after trimming surrounding
# whitespace, so a re-cased or padded value is still recognized.
ANONYMIZED_EMAIL_RE = re.compile(
    r"^deleted\+\d+(?:-\d+)?@example\.invalid$", re.IGNORECASE
)

# ``banned_reason`` value stamped by ``admin_delete_user``.
ANONYMIZED_BANNED_REASON = "deleted"


def is_anonymized_user(user: Optional["models.User"]) -> bool:
    """Whether ``user`` was scrubbed by ``admin_delete_user``.

    Anonymization clears the profile and rewrites the email to the synthetic
    ``deleted+<id>@example.invalid`` address, while flagging the row with
    ``banned_reason = "deleted"``. Both markers are checked: the email signature
    survives a later unban (which clears ``banned_reason``), and ``banned_reason``
    catches a scrubbed row whose email was rewritten differently.

    ``is_banned`` is deliberately not used on its own - agency deletion and
    ordinary moderation bans set it without anonymizing the user, so a plain ban
    must never be classified as account anonymization.
    """
    if user is None:
        return False
    email = getattr(user, "email", None)
    if email and ANONYMIZED_EMAIL_RE.match(str(email).strip()):
        return True
    return getattr(user, "banned_reason", None) == ANONYMIZED_BANNED_REASON
