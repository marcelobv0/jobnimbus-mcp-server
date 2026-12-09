"""Builders for the JobNimbus `filter` parameter.

JobNimbus takes an Elasticsearch-style object with `must`, `must_not`, and `should` arrays. Every `must` clause
has to match, and no `must_not` clause may match. A bare top-level `term` or `bool` is an HTTP 500, so clauses
always sit inside one of those arrays. These helpers keep the JSON shape in one place, so tools only say what
they want.

Custom field filters (`CustomFilter`) are checked against the account schema and translated here too, as pure
functions: the field type decides which operators make sense, and a dropdown only accepts its own options.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .errors import InputError
from .records import ValueKind, value_kind
from .schema import AccountSchema, CustomField, options_text
from .timeutil import parse_date_only, parse_when, to_epoch

Clause = dict[str, Any]
FilterObject = dict[str, list[Clause]]

FilterOp = Literal[
    "equals", "not_equals", "in", "contains", "starts_with", "is_set", "is_not_set", "gt", "gte", "lt", "lte"
]
FilterValue = str | int | float | bool | list[str | int | float | bool] | None
FILTER_OPS: tuple[str, ...] = (
    "equals",
    "not_equals",
    "in",
    "contains",
    "starts_with",
    "is_set",
    "is_not_set",
    "gt",
    "gte",
    "lt",
    "lte",
)


def term(field: str, value: str | int | float | bool) -> Clause:
    """Match records whose `field` equals `value`."""
    return {"term": {field: value}}


def terms(field: str, values: Sequence[str | int | float]) -> Clause:
    """Match records whose `field` equals any of `values`."""
    if not values:
        raise ValueError("terms() needs at least one value")
    return {"terms": {field: list(values)}}


def range_(
    field: str,
    *,
    gte: int | float | str | None = None,
    lte: int | float | str | None = None,
    gt: int | float | str | None = None,
    lt: int | float | str | None = None,
) -> Clause:
    """Match records whose `field` falls inside the bounds. Pass at least one bound."""
    bounds = {name: value for name, value in (("gte", gte), ("lte", lte), ("gt", gt), ("lt", lt)) if value is not None}
    if not bounds:
        raise ValueError("range_() needs at least one bound")
    return {"range": {field: bounds}}


def optional_range(field: str, *, gte: int | None, lte: int | None) -> Clause | None:
    """Return a range clause, or None when both bounds are missing."""
    if gte is None and lte is None:
        return None
    return range_(field, gte=gte, lte=lte)


def escape_wildcard(text: str) -> str:
    """Escape the characters a wildcard pattern treats as special, so user text matches literally."""
    return text.replace("\\", "\\\\").replace("*", "\\*").replace("?", "\\?")


def wildcard(field: str, pattern: str) -> Clause:
    """Match records whose `field` fits `pattern` (`*` is any text, `?` any one character). Case-insensitive."""
    return {"wildcard": {field: pattern}}


def prefix(field: str, value: str) -> Clause:
    """Match records whose `field` starts with `value`. Case-insensitive."""
    return {"prefix": {field: value}}


def any_of(clauses: Sequence[Clause]) -> Clause:
    """Match records that satisfy at least one clause. Put it inside `must`: a top-level `should` is optional."""
    if not clauses:
        raise ValueError("any_of() needs at least one clause")
    return {"bool": {"should": list(clauses)}}


def must(clauses: Iterable[Clause | None]) -> FilterObject | None:
    """Combine clauses into a filter object. Skips None. Returns None when nothing is left."""
    kept = [clause for clause in clauses if clause is not None]
    return {"must": kept} if kept else None


def build_filter(
    must_clauses: Iterable[Clause | None] = (), must_not_clauses: Iterable[Clause | None] = ()
) -> FilterObject | None:
    """Combine `must` and `must_not` clauses. Skips None. Returns None when nothing is left."""
    result: FilterObject = {}
    kept = [clause for clause in must_clauses if clause is not None]
    if kept:
        result["must"] = kept
    excluded = [clause for clause in must_not_clauses if clause is not None]
    if excluded:
        result["must_not"] = excluded
    return result or None


def contact_name_clauses(text: str) -> list[Clause]:
    """One `must` clause per word: the word starts a first or last name, or sits in the display name or company.

    Matching happens in JobNimbus, so it covers every contact. Words are lowercased (matching is
    case-insensitive) and `*` and `?` in them are escaped.
    """
    clauses: list[Clause] = []
    for word in text.lower().split():
        safe = escape_wildcard(word)
        clauses.append(
            any_of(
                [
                    wildcard("display_name", f"*{safe}*"),
                    wildcard("first_name", f"{safe}*"),
                    wildcard("last_name", f"{safe}*"),
                    wildcard("company", f"*{safe}*"),
                ]
            )
        )
    return clauses


# Custom field filters ---------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CustomFilter:
    """One condition on a custom field, as a tool caller states it."""

    field: str
    """Display name (`Roof Type`) or system key (`cf_string_15`)."""
    op: FilterOp
    value: FilterValue = None
    """The value to compare with. A list for `in`; ignored by `is_set` and `is_not_set`."""


@dataclass(frozen=True, slots=True)
class CompiledFilters:
    """Clauses ready for `build_filter`, plus a short description of each condition for the output."""

    must: tuple[Clause, ...] = ()
    must_not: tuple[Clause, ...] = ()
    descriptions: tuple[str, ...] = ()


_TEXT_OPS = ("equals", "not_equals", "in", "contains", "starts_with", "is_set", "is_not_set")
_RANGE_OPS = ("equals", "not_equals", "in", "is_set", "is_not_set", "gt", "gte", "lt", "lte")
_ALLOWED_OPS: dict[ValueKind, tuple[str, ...]] = {
    "text": _TEXT_OPS,
    "number": _RANGE_OPS,
    "date": _RANGE_OPS,
    "boolean": ("equals",),
}
_KIND_NAMES: dict[ValueKind, str] = {"text": "text", "number": "number", "date": "date", "boolean": "yes/no"}
_OP_SYMBOLS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_TRUE_WORDS = frozenset({"true", "yes"})
_FALSE_WORDS = frozenset({"false", "no"})
_END_OF_DAY = time(23, 59, 59)


def _label(custom: CustomField, kind: ValueKind) -> str:
    what = "dropdown" if custom.is_dropdown else _KIND_NAMES[kind]
    return f"'{custom.title}' ({what} field)"


def _text_value(custom: CustomField, raw: Any) -> str:
    if raw is None or isinstance(raw, bool | list | dict) or not str(raw).strip():
        raise InputError(f"The filter on '{custom.title}' needs a text `value`.")
    return str(raw).strip()


def _option_value(custom: CustomField, raw: Any) -> str:
    """Text for a text or dropdown field. A dropdown value must be one of its options, case-insensitively."""
    text = _text_value(custom, raw)
    if not custom.is_dropdown or not custom.options:
        return text
    option = custom.match_option(text)
    if option is not None:
        return option
    raise InputError(
        f"'{text}' isn't an option of the dropdown '{custom.title}'. Options: {options_text(custom.options)}."
    )


def _number_value(custom: CustomField, raw: Any) -> int | float:
    if isinstance(raw, bool) or raw is None or isinstance(raw, list | dict):
        raise InputError(f"The filter on '{custom.title}' needs a number as its `value`.")
    if isinstance(raw, int | float):
        return raw
    try:
        number = float(str(raw).replace(",", "").strip())
    except ValueError as exc:
        raise InputError(f"The filter on '{custom.title}' needs a number as its `value`, not {raw!r}.") from exc
    if not math.isfinite(number):
        raise InputError(f"The filter on '{custom.title}' needs a finite number as its `value`, not {raw!r}.")
    return int(number) if number.is_integer() else number


def _boolean_value(custom: CustomField, raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    word = str(raw).strip().lower() if isinstance(raw, str) else ""
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    raise InputError(f"The filter on '{custom.title}' needs true or false as its `value`.")


def _date_epoch(custom: CustomField, raw: Any, tz: ZoneInfo, *, end_of_day: bool) -> int:
    """Epoch seconds for an ISO 8601 date or datetime.

    JobNimbus stores a date-only custom field as midnight UTC, the same convention `from_epoch_date_field`
    reads. A bare date therefore means that calendar day in UTC: its start, or its last second when
    `end_of_day`. A datetime (with a time part) is an exact moment in the account time zone, or its own offset.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise InputError(f"The filter on '{custom.title}' needs an ISO 8601 date as its `value`, such as 2026-12-05.")
    day = parse_date_only(raw)
    if day is not None:
        return to_epoch(datetime.combine(day, _END_OF_DAY if end_of_day else time(0, 0), tzinfo=UTC))
    try:
        return to_epoch(parse_when(raw, tz))
    except InputError as exc:
        raise InputError(f"The filter on '{custom.title}': {exc.message}") from exc


