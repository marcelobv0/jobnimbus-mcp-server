"""Reading and saving downloaded files.

Everything here is a pure function over bytes and text, so tests don't need a network: telling what kind of file
it is, pulling text out of a PDF, picking page ranges, and writing a copy into the download folder without ever
overwriting anything.

A downloaded file is data that someone attached to a record. Nothing in this module runs it, opens it with another
program, or follows anything inside it.
"""

from __future__ import annotations

import io
import logging
import mimetypes
import os
import re
import unicodedata
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import Literal

from pypdf import PdfReader

from .errors import InputError

logger = logging.getLogger(__name__)

FileKind = Literal["image", "pdf", "text", "other"]

PDF_TYPE = "application/pdf"
INLINE_IMAGE_MAX_BYTES = int(3.5 * 1024 * 1024)
"""Largest image returned inline. Bigger ones would pass the size clients accept for an image in a reply."""

_GENERIC_TYPES = frozenset({"application/octet-stream", "binary/octet-stream", "application/x-download"})
_TEXT_TYPES = frozenset({"application/json", "application/xml", "application/csv", "application/x-ndjson"})
_IMAGE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
_IMAGE_FORMATS = {"image/png": "png", "image/jpeg": "jpeg", "image/gif": "gif", "image/webp": "webp"}
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10))}
)
_MAX_NAME_CHARS = 150
_MAX_COPIES = 1000


# What kind of file is it ----------------------------------------------------------------------------------


def sniff_type(data: bytes) -> str | None:
    """Name the media type from the file's first bytes: PNG, JPEG, GIF, WebP, or PDF. None for anything else."""
    head = data[:16]
    for signature, media_type in _IMAGE_SIGNATURES:
        if head.startswith(signature):
            return media_type
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if b"%PDF-" in data[:1024]:
        return PDF_TYPE
    return None


def classify(declared: str | None, filename: str, data: bytes) -> tuple[FileKind, str]:
    """Decide how to read a file. Returns its kind and the media type to report.

    The bytes outrank the label: a photo served as `application/octet-stream` is still an image, and a file
    labeled `image/png` that isn't a PNG is never handed to the model as one. A generic label falls back to the
    file name's extension.
    """
    sniffed = sniff_type(data)
    if sniffed is not None:
        return ("pdf" if sniffed == PDF_TYPE else "image"), sniffed
    media = (declared or "").split(";")[0].strip().lower()
    if not media or media in _GENERIC_TYPES:
        media = (mimetypes.guess_type(filename)[0] or "application/octet-stream").lower()
    if media == "image/jpg":
        media = "image/jpeg"
    if media == PDF_TYPE:
        return "pdf", media
    if media.startswith("text/") or media in _TEXT_TYPES or media.endswith(("+json", "+xml")):
        return "text", media
    return "other", media


def format_size(size: int) -> str:
    """A size for people: `52 bytes` under one kilobyte, `12 KB`, or `3.4 MB` from one megabyte up."""
    if size < 1024:
        return "1 byte" if size == 1 else f"{size:,} bytes"
    kilobytes = size / 1024
    return f"{kilobytes / 1024:,.1f} MB" if kilobytes >= 1024 else f"{kilobytes:,.0f} KB"


def image_format(media_type: str) -> str | None:
    """`png`, `jpeg`, `gif`, or `webp` for a media type the model can be shown, else None."""
    return _IMAGE_FORMATS.get(media_type)


def decode_text(data: bytes) -> str:
    """Decode a text file as UTF-8, replacing bytes that aren't valid, and drop a leading byte order mark."""
    return data.decode("utf-8-sig", errors="replace")


# File names -----------------------------------------------------------------------------------------------


def filename_from_disposition(header: str | None) -> str | None:
    """The file name in a `Content-Disposition` header, or None. Handles quoting and `filename*=UTF-8''...`."""
    if not header:
        return None
    message = Message()
    message["Content-Disposition"] = header
    try:
        name = message.get_filename()
    except (TypeError, ValueError):
        return None
    return name.strip() or None if isinstance(name, str) else None


def safe_filename(name: str | None, fallback: str) -> str:
    """Turn a name from the network into a plain file name that is safe to create in a folder.

    Keeps the last path component only, drops control and invisible formatting characters (which can disguise an
    extension), replaces characters Windows forbids, strips leading and trailing dots and spaces, avoids Windows
    device names, and shortens long names without losing the extension. Falls back to `fallback` when nothing is
    left.
    """
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if unicodedata.category(ch) not in {"Cc", "Cf"})
    base = re.sub(r'[:*?"<>|]', "_", base).strip(" .")
    if not base:
        return fallback
    stem, suffix = os.path.splitext(base)
    if stem.upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    suffix = suffix[:20]
    return stem[: _MAX_NAME_CHARS - len(suffix)] + suffix


