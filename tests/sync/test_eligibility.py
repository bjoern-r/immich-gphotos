from dataclasses import replace

from immich_gphotos.config import Filters
from immich_gphotos.models import Asset
from immich_gphotos.sync.eligibility import check_eligibility
from immich_gphotos.sync.selection import Selection

BASE = Asset(
    immich_id="a1",
    checksum="qvTGHdzF6KLavt4PO0gs2a6pQ00=",
    filename="IMG_0001.JPG",
    type="IMAGE",
    size_bytes=2_000_000,
    immich_updated_at="2026-09-17T10:00:00Z",
    original_path="/data/upload/a1.jpg",
    visibility="timeline",
    is_offline=False,
    is_trashed=False,
    tags=(),
)


def test_ordinary_timeline_asset_is_eligible():
    assert check_eligibility(BASE, Filters()) is None


def test_hidden_visibility_is_excluded():
    """This single rule excludes every extracted motion-photo and live-photo video."""
    assert check_eligibility(replace(BASE, visibility="hidden"), Filters()) == "hidden"


def test_locked_visibility_is_excluded():
    assert check_eligibility(replace(BASE, visibility="locked"), Filters()) == "locked"


def test_archived_is_included_by_default_and_excludable():
    archived = replace(BASE, visibility="archive")
    assert check_eligibility(archived, Filters()) is None
    assert check_eligibility(archived, Filters(include_archived=False)) == "archived"


def test_trashed_and_offline_are_excluded():
    assert check_eligibility(replace(BASE, is_trashed=True), Filters()) == "trashed"
    assert check_eligibility(replace(BASE, is_offline=True), Filters()) == "offline"


def test_size_cap():
    f = Filters(max_size_bytes=1_000_000)
    assert check_eligibility(BASE, f) == "too_large"
    assert check_eligibility(replace(BASE, size_bytes=None), f) is None  # unknown size passes


def test_type_filter():
    f = Filters(allowed_types=frozenset({"IMAGE"}))
    assert check_eligibility(replace(BASE, type="VIDEO"), f) == "type_excluded"


def test_raw_filter_is_case_insensitive():
    f = Filters(skip_raw=True)
    assert check_eligibility(replace(BASE, filename="DSC_1.arw"), f) == "raw"
    assert check_eligibility(replace(BASE, filename="DSC_1.CR2"), f) == "raw"
    assert check_eligibility(BASE, f) is None


def sel(included=None, excluded=()):
    return Selection(None if included is None else frozenset(included), frozenset(excluded))


def test_excluded_tag_blocks_by_asset_id():
    f = Filters(excluded_tags=frozenset({"tag-private"}))
    assert check_eligibility(BASE, f, sel(excluded={"a1"})) == "tag_excluded"
    assert check_eligibility(BASE, f, sel(excluded={"someone-else"})) is None


def test_asset_tags_field_is_no_longer_consulted():
    """Immich search never returns tags, so only the resolved Selection counts."""
    f = Filters(excluded_tags=frozenset({"private"}))
    assert check_eligibility(replace(BASE, tags=("private",)), f, sel()) is None


def test_include_rules_admit_members_and_reject_the_rest():
    f = Filters(album_allowlist=frozenset({"album-1"}))
    assert check_eligibility(BASE, f, sel(included={"a1", "other"})) is None
    other = replace(BASE, immich_id="not-in-album")
    assert check_eligibility(other, f, sel(included={"a1"})) == "not_selected"


def test_exclusion_wins_over_inclusion():
    f = Filters(album_allowlist=frozenset({"album-1"}), excluded_tags=frozenset({"t"}))
    assert check_eligibility(BASE, f, sel(included={"a1"}, excluded={"a1"})) == "tag_excluded"


def test_no_include_rules_means_everything_is_uploaded():
    assert check_eligibility(BASE, Filters(), None) is None
    assert check_eligibility(BASE, Filters(), sel()) is None
    assert check_eligibility(BASE, Filters(), sel(excluded={"zzz"})) is None


def test_an_empty_include_set_admits_nothing():
    """Rules exist but match no assets: nothing is selected (distinct from None)."""
    assert check_eligibility(BASE, Filters(), sel(included=())) == "not_selected"


def test_reasons_are_stable_strings():
    """The UI groups by reason, so these must not drift."""
    assert check_eligibility(replace(BASE, visibility="hidden"), Filters()) == "hidden"
