from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from immich_gphotos.gphotos.protocol import GoogleAlbum, GPhotosError
from immich_gphotos.models import ErrorClass


class FakeGooglePhotosClient:
    """In-memory Google Photos, including a hook for injecting failures."""

    def __init__(
        self,
        present: dict[str, str] | None = None,
        fail_on: dict[str, GPhotosError] | None = None,
        fail_methods: dict[str, GPhotosError] | None = None,
        seeded_albums: Sequence[GoogleAlbum] = (),
        add_failures: dict[str, GPhotosError] | None = None,
        album_limits: dict[str, int] | None = None,
    ) -> None:
        self.present = dict(present or {})
        self.fail_on = dict(fail_on or {})
        self.fail_methods = dict(fail_methods or {})
        self.uploads: list[tuple[str, str]] = []
        self.albums: dict[str, list[str]] = {}
        self.trashed: list[str] = []
        self._next_key = 0
        # Albums the account already has (owned and joined-shared), as the
        # library sync would list them, and per-album add failures (e.g. a
        # revoked contributor right) keyed by album media key.
        self.seeded_albums = {a.media_key: a for a in seeded_albums}
        self.add_failures = dict(add_failures or {})
        self.album_limits = dict(album_limits or {})
        self.add_calls: list[tuple[str, list[str]]] = []

    def _key(self) -> str:
        self._next_key += 1
        return f"media-key-{self._next_key}"

    def _check_method_failure(self, method: str) -> None:
        if method in self.fail_methods:
            raise self.fail_methods[method]

    def exists(self, checksum: str) -> str | None:
        self._check_method_failure("exists")
        return self.present.get(checksum)

    def upload(self, path: Path, *, checksum: str, filename: str) -> str:
        self._check_method_failure("upload")
        if checksum in self.fail_on:
            raise self.fail_on[checksum]
        self.uploads.append((checksum, filename))
        key = self._key()
        self.present[checksum] = key
        return key

    def create_album(self, name: str, media_keys: Sequence[str]) -> str:
        self._check_method_failure("create_album")
        album_id = f"album-{name}"
        self.albums[album_id] = list(media_keys)
        return album_id

    def add_to_album(self, album_id: str, media_keys: Sequence[str]) -> None:
        self._check_method_failure("add_to_album")
        if album_id in self.add_failures:
            raise self.add_failures[album_id]
        existing = self.albums.setdefault(album_id, [])
        limit = self.album_limits.get(album_id)
        if limit is not None and len(existing) + len(media_keys) > limit:
            raise GPhotosError("album is full", ErrorClass.UNKNOWN)
        self.add_calls.append((album_id, list(media_keys)))
        existing.extend(media_keys)

    def list_albums(self) -> list[GoogleAlbum]:
        self._check_method_failure("list_albums")
        listed = dict(self.seeded_albums)
        for album_id, keys in self.albums.items():
            if album_id in listed:
                listed[album_id] = replace(listed[album_id], item_count=len(keys))
            else:
                listed[album_id] = GoogleAlbum(album_id, album_id, len(keys), owned=True, shared=False)
        return list(listed.values())

    def trash(self, checksums: Sequence[str]) -> None:
        self._check_method_failure("trash")
        for checksum in checksums:
            self.trashed.append(checksum)
            self.present.pop(checksum, None)