def save_download(directory: Path, filename: str, data: bytes) -> Path:
    """Write `data` into `directory` under `filename` and return the path. Never overwrites a file.

    A name that is taken gets ` (1)`, ` (2)`, ... before its extension. The file is created with
    `O_CREAT | O_EXCL` (so an existing file or a symlink in the way is never written through) and mode 0600.
    `filename` must already be safe (see `safe_filename`).

    Raises:
        OSError: The folder can't be created or the file can't be written.
        InputError: A thousand copies of the name already exist.
    """
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stem, suffix = os.path.splitext(filename)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for copy in range(_MAX_COPIES):
        path = directory / (filename if copy == 0 else f"{stem} ({copy}){suffix}")
        try:
            descriptor = os.open(path, flags, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path
    raise InputError(f"The download folder already holds {_MAX_COPIES:,} files named like '{filename}'.")


# PDF ------------------------------------------------------------------------------------------------------

PageRanges = tuple[tuple[int, int | None], ...]
"""Page ranges as (first, last) pairs, 1-based and inclusive. A last page of None means "to the end"."""

_PAGE_TOKEN = re.compile(r"^(\d+)(?:\s*-\s*(\d*))?$")


class PdfError(ValueError):
    """A PDF can't be read. The message says why, in words fit for the model."""


def parse_page_spec(spec: str) -> PageRanges:
    """Read a page list such as `1-3,7` or `5-` (page 5 to the end).

    Raises:
        InputError: The text isn't a list of page numbers and ranges, or a range runs backwards.
    """
    ranges: list[tuple[int, int | None]] = []
    for token in spec.split(","):
        match = _PAGE_TOKEN.match(token.strip())
        if match is None:
            raise InputError(f"pdf_pages {spec!r} isn't a page list. Use page numbers and ranges, such as '1-3,7'.")
        first = int(match.group(1))
        is_range = match.group(2) is not None
        last = int(match.group(2)) if match.group(2) else None
        if first < 1 or (last is not None and last < first):
            raise InputError(f"pdf_pages {spec!r} has a page range that is empty or starts below page 1.")
        ranges.append((first, last if is_range else first))
    return tuple(ranges)


def select_pages(ranges: PageRanges, page_count: int) -> tuple[int, ...]:
    """Expand ranges into page numbers in the order given, without repeats. A last page past the end is cut to it.

    Raises:
        InputError: A range starts after the last page.
    """
    pages: dict[int, None] = {}
    for first, last in ranges:
        if first > page_count:
            raise InputError(f"pdf_pages asks for page {first}, but this PDF has {page_count} page(s).")
        stop = page_count if last is None else min(last, page_count)
        pages.update(dict.fromkeys(range(first, stop + 1)))
    return tuple(pages)


def format_pages(pages: tuple[int, ...]) -> str:
    """Write page numbers as ranges: (1, 2, 3, 7) -> `1-3,7`."""
    parts: list[str] = []
    start = previous = None
    for page in pages:
        if start is None or previous is None:
            start = previous = page
        elif page == previous + 1:
            previous = page
        else:
            parts.append(str(start) if start == previous else f"{start}-{previous}")
            start = previous = page
    if start is not None and previous is not None:
        parts.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(parts)


@dataclass(frozen=True, slots=True)
class PdfExtract:
    """Text read from a PDF.

    Attributes:
        page_count: Pages in the whole document.
        pages: Pages whose text is in `text`, in order.
        text: The text, each page under a `--- Page N of M ---` label.
        unread: Requested pages that aren't in `text` because `max_chars` was reached.
        cut_page: The page whose own text was cut short, when the very first page alone was too long.
        has_text: False when none of the pages read had any text, which usually means a scanned document.
    """

    page_count: int
    pages: tuple[int, ...]
    text: str
    unread: tuple[int, ...]
    cut_page: int | None
    has_text: bool


def extract_pdf_text(data: bytes, ranges: PageRanges | None, max_chars: int) -> PdfExtract:
    """Read the text layer of a PDF, whole pages at a time, up to `max_chars` characters.

    This is CPU work on untrusted input, so callers run it in a thread.

    Raises:
        PdfError: The PDF is damaged or password-protected.
        InputError: `ranges` asks for pages the PDF doesn't have.
    """
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted and not reader.decrypt(""):
            raise PdfError("This PDF is password-protected, so its text can't be read.")
        page_count = len(reader.pages)
    except PdfError:
        raise
    except Exception as exc:
        logger.debug("pypdf couldn't open a PDF: %s", exc)
        raise PdfError("This PDF couldn't be read; it may be damaged or use a format that isn't supported.") from exc
    if page_count == 0:
        raise PdfError("This PDF has no pages.")

    selected = select_pages(ranges, page_count) if ranges else tuple(range(1, page_count + 1))
    parts: list[str] = []
    read: list[int] = []
    unread: tuple[int, ...] = ()
    used = 0
    cut_page: int | None = None
    has_text = False
    for index, number in enumerate(selected):
        try:
            body = (reader.pages[number - 1].extract_text() or "").strip()
        except Exception as exc:
            logger.debug("pypdf couldn't read page %d: %s", number, exc)
            body = ""
        has_text = has_text or bool(body)
        chunk = f"--- Page {number} of {page_count} ---\n{body or '(no text on this page)'}\n\n"
        if used + len(chunk) > max_chars:
            if read:
                unread = selected[index:]
            else:
                # Even the first page is longer than the limit: keep its start and say it was cut.
                parts.append(chunk[:max_chars])
                read.append(number)
                cut_page = number
                unread = selected[index + 1 :]
            break
        parts.append(chunk)
        read.append(number)
        used += len(chunk)
    return PdfExtract(
        page_count=page_count,
        pages=tuple(read),
        text="".join(parts).rstrip(),
        unread=unread,
        cut_page=cut_page,
        has_text=has_text,
    )
