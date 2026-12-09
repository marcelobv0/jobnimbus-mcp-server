"""Duplicate-write guard.

A model can retry a tool call after a timeout or a misread result. This store remembers each write for
ten minutes, so a repeat of the same note or task returns the first result instead of a second record.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Generic, TypeVar

from .timeutil import Clock, utc_now

T = TypeVar("T")

DEFAULT_TTL = timedelta(minutes=10)


def write_key(*parts: str | int | None) -> str:
    """Stable key for a write. Text parts are compared case- and whitespace-insensitively."""
    normalized = [" ".join(str(part).split()).casefold() if part is not None else "" for part in parts]
    return hashlib.sha256("\x1f".join(normalized).encode("utf-8")).hexdigest()


class RecentWrites(Generic[T]):
    def __init__(self, *, ttl: timedelta = DEFAULT_TTL, clock: Clock = utc_now) -> None:
        self._ttl = ttl
        self._clock = clock
        self._entries: dict[str, tuple[datetime, T]] = {}

    def get(self, key: str) -> T | None:
        self._purge()
        entry = self._entries.get(key)
        return entry[1] if entry is not None else None

    def put(self, key: str, value: T) -> None:
        self._purge()
        self._entries[key] = (self._clock(), value)

    def _purge(self) -> None:
        cutoff = self._clock() - self._ttl
        for key in [k for k, (stamp, _) in self._entries.items() if stamp < cutoff]:
            del self._entries[key]
