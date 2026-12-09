"""Business logic behind each MCP tool.

Tools in `tools.py` only validate argument types and render results. Everything else happens here, in
plain async methods that tests can call without an MCP session.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
import mimetypes
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Generic, Literal, TypeVar

from .client import MAX_SCAN_RECORDS, JobNimbusClient, JSONObject, Page, record_path, validate_jnid
from .config import WRITE_KINDS, Settings
from .dedupe import RecentWrites, write_key
from .errors import (
    BadRequestError,
    InputError,
    JobNimbusApiError,
    NotFoundError,
    UnexpectedResponseError,
    WritesDisabledError,
)
from .fieldwrites import (
    Comparable,
    FieldChange,
    FieldUpdate,
    FieldValue,
    PlannedField,
    confirm_writes,
    current_value,
    plan_expected,
    plan_values,
    same_value,
    stale_fields,
    stale_message,
)
from .files import (
    INLINE_IMAGE_MAX_BYTES,
    FileKind,
    PageRanges,
    PdfError,
    classify,
    decode_text,
    extract_pdf_text,
    filename_from_disposition,
    format_pages,
    format_size,
    image_format,
    parse_page_spec,
    safe_filename,
    save_download,
)
from .filters import (
    Clause,
    CustomFilter,
    build_filter,
    compile_custom_filters,
    contact_name_clauses,
    must,
    optional_range,
    term,
    terms,
)
from .history import HISTORY_RECORD_TYPES, STATUS_FIELD, activity_changes
from .records import (
    STATUS_CHANGE_FIELD,
    TASK_DATE_FIELD,
    ChangeEntry,
    ContactDetail,
    ContactSummary,
    FileItem,
    JobDetail,
    JobSummary,
    NoteItem,
    RecordContext,
    RecordRef,
    TaskItem,
    contact_detail,
    contact_summary,
    file_item,
    job_detail,
    job_summary,
    matches_phone,
    matches_text,
    note_item,
    related_refs,
    task_item,
    text_or_none,
)
from .schema import AccountSchema, CustomField, NamedType, SchemaCache, Workflow, normalize_name, options_text
from .timeutil import Clock, ensure_order, format_local, from_epoch, parse_when, to_epoch, utc_now
from .uploads import choose_file_type, load_upload

logger = logging.getLogger(__name__)

T = TypeVar("T")
U = TypeVar("U")

TEXT_SCAN_LIMIT = 2000
"""Most records a job text search or a phone search reads before it stops. Keeps a vague query from paging 10,000."""

HISTORY_SCAN_LIMIT = 2000
"""Most change records a job history reads. Newest first, so the oldest changes are the ones left out."""

FILE_TEXT_DEFAULT_CHARS = 40_000
FILE_TEXT_MIN_CHARS = 1_000
FILE_TEXT_MAX_CHARS = 200_000
"""Bounds for `max_chars` when reading a file: the default, the smallest, and the largest a caller may ask for."""

NOTE_MAX_CHARS = 5000
TASK_TITLE_MAX_CHARS = 200
FILE_DESCRIPTION_MAX_CHARS = 1000
UPLOAD_MIN_TIMEOUT_SECONDS = 120.0
"""A file upload may wait this long for JobNimbus, even when the usual request timeout is shorter."""
DEFAULT_TASK_TIME = time(9, 0)
PENDING_LOOKBACK_SECONDS = 300
"""How far before a failed write's start to look when checking whether JobNimbus saved it anyway."""

JobSort = Literal["updated_desc", "updated_asc", "created_desc", "created_asc"]
_JOB_SORTS: dict[str, tuple[str, str]] = {
    "updated_desc": ("date_updated", "desc"),
    "updated_asc": ("date_updated", "asc"),
    "created_desc": ("date_created", "desc"),
    "created_asc": ("date_created", "asc"),
}
_JOB_TEXT_KEYS = ("name", "display_name", "number", "address_line1", "address_line2", "city", "zip")
_JOB_SCAN_FIELDS = (
    "jnid",
    "number",
    "name",
    "display_name",
    "record_type_name",
    "status_name",
    STATUS_CHANGE_FIELD,
    "date_created",
    "date_updated",
    "owners",
    "sales_rep_name",
    "address_line1",
    "address_line2",
    "city",
    "state_text",
    "zip",
)
_CONTACT_SCAN_FIELDS = (
    "jnid",
    "number",
    "display_name",
    "first_name",
    "last_name",
    "company",
    "email",
    "mobile_phone",
    "home_phone",
    "work_phone",
    "address_line1",
    "address_line2",
    "city",
    "state_text",
    "zip",
    "record_type_name",
    "status_name",
    "sales_rep_name",
    "date_updated",
)
_JOB_NUMBER = re.compile(r"^\d[\d-]*$")
_ANYONE = {"anyone", "any", "all", "everyone"}

IncludeSection = Literal["contact", "notes", "tasks", "files"]
StaleBasis = Literal["status_change", "updated"]


@dataclass(frozen=True, slots=True)
class ListResult(Generic[T]):
    items: tuple[T, ...]
    total: int
    offset: int
    total_is_exact: bool = True
    note: str | None = None

    @property
    def has_more(self) -> bool:
        """True when another page exists and JobNimbus can still reach it (the first 10,000 matches)."""
        end = self.offset + len(self.items)
        return end < self.total and end < MAX_SCAN_RECORDS

    @property
    def next_offset(self) -> int | None:
        return self.offset + len(self.items) if self.has_more else None

    @classmethod
    def from_page(
        cls, page: Page, offset: int, convert: Callable[[JSONObject], T], *, limit: int | None = None
    ) -> ListResult[T]:
        """Wrap one API page. Without a JobNimbus `count`, a full page means "maybe more"."""
        items = tuple(convert(item) for item in page.items)
        end = offset + len(items)
        if page.total_is_exact:
            total, exact = page.total, True
        elif limit is not None and len(items) >= limit:
            total, exact = end + 1, False
        else:
            total, exact = end, True
        note = (
            f"{total:,} records match, but JobNimbus pages through the first {MAX_SCAN_RECORDS:,} only. "
            "Add filters to reach the rest."
            if total > MAX_SCAN_RECORDS
            else None
        )
        return cls(items=items, total=total, offset=offset, total_is_exact=exact, note=note)


@dataclass(frozen=True, slots=True)
class JobDossier:
    job: JobDetail
    contact: ContactSummary | None
    notes: ListResult[NoteItem] | None
    tasks: ListResult[TaskItem] | None
    files: ListResult[FileItem] | None
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ContactDossier:
    contact: ContactDetail
    jobs: ListResult[JobSummary] | None
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StaleJobs:
    jobs: ListResult[JobSummary]
    workflow: str
    statuses: tuple[str, ...]
    days: int
    basis: StaleBasis
    cutoff: datetime
    now: datetime


@dataclass(frozen=True, slots=True)
class StatusCount:
    status: str
    count: int
    is_closed: bool
    in_workflow: bool


@dataclass(frozen=True, slots=True)
class StatusCounts:
    workflow: str
    rows: tuple[StatusCount, ...]
    total: int
    truncated: bool
    filters: tuple[str, ...]
    as_of: datetime


@dataclass(frozen=True, slots=True)
class _Reading:
    """What reading a file's bytes gave, before the file's name and saved copy are added."""

    text: str | None = None
    pages: str | None = None
    page_count: int | None = None
    image: bytes | None = None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FileListing:
    subject: RecordRef
    """The job or contact the files belong to."""
    file_type: str | None
    files: ListResult[FileItem]


@dataclass(frozen=True, slots=True)
class FileContent:
    """What reading one file produced. Which fields are filled depends on `kind`."""

    jnid: str
    filename: str
    content_type: str
    kind: FileKind
    size_bytes: int
    text: str | None = None
    """Extracted text, for PDFs and text files."""
    pages: str | None = None
    """Pages in `text`, such as `1-3,7`, for PDFs."""
    page_count: int | None = None
    image: bytes | None = dataclasses.field(default=None, repr=False)
    """The image itself, only for an image small enough to show."""
    saved_to: str | None = None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class JobHistory:
    job: RecordRef
    changes: ListResult[ChangeEntry]
    field: str | None
    """The field the history was limited to, by its display name."""
    since: datetime | None


