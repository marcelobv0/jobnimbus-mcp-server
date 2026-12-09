from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import respx

from jobnimbus_mcp import config
from jobnimbus_mcp.client import JobNimbusClient
from jobnimbus_mcp.config import WRITE_KINDS, Settings
from jobnimbus_mcp.schema import SchemaCache
from jobnimbus_mcp.service import JobNimbusService

from . import payloads

BASE_URL = "https://jn.test/api1"
ServiceFactory = Callable[..., JobNimbusService]
NOW = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)  # 10:00 in America/New_York.


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        api_key="test-key-123",
        base_url=BASE_URL,
        actor_email=payloads.ACTOR_EMAIL,
        write_kinds=frozenset(WRITE_KINDS),
        timezone=ZoneInfo("America/New_York"),
        note_type="Note",
        task_type="Follow Up",
        note_suffix="(logged via Claude)",
        project_dir=tmp_path,
    )


@pytest.fixture
def make_settings(settings: Settings) -> Callable[..., Settings]:
    def build(**changes: object) -> Settings:
        return replace(settings, **changes)  # type: ignore[arg-type]

    return build


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        yield mock


@pytest.fixture
def schema_routes(router: respx.MockRouter) -> respx.MockRouter:
    router.get("/account/settings").respond(json=payloads.account_settings())
    router.get("/account/users").respond(json=payloads.account_users())
    return router


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[JobNimbusClient]:
    async with JobNimbusClient(settings, sleep=_no_sleep) as jn:
        yield jn


def fixed_clock() -> datetime:
    return NOW


@pytest.fixture
def make_service(client: JobNimbusClient, settings: Settings) -> ServiceFactory:
    """Build a service on the shared client. Keyword arguments replace fields of the default settings."""

    def build(**changes: object) -> JobNimbusService:
        service_settings = replace(settings, **changes) if changes else settings  # type: ignore[arg-type]
        return JobNimbusService(
            client, service_settings, SchemaCache(client, ttl_seconds=900, clock=fixed_clock), clock=fixed_clock
        )

    return build


@pytest.fixture
def service(schema_routes: respx.MockRouter, make_service: ServiceFactory) -> JobNimbusService:
    return make_service()


@pytest.fixture
def home_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A private home and config folder for commands that write the user's config file.

    No `JOBNIMBUS_*` variable, no Keychain, and no `<checkout>/.env` can leak in, so a test never reads or changes
    the real settings of whoever runs it. Returns the environment mapping to pass as `environ`.
    """
    home = tmp_path / "home"
    home.mkdir()
    config_home = tmp_path / "config"
    for name in [name for name in os.environ if name.startswith("JOBNIMBUS_")]:
        monkeypatch.delenv(name)
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(config_home),
        "APPDATA": str(config_home),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(config, "_source_checkout_root", lambda: None)
    monkeypatch.setattr(config, "_IS_MACOS", False)
    return env


@pytest.fixture(autouse=True)
def restore_root_logger() -> Iterator[None]:
    """cli.main reconfigures the root logger; put it back so other tests keep their log capture."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Environment for cli.main: an empty .env, no API key, and no Keychain."""
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")
    env_file.chmod(0o600)
    for name in [
        "JOBNIMBUS_API_KEY",
        "JOBNIMBUS_BASE_URL",
        "JOBNIMBUS_ACTOR_EMAIL",
        "JOBNIMBUS_ALLOW_WRITES",
        "JOBNIMBUS_DEFAULT_WORKFLOW",
        "JOBNIMBUS_RUN_AUTOMATIONS",
        "JOBNIMBUS_NOTE_TYPE",
        "JOBNIMBUS_TASK_TYPE",
    ]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JOBNIMBUS_ENV_FILE", str(env_file))
    monkeypatch.setenv("JOBNIMBUS_PROJECT_DIR", str(tmp_path))
    # load_settings binds read_keychain_api_key as a default argument, so disable it at its source.
    monkeypatch.setattr("jobnimbus_mcp.config._IS_MACOS", False)
    return tmp_path
