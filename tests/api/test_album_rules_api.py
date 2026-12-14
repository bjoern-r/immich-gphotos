"""Album rules through the real settings stack: validation, live apply,
persistence, the Google album list endpoint and the status endpoint."""

from fastapi.testclient import TestClient

from immich_gphotos.accounts.build import _merged_settings, build_account_services
from immich_gphotos.accounts.registry import Account, AccountRegistry
from immich_gphotos.api.app import create_app
from immich_gphotos.api.auth import PASSWORD_KEY, hash_password
from immich_gphotos.gphotos.protocol import GoogleAlbum, GPhotosError
from immich_gphotos.models import ErrorClass
from immich_gphotos.storage_keys import SETTINGS_KEY

OWNED = GoogleAlbum("gp-owned", "Owned", 3, owned=True, shared=False)
JOINED = GoogleAlbum("gp-joined", "Joined", 0, owned=False, shared=True)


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
    services.routing.replace_albums([OWNED, JOINED], services.clock.now())
    return http, services, loops


def body(**overrides):
    rules = {
        "mirror_immich_albums": False,
        "default_target": "gp-joined",
        "rules": [{"name": "Kids", "immich_album_ids": ["alb"], "target": "gp-owned"}],
    }
    rules.update(overrides)
    return {"album_rules": rules}


def test_put_applies_rules_live_persists_and_assigns_ids(tmp_path):
    http, services, loops = _rig(tmp_path)
    before = loops.current

    response = http.put("/api/settings", json=body())

    assert response.status_code == 200
    rules = response.json()["album_rules"]
    assert rules["default_target"] == "gp-joined" and rules["mirror_immich_albums"] is False
    assert rules["rules"][0]["id"]  # server-assigned stable id
    assert services.settings.album_rules.rules[0].target == "gp-owned"
    assert services.settings.albums_enabled is False
    assert loops.current is not before  # live swap
    assert services.runtime is not None
    restarted = _merged_settings("", services.settings_repo.get(SETTINGS_KEY))
    assert restarted.album_rules == services.settings.album_rules


def test_a_rule_keeps_its_id_across_saves(tmp_path):
    http, _, _ = _rig(tmp_path)
    first = http.put("/api/settings", json=body()).json()["album_rules"]
    again = http.put("/api/settings", json={"album_rules": first}).json()["album_rules"]
    assert again["rules"][0]["id"] == first["rules"][0]["id"]


def test_unknown_target_is_rejected(tmp_path):
    http, services, _ = _rig(tmp_path)
    response = http.put("/api/settings", json=body(default_target="gp-nope"))
    assert response.status_code == 422
    assert "Google album list" in response.json()["detail"]
    assert services.settings.album_rules.default_target is None


def test_rule_without_albums_or_tags_is_rejected(tmp_path):
    http, _, _ = _rig(tmp_path)
    rule = {"name": "Empty", "target": "gp-owned"}
    response = http.put("/api/settings", json=body(rules=[rule]))
    assert response.status_code == 422
    assert "at least one Immich album or tag" in response.json()["detail"]


def test_legacy_albums_enabled_edits_only_the_mirror_switch(tmp_path):
    http, services, _ = _rig(tmp_path)
    http.put("/api/settings", json=body(mirror_immich_albums=True))

    response = http.put("/api/settings", json={"albums_enabled": False})

    assert response.status_code == 200
    rules = services.settings.album_rules
    assert rules.mirror_immich_albums is False
    assert rules.default_target == "gp-joined" and len(rules.rules) == 1  # untouched
    assert "albums_enabled" not in (services.settings_repo.get(SETTINGS_KEY) or {})


def test_google_albums_come_from_the_cache(tmp_path):
    http, _, _ = _rig(tmp_path)
    data = http.get("/api/google/albums").json()
    assert {(a["media_key"], a["owned"], a["shared"]) for a in data["albums"]} == {
        ("gp-owned", True, False),
        ("gp-joined", False, True),
    }
    assert data["refreshed_at"]


def test_refresh_is_409_without_real_google_credentials(tmp_path):
    http, _, _ = _rig(tmp_path)
    assert http.get("/api/google/albums?refresh=1").status_code == 409


def test_refresh_relists_with_a_real_client(tmp_path):
    http, services, _ = _rig(tmp_path)

    class Real:
        def list_albums(self):
            return [GoogleAlbum("gp-new", "New", 1, True, False)]

    services.gphotos = Real()
    data = http.get("/api/google/albums?refresh=1").json()
    assert [a["media_key"] for a in data["albums"]] == ["gp-new"]


def test_refresh_reports_a_google_failure_as_409(tmp_path):
    http, services, _ = _rig(tmp_path)

    class Broken:
        def list_albums(self):
            raise GPhotosError("down", ErrorClass.TRANSIENT)

    services.gphotos = Broken()
    response = http.get("/api/google/albums?refresh=1")
    assert response.status_code == 409 and "down" in response.json()["detail"]


def test_status_lists_every_rule_and_the_default(tmp_path):
    http, _, _ = _rig(tmp_path)
    rules = http.put("/api/settings", json=body()).json()["album_rules"]
    status = http.get("/api/album-rules/status").json()["rules"]
    assert set(status) == {rules["rules"][0]["id"], "__default__"}
    assert status["__default__"]["last_error"] is None
