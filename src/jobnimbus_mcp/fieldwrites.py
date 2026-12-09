"""Checking, comparing, and confirming custom field writes.

A caller names custom fields and gives values; JobNimbus stores each one by the field's type. This module has no
network code. It turns a caller's value into the value JobNimbus stores (or says why it can't), reduces a stored
value to something comparable, decides what differs, and checks afterwards that JobNimbus kept what was sent.

Only custom fields are ever planned here. A name that isn't a custom field of the record's type is refused, so a
standard field (status, owners, archive flags, the name) can never ride along in one of these writes.

JobNimbus quirks the comparison absorbs: an unset string is stored as "" or left out, an unset number is 0, an
unset boolean is false, and a date-only field is a calendar day however its time of day was stored.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from .errors import InputError
from .records import STANDARD_KEYS, ValueKind, convert_value, raw_custom_value, value_kind
from .schema import AccountSchema, CustomField, normalize_name, options_text
from .timeutil import parse_date_only, parse_when, to_epoch

FieldValue = str | int | float | bool | None
"""A value as a tool caller sends it. None (or empty text) means "clear the field"."""

Comparable = str | int | float | bool | date | None
"""A stored value reduced for comparison: text, a number, a yes/no, a calendar day, or None for an unset date."""

Payload = str | int | float | bool
"""What goes into the PUT body for one field."""

MAX_FIELDS_PER_CALL = 20
TEXT_MAX_CHARS = 4_000
DATE_WRITE_TIME = time(12, 0)
"""JobNimbus's own app stores a date-only field at noon in the account's time zone, so writes do the same."""

_MAX_SAFE_INTEGER = 9_007_199_254_740_991
_NUMBER = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?")
_TRUE_WORDS = frozenset({"true", "yes"})
_FALSE_WORDS = frozenset({"false", "no"})
_SHOWN_TEXT_CHARS = 200


@dataclass(frozen=True, slots=True)
class PlannedField:
    """One field to write: its definition, the value the record should hold afterwards, and what to send."""

    custom: CustomField
    kind: ValueKind
    value: Comparable
    payload: Payload
    cleared: bool = False


@dataclass(frozen=True, slots=True)
class ExpectedField:
    """A value the caller saw earlier and expects the record to still hold."""

    custom: CustomField
    kind: ValueKind
    value: Comparable


@dataclass(frozen=True, slots=True)
class FieldChange:
    """One field JobNimbus was asked to change."""

    name: str
    """Display name, such as `Roof Type`."""
    key: str
    """System key, such as `cf_string_1`."""
    type: str | None
    """`string`, `long`, `double`, `boolean`, or `date`, as the account settings say."""
    before: Comparable
    after: Comparable
    """What JobNimbus holds now, read from its answer. The sent value when it sent no record back."""
    kept: bool
    """Whether `after` is the value that was sent."""
    cleared: bool = False
    """The caller asked to clear the field."""


# Names ---------------------------------------------------------------------------------------------------------


def resolve_field(schema: AccountSchema, name: str, object_type: str) -> CustomField:
    """The custom field of `object_type` that `name` (a display name or system key) means.

    Raises:
        InputError: No custom field matches, which includes every standard field. The message lists the valid
            custom fields.
    """
    try:
        return schema.custom_field(name, object_type)
    except InputError as exc:
        standard = normalize_name(name).replace(" ", "_") in STANDARD_KEYS
        what = (
            f"'{name}' is a standard JobNimbus field, and these tools change custom fields only."
            if standard
            else "These tools change custom fields only."
        )
        listing = f"{object_type.capitalize()} custom fields:"
        titles = options_text(cf.title for cf in schema.custom_fields_for(object_type))
        tail = "" if listing in exc.message else f" {listing} {titles}."
        raise InputError(f"{exc.message} {what}{tail}") from exc


def _resolve_all(
    schema: AccountSchema, values: Mapping[str, FieldValue], object_type: str, argument: str
) -> list[tuple[CustomField, FieldValue]]:
    if not values:
        raise InputError(f"`{argument}` is empty. Name at least one {object_type} custom field.")
    if len(values) > MAX_FIELDS_PER_CALL:
        raise InputError(
            f"`{argument}` names {len(values)} fields; the limit is {MAX_FIELDS_PER_CALL} per call. Split it up."
        )
    resolved: dict[str, tuple[CustomField, FieldValue]] = {}
    for name, raw in values.items():
        custom = resolve_field(schema, name, object_type)
        if custom.key in resolved:
            raise InputError(f"'{custom.title}' appears twice in `{argument}` (by name and by key). Name it once.")
        resolved[custom.key] = (custom, raw)
    return list(resolved.values())


# Converting a caller's value -----------------------------------------------------------------------------------


def _is_clear(raw: FieldValue) -> bool:
    return raw is None or (isinstance(raw, str) and not raw.strip())


def _is_whole_number(custom: CustomField) -> bool:
    declared = (custom.type or "").strip().lower()
    return declared == "long" or (not declared and (custom.field or "").startswith("cf_long"))


_CLEARED: dict[ValueKind, Payload] = {"text": "", "number": 0, "boolean": False}
"""What clearing a field of each kind sends, and what an unset one holds. A date has no such value."""


def _empty_value(kind: ValueKind) -> Comparable:
    """What an unset field of this kind holds."""
    return _CLEARED.get(kind)


def _clean_text(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


def _decimal(raw: object) -> Decimal | None:
    """A number given as an int, a float, or text such as `2400`, `1,200.50`. None for anything else."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        return Decimal(repr(raw)) if math.isfinite(raw) else None
    if isinstance(raw, str) and _NUMBER.fullmatch(raw.strip()):
        return Decimal(raw.strip().replace(",", ""))
    return None


