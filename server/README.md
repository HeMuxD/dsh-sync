# dsh-sync-server

A content-addressed snapshot store for DSH workspaces. It holds bytes and a
revision counter and understands nothing about what a manifest means, which is
what lets the client's format evolve without a server change.

Pure standard library: no dependencies, no venv needed, one directory to back up.

## Quick start

```bash
# 1. issue a token (printed once)
dsh-sync-server --data-dir /var/lib/dsh-sync token add my-laptop

# 2. run it
dsh-sync-server --data-dir /var/lib/dsh-sync serve --host 0.0.0.0 --port 8787
```

The startup banner prints the listening address, the data directory and how
many tokens exist. With zero tokens issued it says so, because otherwise every
request would answer 401 with no hint why.

## Commands

| Command | Purpose |
|---|---|
| `serve` | Run the HTTP server. The only long-running command. |
| `token add <name> [--repo R]...` | Issue a credential. The plaintext is shown once. |
| `token list` | Show names, scopes and last use. Never the secret. |
| `token remove <name>` | Revoke immediately. |
| `repos [--json]` | List repositories with revision and size. |
| `gc [--repo R] [--apply]` | Find objects no revision references. Dry run by default. |
| `config` | Print the effective configuration. |

Global options: `--config PATH`, `--data-dir PATH`.

## Deployment

### Docker (recommended)

```bash
docker compose up -d
docker compose exec dsh-sync dsh-sync-server --data-dir /data token add my-laptop
```

The compose file publishes on `127.0.0.1:8787` and expects a reverse proxy to
terminate TLS. Put one in front: the server speaks plain HTTP unless you set
`tls_cert`/`tls_key`, and bearer tokens over plain HTTP are readable by anyone
on the path.

Reverse proxy checklist:

- Allow request bodies up to 2 MB (`client_max_body_size 2m` in nginx). The
  client chunks at 256 KiB, so a real object is small, but a manifest for a
  large workspace is not.
- Do not enable response buffering for `/v1/repos/*/objects`; object reads are
  binary and buffering them doubles memory for no benefit.
- Keep the `Host` header unchanged.

### Bare binary

Any Python 3.11+ works:

```bash
python -m venv /opt/dsh-sync && /opt/dsh-sync/bin/pip install /path/to/server
/opt/dsh-sync/bin/dsh-sync-server --config /etc/dsh-sync/config.toml serve
```

A systemd unit is in `packaging/dsh-sync-server.service`.

## Design

### Publication order

A client uploads objects, writes the manifest, and only then sets `HEAD`. The
server refuses a `HEAD` whose snapshot does not exist, so a reader never sees a
revision it cannot resolve. That single rule replaces any need for the server
to understand manifests.

### Durability

Objects are published by writing a temporary file and renaming it into place --
atomic, so a reader never sees a partial object -- but they are **not**
fsynced. Measured on a spinning disk, fsyncing every object drops throughput
from ~2500 objects/s to 34. It is safe to skip because:

- objects are content-addressed: a lost object fails its hash check on the
  client and can be re-uploaded, so nothing is silently corrupted;
- the commit point is `HEAD.json` and the manifest it names, and **those are**
  fsynced before the rename. A revision is either fully visible or not there.

`gc` only deletes when every retained manifest parses. An unreadable manifest
looks like "no references", and treating that as permission to delete would be
the one unrecoverable mistake this server could make.

### Leases

A push takes an exclusive lease on its repository, renewed by the holder and
expiring on the server's clock. The original tool used a "lock file older than
15 minutes is stale" rule, which a first push of a large workspace outlives --
so a second machine would take the lock mid-push and both would write `HEAD`.

`PUT /head` also refuses when a lease is held by someone else, so a client
whose lease expired cannot publish over a newer push.

### Names are hostile input

A repository name becomes a path component under `data_dir/repos`, and an
object name becomes two components under `objects/`. Both are validated
against a strict alphabet before any path join, and the server re-hashes every
uploaded object, rejecting a body that does not match its announced name.

## Protocol

All routes are under `/v1` and require `Authorization: Bearer <token>` except
`/v1/health`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1/health` | Liveness. Unauthenticated, says nothing about data. |
| GET | `/v1/repos` | Repositories this token may see. |
| GET | `/v1/repos/{repo}` | `exists`, `head`, `meta`, live `lease`. |
| PUT | `/v1/repos/{repo}` | Create, stamping project identity. |
| POST | `/v1/repos/{repo}/adopt` | Take over another project's identity. |
| GET | `/v1/repos/{repo}/head` | Current revision. |
| PUT | `/v1/repos/{repo}/head` | Publish a revision (**the commit point**). |
| GET | `/v1/repos/{repo}/snapshots` | Revision numbers. |
| GET/PUT | `/v1/repos/{repo}/snapshots/{rev}` | One manifest, stored verbatim. |
| GET | `/v1/repos/{repo}/objects` | Newline-delimited digests. |
| HEAD/GET/PUT | `/v1/repos/{repo}/objects/{hash}` | One object. |
| POST | `/v1/repos/{repo}/lock` | Acquire a push lease. |
| POST | `/v1/repos/{repo}/lock/{id}/renew` | Extend it. |
| DELETE | `/v1/repos/{repo}/lock/{id}` | Release it. |

`PUT` on an object answers **201** when it stored new bytes and **204** when
identical bytes were already present. Two machines racing on the same chunk is
the normal case, not a conflict.

Error bodies are `{"error": "code", "message": "..."}` with a stable `code`.

## Storage layout

```
<data_dir>/
  tokens.json                     sha256 digests only, mode 0600
  repos/<repo>/
    repo.json                     project identity
    HEAD.json                     {"rev": N, "snapshot": "000001", ...}
    lock.json                     the live lease, if any
    objects/ab/cdef...            content-addressed payloads
    snapshots/000001/manifest.json
```

## Tests

```bash
cd server && python -m unittest discover -s tests -t tests -v
```

Standard library only, so no network and no venv are needed. The suite covers
protocol rules, authentication, path-validation attacks, lease races, a live
socket round trip and `gc`.

## License

MIT. The snapshot/manifest model descends from HouxRay/DSH-remote-sync; see
`THIRD_PARTY_NOTICES.md` at the repository root.
