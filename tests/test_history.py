from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from jobnimbus_mcp.history import HISTORY_RECORD_TYPES, STATUS_FIELD, ParsedLine, activity_changes, parse_note
from jobnimbus_mcp.records import RecordContext
from jobnimbus_mcp.schema import AccountSchema

from . import payloads
from .conftest import NOW

NY = ZoneInfo("America/New_York")
STATUS_NAMES = ("Estimate Sent", "Permit Review", "Job Complete")


@pytest.fixture
def ctx() -> RecordContext:
    schema = AccountSchema.from_api(payloads.account_settings(), payloads.account_users(), fetched_at=NOW)
    return RecordContext(tz=NY, schema=schema)


def field_line(field: str, old: str | None, new: str | None) -> ParsedLine:
    return ParsedLine(kind="field", field=field, old=old, new=new)


class TestParseNote:
    def test_a_note_with_an_author_and_one_change(self) -> None:
        parsed = parse_note("Job Updated by Alex Rivera\nRoof Type: Shingle => Metal")
        assert parsed.author == "Alex Rivera"
        assert parsed.lines == (field_line("Roof Type", "Shingle", "Metal"),)

    def test_the_older_header_has_no_author(self) -> None:
        parsed = parse_note("Job Updated\nRoof Type: Shingle => Metal")
        assert parsed.author is None
        assert parsed.lines == (field_line("Roof Type", "Shingle", "Metal"),)

    def test_a_bulk_note_is_one_change_per_line(self) -> None:
        note = (
            "Job Updated by Dana Reyes\n"
            "Roof Type: Shingle => Metal\n"
            "Square Feet: 2400 => 2600\n"
            "Warranty Active: false => true\n"
        )
        parsed = parse_note(note)
        assert parsed.author == "Dana Reyes"
        assert parsed.lines == (
            field_line("Roof Type", "Shingle", "Metal"),
            field_line("Square Feet", "2400", "2600"),
            field_line("Warranty Active", "false", "true"),
        )

    def test_windows_line_endings_and_blank_lines_are_ignored(self) -> None:
        parsed = parse_note("Job Updated by Alex Rivera\r\n\r\nRoof Type: Tile => Flat\r\n\r\n")
        assert parsed.lines == (field_line("Roof Type", "Tile", "Flat"),)

    def test_an_empty_old_value(self) -> None:
        parsed = parse_note("Job Updated by Alex Rivera\nPermit Number:  => P-2026-0042")
        assert parsed.lines == (field_line("Permit Number", None, "P-2026-0042"),)

    def test_an_empty_old_value_whose_spaces_were_trimmed(self) -> None:
        assert parse_note("Permit Number: => P-1").lines == (field_line("Permit Number", None, "P-1"),)

    def test_an_empty_new_value(self) -> None:
        parsed = parse_note("Job Updated\nPermit Number: P-2026-0042 => ")
        assert parsed.lines == (field_line("Permit Number", "P-2026-0042", None),)

    def test_values_may_contain_colons_and_the_split_is_at_the_first_colon_space(self) -> None:
        parsed = parse_note("Job Updated\nCrew Note: Call ahead: gate code 12:30 => Call ahead: gate open: yes")
        assert parsed.lines == (field_line("Crew Note", "Call ahead: gate code 12:30", "Call ahead: gate open: yes"),)

    def test_a_value_with_a_time_but_no_space_after_the_colon_stays_whole(self) -> None:
        parsed = parse_note("Job Updated\nInspection Time: 09:30 => 14:15")
        assert parsed.lines == (field_line("Inspection Time", "09:30", "14:15"),)

    @pytest.mark.parametrize("name", ["Invoice # (Main)", "Deposit (USD)", "Lead #", "Permit No. #2 (city)"])
    def test_field_names_may_contain_parentheses_and_hash_signs(self, name: str) -> None:
        assert parse_note(f"Job Updated\n{name}: 1 => 2").lines == (field_line(name, "1", "2"),)

    def test_a_line_without_an_arrow_is_kept_as_text(self) -> None:
        parsed = parse_note("Job Updated by Alex Rivera\nSomething odd happened")
        assert parsed.lines == (ParsedLine(kind="text", text="Something odd happened"),)

    def test_stage_date_lines_are_kept_as_text(self) -> None:
        line = "Stage Date changed: Lead date was cleared (was 3/1/2026)"
        parsed = parse_note(f"Job Updated by Alex Rivera\n{line}")
        assert parsed.lines == (ParsedLine(kind="text", text=line),)

    def test_a_stage_date_line_stays_text_even_if_it_has_an_arrow(self) -> None:
        line = "Stage Date changed: Lost date 3/1/2026 => 3/5/2026"
        assert parse_note(line).lines == (ParsedLine(kind="text", text=line),)

    def test_a_note_with_no_header_is_still_parsed(self) -> None:
        parsed = parse_note("Roof Type: Shingle => Metal")
        assert parsed.author is None
        assert parsed.lines == (field_line("Roof Type", "Shingle", "Metal"),)

    def test_an_empty_note_has_no_lines(self) -> None:
        parsed = parse_note("")
        assert (parsed.author, parsed.lines) == (None, ())
        assert parse_note("Job Updated by Alex Rivera").lines == ()

    def test_the_older_status_format(self) -> None:
        parsed = parse_note("Status changed from Estimate Sent to Permit Review")
        assert parsed.lines == (
            ParsedLine(kind="status", field=STATUS_FIELD, old="Estimate Sent", new="Permit Review"),
        )

    def test_a_status_name_containing_to_is_split_where_both_sides_are_known_statuses(self) -> None:
        names = ("Quote to Contract", "Approved")
        parsed = parse_note("Status changed from Quote to Contract to Approved", status_names=names)
        assert parsed.lines == (ParsedLine(kind="status", field=STATUS_FIELD, old="Quote to Contract", new="Approved"),)

    def test_an_ambiguous_status_split_falls_back_to_the_first_to(self) -> None:
        parsed = parse_note("Status changed from A to B to C")
        assert parsed.lines == (ParsedLine(kind="status", field=STATUS_FIELD, old="A", new="B to C"),)

    def test_a_status_line_in_the_field_format_is_a_status_change(self) -> None:
        parsed = parse_note("Job Updated by Alex Rivera\nStatus: Estimate Sent => Permit Review")
        assert parsed.lines == (
            ParsedLine(kind="status", field=STATUS_FIELD, old="Estimate Sent", new="Permit Review"),
        )

    def test_status_changed_with_nothing_to_split_is_text(self) -> None:
        parsed = parse_note("Status changed from somewhere")
        assert [line.kind for line in parsed.lines] == ["text"]

    def test_a_job_prefix_on_the_status_text_is_accepted(self) -> None:
        parsed = parse_note("Job status changed from Estimate Sent to Permit Review", status_names=STATUS_NAMES)
        assert [line.kind for line in parsed.lines] == ["status"]

    def test_the_header_is_case_insensitive(self) -> None:
        assert parse_note("JOB UPDATED BY alex rivera\nA: 1 => 2").author == "alex rivera"