@dataclass(frozen=True, slots=True)
class WriteResult:
    kind: Literal["note", "task", "file"]
    jnid: str | None
    job: RecordRef
    """The job the note or task is on, or the job or contact a file was added to."""
    created_at: datetime
    duplicate: bool
    details: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class StatusChange:
    """The outcome of a job status change."""

    job: RecordRef
    workflow: str
    previous: str | None
    current: str | None
    """The status JobNimbus reports after the change, or the requested one when it sent no record back."""
    written: bool
    """False when the job was already in the requested status, so nothing was sent."""
    status_changed_at: datetime | None
    automations_skipped: bool
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TaskChange:
    field: str
    before: str
    after: str


@dataclass(frozen=True, slots=True)
class TaskUpdate:
    """The outcome of a task update."""

    jnid: str
    title: str
    related: tuple[RecordRef, ...]
    changes: tuple[TaskChange, ...]
    unchanged: tuple[str, ...]
    written: bool
    previous_assignees: tuple[str, ...]
    """Who the task was assigned to before. Changing the assignee replaces all of them."""
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _PendingWrite:
    """A write whose outcome is unknown: it failed after the request may have reached JobNimbus."""

    started_at: datetime


def _check_paging(limit: int, offset: int, *, max_limit: int = 100) -> None:
    if not 1 <= limit <= max_limit:
        raise InputError(f"limit must be between 1 and {max_limit}.")
    if offset < 0:
        raise InputError("offset can't be negative.")
    if offset + limit > MAX_SCAN_RECORDS:
        raise InputError(
            f"JobNimbus can page through the first {MAX_SCAN_RECORDS:,} matches only. Add filters to narrow it."
        )


