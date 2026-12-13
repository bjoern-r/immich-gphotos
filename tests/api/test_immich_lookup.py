"""GET /api/immich/albums and /tags feed the selection pickers. When Immich
cannot be asked they answer 409 (never an empty list) so the UI can say why."""

from immich_gphotos.immich.protocol import ImmichAlbum, ImmichAuthError, ImmichError, ImmichTag


class LiveImmich:
    """Stands for any non-Fake client (the routes refuse a FakeImmichClient)."""

    def __init__(self, permissions=("tag.read",)):
        self.permissions = set(permissions)
        self.album_error = None
        self.tag_error = None

    def list_albums(self):
        if self.album_error:
            raise self.album_error
        return [ImmichAlbum("a2", "Zoo", 3), ImmichAlbum("a1", "Beach", 10)]

    def key_permissions(self):
        return self.permissions

    def list_tags(self):
        if self.tag_error:
            raise self.tag_error
        return [ImmichTag("t2", "Kids", "Family/Kids", "t1"), ImmichTag("t1", "Family", "Family")]


def test_albums_are_listed_with_counts(http, rig_services):
    rig_services.immich = LiveImmich()
    response = http.get("/api/immich/albums")
    assert response.status_code == 200
    assert response.json() == [
        {"id": "a2", "name": "Zoo", "asset_count": 3},
        {"id": "a1", "name": "Beach", "asset_count": 10},
    ]


def test_tags_are_sorted_by_value_so_the_hierarchy_reads_naturally(http, rig_services):
    rig_services.immich = LiveImmich()
    assert [t["value"] for t in http.get("/api/immich/tags").json()] == ["Family", "Family/Kids"]


def test_an_account_still_on_the_fake_client_gets_409(http):
    for path in ("/api/immich/albums", "/api/immich/tags"):
        response = http.get(path)
        assert response.status_code == 409
        assert "not connected" in response.json()["detail"]


def test_albums_409_when_immich_errors(http, rig_services):
    rig_services.immich = LiveImmich()
    rig_services.immich.album_error = ImmichError("boom", 500)
    response = http.get("/api/immich/albums")
    assert response.status_code == 409
    assert "boom" in response.json()["detail"]


def test_tags_409_names_the_missing_permission(http, rig_services):
    rig_services.immich = LiveImmich(permissions={"asset.read"})
    response = http.get("/api/immich/tags")
    assert response.status_code == 409
    assert response.json()["missing_permission"] == "tag.read"


def test_tags_409_when_immich_rejects_the_key_at_request_time(http, rig_services):
    rig_services.immich = LiveImmich()
    rig_services.immich.tag_error = ImmichAuthError("rejected", 403)
    assert http.get("/api/immich/tags").json()["missing_permission"] == "tag.read"


def test_the_albums_endpoint_works_without_tag_read(http, rig_services):
    rig_services.immich = LiveImmich(permissions=set())
    assert http.get("/api/immich/albums").status_code == 200