class TestActivityChanges:
    def test_one_entry_per_changed_field_with_the_author_from_the_note(self, ctx: RecordContext) -> None:
        record = payloads.change_activity(
            "Job Updated by Alex Rivera\nRoof Type: Shingle => Metal\nSquare Feet: 2400 => 2600"
        )
        entries = activity_changes(record, ctx)
        assert [(e.kind, e.field, e.old, e.new, e.author) for e in entries] == [
            ("field", "Roof Type", "Shingle", "Metal", "Alex Rivera"),
            ("field", "Square Feet", "2400", "2600", "Alex Rivera"),
        ]
        assert entries[0].at == datetime(2026, 12, 1, 10, 0, tzinfo=NY)
        assert entries[0].activity_id == "act0000000000000101"

    def test_without_a_name_in_the_note_the_activity_creator_is_the_author(self, ctx: RecordContext) -> None:
        entries = activity_changes(payloads.change_activity("Job Updated\nRoof Type: Shingle => Metal"), ctx)
        assert entries[0].author == "System"

    def test_status_ids_are_mapped_to_current_names_even_when_the_note_says_otherwise(self, ctx: RecordContext) -> None:
        record = payloads.change_activity(
            "Status changed from Old Name One to Old Name Two",
            record_type_name="Status Changed",
            old_status=101,
            new_status=102,
        )
        (entry,) = activity_changes(record, ctx)
        assert (entry.kind, entry.field, entry.old, entry.new) == (
            "status",
            STATUS_FIELD,
            "Estimate Sent",
            "Permit Review",
        )

    def test_a_status_activity_with_ids_and_no_note_still_shows_the_change(self, ctx: RecordContext) -> None:
        record = payloads.change_activity("", record_type_name="Job Status Changed", old_status=102, new_status=103)
        (entry,) = activity_changes(record, ctx)
        assert (entry.old, entry.new) == ("Permit Review", "Job Complete")

    def test_ids_as_text_are_accepted(self, ctx: RecordContext) -> None:
        record = payloads.change_activity("", record_type_name="Status Changed", old_status="101", new_status="103")  # type: ignore[arg-type]
        (entry,) = activity_changes(record, ctx)
        assert (entry.old, entry.new) == ("Estimate Sent", "Job Complete")

    def test_without_ids_the_note_names_are_used(self, ctx: RecordContext) -> None:
        record = payloads.change_activity(
            "Status changed from Estimate Sent to Permit Review", record_type_name="Status Changed"
        )
        (entry,) = activity_changes(record, ctx)
        assert (entry.old, entry.new) == ("Estimate Sent", "Permit Review")

    def test_one_unknown_id_keeps_the_note_name_for_that_side(self, ctx: RecordContext) -> None:
        record = payloads.change_activity(
            "Status changed from Archived Step to Permit Review",
            record_type_name="Status Changed",
            old_status=999,
            new_status=102,
        )
        (entry,) = activity_changes(record, ctx)
        assert (entry.old, entry.new) == ("Archived Step", "Permit Review")

    def test_a_status_line_in_the_field_format_is_mapped_too(self, ctx: RecordContext) -> None:
        record = payloads.change_activity(
            "Job Updated by Alex Rivera\nStatus: Old => Older",
            record_type_name="Status Changed",
            old_status=101,
            new_status=102,
        )
        (entry,) = activity_changes(record, ctx)
        assert (entry.kind, entry.old, entry.new, entry.author) == (
            "status",
            "Estimate Sent",
            "Permit Review",
            "Alex Rivera",
        )

    def test_the_job_workflow_is_searched_first_for_status_ids(self) -> None:
        settings = payloads.account_settings()
        settings["workflows"][1]["status"][0]["id"] = 101  # Another workflow reuses an id.
        schema = AccountSchema.from_api(settings, payloads.account_users(), fetched_at=NOW)
        ctx = RecordContext(tz=NY, schema=schema)
        record = payloads.change_activity("", record_type_name="Status Changed", old_status=101, new_status=101)
        assert activity_changes(record, ctx, workflow="Retail")[0].old == "Lead"
        assert activity_changes(record, ctx, workflow="Roofing")[0].old == "Estimate Sent"

    def test_stage_dates_and_unparseable_lines_become_text_entries(self, ctx: RecordContext) -> None:
        note = (
            "Job Updated by Alex Rivera\n"
            "Stage Date changed: Lead date was cleared (was 3/1/2026)\n"
            "Roof Type: Shingle => Metal\n"
            "Something nobody can parse"
        )
        entries = activity_changes(payloads.change_activity(note), ctx)
        assert [(e.kind, e.field, e.text) for e in entries] == [
            ("text", None, "Stage Date changed: Lead date was cleared (was 3/1/2026)"),
            ("field", "Roof Type", None),
            ("text", None, "Something nobody can parse"),
        ]

    def test_a_modified_activity_with_no_note_has_no_entries(self, ctx: RecordContext) -> None:
        assert activity_changes(payloads.change_activity(""), ctx) == ()
        assert activity_changes({"jnid": "x", "note": None}, ctx) == ()

    def test_an_entry_without_a_date_keeps_none(self, ctx: RecordContext) -> None:
        record = payloads.change_activity("Job Updated\nA: 1 => 2", at=0)
        assert activity_changes(record, ctx)[0].at is None

    def test_the_documented_activity_types(self) -> None:
        assert HISTORY_RECORD_TYPES == ("Job Modified", "Status Changed", "Job Status Changed")
