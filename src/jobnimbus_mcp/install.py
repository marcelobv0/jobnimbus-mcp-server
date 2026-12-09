"""Register the server with Claude Desktop and Claude Code.

Both clients launch the same command. By default it is `uvx jobnimbus-mcp-server serve`, which fetches the
published package. For development, `--from-source DIR` registers `uv --directory DIR run --frozen
jobnimbus-mcp serve` instead, which runs the checkout. The command starts with an absolute path, because Claude
Desktop starts servers with a minimal PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import ConfigError

PACKAGE_NAME = "jobnimbus-mcp-server"

_UV_FALLBACKS = (
    Path.home() / ".local" / "bin" / "uv",
    Path.home() / ".cargo" / "bin" / "uv",
    Path("/opt/homebrew/bin/uv"),
    Path("/usr/local/bin/uv"),
)
_UVX_FALLBACKS = tuple(path.with_name("uvx") for path in _UV_FALLBACKS)


def _find_executable(name: str, fallbacks: tuple[Path, ...]) -> Path | None:
    found = shutil.which(name)
    if found:
        # Keep the symlink (such as /opt/homebrew/bin/uv). Resolving it would pin a versioned Cellar path
        # that `brew upgrade uv` deletes.
        return Path(found).absolute()
    return next((path for path in fallbacks if path.is_file() and os.access(path, os.X_OK)), None)


def find_uv() -> Path:
    """Locate the `uv` executable as an absolute path."""
    found = _find_executable("uv", _UV_FALLBACKS)
    if found is None:
        raise ConfigError("Couldn't find uv. Install it with `brew install uv`, then run this command again.")
    return found


def find_uvx() -> Path:
    """Locate the `uvx` executable (it ships with uv) as an absolute path."""
    found = _find_executable("uvx", _UVX_FALLBACKS)
    if found is None:
        raise ConfigError(
            "Couldn't find uvx, the command that runs jobnimbus-mcp-server. It comes with uv. Install uv "
            "(macOS: `brew install uv`; any system: https://docs.astral.sh/uv/getting-started/installation/), "
            "open a new terminal window, then run this command again."
        )
    return found


def uvx_command(uvx: Path) -> list[str]:
    """The default launch command: `uvx jobnimbus-mcp-server serve`."""
    return [str(uvx), PACKAGE_NAME, "serve"]


def server_command(project_dir: Path, uv: Path) -> list[str]:
    """The development launch command: run the checkout in `project_dir` with `uv run`."""
    return [str(uv), "--directory", str(project_dir), "run", "--frozen", "jobnimbus-mcp-server", "serve"]


def launch_command(from_source: Path | None, *, uv: Path | None = None, uvx: Path | None = None) -> list[str]:
    """The command a client runs to start the server: from the published package, or from a source checkout."""
    if from_source is None:
        return uvx_command(uvx or find_uvx())
    project_dir = from_source.expanduser().absolute()
    _check_project(project_dir)
    return server_command(project_dir, uv or find_uv())


def _check_project(project_dir: Path) -> None:
    if not (project_dir / "pyproject.toml").is_file():
        raise ConfigError(f"{project_dir} isn't the {PACKAGE_NAME} project folder (no pyproject.toml).")


def default_desktop_config() -> Path:
    # A plain `str` keeps mypy from marking the other platforms' branches unreachable on the host it runs on.
    platform: str = sys.platform
    if platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "Claude" / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def merge_desktop_config(existing: dict[str, Any], name: str, command: list[str]) -> dict[str, Any]:
    """Return a copy of the config with `mcpServers[name]` set. Other servers and keys stay as they are."""
    updated = dict(existing)
    current = updated.get("mcpServers") or {}
    if not isinstance(current, dict):
        raise ConfigError("The config's 'mcpServers' value isn't a JSON object. Fix it by hand, then run this again.")
    servers = dict(current)
    servers[name] = {"command": command[0], "args": command[1:]}
    updated["mcpServers"] = servers
    return updated


def install_claude_desktop(
    *,
    name: str,
    config_path: Path | None = None,
    dry_run: bool = False,
    from_source: Path | None = None,
    uv: Path | None = None,
    uvx: Path | None = None,
) -> int:
    """Add the server to Claude Desktop's config file, keeping every other entry and backing up the old file."""
    path = config_path or default_desktop_config()
    command = launch_command(from_source, uv=uv, uvx=uvx)

    existing: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path} isn't valid JSON ({exc}). Fix it by hand, then run this again.") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"{path} doesn't contain a JSON object.")
        existing = loaded
    updated = merge_desktop_config(existing, name, command)
    rendered = json.dumps(updated, indent=2) + "\n"

    if dry_run:
        # Show only this server's entry: other entries can hold other servers' secrets.
        entry = json.dumps({"mcpServers": {name: updated["mcpServers"][name]}}, indent=2)
        print(f"Would add this entry to {path}, keeping everything else:\n{entry}")
        return 0

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        backup = path.with_name(f"{path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(path, backup)
        print(f"Backed up the old config to {backup}")
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8", suffix=".tmp") as tmp:
        tmp.write(rendered)
        temp_name = tmp.name
    Path(temp_name).replace(path)
    print(f"Added '{name}' to {path}.")
    print("Quit Claude Desktop completely (Cmd+Q) and open it again to load the server.")
    return 0


def install_claude_code(
    *,
    name: str,
    dry_run: bool = False,
    from_source: Path | None = None,
    uv: Path | None = None,
    uvx: Path | None = None,
) -> int:
    """Register the server with Claude Code at user scope, or print the command when `claude` isn't installed."""
    command = ["claude", "mcp", "add", "--scope", "user", name, "--", *launch_command(from_source, uv=uv, uvx=uvx)]
    printable = " ".join(f'"{part}"' if " " in part else part for part in command)
    claude = shutil.which("claude")
    if dry_run or claude is None:
        if claude is None and not dry_run:
            print("Claude Code's `claude` command isn't on your PATH. Run this once it is:")
        print(printable)
        return 0
    completed = subprocess.run([claude, *command[1:]], check=False)
    if completed.returncode != 0:
        print(
            f"`claude mcp add` failed. If '{name}' already exists, run `claude mcp remove {name} --scope user` "
            "and try again."
        )
        return completed.returncode
    print(f"Registered '{name}' with Claude Code. Start a new session, then run /mcp to confirm it's connected.")
    return 0
