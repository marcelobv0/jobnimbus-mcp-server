"""`jobnimbus-mcp-server check`: a live smoke test against your JobNimbus account.

It checks the API key, the actor, the settings, the read tools, and the MCP layer. With
`--write-test <job jnid>` it also adds one note and one task to that job, so you can confirm writes before
you turn them on with `configure --writes notes,tasks`. It never downloads a file.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Literal, TypeVar

from mcp.client import Client

from .client import JobNimbusClient
from .config import LEGACY_WRITE_KINDS, WRITE_KINDS, Settings
from .errors import AuthenticationError, JobNimbusMcpError
from .filters import CustomFilter
from .schema import AccountSchema, SchemaCache
from .server import create_server
from .service import JobNimbusService
from .tools import TOOL_NAMES

T = TypeVar("T")
Outcome = Literal["PASS", "WARN", "FAIL", "SKIP"]


@dataclass(frozen=True, slots=True)
class StepResult:
    outcome: Outcome
    name: str
    detail: str


class Checker:
    def __init__(self, emit: Callable[[str], None]) -> None:
        self.results: list[StepResult] = []
        self._emit = emit

    def record(self, outcome: Outcome, name: str, detail: str) -> None:
        self.results.append(StepResult(outcome, name, detail))
        self._emit(f"{outcome:<4}  {name}: {detail}")

    async def run(self, name: str, call: Awaitable[T], describe: Callable[[T], str]) -> T | None:
        try:
            value = await call
        except JobNimbusMcpError as exc:
            self.record("FAIL", name, exc.message)
            return None
        self.record("PASS", name, describe(value))
        return value

    @property
    def failed(self) -> bool:
        return any(r.outcome == "FAIL" for r in self.results)


def _check_settings(checker: Checker, schema: AccountSchema, service: JobNimbusService, settings: Settings) -> None:
    jobs, contacts = len(schema.custom_fields_for("job")), len(schema.custom_fields_for("contact"))
    checker.record("PASS", "custom fields", f"{jobs} job and {contacts} contact custom fields defined.")

    if settings.default_workflow:
        try:
            workflow = schema.workflow(settings.default_workflow)
            checker.record("PASS", "default workflow", f"'{workflow.name}' has {len(workflow.statuses)} statuses.")
        except JobNimbusMcpError as exc:
            checker.record("FAIL", "default workflow", exc.message)
    elif _has_implied_workflow(schema):
        checker.record("PASS", "default workflow", f"'{schema.workflows_for('job')[0].name}' is the only job workflow.")
    else:
        checker.record(
            "WARN",
            "default workflow",
            "Not set. Stale-job and count tools will need `workflow`, or run "
            "`uvx jobnimbus-mcp-server configure --default-workflow NAME`.",
        )

    for label, resolve in (
        ("note type", service.resolve_note_type),
        ("task type", service.resolve_task_type),
    ):
        try:
            checker.record("PASS", label, resolve(schema).name)
        except JobNimbusMcpError as exc:
            checker.record("FAIL", label, exc.message)


def _check_file_folders(checker: Checker, settings: Settings) -> None:
    """Warn about file settings that would make `files` writes refuse, or that point at nothing."""
    if "files" in settings.write_kinds and not settings.upload_dirs:
        checker.record(
            "WARN",
            "upload folders",
            "File uploads are on but no folder is allowed, so every upload is refused. Run "
            "`uvx jobnimbus-mcp-server configure --upload-dir PATH`.",
        )
    for folder in settings.upload_dirs:
        if not folder.is_dir():
            checker.record("WARN", "upload folders", f"{folder} doesn't exist or isn't a folder.")


def _first_word(name: str) -> str | None:
    """A word of at least three characters from `name`, or None."""
    return next((word for word in name.split() if len(word) >= 3), None)


async def _check_custom_field_search(checker: Checker, service: JobNimbusService, schema: AccountSchema) -> None:
    """Filter jobs on one custom field and show it, which exercises the custom-field filter and display paths."""
    field = next(
        (cf for cf in schema.custom_fields_for("job") if cf.type != "boolean" and cf.is_visible),
        None,
    )
    if field is None:
        checker.record("SKIP", "custom field search", "No visible job custom field to search on.")
        return
    await checker.run(
        "custom field search",
        service.search_jobs(
            custom_filters=[CustomFilter(field=field.title, op="is_set")], fields=[field.title], limit=3
        ),
        lambda r: f"{r.total:,} jobs have '{field.title}' set; showing {len(r.items)}.",
    )


def _has_implied_workflow(schema: AccountSchema) -> bool:
    return len(schema.workflows_for("job")) == 1


async def _check_reads(checker: Checker, service: JobNimbusService, schema: AccountSchema) -> None:
    jobs = await checker.run(
        "search jobs", service.search_jobs(limit=3), lambda r: f"{r.total:,} jobs; showing {len(r.items)}."
    )
    if jobs and jobs.items:
        dossier = await checker.run(
            "get job",
            service.get_job(jobs.items[0].jnid, include=("contact", "notes", "tasks", "files")),
            lambda d: f"'{d.job.summary.name}' loaded with {len(d.job.fields)} custom fields that have a value.",
        )
        if dossier is not None:
            for warning in dossier.warnings:
                checker.record("WARN", "get job", warning)
        await checker.run(
            "list files",
            service.list_files(job=jobs.items[0].jnid, limit=3),
            lambda r: f"{r.files.total:,} files on '{r.subject.name}'; showing {len(r.files.items)}.",
        )
        await checker.run(
            "job history",
            service.get_job_history(jobs.items[0].jnid, limit=3),
            lambda r: f"{r.changes.total:,} logged changes on '{r.job.name}'; showing {len(r.changes.items)}.",
        )

    await _check_custom_field_search(checker, service, schema)

    contacts = await checker.run(
        "search contacts", service.search_contacts(limit=3), lambda r: f"{r.total:,} contacts."
    )
    if contacts and contacts.items:
        await checker.run(
            "get contact",
            service.get_contact(contacts.items[0].jnid),
            lambda d: f"'{d.contact.summary.name}' with {len(d.jobs.items) if d.jobs else 0} jobs.",
        )
        word = _first_word(contacts.items[0].name)
        if word:
            # Name search runs in JobNimbus as a wildcard filter, so it needs its own live check.
            await checker.run(
                "contact name search",
                service.search_contacts(text=word, limit=3),
                lambda r: f"{r.total:,} contacts match '{word}'.",
            )

    assignee = "me" if service.settings.actor_email else "anyone"
    await checker.run(
        "list tasks",
        service.list_tasks(assignee=assignee, limit=3),
        lambda r: f"{r.total:,} open tasks ({assignee}).",
    )
    await checker.run("list activities", service.list_activities(limit=3), lambda r: f"{r.total:,} activities.")

    if service.settings.default_workflow or _has_implied_workflow(schema):
        await checker.run(
            "stale jobs",
            service.list_stale_jobs(limit=3),
            lambda r: f"{r.jobs.total:,} jobs unchanged for {r.days}+ days in {', '.join(r.statuses)}.",
        )
        await checker.run(
            "count by status",
            service.count_jobs_by_status(),
            lambda r: f"{r.total:,} jobs in '{r.workflow}'.",
        )
    else:
        checker.record(
            "SKIP",
            "stale jobs and counts",
            "Set a default workflow (`uvx jobnimbus-mcp-server configure --default-workflow NAME`) to test them.",
        )


async def _check_mcp_layer(checker: Checker, settings: Settings) -> None:
    server = create_server(settings, verify_on_start=False)
    try:
        async with Client(server) as mcp_client:
            listed = {tool.name for tool in (await mcp_client.list_tools()).tools}
            missing = sorted(set(TOOL_NAMES) - listed)
            if missing:
                checker.record("FAIL", "MCP tools", f"Missing: {', '.join(missing)}")
                return
            result = await mcp_client.call_tool("jobnimbus_get_account_schema", {"section": "workflows"})
            if result.is_error:
                checker.record("FAIL", "MCP call", "jobnimbus_get_account_schema returned an error.")
            else:
                checker.record("PASS", "MCP layer", f"{len(listed)} tools registered; a tool call round-trips.")
    except Exception as exc:
        checker.record("FAIL", "MCP layer", f"{type(exc).__name__}: {exc}")


async def _check_writes(checker: Checker, service: JobNimbusService, job_jnid: str) -> None:
    note = await checker.run(
        "add note",
        service.add_note(job=job_jnid, note="Smoke test from jobnimbus-mcp-server. Safe to delete."),
        lambda r: f"note {r.jnid or '(no id returned)'} on '{r.job.name}'.",
    )
    due = (service.now() + timedelta(days=1)).date().isoformat()
    task = await checker.run(
        "create task",
        service.create_task(job=job_jnid, title="Smoke test task from jobnimbus-mcp-server - safe to delete", due=due),
        lambda r: f"task {r.jnid or '(no id returned)'} due {due} on '{r.job.name}'.",
    )
    if note is not None and task is not None:
        checker.record("PASS", "writes", "Open the job in JobNimbus, confirm both items, then delete them.")


async def run_check(
    settings: Settings, *, write_test_job: str | None = None, emit: Callable[[str], None] = print
) -> bool:
    """Run every check and print one line per step. Returns True when nothing failed."""
    checker = Checker(emit)
    emit(f"Checking jobnimbus-mcp-server against {settings.base_url}")
    write_settings = (
        replace(settings, write_kinds=settings.write_kinds | LEGACY_WRITE_KINDS) if write_test_job else settings
    )
    async with JobNimbusClient(write_settings) as client:
        cache = SchemaCache(client, ttl_seconds=settings.schema_cache_ttl)
        service = JobNimbusService(client, write_settings, cache)
        try:
            schema = await cache.get()
        except AuthenticationError as exc:
            checker.record("FAIL", "API key", exc.message)
            emit("\nThe API key didn't work, so the other checks didn't run. Fix the key, then run the check again.")
            return False
        except JobNimbusMcpError as exc:
            checker.record("FAIL", "connection", exc.message)
            emit("\nCouldn't reach JobNimbus, so the other checks didn't run. Fix the connection, then try again.")
            return False
        checker.record("PASS", "API key", f"accepted; {len(schema.workflows)} workflows, {len(schema.users)} users.")

        if settings.actor_email:
            try:
                user = schema.resolve_user("me", actor_email=settings.actor_email)
                checker.record("PASS", "actor", f"{settings.actor_email} is {user.name}.")
            except JobNimbusMcpError as exc:
                checker.record("FAIL", "actor", exc.message)
        else:
            checker.record("WARN", "actor", "JOBNIMBUS_ACTOR_EMAIL isn't set; writes won't show your name.")

        _check_settings(checker, schema, service, settings)
        _check_file_folders(checker, settings)
        await _check_reads(checker, service, schema)
        await _check_mcp_layer(checker, settings)
        if write_test_job:
            await _check_writes(checker, service, write_test_job)

    emit("")
    if checker.failed:
        emit("Some checks failed. Fix the FAIL lines above, then run the check again.")
        return False
    if write_test_job and not settings.write_kinds >= LEGACY_WRITE_KINDS:
        wanted = ",".join(kind for kind in WRITE_KINDS if kind in settings.write_kinds | LEGACY_WRITE_KINDS)
        emit("All checks passed, including writes. To turn them on for Claude, run")
        emit(f"uvx jobnimbus-mcp-server configure --writes {wanted}")
        emit("then restart Claude Desktop or reconnect the server (/mcp in Claude Code).")
    elif not write_test_job:
        emit("All read checks passed. To test writes, run: uvx jobnimbus-mcp-server check --write-test <test job jnid>")
    else:
        emit("All checks passed.")
    return True
