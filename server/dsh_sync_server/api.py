"""HTTP routing for the sync server.

The surface is deliberately small and dumb: the server stores bytes and a
revision counter, and understands nothing about what a manifest means. That is
what keeps the wire format free to evolve on the client without a server change,
and it is why the client's own integrity checks remain authoritative.

Endpoints (all under /v1, all authenticated except /v1/health):

    GET    /v1/health
    GET    /v1/repos
    GET    /v1/repos/{repo}                      -> exists / head / meta
    PUT    /v1/repos/{repo}                      -> create, stamp identity
    POST   /v1/repos/{repo}/adopt                -> take over identity
    GET    /v1/repos/{repo}/head
    PUT    /v1/repos/{repo}/head                 -> publish a revision
    GET    /v1/repos/{repo}/snapshots
    GET    /v1/repos/{repo}/snapshots/{rev}
    PUT    /v1/repos/{repo}/snapshots/{rev}
    GET    /v1/repos/{repo}/objects              -> newline-delimited digests
    HEAD   /v1/repos/{repo}/objects/{hash}
    GET    /v1/repos/{repo}/objects/{hash}
    PUT    /v1/repos/{repo}/objects/{hash}
    POST   /v1/repos/{repo}/lock                 -> acquire
    POST   /v1/repos/{repo}/lock/{id}/renew
    DELETE /v1/repos/{repo}/lock/{id}

Design notes that are easy to get wrong:

* **Publication order matters.** A client uploads objects, writes the manifest,
  and only then sets HEAD. `PUT /head` is the only call that makes a revision
  visible, and the server refuses it unless the named snapshot exists. A reader
  can therefore never see a HEAD whose manifest is missing.
* **PUT object is idempotent.** It returns 201 when it stored new bytes and 204
  when identical bytes were already present. Two machines racing on the same
  chunk is normal, not a conflict.
* **The body hash must match the URL.** The server re-hashes every uploaded
  object and rejects a mismatch, so a client bug cannot poison the store.
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable

from . import PROTOCOL_VERSION, __version__
from .config import Config
from .leases import LeaseBusy, LeaseLost, LeaseManager
from .naming import NamingError, check_object_name, check_repo_name
from .store import Head, MAX_MANIFEST_BYTES, ObjectMissing, ObjectStore, RepoNotFound, StoreError, pad_rev
from .tokens import TokenRecord, TokenStore

_ROUTES: list[tuple[str, re.Pattern[str], str]] = [
    ("GET", re.compile(r"^/v1/health$"), "health"),
    ("GET", re.compile(r"^/v1/repos$"), "list_repos"),
    ("GET", re.compile(r"^/v1/repos/(?P<repo>[^/]+)$"), "inspect_repo"),
    ("PUT", re.compile(r"^/v1/repos/(?P<repo>[^/]+)$"), "ensure_repo"),
    ("POST", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/adopt$"), "adopt_repo"),
    ("GET", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/head$"), "get_head"),
    ("PUT", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/head$"), "put_head"),
    ("GET", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/snapshots$"), "list_snapshots"),
    ("GET", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/snapshots/(?P<rev>\d{1,9})$"), "get_snapshot"),
    ("PUT", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/snapshots/(?P<rev>\d{1,9})$"), "put_snapshot"),
    ("GET", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/objects$"), "list_objects"),
    ("HEAD", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/objects/(?P<hash>[0-9a-f]{64})$"), "head_object"),
    ("GET", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/objects/(?P<hash>[0-9a-f]{64})$"), "get_object"),
    ("PUT", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/objects/(?P<hash>[0-9a-f]{64})$"), "put_object"),
    ("POST", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/lock$"), "acquire_lease"),
    ("POST", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/lock/(?P<lease>[0-9a-f]{32})/renew$"), "renew_lease"),
    ("DELETE", re.compile(r"^/v1/repos/(?P<repo>[^/]+)/lock/(?P<lease>[0-9a-f]{32})$"), "release_lease"),
]


class ApiError(Exception):
    """An error with the status code it should produce."""

    def __init__(self, status: int, code: str, message: str, *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


class SyncApplication:
    """Transport-independent request handling, so it is testable without sockets."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.store = ObjectStore(config.repos_dir, max_object_bytes=config.max_object_bytes)
        self.tokens = TokenStore(config.token_file)
        self.leases = LeaseManager(config.lease_seconds)

    # ----------------------------------------------------------- dispatching

    def route(self, method: str, raw_path: str, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], bytes]:
        """Answer one request. Returns (status, headers, body)."""
        parsed = urllib.parse.urlsplit(raw_path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        for route_method, pattern, handler_name in _ROUTES:
            if route_method != method:
                continue
            match = pattern.match(path)
            if not match:
                continue
            handler: Callable[..., Any] = getattr(self, f"_handle_{handler_name}")
            try:
                return handler(headers, body, query, **match.groupdict())
            except ApiError as exc:
                extra = {"retry-after": str(exc.retry_after)} if exc.retry_after else {}
                return _json_response(exc.status, {"error": exc.code, "message": exc.message}, extra)
            except NamingError as exc:
                return _json_response(400, {"error": "bad-name", "message": str(exc)})
            except RepoNotFound:
                return _json_response(404, {"error": "repo-not-found", "message": "no such repository"})
            except ObjectMissing:
                return _json_response(404, {"error": "object-not-found", "message": "no such object"})
            except LeaseBusy as exc:
                return _json_response(
                    409,
                    {"error": "lease-busy", "message": str(exc), "holder": exc.holder},
                    {"retry-after": str(exc.retry_after)},
                )
            except LeaseLost as exc:
                return _json_response(410, {"error": "lease-lost", "message": str(exc)})
            except StoreError as exc:
                return _json_response(500, {"error": "store-failed", "message": str(exc)})

        # Distinguish "wrong method" from "no such path" so a client bug is obvious.
        for route_method, pattern, _ in _ROUTES:
            if route_method != method and pattern.match(path):
                return _json_response(405, {"error": "method-not-allowed", "message": f"{method} is not allowed here"})
        return _json_response(404, {"error": "not-found", "message": f"no route for {method} {path}"})

    # -------------------------------------------------------------- auth

    def _authenticate(self, headers: dict[str, str], repo: str | None) -> TokenRecord:
        """Return the token record, or raise 401/403."""
        raw = headers.get("authorization", "")
        if not raw.lower().startswith("bearer "):
            raise ApiError(401, "unauthenticated", "a Bearer token is required")
        token = raw[7:].strip()
        record = self.tokens.verify(token, repo)
        if record is not None:
            return record
        # One message for every 401: an unknown token and a wrong token are
        # indistinguishable to the caller on purpose. A valid token that is
        # merely out of scope gets a distinct 403 so the client can say why.
        if repo is not None and self.tokens.verify(token) is not None:
            raise ApiError(403, "forbidden", f"this token may not access {repo}")
        raise ApiError(401, "unauthenticated", "the token is not valid")

    # ------------------------------------------------------------ handlers

    def _handle_health(self, headers: dict[str, str], body: bytes, query: dict[str, Any], **_: str) -> tuple[int, dict[str, str], bytes]:
        """Unauthenticated liveness probe. Says nothing about stored data."""
        return _json_response(
            200,
            {
                "ok": True,
                "service": "dsh-sync-server",
                "version": __version__,
                "protocol": PROTOCOL_VERSION,
                "time": _now_iso(),
            },
        )

    def _handle_list_repos(self, headers: dict[str, str], body: bytes, query: dict[str, Any], **_: str) -> tuple[int, dict[str, str], bytes]:
        record = self._authenticate(headers, None)
        repos = self.store.list_repos()
        # A scoped token only ever sees the repositories it may touch, so the
        # picker in the UI cannot offer something the next call would reject.
        if record.repos:
            allowed = set(record.repos)
            repos = [repo for repo in repos if repo["name"] in allowed]
        return _json_response(200, {"repos": repos, "token": record.name})

    def _handle_inspect_repo(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        exists = self.store.exists(repo)
        head = self.store.read_head(repo) if exists else None
        meta = self.store.read_meta(repo) if exists else None
        lease = self.leases.current(repo, self.store.repo_dir(repo)) if exists else None
        return _json_response(
            200,
            {
                "repo": repo,
                "exists": exists,
                "writable": exists and _is_writable(self.store.repo_dir(repo)),
                "head": head.to_json() if head else None,
                "meta": meta,
                "lease": lease.to_json() if lease else None,
            },
        )

    def _handle_ensure_repo(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        project = _parse_json(body) or {}
        created = not self.store.exists(repo)
        meta = self.store.ensure_repo(repo, project)
        return _json_response(201 if created else 200, {"repo": repo, "created": created, "meta": meta})

    def _handle_adopt_repo(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        project = _parse_json(body) or {}
        if not project.get("id"):
            raise ApiError(400, "bad-request", "adopt needs a project id")
        meta = self.store.adopt(repo, project)
        return _json_response(200, {"repo": repo, "meta": meta})

    def _handle_get_head(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        head = self.store.read_head(repo)
        if head is None:
            return _json_response(404, {"error": "no-head", "message": "this repository has no revision yet"})
        return _json_response(200, head.to_json())

    def _handle_put_head(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        """Publish a revision. The single commit point of the whole protocol."""
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        if not self.store.exists(repo):
            raise RepoNotFound(repo)
        payload = _parse_json(body) or {}
        try:
            rev = int(payload["rev"])
        except (KeyError, TypeError, ValueError):
            raise ApiError(400, "bad-request", "HEAD needs an integer 'rev'")
        if rev < 1:
            raise ApiError(400, "bad-request", "rev must be >= 1")

        # The lease, when one is held, must belong to this writer: otherwise a
        # client whose lease expired could still publish and clobber a newer push.
        lease = self.leases.current(repo, self.store.repo_dir(repo))
        lease_id = payload.get("leaseId")
        if lease is not None and lease.lease_id != lease_id:
            raise ApiError(409, "lease-required", "this repository is leased; renew or wait")

        current = self.store.read_head(repo)
        if current is not None and rev != current.rev + 1:
            raise ApiError(
                409,
                "rev-conflict",
                f"HEAD is at rev {current.rev}; expected {current.rev + 1}, got {rev}",
            )
        # A revision must name a manifest that already exists, or a reader could
        # observe a HEAD it cannot resolve.
        if self.store.read_manifest(repo, rev) is None:
            raise ApiError(409, "missing-snapshot", f"snapshot {pad_rev(rev)} has not been written")

        head = Head(
            rev=rev,
            snapshot=pad_rev(rev),
            at=str(payload.get("at") or _now_iso()),
            writer=dict(payload.get("writer") or {}),
        )
        self.store.write_head(repo, head)
        return _json_response(200, head.to_json())

    def _handle_list_snapshots(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        if not self.store.exists(repo):
            raise RepoNotFound(repo)
        return _json_response(200, {"snapshots": self.store.list_snapshots(repo)})

    def _handle_get_snapshot(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, rev: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        data = self.store.read_manifest(repo, int(rev))
        if data is None:
            raise ApiError(404, "snapshot-not-found", f"snapshot {rev} does not exist")
        return 200, {"content-type": "application/json"}, data

    def _handle_put_snapshot(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, rev: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        if not self.store.exists(repo):
            raise RepoNotFound(repo)
        if not body:
            raise ApiError(400, "bad-request", "a manifest body is required")
        if len(body) > MAX_MANIFEST_BYTES:
            raise ApiError(413, "too-large", f"manifest exceeds {MAX_MANIFEST_BYTES} bytes")
        # Validate that it is JSON, but keep the bytes exactly as received so the
        # client's hash over the manifest stays meaningful.
        try:
            json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "bad-manifest", f"manifest is not valid JSON: {exc}")
        self.store.write_snapshot(repo, int(rev), body)
        return _json_response(201, {"repo": repo, "rev": int(rev)})

    def _handle_list_objects(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        if not self.store.exists(repo):
            raise RepoNotFound(repo)
        # Newline-delimited so a 100k-object repository stays a compact body the
        # client can stream instead of a JSON array it must parse whole.
        digest_lines = "\n".join(self.store.list_objects(repo))
        return 200, {"content-type": "text/plain; charset=utf-8"}, digest_lines.encode("utf-8")

    def _handle_head_object(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, hash: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        name = check_object_name(hash)
        size = self.store.object_size(repo, name)
        if size is None:
            return 404, {"content-type": "text/plain"}, b""
        return 200, {"content-type": "text/plain", "content-length": str(size)}, b""

    def _handle_get_object(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, hash: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        data = self.store.read_object(repo, check_object_name(hash))
        return 200, {"content-type": "application/octet-stream"}, data

    def _handle_put_object(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, hash: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        name = check_object_name(hash)
        if len(body) > self.config.max_object_bytes:
            raise ApiError(413, "too-large", f"object exceeds {self.config.max_object_bytes} bytes")
        digest, created = self.store.put_object(repo, body, name=name)
        if not created:
            # 204 means "already there"; a body would be meaningless and some
            # HTTP clients discard it anyway.
            return 204, {"content-type": "application/json; charset=utf-8"}, b""
        return _json_response(201, {"hash": digest, "created": True})

    # ---------------------------------------------------------------- leases

    def _handle_acquire_lease(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        if not self.store.exists(repo):
            raise RepoNotFound(repo)
        payload = _parse_json(body) or {}
        holder = str(payload.get("holder") or headers.get("x-dsh-sync-host") or "unknown")
        lease = self.leases.acquire(repo, self.store.repo_dir(repo), holder)
        return _json_response(201, lease.to_json())

    def _handle_renew_lease(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, lease: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        renewed = self.leases.renew(repo, self.store.repo_dir(repo), lease)
        return _json_response(200, renewed.to_json())

    def _handle_release_lease(self, headers: dict[str, str], body: bytes, query: dict[str, Any], repo: str, lease: str, **_: str) -> tuple[int, dict[str, str], bytes]:
        self._authenticate(headers, repo)
        repo = check_repo_name(repo)
        released = self.leases.release(repo, self.store.repo_dir(repo), lease)
        return _json_response(200, {"released": released})


class SyncRequestHandler(BaseHTTPRequestHandler):
    """Adapts `BaseHTTPRequestHandler` to `SyncApplication`.

    The application object is set on the server instance, so the handler stays
    cheap to construct (one per connection, not one per request).
    """

    protocol_version = "HTTP/1.1"
    server_version = f"dsh-sync-server/{__version__}"

    # Injected by the server factory below.
    app: SyncApplication

    def log_message(self, fmt: str, *args: Any) -> None:
        if not self.app.config.request_log:
            return
        super().log_message(fmt, *args)

    def _dispatch(self) -> None:
        if "chunked" in (self.headers.get("transfer-encoding") or "").lower():
            # Without Content-Length the body length is unknown here, and quietly
            # treating it as empty would make the client's request fail in a
            # confusing way much later. Refuse it at the door instead.
            self._respond(
                411,
                {"content-type": "application/json"},
                b'{"error":"length-required","message":"requests must send Content-Length"}',
            )
            return
        length = _content_length(self.headers)
        limit = self.app.config.max_object_bytes
        # A manifest can legally be far larger than one object, so the two limits
        # are separate; the bigger of the two bounds what we will buffer.
        ceiling = max(limit, MAX_MANIFEST_BYTES)
        if length > ceiling:
            self._respond(413, {"content-type": "application/json"}, b'{"error":"too-large"}')
            return
        body = self.rfile.read(length) if length else b""
        headers = {key.lower(): value for key, value in self.headers.items()}
        try:
            status, extra, payload = self.app.route(self.command, self.path, headers, body)
        except Exception as exc:  # noqa: BLE001 - a crash must still answer
            self.log_error("unhandled error: %r", exc)
            status, extra, payload = 500, {"content-type": "application/json"}, json.dumps(
                {"error": "internal", "message": "the server failed to handle this request"},
            ).encode()
        self._respond(status, extra, payload)

    def _respond(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.send_response(status)
        # RFC 7230 3.3.2: a 204 or 304 must not carry Content-Length at all.
        # Sending "0" happens to work with most clients but is not correct, and
        # a strict proxy can reject it.
        bodyless = status in (204, 304)
        sent_length = False
        for key, value in headers.items():
            if key.lower() == "content-length":
                if bodyless:
                    continue
                sent_length = True
            self.send_header(key, value)
        if bodyless:
            self.end_headers()
            return
        if not sent_length:
            self.send_header("content-length", str(len(body)))
        if "x-dsh-sync-protocol" not in {key.lower() for key in headers}:
            self.send_header("x-dsh-sync-protocol", str(PROTOCOL_VERSION))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    do_GET = _dispatch
    do_PUT = _dispatch
    do_POST = _dispatch
    do_DELETE = _dispatch
    do_HEAD = _dispatch


def _content_length(headers: Any) -> int:
    raw = headers.get("content-length")
    if not raw:
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, value)


def _bearer(headers: dict[str, str]) -> str:
    raw = headers.get("authorization", "")
    return raw[7:].strip() if raw.lower().startswith("bearer ") else ""


def _json_response(status: int, payload: Any, extra: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    headers = {"content-type": "application/json; charset=utf-8", **(extra or {})}
    return status, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _parse_json(body: bytes) -> dict[str, Any] | None:
    if not body:
        return None
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(400, "bad-request", f"body is not valid JSON: {exc}")
    if not isinstance(parsed, dict):
        raise ApiError(400, "bad-request", "body must be a JSON object")
    return parsed


def _is_writable(directory: Any) -> bool:
    try:
        probe = directory / f".probe-{socket.gethostname()}-{time.time_ns()}"
        probe.write_bytes(b"ok")
        probe.unlink()
        return True
    except OSError:
        return False


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
