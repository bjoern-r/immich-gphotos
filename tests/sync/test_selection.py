from datetime import UTC, datetime, timedelta

import pytest

from immich_gphotos.clock import FakeClock
from immich_gphotos.config import Filters
from immich_gphotos.immich.fake import FakeImmichClient
from immich_gphotos.immich.protocol import ImmichTag
from immich_gphotos.sync.selection import CACHE_TTL, SelectionResolver, expand_tag_ids

TAGS = [
    ImmichTag("family", "Family", "Family"),
    ImmichTag("kids", "Kids", "Family/Kids", "family"),
    ImmichTag("familiar", "Familiar", "Familiar"),  # shares a string prefix, not a path prefix
    ImmichTag("work", "Work", "Work"),
]


def make(filters, **kwargs):
    clock = FakeClock(datetime(2026, 9, 17, tzinfo=UTC))
    immich = FakeImmichClient(tags=TAGS, **kwargs)
    return SelectionResolver(immich, filters, clock), immich, clock


def test_expand_includes_descendants_but_not_string_prefix_lookalikes():
    assert expand_tag_ids(frozenset({"family"}), TAGS) == {"family", "kids"}
    assert expand_tag_ids(frozenset({"kids"}), TAGS) == {"kids"}


def test_no_rules_means_no_include_set_and_no_immich_calls():
    resolver, immich, _ = make(Filters())
    selection = resolver.resolve()
    assert selection.included is None and selection.excluded == frozenset()
    assert immich.album_asset_ids_calls == [] and immich.tag_asset_ids_calls == []


def test_included_is_the_union_of_albums_and_tags_with_children():
    resolver, _, _ = make(
        Filters(album_allowlist=frozenset({"al"}), tag_allowlist=frozenset({"family"})),
        albums={"al": ["a1"]},
        tag_assets={"family": ["a2"], "kids": ["a3"], "work": ["nope"]},
    )
    assert resolver.resolve().included == {"a1", "a2", "a3"}


def test_excluded_tags_expand_to_descendants():
    resolver, _, _ = make(
        Filters(excluded_tags=frozenset({"family"})), tag_assets={"family": ["x"], "kids": ["y"]}
    )
    selection = resolver.resolve()
    assert selection.included is None
    assert selection.excluded == {"x", "y"}


def test_results_are_cached_until_the_ttl_expires():
    resolver, immich, clock = make(Filters(album_allowlist=frozenset({"al"})), albums={"al": ["a1"]})
    resolver.resolve()
    clock.advance(CACHE_TTL - timedelta(seconds=1))
    resolver.resolve()
    assert immich.album_asset_ids_calls == ["al"]

    immich.albums["al"].append("a2")
    clock.advance(timedelta(seconds=2))
    assert resolver.resolve().included == {"a1", "a2"}
    assert immich.album_asset_ids_calls == ["al", "al"]


def test_a_failure_propagates_and_is_not_cached():
    resolver, immich, _ = make(Filters(album_allowlist=frozenset({"al"})), albums={"al": ["a1"]})

    def boom(album_id):
        raise RuntimeError("immich down")

    good = immich.album_asset_ids
    immich.album_asset_ids = boom
    with pytest.raises(RuntimeError):
        resolver.resolve()

    immich.album_asset_ids = good
    assert resolver.resolve().included == {"a1"}
