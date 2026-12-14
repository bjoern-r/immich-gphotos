"""Storage for album routing: the cached Google album list, placements and overflow chains.

Placements are written only after Google accepted a batch (see
`sync.album_rules.AlbumRouter`), so a crash costs a harmless re-add, never a
skipped asset.
"""

import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from immich_gphotos.gphotos.protocol import GoogleAlbum


@dataclass(frozen=True)
class Overflow:
    position: int
    gp_album_key: str
    item_count: int


class RoutingRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # -- cached Google albums -------------------------------------------------
    def replace_albums(self, albums: Iterable[GoogleAlbum], now: datetime) -> None:
        """Make the cache equal to `albums` (a vanished album is dropped)."""
        rows = [
            (a.media_key, a.title, a.item_count, int(a.owned), int(a.shared), now.isoformat()) for a in albums
        ]
        with self._conn.lock:
            self._conn.execute("DELETE FROM google_album")
            self._conn.executemany(
                "INSERT INTO google_album (media_key, title, item_count, owned, shared, seen_at)"
                " VALUES (?,?,?,?,?,?)",
                rows,
            )

    def albums(self) -> list[GoogleAlbum]:
        with self._conn.lock:
            rows = self._conn.execute("SELECT * FROM google_album ORDER BY title COLLATE NOCASE").fetchall()
        return [
            GoogleAlbum(r["media_key"], r["title"], r["item_count"], bool(r["owned"]), bool(r["shared"]))
            for r in rows
        ]

    def album(self, media_key: str) -> GoogleAlbum | None:
        return next((a for a in self.albums() if a.media_key == media_key), None)

    def albums_refreshed_at(self) -> str | None:
        with self._conn.lock:
            row = self._conn.execute("SELECT MAX(seen_at) AS t FROM google_album").fetchone()
        return row["t"] if row else None

    def bump_album_count(self, media_key: str, n: int) -> None:
        with self._conn.lock:
            self._conn.execute(
                "UPDATE google_album SET item_count = item_count + ? WHERE media_key = ?", (n, media_key)
            )

    # -- placements -----------------------------------------------------------
    def placed(self, gp_album_key: str) -> set[str]:
        with self._conn.lock:
            rows = self._conn.execute(
                "SELECT immich_asset_id FROM album_placement WHERE gp_album_key = ?", (gp_album_key,)
            ).fetchall()
        return {r["immich_asset_id"] for r in rows}

    def mark_placed(self, gp_album_key: str, asset_ids: Sequence[str], rule_id: str, now: datetime) -> None:
        with self._conn.lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO album_placement (gp_album_key, immich_asset_id, rule_id, added_at)"
                " VALUES (?,?,?,?)",
                [(gp_album_key, a, rule_id, now.isoformat()) for a in asset_ids],
            )

    # -- overflow chains ------------------------------------------------------
    def overflow_chain(self, target_key: str) -> list[Overflow]:
        with self._conn.lock:
            rows = self._conn.execute(
                "SELECT position, gp_album_key, item_count FROM album_overflow WHERE target_key = ?"
                " ORDER BY position",
                (target_key,),
            ).fetchall()
        return [Overflow(r["position"], r["gp_album_key"], r["item_count"]) for r in rows]

    def add_overflow(self, target_key: str, position: int, gp_album_key: str, item_count: int) -> None:
        with self._conn.lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO album_overflow (target_key, position, gp_album_key, item_count)"
                " VALUES (?,?,?,?)",
                (target_key, position, gp_album_key, item_count),
            )

    def bump_overflow(self, target_key: str, position: int, n: int) -> None:
        with self._conn.lock:
            self._conn.execute(
                "UPDATE album_overflow SET item_count = item_count + ? WHERE target_key = ? AND position = ?",
                (n, target_key, position),
            )
