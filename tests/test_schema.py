from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from httpx import Response

from jobnimbus_mcp.client import JobNimbusClient
from jobnimbus_mcp.errors import AuthenticationError, InputError, ServerError, TransportError, UnexpectedResponseError
from jobnimbus_mcp.schema import AccountSchema, SchemaCache, User, options_text

from . import payloads
from .conftest import NOW

NEW_USER_ID = "usr0000000000000003"


def build_schema(settings: Any = None, users: Any = None) -> AccountSchema:
    return AccountSchema.from_api(
        payloads.account_settings() if settings is None else settings,
        payloads.account_users() if users is None else users,
        fetched_at=NOW,
    )


def user(user_id: str, first: str, last: str, email: str | None, *, active: bool = True) -> dict[str, Any]:
    return {"id": user_id, "first_name": first, "last_name": last, "email": email, "is_active": active}


@pytest.fixture
def schema() -> AccountSchema:
    return build_schema()


class TestFromApiWorkflows:
    def test_parses_workflows_with_object_type_and_status_count(self, schema: AccountSchema) -> None:
        assert [(wf.name, wf.object_type, len(wf.statuses)) for wf in schema.workflows] == [
            ("Roofing", "job", 3),
            ("Retail", "job", 1),
            ("Customer", "contact", 1),
        ]

    def test_statuses_are_sorted_by_order(self) -> None:
        raw = payloads.account_settings()
        raw["workflows"][0]["status"].reverse()
        statuses = build_schema(raw).workflow("Roofing").statuses
        assert [s.name for s in statuses] == ["Estimate Sent", "Permit Review", "Job Complete"]
        assert [s.order for s in statuses] == [1, 2, 3]

    def test_status_flags(self, schema: AccountSchema) -> None:
        complete = schema.workflow("Roofing").status("Job Complete")
        lead = schema.workflow("Retail").status("Lead")
        assert complete is not None
        assert lead is not None
        assert (complete.is_closed, complete.is_lead, complete.is_archived, complete.is_active) == (
            True,
            False,
            False,
            True,
        )
        assert (lead.is_closed, lead.is_lead) == (False, True)

    def test_status_ids_are_parsed(self, schema: AccountSchema) -> None:
        assert [s.id for s in schema.workflow("Roofing").statuses] == [101, 102, 103]
        assert schema.workflow("Roofing").id == 10

    def test_open_statuses_exclude_closed_archived_and_inactive(self) -> None:
        raw = payloads.account_settings()
        extra = {"id": 104, "name": "Archived", "order": 4, "is_active": True, "is_closed": False, "is_archived": True}
        retired = {"id": 105, "name": "Retired", "order": 5, "is_active": False, "is_closed": False}
        raw["workflows"][0]["status"] += [extra, retired]
        workflow = build_schema(raw).workflow("Roofing")
        assert [s.name for s in workflow.open_statuses] == ["Estimate Sent", "Permit Review"]

    def test_missing_order_falls_back_to_list_position(self) -> None:
        raw = {"workflows": [{"name": "W", "status": [{"name": "B"}, {"name": "A"}]}]}
        workflow = build_schema(raw).workflow("W")
        assert [(s.name, s.order) for s in workflow.statuses] == [("B", 0), ("A", 1)]

    def test_flags_default_to_open_active_when_absent(self) -> None:
        workflow = build_schema({"workflows": [{"name": "W", "status": [{"name": "S"}]}]}).workflow("W")
        status = workflow.statuses[0]
        assert (status.is_active, status.is_closed, status.is_archived, status.is_lead) == (True, False, False, False)
        assert workflow.object_type == "job"

    def test_nameless_entries_and_non_objects_are_skipped(self) -> None:
        raw = {
            "workflows": [
                {"name": "  ", "status": []},
                "junk",
                {"name": "W", "status": [{"name": ""}, "junk", {"name": " Real "}]},
            ]
        }
        schema = build_schema(raw)
        assert [wf.name for wf in schema.workflows] == ["W"]
        assert [s.name for s in schema.workflows[0].statuses] == ["Real"]

    def test_pascal_case_keys_are_accepted(self) -> None:
        raw = {"workflows": [{"Name": "W", "Id": 3, "ObjectType": "Job", "Status": [{"Name": "S", "Order": "2"}]}]}
        workflow = build_schema(raw).workflow("W")
        assert (workflow.id, workflow.object_type) == (3, "job")
        assert workflow.statuses[0].order == 2

    def test_non_mapping_settings_are_rejected(self) -> None:
        with pytest.raises(UnexpectedResponseError, match="account/settings"):
            AccountSchema.from_api([], payloads.account_users(), fetched_at=NOW)

    def test_missing_workflows_gives_an_empty_tuple(self) -> None:
        assert build_schema({}).workflows == ()


