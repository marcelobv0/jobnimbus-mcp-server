"""Read a job's change history from the notes JobNimbus writes to the activity feed.

JobNimbus has no per-field history endpoint. Every edit to a job adds an activity ("Job Modified", or "Status
Changed" for a status), and its note is the only record of what changed:

    Job Updated by Alex Rivera
    Roof Type: Shingle => Metal
    Permit Number:  => P-2026-0042

Older notes start with a bare `Job Updated`, and old status changes read `Status changed from A to B`. Everything
here is a pure function over those texts, so the formats are covered by tests without any network.

Note text keeps the names from the day of the change. Status activities also carry the status IDs, and those are
read through the account's workflows so the history shows each status by its current name.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .records import ChangeEntry, RecordContext, text_or_none
from .schema import normalize_name
from .timeutil import from_epoch

HISTORY_RECORD_TYPES = ("Job Modified", "Status Changed", "Job Status Changed")
"""Activity types that record a change to a job."""

STATUS_FIELD = "Status"

_HEADER = re.compile(r"^job updated(?: by (?P<name>.+))?$", re.IGNORECASE)
_STATUS_TEXT = re.compile(r"^(?:job )?status changed from (?P<rest>.+)$", re.IGNORECASE)
# The field name ends at the first ': '. Values may contain ': ' themselves, so everything after it belongs to
# the old value up to the first '=>'. An empty old value (`Field:  => new`) and an empty new value both work.
_CHANGE = re.compile(r"^(?P<field>.+?): (?P<old>.*?)\s*=>\s*(?P<new>.*)$")
_STAGE_DATE = "stage date changed"


@dataclass(frozen=True, slots=True)
class ParsedLine:
    """One line of a change note."""

    kind: Literal["field", "status", "text"]
    field: str | None = None
    old: str | None = None
    new: str | None = None
    text: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedNote:
    """A change note: who made the changes, if the note says, and one parsed line per line of text."""

    author: str | None
    lines: tuple[ParsedLine, ...]


def _split_status(rest: str, known: frozenset[str]) -> tuple[str, str] | None:
    """Split `<old> to <new>`. A status name can contain ' to ', so prefer a split where both sides are statuses."""
    candidates: list[tuple[str, str]] = []
    for match in re.finditer(r" to ", rest):
        old, new = rest[: match.start()].strip(), rest[match.end() :].strip()
        if old and new:
            candidates.append((old, new))
    if not candidates:
        return None
    for old, new in candidates:
        if normalize_name(old) in known and normalize_name(new) in known:
            return old, new
    return candidates[0]


def _parse_line(line: str, known: frozenset[str]) -> ParsedLine:
    if line.casefold().startswith(_STAGE_DATE):
        return ParsedLine(kind="text", text=line)
    status = _STATUS_TEXT.match(line)
    if status is not None and (split := _split_status(status.group("rest"), known)) is not None:
        return ParsedLine(kind="status", field=STATUS_FIELD, old=split[0], new=split[1])
    change = _CHANGE.match(line)
    if change is not None:
        field = change.group("field").strip()
        old, new = change.group("old").strip(), change.group("new").strip()
        if normalize_name(field) == "status":
            return ParsedLine(kind="status", field=STATUS_FIELD, old=old or None, new=new or None)
        return ParsedLine(kind="field", field=field, old=old or None, new=new or None)
    return ParsedLine(kind="text", text=line)


def parse_note(note: str, *, status_names: Collection[str] = ()) -> ParsedNote:
    """Split a change note into its author and one parsed line per line of text.

    Args:
        note: The activity's note text.
        status_names: Known status names. They settle which ' to ' separates the two names in an old-style
            `Status changed from A to B` line when a name contains ' to '.
    """
    known = frozenset(normalize_name(name) for name in status_names)
    lines = [line.strip() for line in note.splitlines() if line.strip()]
    author: str | None = None
    if lines and (header := _HEADER.match(lines[0])) is not None:
        author = (header.group("name") or "").strip() or None
        lines = lines[1:]
    return ParsedNote(author=author, lines=tuple(_parse_line(line, known) for line in lines))


def _status_ids(record: Mapping[str, Any]) -> tuple[Any, Any]:
    primary = record.get("primary")
    if isinstance(primary, Mapping):
        return primary.get("old_status"), primary.get("new_status")
    return None, None


def activity_changes(
    record: Mapping[str, Any], ctx: RecordContext, *, workflow: str | None = None
) -> tuple[ChangeEntry, ...]:
    """The changes one activity records, in the order its note lists them.

    The author is the name in `Job Updated by <Name>`, else the activity's creator. A status change shows the
    statuses' current names when the activity carries their IDs, and the note's names when it doesn't.

    Args:
        record: A raw activity.
        ctx: Time zone and account schema.
        workflow: The job's workflow, searched first when mapping status IDs to names.
    """
    schema = ctx.schema
    known = [status.name for wf in schema.workflows for status in wf.statuses]
    parsed = parse_note(str(record.get("note") or ""), status_names=known)
    at = from_epoch(record.get("date_created"), ctx.tz)
    author = parsed.author or text_or_none(record.get("created_by_name"))
    activity_id = str(record.get("jnid") or "")
    old_id, new_id = _status_ids(record)
    old_status = schema.status_name(old_id, prefer=workflow)
    new_status = schema.status_name(new_id, prefer=workflow)

    def entry(kind: Literal["field", "status", "text"], **values: str | None) -> ChangeEntry:
        return ChangeEntry(
            at=at,
            author=author,
            kind=kind,
            field=values.get("field"),
            old=values.get("old"),
            new=values.get("new"),
            text=values.get("text"),
            activity_id=activity_id,
        )

    entries: list[ChangeEntry] = []
    status_seen = False
    for line in parsed.lines:
        if line.kind == "status":
            first = not status_seen
            status_seen = True
            entries.append(
                entry(
                    "status",
                    field=STATUS_FIELD,
                    old=(old_status if first else None) or line.old,
                    new=(new_status if first else None) or line.new,
                )
            )
        elif line.kind == "field":
            entries.append(entry("field", field=line.field, old=line.old, new=line.new))
        else:
            entries.append(entry("text", text=line.text))
    if not status_seen and (old_status or new_status):
        entries.insert(0, entry("status", field=STATUS_FIELD, old=old_status, new=new_status))
    return tuple(entries)
