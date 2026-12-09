from __future__ import annotations

import json
import stat
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from httpx import Response

from jobnimbus_mcp.client import JobNimbusClient
from jobnimbus_mcp.config import Settings
from jobnimbus_mcp.errors import InputError, NotFoundError, UnexpectedResponseError
from jobnimbus_mcp.files import INLINE_IMAGE_MAX_BYTES
from jobnimbus_mcp.schema import SchemaCache
from jobnimbus_mcp.service import HISTORY_SCAN_LIMIT, JobNimbusService

from . import payloads
from .conftest import fixed_clock
from .pdfs import make_locked_pdf, make_pdf

NY = ZoneInfo("America/New_York")
FILE_ID = "fil0000000000000001"
FILE_HOST = "https://files.jobnimbus.com"
FILE_URL = f"{FILE_HOST}/signed/{FILE_ID}?Signature=abc123"
FILE_PATH_URL = f"{FILE_HOST}/signed/{FILE_ID}"

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_HEAD = b"\xff\xd8\xff\xe0"

ServiceFactory = Callable[..., JobNimbusService]


@pytest.fixture
def make_service(client: JobNimbusClient, settings: Settings) -> ServiceFactory:
    def build(**changes: Any) -> JobNimbusService:
        service_settings = replace(settings, **changes) if changes else settings
        return JobNimbusService(
            client, service_settings, SchemaCache(client, ttl_seconds=900, clock=fixed_clock), clock=fixed_clock
        )

    return build


@pytest.fixture
def service(schema_routes: respx.MockRouter, make_service: ServiceFactory) -> JobNimbusService:
    return make_service()


