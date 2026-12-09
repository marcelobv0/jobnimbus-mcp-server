"""Settings loaded from environment variables and an optional `.env` file.

Precedence, highest first: real environment variables, the `.env` file, then defaults. The file is, in order:
`JOBNIMBUS_ENV_FILE`, the per-user config file (`~/.config/jobnimbus-mcp/.env`, or `%APPDATA%\\jobnimbus-mcp\\.env`
on Windows), and, only when the package runs from a source checkout, `<checkout>/.env`. On macOS the API key can
also come from the login Keychain, so it never has to sit in a plain-text file.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

from .errors import ConfigError

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://app.jobnimbus.com/api1"
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_NOTE_SUFFIX = "(logged via Claude)"
DEFAULT_KEYCHAIN_SERVICE = "jobnimbus-mcp"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_SCHEMA_TTL_SECONDS = 900.0
DEFAULT_MAX_FILE_MB = 25
CONFIG_DIR_NAME = "jobnimbus-mcp"

WRITE_KINDS: tuple[str, ...] = ("notes", "tasks", "fields", "status", "files")
"""Kinds of write `JOBNIMBUS_ALLOW_WRITES` can switch on, in the order the docs list them."""
LEGACY_WRITE_KINDS: frozenset[str] = frozenset({"notes", "tasks"})
"""What `JOBNIMBUS_ALLOW_WRITES=true` meant before write kinds existed."""

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_NO_WRITES = _FALSE | {"none"}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_IS_POSIX = os.name == "posix"
_IS_MACOS = sys.platform == "darwin"


def _source_checkout_root() -> Path | None:
    """Return the repository root when the package runs from a source checkout (the uv default)."""
    candidate = Path(__file__).resolve().parents[2]
    return candidate if (candidate / "pyproject.toml").is_file() else None


def default_project_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Directory of the source checkout (or `JOBNIMBUS_PROJECT_DIR`), where a development `.env` may live.

    `JOBNIMBUS_PROJECT_DIR` wins. Otherwise the source checkout root, so the server finds its files no
    matter which working directory Claude Desktop or Claude Code launches it from.
    """
    env = os.environ if environ is None else environ
    explicit = env.get("JOBNIMBUS_PROJECT_DIR")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return _source_checkout_root() or Path.cwd()


def user_env_file(environ: Mapping[str, str] | None = None) -> Path:
    """The per-user config file: `$XDG_CONFIG_HOME/jobnimbus-mcp/.env`, or `%APPDATA%\\jobnimbus-mcp\\.env`.

    Without `XDG_CONFIG_HOME` the folder is `~/.config`. The file may not exist.
    """
    env = os.environ if environ is None else environ
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    # A plain `str` keeps mypy from marking the other platform's branch unreachable on the host it runs on.
    platform: str = sys.platform
    if platform == "win32":
        base = Path(env["APPDATA"]) if env.get("APPDATA") else home / "AppData" / "Roaming"
    else:
        xdg = env.get("XDG_CONFIG_HOME")
        base = Path(xdg).expanduser() if xdg else home / ".config"
    return base / CONFIG_DIR_NAME / ".env"


def _checkout_env_file(environ: Mapping[str, str]) -> Path | None:
    """`<project dir>/.env`, but only for an explicit `JOBNIMBUS_PROJECT_DIR` or a source checkout."""
    explicit = environ.get("JOBNIMBUS_PROJECT_DIR")
    root = Path(explicit).expanduser().resolve() if explicit else _source_checkout_root()
    return root / ".env" if root is not None else None


def find_env_file(environ: Mapping[str, str] | None = None) -> Path | None:
    """Pick the env file to read, or None when there is none.

    Order: `JOBNIMBUS_ENV_FILE`, the user config file, then `<checkout>/.env` for a source checkout. An explicit
    `JOBNIMBUS_ENV_FILE` is returned as given, even if it doesn't exist, so the caller can say so.
    """
    env = os.environ if environ is None else environ
    explicit = env.get("JOBNIMBUS_ENV_FILE")
    if explicit and explicit.strip():
        return Path(explicit.strip()).expanduser()
    user_file = user_env_file(env)
    if user_file.is_file():
        return user_file
    checkout_file = _checkout_env_file(env)
    if checkout_file is not None and checkout_file.is_file():
        return checkout_file
    return None


@dataclass(frozen=True, slots=True)
class Settings:
    """Validated runtime settings. Build them with `load_settings`."""

    api_key: str = field(repr=False)
    base_url: str
    actor_email: str | None
    write_kinds: frozenset[str]
    timezone: ZoneInfo
    note_type: str | None
    task_type: str | None
    note_suffix: str
    project_dir: Path
    default_workflow: str | None = None
    run_automations: bool = False
    upload_dirs: tuple[Path, ...] = ()
    download_dir: Path | None = None
    max_file_mb: int = DEFAULT_MAX_FILE_MB
    request_timeout: float = DEFAULT_TIMEOUT_SECONDS
    schema_cache_ttl: float = DEFAULT_SCHEMA_TTL_SECONDS
    log_level: str = "INFO"
    extension: bool = False
    """Running as a Claude Desktop extension, which has no command line to point people to."""

    def allows(self, kind: str) -> bool:
        """Whether the user switched on this kind of write (`notes`, `tasks`, `fields`, `status`, `files`)."""
        return kind in self.write_kinds

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_mb * 1024 * 1024


