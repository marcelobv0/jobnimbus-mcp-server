from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from jobnimbus_mcp import install
from jobnimbus_mcp.errors import ConfigError
from jobnimbus_mcp.install import (
    default_desktop_config,
    find_uv,
    find_uvx,
    install_claude_code,
    install_claude_desktop,
    launch_command,
    merge_desktop_config,
    server_command,
    uvx_command,
)

UV = Path("/opt/homebrew/bin/uv")
UVX = Path("/opt/homebrew/bin/uvx")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "jobnimbus-mcp"
    folder.mkdir()
    (folder / "pyproject.toml").write_text("[project]\nname = 'jobnimbus-mcp'\n", encoding="utf-8")
    return folder


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "Claude" / "claude_desktop_config.json"


def expected_command(project: Path) -> list[str]:
    return [str(UV), "--directory", str(project), "run", "--frozen", "jobnimbus-mcp-server", "serve"]


class TestServerCommand:
    def test_command_line(self, project: Path) -> None:
        assert server_command(project, UV) == expected_command(project)


class TestLaunchCommand:
    def test_the_default_is_uvx_with_the_published_package(self) -> None:
        assert launch_command(None, uvx=UVX) == [str(UVX), "jobnimbus-mcp-server", "serve"]
        assert uvx_command(UVX) == [str(UVX), "jobnimbus-mcp-server", "serve"]

    def test_from_source_keeps_the_uv_run_form(self, project: Path) -> None:
        assert launch_command(project, uv=UV) == expected_command(project)

    def test_from_source_expands_the_home_folder(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        folder = tmp_path / "checkout"
        folder.mkdir()
        (folder / "pyproject.toml").write_text("", encoding="utf-8")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows expands `~` from this.
        command = launch_command(Path("~/checkout"), uv=UV)
        assert command[2] == str(folder)

    def test_from_source_needs_a_project_folder(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=r"no pyproject\.toml"):
            launch_command(tmp_path, uv=UV)

    def test_the_default_does_not_look_for_uv_or_a_project(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail() -> Path:
            raise AssertionError("find_uv must not be called for the uvx form")

        monkeypatch.setattr(install, "find_uv", fail)
        assert launch_command(None, uvx=UVX)[0] == str(UVX)

    def test_from_source_does_not_look_for_uvx(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail() -> Path:
            raise AssertionError("find_uvx must not be called for --from-source")

        monkeypatch.setattr(install, "find_uvx", fail)
        assert launch_command(project, uv=UV) == expected_command(project)


class TestMergeDesktopConfig:
    def test_adds_the_server_to_an_empty_config(self) -> None:
        merged = merge_desktop_config({}, "jobnimbus", ["/bin/uv", "run", "x"])
        assert merged == {"mcpServers": {"jobnimbus": {"command": "/bin/uv", "args": ["run", "x"]}}}

    def test_preserves_other_servers_and_other_top_level_keys(self) -> None:
        existing = {
            "theme": "dark",
            "mcpServers": {"filesystem": {"command": "npx", "args": ["-y", "fs"], "env": {"A": "1"}}},
        }
        merged = merge_desktop_config(existing, "jobnimbus", ["/bin/uv", "serve"])
        assert merged["theme"] == "dark"
        assert merged["mcpServers"]["filesystem"] == {"command": "npx", "args": ["-y", "fs"], "env": {"A": "1"}}
        assert merged["mcpServers"]["jobnimbus"] == {"command": "/bin/uv", "args": ["serve"]}

    def test_does_not_mutate_its_input(self) -> None:
        existing: dict[str, Any] = {"mcpServers": {"other": {"command": "x"}}}
        snapshot = copy.deepcopy(existing)
        merge_desktop_config(existing, "jobnimbus", ["/bin/uv"])
        assert existing == snapshot

    def test_replaces_an_existing_entry_with_the_same_name(self) -> None:
        existing = {"mcpServers": {"jobnimbus": {"command": "old", "args": ["a"], "env": {"K": "v"}}}}
        merged = merge_desktop_config(existing, "jobnimbus", ["/bin/uv", "serve"])
        assert merged["mcpServers"]["jobnimbus"] == {"command": "/bin/uv", "args": ["serve"]}

    @pytest.mark.parametrize("servers", [["a"], "text", 5])
    def test_a_non_object_mcp_servers_value_is_an_error(self, servers: Any) -> None:
        with pytest.raises(ConfigError, match="isn't a JSON object"):
            merge_desktop_config({"mcpServers": servers}, "jobnimbus", ["/bin/uv"])

    @pytest.mark.parametrize("servers", [None, {}])
    def test_empty_mcp_servers_values(self, servers: Any) -> None:
        merged = merge_desktop_config({"mcpServers": servers}, "jobnimbus", ["/bin/uv"])
        assert list(merged["mcpServers"]) == ["jobnimbus"]

    def test_a_custom_name(self) -> None:
        merged = merge_desktop_config({}, "jn-prod", ["/bin/uv"])
        assert list(merged["mcpServers"]) == ["jn-prod"]


class TestInstallClaudeDesktop:
    def read(self, path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))  # type: ignore[no-any-return]

    def test_creates_the_config_with_the_right_command_and_args(self, project: Path, config_path: Path) -> None:
        code = install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)
        assert code == 0
        entry = self.read(config_path)["mcpServers"]["jobnimbus"]
        assert entry["command"] == str(UV)
        assert entry["args"] == ["--directory", str(project), "run", "--frozen", "jobnimbus-mcp-server", "serve"]

    def test_a_missing_config_creates_no_backup(self, project: Path, config_path: Path) -> None:
        install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)
        assert [p.name for p in config_path.parent.iterdir()] == [config_path.name]

    def test_an_existing_config_is_backed_up_and_other_servers_survive(
        self, project: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config_path.parent.mkdir(parents=True)
        original = {"theme": "dark", "mcpServers": {"filesystem": {"command": "npx"}}}
        original_text = json.dumps(original)
        config_path.write_text(original_text, encoding="utf-8")

        install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)

        backups = [p for p in config_path.parent.iterdir() if ".bak-" in p.name]
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == original_text
        updated = self.read(config_path)
        assert updated["theme"] == "dark"
        assert updated["mcpServers"]["filesystem"] == {"command": "npx"}
        assert updated["mcpServers"]["jobnimbus"]["command"] == str(UV)
        assert str(backups[0]) in capsys.readouterr().out

    def test_no_temporary_files_are_left_behind(self, project: Path, config_path: Path) -> None:
        config_path.parent.mkdir(parents=True)
        config_path.write_text("{}", encoding="utf-8")
        install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)
        assert not [p for p in config_path.parent.iterdir() if p.suffix == ".tmp"]

    def test_running_twice_keeps_one_entry(self, project: Path, config_path: Path) -> None:
        for _ in range(2):
            install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)
        assert list(self.read(config_path)["mcpServers"]) == ["jobnimbus"]

    def test_an_empty_config_file_is_treated_as_an_empty_object(self, project: Path, config_path: Path) -> None:
        config_path.parent.mkdir(parents=True)
        config_path.write_text("", encoding="utf-8")
        install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)
        assert "jobnimbus" in self.read(config_path)["mcpServers"]

    def test_invalid_json_is_refused_and_the_file_is_untouched(self, project: Path, config_path: Path) -> None:
        config_path.parent.mkdir(parents=True)
        config_path.write_text('{"mcpServers": {', encoding="utf-8")
        with pytest.raises(ConfigError, match="isn't valid JSON"):
            install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)
        assert config_path.read_text(encoding="utf-8") == '{"mcpServers": {'
        assert [p.name for p in config_path.parent.iterdir()] == [config_path.name]

    def test_a_json_array_is_refused(self, project: Path, config_path: Path) -> None:
        config_path.parent.mkdir(parents=True)
        config_path.write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(ConfigError, match="doesn't contain a JSON object"):
            install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)

    def test_dry_run_writes_nothing_when_there_is_no_config(
        self, project: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = install_claude_desktop(
            from_source=project, name="jobnimbus", config_path=config_path, dry_run=True, uv=UV
        )
        assert code == 0
        assert not config_path.parent.exists()
        out = capsys.readouterr().out
        assert out.startswith(f"Would add this entry to {config_path}, keeping everything else:\n")
        assert json.dumps(str(UV)) in out  # JSON doubles the backslashes of a Windows path.

    def test_dry_run_prints_only_this_servers_entry_and_hides_the_others(
        self, project: Path, config_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config_path.parent.mkdir(parents=True)
        config_path.write_text(
            json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "npx", "env": {"TOKEN": "s3cret"}}}}),
            encoding="utf-8",
        )
        install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, dry_run=True, uv=UV)
        out = capsys.readouterr().out
        printed = json.loads(out.split("everything else:\n", 1)[1])
        assert printed == {"mcpServers": {"jobnimbus": {"command": str(UV), "args": expected_command(project)[1:]}}}
        assert "s3cret" not in out
        assert "other" not in out
        assert "theme" not in out

    def test_a_non_object_mcp_servers_value_is_refused_and_the_file_is_untouched(
        self, project: Path, config_path: Path
    ) -> None:
        config_path.parent.mkdir(parents=True)
        config_path.write_text('{"mcpServers": ["oops"]}', encoding="utf-8")
        with pytest.raises(ConfigError, match="'mcpServers' value isn't a JSON object"):
            install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, uv=UV)
        assert config_path.read_text(encoding="utf-8") == '{"mcpServers": ["oops"]}'
        assert [p.name for p in config_path.parent.iterdir()] == [config_path.name]

    def test_dry_run_leaves_an_existing_config_and_creates_no_backup(self, project: Path, config_path: Path) -> None:
        config_path.parent.mkdir(parents=True)
        config_path.write_text('{"a": 1}', encoding="utf-8")
        install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, dry_run=True, uv=UV)
        assert config_path.read_text(encoding="utf-8") == '{"a": 1}'
        assert [p.name for p in config_path.parent.iterdir()] == [config_path.name]

    def test_dry_run_still_refuses_invalid_json(self, project: Path, config_path: Path) -> None:
        config_path.parent.mkdir(parents=True)
        config_path.write_text("{nope", encoding="utf-8")
        with pytest.raises(ConfigError):
            install_claude_desktop(from_source=project, name="jobnimbus", config_path=config_path, dry_run=True, uv=UV)

    def test_a_folder_without_pyproject_is_refused_and_nothing_is_written(
        self, tmp_path: Path, config_path: Path
    ) -> None:
        with pytest.raises(ConfigError, match=r"no pyproject\.toml"):
            install_claude_desktop(from_source=tmp_path, name="jobnimbus", config_path=config_path, uv=UV)
        assert not config_path.parent.exists()

    def test_the_server_name_is_configurable(self, project: Path, config_path: Path) -> None:
        install_claude_desktop(from_source=project, name="jn-test", config_path=config_path, uv=UV)
        assert list(self.read(config_path)["mcpServers"]) == ["jn-test"]