def names_in(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def filter_of(call: Any) -> dict[str, Any]:
    return json.loads(call.request.url.params["filter"])  # type: ignore[no-any-return]


def serve_file(
    router: respx.MockRouter,
    body: bytes,
    *,
    content_type: str | None = None,
    disposition: str | None = None,
    file_id: str = FILE_ID,
) -> respx.Route:
    """Mock the two steps of a download: the API's 302, then the file server. Returns the file server's route."""
    router.get(f"/files/{file_id}").respond(302, headers={"Location": FILE_URL})
    headers = {}
    if content_type:
        headers["Content-Type"] = content_type
    if disposition:
        headers["Content-Disposition"] = disposition
    return router.get(FILE_PATH_URL).respond(200, content=body, headers=headers)


# --------------------------------------------------------------------------------------------------------
# list_files
# --------------------------------------------------------------------------------------------------------


class TestListFiles:
    @pytest.fixture
    def files_route(self, schema_routes: respx.MockRouter) -> respx.Route:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        return schema_routes.get("/files").respond(json=payloads.results(payloads.file_record(), key="files"))

    async def test_a_job_jnid_filters_on_the_related_id_newest_first(
        self, service: JobNimbusService, files_route: respx.Route
    ) -> None:
        listing = await service.list_files(job=payloads.JOB_ID)
        params = files_route.calls.last.request.url.params
        assert filter_of(files_route.calls.last) == {"must": [{"term": {"related.id": payloads.JOB_ID}}]}
        assert (params["size"], params["from"]) == ("25", "0")
        assert (params["sort_field"], params["sort_direction"]) == ("date_created", "desc")
        assert listing.subject.id == payloads.JOB_ID
        assert (listing.subject.name, listing.subject.number, listing.subject.type) == (
            "Smith Residence",
            "1234",
            "job",
        )
        assert listing.file_type is None
        assert [f.filename for f in listing.files.items] == ["Beacon-agreement-signed.pdf"]

    async def test_a_job_number_is_resolved_like_get_job(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job()))
        files = schema_routes.get("/files").respond(json=payloads.results(key="files"))
        listing = await service.list_files(job="1234")
        assert filter_of(files.calls.last) == {"must": [{"term": {"related.id": payloads.JOB_ID}}]}
        assert listing.subject.id == payloads.JOB_ID
        assert listing.files.items == ()

    async def test_a_contact_filters_on_the_contact_id(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
        files = schema_routes.get("/files").respond(json=payloads.results(payloads.file_record(), key="files"))
        listing = await service.list_files(contact=payloads.CONTACT_ID)
        assert filter_of(files.calls.last) == {"must": [{"term": {"related.id": payloads.CONTACT_ID}}]}
        assert (listing.subject.id, listing.subject.name, listing.subject.type) == (
            payloads.CONTACT_ID,
            "Jane Smith",
            "contact",
        )

    async def test_an_unknown_contact_is_not_found(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/contacts/nobody").respond(404)
        files = schema_routes.get("/files").respond(json=payloads.results(key="files"))
        with pytest.raises(NotFoundError):
            await service.list_files(contact="nobody")
        assert not files.called

    async def test_a_file_type_adds_a_record_type_clause_using_the_type_id(
        self, service: JobNimbusService, files_route: respx.Route
    ) -> None:
        listing = await service.list_files(job=payloads.JOB_ID, file_type=" photo ")
        assert filter_of(files_route.calls.last) == {
            "must": [{"term": {"related.id": payloads.JOB_ID}}, {"term": {"record_type": 2}}]
        }
        assert listing.file_type == "Photo"

    async def test_an_unknown_or_inactive_file_type_lists_the_valid_ones_and_asks_nothing(
        self, service: JobNimbusService, files_route: respx.Route
    ) -> None:
        for name in ("Blueprint", "Old Scans"):
            with pytest.raises(InputError, match=r"Valid file types: 'Document', 'Photo'"):
                await service.list_files(job=payloads.JOB_ID, file_type=name)
        assert not files_route.called

    async def test_exactly_one_of_job_and_contact_is_needed(
        self, service: JobNimbusService, files_route: respx.Route
    ) -> None:
        with pytest.raises(InputError, match="Pass `job`"):
            await service.list_files()
        with pytest.raises(InputError, match="not both"):
            await service.list_files(job=payloads.JOB_ID, contact=payloads.CONTACT_ID)
        assert not files_route.called

    @pytest.mark.parametrize(("limit", "offset"), [(0, 0), (101, 0), (10, -1), (100, 9950)])
    async def test_paging_arguments_are_checked(
        self, service: JobNimbusService, files_route: respx.Route, limit: int, offset: int
    ) -> None:
        with pytest.raises(InputError):
            await service.list_files(job=payloads.JOB_ID, limit=limit, offset=offset)
        assert not files_route.called

    async def test_paging_passes_through_and_reports_more(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        files = schema_routes.get("/files").respond(
            json=payloads.results(payloads.file_record(), count=30, key="files")
        )
        listing = await service.list_files(job=payloads.JOB_ID, limit=1, offset=10)
        params = files.calls.last.request.url.params
        assert (params["size"], params["from"]) == ("1", "10")
        assert (listing.files.total, listing.files.offset, listing.files.next_offset) == (30, 10, 11)

    async def test_photo_sizes_are_marked_approximate_and_descriptions_are_kept(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        photo = payloads.file_record(
            "fil2", filename="roof.jpg", content_type="image/jpeg", record_type_name="Photo", description="North slope"
        )
        schema_routes.get("/files").respond(json=payloads.results(payloads.file_record(), photo, key="files"))
        listing = await service.list_files(job=payloads.JOB_ID)
        document, picture = listing.files.items
        assert (document.size_is_approximate, document.description) == (False, None)
        assert (picture.size_is_approximate, picture.description) == (True, "North slope")


class TestGetJobPointsToListFiles:
    async def test_more_files_than_shown_adds_a_pointer(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        schema_routes.get("/files").respond(json=payloads.results(payloads.file_record(), count=40, key="files"))
        dossier = await service.get_job(payloads.JOB_ID, include=("files",))
        assert dossier.files is not None
        assert dossier.files.note is not None
        assert "1 of 40 files are shown" in dossier.files.note
        assert f"jobnimbus_list_files with job={payloads.JOB_ID}" in dossier.files.note

    async def test_all_files_shown_adds_no_pointer(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        schema_routes.get("/files").respond(json=payloads.results(payloads.file_record(), key="files"))
        dossier = await service.get_job(payloads.JOB_ID, include=("files",))
        assert dossier.files is not None
        assert dossier.files.note is None


# --------------------------------------------------------------------------------------------------------
# read_file
# --------------------------------------------------------------------------------------------------------


class TestReadFileFlow:
    async def test_asks_the_api_for_the_link_with_the_key_then_fetches_it_without(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        api = schema_routes.get(f"/files/{FILE_ID}").respond(302, headers={"Location": FILE_URL})
        cdn = schema_routes.get(FILE_PATH_URL).respond(200, content=b"hello", headers={"Content-Type": "text/plain"})
        content = await service.read_file(FILE_ID)
        assert api.calls.last.request.headers["Authorization"] == "Bearer test-key-123"
        assert "authorization" not in {name.lower() for name in cdn.calls.last.request.headers}
        assert content.text == "hello"

    async def test_a_location_outside_jobnimbus_com_is_refused_and_never_fetched(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/files/{FILE_ID}").respond(302, headers={"Location": "https://evil.example/steal"})
        elsewhere = schema_routes.get("https://evil.example/steal").respond(200, content=b"x")
        with pytest.raises(UnexpectedResponseError, match=r"evil\.example"):
            await service.read_file(FILE_ID)
        assert not elsewhere.called

    async def test_a_plain_http_location_is_refused(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/files/{FILE_ID}").respond(302, headers={"Location": "http://files.jobnimbus.com/a"})
        with pytest.raises(UnexpectedResponseError, match="https"):
            await service.read_file(FILE_ID)

    async def test_an_unknown_file_is_not_found(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/files/{FILE_ID}").respond(404)
        with pytest.raises(NotFoundError):
            await service.read_file(FILE_ID)

    async def test_bad_arguments_are_rejected_before_any_request(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        for call in (
            service.read_file("../account"),
            service.read_file(FILE_ID, max_chars=999),
            service.read_file(FILE_ID, max_chars=200_001),
            service.read_file(FILE_ID, pdf_pages="two"),
        ):
            with pytest.raises(InputError):
                await call
        assert schema_routes.calls.call_count == 0

    async def test_a_file_over_the_size_limit_is_aborted(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, b"x" * (1024 * 1024 + 1), content_type="application/zip")
        with pytest.raises(InputError, match=r"larger than the 1 MB limit"):
            await make_service(max_file_mb=1).read_file(FILE_ID)


class TestReadFileKinds:
    async def test_a_small_image_is_returned_as_bytes_with_its_type(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, PNG, content_type="image/png", disposition='attachment; filename="roof north.png"')
        content = await service.read_file(FILE_ID)
        assert (content.kind, content.content_type, content.filename) == ("image", "image/png", "roof north.png")
        assert content.image == PNG
        assert content.size_bytes == len(PNG)
        assert content.text is None
        assert content.notes == ()

    async def test_an_image_the_server_calls_a_download_is_still_recognized(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, JPEG_HEAD + b"\x00" * 50, content_type="application/octet-stream")
        content = await service.read_file(FILE_ID)
        assert (content.kind, content.content_type) == ("image", "image/jpeg")
        assert content.image is not None

    async def test_a_big_image_is_not_inlined_and_the_note_offers_save(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, JPEG_HEAD + b"\x00" * (INLINE_IMAGE_MAX_BYTES + 10), content_type="image/jpeg")
        content = await service.read_file(FILE_ID)
        assert content.kind == "image"
        assert content.image is None
        (note,) = content.notes
        assert "over the 3.5 MB limit for showing an image here" in note
        assert "isn't shown" in note
        assert "JOBNIMBUS_DOWNLOAD_DIR" in note

    async def test_when_a_download_folder_is_set_the_note_says_to_call_again_with_save(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter, tmp_path: Path
    ) -> None:
        serve_file(schema_routes, JPEG_HEAD + b"\x00" * (INLINE_IMAGE_MAX_BYTES + 10), content_type="image/jpeg")
        content = await make_service(download_dir=tmp_path).read_file(FILE_ID)
        assert f"Call again with save=true to save it to {tmp_path}" in content.notes[0]

    async def test_a_pdf_is_read_page_by_page_with_labels(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, make_pdf("Roof estimate", "Terms and conditions"), content_type="application/pdf")
        content = await service.read_file(FILE_ID)
        assert content.kind == "pdf"
        assert content.text == "--- Page 1 of 2 ---\nRoof estimate\n\n--- Page 2 of 2 ---\nTerms and conditions"
        assert (content.pages, content.page_count, content.notes) == ("1-2", 2, ())

    async def test_pdf_pages_picks_pages(self, service: JobNimbusService, schema_routes: respx.MockRouter) -> None:
        serve_file(schema_routes, make_pdf("one", "two", "three", "four"), content_type="application/pdf")
        content = await service.read_file(FILE_ID, pdf_pages="2,4")
        assert content.pages == "2,4"
        assert content.text is not None
        assert "two" in content.text
        assert "four" in content.text
        assert "three" not in content.text

    async def test_a_pdf_page_past_the_end_is_an_input_error(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, make_pdf("one"), content_type="application/pdf")
        with pytest.raises(InputError, match="page 3, but this PDF has 1 page"):
            await service.read_file(FILE_ID, pdf_pages="3")

    async def test_a_long_pdf_stops_at_max_chars_and_says_how_to_read_on(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, make_pdf(*("word " * 100 for _ in range(5))), content_type="application/pdf")
        content = await service.read_file(FILE_ID, max_chars=1000)
        assert content.pages == "1"
        assert content.page_count == 5
        assert "Stopped before page 2-5" in content.notes[0]
        assert "pdf_pages='2-5'" in content.notes[0]
        assert content.text is not None
        assert len(content.text) <= 1000

    async def test_a_scanned_pdf_has_no_text_and_the_note_says_so_and_offers_save(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, make_pdf("", ""), content_type="application/pdf")
        content = await service.read_file(FILE_ID)
        assert content.text is None
        assert content.pages == "1-2"
        assert "probably a scanned PDF" in content.notes[0]
        assert "JOBNIMBUS_DOWNLOAD_DIR" in content.notes[0]

    async def test_a_password_protected_pdf_is_explained(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, make_locked_pdf("secret"), content_type="application/pdf")
        content = await service.read_file(FILE_ID)
        assert content.text is None
        assert "password-protected" in content.notes[0]

    async def test_a_damaged_pdf_is_explained_not_raised(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, b"%PDF-1.4 truncated", content_type="application/pdf")
        content = await service.read_file(FILE_ID)
        assert content.text is None
        assert "couldn't be read" in content.notes[0]

    @pytest.mark.parametrize(
        ("content_type", "name"),
        [("text/plain; charset=utf-8", "a.txt"), ("text/csv", "a.csv"), ("application/json", "a.json")],
    )
    async def test_text_like_files_are_decoded(
        self, service: JobNimbusService, schema_routes: respx.MockRouter, content_type: str, name: str
    ) -> None:
        serve_file(schema_routes, "col1,col2\ncafé,2\n".encode(), content_type=content_type)
        content = await service.read_file(FILE_ID)
        assert content.kind == "text"
        assert content.text == "col1,col2\ncafé,2\n"
        assert content.notes == ()

    async def test_bytes_that_are_not_utf8_are_replaced_not_fatal(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, b"price \xa3100", content_type="text/plain")
        assert (await service.read_file(FILE_ID)).text == "price �100"

    async def test_long_text_is_cut_at_max_chars_with_a_note(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, b"a" * 5000, content_type="text/plain")
        content = await service.read_file(FILE_ID, max_chars=2000)
        assert content.text == "a" * 2000
        assert "first 2,000 of 5,000 characters" in content.notes[0]

    async def test_other_files_are_not_extracted_and_the_note_says_what_they_are(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        serve_file(schema_routes, b"PK\x03\x04 zip bytes", content_type="application/zip")
        content = await service.read_file(FILE_ID)
        assert (content.kind, content.text, content.image) == ("other", None, None)
        assert "Nothing can be read from a application/zip file" in content.notes[0]
        assert "JOBNIMBUS_DOWNLOAD_DIR" in content.notes[0]


class TestReadFileSave:
    async def test_save_without_a_download_folder_explains_how_to_set_one_and_downloads_nothing(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        with pytest.raises(InputError) as caught:
            await service.read_file(FILE_ID, save=True)
        assert "JOBNIMBUS_DOWNLOAD_DIR" in caught.value.message
        assert "configure --download-dir" in caught.value.message
        assert schema_routes.calls.call_count == 0

    async def test_save_writes_the_file_and_returns_its_path(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter, tmp_path: Path
    ) -> None:
        folder = tmp_path / "new" / "downloads"
        serve_file(
            schema_routes,
            b"%PDF-bytes",
            content_type="application/pdf",
            disposition='attachment; filename="contract.pdf"',
        )
        content = await make_service(download_dir=folder).read_file(FILE_ID, save=True)
        assert content.saved_to == str(folder / "contract.pdf")
        assert (folder / "contract.pdf").read_bytes() == b"%PDF-bytes"
        if sys.platform != "win32":
            assert stat.S_IMODE((folder / "contract.pdf").stat().st_mode) == 0o600

    async def test_saving_never_overwrites_an_earlier_download(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter, tmp_path: Path
    ) -> None:
        serve_file(schema_routes, b"v1", content_type="text/plain", disposition='attachment; filename="a.txt"')
        service = make_service(download_dir=tmp_path)
        first = await service.read_file(FILE_ID, save=True)
        second = await service.read_file(FILE_ID, save=True)
        assert (first.saved_to, second.saved_to) == (str(tmp_path / "a.txt"), str(tmp_path / "a (1).txt"))

    async def test_a_hostile_file_name_stays_inside_the_download_folder(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter, tmp_path: Path
    ) -> None:
        folder = tmp_path / "downloads"
        serve_file(
            schema_routes,
            b"data",
            content_type="application/zip",
            disposition='attachment; filename="../../outside/evil.sh"',
        )
        content = await make_service(download_dir=folder).read_file(FILE_ID, save=True)
        assert content.filename == "evil.sh"
        assert content.saved_to == str(folder / "evil.sh")
        assert not (tmp_path / "outside").exists()

    async def test_without_a_name_in_the_response_the_file_id_and_a_guessed_extension_are_used(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter, tmp_path: Path
    ) -> None:
        serve_file(schema_routes, make_pdf("hello"), content_type="application/pdf")
        content = await make_service(download_dir=tmp_path).read_file(FILE_ID, save=True)
        assert content.filename == f"{FILE_ID}.pdf"
        assert (tmp_path / f"{FILE_ID}.pdf").is_file()

    async def test_save_also_returns_the_content_and_drops_the_save_hint(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter, tmp_path: Path
    ) -> None:
        serve_file(schema_routes, b"PK zip", content_type="application/zip", disposition='attachment; filename="a.zip"')
        content = await make_service(download_dir=tmp_path).read_file(FILE_ID, save=True)
        assert content.kind == "other"
        assert content.saved_to is not None
        assert "save=true" not in content.notes[0]

    async def test_a_download_folder_that_cannot_be_used_is_an_input_error(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter, tmp_path: Path
    ) -> None:
        blocker = tmp_path / "not-a-folder"
        blocker.write_text("x")
        serve_file(schema_routes, b"data", content_type="text/plain")
        with pytest.raises(InputError, match="Couldn't save the file"):
            await make_service(download_dir=blocker / "inside").read_file(FILE_ID, save=True)

    async def test_nothing_is_written_without_save(
        self, make_service: ServiceFactory, schema_routes: respx.MockRouter, tmp_path: Path
    ) -> None:
        serve_file(schema_routes, b"data", content_type="text/plain")
        content = await make_service(download_dir=tmp_path).read_file(FILE_ID)
        assert content.saved_to is None
        assert names_in(tmp_path) == []


# --------------------------------------------------------------------------------------------------------
# get_job_history
# --------------------------------------------------------------------------------------------------------

ROOF_CHANGE = "Job Updated by Alex Rivera\nRoof Type: Shingle => Metal"
T1, T2, T3, T4 = 1_796_000_000, 1_796_100_000, 1_796_200_000, 1_796_300_000


def sample_history() -> list[dict[str, Any]]:
    """Newest first, like the API returns it."""
    return [
        payloads.change_activity(
            "Job Updated by Dana Reyes\nSquare Feet: 2400 => 2600\nPermit Number:  => P-2026-0042",
            "act4",
            at=T4,
        ),
        payloads.change_activity(
            "Status changed from Old Label to Older Label",
            "act3",
            record_type_name="Status Changed",
            at=T3,
            old_status=101,
            new_status=102,
        ),
        payloads.change_activity("Job Updated\nRoof Type: Tile => Shingle", "act2", at=T2),
        payloads.change_activity(
            "Job Updated by Alex Rivera\n"
            "Stage Date changed: Lead date was cleared (was 3/1/2026)\n"
            "Description: old => new",
            "act1",
            at=T1,
        ),
    ]


class TestJobHistory:
    @pytest.fixture
    def history_route(self, schema_routes: respx.MockRouter) -> respx.Route:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        return schema_routes.get("/activities").mock(side_effect=_paged(sample_history()))

    async def test_fetches_only_change_activities_of_this_job_newest_first(
        self, service: JobNimbusService, history_route: respx.Route
    ) -> None:
        await service.get_job_history(payloads.JOB_ID)
        call = history_route.calls.last
        assert filter_of(call) == {
            "must": [
                {"term": {"primary.id": payloads.JOB_ID}},
                {"terms": {"record_type_name": ["Job Modified", "Status Changed", "Job Status Changed"]}},
            ]
        }
        assert (call.request.url.params["sort_field"], call.request.url.params["sort_direction"]) == (
            "date_created",
            "desc",
        )

    async def test_a_job_number_is_resolved_first(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results(payloads.job()))
        activities = schema_routes.get("/activities").mock(side_effect=_paged([]))
        history = await service.get_job_history("1234")
        assert filter_of(activities.calls.last)["must"][0] == {"term": {"primary.id": payloads.JOB_ID}}
        assert (history.job.id, history.job.number) == (payloads.JOB_ID, "1234")
        assert history.changes.items == ()

    async def test_every_changed_field_is_its_own_entry_newest_first(
        self, service: JobNimbusService, history_route: respx.Route
    ) -> None:
        history = await service.get_job_history(payloads.JOB_ID)
        assert [(c.activity_id, c.kind, c.field, c.old, c.new, c.author) for c in history.changes.items] == [
            ("act4", "field", "Square Feet", "2400", "2600", "Dana Reyes"),
            ("act4", "field", "Permit Number", None, "P-2026-0042", "Dana Reyes"),
            ("act3", "status", "Status", "Estimate Sent", "Permit Review", "System"),
            ("act2", "field", "Roof Type", "Tile", "Shingle", "System"),
            ("act1", "text", None, None, None, "Alex Rivera"),
            ("act1", "field", "Description", "old", "new", "Alex Rivera"),
        ]
        assert history.changes.total == 6
        assert history.field is None
        assert history.since is None

    async def test_status_changes_use_current_names_from_the_status_ids(
        self, service: JobNimbusService, history_route: respx.Route
    ) -> None:
        history = await service.get_job_history(payloads.JOB_ID, field="status")
        (change,) = history.changes.items
        assert (change.old, change.new) == ("Estimate Sent", "Permit Review")
        assert "Old Label" not in json.dumps([change.old, change.new])

    async def test_paging_happens_in_memory(self, service: JobNimbusService, history_route: respx.Route) -> None:
        first = await service.get_job_history(payloads.JOB_ID, limit=2)
        second = await service.get_job_history(payloads.JOB_ID, limit=2, offset=2)
        last = await service.get_job_history(payloads.JOB_ID, limit=2, offset=4)
        assert [c.field for c in first.changes.items] == ["Square Feet", "Permit Number"]
        assert (first.changes.total, first.changes.next_offset) == (6, 2)
        assert [c.field for c in second.changes.items] == ["Status", "Roof Type"]
        assert second.changes.next_offset == 4
        assert [c.kind for c in last.changes.items] == ["text", "field"]
        assert last.changes.next_offset is None
        assert history_route.calls.last.request.url.params["size"] == "1000"

    @pytest.mark.parametrize(("limit", "offset"), [(0, 0), (101, 0), (5, -1)])
    async def test_paging_arguments_are_checked(
        self, service: JobNimbusService, history_route: respx.Route, limit: int, offset: int
    ) -> None:
        with pytest.raises(InputError):
            await service.get_job_history(payloads.JOB_ID, limit=limit, offset=offset)
        assert not history_route.called

    @pytest.mark.parametrize("name", ["Roof Type", "roof  type", "cf_string_1"])
    async def test_a_custom_field_is_found_by_name_or_key(
        self, service: JobNimbusService, history_route: respx.Route, name: str
    ) -> None:
        history = await service.get_job_history(payloads.JOB_ID, field=name)
        assert history.field == "Roof Type"
        assert [(c.old, c.new) for c in history.changes.items] == [("Tile", "Shingle")]

    async def test_a_custom_field_without_logged_changes_gives_an_empty_history(
        self, service: JobNimbusService, history_route: respx.Route
    ) -> None:
        history = await service.get_job_history(payloads.JOB_ID, field="Inspection Date")
        assert history.field == "Inspection Date"
        assert history.changes.items == ()
        assert history.changes.total == 0

    async def test_a_standard_field_that_appears_in_the_history_is_accepted(
        self, service: JobNimbusService, history_route: respx.Route
    ) -> None:
        history = await service.get_job_history(payloads.JOB_ID, field="description")
        assert history.field == "Description"
        assert [(c.old, c.new) for c in history.changes.items] == [("old", "new")]

    async def test_status_is_matched_case_insensitively(
        self, service: JobNimbusService, history_route: respx.Route
    ) -> None:
        history = await service.get_job_history(payloads.JOB_ID, field=" STATUS ")
        assert history.field == "Status"
        assert [c.kind for c in history.changes.items] == ["status"]

    async def test_an_unknown_field_is_an_input_error_listing_the_options(
        self, service: JobNimbusService, history_route: respx.Route
    ) -> None:
        with pytest.raises(InputError) as caught:
            await service.get_job_history(payloads.JOB_ID, field="Roof Colour")
        message = caught.value.message
        assert "There is no job custom field 'Roof Colour'" in message
        assert "Fields with a logged change on this job:" in message
        for name in ("Status", "Roof Type", "Square Feet", "Description"):
            assert f"'{name}'" in message

    async def test_since_becomes_a_date_range_in_the_filter(
        self, service: JobNimbusService, history_route: respx.Route
    ) -> None:
        history = await service.get_job_history(payloads.JOB_ID, since="2026-11-01")
        expected = int(datetime(2026, 11, 1, tzinfo=NY).timestamp())
        assert filter_of(history_route.calls.last)["must"][-1] == {"range": {"date_created": {"gte": expected}}}
        assert history.since == datetime(2026, 11, 1, tzinfo=NY)

    async def test_a_bad_since_is_an_input_error(self, service: JobNimbusService, history_route: respx.Route) -> None:
        with pytest.raises(InputError, match="ISO 8601"):
            await service.get_job_history(payloads.JOB_ID, since="last week")

    async def test_a_very_long_history_is_cut_and_the_note_says_so(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        many = [
            payloads.change_activity(f"Job Updated\nSquare Feet: {n} => {n + 1}", f"act{n:05d}", at=T4 - n)
            for n in range(HISTORY_SCAN_LIMIT + 1)
        ]
        schema_routes.get("/activities").mock(side_effect=_paged(many))
        history = await service.get_job_history(payloads.JOB_ID, limit=100)
        assert history.changes.total == HISTORY_SCAN_LIMIT
        assert history.changes.total_is_exact is False
        assert history.changes.note is not None
        assert f"newest {HISTORY_SCAN_LIMIT:,}" in history.changes.note

    async def test_a_history_of_exactly_the_scan_limit_is_not_called_cut(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
        exact = [
            payloads.change_activity("Job Updated\nSquare Feet: 1 => 2", f"act{n:05d}", at=T4 - n)
            for n in range(HISTORY_SCAN_LIMIT)
        ]
        schema_routes.get("/activities").mock(side_effect=_paged(exact))
        history = await service.get_job_history(payloads.JOB_ID, limit=10)
        assert (history.changes.total, history.changes.total_is_exact, history.changes.note) == (
            HISTORY_SCAN_LIMIT,
            True,
            None,
        )

    async def test_an_unknown_job_is_an_input_error_and_no_activities_are_fetched(
        self, service: JobNimbusService, schema_routes: respx.MockRouter
    ) -> None:
        schema_routes.get("/jobs").respond(json=payloads.results())
        schema_routes.get("/jobs/9999").respond(404)
        activities = schema_routes.get("/activities").mock(side_effect=_paged([]))
        with pytest.raises(InputError, match="No job has the jnid or number '9999'"):
            await service.get_job_history("9999")
        assert not activities.called


def _paged(records: list[dict[str, Any]]) -> Callable[[httpx.Request], Response]:
    """Answer like the activities endpoint: slice `records` by `from` and `size`."""

    def handler(request: httpx.Request) -> Response:
        start, size = int(request.url.params["from"]), int(request.url.params["size"])
        return Response(200, json={"count": len(records), "activity": records[start : start + size]})

    return handler
