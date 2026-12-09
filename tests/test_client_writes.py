"""The client's write path for PUT, and the longer timeout a file upload may ask for."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from jobnimbus_mcp.client import JobNimbusClient
from jobnimbus_mcp.errors import ServerError, TransportError

from . import payloads


class TestPut:
    async def test_put_sends_the_partial_body_with_skip_and_actor(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.put("/jobs/job1").respond(json={"jnid": "job1", "cf_string_1": "Metal"})
        answer = await client.put("jobs/job1", {"cf_string_1": "Metal"})
        assert answer == {"jnid": "job1", "cf_string_1": "Metal"}
        request = route.calls.last.request
        assert json.loads(request.content) == {"cf_string_1": "Metal"}
        assert request.url.params["skip"] == "automation,notification"
        assert request.url.params["actor"] == payloads.ACTOR_EMAIL

    async def test_put_is_not_repeated_after_a_server_error(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.put("/jobs/job1").respond(500, json={"message": "boom"})
        with pytest.raises(ServerError, match="may or may not have been saved"):
            await client.put("jobs/job1", {"cf_string_1": "Metal"})
        assert route.call_count == 1

    async def test_put_is_not_repeated_after_a_timeout(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.put("/jobs/job1").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(TransportError, match="may or may not have been saved"):
            await client.put("jobs/job1", {"cf_string_1": "Metal"})
        assert route.call_count == 1

    async def test_put_is_repeated_when_jobnimbus_refused_it_with_429(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.put("/jobs/job1").mock(
            side_effect=[httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, json={"jnid": "job1"})]
        )
        assert await client.put("jobs/job1", {"cf_string_1": "Metal"}) == {"jnid": "job1"}
        assert route.call_count == 2

    async def test_put_is_repeated_when_nothing_was_sent(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.put("/jobs/job1").mock(
            side_effect=[httpx.ConnectError("refused"), httpx.Response(200, json={"jnid": "job1"})]
        )
        assert await client.put("jobs/job1", {"cf_string_1": "Metal"}) == {"jnid": "job1"}
        assert route.call_count == 2


class TestPostTimeout:
    async def test_a_post_can_ask_for_a_longer_timeout(self, router: respx.MockRouter, client: JobNimbusClient) -> None:
        route = router.post("/files").respond(json={"jnid": "fil1"})
        await client.post("files", {"filename": "a.pdf"}, timeout_seconds=90)
        timeout = route.calls.last.request.extensions["timeout"]
        assert (timeout["read"], timeout["write"], timeout["connect"]) == (90, 90, 10.0)

    async def test_without_one_the_usual_timeout_applies(
        self, router: respx.MockRouter, client: JobNimbusClient
    ) -> None:
        route = router.post("/files").respond(json={"jnid": "fil1"})
        await client.post("files", {"filename": "a.pdf"})
        assert route.calls.last.request.extensions["timeout"]["read"] == 20.0
