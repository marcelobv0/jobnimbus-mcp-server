from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from jobnimbus_mcp.errors import InputError
from jobnimbus_mcp.files import (
    PdfError,
    classify,
    decode_text,
    extract_pdf_text,
    filename_from_disposition,
    format_pages,
    format_size,
    image_format,
    parse_page_spec,
    safe_filename,
    save_download,
    select_pages,
    sniff_type,
)

from .pdfs import make_locked_pdf, make_pdf

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24
GIF = b"GIF89a" + b"\x00" * 24
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 16


class TestSniffAndClassify:
    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            (PNG, "image/png"),
            (JPEG, "image/jpeg"),
            (GIF, "image/gif"),
            (b"GIF87a" + b"\x00" * 10, "image/gif"),
            (WEBP, "image/webp"),
            (make_pdf("x"), "application/pdf"),
            (b"%PDF-1.7 and then some", "application/pdf"),
            (b"just words", None),
            (b"", None),
        ],
    )
    def test_sniff_type_reads_the_first_bytes(self, data: bytes, expected: str | None) -> None:
        assert sniff_type(data) == expected

    def test_a_riff_file_that_is_not_webp_is_not_an_image(self) -> None:
        assert sniff_type(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16) is None

    def test_the_bytes_outrank_the_label(self) -> None:
        assert classify("application/octet-stream", "IMG_0001", JPEG) == ("image", "image/jpeg")
        assert classify("text/plain", "notes.txt", make_pdf("x")) == ("pdf", "application/pdf")

    def test_a_label_that_claims_an_image_does_not_make_one(self) -> None:
        assert classify("image/png", "photo.png", b"not really a png") == ("other", "image/png")

    @pytest.mark.parametrize(
        ("declared", "filename", "expected"),
        [
            ("application/pdf", "contract", ("pdf", "application/pdf")),
            ("text/plain; charset=utf-8", "notes", ("text", "text/plain")),
            ("TEXT/CSV", "rows", ("text", "text/csv")),
            ("application/json", "data", ("text", "application/json")),
            ("application/vnd.api+json", "data", ("text", "application/vnd.api+json")),
            ("application/xml", "data", ("text", "application/xml")),
            ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "a.docx", ("other",)),
            ("application/octet-stream", "rows.csv", ("text", "text/csv")),
            (None, "report.pdf", ("pdf", "application/pdf")),
            (None, "mystery", ("other", "application/octet-stream")),
            ("image/svg+xml", "logo.svg", ("text", "image/svg+xml")),
            ("image/tiff", "scan.tif", ("other", "image/tiff")),
        ],
    )
    def test_classify_by_declared_type_then_file_name(
        self, declared: str | None, filename: str, expected: tuple[str, ...]
    ) -> None:
        kind, media = classify(declared, filename, b"plain bytes \x00\x01")
        assert (kind,) == expected[:1]
        if len(expected) == 2:
            assert media == expected[1]

    def test_image_jpg_is_reported_as_jpeg(self) -> None:
        assert classify("image/jpg", "a.jpg", b"?")[1] == "image/jpeg"

    def test_image_formats(self) -> None:
        assert [image_format(t) for t in ("image/png", "image/jpeg", "image/gif", "image/webp")] == [
            "png",
            "jpeg",
            "gif",
            "webp",
        ]
        assert image_format("image/tiff") is None

    def test_decode_text_replaces_bad_bytes_and_drops_the_bom(self) -> None:
        assert decode_text(b"\xef\xbb\xbfhello \xff there") == "hello � there"
        assert decode_text("café".encode()) == "café"


