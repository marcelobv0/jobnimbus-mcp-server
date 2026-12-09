from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import respx
from httpx import Response

from jobnimbus_mcp import cli
from jobnimbus_mcp.client import JobNimbusClient
from jobnimbus_mcp.config import Settings
from jobnimbus_mcp.describe import (
    DEFAULT_SAMPLE,
    MAX_SAMPLE,
    FieldUsage,
    collect_usage,
    count_usage,
    describe_account,
    render_catalog,
)
from jobnimbus_mcp.schema import AccountSchema

from . import payloads
from .conftest import BASE_URL

TZ = ZoneInfo("America/New_York")
GENERATED = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)  # 10:00 in New York.


def build_schema(account: dict[str, Any] | None = None) -> AccountSchema:
    return AccountSchema.from_api(
        account if account is not None else payloads.account_settings(), payloads.account_users(), fetched_at=GENERATED
    )


def jobs_with(*values: dict[str, Any]) -> list[dict[str, Any]]:
    return [payloads.job(f"job{index:019d}", **value) for index, value in enumerate(values)]


class TestCountUsage:
    def schema_fields(self) -> list[Any]:
        return list(build_schema().custom_fields_for("job"))

    def test_counts_the_records_that_have_a_value_in_each_field(self) -> None:
        records = jobs_with(
            {"cf_string_2": "P-1", "cf_long_1": 10},
            {"cf_string_2": "P-2", "cf_long_1": 0},
            {"cf_string_2": "", "cf_long_1": 5},
        )
        counts = count_usage(records, self.schema_fields(), TZ)
        assert counts["cf_string_2"] == 2
        assert counts["cf_long_1"] == 2

    def test_zero_false_blank_and_unset_dates_do_not_count(self) -> None:
        records = jobs_with(
            {"cf_double_1": 0, "cf_boolean_1": False, "cf_date_1": 0, "cf_string_1": "  ", "Roof Type": "  "},
            {"cf_double_1": 0, "cf_boolean_1": False, "cf_date_1": 0, "cf_string_1": None, "Roof Type": None},
        )
        counts = count_usage(records, self.schema_fields(), TZ)
        assert counts["cf_double_1"] == 0
        assert counts["cf_boolean_1"] == 0
        assert counts["cf_date_1"] == 0
        assert counts["cf_string_1"] == 0

    def test_true_and_set_dates_count(self) -> None:
        records = jobs_with({"cf_boolean_1": True, "cf_date_1": payloads.TS_DEC_01})
        counts = count_usage(records, self.schema_fields(), TZ)
        assert counts["cf_boolean_1"] == 1
        assert counts["cf_date_1"] == 1

    def test_a_value_stored_only_under_the_display_name_counts(self) -> None:
        record = payloads.job()
        del record["cf_string_2"]
        assert count_usage([record], self.schema_fields(), TZ)["cf_string_2"] == 1

    def test_no_records_means_zero_everywhere(self) -> None:
        counts = count_usage([], self.schema_fields(), TZ)
        assert set(counts.values()) == {0}
        assert len(counts) == 7