class JobNimbusService:
    """One instance per server process. Methods are safe to call concurrently."""

    def __init__(
        self,
        client: JobNimbusClient,
        settings: Settings,
        schema_cache: SchemaCache,
        *,
        clock: Clock = utc_now,
    ) -> None:
        self._client = client
        self._settings = settings
        self._schemas = schema_cache
        self._clock = clock
        self._recent_writes: RecentWrites[WriteResult | _PendingWrite] = RecentWrites(clock=clock)
        self._write_lock = asyncio.Lock()

    @property
    def settings(self) -> Settings:
        return self._settings

    def now(self) -> datetime:
        return self._clock().astimezone(self._settings.timezone)

    async def schema(self, *, refresh: bool = False) -> AccountSchema:
        return await self._schemas.get(refresh=refresh)

    async def _context(self) -> tuple[AccountSchema, RecordContext]:
        schema = await self.schema()
        return schema, RecordContext(tz=self._settings.timezone, schema=schema)

    # Shared helpers --------------------------------------------------------------------------------

    def _job_workflow(self, schema: AccountSchema, name: str | None) -> Workflow:
        """The named job workflow, else JOBNIMBUS_DEFAULT_WORKFLOW, else the account's only job workflow."""
        chosen = name or self._settings.default_workflow
        if chosen is not None:
            return schema.workflow(chosen, object_type="job")
        active = schema.workflows_for("job")
        if len(active) == 1:
            return active[0]
        raise InputError(
            "Pass `workflow`, or set JOBNIMBUS_DEFAULT_WORKFLOW. Job workflows: "
            f"{options_text(wf.name for wf in active)}."
        )

    @staticmethod
    def _custom_fields(schema: AccountSchema, names: Sequence[str] | None, object_type: str) -> tuple[CustomField, ...]:
        """Resolve custom field names or keys the caller asked for. Unknown names raise InputError."""
        resolved: dict[str, CustomField] = {}
        for name in names or ():
            custom = schema.custom_field(name, object_type)
            resolved.setdefault(custom.key, custom)
        return tuple(resolved.values())

    def _date_range(self, field: str, after: str | None, before: str | None, label: str) -> Clause | None:
        tz = self._settings.timezone
        start = parse_when(after, tz) if after else None
        end = parse_when(before, tz, end_of_day=True) if before else None
        ensure_order(start, end, label=label)
        lower = to_epoch(start) if start else None
        if lower is None and end is not None:
            lower = 1  # JobNimbus stores an empty date as 0, which an upper bound alone would match.
        return optional_range(field, gte=lower, lte=to_epoch(end) if end else None)

    async def _scan_matching(
        self,
        resource: str,
        *,
        filter: dict[str, Any] | None,
        fields: Sequence[str],
        sort_field: str,
        sort_direction: str,
        keep: Callable[[JSONObject], bool],
    ) -> tuple[list[JSONObject], bool]:
        """Scan up to TEXT_SCAN_LIMIT records and keep the ones `keep` accepts.

        Returns (kept, cut_off). It reads one extra record, so `cut_off` is True only when more records
        existed past the limit.
        """
        kept: list[JSONObject] = []
        scanned = 0
        async for record in self._client.scan(
            resource,
            filter=filter,
            fields=fields,
            sort_field=sort_field,
            sort_direction=sort_direction,
            max_records=TEXT_SCAN_LIMIT + 1,
        ):
            scanned += 1
            if scanned > TEXT_SCAN_LIMIT:
                return kept, True
            if keep(record):
                kept.append(record)
        return kept, False

    @staticmethod
    def _scan_result(
        kept: list[JSONObject],
        cut_off: bool,
        *,
        offset: int,
        limit: int,
        convert: Callable[[JSONObject], T],
        noun: str,
    ) -> ListResult[T]:
        note = (
            f"The search read {TEXT_SCAN_LIMIT:,} {noun} in the requested sort order and stopped before the end. "
            "Add filters, or change `sort`, to reach the rest."
            if cut_off
            else None
        )
        return ListResult(
            items=tuple(convert(r) for r in kept[offset : offset + limit]),
            total=len(kept),
            offset=offset,
            total_is_exact=not cut_off,
            note=note,
        )

    async def _resolve_job(self, ref: str) -> JSONObject:
        """Find a job by jnid or job number."""
        value = ref.strip()
        if not value:
            raise InputError("Pass a job jnid or job number.")
        is_number = bool(_JOB_NUMBER.match(value))
        if not is_number:
            try:
                return await self._client.get_record("jobs", value)
            except (NotFoundError, BadRequestError, InputError):
                pass
        page = await self._client.list_page("jobs", filter=must([term("number", value)]), size=1)
        if page.items:
            return page.items[0]
        if is_number:
            try:
                return await self._client.get_record("jobs", value)
            except (NotFoundError, BadRequestError, InputError):
                pass
        raise InputError(
            f"No job has the jnid or number '{ref}'. To find it by name or address, call "
            "jobnimbus_search_jobs with `text`."
        )

    async def _job_jnid(self, ref: str) -> str:
        """Return the jnid for a job jnid or a job number."""
        value = ref.strip()
        if _JOB_NUMBER.match(value):
            return str((await self._resolve_job(value)).get("jnid") or value)
        return validate_jnid(value, label="job jnid")

    async def _optional_section(self, label: str, call: Awaitable[U], warnings: list[str]) -> U | None:
        """Run a secondary request. A JobNimbus failure becomes a warning instead of failing the tool."""
        try:
            return await call
        except JobNimbusApiError as exc:
            warnings.append(f"Couldn't load {label}: {exc.message}")
            return None

    # Account schema --------------------------------------------------------------------------------

    async def account_schema(self, *, refresh: bool) -> AccountSchema:
        return await self.schema(refresh=refresh)

    # Jobs ------------------------------------------------------------------------------------------

    async def search_jobs(
        self,
        *,
        workflow: str | None = None,
        statuses: Sequence[str] | None = None,
        number: str | None = None,
        text: str | None = None,
        owner: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        updated_after: str | None = None,
        updated_before: str | None = None,
        custom_filters: Sequence[CustomFilter] | None = None,
        fields: Sequence[str] | None = None,
        sort: JobSort = "updated_desc",
        limit: int = 25,
        offset: int = 0,
    ) -> ListResult[JobSummary]:
        _check_paging(limit, offset)
        schema, ctx = await self._context()
        wf = schema.workflow(workflow, object_type="job") if workflow else None
        shown = self._custom_fields(schema, fields, "job")
        compiled = compile_custom_filters(custom_filters or (), schema, self._settings.timezone)
        clauses: list[Clause | None] = [term("record_type_name", wf.name) if wf else None]
        if statuses:
            scope = [wf] if wf else list(schema.workflows_for("job"))
            clauses.append(terms("status_name", schema.resolve_statuses(statuses, scope)))
        if number and number.strip():
            clauses.append(term("number", number.strip()))
        if owner:
            clauses.append(term("owners.id", schema.resolve_user(owner, actor_email=self._settings.actor_email).id))
        clauses.append(self._date_range("date_created", created_after, created_before, "created"))
        clauses.append(self._date_range("date_updated", updated_after, updated_before, "updated"))
        query = build_filter([*clauses, *compiled.must], compiled.must_not)
        sort_field, direction = _JOB_SORTS[sort]

        if text and text.strip():
            needle = text.strip()
            kept, cut_off = await self._scan_matching(
                "jobs",
                filter=query,
                fields=(*_JOB_SCAN_FIELDS, *(custom.key for custom in shown)),
                sort_field=sort_field,
                sort_direction=direction,
                keep=lambda record: matches_text(record, needle, _JOB_TEXT_KEYS),
            )
            return self._scan_result(
                kept,
                cut_off,
                offset=offset,
                limit=limit,
                convert=lambda r: job_summary(r, ctx, fields=shown),
                noun="jobs",
            )

        page = await self._client.list_page(
            "jobs", filter=query, size=limit, offset=offset, sort_field=sort_field, sort_direction=direction
        )
        return ListResult.from_page(page, offset, lambda r: job_summary(r, ctx, fields=shown), limit=limit)

    async def get_job(
        self,
        job: str,
        *,
        include: Sequence[IncludeSection] = ("contact",),
        notes_limit: int = 10,
        fields: Sequence[str] | None = None,
        include_empty: bool = False,
    ) -> JobDossier:
        if not 1 <= notes_limit <= 50:
            raise InputError("notes_limit must be between 1 and 50.")
        schema, ctx = await self._context()
        chosen = self._custom_fields(schema, fields, "job")
        record = await self._resolve_job(job)
        detail = job_detail(record, ctx, fields=chosen, include_empty=include_empty)
        jnid = detail.summary.jnid
        sections = set(include)
        warnings: list[str] = []
        related = must([term("related.id", jnid)])

        async def load_contact() -> ContactSummary | None:
            ref = detail.primary_contact
            if ref is None:
                return None
            return contact_summary(await self._client.get_record("contacts", ref.id), ctx)

        async def load_notes() -> ListResult[NoteItem]:
            page = await self._client.list_page(
                "activities",
                filter=related,
                size=notes_limit,
                sort_field="date_created",
                sort_direction="desc",
            )
            return ListResult.from_page(page, 0, lambda r: note_item(r, ctx), limit=notes_limit)

        async def load_tasks() -> ListResult[TaskItem]:
            query = must([term("related.id", jnid), term("is_completed", False)])
            page = await self._client.list_page(
                "tasks", filter=query, size=25, sort_field=TASK_DATE_FIELD, sort_direction="asc"
            )
            return ListResult.from_page(page, 0, lambda r: task_item(r, ctx), limit=25)

        async def load_files() -> ListResult[FileItem]:
            page = await self._client.list_page(
                "files", filter=related, size=25, sort_field="date_created", sort_direction="desc"
            )
            files = ListResult.from_page(page, 0, lambda r: file_item(r, ctx), limit=25)
            if files.has_more:
                shown = (
                    f"{len(files.items)} of {files.total:,}"
                    if files.total_is_exact
                    else f"The first {len(files.items)}"
                )
                pointer = (
                    f"{shown} files are shown. Call jobnimbus_list_files with job={jnid} to page through all of them."
                )
                return dataclasses.replace(files, note=" ".join(part for part in (files.note, pointer) if part))
            return files

        async def nothing() -> None:
            return None

        contact, notes, tasks, files = await asyncio.gather(
            self._optional_section("the contact", load_contact(), warnings) if "contact" in sections else nothing(),
            self._optional_section("notes", load_notes(), warnings) if "notes" in sections else nothing(),
            self._optional_section("tasks", load_tasks(), warnings) if "tasks" in sections else nothing(),
            self._optional_section("files", load_files(), warnings) if "files" in sections else nothing(),
        )
        return JobDossier(job=detail, contact=contact, notes=notes, tasks=tasks, files=files, warnings=tuple(warnings))

    async def list_stale_jobs(
        self,
        *,
        workflow: str | None = None,
        statuses: Sequence[str] | None = None,
        days: int = 7,
        basis: StaleBasis = "status_change",
        limit: int = 50,
        offset: int = 0,
    ) -> StaleJobs:
        _check_paging(limit, offset)
        if not 1 <= days <= 3650:
            raise InputError("days must be between 1 and 3650.")
        schema, ctx = await self._context()
        wf = self._job_workflow(schema, workflow)
        wanted = list(statuses or [s.name for s in wf.open_statuses])
        if not wanted:
            raise InputError(f"Workflow '{wf.name}' has no open statuses. Pass `statuses` explicitly.")
        names = schema.resolve_statuses(wanted, [wf])
        now = self.now()
        cutoff = now - timedelta(days=days)
        field = STATUS_CHANGE_FIELD if basis == "status_change" else "date_updated"
        query = must(
            [
                term("record_type_name", wf.name),
                terms("status_name", names),
                optional_range(field, gte=1, lte=to_epoch(cutoff)),
            ]
        )
        page = await self._client.list_page(
            "jobs", filter=query, size=limit, offset=offset, sort_field=field, sort_direction="asc"
        )
        return StaleJobs(
            jobs=ListResult.from_page(page, offset, lambda r: job_summary(r, ctx), limit=limit),
            workflow=wf.name,
            statuses=tuple(names),
            days=days,
            basis=basis,
            cutoff=cutoff,
            now=now,
        )

    async def count_jobs_by_status(
        self,
        *,
        workflow: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        status_changed_after: str | None = None,
        status_changed_before: str | None = None,
        custom_filters: Sequence[CustomFilter] | None = None,
    ) -> StatusCounts:
        schema = await self.schema()
        wf = self._job_workflow(schema, workflow)
        compiled = compile_custom_filters(custom_filters or (), schema, self._settings.timezone)
        created = self._date_range("date_created", created_after, created_before, "created")
        changed = self._date_range(STATUS_CHANGE_FIELD, status_changed_after, status_changed_before, "status change")
        query = build_filter([term("record_type_name", wf.name), created, changed, *compiled.must], compiled.must_not)

        counter: Counter[str] = Counter()
        scanned = 0
        async for record in self._client.scan(
            "jobs", filter=query, fields=("jnid", "status_name"), sort_field="date_created", sort_direction="asc"
        ):
            scanned += 1
            counter[str(record.get("status_name") or "(no status)")] += 1

        rows = [
            StatusCount(status=s.name, count=counter.pop(s.name, 0), is_closed=s.is_closed, in_workflow=True)
            for s in wf.statuses
        ]
        rows.extend(
            StatusCount(status=name, count=count, is_closed=False, in_workflow=False)
            for name, count in sorted(counter.items())
        )
        filters = (
            tuple(
                text
                for text in (
                    _describe_range("created", created_after, created_before),
                    _describe_range("status changed", status_changed_after, status_changed_before),
                )
                if text
            )
            + compiled.descriptions
        )
        return StatusCounts(
            workflow=wf.name,
            rows=tuple(rows),
            total=scanned,
            truncated=scanned >= MAX_SCAN_RECORDS,
            filters=filters,
            as_of=self.now(),
        )

    # Contacts --------------------------------------------------------------------------------------

    async def search_contacts(
        self,
        *,
        text: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> ListResult[ContactSummary]:
        _check_paging(limit, offset)
        _, ctx = await self._context()
        wanted_email = (email or "").strip()
        needle = (text or "").strip()
        wanted_phone = (phone or "").strip()
        if wanted_phone and len(re.sub(r"\D", "", wanted_phone)) < 7:
            raise InputError("phone needs at least 7 digits.")

        # Names and email match in JobNimbus, so the search covers every contact. Both are case-insensitive there.
        query = must([term("email", wanted_email) if wanted_email else None, *contact_name_clauses(needle)])

        if wanted_phone:
            # People type phone numbers in any format, so no filter can match them. Read the contacts that pass
            # the other filters and compare the digits here.
            kept, cut_off = await self._scan_matching(
                "contacts",
                filter=query,
                fields=_CONTACT_SCAN_FIELDS,
                sort_field="date_updated",
                sort_direction="desc",
                keep=lambda record: matches_phone(record, wanted_phone),
            )
            return self._scan_result(
                kept, cut_off, offset=offset, limit=limit, convert=lambda r: contact_summary(r, ctx), noun="contacts"
            )

        page = await self._client.list_page(
            "contacts",
            filter=query,
            size=limit,
            offset=offset,
            sort_field="date_updated",
            sort_direction="desc",
        )
        return ListResult.from_page(page, offset, lambda r: contact_summary(r, ctx), limit=limit)

    async def get_contact(
        self,
        contact: str,
        *,
        include_jobs: bool = True,
        fields: Sequence[str] | None = None,
        include_empty: bool = False,
    ) -> ContactDossier:
        schema, ctx = await self._context()
        chosen = self._custom_fields(schema, fields, "contact")
        record = await self._client.get_record("contacts", validate_jnid(contact, label="contact jnid"))
        detail = contact_detail(record, ctx, fields=chosen, include_empty=include_empty)
        warnings: list[str] = []
        jobs: ListResult[JobSummary] | None = None
        if include_jobs:

            async def load_jobs() -> ListResult[JobSummary]:
                page = await self._client.list_page(
                    "jobs",
                    filter=must([term("related.id", detail.summary.jnid)]),
                    size=25,
                    sort_field="date_updated",
                    sort_direction="desc",
                )
                return ListResult.from_page(page, 0, lambda r: job_summary(r, ctx), limit=25)

            jobs = await self._optional_section("the contact's jobs", load_jobs(), warnings)
        return ContactDossier(contact=detail, jobs=jobs, warnings=tuple(warnings))

    # Tasks and notes -------------------------------------------------------------------------------

    async def list_tasks(
        self,
        *,
        assignee: str | None = "me",
        due_from: str | None = None,
        due_to: str | None = None,
        completed: bool | None = False,
        job: str | None = None,
        task_type: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> ListResult[TaskItem]:
        _check_paging(limit, offset)
        schema, ctx = await self._context()
        clauses: list[Clause | None] = []
        if assignee and normalize_name(assignee) not in _ANYONE:
            user = schema.resolve_user(assignee, actor_email=self._settings.actor_email)
            clauses.append(term("owners.id", user.id))
        # The window and the sort use the start time: it's the one date nearly every task has (see TASK_DATE_FIELD).
        clauses.append(self._date_range(TASK_DATE_FIELD, due_from, due_to, "due"))
        if completed is not None:
            clauses.append(term("is_completed", completed))
        if job:
            clauses.append(term("related.id", await self._job_jnid(job)))
        if task_type:
            clauses.append(term("record_type_name", schema.task_type(task_type).name))
        page = await self._client.list_page(
            "tasks",
            filter=must(clauses),
            size=limit,
            offset=offset,
            sort_field=TASK_DATE_FIELD,
            sort_direction="asc",
        )
        return ListResult.from_page(page, offset, lambda r: task_item(r, ctx), limit=limit)

    async def list_activities(
        self,
        *,
        job: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        author: str | None = None,
        activity_type: str | None = None,
        include_status_changes: bool = True,
        limit: int = 20,
        offset: int = 0,
    ) -> ListResult[NoteItem]:
        _check_paging(limit, offset)
        schema, ctx = await self._context()
        clauses: list[Clause | None] = []
        if job:
            clauses.append(term("related.id", await self._job_jnid(job)))
        clauses.append(self._date_range("date_created", created_after, created_before, "created"))
        if author:
            clauses.append(term("created_by", schema.resolve_user(author, actor_email=self._settings.actor_email).id))
        if activity_type:
            clauses.append(term("record_type_name", schema.activity_type(activity_type).name))
        if not include_status_changes:
            clauses.append(term("is_status_change", False))
        page = await self._client.list_page(
            "activities",
            filter=must(clauses),
            size=limit,
            offset=offset,
            sort_field="date_created",
            sort_direction="desc",
        )
        return ListResult.from_page(page, offset, lambda r: note_item(r, ctx), limit=limit)

    # Files and history -----------------------------------------------------------------------------

    async def list_files(
        self,
        *,
        job: str | None = None,
        contact: str | None = None,
        file_type: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> FileListing:
        _check_paging(limit, offset)
        if job and contact:
            raise InputError("Pass `job` or `contact`, not both.")
        schema, ctx = await self._context()
        kind = schema.file_type(file_type) if file_type else None
        if job:
            summary = job_summary(await self._resolve_job(job), ctx)
            subject = RecordRef(id=summary.jnid, name=summary.name, number=summary.number, type="job")
        elif contact:
            record = await self._client.get_record("contacts", validate_jnid(contact, label="contact jnid"))
            person = contact_summary(record, ctx)
            subject = RecordRef(id=person.jnid, name=person.name, number=person.number, type="contact")
        else:
            raise InputError("Pass `job` (a jnid or job number) or `contact` (a jnid) to list its files.")
        clauses: list[Clause | None] = [term("related.id", subject.id)]
        if kind is not None:
            clauses.append(term("record_type", kind.id) if kind.id is not None else term("record_type_name", kind.name))
        page = await self._client.list_page(
            "files", filter=must(clauses), size=limit, offset=offset, sort_field="date_created", sort_direction="desc"
        )
        files = ListResult.from_page(page, offset, lambda r: file_item(r, ctx), limit=limit)
        return FileListing(subject=subject, file_type=kind.name if kind else None, files=files)

    def _save_hint(self) -> str:
        """How to keep a copy of a file, for answers that can't show it."""
        if self._settings.download_dir is not None:
            return f"Call again with save=true to save it to {self._settings.download_dir}."
        return (
            "To save files, set JOBNIMBUS_DOWNLOAD_DIR in the server's settings (for example: "
            "uvx jobnimbus-mcp-server configure --download-dir PATH) and restart Claude."
        )

    async def read_file(
        self,
        file_id: str,
        *,
        save: bool = False,
        pdf_pages: str | None = None,
        max_chars: int = FILE_TEXT_DEFAULT_CHARS,
    ) -> FileContent:
        """Download one file and read what can be read: an image, a PDF's text, or a text file."""
        jnid = validate_jnid(file_id, label="file jnid")
        if not FILE_TEXT_MIN_CHARS <= max_chars <= FILE_TEXT_MAX_CHARS:
            raise InputError(f"max_chars must be between {FILE_TEXT_MIN_CHARS:,} and {FILE_TEXT_MAX_CHARS:,}.")
        ranges = parse_page_spec(pdf_pages) if pdf_pages and pdf_pages.strip() else None
        directory = self._settings.download_dir
        if save and directory is None:
            raise InputError(
                "Saving needs a download folder, and none is set. Set JOBNIMBUS_DOWNLOAD_DIR in the server's "
                "settings (for example: uvx jobnimbus-mcp-server configure --download-dir PATH), restart Claude, "
                "then try again. Without save, the file's content is shown in the reply."
            )

        location = await self._client.get_redirect(record_path("files", jnid))
        download = await self._client.download(location, max_bytes=self._settings.max_file_bytes)
        data = download.data
        raw_name = filename_from_disposition(download.content_disposition)
        kind, media = classify(download.content_type, raw_name or "", data)
        filename = safe_filename(raw_name, f"{jnid}{mimetypes.guess_extension(media) or ''}")
        reading = await self._interpret(
            kind, media, data, ranges=ranges, max_chars=max_chars, hint="" if save else self._save_hint()
        )

        saved: str | None = None
        if save and directory is not None:
            try:
                saved = str(await asyncio.to_thread(save_download, directory, filename, data))
            except OSError as exc:
                raise InputError(
                    f"Couldn't save the file in {directory}: {exc.strerror or type(exc).__name__}."
                ) from exc
        return FileContent(
            jnid=jnid,
            filename=filename,
            content_type=media,
            kind=kind,
            size_bytes=len(data),
            text=reading.text,
            pages=reading.pages,
            page_count=reading.page_count,
            image=reading.image,
            saved_to=saved,
            notes=reading.notes,
        )

    async def _interpret(
        self, kind: FileKind, media: str, data: bytes, *, ranges: PageRanges | None, max_chars: int, hint: str
    ) -> _Reading:
        """Read what a file of this kind can give: its image, its text, or only a note saying why not."""
        if kind == "image":
            if len(data) > INLINE_IMAGE_MAX_BYTES or image_format(media) is None:
                note = (
                    f"The image is {_megabytes(len(data))}, over the {_megabytes(INLINE_IMAGE_MAX_BYTES)} limit "
                    f"for showing an image here, so it isn't shown. {hint}"
                )
                return _Reading(notes=(note.rstrip(),))
            return _Reading(image=data)
        if kind == "pdf":
            try:
                extract = await asyncio.to_thread(extract_pdf_text, data, ranges, max_chars)
            except PdfError as exc:
                return _Reading(notes=(f"{exc} {hint}".rstrip(),))
            pages = format_pages(extract.pages)
            notes: list[str] = []
            if not extract.has_text:
                notes.append(
                    f"No text was found on page {pages}. This is probably a scanned PDF (pictures of pages), "
                    f"which can't be read as text. {hint}".rstrip()
                )
            if extract.cut_page is not None:
                notes.append(
                    f"Page {extract.cut_page} was cut after {max_chars:,} characters. Raise `max_chars` "
                    f"(up to {FILE_TEXT_MAX_CHARS:,}) to read more of it."
                )
            if extract.unread:
                rest = format_pages(extract.unread)
                notes.append(
                    f"Stopped before page {rest} because of `max_chars` ({max_chars:,}). To keep reading, "
                    f"call again with pdf_pages='{rest}'."
                )
            return _Reading(
                text=extract.text if extract.has_text else None,
                pages=pages,
                page_count=extract.page_count,
                notes=tuple(notes),
            )
        if kind == "text":
            full = decode_text(data)
            if len(full) <= max_chars:
                return _Reading(text=full)
            note = (
                f"Showing the first {max_chars:,} of {len(full):,} characters. Raise `max_chars` "
                f"(up to {FILE_TEXT_MAX_CHARS:,}) to read more. {hint}"
            )
            return _Reading(text=full[:max_chars], notes=(note.rstrip(),))
        return _Reading(notes=(f"Nothing can be read from a {media} file here. {hint}".rstrip(),))

    async def get_job_history(
        self,
        job: str,
        *,
        field: str | None = None,
        since: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> JobHistory:
        _check_paging(limit, offset)
        schema, ctx = await self._context()
        summary = job_summary(await self._resolve_job(job), ctx)
        ref = RecordRef(id=summary.jnid, name=summary.name, number=summary.number, type="job")
        since_at = parse_when(since, self._settings.timezone) if since and since.strip() else None
        query = must(
            [
                term("primary.id", summary.jnid),
                terms("record_type_name", HISTORY_RECORD_TYPES),
                self._date_range("date_created", since or None, None, "since"),
            ]
        )

        changes: list[ChangeEntry] = []
        read = 0
        cut_off = False
        async for activity in self._client.scan(
            "activities",
            filter=query,
            sort_field="date_created",
            sort_direction="desc",
            max_records=HISTORY_SCAN_LIMIT + 1,
        ):
            read += 1
            if read > HISTORY_SCAN_LIMIT:
                cut_off = True
                break
            changes.extend(activity_changes(activity, ctx, workflow=summary.workflow))

        shown_field = _history_field(schema, field.strip(), changes) if field and field.strip() else None
        if shown_field is not None:
            wanted = normalize_name(shown_field)
            changes = [c for c in changes if c.field is not None and normalize_name(c.field) == wanted]
        note = (
            f"Only the newest {HISTORY_SCAN_LIMIT:,} change records were read, so older changes are missing. "
            "Pass `since` to look at a shorter period."
            if cut_off
            else None
        )
        result = ListResult(
            items=tuple(changes[offset : offset + limit]),
            total=len(changes),
            offset=offset,
            total_is_exact=not cut_off,
            note=note,
        )
        return JobHistory(job=ref, changes=result, field=shown_field, since=since_at)

    # Writes ----------------------------------------------------------------------------------------

    def _require_writes(self, kind: str) -> None:
        """Refuse a write unless the user switched this kind on in JOBNIMBUS_ALLOW_WRITES."""
        if not self._settings.allows(kind):
            kinds = ",".join(k for k in WRITE_KINDS if k == kind or self._settings.allows(k))
            raise WritesDisabledError(
                f"Writing {kind} is turned off, so nothing was written. To turn it on, run "
                f"`uvx jobnimbus-mcp-server configure --writes <kinds>` and name every kind you want, for example "
                f"`--writes {kinds}` (it replaces the earlier list), or add '{kind}' to JOBNIMBUS_ALLOW_WRITES in "
                "the server's settings. Then restart Claude."
            )

    def resolve_note_type(self, schema: AccountSchema, requested: str | None = None) -> NamedType:
        """Activity type for notes: the argument, then JOBNIMBUS_NOTE_TYPE, then a type named 'Note'."""
        name = requested or self._settings.note_type
        if name:
            return schema.activity_type(name)
        fallback = next((t for t in schema.activity_types if t.is_active and normalize_name(t.name) == "note"), None)
        if fallback is not None:
            return fallback
        raise InputError(
            "No activity type is set for notes. Pass `activity_type`, or set one with "
            "`uvx jobnimbus-mcp-server configure --note-type NAME`. "
            f"Valid activity types: {options_text(t.name for t in schema.activity_types if t.is_active)}."
        )

    def resolve_task_type(self, schema: AccountSchema, requested: str | None = None) -> NamedType:
        """Task type: the argument, then JOBNIMBUS_TASK_TYPE, then the only active type if there's one."""
        name = requested or self._settings.task_type
        if name:
            return schema.task_type(name)
        active = [t for t in schema.task_types if t.is_active]
        if len(active) == 1:
            return active[0]
        raise InputError(
            "No default task type is set. Pass `task_type`, or set one with "
            "`uvx jobnimbus-mcp-server configure --task-type NAME`. "
            f"Valid task types: {options_text(t.name for t in active)}."
        )

    def _check_actor(self, schema: AccountSchema) -> None:
        """Refuse to write when JOBNIMBUS_ACTOR_EMAIL doesn't match a user, so notes never post under the wrong name."""
        if self._settings.actor_email:
            schema.resolve_user("me", actor_email=self._settings.actor_email)

    async def _job_ref(self, job: str, ctx: RecordContext) -> RecordRef:
        summary = job_summary(await self._resolve_job(job), ctx)
        if not summary.jnid:
            raise UnexpectedResponseError(f"JobNimbus returned job '{job}' without a jnid.")
        return RecordRef(id=summary.jnid, name=summary.name, number=summary.number, type="job")

    async def _guarded_write(
        self,
        key: str,
        *,
        post: Callable[[], Awaitable[Any]],
        build: Callable[[Any], WriteResult],
        find_existing: Callable[[datetime], Awaitable[WriteResult | None]],
        look_first: bool = False,
    ) -> WriteResult:
        """Run one write with duplicate protection.

        - The same write within 10 minutes returns the first result.
        - A write that failed after it may have reached JobNimbus (timeout, dropped connection, 5xx) is
          remembered as pending. A retry looks for the record first and posts again only if it isn't there.
        - A 4xx rejection saves nothing, so it isn't remembered and a corrected retry goes straight through.
        - With `look_first`, a write this process hasn't made yet still looks in JobNimbus for the record,
          within the last 10 minutes, so a repeat from another session or after a restart isn't added twice.
        """
        async with self._write_lock:
            previous = self._recent_writes.get(key)
            if isinstance(previous, WriteResult):
                return _as_duplicate(previous)
            if isinstance(previous, _PendingWrite):
                try:
                    existing = await find_existing(previous.started_at)
                except JobNimbusApiError as exc:
                    raise InputError(
                        "An earlier attempt at this exact write failed partway, so it may already be saved, and "
                        f"checking JobNimbus failed too: {exc.message} Open the job in JobNimbus and check "
                        "before you retry."
                    ) from exc
                if existing is not None:
                    self._recent_writes.put(key, existing)
                    return _as_duplicate(existing)
            elif look_first:
                existing = await find_existing(self.now() - timedelta(seconds=PENDING_LOOKBACK_SECONDS))
                if existing is not None:
                    self._recent_writes.put(key, existing)
                    return _as_duplicate(existing)

            started = self.now()
            try:
                response = await post()
            except JobNimbusApiError as exc:
                if exc.status is None or not 400 <= exc.status < 500:
                    self._recent_writes.put(key, _PendingWrite(started_at=started))
                raise
            except BaseException:
                self._recent_writes.put(key, _PendingWrite(started_at=started))
                raise
            result = build(response)
            self._recent_writes.put(key, result)
            return result

    async def _recent_on_job(self, resource: str, job_jnid: str, since: datetime) -> list[JSONObject]:
        """Records on a job created shortly before `since` or later, for confirming a pending write."""
        window_start = to_epoch(since) - PENDING_LOOKBACK_SECONDS
        page = await self._client.list_page(
            resource,
            filter=must([term("related.id", job_jnid), optional_range("date_created", gte=window_start, lte=None)]),
            size=50,
            sort_field="date_created",
            sort_direction="desc",
        )
        return page.items

    async def add_note(self, *, job: str, note: str, activity_type: str | None = None) -> WriteResult:
        self._require_writes("notes")
        text = note.strip()
        if not text:
            raise InputError("note is empty.")
        if len(text) > NOTE_MAX_CHARS:
            raise InputError(f"note is {len(text):,} characters; the limit is {NOTE_MAX_CHARS:,}.")
        schema, ctx = await self._context()
        self._check_actor(schema)
        kind = self.resolve_note_type(schema, activity_type)
        ref = await self._job_ref(job, ctx)
        suffix = self._settings.note_suffix
        body = f"{text}\n{suffix}" if suffix else text
        details = (("Type", kind.name), ("Text", _preview(body)))

        def build(response: Any, *, jnid: str | None = None, created_at: datetime | None = None) -> WriteResult:
            return WriteResult(
                kind="note",
                jnid=jnid if jnid is not None else _created_id(response),
                job=ref,
                created_at=created_at or self.now(),
                duplicate=False,
                details=details,
            )

        async def find_existing(since: datetime) -> WriteResult | None:
            wanted = _comparable(body)
            for record in await self._recent_on_job("activities", ref.id, since):
                if _comparable(str(record.get("note") or "")) == wanted:
                    created = from_epoch(record.get("date_created"), self._settings.timezone)
                    return build(None, jnid=str(record.get("jnid") or "") or None, created_at=created)
            return None

        return await self._guarded_write(
            write_key("note", ref.id, kind.name, text),
            post=lambda: self._client.post(
                "activities", {"note": body, "record_type_name": kind.name, "primary": {"id": ref.id}}
            ),
            build=build,
            find_existing=find_existing,
        )

    async def create_task(
        self,
        *,
        job: str,
        title: str,
        due: str,
        task_type: str | None = None,
        description: str | None = None,
        assignee: str = "me",
    ) -> WriteResult:
        self._require_writes("tasks")
        clean_title = _task_title(title)
        clean_description = _task_description(description)
        due_at = parse_when(due, self._settings.timezone, default_time=DEFAULT_TASK_TIME)
        schema, ctx = await self._context()
        self._check_actor(schema)
        kind = self.resolve_task_type(schema, task_type)
        user = schema.resolve_user(assignee, actor_email=self._settings.actor_email)
        ref = await self._job_ref(job, ctx)
        due_epoch = to_epoch(due_at)

        payload: dict[str, Any] = {
            "title": clean_title,
            "record_type_name": kind.name,
            "date_start": due_epoch,
            "date_end": due_epoch,
            "related": [{"id": ref.id}],
            "owners": [{"id": user.id}],
        }
        if kind.id is not None:
            payload["record_type"] = kind.id
        if clean_description:
            payload["description"] = clean_description
        details = (
            ("Title", clean_title),
            ("Due", format_local(due_at.astimezone(self._settings.timezone))),
            ("Assignee", user.name),
            ("Type", kind.name),
        )

        def build(response: Any, *, jnid: str | None = None, created_at: datetime | None = None) -> WriteResult:
            return WriteResult(
                kind="task",
                jnid=jnid if jnid is not None else _created_id(response),
                job=ref,
                created_at=created_at or self.now(),
                duplicate=False,
                details=details,
            )

        async def find_existing(since: datetime) -> WriteResult | None:
            wanted = _comparable(clean_title)
            for record in await self._recent_on_job("tasks", ref.id, since):
                same_due = due_epoch in (record.get("date_start"), record.get("date_end"))
                if same_due and _comparable(str(record.get("title") or "")) == wanted:
                    created = from_epoch(record.get("date_created"), self._settings.timezone)
                    return build(None, jnid=str(record.get("jnid") or "") or None, created_at=created)
            return None

        return await self._guarded_write(
            write_key("task", ref.id, kind.name, clean_title, due_epoch, user.id),
            post=lambda: self._client.post("tasks", payload),
            build=build,
            find_existing=find_existing,
        )

    # Writes that change a record -----------------------------------------------------------------------

    async def update_job_fields(
        self, *, job: str, values: Mapping[str, FieldValue], expected: Mapping[str, FieldValue] | None = None
    ) -> FieldUpdate:
        """Set custom fields on a job. See `_update_fields`."""
        return await self._update_fields("job", job, values, expected)

    async def update_contact_fields(
        self, *, contact: str, values: Mapping[str, FieldValue], expected: Mapping[str, FieldValue] | None = None
    ) -> FieldUpdate:
        """Set custom fields on a contact. See `_update_fields`."""
        return await self._update_fields("contact", contact, values, expected)

    async def _update_fields(
        self,
        object_type: Literal["job", "contact"],
        ref: str,
        values: Mapping[str, FieldValue],
        expected: Mapping[str, FieldValue] | None,
    ) -> FieldUpdate:
        """Write custom fields on one record, changing only what differs.

        The record is read first. `expected` is checked against it, then each field is compared with its current
        value, and only the differing ones are sent in one partial PUT. JobNimbus answers with the full record,
        which confirms what it kept. A field that already holds the value is never sent, so repeating a call
        changes nothing.
        """
        self._require_writes("fields")
        schema, ctx = await self._context()
        self._check_actor(schema)
        tz = self._settings.timezone
        planned = plan_values(schema, values, object_type, tz)
        wanted = plan_expected(schema, expected, object_type, tz) if expected else ()

        if object_type == "job":
            record = await self._resolve_job(ref)
            subject: JobSummary | ContactSummary = job_summary(record, ctx)
            resource, reader = "jobs", "jobnimbus_get_job"
        else:
            record = await self._client.get_record("contacts", validate_jnid(ref, label="contact jnid"))
            subject = contact_summary(record, ctx)
            resource, reader = "contacts", "jobnimbus_get_contact"
        if not subject.jnid:
            raise UnexpectedResponseError(f"JobNimbus returned {object_type} '{ref}' without a jnid.")

        stale = stale_fields(wanted, record, tz)
        if stale:
            raise InputError(stale_message(object_type, stale, reader))

        changed: list[tuple[PlannedField, Comparable]] = []
        unchanged: list[str] = []
        for item in planned:
            before = current_value(record, item.custom, tz)
            if same_value(before, item.value):
                unchanged.append(item.custom.title)
            else:
                changed.append((item, before))

        def outcome(
            changes: tuple[FieldChange, ...], *, written: bool, warnings: Sequence[str] = (), notes: Sequence[str] = ()
        ) -> FieldUpdate:
            return FieldUpdate(
                object_type=object_type,
                record_id=subject.jnid,
                record_name=subject.name,
                record_number=subject.number,
                changes=changes,
                unchanged=tuple(unchanged),
                written=written,
                warnings=tuple(warnings),
                notes=tuple(notes),
            )

        if not changed:
            return outcome((), written=False)

        warnings = [
            f"'{item.custom.title}' is hidden in JobNimbus's forms. It was updated anyway."
            for item, _ in changed
            if not item.custom.is_visible
        ]
        notes = [
            f"JobNimbus stores an empty number as 0, so clearing '{item.custom.title}' sets it to 0."
            for item, _ in changed
            if item.cleared and item.kind == "number"
        ]
        body = {item.custom.key: item.payload for item, _ in changed}
        answer = await self._client.put(record_path(resource, subject.jnid), body)
        changes, unkept = confirm_writes(changed, answer, tz)
        return outcome(changes, written=True, warnings=[*warnings, *unkept], notes=notes)

    async def change_job_status(self, *, job: str, status: str, expected_status: str | None = None) -> StatusChange:
        """Move a job to another status of its own workflow.

        The status must exist in the workflow the job is in (its `record_type_name`). A job already in that status
        is left alone. `expected_status` refuses the change when the job isn't in the status the caller saw.
        """
        self._require_writes("status")
        wanted = status.strip()
        if not wanted:
            raise InputError("status is empty.")
        schema, ctx = await self._context()
        self._check_actor(schema)
        summary = job_summary(await self._resolve_job(job), ctx)
        if not summary.jnid or not summary.workflow:
            raise UnexpectedResponseError(f"JobNimbus returned job '{job}' without a jnid or a workflow.")
        ref = RecordRef(id=summary.jnid, name=summary.name, number=summary.number, type="job")
        try:
            workflow = schema.workflow(summary.workflow, object_type="job")
        except InputError as exc:
            raise InputError(
                f"The job's workflow, '{summary.workflow}', isn't in the account settings this server has, so its "
                "statuses can't be checked. Reload them with jobnimbus_get_account_schema (refresh=true) and try again."
            ) from exc
        active = options_text(s.name for s in workflow.statuses if s.is_active)
        target = workflow.status(wanted)
        if target is None:
            raise InputError(
                f"'{status}' isn't a status of the '{workflow.name}' workflow, which is this job's own workflow. "
                f"Valid statuses: {active}."
            )
        current = summary.status
        if expected_status is not None and normalize_name(expected_status) != normalize_name(current or ""):
            raise InputError(
                f"Nothing was written: the job is in status '{current or 'none'}', not '{expected_status}' as you "
                "expected. Read the job again (jobnimbus_get_job), show the user the current status, and confirm "
                "before trying again."
            )
        skipped = not self._settings.run_automations
        if current is not None and normalize_name(current) == normalize_name(target.name):
            return StatusChange(
                job=ref,
                workflow=workflow.name,
                previous=current,
                current=current,
                written=False,
                status_changed_at=summary.status_changed_at,
                automations_skipped=skipped,
                warnings=(),
            )
        if not target.is_active:
            raise InputError(
                f"The status '{target.name}' is turned off in the '{workflow.name}' workflow. Valid statuses: {active}."
            )

        answer = await self._client.put(record_path("jobs", ref.id), {"status_name": target.name})
        warnings: list[str] = []
        now_in: str | None = target.name
        changed_at: datetime | None = None
        if isinstance(answer, Mapping) and answer:
            now_in = text_or_none(answer.get("status_name"))
            changed_at = from_epoch(answer.get(STATUS_CHANGE_FIELD), self._settings.timezone)
            if now_in is None or normalize_name(now_in) != normalize_name(target.name):
                warnings.append(
                    f"JobNimbus didn't keep the new status: the job is in '{now_in or 'no status'}', not "
                    f"'{target.name}'. Read the job again."
                )
        else:
            warnings.append("JobNimbus didn't send the updated job back, so the new status wasn't checked.")
        return StatusChange(
            job=ref,
            workflow=workflow.name,
            previous=current,
            current=now_in,
            written=True,
            status_changed_at=changed_at,
            automations_skipped=skipped,
            warnings=tuple(warnings),
        )

    async def update_task(
        self,
        *,
        task_id: str,
        completed: bool | None = None,
        due: str | None = None,
        title: str | None = None,
        description: str | None = None,
        assignee: str | None = None,
    ) -> TaskUpdate:
        """Change an existing task: completion, due date, title, description, or assignee.

        The task is read first, and only what differs is sent. A due date always sends `date_start` and
        `date_end` together (JobNimbus answers HTTP 500 when the start moves past the old end), keeping the task's
        length. An `assignee` replaces every current assignee. An empty `description` clears it.
        """
        self._require_writes("tasks")
        if completed is None and due is None and title is None and description is None and assignee is None:
            raise InputError("Nothing to change. Pass at least one of completed, due, title, description, or assignee.")
        jnid = validate_jnid(task_id, label="task jnid")
        new_title = _task_title(title) if title is not None else None
        new_description = _task_description(description) if description is not None else None
        tz = self._settings.timezone
        due_at = parse_when(due, tz, default_time=DEFAULT_TASK_TIME) if due is not None else None
        schema, ctx = await self._context()
        self._check_actor(schema)
        user = schema.resolve_user(assignee, actor_email=self._settings.actor_email) if assignee is not None else None
        try:
            record = await self._client.get_record("tasks", jnid)
        except NotFoundError as exc:
            raise InputError(f"No task has the jnid '{task_id}'. Find the task with jobnimbus_list_tasks.") from exc

        body, unchanged = _task_changes(
            record,
            completed=completed,
            due_start=to_epoch(due_at) if due_at is not None else None,
            title=new_title,
            description=new_description,
            assignee_id=user.id if user is not None else None,
        )

        before = _task_view(record, ctx)
        previous = ctx.user_names(record.get("owners"))
        related = related_refs(record)
        if not body:
            return TaskUpdate(
                jnid=jnid,
                title=before["Title"],
                related=related,
                changes=(),
                unchanged=tuple(unchanged),
                written=False,
                previous_assignees=previous,
                warnings=(),
            )

        intended = _task_view({**record, **body}, ctx)
        labels = [label for label in before if before[label] != intended[label]]
        answer = await self._client.put(record_path("tasks", jnid), body)
        warnings: list[str] = []
        shown = intended
        if isinstance(answer, Mapping) and answer:
            shown = _task_view(answer, ctx)
            warnings = [
                f"JobNimbus didn't keep the new {label.lower()}: it holds {shown[label]}, not {intended[label]}."
                for label in labels
                if shown[label] != intended[label]
            ]
        else:
            warnings.append("JobNimbus didn't send the updated task back, so the new values weren't checked.")
        return TaskUpdate(
            jnid=jnid,
            title=shown["Title"],
            related=related,
            changes=tuple(TaskChange(field=label, before=before[label], after=shown[label]) for label in labels),
            unchanged=tuple(unchanged),
            written=True,
            previous_assignees=previous,
            warnings=tuple(warnings),
        )

    async def upload_file(
        self,
        *,
        path: str,
        job: str | None = None,
        contact: str | None = None,
        file_type: str | None = None,
        description: str | None = None,
        is_private: bool = False,
    ) -> WriteResult:
        """Upload one local file to a job or contact.

        The file must sit inside an upload folder the user set up (see `load_upload`). A file with the same name on
        the same record in the last 10 minutes (and the same size, unless it is a photo) is returned instead of
        uploaded again.
        """
        self._require_writes("files")
        if bool(job) == bool(contact):
            raise InputError("Pass `job` (a jnid or job number) or `contact` (a jnid), and only one of them.")
        clean_description = (description or "").strip()
        if len(clean_description) > FILE_DESCRIPTION_MAX_CHARS:
            raise InputError(f"description is longer than {FILE_DESCRIPTION_MAX_CHARS:,} characters.")
        local = await asyncio.to_thread(load_upload, path, self._settings.upload_dirs, self._settings.max_file_bytes)
        schema, ctx = await self._context()
        self._check_actor(schema)
        kind = choose_file_type(schema, file_type, local)
        if job and not contact:
            ref = await self._job_ref(job, ctx)
        elif contact and not job:
            person = contact_summary(
                await self._client.get_record("contacts", validate_jnid(contact, label="contact jnid")), ctx
            )
            ref = RecordRef(id=person.jnid, name=person.name, number=person.number, type="contact")
        else:  # pragma: no cover - the check above has already ruled this out.
            raise InputError("Pass `job` or `contact`, and only one of them.")

        size = len(local.data)
        is_photo = local.is_image or normalize_name(kind.name) == "photo"
        details = [("Filename", local.filename), ("Type", kind.name), ("Size", format_size(size))]
        if is_private:
            details.append(("Private", "yes"))

        def build(
            response: Any,
            *,
            jnid: str | None = None,
            created_at: datetime | None = None,
            shown: Sequence[tuple[str, str]] = (),
        ) -> WriteResult:
            return WriteResult(
                kind="file",
                jnid=jnid if jnid is not None else _created_id(response),
                job=ref,
                created_at=created_at or self.now(),
                duplicate=False,
                details=tuple(shown or details),
            )

        async def find_existing(since: datetime) -> WriteResult | None:
            wanted = _comparable(local.filename)
            for record in await self._recent_on_job("files", ref.id, since):
                item = file_item(record, ctx)
                if _comparable(item.filename) != wanted:
                    continue
                # JobNimbus reports a wrong size for photos, so a photo is matched by its name alone.
                if not (is_photo or item.size_is_approximate) and item.size_bytes != size:
                    continue
                created = from_epoch(record.get("date_created"), self._settings.timezone)
                shown = [("Filename", item.filename), ("Type", item.type or kind.name), ("Size", format_size(size))]
                return build(None, jnid=item.jnid or None, created_at=created, shown=shown)
            return None

        async def post() -> Any:
            payload: dict[str, Any] = {
                "data": base64.b64encode(local.data).decode("ascii"),
                "filename": local.filename,
                "related": [ref.id],
                "type": kind.id,
                "subtype": ref.type,
                "is_private": is_private,
            }
            if clean_description:
                payload["description"] = clean_description
            timeout = max(self._settings.request_timeout, UPLOAD_MIN_TIMEOUT_SECONDS)
            return await self._client.post("files", payload, timeout_seconds=timeout)

        return await self._guarded_write(
            write_key("file", ref.id, local.filename, None if is_photo else size),
            post=post,
            build=build,
            find_existing=find_existing,
            look_first=True,
        )


def _task_title(title: str) -> str:
    """A task title with its spaces and line breaks collapsed. Raises InputError when it is empty or too long."""
    clean = " ".join(title.split())
    if not clean:
        raise InputError("title is empty.")
    if len(clean) > TASK_TITLE_MAX_CHARS:
        raise InputError(f"title is {len(clean)} characters; the limit is {TASK_TITLE_MAX_CHARS}.")
    return clean


def _task_description(description: str | None) -> str:
    """A task description, trimmed. Raises InputError when it is too long."""
    clean = (description or "").strip()
    if len(clean) > NOTE_MAX_CHARS:
        raise InputError(f"description is longer than {NOTE_MAX_CHARS:,} characters.")
    return clean


def _epoch(value: Any) -> int | None:
    """A JobNimbus timestamp as whole seconds, or None when it is missing or 0."""
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    return int(value)


def _task_changes(
    record: Mapping[str, Any],
    *,
    completed: bool | None,
    due_start: int | None,
    title: str | None,
    description: str | None,
    assignee_id: str | None,
) -> tuple[dict[str, Any], list[str]]:
    """The PUT body that turns `record` into the wanted task, and the names of wanted fields it already has.

    A new due date always carries both `date_start` and `date_end`: JobNimbus answers HTTP 500 when only the
    start moves past the old end. The task keeps its length (the old end minus the old start) when it had one,
    and otherwise ends when it starts.
    """
    body: dict[str, Any] = {}
    unchanged: list[str] = []

    def decide(name: str, wanted: object, current: object, **fields: Any) -> None:
        if wanted == current:
            unchanged.append(name)
        else:
            body.update(fields)

    if completed is not None:
        decide("Completed", completed, record.get("is_completed") is True, is_completed=completed)
    if due_start is not None:
        old_start, old_end = _epoch(record.get("date_start")), _epoch(record.get("date_end"))
        length = old_end - old_start if old_start is not None and old_end is not None else 0
        decide("Due", due_start, old_start, date_start=due_start, date_end=due_start + max(length, 0))
    if title is not None:
        decide("Title", title, " ".join(str(record.get("title") or "").split()), title=title)
    if description is not None:
        decide("Description", description, str(record.get("description") or "").strip(), description=description)
    if assignee_id is not None:
        owners = [str(o.get("id")) for o in record.get("owners") or [] if isinstance(o, Mapping) and o.get("id")]
        decide("Assignees", owners, [assignee_id], owners=[{"id": assignee_id}])
    return body, unchanged


def _task_view(record: Mapping[str, Any], ctx: RecordContext) -> dict[str, str]:
    """The task fields an update can change, as text, so a task before and after can be compared and shown."""
    return {
        "Completed": "yes" if record.get("is_completed") is True else "no",
        "Due": format_local(from_epoch(record.get("date_start"), ctx.tz)),
        "End": format_local(from_epoch(record.get("date_end"), ctx.tz)),
        "Title": " ".join(str(record.get("title") or "").split()),
        "Description": str(record.get("description") or "").strip() or "(empty)",
        "Assignees": ", ".join(ctx.user_names(record.get("owners"))) or "(none)",
    }


def _created_id(response: Any) -> str | None:
    """Pull the new record's ID out of a write response. The write already succeeded, so never raise."""
    if isinstance(response, dict):
        value = response.get("jnid") or response.get("id")
        return str(value) if value else None
    if response is not None:
        logger.warning(
            "JobNimbus saved a record but answered with a %s body; its ID is unknown.", type(response).__name__
        )
    return None


def _comparable(text: str) -> str:
    return " ".join(text.split()).casefold()


def _as_duplicate(previous: WriteResult) -> WriteResult:
    return WriteResult(
        kind=previous.kind,
        jnid=previous.jnid,
        job=previous.job,
        created_at=previous.created_at,
        duplicate=True,
        details=previous.details,
    )


def _preview(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def _history_field(schema: AccountSchema, field: str, changes: Sequence[ChangeEntry]) -> str:
    """The display name of the field a history request means.

    `status` means status changes. Otherwise the name or key is read as a custom field; a standard field such as
    `Description` isn't one, so a name that appears in this job's history is accepted as it is written there.

    Raises:
        InputError: The name is neither a custom field nor a field with a logged change on this job.
    """
    key = normalize_name(field)
    if key in {"status", "status_name"}:
        return STATUS_FIELD
    try:
        return schema.custom_field(field, "job").title
    except InputError as not_custom:
        seen = {normalize_name(c.field): c.field for c in changes if c.kind == "field" and c.field}
        if key in seen:
            return seen[key]
        raise InputError(
            f"{not_custom.message} Fields with a logged change on this job: "
            f"{options_text([STATUS_FIELD, *seen.values()])}."
        ) from not_custom


def _describe_range(label: str, after: str | None, before: str | None) -> str | None:
    if after and before:
        return f"{label} {after} to {before}"
    if after:
        return f"{label} on or after {after}"
    if before:
        return f"{label} on or before {before}"
    return None
