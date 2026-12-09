"""Read and edit the settings file the server uses, without losing what is in it.

`configure` and `set-key` change a few `KEY=value` lines and leave everything else alone: comments, blank
lines, and settings this version doesn't know. The file holds the API key on Windows and Linux, so it is
always written atomically and readable by its owner only.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from io import StringIO
from pathlib import Path

from dotenv import dotenv_values

from .config import find_env_file, user_env_file
from .errors import ConfigError

FILE_HEADER = (
    "# Settings for jobnimbus-mcp-server. `uvx jobnimbus-mcp-server configure` edits this file; so can you.\n"
    "# Real environment variables override these values. Restart Claude Desktop, or reconnect the server\n"
    "# in Claude Code (/mcp), after a change.\n"
)

_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_@%+=:,./~-]+")


def writable_env_file(environ: Mapping[str, str] | None = None) -> Path:
    """The file `configure` and `set-key` write: the one the server reads, or the user config file if there is none.

    Writing any other file would lose settings. A new user config file wins over a source checkout's `.env`, so
    creating one would hide everything already set there, including the API key.
    """
    env = os.environ if environ is None else environ
    return find_env_file(env) or user_env_file(env)


def read_env_text(path: Path) -> str:
    """The file's text, or an empty string when it doesn't exist."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Couldn't read {path}: {exc}") from exc


def env_values(text: str) -> dict[str, str]:
    """Parse env file text exactly as the server does (quotes, escapes, `${VAR}` expansion)."""
    return {k: v for k, v in dotenv_values(stream=StringIO(text)).items() if v is not None}


def effective_env(environ: Mapping[str, str] | None = None) -> tuple[dict[str, str], Path | None]:
    """The settings the server would see: the env file's values, overridden by real environment variables.

    Returns the merged values and the file they came from (None when there is no file). Unlike
    `load_settings`, a missing `JOBNIMBUS_ENV_FILE` is not an error here: `configure` is how you create it.
    """
    process_env = dict(os.environ if environ is None else environ)
    path = find_env_file(process_env)
    file_values = env_values(read_env_text(path)) if path is not None and path.is_file() else {}
    return {**file_values, **process_env}, path


def render_value(name: str, value: str) -> str:
    """Write `value` so that `dotenv` reads back exactly the same text.

    Plain words and paths stay bare. Anything else is double-quoted, with backslashes and quotes escaped (a
    Windows path such as `C:\\new` would otherwise lose its `\\n`).

    Raises:
        ConfigError: The value has a line break, or `${`, which `dotenv` would expand as a variable.
    """
    if "\n" in value or "\r" in value:
        raise ConfigError(f"{name} can't contain a line break.")
    if "${" in value:
        raise ConfigError(f"{name} can't contain '${{', because the settings file expands it as a variable.")
    if _PLAIN_VALUE.fullmatch(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _closes(text: str, quote: str) -> bool:
    """Whether `text` contains the closing `quote`, skipping backslash-escaped characters."""
    escaped = False
    for char in text:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == quote:
            return True
    return False


def _assignment_lines(lines: list[str], start: int) -> int:
    """How many lines the assignment at `start` occupies. A quoted value can continue on later lines."""
    match = _ASSIGNMENT.match(lines[start].rstrip("\r\n"))
    value = match.group(2).lstrip() if match else ""
    quote = value[:1]
    if quote not in {'"', "'"} or _closes(value[1:], quote):
        return 1
    for count, later in enumerate(lines[start + 1 :], start=2):
        if _closes(later, quote):
            return count
    return 1


def update_env_text(text: str, updates: Mapping[str, str]) -> str:
    """Return `text` with each `KEY=value` in `updates` set.

    An existing assignment is replaced where it stands. A repeated assignment of the same key is dropped, because
    the last one would win when the server reads the file. New keys go at the end. Comments, blank lines, and
    every other setting stay exactly as they were.
    """
    rendered = {name: render_value(name, value) for name, value in updates.items()}
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    written: set[str] = set()
    index = 0
    while index < len(lines):
        match = _ASSIGNMENT.match(lines[index].rstrip("\r\n"))
        if match is None or match.group(1) not in rendered:
            kept.append(lines[index])
            index += 1
            continue
        name = match.group(1)
        if name not in written:
            kept.append(f"{name}={rendered[name]}\n")
            written.add(name)
        index += _assignment_lines(lines, index)
    new = [name for name in rendered if name not in written]
    if new:
        if kept and not kept[-1].endswith("\n"):
            kept[-1] += "\n"
        if kept and kept[-1].strip():
            kept.append("\n")
        kept.extend(f"{name}={rendered[name]}\n" for name in new)
    return "".join(kept)


def write_private_file(path: Path, text: str) -> None:
    """Write `path` atomically, readable by its owner only (mode 0600), through a temporary file.

    A reader never sees a half-written file, and the file is never more open than 0600, not even for a moment.
    A symlinked file (some dotfile managers use them) is updated in place instead of being replaced by a copy.
    """
    if path.is_symlink():
        path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
        Path(temp_name).replace(path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise
