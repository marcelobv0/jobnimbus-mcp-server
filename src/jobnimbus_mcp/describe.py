"""`jobnimbus-mcp-server describe-account`: a Markdown catalog of how your JobNimbus account is set up.

The catalog lists workflows and their statuses, custom fields (with dropdown options and how many recent jobs
or contacts actually use each one), task, activity and file types, and users. It holds setup and team email
addresses, never customer values: custom fields appear as counts only. The command only reads.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .client import JobNimbusClient
from .config import Settings
from .errors import JobNimbusApiError
from .records import custom_field_value, is_empty_value
from .schema import AccountSchema, CustomField, NamedType, Status
from .timeutil import utc_now

DEFAULT_SAMPLE = 200
MAX_SAMPLE = 1000
"""One page of JobNimbus results. A larger sample would need several requests for little more insight."""

_RESOURCES = {"job": "jobs", "contact": "contacts"}
"""Custom fields live on jobs and contacts; those are the records `describe-account` can sample."""


@dataclass(frozen=True, slots=True)
class FieldUsage:
    """How many of the most recent records of one kind have a value in each custom field.

    Attributes:
        sampled: Records read.
        total: Records JobNimbus says exist, or None when it didn't say.
        counts: Records with a value, by custom field key.
        error: Why the records couldn't be read. Then `sampled` is 0 and `counts` is empty.
    """

    sampled: int
    total: int | None
    counts: Mapping[str, int]
    error: str | None = None


def count_usage(records: Sequence[Mapping[str, object]], fields: Sequence[CustomField], tz: ZoneInfo) -> dict[str, int]:
    """Count the records that have a value in each field.

    A value is "set" by the same rule the read tools use: JobNimbus stores an unset number as 0 and has no unset
    boolean, so 0 and false count as empty, and so do blank text and unset dates.
    """
    return {
        custom.key: sum(1 for record in records if not is_empty_value(custom_field_value(record, custom, tz).value))
        for custom in fields
    }


async def collect_usage(
    client: JobNimbusClient, schema: AccountSchema, tz: ZoneInfo, *, sample: int
) -> dict[str, FieldUsage]:
    """Read the `sample` newest jobs and contacts and count each custom field's values. Skips kinds with no fields."""
    usage: dict[str, FieldUsage] = {}
    for object_type, resource in _RESOURCES.items():
        fields = schema.custom_fields_for(object_type)
        if not fields:
            continue
        try:
            page = await client.list_page(resource, size=sample, sort_field="date_created", sort_direction="desc")
        except JobNimbusApiError as exc:
            usage[object_type] = FieldUsage(0, None, {}, error=exc.message)
            continue
        total = page.total if page.total_is_exact else None
        usage[object_type] = FieldUsage(len(page.items), total, count_usage(page.items, fields, tz))
    return usage


def _status_line(status: Status) -> str:
    state = "archived" if status.is_archived else "closed" if status.is_closed else "open"
    flags = [state, *(label for label, on in (("lead", status.is_lead), ("inactive", not status.is_active)) if on)]
    return f"{status.order}. {status.name} ({', '.join(flags)})"


def _workflow_section(schema: AccountSchema) -> list[str]:
    lines = ["## Workflows", ""]
    if not schema.workflows:
        return [*lines, "None found.", ""]
    for workflow in schema.workflows:
        inactive = ", inactive" if not workflow.is_active else ""
        lines += [f"### {workflow.name} ({workflow.object_type} workflow{inactive})", ""]
        lines += [_status_line(status) for status in workflow.statuses] or ["No statuses."]
        lines.append("")
    return lines


def _field_line(custom: CustomField, usage: FieldUsage | None, noun: str) -> str:
    kind = "dropdown" if custom.is_dropdown else custom.type or "unknown type"
    parts = [f"- **{custom.title}**" + (f" (`{custom.field}`)" if custom.field else "") + f": {kind}"]
    if custom.is_dropdown and custom.type and custom.type != "string":
        parts[0] += f" ({custom.type})"
    flags = [
        label
        for label, on in (
            ("required", custom.is_required),
            ("hidden", not custom.is_visible),
            ("currency", custom.is_currency),
        )
        if on
    ]
    if flags:
        parts.append(", ".join(flags))
    if custom.options:
        parts.append("options: " + ", ".join(custom.options))
    if usage is not None and usage.error is None:
        parts.append(f"{usage.counts.get(custom.key, 0)} of {usage.sampled} recent {noun} have a value")
    return "; ".join(parts) + "."


