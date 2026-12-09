"""Turn raw JobNimbus records into small, typed summaries.

All knowledge of JobNimbus field names for display lives here. Every normalizer tolerates missing keys,
because JobNimbus omits empty fields and accounts differ in what they fill in.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .schema import AccountSchema, CustomField
from .timeutil import from_epoch, from_epoch_date_field

TASK_DATE_FIELD = "date_start"
"""Task field for the due-window filter and the sort.

JobNimbus sets `date_start` on 99% of tasks but `date_end` on only 25% (0 or null on the rest), so a filter or
sort on `date_end` would skip most tasks.
"""

STATUS_CHANGE_FIELD = "date_status_change"
"""Job field that holds the time of the last status change."""

STANDARD_KEYS = frozenset(
    {
        "recid",
        "customer",
        "type",
        "created_by",
        "created_by_name",
        "date_created",
        "date_updated",
        "location",
        "owners",
        "is_active",
        "is_archived",
        "name",
        "number",
        "record_type",
        "record_type_name",
        "status",
        "status_name",
        "description",
        "sales_rep",
        "sales_rep_name",
        "address_line1",
        "address_line2",
        "city",
        "state_text",
        "country_name",
        "zip",
        "jnid",
        "geo",
        "primary",
        "related",
        "date_status_change",
        "source",
        "source_name",
        "tags",
        "external_id",
        "date_start",
        "date_end",
        "subcontractors",
        "rules",
        "attachment_count",
        "task_count",
        "last_estimate",
        "last_invoice",
        "last_budget_gross_margin",
        "last_budget_gross_profit",
        "last_budget_revenue",
        "approved_estimate_total",
        "approved_invoice_total",
        "approved_invoice_due",
        "parent_id",
        "display_name",
        "image_id",
        "estimated_time",
        "actual_time",
        "is_lead",
        "is_closed",
        "sales_rep_email",
        "created_by_email",
        "first_name",
        "last_name",
        "company",
        "email",
        "home_phone",
        "mobile_phone",
        "work_phone",
        "fax_number",
        "website",
        "class_id",
        "class_name",
        "is_sub_contractor",
        "is_user",
        "date_due",
    }
)
"""Fields JobNimbus defines for every account. Anything else on a job or contact is a custom field."""

ValueKind = Literal["text", "date", "number", "boolean"]
_VALUE_KINDS: dict[str, ValueKind] = {
    "string": "text",
    "long": "number",
    "double": "number",
    "boolean": "boolean",
    "date": "date",
}
"""How each custom field type from the account settings is read."""

_PHONE_FIELDS = (("mobile", "mobile_phone"), ("home", "home_phone"), ("work", "work_phone"))


@dataclass(frozen=True, slots=True)
class RecordContext:
    """What normalizers need besides the record itself."""

    tz: ZoneInfo
    schema: AccountSchema

    def user_names(self, owners: Any) -> tuple[str, ...]:
        names: list[str] = []
        for owner in owners if isinstance(owners, list) else []:
            owner_id = owner.get("id") if isinstance(owner, Mapping) else owner
            if owner_id:
                names.append(self.schema.user_name(str(owner_id)) or str(owner_id))
        return tuple(names)


@dataclass(frozen=True, slots=True)
class RecordRef:
    id: str
    name: str | None
    number: str | None
    type: str | None


@dataclass(frozen=True, slots=True)
class CustomFieldValue:
    """One custom field of a record, with its value read as the field's type."""

    name: str
    """Display name, such as `Roof Type`."""
    key: str | None
    """System key, such as `cf_string_15`."""
    type: str | None
    """`string`, `long`, `double`, `boolean`, or `date`, as the account settings say."""
    value: Any
    """str, int, float, bool, datetime, date, or None when the field isn't set."""
    is_currency: bool = False


@dataclass(frozen=True, slots=True)
class JobSummary:
    jnid: str
    number: str | None
    name: str
    workflow: str | None
    status: str | None
    status_changed_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None
    owners: tuple[str, ...]
    sales_rep: str | None
    address: str | None
    fields: tuple[CustomFieldValue, ...] = ()
    """Custom fields the caller asked to see next to the job (`fields` on search_jobs)."""


@dataclass(frozen=True, slots=True)
class JobDetail:
    summary: JobSummary
    description: str | None
    source: str | None
    created_by: str | None
    primary_contact: RecordRef | None
    fields: tuple[CustomFieldValue, ...]


