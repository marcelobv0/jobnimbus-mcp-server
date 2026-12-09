from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from jobnimbus_mcp.config import user_env_file
from jobnimbus_mcp.errors import ConfigError
from jobnimbus_mcp.userconfig import (
    FILE_HEADER,
    effective_env,
    env_values,
    read_env_text,
    render_value,
    update_env_text,
    writable_env_file,
    write_private_file,
)

posix_only = pytest.mark.skipif(os.name != "posix", reason="file modes only apply on POSIX systems")


class TestRenderValue:
    @pytest.mark.parametrize(
        "value", ["notes,tasks", "America/New_York", "alex@example.com", "true", "/Users/jane/Docs"]
    )
    def test_plain_values_stay_bare(self, value: str) -> None:
        assert render_value("K", value) == value

    def test_an_empty_value_is_written_as_empty_quotes(self) -> None:
        assert render_value("K", "") == '""'

    def test_spaces_and_parentheses_are_quoted(self) -> None:
        assert render_value("K", "(logged via Claude)") == '"(logged via Claude)"'

    @pytest.mark.parametrize(
        "value",
        [
            "(logged via Claude)",
            'say "hi" now',
            "C:\\new\\tmp",
            "C:\\Users\\jane\\Documents\\JobNimbus Uploads",
            "it's fine",
            "a # not a comment",
            "cost $5",
            "",
            "back\\slash at end\\",
        ],
    )
    def test_values_read_back_exactly_as_written(self, value: str) -> None:
        text = f"K={render_value('K', value)}\n"
        assert env_values(text) == {"K": value}

    @pytest.mark.parametrize("value", ["a\nb", "a\rb"])
    def test_line_breaks_are_refused(self, value: str) -> None:
        with pytest.raises(ConfigError, match="K can't contain a line break"):
            render_value("K", value)

    def test_a_variable_reference_is_refused_because_the_loader_would_expand_it(self) -> None:
        with pytest.raises(ConfigError, match=r"K can't contain '\$\{'"):
            render_value("K", "x${HOME}y")


