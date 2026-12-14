from dataclasses import replace

import pytest

from immich_gphotos.clock import FakeClock
from immich_gphotos.config import AlbumRule, AlbumRules, Settings
from immich_gphotos.gphotos.fake import FakeGooglePhotosClient
from immich_gphotos.gphotos.protocol import GoogleAlbum, GPhotosError
from immich_gphotos.immich.fake import FakeImmichClient
from immich_gphotos.immich.protocol import ImmichTag
from immich_gphotos.models import Asset, ErrorClass, Outcome, Priority
from immich_gphotos.store.assets import AssetRepo
from immich_gphotos.store.db import connect
from immich_gphotos.store.events import EventRepo
from immich_gphotos.store.kv import CursorRepo
from immich_gphotos.store.routing import RoutingRepo
from immich_gphotos.sync import album_rules as ar
from immich_gphotos.sync.album_rules import DEFAULT_RULE_ID, AlbumRouter

OWNED = GoogleAlbum("gp-owned", "Owned", 0, owned=True, shared=False)
SHARED = GoogleAlbum("gp-shared", "Shared", 0, owned=False, shared=True)
TAGS = [ImmichTag("t-fam", "Family", "Family"), ImmichTag("t-kid", "Kids", "Family/Kids", "t-fam")]


def asset(i: str) -> Asset:
    return Asset(
        immich_id=i,
        checksum=f"sum-{i}",
        filename=f"{i}.jpg",
        type="IMAGE",
        size_bytes=1,
        immich_updated_at="2026-09-17T10:00:00Z",
        original_path=None,
        visibility="timeline",
        is_offline=False,
        is_trashed=False,
    )


class Rig:
    def __init__(self, tmp_path, *, albums=None, tag_assets=None, seeded=(OWNED, SHARED), **gp_kwargs):
        self.conn = connect(tmp_path / "t.db")
        self.clock = FakeClock()
        self.assets = AssetRepo(self.conn, self.clock)
        self.routing = RoutingRepo(self.conn)
        self.cursors = CursorRepo(self.conn)
        self.events = EventRepo(self.conn, self.clock)
        self.immich = FakeImmichClient(albums=albums or {}, tags=TAGS, tag_assets=tag_assets or {})
        self.gphotos = FakeGooglePhotosClient(seeded_albums=seeded, **gp_kwargs)
        self.routing.replace_albums(self.gphotos.list_albums(), self.clock.now())

    def sync(self, *ids):
        for i in ids:
            self.assets.upsert_pending(asset(i), Priority.WEBHOOK)
            self.assets.claim_next(limit=1)
            self.assets.mark_synced(i, f"key-{i}", Outcome.UPLOADED)

    def router(self, rules: AlbumRules, **kw) -> AlbumRouter:
        settings = replace(Settings(), album_rules=rules)
        return AlbumRouter(
            self.immich,
            self.gphotos,
            self.routing,
            self.assets,
            self.cursors,
            self.events,
            settings,
            self.clock,
            rand=lambda: 0.5,
            **kw,
        )

    def added_to(self, album: str) -> list[str]:
        return self.gphotos.albums.get(album, [])


@pytest.fixture
def rig(tmp_path):
    return Rig(
        tmp_path, albums={"alb": ["a", "b"], "alb2": ["b", "c"]}, tag_assets={"t-fam": ["a"], "t-kid": ["c"]}
    )


def rule(rid="r1", target="gp-owned", albums=(), tags=(), combine="any", enabled=True) -> AlbumRule:
    return AlbumRule(rid, rid, target, enabled, frozenset(albums), frozenset(tags), combine)


def test_album_rule_files_matching_synced_assets(rig):
    rig.sync("a", "b", "c", "d")
    rules = AlbumRules(rules=(rule(albums=["alb"]),))

    result = rig.router(rules).sync_once()

    assert result.added == 2
    assert sorted(rig.added_to("gp-owned")) == ["key-a", "key-b"]


def test_unsynced_assets_are_not_filed_yet_then_picked_up_later(rig):
    rig.sync("a")
    router = rig.router(AlbumRules(rules=(rule(albums=["alb"]),)))
    router.sync_once()
    assert rig.added_to("gp-owned") == ["key-a"]

    rig.sync("b")  # retroactive: the next run files it
    router.sync_once()
    assert sorted(rig.added_to("gp-owned")) == ["key-a", "key-b"]


def test_second_run_adds_nothing(rig):
    rig.sync("a", "b")
    router = rig.router(AlbumRules(rules=(rule(albums=["alb"]),)))
    router.sync_once()
    assert router.sync_once().added == 0
    assert len(rig.gphotos.add_calls) == 1


def test_tag_rule_includes_child_tags(rig):
    rig.sync("a", "c")
    rig.router(AlbumRules(rules=(rule(tags=["t-fam"]),))).sync_once()
    assert sorted(rig.added_to("gp-owned")) == ["key-a", "key-c"]


@pytest.mark.parametrize(("combine", "expected"), [("any", ["key-b", "key-c"]), ("all", ["key-c"])])
def test_any_and_all_combine_album_and_tag_matches(rig, combine, expected):
    rig.sync("a", "b", "c")
    # alb2 = {b, c}; t-kid = {c}
    r = rule(albums=["alb2"], tags=["t-kid"], combine=combine)
    rig.router(AlbumRules(rules=(r,))).sync_once()
    assert sorted(rig.added_to("gp-owned")) == expected