def _scalar_clause(
    custom: CustomField, kind: ValueKind, raw: Any, tz: ZoneInfo
) -> tuple[str | int | float | bool, str]:
    """Validate one `equals` value for the field's kind. Returns the JobNimbus value and its display text."""
    if kind == "boolean":
        flag = _boolean_value(custom, raw)
        return flag, "yes" if flag else "no"
    if kind == "number":
        number = _number_value(custom, raw)
        return number, str(number)
    if kind == "date":
        return _date_epoch(custom, raw, tz, end_of_day=False), str(raw).strip()
    text = _option_value(custom, raw)
    return text, text


def _unset_number_clauses(key: str) -> list[Clause]:
    """Clauses that match a set number or date. JobNimbus stores unset ones as 0, so set means above or below 0."""
    return [range_(key, gt=0), range_(key, lt=0)]


def _compile_one(custom: CustomField, flt: CustomFilter, tz: ZoneInfo) -> CompiledFilters:
    kind = value_kind(custom.type, custom.field)
    op = flt.op
    if op not in FILTER_OPS:
        raise InputError(f"Unknown filter operator '{op}'. Use one of: {', '.join(FILTER_OPS)}.")
    allowed = _ALLOWED_OPS[kind]
    if op not in allowed:
        hint = " Use `equals` with true or false." if kind == "boolean" else ""
        raise InputError(
            f"Operator '{op}' doesn't work on {_label(custom, kind)}. It accepts: {', '.join(allowed)}.{hint}"
        )

    key, name = custom.key, custom.title
    if op in ("is_set", "is_not_set"):
        is_set = op == "is_set"
        if kind == "text":
            clause = wildcard(key, "?*")  # An unset text field is stored as "", so `exists` would be wrong.
            return CompiledFilters(
                must=(clause,) if is_set else (),
                must_not=() if is_set else (clause,),
                descriptions=(f"{name} is {'set' if is_set else 'not set'}",),
            )
        ranges = _unset_number_clauses(key)
        return CompiledFilters(
            must=(any_of(ranges),) if is_set else (),
            must_not=() if is_set else tuple(ranges),
            descriptions=(f"{name} is {'set' if is_set else 'not set'}",),
        )

    if flt.value is None:
        raise InputError(f"The filter on '{name}' needs a `value` for operator '{op}'.")

    if op == "in":
        raw_values = flt.value if isinstance(flt.value, list) else None
        if not raw_values:
            raise InputError(f"Operator 'in' on '{name}' needs a non-empty list as its `value`.")
        pairs = [_scalar_clause(custom, kind, raw, tz) for raw in raw_values]
        values = list(dict.fromkeys(value for value, _ in pairs))
        shown = ", ".join(dict.fromkeys(text for _, text in pairs))
        return CompiledFilters(must=(terms(key, values),), descriptions=(f"{name} is one of {shown}",))

    if isinstance(flt.value, list):
        raise InputError(f"Operator '{op}' on '{name}' takes a single `value`. Use operator 'in' for a list.")

    if op in ("equals", "not_equals"):
        value, shown = _scalar_clause(custom, kind, flt.value, tz)
        clause = term(key, value)
        if op == "equals":
            return CompiledFilters(must=(clause,), descriptions=(f"{name} is {shown}",))
        return CompiledFilters(must_not=(clause,), descriptions=(f"{name} is not {shown}",))

    if op in ("contains", "starts_with"):
        needle = _text_value(custom, flt.value).lower()
        if op == "contains":
            return CompiledFilters(
                must=(wildcard(key, f"*{escape_wildcard(needle)}*"),), descriptions=(f"{name} contains '{needle}'",)
            )
        return CompiledFilters(must=(prefix(key, needle),), descriptions=(f"{name} starts with '{needle}'",))

    # gt, gte, lt, lte on a number or a date.
    bound: int | float
    if kind == "date":
        bound = _date_epoch(custom, flt.value, tz, end_of_day=op in ("gt", "lte"))
        shown = str(flt.value).strip()
    else:
        bound = _number_value(custom, flt.value)
        shown = str(bound)
    bounds: dict[str, int | float] = {op: bound}
    if kind == "date" and op in ("lt", "lte"):
        bounds["gt"] = 0  # JobNimbus stores an empty date as 0, which an upper bound alone would match.
    return CompiledFilters(must=(range_(key, **bounds),), descriptions=(f"{name} {_OP_SYMBOLS[op]} {shown}",))


def compile_custom_filters(
    filters: Sequence[CustomFilter], schema: AccountSchema, tz: ZoneInfo, *, object_type: str = "job"
) -> CompiledFilters:
    """Check each filter against the account schema and translate it into JobNimbus clauses.

    Translation: equals is a `term`, not_equals a `must_not` term, in a `terms`, contains a `*v*` wildcard,
    starts_with a `prefix`. A text field is "set" when `?*` matches it; a number or date is "set" when it is
    above or below 0. Booleans take `equals` only. Range operators need a number or a date.

    Raises:
        InputError: A field doesn't exist, an operator doesn't fit the field's type, or a value is invalid.
            The message names the valid options.
    """
    must_clauses: list[Clause] = []
    must_not_clauses: list[Clause] = []
    descriptions: list[str] = []
    for flt in filters:
        custom = schema.custom_field(flt.field, object_type)
        compiled = _compile_one(custom, flt, tz)
        must_clauses.extend(compiled.must)
        must_not_clauses.extend(compiled.must_not)
        descriptions.extend(compiled.descriptions)
    return CompiledFilters(tuple(must_clauses), tuple(must_not_clauses), tuple(descriptions))
