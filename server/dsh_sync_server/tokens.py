"""Bearer token authentication.

Tokens are generated once, printed once, and stored only as a SHA-256 digest.
A stolen `tokens.json` therefore does not yield usable credentials, and a token
cannot be recovered from the server -- losing one means issuing a new one.

Each token has a name (which machine it belongs to) and an optional scope. The
scope is the list of repository names it may touch; an empty list means "every
repository". Keeping this per token means a machine that only needs one project
cannot push to the others.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class TokenError(Exception):
    """Raised when a token cannot be loaded, parsed or verified."""


TOKEN_PREFIX = "dshs_"
"""Visible prefix so a leaked token is recognisable in a log or a paste."""

TOKEN_BYTES = 32
"""256 bits of entropy, base32-encoded for a copy-paste friendly string."""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TokenRecord:
    """One issued credential."""

    name: str
    digest: str
    repos: tuple[str, ...] = ()
    created_at: float = 0.0
    last_used_at: float = 0.0
    note: str = ""

    def allows(self, repo: str) -> bool:
        return not self.repos or repo in self.repos

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "digest": self.digest,
            "repos": list(self.repos),
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "note": self.note,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "TokenRecord":
        repos = raw.get("repos") or []
        if not isinstance(repos, list) or not all(isinstance(item, str) for item in repos):
            raise TokenError("token record has a non-list 'repos' field")
        digest = raw.get("digest")
        if not isinstance(digest, str) or len(digest) != 64:
            raise TokenError("token record has an invalid digest")
        return cls(
            name=str(raw.get("name") or "unnamed"),
            digest=digest,
            repos=tuple(repos),
            created_at=float(raw.get("created_at") or 0),
            last_used_at=float(raw.get("last_used_at") or 0),
            note=str(raw.get("note") or ""),
        )


class TokenStore:
    """The set of issued tokens, persisted as JSON on every change.

    Lookups are by digest, so verification never compares plaintext. The
    comparison itself uses `hmac.compare_digest` so a timing observer learns
    nothing about how much of a guessed digest matched.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._by_digest: dict[str, TokenRecord] = {}
        self._loaded_mtime: float | None = None

    def _read_file(self) -> list[TokenRecord]:
        try:
            raw = json.loads(self.path.read_text("utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, json.JSONDecodeError) as exc:
            raise TokenError(f"cannot read {self.path}: {exc}") from exc
        if isinstance(raw, dict):
            entries = raw.get("tokens", [])
        elif isinstance(raw, list):
            entries = raw
        else:
            raise TokenError(f"{self.path} must hold an object with a 'tokens' list")
        if not isinstance(entries, list):
            raise TokenError(f"{self.path}: 'tokens' must be a list")
        return [TokenRecord.from_json(item) for item in entries]

    def _ensure_loaded(self) -> None:
        """Reload when the file changed, so `token add` needs no restart."""
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            if self._loaded_mtime is not None:
                return
            self._loaded_mtime = 0.0
            self._by_digest = {}
            return
        if self._loaded_mtime == mtime:
            return
        records = self._read_file()
        self._by_digest = {record.digest: record for record in records}
        self._loaded_mtime = mtime

    def _write_file(self, records: list[TokenRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": 1, "tokens": [record.to_json() for record in records]},
            indent=2,
            ensure_ascii=False,
        )
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(payload + "\n", "utf-8")
        # Tokens are credentials: keep the file private regardless of umask.
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        self._loaded_mtime = self.path.stat().st_mtime

    def _all(self) -> list[TokenRecord]:
        return list(self._by_digest.values())

    def add(self, name: str, repos: list[str] | None = None, note: str = "") -> str:
        """Create a token and return its plaintext (the only time it exists)."""
        with self._lock:
            self._ensure_loaded()
            if any(record.name == name for record in self._all()):
                raise TokenError(f"a token named {name!r} already exists")
            token = TOKEN_PREFIX + base64.b32encode(secrets.token_bytes(TOKEN_BYTES)).decode("ascii").rstrip("=")
            record = TokenRecord(
                name=name,
                digest=_digest(token),
                repos=tuple(repos or ()),
                created_at=time.time(),
                note=note,
            )
            records = self._all() + [record]
            self._write_file(records)
            self._by_digest[record.digest] = record
            return token

    def remove(self, name: str) -> bool:
        with self._lock:
            self._ensure_loaded()
            remaining = [record for record in self._all() if record.name != name]
            if len(remaining) == len(self._by_digest):
                return False
            self._write_file(remaining)
            self._by_digest = {record.digest: record for record in remaining}
            return True

    def list(self) -> list[TokenRecord]:
        with self._lock:
            self._ensure_loaded()
            return sorted(self._all(), key=lambda record: record.created_at)

    def verify(self, token: str, repo: str | None = None) -> TokenRecord | None:
        """Return the matching record, or None.

        Never raises for a bad token: an unknown credential and a wrong one are
        indistinguishable to the caller by design.
        """
        if not token or not token.startswith(TOKEN_PREFIX):
            return None
        presented = _digest(token)
        with self._lock:
            self._ensure_loaded()
            record = self._by_digest.get(presented)
            if record is None:
                # Constant-time fallback: compare against every digest so a miss
                # costs the same as a hit regardless of where it would have sorted.
                for candidate in self._by_digest.values():
                    hmac.compare_digest(presented, candidate.digest)
                return None
            if not hmac.compare_digest(presented, record.digest):
                return None
            if repo is not None and not record.allows(repo):
                self._touch(record, used=True)
                return None
            self._touch(record, used=True)
            return record

    def _touch(self, record: TokenRecord, *, used: bool) -> None:
        """Record last use, but do not rewrite the file on every request.

        Rewriting on each call would both wear the disk and let a read-only
        observer infer traffic from mtimes; a coarse update is enough.
        """
        if not used:
            return
        now = time.time()
        if now - record.last_used_at < 3600:
            return
        updated = TokenRecord(
            name=record.name,
            digest=record.digest,
            repos=record.repos,
            created_at=record.created_at,
            last_used_at=now,
            note=record.note,
        )
        self._by_digest[record.digest] = updated
        try:
            self._write_file(self._all())
        except OSError:
            # Losing usage telemetry must never fail a request.
            pass