class TestRenderCatalog:
    def catalog(self, usage: dict[str, FieldUsage] | None = None, account: dict[str, Any] | None = None) -> str:
        shown = (
            usage
            if usage is not None
            else {
                "job": FieldUsage(3, 42, {"cf_string_1": 2, "cf_string_2": 3, "cf_long_1": 0}),
                "contact": FieldUsage(1, 1, {"cf_string_10": 1}),
            }
        )
        return render_catalog(build_schema(account), shown, sample=200, generated_at=GENERATED, tz=TZ)

    def test_the_header_shows_the_local_time(self) -> None:
        assert "# JobNimbus account catalog" in self.catalog()
        assert "Generated 2026-12-05 10:00 (America/New_York) by jobnimbus-mcp-server." in self.catalog()

    def test_workflows_list_every_status_with_its_state(self) -> None:
        text = self.catalog()
        assert "### Roofing (job workflow)" in text
        assert "1. Estimate Sent (open)" in text
        assert "2. Permit Review (open)" in text
        assert "3. Job Complete (closed)" in text
        assert "### Retail (job workflow)" in text
        assert "1. Lead (open, lead)" in text
        assert "### Customer (contact workflow)" in text

    def test_archived_and_inactive_statuses_and_workflows_are_marked(self) -> None:
        account = payloads.account_settings()
        statuses = account["workflows"][0]["status"]
        statuses[1]["is_archived"] = True
        statuses[2]["is_active"] = False
        account["workflows"][1]["is_active"] = False
        text = self.catalog(account=account)
        assert "2. Permit Review (archived)" in text
        assert "3. Job Complete (closed, inactive)" in text
        assert "### Retail (job workflow, inactive)" in text

    def test_custom_fields_show_key_type_options_flags_and_usage(self) -> None:
        text = self.catalog()
        assert "### Job custom fields" in text
        assert "Sampled 3 recent jobs (of 42 in the account)." in text
        assert (
            "- **Roof Type** (`cf_string_1`): dropdown; options: Shingle, Metal, Tile, Flat; "
            "2 of 3 recent jobs have a value." in text
        )
        assert "- **Permit Number** (`cf_string_2`): string; 3 of 3 recent jobs have a value." in text
        assert "- **Square Feet** (`cf_long_1`): long; 0 of 3 recent jobs have a value." in text
        assert "- **Contract Value** (`cf_double_1`): double; currency;" in text
        assert "- **Inspection Date** (`cf_date_1`): date;" in text
        assert "- **Internal Code** (`cf_string_3`): string; required, hidden;" in text

    def test_contact_fields_are_listed_separately(self) -> None:
        text = self.catalog()
        assert "### Contact custom fields" in text
        assert (
            "- **Preferred Contact** (`cf_string_10`): dropdown; options: Phone, Email, Text; "
            "1 of 1 recent contacts have a value." in text
        )
        assert text.index("### Job custom fields") < text.index("### Contact custom fields")

    def test_the_note_explains_how_zero_is_counted(self) -> None:
        assert "0 and false count as no value" in self.catalog()
        assert "Counts come from the 200 most recently created records of each kind." in self.catalog()

    def test_a_read_failure_says_so_and_prints_no_counts(self) -> None:
        text = self.catalog({"job": FieldUsage(0, None, {}, error="no access"), "contact": FieldUsage(0, None, {})})
        assert "Couldn't read recent jobs to count values: no access" in text
        assert "recent jobs have a value" not in text
        assert "- **Roof Type** (`cf_string_1`): dropdown; options: Shingle, Metal, Tile, Flat." in text

    def test_without_usage_the_fields_are_still_listed(self) -> None:
        text = self.catalog({})
        assert "- **Permit Number** (`cf_string_2`): string." in text
        assert "have a value" not in text

    def test_a_total_that_jobnimbus_did_not_send_is_left_out(self) -> None:
        text = self.catalog({"job": FieldUsage(3, None, {})})
        assert "Sampled 3 recent jobs." in text

    def test_types_and_sources_list_names_and_mark_inactive_ones(self) -> None:
        text = self.catalog()
        assert "## Task types\n\n- Follow Up\n- Old Type (inactive)\n" in text
        assert "## Activity types\n\n- Note\n- Site Update\n" in text
        assert "## File types\n\n- Document\n- Photo\n- Old Scans (inactive)\n" in text
        assert "## Lead sources\n\n- Referral\n" in text

    def test_users_list_name_and_email(self) -> None:
        text = self.catalog()
        assert "## Users\n\n- Alex Rivera: alex@example.com\n- Dana Reyes: dana@example.com\n" in text

    def test_an_inactive_user_without_an_email_is_marked(self) -> None:
        users = payloads.account_users()
        users["users"].append({"id": "usr3", "first_name": "Sam", "last_name": "Lee", "is_active": False})
        schema = AccountSchema.from_api(payloads.account_settings(), users, fetched_at=GENERATED)
        text = render_catalog(schema, {}, sample=200, generated_at=GENERATED, tz=TZ)
        assert "- Sam Lee: no email (inactive)" in text

    def test_an_empty_account_says_none_found_instead_of_empty_sections(self) -> None:
        empty = AccountSchema.from_api({}, {"users": []}, fetched_at=GENERATED)
        text = render_catalog(empty, {}, sample=200, generated_at=GENERATED, tz=TZ)
        for heading in ("Workflows", "Custom fields", "Task types", "Activity types", "File types", "Users"):
            assert f"## {heading}\n\nNone found.\n" in text

    def test_other_object_types_are_listed_without_usage(self) -> None:
        account = payloads.account_settings()
        account["custom_fields_workorder"] = [
            {"field": "cf_string_90", "title": "Crew Lead", "type": "string", "visible": True, "options": []}
        ]
        text = self.catalog(account=account)
        assert "### Workorder custom fields" in text
        assert "- **Crew Lead** (`cf_string_90`): string." in text

    def test_the_catalog_has_no_customer_values(self) -> None:
        text = self.catalog()
        for private in ("Smith", "Jane", "Palm Ave", "P-2026-0042"):
            assert private not in text

    def test_the_catalog_ends_with_one_newline(self) -> None:
        assert self.catalog().endswith("\n")
        assert not self.catalog().endswith("\n\n")

    def test_the_defaults_are_a_sample_of_200_up_to_one_page(self) -> None:
        assert DEFAULT_SAMPLE == 200
        assert MAX_SAMPLE == 1000


