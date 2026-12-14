from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from immich_gphotos.models import ErrorClass


class GPhotosError(Exception):
    def __init__(self, message: str, error_class: ErrorClass = ErrorClass.UNKNOWN) -> None:
        super().__init__(message)
        self.error_class = error_class


@dataclass(frozen=True)
class GoogleAlbum:
    """One album as the account's library sync reports it.

    `media_key` is the only identifier `add_to_album` accepts (verified in the
    Phase 0 spike: the numeric album id is rejected with 404). `owned` is False
    for a shared album someone else owns and this account joined.
    """

    media_key: str
    title: str
    item_count: int
    owned: bool
    shared: bool


class GooglePhotosClient(Protocol):
    def exists(self, checksum: str) -> str | None: ...
    def upload(self, path: Path, *, checksum: str, filename: str) -> str: ...
    def create_album(self, name: str, media_keys: Sequence[str]) -> str: ...
    def add_to_album(self, album_id: str, media_keys: Sequence[str]) -> None: ...
    def list_albums(self) -> list[GoogleAlbum]: ...
    def trash(self, checksums: Sequence[str]) -> None: ...