def _parse_bool(name: str, raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} must be true or false, not {raw!r}.")


def _parse_positive_float(name: str, raw: str | None, default: float) -> float:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number of seconds, not {raw!r}.") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be greater than 0.")
    return value


def _parse_positive_int(name: str, raw: str | None, default: int) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, not {raw!r}.") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be greater than 0.")
    return value


def parse_write_kinds(raw: str | None) -> frozenset[str]:
    """Read `JOBNIMBUS_ALLOW_WRITES`: a comma list of write kinds, `all`, or nothing.

    Unset, empty, `none`, and `false` all mean no writes. `true` keeps its v1 meaning (`notes,tasks`) and logs a
    hint to name the kinds.

    Raises:
        ConfigError: A name isn't a write kind. The message lists the valid ones.
    """
    if raw is None or raw.strip() == "":
        return frozenset()
    value = raw.strip().lower()
    if value in _NO_WRITES:
        return frozenset()
    if value in _TRUE:
        logger.warning(
            "JOBNIMBUS_ALLOW_WRITES=%s is deprecated and means notes,tasks. Name the kinds you want instead, "
            "for example JOBNIMBUS_ALLOW_WRITES=notes,tasks. All kinds: %s, or all.",
            value,
            ", ".join(WRITE_KINDS),
        )
        return LEGACY_WRITE_KINDS
    names = [part.strip() for part in value.split(",") if part.strip()]
    if "all" in names:
        return frozenset(WRITE_KINDS)
    unknown = [name for name in names if name not in WRITE_KINDS]
    if unknown or not names:
        shown = ", ".join(repr(name) for name in unknown) or repr(raw)
        raise ConfigError(
            f"JOBNIMBUS_ALLOW_WRITES doesn't know {shown}. Use a comma-separated list of "
            f"{', '.join(WRITE_KINDS)}, or 'all', or leave it empty for read-only."
        )
    return frozenset(names)


def _parse_dirs(raw: str | None) -> tuple[Path, ...]:
    """Folders separated by the platform's path separator (`:` or `;`). Empty entries are skipped."""
    if raw is None:
        return ()
    return tuple(Path(part.strip()).expanduser().resolve() for part in raw.split(os.pathsep) if part.strip())


def _is_allowed_base_url(url: str) -> bool:
    """Allow HTTPS anywhere, and plain HTTP only to this machine, so the API key never travels in cleartext."""
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.hostname:
        return True
    return parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}


def _optional(raw: str | None) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def read_keychain_api_key(service: str) -> str | None:
    """Read the API key from the macOS login Keychain. Returns None anywhere else or on any failure."""
    if not _IS_MACOS:
        return None
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _warn_if_env_file_is_shared(path: Path) -> None:
    if not _IS_POSIX:
        return
    try:
        mode = path.stat().st_mode
    except OSError:
        return
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        logger.warning("%s is readable by other users. It holds your JobNimbus API key; run: chmod 600 %s", path, path)


def _missing_key_message(env_file: Path, keychain_service: str) -> str:
    return (
        "JOBNIMBUS_API_KEY is not set. Store your key with `uvx jobnimbus-mcp-server set-key`: it asks for the key "
        f"privately and keeps it in the macOS Keychain, or in {env_file} on Windows and Linux. "
        "You can also set the JOBNIMBUS_API_KEY environment variable. By hand on macOS, run "
        f'`security add-generic-password -s {keychain_service} -a "$USER" -w` '
        "(it prompts for the key, so it never lands in your shell history)."
    )


_NO_ENV_FILE = Path(os.devnull)
"""Passed as `env_file` to read no file at all."""


def validate_values(values: Mapping[str, str]) -> Settings:
    """Check settings with the same rules the server applies at start-up, reading nothing else.

    `values` are `JOBNIMBUS_*` names mapped to text, such as the contents of the user config file. No real
    environment variable, file, or Keychain entry is consulted, and a stand-in key is used when `values` has none,
    so `configure` can check what it is about to write before a key exists.

    Raises:
        ConfigError: A value is invalid. The message names the variable to fix.
    """
    env = dict(values)
    if not (env.get("JOBNIMBUS_API_KEY") or "").strip():
        env["JOBNIMBUS_API_KEY"] = "placeholder"
    return load_settings(env, env_file=_NO_ENV_FILE, keychain_reader=None)


