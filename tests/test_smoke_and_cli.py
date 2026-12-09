from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from httpx import Response

from jobnimbus_mcp import __version__, cli, install
from jobnimbus_mcp.config import Settings
from jobnimbus_mcp.errors import AuthenticationError, ConfigError
from jobnimbus_mcp.smoke import run_check

from . import payloads
from .conftest import BASE_URL

UVX = Path("/opt/homebrew/bin/uvx")


def mount_account(router: respx.MockRouter, *, account: dict[str, Any] | None = None, **job_overrides: Any) -> None:
    """Mock every endpoint `jobnimbus-mcp check` touches."""
    router.get("/account/settings").respond(json=account if account is not None else payloads.account_settings())
    router.get("/account/users").respond(json=payloads.account_users())
    router.get("/jobs").respond(json=payloads.results(payloads.job(**job_overrides)))
    router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job(**job_overrides))
    router.get("/contacts").respond(json=payloads.results(payloads.contact()))
    router.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
    router.get("/tasks").respond(json=payloads.results(payloads.task()))
    router.get("/activities").respond(json=payloads.results(payloads.activity(), key="activity"))
    router.get("/files").respond(json=payloads.results(payloads.file_record(), key="files"))


def mount_writes(router: respx.MockRouter) -> None:
    router.post("/activities").respond(json={"jnid": "act0000000000000009"})
    router.post("/tasks").respond(json={"jnid": "tsk0000000000000009"})


def posts(router: respx.MockRouter) -> list[Any]:
    return [call for call in router.calls if call.request.method == "POST"]


