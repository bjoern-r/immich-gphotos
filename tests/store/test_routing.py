from datetime import datetime

from immich_gphotos.gphotos.protocol import GoogleAlbum
from immich_gphotos.store.db import connect
from immich_gphotos.store.routing import RoutingRepo

NOW = datetime(2026, 9, 20, 10, 0, 0)


def test_album_cache_is_replaced_wholesale(tmp_path):
    repo = RoutingRepo(connect(tmp_path / "t.db"))
    repo.replace_albums(
        [GoogleAlbum("a", "Alpha", 3, True, False), GoogleAlbum("b", "beta", 0, False, True)], NOW
    )
    assert [a.title for a in repo.albums()] == ["Alpha", "beta"]
    assert repo.album("b").owned is False

    repo.replace_albums([GoogleAlbum("b", "beta", 5, False, True)], NOW)
    assert repo.album("a") is None
    assert repo.album("b").item_count == 5


def test_placements_are_per_album_and_idempotent(tmp_path):
    repo = RoutingRepo(connect(tmp_path / "t.db"))
    repo.mark_placed("a", ["x", "y"], "r1", NOW)
    repo.mark_placed("a", ["y", "z"], "r2", NOW)  # y already placed: ignored
    assert repo.placed("a") == {"x", "y", "z"}
    assert repo.placed("other") == set()


def test_overflow_chain_is_ordered_and_counted(tmp_path):
    repo = RoutingRepo(connect(tmp_path / "t.db"))
    repo.add_overflow("t", 3, "k3", 1)
    repo.add_overflow("t", 2, "k2", 10)
    repo.bump_overflow("t", 3, 4)
    assert [(o.position, o.gp_album_key, o.item_count) for o in repo.overflow_chain("t")] == [
        (2, "k2", 10),
        (3, "k3", 5),
    ]


def test_new_tables_are_created_on_an_existing_database(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE cursor (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
    old.commit()
    old.close()
    repo = RoutingRepo(connect(path))  # connect() applies SCHEMA (IF NOT EXISTS)
    repo.mark_placed("a", ["x"], "r", NOW)
    assert repo.placed("a") == {"x"}
