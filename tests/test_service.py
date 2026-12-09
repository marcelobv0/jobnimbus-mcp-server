from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from httpx import Response

from jobnimbus_mcp import service as service_module
from jobnimbus_mcp.client import JobNimbusClient
from jobnimbus_mcp.config import Settings
from jobnimbus_mcp.errors import (
    BadRequestError,
    InputError,
    JobNimbusApiError,
    NotFoundError,
    WritesDisabledError,
)
from jobnimbus_mcp.filters import CustomFilter
from jobnimbus_mcp.schema import SchemaCache
from jobnimbus_mcp.service import JobNimbusService

from . import payloads
from .conftest import NOW, fixed_clock

NY = ZoneInfo("America/New_York")

ServiceFactory = Callable[..., JobNimbusService]


# --------------------------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------------------------


def ny_epoch(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=NY).timestamp())


def params_of(call: Any) -> dict[str, str]:
    """Query parameters of a recorded request, without the always-present `actor`."""
    return {k: v for k, v in call.request.url.params.items() if k != "actor"}


def filter_of(call: Any) -> dict[str, Any] | None:
    raw = call.request.url.params.get("filter")
    return json.loads(raw) if raw is not None else None


def clauses_of(call: Any) -> list[dict[str, Any]]:
    flt = filter_of(call)
    assert flt is not None
    return flt["must"]  # type: ignore[no-any-return]


def body_of(call: Any) -> dict[str, Any]:
    return json.loads(call.request.content)  # type: ignore[no-any-return]


def records_handler(records: list[dict[str, Any]], *, key: str = "results") -> Callable[[httpx.Request], Response]:
    """Answer like a JobNimbus list endpoint: slice `records` by `from` and `size`."""

    def handler(request: httpx.Request) -> Response:
        start = int(request.url.params["from"])
        size = int(request.url.params["size"])
        return Response(200, json={"count": len(records), key: records[start : start + size]})

    return handler


class MutableClock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def make_service(client: JobNimbusClient, settings: Settings) -> ServiceFactory:
    def build(
        *,
        service_settings: Settings | None = None,
        clock: Callable[[], datetime] = fixed_clock,
    ) -> JobNimbusService:
        return JobNimbusService(
            client,
            service_settings or settings,
            SchemaCache(client, ttl_seconds=900, clock=clock),
            clock=clock,
        )

    return build


@pytest.fixture
def service(
    schema_routes: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
) -> JobNimbusService:
    """A service for an account whose JOBNIMBUS_DEFAULT_WORKFLOW is Roofing."""
    return make_service(service_settings=make_settings(default_workflow="Roofing"))


@pytest.fixture
def jobs_route(schema_routes: respx.MockRouter) -> respx.Route:
    return schema_routes.get("/jobs").respond(json=payloads.results(payloads.job()))


def api_calls(router: respx.MockRouter, *, exclude_schema: bool = True) -> list[Any]:
    return [c for c in router.calls if not (exclude_schema and c.request.url.path.startswith("/api1/account/"))]


# --------------------------------------------------------------------------------------------------------
# search_jobs
# --------------------------------------------------------------------------------------------------------