class TestCollectUsage:
    async def test_reads_the_newest_records_of_each_kind_and_counts_values(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        jobs = router.get("/jobs").respond(
            json=payloads.results(*jobs_with({"cf_string_2": "P-1"}, {"cf_string_2": ""}), count=57)
        )
        contacts = router.get("/contacts").respond(
            json=payloads.results(payloads.contact(cf_string_10="Email"), count=9)
        )
        usage = await collect_usage(client, build_schema(), TZ, sample=2)

        params = jobs.calls.last.request.url.params
        assert (params["size"], params["from"]) == ("2", "0")
        assert (params["sort_field"], params["sort_direction"]) == ("date_created", "desc")
        assert contacts.calls.last.request.url.params["size"] == "2"
        assert usage["job"].sampled == 2
        assert usage["job"].total == 57
        assert usage["job"].counts["cf_string_2"] == 1
        assert usage["contact"].total == 9
        assert usage["contact"].counts["cf_string_10"] == 1

    async def test_an_object_type_without_custom_fields_is_not_requested(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        account = payloads.account_settings()
        account["custom_fields_contact"] = []
        jobs = router.get("/jobs").respond(json=payloads.results(payloads.job()))
        contacts = router.get("/contacts").respond(json=payloads.results())
        usage = await collect_usage(client, build_schema(account), TZ, sample=10)
        assert jobs.called
        assert not contacts.called
        assert set(usage) == {"job"}

    async def test_a_failing_read_is_recorded_and_the_other_kind_still_runs(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").respond(403, json={"message": "no job access"})
        router.get("/contacts").respond(json=payloads.results(payloads.contact()))
        usage = await collect_usage(client, build_schema(), TZ, sample=10)
        assert usage["job"].error is not None
        assert "no job access" in usage["job"].error
        assert usage["job"].sampled == 0
        assert usage["contact"].error is None
        assert usage["contact"].sampled == 1


def mount_account(router: respx.MockRouter) -> respx.Route:
    router.get("/account/settings").respond(json=payloads.account_settings())
    router.get("/account/users").respond(json=payloads.account_users())
    router.get("/contacts").respond(json=payloads.results(payloads.contact(cf_string_10="Phone"), count=1))
    return router.get("/jobs").respond(json=payloads.results(payloads.job(), payloads.job("job2"), count=2))


class TestDescribeAccount:
    async def test_reads_the_account_and_renders_the_catalog(
        self, router: respx.MockRouter, settings: Settings
    ) -> None:
        mount_account(router)
        text = await describe_account(settings, sample=50)
        assert text.startswith("# JobNimbus account catalog")
        assert "Counts come from the 50 most recently created records" in text
        assert "- **Permit Number** (`cf_string_2`): string; 2 of 2 recent jobs have a value." in text
        assert "- Alex Rivera: alex@example.com" in text

    async def test_it_only_reads(self, router: respx.MockRouter, settings: Settings) -> None:
        mount_account(router)
        await describe_account(settings)
        assert {call.request.method for call in router.calls} == {"GET"}
        assert {call.request.url.path for call in router.calls} == {
            "/api1/account/settings",
            "/api1/account/users",
            "/api1/jobs",
            "/api1/contacts",
        }

    async def test_a_rejected_key_raises_a_readable_error(self, router: respx.MockRouter, settings: Settings) -> None:
        from jobnimbus_mcp.errors import AuthenticationError

        router.get("/account/settings").respond(401)
        router.get("/account/users").respond(401)
        with pytest.raises(AuthenticationError):
            await describe_account(settings)


class TestDescribeAccountCommand:
    @pytest.fixture
    def account(self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, router: respx.MockRouter) -> respx.MockRouter:
        monkeypatch.setenv("JOBNIMBUS_API_KEY", "test-key-123")
        monkeypatch.setenv("JOBNIMBUS_BASE_URL", BASE_URL)
        mount_account(router)
        return router

    def test_without_out_the_catalog_is_printed(
        self, account: respx.MockRouter, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["describe-account"]) == 0
        out = capsys.readouterr().out
        assert out.startswith("# JobNimbus account catalog")
        assert out.endswith("\n")
        assert "test-key-123" not in out

    def test_out_writes_the_file_and_says_where(
        self, account: respx.MockRouter, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "reports" / "account.md"
        assert cli.main(["describe-account", "--out", str(target)]) == 0
        assert target.read_text(encoding="utf-8").startswith("# JobNimbus account catalog")
        out = capsys.readouterr().out
        assert out == f"Wrote the account catalog to {target}.\n"

    @pytest.mark.skipif(os.name != "posix", reason="file modes only apply on POSIX systems")
    def test_the_file_is_readable_by_the_owner_only(self, account: respx.MockRouter, tmp_path: Path) -> None:
        target = tmp_path / "account.md"
        cli.main(["describe-account", "--out", str(target)])
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_out_expands_the_home_folder(
        self, account: respx.MockRouter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        assert cli.main(["describe-account", "--out", "~/catalog.md"]) == 0
        assert (tmp_path / "catalog.md").is_file()

    def test_sample_sets_how_many_recent_records_are_read(self, account: respx.MockRouter) -> None:
        assert cli.main(["describe-account", "--sample", "25"]) == 0
        sizes = {call.request.url.params["size"] for call in account.calls if "size" in call.request.url.params}
        assert sizes == {"25"}

    def test_the_default_sample_is_200(self, account: respx.MockRouter) -> None:
        cli.main(["describe-account"])
        sizes = {call.request.url.params["size"] for call in account.calls if "size" in call.request.url.params}
        assert sizes == {"200"}

    def test_a_rejected_key_exits_1_with_the_error(
        self,
        cli_env: Path,
        monkeypatch: pytest.MonkeyPatch,
        router: respx.MockRouter,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("JOBNIMBUS_API_KEY", "bad")
        monkeypatch.setenv("JOBNIMBUS_BASE_URL", BASE_URL)
        router.get("/account/settings").mock(side_effect=lambda _request: Response(401))
        router.get("/account/users").mock(side_effect=lambda _request: Response(401))
        assert cli.main(["describe-account"]) == 1
        assert "JobNimbus rejected the API key" in capsys.readouterr().err

    def test_another_api_failure_exits_1_with_the_error(
        self,
        cli_env: Path,
        monkeypatch: pytest.MonkeyPatch,
        router: respx.MockRouter,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("JOBNIMBUS_API_KEY", "k")
        monkeypatch.setenv("JOBNIMBUS_BASE_URL", BASE_URL)
        router.get("/account/settings").respond(403, json={"message": "no settings access"})
        router.get("/account/users").respond(403, json={"message": "no settings access"})
        assert cli.main(["describe-account"]) == 1
        err = capsys.readouterr().err
        assert err.startswith("Error:")
        assert "no settings access" in err