class TestFromApiTypesAndFields:
    def test_task_types_include_inactive_ones_with_their_flag(self, schema: AccountSchema) -> None:
        assert [(t.id, t.name, t.is_active) for t in schema.task_types] == [
            (5, "Follow Up", True),
            (6, "Old Type", False),
        ]

    def test_activity_types(self, schema: AccountSchema) -> None:
        assert [(t.id, t.name) for t in schema.activity_types] == [(7, "Note"), (8, "Site Update")]

    def test_file_types_and_sources(self, schema: AccountSchema) -> None:
        assert [(t.id, t.name, t.is_active) for t in schema.file_types] == [
            (1, "Document", True),
            (2, "Photo", True),
            (3, "Old Scans", False),
        ]
        assert [t.name for t in schema.sources] == ["Referral"]

    def test_file_types_accept_snake_case_keys(self) -> None:
        raw = {"file_types": [{"id": 9, "name": "Contract", "is_active": True}]}
        assert [(t.id, t.name) for t in build_schema(raw).file_types] == [(9, "Contract")]

    def test_snake_case_type_keys_are_accepted(self) -> None:
        raw = {"task_types": [{"id": 1, "name": "Call", "is_active": False}]}
        task_types = build_schema(raw).task_types
        assert [(t.id, t.name, t.is_active) for t in task_types] == [(1, "Call", False)]

    def test_custom_fields_from_the_custom_fields_list(self, schema: AccountSchema) -> None:
        assert [(cf.title, cf.field, cf.type, cf.object_type) for cf in schema.custom_fields] == [
            ("Roof Type", "cf_string_1", "string", "job"),
            ("Permit Number", "cf_string_2", "string", "job"),
            ("Square Feet", "cf_long_1", "long", "job"),
            ("Contract Value", "cf_double_1", "double", "job"),
            ("Inspection Date", "cf_date_1", "date", "job"),
            ("Warranty Active", "cf_boolean_1", "boolean", "job"),
            ("Internal Code", "cf_string_3", "string", "job"),
            ("Preferred Contact", "cf_string_10", "string", "contact"),
        ]

    def test_custom_fields_from_a_dict_of_lists(self) -> None:
        raw = {
            "customFields": {
                "Job": [{"title": "Roof Type", "field": "cf_string_9", "type": "string"}],
                "contact": [{"title": "Preferred Name", "key": "cf_string_1", "data_type": "string"}],
            }
        }
        fields = build_schema(raw).custom_fields
        assert [(cf.title, cf.field, cf.object_type) for cf in fields] == [
            ("Roof Type", "cf_string_9", "job"),
            ("Preferred Name", "cf_string_1", "contact"),
        ]

    def test_custom_fields_from_a_fields_key(self) -> None:
        raw = {"fields": [{"name": "Panel Count", "field_name": "cf_long_1", "Type": "number"}]}
        (field,) = build_schema(raw).custom_fields
        assert (field.title, field.field, field.type, field.object_type) == ("Panel Count", "cf_long_1", "number", None)

    @pytest.mark.parametrize(("key", "expected"), [("jobFields", "job"), ("contact_fields", "contact")])
    def test_object_type_is_inferred_from_the_key_name(self, key: str, expected: str) -> None:
        (field,) = build_schema({key: [{"title": "X", "field": "cf_string_1"}]}).custom_fields
        assert field.object_type == expected

    def test_untitled_custom_fields_and_unrelated_keys_are_ignored(self) -> None:
        raw = {
            "customFields": [{"field": "cf_string_1"}, "junk", {"title": "Kept", "field": "cf_string_2"}],
            "sources": [{"title": "Not a custom field", "field": "x"}],
        }
        assert [cf.title for cf in build_schema(raw).custom_fields] == ["Kept"]

    def test_custom_field_without_a_key(self) -> None:
        (field,) = build_schema({"customFields": [{"title": "Label Only"}]}).custom_fields
        assert field.field is None
        assert field.type is None


