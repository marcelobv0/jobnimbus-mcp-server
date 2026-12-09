from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from jobnimbus_mcp.config import WRITE_KINDS, load_settings, user_env_file
from jobnimbus_mcp.configure import RESTART_HINT, ConfigureRequest, api_key_source, run_configure
from jobnimbus_mcp.errors import ConfigError
from jobnimbus_mcp.userconfig import env_values

SECRET = "sk-test-do-not-print-0123456789"


class Emitted:
    """Collects what run_configure prints."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text: str) -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    @property
    def shown(self) -> dict[str, str]:
        """The `--show` rows as label to value."""
        rows = (line.strip().split(":", 1) for line in self.text.splitlines() if line.startswith("  ") and ":" in line)
        return {label: value.strip() for label, value in rows if value}


@pytest.fixture
def emitted() -> Emitted:
    return Emitted()


@pytest.fixture
def config_file(home_env: dict[str, str]) -> Path:
    return user_env_file(home_env)


def configure(env: dict[str, str], emitted: Emitted, **flags: object) -> int:
    return run_configure(ConfigureRequest(**flags), environ=env, emit=emitted, keychain_reader=lambda _s: None)  # type: ignore[arg-type]


def stored(path: Path) -> dict[str, str]:
    return env_values(path.read_text(encoding="utf-8"))


class TestCreateAndUpdate:
    def test_creates_the_user_config_file_with_the_settings(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        assert not config_file.exists()
        code = configure(
            home_env, emitted, actor_email=" Alex@Example.com ", writes="notes,tasks", timezone="America/Chicago"
        )
        assert code == 0
        assert stored(config_file) == {
            "JOBNIMBUS_ACTOR_EMAIL": "Alex@Example.com",
            "JOBNIMBUS_ALLOW_WRITES": "notes,tasks",
            "JOBNIMBUS_TIMEZONE": "America/Chicago",
        }
        assert config_file.read_text(encoding="utf-8").startswith("# Settings for jobnimbus-mcp-server.")

    @pytest.mark.skipif(os.name != "posix", reason="file modes only apply on POSIX systems")
    def test_the_file_is_readable_by_the_owner_only(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, writes="notes")
        assert stat.S_IMODE(config_file.stat().st_mode) == 0o600

    @pytest.mark.skipif(os.name != "posix", reason="file modes only apply on POSIX systems")
    def test_an_existing_loose_file_is_tightened(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        config_file.parent.mkdir(parents=True)
        config_file.write_text("JOBNIMBUS_TIMEZONE=America/Denver\n", encoding="utf-8")
        config_file.chmod(0o644)
        configure(home_env, emitted, writes="notes")
        assert stat.S_IMODE(config_file.stat().st_mode) == 0o600

    def test_updating_changes_only_the_flags_given(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, actor_email="alex@example.com", writes="notes", timezone="America/Denver")
        configure(home_env, emitted, timezone="America/Chicago")
        assert stored(config_file) == {
            "JOBNIMBUS_ACTOR_EMAIL": "alex@example.com",
            "JOBNIMBUS_ALLOW_WRITES": "notes",
            "JOBNIMBUS_TIMEZONE": "America/Chicago",
        }

    def test_comments_unknown_keys_and_the_api_key_survive(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        config_file.parent.mkdir(parents=True)
        config_file.write_text(
            "# my own notes\n"
            f"JOBNIMBUS_API_KEY={SECRET}\n"
            "\n"
            "# the office is in Denver\n"
            "JOBNIMBUS_TIMEZONE=America/Denver\n"
            "SOME_FUTURE_SETTING=on\n",
            encoding="utf-8",
        )
        configure(home_env, emitted, timezone="America/Chicago", writes="notes,tasks")
        text = config_file.read_text(encoding="utf-8")
        assert text.startswith("# my own notes\n")
        assert "# the office is in Denver\n" in text
        assert "SOME_FUTURE_SETTING=on\n" in text
        assert stored(config_file)["JOBNIMBUS_API_KEY"] == SECRET
        assert stored(config_file)["JOBNIMBUS_TIMEZONE"] == "America/Chicago"
        assert stored(config_file)["JOBNIMBUS_ALLOW_WRITES"] == "notes,tasks"

    def test_the_written_file_loads_with_load_settings(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(
            home_env,
            emitted,
            actor_email="alex@example.com",
            writes="notes,tasks",
            run_automations=True,
            timezone="America/Chicago",
            note_suffix="(logged via Claude)",
            note_type="Note",
            task_type="Follow Up",
            default_workflow="Roofing",
        )
        settings = load_settings({**home_env, "JOBNIMBUS_API_KEY": "k"}, keychain_reader=None)
        assert settings.actor_email == "alex@example.com"
        assert settings.write_kinds == {"notes", "tasks"}
        assert settings.run_automations is True
        assert settings.timezone.key == "America/Chicago"
        assert settings.note_suffix == "(logged via Claude)"
        assert (settings.note_type, settings.task_type, settings.default_workflow) == ("Note", "Follow Up", "Roofing")

    def test_prints_what_changed_and_the_restart_hint(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, writes="notes", timezone="America/Chicago")
        assert f"Updated {config_file}:" in emitted.text
        assert "JOBNIMBUS_ALLOW_WRITES = notes" in emitted.text
        assert emitted.lines[-1] == RESTART_HINT
        assert RESTART_HINT == "Restart Claude Desktop or reconnect the server (/mcp in Claude Code) to apply."

    def test_jobnimbus_env_file_names_the_file_to_write(
        self, home_env: dict[str, str], tmp_path: Path, emitted: Emitted
    ) -> None:
        target = tmp_path / "custom" / "settings.env"
        configure({**home_env, "JOBNIMBUS_ENV_FILE": str(target)}, emitted, writes="all")
        assert stored(target) == {"JOBNIMBUS_ALLOW_WRITES": "all"}
        assert not user_env_file(home_env).exists()

    def test_a_note_says_when_a_real_environment_variable_overrides_the_change(
        self, home_env: dict[str, str], emitted: Emitted
    ) -> None:
        configure({**home_env, "JOBNIMBUS_ALLOW_WRITES": "none"}, emitted, writes="notes")
        assert "environment variable JOBNIMBUS_ALLOW_WRITES is set, and it overrides this file" in emitted.text

    def test_a_checkout_env_file_keeps_its_settings_and_gets_the_change(
        self, home_env: dict[str, str], tmp_path: Path, emitted: Emitted
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        env_file = checkout / ".env"
        env_file.write_text(
            f"# mine\nJOBNIMBUS_API_KEY={SECRET}\n"
            "JOBNIMBUS_ACTOR_EMAIL=alex@example.com\nJOBNIMBUS_ALLOW_WRITES=notes\n",
            encoding="utf-8",
        )
        env = {**home_env, "JOBNIMBUS_PROJECT_DIR": str(checkout)}

        configure(env, emitted, writes="notes,fields", show=True)

        assert env_file.read_text(encoding="utf-8").startswith("# mine\n")
        assert stored(env_file) == {
            "JOBNIMBUS_API_KEY": SECRET,
            "JOBNIMBUS_ACTOR_EMAIL": "alex@example.com",
            "JOBNIMBUS_ALLOW_WRITES": "notes,fields",
        }
        assert not user_env_file(env).exists()
        assert f"Updated {env_file.resolve()}:" in emitted.text
        assert emitted.shown["API key"] == "set (config file)"
        assert emitted.shown["Actor email"] == "alex@example.com"
        assert SECRET not in emitted.text

    def test_an_existing_user_file_is_changed_and_the_checkout_file_is_left_alone(
        self, home_env: dict[str, str], config_file: Path, tmp_path: Path, emitted: Emitted
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / ".env").write_text("JOBNIMBUS_ALLOW_WRITES=notes\n", encoding="utf-8")
        env = {**home_env, "JOBNIMBUS_PROJECT_DIR": str(checkout)}
        config_file.parent.mkdir(parents=True)
        config_file.write_text("JOBNIMBUS_ALLOW_WRITES=tasks\n", encoding="utf-8")

        configure(env, emitted, writes="status")

        assert stored(config_file) == {"JOBNIMBUS_ALLOW_WRITES": "status"}
        assert (checkout / ".env").read_text(encoding="utf-8") == "JOBNIMBUS_ALLOW_WRITES=notes\n"


class TestWritesSemantics:
    def test_writes_replaces_the_previous_list(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, writes="notes,tasks,fields")
        configure(home_env, emitted, writes="status")
        assert stored(config_file)["JOBNIMBUS_ALLOW_WRITES"] == "status"

    @pytest.mark.parametrize(
        ("raw", "written"),
        [
            ("tasks,notes", "notes,tasks"),
            (" Files , FIELDS ", "fields,files"),
            ("all", "all"),
            ("ALL", "all"),
            ("notes,tasks,fields,status,files", "all"),
            ("none", "none"),
            ("", "none"),
            ("false", "none"),
            ("true", "notes,tasks"),
        ],
    )
    def test_the_list_is_written_in_a_canonical_form(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted, raw: str, written: str
    ) -> None:
        configure(home_env, emitted, writes=raw)
        assert stored(config_file)["JOBNIMBUS_ALLOW_WRITES"] == written

    def test_writes_none_turns_every_write_off(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, writes="all")
        configure(home_env, emitted, writes="none")
        settings = load_settings({**home_env, "JOBNIMBUS_API_KEY": "k"}, keychain_reader=None)
        assert settings.write_kinds == frozenset()

    def test_every_documented_kind_is_accepted(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        for kind in WRITE_KINDS:
            configure(home_env, emitted, writes=kind)
            assert stored(config_file)["JOBNIMBUS_ALLOW_WRITES"] == kind

    def test_automations_flag_writes_true_or_false(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, run_automations=True)
        assert stored(config_file)["JOBNIMBUS_RUN_AUTOMATIONS"] == "true"
        configure(home_env, emitted, run_automations=False)
        assert stored(config_file)["JOBNIMBUS_RUN_AUTOMATIONS"] == "false"


class TestFolders:
    def test_upload_dirs_replace_the_previous_folders(
        self, home_env: dict[str, str], config_file: Path, tmp_path: Path, emitted: Emitted
    ) -> None:
        first, second, third = (tmp_path / name for name in ("one", "two", "three"))
        for folder in (first, second, third):
            folder.mkdir()
        configure(home_env, emitted, upload_dirs=(str(first), str(second)))
        configure(home_env, emitted, upload_dirs=(str(third),))
        assert stored(config_file)["JOBNIMBUS_UPLOAD_DIRS"] == str(third.resolve())

    def test_repeated_upload_dirs_are_joined_with_the_path_separator(
        self, home_env: dict[str, str], config_file: Path, tmp_path: Path, emitted: Emitted
    ) -> None:
        first, second = tmp_path / "one", tmp_path / "two"
        configure(home_env, emitted, upload_dirs=(str(first), str(second)))
        assert stored(config_file)["JOBNIMBUS_UPLOAD_DIRS"] == os.pathsep.join(
            [str(first.resolve()), str(second.resolve())]
        )
        settings = load_settings({**home_env, "JOBNIMBUS_API_KEY": "k"}, keychain_reader=None)
        assert settings.upload_dirs == (first.resolve(), second.resolve())

    def test_the_home_folder_is_expanded_in_every_path(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        home = Path(home_env["HOME"]).resolve()
        configure(home_env, emitted, upload_dirs=("~/Uploads", "~/More Uploads"), download_dir="~/Downloads/JobNimbus")
        values = stored(config_file)
        assert values["JOBNIMBUS_UPLOAD_DIRS"] == os.pathsep.join([str(home / "Uploads"), str(home / "More Uploads")])
        assert values["JOBNIMBUS_DOWNLOAD_DIR"] == str(home / "Downloads" / "JobNimbus")
        assert "~" not in config_file.read_text(encoding="utf-8").replace("# ", "")

    def test_a_folder_with_spaces_survives_the_round_trip(
        self, home_env: dict[str, str], config_file: Path, tmp_path: Path, emitted: Emitted
    ) -> None:
        folder = tmp_path / "Job Nimbus Uploads"
        configure(home_env, emitted, upload_dirs=(str(folder),), download_dir=str(folder / "Saved"))
        settings = load_settings({**home_env, "JOBNIMBUS_API_KEY": "k"}, keychain_reader=None)
        assert settings.upload_dirs == (folder.resolve(),)
        assert settings.download_dir == (folder / "Saved").resolve()

    def test_a_blank_folder_clears_the_setting(
        self, home_env: dict[str, str], config_file: Path, tmp_path: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, upload_dirs=(str(tmp_path),), download_dir=str(tmp_path))
        configure(home_env, emitted, upload_dirs=("",), download_dir="")
        settings = load_settings({**home_env, "JOBNIMBUS_API_KEY": "k"}, keychain_reader=None)
        assert settings.upload_dirs == ()
        assert settings.download_dir is None

    def test_a_folder_that_does_not_exist_gets_a_note_but_is_accepted(
        self, home_env: dict[str, str], config_file: Path, tmp_path: Path, emitted: Emitted
    ) -> None:
        missing = tmp_path / "later"
        configure(home_env, emitted, upload_dirs=(str(missing),), download_dir=str(tmp_path / "saved"))
        assert f"the upload folder {missing.resolve()} doesn't exist yet" in emitted.text
        assert "the download folder" in emitted.text
        assert "JOBNIMBUS_UPLOAD_DIRS" in stored(config_file)

    @pytest.mark.skipif(os.pathsep == ";", reason="a semicolon is allowed in Windows paths")
    def test_a_folder_name_with_the_path_separator_is_refused(
        self, home_env: dict[str, str], config_file: Path, tmp_path: Path, emitted: Emitted
    ) -> None:
        with pytest.raises(ConfigError, match="--upload-dir can't hold a folder"):
            configure(home_env, emitted, upload_dirs=(str(tmp_path / "a:b"),))
        assert not config_file.exists()


class TestTextSettings:
    def test_a_note_suffix_with_spaces_and_parentheses_round_trips(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, note_suffix="(sent via Claude - ask Alex)")
        settings = load_settings({**home_env, "JOBNIMBUS_API_KEY": "k"}, keychain_reader=None)
        assert settings.note_suffix == "(sent via Claude - ask Alex)"

    def test_an_empty_note_suffix_turns_it_off(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, note_suffix="(logged via Claude)")
        configure(home_env, emitted, note_suffix="")
        settings = load_settings({**home_env, "JOBNIMBUS_API_KEY": "k"}, keychain_reader=None)
        assert settings.note_suffix == ""
        assert "JOBNIMBUS_NOTE_SUFFIX = (off)" in emitted.text

    def test_blank_values_clear_the_other_text_settings(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(
            home_env,
            emitted,
            actor_email="alex@example.com",
            note_type="Note",
            task_type="Follow Up",
            default_workflow="Roofing",
        )
        configure(home_env, emitted, actor_email="", note_type="", task_type="", default_workflow="")
        settings = load_settings({**home_env, "JOBNIMBUS_API_KEY": "k"}, keychain_reader=None)
        assert (settings.actor_email, settings.note_type, settings.task_type, settings.default_workflow) == (
            None,
            None,
            None,
            None,
        )
        assert "JOBNIMBUS_NOTE_TYPE = (not set)" in emitted.text


class TestInvalidValues:
    @pytest.mark.parametrize(
        ("flags", "message"),
        [
            ({"writes": "notes,delete"}, "JOBNIMBUS_ALLOW_WRITES doesn't know 'delete'"),
            ({"timezone": "Mars/Olympus"}, "JOBNIMBUS_TIMEZONE 'Mars/Olympus' is not an IANA time zone"),
            ({"actor_email": "not-an-email"}, "JOBNIMBUS_ACTOR_EMAIL must be an email address"),
            ({"note_suffix": "line one\nline two"}, "JOBNIMBUS_NOTE_SUFFIX can't contain a line break"),
            ({"note_type": "x${HOME}"}, r"JOBNIMBUS_NOTE_TYPE can't contain '\$\{'"),
        ],
    )
    def test_invalid_values_are_rejected_and_nothing_is_written(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted, flags: dict[str, object], message: str
    ) -> None:
        with pytest.raises(ConfigError, match=message):
            configure(home_env, emitted, **flags)
        assert not config_file.exists()
        assert emitted.lines == []

    def test_a_rejected_value_leaves_an_existing_file_untouched(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, timezone="America/Denver")
        before = config_file.read_text(encoding="utf-8")
        with pytest.raises(ConfigError):
            configure(home_env, emitted, timezone="America/Chicago", writes="bogus")
        assert config_file.read_text(encoding="utf-8") == before

    def test_the_whole_file_is_validated_so_a_broken_setting_elsewhere_is_named(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        config_file.parent.mkdir(parents=True)
        config_file.write_text("JOBNIMBUS_TIMEOUT_SECONDS=abc\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="JOBNIMBUS_TIMEOUT_SECONDS"):
            configure(home_env, emitted, writes="notes")
        assert config_file.read_text(encoding="utf-8") == "JOBNIMBUS_TIMEOUT_SECONDS=abc\n"

    def test_calling_with_nothing_to_change_is_an_error_that_points_to_show(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        with pytest.raises(ConfigError, match=r"Nothing to change.*--show"):
            configure(home_env, emitted)
        assert not config_file.exists()


class TestShow:
    def test_show_lists_the_settings_and_never_the_key_from_the_config_file(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        config_file.parent.mkdir(parents=True)
        config_file.write_text(f"JOBNIMBUS_API_KEY={SECRET}\nJOBNIMBUS_ALLOW_WRITES=notes,tasks\n", encoding="utf-8")
        assert configure(home_env, emitted, show=True) == 0
        assert SECRET not in emitted.text
        assert "API key:" in emitted.text
        assert "set (config file)" in emitted.text
        assert emitted.shown["Writes allowed"] == "notes, tasks"
        assert f"Config file: {config_file}" in emitted.text

    def test_show_never_prints_a_key_from_the_environment(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        assert configure({**home_env, "JOBNIMBUS_API_KEY": SECRET}, emitted, show=True) == 0
        assert SECRET not in emitted.text
        assert "set (environment variable)" in emitted.text

    def test_show_says_keychain_without_reading_out_the_key(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        code = run_configure(
            ConfigureRequest(show=True), environ=home_env, emit=emitted, keychain_reader=lambda _service: SECRET
        )
        assert code == 0
        assert SECRET not in emitted.text
        assert "set (Keychain)" in emitted.text

    def test_show_uses_the_configured_keychain_service(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        asked: list[str] = []

        def reader(service: str) -> str | None:
            asked.append(service)
            return None

        run_configure(
            ConfigureRequest(show=True),
            environ={**home_env, "JOBNIMBUS_KEYCHAIN_SERVICE": "my-service"},
            emit=emitted,
            keychain_reader=reader,
        )
        assert asked == ["my-service"]

    def test_show_without_a_key_points_to_set_key(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, show=True)
        assert "not set (run: uvx jobnimbus-mcp-server set-key)" in emitted.text

    def test_show_on_a_fresh_machine_prints_the_defaults(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, show=True)
        assert "(not created yet)" in emitted.text
        assert emitted.shown["Writes allowed"] == "none (read-only)"
        assert emitted.shown["Run automations"] == "no"
        assert emitted.shown["Time zone"] == "America/New_York"
        assert emitted.shown["Note suffix"] == "(logged via Claude)"
        assert emitted.shown["Upload folders"] == "(none: file uploads are refused)"
        assert emitted.shown["Max file size"] == "25 MB"
        assert RESTART_HINT not in emitted.text

    def test_show_after_a_change_applies_it_first_and_reports_the_new_values(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        configure(home_env, emitted, writes="fields", note_suffix="", show=True)
        assert emitted.shown["Writes allowed"] == "fields"
        assert emitted.shown["Note suffix"] == "(off)"
        assert emitted.text.index(RESTART_HINT) < emitted.text.index("Config file:")

    def test_show_reports_an_invalid_existing_setting(
        self, home_env: dict[str, str], config_file: Path, emitted: Emitted
    ) -> None:
        config_file.parent.mkdir(parents=True)
        config_file.write_text("JOBNIMBUS_TIMEZONE=Nowhere/Land\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="JOBNIMBUS_TIMEZONE"):
            configure(home_env, emitted, show=True)

    def test_show_names_the_checkout_file_the_server_reads(
        self, home_env: dict[str, str], tmp_path: Path, emitted: Emitted
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / ".env").write_text("JOBNIMBUS_ALLOW_WRITES=notes\n", encoding="utf-8")
        configure({**home_env, "JOBNIMBUS_PROJECT_DIR": str(checkout)}, emitted, show=True)
        assert f"Config file: {checkout.resolve() / '.env'}" in emitted.text
        assert emitted.shown["Writes allowed"] == "notes"


class TestApiKeySource:
    def reader(self, key: str | None) -> Callable[[str], str | None]:
        return lambda _service: key

    def test_the_environment_wins(self) -> None:
        source = api_key_source(
            {"JOBNIMBUS_API_KEY": "from-file"}, environ={"JOBNIMBUS_API_KEY": "x"}, keychain_reader=self.reader("kc")
        )
        assert source == "environment variable"

    def test_the_file_comes_before_the_keychain(self) -> None:
        source = api_key_source({"JOBNIMBUS_API_KEY": "from-file"}, environ={}, keychain_reader=self.reader("kc"))
        assert source == "config file"

    def test_a_blank_file_value_falls_through_to_the_keychain(self) -> None:
        source = api_key_source({"JOBNIMBUS_API_KEY": "  "}, environ={}, keychain_reader=self.reader("kc"))
        assert source == "Keychain"

    def test_no_key_anywhere(self) -> None:
        assert api_key_source({}, environ={}, keychain_reader=self.reader(None)) is None
        assert api_key_source({}, environ={}, keychain_reader=self.reader("  ")) is None


class TestRequestUpdates:
    def test_an_empty_request_changes_nothing(self) -> None:
        assert ConfigureRequest().updates() == {}

    def test_only_the_flags_given_appear(self) -> None:
        assert ConfigureRequest(timezone="America/Chicago", run_automations=False).updates() == {
            "JOBNIMBUS_TIMEZONE": "America/Chicago",
            "JOBNIMBUS_RUN_AUTOMATIONS": "false",
        }

    def test_values_are_stripped(self) -> None:
        updates = ConfigureRequest(note_type="  Note  ", default_workflow=" Roofing ").updates()
        assert updates == {"JOBNIMBUS_NOTE_TYPE": "Note", "JOBNIMBUS_DEFAULT_WORKFLOW": "Roofing"}