def load_settings(
    environ: Mapping[str, str] | None = None,
    *,
    env_file: Path | None = None,
    keychain_reader: Callable[[str], str | None] | None = read_keychain_api_key,
) -> Settings:
    """Load and validate settings.

    Args:
        environ: Variables to read instead of `os.environ`. Tests pass a dict.
        env_file: `.env` path. Defaults to `find_env_file`: `JOBNIMBUS_ENV_FILE`, the user config file, then
            `<checkout>/.env` for a source checkout.
        keychain_reader: Callable that takes a Keychain service name and returns a key or None.

    Raises:
        ConfigError: A value is missing or invalid. The message names the variable to fix.
    """
    process_env = dict(os.environ if environ is None else environ)
    project_dir = default_project_dir(process_env)

    if env_file is None:
        env_file = find_env_file(process_env)
        explicit = _optional(process_env.get("JOBNIMBUS_ENV_FILE"))
        if explicit is not None and env_file is not None and not env_file.is_file():
            raise ConfigError(f"JOBNIMBUS_ENV_FILE points to {env_file}, but there is no file there.")

    file_values: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        _warn_if_env_file_is_shared(env_file)
        file_values = {k: v for k, v in dotenv_values(env_file).items() if v is not None}

    env: dict[str, str] = {**file_values, **process_env}

    api_key = _optional(env.get("JOBNIMBUS_API_KEY"))
    keychain_service = _optional(env.get("JOBNIMBUS_KEYCHAIN_SERVICE")) or DEFAULT_KEYCHAIN_SERVICE
    if api_key is None and keychain_reader is not None:
        api_key = _optional(keychain_reader(keychain_service))
    if api_key is None:
        raise ConfigError(_missing_key_message(env_file or user_env_file(process_env), keychain_service))

    base_url = (_optional(env.get("JOBNIMBUS_BASE_URL")) or DEFAULT_BASE_URL).rstrip("/")
    if not _is_allowed_base_url(base_url):
        raise ConfigError(
            f"JOBNIMBUS_BASE_URL must start with https:// (http:// is allowed only for localhost), not {base_url!r}."
        )

    actor_email = _optional(env.get("JOBNIMBUS_ACTOR_EMAIL"))
    if actor_email is not None and not _EMAIL.match(actor_email):
        raise ConfigError(f"JOBNIMBUS_ACTOR_EMAIL must be an email address, not {actor_email!r}.")

    tz_name = _optional(env.get("JOBNIMBUS_TIMEZONE")) or DEFAULT_TIMEZONE
    try:
        timezone = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"JOBNIMBUS_TIMEZONE {tz_name!r} is not an IANA time zone name.") from exc

    # An explicitly empty JOBNIMBUS_NOTE_SUFFIX turns the suffix off; an unset one keeps the default.
    raw_suffix = env.get("JOBNIMBUS_NOTE_SUFFIX")
    note_suffix = DEFAULT_NOTE_SUFFIX if raw_suffix is None else raw_suffix.strip()

    log_level = (_optional(env.get("JOBNIMBUS_LOG_LEVEL")) or "INFO").upper()
    if log_level not in _LOG_LEVELS:
        raise ConfigError(f"JOBNIMBUS_LOG_LEVEL must be one of {', '.join(sorted(_LOG_LEVELS))}.")

    download_dir = _optional(env.get("JOBNIMBUS_DOWNLOAD_DIR"))

    return Settings(
        api_key=api_key,
        base_url=base_url,
        actor_email=actor_email.lower() if actor_email else None,
        write_kinds=parse_write_kinds(env.get("JOBNIMBUS_ALLOW_WRITES")),
        timezone=timezone,
        note_type=_optional(env.get("JOBNIMBUS_NOTE_TYPE")),
        task_type=_optional(env.get("JOBNIMBUS_TASK_TYPE")),
        note_suffix=note_suffix,
        project_dir=project_dir,
        default_workflow=_optional(env.get("JOBNIMBUS_DEFAULT_WORKFLOW")),
        run_automations=_parse_bool("JOBNIMBUS_RUN_AUTOMATIONS", env.get("JOBNIMBUS_RUN_AUTOMATIONS"), False),
        extension=_parse_bool("JOBNIMBUS_EXTENSION", env.get("JOBNIMBUS_EXTENSION"), False),
        upload_dirs=_parse_dirs(env.get("JOBNIMBUS_UPLOAD_DIRS")),
        download_dir=Path(download_dir).expanduser().resolve() if download_dir else None,
        max_file_mb=_parse_positive_int("JOBNIMBUS_MAX_FILE_MB", env.get("JOBNIMBUS_MAX_FILE_MB"), DEFAULT_MAX_FILE_MB),
        request_timeout=_parse_positive_float(
            "JOBNIMBUS_TIMEOUT_SECONDS", env.get("JOBNIMBUS_TIMEOUT_SECONDS"), DEFAULT_TIMEOUT_SECONDS
        ),
        schema_cache_ttl=_parse_positive_float(
            "JOBNIMBUS_SCHEMA_TTL_SECONDS",
            env.get("JOBNIMBUS_SCHEMA_TTL_SECONDS"),
            DEFAULT_SCHEMA_TTL_SECONDS,
        ),
        log_level=log_level,
    )
