"""The on-disk content-addressed object store.

Layout (one directory per repository):

    <data>/repos/<repo>/
        objects/ab/cdef...        object payloads, named by their SHA-256
        snapshots/<rev>/manifest.json
        HEAD.json
        lock.json                 the current push lease, if any
        repo.json                 project identity stamped by the first push

Durability policy -- this is the one non-obvious decision here:

An object is published by writing a temporary file and renaming it into place.
That rename is atomic, so a reader never sees a partial object. The object is
*not* fsynced, because fsync costs ~30 ms per file on a spinning disk and the
engine uploads tens of thousands of small objects; measured on this machine,
fsyncing every object drops throughput from ~2500 obj/s to 34 obj/s.

Omitting the fsync is safe here for two reasons:

1. Objects are content-addressed. If a power cut leaves an object missing or
   truncated, the client's own integrity check on pull detects it and can
   re-upload exactly that object. Nothing is silently corrupted: a bad object
   always fails loudly against its hash.
2. The *commit point* is `HEAD.json` (and the snapshot manifest it names).
   Both are fsynced before the rename that publishes them, so a revision is
   either fully visible or not visible at all -- never half-written.

A revision that is visible therefore always names objects that the client can
verify; an object that vanished is reported as missing rather than served short.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .naming import NamingError, check_object_name, check_repo_name, object_relpath

MAX_MANIFEST_BYTES = 64 * 1024 * 1024
"""A manifest lists every synced file, so it grows with the workspace.

64 MiB is ~300k files at ~200 bytes each, well past any realistic workspace
while still bounding what one request can make the server buffer.
"""


class StoreError(Exception):
    """A storage-level failure the API layer should report as 5xx."""


class RepoNotFound(StoreError):
    """No such repository."""


class ObjectMissing(StoreError):
    """A referenced object is absent from disk."""


@dataclass(frozen=True)
class Head:
    rev: int
    snapshot: str
    at: str
    writer: dict[str, Any]

    def to_json(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "snapshot": self.snapshot,
            "at": self.at,
            "writer": self.writer,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "Head":
        return cls(
            rev=int(raw["rev"]),
            snapshot=str(raw.get("snapshot") or f"{int(raw['rev']):06d}"),
            at=str(raw.get("at") or ""),
            writer=dict(raw.get("writer") or {}),
        )


def pad_rev(rev: int) -> str:
    return f"{rev:06d}"


def _atomic_write(path: Path, data: bytes, *, durable: bool) -> None:
    """Publish `data` at `path` atomically, optionally fsyncing first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise StoreError(f"cannot write {path}: {exc}") from exc


