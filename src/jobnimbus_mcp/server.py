"""Build the MCP server: settings in, a ready `MCPServer` out."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx
from mcp.server.mcpserver import MCPServer

from . import __version__
from .client import JobNimbusClient
from .config import Settings
from .errors import AuthenticationError, JobNimbusApiError
from .schema import SchemaCache
from .service import JobNimbusService
from .timeutil import Clock, utc_now
from .tools import AppState, build_instructions, register_tools

logger = logging.getLogger(__name__)


STARTUP_CHECK_SECONDS = 8.0
"""Longest the startup check may delay Claude's connection. Claude waits for the server to finish starting."""


async def _verify_connection(schemas: SchemaCache) -> None:
    """Load the account schema once at startup and log the outcome.

    It never stops the server: with a bad key or no network, the server still starts, and each tool call
    returns the actionable error in the chat, where you'll see it.
    """
    try:
        schema = await asyncio.wait_for(schemas.get(), timeout=STARTUP_CHECK_SECONDS)
    except TimeoutError:
        logger.warning(
            "JobNimbus didn't answer within %.0f seconds at startup; tools will retry.", STARTUP_CHECK_SECONDS
        )
    except AuthenticationError as exc:
        logger.error("JobNimbus rejected the API key at startup: %s", exc.message)
    except JobNimbusApiError as exc:
        logger.warning("Couldn't reach JobNimbus at startup; tools will retry: %s", exc.message)
    else:
        logger.info("Connected to JobNimbus: %d workflows, %d users.", len(schema.workflows), len(schema.users))


def quiet_http_logging() -> None:
    """httpx logs every request URL at INFO, query strings included (search terms, the actor email)."""
    for name in ("httpx", "httpcore"):
        http_logger = logging.getLogger(name)
        if http_logger.level == logging.NOTSET or http_logger.level < logging.WARNING:
            http_logger.setLevel(logging.WARNING)


def create_server(
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock = utc_now,
    verify_on_start: bool = True,
    client_factory: Callable[[Settings], JobNimbusClient] | None = None,
) -> MCPServer[AppState]:
    """Create the server.

    Args:
        settings: Validated settings from `load_settings`.
        transport: Optional httpx transport. Tests pass a mock.
        clock: Current-time source. Tests pass a fixed clock.
        verify_on_start: Load the account schema at startup and log whether the key works. The check
            is capped at STARTUP_CHECK_SECONDS and never stops the server.
        client_factory: Optional factory for the JobNimbus client.
    """
    quiet_http_logging()

    @asynccontextmanager
    async def lifespan(_server: MCPServer[AppState]) -> AsyncIterator[AppState]:
        client = client_factory(settings) if client_factory else JobNimbusClient(settings, transport=transport)
        try:
            schemas = SchemaCache(client, ttl_seconds=settings.schema_cache_ttl, clock=clock)
            if verify_on_start:
                await _verify_connection(schemas)
            yield AppState(service=JobNimbusService(client, settings, schemas, clock=clock))
        finally:
            await client.aclose()

    server: MCPServer[AppState] = MCPServer(
        "jobnimbus_mcp",
        title="JobNimbus",
        version=__version__,
        instructions=build_instructions(settings.timezone.key, extension=settings.extension),
        lifespan=lifespan,
        log_level=settings.log_level,  # type: ignore[arg-type]
    )
    register_tools(server)
    return server
