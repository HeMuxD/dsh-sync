"""Command line entry point: `dsh-sync-server <command>`.

Commands:

    serve           run the HTTP server (the only long-running one)
    token add       issue a credential, printed once
    token list      show issued credentials (never their secrets)
    token remove    revoke one by name
    repos           list repositories on this server
    gc              report (and with --apply, delete) unreferenced objects
    config          show the effective configuration

Every command supports `--config PATH`; without one the built-in defaults are
used, which is enough to start on loopback for a trial run.
"""

from __future__ import annotations

import argparse
import json
import signal
import ssl
import sys
import time
from typing import Any

from . import PROTOCOL_VERSION, __version__
from .api import SyncApplication, SyncRequestHandler
from .config import Config, ConfigError, load_config
from .naming import NamingError, check_repo_name
from .store import ObjectStore, pad_rev
from .tokens import TokenError


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dsh-sync-server",
        description="Content-addressed snapshot store for DSH workspaces.",
    )
    parser.add_argument("--version", action="version", version=f"dsh-sync-server {__version__} (protocol {PROTOCOL_VERSION})")
    parser.add_argument("--config", "-c", default=None, help="path to a TOML config file")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="storage root (default from config, else ./data)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the HTTP server")
    serve.add_argument("--host", default=None, help="listen address (default from config, else 127.0.0.1)")
    serve.add_argument("--port", type=int, default=None, help="listen port (default from config, else 8787)")

    token = sub.add_parser("token", help="manage access tokens")
    token_sub = token.add_subparsers(dest="token_command", required=True)
    add = token_sub.add_parser("add", help="issue a new token")
    add.add_argument("name", help="a label, usually the machine name")
    add.add_argument("--repo", action="append", default=[], help="restrict this token to this repository (repeatable)")
    add.add_argument("--note", default="", help="free-form note shown in 'token list'")
    token_sub.add_parser("list", help="list tokens (no secrets)")
    remove = token_sub.add_parser("remove", help="revoke a token")
    remove.add_argument("name")

    repos = sub.add_parser("repos", help="list repositories")
    repos.add_argument("--json", action="store_true", help="machine-readable output")

    gc = sub.add_parser("gc", help="find objects no revision references")
    gc.add_argument("--repo", default=None, help="limit to one repository")
    gc.add_argument("--apply", action="store_true", help="actually delete (default is a dry run)")

    sub.add_parser("config", help="print the effective configuration")
    return parser


def _config_from_args(args: argparse.Namespace) -> Config:
    overrides: dict[str, Any] = {}
    if getattr(args, "host", None):
        overrides["listen_host"] = args.host
    if getattr(args, "port", None) is not None:
        overrides["listen_port"] = args.port
    if getattr(args, "data_dir", None):
        overrides["data_dir"] = args.data_dir
    return load_config(args.config, overrides or None)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        config = _config_from_args(args)
        if args.command == "serve":
            return _serve(config)
        if args.command == "token":
            return _token(args, config)
        if args.command == "repos":
            return _repos(args, config)
        if args.command == "gc":
            return _gc(args, config)
        if args.command == "config":
            return _show_config(config)
    except (ConfigError, TokenError, NamingError, OSError) as exc:
        print(f"dsh-sync-server: {exc}", file=sys.stderr)
        return 2
    parser.error("no command")
    return 2


# --------------------------------------------------------------------- serve