class TestInstallClaudeDesktopWithUvx:
    def test_the_default_registers_uvx_jobnimbus_mcp_server_serve(self, config_path: Path) -> None:
        assert install_claude_desktop(name="jobnimbus", config_path=config_path, uvx=UVX) == 0
        entry = json.loads(config_path.read_text(encoding="utf-8"))["mcpServers"]["jobnimbus"]
        assert entry == {"command": str(UVX), "args": ["jobnimbus-mcp-server", "serve"]}

    def test_a_missing_uvx_is_an_error_and_nothing_is_written(
        self, config_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        monkeypatch.setattr(install, "_UVX_FALLBACKS", ())
        with pytest.raises(ConfigError, match=r"Couldn't find uvx"):
            install_claude_desktop(name="jobnimbus", config_path=config_path)
        assert not config_path.parent.exists()

    def test_dry_run_shows_the_uvx_entry(self, config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert install_claude_desktop(name="jobnimbus", config_path=config_path, dry_run=True, uvx=UVX) == 0
        printed = json.loads(capsys.readouterr().out.split("everything else:\n", 1)[1])
        assert printed == {
            "mcpServers": {"jobnimbus": {"command": str(UVX), "args": ["jobnimbus-mcp-server", "serve"]}}
        }
        assert not config_path.exists()


class FakeRun:
    """Stand-in for subprocess.run that records its calls."""

    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(command)
        return subprocess.CompletedProcess(command, self.returncode)


class TestInstallClaudeCode:
    @pytest.fixture
    def forbid_subprocess(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("subprocess.run must not be called")

        monkeypatch.setattr(install.subprocess, "run", fail)

    def test_dry_run_prints_the_add_command_and_never_runs_it(
        self,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        forbid_subprocess: None,
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: "/usr/local/bin/claude")
        code = install_claude_code(from_source=project, name="jobnimbus", dry_run=True, uv=UV)
        assert code == 0
        out = capsys.readouterr().out
        assert "mcp add --scope user jobnimbus --" in out
        assert out.startswith("claude mcp add")
        assert f"{UV} --directory {project} run --frozen jobnimbus-mcp-server serve" in out

    def test_without_claude_on_the_path_it_prints_the_command_and_a_hint(
        self,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        forbid_subprocess: None,
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        code = install_claude_code(from_source=project, name="jobnimbus", uv=UV)
        out = capsys.readouterr().out
        assert code == 0
        assert "isn't on your PATH" in out
        assert "mcp add --scope user jobnimbus --" in out

    def test_a_dry_run_without_claude_has_no_path_hint(
        self,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        forbid_subprocess: None,
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        install_claude_code(from_source=project, name="jobnimbus", dry_run=True, uv=UV)
        assert "isn't on your PATH" not in capsys.readouterr().out

    def test_paths_with_spaces_are_quoted_in_the_printed_command(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        forbid_subprocess: None,
    ) -> None:
        spaced = tmp_path / "my projects" / "jobnimbus-mcp"
        spaced.mkdir(parents=True)
        (spaced / "pyproject.toml").write_text("", encoding="utf-8")
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        install_claude_code(from_source=spaced, name="jobnimbus", dry_run=True, uv=UV)
        assert f'"{spaced}"' in capsys.readouterr().out

    def test_runs_claude_when_it_is_installed(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake = FakeRun(returncode=0)
        monkeypatch.setattr(install.shutil, "which", lambda _name: "/usr/local/bin/claude")
        monkeypatch.setattr(install.subprocess, "run", fake)
        code = install_claude_code(from_source=project, name="jobnimbus", uv=UV)
        assert code == 0
        assert fake.calls == [
            ["/usr/local/bin/claude", "mcp", "add", "--scope", "user", "jobnimbus", "--", *expected_command(project)]
        ]
        assert "Registered 'jobnimbus'" in capsys.readouterr().out

    def test_a_failing_claude_command_returns_its_exit_code_with_a_hint(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: "/usr/local/bin/claude")
        monkeypatch.setattr(install.subprocess, "run", FakeRun(returncode=3))
        assert install_claude_code(from_source=project, name="jobnimbus", uv=UV) == 3
        assert "claude mcp remove jobnimbus --scope user" in capsys.readouterr().out

    def test_the_default_registers_uvx_jobnimbus_mcp_server_serve(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], forbid_subprocess: None
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: "/usr/local/bin/claude")
        assert install_claude_code(name="jobnimbus", dry_run=True, uvx=UVX) == 0
        out = capsys.readouterr().out
        assert out.strip() == f"claude mcp add --scope user jobnimbus -- {UVX} jobnimbus-mcp-server serve"

    def test_runs_claude_with_the_uvx_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeRun(returncode=0)
        monkeypatch.setattr(install.shutil, "which", lambda _name: "/usr/local/bin/claude")
        monkeypatch.setattr(install.subprocess, "run", fake)
        assert install_claude_code(name="jn", uvx=UVX) == 0
        assert fake.calls == [
            [
                "/usr/local/bin/claude",
                "mcp",
                "add",
                "--scope",
                "user",
                "jn",
                "--",
                str(UVX),
                "jobnimbus-mcp-server",
                "serve",
            ]
        ]

    def test_a_missing_uvx_is_an_error_even_for_a_dry_run(
        self, monkeypatch: pytest.MonkeyPatch, forbid_subprocess: None
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        monkeypatch.setattr(install, "_UVX_FALLBACKS", ())
        with pytest.raises(ConfigError, match=r"Couldn't find uvx"):
            install_claude_code(name="jobnimbus", dry_run=True)

    def test_from_source_registers_the_uv_run_form(
        self,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        forbid_subprocess: None,
    ) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: "/usr/local/bin/claude")
        assert install_claude_code(name="jobnimbus", dry_run=True, from_source=project, uv=UV) == 0
        assert f"-- {UV} --directory {project} run --frozen jobnimbus-mcp-server serve" in capsys.readouterr().out

    def test_a_folder_without_pyproject_is_refused(self, tmp_path: Path, forbid_subprocess: None) -> None:
        with pytest.raises(ConfigError, match=r"no pyproject\.toml"):
            install_claude_code(from_source=tmp_path, name="jobnimbus", dry_run=True, uv=UV)


class TestFindUv:
    def test_prefers_the_uv_on_the_path_and_returns_an_absolute_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_uv = tmp_path / "uv"
        fake_uv.write_text("", encoding="utf-8")
        monkeypatch.setattr(install.shutil, "which", lambda _name: str(fake_uv))
        assert find_uv() == fake_uv.resolve()

    def test_keeps_the_symlink_instead_of_resolving_it(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cellar = tmp_path / "Cellar" / "uv" / "0.9.0" / "bin"
        cellar.mkdir(parents=True)
        real = cellar / "uv"
        real.write_text("", encoding="utf-8")
        link = tmp_path / "bin" / "uv"
        link.parent.mkdir()
        link.symlink_to(real)
        monkeypatch.setattr(install.shutil, "which", lambda _name: str(link))
        found = find_uv()
        assert found == link
        assert "Cellar" not in str(found)

    def test_a_relative_result_from_which_becomes_absolute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(install.shutil, "which", lambda _name: "bin/uv")
        assert find_uv() == tmp_path / "bin" / "uv"

    def test_falls_back_to_known_install_locations(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fallback = tmp_path / "uv"
        fallback.write_text("#!/bin/sh\n", encoding="utf-8")
        fallback.chmod(0o755)
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        monkeypatch.setattr(install, "_UV_FALLBACKS", (tmp_path / "missing", fallback))
        assert find_uv() == fallback

    @pytest.mark.skipif(os.name != "posix", reason="Windows has no executable permission bit")
    def test_a_non_executable_fallback_is_skipped(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fallback = tmp_path / "uv"
        fallback.write_text("", encoding="utf-8")
        fallback.chmod(0o644)
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        monkeypatch.setattr(install, "_UV_FALLBACKS", (fallback,))
        with pytest.raises(ConfigError, match="Couldn't find uv"):
            find_uv()

    def test_missing_uv_is_a_config_error_with_install_advice(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        monkeypatch.setattr(install, "_UV_FALLBACKS", ())
        with pytest.raises(ConfigError, match="brew install uv"):
            find_uv()


class TestFindUvx:
    def test_prefers_the_uvx_on_the_path_and_returns_an_absolute_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = tmp_path / "uvx"
        fake.write_text("", encoding="utf-8")
        monkeypatch.setattr(install.shutil, "which", lambda name: str(fake) if name == "uvx" else None)
        assert find_uvx() == fake.resolve()

    def test_falls_back_to_known_install_locations(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fallback = tmp_path / "uvx"
        fallback.write_text("#!/bin/sh\n", encoding="utf-8")
        fallback.chmod(0o755)
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        monkeypatch.setattr(install, "_UVX_FALLBACKS", (tmp_path / "missing", fallback))
        assert find_uvx() == fallback

    def test_the_fallbacks_sit_next_to_the_uv_ones(self) -> None:
        assert [p.name for p in install._UVX_FALLBACKS] == ["uvx"] * len(install._UV_FALLBACKS)
        assert [p.parent for p in install._UVX_FALLBACKS] == [p.parent for p in install._UV_FALLBACKS]

    def test_missing_uvx_is_a_config_error_that_says_how_to_install_uv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(install.shutil, "which", lambda _name: None)
        monkeypatch.setattr(install, "_UVX_FALLBACKS", ())
        with pytest.raises(ConfigError) as caught:
            find_uvx()
        assert "comes with uv" in caught.value.message
        assert "brew install uv" in caught.value.message
        assert "new terminal window" in caught.value.message


class TestDefaultDesktopConfig:
    def test_macos(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(install.sys, "platform", "darwin")
        path = default_desktop_config()
        assert path.parts[-4:] == ("Library", "Application Support", "Claude", "claude_desktop_config.json")

    def test_windows_uses_appdata(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(install.sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(tmp_path))
        assert default_desktop_config() == tmp_path / "Claude" / "claude_desktop_config.json"

    def test_linux(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(install.sys, "platform", "linux")
        assert default_desktop_config().parts[-3:] == (".config", "Claude", "claude_desktop_config.json")
