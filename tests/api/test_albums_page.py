def test_albums_page_renders_with_its_controls(http):
    response = http.get("/albums")
    assert response.status_code == 200
    body = response.text
    for needle in (
        'name="mirror_immich_albums"',
        'name="default_target"',
        'id="add-rule"',
        'id="refresh-google"',
        "/api/google/albums",
        "/api/album-rules/status",
    ):
        assert needle in body


def test_albums_is_in_the_navigation_and_marked_current(http):
    body = http.get("/albums").text
    assert 'href="/albums"' in body
    assert 'aria-current="page">Albums</a>' in body


def test_dashboard_reports_the_albums_summary(http):
    assert 'id="albums-summary"' in http.get("/").text
    summary = http.get("/api/status").json()["albums"]
    assert summary == {"mirror": True, "rules": 0, "default": False, "errors": 0}
