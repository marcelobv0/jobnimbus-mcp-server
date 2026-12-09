from __future__ import annotations

import sys
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from jobnimbus_mcp import filters, timeutil
from jobnimbus_mcp.errors import InputError

from . import payloads

NY = ZoneInfo("America/New_York")


class TestFilters:
    def test_term(self) -> None:
        assert filters.term("status_name", "Lead") == {"term": {"status_name": "Lead"}}

    def test_term_keeps_falsy_values(self) -> None:
        assert filters.term("is_completed", False) == {"term": {"is_completed": False}}
        assert filters.term("number", 0) == {"term": {"number": 0}}

    def test_terms_copies_values_into_a_list(self) -> None:
        assert filters.terms("status_name", ("A", "B")) == {"terms": {"status_name": ["A", "B"]}}

    def test_terms_without_values_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="at least one value"):
            filters.terms("status_name", [])

    def test_range_includes_only_the_given_bounds(self) -> None:
        assert filters.range_("date_updated", gte=1, lt=9) == {"range": {"date_updated": {"gte": 1, "lt": 9}}}

    def test_range_keeps_a_zero_bound(self) -> None:
        assert filters.range_("date_updated", gte=0) == {"range": {"date_updated": {"gte": 0}}}

    def test_range_without_bounds_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="at least one bound"):
            filters.range_("date_updated")

    def test_optional_range_is_none_without_bounds(self) -> None:
        assert filters.optional_range("date_created", gte=None, lte=None) is None

    @pytest.mark.parametrize(
        ("gte", "lte", "bounds"),
        [(5, None, {"gte": 5}), (None, 9, {"lte": 9}), (5, 9, {"gte": 5, "lte": 9}), (0, None, {"gte": 0})],
    )
    def test_optional_range_with_bounds(self, gte: int | None, lte: int | None, bounds: dict[str, int]) -> None:
        assert filters.optional_range("date_created", gte=gte, lte=lte) == {"range": {"date_created": bounds}}

    def test_must_skips_none_and_keeps_order(self) -> None:
        first, second = filters.term("a", 1), filters.term("b", 2)
        assert filters.must([first, None, second]) == {"must": [first, second]}

    @pytest.mark.parametrize("clauses", [[], [None], [None, None]])
    def test_must_returns_none_when_nothing_is_left(self, clauses: list[None]) -> None:
        assert filters.must(clauses) is None

    def test_must_accepts_any_iterable(self) -> None:
        assert filters.must(c for c in [filters.term("a", 1)]) == {"must": [{"term": {"a": 1}}]}