def _number(custom: CustomField, raw: FieldValue) -> int | float:
    amount = _decimal(raw)
    if amount is None:
        raise InputError(f"'{custom.title}' is a number field. Pass a number such as 2400, not {raw!r}.")
    if _is_whole_number(custom):
        if amount != amount.to_integral_value():
            raise InputError(f"'{custom.title}' takes whole numbers only, and {raw!r} has a fraction.")
        if abs(amount) > _MAX_SAFE_INTEGER:
            raise InputError(f"'{custom.title}' can't hold a number as large as {raw!r}.")
        return int(amount)
    number = float(amount)
    if not math.isfinite(number):
        raise InputError(f"'{custom.title}' can't hold a number as large as {raw!r}.")
    return number


def _boolean(custom: CustomField, raw: FieldValue) -> bool:
    if isinstance(raw, bool):
        return raw
    word = raw.strip().lower() if isinstance(raw, str) else ""
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    raise InputError(f"'{custom.title}' is a yes/no field. Pass true or false, not {raw!r}.")


def _day(custom: CustomField, raw: FieldValue, tz: ZoneInfo) -> date:
    """The calendar day an ISO 8601 date or datetime means. A datetime with an offset is read in the account's zone."""
    if not isinstance(raw, str) or not raw.strip():
        raise InputError(f"'{custom.title}' is a date field. Pass an ISO 8601 date such as 2026-12-05.")
    text = raw.strip()
    day = parse_date_only(text)
    if day is not None:
        return day
    try:
        moment = parse_when(text, tz)
    except InputError as exc:
        raise InputError(f"'{custom.title}': {exc.message}") from exc
    has_time = any(sep in text for sep in ("T", "t", " ", ":"))
    return moment.astimezone(tz).date() if has_time else moment.date()


def date_epoch(day: date, tz: ZoneInfo) -> int:
    """Epoch seconds for noon on `day` in `tz`, the way the JobNimbus app stores a date-only field."""
    return to_epoch(datetime.combine(day, DATE_WRITE_TIME, tzinfo=tz))


def _plan_clear(custom: CustomField, kind: ValueKind) -> PlannedField:
    empty = _CLEARED.get(kind)
    if empty is None:
        raise InputError(f"Clearing the date '{custom.title}' isn't supported through the API. Clear it in JobNimbus.")
    if custom.is_required:
        raise InputError(f"'{custom.title}' is a required field, so it can't be cleared. Give it a new value.")
    return PlannedField(custom=custom, kind=kind, value=empty, payload=empty, cleared=True)


