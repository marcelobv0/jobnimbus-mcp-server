"""Uploading local files: which paths may be read, which file type is used, and what is posted."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from jobnimbus_mcp.errors import BadRequestError, InputError, TransportError, WritesDisabledError
from jobnimbus_mcp.files import classify
from jobnimbus_mcp.formatting import render_json, render_write
from jobnimbus_mcp.schema import AccountSchema
from jobnimbus_mcp.service import JobNimbusService
from jobnimbus_mcp.uploads import LocalFile, choose_file_type, load_upload

from . import payloads
from .conftest import NOW, ServiceFactory

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PDF = b"%PDF-1.4\n" + b"estimate body " * 40
MB = 1024 * 1024
NEW_FILE_ID = "fil0000000000000009"
needs_symlinks = pytest.mark.skipif(sys.platform == "win32", reason="Creating symbolic links needs extra rights.")


@pytest.fixture
def uploads(tmp_path: Path) -> Path:
    folder = tmp_path / "uploads"
    folder.mkdir()
    return folder


def make_file(folder: Path, name: str, data: bytes) -> Path:
    path = folder / name
    path.write_bytes(data)
    return path


def schema_with(file_types: list[dict[str, Any]]) -> AccountSchema:
    raw = payloads.account_settings()
    raw["fileTypes"] = file_types
    return AccountSchema.from_api(raw, payloads.account_users(), fetched_at=NOW)


def local(name: str, data: bytes) -> LocalFile:
    kind, media = classify(None, name, data)
    return LocalFile(filename=name, data=data, media_type=media, kind=kind)


# --------------------------------------------------------------------------------------------------------
# Which paths may be read
# --------------------------------------------------------------------------------------------------------


class TestLoadUpload:
    def test_a_file_inside_an_upload_folder_is_read(self, uploads: Path) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        loaded = load_upload(str(path), [uploads], 25 * MB)
        assert (loaded.filename, loaded.data, loaded.media_type, loaded.kind) == (
            "estimate.pdf",
            PDF,
            "application/pdf",
            "pdf",
        )
        assert loaded.is_image is False

    def test_an_image_is_recognized_by_its_bytes(self, uploads: Path) -> None:
        path = make_file(uploads, "roof.jpg", PNG)  # The name says JPEG, the bytes say PNG.
        loaded = load_upload(str(path), [uploads], 25 * MB)
        assert (loaded.media_type, loaded.kind, loaded.is_image) == ("image/png", "image", True)

    def test_a_file_in_a_subfolder_is_inside_the_folder(self, uploads: Path) -> None:
        (uploads / "job-1234").mkdir()
        path = make_file(uploads / "job-1234", "a.txt", b"hello")
        assert load_upload(str(path), [uploads], MB).filename == "a.txt"

    def test_any_of_several_folders_works(self, tmp_path: Path, uploads: Path) -> None:
        other = tmp_path / "other"
        other.mkdir()
        path = make_file(other, "b.txt", b"hello")
        assert load_upload(str(path), [uploads, other], MB).data == b"hello"

    def test_no_upload_folder_explains_how_to_set_one(self, uploads: Path) -> None:
        path = make_file(uploads, "a.txt", b"hello")
        with pytest.raises(InputError) as caught:
            load_upload(str(path), [], MB)
        assert "no upload folder is set" in caught.value.message
        assert "uvx jobnimbus-mcp-server configure --upload-dir PATH" in caught.value.message
        assert "JOBNIMBUS_UPLOAD_DIRS" in caught.value.message
        assert "restart Claude" in caught.value.message

    def test_a_file_outside_every_upload_folder_is_refused(self, tmp_path: Path, uploads: Path) -> None:
        outside = make_file(tmp_path, "secret.txt", b"top secret")
        with pytest.raises(InputError) as caught:
            load_upload(str(outside), [uploads], MB)
        assert "is outside the upload folders, so it wasn't read" in caught.value.message
        assert str(uploads.resolve()) in caught.value.message
        assert "--upload-dir PATH" in caught.value.message

    def test_a_folder_that_only_shares_a_name_prefix_is_outside(self, tmp_path: Path, uploads: Path) -> None:
        sibling = tmp_path / "uploads-evil"
        sibling.mkdir()
        path = make_file(sibling, "a.txt", b"hello")
        with pytest.raises(InputError, match="outside the upload folders"):
            load_upload(str(path), [uploads], MB)

    def test_dot_dot_that_climbs_out_of_the_folder_is_refused(self, tmp_path: Path, uploads: Path) -> None:
        (tmp_path / "private").mkdir()
        make_file(tmp_path / "private", "secret.txt", b"top secret")
        sneaky = f"{uploads}/../private/secret.txt"
        with pytest.raises(InputError, match="outside the upload folders"):
            load_upload(sneaky, [uploads], MB)

    def test_dot_dot_that_stays_inside_is_fine(self, uploads: Path) -> None:
        (uploads / "a").mkdir()
        (uploads / "b").mkdir()
        make_file(uploads / "b", "x.txt", b"hello")
        assert load_upload(f"{uploads}/a/../b/x.txt", [uploads], MB).filename == "x.txt"

    @needs_symlinks
    def test_a_link_inside_the_folder_that_points_outside_is_refused(self, tmp_path: Path, uploads: Path) -> None:
        secret = make_file(tmp_path, "secret.txt", b"top secret")
        link = uploads / "innocent.txt"
        link.symlink_to(secret)
        with pytest.raises(InputError, match="outside the upload folders"):
            load_upload(str(link), [uploads], MB)

    @needs_symlinks
    def test_a_link_to_a_folder_outside_is_refused(self, tmp_path: Path, uploads: Path) -> None:
        (tmp_path / "private").mkdir()
        make_file(tmp_path / "private", "secret.txt", b"top secret")
        (uploads / "shortcut").symlink_to(tmp_path / "private", target_is_directory=True)
        with pytest.raises(InputError, match="outside the upload folders"):
            load_upload(str(uploads / "shortcut" / "secret.txt"), [uploads], MB)

    @needs_symlinks
    def test_a_link_that_stays_inside_is_followed_and_keeps_its_own_name(self, uploads: Path) -> None:
        target = make_file(uploads, "IMG_0001.png", PNG)
        (uploads / "roof-front.png").symlink_to(target)
        loaded = load_upload(str(uploads / "roof-front.png"), [uploads], MB)
        assert (loaded.filename, loaded.data) == ("roof-front.png", PNG)

    @needs_symlinks
    def test_a_folder_named_by_a_link_still_has_to_resolve_inside(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        make_file(real, "a.txt", b"hello")
        alias = tmp_path / "alias"
        alias.symlink_to(real, target_is_directory=True)
        assert load_upload(str(alias / "a.txt"), [alias], MB).data == b"hello"

    def test_a_missing_file_is_named(self, uploads: Path) -> None:
        with pytest.raises(InputError, match=r"There is no file at .*nothing\.pdf\. Pass the file's full path"):
            load_upload(str(uploads / "nothing.pdf"), [uploads], MB)

    def test_a_relative_path_is_not_searched_for_in_the_upload_folders(
        self, uploads: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_file(uploads, "estimate.pdf", PDF)
        monkeypatch.chdir(tmp_path)
        with pytest.raises(InputError, match=r"There is no file at estimate\.pdf"):
            load_upload("estimate.pdf", [uploads], MB)

    def test_a_home_relative_path_is_expanded(
        self, tmp_path: Path, uploads: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_file(uploads, "a.txt", b"hello")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        assert load_upload("~/uploads/a.txt", [uploads], MB).data == b"hello"

    def test_an_empty_path_is_refused(self, uploads: Path) -> None:
        with pytest.raises(InputError, match="path is empty"):
            load_upload("   ", [uploads], MB)

    def test_a_folder_is_not_a_file(self, uploads: Path) -> None:
        (uploads / "photos").mkdir()
        with pytest.raises(InputError, match="isn't a regular file"):
            load_upload(str(uploads / "photos"), [uploads], MB)

    def test_the_upload_folder_itself_is_not_a_file(self, uploads: Path) -> None:
        with pytest.raises(InputError, match="isn't a regular file"):
            load_upload(str(uploads), [uploads], MB)

    def test_an_empty_file_is_refused(self, uploads: Path) -> None:
        path = make_file(uploads, "blank.txt", b"")
        with pytest.raises(InputError, match="is empty, so there is nothing to upload"):
            load_upload(str(path), [uploads], MB)

    def test_a_file_over_the_limit_is_refused_and_the_limit_is_inclusive(self, uploads: Path) -> None:
        path = make_file(uploads, "big.bin", b"x" * (MB + 1))
        with pytest.raises(InputError) as caught:
            load_upload(str(path), [uploads], MB)
        assert "is larger than the 1 MB limit" in caught.value.message
        assert "JOBNIMBUS_MAX_FILE_MB" in caught.value.message
        exact = make_file(uploads, "exact.bin", b"x" * MB)
        assert len(load_upload(str(exact), [uploads], MB).data) == MB

    def test_the_file_name_is_made_safe(self, uploads: Path) -> None:
        path = (
            make_file(uploads, "plan: v2?.txt", b"hello")
            if sys.platform != "win32"
            else make_file(uploads, "plan v2.txt", b"x")
        )
        assert ":" not in load_upload(str(path), [uploads], MB).filename

    def test_a_file_without_a_known_type_is_still_read(self, uploads: Path) -> None:
        path = make_file(uploads, "data.zzz", b"\x01\x02\x03")
        loaded = load_upload(str(path), [uploads], MB)
        assert (loaded.media_type, loaded.kind) == ("application/octet-stream", "other")


# --------------------------------------------------------------------------------------------------------
# Which file type is used
# --------------------------------------------------------------------------------------------------------


class TestChooseFileType:
    def test_an_image_defaults_to_photo(self) -> None:
        chosen = choose_file_type(
            AccountSchema.from_api(payloads.account_settings(), payloads.account_users(), fetched_at=NOW),
            None,
            local("roof.png", PNG),
        )
        assert (chosen.name, chosen.id) == ("Photo", 2)

    def test_anything_else_defaults_to_document(self) -> None:
        schema = AccountSchema.from_api(payloads.account_settings(), payloads.account_users(), fetched_at=NOW)
        assert choose_file_type(schema, "", local("estimate.pdf", PDF)).name == "Document"
        assert choose_file_type(schema, None, local("data.zzz", b"\x01")).name == "Document"

    def test_an_image_falls_back_to_document_when_the_account_has_no_photo_type(self) -> None:
        schema = schema_with([{"FileTypeId": 7, "TypeName": "Document", "IsActive": True}])
        assert choose_file_type(schema, None, local("roof.png", PNG)).id == 7

    def test_a_photo_type_that_is_turned_off_is_not_used(self) -> None:
        schema = schema_with(
            [
                {"FileTypeId": 1, "TypeName": "Document", "IsActive": True},
                {"FileTypeId": 2, "TypeName": "Photo", "IsActive": False},
            ]
        )
        assert choose_file_type(schema, None, local("roof.png", PNG)).name == "Document"

    def test_a_requested_type_is_matched_by_name_ignoring_case(self) -> None:
        schema = AccountSchema.from_api(payloads.account_settings(), payloads.account_users(), fetched_at=NOW)
        assert choose_file_type(schema, " document ", local("roof.png", PNG)).id == 1

    def test_an_unknown_type_lists_the_valid_ones(self) -> None:
        schema = AccountSchema.from_api(payloads.account_settings(), payloads.account_users(), fetched_at=NOW)
        with pytest.raises(
            InputError, match=r"There is no file type named 'Blueprint'. Valid file types: 'Document', 'Photo'\."
        ):
            choose_file_type(schema, "Blueprint", local("a.pdf", PDF))

    def test_a_type_that_is_turned_off_is_not_valid(self) -> None:
        schema = AccountSchema.from_api(payloads.account_settings(), payloads.account_users(), fetched_at=NOW)
        with pytest.raises(InputError, match="There is no file type named 'Old Scans'"):
            choose_file_type(schema, "Old Scans", local("a.pdf", PDF))

    def test_with_neither_default_a_type_is_required(self) -> None:
        schema = schema_with([{"FileTypeId": 5, "TypeName": "Contract", "IsActive": True}])
        with pytest.raises(InputError) as caught:
            choose_file_type(schema, None, local("a.pdf", PDF))
        assert "no 'Document' file type to use by default. Pass `file_type`" in caught.value.message
        assert "Valid file types: 'Contract'." in caught.value.message
        assert choose_file_type(schema, "contract", local("a.pdf", PDF)).id == 5

    def test_for_an_image_the_message_names_both_defaults(self) -> None:
        schema = schema_with([{"FileTypeId": 5, "TypeName": "Contract", "IsActive": True}])
        with pytest.raises(InputError, match="no 'Photo or Document' file type"):
            choose_file_type(schema, None, local("roof.png", PNG))

    def test_a_type_without_an_id_can_not_be_used(self) -> None:
        schema = schema_with([{"TypeName": "Document", "IsActive": True}])
        with pytest.raises(InputError, match="'Document' has no ID in the account settings"):
            choose_file_type(schema, None, local("a.pdf", PDF))


# --------------------------------------------------------------------------------------------------------
# The upload tool
# --------------------------------------------------------------------------------------------------------


def posts_to_files(router: respx.MockRouter) -> list[Any]:
    return [c for c in router.calls if c.request.method == "POST" and c.request.url.path == "/api1/files"]


def body_of(call: Any) -> dict[str, Any]:
    return json.loads(call.request.content)  # type: ignore[no-any-return]


@pytest.fixture
def upload_routes(schema_routes: respx.MockRouter) -> respx.MockRouter:
    """The job and contact, an empty file list, and a POST that answers like JobNimbus."""
    schema_routes.get(f"/jobs/{payloads.JOB_ID}").respond(json=payloads.job())
    schema_routes.get(f"/jobs/{payloads.JOB_ID_2}").respond(json=payloads.job(payloads.JOB_ID_2, number="1235"))
    schema_routes.get(f"/contacts/{payloads.CONTACT_ID}").respond(json=payloads.contact())
    schema_routes.get("/files", name="list_files").respond(json=payloads.results(key="files"))

    def answer(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "jnid": NEW_FILE_ID,
                "filename": sent["filename"],
                "content_type": "application/pdf",
                "size": 123,
                "record_type_name": "Document",
            },
        )

    schema_routes.post("/files").mock(side_effect=answer)
    return schema_routes


@pytest.fixture
def uploader(make_service: ServiceFactory, uploads: Path) -> JobNimbusService:
    return make_service(upload_dirs=(uploads,))


class TestUploadFile:
    async def test_the_post_body_has_the_spec_shape(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        await uploader.upload_file(path=str(path), job=payloads.JOB_ID, description="Signed estimate")
        (call,) = posts_to_files(upload_routes)
        assert body_of(call) == {
            "data": base64.b64encode(PDF).decode("ascii"),
            "filename": "estimate.pdf",
            "description": "Signed estimate",
            "related": [payloads.JOB_ID],
            "type": 1,
            "subtype": "job",
            "is_private": False,
        }
        assert call.request.url.params["skip"] == "automation,notification"
        assert call.request.url.params["actor"] == payloads.ACTOR_EMAIL

    async def test_the_description_is_left_out_when_there_is_none(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        await uploader.upload_file(path=str(path), job=payloads.JOB_ID, description="   ")
        assert "description" not in body_of(posts_to_files(upload_routes)[0])

    async def test_an_upload_may_wait_longer_than_a_usual_request(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        timeout = posts_to_files(upload_routes)[0].request.extensions["timeout"]
        assert timeout["read"] == 120.0
        listing = next(
            c for c in upload_routes.calls if c.request.url.path == "/api1/files" and c.request.method == "GET"
        )
        assert listing.request.extensions["timeout"]["read"] == 20.0

    async def test_the_result_names_the_file_type_size_record_and_jnid(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        result = await uploader.upload_file(path=str(path), job=payloads.JOB_ID, is_private=True)
        assert (result.kind, result.jnid, result.duplicate) == ("file", NEW_FILE_ID, False)
        assert (result.job.id, result.job.type, result.job.name) == (payloads.JOB_ID, "job", "Smith Residence")
        assert result.details == (
            ("Filename", "estimate.pdf"),
            ("Type", "Document"),
            ("Size", "569 bytes"),
            ("Private", "yes"),
        )
        text = render_write(result)
        assert text.startswith(
            "Uploaded estimate.pdf to Smith Residence #1234 (`job0000000000000001`) at 2026-12-05 10:00."
        )
        assert f"- jnid: `{NEW_FILE_ID}`" in text
        assert "- Type: Document" in text
        assert "- Size: 569 bytes" in text

    async def test_private_is_sent(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        await uploader.upload_file(path=str(path), job=payloads.JOB_ID, is_private=True)
        assert body_of(posts_to_files(upload_routes)[0])["is_private"] is True

    async def test_an_image_is_filed_as_a_photo_by_default(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "roof.png", PNG)
        result = await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        assert body_of(posts_to_files(upload_routes)[0])["type"] == 2
        assert dict(result.details)["Type"] == "Photo"

    async def test_the_type_can_be_chosen_and_the_number_comes_from_the_account(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "roof.png", PNG)
        await uploader.upload_file(path=str(path), job=payloads.JOB_ID, file_type="DOCUMENT")
        assert body_of(posts_to_files(upload_routes)[0])["type"] == 1

    async def test_an_unknown_type_is_refused_before_any_record_is_read(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        with pytest.raises(InputError, match="There is no file type named 'Blueprint'"):
            await uploader.upload_file(path=str(path), job=payloads.JOB_ID, file_type="Blueprint")
        assert posts_to_files(upload_routes) == []
        assert not any(c.request.url.path.startswith("/api1/jobs") for c in upload_routes.calls)

    async def test_a_contact_gets_the_contact_subtype(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "id.pdf", PDF)
        result = await uploader.upload_file(path=str(path), contact=payloads.CONTACT_ID)
        body = body_of(posts_to_files(upload_routes)[0])
        assert (body["subtype"], body["related"]) == ("contact", [payloads.CONTACT_ID])
        assert (result.job.type, result.job.name) == ("contact", "Jane Smith")
        assert "Uploaded id.pdf to Jane Smith #88" in render_write(result)

    async def test_a_job_number_is_resolved(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        upload_routes.get("/jobs").respond(json=payloads.results(payloads.job()))
        path = make_file(uploads, "estimate.pdf", PDF)
        await uploader.upload_file(path=str(path), job="1234")
        assert body_of(posts_to_files(upload_routes)[0])["related"] == [payloads.JOB_ID]

    @pytest.mark.parametrize("which", ["neither", "both"])
    async def test_exactly_one_of_job_and_contact_is_required(
        self, router: respx.MockRouter, uploader: JobNimbusService, uploads: Path, which: str
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        targets = {"job": payloads.JOB_ID, "contact": payloads.CONTACT_ID} if which == "both" else {}
        with pytest.raises(InputError, match=r"Pass `job` .* or `contact` .*, and only one of them"):
            await uploader.upload_file(path=str(path), **targets)
        assert router.calls.call_count == 0

    async def test_a_long_description_is_refused(
        self, router: respx.MockRouter, uploader: JobNimbusService, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        with pytest.raises(InputError, match=r"description is longer than 1,000 characters"):
            await uploader.upload_file(path=str(path), job=payloads.JOB_ID, description="x" * 1001)
        assert router.calls.call_count == 0


class TestUploadRefusals:
    async def test_without_an_upload_folder_nothing_is_read_or_requested(
        self, router: respx.MockRouter, make_service: ServiceFactory, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        with pytest.raises(InputError, match=r"configure --upload-dir PATH"):
            await make_service().upload_file(path=str(path), job=payloads.JOB_ID)
        assert router.calls.call_count == 0

    async def test_a_path_outside_the_folder_is_refused_before_any_request(
        self, router: respx.MockRouter, uploader: JobNimbusService, tmp_path: Path
    ) -> None:
        outside = make_file(tmp_path, "secret.txt", b"top secret")
        with pytest.raises(InputError, match="outside the upload folders"):
            await uploader.upload_file(path=str(outside), job=payloads.JOB_ID)
        assert router.calls.call_count == 0

    async def test_the_size_limit_comes_from_the_settings(
        self, router: respx.MockRouter, make_service: ServiceFactory, uploads: Path
    ) -> None:
        path = make_file(uploads, "big.bin", b"x" * (MB + 1))
        service = make_service(upload_dirs=(uploads,), max_file_mb=1)
        with pytest.raises(InputError, match="larger than the 1 MB limit"):
            await service.upload_file(path=str(path), job=payloads.JOB_ID)
        assert router.calls.call_count == 0

    @pytest.mark.parametrize("kinds", [frozenset(), frozenset({"notes", "tasks", "fields", "status"})])
    async def test_refused_without_the_files_kind_and_nothing_is_requested_or_read(
        self, router: respx.MockRouter, make_service: ServiceFactory, uploads: Path, kinds: frozenset[str]
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        service = make_service(upload_dirs=(uploads,), write_kinds=kinds)
        with pytest.raises(WritesDisabledError) as caught:
            await service.upload_file(path=str(path), job=payloads.JOB_ID)
        assert "Writing files is turned off" in caught.value.message
        assert "uvx jobnimbus-mcp-server configure --writes" in caught.value.message
        assert "add 'files' to JOBNIMBUS_ALLOW_WRITES" in caught.value.message
        assert router.calls.call_count == 0

    async def test_a_mismatched_actor_refuses_the_upload(
        self, upload_routes: respx.MockRouter, make_service: ServiceFactory, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        service = make_service(upload_dirs=(uploads,), actor_email="nobody@elsewhere.example")
        with pytest.raises(InputError, match="doesn't match any JobNimbus user"):
            await service.upload_file(path=str(path), job=payloads.JOB_ID)
        assert posts_to_files(upload_routes) == []


class TestUploadDuplicates:
    @staticmethod
    def saved_file(**overrides: Any) -> dict[str, Any]:
        """A file JobNimbus already holds on the job, uploaded two minutes ago."""
        defaults: dict[str, Any] = {
            "filename": "estimate.pdf",
            "size": len(PDF),
            "date_created": int(NOW.timestamp()) - 120,
        }
        return payloads.file_record("fil0000000000000050", **{**defaults, **overrides})

    async def test_the_same_upload_twice_posts_once(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        first = await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        second = await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        assert (first.duplicate, second.duplicate, second.jnid) == (False, True, NEW_FILE_ID)
        assert len(posts_to_files(upload_routes)) == 1
        text = render_write(second)
        assert "estimate.pdf was already uploaded to Smith Residence #1234" in text
        assert "Nothing new was uploaded." in text
        assert "give it another name" in text

    async def test_a_file_already_on_the_record_in_the_last_ten_minutes_is_returned_instead(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        upload_routes.get("/files").respond(json=payloads.results(self.saved_file(), key="files"))
        path = make_file(uploads, "estimate.pdf", PDF)
        result = await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        assert posts_to_files(upload_routes) == []
        assert (result.duplicate, result.jnid) == (True, "fil0000000000000050")
        assert dict(result.details)["Filename"] == "estimate.pdf"
        clauses = json.loads(upload_routes.calls[-1].request.url.params["filter"])["must"]
        assert clauses[0] == {"term": {"related.id": payloads.JOB_ID}}
        assert clauses[1] == {"range": {"date_created": {"gte": int(NOW.timestamp()) - 600}}}

    async def test_the_name_is_compared_ignoring_case_and_spaces(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        upload_routes.get("/files").respond(
            json=payloads.results(self.saved_file(filename="Estimate  PDF.pdf"), key="files")
        )
        path = make_file(uploads, "estimate pdf.pdf", PDF)
        assert (await uploader.upload_file(path=str(path), job=payloads.JOB_ID)).duplicate is True

    async def test_a_document_with_the_same_name_and_another_size_is_a_new_file(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        upload_routes.get("/files").respond(json=payloads.results(self.saved_file(size=len(PDF) + 1), key="files"))
        path = make_file(uploads, "estimate.pdf", PDF)
        result = await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        assert result.duplicate is False
        assert len(posts_to_files(upload_routes)) == 1

    async def test_another_name_is_a_new_file(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        upload_routes.get("/files").respond(json=payloads.results(self.saved_file(filename="other.pdf"), key="files"))
        path = make_file(uploads, "estimate.pdf", PDF)
        assert (await uploader.upload_file(path=str(path), job=payloads.JOB_ID)).duplicate is False

    async def test_a_photo_is_matched_by_name_alone_because_jobnimbus_misreports_photo_sizes(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        photo = self.saved_file(filename="roof.png", content_type="image/png", record_type_name="Photo", size=999_999)
        upload_routes.get("/files").respond(json=payloads.results(photo, key="files"))
        path = make_file(uploads, "roof.png", PNG)
        result = await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        assert (result.duplicate, posts_to_files(upload_routes)) == (True, [])

    async def test_the_same_file_on_another_record_is_a_new_upload(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        second = await uploader.upload_file(path=str(path), job=payloads.JOB_ID_2)
        assert second.duplicate is False
        assert len(posts_to_files(upload_routes)) == 2

    async def test_a_timed_out_upload_is_looked_for_before_it_is_sent_again(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        upload_routes.get("/files").mock(
            side_effect=[
                httpx.Response(200, json=payloads.results(key="files")),
                httpx.Response(200, json=payloads.results(self.saved_file(), key="files")),
            ]
        )
        upload_routes.post("/files").mock(side_effect=httpx.ReadTimeout("slow"))
        path = make_file(uploads, "estimate.pdf", PDF)
        with pytest.raises(TransportError, match="may or may not have been saved"):
            await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        retry = await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        assert (retry.duplicate, retry.jnid) == (True, "fil0000000000000050")
        assert len(posts_to_files(upload_routes)) == 1

    async def test_a_rejected_upload_is_not_remembered(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        upload_routes.post("/files").mock(
            side_effect=[httpx.Response(400, json={"message": "bad type"}), httpx.Response(200, json={"jnid": "fil9"})]
        )
        path = make_file(uploads, "estimate.pdf", PDF)
        with pytest.raises(BadRequestError):
            await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        retry = await uploader.upload_file(path=str(path), job=payloads.JOB_ID)
        assert (retry.duplicate, retry.jnid) == (False, "fil9")
        assert len(posts_to_files(upload_routes)) == 2

    async def test_json_output(
        self, uploader: JobNimbusService, upload_routes: respx.MockRouter, uploads: Path
    ) -> None:
        path = make_file(uploads, "estimate.pdf", PDF)
        data = json.loads(render_json(await uploader.upload_file(path=str(path), job=payloads.JOB_ID)))
        assert (data["kind"], data["jnid"], data["duplicate"]) == ("file", NEW_FILE_ID, False)
        assert data["details"][0] == ["Filename", "estimate.pdf"]
