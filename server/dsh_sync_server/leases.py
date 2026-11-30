"""Push leases: exclusive write access to one repository for a bounded time.

Why a lease instead of the "lock file older than 15 minutes is stale" rule the
original tool used: a first push of a 14 GB workspace takes longer than fifteen
minutes, so a second machine would decide the first one had crashed and take the
lock mid-push, then both would write HEAD. A lease fixes that by being renewed by
a live holder and expiring only when renewals stop.

Rules:

* The server's clock decides expiry. A client never sends a timestamp it wants
  honoured, because a machine with a wrong clock would otherwise hold a lease
  forever or lose one immediately.
* A lease is renewed by the holder only. Renewal by anyone else is refused.
* An expired lease may be taken over immediately: that is how a crashed holder
  releases its claim without an operator doing anything.
* Releasing is idempotent and always allowed for the holder, so a client whose
  network dropped after the final step can still clean up.

The lease lives on disk (so it is visible after a restart and to an operator)
and in memory (so the common path is a lock, not a syscall).
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GRACE_SECONDS = 30
"""Extra time a lease is considered held after its stated expiry.

Absorbs clock granularity and the round trip between a client's renewal and the
server's write, so a client that renews exactly on time is never locked out.
"""


class LeaseBusy(Exception):
    """Someone else holds the lease."""

    def __init__(self, holder: str, expires_at: float) -> None:
        super().__init__(f"repository is being written by {holder or 'another client'}")
        self.holder = holder
        self.expires_at = expires_at

    @property
    def retry_after(self) -> int:
        return max(1, int(self.expires_at + GRACE_SECONDS - time.time()))


class LeaseLost(Exception):
    """The caller's lease id is no longer the current holder."""


@dataclass(frozen=True)
class Lease:
    lease_id: str
    holder: str
    acquired_at: float
    expires_at: float

    def to_json(self) -> dict[str, Any]:
        return {
            "leaseId": self.lease_id,
            "holder": self.holder,
            "acquiredAt": self.acquired_at,
            "expiresAt": self.expires_at,
        }


class LeaseManager:
    """Per-repository leases, serialised inside one server process.

    A deployment runs one server process; `fcntl`-style cross-process locking is
    deliberately not used. If two processes must share a data directory, the
    on-disk lease still prevents the common case (both see a live lease), and the
    expiry bounds the damage of the racy window to one lease duration.
    """

    def __init__(self, ttl_seconds: int) -> None:
        self.ttl = max(10, int(ttl_seconds))
        self._guard = threading.Lock()
        self._leases: dict[str, Lease] = {}
        self._locks: dict[str, threading.Lock] = {}

    def _repo_lock(self, repo: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(repo, threading.Lock())

    def _read_disk(self, repo_dir: Path) -> Lease | None:
        try:
            raw = json.loads((repo_dir / "lock.json").read_text("utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        try:
            return Lease(
                lease_id=str(raw["leaseId"]),
                holder=str(raw.get("holder") or ""),
                acquired_at=float(raw.get("acquiredAt") or 0),
                expires_at=float(raw["expiresAt"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _write_disk(self, repo_dir: Path, lease: Lease | None) -> None:
        path = repo_dir / "lock.json"
        try:
            if lease is None:
                path.unlink()
                return
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(lease.to_json(), indent=2) + "\n", "utf-8")
            os.replace(tmp, path)
        except OSError:
            # The in-memory lease still governs this process; only operator
            # visibility is lost, which must not fail a push.
            pass

    @staticmethod
    def _live(lease: Lease | None) -> bool:
        return lease is not None and lease.expires_at + GRACE_SECONDS > time.time()

    def current(self, repo: str, repo_dir: Path) -> Lease | None:
        with self._repo_lock(repo):
            lease = self._leases.get(repo) or self._read_disk(repo_dir)
            if lease is not None and not self._live(lease):
                self._leases.pop(repo, None)
                self._write_disk(repo_dir, None)
                return None
            if lease is not None:
                self._leases[repo] = lease
            return lease

    def acquire(self, repo: str, repo_dir: Path, holder: str) -> Lease:
        with self._repo_lock(repo):
            existing = self._leases.get(repo) or self._read_disk(repo_dir)
            if self._live(existing):
                raise LeaseBusy(existing.holder, existing.expires_at)
            now = time.time()
            lease = Lease(
                lease_id=uuid.uuid4().hex,
                holder=holder,
                acquired_at=now,
                expires_at=now + self.ttl,
            )
            self._leases[repo] = lease
            self._write_disk(repo_dir, lease)
            return lease

    def renew(self, repo: str, repo_dir: Path, lease_id: str) -> Lease:
        with self._repo_lock(repo):
            existing = self._leases.get(repo) or self._read_disk(repo_dir)
            if existing is None or existing.lease_id != lease_id:
                raise LeaseLost(lease_id)
            if not self._live(existing):
                self._leases.pop(repo, None)
                self._write_disk(repo_dir, None)
                raise LeaseLost(lease_id)
            renewed = Lease(
                lease_id=existing.lease_id,
                holder=existing.holder,
                acquired_at=existing.acquired_at,
                expires_at=time.time() + self.ttl,
            )
            self._leases[repo] = renewed
            self._write_disk(repo_dir, renewed)
            return renewed

    def release(self, repo: str, repo_dir: Path, lease_id: str) -> bool:
        """Release the lease. Returns False when it was already gone.

        Releasing an expired or replaced lease is not an error: the holder's
        work is over either way, and reporting failure would only make a client
        retry a cleanup it cannot win.
        """
        with self._repo_lock(repo):
            existing = self._leases.get(repo) or self._read_disk(repo_dir)
            if existing is None:
                self._leases.pop(repo, None)
                self._write_disk(repo_dir, None)
                return False
            if existing.lease_id != lease_id:
                return False
            self._leases.pop(repo, None)
            self._write_disk(repo_dir, None)
            return True
