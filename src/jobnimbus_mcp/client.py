"""Async HTTP client for the JobNimbus Public API.

This is the only module that talks to JobNimbus. It owns authentication, the `actor` parameter, the `skip`
parameter on writes, retries, and the translation of HTTP failures into the exceptions in `errors.py`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from . import __version__
from .config import Settings
from .errors import (
    AuthenticationError,
    BadRequestError,
    InputError,
    JobNimbusApiError,
    NotFoundError,
    RateLimitError,
    ServerError,
    TransportError,
    UnexpectedResponseError,
)

logger = logging.getLogger(__name__)

JSONObject = dict[str, Any]
Filter = Mapping[str, Any]

MAX_PAGE_SIZE = 1000
"""Largest `size` JobNimbus accepts on list endpoints."""

MAX_SCAN_RECORDS = 10_000
"""Elasticsearch stops paging at `from + size = 10,000`, so scans stop there too."""

_LIST_KEYS = ("results", "activity", "activities", "files", "tasks", "jobs", "contacts", "users")
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
SKIP_AUTOMATIONS = "automation,notification"
"""Value of the `skip` query parameter that stops JobNimbus from running automations and sending notifications."""
_MAX_RETRY_DELAY_SECONDS = 30.0
_JNID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DOWNLOAD_HOST_SUFFIX = ".jobnimbus.com"
"""File downloads are served from `files.jobnimbus.com`. Any other host is refused, so a tampered redirect can't
make this server fetch from, or send a request to, a place JobNimbus doesn't run."""


@dataclass(frozen=True, slots=True)
class Page:
    """One page of a list endpoint.

    Attributes:
        total: Matching records according to JobNimbus `count`, or `len(items)` when it sent none.
        items: The records on this page.
        total_is_exact: False when `total` is only the page length.
    """

    total: int
    items: list[JSONObject]
    total_is_exact: bool


@dataclass(frozen=True, slots=True)
class Download:
    """A file fetched from JobNimbus' file server.

    Attributes:
        data: The whole file.
        content_type: The media type the server declared, lowercase and without parameters, or None.
        content_disposition: The raw `Content-Disposition` header, which carries the file name, or None.
    """

    data: bytes
    content_type: str | None
    content_disposition: str | None


def checked_download_url(location: str) -> httpx.URL:
    """Return `location` as a URL when it is an https address on jobnimbus.com, else raise.

    The address comes from a redirect, so it is treated as untrusted: it must be absolute, use https, carry no
    credentials, and name a host that ends in `.jobnimbus.com` (a look-alike such as `evil-jobnimbus.com` fails).

    Raises:
        UnexpectedResponseError: The address is not one this server will fetch.
    """
    try:
        parts = urlsplit(location)
        host = (parts.hostname or "").lower()
        has_credentials = parts.username is not None or parts.password is not None
    except ValueError:
        parts, host, has_credentials = None, "", False
    if parts is None or parts.scheme != "https" or has_credentials or not host.endswith(DOWNLOAD_HOST_SUFFIX):
        shown = host or "an unreadable address"
        raise UnexpectedResponseError(
            f"JobNimbus pointed the download at {shown}, which isn't an https jobnimbus.com address, "
            "so the file wasn't fetched."
        )
    return httpx.URL(location)


def validate_jnid(jnid: str, *, label: str = "ID") -> str:
    """Return `jnid` unchanged, or raise InputError when it can't be a JobNimbus ID.

    The check also keeps user input from changing the request path (for example `../account`).
    """
    value = jnid.strip()
    if not _JNID.fullmatch(value):
        raise InputError(
            f"{jnid!r} is not a valid JobNimbus {label}. A jnid contains only letters, digits, '-' and '_'."
        )
    return value


def record_path(resource: str, jnid: str) -> str:
    """Build `<resource>/<jnid>` with a validated, URL-quoted ID."""
    return f"{resource}/{quote(validate_jnid(jnid), safe='')}"