class TestParseWhen:
    def test_bare_date_is_start_of_day_in_the_zone(self) -> None:
        moment = timeutil.parse_when("2026-12-05", NY)
        assert moment == datetime(2026, 12, 5, 0, 0, tzinfo=NY)
        assert moment.utcoffset() == timedelta(hours=-5)

    def test_bare_date_end_of_day(self) -> None:
        assert timeutil.parse_when("2026-12-05", NY, end_of_day=True) == datetime(2026, 12, 5, 23, 59, 59, tzinfo=NY)

    def test_default_time_applies_to_a_bare_date(self) -> None:
        assert timeutil.parse_when("2026-12-05", NY, default_time=time(9, 0)) == datetime(2026, 12, 5, 9, 0, tzinfo=NY)

    def test_default_time_overrides_end_of_day(self) -> None:
        moment = timeutil.parse_when("2026-12-05", NY, end_of_day=True, default_time=time(9, 0))
        assert (moment.hour, moment.minute, moment.second) == (9, 0, 0)

    def test_default_time_is_ignored_when_a_time_is_given(self) -> None:
        moment = timeutil.parse_when("2026-12-05T14:30", NY, default_time=time(9, 0))
        assert (moment.hour, moment.minute) == (14, 30)

    @pytest.mark.parametrize("text", ["2026-12-05T14:30", "2026-12-05 14:30:00", "2026-12-05T14:30:00"])
    def test_naive_datetime_gets_the_zone(self, text: str) -> None:
        moment = timeutil.parse_when(text, NY)
        assert moment.tzinfo is NY
        assert (moment.hour, moment.minute) == (14, 30)

    def test_naive_datetime_ignores_end_of_day(self) -> None:
        assert timeutil.parse_when("2026-12-05T14:30", NY, end_of_day=True).hour == 14

    def test_explicit_offset_is_preserved(self) -> None:
        moment = timeutil.parse_when("2026-12-05T14:30:00+02:00", NY)
        assert moment.utcoffset() == timedelta(hours=2)
        assert moment.astimezone(UTC).hour == 12

    def test_z_suffix_means_utc(self) -> None:
        moment = timeutil.parse_when("2026-12-05T14:30:00Z", NY)
        assert moment.utcoffset() == timedelta(0)
        assert moment.hour == 14

    def test_surrounding_whitespace_is_ignored(self) -> None:
        assert timeutil.parse_when("  2026-12-05  ", NY) == datetime(2026, 12, 5, tzinfo=NY)

    def test_dst_offset_follows_the_date(self) -> None:
        assert timeutil.parse_when("2026-07-01", NY).utcoffset() == timedelta(hours=-4)

    @pytest.mark.parametrize("text", ["20261205", " 20261205 "])
    def test_compact_date_is_a_bare_date(self, text: str) -> None:
        assert timeutil.parse_when(text, NY) == datetime(2026, 12, 5, tzinfo=NY)

    def test_compact_date_honors_end_of_day_and_default_time(self) -> None:
        assert timeutil.parse_when("20261205", NY, end_of_day=True) == datetime(2026, 12, 5, 23, 59, 59, tzinfo=NY)
        assert timeutil.parse_when("20261205", NY, default_time=time(9, 0)) == datetime(2026, 12, 5, 9, 0, tzinfo=NY)

    @pytest.mark.parametrize("text", ["2026-12-05Z", "2026-12-05z", "20261205Z"])
    def test_bare_date_with_z_is_that_date_in_utc(self, text: str) -> None:
        moment = timeutil.parse_when(text, NY)
        assert moment == datetime(2026, 12, 5, tzinfo=UTC)
        assert moment.utcoffset() == timedelta(0)

    def test_bare_date_with_z_honors_end_of_day_and_default_time_in_utc(self) -> None:
        end = timeutil.parse_when("2026-12-05Z", NY, end_of_day=True)
        assert end == datetime(2026, 12, 5, 23, 59, 59, tzinfo=UTC)
        nine = timeutil.parse_when("2026-12-05Z", NY, default_time=time(9, 0))
        assert nine == datetime(2026, 12, 5, 9, 0, tzinfo=UTC)

    @pytest.mark.parametrize("text", ["", "   "])
    def test_empty_input_is_an_input_error(self, text: str) -> None:
        with pytest.raises(InputError, match="empty"):
            timeutil.parse_when(text, NY)

    @pytest.mark.parametrize("text", ["tomorrow", "2026-13-45", "12/05/2026", "2026-12-05T25:00", "next friday"])
    def test_bad_input_is_an_input_error_that_shows_the_value_and_an_example(self, text: str) -> None:
        with pytest.raises(InputError) as caught:
            timeutil.parse_when(text, NY)
        assert repr(text) in caught.value.message
        assert "2026-12-05" in caught.value.message


class TestEpochConversion:
    def test_to_epoch_of_an_aware_datetime(self) -> None:
        assert timeutil.to_epoch(datetime(2026, 12, 1, 15, 0, tzinfo=UTC)) == payloads.TS_DEC_01

    def test_to_epoch_is_zone_independent(self) -> None:
        assert timeutil.to_epoch(datetime(2026, 12, 1, 10, 0, tzinfo=NY)) == payloads.TS_DEC_01

    def test_to_epoch_rejects_naive_datetimes(self) -> None:
        with pytest.raises(ValueError, match="aware"):
            timeutil.to_epoch(datetime(2026, 12, 1, 10, 0))

    def test_from_epoch_seconds(self) -> None:
        moment = timeutil.from_epoch(payloads.TS_DEC_01, NY)
        assert moment == datetime(2026, 12, 1, 10, 0, tzinfo=NY)
        assert moment is not None
        assert moment.tzinfo is NY

    def test_from_epoch_milliseconds_heuristic(self) -> None:
        assert timeutil.from_epoch(payloads.TS_DEC_01 * 1000, NY) == timeutil.from_epoch(payloads.TS_DEC_01, NY)

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows can't convert a date past the year 3000")
    def test_from_epoch_threshold_value_is_seconds(self) -> None:
        # 100_000_000_000 seconds is year 5138, the documented boundary; it is not divided.
        moment = timeutil.from_epoch(100_000_000_000, UTC)
        assert moment is not None
        assert moment.year == 5138

    def test_from_epoch_accepts_floats(self) -> None:
        assert timeutil.from_epoch(float(payloads.TS_DEC_01), NY) == datetime(2026, 12, 1, 10, 0, tzinfo=NY)

    @pytest.mark.parametrize("value", [0, 0.0, -1, None, True, False, "1796137200", [], {}, float("nan")])
    def test_from_epoch_returns_none_for_unusable_values(self, value: object) -> None:
        assert timeutil.from_epoch(value, NY) is None

    def test_from_epoch_returns_none_on_overflow(self) -> None:
        assert timeutil.from_epoch(10**30, NY) is None


