"""Custom field writes: checking values, comparing them with the record, and the job and contact tools."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from jobnimbus_mcp.errors import InputError, UnexpectedResponseError, WritesDisabledError
from jobnimbus_mcp.fieldwrites import (
    MAX_FIELDS_PER_CALL,
    TEXT_MAX_CHARS,
    ExpectedField,
    current_value,
    plan_expected,
    plan_values,
    same_value,
    show_value,
    stale_fields,
    stored_value,
)
from jobnimbus_mcp.formatting import render_field_update, render_json
from jobnimbus_mcp.schema import AccountSchema
from jobnimbus_mcp.service import JobNimbusService

from . import payloads
from .conftest import NOW, ServiceFactory

NY = ZoneInfo("America/New_York")
NOON_DEC_05 = 1_796_490_000  # 2026-12-05 12:00 in America/New_York (17:00 UTC).
MIDNIGHT_UTC_DEC_05 = 1_796_428_800  # How an import may have stored the same calendar day.
TITLES = {
    "cf_string_1": "Roof Type",
    "cf_string_2": "Permit Number",
    "cf_long_1": "Square Feet",
    "cf_double_1": "Contract Value",
    "cf_date_1": "Inspection Date",
    "cf_boolean_1": "Warranty Active",
    "cf_string_3": "Internal Code",
    "cf_string_10": "Preferred Contact",
}


@pytest.fixture
def schema() -> AccountSchema:
    return AccountSchema.from_api(payloads.account_settings(), payloads.account_users(), fetched_at=NOW)


def plan_one(schema: AccountSchema, name: str, value: Any, object_type: str = "job") -> Any:
    (planned,) = plan_values(schema, {name: value}, object_type, NY)
    return planned


# --------------------------------------------------------------------------------------------------------
# Checking and converting values, one type at a time
# --------------------------------------------------------------------------------------------------------


class TestTextValues:
    def test_text_is_trimmed(self, schema: AccountSchema) -> None:
        planned = plan_one(schema, "Permit Number", "  P-9  ")
        assert (planned.value, planned.payload, planned.cleared) == ("P-9", "P-9", False)

    def test_line_breaks_are_normalized(self, schema: AccountSchema) -> None:
        assert plan_one(schema, "Permit Number", "a\r\nb").payload == "a\nb"

    def test_the_length_cap_is_inclusive(self, schema: AccountSchema) -> None:
        assert plan_one(schema, "Permit Number", "x" * TEXT_MAX_CHARS).payload == "x" * TEXT_MAX_CHARS
        with pytest.raises(InputError, match=r"4,001 characters; the limit is 4,000"):
            plan_one(schema, "Permit Number", "x" * (TEXT_MAX_CHARS + 1))

    @pytest.mark.parametrize("raw", [12, 1.5, True, ["a"]])
    def test_only_text_is_accepted(self, schema: AccountSchema, raw: Any) -> None:
        with pytest.raises(InputError, match="'Permit Number' is a text field"):
            plan_one(schema, "Permit Number", raw)


class TestDropdownValues:
    @pytest.mark.parametrize(("raw", "option"), [("metal", "Metal"), ("  TILE ", "Tile"), ("Flat", "Flat")])
    def test_the_canonical_option_text_is_sent(self, schema: AccountSchema, raw: str, option: str) -> None:
        planned = plan_one(schema, "Roof Type", raw)
        assert (planned.value, planned.payload) == (option, option)

    def test_a_value_that_is_not_an_option_lists_the_options(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            plan_one(schema, "Roof Type", "Thatch")
        assert "'Thatch' isn't an option of the dropdown 'Roof Type'" in caught.value.message
        for option in payloads.ROOF_TYPES:
            assert f"'{option}'" in caught.value.message

    def test_a_contact_dropdown_works_the_same_way(self, schema: AccountSchema) -> None:
        assert plan_one(schema, "preferred contact", "text", "contact").payload == "Text"


class TestWholeNumbers:
    @pytest.mark.parametrize(
        ("raw", "number"),
        [(2400, 2400), ("2400", 2400), ("2,400", 2400), (2400.0, 2400), ("2400.0", 2400), ("-5", -5), (" 7 ", 7)],
    )
    def test_integers_and_integer_looking_values_are_accepted(
        self, schema: AccountSchema, raw: Any, number: int
    ) -> None:
        planned = plan_one(schema, "Square Feet", raw)
        assert planned.payload == number
        assert isinstance(planned.payload, int)

    @pytest.mark.parametrize("raw", [2400.5, "2400.5", "0.1"])
    def test_a_fraction_is_refused(self, schema: AccountSchema, raw: Any) -> None:
        with pytest.raises(InputError, match="takes whole numbers only"):
            plan_one(schema, "Square Feet", raw)

    @pytest.mark.parametrize("raw", ["abc", "12 sq ft", "1e3", True, [1], "1,5"])
    def test_other_values_are_refused(self, schema: AccountSchema, raw: Any) -> None:
        with pytest.raises(InputError, match="'Square Feet' is a number field"):
            plan_one(schema, "Square Feet", raw)

    def test_a_number_too_large_to_store_exactly_is_refused(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="can't hold a number as large as"):
            plan_one(schema, "Square Feet", 10**17)

    def test_a_non_finite_float_is_refused(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="is a number field"):
            plan_one(schema, "Square Feet", float("inf"))


class TestDecimalNumbers:
    @pytest.mark.parametrize(
        ("raw", "number"), [(18500.5, 18500.5), ("18,500.50", 18500.5), (3, 3.0), ("12", 12.0), ("-0.25", -0.25)]
    )
    def test_numbers_are_sent_as_floats(self, schema: AccountSchema, raw: Any, number: float) -> None:
        planned = plan_one(schema, "Contract Value", raw)
        assert planned.payload == number
        assert isinstance(planned.payload, float)

    @pytest.mark.parametrize("raw", ["$1,200", "n/a", False, float("nan"), "1,2,3"])
    def test_other_values_are_refused(self, schema: AccountSchema, raw: Any) -> None:
        with pytest.raises(InputError, match="'Contract Value' is a number field"):
            plan_one(schema, "Contract Value", raw)

    def test_a_number_too_large_for_a_float_is_refused(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="can't hold a number as large as"):
            plan_one(schema, "Contract Value", "9" * 400)


class TestBooleanValues:
    @pytest.mark.parametrize(
        ("raw", "flag"),
        [(True, True), (False, False), ("yes", True), ("No", False), (" TRUE ", True), ("false", False)],
    )
    def test_booleans_and_their_words_are_accepted(self, schema: AccountSchema, raw: Any, flag: bool) -> None:
        planned = plan_one(schema, "Warranty Active", raw)
        assert planned.payload is flag

    @pytest.mark.parametrize("raw", [1, 0, "maybe", "y", 1.0])
    def test_other_values_are_refused(self, schema: AccountSchema, raw: Any) -> None:
        with pytest.raises(InputError, match="'Warranty Active' is a yes/no field"):
            plan_one(schema, "Warranty Active", raw)


class TestDateValues:
    def test_a_date_is_sent_as_noon_in_the_account_time_zone(self, schema: AccountSchema) -> None:
        planned = plan_one(schema, "Inspection Date", "2026-12-05")
        assert planned.payload == NOON_DEC_05
        assert planned.value == date(2026, 12, 5)

    def test_noon_follows_daylight_saving_time(self, schema: AccountSchema) -> None:
        epoch = plan_one(schema, "Inspection Date", "2026-07-04").payload
        assert datetime.fromtimestamp(epoch, UTC).hour == 16  # 12:00 EDT is UTC-4.

    def test_another_time_zone_is_used_when_the_account_has_one(self, schema: AccountSchema) -> None:
        (planned,) = plan_values(schema, {"Inspection Date": "2026-12-05"}, "job", ZoneInfo("Asia/Tokyo"))
        assert datetime.fromtimestamp(planned.payload, UTC).hour == 3  # 12:00 JST is UTC+9.

    @pytest.mark.parametrize("raw", ["2026-12-05T23:30", "2026-12-05 08:00:00", "2026-12-05T08:00:00-05:00"])
    def test_a_datetime_means_its_calendar_day(self, schema: AccountSchema, raw: str) -> None:
        assert plan_one(schema, "Inspection Date", raw).payload == NOON_DEC_05

    def test_a_datetime_with_an_offset_is_read_in_the_account_time_zone(self, schema: AccountSchema) -> None:
        # 02:00 UTC on the 6th is 21:00 on the 5th in New York.
        assert plan_one(schema, "Inspection Date", "2026-12-06T02:00:00Z").value == date(2026, 12, 5)

    def test_a_bare_date_with_z_is_that_calendar_day(self, schema: AccountSchema) -> None:
        assert plan_one(schema, "Inspection Date", "2026-12-05Z").value == date(2026, 12, 5)

    @pytest.mark.parametrize("raw", ["12/05/2026", "next week", "2026-13-40"])
    def test_text_that_is_not_iso_is_refused(self, schema: AccountSchema, raw: str) -> None:
        with pytest.raises(InputError, match="Inspection Date"):
            plan_one(schema, "Inspection Date", raw)

    @pytest.mark.parametrize("raw", [1796490000, True, 2026.5])
    def test_a_non_text_value_is_refused(self, schema: AccountSchema, raw: Any) -> None:
        with pytest.raises(InputError, match="is a date field"):
            plan_one(schema, "Inspection Date", raw)


class TestClearing:
    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_text_clears_to_an_empty_string(self, schema: AccountSchema, raw: Any) -> None:
        planned = plan_one(schema, "Permit Number", raw)
        assert (planned.payload, planned.value, planned.cleared) == ("", "", True)

    def test_a_dropdown_clears_to_an_empty_string(self, schema: AccountSchema) -> None:
        assert plan_one(schema, "Roof Type", None).payload == ""

    @pytest.mark.parametrize("name", ["Square Feet", "Contract Value"])
    def test_numbers_clear_to_zero(self, schema: AccountSchema, name: str) -> None:
        planned = plan_one(schema, name, None)
        assert (planned.payload, planned.cleared) == (0, True)

    def test_a_boolean_clears_to_false(self, schema: AccountSchema) -> None:
        planned = plan_one(schema, "Warranty Active", "")
        assert (planned.payload, planned.cleared) == (False, True)

    @pytest.mark.parametrize("raw", [None, ""])
    def test_a_date_can_not_be_cleared(self, schema: AccountSchema, raw: Any) -> None:
        with pytest.raises(
            InputError, match=r"Clearing the date 'Inspection Date' isn't supported.*Clear it in JobNimbus"
        ):
            plan_one(schema, "Inspection Date", raw)

    def test_a_required_field_can_not_be_cleared(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="'Internal Code' is a required field, so it can't be cleared"):
            plan_one(schema, "Internal Code", None)

    def test_a_required_field_can_still_be_given_a_value(self, schema: AccountSchema) -> None:
        assert plan_one(schema, "Internal Code", "A-1").payload == "A-1"

    def test_an_explicit_zero_is_a_value_not_a_clear(self, schema: AccountSchema) -> None:
        planned = plan_one(schema, "Square Feet", 0)
        assert (planned.payload, planned.cleared) == (0, False)


class TestFieldNames:
    def test_a_display_name_is_matched_ignoring_case_and_spaces(self, schema: AccountSchema) -> None:
        assert plan_one(schema, "  roof   TYPE ", "Tile").custom.key == "cf_string_1"

    def test_a_system_key_works(self, schema: AccountSchema) -> None:
        assert plan_one(schema, "cf_long_1", 5).custom.title == "Square Feet"

    def test_an_unknown_field_lists_the_custom_fields(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            plan_one(schema, "Gutter Color", "Gray")
        message = caught.value.message
        assert "There is no job custom field 'Gutter Color'" in message
        assert "custom fields only" in message
        assert "'Roof Type'" in message
        assert "'Square Feet'" in message

    @pytest.mark.parametrize("name", ["status_name", "description", "name", "Status Name", "owners", "is_active"])
    def test_a_standard_field_is_refused_and_named_as_one(self, schema: AccountSchema, name: str) -> None:
        with pytest.raises(InputError) as caught:
            plan_one(schema, name, "x")
        assert (
            f"'{name}' is a standard JobNimbus field, and these tools change custom fields only."
            in caught.value.message
        )
        assert "'Roof Type'" in caught.value.message

    def test_a_job_field_is_not_a_contact_field(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="Contact custom fields: 'Preferred Contact'"):
            plan_one(schema, "Roof Type", "Tile", "contact")

    def test_an_account_without_custom_fields_says_so(self) -> None:
        raw = payloads.account_settings()
        raw["custom_fields_contact"] = []
        bare = AccountSchema.from_api(raw, payloads.account_users(), fetched_at=NOW)
        with pytest.raises(InputError, match="Contact custom fields: none"):
            plan_one(bare, "Anything", "x", "contact")

    def test_the_same_field_by_name_and_key_is_refused(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="'Roof Type' appears twice in `values`"):
            plan_values(schema, {"Roof Type": "Tile", "cf_string_1": "Metal"}, "job", NY)

    def test_no_fields_is_refused(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="`values` is empty"):
            plan_values(schema, {}, "job", NY)

    def test_the_field_count_limit(self) -> None:
        raw = payloads.account_settings()
        raw["custom_fields_job"] = [
            payloads._custom_field(f"Field {n}", f"cf_string_{n + 100}") for n in range(MAX_FIELDS_PER_CALL + 1)
        ]
        many = AccountSchema.from_api(raw, payloads.account_users(), fetched_at=NOW)
        titles = [cf.title for cf in many.custom_fields_for("job")]
        assert (
            len(plan_values(many, dict.fromkeys(titles[:MAX_FIELDS_PER_CALL], "x"), "job", NY)) == MAX_FIELDS_PER_CALL
        )
        with pytest.raises(InputError, match="names 21 fields; the limit is 20 per call"):
            plan_values(many, dict.fromkeys(titles, "x"), "job", NY)

    def test_one_bad_value_names_its_field_among_good_ones(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="'Square Feet' is a number field"):
            plan_values(schema, {"Roof Type": "Tile", "Square Feet": "lots"}, "job", NY)


# --------------------------------------------------------------------------------------------------------
# Comparing stored values
# --------------------------------------------------------------------------------------------------------


class TestStoredValues:
    @pytest.mark.parametrize("raw", [None, "", "  "])
    def test_null_absent_and_blank_strings_are_the_same(self, raw: Any) -> None:
        assert stored_value(raw, "text", NY) == ""

    def test_an_unset_number_is_zero(self) -> None:
        assert stored_value(None, "number", NY) == 0
        assert stored_value("", "number", NY) == 0
        assert stored_value("1,200", "number", NY) == 1200

    def test_an_unset_boolean_is_false(self) -> None:
        assert stored_value(None, "boolean", NY) is False
        assert stored_value("true", "boolean", NY) is True

    def test_a_date_is_its_calendar_day_however_it_was_stored(self) -> None:
        assert stored_value(NOON_DEC_05, "date", NY) == date(2026, 12, 5)
        assert stored_value(MIDNIGHT_UTC_DEC_05, "date", NY) == date(2026, 12, 5)
        assert stored_value(0, "date", NY) is None
        assert stored_value(None, "date", NY) is None

    def test_unreadable_text_in_a_date_field_never_equals_a_date(self) -> None:
        value = stored_value("12/05/2026", "date", NY)
        assert value == "12/05/2026"
        assert not same_value(value, date(2026, 12, 5))

    def test_current_value_reads_the_key_then_the_display_name(self, schema: AccountSchema) -> None:
        field = schema.custom_field("Roof Type", "job")
        assert current_value({"cf_string_1": "Tile"}, field, NY) == "Tile"
        assert current_value({"Roof Type": "Metal"}, field, NY) == "Metal"
        assert current_value({}, field, NY) == ""


class TestSameValue:
    def test_numbers_compare_by_value(self) -> None:
        assert same_value(2400, 2400.0)
        assert same_value(0.1 + 0.2, 0.3)
        assert not same_value(2400, 2401)

    def test_a_boolean_never_equals_a_number(self) -> None:
        assert not same_value(True, 1)
        assert not same_value(0, False)
        assert same_value(False, False)

    def test_text_is_compared_exactly(self) -> None:
        assert same_value("Tile", "Tile")
        assert not same_value("Tile", "tile")

    def test_none_equals_none_only(self) -> None:
        assert same_value(None, None)
        assert not same_value(None, date(2026, 12, 5))


class TestShowValue:
    def test_how_each_kind_reads(self) -> None:
        assert show_value("") == "(empty)"
        assert show_value(None) == "(empty)"
        assert show_value(True) == "yes"
        assert show_value(False) == "no"
        assert show_value(date(2026, 12, 5)) == "2026-12-05"
        assert show_value(2400.0) == "2400"
        assert show_value(18500.5) == "18500.5"
        assert show_value("a  b\nc") == "a b c"

    def test_an_unset_number_is_marked_only_for_number_fields(self) -> None:
        assert show_value(0, kind="number") == "0 (empty)"
        assert show_value(0) == "0"
        assert show_value(5, kind="number") == "5"

    def test_long_text_is_cut(self) -> None:
        assert len(show_value("x" * 500)) == 200


class TestExpectedValues:
    def expected(self, schema: AccountSchema, values: dict[str, Any]) -> tuple[ExpectedField, ...]:
        return plan_expected(schema, values, "job", NY)

    def test_text_matches_without_regard_to_case_or_spaces(self, schema: AccountSchema) -> None:
        wanted = self.expected(schema, {"Roof Type": " shingle "})
        assert stale_fields(wanted, payloads.job(), NY) == []

    def test_a_different_value_is_reported_with_the_current_one(self, schema: AccountSchema) -> None:
        wanted = self.expected(schema, {"Roof Type": "Tile", "Square Feet": 2400})
        ((item, current),) = stale_fields(wanted, payloads.job(), NY)
        assert (item.custom.title, current) == ("Roof Type", "Shingle")

    def test_a_value_the_dropdown_no_longer_offers_is_still_a_valid_expectation(self, schema: AccountSchema) -> None:
        wanted = self.expected(schema, {"Roof Type": "Thatch"})
        assert stale_fields(wanted, payloads.job(cf_string_1="Thatch"), NY) == []
        assert len(stale_fields(wanted, payloads.job(), NY)) == 1

    def test_expected_values_may_be_empty(self, schema: AccountSchema) -> None:
        wanted = self.expected(schema, {"Inspection Date": None, "Warranty Active": "", "Square Feet": None})
        assert [item.value for item in wanted] == [None, False, 0]
        assert len(stale_fields(wanted, payloads.job(), NY)) == 1  # Square Feet is 2400.

    def test_a_date_matches_by_calendar_day(self, schema: AccountSchema) -> None:
        wanted = self.expected(schema, {"Inspection Date": "2026-12-05"})
        for stored in (NOON_DEC_05, MIDNIGHT_UTC_DEC_05):
            assert stale_fields(wanted, payloads.job(cf_date_1=stored), NY) == []

    def test_expected_follows_the_same_name_rules(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="standard JobNimbus field"):
            self.expected(schema, {"status_name": "Estimate Sent"})
        with pytest.raises(InputError, match="`expected` is empty"):
            self.expected(schema, {})

    def test_an_expected_number_must_be_a_number(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="'Square Feet' is a number field"):
            self.expected(schema, {"Square Feet": "lots"})


# --------------------------------------------------------------------------------------------------------
# The job and contact tools
# --------------------------------------------------------------------------------------------------------


def echo_put(router: respx.MockRouter, path: str, record: dict[str, Any], *, keep: dict[str, Any] | None = None) -> Any:
    """Mock `PUT <path>` the way JobNimbus answers: the whole record, with the sent values applied.

    A key in `keep` stays at that value whatever was sent, which stands in for a field JobNimbus refused to change.
    """

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        merged = {**record, **body}
        for key, value in body.items():
            if key in TITLES:
                merged[TITLES[key]] = value
        for key, value in (keep or {}).items():
            merged[key] = value
            merged[TITLES[key]] = value
        return httpx.Response(200, json=merged)

    return router.put(path).mock(side_effect=answer)


def puts(router: respx.MockRouter) -> list[Any]:
    return [call for call in router.calls if call.request.method == "PUT"]


def body_of(call: Any) -> dict[str, Any]:
    return json.loads(call.request.content)  # type: ignore[no-any-return]


@pytest.fixture
def job_put(schema_routes: respx.MockRouter) -> respx.MockRouter:
    record = payloads.job()
    schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=record)
    echo_put(schema_routes, f"/jobs/{payloads.JOB_ID}", record)
    return schema_routes


class TestUpdateJobFields:
    async def test_only_changed_fields_are_sent_in_one_partial_put(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(
            job=payloads.JOB_ID,
            values={"Roof Type": "metal", "Permit Number": "P-2026-0042", "Square Feet": "2,500"},
        )
        (call,) = puts(job_put)
        assert call.request.url.path == f"/api1/jobs/{payloads.JOB_ID}"
        assert body_of(call) == {"cf_string_1": "Metal", "cf_long_1": 2500}
        assert call.request.url.params["skip"] == "automation,notification"
        assert call.request.url.params["actor"] == payloads.ACTOR_EMAIL
        assert result.written is True
        assert [(c.name, c.before, c.after, c.kept) for c in result.changes] == [
            ("Roof Type", "Shingle", "Metal", True),
            ("Square Feet", 2400, 2500, True),
        ]
        assert result.unchanged == ("Permit Number",)
        assert (result.object_type, result.record_id, result.record_name) == ("job", payloads.JOB_ID, "Smith Residence")
        assert result.warnings == ()

    async def test_no_field_keys_besides_the_changed_custom_ones_are_ever_sent(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        await service.update_job_fields(job=payloads.JOB_ID, values={"Warranty Active": True})
        (call,) = puts(job_put)
        assert set(body_of(call)) == {"cf_boolean_1"}
        for forbidden in ("is_active", "is_archived", "owners", "status_name", "status"):
            assert forbidden not in body_of(call)

    async def test_when_nothing_differs_nothing_is_written(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(
            job=payloads.JOB_ID, values={"Roof Type": "shingle", "Square Feet": 2400, "Warranty Active": False}
        )
        assert puts(job_put) == []
        assert result.written is False
        assert result.changes == ()
        assert result.unchanged == ("Roof Type", "Square Feet", "Warranty Active")
        assert "Nothing was written" in render_field_update(result)

    async def test_the_job_is_read_once_and_nothing_else_is_requested_when_nothing_differs(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        await service.update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Shingle"})
        reads = [c.request.url.path for c in job_put.calls if "account" not in c.request.url.path]
        assert reads == [f"/api1/jobs/{payloads.JOB_ID}"]

    async def test_a_dropdown_stored_in_other_case_is_rewritten_to_the_canonical_text(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        record = payloads.job(cf_string_1="shingle")
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=record)
        echo_put(schema_routes, f"/jobs/{payloads.JOB_ID}", record)
        result = await make_service().update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "SHINGLE"})
        assert body_of(puts(schema_routes)[0]) == {"cf_string_1": "Shingle"}
        assert result.changes[0].before == "shingle"

    async def test_a_job_number_is_resolved_first(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job()))
        echo_put(schema_routes, f"/jobs/{payloads.JOB_ID}", payloads.job())
        await service.update_job_fields(job="1234", values={"Permit Number": "P-1"})
        assert puts(schema_routes)[0].request.url.path == f"/api1/jobs/{payloads.JOB_ID}"

    async def test_a_date_is_written_as_noon_and_a_stored_midnight_utc_day_is_left_alone(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        record = payloads.job(cf_date_1=MIDNIGHT_UTC_DEC_05)
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=record)
        echo_put(schema_routes, f"/jobs/{payloads.JOB_ID}", record)
        service = make_service()
        same_day = await service.update_job_fields(job=payloads.JOB_ID, values={"Inspection Date": "2026-12-05"})
        assert same_day.written is False
        moved = await service.update_job_fields(job=payloads.JOB_ID, values={"Inspection Date": "2026-12-08"})
        assert body_of(puts(schema_routes)[0]) == {"cf_date_1": 1_796_749_200}  # 2026-12-08 12:00 New York.
        assert (moved.changes[0].before, moved.changes[0].after) == (date(2026, 12, 5), date(2026, 12, 8))

    async def test_clearing_a_text_field_sends_an_empty_string_and_the_vanished_key_counts_as_cleared(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        record = payloads.job()
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=record)
        answer = {k: v for k, v in record.items() if k not in ("cf_string_2", "Permit Number")}  # Key disappears.
        schema_routes.put(f"/jobs/{payloads.JOB_ID}").respond(json=answer)
        result = await make_service().update_job_fields(job=payloads.JOB_ID, values={"Permit Number": None})
        assert body_of(puts(schema_routes)[0]) == {"cf_string_2": ""}
        assert result.warnings == ()
        assert (result.changes[0].before, result.changes[0].after, result.changes[0].cleared) == (
            "P-2026-0042",
            "",
            True,
        )

    async def test_clearing_a_number_sets_zero_and_says_so(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(job=payloads.JOB_ID, values={"Square Feet": None})
        assert body_of(puts(job_put)[0]) == {"cf_long_1": 0}
        assert result.notes == ("JobNimbus stores an empty number as 0, so clearing 'Square Feet' sets it to 0.",)
        text = render_field_update(result)
        assert "| Square Feet | 2400 | 0 (empty) |" in text
        assert "stores an empty number as 0" in text

    async def test_clearing_a_date_or_a_required_field_is_refused_before_anything_is_written(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="Clearing the date"):
            await service.update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Tile", "Inspection Date": None})
        with pytest.raises(InputError, match="required field"):
            await service.update_job_fields(job=payloads.JOB_ID, values={"Internal Code": ""})
        assert puts(job_put) == []

    async def test_an_invalid_value_is_refused_before_the_job_is_read(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="isn't an option"):
            await service.update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Thatch"})
        with pytest.raises(InputError, match="standard JobNimbus field"):
            await service.update_job_fields(job=payloads.JOB_ID, values={"description": "x"})
        assert not any(c.request.url.path.startswith("/api1/jobs") for c in job_put.calls)

    async def test_a_hidden_field_is_updated_with_a_warning(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(job=payloads.JOB_ID, values={"Internal Code": "A-7"})
        assert body_of(puts(job_put)[0]) == {"cf_string_3": "A-7"}
        assert result.warnings == ("'Internal Code' is hidden in JobNimbus's forms. It was updated anyway.",)

    async def test_a_field_jobnimbus_did_not_keep_is_a_warning(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        record = payloads.job()
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=record)
        echo_put(schema_routes, f"/jobs/{payloads.JOB_ID}", record, keep={"cf_long_1": 2400})
        result = await make_service().update_job_fields(
            job=payloads.JOB_ID, values={"Roof Type": "Tile", "Square Feet": 3000}
        )
        assert result.warnings == ("JobNimbus didn't keep the new value for 'Square Feet': it holds 2400, not 3000.",)
        by_name = {c.name: c for c in result.changes}
        assert by_name["Roof Type"].kept is True
        assert (by_name["Square Feet"].kept, by_name["Square Feet"].after) == (False, 2400)
        text = render_field_update(result)
        assert "| Square Feet | 2400 | 2400 |" in text
        assert "## Warnings" in text
        assert "JobNimbus didn't keep the new value for 'Square Feet'" in text

    @pytest.mark.parametrize(
        "answer", [httpx.Response(204), httpx.Response(200, json={}), httpx.Response(200, json=[])], ids=str
    )
    async def test_an_answer_without_a_record_is_reported_as_unchecked(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory, answer: httpx.Response
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        schema_routes.put(f"/jobs/{payloads.JOB_ID}").mock(return_value=answer)
        result = await make_service().update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Tile"})
        assert result.written is True
        assert len(result.warnings) == 1
        assert "didn't send the updated record back" in result.warnings[0]
        assert (result.changes[0].after, result.changes[0].kept) == ("Tile", True)

    async def test_the_result_renders_a_table_the_unchanged_list_and_the_history_note(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(
            job=payloads.JOB_ID, values={"Roof Type": "Tile", "Permit Number": "P-2026-0042", "Warranty Active": True}
        )
        text = render_field_update(result)
        assert text.startswith("Updated 2 custom fields on job Smith Residence #1234 (`job0000000000000001`).")
        assert "| Field | Before | After |" in text
        assert "| Roof Type | Shingle | Tile |" in text
        assert "| Warranty Active | no | yes |" in text
        assert "Unchanged (they already held the new value): Permit Number." in text
        assert "JobNimbus logs this change in the record's activity history." in text

    async def test_a_single_field_reads_in_the_singular(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Tile"})
        assert render_field_update(result).startswith("Updated 1 custom field on job")

    async def test_cell_text_can_not_break_the_table(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(job=payloads.JOB_ID, values={"Permit Number": "a|b\n| x | y |"})
        row = next(line for line in render_field_update(result).splitlines() if line.startswith("| Permit Number"))
        assert row == "| Permit Number | P-2026-0042 | a\\|b \\| x \\| y \\| |"

    async def test_json_output_carries_values_as_json(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(
            job=payloads.JOB_ID, values={"Inspection Date": "2026-12-05", "Square Feet": 10}
        )
        data = json.loads(render_json(result))
        assert data["written"] is True
        assert {c["name"]: c["after"] for c in data["changes"]} == {"Inspection Date": "2026-12-05", "Square Feet": 10}

    async def test_a_job_without_a_jnid_is_an_unexpected_response(
        self, schema_routes: respx.MockRouter, service: JobNimbusService
    ) -> None:
        record = payloads.job()
        record.pop("jnid")
        schema_routes.get("/jobs").respond(json=payloads.results(record))
        with pytest.raises(UnexpectedResponseError, match="without a jnid"):
            await service.update_job_fields(job="1234", values={"Roof Type": "Tile"})


class TestExpectedOnJobs:
    async def test_a_mismatch_refuses_the_write_and_shows_the_current_values(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError) as caught:
            await service.update_job_fields(
                job=payloads.JOB_ID,
                values={"Roof Type": "Metal"},
                expected={"Roof Type": "Tile", "Square Feet": 2400, "Permit Number": "other"},
            )
        message = caught.value.message
        assert message.startswith("Nothing was written: the job has changed since you read it.")
        assert "'Roof Type': you expected Tile, JobNimbus has Shingle" in message
        assert "'Permit Number': you expected other, JobNimbus has P-2026-0042" in message
        assert "Square Feet" not in message
        assert "jobnimbus_get_job" in message
        assert puts(job_put) == []

    async def test_matching_expectations_let_the_write_through(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        result = await service.update_job_fields(
            job=payloads.JOB_ID,
            values={"Roof Type": "Metal"},
            expected={
                "roof type": "SHINGLE",
                "Square Feet": "2,400",
                "Inspection Date": None,
                "Warranty Active": False,
            },
        )
        assert result.written is True
        assert body_of(puts(job_put)[0]) == {"cf_string_1": "Metal"}

    async def test_expectations_are_checked_even_when_nothing_would_change(
        self, service: JobNimbusService, job_put: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="has changed since you read it"):
            await service.update_job_fields(
                job=payloads.JOB_ID, values={"Roof Type": "Shingle"}, expected={"Roof Type": "Tile"}
            )

    async def test_an_empty_expected_is_ignored(self, service: JobNimbusService, job_put: respx.MockRouter) -> None:
        result = await service.update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Tile"}, expected={})
        assert result.written is True

    async def test_a_date_expectation_that_no_longer_holds(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job(cf_date_1=NOON_DEC_05))
        with pytest.raises(InputError, match="you expected \\(empty\\), JobNimbus has 2026-12-05"):
            await make_service().update_job_fields(
                job=payloads.JOB_ID, values={"Roof Type": "Tile"}, expected={"Inspection Date": None}
            )

    async def test_an_expected_number_shows_the_empty_marker(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job(cf_long_1=0))
        with pytest.raises(InputError, match="you expected 2400, JobNimbus has 0 \\(empty\\)"):
            await make_service().update_job_fields(
                job=payloads.JOB_ID, values={"Roof Type": "Tile"}, expected={"Square Feet": 2400}
            )


class TestUpdateContactFields:
    @pytest.fixture
    def contact_put(self, schema_routes: respx.MockRouter) -> respx.MockRouter:
        record = payloads.contact()
        schema_routes.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=record)
        echo_put(schema_routes, f"/contacts/{payloads.CONTACT_ID}", record)
        return schema_routes

    async def test_a_contact_field_is_put_to_the_contact(
        self, service: JobNimbusService, contact_put: respx.MockRouter
    ) -> None:
        result = await service.update_contact_fields(contact=payloads.CONTACT_ID, values={"Preferred Contact": "email"})
        (call,) = puts(contact_put)
        assert call.request.url.path == f"/api1/contacts/{payloads.CONTACT_ID}"
        assert body_of(call) == {"cf_string_10": "Email"}
        assert call.request.url.params["skip"] == "automation,notification"
        assert (result.object_type, result.record_name, result.record_number) == ("contact", "Jane Smith", "88")
        assert (result.changes[0].before, result.changes[0].after) == ("", "Email")
        assert render_field_update(result).startswith("Updated 1 custom field on contact Jane Smith #88")

    async def test_job_fields_are_not_contact_fields(
        self, service: JobNimbusService, contact_put: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="There is no contact custom field 'Roof Type'"):
            await service.update_contact_fields(contact=payloads.CONTACT_ID, values={"Roof Type": "Tile"})

    async def test_a_contact_standard_field_is_refused(
        self, service: JobNimbusService, contact_put: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="'email' is a standard JobNimbus field"):
            await service.update_contact_fields(contact=payloads.CONTACT_ID, values={"email": "a@example.com"})

    async def test_expected_applies_to_contacts(self, service: JobNimbusService, contact_put: respx.MockRouter) -> None:
        with pytest.raises(InputError, match=r"the contact has changed since you read it.*jobnimbus_get_contact"):
            await service.update_contact_fields(
                contact=payloads.CONTACT_ID,
                values={"Preferred Contact": "Phone"},
                expected={"Preferred Contact": "Text"},
            )
        assert puts(contact_put) == []

    async def test_an_invalid_contact_id_is_refused(
        self, service: JobNimbusService, contact_put: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError, match="not a valid JobNimbus contact jnid"):
            await service.update_contact_fields(contact="../account", values={"Preferred Contact": "Phone"})

    async def test_nothing_changes_nothing_is_written(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact(cf_string_10="Phone"))
        result = await service.update_contact_fields(contact=payloads.CONTACT_ID, values={"Preferred Contact": "phone"})
        assert result.written is False
        assert puts(schema_routes) == []


class TestWritesNeedTheFieldsKind:
    @pytest.mark.parametrize("kinds", [frozenset(), frozenset({"notes", "tasks", "status", "files"})])
    async def test_both_tools_refuse_without_making_any_request(
        self, router: respx.MockRouter, make_service: ServiceFactory, kinds: frozenset[str]
    ) -> None:
        service = make_service(write_kinds=kinds)
        with pytest.raises(WritesDisabledError, match="Writing fields is turned off"):
            await service.update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Tile"})
        with pytest.raises(WritesDisabledError, match="Writing fields is turned off"):
            await service.update_contact_fields(contact=payloads.CONTACT_ID, values={"Preferred Contact": "Phone"})
        assert router.calls.call_count == 0

    async def test_the_refusal_says_how_to_turn_it_on(
        self, router: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        service = make_service(write_kinds=frozenset({"notes"}))
        with pytest.raises(WritesDisabledError) as caught:
            await service.update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Tile"})
        message = caught.value.message
        assert "uvx jobnimbus-mcp-server configure --writes <kinds>" in message
        assert "`--writes notes,fields`" in message
        assert "add 'fields' to JOBNIMBUS_ALLOW_WRITES" in message
        assert "restart Claude" in message

    async def test_a_mismatched_actor_refuses_before_reading_the_job(
        self, schema_routes: respx.MockRouter, make_service: ServiceFactory
    ) -> None:
        service = make_service(actor_email="nobody@elsewhere.example")
        with pytest.raises(InputError, match="doesn't match any JobNimbus user"):
            await service.update_job_fields(job=payloads.JOB_ID, values={"Roof Type": "Tile"})
        assert not any(c.request.url.path.startswith("/api1/jobs") for c in schema_routes.calls)