def _serve(config: Config) -> int:
    from http.server import ThreadingHTTPServer

    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.repos_dir.mkdir(parents=True, exist_ok=True)

    app = SyncApplication(config)
    # Count the tokens once at startup: an empty deployment would otherwise
    # accept every request with 401 and give an operator no hint why.
    issued = len(app.tokens.list())
    _print_banner(config, issued)

    handler = type("_BoundHandler", (SyncRequestHandler,), {"app": app})
    try:
        server = ThreadingHTTPServer((config.listen_host, config.listen_port), handler)
    except OSError as exc:
        print(f"dsh-sync-server: cannot listen on {config.listen_host}:{config.listen_port}: {exc}", file=sys.stderr)
        return 1
    server.daemon_threads = True

    if config.tls_cert and config.tls_key:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            context.load_cert_chain(str(config.tls_cert), str(config.tls_key))
        except (OSError, ssl.SSLError) as exc:
            print(f"dsh-sync-server: cannot load TLS material: {exc}", file=sys.stderr)
            return 1
        server.socket = context.wrap_socket(server.socket, server_side=True)

    def _stop(signum: int, _frame: Any) -> None:
        # shutdown() must run off the serving thread, hence the thread wrapper.
        import threading

        print(f"\ndsh-sync-server: received signal {signum}, shutting down", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            # Not the main thread, or the platform lacks the signal; the default
            # behaviour (immediate exit) is acceptable.
            pass

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        print("dsh-sync-server: stopped", flush=True)
    return 0


def _print_banner(config: Config, token_count: int) -> None:
    url = config.advertised_url()
    print(f"dsh-sync-server {__version__} (protocol {PROTOCOL_VERSION})", flush=True)
    print(f"  listening : {config.scheme}://{config.listen_host}:{config.listen_port}", flush=True)
    print(f"  advertised: {url}", flush=True)
    print(f"  data dir  : {config.data_dir}", flush=True)
    print(f"  tokens    : {token_count} issued", flush=True)
    if token_count == 0:
        print("  !! no tokens yet -- issue one with: dsh-sync-server token add <machine-name>", flush=True)
    if config.listen_host not in ("127.0.0.1", "::1", "localhost") and config.scheme == "http":
        print("  !! listening on a non-loopback address over plain HTTP; put TLS in front of it", flush=True)
    print("  ready", flush=True)


# --------------------------------------------------------------------- token


def _token(args: argparse.Namespace, config: Config) -> int:
    from .tokens import TokenStore

    store = TokenStore(config.token_file)
    command = args.token_command
    if command == "add":
        token = store.add(args.name, repos=args.repo, note=args.note)
        print(f"issued token '{args.name}'", flush=True)
        if args.repo:
            print(f"  scope: {', '.join(args.repo)}", flush=True)
        else:
            print("  scope: every repository", flush=True)
        print("", flush=True)
        print(token, flush=True)
        print("", flush=True)
        print("This is the only time the token is shown. Store it now:", flush=True)
        print("  client settings -> transport: http -> token", flush=True)
        return 0
    if command == "list":
        records = store.list()
        if not records:
            print("no tokens issued yet", flush=True)
            return 0
        print(f"{'NAME':<24} {'SCOPE':<28} {'CREATED':<20} LAST USED", flush=True)
        for record in records:
            scope = ", ".join(record.repos) if record.repos else "all repositories"
            created = time.strftime("%Y-%m-%d %H:%M", time.localtime(record.created_at))
            used = time.strftime("%Y-%m-%d %H:%M", time.localtime(record.last_used_at)) if record.last_used_at else "never"
            print(f"{record.name:<24} {scope:<28} {created:<20} {used}", flush=True)
        return 0
    if command == "remove":
        if store.remove(args.name):
            print(f"revoked '{args.name}'", flush=True)
            return 0
        print(f"no token named '{args.name}'", file=sys.stderr)
        return 1
    return 2


# --------------------------------------------------------------------- repos


def _repos(args: argparse.Namespace, config: Config) -> int:
    store = ObjectStore(config.repos_dir, max_object_bytes=config.max_object_bytes)
    repos = store.list_repos()
    if args.json:
        print(json.dumps(repos, ensure_ascii=False, indent=2), flush=True)
        return 0
    if not repos:
        print(f"no repositories under {config.repos_dir}", flush=True)
        return 0
    for repo in repos:
        size_mb = (repo.get("bytes") or 0) / 1024 / 1024
        print(
            f"{repo['name']:<28} rev {pad_rev(int(repo.get('rev') or 0))}"
            f"  {size_mb:9.1f} MB  {repo.get('updatedAt') or '-'}"
            f"  {repo.get('writer') or '-'}",
            flush=True,
        )
    return 0


# ------------------------------------------------------------------------ gc


def _gc(args: argparse.Namespace, config: Config) -> int:
    """Delete objects that no retained revision references.

    Every object named by any snapshot under `snapshots/` is kept. Everything
    else is unreachable: a push that was interrupted after uploading but before
    writing its manifest leaves exactly that kind of garbage.

    Deleting is opt-in (`--apply`) because a manifest that cannot be parsed
    would otherwise look like "no references", and that would be catastrophic.
    """
    store = ObjectStore(config.repos_dir, max_object_bytes=config.max_object_bytes)
    names = [args.repo] if args.repo else [repo["name"] for repo in store.list_repos()]
    total_freed = 0
    for name in names:
        check_repo_name(name)
        if not store.exists(name):
            print(f"{name}: not found", file=sys.stderr)
            continue
        referenced: set[str] = set()
        unreadable: list[int] = []
        for rev in store.list_snapshots(name):
            data = store.read_manifest(name, rev)
            if data is None:
                unreadable.append(rev)
                continue
            try:
                manifest = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                unreadable.append(rev)
                continue
            for entry in manifest.get("files") or []:
                for key in ("hash",):
                    value = entry.get(key)
                    if isinstance(value, str):
                        referenced.add(value)
                for chunk in entry.get("chunks") or []:
                    if isinstance(chunk, str):
                        referenced.add(chunk)
            for session in manifest.get("sessions") or []:
                for entry in session.get("files") or []:
                    if isinstance(entry.get("hash"), str):
                        referenced.add(entry["hash"])
                    for chunk in entry.get("chunks") or []:
                        if isinstance(chunk, str):
                            referenced.add(chunk)
        if unreadable:
            print(
                f"{name}: refusing to collect -- manifests unreadable for rev(s) {unreadable}",
                file=sys.stderr,
            )
            continue
        stored = set(store.list_objects(name))
        orphans = sorted(stored - referenced)
        freed = 0
        for digest in orphans:
            path = store.object_path(name, digest)
            try:
                freed += path.stat().st_size
                if args.apply:
                    path.unlink()
            except OSError:
                continue
        total_freed += freed
        verb = "deleted" if args.apply else "would delete"
        print(
            f"{name}: {len(stored)} objects, {len(referenced)} referenced, "
            f"{verb} {len(orphans)} ({freed / 1024 / 1024:.1f} MB)",
            flush=True,
        )
    if not args.apply and total_freed:
        print("dry run: pass --apply to delete", flush=True)
    return 0


# -------------------------------------------------------------------- config


def _show_config(config: Config) -> int:
    payload = {
        "listen": f"{config.listen_host}:{config.listen_port}",
        "scheme": config.scheme,
        "advertised_url": config.advertised_url(),
        "data_dir": str(config.data_dir),
        "repos_dir": str(config.repos_dir),
        "token_file": str(config.token_file),
        "max_object_bytes": config.max_object_bytes,
        "lease_seconds": config.lease_seconds,
        "default_quota_bytes": config.default_quota_bytes,
        "tls_cert": str(config.tls_cert) if config.tls_cert else None,
        "request_log": config.request_log,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
