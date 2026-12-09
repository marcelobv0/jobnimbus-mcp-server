"""The Claude Desktop extension: its manifest must match the server, and the bundle must hold only what it needs."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from jobnimbus_mcp.config import load_settings
from jobnimbus_mcp.tools import TOOL_NAMES

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((ROOT / "mcpb" / "manifest.json").read_text(encoding="utf-8"))
PLACEHOLDER = re.compile(r"\$\{user_config\.([a-z_]+)\}")


def load_build_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_mcpb", ROOT / "scripts" / "build_mcpb.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["build_mcpb"] = module
    spec.loader.exec_module(module)
    return module


build_mcpb = load_build_script()


def settings_from_manifest(tmp_path: Path, **answers: str) -> Any:
    """What the server reads when Claude Desktop fills in the manifest's env from the form's defaults."""
    config = MANIFEST["user_config"]
    values = {
        key: str(field.get("default", "x"))
        .replace("${DOCUMENTS}", str(tmp_path))
        .replace("${DOWNLOADS}", str(tmp_path))
        for key, field in config.items()
    }
    values["api_key"] = "key"
    values["actor_email"] = "alex@example.com"
    values.update(answers)
    env = {
        name: PLACEHOLDER.sub(lambda match: values[match.group(1)], text)
        for name, text in MANIFEST["server"]["mcp_config"]["env"].items()
    }
    return load_settings(
        {**env, "JOBNIMBUS_PROJECT_DIR": str(tmp_path)}, env_file=tmp_path / "no.env", keychain_reader=None
    )


class TestManifest:
    def test_the_version_matches_the_project(self) -> None:
        assert MANIFEST["version"] == build_mcpb.project_version(ROOT)

    def test_it_lists_exactly_the_servers_tools(self) -> None:
        assert sorted(tool["name"] for tool in MANIFEST["tools"]) == sorted(TOOL_NAMES)

    def test_every_form_field_is_used_and_every_placeholder_has_a_field(self) -> None:
        used = set(PLACEHOLDER.findall(json.dumps(MANIFEST["server"]["mcp_config"])))
        assert used == set(MANIFEST["user_config"])

    def test_the_api_key_is_kept_in_the_keychain(self) -> None:
        assert MANIFEST["user_config"]["api_key"]["sensitive"] is True

    def test_every_form_field_has_a_value_so_no_placeholder_reaches_the_server(self) -> None:
        for name, field in MANIFEST["user_config"].items():
            assert field["required"] is True or "default" in field, name

    def test_the_server_starts_from_the_forms_defaults_and_is_read_only(self, tmp_path: Path) -> None:
        settings = settings_from_manifest(tmp_path)
        assert settings.extension is True
        assert settings.write_kinds == frozenset()
        assert settings.timezone.key == "America/New_York"
        assert settings.upload_dirs == (tmp_path.resolve() / "jobnimbus-uploads",)
        assert settings.download_dir == tmp_path.resolve() / "jobnimbus"

    def test_the_allowed_changes_answer_reaches_the_server(self, tmp_path: Path) -> None:
        assert settings_from_manifest(tmp_path, allowed_changes="notes, files").write_kinds == {"notes", "files"}

    def test_it_launches_the_entry_point_with_uv_and_without_dev_packages(self) -> None:
        server = MANIFEST["server"]
        assert server["type"] == "uv"
        assert (ROOT / "mcpb" / server["entry_point"]).is_file()
        assert server["mcp_config"]["args"][:3] == ["run", "--frozen", "--no-dev"]
        assert server["mcp_config"]["args"][-1] == server["entry_point"]

    def test_the_icon_exists(self) -> None:
        assert (ROOT / "mcpb" / MANIFEST["icon"]).is_file()


class TestStage:
    def test_the_bundle_holds_the_source_and_nothing_personal(self, tmp_path: Path) -> None:
        staged = build_mcpb.stage(ROOT, tmp_path / "bundle")
        files = {path.relative_to(staged).as_posix() for path in staged.rglob("*") if path.is_file()}
        top_level = {name for name in files if "/" not in name}
        assert top_level == {
            "manifest.json",
            "server.py",
            "icon.png",
            "pyproject.toml",
            "uv.lock",
            "README.md",
            "LICENSE",
        }
        assert "src/jobnimbus_mcp/server.py" in files
        assert all(name.startswith("src/jobnimbus_mcp/") for name in files - top_level)
        assert not any(".env" in name or "private" in name or "tests" in name for name in files)
        assert not any("__pycache__" in name for name in files)

    def test_staging_again_starts_clean(self, tmp_path: Path) -> None:
        destination = tmp_path / "bundle"
        build_mcpb.stage(ROOT, destination)
        (destination / "leftover.txt").write_text("old", encoding="utf-8")
        build_mcpb.stage(ROOT, destination)
        assert not (destination / "leftover.txt").exists()

    def test_a_manifest_with_another_version_is_refused(self, tmp_path: Path) -> None:
        root = tmp_path / "project"
        (root / "mcpb").mkdir(parents=True)
        (root / "mcpb" / "manifest.json").write_text(json.dumps({**MANIFEST, "version": "9.9.9"}), encoding="utf-8")
        (root / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.2.0"\n', encoding="utf-8")
        with pytest.raises(SystemExit, match=r"9\.9\.9"):
            build_mcpb.stage(root, tmp_path / "bundle")

    def test_the_project_version_is_read_from_pyproject(self) -> None:
        with (ROOT / "pyproject.toml").open("rb") as handle:
            assert build_mcpb.project_version(ROOT) == tomllib.load(handle)["project"]["version"]
