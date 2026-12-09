"""Command line entry point: `jobnimbus-mcp-server <command>` (the v1 name `jobnimbus-mcp` still works).

Commands:
    serve                   Run the MCP server over stdio. Claude Desktop and Claude Code call this (default).
    check                   Smoke-test the API key, the settings, and the tools.
    describe-account        Write a Markdown catalog of your workflows, custom fields, types and users.
    set-key                 Store your JobNimbus API key (macOS Keychain, or the config file elsewhere).
    configure               Change settings such as which writes are allowed. No file editing needed.
    install-claude-desktop  Add the server to Claude Desktop's config file.
    install-claude-code     Register the server with Claude Code at user scope.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .config import Settings, load_settings
from .errors import ConfigError, JobNimbusMcpError

PROG = "jobnimbus-mcp-server"

_EPILOG = """\
Quick start:
  uvx jobnimbus-mcp-server set-key
  uvx jobnimbus-mcp-server configure --actor-email you@example.com --writes notes,tasks
  uvx jobnimbus-mcp-server install-claude-desktop
  uvx jobnimbus-mcp-server check
"""

_WRITES_HELP = (
    "Kinds of change Claude may make: a comma-separated list of notes, tasks, fields, status, files, or "
    "'all', or 'none' for read-only. Replaces the previous list."
)


def configure_logging(level: str) -> None:
    """Send every log line to stderr. In stdio mode, stdout carries the MCP protocol."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # httpx logs every request URL at INFO, including query strings with customer search terms.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _add_configure_arguments(configure: argparse.ArgumentParser) -> None:
    configure.add_argument(
        "--actor-email", metavar="EMAIL", help="Your JobNimbus login email. Notes show you as author."
    )
    configure.add_argument("--writes", metavar="LIST", help=_WRITES_HELP)
    configure.add_argument(
        "--run-automations",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Let JobNimbus run automations and notifications for changes made through Claude. Default: off.",
    )
    configure.add_argument("--timezone", metavar="IANA", help="Time zone for dates, for example America/Chicago.")
    configure.add_argument(
        "--note-suffix", metavar="TEXT", help="Text added to every note Claude writes. An empty value turns it off."
    )
    configure.add_argument("--note-type", metavar="NAME", help="Activity type for notes.")
    configure.add_argument("--task-type", metavar="NAME", help="Default task type.")
    configure.add_argument("--default-workflow", metavar="NAME", help="Job workflow used when a request names none.")
    configure.add_argument(
        "--upload-dir",
        metavar="PATH",
        action="append",
        help="A folder Claude may upload files from. Repeat for several. Replaces the previous folders.",
    )
    configure.add_argument("--download-dir", metavar="PATH", help="Folder where downloaded files are saved.")
    configure.add_argument("--show", action="store_true", help="Print the settings (never the API key).")