class TestSearchJobsFilters:
    async def test_no_arguments_sends_no_filter_and_sorts_by_recent_update(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        result = await service.search_jobs()
        assert params_of(jobs_route.calls.last) == {
            "size": "25",
            "from": "0",
            "sort_field": "date_updated",
            "sort_direction": "desc",
        }
        assert [j.jnid for j in result.items] == [payloads.JOB_ID]
        assert result.total == 1

    async def test_workflow_becomes_a_canonical_term(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        await service.search_jobs(workflow=" roofing ")
        assert filter_of(jobs_route.calls.last) == {"must": [{"term": {"record_type_name": "Roofing"}}]}

    async def test_statuses_are_canonicalized_into_a_terms_clause(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.search_jobs(workflow="Roofing", statuses=["estimate sent", "PERMIT review", "Estimate Sent"])
        assert clauses_of(jobs_route.calls.last)[1] == {"terms": {"status_name": ["Estimate Sent", "Permit Review"]}}

    async def test_statuses_without_a_workflow_search_every_job_workflow(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.search_jobs(statuses=["lead", "job complete"])
        assert filter_of(jobs_route.calls.last) == {"must": [{"terms": {"status_name": ["Lead", "Job Complete"]}}]}

    async def test_unknown_status_fails_before_any_jobs_request(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        with pytest.raises(InputError, match="'Done' doesn't exist in 'Roofing'"):
            await service.search_jobs(workflow="Roofing", statuses=["Done"])
        assert not jobs_route.called

    async def test_unknown_workflow_lists_valid_ones(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        with pytest.raises(InputError, match="'Retail', 'Roofing'"):
            await service.search_jobs(workflow="Siding")
        assert not jobs_route.called

    async def test_number_is_an_exact_term_and_is_stripped(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.search_jobs(number=" 1234 ")
        assert filter_of(jobs_route.calls.last) == {"must": [{"term": {"number": "1234"}}]}

    async def test_blank_number_adds_no_clause(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        await service.search_jobs(number="   ")
        assert "filter" not in params_of(jobs_route.calls.last)

    @pytest.mark.parametrize(
        ("owner", "user_id"),
        [("me", payloads.ACTOR_ID), ("Dana Reyes", payloads.TEAMMATE_ID), ("dana@example.com", payloads.TEAMMATE_ID)],
    )
    async def test_owner_resolves_to_owners_id(
        self, service: JobNimbusService, jobs_route: respx.Route, owner: str, user_id: str
    ) -> None:
        await service.search_jobs(owner=owner)
        assert filter_of(jobs_route.calls.last) == {"must": [{"term": {"owners.id": user_id}}]}

    async def test_unknown_owner_is_an_input_error(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        with pytest.raises(InputError, match="No JobNimbus user matches 'Zed'"):
            await service.search_jobs(owner="Zed")
        assert not jobs_route.called

    async def test_date_ranges_use_new_york_day_bounds_in_epoch_seconds(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.search_jobs(
            created_after="2026-12-01",
            created_before="2026-12-03",
            updated_after="2026-12-04",
            updated_before="2026-12-05",
        )
        assert clauses_of(jobs_route.calls.last) == [
            {"range": {"date_created": {"gte": ny_epoch(2026, 12, 1), "lte": ny_epoch(2026, 12, 3, 23, 59, 59)}}},
            {"range": {"date_updated": {"gte": ny_epoch(2026, 12, 4), "lte": ny_epoch(2026, 12, 5, 23, 59, 59)}}},
        ]
        # Sanity check on the arithmetic itself: midnight in New York in December is 05:00 UTC.
        assert ny_epoch(2026, 12, 1) == int(datetime(2026, 12, 1, 5, 0, tzinfo=NOW.tzinfo).timestamp())

    async def test_open_ended_ranges_send_one_bound(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        await service.search_jobs(created_after="2026-12-01T08:30", updated_before="2026-12-05T12:00")
        assert clauses_of(jobs_route.calls.last) == [
            {"range": {"date_created": {"gte": ny_epoch(2026, 12, 1, 8, 30)}}},
            {"range": {"date_updated": {"gte": 1, "lte": ny_epoch(2026, 12, 5, 12, 0)}}},
        ]

    async def test_backwards_range_is_rejected(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        with pytest.raises(InputError, match="created range starts after it ends"):
            await service.search_jobs(created_after="2026-12-05", created_before="2026-12-01")
        assert not jobs_route.called

    async def test_bad_date_is_rejected(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        with pytest.raises(InputError, match="not an ISO 8601 date"):
            await service.search_jobs(updated_after="last week")

    async def test_every_filter_together_keeps_a_stable_clause_order(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.search_jobs(
            workflow="Roofing",
            statuses=["Estimate Sent"],
            number="1234",
            owner="me",
            created_after="2026-12-01",
            updated_before="2026-12-05",
        )
        assert filter_of(jobs_route.calls.last) == {
            "must": [
                {"term": {"record_type_name": "Roofing"}},
                {"terms": {"status_name": ["Estimate Sent"]}},
                {"term": {"number": "1234"}},
                {"term": {"owners.id": payloads.ACTOR_ID}},
                {"range": {"date_created": {"gte": ny_epoch(2026, 12, 1)}}},
                {"range": {"date_updated": {"gte": 1, "lte": ny_epoch(2026, 12, 5, 23, 59, 59)}}},
            ]
        }

    @pytest.mark.parametrize(
        ("sort", "field", "direction"),
        [
            ("updated_desc", "date_updated", "desc"),
            ("updated_asc", "date_updated", "asc"),
            ("created_desc", "date_created", "desc"),
            ("created_asc", "date_created", "asc"),
        ],
    )
    async def test_sort_mapping(
        self, service: JobNimbusService, jobs_route: respx.Route, sort: Any, field: str, direction: str
    ) -> None:
        await service.search_jobs(sort=sort)
        params = params_of(jobs_route.calls.last)
        assert (params["sort_field"], params["sort_direction"]) == (field, direction)

    async def test_paging_is_passed_through_and_reported(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").respond(json=payloads.results(payloads.job(), count=80))
        result = await service.search_jobs(limit=10, offset=20)
        params = params_of(route.calls.last)
        assert (params["size"], params["from"]) == ("10", "20")
        assert (result.total, result.offset, result.has_more, result.next_offset) == (80, 20, True, 21)

    @pytest.mark.parametrize(
        ("limit", "offset", "message"),
        [
            (0, 0, "limit must be between 1 and 100"),
            (101, 0, "limit must be between 1 and 100"),
            (10, -1, "offset can't be negative"),
            (100, 9_950, "first 10,000 matches"),
        ],
    )
    async def test_paging_bounds(
        self, service: JobNimbusService, jobs_route: respx.Route, limit: int, offset: int, message: str
    ) -> None:
        with pytest.raises(InputError, match=message):
            await service.search_jobs(limit=limit, offset=offset)
        assert not jobs_route.called

    async def test_a_short_page_without_a_count_is_the_last_page(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json={"results": [payloads.job(), payloads.job(payloads.JOB_ID_2)]})
        result = await service.search_jobs(offset=10)
        assert (result.total, result.total_is_exact, result.has_more, result.next_offset) == (12, True, False, None)

    async def test_a_full_page_without_a_count_means_there_may_be_more(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json={"results": [payloads.job(), payloads.job(payloads.JOB_ID_2)]})
        result = await service.search_jobs(limit=2, offset=10)
        assert (result.total, result.total_is_exact) == (13, False)
        assert (result.has_more, result.next_offset) == (True, 12)

    async def test_an_empty_page_without_a_count_is_the_end(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json={"results": []})
        result = await service.search_jobs(limit=2)
        assert (result.total, result.total_is_exact, result.has_more) == (0, True, False)

    async def test_an_exact_count_is_used_as_is(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(
            json=payloads.results(payloads.job(), payloads.job(payloads.JOB_ID_2), count=40)
        )
        result = await service.search_jobs(limit=2)
        assert (result.total, result.total_is_exact, result.has_more, result.next_offset) == (40, True, True, 2)


class TestSearchJobsText:
    @staticmethod
    def sample_jobs() -> list[dict[str, Any]]:
        return [
            payloads.job("j1", name="Smith Residence", city="Tampa"),
            payloads.job("j2", name="Jones House", city="Tampa"),
            payloads.job("j3", name="Smith Barn", city="Orlando"),
            payloads.job("j4", name="Smithson Villa", city="Tampa", address_line1="9 Bay St"),
            payloads.job("j5", name="Other", city="Miami", address_line1="1 Smith Way"),
        ]

    async def test_matches_on_the_client_side_and_reports_total_as_the_match_count(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").mock(side_effect=records_handler(self.sample_jobs()))
        result = await service.search_jobs(text="smith", limit=2)
        assert [j.jnid for j in result.items] == ["j1", "j3"]
        assert result.total == 4  # j1, j3, j4 (Smithson) and j5 (address)
        assert result.total_is_exact is True
        assert result.note is None
        assert result.has_more is True
        assert result.next_offset == 2
        assert route.call_count == 1

    async def test_every_word_must_match(self, service: JobNimbusService, schema_routes: respx.MockRouter) -> None:
        schema_routes.get("/jobs").mock(side_effect=records_handler(self.sample_jobs()))
        result = await service.search_jobs(text="  SMITH tampa ")
        assert [j.jnid for j in result.items] == ["j1", "j4"]

    async def test_offset_pages_through_the_matches(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").mock(side_effect=records_handler(self.sample_jobs()))
        result = await service.search_jobs(text="smith", limit=2, offset=2)
        assert [j.jnid for j in result.items] == ["j4", "j5"]
        assert result.has_more is False

    async def test_scan_requests_slim_fields_the_other_filters_and_sort(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").mock(side_effect=records_handler(self.sample_jobs()))
        await service.search_jobs(text="smith", workflow="Roofing", sort="created_asc")
        params = params_of(route.calls.last)
        assert filter_of(route.calls.last) == {"must": [{"term": {"record_type_name": "Roofing"}}]}
        assert params["size"] == "1000"
        assert params["sort_field"] == "date_created"
        assert params["sort_direction"] == "asc"
        assert {"jnid", "name", "address_line1", "status_name", "date_status_change"} <= set(
            params["fields"].split(",")
        )

    async def test_scan_note_appears_when_more_records_exist_past_the_limit(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(service_module, "TEXT_SCAN_LIMIT", 5)
        many = [payloads.job(f"j{n}", name=f"Smith {n}") for n in range(20)]
        route = schema_routes.get("/jobs").mock(side_effect=records_handler(many))
        result = await service.search_jobs(text="smith")
        assert route.call_count == 1
        assert params_of(route.calls.last)["size"] == "6"  # the limit plus one, to learn whether more exist
        assert [j.jnid for j in result.items] == ["j0", "j1", "j2", "j3", "j4"]
        assert result.total == 5
        assert result.total_is_exact is False
        assert result.note == (
            "The search read 5 jobs in the requested sort order and stopped before the end. "
            "Add filters, or change `sort`, to reach the rest."
        )

    async def test_no_note_when_exactly_the_limit_exists(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(service_module, "TEXT_SCAN_LIMIT", 5)
        exactly = [payloads.job(f"j{n}", name=f"Smith {n}") for n in range(5)]
        schema_routes.get("/jobs").mock(side_effect=records_handler(exactly))
        result = await service.search_jobs(text="smith")
        assert result.note is None
        assert result.total_is_exact is True
        assert result.total == 5

    async def test_the_scan_reads_matches_only_within_the_limit(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Record 5 (the sixth) matches, but it lies past the limit, so it is not returned.
        monkeypatch.setattr(service_module, "TEXT_SCAN_LIMIT", 5)
        records = [payloads.job(f"j{n}", name="Other") for n in range(5)] + [payloads.job("j5", name="Smith")]
        schema_routes.get("/jobs").mock(side_effect=records_handler(records))
        result = await service.search_jobs(text="smith")
        assert result.items == ()
        assert result.total_is_exact is False
        assert result.note is not None

    async def test_no_note_when_the_scan_reached_the_end_of_the_results(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(service_module, "TEXT_SCAN_LIMIT", 5)
        schema_routes.get("/jobs").mock(side_effect=records_handler(self.sample_jobs()[:3]))
        result = await service.search_jobs(text="smith")
        assert result.note is None
        assert result.total_is_exact is True

    async def test_blank_text_is_an_ordinary_search(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        await service.search_jobs(text="   ")
        assert params_of(jobs_route.calls.last)["size"] == "25"


class TestSearchJobsCustomFilters:
    @staticmethod
    def sent(route: respx.Route) -> dict[str, Any] | None:
        return filter_of(route.calls.last)

    async def test_a_dropdown_equals_filter_is_a_term_after_the_other_clauses(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.search_jobs(
            workflow="Roofing", custom_filters=[CustomFilter(field="roof type", op="equals", value="shingle")]
        )
        assert self.sent(jobs_route) == {
            "must": [{"term": {"record_type_name": "Roofing"}}, {"term": {"cf_string_1": "Shingle"}}]
        }

    async def test_filters_combine_and_not_equals_goes_to_must_not(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.search_jobs(
            custom_filters=[
                CustomFilter(field="Roof Type", op="not_equals", value="Metal"),
                CustomFilter(field="cf_long_1", op="gte", value=2000),
                CustomFilter(field="Permit Number", op="is_not_set"),
            ]
        )
        assert self.sent(jobs_route) == {
            "must": [{"range": {"cf_long_1": {"gte": 2000}}}],
            "must_not": [{"term": {"cf_string_1": "Metal"}}, {"wildcard": {"cf_string_2": "?*"}}],
        }

    async def test_a_bare_date_filter_covers_the_midnight_utc_day(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.search_jobs(custom_filters=[CustomFilter(field="Inspection Date", op="lte", value="2026-12-01")])
        assert self.sent(jobs_route) == {"must": [{"range": {"cf_date_1": {"lte": 1796083200 + 86399, "gt": 0}}}]}

    @pytest.mark.parametrize(
        ("flt", "message"),
        [
            (CustomFilter(field="Zebra", op="equals", value="x"), "There is no job custom field 'Zebra'"),
            (
                CustomFilter(field="Roof Type", op="equals", value="Thatch"),
                "Options: 'Flat', 'Metal', 'Shingle', 'Tile'",
            ),
            (CustomFilter(field="Roof Type", op="gt", value="a"), "Operator 'gt' doesn't work on"),
            (CustomFilter(field="Warranty Active", op="contains", value="x"), "Use `equals` with true or false"),
            (CustomFilter(field="Square Feet", op="equals"), "needs a `value`"),
        ],
    )
    async def test_a_bad_filter_is_an_input_error_and_nothing_is_requested(
        self, service: JobNimbusService, router: respx.MockRouter, flt: CustomFilter, message: str
    ) -> None:
        with pytest.raises(InputError, match=message):
            await service.search_jobs(custom_filters=[flt])
        assert api_calls(router) == []

    async def test_a_contact_field_is_not_a_job_filter(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="no job custom field 'Preferred Contact'"):
            await service.search_jobs(
                custom_filters=[CustomFilter(field="Preferred Contact", op="equals", value="Email")]
            )
        assert api_calls(router) == []

    async def test_the_filter_also_narrows_a_text_scan(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").mock(side_effect=records_handler([payloads.job("j1", name="Smith Barn")]))
        result = await service.search_jobs(
            text="smith", custom_filters=[CustomFilter(field="Roof Type", op="equals", value="Tile")]
        )
        assert self.sent(route) == {"must": [{"term": {"cf_string_1": "Tile"}}]}
        assert params_of(route.calls.last)["size"] == "1000"
        assert [j.jnid for j in result.items] == ["j1"]


class TestSearchJobsFields:
    async def test_named_fields_come_back_with_each_job_even_when_empty(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        result = await service.search_jobs(fields=["Roof Type", "inspection date"])
        (job,) = result.items
        assert [(f.name, f.value) for f in job.fields] == [("Roof Type", "Shingle"), ("Inspection Date", None)]
        assert "fields" not in params_of(jobs_route.calls.last)  # a normal page returns whole records

    async def test_without_fields_a_job_carries_none(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        (job,) = (await service.search_jobs()).items
        assert job.fields == ()

    async def test_a_text_scan_asks_for_the_named_fields_too(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").mock(side_effect=records_handler([payloads.job()]))
        result = await service.search_jobs(text="smith", fields=["Roof Type", "cf_long_1"])
        asked = params_of(route.calls.last)["fields"].split(",")
        assert {"cf_string_1", "cf_long_1", "name"} <= set(asked)
        assert [(f.name, f.value) for f in result.items[0].fields] == [("Roof Type", "Shingle"), ("Square Feet", 2400)]

    async def test_an_unknown_field_is_an_input_error_and_nothing_is_requested(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="no job custom field 'Zebra'"):
            await service.search_jobs(fields=["Zebra"])
        assert api_calls(router) == []

    async def test_fields_work_alongside_custom_filters_on_the_same_field(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        result = await service.search_jobs(
            custom_filters=[CustomFilter(field="Roof Type", op="in", value=["shingle", "TILE"])], fields=["Roof Type"]
        )
        assert filter_of(jobs_route.calls.last) == {"must": [{"terms": {"cf_string_1": ["Shingle", "Tile"]}}]}
        assert result.items[0].fields[0].value == "Shingle"


# --------------------------------------------------------------------------------------------------------
# get_job
# --------------------------------------------------------------------------------------------------------


class TestGetJob:
    async def test_resolves_by_jnid_and_loads_the_contact_by_default(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        job_route = router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        contact_route = router.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
        dossier = await service.get_job(payloads.JOB_ID)
        assert job_route.call_count == 1
        assert contact_route.call_count == 1
        assert dossier.job.summary.name == "Smith Residence"
        assert dossier.contact is not None
        assert dossier.contact.name == "Jane Smith"
        assert (dossier.notes, dossier.tasks, dossier.files) == (None, None, None)
        assert dossier.warnings == ()

    async def test_a_numeric_reference_searches_by_number_first(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        list_route = router.get("/jobs").respond(json=payloads.results(payloads.job()))
        dossier = await service.get_job("1234", include=())
        assert dossier.job.summary.jnid == payloads.JOB_ID
        assert list_route.call_count == 1
        assert filter_of(list_route.calls.last) == {"must": [{"term": {"number": "1234"}}]}
        assert params_of(list_route.calls.last)["size"] == "1"
        assert len(api_calls(router)) == 1  # no direct GET /jobs/1234

    async def test_a_jnid_that_is_not_found_directly_is_tried_as_a_number(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get("/jobs/AB-12").respond(404)
        list_route = router.get("/jobs").respond(json=payloads.results(payloads.job()))
        dossier = await service.get_job("AB-12", include=())
        assert dossier.job.summary.jnid == payloads.JOB_ID
        assert filter_of(list_route.calls.last) == {"must": [{"term": {"number": "AB-12"}}]}

    async def test_a_bad_request_on_the_direct_lookup_also_falls_back_to_the_number_search(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get("/jobs/AB-12").respond(400, json={"message": "bad id"})
        router.get("/jobs").respond(json=payloads.results(payloads.job()))
        assert (await service.get_job("AB-12", include=())).job.summary.jnid == payloads.JOB_ID

    async def test_number_not_found_gives_a_helpful_error(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get("/jobs").respond(json=payloads.results())
        router.get("/jobs/9999").respond(404)
        with pytest.raises(InputError) as caught:
            await service.get_job("9999")
        assert "No job has the jnid or number '9999'" in caught.value.message
        assert "jobnimbus_search_jobs" in caught.value.message

    async def test_a_numeric_reference_that_is_really_a_jnid_is_found_by_the_fallback(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get("/jobs").respond(json=payloads.results())
        router.get("/jobs/5551234").respond(json=payloads.job("5551234"))
        assert (await service.get_job("5551234", include=())).job.summary.jnid == "5551234"

    async def test_jnid_not_found_anywhere_gives_the_same_error(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get("/jobs/abc-ghost").respond(404)
        router.get("/jobs").respond(json=payloads.results())
        with pytest.raises(InputError, match="No job has the jnid or number 'abc-ghost'"):
            await service.get_job("abc-ghost")

    async def test_empty_reference(self, service: JobNimbusService, router: respx.MockRouter) -> None:
        with pytest.raises(InputError, match="Pass a job jnid or job number"):
            await service.get_job("   ")
        assert api_calls(router) == []

    async def test_all_sections_are_requested_with_the_right_filters(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        router.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
        notes = router.get("/activities").respond(json=payloads.results(payloads.activity(), key="activity"))
        tasks = router.get("/tasks").respond(json=payloads.results(payloads.task()))
        files = router.get("/files").respond(json=payloads.results(payloads.file_record(), key="files"))

        dossier = await service.get_job(payloads.JOB_ID, include=("contact", "notes", "tasks", "files"), notes_limit=7)

        related = {"must": [{"term": {"related.id": payloads.JOB_ID}}]}
        assert filter_of(notes.calls.last) == related
        assert params_of(notes.calls.last) == {
            "filter": notes.calls.last.request.url.params["filter"],
            "size": "7",
            "from": "0",
            "sort_field": "date_created",
            "sort_direction": "desc",
        }
        assert filter_of(tasks.calls.last) == {
            "must": [{"term": {"related.id": payloads.JOB_ID}}, {"term": {"is_completed": False}}]
        }
        assert (params_of(tasks.calls.last)["sort_field"], params_of(tasks.calls.last)["sort_direction"]) == (
            "date_start",
            "asc",
        )
        assert filter_of(files.calls.last) == related
        assert dossier.notes is not None
        assert dossier.tasks is not None
        assert dossier.files is not None
        assert dossier.contact is not None
        assert [n.text for n in dossier.notes.items] == ["Acme portal shows Permit Review."]
        assert [t.title for t in dossier.tasks.items] == ["Call Acme about permit review"]
        assert [f.filename for f in dossier.files.items] == ["Beacon-agreement-signed.pdf"]
        assert dossier.warnings == ()

    async def test_only_requested_sections_are_fetched(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        router.get("/activities").respond(json=payloads.results(payloads.activity(), key="activity"))
        await service.get_job(payloads.JOB_ID, include=("notes",))
        paths = [c.request.url.path for c in api_calls(router)]
        assert paths == [f"/api1/jobs/{payloads.JOB_ID}", "/api1/activities"]

    async def test_a_failing_files_request_becomes_a_warning_not_an_exception(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        router.get("/activities").respond(json=payloads.results(payloads.activity(), key="activity"))
        router.get("/files").respond(500, json={"message": "storage down"})
        dossier = await service.get_job(payloads.JOB_ID, include=("notes", "files"))
        assert dossier.files is None
        assert dossier.notes is not None
        assert len(dossier.warnings) == 1
        assert dossier.warnings[0].startswith("Couldn't load files:")
        assert "storage down" in dossier.warnings[0]

    async def test_a_missing_contact_becomes_a_warning(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        router.get(f"/contacts/{payloads.CONTACT_ID}").respond(404)
        dossier = await service.get_job(payloads.JOB_ID)
        assert dossier.contact is None
        assert dossier.warnings[0].startswith("Couldn't load the contact:")

    async def test_a_job_without_a_primary_contact_makes_no_contact_request(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job(primary=None, related=[]))
        dossier = await service.get_job(payloads.JOB_ID)
        assert dossier.contact is None
        assert dossier.warnings == ()
        assert len(api_calls(router)) == 1

    async def test_a_missing_job_is_not_a_warning(self, service: JobNimbusService, router: respx.MockRouter) -> None:
        router.get("/jobs/zzz").respond(404)
        router.get("/jobs").respond(json=payloads.results())
        with pytest.raises(InputError):
            await service.get_job("zzz")

    @pytest.mark.parametrize("notes_limit", [0, 51])
    async def test_notes_limit_bounds(
        self, service: JobNimbusService, router: respx.MockRouter, notes_limit: int
    ) -> None:
        with pytest.raises(InputError, match="notes_limit must be between 1 and 50"):
            await service.get_job(payloads.JOB_ID, notes_limit=notes_limit)
        assert api_calls(router) == []


class TestGetJobCustomFields:
    @staticmethod
    def pairs(dossier: Any) -> list[tuple[str, Any]]:
        return [(f.name, f.value) for f in dossier.job.fields]

    async def test_shows_every_field_that_has_a_value(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        dossier = await service.get_job(payloads.JOB_ID, include=())
        assert self.pairs(dossier) == [
            ("Roof Type", "Shingle"),
            ("Permit Number", "P-2026-0042"),
            ("Square Feet", 2400),
            ("Contract Value", 18500.5),
        ]
        first = dossier.job.fields[0]
        assert (first.key, first.type) == ("cf_string_1", "string")
        assert dossier.job.fields[3].is_currency is True

    async def test_include_empty_adds_the_fields_without_a_value(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        dossier = await service.get_job(payloads.JOB_ID, include=(), include_empty=True)
        assert [f.name for f in dossier.job.fields] == [
            "Roof Type",
            "Permit Number",
            "Square Feet",
            "Contract Value",
            "Inspection Date",
            "Warranty Active",
            "Internal Code",
        ]

    async def test_fields_limits_the_list_and_keeps_the_empty_ones_it_names(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        dossier = await service.get_job(
            payloads.JOB_ID, include=(), fields=["warranty active", "cf_string_2", "WARRANTY ACTIVE"]
        )
        assert self.pairs(dossier) == [("Warranty Active", False), ("Permit Number", "P-2026-0042")]

    async def test_a_date_field_is_a_calendar_date_and_an_unset_one_is_none(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job(cf_date_1=1796083200))
        dossier = await service.get_job(payloads.JOB_ID, include=(), fields=["Inspection Date"])
        assert self.pairs(dossier) == [("Inspection Date", date(2026, 12, 1))]

    async def test_an_unknown_field_names_the_valid_ones_and_makes_no_request(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match=r"Job custom fields: .*'Permit Number'.*'Roof Type'"):
            await service.get_job(payloads.JOB_ID, fields=["Zebra"])
        with pytest.raises(InputError, match=r"Did you mean: 'Roof Type'"):
            await service.get_job(payloads.JOB_ID, fields=["Roof Typ"])
        assert api_calls(router) == []

    async def test_contact_fields_are_not_job_fields(self, service: JobNimbusService, router: respx.MockRouter) -> None:
        with pytest.raises(InputError, match="Preferred Contact"):
            await service.get_job(payloads.JOB_ID, fields=["Preferred Contact"])


# --------------------------------------------------------------------------------------------------------
# list_stale_jobs
# --------------------------------------------------------------------------------------------------------


def stale_filter(field: str, days: int, statuses: list[str], workflow: str = "Roofing") -> dict[str, Any]:
    cutoff = int((NOW - timedelta(days=days)).timestamp())
    return {
        "must": [
            {"term": {"record_type_name": workflow}},
            {"terms": {"status_name": statuses}},
            {"range": {field: {"gte": 1, "lte": cutoff}}},
        ]
    }


class TestListStaleJobs:
    async def test_defaults_to_the_default_workflow_and_its_open_statuses(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        result = await service.list_stale_jobs()
        assert filter_of(jobs_route.calls.last) == stale_filter(
            "date_status_change", 7, ["Estimate Sent", "Permit Review"]
        )
        params = params_of(jobs_route.calls.last)
        assert (params["sort_field"], params["sort_direction"], params["size"]) == ("date_status_change", "asc", "50")
        assert result.workflow == "Roofing"
        assert result.statuses == ("Estimate Sent", "Permit Review")
        assert result.days == 7
        assert result.basis == "status_change"
        assert result.cutoff == NOW - timedelta(days=7)
        assert result.now == NOW

    async def test_cutoff_follows_days(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        result = await service.list_stale_jobs(days=30)
        assert clauses_of(jobs_route.calls.last)[2] == {
            "range": {"date_status_change": {"gte": 1, "lte": int((NOW - timedelta(days=30)).timestamp())}}
        }
        assert result.cutoff == NOW - timedelta(days=30)

    async def test_updated_basis_uses_date_updated(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        result = await service.list_stale_jobs(basis="updated")
        assert filter_of(jobs_route.calls.last) == stale_filter("date_updated", 7, ["Estimate Sent", "Permit Review"])
        assert params_of(jobs_route.calls.last)["sort_field"] == "date_updated"
        assert result.basis == "updated"

    async def test_explicit_arguments_override_the_defaults(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        result = await service.list_stale_jobs(workflow="retail", statuses=["lead"], limit=10, offset=5)
        assert filter_of(jobs_route.calls.last) == stale_filter("date_status_change", 7, ["Lead"], "Retail")
        assert (params_of(jobs_route.calls.last)["size"], params_of(jobs_route.calls.last)["from"]) == ("10", "5")
        assert result.workflow == "Retail"

    async def test_every_open_status_is_checked_and_closed_ones_are_left_out(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.list_stale_jobs()
        assert clauses_of(jobs_route.calls.last)[1] == {"terms": {"status_name": ["Estimate Sent", "Permit Review"]}}

    async def test_a_workflow_with_only_closed_statuses_asks_for_explicit_statuses(
        self, router: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        raw = payloads.account_settings()
        for status in raw["workflows"][1]["status"]:
            status["is_closed"] = True
        router.get("/account/settings").respond(json=raw)
        router.get("/account/users").respond(json=payloads.account_users())
        jobs = router.get("/jobs").respond(json=payloads.results())
        service = make_service(service_settings=make_settings(default_workflow="Retail"))
        with pytest.raises(InputError, match="has no open statuses"):
            await service.list_stale_jobs()
        assert not jobs.called

    async def test_no_workflow_and_no_default_is_an_error_that_lists_workflows(
        self, make_service: ServiceFactory, jobs_route: respx.Route
    ) -> None:
        with pytest.raises(
            InputError, match=r"Pass `workflow`, or set JOBNIMBUS_DEFAULT_WORKFLOW.*'Retail', 'Roofing'"
        ):
            await make_service().list_stale_jobs()
        assert not jobs_route.called

    async def test_unknown_status(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        with pytest.raises(InputError, match="Status 'Done' doesn't exist"):
            await service.list_stale_jobs(statuses=["Done"])

    @pytest.mark.parametrize("days", [0, 3651, -1])
    async def test_days_bounds(self, service: JobNimbusService, jobs_route: respx.Route, days: int) -> None:
        with pytest.raises(InputError, match="days must be between 1 and 3650"):
            await service.list_stale_jobs(days=days)
        assert not jobs_route.called


# --------------------------------------------------------------------------------------------------------
# count_jobs_by_status
# --------------------------------------------------------------------------------------------------------


class TestCountJobsByStatus:
    @staticmethod
    def with_status(*names: str | None) -> list[dict[str, Any]]:
        return [
            {"jnid": f"j{n}", **({"status_name": name} if name is not None else {})} for n, name in enumerate(names)
        ]

    async def test_aggregates_in_workflow_order_and_appends_unknown_statuses(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        records = self.with_status(
            "Job Complete", "Estimate Sent", "Mystery", "Estimate Sent", None, "Estimate Sent", "Mystery"
        )
        route = schema_routes.get("/jobs").mock(side_effect=records_handler(records))
        counts = await service.count_jobs_by_status()
        assert [(r.status, r.count, r.is_closed, r.in_workflow) for r in counts.rows] == [
            ("Estimate Sent", 3, False, True),
            ("Permit Review", 0, False, True),  # zero rows are kept
            ("Job Complete", 1, True, True),
            ("(no status)", 1, False, False),
            ("Mystery", 2, False, False),
        ]
        assert counts.total == 7
        assert counts.workflow == "Roofing"
        assert counts.truncated is False
        assert counts.filters == ()
        assert counts.as_of == NOW
        params = params_of(route.calls.last)
        assert params["fields"] == "jnid,status_name"
        assert params["size"] == "1000"
        assert filter_of(route.calls.last) == {"must": [{"term": {"record_type_name": "Roofing"}}]}

    async def test_date_filters_are_sent_and_described(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").mock(side_effect=records_handler([]))
        counts = await service.count_jobs_by_status(
            workflow="retail",
            created_after="2026-01-01",
            status_changed_after="2026-12-01",
            status_changed_before="2026-12-05",
        )
        assert filter_of(route.calls.last) == {
            "must": [
                {"term": {"record_type_name": "Retail"}},
                {"range": {"date_created": {"gte": ny_epoch(2026, 1, 1)}}},
                {
                    "range": {
                        "date_status_change": {"gte": ny_epoch(2026, 12, 1), "lte": ny_epoch(2026, 12, 5, 23, 59, 59)}
                    }
                },
            ]
        }
        assert counts.filters == ("created on or after 2026-01-01", "status changed 2026-12-01 to 2026-12-05")
        assert [r.status for r in counts.rows] == ["Lead"]

    async def test_pages_through_more_than_one_page_of_jobs(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        records = self.with_status(*(["Estimate Sent"] * 1500))
        route = schema_routes.get("/jobs").mock(side_effect=records_handler(records))
        counts = await service.count_jobs_by_status()
        assert counts.total == 1500
        assert counts.rows[0].count == 1500
        assert route.call_count == 2

    async def test_truncated_flag_at_the_scan_ceiling(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        records = self.with_status(*(["Estimate Sent"] * 10_000))
        route = schema_routes.get("/jobs").mock(side_effect=records_handler(records + records[:1]))
        counts = await service.count_jobs_by_status()
        assert counts.total == 10_000
        assert counts.truncated is True
        assert route.call_count == 10

    async def test_no_workflow_and_no_default(self, make_service: ServiceFactory, jobs_route: respx.Route) -> None:
        with pytest.raises(InputError, match="Pass `workflow`"):
            await make_service().count_jobs_by_status()
        assert not jobs_route.called


# --------------------------------------------------------------------------------------------------------
# contacts
# --------------------------------------------------------------------------------------------------------


class TestSearchContacts:
    @staticmethod
    def sample_contacts() -> list[dict[str, Any]]:
        def person(jnid: str, first: str, last: str, **overrides: Any) -> dict[str, Any]:
            return payloads.contact(
                jnid,
                display_name=f"{first} {last}",
                first_name=first,
                last_name=last,
                email=f"{jnid}@example.net",
                **overrides,
            )

        return [
            person("c1", "Jane", "Smith", mobile_phone="(813) 555-0142"),
            person("c2", "Jane", "Jones", mobile_phone="+1 727 555 0199"),
            person("c3", "Bob", "Smith", mobile_phone="", home_phone="813.555.0142"),
        ]

    async def test_no_filters_lists_recent_contacts(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/contacts").respond(json=payloads.results(payloads.contact(), count=40))
        result = await service.search_contacts()
        assert params_of(route.calls.last) == {
            "size": "25",
            "from": "0",
            "sort_field": "date_updated",
            "sort_direction": "desc",
        }
        assert result.total == 40
        assert result.items[0].name == "Jane Smith"

    @staticmethod
    def name_clause(word: str) -> dict[str, Any]:
        """The clause a name word becomes: a first or last name that starts with it, or a display name or company."""
        return {
            "bool": {
                "should": [
                    {"wildcard": {"display_name": f"*{word}*"}},
                    {"wildcard": {"first_name": f"{word}*"}},
                    {"wildcard": {"last_name": f"{word}*"}},
                    {"wildcard": {"company": f"*{word}*"}},
                ]
            }
        }

    async def test_email_is_sent_as_typed_without_lowercasing(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/contacts").respond(json=payloads.results(payloads.contact()))
        result = await service.search_contacts(email="  Jane.Smith@Example.NET ")
        assert filter_of(route.calls.last) == {"must": [{"term": {"email": "Jane.Smith@Example.NET"}}]}
        assert params_of(route.calls.last)["size"] == "25"  # an email search is a normal page, not a scan
        assert route.call_count == 1
        assert [c.jnid for c in result.items] == [payloads.CONTACT_ID]

    async def test_text_is_matched_by_jobnimbus_as_one_normal_page(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/contacts").respond(json=payloads.results(payloads.contact(), count=40))
        result = await service.search_contacts(text="  Jane ", limit=10, offset=20)
        assert route.call_count == 1
        assert filter_of(route.calls.last) == {"must": [self.name_clause("jane")]}
        assert {k: v for k, v in params_of(route.calls.last).items() if k != "filter"} == {
            "size": "10",
            "from": "20",
            "sort_field": "date_updated",
            "sort_direction": "desc",
        }
        assert result.total == 40  # JobNimbus counted every match, not just one page of a scan
        assert result.total_is_exact is True
        assert result.note is None

    async def test_every_word_of_the_text_must_match(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/contacts").respond(json=payloads.results())
        await service.search_contacts(text="Smith   JANE")
        assert filter_of(route.calls.last) == {"must": [self.name_clause("smith"), self.name_clause("jane")]}

    async def test_wildcard_characters_in_the_text_match_literally(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/contacts").respond(json=payloads.results())
        await service.search_contacts(text="a*b?c")
        assert filter_of(route.calls.last) == {"must": [self.name_clause("a\\*b\\?c")]}

    @pytest.mark.parametrize("text", ["", "   "])
    async def test_blank_text_adds_no_filter(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, text: str
    ) -> None:
        route = schema_routes.get("/contacts").respond(json=payloads.results())
        await service.search_contacts(text=text)
        assert "filter" not in params_of(route.calls.last)

    async def test_email_and_text_are_both_sent_to_jobnimbus(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/contacts").respond(json=payloads.results(payloads.contact()))
        await service.search_contacts(email="C2@EXAMPLE.net", text="jones")
        assert route.call_count == 1
        assert filter_of(route.calls.last) == {
            "must": [{"term": {"email": "C2@EXAMPLE.net"}}, self.name_clause("jones")]
        }
        assert params_of(route.calls.last)["size"] == "25"

    async def test_a_phone_search_scans_and_matches_across_formats_and_phone_fields(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/contacts").mock(side_effect=records_handler(self.sample_contacts()))
        result = await service.search_contacts(phone="+1 (813) 555-0142")
        assert [c.jnid for c in result.items] == ["c1", "c3"]
        assert params_of(route.calls.last)["size"] == "1000"
        assert "mobile_phone" in params_of(route.calls.last)["fields"].split(",")
        assert "filter" not in params_of(route.calls.last)

    async def test_a_phone_scan_still_applies_the_name_and_email_filters_in_jobnimbus(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/contacts").mock(side_effect=records_handler(self.sample_contacts()))
        result = await service.search_contacts(text="bob", email="c3@example.net", phone="813-555-0142")
        assert filter_of(route.calls.last) == {"must": [{"term": {"email": "c3@example.net"}}, self.name_clause("bob")]}
        assert params_of(route.calls.last)["size"] == "1000"
        assert route.call_count == 1
        # The fake server ignores the filter, so only the phone comparison narrows the records here.
        assert [c.jnid for c in result.items] == ["c1", "c3"]

    @pytest.mark.parametrize("phone", ["555-014", "123", "abc"])
    async def test_phone_with_fewer_than_seven_digits_is_an_error(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, phone: str
    ) -> None:
        route = schema_routes.get("/contacts").mock(side_effect=records_handler([]))
        with pytest.raises(InputError, match="phone needs at least 7 digits"):
            await service.search_contacts(phone=phone)
        assert not route.called

    async def test_scan_note_when_more_contacts_exist_past_the_limit(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(service_module, "TEXT_SCAN_LIMIT", 3)
        many = [payloads.contact(f"c{n}", display_name=f"Jane {n}") for n in range(10)]
        route = schema_routes.get("/contacts").mock(side_effect=records_handler(many))
        result = await service.search_contacts(phone="813-555-0142")
        assert params_of(route.calls.last)["size"] == "4"
        assert result.total == 3
        assert result.total_is_exact is False
        assert result.note is not None
        assert result.note.startswith("The search read 3 contacts in the requested sort order and stopped")

    async def test_no_scan_note_when_exactly_the_limit_exists(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(service_module, "TEXT_SCAN_LIMIT", 3)
        exactly = [payloads.contact(f"c{n}", display_name=f"Jane {n}") for n in range(3)]
        schema_routes.get("/contacts").mock(side_effect=records_handler(exactly))
        result = await service.search_contacts(phone="813-555-0142")
        assert result.note is None
        assert result.total_is_exact is True


class TestGetContact:
    async def test_loads_the_contact_and_its_jobs_via_related_id(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
        jobs = router.get("/jobs").respond(json=payloads.results(payloads.job(), count=1))
        dossier = await service.get_contact(payloads.CONTACT_ID)
        assert filter_of(jobs.calls.last) == {"must": [{"term": {"related.id": payloads.CONTACT_ID}}]}
        params = params_of(jobs.calls.last)
        assert (params["size"], params["sort_field"], params["sort_direction"]) == ("25", "date_updated", "desc")
        assert dossier.contact.summary.name == "Jane Smith"
        assert dossier.jobs is not None
        assert [j.jnid for j in dossier.jobs.items] == [payloads.JOB_ID]
        assert dossier.warnings == ()

    async def test_jobs_can_be_skipped(self, service: JobNimbusService, router: respx.MockRouter) -> None:
        router.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
        dossier = await service.get_contact(payloads.CONTACT_ID, include_jobs=False)
        assert dossier.jobs is None
        assert len(api_calls(router)) == 1

    async def test_a_failing_jobs_request_is_a_warning(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
        router.get("/jobs").respond(400, json={"message": "bad filter"})
        dossier = await service.get_contact(payloads.CONTACT_ID)
        assert dossier.jobs is None
        assert dossier.warnings[0].startswith("Couldn't load the contact's jobs:")

    async def test_a_missing_contact_raises(self, service: JobNimbusService, router: respx.MockRouter) -> None:
        router.get("/contacts/ghost").respond(404)
        with pytest.raises(NotFoundError):
            await service.get_contact("ghost")

    async def test_an_invalid_id_never_reaches_the_network(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="not a valid JobNimbus contact jnid"):
            await service.get_contact("../account")
        assert api_calls(router) == []

    async def test_custom_fields_with_a_value_are_shown_by_default(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact(cf_string_10="Email"))
        dossier = await service.get_contact(payloads.CONTACT_ID, include_jobs=False)
        assert [(f.name, f.key, f.value) for f in dossier.contact.fields] == [
            ("Preferred Contact", "cf_string_10", "Email")
        ]

    async def test_include_empty_and_fields_for_a_contact(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
        plain = await service.get_contact(payloads.CONTACT_ID, include_jobs=False)
        empty = await service.get_contact(payloads.CONTACT_ID, include_jobs=False, include_empty=True)
        named = await service.get_contact(payloads.CONTACT_ID, include_jobs=False, fields=["preferred contact"])
        assert plain.contact.fields == ()
        assert [(f.name, f.value) for f in empty.contact.fields] == [("Preferred Contact", None)]
        assert [(f.name, f.value) for f in named.contact.fields] == [("Preferred Contact", None)]

    async def test_an_unknown_contact_field_is_an_input_error_and_makes_no_contact_request(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="Preferred Contact"):
            await service.get_contact(payloads.CONTACT_ID, fields=["Roof Type"])
        assert api_calls(router) == []


# --------------------------------------------------------------------------------------------------------
# tasks and activities
# --------------------------------------------------------------------------------------------------------


@pytest.fixture
def tasks_route(schema_routes: respx.MockRouter) -> respx.Route:
    return schema_routes.get("/tasks").respond(json=payloads.results(payloads.task()))


@pytest.fixture
def activities_route(schema_routes: respx.MockRouter) -> respx.Route:
    return schema_routes.get("/activities").respond(json=payloads.results(payloads.activity(), key="activity"))


class TestListTasks:
    async def test_defaults_to_my_open_tasks_soonest_first(
        self, service: JobNimbusService, tasks_route: respx.Route
    ) -> None:
        result = await service.list_tasks()
        assert filter_of(tasks_route.calls.last) == {
            "must": [{"term": {"owners.id": payloads.ACTOR_ID}}, {"term": {"is_completed": False}}]
        }
        params = params_of(tasks_route.calls.last)
        assert (params["sort_field"], params["sort_direction"], params["size"]) == ("date_start", "asc", "25")
        assert [t.title for t in result.items] == ["Call Acme about permit review"]

    @pytest.mark.parametrize("assignee", ["anyone", "Anyone", "everyone", "ALL", "any", None])
    async def test_anyone_drops_the_owner_filter(
        self, service: JobNimbusService, tasks_route: respx.Route, assignee: str | None
    ) -> None:
        await service.list_tasks(assignee=assignee)
        assert filter_of(tasks_route.calls.last) == {"must": [{"term": {"is_completed": False}}]}

    async def test_assignee_by_name(self, service: JobNimbusService, tasks_route: respx.Route) -> None:
        await service.list_tasks(assignee="dana")
        assert clauses_of(tasks_route.calls.last)[0] == {"term": {"owners.id": payloads.TEAMMATE_ID}}

    async def test_completed_none_drops_the_completion_filter(
        self, service: JobNimbusService, tasks_route: respx.Route
    ) -> None:
        await service.list_tasks(completed=None)
        assert filter_of(tasks_route.calls.last) == {"must": [{"term": {"owners.id": payloads.ACTOR_ID}}]}

    async def test_completed_true(self, service: JobNimbusService, tasks_route: respx.Route) -> None:
        await service.list_tasks(assignee="anyone", completed=True)
        assert filter_of(tasks_route.calls.last) == {"must": [{"term": {"is_completed": True}}]}

    async def test_no_filters_at_all_sends_no_filter_param(
        self, service: JobNimbusService, tasks_route: respx.Route
    ) -> None:
        await service.list_tasks(assignee="anyone", completed=None)
        assert "filter" not in params_of(tasks_route.calls.last)

    async def test_due_range_filters_on_date_start(self, service: JobNimbusService, tasks_route: respx.Route) -> None:
        # date_start is set on 99% of tasks and date_end on 25%, so date_end would miss most of them.
        await service.list_tasks(due_from="2026-12-01", due_to="2026-12-05")
        assert clauses_of(tasks_route.calls.last)[1] == {
            "range": {"date_start": {"gte": ny_epoch(2026, 12, 1), "lte": ny_epoch(2026, 12, 5, 23, 59, 59)}}
        }
        assert "date_end" not in json.dumps(clauses_of(tasks_route.calls.last))
        assert params_of(tasks_route.calls.last)["sort_field"] == "date_start"

    async def test_a_task_without_date_end_is_still_listed_with_its_start_as_the_due_time(
        self, service: JobNimbusService, tasks_route: respx.Route
    ) -> None:
        tasks_route.respond(
            json=payloads.results(
                payloads.task("tsk1", date_start=payloads.TS_NOV_20, date_end=0),
                payloads.task("tsk2", date_start=payloads.TS_NOV_20, date_end=payloads.TS_DEC_01),
                payloads.task("tsk3", date_start=payloads.TS_DEC_01, date_end=None),
            )
        )
        result = await service.list_tasks(due_from="2026-11-01")
        assert [(t.jnid, t.due_at) for t in result.items] == [
            ("tsk1", datetime(2026, 11, 20, 10, tzinfo=NY)),
            ("tsk2", datetime(2026, 12, 1, 10, tzinfo=NY)),
            ("tsk3", datetime(2026, 12, 1, 10, tzinfo=NY)),
        ]

    async def test_job_filters_on_related_id(self, service: JobNimbusService, tasks_route: respx.Route) -> None:
        await service.list_tasks(job=payloads.JOB_ID)
        assert {"term": {"related.id": payloads.JOB_ID}} in clauses_of(tasks_route.calls.last)

    async def test_invalid_job_id(self, service: JobNimbusService, tasks_route: respx.Route) -> None:
        with pytest.raises(InputError, match="not a valid JobNimbus job jnid"):
            await service.list_tasks(job="a b")
        assert not tasks_route.called

    async def test_task_type_is_validated_and_canonicalized(
        self, service: JobNimbusService, tasks_route: respx.Route
    ) -> None:
        await service.list_tasks(task_type="follow  UP")
        assert {"term": {"record_type_name": "Follow Up"}} in clauses_of(tasks_route.calls.last)

    @pytest.mark.parametrize("task_type", ["Visit", "Old Type"])
    async def test_unknown_or_inactive_task_type(
        self, service: JobNimbusService, tasks_route: respx.Route, task_type: str
    ) -> None:
        with pytest.raises(InputError, match="Valid task types: 'Follow Up'"):
            await service.list_tasks(task_type=task_type)
        assert not tasks_route.called

    async def test_every_filter_together_keeps_a_stable_clause_order(
        self, service: JobNimbusService, tasks_route: respx.Route
    ) -> None:
        await service.list_tasks(
            assignee="me",
            due_to="2026-12-05",
            completed=False,
            job=payloads.JOB_ID,
            task_type="Follow Up",
            limit=5,
            offset=10,
        )
        assert clauses_of(tasks_route.calls.last) == [
            {"term": {"owners.id": payloads.ACTOR_ID}},
            {"range": {"date_start": {"gte": 1, "lte": ny_epoch(2026, 12, 5, 23, 59, 59)}}},
            {"term": {"is_completed": False}},
            {"term": {"related.id": payloads.JOB_ID}},
            {"term": {"record_type_name": "Follow Up"}},
        ]
        assert (params_of(tasks_route.calls.last)["size"], params_of(tasks_route.calls.last)["from"]) == ("5", "10")

    async def test_me_without_an_actor_is_an_error(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        route = schema_routes.get("/tasks").respond(json=payloads.results())
        service = make_service(service_settings=make_settings(actor_email=None))
        with pytest.raises(InputError, match="JOBNIMBUS_ACTOR_EMAIL"):
            await service.list_tasks()
        assert not route.called


class TestListActivities:
    async def test_defaults(self, service: JobNimbusService, activities_route: respx.Route) -> None:
        result = await service.list_activities()
        params = params_of(activities_route.calls.last)
        assert params == {"size": "20", "from": "0", "sort_field": "date_created", "sort_direction": "desc"}
        assert result.items[0].text == "Acme portal shows Permit Review."

    async def test_author_type_job_and_dates(self, service: JobNimbusService, activities_route: respx.Route) -> None:
        await service.list_activities(
            job=payloads.JOB_ID,
            created_after="2026-12-01",
            author="me",
            activity_type="site update",
            include_status_changes=False,
        )
        assert clauses_of(activities_route.calls.last) == [
            {"term": {"related.id": payloads.JOB_ID}},
            {"range": {"date_created": {"gte": ny_epoch(2026, 12, 1)}}},
            {"term": {"created_by": payloads.ACTOR_ID}},
            {"term": {"record_type_name": "Site Update"}},
            {"term": {"is_status_change": False}},
        ]

    async def test_status_changes_are_included_by_default(
        self, service: JobNimbusService, activities_route: respx.Route
    ) -> None:
        await service.list_activities(author="dana")
        assert filter_of(activities_route.calls.last) == {"must": [{"term": {"created_by": payloads.TEAMMATE_ID}}]}

    async def test_unknown_activity_type(self, service: JobNimbusService, activities_route: respx.Route) -> None:
        with pytest.raises(InputError, match="Valid activity types: 'Note', 'Site Update'"):
            await service.list_activities(activity_type="Memo")
        assert not activities_route.called

    async def test_job_id_is_validated(self, service: JobNimbusService, activities_route: respx.Route) -> None:
        with pytest.raises(InputError):
            await service.list_activities(job="../x")

    async def test_limit_bounds(self, service: JobNimbusService, activities_route: respx.Route) -> None:
        with pytest.raises(InputError, match="limit must be between"):
            await service.list_activities(limit=101)


# --------------------------------------------------------------------------------------------------------
# writes
# --------------------------------------------------------------------------------------------------------


@pytest.fixture
def clock() -> MutableClock:
    return MutableClock()


@pytest.fixture
def write_env(schema_routes: respx.MockRouter) -> respx.MockRouter:
    """Router with the schema, the target job, and POST endpoints for notes and tasks mounted."""
    schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
    schema_routes.post("/activities", name="post_activities").respond(json={"jnid": "act0000000000000009"})
    schema_routes.post("/tasks", name="post_tasks").respond(json={"jnid": "tsk0000000000000009"})
    return schema_routes


def posts_to(router: respx.MockRouter, path: str) -> list[Any]:
    return [c for c in router.calls if c.request.method == "POST" and c.request.url.path == f"/api1{path}"]


class TestAddNote:
    async def test_blocked_when_writes_are_disabled_and_makes_no_requests(
        self, router: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(write_kinds=frozenset()))
        with pytest.raises(WritesDisabledError, match="add 'notes' to JOBNIMBUS_ALLOW_WRITES"):
            await service.add_note(job=payloads.JOB_ID, note="hello")
        assert router.calls.call_count == 0

    async def test_the_tasks_kind_alone_does_not_allow_notes(
        self, router: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(write_kinds=frozenset({"tasks", "fields"})))
        with pytest.raises(WritesDisabledError, match="Writing notes is turned off"):
            await service.add_note(job=payloads.JOB_ID, note="hello")
        assert router.calls.call_count == 0

    async def test_writes_disabled_error_is_an_input_error(self) -> None:
        assert issubclass(WritesDisabledError, InputError)

    async def test_post_body_has_the_suffix_the_type_and_the_job(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        result = await service.add_note(job=payloads.JOB_ID, note="  Called Acme, waiting on review.  ")
        (call,) = posts_to(write_env, "/activities")
        assert body_of(call) == {
            "note": "Called Acme, waiting on review.\n(logged via Claude)",
            "record_type_name": "Note",
            "primary": {"id": payloads.JOB_ID},
        }
        assert call.request.url.params["actor"] == payloads.ACTOR_EMAIL
        assert result.kind == "note"
        assert result.jnid == "act0000000000000009"
        assert result.duplicate is False
        assert result.job.id == payloads.JOB_ID
        assert result.job.name == "Smith Residence"
        assert result.created_at == NOW
        assert dict(result.details)["Type"] == "Note"

    async def test_an_empty_suffix_setting_leaves_the_text_alone(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(note_suffix=""))
        await service.add_note(job=payloads.JOB_ID, note="Plain")
        assert body_of(posts_to(write_env, "/activities")[0])["note"] == "Plain"

    async def test_a_custom_suffix(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(note_suffix="(via bot)"))
        await service.add_note(job=payloads.JOB_ID, note="Text")
        assert body_of(posts_to(write_env, "/activities")[0])["note"] == "Text\n(via bot)"

    async def test_note_type_comes_from_settings(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(note_type="site update"))
        await service.add_note(job=payloads.JOB_ID, note="Text")
        assert body_of(posts_to(write_env, "/activities")[0])["record_type_name"] == "Site Update"

    async def test_the_argument_beats_the_setting(self, service: JobNimbusService, write_env: respx.MockRouter) -> None:
        await service.add_note(job=payloads.JOB_ID, note="Text", activity_type="Site Update")
        assert body_of(posts_to(write_env, "/activities")[0])["record_type_name"] == "Site Update"

    async def test_falls_back_to_the_type_named_note(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(note_type=None))
        await service.add_note(job=payloads.JOB_ID, note="Text")
        assert body_of(posts_to(write_env, "/activities")[0])["record_type_name"] == "Note"

    async def test_no_note_type_and_no_type_named_note_is_an_error(
        self, router: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        raw = payloads.account_settings()
        raw["activityTypes"] = [{"ActivityTypeId": 8, "TypeName": "Site Update", "IsActive": True}]
        router.get("/account/settings").respond(json=raw)
        router.get("/account/users").respond(json=payloads.account_users())
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        service = make_service(service_settings=make_settings(note_type=None))
        with pytest.raises(InputError, match=r"No activity type is set for notes.*'Site Update'"):
            await service.add_note(job=payloads.JOB_ID, note="Text")
        assert posts_to(router, "/activities") == []

    async def test_unknown_activity_type_argument(self, service: JobNimbusService, write_env: respx.MockRouter) -> None:
        with pytest.raises(InputError, match="activity type named 'Memo'"):
            await service.add_note(job=payloads.JOB_ID, note="Text", activity_type="Memo")
        assert posts_to(write_env, "/activities") == []

    @pytest.mark.parametrize("note", ["", "   ", "\n\t"])
    async def test_an_empty_note_is_rejected_before_any_request(
        self, service: JobNimbusService, router: respx.MockRouter, note: str
    ) -> None:
        with pytest.raises(InputError, match="note is empty"):
            await service.add_note(job=payloads.JOB_ID, note=note)
        assert router.calls.call_count == 0

    async def test_a_note_over_5000_characters_is_rejected(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match=r"note is 5,001 characters; the limit is 5,000"):
            await service.add_note(job=payloads.JOB_ID, note="x" * 5001)
        assert router.calls.call_count == 0

    async def test_a_note_of_exactly_5000_characters_is_accepted(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await service.add_note(job=payloads.JOB_ID, note=" " + "x" * 5000 + " ")
        assert len(posts_to(write_env, "/activities")) == 1

    @pytest.mark.parametrize("job", ["../account", "a b"])
    async def test_a_job_reference_that_matches_nothing_is_rejected_without_a_post(
        self, service: JobNimbusService, write_env: respx.MockRouter, job: str
    ) -> None:
        write_env.get("/jobs").respond(json=payloads.results())
        with pytest.raises(InputError, match="No job has the jnid or number"):
            await service.add_note(job=job, note="Text")
        assert posts_to(write_env, "/activities") == []

    async def test_a_missing_job_is_an_input_error_and_nothing_is_posted(
        self, service: JobNimbusService, router: respx.MockRouter
    ) -> None:
        router.get("/jobs/ghost").respond(404)
        router.get("/jobs").respond(json=payloads.results())
        with pytest.raises(InputError, match="No job has the jnid or number 'ghost'"):
            await service.add_note(job="ghost", note="Text")
        assert posts_to(router, "/activities") == []

    async def test_an_empty_post_response_gives_no_jnid(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        schema_routes.post("/activities").respond(200, content=b"")
        result = await make_service().add_note(job=payloads.JOB_ID, note="Text")
        assert result.jnid is None


class TestAddNoteDuplicates:
    @pytest.fixture
    def timed_service(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, clock: MutableClock
    ) -> JobNimbusService:
        return make_service(clock=clock)

    async def test_a_repeat_within_ten_minutes_returns_the_first_result(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, clock: MutableClock
    ) -> None:
        first = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        clock.advance(minutes=9, seconds=59)
        second = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert first.duplicate is False
        assert second.duplicate is True
        assert second.jnid == first.jnid
        assert second.created_at == first.created_at
        assert len(posts_to(write_env, "/activities")) == 1

    async def test_the_match_ignores_case_and_whitespace(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme today")
        again = await timed_service.add_note(job=payloads.JOB_ID, note="  called   acme TODAY ")
        assert again.duplicate is True
        assert len(posts_to(write_env, "/activities")) == 1

    async def test_after_eleven_minutes_the_note_is_posted_again(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, clock: MutableClock
    ) -> None:
        await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        clock.advance(minutes=11)
        again = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert again.duplicate is False
        assert len(posts_to(write_env, "/activities")) == 2

    async def test_different_text_is_not_a_duplicate(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        other = await timed_service.add_note(job=payloads.JOB_ID, note="Called Beacon")
        assert other.duplicate is False
        assert len(posts_to(write_env, "/activities")) == 2

    async def test_the_same_text_on_another_job_is_not_a_duplicate(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        write_env.get(f"/jobs/{payloads.JOB_ID_2}").respond(json=payloads.job(payloads.JOB_ID_2))
        await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        other = await timed_service.add_note(job=payloads.JOB_ID_2, note="Called Acme")
        assert other.duplicate is False
        assert body_of(posts_to(write_env, "/activities")[1])["primary"] == {"id": payloads.JOB_ID_2}

    async def test_a_different_activity_type_is_not_a_duplicate(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        other = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme", activity_type="Site Update")
        assert other.duplicate is False

    async def test_a_failed_post_is_not_remembered(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory, clock: MutableClock
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        post = schema_routes.post("/activities")
        post.side_effect = [Response(400, json={"message": "nope"}), Response(200, json={"jnid": "act1"})]
        service = make_service(clock=clock)
        with pytest.raises(BadRequestError):
            await service.add_note(job=payloads.JOB_ID, note="Called Acme")
        retry = await service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert retry.duplicate is False
        assert retry.jnid == "act1"
        assert post.call_count == 2


# --- create_task -----------------------------------------------------------------------------------------


class TestCreateTask:
    async def test_blocked_when_writes_are_disabled(
        self, router: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(write_kinds=frozenset()))
        with pytest.raises(WritesDisabledError, match="add 'tasks' to JOBNIMBUS_ALLOW_WRITES"):
            await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10")
        assert router.calls.call_count == 0

    async def test_the_notes_kind_alone_does_not_allow_tasks(
        self, router: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(write_kinds=frozenset({"notes"})))
        with pytest.raises(WritesDisabledError, match="Writing tasks is turned off"):
            await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10")
        assert router.calls.call_count == 0

    async def test_post_body_for_a_bare_due_date(self, service: JobNimbusService, write_env: respx.MockRouter) -> None:
        result = await service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        (call,) = posts_to(write_env, "/tasks")
        nine_am = ny_epoch(2026, 12, 10, 9, 0)
        assert body_of(call) == {
            "title": "Call Acme",
            "record_type_name": "Follow Up",
            "record_type": 5,
            "date_start": nine_am,
            "date_end": nine_am,
            "related": [{"id": payloads.JOB_ID}],
            "owners": [{"id": payloads.ACTOR_ID}],
        }
        assert call.request.url.params["actor"] == payloads.ACTOR_EMAIL
        assert result.kind == "task"
        assert result.jnid == "tsk0000000000000009"
        assert result.duplicate is False
        assert dict(result.details) == {
            "Title": "Call Acme",
            "Due": "2026-12-10 09:00",
            "Assignee": "Alex Rivera",
            "Type": "Follow Up",
        }

    async def test_the_default_due_time_is_9am_local_not_utc(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10")
        assert body_of(posts_to(write_env, "/tasks")[0])["date_end"] == int(
            datetime(2026, 12, 10, 14, 0, tzinfo=NOW.tzinfo).timestamp()
        )

    async def test_an_explicit_time_is_kept(self, service: JobNimbusService, write_env: respx.MockRouter) -> None:
        await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10T14:30")
        assert body_of(posts_to(write_env, "/tasks")[0])["date_start"] == ny_epoch(2026, 12, 10, 14, 30)

    async def test_the_title_has_its_whitespace_collapsed(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await service.create_task(job=payloads.JOB_ID, title="  Call   Acme \n about\tpermits ", due="2026-12-10")
        assert body_of(posts_to(write_env, "/tasks")[0])["title"] == "Call Acme about permits"

    async def test_description_is_included_only_when_given(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await service.create_task(job=payloads.JOB_ID, title="A", due="2026-12-10", description="  Details  ")
        await service.create_task(job=payloads.JOB_ID, title="B", due="2026-12-10", description="   ")
        first, second = (body_of(c) for c in posts_to(write_env, "/tasks"))
        assert first["description"] == "Details"
        assert "description" not in second

    async def test_assignee_by_name(self, service: JobNimbusService, write_env: respx.MockRouter) -> None:
        result = await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10", assignee="Dana Reyes")
        assert body_of(posts_to(write_env, "/tasks")[0])["owners"] == [{"id": payloads.TEAMMATE_ID}]
        assert dict(result.details)["Assignee"] == "Dana Reyes"

    async def test_unknown_assignee(self, service: JobNimbusService, write_env: respx.MockRouter) -> None:
        with pytest.raises(InputError, match="No JobNimbus user matches"):
            await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10", assignee="Zed")
        assert posts_to(write_env, "/tasks") == []

    async def test_task_type_argument_is_validated_and_canonicalized(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10", task_type="follow up")
        body = body_of(posts_to(write_env, "/tasks")[0])
        assert (body["record_type_name"], body["record_type"]) == ("Follow Up", 5)

    async def test_unknown_task_type_lists_the_valid_ones(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match=r"task type named 'Visit'. Valid task types: 'Follow Up'"):
            await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10", task_type="Visit")
        assert posts_to(write_env, "/tasks") == []

    async def test_with_no_configured_type_the_only_active_type_is_used(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        service = make_service(service_settings=make_settings(task_type=None))
        await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10")
        assert body_of(posts_to(write_env, "/tasks")[0])["record_type_name"] == "Follow Up"

    async def test_with_no_configured_type_and_several_active_types_it_asks_for_one(
        self, router: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> None:
        raw = payloads.account_settings()
        raw["taskTypes"][1]["IsActive"] = True
        router.get("/account/settings").respond(json=raw)
        router.get("/account/users").respond(json=payloads.account_users())
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        service = make_service(service_settings=make_settings(task_type=None))
        with pytest.raises(InputError, match=r"No default task type is set.*'Follow Up', 'Old Type'"):
            await service.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10")
        assert posts_to(router, "/tasks") == []

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"title": "   "}, "title is empty"),
            ({"title": "x" * 201}, "title is 201 characters; the limit is 200"),
            ({"description": "d" * 5001}, "description is longer than 5,000"),
            ({"due": "next week"}, "not an ISO 8601 date"),
            ({"due": ""}, "Date is empty"),
        ],
    )
    async def test_invalid_input_is_rejected_before_any_request(
        self, service: JobNimbusService, router: respx.MockRouter, kwargs: dict[str, Any], message: str
    ) -> None:
        arguments: dict[str, Any] = {"job": payloads.JOB_ID, "title": "Call", "due": "2026-12-10"} | kwargs
        with pytest.raises(InputError, match=message):
            await service.create_task(**arguments)
        assert router.calls.call_count == 0

    async def test_a_title_of_exactly_200_characters_is_accepted(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await service.create_task(job=payloads.JOB_ID, title="t" * 200, due="2026-12-10")
        assert len(posts_to(write_env, "/tasks")) == 1

    async def test_an_unknown_job_is_rejected_without_a_post(
        self, service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        write_env.get("/jobs").respond(json=payloads.results())
        with pytest.raises(InputError, match="No job has the jnid or number 'a b'"):
            await service.create_task(job="a b", title="Call", due="2026-12-10")
        assert posts_to(write_env, "/tasks") == []


class TestCreateTaskDuplicates:
    @pytest.fixture
    def timed_service(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, clock: MutableClock
    ) -> JobNimbusService:
        return make_service(clock=clock)

    async def test_a_repeat_within_ten_minutes_posts_once(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, clock: MutableClock
    ) -> None:
        first = await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        clock.advance(minutes=5)
        second = await timed_service.create_task(job=payloads.JOB_ID, title="  call  acme ", due="2026-12-10")
        assert second.duplicate is True
        assert second.jnid == first.jnid
        assert len(posts_to(write_env, "/tasks")) == 1

    async def test_after_eleven_minutes_it_posts_again(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, clock: MutableClock
    ) -> None:
        await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        clock.advance(minutes=11)
        again = await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        assert again.duplicate is False
        assert len(posts_to(write_env, "/tasks")) == 2

    @pytest.mark.parametrize(
        "other",
        [{"due": "2026-12-11"}, {"assignee": "Dana Reyes"}, {"title": "Call Beacon"}],
        ids=["due", "assignee", "title"],
    )
    async def test_a_change_in_due_assignee_or_title_is_a_new_task(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, other: dict[str, str]
    ) -> None:
        await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        arguments: dict[str, Any] = {"job": payloads.JOB_ID, "title": "Call Acme", "due": "2026-12-10"} | other
        result = await timed_service.create_task(**arguments)
        assert result.duplicate is False
        assert len(posts_to(write_env, "/tasks")) == 2

    async def test_notes_and_tasks_do_not_collide(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        await timed_service.add_note(job=payloads.JOB_ID, note="Call Acme")
        task = await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        assert task.duplicate is False


# --- pending writes: a failure that may have saved the record ----------------------------------------------


def started_epoch() -> int:
    return int(NOW.timestamp())


class TestPendingWrites:
    @pytest.fixture
    def timed_service(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, clock: MutableClock
    ) -> JobNimbusService:
        return make_service(clock=clock)

    @pytest.fixture
    def check_route(self, write_env: respx.MockRouter) -> respx.Route:
        """The GET the service makes to look for a record that may already be saved."""
        return write_env.get("/activities").respond(json=payloads.results())

    @staticmethod
    def saved_note(body: str, jnid: str = "act0000000000000042", created: int | None = None) -> dict[str, Any]:
        return {"jnid": jnid, "note": body, "date_created": created if created is not None else started_epoch() + 1}

    async def test_timeout_then_retry_finds_the_saved_note_and_does_not_post_again(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, clock: MutableClock
    ) -> None:
        post = posts_route(write_env, "/activities")
        post.side_effect = httpx.ReadTimeout("slow")
        with pytest.raises(JobNimbusApiError):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        write_env.get("/activities").respond(json=payloads.results(self.saved_note("Called Acme\n(logged via Claude)")))
        clock.advance(seconds=30)
        retry = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert retry.duplicate is True
        assert retry.jnid == "act0000000000000042"
        assert len(posts_to(write_env, "/activities")) == 1

    async def test_timeout_then_retry_not_found_posts_once_more(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, check_route: respx.Route
    ) -> None:
        post = posts_route(write_env, "/activities")
        post.side_effect = [httpx.ReadTimeout("slow"), Response(200, json={"jnid": "act1"})]
        with pytest.raises(JobNimbusApiError):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        retry = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert retry.duplicate is False
        assert retry.jnid == "act1"
        assert check_route.call_count == 1
        assert post.call_count == 2

    async def test_a_502_is_pending_and_the_retry_checks_first(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, check_route: respx.Route
    ) -> None:
        post = posts_route(write_env, "/activities")
        post.side_effect = [Response(502), Response(200, json={"jnid": "act2"})]
        with pytest.raises(JobNimbusApiError) as caught:
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert caught.value.status == 502
        retry = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert retry.jnid == "act2"
        assert check_route.call_count == 1

    async def test_a_400_is_not_pending_so_the_retry_posts_without_checking(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, check_route: respx.Route
    ) -> None:
        post = posts_route(write_env, "/activities")
        post.side_effect = [Response(400, json={"message": "bad"}), Response(200, json={"jnid": "act3"})]
        with pytest.raises(BadRequestError):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        retry = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert retry.jnid == "act3"
        assert not check_route.called

    async def test_a_failing_check_refuses_to_post_and_says_why(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        post = posts_route(write_env, "/activities")
        post.side_effect = httpx.ReadTimeout("slow")
        write_env.get("/activities").respond(500)
        with pytest.raises(JobNimbusApiError):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        with pytest.raises(InputError, match="An earlier attempt at this exact write failed partway"):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert post.call_count == 1

    async def test_cancellation_marks_the_write_pending(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, check_route: respx.Route
    ) -> None:
        post = posts_route(write_env, "/activities")
        outcomes = iter([None, Response(200, json={"jnid": "act4"})])

        def respond(request: httpx.Request) -> Response:
            outcome = next(outcomes)
            if outcome is None:
                raise asyncio.CancelledError
            return outcome

        post.side_effect = respond
        with pytest.raises(asyncio.CancelledError):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        retry = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert check_route.call_count == 1
        assert retry.jnid == "act4"

    async def test_the_check_asks_for_recent_records_on_the_job(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter, check_route: respx.Route
    ) -> None:
        post = posts_route(write_env, "/activities")
        post.side_effect = [httpx.ReadTimeout("slow"), Response(200, json={"jnid": "act5"})]
        with pytest.raises(JobNimbusApiError):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        call = check_route.calls.last
        assert filter_of(call) == {
            "must": [
                {"term": {"related.id": payloads.JOB_ID}},
                {"range": {"date_created": {"gte": started_epoch() - 300}}},
            ]
        }
        params = params_of(call)
        assert (params["size"], params["sort_field"], params["sort_direction"]) == ("50", "date_created", "desc")

    async def test_a_saved_note_is_matched_by_its_text_only(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        post = posts_route(write_env, "/activities")
        post.side_effect = [httpx.ReadTimeout("slow"), Response(200, json={"jnid": "act6"})]
        write_env.get("/activities").respond(json=payloads.results(self.saved_note("Something else entirely")))
        with pytest.raises(JobNimbusApiError):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        retry = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert retry.duplicate is False
        assert retry.jnid == "act6"

    async def test_after_a_found_record_a_third_call_is_a_plain_duplicate(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        posts_route(write_env, "/activities").side_effect = httpx.ReadTimeout("slow")
        checks = write_env.get("/activities").respond(
            json=payloads.results(self.saved_note("Called Acme\n(logged via Claude)"))
        )
        with pytest.raises(JobNimbusApiError):
            await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        third = await timed_service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert third.duplicate is True
        assert checks.call_count == 1

    async def test_a_pending_task_is_matched_by_title_and_due_time(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        due = ny_epoch(2026, 12, 10, 9, 0)
        posts_route(write_env, "/tasks").side_effect = httpx.ReadTimeout("slow")
        saved = {"jnid": "tsk0000000000000077", "title": "call  acme", "date_end": due, "date_created": started_epoch()}
        write_env.get("/tasks").respond(json=payloads.results(saved))
        with pytest.raises(JobNimbusApiError):
            await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        retry = await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        assert retry.duplicate is True
        assert retry.jnid == "tsk0000000000000077"
        assert len(posts_to(write_env, "/tasks")) == 1

    async def test_a_pending_task_with_another_due_time_is_not_a_match(
        self, timed_service: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        post = posts_route(write_env, "/tasks")
        post.side_effect = [httpx.ReadTimeout("slow"), Response(200, json={"jnid": "tsk9"})]
        other = {"jnid": "tsk0000000000000077", "title": "Call Acme", "date_end": 1, "date_start": 1}
        write_env.get("/tasks").respond(json=payloads.results(other))
        with pytest.raises(JobNimbusApiError):
            await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        retry = await timed_service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        assert retry.duplicate is False
        assert retry.jnid == "tsk9"

    async def test_a_response_that_is_not_an_object_leaves_the_jnid_unknown(
        self, write_env: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        posts_route(write_env, "/activities").respond(json=["unexpected"])
        result = await make_service().add_note(job=payloads.JOB_ID, note="Called Acme")
        assert result.jnid is None
        assert result.duplicate is False


def posts_route(router: respx.MockRouter, path: str) -> respx.Route:
    """The POST route for `path` that `write_env` mounted."""
    return router.routes[f"post_{path.strip('/')}"]


class TestWritesSkipAutomations:
    async def test_notes_and_tasks_skip_automations_and_notifications_by_default(
        self, write_env: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        service = make_service()
        await service.add_note(job=payloads.JOB_ID, note="Called Acme")
        await service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        for path in ("/activities", "/tasks"):
            (call,) = posts_to(write_env, path)
            assert call.request.url.params["skip"] == "automation,notification"
            assert call.request.url.params["actor"] == payloads.ACTOR_EMAIL

    async def test_reads_never_carry_skip(self, service: JobNimbusService, jobs_route: respx.Route) -> None:
        await service.search_jobs()
        assert "skip" not in jobs_route.calls.last.request.url.params

    async def test_run_automations_leaves_skip_off(
        self, write_env: respx.MockRouter, make_settings: Callable[..., Settings]
    ) -> None:
        loud = make_settings(run_automations=True)

        async def no_sleep(_seconds: float) -> None:
            return None

        async with JobNimbusClient(loud, sleep=no_sleep) as client:
            service = JobNimbusService(
                client, loud, SchemaCache(client, ttl_seconds=900, clock=fixed_clock), clock=fixed_clock
            )
            await service.add_note(job=payloads.JOB_ID, note="Called Acme")
            await service.create_task(job=payloads.JOB_ID, title="Call Acme", due="2026-12-10")
        for path in ("/activities", "/tasks"):
            (call,) = posts_to(write_env, path)
            assert "skip" not in call.request.url.params


# --- job numbers, actor checks, paging inference, default workflow -----------------------------------------


class TestJobNumbersInWrites:
    async def test_add_note_accepts_a_job_number(
        self, write_env: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        by_number = write_env.get("/jobs").respond(json=payloads.results(payloads.job()))
        result = await make_service().add_note(job="1234", note="Called Acme")
        assert filter_of(by_number.calls.last) == {"must": [{"term": {"number": "1234"}}]}
        assert body_of(posts_to(write_env, "/activities")[0])["primary"] == {"id": payloads.JOB_ID}
        assert result.job.id == payloads.JOB_ID
        assert result.job.number == "1234"

    async def test_create_task_accepts_a_job_number(
        self, write_env: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        write_env.get("/jobs").respond(json=payloads.results(payloads.job()))
        result = await make_service().create_task(job="1234", title="Call Acme", due="2026-12-10")
        assert body_of(posts_to(write_env, "/tasks")[0])["related"] == [{"id": payloads.JOB_ID}]
        assert result.job.id == payloads.JOB_ID

    async def test_a_numbered_note_and_a_note_by_jnid_are_the_same_write(
        self, write_env: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        write_env.get("/jobs").respond(json=payloads.results(payloads.job()))
        service = make_service()
        await service.add_note(job="1234", note="Called Acme")
        again = await service.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert again.duplicate is True
        assert len(posts_to(write_env, "/activities")) == 1


class TestJobNumbersInReads:
    async def test_list_tasks_resolves_a_job_number(
        self, service: JobNimbusService, router: respx.MockRouter, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job()))
        tasks = schema_routes.get("/tasks").respond(json=payloads.results())
        await service.list_tasks(job="1234", assignee="anyone")
        assert clauses_of(tasks.calls.last)[-2:] == [
            {"term": {"is_completed": False}},
            {"term": {"related.id": payloads.JOB_ID}},
        ]

    async def test_list_activities_resolves_a_job_number(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job()))
        activities = schema_routes.get("/activities").respond(json=payloads.results())
        await service.list_activities(job="1234")
        assert clauses_of(activities.calls.last)[0] == {"term": {"related.id": payloads.JOB_ID}}

    async def test_an_unknown_job_number_in_list_tasks_is_an_input_error(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results())
        schema_routes.get("/jobs/9999").respond(404)
        tasks = schema_routes.get("/tasks").respond(json=payloads.results())
        with pytest.raises(InputError, match="No job has the jnid or number '9999'"):
            await service.list_tasks(job="9999")
        assert not tasks.called


class TestActorMismatch:
    @pytest.fixture
    def mismatched(
        self, write_env: respx.MockRouter, make_service: ServiceFactory, make_settings: Callable[..., Settings]
    ) -> JobNimbusService:
        return make_service(service_settings=make_settings(actor_email="nobody@elsewhere.example"))

    async def test_add_note_refuses_and_posts_nothing(
        self, mismatched: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match=r"JOBNIMBUS_ACTOR_EMAIL \(nobody@elsewhere.example\) doesn't match"):
            await mismatched.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert posts_to(write_env, "/activities") == []

    async def test_create_task_refuses_and_posts_nothing(
        self, mismatched: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="doesn't match any JobNimbus user"):
            await mismatched.create_task(job=payloads.JOB_ID, title="Call", due="2026-12-10", assignee="Alex")
        assert posts_to(write_env, "/tasks") == []

    async def test_the_check_happens_before_the_job_is_looked_up(
        self, mismatched: JobNimbusService, write_env: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError):
            await mismatched.add_note(job=payloads.JOB_ID, note="Called Acme")
        assert not any(c.request.url.path.startswith("/api1/jobs") for c in write_env.calls)


class TestPagingInference:
    async def test_the_limit_comes_from_the_caller_not_a_default(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        # Three records of a requested five: a short page, so this is the end.
        schema_routes.get("/jobs").respond(json={"results": [payloads.job(f"j{n}") for n in range(3)]})
        result = await service.search_jobs(limit=5)
        assert (result.total, result.total_is_exact, result.has_more) == (3, True, False)

    async def test_an_inexact_total_stops_at_the_paging_cap(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json={"results": [payloads.job(), payloads.job(payloads.JOB_ID_2)]})
        result = await service.search_jobs(limit=2, offset=9_998)
        assert (result.total, result.total_is_exact) == (10_001, False)
        assert result.has_more is False  # nothing past the 10,000th match can be requested
        assert result.next_offset is None
        assert result.note is not None
        assert "first 10,000" in result.note

    async def test_exactly_ten_thousand_matches_has_no_note_and_no_more(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job(), count=10_000))
        result = await service.search_jobs(limit=1, offset=9_999)
        assert (result.total, result.has_more, result.note) == (10_000, False, None)

    async def test_more_than_ten_thousand_matches_get_a_note_on_the_first_page(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job(), count=25_000))
        result = await service.search_jobs(limit=1)
        assert result.has_more is True
        assert result.note == (
            "25,000 records match, but JobNimbus pages through the first 10,000 only. Add filters to reach the rest."
        )

    async def test_the_last_reachable_page_before_the_cap_still_has_more(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job(), count=25_000))
        result = await service.search_jobs(limit=1, offset=9_998)
        assert (result.has_more, result.next_offset) == (True, 9_999)


class TestDefaultWorkflowRules:
    async def test_the_setting_applies_when_it_is_named_in_any_case(
        self, make_service: ServiceFactory, make_settings: Callable[..., Settings], jobs_route: respx.Route
    ) -> None:
        service = make_service(service_settings=make_settings(default_workflow="retail"))
        await service.list_stale_jobs()
        assert clauses_of(jobs_route.calls.last)[0] == {"term": {"record_type_name": "Retail"}}

    async def test_an_explicit_workflow_beats_the_setting(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.list_stale_jobs(workflow="roofing")
        assert clauses_of(jobs_route.calls.last)[0] == {"term": {"record_type_name": "Roofing"}}
        await service.list_stale_jobs(workflow="Retail")
        clauses = clauses_of(jobs_route.calls.last)
        assert clauses[0] == {"term": {"record_type_name": "Retail"}}
        assert clauses[1] == {"terms": {"status_name": ["Lead"]}}  # Retail's open statuses

    async def test_explicit_statuses_beat_the_open_statuses(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        await service.list_stale_jobs(statuses=["Job Complete"])
        assert clauses_of(jobs_route.calls.last)[1] == {"terms": {"status_name": ["Job Complete"]}}

    async def test_a_default_workflow_that_does_not_exist_lists_the_real_ones(
        self, make_service: ServiceFactory, make_settings: Callable[..., Settings], jobs_route: respx.Route
    ) -> None:
        service = make_service(service_settings=make_settings(default_workflow="Siding"))
        with pytest.raises(InputError, match="Roofing"):
            await service.count_jobs_by_status()
        assert not jobs_route.called

    async def test_the_only_job_workflow_is_used_without_a_setting(
        self, router: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        raw = payloads.account_settings()
        raw["workflows"] = [wf for wf in raw["workflows"] if wf["name"] != "Retail"]
        router.get("/account/settings").respond(json=raw)
        router.get("/account/users").respond(json=payloads.account_users())
        route = router.get("/jobs").mock(side_effect=records_handler([]))
        counts = await make_service().count_jobs_by_status()
        assert counts.workflow == "Roofing"
        assert filter_of(route.calls.last) == {"must": [{"term": {"record_type_name": "Roofing"}}]}
        stale = await make_service().list_stale_jobs()
        assert stale.workflow == "Roofing"
        assert stale.statuses == ("Estimate Sent", "Permit Review")


class TestCountCustomFilters:
    async def test_the_filter_is_sent_and_described_after_the_date_filters(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").mock(side_effect=records_handler([]))
        counts = await service.count_jobs_by_status(
            created_after="2026-01-01",
            custom_filters=[
                CustomFilter(field="Roof Type", op="equals", value="shingle"),
                CustomFilter(field="Permit Number", op="is_not_set"),
            ],
        )
        assert filter_of(route.calls.last) == {
            "must": [
                {"term": {"record_type_name": "Roofing"}},
                {"range": {"date_created": {"gte": ny_epoch(2026, 1, 1)}}},
                {"term": {"cf_string_1": "Shingle"}},
            ],
            "must_not": [{"wildcard": {"cf_string_2": "?*"}}],
        }
        assert counts.filters == ("created on or after 2026-01-01", "Roof Type is Shingle", "Permit Number is not set")

    async def test_an_invalid_filter_is_an_input_error_and_nothing_is_scanned(
        self, service: JobNimbusService, jobs_route: respx.Route
    ) -> None:
        with pytest.raises(InputError, match="isn't an option of the dropdown 'Roof Type'"):
            await service.count_jobs_by_status(
                custom_filters=[CustomFilter(field="Roof Type", op="equals", value="Thatch")]
            )
        assert not jobs_route.called

    async def test_the_workflow_argument_wins_over_the_default(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").mock(side_effect=records_handler([]))
        counts = await service.count_jobs_by_status(workflow="Retail")
        assert counts.workflow == "Retail"
        assert filter_of(route.calls.last) == {"must": [{"term": {"record_type_name": "Retail"}}]}


class TestCountScanOrder:
    async def test_the_scan_reads_oldest_first_so_the_cap_drops_the_newest(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        route = schema_routes.get("/jobs").mock(
            side_effect=records_handler([{"jnid": "j1", "status_name": "Estimate Sent"}])
        )
        await service.count_jobs_by_status()
        params = params_of(route.calls.last)
        assert (params["sort_field"], params["sort_direction"]) == ("date_created", "asc")
        assert params["fields"] == "jnid,status_name"
