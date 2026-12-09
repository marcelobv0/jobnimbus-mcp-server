from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
import respx

from jobnimbus_mcp import __version__
from jobnimbus_mcp.client import (
    MAX_PAGE_SIZE,
    MAX_SCAN_RECORDS,
    JobNimbusClient,
    Page,
    parse_page,
    record_path,
    validate_jnid,
)
from jobnimbus_mcp.config import Settings
from jobnimbus_mcp.errors import (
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

from . import payloads

Response = httpx.Response


class Sleeper:
    """Records the delays the client asks for instead of sleeping."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


@pytest.fixture
def sleeper() -> Sleeper:
    return Sleeper()


@pytest.fixture
async def retrying_client(settings: Settings, sleeper: Sleeper) -> AsyncIterator[JobNimbusClient]:
    async with JobNimbusClient(settings, sleep=sleeper, max_retries=3) as jn:
        yield jn


def query_of(call: respx.models.Call) -> dict[str, str]:
    return dict(call.request.url.params)


class TestRequestBasics:
    async def test_sends_bearer_token_user_agent_and_accept_headers(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/ping").respond(json={"ok": True})
        assert await client.get("ping") == {"ok": True}
        headers = route.calls.last.request.headers
        assert headers["Authorization"] == "Bearer test-key-123"
        assert headers["User-Agent"] == f"jobnimbus-mcp/{__version__}"
        assert headers["Accept"] == "application/json"

    async def test_actor_is_added_to_get_queries(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.get("/ping").respond(json={})
        await client.get("ping", {"size": 5})
        assert query_of(route.calls.last) == {"size": "5", "actor": payloads.ACTOR_EMAIL}

    async def test_actor_is_added_to_post_queries_and_body_is_json(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.post("/activities").respond(json={"jnid": "act1"})
        await client.post("activities", {"note": "hi"})
        request = route.calls.last.request
        assert request.url.params["actor"] == payloads.ACTOR_EMAIL
        assert json.loads(request.content) == {"note": "hi"}

    async def test_writes_skip_automations_and_notifications_by_default(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.post("/activities").respond(json={"jnid": "act1"})
        await client.post("activities", {"note": "hi"})
        assert query_of(route.calls.last) == {"actor": payloads.ACTOR_EMAIL, "skip": "automation,notification"}

    async def test_writes_run_automations_when_the_setting_says_so(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings]
    ) -> None:
        route = router.post("/activities").respond(json={"jnid": "act1"})
        async with JobNimbusClient(make_settings(run_automations=True)) as jn:
            await jn.post("activities", {"note": "hi"})
        assert "skip" not in query_of(route.calls.last)
        assert query_of(route.calls.last) == {"actor": payloads.ACTOR_EMAIL}

    async def test_the_skip_parameter_is_never_sent_on_reads(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/ping").respond(json={})
        await client.get("ping")
        assert "skip" not in query_of(route.calls.last)

    async def test_the_skip_parameter_applies_to_every_write_method(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.put("/jobs/job1").respond(json={})
        await client._request("PUT", "jobs/job1", json_body={"name": "x"})
        assert query_of(route.calls.last)["skip"] == "automation,notification"

    async def test_post_accepts_extra_query_parameters(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.post("/files").respond(json={"jnid": "fil1"})
        await client.post("files", {"filename": "x.pdf"}, {"note": "1"})
        assert query_of(route.calls.last) == {
            "note": "1",
            "actor": payloads.ACTOR_EMAIL,
            "skip": "automation,notification",
        }

    async def test_an_explicit_skip_parameter_is_not_overridden(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.post("/activities").respond(json={})
        await client.post("activities", {"note": "x"}, {"skip": "notification"})
        assert query_of(route.calls.last)["skip"] == "notification"

    async def test_explicit_actor_param_is_not_overridden(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/ping").respond(json={})
        await client.get("ping", {"actor": "other@example.com"})
        assert query_of(route.calls.last)["actor"] == "other@example.com"

    async def test_no_actor_param_without_a_configured_actor(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings]
    ) -> None:
        route = router.get("/ping").respond(json={})
        async with JobNimbusClient(make_settings(actor_email=None)) as jn:
            await jn.get("ping")
        assert "actor" not in query_of(route.calls.last)

    async def test_leading_slash_in_path_is_ignored(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.get("/account/settings").respond(json={})
        await client.get("/account/settings")
        assert route.called

    def test_actor_email_property(self, settings: Settings) -> None:
        assert JobNimbusClient(settings).actor_email == payloads.ACTOR_EMAIL


class TestIdValidation:
    @pytest.mark.parametrize("value", ["job0000000000000001", "abc-DEF_123", "  padded  ", "a" * 64])
    def test_valid_jnids_are_accepted_and_stripped(self, value: str) -> None:
        assert validate_jnid(value) == value.strip()

    @pytest.mark.parametrize("value", ["../account", "a b", "", "   ", "a/b", "a?b=1", "a" * 65, "id%2e%2e"])
    def test_invalid_jnids_are_rejected(self, value: str) -> None:
        with pytest.raises(InputError, match="not a valid JobNimbus"):
            validate_jnid(value)

    def test_label_appears_in_the_message(self) -> None:
        with pytest.raises(InputError, match="job jnid"):
            validate_jnid("bad id", label="job jnid")

    def test_record_path_joins_resource_and_id(self) -> None:
        assert record_path("jobs", " abc-1 ") == "jobs/abc-1"

    def test_record_path_rejects_traversal(self) -> None:
        with pytest.raises(InputError):
            record_path("jobs", "../account")

    async def test_get_record_validates_before_any_request(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        with pytest.raises(InputError):
            await client.get_record("jobs", "../account")
        assert router.calls.call_count == 0

    async def test_get_record_returns_the_record(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        router.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        record = await client.get_record("jobs", payloads.JOB_ID)
        assert record["jnid"] == payloads.JOB_ID

    async def test_get_record_rejects_a_non_object_body(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs/abc").respond(json=[1, 2])
        with pytest.raises(UnexpectedResponseError):
            await client.get_record("jobs", "abc")


class TestListPage:
    async def test_encodes_filter_as_compact_json_and_sends_paging_sort_and_fields(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/jobs").respond(json=payloads.results(payloads.job()))
        flt = {"must": [{"term": {"record_type_name": "Roofing"}}, {"range": {"date_updated": {"gte": 5}}}]}
        await client.list_page(
            "jobs",
            filter=flt,
            size=10,
            offset=20,
            sort_field="date_updated",
            sort_direction="desc",
            fields=("jnid", "name"),
        )
        params = route.calls.last.request.url.params
        assert params["filter"] == json.dumps(flt, separators=(",", ":"))
        assert " " not in params["filter"]
        assert json.loads(params["filter"]) == flt
        assert params["size"] == "10"
        assert params["from"] == "20"
        assert params["sort_field"] == "date_updated"
        assert params["sort_direction"] == "desc"
        assert params["fields"] == "jnid,name"

    async def test_optional_params_are_omitted(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.get("/jobs").respond(json=payloads.results())
        await client.list_page("jobs")
        assert set(query_of(route.calls.last)) == {"size", "from", "actor"}
        assert query_of(route.calls.last)["size"] == "25"
        assert query_of(route.calls.last)["from"] == "0"

    async def test_negative_offset_is_clamped_to_zero(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.get("/jobs").respond(json=payloads.results())
        await client.list_page("jobs", offset=-5)
        assert query_of(route.calls.last)["from"] == "0"

    @pytest.mark.parametrize("size", [0, -1, MAX_PAGE_SIZE + 1])
    async def test_size_out_of_range_raises(self, client: JobNimbusClient, size: int) -> None:
        with pytest.raises(ValueError, match="size must be between"):
            await client.list_page("jobs", size=size)

    async def test_returns_a_page(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        router.get("/jobs").respond(json=payloads.results(payloads.job(), count=42))
        page = await client.list_page("jobs")
        assert page.total == 42
        assert page.total_is_exact is True
        assert [item["jnid"] for item in page.items] == [payloads.JOB_ID]


class TestParsePage:
    def test_results_shape(self) -> None:
        page = parse_page(payloads.results(payloads.job(), payloads.job(payloads.JOB_ID_2), count=9))
        assert page.total == 9
        assert page.total_is_exact is True
        assert len(page.items) == 2

    def test_activity_shape(self) -> None:
        page = parse_page(payloads.results(payloads.activity(), key="activity"))
        assert page.items[0]["type"] == "activity"
        assert page.total == 1

    def test_files_shape(self) -> None:
        page = parse_page(payloads.results(payloads.file_record(), key="files"))
        assert page.items[0]["filename"] == "Beacon-agreement-signed.pdf"

    def test_users_shape_has_no_count(self) -> None:
        page = parse_page(payloads.account_users())
        assert [u["id"] for u in page.items] == [payloads.ACTOR_ID, payloads.TEAMMATE_ID]
        assert page.total == 2
        assert page.total_is_exact is False

    def test_bare_list_shape_drops_non_objects(self) -> None:
        page = parse_page([{"jnid": "a"}, "junk", 3, {"jnid": "b"}])
        assert page == Page(total=2, items=[{"jnid": "a"}, {"jnid": "b"}], total_is_exact=False)

    def test_single_record_shape(self) -> None:
        record = payloads.job()
        page = parse_page(record)
        assert page.items == [record]
        assert page.total_is_exact is False

    def test_results_without_count_use_the_list_length(self) -> None:
        page = parse_page({"results": [{"jnid": "a"}, {"jnid": "b"}]})
        assert page.total == 2
        assert page.total_is_exact is False

    def test_boolean_count_is_not_a_count(self) -> None:
        page = parse_page({"count": True, "results": [{"jnid": "a"}]})
        assert page.total == 1
        assert page.total_is_exact is False

    def test_unknown_single_list_key_is_used(self) -> None:
        page = parse_page({"widgets": [{"jnid": "a"}]})
        assert page.items == [{"jnid": "a"}]

    def test_empty_results_list(self) -> None:
        page = parse_page({"count": 0, "results": []})
        assert page.items == []
        assert page.total == 0

    @pytest.mark.parametrize("data", [{"message": "ok"}, {"a": [{"x": 1}], "b": [{"y": 2}]}])
    def test_dict_without_a_record_list_is_an_error(self, data: dict[str, Any]) -> None:
        with pytest.raises(UnexpectedResponseError, match="without a list of records"):
            parse_page(data)

    @pytest.mark.parametrize("data", ["text", 5, None])
    def test_non_container_is_an_error(self, data: object) -> None:
        with pytest.raises(UnexpectedResponseError, match="unexpected format"):
            parse_page(data)

    def test_single_record_with_an_empty_list_field_is_still_a_record(self) -> None:
        record = {"jnid": "abc", "name": "Smith", "tags": []}
        assert parse_page(record).items == [record]

    def test_single_record_with_a_non_empty_list_of_objects_is_still_a_record(self) -> None:
        record = {"jnid": "abc", "name": "Smith", "owners": [{"id": "u1"}]}
        page = parse_page(record)
        assert page.items == [record]
        assert page.total == 1
        assert page.total_is_exact is False


class TestGetRetries:
    async def test_retries_429_and_honors_numeric_retry_after(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        route = router.get("/ping").mock(
            side_effect=[Response(429, headers={"Retry-After": "2"}), Response(200, json={"ok": True})]
        )
        assert await retrying_client.get("ping") == {"ok": True}
        assert route.call_count == 2
        assert sleeper.delays == [2.0]

    async def test_retry_after_is_capped_at_30_seconds(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        router.get("/ping").mock(side_effect=[Response(429, headers={"Retry-After": "600"}), Response(200, json={})])
        await retrying_client.get("ping")
        assert sleeper.delays == [30.0]

    async def test_past_http_date_retry_after_means_no_wait(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        past = "Wed, 21 Oct 2015 07:28:00 GMT"
        router.get("/ping").mock(side_effect=[Response(429, headers={"Retry-After": past}), Response(200, json={})])
        await retrying_client.get("ping")
        assert sleeper.delays == [0.0]

    async def test_exponential_backoff_without_retry_after(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        router.get("/ping").mock(
            side_effect=[Response(503), Response(503), Response(503), Response(200, json={"ok": True})]
        )
        assert await retrying_client.get("ping") == {"ok": True}
        assert len(sleeper.delays) == 3
        for delay, base in zip(sleeper.delays, (0.5, 1.0, 2.0), strict=True):
            assert base <= delay <= base + 0.25

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    async def test_retries_5xx(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper, status: int
    ) -> None:
        route = router.get("/ping").mock(side_effect=[Response(status), Response(200, json={"ok": 1})])
        assert await retrying_client.get("ping") == {"ok": 1}
        assert route.call_count == 2
        assert len(sleeper.delays) == 1

    async def test_retries_timeouts(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        route = router.get("/ping").mock(side_effect=[httpx.ReadTimeout("slow"), Response(200, json={"ok": 1})])
        assert await retrying_client.get("ping") == {"ok": 1}
        assert route.call_count == 2
        assert len(sleeper.delays) == 1

    async def test_retries_connect_errors(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        route = router.get("/ping").mock(side_effect=[httpx.ConnectError("down"), Response(200, json={"ok": 1})])
        assert await retrying_client.get("ping") == {"ok": 1}
        assert route.call_count == 2
        assert len(sleeper.delays) == 1

    async def test_gives_up_on_429_with_rate_limit_error(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        route = router.get("/ping").respond(429)
        with pytest.raises(RateLimitError) as caught:
            await retrying_client.get("ping")
        assert route.call_count == 4  # first try + 3 retries
        assert len(sleeper.delays) == 3
        assert caught.value.status == 429

    async def test_gives_up_on_5xx_with_server_error(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        route = router.get("/ping").respond(503, json={"message": "maintenance"})
        with pytest.raises(ServerError, match="maintenance") as caught:
            await retrying_client.get("ping")
        assert route.call_count == 4
        assert caught.value.status == 503

    async def test_gives_up_on_timeouts_with_transport_error(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        route = router.get("/ping").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(TransportError, match="didn't answer within 20 seconds") as caught:
            await retrying_client.get("ping")
        assert route.call_count == 4
        assert "may or may not" not in caught.value.message

    async def test_gives_up_on_connect_errors_with_transport_error(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        route = router.get("/ping").mock(side_effect=httpx.ConnectError("down"))
        with pytest.raises(TransportError) as caught:
            await retrying_client.get("ping")
        assert route.call_count == 4
        assert caught.value.message == (
            "Couldn't connect to JobNimbus. Check this computer's internet connection. Try again in a minute."
        )

    async def test_max_retries_zero_never_retries(self, router: respx.MockRouter, settings: Settings) -> None:
        route = router.get("/ping").respond(503)
        async with JobNimbusClient(settings, max_retries=0) as jn:
            with pytest.raises(ServerError):
                await jn.get("ping")
        assert route.call_count == 1

    @pytest.mark.parametrize("error", [httpx.ReadError("reset"), httpx.RemoteProtocolError("garbled")])
    async def test_retries_any_transport_error(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper, error: httpx.TransportError
    ) -> None:
        route = router.get("/ping").mock(side_effect=[error, Response(200, json={"ok": 1})])
        assert await retrying_client.get("ping") == {"ok": 1}
        assert route.call_count == 2
        assert len(sleeper.delays) == 1

    async def test_gives_up_on_a_dropped_connection_with_a_message_naming_the_error(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        route = router.get("/ping").mock(side_effect=httpx.ReadError("reset"))
        with pytest.raises(TransportError) as caught:
            await retrying_client.get("ping")
        assert route.call_count == 4
        assert caught.value.message == "The connection to JobNimbus dropped (ReadError). Try again in a minute."

    async def test_timeout_message_counts_the_attempts(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        router.get("/ping").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(TransportError) as caught:
            await retrying_client.get("ping")
        assert caught.value.message == (
            "JobNimbus didn't answer within 20 seconds on any of 4 attempts. Try again in a minute."
        )

    async def test_timeout_message_omits_the_attempt_count_for_a_single_attempt(
        self, router: respx.MockRouter, settings: Settings
    ) -> None:
        router.get("/ping").mock(side_effect=httpx.ReadTimeout("slow"))
        async with JobNimbusClient(settings, max_retries=0) as jn:
            with pytest.raises(TransportError) as caught:
                await jn.get("ping")
        assert caught.value.message == "JobNimbus didn't answer within 20 seconds. Try again in a minute."

    async def test_errors_that_are_not_transport_errors_are_not_retried(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        route = router.get("/ping").mock(side_effect=httpx.DecodingError("bad gzip"))
        with pytest.raises(TransportError, match=r"failed \(DecodingError\)"):
            await retrying_client.get("ping")
        assert route.call_count == 1

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
    async def test_client_errors_are_not_retried(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, status: int
    ) -> None:
        route = router.get("/ping").respond(status)
        with pytest.raises(JobNimbusApiError):
            await retrying_client.get("ping")
        assert route.call_count == 1


class TestPostRetries:
    async def test_does_not_retry_500(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        route = router.post("/activities").respond(500)
        with pytest.raises(ServerError):
            await retrying_client.post("activities", {"note": "x"})
        assert route.call_count == 1
        assert sleeper.delays == []

    @pytest.mark.parametrize("status", [502, 503, 504])
    async def test_does_not_retry_other_5xx(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, status: int
    ) -> None:
        route = router.post("/activities").respond(status)
        with pytest.raises(ServerError):
            await retrying_client.post("activities", {"note": "x"})
        assert route.call_count == 1

    async def test_does_not_retry_timeouts_and_warns_the_write_may_have_landed(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        route = router.post("/activities").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(TransportError, match="may or may not have been saved"):
            await retrying_client.post("activities", {"note": "x"})
        assert route.call_count == 1
        assert sleeper.delays == []

    AMBIGUITY = "The write may or may not have been saved. Check the job before you retry."

    @pytest.mark.parametrize(
        "error", [httpx.ReadError("reset"), httpx.RemoteProtocolError("garbled"), httpx.WriteError("x")]
    )
    async def test_does_not_retry_a_connection_that_may_have_delivered_the_request(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper, error: httpx.TransportError
    ) -> None:
        route = router.post("/activities").mock(side_effect=error)
        with pytest.raises(TransportError) as caught:
            await retrying_client.post("activities", {"note": "x"})
        assert route.call_count == 1
        assert sleeper.delays == []
        assert caught.value.message == (
            f"The connection to JobNimbus dropped ({type(error).__name__}). {self.AMBIGUITY}"
        )

    @pytest.mark.parametrize("error", [httpx.ConnectTimeout("slow"), httpx.PoolTimeout("busy")])
    async def test_retries_errors_where_the_request_was_never_sent(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper, error: httpx.TransportError
    ) -> None:
        route = router.post("/activities").mock(side_effect=[error, Response(200, json={"jnid": "act1"})])
        assert await retrying_client.post("activities", {"note": "x"}) == {"jnid": "act1"}
        assert route.call_count == 2
        assert len(sleeper.delays) == 1

    async def test_connect_failure_message_for_a_post_has_no_ambiguity_warning(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        route = router.post("/activities").mock(side_effect=httpx.ConnectError("down"))
        with pytest.raises(TransportError) as caught:
            await retrying_client.post("activities", {"note": "x"})
        assert route.call_count == 4  # nothing was sent, so every attempt is safe
        assert "may or may not" not in caught.value.message
        assert caught.value.message.startswith("Couldn't connect to JobNimbus.")

    async def test_a_post_timeout_message_carries_the_ambiguity_warning(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        router.post("/activities").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(TransportError) as caught:
            await retrying_client.post("activities", {"note": "x"})
        assert caught.value.message == f"JobNimbus didn't answer within 20 seconds. {self.AMBIGUITY}"

    async def test_a_post_server_error_carries_the_ambiguity_warning(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        router.post("/activities").respond(500, json={"message": "boom"})
        with pytest.raises(ServerError) as caught:
            await retrying_client.post("activities", {"note": "x"})
        assert self.AMBIGUITY in caught.value.message
        assert "Try again in a minute" not in caught.value.message
        assert "JobNimbus said: boom" in caught.value.message

    async def test_a_get_server_error_says_to_try_again(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        router.get("/ping").respond(503)
        with pytest.raises(ServerError) as caught:
            await retrying_client.get("ping")
        assert "Try again in a minute." in caught.value.message
        assert "may or may not" not in caught.value.message

    async def test_retries_429(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient, sleeper: Sleeper
    ) -> None:
        route = router.post("/activities").mock(
            side_effect=[Response(429, headers={"Retry-After": "1"}), Response(200, json={"jnid": "act1"})]
        )
        assert await retrying_client.post("activities", {"note": "x"}) == {"jnid": "act1"}
        assert route.call_count == 2
        assert sleeper.delays == [1.0]

    async def test_retries_connect_errors(self, router: respx.MockRouter, retrying_client: JobNimbusClient) -> None:
        route = router.post("/activities").mock(
            side_effect=[httpx.ConnectError("down"), Response(200, json={"jnid": "act1"})]
        )
        assert await retrying_client.post("activities", {"note": "x"}) == {"jnid": "act1"}
        assert route.call_count == 2

    async def test_resends_the_same_body_on_retry(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        route = router.post("/activities").mock(side_effect=[Response(429), Response(200, json={})])
        await retrying_client.post("activities", {"note": "same"})
        bodies = [json.loads(call.request.content) for call in route.calls]
        assert bodies == [{"note": "same"}, {"note": "same"}]


class TestErrorMapping:
    async def test_400_maps_to_bad_request_with_the_server_message(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").respond(400, json={"message": "Invalid   filter\nsyntax"})
        with pytest.raises(BadRequestError) as caught:
            await client.get("jobs")
        assert "HTTP 400" in caught.value.message
        assert "JobNimbus said: Invalid filter syntax" in caught.value.message
        assert caught.value.status == 400

    async def test_422_maps_to_bad_request(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        router.post("/tasks").respond(422, json={"error": "title is required"})
        with pytest.raises(BadRequestError, match="title is required") as caught:
            await client.post("tasks", {})
        assert caught.value.status == 422

    async def test_401_maps_to_authentication_error_without_leaking_the_key(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").respond(401, json={"message": "bad token test-key-123"})
        with pytest.raises(AuthenticationError, match="JOBNIMBUS_API_KEY") as caught:
            await client.get("jobs")
        assert "test-key-123" not in caught.value.message
        assert caught.value.status == 401

    async def test_403_message_mentions_the_actor_and_the_path(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").respond(403, json={"message": "no access"})
        with pytest.raises(AuthenticationError) as caught:
            await client.get("jobs")
        assert payloads.ACTOR_EMAIL in caught.value.message
        assert "jobs" in caught.value.message
        assert "no access" in caught.value.message
        assert caught.value.status == 403

    async def test_403_without_an_actor_does_not_mention_one(
        self, router: respx.MockRouter, make_settings: Callable[..., Settings]
    ) -> None:
        router.get("/jobs").respond(403)
        async with JobNimbusClient(make_settings(actor_email=None)) as jn:
            with pytest.raises(AuthenticationError) as caught:
                await jn.get("jobs")
        assert "actor" not in caught.value.message

    async def test_404_maps_to_not_found(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        router.get("/jobs/abc").respond(404)
        with pytest.raises(NotFoundError, match="jobs/abc") as caught:
            await client.get("jobs/abc")
        assert caught.value.status == 404

    @pytest.mark.parametrize("status", [500, 502, 503, 504, 599])
    async def test_5xx_maps_to_server_error(self, router: respx.MockRouter, settings: Settings, status: int) -> None:
        router.get("/jobs").respond(status)
        async with JobNimbusClient(settings, max_retries=0) as jn:
            with pytest.raises(ServerError) as caught:
                await jn.get("jobs")
        assert caught.value.status == status

    async def test_other_status_maps_to_the_base_api_error(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").respond(418)
        with pytest.raises(JobNimbusApiError, match="HTTP 418") as caught:
            await client.get("jobs")
        assert type(caught.value) is JobNimbusApiError

    async def test_plain_text_error_body_is_quoted_and_truncated(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").respond(400, text="x" * 1000)
        with pytest.raises(BadRequestError) as caught:
            await client.get("jobs")
        assert caught.value.message.count("x") == 300

    @pytest.mark.parametrize("key", ["message", "error", "error_description", "detail", "Message"])
    async def test_error_detail_keys(self, router: respx.MockRouter, client: JobNimbusClient, key: str) -> None:
        router.get("/jobs").respond(400, json={key: "reason here"})
        with pytest.raises(BadRequestError, match="reason here"):
            await client.get("jobs")

    async def test_empty_error_body_has_no_dangling_suffix(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").respond(400)
        with pytest.raises(BadRequestError) as caught:
            await client.get("jobs")
        assert "JobNimbus said" not in caught.value.message


class TestSuccessBodies:
    async def test_non_json_200_raises_unexpected_response(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").respond(200, text="<html>maintenance</html>")
        with pytest.raises(UnexpectedResponseError, match="non-JSON"):
            await client.get("jobs")

    @pytest.mark.parametrize("status", [200, 201, 204])
    async def test_empty_body_returns_none(
        self, router: respx.MockRouter, client: JobNimbusClient, status: int
    ) -> None:
        router.post("/activities").respond(status, content=b"")
        assert await client.post("activities", {"note": "x"}) is None

    async def test_json_scalar_body_is_returned(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        router.get("/ping").respond(200, json="pong")
        assert await client.get("ping") == "pong"


def make_pages(total_available: int, *, exact: bool = True) -> Callable[[httpx.Request], httpx.Response]:
    """Respond like JobNimbus: slice `total_available` fake records by `from` and `size`."""

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["from"])
        size = int(request.url.params["size"])
        stop = min(start + size, total_available)
        records = [{"jnid": f"rec{n}"} for n in range(start, stop)]
        body: dict[str, Any] = {"results": records}
        if exact:
            body["count"] = total_available
        return Response(200, json=body)

    return handler


def make_pages_without_ids(total: int) -> Callable[[httpx.Request], httpx.Response]:
    def handler(_request: httpx.Request) -> httpx.Response:
        return Response(200, json={"count": total, "results": [{"name": "same"} for _ in range(total)]})

    return handler


class TestScan:
    async def collect(self, client: JobNimbusClient, **kwargs: Any) -> list[dict[str, Any]]:
        return [record async for record in client.scan("jobs", **kwargs)]

    async def test_pages_through_results_in_1000_record_pages_and_stops_on_a_short_page(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/jobs").mock(side_effect=make_pages(2500, exact=False))
        records = await self.collect(client)
        assert len(records) == 2500
        assert records[0] == {"jnid": "rec0"}
        assert records[-1] == {"jnid": "rec2499"}
        calls = [(int(c.request.url.params["from"]), int(c.request.url.params["size"])) for c in route.calls]
        assert calls == [(0, 1000), (1000, 1000), (2000, 1000)]

    async def test_stops_at_max_records_and_shrinks_the_last_page(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/jobs").mock(side_effect=make_pages(5000))
        records = await self.collect(client, max_records=1500)
        assert len(records) == 1500
        calls = [(int(c.request.url.params["from"]), int(c.request.url.params["size"])) for c in route.calls]
        assert calls == [(0, 1000), (1000, 500)]

    async def test_stops_when_the_reported_total_is_reached_without_an_extra_request(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/jobs").mock(side_effect=make_pages(1000))
        records = await self.collect(client)
        assert len(records) == 1000
        assert route.call_count == 1

    async def test_without_an_exact_total_a_full_page_triggers_one_more_request(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/jobs").mock(side_effect=make_pages(1000, exact=False))
        records = await self.collect(client)
        assert len(records) == 1000
        assert route.call_count == 2

    async def test_empty_result_makes_one_request(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.get("/jobs").mock(side_effect=make_pages(0))
        assert await self.collect(client) == []
        assert route.call_count == 1

    async def test_never_scans_past_the_elasticsearch_limit(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/jobs").mock(side_effect=make_pages(50_000))
        records = await self.collect(client, max_records=50_000)
        assert len(records) == MAX_SCAN_RECORDS
        assert route.call_count == MAX_SCAN_RECORDS // MAX_PAGE_SIZE

    async def test_passes_filter_fields_and_sort_to_every_page(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.get("/jobs").mock(side_effect=make_pages(1200))
        flt = {"must": [{"term": {"status_name": "Estimate Sent"}}]}
        await self.collect(client, filter=flt, fields=("jnid", "name"), sort_field="date_updated", sort_direction="asc")
        assert route.call_count == 2
        for call in route.calls:
            params = call.request.url.params
            assert json.loads(params["filter"]) == flt
            assert params["fields"] == "jnid,name"
            assert params["sort_field"] == "date_updated"
            assert params["sort_direction"] == "asc"

    async def test_zero_max_records_makes_no_request(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.get("/jobs").mock(side_effect=make_pages(10))
        assert await self.collect(client, max_records=0) == []
        assert route.call_count == 0

    async def test_records_repeated_across_pages_are_yielded_once(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        # A record inserted mid-scan shifts the later pages, so the last record of page 1 shows up again on page 2.
        first = [{"jnid": f"rec{n}"} for n in range(1000)]
        second = [first[-1], first[-2], *({"jnid": f"rec{n}"} for n in range(1000, 1500))]
        router.get("/jobs").mock(
            side_effect=[
                Response(200, json={"count": 2500, "results": first}),
                Response(200, json={"count": 2500, "results": second}),
                Response(200, json={"count": 2500, "results": []}),
            ]
        )
        ids = [record["jnid"] async for record in client.scan("jobs")]
        assert len(ids) == len(set(ids)) == 1500
        assert ids[:3] == ["rec0", "rec1", "rec2"]
        assert ids[-1] == "rec1499"

    async def test_records_without_a_jnid_are_never_treated_as_repeats(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/jobs").mock(side_effect=make_pages_without_ids(3))
        assert len([r async for r in client.scan("jobs")]) == 3


FILE_HOST = "https://files.jobnimbus.com"
FILE_PATH_URL = f"{FILE_HOST}/signed/photo.jpg"
FILE_URL = f"{FILE_PATH_URL}?Signature=abc123"


class TestGetRedirect:
    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    async def test_returns_the_location_without_following_it(
        self, router: respx.MockRouter, client: JobNimbusClient, status: int
    ) -> None:
        router.get("/files/fil1").respond(status, headers={"Location": FILE_URL})
        target = router.get(FILE_PATH_URL).respond(200, content=b"bytes")
        assert await client.get_redirect("files/fil1") == FILE_URL
        assert not target.called

    async def test_the_api_request_carries_the_key(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.get("/files/fil1").respond(302, headers={"Location": FILE_URL})
        await client.get_redirect("files/fil1")
        assert route.calls.last.request.headers["Authorization"] == "Bearer test-key-123"

    async def test_a_redirect_without_a_location_is_an_unexpected_response(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/files/fil1").respond(302)
        with pytest.raises(UnexpectedResponseError, match="without saying where"):
            await client.get_redirect("files/fil1")

    async def test_a_plain_answer_is_not_a_download_link(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get("/files/fil1").respond(json=payloads.file_record())
        with pytest.raises(UnexpectedResponseError, match="instead of a download link"):
            await client.get_redirect("files/fil1")

    async def test_errors_become_the_usual_exceptions(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        router.get("/files/gone").respond(404)
        router.get("/files/locked").respond(403)
        with pytest.raises(NotFoundError):
            await client.get_redirect("files/gone")
        with pytest.raises(AuthenticationError):
            await client.get_redirect("files/locked")

    async def test_server_errors_are_retried_like_any_get(
        self, router: respx.MockRouter, retrying_client: JobNimbusClient
    ) -> None:
        route = router.get("/files/fil1")
        route.side_effect = [Response(503), Response(302, headers={"Location": FILE_URL})]
        assert await retrying_client.get_redirect("files/fil1") == FILE_URL
        assert route.call_count == 2


class TestDownload:
    async def test_returns_the_bytes_the_type_and_the_disposition(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get(FILE_PATH_URL).respond(
            200,
            content=b"file-bytes",
            headers={
                "Content-Type": "Image/JPEG; charset=binary",
                "Content-Disposition": 'attachment; filename="a.jpg"',
            },
        )
        result = await client.download(FILE_URL, max_bytes=1000)
        assert result.data == b"file-bytes"
        assert result.content_type == "image/jpeg"
        assert result.content_disposition == 'attachment; filename="a.jpg"'

    async def test_a_missing_content_type_is_none(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        router.get(FILE_PATH_URL).respond(200, content=b"x")
        assert (await client.download(FILE_URL, max_bytes=10)).content_type is None

    async def test_the_download_request_has_no_authorization_header_and_the_api_request_does(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        api = router.get("/files/fil1").respond(302, headers={"Location": FILE_URL})
        cdn = router.get(FILE_PATH_URL).respond(200, content=b"x")
        await client.download(await client.get_redirect("files/fil1"), max_bytes=10)
        assert api.calls.last.request.headers["Authorization"] == "Bearer test-key-123"
        sent = cdn.calls.last.request
        assert "authorization" not in {name.lower() for name in sent.headers}
        assert "test-key-123" not in str(sent.url)
        assert sent.url.params["Signature"] == "abc123"
        assert "actor" not in sent.url.params

    async def test_the_download_uses_the_configured_timeout(
        self, router: respx.MockRouter, client: JobNimbusClient, settings: Settings
    ) -> None:
        cdn = router.get(FILE_PATH_URL).respond(200, content=b"x")
        await client.download(FILE_URL, max_bytes=10)
        timeout = cdn.calls.last.request.extensions["timeout"]
        assert timeout["read"] == settings.request_timeout
        assert timeout["connect"] == 10.0

    @pytest.mark.parametrize(
        "url",
        [
            "http://files.jobnimbus.com/photo.jpg",
            "https://evil.example/photo.jpg",
            "https://jobnimbus.com/photo.jpg",
            "https://files.jobnimbus.com.evil.example/photo.jpg",
            "https://evil-jobnimbus.com/photo.jpg",
            "https://notjobnimbus.com/photo.jpg",
            "https://files.jobnimbus.com@evil.example/photo.jpg",
            "https://user:pass@files.jobnimbus.com/photo.jpg",
            "//files.jobnimbus.com/photo.jpg",
            "/photo.jpg",
            "ftp://files.jobnimbus.com/photo.jpg",
            "file:///etc/passwd",
            "not a url",
            "",
        ],
    )
    async def test_refuses_a_location_that_is_not_https_on_jobnimbus_com(
        self, router: respx.MockRouter, client: JobNimbusClient, url: str
    ) -> None:
        with pytest.raises(UnexpectedResponseError, match="wasn't fetched"):
            await client.download(url, max_bytes=1000)
        assert router.calls.call_count == 0

    @pytest.mark.parametrize("host", ["files.jobnimbus.com", "cdn.files.jobnimbus.com", "FILES.JobNimbus.com"])
    async def test_accepts_jobnimbus_com_hosts(
        self, router: respx.MockRouter, client: JobNimbusClient, host: str
    ) -> None:
        router.get(f"https://{host.lower()}/a.txt").respond(200, content=b"ok")
        assert (await client.download(f"https://{host}/a.txt", max_bytes=10)).data == b"ok"

    async def test_the_refusal_names_the_host_but_not_the_signed_query(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        with pytest.raises(UnexpectedResponseError) as caught:
            await client.download("https://evil.example/a.jpg?Signature=secretsig", max_bytes=1000)
        assert "evil.example" in caught.value.message
        assert "secretsig" not in caught.value.message

    async def test_a_declared_size_over_the_limit_is_refused(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get(FILE_PATH_URL).respond(200, content=b"x" * 2048)
        with pytest.raises(InputError, match=r"larger than the .* MB limit"):
            await client.download(FILE_URL, max_bytes=1024)

    async def test_the_limit_in_the_message_is_in_megabytes_and_names_the_setting(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get(FILE_PATH_URL).respond(200, content=b"x" * (1024 * 1024 + 1))
        with pytest.raises(InputError, match=r"larger than the 1 MB limit.*JOBNIMBUS_MAX_FILE_MB"):
            await client.download(FILE_URL, max_bytes=1024 * 1024)

    async def test_a_body_that_grows_past_the_limit_without_a_declared_size_is_aborted(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        sent: list[int] = []

        async def body() -> AsyncIterator[bytes]:
            for _ in range(100):
                sent.append(1)
                yield b"x" * 100

        router.get(FILE_PATH_URL).mock(side_effect=lambda _request: Response(200, content=body()))
        with pytest.raises(InputError, match=r"MB limit"):
            await client.download(FILE_URL, max_bytes=450)
        assert len(sent) < 100

    async def test_a_file_exactly_at_the_limit_is_downloaded(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get(FILE_PATH_URL).respond(200, content=b"x" * 500)
        assert len((await client.download(FILE_URL, max_bytes=500)).data) == 500

    async def test_an_error_from_the_file_server_says_the_link_may_have_expired(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get(FILE_PATH_URL).respond(403)
        with pytest.raises(JobNimbusApiError, match=r"HTTP 403.*expired") as caught:
            await client.download(FILE_URL, max_bytes=10)
        assert caught.value.status == 403

    async def test_a_redirect_from_the_file_server_is_not_followed(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get(FILE_PATH_URL).respond(302, headers={"Location": "https://evil.example/steal"})
        elsewhere = router.get("https://evil.example/steal").respond(200, content=b"x")
        with pytest.raises(JobNimbusApiError, match="HTTP 302"):
            await client.download(FILE_URL, max_bytes=10)
        assert not elsewhere.called

    async def test_a_dropped_connection_is_a_transport_error(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        router.get(FILE_PATH_URL).mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(TransportError, match="Couldn't download the file"):
            await client.download(FILE_URL, max_bytes=10)
