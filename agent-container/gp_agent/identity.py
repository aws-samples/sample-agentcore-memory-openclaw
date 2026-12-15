"""User-id validation.

The ``user_id`` is assigned by the Signal relay's allowlist, never typed by the
person talking to the agent. It still ends up in a memory namespace, a schedule
name and DynamoDB keys, so it is validated against a strict allowlist first.
"""

from __future__ import annotations

import re

_SAFE_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_valid_user_id(user_id: str) -> bool:
    """Return ``True`` when ``user_id`` is safe to embed in paths and namespaces.

    Allows 1-64 characters from ``[A-Za-z0-9_-]``: no separators, dots, NUL or
    other traversal characters.

    Args:
        user_id: The candidate id (already stripped).

    Returns:
        ``True`` when the id matches the allowlist.
    """
    return bool(_SAFE_USER_ID_RE.match(user_id or ""))
