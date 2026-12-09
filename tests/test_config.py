from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from jobnimbus_mcp import config
from jobnimbus_mcp.config import (
    DEFAULT_NOTE_SUFFIX,
    WRITE_KINDS,
    Settings,
    find_env_file,
    load_settings,
    parse_write_kinds,
    user_env_file,
    validate_values,
)
from jobnimbus_mcp.errors import ConfigError

API_KEY = "secret-key-abc123"


def _write_env(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def load(
    environ: Mapping[str, str] | None = None,
    *,
    tmp_path: Path,
    env_file_text: str | None = None,
    keychain: Callable[[str], str | None] | None = None,
) -> Settings:
    """Load settings with an isolated env file and no Keychain unless a reader is given."""
    env_file = tmp_path / ".env"
    if env_file_text is not None:
        env_file.write_text(env_file_text, encoding="utf-8")
        env_file.chmod(0o600)
    base = {"JOBNIMBUS_API_KEY": API_KEY, "JOBNIMBUS_PROJECT_DIR": str(tmp_path)}
    return load_settings(
        {**base, **(environ or {})},
        env_file=env_file,
        keychain_reader=keychain,
    )


def config_env(folder: Path) -> dict[str, str]:
    """Where the per-user config folder lives: `XDG_CONFIG_HOME` on macOS and Linux, `APPDATA` on Windows."""
    return {"XDG_CONFIG_HOME": str(folder), "APPDATA": str(folder)}


class TestApiKey:
    def test_missing_key_names_the_variable_and_the_env_file(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as caught:
            load_settings({"JOBNIMBUS_PROJECT_DIR": str(tmp_path)}, env_file=tmp_path / ".env", keychain_reader=None)
        assert "JOBNIMBUS_API_KEY" in caught.value.message
        assert str(tmp_path / ".env") in caught.value.message

    def test_missing_key_message_names_the_user_config_file_when_there_is_no_env_file(self, tmp_path: Path) -> None:
        environ = {**config_env(tmp_path / "cfg"), "JOBNIMBUS_PROJECT_DIR": str(tmp_path / "empty")}
        with pytest.raises(ConfigError) as caught:
            load_settings(environ, keychain_reader=None)
        assert str(tmp_path / "cfg" / "jobnimbus-mcp" / ".env") in caught.value.message

    def test_missing_key_message_gives_the_keychain_command_for_the_default_service(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as caught:
            load_settings({"JOBNIMBUS_PROJECT_DIR": str(tmp_path)}, env_file=tmp_path / ".env", keychain_reader=None)
        assert 'security add-generic-password -s jobnimbus-mcp -a "$USER" -w' in caught.value.message
        assert "shell history" in caught.value.message

    def test_missing_key_message_names_the_configured_keychain_service(self, tmp_path: Path) -> None:
        environ = {"JOBNIMBUS_PROJECT_DIR": str(tmp_path), "JOBNIMBUS_KEYCHAIN_SERVICE": "my-service"}
        with pytest.raises(ConfigError) as caught:
            load_settings(environ, env_file=tmp_path / ".env", keychain_reader=lambda _service: None)
        assert "security add-generic-password -s my-service" in caught.value.message
        assert "-s jobnimbus-mcp" not in caught.value.message

    def test_missing_key_message_points_to_set_key_and_the_config_file(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as caught:
            load_settings({"JOBNIMBUS_PROJECT_DIR": str(tmp_path)}, env_file=tmp_path / ".env", keychain_reader=None)
        assert "uvx jobnimbus-mcp-server set-key" in caught.value.message
        assert str(tmp_path / ".env") in caught.value.message
        assert "uv run" not in caught.value.message
        assert "discover" not in caught.value.message

    def test_blank_key_counts_as_missing(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="JOBNIMBUS_API_KEY"):
            load({"JOBNIMBUS_API_KEY": "   "}, tmp_path=tmp_path)

    def test_key_is_stripped(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_API_KEY": f"  {API_KEY}\n"}, tmp_path=tmp_path).api_key == API_KEY

    def test_keychain_is_used_when_key_is_missing(self, tmp_path: Path) -> None:
        services: list[str] = []

        def reader(service: str) -> str | None:
            services.append(service)
            return "keychain-key"

        settings = load_settings(
            {"JOBNIMBUS_PROJECT_DIR": str(tmp_path)}, env_file=tmp_path / ".env", keychain_reader=reader
        )
        assert settings.api_key == "keychain-key"
        assert services == ["jobnimbus-mcp"]

    def test_keychain_service_name_is_configurable(self, tmp_path: Path) -> None:
        services: list[str] = []

        def reader(service: str) -> str | None:
            services.append(service)
            return "keychain-key"

        load_settings(
            {"JOBNIMBUS_PROJECT_DIR": str(tmp_path), "JOBNIMBUS_KEYCHAIN_SERVICE": "my-service"},
            env_file=tmp_path / ".env",
            keychain_reader=reader,
        )
        assert services == ["my-service"]

    def test_keychain_is_not_read_when_the_key_is_present(self, tmp_path: Path) -> None:
        def reader(_service: str) -> str | None:
            raise AssertionError("the Keychain must not be consulted when the key is set")

        assert load({}, tmp_path=tmp_path, keychain=reader).api_key == API_KEY

    @pytest.mark.parametrize("returned", [None, "", "   "])
    def test_empty_keychain_result_still_raises(self, tmp_path: Path, returned: str | None) -> None:
        with pytest.raises(ConfigError, match="JOBNIMBUS_API_KEY is not set"):
            load_settings(
                {"JOBNIMBUS_PROJECT_DIR": str(tmp_path)},
                env_file=tmp_path / ".env",
                keychain_reader=lambda _service: returned,
            )

    def test_api_key_is_not_in_repr(self, tmp_path: Path) -> None:
        settings = load({}, tmp_path=tmp_path)
        assert API_KEY not in repr(settings)
        assert API_KEY not in str(settings)


class TestEnvFilePrecedence:
    def test_env_file_values_are_used(self, tmp_path: Path) -> None:
        text = f"JOBNIMBUS_API_KEY=from-file\nJOBNIMBUS_TIMEZONE=America/Chicago\nJOBNIMBUS_PROJECT_DIR={tmp_path}\n"
        settings = load_settings({}, env_file=_write_env(tmp_path, text), keychain_reader=None)
        assert settings.api_key == "from-file"
        assert settings.timezone.key == "America/Chicago"

    def test_environment_wins_over_env_file(self, tmp_path: Path) -> None:
        text = "JOBNIMBUS_API_KEY=from-file\nJOBNIMBUS_TIMEZONE=America/Chicago\n"
        settings = load(
            {"JOBNIMBUS_API_KEY": "from-environ"},
            tmp_path=tmp_path,
            env_file_text=text,
        )
        assert settings.api_key == "from-environ"
        # Keys only present in the file still apply.
        assert settings.timezone.key == "America/Chicago"

    def test_env_file_can_come_from_jobnimbus_env_file(self, tmp_path: Path) -> None:
        custom = tmp_path / "custom.env"
        custom.write_text("JOBNIMBUS_API_KEY=custom-file-key\n", encoding="utf-8")
        custom.chmod(0o600)
        settings = load_settings(
            {"JOBNIMBUS_ENV_FILE": str(custom), "JOBNIMBUS_PROJECT_DIR": str(tmp_path)}, keychain_reader=None
        )
        assert settings.api_key == "custom-file-key"


class TestWriteKinds:
    def test_writes_are_off_by_default(self, tmp_path: Path) -> None:
        settings = load({}, tmp_path=tmp_path)
        assert settings.write_kinds == frozenset()
        assert not any(settings.allows(kind) for kind in WRITE_KINDS)

    @pytest.mark.parametrize("raw", ["", "  ", "none", "NONE", "false", "FALSE", "no", "off", "0"])
    def test_empty_none_and_false_mean_no_writes(self, tmp_path: Path, raw: str) -> None:
        assert load({"JOBNIMBUS_ALLOW_WRITES": raw}, tmp_path=tmp_path).write_kinds == frozenset()

    @pytest.mark.parametrize("raw", ["true", "TRUE", "yes", "Yes", "1", "on", " true "])
    def test_true_keeps_its_v1_meaning_notes_and_tasks(self, tmp_path: Path, raw: str) -> None:
        assert load({"JOBNIMBUS_ALLOW_WRITES": raw}, tmp_path=tmp_path).write_kinds == {"notes", "tasks"}

    def test_true_logs_a_deprecation_hint_that_names_the_kinds(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="jobnimbus_mcp.config"):
            load({"JOBNIMBUS_ALLOW_WRITES": "true"}, tmp_path=tmp_path)
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(messages) == 1
        assert "deprecated" in messages[0]
        assert "notes,tasks" in messages[0]
        assert "fields, status, files" in messages[0]

    def test_a_list_of_kinds_logs_no_hint(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="jobnimbus_mcp.config"):
            load({"JOBNIMBUS_ALLOW_WRITES": "notes,tasks"}, tmp_path=tmp_path)
        assert caplog.records == []

    def test_a_comma_list_is_parsed_with_spaces_and_case_ignored(self, tmp_path: Path) -> None:
        settings = load({"JOBNIMBUS_ALLOW_WRITES": " Notes , FIELDS ,status"}, tmp_path=tmp_path)
        assert settings.write_kinds == {"notes", "fields", "status"}
        assert settings.allows("fields")
        assert not settings.allows("tasks")
        assert not settings.allows("files")

    def test_a_single_kind(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_ALLOW_WRITES": "files"}, tmp_path=tmp_path).write_kinds == {"files"}

    def test_duplicates_collapse_and_empty_entries_are_skipped(self, tmp_path: Path) -> None:
        settings = load({"JOBNIMBUS_ALLOW_WRITES": "notes,,notes, "}, tmp_path=tmp_path)
        assert settings.write_kinds == {"notes"}

    @pytest.mark.parametrize("raw", ["all", "ALL", " all ", "notes,all"])
    def test_all_means_every_kind(self, tmp_path: Path, raw: str) -> None:
        assert load({"JOBNIMBUS_ALLOW_WRITES": raw}, tmp_path=tmp_path).write_kinds == set(WRITE_KINDS)

    def test_the_kinds_are_the_five_documented_ones(self) -> None:
        assert WRITE_KINDS == ("notes", "tasks", "fields", "status", "files")

    @pytest.mark.parametrize("raw", ["maybe", "2", "note", "notes,delete", "enabled"])
    def test_an_unknown_kind_names_the_variable_and_the_valid_kinds(self, tmp_path: Path, raw: str) -> None:
        with pytest.raises(ConfigError) as caught:
            load({"JOBNIMBUS_ALLOW_WRITES": raw}, tmp_path=tmp_path)
        message = caught.value.message
        assert "JOBNIMBUS_ALLOW_WRITES" in message
        assert "notes, tasks, fields, status, files" in message
        assert "all" in message

    def test_the_unknown_kind_is_quoted_in_the_message(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'delete'"):
            load({"JOBNIMBUS_ALLOW_WRITES": "notes,delete"}, tmp_path=tmp_path)

    def test_none_inside_a_list_is_not_a_kind(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'none'"):
            load({"JOBNIMBUS_ALLOW_WRITES": "notes,none"}, tmp_path=tmp_path)

    def test_parse_write_kinds_treats_unset_as_no_writes(self) -> None:
        assert parse_write_kinds(None) == frozenset()

    def test_the_value_can_come_from_the_env_file(self, tmp_path: Path) -> None:
        settings = load({}, tmp_path=tmp_path, env_file_text="JOBNIMBUS_ALLOW_WRITES=tasks,files\n")
        assert settings.write_kinds == {"tasks", "files"}


class TestExtension:
    def test_default_is_off(self, tmp_path: Path) -> None:
        assert load({}, tmp_path=tmp_path).extension is False

    def test_the_extension_variable_turns_it_on(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_EXTENSION": "true"}, tmp_path=tmp_path).extension is True

    def test_invalid_value_names_the_variable(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="JOBNIMBUS_EXTENSION"):
            load({"JOBNIMBUS_EXTENSION": "maybe"}, tmp_path=tmp_path)


class TestRunAutomations:
    def test_default_is_off(self, tmp_path: Path) -> None:
        assert load({}, tmp_path=tmp_path).run_automations is False

    @pytest.mark.parametrize("raw", ["true", "TRUE", "yes", "1", "on", " true "])
    def test_truthy_values(self, tmp_path: Path, raw: str) -> None:
        assert load({"JOBNIMBUS_RUN_AUTOMATIONS": raw}, tmp_path=tmp_path).run_automations is True

    @pytest.mark.parametrize("raw", ["false", "FALSE", "no", "0", "off", "  "])
    def test_falsy_and_blank_values(self, tmp_path: Path, raw: str) -> None:
        assert load({"JOBNIMBUS_RUN_AUTOMATIONS": raw}, tmp_path=tmp_path).run_automations is False

    @pytest.mark.parametrize("raw", ["maybe", "2", "tru", "enabled"])
    def test_invalid_value_names_the_variable(self, tmp_path: Path, raw: str) -> None:
        with pytest.raises(ConfigError) as caught:
            load({"JOBNIMBUS_RUN_AUTOMATIONS": raw}, tmp_path=tmp_path)
        assert "JOBNIMBUS_RUN_AUTOMATIONS" in caught.value.message
        assert repr(raw) in caught.value.message


class TestWorkflowAndFileSettings:
    def test_defaults(self, tmp_path: Path) -> None:
        settings = load({}, tmp_path=tmp_path)
        assert settings.default_workflow is None
        assert settings.upload_dirs == ()
        assert settings.download_dir is None
        assert settings.max_file_mb == 25
        assert settings.max_file_bytes == 25 * 1024 * 1024

    def test_default_workflow_is_stripped(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_DEFAULT_WORKFLOW": " Roofing "}, tmp_path=tmp_path).default_workflow == "Roofing"

    def test_blank_default_workflow_counts_as_unset(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_DEFAULT_WORKFLOW": "   "}, tmp_path=tmp_path).default_workflow is None

    def test_upload_dirs_split_on_the_path_separator(self, tmp_path: Path) -> None:
        raw = os.pathsep.join([str(tmp_path / "a"), "", f" {tmp_path / 'b'} "])
        settings = load({"JOBNIMBUS_UPLOAD_DIRS": raw}, tmp_path=tmp_path)
        assert settings.upload_dirs == ((tmp_path / "a").resolve(), (tmp_path / "b").resolve())

    def test_upload_dirs_expand_the_home_folder(self, tmp_path: Path) -> None:
        settings = load({"JOBNIMBUS_UPLOAD_DIRS": "~/uploads"}, tmp_path=tmp_path)
        assert settings.upload_dirs == (Path("~/uploads").expanduser().resolve(),)

    def test_blank_upload_dirs_mean_none(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_UPLOAD_DIRS": "  "}, tmp_path=tmp_path).upload_dirs == ()

    def test_download_dir_is_resolved(self, tmp_path: Path) -> None:
        settings = load({"JOBNIMBUS_DOWNLOAD_DIR": str(tmp_path / "out")}, tmp_path=tmp_path)
        assert settings.download_dir == (tmp_path / "out").resolve()

    def test_blank_download_dir_counts_as_unset(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_DOWNLOAD_DIR": " "}, tmp_path=tmp_path).download_dir is None

    def test_max_file_mb_override(self, tmp_path: Path) -> None:
        settings = load({"JOBNIMBUS_MAX_FILE_MB": "5"}, tmp_path=tmp_path)
        assert settings.max_file_mb == 5
        assert settings.max_file_bytes == 5 * 1024 * 1024

    @pytest.mark.parametrize("raw", ["abc", "0", "-5", "2.5"])
    def test_max_file_mb_must_be_a_positive_whole_number(self, tmp_path: Path, raw: str) -> None:
        with pytest.raises(ConfigError, match="JOBNIMBUS_MAX_FILE_MB"):
            load({"JOBNIMBUS_MAX_FILE_MB": raw}, tmp_path=tmp_path)

    def test_field_map_settings_are_gone(self, tmp_path: Path) -> None:
        settings = load({"JOBNIMBUS_FIELD_MAP": "maps/custom.yaml"}, tmp_path=tmp_path)
        assert not hasattr(settings, "field_map_path")
        assert not hasattr(settings, "allow_writes")


class TestTimezone:
    def test_default_is_new_york(self, tmp_path: Path) -> None:
        assert load({}, tmp_path=tmp_path).timezone.key == "America/New_York"

    def test_valid_zone(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_TIMEZONE": "Europe/Madrid"}, tmp_path=tmp_path).timezone.key == "Europe/Madrid"

    @pytest.mark.parametrize("raw", ["Mars/Olympus_Mons", "EST5EDT5", "../etc/passwd"])
    def test_invalid_zone_raises_and_names_the_variable(self, tmp_path: Path, raw: str) -> None:
        with pytest.raises(ConfigError, match="JOBNIMBUS_TIMEZONE"):
            load({"JOBNIMBUS_TIMEZONE": raw}, tmp_path=tmp_path)


class TestActorEmail:
    def test_default_is_none(self, tmp_path: Path) -> None:
        assert load({}, tmp_path=tmp_path).actor_email is None

    def test_email_is_lowercased_and_stripped(self, tmp_path: Path) -> None:
        settings = load({"JOBNIMBUS_ACTOR_EMAIL": "  Alex@Example.COM "}, tmp_path=tmp_path)
        assert settings.actor_email == "alex@example.com"

    @pytest.mark.parametrize("raw", ["alex", "alex@", "@example.com", "alex@example", "a b@example.com"])
    def test_invalid_email_raises(self, tmp_path: Path, raw: str) -> None:
        with pytest.raises(ConfigError, match="JOBNIMBUS_ACTOR_EMAIL"):
            load({"JOBNIMBUS_ACTOR_EMAIL": raw}, tmp_path=tmp_path)


class TestNoteSuffix:
    def test_unset_uses_the_default_suffix(self, tmp_path: Path) -> None:
        assert load({}, tmp_path=tmp_path).note_suffix == DEFAULT_NOTE_SUFFIX

    def test_explicitly_empty_turns_the_suffix_off(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_NOTE_SUFFIX": ""}, tmp_path=tmp_path).note_suffix == ""

    def test_whitespace_only_turns_the_suffix_off(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_NOTE_SUFFIX": "   "}, tmp_path=tmp_path).note_suffix == ""

    def test_custom_suffix_is_stripped(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_NOTE_SUFFIX": " (via bot) "}, tmp_path=tmp_path).note_suffix == "(via bot)"

    def test_empty_value_in_env_file_turns_the_suffix_off(self, tmp_path: Path) -> None:
        settings = load({}, tmp_path=tmp_path, env_file_text="JOBNIMBUS_NOTE_SUFFIX=\n")
        assert settings.note_suffix == ""


class TestPaths:
    def test_project_dir_comes_from_the_variable(self, tmp_path: Path) -> None:
        assert load({}, tmp_path=tmp_path).project_dir == tmp_path.resolve()

    def test_project_dir_falls_back_without_the_variable(self, tmp_path: Path) -> None:
        settings = load_settings({"JOBNIMBUS_API_KEY": API_KEY}, env_file=tmp_path / ".env", keychain_reader=None)
        assert settings.project_dir.is_dir()


class TestEnvFileLookup:
    """Order: JOBNIMBUS_ENV_FILE, the user config file, then `<checkout>/.env` for a source checkout."""

    @staticmethod
    def env_file(directory: Path, key: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ".env"
        path.write_text(f"JOBNIMBUS_API_KEY={key}\n", encoding="utf-8")
        path.chmod(0o600)
        return path

    @pytest.fixture
    def no_checkout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config, "_source_checkout_root", lambda: None)

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows uses APPDATA, not XDG_CONFIG_HOME")
    def test_the_user_config_file_follows_xdg_config_home(self, tmp_path: Path) -> None:
        assert user_env_file({"XDG_CONFIG_HOME": str(tmp_path)}) == tmp_path / "jobnimbus-mcp" / ".env"

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows uses APPDATA, not ~/.config")
    def test_the_user_config_file_defaults_to_dot_config_under_home(self, tmp_path: Path) -> None:
        assert user_env_file({"HOME": str(tmp_path)}) == tmp_path / ".config" / "jobnimbus-mcp" / ".env"

    def test_on_windows_the_user_config_file_is_under_appdata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        assert user_env_file({"APPDATA": str(tmp_path)}) == tmp_path / "jobnimbus-mcp" / ".env"

    def test_on_windows_appdata_defaults_to_the_roaming_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        expected = tmp_path / "AppData" / "Roaming" / "jobnimbus-mcp" / ".env"
        assert user_env_file({"HOME": str(tmp_path)}) == expected

    def test_an_explicit_env_file_wins_over_the_user_file(self, tmp_path: Path, no_checkout: None) -> None:
        explicit = self.env_file(tmp_path / "explicit", "explicit-key")
        self.env_file(tmp_path / "cfg" / "jobnimbus-mcp", "user-key")
        environ = {"JOBNIMBUS_ENV_FILE": str(explicit), **config_env(tmp_path / "cfg")}
        assert find_env_file(environ) == explicit
        assert load_settings(environ, keychain_reader=None).api_key == "explicit-key"

    def test_the_user_file_is_used_when_nothing_is_explicit(self, tmp_path: Path, no_checkout: None) -> None:
        user_file = self.env_file(tmp_path / "cfg" / "jobnimbus-mcp", "user-key")
        environ = {**config_env(tmp_path / "cfg")}
        assert find_env_file(environ) == user_file
        assert load_settings(environ, keychain_reader=None).api_key == "user-key"

    def test_the_user_file_wins_over_the_checkout_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        checkout = tmp_path / "checkout"
        self.env_file(checkout, "checkout-key")
        monkeypatch.setattr(config, "_source_checkout_root", lambda: checkout)
        self.env_file(tmp_path / "cfg" / "jobnimbus-mcp", "user-key")
        environ = {**config_env(tmp_path / "cfg")}
        assert load_settings(environ, keychain_reader=None).api_key == "user-key"

    def test_the_checkout_file_is_the_last_resort_for_a_source_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout_file = self.env_file(checkout, "checkout-key")
        monkeypatch.setattr(config, "_source_checkout_root", lambda: checkout)
        environ = {**config_env(tmp_path / "cfg")}
        assert find_env_file(environ) == checkout_file
        assert load_settings(environ, keychain_reader=None).api_key == "checkout-key"

    def test_a_checkout_file_is_ignored_when_not_running_from_a_checkout(
        self, tmp_path: Path, no_checkout: None
    ) -> None:
        self.env_file(tmp_path / "somewhere", "stray-key")
        environ = {**config_env(tmp_path / "cfg"), "HOME": str(tmp_path / "home")}
        assert find_env_file(environ) is None
        with pytest.raises(ConfigError, match="JOBNIMBUS_API_KEY"):
            load_settings(environ, keychain_reader=None)

    def test_jobnimbus_project_dir_names_the_folder_to_look_in(self, tmp_path: Path, no_checkout: None) -> None:
        project = tmp_path / "project"
        project_file = self.env_file(project, "project-key")
        environ = {"JOBNIMBUS_PROJECT_DIR": str(project), **config_env(tmp_path / "cfg")}
        assert find_env_file(environ) == project_file.resolve()

    def test_an_explicit_env_file_that_does_not_exist_is_an_error(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.env"
        with pytest.raises(ConfigError) as caught:
            load_settings({"JOBNIMBUS_ENV_FILE": str(missing)}, keychain_reader=None)
        assert "JOBNIMBUS_ENV_FILE" in caught.value.message
        assert str(missing) in caught.value.message

    def test_a_blank_explicit_env_file_is_ignored(self, tmp_path: Path, no_checkout: None) -> None:
        user_file = self.env_file(tmp_path / "cfg" / "jobnimbus-mcp", "user-key")
        assert find_env_file({"JOBNIMBUS_ENV_FILE": "  ", **config_env(tmp_path / "cfg")}) == user_file

    def test_real_environment_variables_win_over_the_user_file(self, tmp_path: Path, no_checkout: None) -> None:
        self.env_file(tmp_path / "cfg" / "jobnimbus-mcp", "user-key")
        environ = {**config_env(tmp_path / "cfg"), "JOBNIMBUS_API_KEY": "environment-key"}
        assert load_settings(environ, keychain_reader=None).api_key == "environment-key"

    def test_the_keychain_is_the_last_stop_after_the_file(self, tmp_path: Path, no_checkout: None) -> None:
        empty = tmp_path / "cfg" / "jobnimbus-mcp"
        empty.mkdir(parents=True)
        (empty / ".env").write_text("JOBNIMBUS_TIMEZONE=America/Chicago\n", encoding="utf-8")
        (empty / ".env").chmod(0o600)
        settings = load_settings({**config_env(tmp_path / "cfg")}, keychain_reader=lambda _service: "keychain-key")
        assert settings.api_key == "keychain-key"
        assert settings.timezone.key == "America/Chicago"


class TestOtherValues:
    def test_defaults(self, tmp_path: Path) -> None:
        settings = load({}, tmp_path=tmp_path)
        assert settings.base_url == "https://app.jobnimbus.com/api1"
        assert settings.request_timeout == 20.0
        assert settings.schema_cache_ttl == 900.0
        assert settings.log_level == "INFO"
        assert settings.note_type is None
        assert settings.task_type is None

    def test_base_url_trailing_slash_is_removed(self, tmp_path: Path) -> None:
        assert (
            load({"JOBNIMBUS_BASE_URL": "https://jn.test/api1/"}, tmp_path=tmp_path).base_url == "https://jn.test/api1"
        )

    def test_base_url_needs_a_scheme(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="JOBNIMBUS_BASE_URL"):
            load({"JOBNIMBUS_BASE_URL": "jn.test/api1"}, tmp_path=tmp_path)

    @pytest.mark.parametrize(
        "url",
        [
            "https://app.jobnimbus.com/api1",
            "http://localhost:8080/api1",
            "http://127.0.0.1:9000",
            "http://[::1]:9000/api1",
        ],
    )
    def test_allowed_base_urls(self, tmp_path: Path, url: str) -> None:
        assert load({"JOBNIMBUS_BASE_URL": url}, tmp_path=tmp_path).base_url == url

    @pytest.mark.parametrize(
        "url",
        [
            "http://app.jobnimbus.com/api1",
            "http://example.com",
            "http://localhost.evil.example/api1",
            "http://127.0.0.1.evil.example",
            "ftp://localhost/api1",
            "https:///api1",
            "//app.jobnimbus.com/api1",
        ],
    )
    def test_cleartext_or_malformed_base_urls_are_refused(self, tmp_path: Path, url: str) -> None:
        with pytest.raises(ConfigError) as caught:
            load({"JOBNIMBUS_BASE_URL": url}, tmp_path=tmp_path)
        assert "JOBNIMBUS_BASE_URL must start with https://" in caught.value.message
        assert "localhost" in caught.value.message

    @pytest.mark.parametrize("raw", ["abc", "0", "-5"])
    def test_timeout_must_be_a_positive_number(self, tmp_path: Path, raw: str) -> None:
        with pytest.raises(ConfigError, match="JOBNIMBUS_TIMEOUT_SECONDS"):
            load({"JOBNIMBUS_TIMEOUT_SECONDS": raw}, tmp_path=tmp_path)

    def test_numeric_overrides(self, tmp_path: Path) -> None:
        settings = load(
            {"JOBNIMBUS_TIMEOUT_SECONDS": "7.5", "JOBNIMBUS_SCHEMA_TTL_SECONDS": "60"},
            tmp_path=tmp_path,
        )
        assert settings.request_timeout == 7.5
        assert settings.schema_cache_ttl == 60.0

    def test_log_level_is_uppercased_and_validated(self, tmp_path: Path) -> None:
        assert load({"JOBNIMBUS_LOG_LEVEL": "debug"}, tmp_path=tmp_path).log_level == "DEBUG"
        with pytest.raises(ConfigError, match="JOBNIMBUS_LOG_LEVEL"):
            load({"JOBNIMBUS_LOG_LEVEL": "loud"}, tmp_path=tmp_path)

    def test_note_and_task_types_are_stripped(self, tmp_path: Path) -> None:
        settings = load({"JOBNIMBUS_NOTE_TYPE": " Note ", "JOBNIMBUS_TASK_TYPE": "Follow Up"}, tmp_path=tmp_path)
        assert settings.note_type == "Note"
        assert settings.task_type == "Follow Up"


@pytest.mark.skipif(os.name != "posix", reason="file permission bits are POSIX-only")
class TestEnvFilePermissions:
    def test_world_readable_env_file_logs_a_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        env_file = _write_env(tmp_path, f"JOBNIMBUS_API_KEY={API_KEY}\n", mode=0o644)
        with caplog.at_level(logging.WARNING, logger="jobnimbus_mcp.config"):
            load_settings({"JOBNIMBUS_PROJECT_DIR": str(tmp_path)}, env_file=env_file, keychain_reader=None)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "chmod 600" in warnings[0].getMessage()
        assert API_KEY not in warnings[0].getMessage()

    def test_private_env_file_logs_nothing(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        env_file = _write_env(tmp_path, f"JOBNIMBUS_API_KEY={API_KEY}\n", mode=0o600)
        with caplog.at_level(logging.WARNING, logger="jobnimbus_mcp.config"):
            load_settings({"JOBNIMBUS_PROJECT_DIR": str(tmp_path)}, env_file=env_file, keychain_reader=None)
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    def test_missing_env_file_logs_nothing(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="jobnimbus_mcp.config"):
            load({}, tmp_path=tmp_path)
        assert caplog.records == []


class TestValidateValues:
    """`configure` checks what it is about to write with the rules `load_settings` applies at start-up."""

    def test_valid_values_load_without_an_api_key(self) -> None:
        settings = validate_values({"JOBNIMBUS_ALLOW_WRITES": "notes,fields", "JOBNIMBUS_TIMEZONE": "America/Denver"})
        assert settings.write_kinds == {"notes", "fields"}
        assert settings.timezone.key == "America/Denver"

    def test_no_values_at_all_is_valid(self) -> None:
        assert validate_values({}).write_kinds == frozenset()

    def test_the_stand_in_key_is_not_used_when_a_real_one_is_given(self) -> None:
        assert validate_values({"JOBNIMBUS_API_KEY": "real"}).api_key == "real"

    def test_a_blank_key_gets_the_stand_in_instead_of_failing(self) -> None:
        assert validate_values({"JOBNIMBUS_API_KEY": "  "}).api_key == "placeholder"

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("JOBNIMBUS_ALLOW_WRITES", "bogus"),
            ("JOBNIMBUS_TIMEZONE", "Mars/Olympus"),
            ("JOBNIMBUS_ACTOR_EMAIL", "nope"),
            ("JOBNIMBUS_RUN_AUTOMATIONS", "maybe"),
            ("JOBNIMBUS_MAX_FILE_MB", "0"),
        ],
    )
    def test_invalid_values_name_the_setting(self, name: str, value: str) -> None:
        with pytest.raises(ConfigError, match=name):
            validate_values({name: value})

    def test_the_real_environment_is_never_consulted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("JOBNIMBUS_TIMEZONE", "Not/AZone")
        monkeypatch.setenv("JOBNIMBUS_ALLOW_WRITES", "bogus")
        assert validate_values({}).timezone.key == "America/New_York"

    def test_no_env_file_is_read(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bad = tmp_path / ".env"
        bad.write_text("JOBNIMBUS_TIMEZONE=Not/AZone\n", encoding="utf-8")
        monkeypatch.setenv("JOBNIMBUS_ENV_FILE", str(bad))
        assert validate_values({}).timezone.key == "America/New_York"