def parse_page(data: Any) -> Page:
    """Normalize the list response shapes JobNimbus uses.

    Jobs, contacts, and tasks return `{"count", "results"}`; activities return `{"count", "activity"}`;
    files return `{"count", "files"}`; users return `{"users"}`.
    """
    if isinstance(data, list):
        records = [item for item in data if isinstance(item, dict)]
        return Page(total=len(records), items=records, total_is_exact=False)
    if not isinstance(data, dict):
        raise UnexpectedResponseError("JobNimbus returned a list response in an unexpected format.")

    items: list[JSONObject] | None = None
    for key in _LIST_KEYS:
        value = data.get(key)
        if isinstance(value, list):
            items = [item for item in value if isinstance(item, dict)]
            break
    if items is None:
        # A bare record (it has its own jnid) comes before the "only list of objects" heuristic, because a
        # record's own list fields, such as `owners` or `related`, would otherwise be mistaken for results.
        if "jnid" in data:
            return Page(total=1, items=[data], total_is_exact=False)
        candidates = [v for v in data.values() if isinstance(v, list) and all(isinstance(i, dict) for i in v)]
        if len(candidates) != 1:
            raise UnexpectedResponseError("JobNimbus returned a list response without a list of records.")
        items = [item for item in candidates[0] if isinstance(item, dict)]

    count = data.get("count")
    if isinstance(count, int) and not isinstance(count, bool):
        return Page(total=count, items=items, total_is_exact=True)
    return Page(total=len(items), items=items, total_is_exact=False)


def _retry_after_seconds(header: str | None) -> float | None:
    if not header:
        return None
    try:
        return max(0.0, float(header))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _error_detail(response: httpx.Response) -> str:
    """Pull a short, human-readable reason out of an error response."""
    text = ""
    try:
        body = response.json()
    except ValueError:
        text = response.text
    else:
        if isinstance(body, dict):
            for key in ("message", "error", "error_description", "detail", "Message"):
                value = body.get(key)
                if isinstance(value, str) and value.strip():
                    text = value
                    break
        elif isinstance(body, str):
            text = body
    text = " ".join(text.split())
    return text[:300]