class TestUpdateEnvText:
    def test_replaces_a_value_in_place_and_keeps_everything_else(self) -> None:
        text = "# my notes\nJOBNIMBUS_TIMEZONE=America/Chicago\n\n# keep me\nOTHER=1\n"
        updated = update_env_text(text, {"JOBNIMBUS_TIMEZONE": "America/Denver"})
        assert updated == "# my notes\nJOBNIMBUS_TIMEZONE=America/Denver\n\n# keep me\nOTHER=1\n"

    def test_unknown_keys_and_comments_survive_an_update_of_another_key(self) -> None:
        text = "# header\nFUTURE_SETTING=on\nJOBNIMBUS_ALLOW_WRITES=notes\n# trailing comment\n"
        updated = update_env_text(text, {"JOBNIMBUS_ALLOW_WRITES": "all"})
        assert "FUTURE_SETTING=on\n" in updated
        assert updated.startswith("# header\n")
        assert updated.endswith("# trailing comment\n")
        assert env_values(updated)["JOBNIMBUS_ALLOW_WRITES"] == "all"

    def test_new_keys_are_appended_after_a_blank_line(self) -> None:
        updated = update_env_text("# header\nA=1\n", {"B": "2", "C": "3"})
        assert updated == "# header\nA=1\n\nB=2\nC=3\n"

    def test_a_file_without_a_final_newline_gets_one(self) -> None:
        assert update_env_text("A=1", {"B": "2"}) == "A=1\n\nB=2\n"

    def test_an_existing_blank_line_is_not_doubled(self) -> None:
        assert update_env_text("A=1\n\n", {"B": "2"}) == "A=1\n\nB=2\n"

    def test_an_empty_file_just_gets_the_values(self) -> None:
        assert update_env_text("", {"B": "2"}) == "B=2\n"

    def test_a_commented_out_line_is_not_an_assignment(self) -> None:
        updated = update_env_text("# JOBNIMBUS_TIMEZONE=America/Chicago\n", {"JOBNIMBUS_TIMEZONE": "America/Denver"})
        assert updated.startswith("# JOBNIMBUS_TIMEZONE=America/Chicago\n")
        assert env_values(updated) == {"JOBNIMBUS_TIMEZONE": "America/Denver"}

    def test_a_repeated_assignment_collapses_to_one_line(self) -> None:
        updated = update_env_text("K=old\nX=1\nK=older\n", {"K": "new"})
        assert updated == "K=new\nX=1\n"

    def test_export_and_spaced_assignments_are_replaced(self) -> None:
        updated = update_env_text("export A=1\n  B = 2\n", {"A": "x", "B": "y"})
        assert updated == "A=x\nB=y\n"

    def test_a_quoted_value_that_spans_lines_is_replaced_whole(self) -> None:
        text = 'A="first\nsecond\nthird"\nB=keep\n'
        assert update_env_text(text, {"A": "one"}) == "A=one\nB=keep\n"

    def test_an_escaped_quote_does_not_end_a_multi_line_value_early(self) -> None:
        text = 'A="first \\" still\nsecond"\nB=keep\n'
        assert update_env_text(text, {"A": "one"}) == "A=one\nB=keep\n"

    def test_a_single_line_quoted_value_with_a_trailing_comment_is_one_line(self) -> None:
        assert update_env_text('A="x" # note\nB=2\n', {"A": "y"}) == "A=y\nB=2\n"

    def test_an_unterminated_quote_replaces_only_its_own_line(self) -> None:
        assert update_env_text('A="oops\nB=2\n', {"A": "y"}) == "A=y\nB=2\n"

    def test_the_result_loads_to_the_values_that_were_set(self) -> None:
        updates = {"S": "(logged via Claude)", "P": "C:\\new\\folder", "E": ""}
        assert env_values(update_env_text("# c\n", updates)) == updates

    def test_invalid_values_are_refused_before_anything_is_returned(self) -> None:
        with pytest.raises(ConfigError):
            update_env_text("A=1\n", {"A": "x${y}"})


class TestWritePrivateFile:
    @posix_only
    def test_creates_the_file_readable_by_the_owner_only(self, tmp_path: Path) -> None:
        path = tmp_path / "cfg" / "jobnimbus-mcp" / ".env"
        write_private_file(path, "A=1\n")
        assert path.read_text(encoding="utf-8") == "A=1\n"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    @posix_only
    def test_a_new_config_folder_is_private_too(self, tmp_path: Path) -> None:
        write_private_file(tmp_path / "cfg" / ".env", "A=1\n")
        assert stat.S_IMODE((tmp_path / "cfg").stat().st_mode) == 0o700

    @posix_only
    def test_an_existing_loose_file_is_tightened(self, tmp_path: Path) -> None:
        path = tmp_path / ".env"
        path.write_text("old", encoding="utf-8")
        path.chmod(0o644)
        write_private_file(path, "new")
        assert path.read_text(encoding="utf-8") == "new"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_no_temporary_file_is_left_behind(self, tmp_path: Path) -> None:
        write_private_file(tmp_path / ".env", "A=1\n")
        assert [p.name for p in tmp_path.iterdir()] == [".env"]

    def test_a_failed_replace_keeps_the_old_file_and_removes_the_temporary_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / ".env"
        path.write_text("old", encoding="utf-8")

        def fail(_self: Path, _target: object) -> Path:
            raise OSError("disk on fire")

        monkeypatch.setattr(Path, "replace", fail)
        with pytest.raises(OSError, match="disk on fire"):
            write_private_file(path, "new")
        assert path.read_text(encoding="utf-8") == "old"
        assert [p.name for p in tmp_path.iterdir()] == [".env"]

    def test_text_is_written_without_newline_translation(self, tmp_path: Path) -> None:
        path = tmp_path / ".env"
        write_private_file(path, "A=1\nB=2\n")
        assert path.read_bytes() == b"A=1\nB=2\n"

    @pytest.mark.skipif(os.name != "posix", reason="symlinks need privileges on Windows")
    def test_a_symlinked_file_is_updated_in_place(self, tmp_path: Path) -> None:
        real = tmp_path / "dotfiles" / "env"
        real.parent.mkdir()
        real.write_text("old", encoding="utf-8")
        link = tmp_path / ".env"
        link.symlink_to(real)
        write_private_file(link, "new")
        assert link.is_symlink()
        assert real.read_text(encoding="utf-8") == "new"