def _add_install_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--name", default="jobnimbus", help="Server name in Claude. Default: jobnimbus")
    parser.add_argument("--dry-run", action="store_true", help="Print the change without making it.")
    parser.add_argument(
        "--from-source",
        type=Path,
        metavar="DIR",
        help="Run a source checkout with `uv run` instead of the published package (for development).",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Unofficial MCP server for JobNimbus: lets Claude search and read jobs, contacts, tasks and "
        "files, and, when you allow it, make changes.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    sub.add_parser("serve", help="Run the MCP server over stdio (default).")

    check = sub.add_parser("check", help="Smoke-test the API key, the settings, and the tools.")
    check.add_argument(
        "--write-test",
        metavar="JOB_JNID",
        help="Also add one note and one task to this test job. Use a job you can clean up.",
    )
    check.add_argument("--yes", action="store_true", help="Skip the confirmation prompt for --write-test.")

    describe = sub.add_parser(
        "describe-account",
        help="Write a Markdown catalog of workflows, custom fields, types and users (read-only).",
    )
    describe.add_argument("--out", type=Path, metavar="FILE", help="Write the catalog to this file. Default: print it.")
    describe.add_argument(
        "--sample",
        type=int,
        default=200,
        metavar="N",
        help="Count custom field values over the N most recent jobs and contacts (1-1000). Default: 200",
    )

    sub.add_parser("set-key", help="Store your JobNimbus API key safely, then verify it.")

    configure = sub.add_parser(
        "configure",
        help="Change settings in your config file, such as which writes are allowed.",
        description="Change settings in your config file. Only the settings you pass are changed.",
    )
    _add_configure_arguments(configure)

    desktop = sub.add_parser("install-claude-desktop", help="Add the server to Claude Desktop's config.")
    desktop.add_argument("--config", type=Path, help="Config file path. Default: Claude Desktop's location.")
    _add_install_arguments(desktop)

    code = sub.add_parser("install-claude-code", help="Register the server with Claude Code (user scope).")
    _add_install_arguments(code)
    return parser


def _create_upload_folders(settings: Settings) -> None:
    """An extension can't run `mkdir`, so make its upload folders when uploads are allowed.

    A folder that can't be made is left for the upload tool to report, because it names the folder and the fix.
    """
    if not (settings.extension and settings.allows("files")):
        return
    for folder in settings.upload_dirs:
        with contextlib.suppress(OSError):
            folder.mkdir(parents=True, exist_ok=True)


def _run_serve(settings: Settings) -> int:
    from .server import create_server

    _create_upload_folders(settings)
    try:
        create_server(settings).run("stdio")
    except BaseExceptionGroup as group:
        # The SDK runs the server in a task group, so our errors arrive wrapped.
        known, _rest = group.split(JobNimbusMcpError)
        if known is None:
            raise
        first = known.exceptions[0]
        while isinstance(first, BaseExceptionGroup):
            first = first.exceptions[0]
        raise first from group
    return 0


def _run_describe_account(settings: Settings, out: Path | None, sample: int) -> int:
    from .describe import MAX_SAMPLE, describe_account
    from .userconfig import write_private_file

    if not 1 <= sample <= MAX_SAMPLE:
        raise ConfigError(f"--sample must be between 1 and {MAX_SAMPLE}.")
    catalog = asyncio.run(describe_account(settings, sample=sample))
    if out is None:
        print(catalog, end="")
        return 0
    target = out.expanduser()
    # The catalog lists your team's email addresses, so the file is readable by you only.
    write_private_file(target, catalog)
    print(f"Wrote the account catalog to {target}.")
    return 0


def _run_check(settings: Settings, write_test: str | None, assume_yes: bool) -> int:
    from .smoke import run_check

    if write_test and not assume_yes:
        answer = input(f"This adds one note and one task to job {write_test} in JobNimbus. Continue? [y/N] ").strip()
        if answer.lower() not in {"y", "yes"}:
            print("Cancelled. Nothing was written.")
            return 1
    ok = asyncio.run(run_check(settings, write_test_job=write_test))
    return 0 if ok else 1


def _run_configure(args: argparse.Namespace) -> int:
    from .configure import ConfigureRequest, run_configure

    request = ConfigureRequest(
        actor_email=args.actor_email,
        writes=args.writes,
        run_automations=args.run_automations,
        timezone=args.timezone,
        note_suffix=args.note_suffix,
        note_type=args.note_type,
        task_type=args.task_type,
        default_workflow=args.default_workflow,
        upload_dirs=tuple(args.upload_dir) if args.upload_dir is not None else None,
        download_dir=args.download_dir,
        show=args.show,
    )
    return run_configure(request)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    command = args.command or "serve"
    configure_logging("INFO")

    try:
        # These commands work before there is a key or a valid configuration, so they don't load settings.
        if command == "install-claude-desktop":
            from .install import install_claude_desktop

            return install_claude_desktop(
                name=args.name, config_path=args.config, dry_run=args.dry_run, from_source=args.from_source
            )
        if command == "install-claude-code":
            from .install import install_claude_code

            return install_claude_code(name=args.name, dry_run=args.dry_run, from_source=args.from_source)
        if command == "configure":
            return _run_configure(args)
        if command == "set-key":
            from .setkey import run_set_key

            return run_set_key()

        settings = load_settings()
        configure_logging(settings.log_level)
        if command == "serve":
            return _run_serve(settings)
        if command == "describe-account":
            return _run_describe_account(settings, args.out, args.sample)
        if command == "check":
            return _run_check(settings, args.write_test, args.yes)
    except ConfigError as exc:
        print(f"Configuration error: {exc.message}", file=sys.stderr)
        return 2
    except JobNimbusMcpError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(f"Unknown command {command!r}. Run {PROG} --help.", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