class TestCustomFieldDefinitions:
    """Options and flags, as `GET account/settings` reports them."""

    @staticmethod
    def field(schema: AccountSchema, title: str) -> Any:
        return next(cf for cf in schema.custom_fields if cf.title == title)

    def test_a_dropdown_carries_its_options_in_order(self, schema: AccountSchema) -> None:
        roof = self.field(schema, "Roof Type")
        assert roof.is_dropdown is True
        assert roof.options == ("Shingle", "Metal", "Tile", "Flat")
        assert roof.type == "string"

    def test_a_plain_field_has_no_options_and_is_not_a_dropdown(self, schema: AccountSchema) -> None:
        permit = self.field(schema, "Permit Number")
        assert permit.options == ()
        assert permit.is_dropdown is False

    def test_flags_default_to_visible_not_required_not_currency(self, schema: AccountSchema) -> None:
        permit = self.field(schema, "Permit Number")
        assert (permit.is_required, permit.is_visible, permit.is_currency) == (False, True, False)

    def test_required_and_hidden_flags(self, schema: AccountSchema) -> None:
        code = self.field(schema, "Internal Code")
        assert (code.is_required, code.is_visible) == (True, False)

    def test_currency_flag(self, schema: AccountSchema) -> None:
        assert self.field(schema, "Contract Value").is_currency is True

    def test_contact_dropdowns_are_read_from_the_contact_list(self, schema: AccountSchema) -> None:
        preferred = self.field(schema, "Preferred Contact")
        assert preferred.object_type == "contact"
        assert preferred.options == ("Phone", "Email", "Text")

    def test_options_are_stripped_deduplicated_and_junk_is_dropped(self) -> None:
        raw = {
            "custom_fields_job": [
                {
                    "title": "Tier",
                    "field": "cf_string_1",
                    "is_ddn": True,
                    "options": [" Gold ", "Gold", "", None, {}, "Tin"],
                }
            ]
        }
        (tier,) = build_schema(raw).custom_fields
        assert tier.options == ("Gold", "Tin")

    def test_options_that_are_not_a_list_are_ignored(self) -> None:
        raw = {"custom_fields_job": [{"title": "Tier", "field": "cf_string_1", "options": "Gold"}]}
        assert build_schema(raw).custom_fields[0].options == ()

    def test_options_without_the_dropdown_flag_still_make_a_dropdown(self) -> None:
        raw = {"custom_fields_job": [{"title": "Tier", "field": "cf_string_1", "options": ["Gold"]}]}
        assert build_schema(raw).custom_fields[0].is_dropdown is True

    def test_an_explicit_false_dropdown_flag_wins_over_leftover_options(self) -> None:
        raw = {"custom_fields_job": [{"title": "Tier", "field": "cf_string_1", "is_ddn": False, "options": ["Gold"]}]}
        (tier,) = build_schema(raw).custom_fields
        assert tier.is_dropdown is False
        assert tier.options == ("Gold",)

    def test_flags_that_are_not_booleans_fall_back_to_the_defaults(self) -> None:
        raw = {"custom_fields_job": [{"title": "Tier", "field": "cf_string_1", "visible": "no", "is_required": 1}]}
        (tier,) = build_schema(raw).custom_fields
        assert (tier.is_required, tier.is_visible, tier.is_currency) == (False, True, False)

    def test_the_object_type_comes_from_the_settings_key(self) -> None:
        raw = {
            "custom_fields_job": [{"title": "A", "field": "cf_string_1"}],
            "custom_fields_contact": [{"title": "B", "field": "cf_string_2"}],
            "custom_fields_workorder": [{"title": "C", "field": "cf_string_3"}],
        }
        assert [(cf.title, cf.object_type) for cf in build_schema(raw).custom_fields] == [
            ("A", "job"),
            ("B", "contact"),
            ("C", "workorder"),
        ]

    def test_key_is_the_system_key_or_else_the_display_name(self) -> None:
        raw = {"custom_fields_job": [{"title": "Keyed", "field": "cf_string_1"}, {"title": "Label Only"}]}
        keyed, label_only = build_schema(raw).custom_fields
        assert (keyed.key, label_only.key) == ("cf_string_1", "Label Only")


