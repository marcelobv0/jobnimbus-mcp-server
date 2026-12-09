"""`jobnimbus-mcp-server configure`: change settings without editing a file by hand.

Each flag sets one setting in the settings file the server reads and leaves the rest alone. Before anything is
written, the whole file is checked with the rules the server applies at start-up (`validate_values`), so a typo is
refused here, with a message that names the setting, instead of when Claude starts the server.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .config import (
    DEFAULT_KEYCHAIN_SERVICE,
    WRITE_KINDS,
    Settings,
    parse_write_kinds,
    read_keychain_api_key,
    validate_values,
)
from .errors import ConfigError
from .userconfig import (
    FILE_HEADER,
    effective_env,
    env_values,
    read_env_text,
    update_env_text,
    writable_env_file,
    write_private_file,
)

RESTART_HINT = "Restart Claude Desktop or reconnect the server (/mcp in Claude Code) to apply."


@dataclass(frozen=True, slots=True)
class ConfigureRequest:
    """What the user asked for. A field left as None means "don't touch this setting"."""

    actor_email: str | None = None
    writes: str | None = None
    run_automations: bool | None = None
    timezone: str | None = None
    note_suffix: str | None = None
    note_type: str | None = None
    task_type: str | None = None
    default_workflow: str | None = None
    upload_dirs: tuple[str, ...] | None = None
    download_dir: str | None = None
    show: bool = False

    def updates(self) -> dict[str, str]:
        """The `JOBNIMBUS_*` values to write, as text. An empty text clears a setting.

        Raises:
            ConfigError: A value can't be stored, for example a folder name that contains the path separator.
        """
        found: dict[str, str] = {}
        if self.actor_email is not None:
            found["JOBNIMBUS_ACTOR_EMAIL"] = self.actor_email.strip()
        if self.writes is not None:
            found["JOBNIMBUS_ALLOW_WRITES"] = _writes_text(self.writes)
        if self.run_automations is not None:
            found["JOBNIMBUS_RUN_AUTOMATIONS"] = "true" if self.run_automations else "false"
        if self.timezone is not None:
            found["JOBNIMBUS_TIMEZONE"] = self.timezone.strip()
        if self.note_suffix is not None:
            found["JOBNIMBUS_NOTE_SUFFIX"] = self.note_suffix.strip()
        if self.note_type is not None:
            found["JOBNIMBUS_NOTE_TYPE"] = self.note_type.strip()
        if self.task_type is not None:
            found["JOBNIMBUS_TASK_TYPE"] = self.task_type.strip()
        if self.default_workflow is not None:
            found["JOBNIMBUS_DEFAULT_WORKFLOW"] = self.default_workflow.strip()
        if self.upload_dirs is not None:
            found["JOBNIMBUS_UPLOAD_DIRS"] = _dirs_text("--upload-dir", self.upload_dirs)
        if self.download_dir is not None:
            found["JOBNIMBUS_DOWNLOAD_DIR"] = _dirs_text("--download-dir", (self.download_dir,))
        return found


def _writes_text(raw: str) -> str:
    """The `JOBNIMBUS_ALLOW_WRITES` text for a `--writes` value: `none`, `all`, or the kinds in the docs' order."""
    kinds = parse_write_kinds(raw)
    if not kinds:
        return "none"
    if kinds == frozenset(WRITE_KINDS):
        return "all"
    return ",".join(kind for kind in WRITE_KINDS if kind in kinds)


def _dirs_text(flag: str, values: tuple[str, ...]) -> str:
    """Folders as absolute paths (`~` expanded), joined with the platform's path separator. Blank means none."""
    paths = [Path(value.strip()).expanduser().resolve() for value in values if value.strip()]
    for path in paths:
        if os.pathsep in str(path):
            raise ConfigError(f"{flag} can't hold a folder whose path contains {os.pathsep!r}: {path}")
    return os.pathsep.join(str(path) for path in paths)


def _describe_change(name: str, value: str) -> str:
    if name == "JOBNIMBUS_NOTE_SUFFIX":
        return f"{name} = {value!r}" if value else f"{name} = (off)"
    return f"{name} = {value}" if value else f"{name} = (not set)"


