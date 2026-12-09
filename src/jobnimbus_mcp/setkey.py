"""`jobnimbus-mcp-server set-key`: store the API key without it ever appearing in a command or a chat.

On macOS the key goes into the login Keychain through `security`, which asks for it itself, attached to your
terminal. This program never sees the key and never puts it on a command line, where `ps` and shell history
could read it. On Windows and Linux the key is typed at a hidden prompt and written to the settings file the
server reads (the user config file if there is none yet), readable by you only. Either way the key is then
checked with one request to JobNimbus.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

from .client import JobNimbusClient
from .config import DEFAULT_KEYCHAIN_SERVICE, Settings, load_settings, read_keychain_api_key
from .configure import RESTART_HINT
from .errors import ConfigError, JobNimbusMcpError
from .userconfig import (
    FILE_HEADER,
    effective_env,
    env_values,
    read_env_text,
    update_env_text,
    writable_env_file,
    write_private_file,
)

SECURITY_TOOL = "/usr/bin/security"
"""macOS's own Keychain command. Its absolute path keeps a look-alike earlier on PATH from receiving the prompt."""


def keychain_add_command(service: str, account: str) -> list[str]:
    """The `security` command that stores a key. `-w` last, with no value, makes `security` prompt for it."""
    return [SECURITY_TOOL, "add-generic-password", "-U", "-s", service, "-a", account, "-w"]


def _store_in_keychain(service: str, emit: Callable[[str], None]) -> None:
    command = keychain_add_command(service, getpass.getuser())
    emit("macOS will now ask for your JobNimbus API key (nothing shows as you type) and store it in the Keychain.")
    try:
        # No capture and no input: `security` inherits this terminal, so it can prompt and the key stays in it.
        completed = subprocess.run(command, check=False)
    except OSError as exc:
        raise ConfigError(f"Couldn't run {SECURITY_TOOL}: {exc.strerror or exc}") from exc
    if completed.returncode != 0:
        raise ConfigError(
            f"The Keychain didn't store the key (security exited with status {completed.returncode}). "
            "Run `uvx jobnimbus-mcp-server set-key` again."
        )


def _store_in_config_file(path: Path) -> None:
    key = getpass.getpass("JobNimbus API key (nothing shows as you type): ").strip()
    if not key:
        raise ConfigError("No key was entered, so nothing was changed.")
    text = update_env_text(read_env_text(path) or FILE_HEADER, {"JOBNIMBUS_API_KEY": key})
    write_private_file(path, text)


async def verify_key(settings: Settings) -> int:
    """Ask JobNimbus for the account settings with this key, and return how many workflows it has.

    Raises:
        JobNimbusMcpError: JobNimbus refused the key, or couldn't be reached.
    """
    async with JobNimbusClient(settings) as client:
        data = await client.get("account/settings")
    workflows = data.get("workflows") if isinstance(data, dict) else None
    return len(workflows) if isinstance(workflows, list) else 0


def _override_note(values: Mapping[str, str], environ: Mapping[str, str], path: Path, *, keychain: bool) -> str | None:
    """Say when another copy of the key wins over the one just stored."""
    if (environ.get("JOBNIMBUS_API_KEY") or "").strip():
        return "Note: the JOBNIMBUS_API_KEY environment variable is set, and it takes precedence over the stored key."
    if keychain and (values.get("JOBNIMBUS_API_KEY") or "").strip():
        return f"Note: {path} also holds a JOBNIMBUS_API_KEY, and it takes precedence over the Keychain key. Remove it."
    return None


def run_set_key(
    *,
    environ: Mapping[str, str] | None = None,
    keychain_reader: Callable[[str], str | None] = read_keychain_api_key,
    emit: Callable[[str], None] = print,
) -> int:
    """Store the API key, then verify it. Returns 0 when JobNimbus accepted the key.

    Raises:
        ConfigError: The key couldn't be stored, or the settings are invalid.
    """
    env = dict(os.environ if environ is None else environ)
    values, _source = effective_env(env)
    path = writable_env_file(env)
    platform: str = sys.platform  # A plain `str` keeps mypy from treating the other platform's branch as dead code.
    on_macos = platform == "darwin"

    if on_macos:
        service = (values.get("JOBNIMBUS_KEYCHAIN_SERVICE") or "").strip() or DEFAULT_KEYCHAIN_SERVICE
        _store_in_keychain(service, emit)
        emit(f"Stored the key in the macOS Keychain (service '{service}').")
    else:
        _store_in_config_file(path)
        emit(f"Stored the key in {path}, readable by you only.")

    note = _override_note(env_values(read_env_text(path)), env, path, keychain=on_macos)
    if note:
        emit(note)

    settings = load_settings(env, keychain_reader=keychain_reader)
    try:
        workflows = asyncio.run(verify_key(settings))
    except JobNimbusMcpError as exc:
        emit(f"The key is stored, but JobNimbus didn't accept it: {exc.message}")
        emit("Create a new key in JobNimbus (Settings > API) and run `uvx jobnimbus-mcp-server set-key` again.")
        return 1
    emit(f"OK: JobNimbus accepted the key ({workflows} workflows).")
    emit(RESTART_HINT)
    return 0