class TestFilenames:
    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            ('attachment; filename="Roof Photo.jpg"', "Roof Photo.jpg"),
            ("attachment; filename=plain.pdf", "plain.pdf"),
            ("inline; filename*=UTF-8''caf%C3%A9.txt", "café.txt"),
            ("attachment", None),
            ("", None),
            (None, None),
        ],
    )
    def test_filename_from_disposition(self, header: str | None, expected: str | None) -> None:
        assert filename_from_disposition(header) == expected

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("report.pdf", "report.pdf"),
            ("../../etc/passwd", "passwd"),
            ("..\\..\\windows\\system32\\evil.dll", "evil.dll"),
            ("/absolute/path/file.txt", "file.txt"),
            ("  spaced name .txt ", "spaced name .txt"),
            (".hidden", "hidden"),
            ("..", "fallback.bin"),
            ("", "fallback.bin"),
            (None, "fallback.bin"),
            ("a/b/", "fallback.bin"),
            ("bad\x00name\x07.txt", "badname.txt"),
            ('we:ird*na?me"<>|.txt', "we_ird_na_me____.txt"),
            (f"invoice{chr(0x202E)}gpj.exe", "invoicegpj.exe"),
            ("CON.txt", "_CON.txt"),
            ("nul", "_nul"),
            ("trailing dots...", "trailing dots"),
        ],
    )
    def test_safe_filename(self, name: str | None, expected: str) -> None:
        assert safe_filename(name, "fallback.bin") == expected

    def test_long_names_are_shortened_but_keep_their_extension(self) -> None:
        result = safe_filename("x" * 400 + ".pdf", "fallback.bin")
        assert len(result) == 150
        assert result.endswith(".pdf")


class TestSaveDownload:
    def test_creates_the_folder_and_writes_the_file_with_owner_only_permissions(self, tmp_path: Path) -> None:
        folder = tmp_path / "downloads" / "jobnimbus"
        path = save_download(folder, "report.pdf", b"data")
        assert path == folder / "report.pdf"
        assert path.read_bytes() == b"data"
        if sys.platform != "win32":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_never_overwrites_and_numbers_the_copies(self, tmp_path: Path) -> None:
        first = save_download(tmp_path, "photo.jpg", b"one")
        second = save_download(tmp_path, "photo.jpg", b"two")
        third = save_download(tmp_path, "photo.jpg", b"three")
        assert [p.name for p in (first, second, third)] == ["photo.jpg", "photo (1).jpg", "photo (2).jpg"]
        assert [p.read_bytes() for p in (first, second, third)] == [b"one", b"two", b"three"]

    def test_names_without_an_extension_get_the_number_at_the_end(self, tmp_path: Path) -> None:
        save_download(tmp_path, "README", b"a")
        assert save_download(tmp_path, "README", b"b").name == "README (1)"

    def test_an_existing_file_the_user_made_is_left_alone(self, tmp_path: Path) -> None:
        (tmp_path / "notes.txt").write_text("mine")
        saved = save_download(tmp_path, "notes.txt", b"theirs")
        assert (tmp_path / "notes.txt").read_text() == "mine"
        assert saved.name == "notes (1).txt"

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
    def test_a_symlink_in_the_way_is_not_written_through(self, tmp_path: Path) -> None:
        target = tmp_path / "elsewhere.txt"
        target.write_text("keep")
        (tmp_path / "out").mkdir()
        os.symlink(target, tmp_path / "out" / "file.txt")
        saved = save_download(tmp_path / "out", "file.txt", b"new")
        assert target.read_text() == "keep"
        assert saved.name == "file (1).txt"

    def test_gives_up_after_a_thousand_copies(self, tmp_path: Path) -> None:
        (tmp_path / "x.txt").write_text("")
        for number in range(1, 1000):
            (tmp_path / f"x ({number}).txt").write_text("")
        with pytest.raises(InputError, match="1,000 files"):
            save_download(tmp_path, "x.txt", b"")

    def test_an_unwritable_place_raises_oserror(self, tmp_path: Path) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("not a folder")
        with pytest.raises((NotADirectoryError, FileExistsError)):
            save_download(blocker / "inside", "a.txt", b"")