def _plan_one(custom: CustomField, raw: FieldValue, tz: ZoneInfo) -> PlannedField:
    kind = value_kind(custom.type, custom.field)
    if _is_clear(raw):
        return _plan_clear(custom, kind)
    if kind == "number":
        number = _number(custom, raw)
        return PlannedField(custom=custom, kind=kind, value=number, payload=number)
    if kind == "boolean":
        flag = _boolean(custom, raw)
        return PlannedField(custom=custom, kind=kind, value=flag, payload=flag)
    if kind == "date":
        day = _day(custom, raw, tz)
        return PlannedField(custom=custom, kind=kind, value=day, payload=date_epoch(day, tz))
    if not isinstance(raw, str):
        raise InputError(f"'{custom.title}' is a text field. Pass its value as text in quotes, not {raw!r}.")
    text = _clean_text(raw)
    if len(text) > TEXT_MAX_CHARS:
        raise InputError(
            f"The value for '{custom.title}' is {len(text):,} characters; the limit is {TEXT_MAX_CHARS:,}."
        )
    if custom.is_dropdown and custom.options:
        option = custom.match_option(text)
        if option is None:
            raise InputError(
                f"'{text}' isn't an option of the dropdown '{custom.title}'. Options: {options_text(custom.options)}."
            )
        text = option
    return PlannedField(custom=custom, kind=kind, value=text, payload=text)


def plan_values(
    schema: AccountSchema, values: Mapping[str, FieldValue], object_type: str, tz: ZoneInfo
) -> tuple[PlannedField, ...]:
    """Check every field and value and return what to write, in the order given.

    Raises:
        InputError: There are no fields or too many, a name isn't a custom field of `object_type`, a field is
            named twice, or a value doesn't fit its field's type (the message says how).
    """
    return tuple(_plan_one(custom, raw, tz) for custom, raw in _resolve_all(schema, values, object_type, "values"))


def _expected_one(custom: CustomField, raw: FieldValue, tz: ZoneInfo) -> ExpectedField:
    """A value the caller saw. It is read like a new value, but not held to the dropdown's options or `required`."""
    kind = value_kind(custom.type, custom.field)
    if _is_clear(raw):
        return ExpectedField(custom=custom, kind=kind, value=_empty_value(kind))
    value: Comparable
    if kind == "number":
        value = _number(custom, raw)
    elif kind == "boolean":
        value = _boolean(custom, raw)
    elif kind == "date":
        value = _day(custom, raw, tz)
    else:
        value = _clean_text(str(raw))
    return ExpectedField(custom=custom, kind=kind, value=value)


def plan_expected(
    schema: AccountSchema, expected: Mapping[str, FieldValue], object_type: str, tz: ZoneInfo
) -> tuple[ExpectedField, ...]:
    """Check the names and values of `expected`, which follow the same rules as `values`."""
    return tuple(
        _expected_one(custom, raw, tz) for custom, raw in _resolve_all(schema, expected, object_type, "expected")
    )


# Reading what the record holds --------------------------------------------------------------------------------


def stored_value(raw: Any, kind: ValueKind, tz: ZoneInfo) -> Comparable:
    """Reduce a raw JobNimbus value to something comparable. Null, absent, and blank all mean "unset"."""
    value = convert_value(raw, kind, tz)
    if kind == "date":
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        # Text no date can be read from stays text, so it never equals a date.
        return None if value is None else _clean_text(str(value))
    if value is None:
        return _empty_value(kind)
    if kind != "text" and isinstance(value, bool | int | float):
        return value
    return _clean_text(str(value))


def current_value(record: Mapping[str, Any], custom: CustomField, tz: ZoneInfo) -> Comparable:
    """What `record` holds in one custom field."""
    return stored_value(raw_custom_value(record, custom), value_kind(custom.type, custom.field), tz)