class TestCustomFieldLookup:
    def test_custom_fields_for_returns_one_object_types_fields_in_account_order(self, schema: AccountSchema) -> None:
        assert [cf.title for cf in schema.custom_fields_for("job")] == [
            "Roof Type",
            "Permit Number",
            "Square Feet",
            "Contract Value",
            "Inspection Date",
            "Warranty Active",
            "Internal Code",
        ]
        assert [cf.title for cf in schema.custom_fields_for("contact")] == ["Preferred Contact"]

    def test_custom_fields_for_an_object_type_without_fields_is_empty(self, schema: AccountSchema) -> None:
        assert schema.custom_fields_for("workorder") == ()

    @pytest.mark.parametrize("name", ["Roof Type", "roof type", "  ROOF   type ", "Roof\tType"])
    def test_a_display_name_matches_ignoring_case_and_spacing(self, schema: AccountSchema, name: str) -> None:
        assert schema.custom_field(name, "job").field == "cf_string_1"

    def test_a_system_key_matches_exactly(self, schema: AccountSchema) -> None:
        assert schema.custom_field("cf_long_1", "job").title == "Square Feet"
        assert schema.custom_field(" cf_long_1 ", "job").title == "Square Feet"

    def test_a_system_key_is_not_matched_case_insensitively(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="no job custom field 'CF_LONG_1'"):
            schema.custom_field("CF_LONG_1", "job")

    def test_the_object_type_scopes_the_lookup(self, schema: AccountSchema) -> None:
        assert schema.custom_field("Preferred Contact", "contact").field == "cf_string_10"
        with pytest.raises(InputError, match="no job custom field 'Preferred Contact'"):
            schema.custom_field("Preferred Contact", "job")

    def test_a_partial_name_suggests_the_fields_that_contain_it(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            schema.custom_field("Roof", "job")
        assert "Did you mean: 'Roof Type'?" in caught.value.message

    def test_a_typo_suggests_the_closest_name(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            schema.custom_field("Permit Numbr", "job")
        assert "Did you mean: 'Permit Number'?" in caught.value.message

    def test_a_name_with_no_near_match_lists_every_field_of_that_object_type(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            schema.custom_field("Zzz", "job")
        message = caught.value.message
        assert "no job custom field 'Zzz'" in message
        assert "Job custom fields: 'Contract Value'" in message
        assert "'Roof Type'" in message
        assert "Preferred Contact" not in message

    def test_two_fields_with_the_same_name_ask_for_the_key(self) -> None:
        raw = {
            "custom_fields_job": [
                {"title": "Notes", "field": "cf_string_1"},
                {"title": "notes", "field": "cf_string_2"},
            ]
        }
        schema = build_schema(raw)
        with pytest.raises(
            InputError, match=r"Several job custom fields are named 'Notes'.*'cf_string_1', 'cf_string_2'"
        ):
            schema.custom_field("Notes", "job")
        assert schema.custom_field("cf_string_2", "job").title == "notes"

    def test_a_field_without_a_system_key_is_found_by_its_name(self) -> None:
        schema = build_schema({"custom_fields_job": [{"title": "Label Only"}]})
        assert schema.custom_field("label only", "job").title == "Label Only"

    def test_the_message_for_an_account_without_fields_says_none(self) -> None:
        with pytest.raises(InputError, match="Job custom fields: none"):
            build_schema({}).custom_field("Anything", "job")


class TestFileTypeLookup:
    def test_file_type_matches_ignoring_case_and_spacing(self, schema: AccountSchema) -> None:
        photo = schema.file_type("  photo ")
        assert (photo.id, photo.name) == (2, "Photo")

    def test_an_unknown_file_type_lists_the_active_ones(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            schema.file_type("Video")
        assert "Valid file types: 'Document', 'Photo'" in caught.value.message
        assert "Old Scans" not in caught.value.message

    def test_an_inactive_file_type_is_not_offered(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="no file type named 'Old Scans'"):
            schema.file_type("Old Scans")


class TestFromApiUsers:
    def test_users_are_parsed(self, schema: AccountSchema) -> None:
        assert [(u.id, u.name, u.email, u.is_active) for u in schema.users] == [
            (payloads.ACTOR_ID, "Alex Rivera", payloads.ACTOR_EMAIL, True),
            (payloads.TEAMMATE_ID, "Dana Reyes", "dana@example.com", True),
        ]

    def test_emails_are_lowercased(self) -> None:
        users = {"users": [user("u1", "A", "B", "A.B@Example.COM")]}
        assert build_schema(users=users).users[0].email == "a.b@example.com"

    def test_a_bare_list_of_users_is_accepted(self) -> None:
        assert [u.id for u in build_schema(users=[user("u1", "A", "B", None)]).users] == ["u1"]

    def test_users_without_an_id_are_skipped(self) -> None:
        users = {"users": [{"first_name": "No", "last_name": "Id"}, "junk", user("u1", "A", "B", None)]}
        assert [u.id for u in build_schema(users=users).users] == ["u1"]

    def test_jnid_key_is_accepted_as_the_id(self) -> None:
        users = {"users": [{"jnid": "u9", "first_name": "A", "last_name": "B"}]}
        assert build_schema(users=users).users[0].id == "u9"

    @pytest.mark.parametrize("bad", [{"users": "nope"}, "nope", None])
    def test_unexpected_users_shape_is_rejected(self, bad: Any) -> None:
        with pytest.raises(UnexpectedResponseError, match="account/users"):
            AccountSchema.from_api(payloads.account_settings(), bad, fetched_at=NOW)

    @pytest.mark.parametrize(
        ("first", "last", "email", "expected"),
        [
            ("Ana", "Lopez", "ana@example.com", "Ana Lopez"),
            ("Ana", "", "ana@example.com", "Ana"),
            ("", "", "ana@example.com", "ana@example.com"),
            ("", "", None, "u1"),
        ],
    )
    def test_display_name_falls_back_to_email_then_id(
        self, first: str, last: str, email: str | None, expected: str
    ) -> None:
        assert User(id="u1", first_name=first, last_name=last, email=email, is_active=True).name == expected

    def test_user_name_lookup(self, schema: AccountSchema) -> None:
        assert schema.user_name(payloads.TEAMMATE_ID) == "Dana Reyes"
        assert schema.user_name("usr-unknown") is None
        assert schema.user_name(None) is None
        assert schema.user_name("") is None


class TestWorkflowLookup:
    def test_lookup_is_case_and_whitespace_insensitive(self, schema: AccountSchema) -> None:
        assert schema.workflow("  rooFING ").name == "Roofing"

    def test_internal_whitespace_is_collapsed(self) -> None:
        raw = {"workflows": [{"name": "Gutter   Install", "object_type": "job"}]}
        assert build_schema(raw).workflow("gutter install").name == "Gutter   Install"

    def test_unknown_workflow_lists_the_valid_job_workflows(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            schema.workflow("Intercon")
        message = caught.value.message
        assert "'Intercon'" in message
        assert "'Retail', 'Roofing'" in message
        assert "Customer" not in message  # a contact workflow is not a job workflow

    def test_object_type_selects_the_workflow_family(self, schema: AccountSchema) -> None:
        assert schema.workflow("Customer", object_type="contact").name == "Customer"
        with pytest.raises(InputError):
            schema.workflow("Customer")

    def test_inactive_workflows_are_hidden_while_an_active_one_exists(self) -> None:
        raw = {
            "workflows": [
                {"name": "Old", "object_type": "job", "is_active": False},
                {"name": "New", "object_type": "job", "is_active": True},
            ]
        }
        schema = build_schema(raw)
        assert [wf.name for wf in schema.workflows_for("job")] == ["New"]
        with pytest.raises(InputError, match="'New'"):
            schema.workflow("Old")

    def test_inactive_workflows_are_usable_when_none_are_active(self) -> None:
        raw = {"workflows": [{"name": "Old", "object_type": "job", "is_active": False}]}
        assert build_schema(raw).workflow("old").name == "Old"

    def test_status_lookup_on_a_workflow(self, schema: AccountSchema) -> None:
        workflow = schema.workflow("Roofing")
        found = workflow.status(" permit   REVIEW")
        assert found is not None
        assert found.name == "Permit Review"
        assert workflow.status("Nope") is None


class TestResolveStatuses:
    def test_returns_canonical_names_in_the_requested_order(self, schema: AccountSchema) -> None:
        workflow = schema.workflow("Roofing")
        assert schema.resolve_statuses(["permit review", "ESTIMATE SENT"], [workflow]) == [
            "Permit Review",
            "Estimate Sent",
        ]

    def test_duplicates_collapse_to_one(self, schema: AccountSchema) -> None:
        workflow = schema.workflow("Roofing")
        assert schema.resolve_statuses(["estimate sent", "Estimate Sent", " estimate  sent "], [workflow]) == [
            "Estimate Sent"
        ]

    def test_unknown_status_names_the_scope_and_lists_valid_statuses(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            schema.resolve_statuses(["Done"], [schema.workflow("Roofing")])
        message = caught.value.message
        assert "'Done'" in message
        assert "'Roofing'" in message
        assert "'Estimate Sent', 'Job Complete', 'Permit Review'" in message

    def test_several_workflows_are_searched_together(self, schema: AccountSchema) -> None:
        scope = [schema.workflow("Roofing"), schema.workflow("Retail")]
        assert schema.resolve_statuses(["lead", "Job complete"], scope) == ["Lead", "Job Complete"]

    def test_an_empty_scope_says_this_account(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="this account"):
            schema.resolve_statuses(["Lead"], [])

    def test_an_empty_request_resolves_to_nothing(self, schema: AccountSchema) -> None:
        assert schema.resolve_statuses([], [schema.workflow("Retail")]) == []


class TestStatusName:
    def test_maps_a_status_id_to_its_current_name(self, schema: AccountSchema) -> None:
        assert schema.status_name(101) == "Estimate Sent"
        assert schema.status_name(201) == "Lead"

    def test_accepts_the_id_as_digits_and_rejects_nonsense(self, schema: AccountSchema) -> None:
        assert schema.status_name("102") == "Permit Review"
        for bad in (None, "", "abc", True, 999, 301):  # 301 is a contact status
            assert schema.status_name(bad) is None

    def test_a_workflow_that_is_switched_off_still_names_its_old_statuses(self) -> None:
        raw = payloads.account_settings()
        raw["workflows"][1]["is_active"] = False
        assert build_schema(raw).status_name(201) == "Lead"

    def test_the_preferred_workflow_wins_when_ids_repeat(self) -> None:
        raw = payloads.account_settings()
        raw["workflows"][1]["status"][0]["id"] = 101
        schema = build_schema(raw)
        assert schema.status_name(101, prefer="retail") == "Lead"
        assert schema.status_name(101, prefer="Roofing") == "Estimate Sent"
        assert schema.status_name(101, prefer="Nope") == "Estimate Sent"
        assert schema.status_name(101) == "Estimate Sent"


class TestNamedTypes:
    def test_lookup_is_case_insensitive_and_returns_the_id(self, schema: AccountSchema) -> None:
        found = schema.task_type("  follow   up ")
        assert (found.id, found.name) == (5, "Follow Up")
        assert schema.activity_type("site update").id == 8

    def test_inactive_task_type_is_ignored_while_active_ones_exist(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            schema.task_type("Old Type")
        assert "'Follow Up'" in caught.value.message
        assert "Old Type" not in caught.value.message.split("Valid")[1]

    def test_inactive_activity_type_is_ignored(self) -> None:
        raw = {
            "activityTypes": [
                {"ActivityTypeId": 1, "TypeName": "Note", "IsActive": True},
                {"ActivityTypeId": 2, "TypeName": "Legacy", "IsActive": False},
            ]
        }
        with pytest.raises(InputError, match="activity type named 'Legacy'"):
            build_schema(raw).activity_type("Legacy")

    def test_inactive_types_are_used_when_nothing_is_active(self) -> None:
        raw = {"taskTypes": [{"TaskTypeId": 6, "TypeName": "Old Type", "IsActive": False}]}
        assert build_schema(raw).task_type("old type").id == 6

    def test_unknown_type_lists_the_valid_ones(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="Valid activity types: 'Note', 'Site Update'"):
            schema.activity_type("Memo")


class TestResolveUser:
    @pytest.fixture
    def team(self) -> AccountSchema:
        users = {
            "users": [
                user(payloads.ACTOR_ID, "Alex", "Rivera", payloads.ACTOR_EMAIL),
                user(payloads.TEAMMATE_ID, "Dana", "Reyes", "dana@example.com"),
                user(NEW_USER_ID, "Dana", "Smith", "dana.smith@example.com"),
                user("usr4", "Pat", "Lee", "pat@example.com", active=False),
                user("usr5", "Pat", "Moss", "pat.moss@example.com"),
                user("usr6", "Sam", "Twin", "sam1@example.com"),
                user("usr7", "Sam", "Twin", "sam2@example.com"),
            ]
        }
        return build_schema(users=users)

    def test_me_resolves_through_the_actor_email(self, team: AccountSchema) -> None:
        assert team.resolve_user("me", actor_email=payloads.ACTOR_EMAIL).id == payloads.ACTOR_ID

    def test_me_is_case_insensitive_and_so_is_the_actor_email(self, team: AccountSchema) -> None:
        assert team.resolve_user(" ME ", actor_email="ALEX@Example.com").id == payloads.ACTOR_ID

    def test_me_without_an_actor_explains_how_to_fix_it(self, team: AccountSchema) -> None:
        with pytest.raises(InputError, match="JOBNIMBUS_ACTOR_EMAIL"):
            team.resolve_user("me", actor_email=None)

    def test_me_with_an_actor_that_is_not_a_user(self, team: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            team.resolve_user("me", actor_email="ghost@example.com")
        assert "ghost@example.com" in caught.value.message
        assert "doesn't match any JobNimbus user" in caught.value.message

    def test_by_email_ignores_case(self, team: AccountSchema) -> None:
        assert team.resolve_user("DANA@example.com", actor_email=None).id == payloads.TEAMMATE_ID

    def test_by_id(self, team: AccountSchema) -> None:
        assert team.resolve_user(NEW_USER_ID, actor_email=None).name == "Dana Smith"

    def test_by_exact_full_name(self, team: AccountSchema) -> None:
        assert team.resolve_user("dana  reyes", actor_email=None).id == payloads.TEAMMATE_ID

    def test_by_unique_partial_name(self, team: AccountSchema) -> None:
        assert team.resolve_user("reyes", actor_email=None).id == payloads.TEAMMATE_ID

    def test_partial_match_prefers_active_users(self, team: AccountSchema) -> None:
        assert team.resolve_user("pat", actor_email=None).id == "usr5"

    def test_inactive_user_is_found_when_it_is_the_only_partial_match(self, team: AccountSchema) -> None:
        assert team.resolve_user("lee", actor_email=None).id == "usr4"

    def test_ambiguous_partial_lists_the_matches(self, team: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            team.resolve_user("dana", actor_email=None)
        message = caught.value.message
        assert "matches several users" in message
        assert "'Dana Reyes', 'Dana Smith'" in message

    def test_two_users_with_the_same_full_name_are_ambiguous(self, team: AccountSchema) -> None:
        with pytest.raises(InputError, match="matches several users"):
            team.resolve_user("Sam Twin", actor_email=None)

    def test_unknown_user_lists_active_users(self, team: AccountSchema) -> None:
        with pytest.raises(InputError) as caught:
            team.resolve_user("Zed", actor_email=None)
        message = caught.value.message
        assert "No JobNimbus user matches 'Zed'" in message
        assert "'Dana Reyes'" in message
        assert "Pat Lee" not in message  # inactive

    def test_unknown_email_falls_through_to_the_no_match_error(self, team: AccountSchema) -> None:
        with pytest.raises(InputError, match="No JobNimbus user matches"):
            team.resolve_user("nobody@example.com", actor_email=None)


class TestOptionsText:
    def test_sorted_case_insensitively_and_quoted(self) -> None:
        assert options_text(["b", "A", "c"]) == "'A', 'b', 'c'"

    def test_duplicates_are_removed(self) -> None:
        assert options_text(["x", "x", "y"]) == "'x', 'y'"

    def test_empty_says_none(self) -> None:
        assert options_text([]) == "none"

    def test_long_lists_are_cut_with_a_count(self) -> None:
        text = options_text(f"name{n:03d}" for n in range(45))
        assert text.endswith(", and 5 more")
        assert text.count("'name") == 40


class MutableClock:
    def __init__(self, start: datetime = NOW) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class TestSchemaCache:
    async def test_caches_within_the_ttl(self, schema_routes: respx.MockRouter, client: JobNimbusClient) -> None:
        clock = MutableClock()
        cache = SchemaCache(client, ttl_seconds=900, clock=clock)
        first = await cache.get()
        clock.advance(seconds=899)
        second = await cache.get()
        assert second is first
        assert schema_routes.calls.call_count == 2  # one settings call and one users call

    async def test_refreshes_once_the_ttl_has_passed(
        self, schema_routes: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        clock = MutableClock()
        cache = SchemaCache(client, ttl_seconds=900, clock=clock)
        first = await cache.get()
        clock.advance(seconds=900)
        second = await cache.get()
        assert second is not first
        assert second.fetched_at == NOW + timedelta(seconds=900)
        assert schema_routes.calls.call_count == 4

    async def test_refresh_flag_forces_a_reload(self, schema_routes: respx.MockRouter, client: JobNimbusClient) -> None:
        cache = SchemaCache(client, ttl_seconds=900, clock=MutableClock())
        first = await cache.get()
        second = await cache.get(refresh=True)
        assert second is not first
        assert schema_routes.calls.call_count == 4

    async def test_a_refreshed_schema_reflects_new_api_data(
        self, schema_routes: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        cache = SchemaCache(client, ttl_seconds=900, clock=MutableClock())
        assert [u.id for u in (await cache.get()).users] == [payloads.ACTOR_ID, payloads.TEAMMATE_ID]
        users = deepcopy(payloads.account_users())
        users["users"].append(user(NEW_USER_ID, "New", "Hire", "new@example.com"))
        schema_routes.get("/account/users").respond(json=users)
        assert NEW_USER_ID in [u.id for u in (await cache.get(refresh=True)).users]

    async def test_concurrent_callers_share_one_load(
        self, schema_routes: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        cache = SchemaCache(client, ttl_seconds=900, clock=MutableClock())
        results = await asyncio.gather(*(cache.get() for _ in range(5)))
        assert all(result is results[0] for result in results)
        assert schema_routes.calls.call_count == 2

    async def test_a_failed_load_is_not_cached(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        router.get("/account/users").respond(json=payloads.account_users())
        settings_route = router.get("/account/settings")
        settings_route.side_effect = [Response(401), Response(200, json=payloads.account_settings())]
        cache = SchemaCache(client, ttl_seconds=900, clock=MutableClock())
        with pytest.raises(AuthenticationError):
            await cache.get()
        schema = await cache.get()
        assert schema.workflow("Roofing").name == "Roofing"

    async def test_default_clock_is_real_utc_time(
        self, schema_routes: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        schema = await SchemaCache(client, ttl_seconds=900).get()
        assert abs((datetime.now(UTC) - schema.fetched_at).total_seconds()) < 60


class Outage:
    """Switchable JobNimbus outage for the account endpoints."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.failure: Response | Exception | None = None
        self.calls = 0
        router.get("/account/settings").mock(side_effect=self._settings)
        router.get("/account/users").respond(json=payloads.account_users())

    def _settings(self, _request: httpx.Request) -> Response:
        self.calls += 1
        if isinstance(self.failure, Exception):
            raise self.failure
        return self.failure or Response(200, json=payloads.account_settings())


class TestSchemaCacheStaleFallback:
    @pytest.fixture
    def outage(self, router: respx.MockRouter) -> Outage:
        return Outage(router)

    @pytest.mark.parametrize(
        "failure",
        [Response(500, json={"message": "down"}), Response(503), Response(429), httpx.ConnectError("offline")],
        ids=["500", "503", "429", "connect-error"],
    )
    async def test_an_expired_schema_is_served_when_the_refresh_fails(
        self,
        outage: Outage,
        client: JobNimbusClient,
        caplog: pytest.LogCaptureFixture,
        failure: Response | Exception,
    ) -> None:
        clock = MutableClock()
        cache = SchemaCache(client, ttl_seconds=900, clock=clock)
        first = await cache.get()
        clock.advance(seconds=901)
        outage.failure = failure
        with caplog.at_level(logging.WARNING, logger="jobnimbus_mcp.schema"):
            second = await cache.get()
        assert second is first
        assert any("using the cached copy" in record.getMessage() for record in caplog.records)

    async def test_the_stale_copy_keeps_its_age_so_the_next_call_tries_again(
        self, outage: Outage, client: JobNimbusClient
    ) -> None:
        clock = MutableClock()
        cache = SchemaCache(client, ttl_seconds=900, clock=clock)
        first = await cache.get()
        clock.advance(seconds=901)
        outage.failure = Response(500)
        assert await cache.get() is first
        outage.failure = None
        recovered = await cache.get()
        assert recovered is not first
        assert recovered.fetched_at == clock.now

    async def test_a_forced_refresh_also_falls_back_to_the_cached_schema(
        self, outage: Outage, client: JobNimbusClient
    ) -> None:
        cache = SchemaCache(client, ttl_seconds=900, clock=MutableClock())
        first = await cache.get()
        outage.failure = Response(500)
        assert await cache.get(refresh=True) is first

    async def test_without_a_cached_schema_the_failure_is_raised(self, outage: Outage, client: JobNimbusClient) -> None:
        outage.failure = Response(500, json={"message": "down"})
        cache = SchemaCache(client, ttl_seconds=900, clock=MutableClock())
        with pytest.raises(ServerError):
            await cache.get()

    async def test_without_a_cached_schema_a_network_failure_is_raised(
        self, outage: Outage, client: JobNimbusClient
    ) -> None:
        outage.failure = httpx.ConnectError("offline")
        with pytest.raises(TransportError):
            await SchemaCache(client, ttl_seconds=900, clock=MutableClock()).get()

    @pytest.mark.parametrize("status", [401, 403])
    async def test_a_rejected_key_is_never_hidden_by_the_cache(
        self, outage: Outage, client: JobNimbusClient, status: int
    ) -> None:
        clock = MutableClock()
        cache = SchemaCache(client, ttl_seconds=900, clock=clock)
        await cache.get()
        clock.advance(seconds=901)
        outage.failure = Response(status)
        with pytest.raises(AuthenticationError):
            await cache.get()

    async def test_a_cache_hit_makes_no_request_even_during_an_outage(
        self, outage: Outage, client: JobNimbusClient
    ) -> None:
        cache = SchemaCache(client, ttl_seconds=900, clock=MutableClock())
        first = await cache.get()
        calls = outage.calls
        outage.failure = Response(500)
        assert await cache.get() is first
        assert outage.calls == calls