def test_asset_goes_into_every_matching_rule(rig):
    rig.sync("b")
    rules = AlbumRules(
        rules=(rule("r1", "gp-owned", albums=["alb"]), rule("r2", "gp-shared", albums=["alb2"]))
    )
    rig.router(rules).sync_once()
    assert rig.added_to("gp-owned") == ["key-b"]
    assert rig.added_to("gp-shared") == ["key-b"]


def test_default_target_only_gets_assets_no_rule_matched(rig):
    rig.sync("a", "z")
    rules = AlbumRules(default_target="gp-shared", rules=(rule(albums=["alb"]),))
    rig.router(rules).sync_once()
    assert rig.added_to("gp-owned") == ["key-a"]
    assert rig.added_to("gp-shared") == ["key-z"]


def test_disabled_rule_does_not_count_as_a_match_for_the_default(rig):
    rig.sync("a")
    rules = AlbumRules(default_target="gp-shared", rules=(rule(albums=["alb"], enabled=False),))
    rig.router(rules).sync_once()
    assert rig.added_to("gp-owned") == []
    assert rig.added_to("gp-shared") == ["key-a"]


def test_two_rules_with_the_same_target_add_an_asset_once(rig):
    rig.sync("b")
    rules = AlbumRules(
        rules=(rule("r1", "gp-shared", albums=["alb"]), rule("r2", "gp-shared", albums=["alb2"]))
    )
    rig.router(rules).sync_once()
    assert rig.added_to("gp-shared") == ["key-b"]


def test_changing_a_rule_removes_nothing(rig):
    rig.sync("a", "b")
    rig.router(AlbumRules(rules=(rule(albums=["alb"]),))).sync_once()
    rig.router(AlbumRules(rules=(rule(albums=["alb2"]),))).sync_once()
    assert "key-a" in rig.added_to("gp-owned")  # never removed
    assert rig.gphotos.trashed == []


def test_placements_are_written_only_after_a_successful_batch(rig):
    rig.sync("a", "b")
    rig.gphotos.add_failures["gp-owned"] = GPhotosError("boom", ErrorClass.TRANSIENT)
    rig.router(AlbumRules(rules=(rule(albums=["alb"]),))).sync_once()
    assert rig.routing.placed("gp-owned") == set()

    del rig.gphotos.add_failures["gp-owned"]
    rig.clock.advance(ar.timedelta(hours=2))
    rig.router(AlbumRules(rules=(rule(albums=["alb"]),))).sync_once()
    assert rig.routing.placed("gp-owned") == {"a", "b"}


def test_owned_target_overflows_into_a_numbered_album(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "GOOGLE_ALBUM_LIMIT", 2)
    monkeypatch.setattr(ar, "ALBUM_BATCH", 2)
    rig = Rig(tmp_path, albums={"alb": ["a", "b", "c"]})
    rig.sync("a", "b", "c")
    rig.router(AlbumRules(rules=(rule(albums=["alb"]),))).sync_once()

    assert len(rig.added_to("gp-owned")) == 2
    assert len(rig.gphotos.albums["album-Owned (2)"]) == 1
    assert [o.position for o in rig.routing.overflow_chain("gp-owned")] == [2]


def test_shared_target_stops_with_album_full(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "GOOGLE_ALBUM_LIMIT", 1)
    monkeypatch.setattr(ar, "ALBUM_BATCH", 1)
    rig = Rig(tmp_path, albums={"alb": ["a", "b"]})
    rig.sync("a", "b")
    router = rig.router(AlbumRules(rules=(rule(target="gp-shared", albums=["alb"]),)))
    router.sync_once()

    assert len(rig.added_to("gp-shared")) == 1
    assert router.status("r1").album_full is True
    assert not any(k.startswith("album-") for k in rig.gphotos.albums)  # no overflow created


def test_permission_error_isolates_one_rule_and_backs_off(rig):
    rig.sync("a", "b")
    rig.gphotos.add_failures["gp-shared"] = GPhotosError("no", ErrorClass.NO_PERMISSION)
    rules = AlbumRules(
        rules=(rule("bad", "gp-shared", albums=["alb"]), rule("good", "gp-owned", albums=["alb"]))
    )
    router = rig.router(rules)

    result = router.sync_once()

    assert result.errors == {"bad": "no_permission"}
    assert sorted(rig.added_to("gp-owned")) == ["key-a", "key-b"]
    assert router.status("bad").last_error == "no_permission"
    calls = len(rig.gphotos.add_calls)
    router.sync_once()  # still backed off: not retried immediately
    assert len(rig.gphotos.add_calls) == calls


def test_halting_error_propagates(rig):
    rig.sync("a")
    rig.gphotos.add_failures["gp-owned"] = GPhotosError("auth", ErrorClass.AUTH_INVALID)
    with pytest.raises(GPhotosError):
        rig.router(AlbumRules(rules=(rule(albums=["alb"]),))).sync_once()


def test_pending_counts_per_rule(rig):
    rig.sync("a", "b")
    rules = AlbumRules(default_target="gp-shared", rules=(rule(albums=["alb"]),))
    router = rig.router(rules)
    assert router.pending() == {"r1": 2, DEFAULT_RULE_ID: 0}
    router.sync_once()
    assert router.pending() == {"r1": 0, DEFAULT_RULE_ID: 0}