class Lines:
    """Collects the lines run_check emits."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def append(self, line: str) -> None:
        self.items.append(line)

    def starting(self, prefix: str) -> list[str]:
        return [line for line in self.items if line.startswith(prefix)]

    def containing(self, text: str) -> list[str]:
        return [line for line in self.items if text in line]


@pytest.fixture
def lines() -> Lines:
    return Lines()


class TestRunCheck:
    async def test_passes_when_every_endpoint_answers(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings], lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(make_settings(default_workflow="Roofing"), emit=lines.append) is True
        assert lines.starting("FAIL") == []
        assert lines.items[0] == f"Checking jobnimbus-mcp-server against {BASE_URL}"
        assert "PASS  API key: accepted; 3 workflows, 2 users." in lines.items
        assert f"PASS  actor: {payloads.ACTOR_EMAIL} is Alex Rivera." in lines.items
        assert "PASS  custom fields: 7 job and 1 contact custom fields defined." in lines.items
        assert "PASS  default workflow: 'Roofing' has 3 statuses." in lines.items
        assert "PASS  note type: Note" in lines.items
        assert "PASS  task type: Follow Up" in lines.items
        assert lines.starting("PASS  search jobs")
        assert "PASS  get job: 'Smith Residence' loaded with 4 custom fields that have a value." in lines.items
        assert lines.starting("PASS  search contacts")
        assert lines.starting("PASS  get contact")
        assert lines.starting("PASS  list tasks")
        assert lines.starting("PASS  list activities")
        assert "PASS  list files: 1 files on 'Smith Residence'; showing 1." in lines.items
        assert lines.starting("PASS  job history")
        assert lines.starting("PASS  stale jobs")
        assert lines.starting("PASS  count by status")
        assert "PASS  MCP layer: 19 tools registered; a tool call round-trips." in lines.items
        assert lines.items[-1].startswith("All read checks passed.")
        assert posts(router) == []

    async def test_a_rejected_api_key_fails_fast_with_a_fail_line(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        router.get("/account/settings").respond(401)
        router.get("/account/users").respond(401)
        jobs = router.get("/jobs").respond(json=payloads.results())
        assert await run_check(settings, emit=lines.append) is False
        failures = lines.starting("FAIL")
        assert len(failures) == 1
        assert failures[0].startswith("FAIL  API key: JobNimbus rejected the API key (HTTP 401)")
        assert not jobs.called

    async def test_without_a_default_workflow_and_with_two_job_workflows_the_check_warns_and_skips(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        assert settings.default_workflow is None
        assert await run_check(settings, emit=lines.append) is True
        assert lines.starting("WARN  default workflow")
        assert lines.containing("configure --default-workflow") != []
        assert lines.starting("SKIP  stale jobs and counts")

    async def test_the_only_job_workflow_is_the_default_so_stale_and_count_checks_run(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        account = payloads.account_settings()
        account["workflows"] = [wf for wf in account["workflows"] if wf["name"] != "Retail"]
        mount_account(router, account=account)
        assert await run_check(settings, emit=lines.append) is True
        assert "PASS  default workflow: 'Roofing' is the only job workflow." in lines.items
        assert lines.starting("PASS  stale jobs")
        assert lines.starting("PASS  count by status")
        assert lines.starting("SKIP") == []

    async def test_a_default_workflow_that_does_not_exist_fails(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings], lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(make_settings(default_workflow="Nope"), emit=lines.append) is False
        assert lines.containing("FAIL  default workflow: There is no job workflow named 'Nope'")

    async def test_an_actor_that_is_not_a_user_fails(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings], lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(make_settings(actor_email="ghost@example.com"), emit=lines.append) is False
        assert lines.containing("FAIL  actor: JOBNIMBUS_ACTOR_EMAIL (ghost@example.com) doesn't match")

    async def test_a_missing_actor_is_a_warning_and_tasks_are_listed_for_anyone(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings], lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(make_settings(actor_email=None), emit=lines.append) is True
        assert lines.starting("WARN  actor: JOBNIMBUS_ACTOR_EMAIL isn't set")
        assert lines.containing("open tasks (anyone)")

    async def test_a_failing_read_is_a_fail_line_and_the_run_returns_false(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        router.get("/tasks").respond(403, json={"message": "no task access"})
        assert await run_check(settings, emit=lines.append) is False
        (failure,) = lines.starting("FAIL")
        assert failure.startswith("FAIL  list tasks:")
        assert "no task access" in failure

    async def test_the_file_and_history_checks_read_the_first_job_and_never_download(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(settings, emit=lines.append) is True
        files = next(c for c in router.calls if c.request.url.path == "/api1/files")
        assert json.loads(files.request.url.params["filter"]) == {"must": [{"term": {"related.id": payloads.JOB_ID}}]}
        history = [
            c
            for c in router.calls
            if c.request.url.path == "/api1/activities" and "primary.id" in c.request.url.params.get("filter", "")
        ]
        assert len(history) == 1
        assert not [c for c in router.calls if c.request.url.path.startswith("/api1/files/")]
        assert not [c for c in router.calls if c.request.url.host != "jn.test"]

    async def test_a_failing_files_read_is_a_fail_line(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        router.get("/files").respond(403, json={"message": "no file access"})
        assert await run_check(settings, emit=lines.append) is False
        (failure,) = lines.starting("FAIL")
        assert failure.startswith("FAIL  list files:")
        assert "no file access" in failure

    async def test_a_failing_history_read_is_a_fail_line(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)

        def activities(request: httpx.Request) -> Response:
            if "primary.id" in request.url.params.get("filter", ""):
                return Response(403, json={"message": "no activity access"})
            return Response(200, json=payloads.results(payloads.activity(), key="activity"))

        router.get("/activities").mock(side_effect=activities)
        assert await run_check(settings, emit=lines.append) is False
        (failure,) = lines.starting("FAIL")
        assert failure.startswith("FAIL  job history:")
        assert "no activity access" in failure

    async def test_the_custom_field_search_filters_on_one_field_and_shows_it(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(settings, emit=lines.append) is True
        assert lines.starting("PASS  custom field search: 1 jobs have 'Roof Type' set; showing 1.")
        filtered = [
            c
            for c in router.calls
            if c.request.url.path == "/api1/jobs" and "cf_string_1" in c.request.url.params.get("filter", "")
        ]
        assert len(filtered) == 1
        clauses = json.loads(filtered[0].request.url.params["filter"])["must"]
        assert {"wildcard": {"cf_string_1": "?*"}} in clauses

    async def test_the_custom_field_search_skips_booleans_and_hidden_fields(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        account = payloads.account_settings()
        account["custom_fields_job"] = [
            field for field in account["custom_fields_job"] if field["field"] in {"cf_boolean_1", "cf_string_3"}
        ]
        mount_account(router, account=account)
        assert await run_check(settings, emit=lines.append) is True
        assert "SKIP  custom field search: No visible job custom field to search on." in lines.items

    async def test_a_rejected_custom_field_filter_is_a_fail_line(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)

        def jobs(request: httpx.Request) -> Response:
            if "cf_string_1" in request.url.params.get("filter", ""):
                return Response(400, json={"message": "bad filter"})
            return Response(200, json=payloads.results(payloads.job()))

        router.get("/jobs").mock(side_effect=jobs)
        assert await run_check(settings, emit=lines.append) is False
        (failure,) = lines.starting("FAIL")
        assert failure.startswith("FAIL  custom field search:")
        assert "bad filter" in failure

    async def test_the_contact_name_search_uses_a_word_of_the_first_contact(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(settings, emit=lines.append) is True
        assert "PASS  contact name search: 1 contacts match 'Jane'." in lines.items
        searches = [
            c
            for c in router.calls
            if c.request.url.path == "/api1/contacts" and "wildcard" in c.request.url.params.get("filter", "")
        ]
        assert len(searches) == 1
        assert "*jane*" in searches[0].request.url.params["filter"]

    async def test_a_contact_without_a_usable_word_skips_the_name_search(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        router.get("/contacts").respond(json=payloads.results(payloads.contact(display_name="Al Bo")))
        assert await run_check(settings, emit=lines.append) is True
        assert lines.starting("PASS  contact name search") == []

    async def test_enabled_file_uploads_without_a_folder_warn_and_name_the_fix(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings], lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(make_settings(upload_dirs=()), emit=lines.append) is True
        (warning,) = lines.starting("WARN  upload folders")
        assert "uvx jobnimbus-mcp-server configure --upload-dir PATH" in warning

    async def test_an_upload_folder_that_does_not_exist_warns(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings], tmp_path: Path, lines: Lines
    ) -> None:
        mount_account(router)
        missing = tmp_path / "nowhere"
        existing = tmp_path
        assert await run_check(make_settings(upload_dirs=(existing, missing)), emit=lines.append) is True
        assert lines.starting("WARN  upload folders") == [
            f"WARN  upload folders: {missing} doesn't exist or isn't a folder."
        ]

    async def test_no_folder_warning_when_files_are_off(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings], lines: Lines
    ) -> None:
        mount_account(router)
        assert await run_check(make_settings(write_kinds=frozenset({"notes"})), emit=lines.append) is True
        assert lines.starting("WARN  upload folders") == []

    async def test_a_failing_contact_name_search_is_a_fail_line(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)

        def contacts(request: httpx.Request) -> Response:
            if "wildcard" in request.url.params.get("filter", ""):
                return Response(400, json={"message": "search blew up"})
            return Response(200, json=payloads.results(payloads.contact()))

        router.get("/contacts").mock(side_effect=contacts)
        assert await run_check(settings, emit=lines.append) is False
        assert lines.starting("FAIL  contact name search:")

    async def test_an_account_without_custom_fields_reports_zero_of_each(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        account = payloads.account_settings()
        for key in ("custom_fields_job", "custom_fields_contact"):
            account[key] = []
        mount_account(router, account=account)
        assert await run_check(settings, emit=lines.append) is True
        assert "PASS  custom fields: 0 job and 0 contact custom fields defined." in lines.items


class TestRunCheckWrites:
    async def test_write_test_posts_one_note_and_one_task_even_when_writes_are_disabled(
        self,
        router: respx.MockRouter,
        settings: Settings,
        make_settings: Callable[..., Settings],
        lines: Lines,
    ) -> None:
        mount_account(router)
        mount_writes(router)
        read_only = make_settings(write_kinds=frozenset())
        assert await run_check(read_only, write_test_job=payloads.JOB_ID, emit=lines.append) is True

        note_posts = [c for c in posts(router) if c.request.url.path.endswith("/activities")]
        task_posts = [c for c in posts(router) if c.request.url.path.endswith("/tasks")]
        assert len(note_posts) == 1
        assert len(task_posts) == 1
        assert note_posts[0].request.url.params["skip"] == "automation,notification"
        assert task_posts[0].request.url.params["skip"] == "automation,notification"
        note = json.loads(note_posts[0].request.content)
        assert note["primary"] == {"id": payloads.JOB_ID}
        assert "Smoke test" in note["note"]
        task = json.loads(task_posts[0].request.content)
        assert task["related"] == [{"id": payloads.JOB_ID}]
        assert "Smoke test" in task["title"]
        assert lines.starting("PASS  add note")
        assert lines.starting("PASS  create task")
        assert lines.starting("PASS  writes")

    async def test_the_hint_to_enable_writes_is_printed_when_they_are_disabled(
        self,
        router: respx.MockRouter,
        settings: Settings,
        make_settings: Callable[..., Settings],
        lines: Lines,
    ) -> None:
        mount_account(router)
        mount_writes(router)
        await run_check(make_settings(write_kinds=frozenset()), write_test_job=payloads.JOB_ID, emit=lines.append)
        assert lines.containing("uvx jobnimbus-mcp-server configure --writes notes,tasks")
        assert lines.containing("reconnect the server (/mcp in Claude Code)")
        assert lines.containing("All checks passed, including writes.")

    async def test_no_hint_when_writes_are_already_enabled(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        mount_writes(router)
        assert settings.allows("notes")
        assert settings.allows("tasks")
        assert await run_check(settings, write_test_job=payloads.JOB_ID, emit=lines.append) is True
        assert lines.items[-1] == "All checks passed."
        assert lines.containing("--writes") == []

    async def test_a_rejected_write_fails_the_check(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        router.post("/activities").respond(400, json={"message": "bad note"})
        router.post("/tasks").respond(json={"jnid": "tsk1"})
        assert await run_check(settings, write_test_job=payloads.JOB_ID, emit=lines.append) is False
        assert lines.starting("FAIL  add note")
        assert lines.starting("PASS  create task")
        assert lines.starting("PASS  writes") == []

    async def test_without_write_test_nothing_is_posted(
        self, router: respx.MockRouter, settings: Settings, lines: Lines
    ) -> None:
        mount_account(router)
        await run_check(settings, emit=lines.append)
        assert posts(router) == []


# --------------------------------------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------------------------------------


class TestCli:
    def test_install_claude_desktop_dry_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(install, "find_uvx", lambda: UVX)
        target = tmp_path / "claude_desktop_config.json"
        assert cli.main(["install-claude-desktop", "--dry-run", "--config", str(target)]) == 0
        out = capsys.readouterr().out
        assert "Would add this entry to" in out
        assert json.dumps(str(UVX)) in out  # JSON doubles the backslashes of a Windows path.
        assert not target.exists()

    def test_install_claude_desktop_writes_the_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(install, "find_uvx", lambda: UVX)
        target = tmp_path / "claude_desktop_config.json"
        assert cli.main(["install-claude-desktop", "--name", "jn", "--config", str(target)]) == 0
        assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["jn"]["command"] == str(UVX)

    def test_install_claude_code_dry_run(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(install, "find_uvx", lambda: UVX)
        assert cli.main(["install-claude-code", "--dry-run"]) == 0
        assert "mcp add --scope user jobnimbus --" in capsys.readouterr().out

    def test_describe_account_without_an_api_key_exits_2_with_a_configuration_error(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["describe-account"]) == 2
        err = capsys.readouterr().err
        assert "Configuration error" in err
        assert "JOBNIMBUS_API_KEY" in err
        assert "uvx jobnimbus-mcp-server set-key" in err

    def test_check_without_an_api_key_also_exits_2(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["check"]) == 2
        assert "Configuration error" in capsys.readouterr().err

    @pytest.mark.parametrize("sample", ["0", "1001", "-5"])
    def test_describe_account_rejects_an_out_of_range_sample_count(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], sample: str
    ) -> None:
        monkeypatch.setenv("JOBNIMBUS_API_KEY", "k")
        assert cli.main(["describe-account", "--sample", sample]) == 2
        assert "--sample must be between 1 and 1000" in capsys.readouterr().err

    def test_check_runs_end_to_end_against_mocked_endpoints(
        self,
        cli_env: Path,
        monkeypatch: pytest.MonkeyPatch,
        router: respx.MockRouter,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("JOBNIMBUS_API_KEY", "test-key-123")
        monkeypatch.setenv("JOBNIMBUS_BASE_URL", BASE_URL)
        monkeypatch.setenv("JOBNIMBUS_ACTOR_EMAIL", payloads.ACTOR_EMAIL)
        monkeypatch.setenv("JOBNIMBUS_NOTE_TYPE", "Note")
        monkeypatch.setenv("JOBNIMBUS_TASK_TYPE", "Follow Up")
        mount_account(router)
        assert cli.main(["check"]) == 0
        out = capsys.readouterr().out
        assert "PASS  API key" in out
        assert "All read checks passed." in out
        assert posts(router) == []

    def test_check_exits_1_when_a_check_fails(
        self,
        cli_env: Path,
        monkeypatch: pytest.MonkeyPatch,
        router: respx.MockRouter,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("JOBNIMBUS_API_KEY", "bad-key")
        monkeypatch.setenv("JOBNIMBUS_BASE_URL", BASE_URL)
        router.get("/account/settings").respond(401)
        router.get("/account/users").respond(401)
        assert cli.main(["check"]) == 1
        assert "FAIL  API key" in capsys.readouterr().out

    def test_declining_the_write_test_prompt_writes_nothing(
        self,
        cli_env: Path,
        monkeypatch: pytest.MonkeyPatch,
        router: respx.MockRouter,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("JOBNIMBUS_API_KEY", "k")
        monkeypatch.setenv("JOBNIMBUS_BASE_URL", BASE_URL)
        monkeypatch.setattr("builtins.input", lambda _prompt: "n")
        assert cli.main(["check", "--write-test", payloads.JOB_ID]) == 1
        assert "Cancelled. Nothing was written." in capsys.readouterr().out
        assert router.calls.call_count == 0

    def test_version_flag(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            cli.main(["--version"])
        assert caught.value.code == 0
        assert capsys.readouterr().out == f"jobnimbus-mcp-server {__version__}\n"

    def test_an_unknown_command_is_rejected_by_the_parser(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            cli.main(["frobnicate"])
        assert caught.value.code == 2
        assert "invalid choice" in capsys.readouterr().err

    def test_a_jobnimbus_error_exits_1(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from jobnimbus_mcp.errors import JobNimbusApiError

        monkeypatch.setenv("JOBNIMBUS_API_KEY", "k")

        def boom(*_args: Any, **_kwargs: Any) -> int:
            raise JobNimbusApiError("exploded")

        monkeypatch.setattr(cli, "_run_describe_account", boom)
        assert cli.main(["describe-account"]) == 1
        assert "Error: exploded" in capsys.readouterr().err


class TestExtensionUploadFolders:
    @pytest.fixture(autouse=True)
    def fake_server(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from jobnimbus_mcp import server

        monkeypatch.setattr(server, "create_server", lambda _settings: TestRunServeUnwrapsErrors.FakeServer(None))

    def configured(self, settings: Settings, folder: Path, **changes: Any) -> Settings:
        return replace(settings, upload_dirs=(folder,), **changes)

    def test_an_extension_that_allows_uploads_gets_its_folder(self, settings: Settings, tmp_path: Path) -> None:
        folder = tmp_path / "docs" / "jobnimbus-uploads"
        cli._run_serve(self.configured(settings, folder, extension=True, write_kinds=frozenset({"files"})))
        assert folder.is_dir()

    def test_an_extension_that_does_not_allow_uploads_makes_nothing(self, settings: Settings, tmp_path: Path) -> None:
        folder = tmp_path / "jobnimbus-uploads"
        cli._run_serve(self.configured(settings, folder, extension=True, write_kinds=frozenset({"notes"})))
        assert not folder.exists()

    def test_a_plain_install_makes_nothing(self, settings: Settings, tmp_path: Path) -> None:
        folder = tmp_path / "jobnimbus-uploads"
        cli._run_serve(self.configured(settings, folder, extension=False, write_kinds=frozenset({"files"})))
        assert not folder.exists()

    def test_a_folder_that_cannot_be_made_does_not_stop_the_server(self, settings: Settings, tmp_path: Path) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("not a folder", encoding="utf-8")
        changes = {"extension": True, "write_kinds": frozenset({"files"})}
        assert cli._run_serve(self.configured(settings, blocker / "jobnimbus-uploads", **changes)) == 0


class TestRunServeUnwrapsErrors:
    class FakeServer:
        def __init__(self, error: BaseException | None) -> None:
            self.error = error

        def run(self, transport: str) -> None:
            assert transport == "stdio"
            if self.error is not None:
                raise self.error

    def patch(self, monkeypatch: pytest.MonkeyPatch, error: BaseException | None) -> None:
        from jobnimbus_mcp import server

        monkeypatch.setattr(server, "create_server", lambda _settings: self.FakeServer(error))

    def test_a_clean_run_returns_zero(self, monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
        self.patch(monkeypatch, None)
        assert cli._run_serve(settings) == 0

    def test_a_wrapped_jobnimbus_error_is_raised_as_itself(
        self, monkeypatch: pytest.MonkeyPatch, settings: Settings
    ) -> None:
        inner = AuthenticationError("bad key")
        self.patch(monkeypatch, BaseExceptionGroup("task group", [inner]))
        with pytest.raises(AuthenticationError) as caught:
            cli._run_serve(settings)
        assert caught.value is inner

    def test_nested_groups_are_unwrapped_to_the_first_jobnimbus_error(
        self, monkeypatch: pytest.MonkeyPatch, settings: Settings
    ) -> None:
        inner = ConfigError("bad config")
        nested = BaseExceptionGroup("outer", [BaseExceptionGroup("inner", [inner, ValueError("other")])])
        self.patch(monkeypatch, nested)
        with pytest.raises(ConfigError) as caught:
            cli._run_serve(settings)
        assert caught.value is inner

    def test_a_group_without_a_jobnimbus_error_is_left_alone(
        self, monkeypatch: pytest.MonkeyPatch, settings: Settings
    ) -> None:
        group = ExceptionGroup("task group", [ValueError("unrelated")])
        self.patch(monkeypatch, group)
        with pytest.raises(ExceptionGroup) as caught:
            cli._run_serve(settings)
        assert caught.value is group

    def test_main_reports_an_unwrapped_error_as_a_clean_exit_code(
        self, monkeypatch: pytest.MonkeyPatch, settings: Settings, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.patch(monkeypatch, BaseExceptionGroup("task group", [AuthenticationError("bad key")]))
        monkeypatch.setattr(cli, "load_settings", lambda: settings)
        assert cli.main(["serve"]) == 1
        assert "Error: bad key" in capsys.readouterr().err
