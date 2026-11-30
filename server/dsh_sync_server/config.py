"""Configuration loading.

One TOML file describes a deployment. Everything has a working default so that
`dsh-sync-server serve` starts with an empty config, but a real deployment sets
`data_dir` and `public_url` at minimum.

The file is read once at startup: the server never re-reads it, so a change
takes a restart. That is deliberate -- a half-applied config while a push is
running is worse than a restart.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any


class ConfigError(Exception):
    """The config file is missing, unreadable, or self-contradictory."""


DEFAULT_MAX_OBJECT_BYTES = 1024 * 1024
"""Largest single object the server accepts.

The DSH sync engine stores files below 256 KiB whole and chunk everything
larger at no more than 256 KiB per chunk, so a real object is never bigger
than 256 KiB. The default leaves headroom; lower it to tighten memory use.
"""

DEFAULT_LEASE_SECONDS = 120
"""How long a push lease survives without a renewal.

A push renews every ~30 s. Two minutes tolerates a slow disk, a suspended
laptop and one lost renewal, while still letting a second machine take over
after a real crash quickly.
"""


@dataclass(frozen=True)
class Config:
    """One deployment's settings."""

    listen_host: str = "127.0.0.1"
    listen_port: int = 8787
    data_dir: Path = Path("data")
    public_url: str = ""
    tls_cert: Path | None = None
    tls_key: Path | None = None
    max_object_bytes: int = DEFAULT_MAX_OBJECT_BYTES
    lease_seconds: int = DEFAULT_LEASE_SECONDS
    default_quota_bytes: int = 0
    request_log: bool = True
    trust_proxy: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def repos_dir(self) -> Path:
        return self.data_dir / "repos"

    @property
    def token_file(self) -> Path:
        return self.data_dir / "tokens.json"

    @property
    def scheme(self) -> str:
        return "https" if self.tls_cert else "http"

    def advertised_url(self) -> str:
        if self.public_url:
            return self.public_url.rstrip("/")
        host = self.listen_host
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"{self.scheme}://{host}:{self.listen_port}"


def _as_path(value: Any, base: Path) -> Path | None:
    if value in (None, ""):
        return None
    path = Path(str(value)).expanduser()
    # Relative paths are resolved against the config file's directory, so a
    # deployment can keep everything under one directory and move it as a unit.
    return path if path.is_absolute() else (base / path).resolve()


def _as_int(section: dict[str, Any], key: str, default: int, *, minimum: int = 0) -> int:
    """Read an integer, accepting a quoted one.

    `port = "8787"` is a common slip and unambiguous; rejecting it would only
    make an operator's first run fail for no benefit. A value that is not a
    number at all is still an error.
    """
    raw = section.get(key, default)
    if raw is None:
        return default
    if isinstance(raw, bool):
        # TOML has a real boolean; `port = true` is certainly a mistake.
        raise ConfigError(f"{key} must be an integer, got {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{key} must be >= {minimum}, got {value}")
    return value


def _as_bool(section: dict[str, Any], key: str, default: bool) -> bool:
    raw = section.get(key, default)
    if isinstance(raw, bool):
        return raw
    raise ConfigError(f"{key} must be true or false, got {raw!r}")


def load_config(path: str | os.PathLike[str] | None, overrides: dict[str, Any] | None = None) -> Config:
    """Read a config file and apply command-line overrides.

    A missing path yields the defaults, which is enough for a local trial run.
    """
    base: dict[str, Any] = {}
    config_dir = Path.cwd()
    if path:
        config_path = Path(path).expanduser().resolve()
        if not config_path.is_file():
            raise ConfigError(f"config file not found: {config_path}")
        config_dir = config_path.parent
        try:
            raw = config_path.read_bytes()
        except OSError as exc:
            raise ConfigError(f"cannot read {config_path}: {exc}") from exc
        # A UTF-8 BOM is not valid TOML, and Windows editors (including
        # PowerShell's `Set-Content -Encoding UTF8`) add one silently. Strip it
        # rather than telling the operator their file is broken.
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        try:
            base = tomllib.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise ConfigError(f"{config_path} is not valid UTF-8: {exc}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc

    server = base.get("server", {})
    storage = base.get("storage", {})
    logging = base.get("logging", {})

    if not isinstance(server, dict) or not isinstance(storage, dict) or not isinstance(logging, dict):
        raise ConfigError("server, storage and logging must each be a TOML table")

    config = Config(
        listen_host=str(server.get("host", Config.listen_host)),
        listen_port=_as_int(server, "port", Config.listen_port, minimum=0),
        public_url=str(server.get("public_url", "") or ""),
        tls_cert=_as_path(server.get("tls_cert"), config_dir),
        tls_key=_as_path(server.get("tls_key"), config_dir),
        data_dir=_as_path(storage.get("data_dir"), config_dir) or Path("data"),
        max_object_bytes=_as_int(storage, "max_object_bytes", DEFAULT_MAX_OBJECT_BYTES, minimum=1024),
        default_quota_bytes=_as_int(storage, "default_quota_bytes", 0),
        lease_seconds=_as_int(server, "lease_seconds", DEFAULT_LEASE_SECONDS, minimum=10),
        request_log=_as_bool(logging, "request_log", True),
        trust_proxy=_as_bool(server, "trust_proxy", False),
        extra={k: v for k, v in base.items() if k not in ("server", "storage", "logging")},
    )

    if config.tls_cert and not config.tls_key:
        raise ConfigError("server.tls_cert is set but server.tls_key is missing")
    if config.tls_key and not config.tls_cert:
        raise ConfigError("server.tls_key is set but server.tls_cert is missing")
    for label, material in (("tls_cert", config.tls_cert), ("tls_key", config.tls_key)):
        if material is not None and not material.is_file():
            raise ConfigError(f"server.{label} does not exist: {material}")

    if overrides:
        applied = {k: v for k, v in overrides.items() if v is not None}
        if "data_dir" in applied:
            applied["data_dir"] = Path(applied["data_dir"]).expanduser().resolve()
        config = replace(config, **applied)

    return config
