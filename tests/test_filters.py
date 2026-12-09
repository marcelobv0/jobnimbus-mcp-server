from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

import pytest

from jobnimbus_mcp import filters
from jobnimbus_mcp.errors import InputError
from jobnimbus_mcp.filters import CompiledFilters, CustomFilter, compile_custom_filters
from jobnimbus_mcp.schema import AccountSchema

from . import payloads
from .conftest import NOW

NY = ZoneInfo("America/New_York")
DEC_1 = 1796083200  # 2026-12-01 00:00 UTC, how JobNimbus stores a date-only custom field.
DAY = 86400


@pytest.fixture
def schema() -> AccountSchema:
    return AccountSchema.from_api(payloads.account_settings(), payloads.account_users(), fetched_at=NOW)


def compile_one(schema: AccountSchema, field: str, op: Any, value: Any = None) -> CompiledFilters:
    return compile_custom_filters([CustomFilter(field=field, op=op, value=value)], schema, NY)


class TestWildcardHelpers:
    @pytest.mark.parametrize(
        ("text", "escaped"),
        [("plain", "plain"), ("a*b", "a\\*b"), ("what?", "what\\?"), ("a\\b", "a\\\\b"), ("*?*", "\\*\\?\\*")],
    )
    def test_escape_wildcard(self, text: str, escaped: str) -> None:
        assert filters.escape_wildcard(text) == escaped

    def test_wildcard_and_prefix(self) -> None:
        assert filters.wildcard("name", "*x*") == {"wildcard": {"name": "*x*"}}
        assert filters.prefix("name", "x") == {"prefix": {"name": "x"}}

    def test_any_of_nests_a_should(self) -> None:
        one, two = filters.term("a", 1), filters.term("b", 2)
        assert filters.any_of([one, two]) == {"bool": {"should": [one, two]}}

    def test_any_of_needs_a_clause(self) -> None:
        with pytest.raises(ValueError, match="at least one clause"):
            filters.any_of([])


class TestBuildFilter:
    def test_must_and_must_not(self) -> None:
        keep, drop = filters.term("a", 1), filters.term("b", 2)
        assert filters.build_filter([keep], [drop]) == {"must": [keep], "must_not": [drop]}

    def test_skips_none_and_empty_sides(self) -> None:
        keep = filters.term("a", 1)
        assert filters.build_filter([None, keep]) == {"must": [keep]}
        assert filters.build_filter([], [None, keep]) == {"must_not": [keep]}

    def test_nothing_left_is_none(self) -> None:
        assert filters.build_filter() is None
        assert filters.build_filter([None], [None]) is None


class TestContactNameClauses:
    @staticmethod
    def clause(word: str) -> dict[str, Any]:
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

    def test_one_clause_per_lowercased_word(self) -> None:
        assert filters.contact_name_clauses("  Jane   SMITH ") == [self.clause("jane"), self.clause("smith")]

    def test_wildcard_characters_are_escaped(self) -> None:
        assert filters.contact_name_clauses("a*b?") == [self.clause("a\\*b\\?")]

    @pytest.mark.parametrize("text", ["", "   "])
    def test_blank_text_has_no_clauses(self, text: str) -> None:
        assert filters.contact_name_clauses(text) == []