@dataclass(frozen=True, slots=True)
class ContactSummary:
    jnid: str
    number: str | None
    name: str
    company: str | None
    email: str | None
    phones: tuple[tuple[str, str], ...]
    address: str | None
    workflow: str | None
    status: str | None
    sales_rep: str | None
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class ContactDetail:
    summary: ContactSummary
    description: str | None
    fields: tuple[CustomFieldValue, ...]


@dataclass(frozen=True, slots=True)
class TaskItem:
    jnid: str
    title: str
    type: str | None
    starts_at: datetime | None
    due_at: datetime | None
    completed: bool
    assignees: tuple[str, ...]
    related: tuple[RecordRef, ...]
    description: str | None


@dataclass(frozen=True, slots=True)
class NoteItem:
    jnid: str
    created_at: datetime | None
    author: str | None
    type: str | None
    text: str
    job: RecordRef | None
    is_status_change: bool


@dataclass(frozen=True, slots=True)
class FileItem:
    jnid: str
    filename: str
    content_type: str | None
    size_bytes: int | None
    type: str | None
    created_at: datetime | None
    created_by: str | None
    is_private: bool
    description: str | None = None
    size_is_approximate: bool = False
    """True for photos: JobNimbus reports a size that is wrong for them (the download can be larger)."""


@dataclass(frozen=True, slots=True)
class ChangeEntry:
    """One change from a job's history: a field edit, a status change, or a line that couldn't be parsed."""

    at: datetime | None
    author: str | None
    kind: Literal["field", "status", "text"]
    field: str | None
    """The field's display name; `Status` for a status change; None for a raw text entry."""
    old: str | None
    new: str | None
    text: str | None
    """The unparsed line, for `text` entries."""
    activity_id: str


