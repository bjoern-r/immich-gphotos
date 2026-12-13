"""The upload selection (`filters`) through the real settings stack: PUT applies
live, persists across a restart, reopens soft rows, and is reported back."""

from fastapi.testclient import TestClient

from immich_gphotos.accounts.build import _merged_settings, build_account_services
from immich_gphotos.accounts.registry import Account, AccountRegistry
from immich_gphotos.api.app import create_app
from immich_gphotos.api.auth import PASSWORD_KEY, hash_password
from immich_gphotos.config import Filters
from immich_gphotos.models import NOT_SELECTED_REASON, Asset, AssetState, Outcome, Priority


def _rig(tmp_path):
    services, loops = build_account_services(tmp_path / "account", env={})
    registry = AccountRegistry(tmp_path / "registry", env={})
    record = registry.accounts_repo.add(
        account_id="acct-1", label="Default", created_at="2026-09-20T10:00:00Z"
    )
    registry.register(Account(record=record, services=services, loops=loops))
    registry.settings.set(PASSWORD_KEY, hash_password("test-password"))
    http = TestClient(create_app(registry), follow_redirects=False)
    assert http.post("/login", data={"password": "test-password"}).status_code == 303
    return http, services, loops


def _asset(asset_id):
    return Asset(
        asset_id,
        f"sum-{asset_id}",
        f"{asset_id}.jpg",
        "IMAGE",
        1,
        "2026-09-17T10:00:00Z",
        None,
        "timeline",
        False,
        False,
    )


BODY = {"album_allowlist": ["al-1"], "tag_allowlist": ["t-1"], "excluded_tags": ["t-x"]}


def test_put_applies_the_selection_live_and_reports_it(tmp_path):
    http, services, loops = _rig(tmp_path)
    before = loops.current

    response = http.put("/api/settings", json={"filters": BODY})

    assert response.status_code == 200
    assert response.json()["filters"] == BODY
    assert services.settings.filters.album_allowlist == frozenset({"al-1"})
    assert services.settings.filters.tag_allowlist == frozenset({"t-1"})
    assert services.settings.filters.excluded_tags == frozenset({"t-x"})
    assert loops.current is not before
    assert http.get("/api/settings").json()["filters"] == BODY


def test_empty_include_lists_mean_upload_everything(tmp_path):
    http, services, _ = _rig(tmp_path)
    http.put("/api/settings", json={"filters": BODY})
    http.put(
        "/api/settings", json={"filters": {"album_allowlist": [], "tag_allowlist": [], "excluded_tags": []}}
    )
    assert services.settings.filters.album_allowlist is None
    assert services.settings.filters.tag_allowlist is None
    assert services.settings.filters.excluded_tags == frozenset()


def test_the_selection_survives_a_restart(tmp_path):
    http, _, _ = _rig(tmp_path)
    http.put("/api/settings", json={"filters": BODY})
    reloaded, _ = build_account_services(tmp_path / "account", env={})
    assert reloaded.settings.filters.album_allowlist == frozenset({"al-1"})
    assert reloaded.settings.filters.excluded_tags == frozenset({"t-x"})
    # Only the selection is persisted; other Filters knobs keep their defaults.
    assert reloaded.settings.filters.allowed_types == Filters().allowed_types


def test_changing_the_selection_reopens_soft_ineligible_rows_but_not_synced_ones(tmp_path):
    http, services, _ = _rig(tmp_path)
    for asset_id in ("soft", "synced", "hard"):
        services.assets.upsert_pending(_asset(asset_id), Priority.BACKFILL)
    services.assets.claim_next(limit=3)
    services.assets.mark_ineligible("soft", NOT_SELECTED_REASON)
    services.assets.mark_synced("synced", "mk", Outcome.UPLOADED)
    services.assets.mark_ineligible("hard", "trashed")

    http.put("/api/settings", json={"filters": BODY})

    assert services.assets.get("soft").state == AssetState.PENDING
    assert services.assets.get("synced").state == AssetState.SYNCED
    assert services.assets.get("hard").state == AssetState.INELIGIBLE


def test_resubmitting_an_unchanged_selection_does_not_reopen_anything(tmp_path):
    http, services, _ = _rig(tmp_path)
    http.put("/api/settings", json={"filters": BODY})
    services.assets.upsert_pending(_asset("soft"), Priority.BACKFILL)
    services.assets.claim_next(limit=1)
    services.assets.mark_ineligible("soft", NOT_SELECTED_REASON)

    http.put("/api/settings", json={"filters": BODY})

    assert services.assets.get("soft").state == AssetState.INELIGIBLE


def test_a_settings_patch_without_filters_leaves_the_selection_alone(tmp_path):
    http, services, _ = _rig(tmp_path)
    http.put("/api/settings", json={"filters": BODY})
    http.put("/api/settings", json={"quality": "saver"})
    assert services.settings.filters.album_allowlist == frozenset({"al-1"})


def test_non_string_ids_are_rejected(tmp_path):
    http, _, _ = _rig(tmp_path)
    assert http.put("/api/settings", json={"filters": {"album_allowlist": [1]}}).status_code == 422


def test_status_reports_what_the_selection_skipped(tmp_path):
    http, services, _ = _rig(tmp_path)
    for asset_id in ("a", "b", "c"):
        services.assets.upsert_pending(_asset(asset_id), Priority.BACKFILL)
    services.assets.claim_next(limit=3)
    for asset_id, reason in (("a", NOT_SELECTED_REASON), ("b", NOT_SELECTED_REASON), ("c", "tag_excluded")):
        services.assets.mark_ineligible(asset_id, reason)
    status = http.get("/api/status").json()
    assert status["skipped_by_selection"] == {"not_selected": 2, "tag_excluded": 1}


def test_the_wizard_options_step_takes_filters_too(tmp_path):
    http, services, _ = _rig(tmp_path)
    assert http.post("/api/wizard/options", json={"filters": BODY}).status_code == 200
    assert services.settings.filters.tag_allowlist == frozenset({"t-1"})


def test_malformed_stored_filters_are_ignored_field_by_field():
    settings = _merged_settings(
        "",
        {"filters": {"album_allowlist": "nope", "tag_allowlist": ["t"], "excluded_tags": [1], "junk": []}},
    )
    assert settings.filters.album_allowlist is None
    assert settings.filters.tag_allowlist == frozenset({"t"})
    assert settings.filters.excluded_tags == frozenset()
    assert _merged_settings("", {"filters": "garbage"}).filters == Filters()
    assert _merged_settings("", {"filters": {"album_allowlist": []}}).filters == Filters()
