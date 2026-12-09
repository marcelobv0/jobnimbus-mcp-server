from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import respx

from jobnimbus_mcp import setkey
from jobnimbus_mcp.config import user_env_file
from jobnimbus_mcp.errors import ConfigError
from jobnimbus_mcp.setkey import SECURITY_TOOL, keychain_add_command, run_set_key, verify_key
from jobnimbus_mcp.userconfig import env_values

from . import payloads
from .conftest import BASE_URL

SECRET = "jn-secret-key-9f8e7d6c"
KEYCHAIN_KEY = "key-from-the-keychain"


class Emitted:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text: str) -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


class FakeSecurity:
    """Stand-in for subprocess.run that records the command and the keyword arguments."""

    def __init__(self, returncode: int = 0, error: OSError | None = None) -> None:
        self.returncode = returncode
        self.error = error
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, kwargs))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(command, self.returncode)


def forbid_prompt(_message: str = "") -> str:
    raise AssertionError("getpass must not be used on macOS: security prompts for the key itself")


@pytest.fixture
def emitted() -> Emitted:
    return Emitted()


@pytest.fixture
def env(home_env: dict[str, str]) -> dict[str, str]:
    return {**home_env, "JOBNIMBUS_BASE_URL": BASE_URL}


@pytest.fixture
def macos(monkeypatch: pytest.MonkeyPatch) -> FakeSecurity:
    fake = FakeSecurity()
    monkeypatch.setattr(setkey.sys, "platform", "darwin")
    monkeypatch.setattr(setkey.subprocess, "run", fake)
    monkeypatch.setattr(setkey.getpass, "getuser", lambda: "tester")
    monkeypatch.setattr(setkey.getpass, "getpass", forbid_prompt)
    return fake