class ObjectStore:
    """One deployment's storage root, shared by every repository."""

    def __init__(self, repos_dir: Path, *, max_object_bytes: int) -> None:
        self.repos_dir = Path(repos_dir)
        self.max_object_bytes = max_object_bytes
        self.repos_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- repos

    def repo_dir(self, repo: str) -> Path:
        return self.repos_dir / check_repo_name(repo)

    def object_path(self, repo: str, name: str) -> Path:
        return self.repo_dir(repo) / object_relpath(check_object_name(name))

    def exists(self, repo: str) -> bool:
        try:
            return self.repo_dir(repo).is_dir()
        except NamingError:
            return False

    def list_repos(self) -> list[dict[str, Any]]:
        """Every repository, shaped for the `repos` listing the client shows."""
        out: list[dict[str, Any]] = []
        try:
            entries = sorted(self.repos_dir.iterdir())
        except OSError:
            return out
        for entry in entries:
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            meta = self._read_json(entry / "repo.json") or {}
            head = self._read_json(entry / "HEAD.json")
            # A directory without either file is scratch, not a repository.
            if not meta and not head:
                continue
            writer = (head or {}).get("writer") or {}
            out.append(
                {
                    "name": entry.name,
                    "workspaceId": str(meta.get("workspaceId") or ""),
                    "workspaceName": str(meta.get("workspaceName") or ""),
                    "createdAt": meta.get("createdAt"),
                    "rev": int((head or {}).get("rev") or 0),
                    "updatedAt": (head or {}).get("at"),
                    "writer": str(writer.get("hostname") or ""),
                    "bytes": self._repo_bytes(entry),
                },
            )
        out.sort(key=lambda item: str(item.get("updatedAt") or ""), reverse=True)
        return out

    def _repo_bytes(self, repo_dir: Path) -> int:
        """Best-effort size, from the manifest rather than a disk walk.

        A walk over a repository with 100k objects would make `repos` unusably
        slow, and the number is informational only.
        """
        head = self._read_json(repo_dir / "HEAD.json")
        if not head:
            return 0
        manifest = self._read_json(repo_dir / "snapshots" / pad_rev(int(head.get("rev") or 0)) / "manifest.json")
        if not manifest:
            return 0
        total = 0
        for entry in manifest.get("files") or []:
            try:
                total += int(entry.get("size") or 0)
            except (TypeError, ValueError):
                continue
        return total

    def ensure_repo(self, repo: str, project: dict[str, Any] | None) -> dict[str, Any]:
        """Create the repository layout and stamp the owning project identity."""
        directory = self.repo_dir(repo)
        for sub in ("objects", "snapshots"):
            (directory / sub).mkdir(parents=True, exist_ok=True)
        meta_path = directory / "repo.json"
        meta = self._read_json(meta_path)
        if meta is None:
            meta = {
                "schema": 2,
                "name": repo,
                "workspaceId": (project or {}).get("id"),
                "workspaceName": (project or {}).get("name"),
                "createdAt": _now_iso(),
                "createdBy": (project or {}).get("host") or "",
            }
            _atomic_write(meta_path, _json_bytes(meta), durable=True)
        return meta

    def read_meta(self, repo: str) -> dict[str, Any] | None:
        return self._read_json(self.repo_dir(repo) / "repo.json")

    def adopt(self, repo: str, project: dict[str, Any]) -> dict[str, Any]:
        """Take ownership of a repository whose identity belongs to another project."""
        directory = self.repo_dir(repo)
        if not directory.is_dir():
            raise RepoNotFound(repo)
        meta_path = directory / "repo.json"
        current = self._read_json(meta_path) or {}
        current.update(
            {
                "schema": 2,
                "name": repo,
                "workspaceId": project.get("id"),
                "workspaceName": project.get("name"),
                "adoptedAt": _now_iso(),
            },
        )
        _atomic_write(meta_path, _json_bytes(current), durable=True)
        return current

    # -------------------------------------------------------------- objects

    def put_object(self, repo: str, data: bytes, *, name: str | None = None) -> tuple[str, bool]:
        """Store one object. Returns (digest, created).

        Idempotent: uploading bytes that already exist succeeds without
        rewriting them, because two machines racing on the same chunk is the
        normal case, not an error.
        """
        directory = self.repo_dir(repo)
        if not directory.is_dir():
            raise RepoNotFound(repo)
        digest = hashlib.sha256(data).hexdigest()
        if name is not None and name != digest:
            raise NamingError(f"object body hashes to {digest}, not the announced {name}")
        target = directory / object_relpath(digest)
        if target.exists() and target.stat().st_size == len(data):
            return digest, False
        _atomic_write(target, data, durable=False)
        return digest, True

    def has_object(self, repo: str, name: str) -> bool:
        return self.object_path(repo, name).is_file()

    def read_object(self, repo: str, name: str) -> bytes:
        path = self.object_path(repo, name)
        try:
            return path.read_bytes()
        except FileNotFoundError as exc:
            raise ObjectMissing(name) from exc
        except OSError as exc:
            raise StoreError(f"cannot read object {name}: {exc}") from exc

    def object_size(self, repo: str, name: str) -> int | None:
        try:
            return self.object_path(repo, name).stat().st_size
        except OSError:
            return None

    def list_objects(self, repo: str) -> list[str]:
        """Every stored digest, sorted.

        The client fetches this once per operation so it can skip uploads that
        already exist. Returning digests only keeps the response small.
        """
        objects = self.repo_dir(repo) / "objects"
        out: list[str] = []
        try:
            shards = sorted(objects.iterdir())
        except OSError:
            return out
        for shard in shards:
            if not shard.is_dir():
                continue
            prefix = shard.name
            for entry in shard.iterdir():
                if entry.is_file() and not entry.name.endswith(".tmp"):
                    out.append(prefix + entry.name)
        out.sort()
        return out

    # ------------------------------------------------------------ snapshots

    def read_head(self, repo: str) -> Head | None:
        raw = self._read_json(self.repo_dir(repo) / "HEAD.json")
        if not raw:
            return None
        try:
            return Head.from_json(raw)
        except (KeyError, TypeError, ValueError) as exc:
            raise StoreError(f"HEAD.json in {repo} is malformed: {exc}") from exc

    def write_snapshot(self, repo: str, rev: int, manifest: bytes) -> None:
        if len(manifest) > MAX_MANIFEST_BYTES:
            raise StoreError(f"manifest exceeds {MAX_MANIFEST_BYTES} bytes")
        _atomic_write(self.repo_dir(repo) / "snapshots" / pad_rev(rev) / "manifest.json", manifest, durable=True)

    def read_manifest(self, repo: str, rev: int) -> bytes | None:
        path = self.repo_dir(repo) / "snapshots" / pad_rev(rev) / "manifest.json"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        if len(data) > MAX_MANIFEST_BYTES:
            raise StoreError(f"stored manifest {repo}/{pad_rev(rev)} exceeds the size limit")
        return data

    def list_snapshots(self, repo: str) -> list[int]:
        directory = self.repo_dir(repo) / "snapshots"
        out: list[int] = []
        try:
            entries = list(directory.iterdir())
        except OSError:
            return out
        for entry in entries:
            if entry.is_dir() and entry.name.isdigit():
                out.append(int(entry.name))
        out.sort()
        return out

    def write_head(self, repo: str, head: Head) -> None:
        """Publish a new revision. This is the durability commit point."""
        _atomic_write(self.repo_dir(repo) / "HEAD.json", _json_bytes(head.to_json()), durable=True)

    # --------------------------------------------------------------- helpers

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StoreError(f"cannot read {path}: {exc}") from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def delete_repo(self, repo: str) -> bool:
        directory = self.repo_dir(repo)
        if not directory.is_dir():
            return False
        shutil.rmtree(directory)
        return True


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
