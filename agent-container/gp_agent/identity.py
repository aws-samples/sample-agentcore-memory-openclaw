"""User-id validation and path containment.

The ``user_id`` is assigned by a channel (the Signal relay or the web
companion), never typed by the person talking to the agent. It still ends up in
a memory namespace, a schedule name and possibly filesystem paths, so it is
validated against a strict allowlist before use (CWE-22 defense).
"""

from __future__ import annotations

import os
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


def resolve_within(base_dir: str, *segments: str) -> str:
    """Join ``segments`` under ``base_dir`` and confirm the result stays inside.

    Args:
        base_dir: The directory the result must remain within.
        *segments: Path segments to join under ``base_dir``.

    Returns:
        The absolute, normalized path.

    Raises:
        ValueError: When the joined path escapes ``base_dir``.
    """
    base = os.path.realpath(base_dir)
    candidate = os.path.realpath(os.path.join(base, *segments))
    if candidate != base and not candidate.startswith(base + os.sep):
        raise ValueError("resolved path escapes the base directory")
    return candidate
