"""Account schema: workflows, statuses, task, activity and file types, custom fields, and users.

Tools validate names against this schema before they query or write, so a typo becomes a clear error
that lists the valid names instead of a silent empty result.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .client import JobNimbusClient
from .errors import AuthenticationError, InputError, JobNimbusApiError, UnexpectedResponseError
from .timeutil import Clock, utc_now

logger = logging.getLogger(__name__)

_MAX_LISTED_OPTIONS = 40


def normalize_name(value: str) -> str:
    """Case- and whitespace-insensitive key for comparing names."""
    return " ".join(value.split()).casefold()


def _first(item: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def _as_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


def options_text(names: Iterable[str]) -> str:
    """Render a quoted, sorted, de-duplicated list of names for error messages."""
    unique = sorted(dict.fromkeys(names), key=str.casefold)
    shown = unique[:_MAX_LISTED_OPTIONS]
    more = f", and {len(unique) - len(shown)} more" if len(unique) > len(shown) else ""
    return ", ".join(f"'{name}'" for name in shown) + more if shown else "none"


@dataclass(frozen=True, slots=True)
class Status:
    id: int | None
    name: str
    order: int
    is_active: bool
    is_closed: bool
    is_archived: bool
    is_lead: bool

    @property
    def is_open(self) -> bool:
        return self.is_active and not self.is_closed and not self.is_archived


@dataclass(frozen=True, slots=True)
class Workflow:
    id: int | None
    name: str
    object_type: str
    is_active: bool
    statuses: tuple[Status, ...]

    def status(self, name: str) -> Status | None:
        key = normalize_name(name)
        return next((s for s in self.statuses if normalize_name(s.name) == key), None)

    @property
    def open_statuses(self) -> tuple[Status, ...]:
        return tuple(s for s in self.statuses if s.is_open)


@dataclass(frozen=True, slots=True)
class NamedType:
    """A task type, activity type, file type, or lead source."""

    id: int | None
    name: str
    is_active: bool


@dataclass(frozen=True, slots=True)
class CustomField:
    """One custom field definition from the account settings.

    `type` is JobNimbus's own: `string`, `long`, `double`, `boolean`, or `date`. A dropdown is a `string` field
    whose `options` list the allowed values.
    """

    title: str
    field: str | None
    type: str | None
    object_type: str | None
    options: tuple[str, ...] = ()
    is_dropdown: bool = False
    is_required: bool = False
    is_visible: bool = True
    is_currency: bool = False

    @property
    def key(self) -> str:
        """The name to filter and read by: the system key (`cf_string_15`), else the display name."""
        return self.field or self.title

    def match_option(self, text: str) -> str | None:
        """The dropdown option `text` names, ignoring case and extra spaces, or None when it names none."""
        wanted = normalize_name(text)
        return next((option for option in self.options if normalize_name(option) == wanted), None)


@dataclass(frozen=True, slots=True)
class User:
    id: str
    first_name: str
    last_name: str
    email: str | None
    is_active: bool

    @property
    def name(self) -> str:
        full = f"{self.first_name} {self.last_name}".strip()
        return full or self.email or self.id


def _parse_status(item: Mapping[str, Any], position: int) -> Status | None:
    name = _first(item, ("name", "Name", "status_name"))
    if not isinstance(name, str) or not name.strip():
        return None
    order = _as_int(_first(item, ("order", "Order")))
    return Status(
        id=_as_int(_first(item, ("id", "Id", "status_id"))),
        name=name.strip(),
        order=order if order is not None else position,
        is_active=_as_bool(_first(item, ("is_active", "IsActive")), True),
        is_closed=_as_bool(_first(item, ("is_closed", "IsClosed")), False),
        is_archived=_as_bool(_first(item, ("is_archived", "IsArchived")), False),
        is_lead=_as_bool(_first(item, ("is_lead", "IsLead")), False),
    )


def _parse_workflow(item: Mapping[str, Any]) -> Workflow | None:
    name = _first(item, ("name", "Name"))
    if not isinstance(name, str) or not name.strip():
        return None
    raw_statuses = _first(item, ("status", "statuses", "Status"))
    statuses: list[Status] = []
    if isinstance(raw_statuses, list):
        for position, raw in enumerate(raw_statuses):
            if isinstance(raw, Mapping) and (status := _parse_status(raw, position)) is not None:
                statuses.append(status)
    statuses.sort(key=lambda s: s.order)
    object_type = _first(item, ("object_type", "ObjectType", "type"))
    return Workflow(
        id=_as_int(_first(item, ("id", "Id"))),
        name=name.strip(),
        object_type=str(object_type).strip().lower() if object_type else "job",
        is_active=_as_bool(_first(item, ("is_active", "IsActive")), True),
        statuses=tuple(statuses),
    )


def _parse_named_types(raw: Any, id_keys: Sequence[str], name_keys: Sequence[str]) -> tuple[NamedType, ...]:
    if not isinstance(raw, list):
        return ()
    parsed: list[NamedType] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = _first(item, name_keys)
        if not isinstance(name, str) or not name.strip():
            continue
        parsed.append(
            NamedType(
                id=_as_int(_first(item, id_keys)),
                name=name.strip(),
                is_active=_as_bool(_first(item, ("IsActive", "is_active")), True),
            )
        )
    return tuple(parsed)


def _parse_options(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(dict.fromkeys(str(o).strip() for o in raw if isinstance(o, str | int | float) and str(o).strip()))


def _object_type_of(settings_key: str) -> str | None:
    """`custom_fields_job` -> `job`, `custom_fields_workorder` -> `workorder`, `customFields` -> None."""
    lowered = settings_key.lower().replace("_", "")
    if "customfield" in lowered:
        suffix = lowered.split("customfield", 1)[1].removeprefix("s")
        return suffix or None
    return "job" if "job" in lowered else "contact" if "contact" in lowered else None


def _parse_custom_fields(settings: Mapping[str, Any]) -> tuple[CustomField, ...]:
    """Collect custom field definitions from whichever key the account settings use."""
    found: list[CustomField] = []

    def collect(items: Any, object_type: str | None) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            title = _first(item, ("title", "Title", "name", "Name", "label"))
            if not isinstance(title, str) or not title.strip():
                continue
            field = _first(item, ("field", "Field", "field_name", "key"))
            kind = _first(item, ("type", "Type", "data_type"))
            obj = _first(item, ("object_type", "ObjectType", "record_type")) or object_type
            options = _parse_options(item.get("options"))
            dropdown_flag = item.get("is_ddn")
            found.append(
                CustomField(
                    title=title.strip(),
                    field=str(field) if field is not None else None,
                    type=str(kind) if kind is not None else None,
                    object_type=str(obj).lower() if obj is not None else None,
                    options=options,
                    is_dropdown=dropdown_flag if isinstance(dropdown_flag, bool) else bool(options),
                    is_required=_as_bool(item.get("is_required"), False),
                    is_visible=_as_bool(item.get("visible"), True),
                    is_currency=_as_bool(item.get("is_currency"), False),
                )
            )

    for key, value in settings.items():
        lowered = key.lower().replace("_", "")
        if "customfield" not in lowered and lowered not in {"fields", "jobfields", "contactfields"}:
            continue
        if isinstance(value, list):
            collect(value, _object_type_of(key))
        elif isinstance(value, Mapping):
            for sub_key, sub_value in value.items():
                collect(sub_value, str(sub_key).lower())
    return tuple(found)


def _parse_users(data: Any) -> tuple[User, ...]:
    raw = data.get("users") if isinstance(data, Mapping) else data
    if not isinstance(raw, list):
        raise UnexpectedResponseError("JobNimbus returned account/users in an unexpected format.")
    users: list[User] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        user_id = _first(item, ("id", "jnid", "Id"))
        if user_id is None:
            continue
        email = _first(item, ("email", "Email"))
        users.append(
            User(
                id=str(user_id),
                first_name=str(_first(item, ("first_name", "FirstName")) or "").strip(),
                last_name=str(_first(item, ("last_name", "LastName")) or "").strip(),
                email=str(email).strip().lower() if email else None,
                is_active=_as_bool(_first(item, ("is_active", "IsActive")), True),
            )
        )
    return tuple(users)


@dataclass(frozen=True, slots=True)
class AccountSchema:
    workflows: tuple[Workflow, ...]
    task_types: tuple[NamedType, ...]
    activity_types: tuple[NamedType, ...]
    file_types: tuple[NamedType, ...]
    sources: tuple[NamedType, ...]
    custom_fields: tuple[CustomField, ...]
    users: tuple[User, ...]
    fetched_at: datetime

    @classmethod
    def from_api(cls, settings: Any, users: Any, *, fetched_at: datetime) -> AccountSchema:
        if not isinstance(settings, Mapping):
            raise UnexpectedResponseError("JobNimbus returned account/settings in an unexpected format.")
        workflows = tuple(
            wf
            for item in settings.get("workflows") or []
            if isinstance(item, Mapping) and (wf := _parse_workflow(item)) is not None
        )
        return cls(
            workflows=workflows,
            task_types=_parse_named_types(
                _first(settings, ("taskTypes", "task_types")), ("TaskTypeId", "id"), ("TypeName", "name")
            ),
            activity_types=_parse_named_types(
                _first(settings, ("activityTypes", "activity_types")),
                ("ActivityTypeId", "id"),
                ("TypeName", "name"),
            ),
            file_types=_parse_named_types(
                _first(settings, ("fileTypes", "file_types")), ("FileTypeId", "id"), ("TypeName", "name")
            ),
            sources=_parse_named_types(
                _first(settings, ("sources", "leadSources")), ("JobSourceId", "id"), ("SourceName", "name")
            ),
            custom_fields=_parse_custom_fields(settings),
            users=_parse_users(users),
            fetched_at=fetched_at,
        )

    # Workflows and statuses -------------------------------------------------------------------------

    def workflows_for(self, object_type: str) -> tuple[Workflow, ...]:
        return tuple(wf for wf in self.workflows if wf.object_type == object_type and wf.is_active)

    def workflow(self, name: str, *, object_type: str = "job") -> Workflow:
        key = normalize_name(name)
        candidates = self.workflows_for(object_type) or tuple(
            wf for wf in self.workflows if wf.object_type == object_type
        )
        for wf in candidates:
            if normalize_name(wf.name) == key:
                return wf
        raise InputError(
            f"There is no {object_type} workflow named '{name}'. Valid {object_type} workflows: "
            f"{options_text(wf.name for wf in candidates)}."
        )

    def status_name(self, status_id: object, *, prefer: str | None = None) -> str | None:
        """The current name of the job status with this ID, or None when no workflow has it.

        Activity notes keep the status names from the day of the change, so history reads them through the ID.
        `status_id` may be an int or digits as text. With `prefer`, that workflow is searched first.
        """
        wanted = _as_int(status_id)
        if wanted is None:
            return None
        first = normalize_name(prefer) if prefer else None
        ordered = sorted(
            (wf for wf in self.workflows if wf.object_type == "job"),
            key=lambda wf: normalize_name(wf.name) != first,
        )
        return next((s.name for wf in ordered for s in wf.statuses if s.id == wanted), None)

    def resolve_statuses(self, names: Sequence[str], workflows: Sequence[Workflow]) -> list[str]:
        """Return canonical status names, or raise InputError listing the valid ones."""
        resolved: list[str] = []
        valid = [s for wf in workflows for s in wf.statuses]
        for name in names:
            key = normalize_name(name)
            match = next((s.name for s in valid if normalize_name(s.name) == key), None)
            if match is None:
                scope = " or ".join(f"'{wf.name}'" for wf in workflows) or "this account"
                raise InputError(
                    f"Status '{name}' doesn't exist in {scope}. Valid statuses: {options_text(s.name for s in valid)}."
                )
            if match not in resolved:
                resolved.append(match)
        return resolved

    # Types --------------------------------------------------------------------------------------------

    @staticmethod
    def _named(options: Sequence[NamedType], name: str, label: str) -> NamedType:
        key = normalize_name(name)
        active = [o for o in options if o.is_active]
        for option in active or options:
            if normalize_name(option.name) == key:
                return option
        raise InputError(f"There is no {label} named '{name}'. Valid {label}s: {options_text(o.name for o in active)}.")

    def task_type(self, name: str) -> NamedType:
        return self._named(self.task_types, name, "task type")

    def activity_type(self, name: str) -> NamedType:
        return self._named(self.activity_types, name, "activity type")

    def file_type(self, name: str) -> NamedType:
        return self._named(self.file_types, name, "file type")

    # Custom fields ------------------------------------------------------------------------------------

    def custom_fields_for(self, object_type: str) -> tuple[CustomField, ...]:
        """Every custom field defined for `object_type` (`job` or `contact`), in account order."""
        return tuple(cf for cf in self.custom_fields if cf.object_type == object_type)

    def custom_field(self, name_or_key: str, object_type: str) -> CustomField:
        """Find a custom field by system key (`cf_string_15`, exact) or display name (case- and space-insensitive).

        Raises:
            InputError: No field matches, or several fields share the display name. The message lists near
                matches, or the field names of that object type.
        """
        candidates = self.custom_fields_for(object_type)
        text = name_or_key.strip()
        by_key = [cf for cf in candidates if cf.field is not None and cf.field == text]
        if by_key:
            return by_key[0]
        key = normalize_name(text)
        by_title = [cf for cf in candidates if normalize_name(cf.title) == key]
        if len(by_title) == 1:
            return by_title[0]
        if by_title:
            keys = ", ".join(f"'{cf.key}'" for cf in by_title)
            raise InputError(
                f"Several {object_type} custom fields are named '{name_or_key}'. Use one of the keys: {keys}."
            )
        titles = {normalize_name(cf.title): cf.title for cf in candidates}
        near = [title for name, title in titles.items() if key and key in name]
        near += [
            titles[name]
            for name in difflib.get_close_matches(key, list(titles), n=5, cutoff=0.6)
            if titles[name] not in near
        ]
        if near:
            hint = f" Did you mean: {options_text(near)}?"
        else:
            hint = f" {object_type.capitalize()} custom fields: {options_text(titles.values())}."
        raise InputError(f"There is no {object_type} custom field '{name_or_key}'.{hint}")

    # Users --------------------------------------------------------------------------------------------

    def user_name(self, user_id: str | None) -> str | None:
        if not user_id:
            return None
        return next((u.name for u in self.users if u.id == user_id), None)

    def resolve_user(self, ref: str, *, actor_email: str | None) -> User:
        """Find a user by `me`, email, ID, or name.

        Raises:
            InputError: No user matches, several users match, or `me` is used without an actor.
        """
        text = ref.strip()
        key = normalize_name(text)
        if key == "me":
            if not actor_email:
                raise InputError(
                    "'me' needs JOBNIMBUS_ACTOR_EMAIL, your JobNimbus login email: run "
                    "`uvx jobnimbus-mcp-server configure --actor-email EMAIL`. "
                    "Or pass a user's name or email instead."
                )
            match = next((u for u in self.users if u.email == actor_email.lower()), None)
            if match is None:
                raise InputError(
                    f"JOBNIMBUS_ACTOR_EMAIL ({actor_email}) doesn't match any JobNimbus user. "
                    "Fix it with `uvx jobnimbus-mcp-server configure --actor-email EMAIL`, "
                    "or pass a user's name instead of 'me'."
                )
            return match
        if "@" in text:
            match = next((u for u in self.users if u.email == key), None)
            if match is not None:
                return match
        by_id = next((u for u in self.users if u.id == text), None)
        if by_id is not None:
            return by_id
        exact = [u for u in self.users if normalize_name(u.name) == key]
        if len(exact) == 1:
            return exact[0]
        partial = exact or [u for u in self.users if key in normalize_name(u.name)]
        active_partial = [u for u in partial if u.is_active] or partial
        if len(active_partial) == 1:
            return active_partial[0]
        if active_partial:
            raise InputError(
                f"'{ref}' matches several users: {options_text(u.name for u in active_partial)}. "
                "Pass a full name or an email."
            )
        raise InputError(
            f"No JobNimbus user matches '{ref}'. Active users: "
            f"{options_text(u.name for u in self.users if u.is_active)}."
        )


class SchemaCache:
    """Loads the account schema once and refreshes it after `ttl_seconds`."""

    def __init__(self, client: JobNimbusClient, *, ttl_seconds: float, clock: Clock = utc_now) -> None:
        self._client = client
        self._ttl = ttl_seconds
        self._clock = clock
        self._lock = asyncio.Lock()
        self._schema: AccountSchema | None = None

    async def get(self, *, refresh: bool = False) -> AccountSchema:
        """Return the schema, reloading it once it's older than the TTL.

        When a reload fails for any reason other than a rejected key, the last good schema is served, so a
        brief JobNimbus outage doesn't break tools that only need names.
        """
        async with self._lock:
            now = self._clock()
            cached = self._schema
            if not refresh and cached is not None and (now - cached.fetched_at).total_seconds() < self._ttl:
                return cached
            try:
                settings, users = await asyncio.gather(
                    self._client.get("account/settings"), self._client.get("account/users")
                )
            except AuthenticationError:
                raise
            except JobNimbusApiError as exc:
                if cached is None:
                    raise
                logger.warning("Couldn't refresh the JobNimbus account schema; using the cached copy: %s", exc.message)
                return cached
            self._schema = AccountSchema.from_api(settings, users, fetched_at=now)
            return self._schema
