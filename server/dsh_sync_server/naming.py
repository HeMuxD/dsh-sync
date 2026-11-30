"""Validation for names the client sends.

Everything in this module treats its input as hostile. A repository name ends up
as a directory below `data_dir/repos`, and an object name ends up as two path
components below `objects/`, so a name that escapes either would let a request
write outside the data directory. The checks are deliberately stricter than the
client's own naming: the server never trusts that the caller is our client.
"""

from __future__ import annotations

import re

MAX_REPO_NAME = 200
"""Long enough for `<project>-<6 hex>` plus a human suffix, short enough that
one component plus a data_dir comfortably fits PATH_MAX."""

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
"""A repository name is one path component.

Rejecting a leading dot keeps `..`, `.hidden` and `.tmp` out in one rule, and
the allowed alphabet excludes separators by construction.
"""

_OBJECT_RE = re.compile(r"^[0-9a-f]{64}$")
"""An object name is a SHA-256 digest in lowercase hex."""


class NamingError(ValueError):
    """The client supplied a name that cannot be used safely."""


def check_repo_name(name: str) -> str:
    if not isinstance(name, str) or not name:
        raise NamingError("repository name is empty")
    if len(name) > MAX_REPO_NAME:
        raise NamingError(f"repository name is longer than {MAX_REPO_NAME} characters")
    if name.startswith("."):
        raise NamingError("repository name must not start with a dot")
    if not _REPO_RE.match(name):
        raise NamingError(
            "repository name may contain only letters, digits, dot, underscore and dash, "
            "and must start with a letter or digit",
        )
    if ".." in name:
        raise NamingError("repository name must not contain '..'")
    return name


def check_object_name(name: str) -> str:
    if not isinstance(name, str) or not _OBJECT_RE.match(name):
        raise NamingError("object name must be a lowercase SHA-256 hex digest")
    return name


def object_relpath(name: str) -> str:
    """The two-level fan-out the object store uses: `objects/ab/cdef...`."""
    return f"objects/{name[:2]}/{name[2:]}"
