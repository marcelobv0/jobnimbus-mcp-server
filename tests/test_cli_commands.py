from __future__ import annotations

import argparse
import json
import os
import tomllib
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

from jobnimbus_mcp import __version__, cli, install
from jobnimbus_mcp.config import Settings
from jobnimbus_mcp.describe import DEFAULT_SAMPLE
from jobnimbus_mcp.userconfig import env_values

UVX = Path("/opt/homebrew/bin/uvx")
UV = Path("/opt/homebrew/bin/uv")
REPO = Path(__file__).resolve().parents[1]
COMMANDS = (
    "serve",
    "check",
    "describe-account",
    "set-key",
    "configure",
    "install-claude-desktop",
    "install-claude-code",
)


def parse(*argv: str) -> argparse.Namespace:
    return cli._build_parser().parse_args(argv)


class TestParser:
    def test_the_program_is_named_after_the_package(self) -> None:
        assert cli._build_parser().prog == "jobnimbus-mcp-server"
        assert cli.PROG == "jobnimbus-mcp-server"

    def test_no_command_means_serve(self) -> None:
        assert parse().command is None

    def test_serve(self) -> None:
        assert parse("serve").command == "serve"

    def test_check_defaults(self) -> None:
        args = parse("check")
        assert (args.command, args.write_test, args.yes) == ("check", None, False)

    def test_check_with_a_write_test(self) -> None:
        args = parse("check", "--write-test", "job123", "--yes")
        assert (args.write_test, args.yes) == ("job123", True)

    def test_describe_account_defaults(self) -> None:
        args = parse("describe-account")
        assert (args.command, args.out, args.sample) == ("describe-account", None, DEFAULT_SAMPLE)

    def test_describe_account_options(self) -> None:
        args = parse("describe-account", "--out", "catalog.md", "--sample", "50")
        assert (args.out, args.sample) == (Path("catalog.md"), 50)

    def test_describe_account_replaces_discover(self) -> None:
        with pytest.raises(SystemExit) as caught:
            parse("discover")
        assert caught.value.code == 2

    def test_set_key(self) -> None:
        assert parse("set-key").command == "set-key"

    def test_configure_with_no_flags_changes_nothing(self) -> None:
        args = parse("configure")
        assert args.command == "configure"
        assert (args.actor_email, args.writes, args.run_automations, args.timezone) == (None, None, None, None)
        assert (args.note_suffix, args.note_type, args.task_type, args.default_workflow) == (None, None, None, None)
        assert (args.upload_dir, args.download_dir, args.show) == (None, None, False)

    def test_configure_with_every_flag(self) -> None:
        args = parse(
            "configure",
            "--actor-email",
            "alex@example.com",
            "--writes",
            "notes,tasks",
            "--run-automations",
            "--timezone",
            "America/Chicago",
            "--note-suffix",
            "(logged via Claude)",
            "--note-type",
            "Note",
            "--task-type",
            "Follow Up",
            "--default-workflow",
            "Roofing",
            "--upload-dir",
            "~/one",
            "--upload-dir",
            "/two",
            "--download-dir",
            "~/Downloads/JobNimbus",
            "--show",
        )
        assert args.actor_email == "alex@example.com"
        assert args.writes == "notes,tasks"
        assert args.run_automations is True
        assert args.timezone == "America/Chicago"
        assert args.note_suffix == "(logged via Claude)"
        assert (args.note_type, args.task_type, args.default_workflow) == ("Note", "Follow Up", "Roofing")
        assert args.upload_dir == ["~/one", "/two"]
        assert args.download_dir == "~/Downloads/JobNimbus"
        assert args.show is True

    def test_no_run_automations(self) -> None:
        assert parse("configure", "--no-run-automations").run_automations is False

    def test_an_empty_note_suffix_is_kept_as_an_empty_string(self) -> None:
        assert parse("configure", "--note-suffix", "").note_suffix == ""

    def test_install_claude_desktop_defaults(self) -> None:
        args = parse("install-claude-desktop")
        assert (args.name, args.dry_run, args.from_source, args.config) == ("jobnimbus", False, None, None)

    def test_install_claude_desktop_options(self) -> None:
        args = parse(
            "install-claude-desktop", "--name", "jn", "--dry-run", "--from-source", "~/code/jn", "--config", "c.json"
        )
        assert args.name == "jn"
        assert args.dry_run is True
        assert args.from_source == Path("~/code/jn")
        assert args.config == Path("c.json")

    def test_install_claude_code_defaults(self) -> None:
        args = parse("install-claude-code")
        assert (args.name, args.dry_run, args.from_source) == ("jobnimbus", False, None)

    def test_install_claude_code_options(self) -> None:
        args = parse("install-claude-code", "--name", "jn", "--dry-run", "--from-source", "/src")
        assert (args.name, args.dry_run, args.from_source) == ("jn", True, Path("/src"))

    @pytest.mark.parametrize(
        "argv",
        [
            ["frobnicate"],
            ["configure", "--bogus"],
            ["describe-account", "--sample", "many"],
            ["install-claude-code", "--config", "x"],
            ["check", "--write-test"],
        ],
    )
    def test_bad_input_is_rejected_by_the_parser(self, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            parse(*argv)
        assert caught.value.code == 2
        assert capsys.readouterr().err

    def test_the_describe_account_default_matches_the_catalog_code(self) -> None:
        assert DEFAULT_SAMPLE == 200


class TestHelp:
    def test_the_help_lists_every_command_and_the_quick_start(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            cli.main(["--help"])
        assert caught.value.code == 0
        out = capsys.readouterr().out
        assert out.startswith("usage: jobnimbus-mcp-server")
        for command in COMMANDS:
            assert command in out
        assert "uvx jobnimbus-mcp-server set-key" in out

    def test_the_configure_help_documents_replace_semantics(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            cli.main(["configure", "--help"])
        out = " ".join(capsys.readouterr().out.split())
        assert "Replaces the previous list." in out
        assert "Replaces the previous folders." in out
        for flag in (
            "--actor-email",
            "--writes",
            "--run-automations",
            "--no-run-automations",
            "--timezone",
            "--note-suffix",
            "--note-type",
            "--task-type",
            "--default-workflow",
            "--upload-dir",
            "--download-dir",
            "--show",
        ):
            assert flag in out


class TestMainDispatch:
    def test_no_command_serves(self, monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
        served: list[Settings] = []
        monkeypatch.setattr(cli, "load_settings", lambda: settings)
        monkeypatch.setattr(cli, "_run_serve", lambda s: served.append(s) or 0)
        assert cli.main([]) == 0
        assert served == [settings]

    def test_configure_works_without_an_api_key_and_writes_the_user_file(
        self, home_env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["configure", "--actor-email", "alex@example.com", "--writes", "notes,tasks"]) == 0
        out = capsys.readouterr().out
        path = Path(home_env["XDG_CONFIG_HOME"]) / "jobnimbus-mcp" / ".env"
        assert env_values(path.read_text(encoding="utf-8")) == {
            "JOBNIMBUS_ACTOR_EMAIL": "alex@example.com",
            "JOBNIMBUS_ALLOW_WRITES": "notes,tasks",
        }
        assert "Restart Claude Desktop or reconnect the server (/mcp in Claude Code) to apply." in out

    def test_configure_show_never_prints_the_key(
        self, home_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("JOBNIMBUS_API_KEY", "super-secret-key")
        assert cli.main(["configure", "--show"]) == 0
        out = capsys.readouterr().out
        assert "super-secret-key" not in out
        assert "set (environment variable)" in out

    def test_configure_with_nothing_to_change_exits_2(
        self, home_env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["configure"]) == 2
        assert "Configuration error: Nothing to change." in capsys.readouterr().err

    def test_configure_with_an_invalid_value_exits_2_and_writes_nothing(
        self, home_env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["configure", "--writes", "notes,bogus"]) == 2
        assert "JOBNIMBUS_ALLOW_WRITES doesn't know 'bogus'" in capsys.readouterr().err
        assert not (Path(home_env["XDG_CONFIG_HOME"]) / "jobnimbus-mcp" / ".env").exists()

    def test_configure_passes_repeated_upload_dirs_through(
        self, home_env: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        first, second = tmp_path / "a", tmp_path / "b"
        assert cli.main(["configure", "--upload-dir", str(first), "--upload-dir", str(second)]) == 0
        path = Path(home_env["XDG_CONFIG_HOME"]) / "jobnimbus-mcp" / ".env"
        folders = env_values(path.read_text(encoding="utf-8"))["JOBNIMBUS_UPLOAD_DIRS"].split(os.pathsep)
        assert folders == [str(first.resolve()), str(second.resolve())]

    def test_set_key_runs_without_loading_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail() -> Settings:
            raise AssertionError("set-key must work before any settings exist")

        called: list[bool] = []
        monkeypatch.setattr(cli, "load_settings", fail)
        monkeypatch.setattr("jobnimbus_mcp.setkey.run_set_key", lambda: called.append(True) or 0)
        assert cli.main(["set-key"]) == 0
        assert called == [True]

    def test_set_key_passes_its_exit_code_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("jobnimbus_mcp.setkey.run_set_key", lambda: 1)
        assert cli.main(["set-key"]) == 1

    def test_set_key_reports_a_configuration_error_with_exit_2(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from jobnimbus_mcp.errors import ConfigError

        def refuse() -> int:
            raise ConfigError("No key was entered, so nothing was changed.")

        monkeypatch.setattr("jobnimbus_mcp.setkey.run_set_key", refuse)
        assert cli.main(["set-key"]) == 2
        assert "Configuration error: No key was entered" in capsys.readouterr().err

    def test_set_key_ctrl_c_exits_130(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def interrupt() -> int:
            raise KeyboardInterrupt

        monkeypatch.setattr("jobnimbus_mcp.setkey.run_set_key", interrupt)
        assert cli.main(["set-key"]) == 130


class TestInstallCommands:
    def test_desktop_registers_uvx_by_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(install, "find_uvx", lambda: UVX)
        target = tmp_path / "claude_desktop_config.json"
        assert cli.main(["install-claude-desktop", "--config", str(target)]) == 0
        entry = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["jobnimbus"]
        assert entry == {"command": str(UVX), "args": ["jobnimbus-mcp-server", "serve"]}

    def test_desktop_from_source_registers_the_uv_run_form(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = tmp_path / "checkout"
        project.mkdir()
        (project / "pyproject.toml").write_text("", encoding="utf-8")
        monkeypatch.setattr(install, "find_uv", lambda: UV)
        target = tmp_path / "claude_desktop_config.json"
        assert cli.main(["install-claude-desktop", "--config", str(target), "--from-source", str(project)]) == 0
        entry = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["jobnimbus"]
        assert entry["command"] == str(UV)
        assert entry["args"] == ["--directory", str(project), "run", "--frozen", "jobnimbus-mcp-server", "serve"]

    def test_desktop_without_uvx_exits_2_with_install_advice(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        monkeypatch.setattr(install, "_UVX_FALLBACKS", ())
        target = tmp_path / "claude_desktop_config.json"
        assert cli.main(["install-claude-desktop", "--config", str(target)]) == 2
        err = capsys.readouterr().err
        assert "Couldn't find uvx" in err
        assert "install uv" in err.lower()
        assert not target.exists()

    def test_code_dry_run_prints_the_uvx_command(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(install, "find_uvx", lambda: UVX)
        monkeypatch.setattr(install.shutil, "which", lambda _name: "/usr/local/bin/claude")
        assert cli.main(["install-claude-code", "--dry-run"]) == 0
        assert (
            capsys.readouterr().out.strip()
            == f"claude mcp add --scope user jobnimbus -- {UVX} jobnimbus-mcp-server serve"
        )

    def test_code_dry_run_from_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project = tmp_path / "checkout"
        project.mkdir()
        (project / "pyproject.toml").write_text("", encoding="utf-8")
        monkeypatch.setattr(install, "find_uv", lambda: UV)
        monkeypatch.setattr(install.shutil, "which", lambda _name: "/usr/local/bin/claude")
        assert cli.main(["install-claude-code", "--dry-run", "--from-source", str(project)]) == 0
        assert f"-- {UV} --directory {project} run --frozen jobnimbus-mcp-server serve" in capsys.readouterr().out

    def test_code_from_source_needs_a_project_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(install, "find_uv", lambda: UV)
        assert cli.main(["install-claude-code", "--dry-run", "--from-source", str(tmp_path)]) == 2
        assert "no pyproject.toml" in capsys.readouterr().err


class TestVersionAndPackaging:
    @staticmethod
    def pyproject() -> dict[str, Any]:
        return tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))

    def test_the_version_flag_prints_the_program_name_and_version(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            cli.main(["--version"])
        assert caught.value.code == 0
        assert capsys.readouterr().out == f"jobnimbus-mcp-server {__version__}\n"

    def test_the_module_version_matches_pyproject(self) -> None:
        assert self.pyproject()["project"]["version"] == __version__

    def test_the_module_version_matches_the_installed_metadata(self) -> None:
        try:
            installed = metadata.version("jobnimbus-mcp-server")
        except metadata.PackageNotFoundError:
            pytest.skip("the package isn't installed in this environment")
        assert installed == __version__

    def test_the_project_is_named_jobnimbus_mcp_server_with_the_module_kept(self) -> None:
        data = self.pyproject()
        assert data["project"]["name"] == "jobnimbus-mcp-server"
        assert data["tool"]["uv"]["build-backend"]["module-name"] == "jobnimbus_mcp"

    def test_both_console_scripts_start_the_same_function(self) -> None:
        scripts = self.pyproject()["project"]["scripts"]
        assert scripts == {"jobnimbus-mcp-server": "jobnimbus_mcp.cli:main", "jobnimbus-mcp": "jobnimbus_mcp.cli:main"}

    def test_yaml_is_no_longer_a_dependency(self) -> None:
        data = self.pyproject()
        everything = [*data["project"]["dependencies"], *data["dependency-groups"]["dev"]]
        assert not [name for name in everything if "yaml" in name.lower()]

    def test_the_project_metadata_is_complete(self) -> None:
        project = self.pyproject()["project"]
        assert project["license"] == "MIT"
        assert project["license-files"] == ["LICENSE"]
        assert (REPO / "LICENSE").is_file()
        assert set(project["urls"]) == {"Homepage", "Repository", "Issues", "Changelog"}
        assert "Development Status :: 4 - Beta" in project["classifiers"]
        for minor in ("3.11", "3.12", "3.13"):
            assert f"Programming Language :: Python :: {minor}" in project["classifiers"]
        assert "Operating System :: OS Independent" in project["classifiers"]
        assert "Topic :: Office/Business" in project["classifiers"]
        assert project["description"].startswith("Unofficial MCP server for JobNimbus")

    def test_the_release_workflow_zips_each_skill_into_a_separate_release_artifact(self) -> None:
        text = (REPO / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        assert 'zip -r -q -X "../dist-skills/${name}.zip" "${name}"' in text
        assert "name: skills\n          path: dist-skills/" in text
        assert "name: dist\n          path: dist/" in text  # PyPI still gets only dist/.
        assert 'gh release create "$GITHUB_REF_NAME" dist/* dist-skills/*.zip' in text
        publish = text[text.index("  publish:") : text.index("  github-release:")]
        assert "dist-skills" not in publish

    def test_every_skill_folder_can_be_zipped_for_claude_desktop(self) -> None:
        folders = [path for path in (REPO / "skills").iterdir() if path.is_dir()]
        assert folders
        assert all((folder / "SKILL.md").is_file() for folder in folders)