def text_or_none(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def format_address(record: Mapping[str, Any]) -> str | None:
    street = ", ".join(
        p for p in (text_or_none(record.get("address_line1")), text_or_none(record.get("address_line2"))) if p
    )
    state_zip = " ".join(p for p in (text_or_none(record.get("state_text")), text_or_none(record.get("zip"))) if p)
    locality = ", ".join(p for p in (text_or_none(record.get("city")), state_zip) if p)
    full = ", ".join(p for p in (street, locality) if p)
    return full or None


def parse_ref(value: Any) -> RecordRef | None:
    if not isinstance(value, Mapping):
        return None
    ref_id = text_or_none(value.get("id"))
    if ref_id is None:
        return None
    return RecordRef(
        id=ref_id,
        name=text_or_none(value.get("name")),
        number=text_or_none(value.get("number")),
        type=(text_or_none(value.get("type")) or "").lower() or None,
    )


def related_refs(record: Mapping[str, Any]) -> tuple[RecordRef, ...]:
    refs: list[RecordRef] = []
    for item in record.get("related") or []:
        ref = parse_ref(item)
        if ref is not None and all(existing.id != ref.id for existing in refs):
            refs.append(ref)
    return tuple(refs)


def first_ref_of_type(record: Mapping[str, Any], wanted: str) -> RecordRef | None:
    primary = parse_ref(record.get("primary"))
    if primary is not None and primary.type == wanted:
        return primary
    return next((ref for ref in related_refs(record) if ref.type == wanted), None)


_TRUE_WORDS = frozenset({"true", "yes", "1", "on"})
_FALSE_WORDS = frozenset({"false", "no", "0", "off"})


def value_kind(field_type: str | None, key: str | None = None) -> ValueKind:
    """How to read a custom field: by its declared type, else by what its system key says (`cf_date_1`)."""
    declared = _VALUE_KINDS.get((field_type or "").strip().lower())
    if declared is not None:
        return declared
    lowered = (key or "").lower()
    if lowered.startswith(("cf_date", "date_")):
        return "date"
    if lowered.startswith(("cf_double", "cf_long", "cf_number", "cf_decimal")):
        return "number"
    if lowered.startswith(("cf_boolean", "cf_bool")):
        return "boolean"
    return "text"


def convert_value(value: Any, kind: ValueKind, tz: ZoneInfo) -> Any:
    """Convert a raw JobNimbus field value for display.

    Text that can't be read as the declared kind comes back unchanged, so a date typed as "12/01/2026" or a
    number typed with units still reaches the user instead of turning into "not set".
    """
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    if kind == "date":
        if isinstance(value, str):
            if not value.isdigit():
                return value
            value = int(value)
        return from_epoch_date_field(value, tz)
    if kind == "number" and isinstance(value, str):
        try:
            number = float(value.replace(",", ""))
        except ValueError:
            return value
        if not math.isfinite(number):
            return value  # "nan" and "inf" would serialize as invalid JSON.
        return int(number) if number.is_integer() else number
    if kind == "boolean" and not isinstance(value, bool):
        word = str(value).strip().lower()
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
        return value
    if isinstance(value, str | int | float | bool):
        return value
    return str(value)


def is_empty_value(value: Any) -> bool:
    """Whether a converted custom field value means "not set".

    JobNimbus stores an unset number as 0 and has no unset boolean, so 0 and false count as empty too.
    """
    if value is None or value is False:
        return True
    return isinstance(value, int | float) and not isinstance(value, bool) and value == 0


def raw_custom_value(record: Mapping[str, Any], custom: CustomField) -> Any:
    """One custom field's value as JobNimbus sent it, or None when the record has none.

    A record carries each custom field under both its system key and its display name, with the same value, so
    either one serves. The system key is tried first.
    """
    raw = record.get(custom.field) if custom.field else None
    return record.get(custom.title) if raw is None else raw


def custom_field_value(record: Mapping[str, Any], custom: CustomField, tz: ZoneInfo) -> CustomFieldValue:
    """Read one custom field from a raw record, converted to the field's type."""
    raw = raw_custom_value(record, custom)
    return CustomFieldValue(
        name=custom.title,
        key=custom.field,
        type=custom.type,
        value=convert_value(raw, value_kind(custom.type, custom.field), tz),
        is_currency=custom.is_currency,
    )


def custom_field_values(
    record: Mapping[str, Any],
    object_type: str,
    ctx: RecordContext,
    *,
    only: Sequence[CustomField] | None = None,
    include_empty: bool = False,
) -> tuple[CustomFieldValue, ...]:
    """The custom fields of a record, in account order.

    With `only`, those fields are returned even when empty: the caller named them, so a missing value is an
    answer ("not set"), not noise. Otherwise every field of `object_type` that has a value is returned, plus the
    empty ones when `include_empty` is true.
    """
    fields = tuple(only) if only else ctx.schema.custom_fields_for(object_type)
    values = (custom_field_value(record, custom, ctx.tz) for custom in fields)
    if only or include_empty:
        return tuple(values)
    return tuple(v for v in values if not is_empty_value(v.value))


def job_summary(
    record: Mapping[str, Any], ctx: RecordContext, *, fields: Sequence[CustomField] | None = None
) -> JobSummary:
    return JobSummary(
        jnid=str(record.get("jnid") or ""),
        number=text_or_none(record.get("number")),
        name=text_or_none(record.get("name")) or text_or_none(record.get("display_name")) or "(unnamed job)",
        workflow=text_or_none(record.get("record_type_name")),
        status=text_or_none(record.get("status_name")),
        status_changed_at=from_epoch(record.get(STATUS_CHANGE_FIELD), ctx.tz),
        created_at=from_epoch(record.get("date_created"), ctx.tz),
        updated_at=from_epoch(record.get("date_updated"), ctx.tz),
        owners=ctx.user_names(record.get("owners")),
        sales_rep=text_or_none(record.get("sales_rep_name")),
        address=format_address(record),
        fields=custom_field_values(record, "job", ctx, only=fields) if fields else (),
    )


def job_detail(
    record: Mapping[str, Any],
    ctx: RecordContext,
    *,
    fields: Sequence[CustomField] | None = None,
    include_empty: bool = False,
) -> JobDetail:
    return JobDetail(
        summary=job_summary(record, ctx),
        description=text_or_none(record.get("description")),
        source=text_or_none(record.get("source_name")),
        created_by=text_or_none(record.get("created_by_name")),
        primary_contact=first_ref_of_type(record, "contact"),
        fields=custom_field_values(record, "job", ctx, only=fields, include_empty=include_empty),
    )


def contact_name(record: Mapping[str, Any]) -> str:
    full = " ".join(p for p in (text_or_none(record.get("first_name")), text_or_none(record.get("last_name"))) if p)
    return (
        text_or_none(record.get("display_name")) or full or text_or_none(record.get("company")) or "(unnamed contact)"
    )


def contact_summary(record: Mapping[str, Any], ctx: RecordContext) -> ContactSummary:
    phones = tuple(
        (label, phone) for label, key in _PHONE_FIELDS if (phone := text_or_none(record.get(key))) is not None
    )
    return ContactSummary(
        jnid=str(record.get("jnid") or ""),
        number=text_or_none(record.get("number")),
        name=contact_name(record),
        company=text_or_none(record.get("company")),
        email=text_or_none(record.get("email")),
        phones=phones,
        address=format_address(record),
        workflow=text_or_none(record.get("record_type_name")),
        status=text_or_none(record.get("status_name")),
        sales_rep=text_or_none(record.get("sales_rep_name")),
        updated_at=from_epoch(record.get("date_updated"), ctx.tz),
    )


def contact_detail(
    record: Mapping[str, Any],
    ctx: RecordContext,
    *,
    fields: Sequence[CustomField] | None = None,
    include_empty: bool = False,
) -> ContactDetail:
    return ContactDetail(
        summary=contact_summary(record, ctx),
        description=text_or_none(record.get("description")),
        fields=custom_field_values(record, "contact", ctx, only=fields, include_empty=include_empty),
    )


def task_item(record: Mapping[str, Any], ctx: RecordContext) -> TaskItem:
    starts_at = from_epoch(record.get(TASK_DATE_FIELD), ctx.tz)
    # `date_end` is set on only 25% of tasks and, when set, falls within about an hour of `date_start`. Show it
    # as the due time when it exists, and fall back to the start so the other tasks still have one.
    ends_at = from_epoch(record.get("date_end"), ctx.tz)
    return TaskItem(
        jnid=str(record.get("jnid") or ""),
        title=text_or_none(record.get("title")) or "(untitled task)",
        type=text_or_none(record.get("record_type_name")),
        starts_at=starts_at,
        due_at=ends_at or starts_at,
        completed=record.get("is_completed") is True,
        assignees=ctx.user_names(record.get("owners")),
        related=related_refs(record),
        description=text_or_none(record.get("description")),
    )


def note_item(record: Mapping[str, Any], ctx: RecordContext) -> NoteItem:
    return NoteItem(
        jnid=str(record.get("jnid") or ""),
        created_at=from_epoch(record.get("date_created"), ctx.tz),
        author=text_or_none(record.get("created_by_name")),
        type=text_or_none(record.get("record_type_name")),
        text=str(record.get("note") or "").strip(),
        job=first_ref_of_type(record, "job"),
        is_status_change=record.get("is_status_change") is True,
    )


def file_item(record: Mapping[str, Any], ctx: RecordContext) -> FileItem:
    size = record.get("size")
    content_type = text_or_none(record.get("content_type"))
    type_name = text_or_none(record.get("record_type_name"))
    is_photo = (content_type or "").lower().startswith("image/") or (type_name or "").casefold() == "photo"
    return FileItem(
        jnid=str(record.get("jnid") or ""),
        filename=text_or_none(record.get("filename")) or "(unnamed file)",
        content_type=content_type,
        size_bytes=size if isinstance(size, int) and not isinstance(size, bool) else None,
        type=type_name,
        created_at=from_epoch(record.get("date_created"), ctx.tz),
        created_by=text_or_none(record.get("created_by_name")),
        is_private=record.get("is_private") is True,
        description=text_or_none(record.get("description")),
        size_is_approximate=is_photo,
    )


_NON_DIGITS = re.compile(r"\D+")


def digits(value: str) -> str:
    return _NON_DIGITS.sub("", value)


def matches_text(record: Mapping[str, Any], query: str, keys: Iterable[str]) -> bool:
    """Case-insensitive substring match across `keys`. Every word in `query` must appear somewhere."""
    haystack = " ".join(str(record.get(key) or "") for key in keys).casefold()
    return all(word in haystack for word in query.casefold().split())


def matches_phone(record: Mapping[str, Any], phone: str) -> bool:
    """Match on the last 10 digits, so `(813) 555-0142` finds `+1 813-555-0142`."""
    wanted = digits(phone)[-10:]
    if len(wanted) < 7:
        return False
    return any(digits(str(record.get(key) or "")).endswith(wanted) for _, key in _PHONE_FIELDS)
