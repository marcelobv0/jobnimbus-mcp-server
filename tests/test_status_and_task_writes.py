"""Changing a job's status and updating a task."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx

from jobnimbus_mcp.client import JobNimbusClient
from jobnimbus_mcp.config import Settings
from jobnimbus_mcp.errors import InputError, UnexpectedResponseError, WritesDisabledError
from jobnimbus_mcp.formatting import render_json, render_status_change, render_task_update
from jobnimbus_mcp.schema import SchemaCache
from jobnimbus_mcp.service import JobNimbusService

from . import payloads
from .conftest import NOW, ServiceFactory, fixed_clock

TASK_ID = "tsk0000000000000001"
NOW_EPOCH = int(NOW.timestamp())
START = payloads.TS_DEC_01  # 2026-12-01 10:00 in America/New_York.
DUE_DEC_10_9AM = 1_796_911_200
DUE_DEC_10_1430 = 1_796_931_000


def puts(router: respx.MockRouter) -> list[Any]:
    return [call for call in router.calls if call.request.method == "PUT"]


def body_of(call: Any) -> dict[str, Any]:
    return json.loads(call.request.content)  # type: ignore[no-any-return]


# --------------------------------------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------------------------------------


def mount_job(router: respx.MockRouter, record: dict[str, Any] | None = None, *, keep_status: bool = False) -> None:
    """Mount GET and PUT for the job. The PUT answers like JobNimbus: the record with the new status and its date."""
    job = record or payloads.job()
    router.get(f"/jobs/{payloads.JOB_ID}").respond(json=job)

    def answer(request: httpx.Request) -> httpx.Response:
        merged = {**job, **json.loads(request.content), "date_status_change": NOW_EPOCH}
        if keep_status:
            merged["status_name"] = job["status_name"]
        return httpx.Response(200, json=merged)

    router.put(f"/jobs/{payloads.JOB_ID}").mock(side_effect=answer)


class TestChangeJobStatus:
    @pytest.fixture
    def job_routes(self, schema_routes: respx.MockRouter) -> respx.MockRouter:
        mount_job(schema_routes)
        return schema_routes

    async def test_the_status_is_put_by_its_canonical_name(
        self, service: JobNimbusService, job_routes: respx.MockRouter
    ) -> None:
        result = await service.change_job_status(job=payloads.JOB_ID, status="  permit REVIEW ")
        (call,) = puts(job_routes)
        assert call.request.url.path == f"/api1/jobs/{payloads.JOB_ID}"
        assert body_of(call) == {"status_name": "Permit Review"}
        assert call.request.url.params["skip"] == "automation,notification"
        assert call.request.url.params["actor"] == payloads.ACTOR_EMAIL
        assert result.written is True
        assert (result.workflow, result.previous, result.current) == ("Roofing", "Estimate Sent", "Permit Review")
        assert result.status_changed_at is not None
        assert result.status_changed_at.timestamp() == NOW_EPOCH
        assert result.automations_skipped is True
        assert result.warnings == ()

    async def test_a_status_of_another_workflow_is_refused_and_this_workflows_statuses_are_listed(
        self, service: JobNimbusService, job_routes: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError) as caught:
            await service.change_job_status(job=payloads.JOB_ID, status="Lead")
        message = caught.value.message
        assert "'Lead' isn't a status of the 'Roofing' workflow, which is this job's own workflow" in message
        for name in ("Estimate Sent", "Permit Review", "Job Complete"):
            assert f"'{name}'" in message
        assert puts(job_routes) == []

    async def test_the_job_is_checked_against_its_own_workflow_not_the_default_one(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        retail = payloads.job(record_type_name="Retail", status_name="Lead")
        mount_job(schema_routes, retail)
        with pytest.raises(InputError, match="isn't a status of the 'Retail' workflow"):
            await service.change_job_status(job=payloads.JOB_ID, status="Permit Review")

    async def test_a_job_already_in_the_status_is_not_written(
        self, service: JobNimbusService, job_routes: respx.MockRouter
    ) -> None:
        result = await service.change_job_status(job=payloads.JOB_ID, status="estimate sent")
        assert puts(job_routes) == []
        assert (result.written, result.previous, result.current) == (False, "Estimate Sent", "Estimate Sent")
        text = render_status_change(result)
        assert "already in status 'Estimate Sent' of the Roofing workflow" in text
        assert "Nothing was written" in text
        assert "Side effects" not in text

    async def test_a_status_that_is_turned_off_is_refused(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        raw = payloads.account_settings()
        raw["workflows"][0]["status"][1]["is_active"] = False  # Permit Review.
        schema_routes.get("/account/settings").respond(json=raw)
        mount_job(schema_routes)
        service = make_service()
        with pytest.raises(
            InputError,
            match=r"'Permit Review' is turned off in the 'Roofing' workflow\. Valid statuses: 'Estimate Sent', 'Job C",
        ):
            await service.change_job_status(job=payloads.JOB_ID, status="Permit Review")
        assert puts(schema_routes) == []

    async def test_a_job_already_in_a_turned_off_status_is_still_not_written(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        raw = payloads.account_settings()
        raw["workflows"][0]["status"][0]["is_active"] = False  # Estimate Sent, the job's current status.
        schema_routes.get("/account/settings").respond(json=raw)
        mount_job(schema_routes)
        result = await make_service().change_job_status(job=payloads.JOB_ID, status="Estimate Sent")
        assert result.written is False
        assert puts(schema_routes) == []

    async def test_an_empty_status_is_refused(self, service: JobNimbusService, job_routes: respx.MockRouter) -> None:
        with pytest.raises(InputError, match="status is empty"):
            await service.change_job_status(job=payloads.JOB_ID, status="   ")

    async def test_a_job_whose_workflow_is_not_in_the_settings_says_so(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_job(schema_routes, payloads.job(record_type_name="Retired Workflow"))
        with pytest.raises(InputError, match=r"workflow, 'Retired Workflow', isn't in the account settings"):
            await service.change_job_status(job=payloads.JOB_ID, status="Permit Review")

    async def test_a_job_without_a_workflow_is_an_unexpected_response(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        record = payloads.job()
        record.pop("record_type_name")
        mount_job(schema_routes, record)
        with pytest.raises(UnexpectedResponseError, match="without a jnid or a workflow"):
            await service.change_job_status(job=payloads.JOB_ID, status="Permit Review")

    async def test_a_job_number_is_resolved(self, schema_routes: respx.MockRouter, service: JobNimbusService) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job()))
        mount_job(schema_routes)
        await service.change_job_status(job="1234", status="Job Complete")
        assert puts(schema_routes)[0].request.url.path == f"/api1/jobs/{payloads.JOB_ID}"


class TestExpectedStatus:
    @pytest.fixture
    def job_routes(self, schema_routes: respx.MockRouter) -> respx.MockRouter:
        mount_job(schema_routes)
        return schema_routes

    async def test_a_mismatch_refuses_the_change_and_shows_the_current_status(
        self, service: JobNimbusService, job_routes: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError) as caught:
            await service.change_job_status(job=payloads.JOB_ID, status="Job Complete", expected_status="Permit Review")
        message = caught.value.message
        assert message.startswith("Nothing was written: the job is in status 'Estimate Sent', not 'Permit Review'")
        assert "jobnimbus_get_job" in message
        assert puts(job_routes) == []

    async def test_a_matching_status_is_compared_without_regard_to_case(
        self, service: JobNimbusService, job_routes: respx.MockRouter
    ) -> None:
        result = await service.change_job_status(
            job=payloads.JOB_ID, status="Job Complete", expected_status="  estimate SENT "
        )
        assert result.written is True

    async def test_the_mismatch_is_refused_even_when_the_job_is_already_in_the_new_status(
        self, service: JobNimbusService, job_routes: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="not 'Job Complete' as you expected"):
            await service.change_job_status(job=payloads.JOB_ID, status="Estimate Sent", expected_status="Job Complete")


class TestStatusVerificationAndSideEffects:
    async def test_a_status_jobnimbus_did_not_keep_is_a_warning(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        mount_job(schema_routes, keep_status=True)
        result = await make_service().change_job_status(job=payloads.JOB_ID, status="Permit Review")
        assert result.written is True
        assert result.current == "Estimate Sent"
        assert result.warnings == (
            "JobNimbus didn't keep the new status: the job is in 'Estimate Sent', not 'Permit Review'. "
            "Read the job again.",
        )
        assert "## Warnings" in render_status_change(result)

    async def test_an_answer_without_a_record_is_reported_as_unchecked(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        schema_routes.put(f"/jobs/{payloads.JOB_ID}").respond(204)
        result = await make_service().change_job_status(job=payloads.JOB_ID, status="Permit Review")
        assert (result.current, result.status_changed_at) == ("Permit Review", None)
        assert result.warnings == ("JobNimbus didn't send the updated job back, so the new status wasn't checked.",)

    async def test_the_result_states_the_irreversible_side_effects_and_that_automations_did_not_run(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_job(schema_routes)
        text = render_status_change(await service.change_job_status(job=payloads.JOB_ID, status="Permit Review"))
        assert text.startswith("Status changed on job Smith Residence #1234 (`job0000000000000001`).")
        assert "- Roofing: Estimate Sent -> Permit Review" in text
        assert "- Status-change date is now 2026-12-05 10:00." in text
        assert "Side effects JobNimbus applied, which the API can't undo:" in text
        assert "set the status-change date to now" in text
        assert "may have set or cleared stage dates (for example the Lead or Lost date)" in text
        assert "archives or unarchives the job" in text
        assert "adds a second history entry" in text
        assert "Status-triggered automations and notifications did not run" in text

    async def test_with_automations_on_the_result_says_they_may_have_run(
        self, schema_routes: respx.MockRouter, settings: Settings, make_settings: Callable[..., Settings]
    ) -> None:
        mount_job(schema_routes)
        loud = make_settings(run_automations=True)

        async def no_sleep(_seconds: float) -> None:
            return None

        async with JobNimbusClient(loud, sleep=no_sleep) as client:
            service = JobNimbusService(
                client, loud, SchemaCache(client, ttl_seconds=900, clock=fixed_clock), clock=fixed_clock
            )
            result = await service.change_job_status(job=payloads.JOB_ID, status="Permit Review")
        assert "skip" not in puts(schema_routes)[0].request.url.params
        assert result.automations_skipped is False
        text = render_status_change(result)
        assert "may have run" in text
        assert "did not run" not in text

    async def test_json_output(self, schema_routes: respx.MockRouter, service: JobNimbusService) -> None:
        mount_job(schema_routes)
        data = json.loads(render_json(await service.change_job_status(job=payloads.JOB_ID, status="Permit Review")))
        assert (data["previous"], data["current"], data["written"]) == ("Estimate Sent", "Permit Review", True)
        assert data["automations_skipped"] is True
        assert data["job"]["id"] == payloads.JOB_ID


class TestStatusNeedsItsKind:
    @pytest.mark.parametrize("kinds", [frozenset(), frozenset({"notes", "tasks", "fields", "files"})])
    async def test_refused_without_any_request(
        self, router: respx.MockRouter, make_service: ServiceFactory, kinds: frozenset[str]
    ) -> None:
        service = make_service(write_kinds=kinds)
        with pytest.raises(WritesDisabledError) as caught:
            await service.change_job_status(job=payloads.JOB_ID, status="Permit Review")
        assert "Writing status is turned off" in caught.value.message
        assert "uvx jobnimbus-mcp-server configure --writes" in caught.value.message
        assert "add 'status' to JOBNIMBUS_ALLOW_WRITES" in caught.value.message
        assert router.calls.call_count == 0


# --------------------------------------------------------------------------------------------------------
# Tasks
# --------------------------------------------------------------------------------------------------------


def mount_task(
    router: respx.MockRouter, record: dict[str, Any] | None = None, *, keep: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Mount GET and PUT for a task. The PUT answers with the whole task; `keep` pins keys it 'refuses' to change."""
    task = record or payloads.task()
    router.get(f"/tasks/{task['jnid']}").respond(json=task)

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**task, **json.loads(request.content), **(keep or {})})

    router.put(f"/tasks/{task['jnid']}").mock(side_effect=answer)
    return task