def _folder_notes(updates: Mapping[str, str]) -> list[str]:
    """A note for each folder that doesn't exist yet. Not an error: the folder may be created later."""
    notes: list[str] = []
    for name, advice in (
        ("JOBNIMBUS_UPLOAD_DIRS", "Create it before uploading."),
        ("JOBNIMBUS_DOWNLOAD_DIR", "It is created when the first file is saved."),
    ):
        label = "upload" if name == "JOBNIMBUS_UPLOAD_DIRS" else "download"
        notes.extend(
            f"Note: the {label} folder {folder} doesn't exist yet. {advice}"
            for folder in filter(None, updates.get(name, "").split(os.pathsep))
            if not Path(folder).is_dir()
        )
    return notes


def _override_notes(updates: Mapping[str, str], environ: Mapping[str, str]) -> list[str]:
    """A note for each setting that a real environment variable overrides, so the change would seem to do nothing."""
    return [
        f"Note: the environment variable {name} is set, and it overrides this file."
        for name in updates
        if name in environ
    ]


def api_key_source(
    values: Mapping[str, str],
    *,
    environ: Mapping[str, str],
    keychain_reader: Callable[[str], str | None] = read_keychain_api_key,
) -> str | None:
    """Where the API key comes from, or None when there is none. Never returns the key itself."""
    if (environ.get("JOBNIMBUS_API_KEY") or "").strip():
        return "environment variable"
    if (values.get("JOBNIMBUS_API_KEY") or "").strip():
        return "config file"
    service = (values.get("JOBNIMBUS_KEYCHAIN_SERVICE") or "").strip() or DEFAULT_KEYCHAIN_SERVICE
    return "Keychain" if (keychain_reader(service) or "").strip() else None


def _on_off(value: bool) -> str:
    return "yes" if value else "no"


def settings_lines(settings: Settings, *, key_source: str | None, target: Path) -> list[str]:
    """The `--show` output. It describes the key by where it lives and never prints it."""
    where = f"{target} (not created yet)" if not target.is_file() else str(target)
    lines = [f"Config file: {where}"]
    kinds = ", ".join(kind for kind in WRITE_KINDS if kind in settings.write_kinds)
    uploads = ", ".join(str(path) for path in settings.upload_dirs)
    rows = [
        ("API key", f"set ({key_source})" if key_source else "not set (run: uvx jobnimbus-mcp-server set-key)"),
        ("Actor email", settings.actor_email or "(not set)"),
        ("Writes allowed", kinds or "none (read-only)"),
        ("Run automations", _on_off(settings.run_automations)),
        ("Time zone", settings.timezone.key),
        ("Note suffix", settings.note_suffix or "(off)"),
        ("Note type", settings.note_type or "(not set)"),
        ("Task type", settings.task_type or "(not set)"),
        ("Default workflow", settings.default_workflow or "(not set)"),
        ("Upload folders", uploads or "(none: file uploads are refused)"),
        ("Download folder", str(settings.download_dir) if settings.download_dir else "(not set: files can't be saved)"),
        ("Max file size", f"{settings.max_file_mb} MB"),
        ("API address", settings.base_url),
    ]
    width = max(len(label) for label, _ in rows)
    return [*lines, *(f"  {label + ':':<{width + 1}} {value}" for label, value in rows)]


def run_configure(
    request: ConfigureRequest,
    *,
    environ: Mapping[str, str] | None = None,
    emit: Callable[[str], None] = print,
    keychain_reader: Callable[[str], str | None] = read_keychain_api_key,
) -> int:
    """Apply `request` to the settings file the server reads, then print the settings when `--show` was given.

    Raises:
        ConfigError: Nothing was asked for, or a value is invalid. The file is left untouched.
    """
    env = dict(os.environ if environ is None else environ)
    updates = request.updates()
    if not updates and not request.show:
        raise ConfigError(
            "Nothing to change. Pass at least one setting, for example --writes notes,tasks, or --show to see "
            "the current settings. Run with --help for the full list."
        )

    target = writable_env_file(env)
    if updates:
        current = read_env_text(target)
        new_text = update_env_text(current if current else FILE_HEADER, updates)
        validate_values(env_values(new_text))  # Refuses a bad value before the file is touched.
        write_private_file(target, new_text)
        emit(f"Updated {target}:")
        emit("\n".join(f"  {_describe_change(name, value)}" for name, value in updates.items()))
        for note in [*_folder_notes(updates), *_override_notes(updates, env)]:
            emit(note)
        emit(RESTART_HINT)

    if request.show:
        values, _ = effective_env(env)
        settings = validate_values(values)
        key_source = api_key_source(values, environ=env, keychain_reader=keychain_reader)
        emit("\n".join(settings_lines(settings, key_source=key_source, target=target)))
    return 0