class TestFromEpochDateField:
    def test_midnight_utc_is_a_calendar_date(self) -> None:
        result = timeutil.from_epoch_date_field(1_796_083_200, NY)  # 2026-12-01 00:00 UTC
        assert result == date(2026, 12, 1)
        assert not isinstance(result, datetime)

    def test_milliseconds_at_midnight_utc_are_also_a_date(self) -> None:
        assert timeutil.from_epoch_date_field(1_796_083_200_000, NY) == date(2026, 12, 1)

    def test_any_other_moment_stays_a_local_datetime(self) -> None:
        result = timeutil.from_epoch_date_field(payloads.TS_DEC_01, NY)
        assert result == datetime(2026, 12, 1, 10, 0, tzinfo=NY)
        assert isinstance(result, datetime)

    def test_one_second_after_midnight_utc_is_not_a_date(self) -> None:
        assert isinstance(timeutil.from_epoch_date_field(1_796_083_201, NY), datetime)

    @pytest.mark.parametrize("value", [0, None, True, "1796083200", -5])
    def test_unusable_values_give_none(self, value: object) -> None:
        assert timeutil.from_epoch_date_field(value, NY) is None


class TestFormatting:
    def test_format_local_with_time(self) -> None:
        assert timeutil.format_local(datetime(2026, 12, 5, 14, 30, tzinfo=NY)) == "2026-12-05 14:30"

    def test_format_local_date_only(self) -> None:
        assert timeutil.format_local(datetime(2026, 12, 5, 14, 30, tzinfo=NY), with_time=False) == "2026-12-05"

    def test_format_local_none(self) -> None:
        assert timeutil.format_local(None) == "not set"

    def test_utc_now_is_aware_utc(self) -> None:
        assert timeutil.utc_now().utcoffset() == timedelta(0)


class TestDayMath:
    def test_whole_days_between_rounds_down(self) -> None:
        start = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
        assert timeutil.whole_days_between(start, start + timedelta(days=3, hours=23)) == 3

    def test_exact_days(self) -> None:
        start = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
        assert timeutil.whole_days_between(start, start + timedelta(days=7)) == 7

    def test_same_moment_is_zero(self) -> None:
        moment = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
        assert timeutil.whole_days_between(moment, moment) == 0

    def test_never_negative(self) -> None:
        moment = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
        assert timeutil.whole_days_between(moment + timedelta(days=2), moment) == 0

    def test_mixed_zones_compare_as_instants(self) -> None:
        earlier = datetime(2026, 12, 1, 10, 0, tzinfo=NY)  # 15:00 UTC
        later = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
        assert timeutil.whole_days_between(earlier, later) == 2


class TestEnsureOrder:
    def test_ordered_range_passes(self) -> None:
        timeutil.ensure_order(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC), label="created")

    def test_equal_bounds_pass(self) -> None:
        moment = datetime(2026, 1, 1, tzinfo=UTC)
        timeutil.ensure_order(moment, moment, label="created")

    @pytest.mark.parametrize("start_missing", [True, False])
    def test_an_open_ended_range_passes(self, start_missing: bool) -> None:
        moment = datetime(2026, 1, 1, tzinfo=UTC)
        timeutil.ensure_order(None if start_missing else moment, moment if start_missing else None, label="created")

    def test_backwards_range_names_the_label(self) -> None:
        with pytest.raises(InputError, match="The updated range starts after it ends"):
            timeutil.ensure_order(datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC), label="updated")