class JobNimbusClient:
    """Thin async wrapper over `httpx.AsyncClient` with JobNimbus conventions.

    Retries follow one rule: retry only when a repeat can't create a duplicate. `GET` requests retry
    on timeouts, connection failures, 429, and 5xx. `POST` and `PUT` requests retry only on connection failures
    (nothing was sent) and 429 (JobNimbus refused the request before acting on it).

    Every write (any method but GET) carries `skip=automation,notification` unless `settings.run_automations`
    is true, so a note or edit made through Claude doesn't fire the account's automations or notify customers.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = 3,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._actor = settings.actor_email
        self._run_automations = settings.run_automations
        self._timeout = settings.request_timeout
        self._transport = transport
        self._max_retries = max_retries
        self._sleep = sleep
        self._http = httpx.AsyncClient(
            base_url=settings.base_url.rstrip("/") + "/",
            headers={
                "Authorization": f"Bearer {settings.api_key}",
                "Accept": "application/json",
                "User-Agent": f"jobnimbus-mcp/{__version__}",
            },
            timeout=httpx.Timeout(settings.request_timeout, connect=min(10.0, settings.request_timeout)),
            transport=transport,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> JobNimbusClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    @property
    def actor_email(self) -> str | None:
        return self._actor

    async def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """Send a GET and return the decoded JSON body."""
        return await self._request("GET", path, params=params)

    async def post(
        self,
        path: str,
        body: Mapping[str, Any],
        params: Mapping[str, Any] | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Send a POST with a JSON body and return the decoded JSON body.

        `timeout_seconds` replaces the usual request timeout for this call, for a body that takes longer to send,
        such as a file.
        """
        return await self._request("POST", path, params=params, json_body=body, timeout_seconds=timeout_seconds)

    async def put(self, path: str, body: Mapping[str, Any], params: Mapping[str, Any] | None = None) -> Any:
        """Send a PUT with a partial JSON body and return the decoded JSON body (JobNimbus answers with the record).

        JobNimbus changes only the keys in `body`. Like a POST, it is not retried after a timeout or a 5xx, so a
        failed write is never repeated without the caller reading the record first.
        """
        return await self._request("PUT", path, params=params, json_body=body)

    async def get_record(self, resource: str, jnid: str) -> JSONObject:
        """Fetch one record, for example `get_record("jobs", jnid)`."""
        data = await self.get(record_path(resource, jnid))
        if not isinstance(data, dict):
            raise UnexpectedResponseError(f"JobNimbus returned an unexpected body for {resource}/{jnid}.")
        return data

    async def get_redirect(self, path: str) -> str:
        """GET `path` and return the address it redirects to, without following it.

        JobNimbus answers `GET files/<jnid>` with a 302 to a signed download link. The link is for another host,
        so this client never follows it (the API key must not travel there); `download` fetches it instead.
        Error statuses become the usual exceptions.

        Raises:
            UnexpectedResponseError: JobNimbus answered with data, or with a redirect that has no address.
        """
        response, relative_path = await self._send("GET", path)
        if response.status_code in _REDIRECT_STATUSES:
            location = str(response.headers.get("Location", "")).strip()
            if location:
                return location
            raise UnexpectedResponseError(f"JobNimbus redirected {relative_path} without saying where to.")
        self._decode(response, relative_path)
        raise UnexpectedResponseError(
            f"JobNimbus answered {relative_path} with data instead of a download link (HTTP {response.status_code})."
        )

    async def download(self, url: str, *, max_bytes: int) -> Download:
        """Fetch a signed download link from the file server and return the whole file.

        This uses its own HTTP client with no `Authorization` header: the link is signed, and the API key must
        never reach another host. Redirects are not followed. The body is streamed and the download stops as soon
        as it passes `max_bytes`.

        Raises:
            UnexpectedResponseError: `url` is not an https address on jobnimbus.com.
            InputError: The file is larger than `max_bytes`.
            JobNimbusApiError: The file server refused the link, or the connection failed.
        """
        target = checked_download_url(url)
        limit_mb = max_bytes / (1024 * 1024)
        too_large = InputError(
            f"The file is larger than the {limit_mb:g} MB limit, so it wasn't downloaded. "
            "To allow bigger files, raise JOBNIMBUS_MAX_FILE_MB in the server's settings."
        )
        timeout = httpx.Timeout(self._timeout, connect=min(10.0, self._timeout))
        headers = {"User-Agent": f"jobnimbus-mcp/{__version__}"}
        chunks: list[bytes] = []
        received = 0
        try:
            async with (
                httpx.AsyncClient(
                    timeout=timeout, transport=self._transport, headers=headers, follow_redirects=False
                ) as http,
                http.stream("GET", target) as response,
            ):
                status = response.status_code
                if status != 200:
                    raise JobNimbusApiError(
                        f"The file server answered HTTP {status} for the download. The link may have expired; "
                        "ask for the file again.",
                        status=status,
                    )
                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > max_bytes:
                    raise too_large
                async for chunk in response.aiter_bytes():
                    received += len(chunk)
                    if received > max_bytes:
                        raise too_large
                    chunks.append(chunk)
                media_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                disposition = response.headers.get("Content-Disposition")
        except httpx.HTTPError as exc:
            raise TransportError(
                f"Couldn't download the file from JobNimbus ({type(exc).__name__}). Try again in a minute."
            ) from exc
        return Download(data=b"".join(chunks), content_type=media_type or None, content_disposition=disposition)

    async def list_page(
        self,
        resource: str,
        *,
        filter: Filter | None = None,
        size: int = 25,
        offset: int = 0,
        sort_field: str | None = None,
        sort_direction: str | None = None,
        fields: Sequence[str] | None = None,
    ) -> Page:
        """Fetch one page from a list endpoint such as `jobs`, `tasks`, or `activities`."""
        if not 1 <= size <= MAX_PAGE_SIZE:
            raise ValueError(f"size must be between 1 and {MAX_PAGE_SIZE}")
        params: dict[str, Any] = {"size": size, "from": max(0, offset)}
        if filter:
            params["filter"] = json.dumps(filter, separators=(",", ":"))
        if sort_field:
            params["sort_field"] = sort_field
        if sort_direction:
            params["sort_direction"] = sort_direction
        if fields:
            params["fields"] = ",".join(fields)
        return parse_page(await self.get(resource, params))

    async def scan(
        self,
        resource: str,
        *,
        filter: Filter | None = None,
        fields: Sequence[str] | None = None,
        sort_field: str | None = None,
        sort_direction: str | None = None,
        max_records: int = MAX_SCAN_RECORDS,
    ) -> AsyncIterator[JSONObject]:
        """Yield records across pages until the results run out or `max_records` is reached.

        Offset paging can return a record twice when data changes mid-scan, so repeats (by jnid) are skipped.
        Pass a sort that new records don't disturb, such as `date_created` ascending, for a stable order.
        """
        offset = 0
        seen: set[str] = set()
        cap = min(max_records, MAX_SCAN_RECORDS)
        while offset < cap:
            size = min(MAX_PAGE_SIZE, cap - offset)
            page = await self.list_page(
                resource,
                filter=filter,
                size=size,
                offset=offset,
                sort_field=sort_field,
                sort_direction=sort_direction,
                fields=fields,
            )
            for item in page.items:
                jnid = item.get("jnid")
                if isinstance(jnid, str):
                    if jnid in seen:
                        continue
                    seen.add(jnid)
                yield item
            offset += len(page.items)
            if len(page.items) < size or (page.total_is_exact and offset >= page.total):
                return

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        response, relative_path = await self._send(
            method, path, params=params, json_body=json_body, timeout_seconds=timeout_seconds
        )
        return self._decode(response, relative_path, method)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> tuple[httpx.Response, str]:
        """Send one request with the retry rules, and return the final response with its relative path."""
        query = dict(params or {})
        if self._actor:
            query.setdefault("actor", self._actor)
        if method != "GET" and not self._run_automations:
            query.setdefault("skip", SKIP_AUTOMATIONS)
        relative_path = path.lstrip("/")
        override: dict[str, Any] = {}
        if timeout_seconds is not None:
            override["timeout"] = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
        attempt = 0
        while True:
            started = time.monotonic()
            try:
                response = await self._http.request(
                    method,
                    relative_path,
                    params=query,
                    json=dict(json_body) if json_body is not None else None,
                    **override,
                )
            except httpx.TransportError as exc:
                # Connect failures and pool timeouts happen before anything is sent, so a retry can't
                # duplicate a write. Any other transport failure might have reached JobNimbus.
                not_sent = isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout)
                if (method == "GET" or not_sent) and attempt < self._max_retries:
                    attempt += 1
                    await self._backoff(attempt, None)
                    continue
                raise TransportError(
                    self._transport_message(exc, method, not_sent=not_sent, attempts=attempt + 1)
                ) from exc
            except httpx.HTTPError as exc:
                raise TransportError(f"The request to JobNimbus failed ({type(exc).__name__}).") from exc

            elapsed_ms = (time.monotonic() - started) * 1000
            logger.debug("%s %s -> %s in %.0f ms", method, relative_path, response.status_code, elapsed_ms)

            retryable = response.status_code in _RETRY_STATUSES and (method == "GET" or response.status_code == 429)
            if retryable and attempt < self._max_retries:
                attempt += 1
                await self._backoff(attempt, response.headers.get("Retry-After"))
                continue
            return response, relative_path

    def _transport_message(self, exc: httpx.TransportError, method: str, *, not_sent: bool, attempts: int) -> str:
        if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
            message = "Couldn't connect to JobNimbus. Check this computer's internet connection."
        elif isinstance(exc, httpx.TimeoutException):
            tries = f" on any of {attempts} attempts" if attempts > 1 else ""
            message = f"JobNimbus didn't answer within {self._timeout:g} seconds{tries}."
        else:
            message = f"The connection to JobNimbus dropped ({type(exc).__name__})."
        if method != "GET" and not not_sent:
            return f"{message} The write may or may not have been saved. Check the job before you retry."
        return f"{message} Try again in a minute."

    async def _backoff(self, attempt: int, retry_after: str | None) -> None:
        delay = _retry_after_seconds(retry_after)
        if delay is None:
            delay = min(0.5 * 2 ** (attempt - 1), 8.0) + random.uniform(0, 0.25)
        await self._sleep(min(delay, _MAX_RETRY_DELAY_SECONDS))

    def _decode(self, response: httpx.Response, path: str, method: str = "GET") -> Any:
        status = response.status_code
        if 200 <= status < 300:
            if not response.content:
                return None
            try:
                return response.json()
            except ValueError as exc:
                raise UnexpectedResponseError(
                    f"JobNimbus returned a non-JSON body for {path} (HTTP {status})."
                ) from exc

        detail = _error_detail(response)
        suffix = f" JobNimbus said: {detail}" if detail else ""
        if status == 401:
            raise AuthenticationError(
                "JobNimbus rejected the API key (HTTP 401). Check JOBNIMBUS_API_KEY, or create a new key "
                "in JobNimbus settings.",
                status=status,
            )
        if status == 403:
            who = f" or the actor {self._actor}" if self._actor else ""
            raise AuthenticationError(
                f"JobNimbus refused access (HTTP 403). The API key's access profile{who} lacks permission "
                f"for {path}.{suffix}",
                status=status,
            )
        if status == 404:
            raise NotFoundError(
                f"JobNimbus found nothing at {path} (HTTP 404). Check the ID, or search for the record first.",
                status=status,
            )
        if status in (400, 422):
            raise BadRequestError(f"JobNimbus rejected the request to {path} (HTTP {status}).{suffix}", status=status)
        if status == 429:
            raise RateLimitError(
                "JobNimbus is rate limiting requests (HTTP 429). Wait a minute, then retry with fewer requests.",
                status=status,
            )
        if status >= 500:
            advice = (
                "The write may or may not have been saved. Check the job before you retry."
                if method != "GET"
                else "Try again in a minute."
            )
            raise ServerError(
                f"JobNimbus had a server error (HTTP {status}) on {path}. {advice}{suffix}", status=status
            )
        raise JobNimbusApiError(f"JobNimbus answered HTTP {status} for {path}.{suffix}", status=status)