@pytest.fixture
def typed_key(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Windows and Linux: the key arrives from the hidden prompt. Returns the prompts shown."""
    prompts: list[str] = []

    def getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return f"  {SECRET}\n"

    def forbid_run(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("security must not run outside macOS")

    monkeypatch.setattr(setkey.sys, "platform", "linux")
    monkeypatch.setattr(setkey.getpass, "getpass", getpass)
    monkeypatch.setattr(setkey.subprocess, "run", forbid_run)
    return prompts


def mount_settings(router: respx.MockRouter, status: int = 200) -> respx.Route:
    if status == 200:
        return router.get("/account/settings").respond(json=payloads.account_settings())
    return router.get("/account/settings").respond(status, json={"message": "bad key"})


def keychain_returns(key: str | None) -> Any:
    return lambda _service: key


class TestKeychainCommand:
    def test_the_command_uses_add_generic_password_with_update_and_a_trailing_w(self) -> None:
        assert keychain_add_command("jobnimbus-mcp", "alex") == [
            SECURITY_TOOL,
            "add-generic-password",
            "-U",
            "-s",
            "jobnimbus-mcp",
            "-a",
            "alex",
            "-w",
        ]

    def test_security_is_called_by_its_absolute_path(self) -> None:
        assert SECURITY_TOOL == "/usr/bin/security"


class TestOnMacos:
    def test_security_is_run_attached_to_the_terminal_with_no_key_in_the_command(
        self, env: dict[str, str], router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        mount_settings(router)
        assert run_set_key(environ=env, keychain_reader=keychain_returns(KEYCHAIN_KEY), emit=emitted) == 0
        ((command, kwargs),) = macos.calls
        assert command == [SECURITY_TOOL, "add-generic-password", "-U", "-s", "jobnimbus-mcp", "-a", "tester", "-w"]
        assert command[-1] == "-w"  # No value after -w: security asks for the key itself.
        assert kwargs == {"check": False}  # No capture, no input, no stdout: security inherits the terminal.

    def test_the_configured_keychain_service_is_used(
        self, env: dict[str, str], router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        mount_settings(router)
        run_set_key(
            environ={**env, "JOBNIMBUS_KEYCHAIN_SERVICE": "my-service"},
            keychain_reader=keychain_returns(KEYCHAIN_KEY),
            emit=emitted,
        )
        assert macos.calls[0][0][4] == "my-service"
        assert "service 'my-service'" in emitted.text

    def test_the_service_can_come_from_the_config_file(
        self, env: dict[str, str], router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        mount_settings(router)
        path = user_env_file(env)
        path.parent.mkdir(parents=True)
        path.write_text("JOBNIMBUS_KEYCHAIN_SERVICE=from-file\n", encoding="utf-8")
        run_set_key(environ=env, keychain_reader=keychain_returns(KEYCHAIN_KEY), emit=emitted)
        assert macos.calls[0][0][4] == "from-file"

    def test_the_stored_key_is_verified_with_one_account_settings_request(
        self, env: dict[str, str], router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        route = mount_settings(router)
        assert run_set_key(environ=env, keychain_reader=keychain_returns(KEYCHAIN_KEY), emit=emitted) == 0
        assert len(router.calls) == 1
        assert route.calls.last.request.headers["Authorization"] == f"Bearer {KEYCHAIN_KEY}"
        assert emitted.text.count("OK: JobNimbus accepted the key (3 workflows).") == 1
        assert "Restart Claude Desktop or reconnect the server" in emitted.text
        assert KEYCHAIN_KEY not in emitted.text

    def test_a_rejected_key_prints_the_error_and_returns_1(
        self, env: dict[str, str], router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        mount_settings(router, status=401)
        assert run_set_key(environ=env, keychain_reader=keychain_returns(KEYCHAIN_KEY), emit=emitted) == 1
        assert (
            "The key is stored, but JobNimbus didn't accept it: JobNimbus rejected the API key (HTTP 401)"
            in emitted.text
        )
        assert "uvx jobnimbus-mcp-server set-key" in emitted.text
        assert "OK:" not in emitted.text

    def test_a_failed_keychain_write_stops_before_any_request(
        self, env: dict[str, str], router: respx.MockRouter, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
    ) -> None:
        monkeypatch.setattr(setkey.sys, "platform", "darwin")
        monkeypatch.setattr(setkey.subprocess, "run", FakeSecurity(returncode=45))
        route = mount_settings(router)
        with pytest.raises(ConfigError, match=r"didn't store the key.*status 45"):
            run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted)
        assert not route.called

    def test_a_missing_security_tool_is_a_config_error(
        self, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, emitted: Emitted
    ) -> None:
        monkeypatch.setattr(setkey.sys, "platform", "darwin")
        monkeypatch.setattr(setkey.subprocess, "run", FakeSecurity(error=FileNotFoundError(2, "No such file")))
        with pytest.raises(ConfigError, match="Couldn't run /usr/bin/security"):
            run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted)

    def test_nothing_is_written_to_the_config_file(
        self, env: dict[str, str], router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        mount_settings(router)
        run_set_key(environ=env, keychain_reader=keychain_returns(KEYCHAIN_KEY), emit=emitted)
        assert not user_env_file(env).exists()

    def test_a_key_in_the_environment_is_reported_as_taking_precedence(
        self, env: dict[str, str], router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        mount_settings(router)
        run_set_key(
            environ={**env, "JOBNIMBUS_API_KEY": "from-env"}, keychain_reader=keychain_returns("kc"), emit=emitted
        )
        assert "JOBNIMBUS_API_KEY environment variable is set, and it takes precedence" in emitted.text

    def test_a_key_in_the_config_file_is_reported_as_taking_precedence_over_the_keychain(
        self, env: dict[str, str], router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        mount_settings(router)
        path = user_env_file(env)
        path.parent.mkdir(parents=True)
        path.write_text("JOBNIMBUS_API_KEY=old-file-key\n", encoding="utf-8")
        run_set_key(environ=env, keychain_reader=keychain_returns("kc"), emit=emitted)
        assert f"{path} also holds a JOBNIMBUS_API_KEY" in emitted.text
        assert "old-file-key" not in emitted.text

    def test_a_key_in_a_checkout_env_file_is_reported_as_taking_precedence_over_the_keychain(
        self, env: dict[str, str], tmp_path: Path, router: respx.MockRouter, macos: FakeSecurity, emitted: Emitted
    ) -> None:
        mount_settings(router)
        path = tmp_path / ".env"
        path.write_text("JOBNIMBUS_API_KEY=old-file-key\n", encoding="utf-8")
        run_set_key(
            environ={**env, "JOBNIMBUS_PROJECT_DIR": str(tmp_path)},
            keychain_reader=keychain_returns("kc"),
            emit=emitted,
        )
        assert f"{path.resolve()} also holds a JOBNIMBUS_API_KEY" in emitted.text
        assert "old-file-key" not in emitted.text


class TestOnWindowsAndLinux:
    def test_the_key_goes_into_the_checkout_env_file_the_server_reads(
        self, env: dict[str, str], tmp_path: Path, router: respx.MockRouter, typed_key: list[str], emitted: Emitted
    ) -> None:
        mount_settings(router)
        path = tmp_path / ".env"
        path.write_text("JOBNIMBUS_ACTOR_EMAIL=alex@example.com\n", encoding="utf-8")
        checkout_env = {**env, "JOBNIMBUS_PROJECT_DIR": str(tmp_path)}
        assert run_set_key(environ=checkout_env, keychain_reader=keychain_returns(None), emit=emitted) == 0
        assert env_values(path.read_text(encoding="utf-8")) == {
            "JOBNIMBUS_ACTOR_EMAIL": "alex@example.com",
            "JOBNIMBUS_API_KEY": SECRET,
        }
        assert not user_env_file(checkout_env).exists()

    def test_the_key_is_prompted_for_without_echo_and_written_to_the_config_file(
        self, env: dict[str, str], router: respx.MockRouter, typed_key: list[str], emitted: Emitted
    ) -> None:
        route = mount_settings(router)
        assert run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted) == 0
        path = user_env_file(env)
        assert env_values(path.read_text(encoding="utf-8")) == {"JOBNIMBUS_API_KEY": SECRET}
        assert len(typed_key) == 1
        assert "JobNimbus API key" in typed_key[0]
        assert route.calls.last.request.headers["Authorization"] == f"Bearer {SECRET}"

    @pytest.mark.skipif(os.name != "posix", reason="file modes only apply on POSIX systems")
    def test_the_config_file_is_readable_by_the_owner_only(
        self, env: dict[str, str], router: respx.MockRouter, typed_key: list[str], emitted: Emitted
    ) -> None:
        mount_settings(router)
        run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted)
        assert stat.S_IMODE(user_env_file(env).stat().st_mode) == 0o600

    def test_the_key_is_never_printed(
        self, env: dict[str, str], router: respx.MockRouter, typed_key: list[str], emitted: Emitted
    ) -> None:
        mount_settings(router)
        run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted)
        assert SECRET not in emitted.text
        assert f"Stored the key in {user_env_file(env)}" in emitted.text
        assert "OK: JobNimbus accepted the key (3 workflows)." in emitted.text

    def test_existing_settings_and_comments_are_kept_and_an_old_key_is_replaced(
        self, env: dict[str, str], router: respx.MockRouter, typed_key: list[str], emitted: Emitted
    ) -> None:
        mount_settings(router)
        path = user_env_file(env)
        path.parent.mkdir(parents=True)
        path.write_text("# mine\nJOBNIMBUS_API_KEY=old\nJOBNIMBUS_ALLOW_WRITES=notes\n", encoding="utf-8")
        run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted)
        text = path.read_text(encoding="utf-8")
        assert text.startswith("# mine\n")
        assert env_values(text) == {"JOBNIMBUS_API_KEY": SECRET, "JOBNIMBUS_ALLOW_WRITES": "notes"}

    def test_a_rejected_key_is_still_stored_and_the_error_is_printed(
        self, env: dict[str, str], router: respx.MockRouter, typed_key: list[str], emitted: Emitted
    ) -> None:
        mount_settings(router, status=401)
        assert run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted) == 1
        assert "JobNimbus didn't accept it" in emitted.text
        assert env_values(user_env_file(env).read_text(encoding="utf-8"))["JOBNIMBUS_API_KEY"] == SECRET
        assert SECRET not in emitted.text

    def test_an_empty_entry_changes_nothing(
        self, env: dict[str, str], router: respx.MockRouter, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
    ) -> None:
        monkeypatch.setattr(setkey.sys, "platform", "win32")
        monkeypatch.setattr(setkey.getpass, "getpass", lambda _prompt="": "   ")
        route = mount_settings(router)
        with pytest.raises(ConfigError, match="No key was entered"):
            run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted)
        assert not user_env_file(env).exists()
        assert not route.called

    def test_a_key_the_settings_file_cannot_hold_is_refused_without_writing(
        self, env: dict[str, str], router: respx.MockRouter, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
    ) -> None:
        monkeypatch.setattr(setkey.sys, "platform", "linux")
        monkeypatch.setattr(setkey.getpass, "getpass", lambda _prompt="": "abc${HOME}")
        with pytest.raises(ConfigError, match="JOBNIMBUS_API_KEY can't contain"):
            run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted)
        assert not user_env_file(env).exists()

    def test_the_target_is_jobnimbus_env_file_when_set(
        self, env: dict[str, str], router: respx.MockRouter, typed_key: list[str], tmp_path: Path, emitted: Emitted
    ) -> None:
        mount_settings(router)
        target = tmp_path / "custom.env"
        run_set_key(
            environ={**env, "JOBNIMBUS_ENV_FILE": str(target)}, keychain_reader=keychain_returns(None), emit=emitted
        )
        assert env_values(target.read_text(encoding="utf-8")) == {"JOBNIMBUS_API_KEY": SECRET}
        assert not user_env_file(env).exists()

    def test_a_key_in_the_environment_still_wins_and_is_reported(
        self, env: dict[str, str], router: respx.MockRouter, typed_key: list[str], emitted: Emitted
    ) -> None:
        mount_settings(router)
        run_set_key(
            environ={**env, "JOBNIMBUS_API_KEY": "from-env"}, keychain_reader=keychain_returns(None), emit=emitted
        )
        assert "environment variable is set, and it takes precedence" in emitted.text
        assert "from-env" not in emitted.text

    def test_win32_is_treated_like_linux(
        self, env: dict[str, str], router: respx.MockRouter, monkeypatch: pytest.MonkeyPatch, emitted: Emitted
    ) -> None:
        monkeypatch.setattr(setkey.sys, "platform", "win32")
        monkeypatch.setattr(setkey.getpass, "getpass", lambda _prompt="": SECRET)
        monkeypatch.setattr(setkey.subprocess, "run", forbid_prompt)
        mount_settings(router)
        assert run_set_key(environ=env, keychain_reader=keychain_returns(None), emit=emitted) == 0
        assert env_values(user_env_file(env).read_text(encoding="utf-8")) == {"JOBNIMBUS_API_KEY": SECRET}


class TestVerifyKey:
    async def test_returns_the_number_of_workflows(self, settings: Any, router: respx.MockRouter) -> None:
        route = mount_settings(router)
        assert await verify_key(settings) == 3
        assert route.call_count == 1

    async def test_an_unexpected_body_counts_zero_workflows(self, settings: Any, router: respx.MockRouter) -> None:
        router.get("/account/settings").respond(json=[])
        assert await verify_key(settings) == 0

    async def test_a_rejected_key_raises_the_authentication_error(
        self, settings: Any, router: respx.MockRouter
    ) -> None:
        from jobnimbus_mcp.errors import AuthenticationError

        mount_settings(router, status=401)
        with pytest.raises(AuthenticationError):
            await verify_key(settings)