class TestPageSpecs:
    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            ("3", ((3, 3),)),
            ("1-3", ((1, 3),)),
            ("1-3,7", ((1, 3), (7, 7))),
            (" 2 - 4 , 9 ", ((2, 4), (9, 9))),
            ("5-", ((5, None),)),
        ],
    )
    def test_parse_page_spec(self, spec: str, expected: tuple[tuple[int, int | None], ...]) -> None:
        assert parse_page_spec(spec) == expected

    @pytest.mark.parametrize("spec", ["", "abc", "1,,2", "0", "0-3", "3-1", "1-2-3", "-4", "1;2", "1.5"])
    def test_bad_page_lists_are_input_errors(self, spec: str) -> None:
        with pytest.raises(InputError, match="pdf_pages"):
            parse_page_spec(spec)

    def test_select_pages_keeps_order_drops_repeats_and_cuts_to_the_end(self) -> None:
        assert select_pages(((7, 7), (1, 3), (2, 4)), 10) == (7, 1, 2, 3, 4)
        assert select_pages(((4, 99),), 6) == (4, 5, 6)
        assert select_pages(((5, None),), 7) == (5, 6, 7)

    def test_a_start_past_the_last_page_is_an_input_error(self) -> None:
        with pytest.raises(InputError, match="page 9, but this PDF has 5 page"):
            select_pages(((9, 9),), 5)

    def test_format_pages(self) -> None:
        assert format_pages((1, 2, 3, 7)) == "1-3,7"
        assert format_pages((4,)) == "4"
        assert format_pages((2, 3, 5, 6, 9)) == "2-3,5-6,9"
        assert format_pages(()) == ""


class TestExtractPdfText:
    def test_reads_every_page_with_labels(self) -> None:
        result = extract_pdf_text(make_pdf("First page text", "Second page (with parens)"), None, 10_000)
        assert result.page_count == 2
        assert result.pages == (1, 2)
        assert result.text == ("--- Page 1 of 2 ---\nFirst page text\n\n--- Page 2 of 2 ---\nSecond page (with parens)")
        assert result.unread == ()
        assert result.cut_page is None
        assert result.has_text is True

    def test_honours_the_page_selection(self) -> None:
        pdf = make_pdf("alpha", "bravo", "charlie", "delta")
        result = extract_pdf_text(pdf, parse_page_spec("2,4"), 10_000)
        assert result.pages == (2, 4)
        assert "bravo" in result.text
        assert "delta" in result.text
        assert "alpha" not in result.text
        assert "--- Page 4 of 4 ---" in result.text

    def test_stops_at_the_character_limit_and_names_the_pages_left(self) -> None:
        pdf = make_pdf("a" * 60, "b" * 60, "c" * 60)
        result = extract_pdf_text(pdf, None, 170)
        assert result.pages == (1, 2)
        assert result.unread == (3,)
        assert result.cut_page is None
        assert "c" * 10 not in result.text
        assert len(result.text) <= 170

    def test_a_first_page_longer_than_the_limit_is_cut_and_flagged(self) -> None:
        result = extract_pdf_text(make_pdf("x" * 500, "second"), None, 100)
        assert result.pages == (1,)
        assert result.cut_page == 1
        assert result.unread == (2,)
        assert len(result.text) <= 100

    def test_a_pdf_without_a_text_layer_says_so(self) -> None:
        result = extract_pdf_text(make_pdf("", ""), None, 10_000)
        assert result.has_text is False
        assert result.pages == (1, 2)
        assert "(no text on this page)" in result.text

    def test_pages_beyond_the_end_are_an_input_error(self) -> None:
        with pytest.raises(InputError, match="page 4"):
            extract_pdf_text(make_pdf("one", "two"), parse_page_spec("4"), 10_000)

    def test_a_password_protected_pdf_is_reported(self) -> None:
        with pytest.raises(PdfError, match="password-protected"):
            extract_pdf_text(make_locked_pdf("secret words"), None, 10_000)

    @pytest.mark.parametrize("data", [b"%PDF-1.4 this is not really a pdf", b"", b"\x00" * 64])
    def test_a_damaged_pdf_is_reported(self, data: bytes) -> None:
        with pytest.raises(PdfError, match="couldn't be read"):
            extract_pdf_text(data, None, 10_000)


@pytest.mark.parametrize(
    ("size", "expected"),
    [(0, "0 bytes"), (1, "1 byte"), (52, "52 bytes"), (1023, "1,023 bytes"), (1024, "1 KB"), (1536 * 1024, "1.5 MB")],
)
def test_format_size_reads_well_at_every_scale(size: int, expected: str) -> None:
    assert format_size(size) == expected
