"""The five write tools as an MCP client sees them: schemas, guidance, refusals, and a full call of each."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import respx
from httpx import Response
from mcp.client import Client

from jobnimbus_mcp.config import Settings
from jobnimbus_mcp.server import create_server

from . import payloads
from .conftest import NOW, fixed_clock

TASK_ID = "tsk0000000000000001"
NEW_TOOLS = (
    "jobnimbus_update_job_fields",
    "jobnimbus_update_contact_fields",
    "jobnimbus_change_job_status",
    "jobnimbus_update_task",
    "jobnimbus_upload_file",
)
PDF = b"%PDF-1.4\n" + b"estimate body " * 40

McpFactory = Callable[..., AbstractAsyncContextManager[Client]]


@pytest.fixture
def open_client(schema_routes: respx.MockRouter, settings: Settings) -> McpFactory:
    @asynccontextmanager
    async def open_(server_settings: Settings | None = None) -> AsyncIterator[Client]:
        server = create_server(server_settings or settings, clock=fixed_clock)
        async with Client(server) as mcp_client:
            yield mcp_client

    return open_


def text_of(result: Any) -> str:
    assert len(result.content) == 1
    return result.content[0].text  # type: ignore[no-any-return]


def writes(router: respx.MockRouter) -> list[Any]:
    return [call for call in router.calls if call.request.method in {"PUT", "POST"}]


def body_of(call: Any) -> dict[str, Any]:
    return json.loads(call.request.content)  # type: ignore[no-any-return]


@pytest.fixture
def write_routes(schema_routes: respx.MockRouter) -> respx.MockRouter:
    schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
    schema_routes.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
    schema_routes.get(f"/tasks/{TASK_ID}").respond(json=payloads.task())
    schema_routes.get("/files").respond(json=payloads.results(key="files"))
    return schema_routes


class TestSchemasAndGuidance:
    async def test_every_new_tool_is_a_write_and_only_uploads_are_non_destructive(
        self, open_client: McpFactory
    ) -> None:
        async with open_client() as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
        for name in NEW_TOOLS:
            annotations = tools[name].annotations
            assert annotations is not None
            replaces_values = name != "jobnimbus_upload_file"
            assert (annotations.read_only_hint, annotations.destructive_hint) == (False, replaces_values), name

    async def test_only_the_tools_that_change_what_differs_are_idempotent(self, open_client: McpFactory) -> None:
        async with open_client() as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
        flags = {name: tools[name].annotations.idempotent_hint for name in NEW_TOOLS if tools[name].annotations}
        assert flags == {
            "jobnimbus_update_job_fields": True,
            "jobnimbus_update_contact_fields": True,
            "jobnimbus_change_job_status": True,
            "jobnimbus_update_task": True,
            "jobnimbus_upload_file": False,
        }

    async def test_required_arguments(self, open_client: McpFactory) -> None:
        async with open_client() as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
        required = {name: set(tools[name].input_schema["required"]) for name in NEW_TOOLS}
        assert required == {
            "jobnimbus_update_job_fields": {"job", "values"},
            "jobnimbus_update_contact_fields": {"contact", "values"},
            "jobnimbus_change_job_status": {"job", "status"},
            "jobnimbus_update_task": {"task_id"},
            "jobnimbus_upload_file": {"path"},
        }

    async def test_values_advertise_their_limits_and_types(self, open_client: McpFactory) -> None:
        async with open_client() as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
        for name in ("jobnimbus_update_job_fields", "jobnimbus_update_contact_fields"):
            properties = tools[name].input_schema["properties"]
            assert (properties["values"]["minProperties"], properties["values"]["maxProperties"]) == (1, 20)
            description = properties["values"]["description"]
            for word in ("Dropdown", "Date", "Yes/no", "clears", "4,000", "Example"):
                assert word in description, (name, word)
            assert "expected" in properties
            assert "expected" not in tools[name].input_schema["required"]
            assert "nothing is written" in properties["expected"]["description"]

    async def test_status_description_states_the_side_effects(self, open_client: McpFactory) -> None:
        async with open_client() as c:
            tool = next(t for t in (await c.list_tools()).tools if t.name == "jobnimbus_change_job_status")
        flattened = " ".join((tool.description or "").split())
        assert "sets the job's status-change date to now" in flattened
        assert "set or clear stage dates (for example the Lead or Lost date)" in flattened
        assert "the API can't undo" in flattened
        assert "adds a second history entry" in flattened
        assert "status-triggered automations and notifications do not run" in flattened
        assert "Read the job first" in flattened
        assert "expected_status" in flattened

    async def test_update_task_description_warns_that_the_assignee_is_replaced(self, open_client: McpFactory) -> None:
        async with open_client() as c:
            tool = next(t for t in (await c.list_tools()).tools if t.name == "jobnimbus_update_task")
        flattened = " ".join((tool.description or "").split())
        assert "replaces all current assignees, and the result shows who they were" in flattened
        assert "REPLACES everyone assigned" in tool.input_schema["properties"]["assignee"]["description"]
        assert "its end moves by the same amount" in tool.input_schema["properties"]["due"]["description"]

    async def test_field_tools_say_to_read_first_and_to_pass_expected(self, open_client: McpFactory) -> None:
        async with open_client() as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
        job = " ".join((tools["jobnimbus_update_job_fields"].description or "").split())
        contact = " ".join((tools["jobnimbus_update_contact_fields"].description or "").split())
        assert "Read the job first (jobnimbus_get_job), show the user each field's current and new value" in job
        assert "Pass `expected`" in job
        assert "Read the contact first (jobnimbus_get_contact)" in contact
        assert "Pass `expected`" in contact
        assert "Custom fields only" in job

    async def test_every_new_tool_names_its_switch_and_how_to_turn_it_on(self, open_client: McpFactory) -> None:
        async with open_client() as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
        kinds = {
            "jobnimbus_update_job_fields": "fields",
            "jobnimbus_update_contact_fields": "fields",
            "jobnimbus_change_job_status": "status",
            "jobnimbus_update_task": "tasks",
            "jobnimbus_upload_file": "files",
        }
        for name, kind in kinds.items():
            flattened = " ".join((tools[name].description or "").split())
            assert f"Needs '{kind}' in JOBNIMBUS_ALLOW_WRITES" in flattened, name
            assert "uvx jobnimbus-mcp-server configure --writes" in flattened, name

    async def test_upload_description_names_the_folder_rule(self, open_client: McpFactory) -> None:
        async with open_client() as c:
            tool = next(t for t in (await c.list_tools()).tools if t.name == "jobnimbus_upload_file")
        flattened = " ".join((tool.description or "").split())
        assert "Only files inside the folders the user chose for uploads" in flattened
        assert "JOBNIMBUS_MAX_FILE_MB" in flattened
        assert "Upload only a file the user asked you to upload" in flattened
        assert "JOBNIMBUS_UPLOAD_DIRS" in tool.input_schema["properties"]["path"]["description"]

    async def test_server_instructions_teach_read_first_before_after_expected_and_irreversible_status(
        self, open_client: McpFactory
    ) -> None:
        async with open_client() as c:
            flattened = " ".join((c.instructions or "").split())
        assert "read the record first" in flattened
        assert "show the user the exact before and after values you will apply" in flattened
        assert "pass them as `expected` (or `expected_status`)" in flattened
        assert "side effects JobNimbus applies and the API can't undo" in flattened
        assert "Changing back only adds a second history entry" in flattened
        for name in NEW_TOOLS:
            assert name in flattened, name
        assert "Writes are limited to adding notes and tasks" not in flattened


class TestEachToolNeedsItsKind:
    CASES = (
        ("jobnimbus_update_job_fields", {"job": payloads.JOB_ID, "values": {"Roof Type": "Tile"}}, "fields"),
        (
            "jobnimbus_update_contact_fields",
            {"contact": payloads.CONTACT_ID, "values": {"Preferred Contact": "Phone"}},
            "fields",
        ),
        ("jobnimbus_change_job_status", {"job": payloads.JOB_ID, "status": "Permit Review"}, "status"),
        ("jobnimbus_update_task", {"task_id": TASK_ID, "completed": True}, "tasks"),
        ("jobnimbus_upload_file", {"path": "/nowhere/file.pdf", "job": payloads.JOB_ID}, "files"),
    )

    @pytest.mark.parametrize(("tool", "arguments", "kind"), CASES)
    async def test_a_refusal_names_the_kind_and_how_to_enable_it(
        self,
        open_client: McpFactory,
        write_routes: respx.MockRouter,
        make_settings: Callable[..., Settings],
        tool: str,
        arguments: dict[str, Any],
        kind: str,
    ) -> None:
        async with open_client(make_settings(write_kinds=frozenset())) as c:
            result = await c.call_tool(tool, arguments)
        assert result.is_error is True
        message = text_of(result)
        assert f"Writing {kind} is turned off, so nothing was written." in message
        assert "uvx jobnimbus-mcp-server configure --writes <kinds>" in message
        assert f"`--writes {kind}`" in message
        assert f"add '{kind}' to JOBNIMBUS_ALLOW_WRITES" in message
        assert writes(write_routes) == []

    @pytest.mark.parametrize(("tool", "arguments", "kind"), CASES)
    async def test_every_other_kind_is_not_enough(
        self,
        open_client: McpFactory,
        write_routes: respx.MockRouter,
        make_settings: Callable[..., Settings],
        tool: str,
        arguments: dict[str, Any],
        kind: str,
    ) -> None:
        others = frozenset({"notes", "tasks", "fields", "status", "files"} - {kind})
        async with open_client(make_settings(write_kinds=others)) as c:
            result = await c.call_tool(tool, arguments)
        assert result.is_error is True
        assert f"Writing {kind} is turned off" in text_of(result)
        assert writes(write_routes) == []

    async def test_the_refusal_lists_the_kinds_that_are_already_on(
        self, open_client: McpFactory, write_routes: respx.MockRouter, make_settings: Callable[..., Settings]
    ) -> None:
        async with open_client(make_settings(write_kinds=frozenset({"files", "notes"}))) as c:
            result = await c.call_tool(
                "jobnimbus_change_job_status", {"job": payloads.JOB_ID, "status": "Job Complete"}
            )
        assert "`--writes notes,status,files`" in text_of(result)


class TestCallingTheTools:
    async def test_update_job_fields_keeps_the_types_of_json_values(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        answer = payloads.job(cf_long_1=2500, cf_double_1=100.5, cf_boolean_1=True, cf_string_2="")
        write_routes.put(f"/jobs/{payloads.JOB_ID}").respond(json=answer)
        values = {"Square Feet": 2500, "Contract Value": 100.5, "Warranty Active": True, "Permit Number": None}
        async with open_client() as c:
            result = await c.call_tool("jobnimbus_update_job_fields", {"job": payloads.JOB_ID, "values": values})
        (call,) = writes(write_routes)
        assert body_of(call) == {"cf_long_1": 2500, "cf_double_1": 100.5, "cf_boolean_1": True, "cf_string_2": ""}
        assert type(body_of(call)["cf_long_1"]) is int
        assert body_of(call)["cf_boolean_1"] is True
        text = text_of(result)
        assert result.is_error is False
        assert text.startswith("Updated 4 custom fields on job Smith Residence #1234")
        assert "| Square Feet | 2400 | 2500 |" in text
        assert "| Permit Number | P-2026-0042 | (empty) |" in text
        assert "JobNimbus logs this change in the record's activity history." in text

    async def test_update_job_fields_with_a_stale_expectation_is_an_error_and_writes_nothing(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        async with open_client() as c:
            result = await c.call_tool(
                "jobnimbus_update_job_fields",
                {"job": payloads.JOB_ID, "values": {"Roof Type": "Metal"}, "expected": {"Roof Type": "Tile"}},
            )
        assert result.is_error is True
        assert "the job has changed since you read it" in text_of(result)
        assert "JobNimbus has Shingle" in text_of(result)
        assert writes(write_routes) == []

    async def test_a_standard_field_or_a_bad_value_is_an_error_that_names_the_fix(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        async with open_client() as c:
            standard = await c.call_tool(
                "jobnimbus_update_job_fields", {"job": payloads.JOB_ID, "values": {"status_name": "Job Complete"}}
            )
            bad = await c.call_tool(
                "jobnimbus_update_job_fields", {"job": payloads.JOB_ID, "values": {"Roof Type": "Thatch"}}
            )
            empty = await c.call_tool("jobnimbus_update_job_fields", {"job": payloads.JOB_ID, "values": {}})
        assert standard.is_error is True
        assert "standard JobNimbus field" in text_of(standard)
        assert "'Roof Type'" in text_of(standard)
        assert bad.is_error is True
        assert "isn't an option of the dropdown 'Roof Type'" in text_of(bad)
        assert empty.is_error is True
        assert "`values` is empty" in text_of(empty)
        assert writes(write_routes) == []

    async def test_update_contact_fields_with_json_output(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        write_routes.put(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact(cf_string_10="Email"))
        async with open_client() as c:
            result = await c.call_tool(
                "jobnimbus_update_contact_fields",
                {
                    "contact": payloads.CONTACT_ID,
                    "values": {"Preferred Contact": "email"},
                    "response_format": "json",
                },
            )
        data = json.loads(text_of(result))
        assert (data["object_type"], data["written"]) == ("contact", True)
        assert data["changes"][0]["after"] == "Email"
        assert body_of(writes(write_routes)[0]) == {"cf_string_10": "Email"}

    async def test_change_job_status_reports_the_side_effects(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        write_routes.put(f"/jobs/{payloads.JOB_ID}").respond(
            json=payloads.job(status_name="Permit Review", date_status_change=int(NOW.timestamp()))
        )
        async with open_client() as c:
            result = await c.call_tool(
                "jobnimbus_change_job_status",
                {"job": payloads.JOB_ID, "status": "permit review", "expected_status": "Estimate Sent"},
            )
        text = text_of(result)
        assert body_of(writes(write_routes)[0]) == {"status_name": "Permit Review"}
        assert "- Roofing: Estimate Sent -> Permit Review" in text
        assert "which the API can't undo" in text
        assert "second history entry" in text
        assert "did not run" in text

    async def test_change_job_status_with_the_wrong_expected_status_is_an_error(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        async with open_client() as c:
            result = await c.call_tool(
                "jobnimbus_change_job_status",
                {"job": payloads.JOB_ID, "status": "Permit Review", "expected_status": "Job Complete"},
            )
        assert result.is_error is True
        assert "the job is in status 'Estimate Sent', not 'Job Complete'" in text_of(result)
        assert writes(write_routes) == []

    async def test_update_task_end_to_end(self, open_client: McpFactory, write_routes: respx.MockRouter) -> None:
        answer = payloads.task(is_completed=True, date_start=1_796_911_200, date_end=1_796_911_200)
        write_routes.put(f"/tasks/{TASK_ID}").respond(json=answer)
        async with open_client() as c:
            result = await c.call_tool(
                "jobnimbus_update_task", {"task_id": TASK_ID, "completed": True, "due": "2026-12-10"}
            )
        assert body_of(writes(write_routes)[0]) == {
            "is_completed": True,
            "date_start": 1_796_911_200,
            "date_end": 1_796_911_200,
        }
        text = text_of(result)
        assert "| Completed | no | yes |" in text
        assert "| Due | 2026-12-01 10:00 | 2026-12-10 09:00 |" in text

    async def test_update_task_with_nothing_to_change_is_an_error(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        async with open_client() as c:
            result = await c.call_tool("jobnimbus_update_task", {"task_id": TASK_ID})
        assert result.is_error is True
        assert "Nothing to change" in text_of(result)

    async def test_upload_file_end_to_end(
        self,
        open_client: McpFactory,
        write_routes: respx.MockRouter,
        make_settings: Callable[..., Settings],
        tmp_path: Path,
    ) -> None:
        folder = tmp_path / "uploads"
        folder.mkdir()
        (folder / "estimate.pdf").write_bytes(PDF)
        write_routes.post("/files").respond(json={"jnid": "fil0000000000000009", "filename": "estimate.pdf"})
        async with open_client(make_settings(upload_dirs=(folder,))) as c:
            result = await c.call_tool(
                "jobnimbus_upload_file",
                {"path": str(folder / "estimate.pdf"), "job": payloads.JOB_ID, "description": "Signed"},
            )
            refused = await c.call_tool(
                "jobnimbus_upload_file", {"path": str(tmp_path / "estimate.pdf"), "job": payloads.JOB_ID}
            )
        text = text_of(result)
        assert text.startswith("Uploaded estimate.pdf to Smith Residence #1234")
        assert "- jnid: `fil0000000000000009`" in text
        (call,) = writes(write_routes)
        assert body_of(call)["subtype"] == "job"
        assert refused.is_error is True
        assert "There is no file at" in text_of(refused)

    async def test_upload_without_an_upload_folder_explains_how_to_set_one(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        async with open_client() as c:
            result = await c.call_tool("jobnimbus_upload_file", {"path": "/tmp/a.pdf", "job": payloads.JOB_ID})
        assert result.is_error is True
        assert "uvx jobnimbus-mcp-server configure --upload-dir PATH" in text_of(result)
        assert writes(write_routes) == []

    async def test_upload_rejects_a_job_that_is_not_an_id(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        async with open_client() as c:
            result = await c.call_tool("jobnimbus_upload_file", {"path": "/tmp/a.pdf", "job": "../account"})
        assert result.is_error is True
        assert writes(write_routes) == []

    async def test_a_jobnimbus_rejection_comes_back_as_a_readable_error(
        self, open_client: McpFactory, write_routes: respx.MockRouter
    ) -> None:
        write_routes.put(f"/jobs/{payloads.JOB_ID}").mock(return_value=Response(400, json={"message": "bad value"}))
        async with open_client() as c:
            result = await c.call_tool(
                "jobnimbus_update_job_fields", {"job": payloads.JOB_ID, "values": {"Roof Type": "Tile"}}
            )
        assert result.is_error is True
        assert "JobNimbus rejected the request" in text_of(result)
        assert "bad value" in text_of(result)