def _custom_field_section(schema: AccountSchema, usage: Mapping[str, FieldUsage], sample: int) -> list[str]:
    lines = ["## Custom fields", ""]
    if not schema.custom_fields:
        return [*lines, "None found.", ""]
    lines += [
        f"Counts come from the {sample} most recently created records of each kind. JobNimbus stores an unset number "
        "as 0, so 0 and false count as no value.",
        "",
    ]
    object_types = list(dict.fromkeys(cf.object_type or "other" for cf in schema.custom_fields))
    known = list(_RESOURCES)  # Jobs first, then contacts, then anything else alphabetically.
    for object_type in sorted(
        object_types, key=lambda kind: (known.index(kind) if kind in known else len(known), kind)
    ):
        fields = [cf for cf in schema.custom_fields if (cf.object_type or "other") == object_type]
        noun = _RESOURCES.get(object_type, object_type + "s")
        seen = usage.get(object_type)
        lines += [f"### {object_type.capitalize()} custom fields", ""]
        if seen is not None and seen.error is not None:
            lines += [f"Couldn't read recent {noun} to count values: {seen.error}", ""]
        elif seen is not None:
            of_total = f" (of {seen.total:,} in the account)" if seen.total is not None else ""
            lines += [f"Sampled {seen.sampled:,} recent {noun}{of_total}.", ""]
        lines += [_field_line(custom, seen, noun) for custom in fields]
        lines.append("")
    return lines


def _types_section(title: str, items: Sequence[NamedType]) -> list[str]:
    lines = [f"## {title}", ""]
    if not items:
        return [*lines, "None found.", ""]
    return [*lines, *(f"- {item.name}" + ("" if item.is_active else " (inactive)") for item in items), ""]


def _users_section(schema: AccountSchema) -> list[str]:
    lines = ["## Users", ""]
    if not schema.users:
        return [*lines, "None found.", ""]
    users = sorted(schema.users, key=lambda user: user.name.casefold())
    return [
        *lines,
        *(f"- {user.name}: {user.email or 'no email'}" + ("" if user.is_active else " (inactive)") for user in users),
        "",
    ]


def render_catalog(
    schema: AccountSchema, usage: Mapping[str, FieldUsage], *, sample: int, generated_at: datetime, tz: ZoneInfo
) -> str:
    """The catalog as Markdown. A pure function of what was read, so tests can pin the layout."""
    lines = [
        "# JobNimbus account catalog",
        "",
        f"Generated {generated_at.astimezone(tz):%Y-%m-%d %H:%M} ({tz.key}) by jobnimbus-mcp-server.",
        "",
    ]
    lines += _workflow_section(schema)
    lines += _custom_field_section(schema, usage, sample)
    lines += _types_section("Task types", schema.task_types)
    lines += _types_section("Activity types", schema.activity_types)
    lines += _types_section("File types", schema.file_types)
    lines += _types_section("Lead sources", schema.sources)
    lines += _users_section(schema)
    return "\n".join(lines).rstrip("\n") + "\n"


async def describe_account(settings: Settings, *, sample: int = DEFAULT_SAMPLE) -> str:
    """Read the account and return the catalog. Raises `JobNimbusMcpError` subclasses with readable messages."""
    async with JobNimbusClient(settings) as client:
        settings_raw, users_raw = await asyncio.gather(client.get("account/settings"), client.get("account/users"))
        schema = AccountSchema.from_api(settings_raw, users_raw, fetched_at=utc_now())
        usage = await collect_usage(client, schema, settings.timezone, sample=sample)
    return render_catalog(schema, usage, sample=sample, generated_at=utc_now(), tz=settings.timezone)