class TestFileLocations:
    def test_the_user_config_file_is_the_default_target(self, home_env: dict[str, str]) -> None:
        assert writable_env_file(home_env) == user_env_file(home_env)

    def test_jobnimbus_env_file_is_the_target_when_set(self, home_env: dict[str, str], tmp_path: Path) -> None:
        env = {**home_env, "JOBNIMBUS_ENV_FILE": str(tmp_path / "elsewhere.env")}
        assert writable_env_file(env) == tmp_path / "elsewhere.env"

    def test_a_blank_jobnimbus_env_file_is_ignored(self, home_env: dict[str, str]) -> None:
        assert writable_env_file({**home_env, "JOBNIMBUS_ENV_FILE": "  "}) == user_env_file(home_env)

    def test_the_target_expands_the_home_folder(self, home_env: dict[str, str]) -> None:
        env = {**home_env, "JOBNIMBUS_ENV_FILE": "~/jn.env"}
        assert writable_env_file(env) == Path(home_env["HOME"]) / "jn.env"

    def test_read_env_text_of_a_missing_file_is_empty(self, tmp_path: Path) -> None:
        assert read_env_text(tmp_path / "missing") == ""

    def test_read_env_text_reports_an_unreadable_file(self, tmp_path: Path) -> None:
        path = tmp_path / ".env"
        path.write_bytes(b"\xff\xfe\x00bad")
        with pytest.raises(ConfigError, match="Couldn't read"):
            read_env_text(path)

    def test_a_checkout_env_file_is_the_target_when_the_server_reads_it(
        self, home_env: dict[str, str], tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / ".env").write_text("A=1\n", encoding="utf-8")
        env = {**home_env, "JOBNIMBUS_PROJECT_DIR": str(checkout)}
        assert writable_env_file(env) == checkout.resolve() / ".env"

    def test_an_existing_user_file_is_the_target_even_beside_a_checkout_env_file(
        self, home_env: dict[str, str], tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / ".env").write_text("A=1\n", encoding="utf-8")
        env = {**home_env, "JOBNIMBUS_PROJECT_DIR": str(checkout)}
        write_private_file(user_env_file(env), "A=2\n")
        assert writable_env_file(env) == user_env_file(env)


class TestEffectiveEnv:
    def test_file_values_are_overridden_by_real_environment_variables(self, home_env: dict[str, str]) -> None:
        write_private_file(user_env_file(home_env), "JOBNIMBUS_TIMEZONE=America/Denver\nJOBNIMBUS_NOTE_TYPE=Note\n")
        values, source = effective_env({**home_env, "JOBNIMBUS_TIMEZONE": "America/Chicago"})
        assert values["JOBNIMBUS_TIMEZONE"] == "America/Chicago"
        assert values["JOBNIMBUS_NOTE_TYPE"] == "Note"
        assert source == user_env_file(home_env)

    def test_no_file_means_only_the_environment(self, home_env: dict[str, str]) -> None:
        values, source = effective_env(home_env)
        assert source is None
        assert values == home_env

    def test_a_missing_explicit_file_is_not_an_error(self, home_env: dict[str, str], tmp_path: Path) -> None:
        values, source = effective_env({**home_env, "JOBNIMBUS_ENV_FILE": str(tmp_path / "nope.env")})
        assert source == tmp_path / "nope.env"
        assert "JOBNIMBUS_TIMEZONE" not in values


def test_the_header_is_all_comments() -> None:
    assert all(line.startswith("#") for line in FILE_HEADER.splitlines())
    assert env_values(FILE_HEADER) == {}