def same_value(left: Comparable, right: Comparable) -> bool:
    """Whether two stored values are the same. Numbers compare by value, so 2400 and 2400.0 match."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, int) and isinstance(right, int):
        return left == right
    if isinstance(left, int | float) and isinstance(right, int | float):
        return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-9)
    return left == right


def show_value(value: Comparable, *, kind: ValueKind | None = None) -> str:
    """A value as text for a message or a table cell. With a number `kind`, 0 is marked as JobNimbus's "empty"."""
    if value is None or value == "":
        return "(empty)"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        text = str(int(value)) if value.is_integer() else str(value)
    elif isinstance(value, int):
        text = str(value)
    else:
        flat = " ".join(value.split())
        return flat if len(flat) <= _SHOWN_TEXT_CHARS else flat[: _SHOWN_TEXT_CHARS - 1] + "…"
    return f"{text} (empty)" if kind == "number" and value == 0 else text


# Comparing with what the caller expected ----------------------------------------------------------------------


def _expected_matches(expected: ExpectedField, current: Comparable) -> bool:
    if isinstance(expected.value, str) and isinstance(current, str):
        return normalize_name(expected.value) == normalize_name(current)
    return same_value(expected.value, current)


def stale_fields(
    expected: Sequence[ExpectedField], record: Mapping[str, Any], tz: ZoneInfo
) -> list[tuple[ExpectedField, Comparable]]:
    """The expected fields whose value on `record` differs, each with the value the record holds now.

    Text is compared without regard to case or extra spaces, so a dropdown the user saw as `shingle` matches
    `Shingle`.
    """
    mismatches: list[tuple[ExpectedField, Comparable]] = []
    for item in expected:
        current = current_value(record, item.custom, tz)
        if not _expected_matches(item, current):
            mismatches.append((item, current))
    return mismatches


def stale_message(noun: str, mismatches: Sequence[tuple[ExpectedField, Comparable]], reader: str) -> str:
    """The refusal for a record that changed since the caller read it. Names each field and both values."""
    lines = "; ".join(
        f"'{item.custom.title}': you expected {show_value(item.value, kind=item.kind)}, "
        f"JobNimbus has {show_value(current, kind=item.kind)}"
        for item, current in mismatches
    )
    return (
        f"Nothing was written: the {noun} has changed since you read it. {lines}. Read it again ({reader}), show "
        "the user the current values, and confirm what to change before trying again."
    )


# Confirming a write ------------------------------------------------------------------------------------------


def confirm_writes(
    changes: Sequence[tuple[PlannedField, Comparable]], answer: Any, tz: ZoneInfo
) -> tuple[tuple[FieldChange, ...], tuple[str, ...]]:
    """Pair each written field with the value JobNimbus now holds, and warn about any it didn't keep.

    `changes` holds each planned field with its value before the write. `answer` is JobNimbus's response to the
    PUT, the full record. Each field is read from it by the same rules as before: null, absent, and blank are the
    same unset string, and an unset number is 0.
    """
    if not isinstance(answer, Mapping) or not answer:
        unverified = tuple(
            FieldChange(
                name=p.custom.title,
                key=p.custom.key,
                type=p.custom.type,
                before=before,
                after=p.value,
                kept=True,
                cleared=p.cleared,
            )
            for p, before in changes
        )
        warning = "JobNimbus didn't send the updated record back, so the new values weren't checked. Read it again."
        return unverified, (warning,)

    confirmed: list[FieldChange] = []
    warnings: list[str] = []
    for planned, before in changes:
        actual = current_value(answer, planned.custom, tz)
        kept = same_value(actual, planned.value)
        if not kept:
            warnings.append(
                f"JobNimbus didn't keep the new value for '{planned.custom.title}': it holds "
                f"{show_value(actual, kind=planned.kind)}, not {show_value(planned.value, kind=planned.kind)}."
            )
        confirmed.append(
            FieldChange(
                name=planned.custom.title,
                key=planned.custom.key,
                type=planned.custom.type,
                before=before,
                after=actual,
                kept=kept,
                cleared=planned.cleared,
            )
        )
    return tuple(confirmed), tuple(warnings)


@dataclass(frozen=True, slots=True)
class FieldUpdate:
    """The outcome of a custom field write on one job or contact."""

    object_type: str
    """`job` or `contact`."""
    record_id: str
    record_name: str
    record_number: str | None
    changes: tuple[FieldChange, ...]
    """The fields that were written."""
    unchanged: tuple[str, ...]
    """Display names of fields that already held the new value, so they weren't written."""
    written: bool
    warnings: tuple[str, ...]
    notes: tuple[str, ...] = ()
