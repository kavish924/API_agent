"""Blob storage interface (spec 00 F0.7).

Holds raw release notes, page snapshots, API-diff JSON and run output, byte for byte.
The local-directory implementation is here; the R2 one is `guardian/cloud/adapters.py`
(spec 09).
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol


def check_key(key: str) -> list[str]:
    """The segments of a canonical forward-slash key; anything else is a ValueError."""
    # Reject anything that could leave the store's root, and anything non-canonical
    # (`a//b`, `./a`) that would give one blob two names. Check the raw segments:
    # PurePosixPath would quietly normalise them.
    if not key or "\\" in key or ":" in key:
        raise ValueError(f"Invalid blob key: {key!r}")
    segments = key.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise ValueError(f"Invalid blob key: {key!r}")
    return segments


class BlobStore(Protocol):
    def put(self, key: str, data: bytes) -> str:
        """Store `data` under `key` and return a reference for `get`."""
        ...

    def get(self, ref: str) -> bytes: ...

    def exists(self, ref: str) -> bool: ...


class LocalBlobStore:
    """Stores blobs as files under one root directory."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, key: str) -> Path:
        return self.root.joinpath(*check_key(key))

    def put(self, key: str, data: bytes) -> str:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return key

    def get(self, ref: str) -> bytes:
        return self._path(ref).read_bytes()

    def exists(self, ref: str) -> bool:
        return self._path(ref).is_file()