class TestUpdateTaskChoices:
    async def test_at_least_one_change_is_required_and_nothing_is_requested(
        self, router: respx.MockRouter, service: JobNimbusService
    ) -> None:
        with pytest.raises(InputError, match=r"Nothing to change\. Pass at least one of completed, due, title"):
            await service.update_task(task_id=TASK_ID)
        assert router.calls.call_count == 0

    async def test_a_missing_task_is_an_input_error(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        schema_routes.get("/tasks/tskmissing").respond(404)
        with pytest.raises(InputError, match=r"No task has the jnid 'tskmissing'.*jobnimbus_list_tasks"):
            await service.update_task(task_id="tskmissing", completed=True)

    @pytest.mark.parametrize("task_id", ["../account", "a b", ""])
    async def test_a_malformed_id_is_refused(self, service: JobNimbusService, task_id: str) -> None:
        with pytest.raises(InputError, match="not a valid JobNimbus task jnid"):
            await service.update_task(task_id=task_id, completed=True)

    @pytest.mark.parametrize("kinds", [frozenset(), frozenset({"notes", "fields", "status", "files"})])
    async def test_refused_without_the_tasks_kind(
        self, router: respx.MockRouter, make_service: ServiceFactory, kinds: frozenset[str]
    ) -> None:
        service = make_service(write_kinds=kinds)
        with pytest.raises(WritesDisabledError, match="Writing tasks is turned off") as caught:
            await service.update_task(task_id=TASK_ID, completed=True)
        assert "uvx jobnimbus-mcp-server configure --writes" in caught.value.message
        assert router.calls.call_count == 0


class TestUpdateTaskCompletion:
    async def test_completing_sends_only_is_completed(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes)
        result = await service.update_task(task_id=TASK_ID, completed=True)
        (call,) = puts(schema_routes)
        assert call.request.url.path == f"/api1/tasks/{TASK_ID}"
        assert body_of(call) == {"is_completed": True}
        assert call.request.url.params["skip"] == "automation,notification"
        assert call.request.url.params["actor"] == payloads.ACTOR_EMAIL
        assert result.written is True
        assert [(c.field, c.before, c.after) for c in result.changes] == [("Completed", "no", "yes")]
        assert result.warnings == ()

    async def test_reopening(self, schema_routes: respx.MockRouter, service: JobNimbusService) -> None:
        mount_task(schema_routes, payloads.task(is_completed=True))
        result = await service.update_task(task_id=TASK_ID, completed=False)
        assert body_of(puts(schema_routes)[0]) == {"is_completed": False}
        assert [(c.before, c.after) for c in result.changes] == [("yes", "no")]

    async def test_a_task_already_in_that_state_is_not_written(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes)
        result = await service.update_task(task_id=TASK_ID, completed=False)
        assert puts(schema_routes) == []
        assert (result.written, result.changes, result.unchanged) == (False, (), ("Completed",))
        text = render_task_update(result)
        assert "Nothing was written to task" in text
        assert "Unchanged (they already held the new value): Completed." in text


class TestUpdateTaskDueDate:
    @staticmethod
    async def move(
        router: respx.MockRouter, service: JobNimbusService, record: dict[str, Any], due: str
    ) -> dict[str, Any]:
        mount_task(router, record)
        await service.update_task(task_id=TASK_ID, due=due)
        return body_of(puts(router)[0])

    async def test_a_task_with_a_length_keeps_it(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        record = payloads.task(date_start=START, date_end=START + 5400)
        body = await self.move(schema_routes, service, record, "2026-12-10")
        assert body == {"date_start": DUE_DEC_10_9AM, "date_end": DUE_DEC_10_9AM + 5400}

    async def test_a_task_that_ends_when_it_starts_gets_equal_dates(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        record = payloads.task(date_start=START, date_end=START)
        assert await self.move(schema_routes, service, record, "2026-12-10") == {
            "date_start": DUE_DEC_10_9AM,
            "date_end": DUE_DEC_10_9AM,
        }

    @pytest.mark.parametrize("old_end", [None, 0, START - 600])
    async def test_a_task_without_a_usable_end_gets_equal_dates(
        self, schema_routes: respx.MockRouter, service: JobNimbusService, old_end: int | None
    ) -> None:
        record = payloads.task(date_start=START, date_end=old_end)
        body = await self.move(schema_routes, service, record, "2026-12-10")
        assert body == {"date_start": DUE_DEC_10_9AM, "date_end": DUE_DEC_10_9AM}

    async def test_a_task_without_a_start_gets_equal_dates(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        record = payloads.task(date_start=0, date_end=START)
        body = await self.move(schema_routes, service, record, "2026-12-10")
        assert body == {"date_start": DUE_DEC_10_9AM, "date_end": DUE_DEC_10_9AM}

    async def test_a_time_in_the_due_value_is_kept(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        body = await self.move(schema_routes, service, payloads.task(), "2026-12-10T14:30")
        assert body == {"date_start": DUE_DEC_10_1430, "date_end": DUE_DEC_10_1430}

    async def test_both_dates_are_always_sent_together(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        for record in (payloads.task(), payloads.task(date_end=None), payloads.task(date_end=START + 60)):
            body = await self.move(schema_routes, service, record, "2026-12-10")
            assert set(body) == {"date_start", "date_end"}
            schema_routes.calls.reset()

    async def test_moving_earlier_works_too(self, schema_routes: respx.MockRouter, service: JobNimbusService) -> None:
        record = payloads.task(date_start=DUE_DEC_10_9AM, date_end=DUE_DEC_10_9AM + 3600)
        body = await self.move(schema_routes, service, record, "2026-12-01T10:00:00")
        assert body == {"date_start": START, "date_end": START + 3600}

    async def test_the_same_start_is_not_written(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes)
        result = await service.update_task(task_id=TASK_ID, due="2026-12-01T10:00")
        assert puts(schema_routes) == []
        assert (result.written, result.unchanged) == (False, ("Due",))

    async def test_the_result_shows_the_due_and_end_before_and_after(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes, payloads.task(date_start=START, date_end=START + 3600))
        result = await service.update_task(task_id=TASK_ID, due="2026-12-10")
        assert [(c.field, c.before, c.after) for c in result.changes] == [
            ("Due", "2026-12-01 10:00", "2026-12-10 09:00"),
            ("End", "2026-12-01 11:00", "2026-12-10 10:00"),
        ]

    async def test_a_bad_date_is_refused_before_anything_is_requested(
        self, router: respx.MockRouter, service: JobNimbusService
    ) -> None:
        with pytest.raises(InputError, match="not an ISO 8601 date"):
            await service.update_task(task_id=TASK_ID, due="next friday")
        assert router.calls.call_count == 0


class TestUpdateTaskText:
    async def test_title_and_description_follow_the_create_rules(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes)
        await service.update_task(
            task_id=TASK_ID, title="  Call   Acme\nagain ", description="  Ask about the permit.  "
        )
        assert body_of(puts(schema_routes)[0]) == {"title": "Call Acme again", "description": "Ask about the permit."}

    @pytest.mark.parametrize(
        ("changes", "message"),
        [
            ({"title": "   "}, "title is empty."),
            ({"title": "x" * 201}, "title is 201 characters; the limit is 200."),
            ({"description": "x" * 5001}, "description is longer than 5,000 characters."),
        ],
    )
    async def test_invalid_text_is_refused_before_anything_is_requested(
        self, router: respx.MockRouter, service: JobNimbusService, changes: dict[str, str], message: str
    ) -> None:
        with pytest.raises(InputError, match=message):
            await service.update_task(task_id=TASK_ID, **changes)
        assert router.calls.call_count == 0

    async def test_the_limits_are_inclusive(self, schema_routes: respx.MockRouter, service: JobNimbusService) -> None:
        mount_task(schema_routes)
        await service.update_task(task_id=TASK_ID, title="t" * 200, description="d" * 5000)
        assert len(body_of(puts(schema_routes)[0])["title"]) == 200

    async def test_an_empty_description_clears_it(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes, payloads.task(description="Old details"))
        result = await service.update_task(task_id=TASK_ID, description="")
        assert body_of(puts(schema_routes)[0]) == {"description": ""}
        assert [(c.field, c.before, c.after) for c in result.changes] == [("Description", "Old details", "(empty)")]

    async def test_unchanged_text_is_not_written(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes, payloads.task(description="Same"))
        result = await service.update_task(
            task_id=TASK_ID, title="Call Acme about  permit review", description=" Same ", completed=True
        )
        assert body_of(puts(schema_routes)[0]) == {"is_completed": True}
        assert result.unchanged == ("Title", "Description")


class TestUpdateTaskAssignee:
    async def test_the_assignee_replaces_the_owners_and_the_previous_ones_are_shown(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes)
        result = await service.update_task(task_id=TASK_ID, assignee="Dana Reyes")
        assert body_of(puts(schema_routes)[0]) == {"owners": [{"id": payloads.TEAMMATE_ID}]}
        assert result.previous_assignees == ("Alex Rivera",)
        assert [(c.field, c.before, c.after) for c in result.changes] == [("Assignees", "Alex Rivera", "Dana Reyes")]
        text = render_task_update(result)
        assert "| Assignees | Alex Rivera | Dana Reyes |" in text
        assert "Assignees were replaced: the task was assigned to Alex Rivera." in text
        assert "replaces everyone assigned to the task" in text

    async def test_me_means_the_actor(self, schema_routes: respx.MockRouter, service: JobNimbusService) -> None:
        mount_task(schema_routes, payloads.task(owners=[{"id": payloads.TEAMMATE_ID}]))
        await service.update_task(task_id=TASK_ID, assignee="me")
        assert body_of(puts(schema_routes)[0]) == {"owners": [{"id": payloads.ACTOR_ID}]}

    @pytest.mark.parametrize("who", ["Dana Reyes", "dana@example.com", "Dana"])
    async def test_the_assignee_is_found_by_name_email_or_part_of_a_name(
        self, schema_routes: respx.MockRouter, service: JobNimbusService, who: str
    ) -> None:
        mount_task(schema_routes)
        await service.update_task(task_id=TASK_ID, assignee=who)
        assert body_of(puts(schema_routes)[0]) == {"owners": [{"id": payloads.TEAMMATE_ID}]}

    async def test_several_current_assignees_are_all_replaced_by_one(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        owners = [{"id": payloads.ACTOR_ID}, {"id": payloads.TEAMMATE_ID}]
        mount_task(schema_routes, payloads.task(owners=owners))
        result = await service.update_task(task_id=TASK_ID, assignee="me")
        assert body_of(puts(schema_routes)[0]) == {"owners": [{"id": payloads.ACTOR_ID}]}
        assert result.previous_assignees == ("Alex Rivera", "Dana Reyes")
        assert "assigned to Alex Rivera, Dana Reyes" in render_task_update(result)

    async def test_the_only_current_assignee_is_not_written_again(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes)
        result = await service.update_task(task_id=TASK_ID, assignee="alex@example.com")
        assert puts(schema_routes) == []
        assert result.unchanged == ("Assignees",)

    async def test_an_unknown_assignee_is_refused_before_the_task_is_read(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        with pytest.raises(InputError, match="No JobNimbus user matches 'Nobody'"):
            await service.update_task(task_id=TASK_ID, assignee="Nobody")
        assert not any("/tasks/" in c.request.url.path for c in schema_routes.calls)

    async def test_a_mismatched_actor_refuses_the_write(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        service = make_service(actor_email="nobody@elsewhere.example")
        with pytest.raises(InputError, match="doesn't match any JobNimbus user"):
            await service.update_task(task_id=TASK_ID, completed=True)
        assert puts(schema_routes) == []


class TestUpdateTaskResult:
    async def test_several_changes_make_one_partial_put_and_one_table(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes)
        result = await service.update_task(
            task_id=TASK_ID, completed=True, due="2026-12-10", title="Call Acme back", assignee="Dana"
        )
        assert len(puts(schema_routes)) == 1
        assert set(body_of(puts(schema_routes)[0])) == {"is_completed", "date_start", "date_end", "title", "owners"}
        text = render_task_update(result)
        assert text.startswith("Updated task **Call Acme back** · jnid `tsk0000000000000001`.")
        assert "For: Smith Residence #1234 (`job0000000000000001`)" in text
        assert "| Field | Before | After |" in text
        assert "| Completed | no | yes |" in text
        assert "| Title | Call Acme about permit review | Call Acme back |" in text
        assert result.warnings == ()

    async def test_a_value_jobnimbus_did_not_keep_is_a_warning(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        mount_task(schema_routes, keep={"is_completed": False})
        result = await service.update_task(task_id=TASK_ID, completed=True, title="New title")
        assert result.warnings == ("JobNimbus didn't keep the new completed: it holds no, not yes.",)
        assert {c.field: c.after for c in result.changes} == {"Completed": "no", "Title": "New title"}
        assert "## Warnings" in render_task_update(result)

    async def test_an_answer_without_a_record_is_reported_as_unchecked(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        schema_routes.get(f"/tasks/{TASK_ID}").respond(json=payloads.task())
        schema_routes.put(f"/tasks/{TASK_ID}").respond(204)
        result = await service.update_task(task_id=TASK_ID, completed=True)
        assert result.warnings == ("JobNimbus didn't send the updated task back, so the new values weren't checked.",)
        assert [(c.field, c.after) for c in result.changes] == [("Completed", "yes")]

    async def test_json_output(self, schema_routes: respx.MockRouter, service: JobNimbusService) -> None:
        mount_task(schema_routes)
        data = json.loads(render_json(await service.update_task(task_id=TASK_ID, completed=True)))
        assert data["written"] is True
        assert data["changes"] == [{"field": "Completed", "before": "no", "after": "yes"}]
        assert data["related"][0]["id"] == payloads.JOB_ID