class TestTextFields:
    def test_equals_is_a_term_and_keeps_the_text_as_typed(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Permit Number", "equals", "  P-2026-0042 ")
        assert result == CompiledFilters(
            must=({"term": {"cf_string_2": "P-2026-0042"}},), descriptions=("Permit Number is P-2026-0042",)
        )

    def test_not_equals_goes_to_must_not(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Permit Number", "not_equals", "P-1")
        assert result.must == ()
        assert result.must_not == ({"term": {"cf_string_2": "P-1"}},)
        assert result.descriptions == ("Permit Number is not P-1",)

    def test_in_is_a_terms_without_duplicates(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Permit Number", "in", ["P-1", "P-2", "P-1"])
        assert result.must == ({"terms": {"cf_string_2": ["P-1", "P-2"]}},)
        assert result.descriptions == ("Permit Number is one of P-1, P-2",)

    def test_contains_is_a_lowercase_wildcard_with_the_text_escaped(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Permit Number", "contains", "P-20*")
        assert result.must == ({"wildcard": {"cf_string_2": "*p-20\\**"}},)
        assert result.descriptions == ("Permit Number contains 'p-20*'",)

    def test_starts_with_is_a_lowercase_prefix(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Permit Number", "starts_with", "P-20")
        assert result.must == ({"prefix": {"cf_string_2": "p-20"}},)
        assert result.descriptions == ("Permit Number starts with 'p-20'",)

    def test_is_set_matches_any_text_and_is_not_set_excludes_it(self, schema: AccountSchema) -> None:
        wildcard = {"wildcard": {"cf_string_2": "?*"}}
        is_set = compile_one(schema, "Permit Number", "is_set")
        not_set = compile_one(schema, "Permit Number", "is_not_set")
        assert (is_set.must, is_set.must_not, is_set.descriptions) == ((wildcard,), (), ("Permit Number is set",))
        assert (not_set.must, not_set.must_not, not_set.descriptions) == (
            (),
            (wildcard,),
            ("Permit Number is not set",),
        )

    def test_value_is_ignored_for_is_set(self, schema: AccountSchema) -> None:
        assert compile_one(schema, "Permit Number", "is_set", "ignored") == compile_one(
            schema, "Permit Number", "is_set"
        )

    @pytest.mark.parametrize("op", ["gt", "gte", "lt", "lte"])
    def test_range_operators_do_not_fit_text(self, schema: AccountSchema, op: str) -> None:
        with pytest.raises(InputError, match=rf"Operator '{op}' doesn't work on 'Permit Number' \(text field\)"):
            compile_one(schema, "Permit Number", op, "a")

    @pytest.mark.parametrize("value", ["", "   ", True, ["a"]])
    def test_a_blank_or_wrong_typed_value_is_an_error(self, schema: AccountSchema, value: Any) -> None:
        with pytest.raises(InputError):
            compile_one(schema, "Permit Number", "equals", value)


class TestDropdownFields:
    def test_a_value_is_normalized_to_the_option(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Roof Type", "equals", " shingle ")
        assert result.must == ({"term": {"cf_string_1": "Shingle"}},)
        assert result.descriptions == ("Roof Type is Shingle",)

    def test_a_value_that_is_not_an_option_lists_the_options(self, schema: AccountSchema) -> None:
        with pytest.raises(
            InputError,
            match=r"'Thatch' isn't an option of the dropdown 'Roof Type'\. Options: 'Flat', 'Metal', 'Shingle'",
        ):
            compile_one(schema, "Roof Type", "equals", "Thatch")

    def test_in_normalizes_every_value(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Roof Type", "in", ["tile", "METAL", "Tile"])
        assert result.must == ({"terms": {"cf_string_1": ["Tile", "Metal"]}},)
        assert result.descriptions == ("Roof Type is one of Tile, Metal",)

    def test_one_bad_value_in_a_list_is_an_error(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="'Thatch' isn't an option"):
            compile_one(schema, "Roof Type", "in", ["Tile", "Thatch"])

    def test_not_equals_checks_the_option_too(self, schema: AccountSchema) -> None:
        assert compile_one(schema, "Roof Type", "not_equals", "metal").must_not == ({"term": {"cf_string_1": "Metal"}},)
        with pytest.raises(InputError, match="isn't an option"):
            compile_one(schema, "Roof Type", "not_equals", "Thatch")

    def test_the_error_names_the_field_kind_for_a_bad_operator(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match=r"doesn't work on 'Roof Type' \(dropdown field\)"):
            compile_one(schema, "Roof Type", "gt", "a")


class TestNumberFields:
    @pytest.mark.parametrize(
        ("value", "sent"), [(2400, 2400), (2400.0, 2400.0), ("2400", 2400), (" 2,400 ", 2400), ("12.5", 12.5)]
    )
    def test_equals_is_a_term(self, schema: AccountSchema, value: Any, sent: float) -> None:
        assert compile_one(schema, "Square Feet", "equals", value).must == ({"term": {"cf_long_1": sent}},)

    def test_not_equals_goes_to_must_not(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Square Feet", "not_equals", 0)
        assert result.must_not == ({"term": {"cf_long_1": 0}},)
        assert result.descriptions == ("Square Feet is not 0",)

    def test_in_is_a_terms(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Square Feet", "in", [1000, "2000"])
        assert result.must == ({"terms": {"cf_long_1": [1000, 2000]}},)

    @pytest.mark.parametrize(("op", "symbol"), [("gt", ">"), ("gte", ">="), ("lt", "<"), ("lte", "<=")])
    def test_range_operators(self, schema: AccountSchema, op: str, symbol: str) -> None:
        result = compile_one(schema, "Contract Value", op, 10000)
        assert result.must == ({"range": {"cf_double_1": {op: 10000}}},)
        assert result.descriptions == (f"Contract Value {symbol} 10000",)

    def test_an_upper_bound_on_a_number_has_no_zero_guard(self, schema: AccountSchema) -> None:
        # Unlike a date, 0 is a real value to ask about, so `lt` is sent as typed.
        assert compile_one(schema, "Square Feet", "lt", 5).must == ({"range": {"cf_long_1": {"lt": 5}}},)

    def test_is_set_means_above_or_below_zero(self, schema: AccountSchema) -> None:
        above, below = {"range": {"cf_long_1": {"gt": 0}}}, {"range": {"cf_long_1": {"lt": 0}}}
        result = compile_one(schema, "Square Feet", "is_set")
        assert result.must == ({"bool": {"should": [above, below]}},)
        assert result.must_not == ()

    def test_is_not_set_excludes_both_ranges(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Square Feet", "is_not_set")
        assert result.must == ()
        assert result.must_not == ({"range": {"cf_long_1": {"gt": 0}}}, {"range": {"cf_long_1": {"lt": 0}}})
        assert result.descriptions == ("Square Feet is not set",)

    @pytest.mark.parametrize("value", ["abc", "nan", "inf", True, {"a": 1}])
    def test_a_value_that_is_not_a_number_is_an_error(self, schema: AccountSchema, value: Any) -> None:
        with pytest.raises(InputError, match=r"Square Feet.*number"):
            compile_one(schema, "Square Feet", "gt", value)

    def test_a_list_for_a_range_operator_needs_the_in_operator(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="takes a single `value`"):
            compile_one(schema, "Square Feet", "gt", [1])

    def test_contains_does_not_fit_a_number(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match=r"Operator 'contains' doesn't work on 'Square Feet' \(number field\)"):
            compile_one(schema, "Square Feet", "contains", "2")


class TestDateFields:
    def test_equals_a_bare_date_is_a_term_at_midnight_utc(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "equals", "2026-12-01")
        assert result.must == ({"term": {"cf_date_1": DEC_1}},)
        assert result.descriptions == ("Inspection Date is 2026-12-01",)

    def test_in_lists_midnight_utc_terms(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "in", ["2026-12-01", "2026-12-02"])
        assert result.must == ({"terms": {"cf_date_1": [DEC_1, DEC_1 + DAY]}},)

    def test_not_equals_goes_to_must_not(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "not_equals", "2026-12-01")
        assert result.must_not == ({"term": {"cf_date_1": DEC_1}},)

    def test_gte_starts_at_the_beginning_of_the_day(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "gte", "2026-12-01")
        assert result.must == ({"range": {"cf_date_1": {"gte": DEC_1}}},)
        assert result.descriptions == ("Inspection Date >= 2026-12-01",)

    def test_gt_starts_after_the_end_of_the_day(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "gt", "2026-12-01")
        assert result.must == ({"range": {"cf_date_1": {"gt": DEC_1 + DAY - 1}}},)

    def test_lt_stops_before_the_day_and_skips_unset_dates(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "lt", "2026-12-01")
        assert result.must == ({"range": {"cf_date_1": {"lt": DEC_1, "gt": 0}}},)

    def test_lte_stops_at_the_end_of_the_day_and_skips_unset_dates(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "lte", "2026-12-01")
        assert result.must == ({"range": {"cf_date_1": {"lte": DEC_1 + DAY - 1, "gt": 0}}},)

    def test_a_datetime_is_an_exact_moment_in_the_account_time_zone(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "gte", "2026-12-01T10:00:00")
        assert result.must == ({"range": {"cf_date_1": {"gte": DEC_1 + 15 * 3600}}},)  # 10:00 in New York is 15:00 UTC.

    def test_a_datetime_with_an_offset_keeps_it(self, schema: AccountSchema) -> None:
        result = compile_one(schema, "Inspection Date", "gte", "2026-12-01T10:00:00+02:00")
        assert result.must == ({"range": {"cf_date_1": {"gte": DEC_1 + 8 * 3600}}},)

    def test_is_set_and_is_not_set_use_the_zero_ranges(self, schema: AccountSchema) -> None:
        above, below = {"range": {"cf_date_1": {"gt": 0}}}, {"range": {"cf_date_1": {"lt": 0}}}
        assert compile_one(schema, "Inspection Date", "is_set").must == ({"bool": {"should": [above, below]}},)
        assert compile_one(schema, "Inspection Date", "is_not_set").must_not == (above, below)

    @pytest.mark.parametrize("value", ["next week", "2026-13-45", "", 20261201, True])
    def test_a_value_that_is_not_a_date_is_an_error(self, schema: AccountSchema, value: Any) -> None:
        with pytest.raises(InputError, match="The filter on 'Inspection Date'"):
            compile_one(schema, "Inspection Date", "equals", value)

    def test_contains_does_not_fit_a_date(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match=r"doesn't work on 'Inspection Date' \(date field\)"):
            compile_one(schema, "Inspection Date", "contains", "2026")


class TestBooleanFields:
    @pytest.mark.parametrize(
        ("value", "sent", "shown"),
        [(True, True, "yes"), (False, False, "no"), ("true", True, "yes"), ("Yes", True, "yes"), ("NO", False, "no")],
    )
    def test_equals_is_a_term(self, schema: AccountSchema, value: Any, sent: bool, shown: str) -> None:
        result = compile_one(schema, "Warranty Active", "equals", value)
        assert result.must == ({"term": {"cf_boolean_1": sent}},)
        assert result.descriptions == (f"Warranty Active is {shown}",)

    @pytest.mark.parametrize("value", ["maybe", 1, ""])
    def test_a_value_that_is_not_true_or_false_is_an_error(self, schema: AccountSchema, value: Any) -> None:
        with pytest.raises(InputError, match="true or false"):
            compile_one(schema, "Warranty Active", "equals", value)

    @pytest.mark.parametrize("op", ["not_equals", "in", "contains", "is_set", "is_not_set", "gt"])
    def test_only_equals_is_allowed_and_the_error_says_how_to_ask(self, schema: AccountSchema, op: str) -> None:
        with pytest.raises(InputError, match=r"accepts: equals\. Use `equals` with true or false\."):
            compile_one(schema, "Warranty Active", op, True)


class TestValueShape:
    def test_a_missing_value_is_an_error(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="The filter on 'Permit Number' needs a `value` for operator 'equals'"):
            compile_one(schema, "Permit Number", "equals")

    @pytest.mark.parametrize("value", [[], "P-1", 5])
    def test_in_needs_a_non_empty_list(self, schema: AccountSchema, value: Any) -> None:
        with pytest.raises(InputError, match="Operator 'in' on 'Permit Number' needs"):
            compile_one(schema, "Permit Number", "in", value)

    def test_in_without_a_value_is_a_missing_value(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="needs a `value` for operator 'in'"):
            compile_one(schema, "Permit Number", "in")

    @pytest.mark.parametrize("op", ["equals", "not_equals", "contains", "starts_with"])
    def test_a_list_needs_the_in_operator(self, schema: AccountSchema, op: str) -> None:
        with pytest.raises(InputError, match=r"takes a single `value`\. Use operator 'in' for a list"):
            compile_one(schema, "Permit Number", op, ["a", "b"])

    def test_an_unknown_operator_lists_the_valid_ones(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match=r"Unknown filter operator 'like'\. Use one of: equals, not_equals, in,"):
            compile_one(schema, "Permit Number", "like", "x")


class TestFieldLookup:
    def test_the_field_may_be_a_title_in_any_case_or_a_system_key(self, schema: AccountSchema) -> None:
        by_key = compile_one(schema, "cf_string_2", "equals", "x")
        assert by_key == compile_one(schema, "permit number", "equals", "x")
        assert by_key == compile_one(schema, "  PERMIT   Number ", "equals", "x")

    def test_an_unknown_field_suggests_close_names(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match=r"There is no job custom field 'Roof Typ'\. Did you mean: 'Roof Type'\?"):
            compile_one(schema, "Roof Typ", "equals", "Tile")

    def test_an_unrelated_name_lists_every_job_field(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match=r"Job custom fields: .*'Contract Value'.*'Warranty Active'"):
            compile_one(schema, "Zebra", "equals", "x")

    def test_contact_fields_belong_to_contacts(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="no job custom field 'Preferred Contact'"):
            compile_one(schema, "Preferred Contact", "equals", "Email")
        result = compile_custom_filters(
            [CustomFilter(field="preferred contact", op="equals", value="email")], schema, NY, object_type="contact"
        )
        assert result.must == ({"term": {"cf_string_10": "Email"}},)


class TestSeveralFilters:
    def test_no_filters_compile_to_nothing(self, schema: AccountSchema) -> None:
        assert compile_custom_filters([], schema, NY) == CompiledFilters()

    def test_clauses_and_descriptions_keep_the_order_given(self, schema: AccountSchema) -> None:
        result = compile_custom_filters(
            [
                CustomFilter(field="Roof Type", op="equals", value="Tile"),
                CustomFilter(field="Square Feet", op="gte", value=2000),
                CustomFilter(field="Permit Number", op="is_not_set"),
                CustomFilter(field="Warranty Active", op="equals", value=True),
            ],
            schema,
            NY,
        )
        assert result.must == (
            {"term": {"cf_string_1": "Tile"}},
            {"range": {"cf_long_1": {"gte": 2000}}},
            {"term": {"cf_boolean_1": True}},
        )
        assert result.must_not == ({"wildcard": {"cf_string_2": "?*"}},)
        assert result.descriptions == (
            "Roof Type is Tile",
            "Square Feet >= 2000",
            "Permit Number is not set",
            "Warranty Active is yes",
        )

    def test_the_first_bad_filter_stops_the_compile(self, schema: AccountSchema) -> None:
        with pytest.raises(InputError, match="no job custom field 'Zebra'"):
            compile_custom_filters(
                [
                    CustomFilter(field="Roof Type", op="equals", value="Tile"),
                    CustomFilter(field="Zebra", op="equals", value="x"),
                ],
                schema,
                NY,
            )
