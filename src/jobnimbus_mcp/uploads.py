"""Choosing and reading a local file for upload.

The model picks the path it passes to the upload tool, so the path is the risk: a mistaken or manipulated call
must not be able to send any file on this computer to JobNimbus. Three rules keep it small:

- Only files inside the folders the user named (`JOBNIMBUS_UPLOAD_DIRS`) are read. With none named, nothing is.
- The path is fully resolved first, so `..` and symbolic links are followed to the real file, and that real file
  has to sit inside one of those folders.
- It has to be a regular, non-empty file within `JOBNIMBUS_MAX_FILE_MB`.

Reading is blocking disk I/O, so the service runs `load_upload` in a worker thread.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .errors import InputError
from .files import FileKind, classify, safe_filename
from .schema import AccountSchema, NamedType, normalize_name, options_text

NO_UPLOAD_DIRS_MESSAGE = (
    "Uploading files is switched on, but no upload folder is set, so nothing can be read from this computer. "
    "Choose a folder for files that may be uploaded, run `uvx jobnimbus-mcp-server configure --upload-dir PATH` "
    "(or set JOBNIMBUS_UPLOAD_DIRS in the server's settings), and restart Claude. Then put the file in that folder."
)


@dataclass(frozen=True, slots=True)
class LocalFile:
    """A file that passed the checks, read into memory."""

    filename: str
    """The name to upload it under."""
    data: bytes = field(repr=False)
    media_type: str
    kind: FileKind

    @property
    def is_image(self) -> bool:
        return self.media_type.startswith("image/")


def _folders(dirs: Sequence[Path]) -> str:
    return ", ".join(str(directory) for directory in dirs)


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):g} MB"


def load_upload(path: str, dirs: Sequence[Path], max_bytes: int) -> LocalFile:
    """Check `path` against the upload rules and read the file.

    Raises:
        InputError: No upload folder is set, the path isn't a regular file inside one of them (after `..` and
            links are resolved), or the file is empty or over `max_bytes`. Each message says what to do next.
    """
    if not dirs:
        raise InputError(NO_UPLOAD_DIRS_MESSAGE)
    text = path.strip()
    if not text:
        raise InputError("path is empty. Pass the full path of a file inside an upload folder.")
    roots = [directory.resolve() for directory in dirs]
    requested = Path(text).expanduser()
    try:
        resolved = requested.resolve(strict=True)
    except FileNotFoundError as exc:
        raise InputError(
            f"There is no file at {text}. Pass the file's full path, inside an upload folder: {_folders(roots)}."
        ) from exc
    except (OSError, RuntimeError) as exc:
        raise InputError(f"The path {text} can't be read ({type(exc).__name__}).") from exc
    if not any(resolved.is_relative_to(root) for root in roots):
        raise InputError(
            f"{text} is outside the upload folders, so it wasn't read. Upload folders: {_folders(roots)}. "
            "Ask the user to put the file in one of them, or to add its folder with "
            "`uvx jobnimbus-mcp-server configure --upload-dir PATH`."
        )
    if not resolved.is_file():
        raise InputError(f"{text} isn't a regular file. Only files can be uploaded, not folders.")
    too_large = InputError(
        f"{text} is larger than the {_megabytes(max_bytes)} limit. To allow bigger files, raise "
        "JOBNIMBUS_MAX_FILE_MB in the server's settings."
    )
    try:
        if resolved.stat().st_size > max_bytes:
            raise too_large
        with resolved.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        raise InputError(f"{text} can't be read: {exc.strerror or type(exc).__name__}.") from exc
    if len(data) > max_bytes:
        raise too_large
    if not data:
        raise InputError(f"{text} is empty, so there is nothing to upload.")
    filename = safe_filename(requested.name, resolved.name)
    kind, media_type = classify(None, filename, data)
    return LocalFile(filename=filename, data=data, media_type=media_type, kind=kind)


def _active(schema: AccountSchema, name: str) -> NamedType | None:
    return next((t for t in schema.file_types if t.is_active and normalize_name(t.name) == name), None)


def choose_file_type(schema: AccountSchema, requested: str | None, local: LocalFile) -> NamedType:
    """The file type to upload under: the one asked for, else Photo for an image, else Document.

    Raises:
        InputError: The requested type doesn't exist, the account has neither default and none was requested, or
            the type has no numeric ID (the upload API needs it).
    """
    if requested and requested.strip():
        chosen = schema.file_type(requested)
    else:
        defaults = ("photo", "document") if local.is_image else ("document",)
        found = next((t for t in (_active(schema, name) for name in defaults) if t is not None), None)
        if found is None:
            active = options_text(t.name for t in schema.file_types if t.is_active)
            raise InputError(
                f"This account has no '{' or '.join(name.capitalize() for name in defaults)}' file type to use by "
                f"default. Pass `file_type`. Valid file types: {active}."
            )
        chosen = found
    if chosen.id is None:
        raise InputError(f"The file type '{chosen.name}' has no ID in the account settings, so it can't be used.")
    return chosen
