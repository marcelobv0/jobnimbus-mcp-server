"""Build the Claude Desktop extension (`dist-mcpb/jobnimbus-mcp-server-<version>.mcpb`).

The extension is the server's source plus a manifest. Claude Desktop installs its dependencies with `uv` the first
time it starts, so the bundle holds no packages and runs on macOS and Windows without Python.

    uv run python scripts/build_mcpb.py            # stage, validate, pack
    uv run python scripts/build_mcpb.py --stage    # stage only (no Node needed)

Packing uses Node's `npx` and the official `mcpb` tool, pinned below so a release builds the same way every time.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCPB_TOOL = "@anthropic-ai/mcpb@2.1.2"
PROJECT_FILES = ("pyproject.toml", "uv.lock", "README.md", "LICENSE")
"""Copied from the project root. `pyproject.toml` and `uv.lock` are what `uv` installs from."""
EXTENSION_FILES = ("manifest.json", "server.py", "icon.png")
"""Copied from `mcpb/`, and placed at the top of the bundle."""


def project_version(root: Path = ROOT) -> str:
    with (root / "pyproject.toml").open("rb") as handle:
        return str(tomllib.load(handle)["project"]["version"])


def stage(root: Path, destination: Path) -> Path:
    """Copy exactly the files the extension needs into `destination`, and return it.

    The list is explicit, so nothing else in the project (`.env`, `private/`, notes) can end up in the bundle.

    Raises:
        SystemExit: The manifest version differs from the project version.
    """
    manifest = json.loads((root / "mcpb" / "manifest.json").read_text(encoding="utf-8"))
    version = project_version(root)
    if manifest["version"] != version:
        raise SystemExit(f"mcpb/manifest.json says version {manifest['version']}, but pyproject.toml says {version}.")

    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    shutil.copytree(
        root / "src" / "jobnimbus_mcp",
        destination / "src" / "jobnimbus_mcp",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    for name in PROJECT_FILES:
        shutil.copy2(root / name, destination / name)
    for name in EXTENSION_FILES:
        shutil.copy2(root / "mcpb" / name, destination / name)
    return destination


def _mcpb(*args: str | Path) -> None:
    subprocess.run(["npx", "--yes", MCPB_TOOL, *map(str, args)], check=True)


def build(root: Path = ROOT) -> Path:
    """Stage, validate and pack. Returns the `.mcpb` file."""
    staged = stage(root, root / "build" / "mcpb")
    output = root / "dist-mcpb" / f"jobnimbus-mcp-server-{project_version(root)}.mcpb"
    output.parent.mkdir(exist_ok=True)
    _mcpb("validate", staged / "manifest.json")
    _mcpb("pack", staged, output)
    return output


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Claude Desktop extension.")
    parser.add_argument("--stage", action="store_true", help="Only copy the files to build/mcpb; don't pack.")
    args = parser.parse_args(argv)
    if args.stage:
        print(stage(ROOT, ROOT / "build" / "mcpb"))
    else:
        print(build())
    return 0


if __name__ == "__main__":
    sys.exit(main())
