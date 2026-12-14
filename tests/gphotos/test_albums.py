"""Album listing and album-add error handling, on synthetic data only.

The dict shapes below are scrubbed copies of what the library sync returned in
the Phase 0 spike (field "3" of a sync page): an owned album, one the account
owns and shared, and a shared album someone else owns (marked by `d["2"]["20"]`).
"""

import pytest
import requests

from immich_gphotos.gphotos import client as client_module
from immich_gphotos.gphotos.client import GpmcClient, classify_gpmc_error, parse_albums
from immich_gphotos.gphotos.protocol import GPhotosError
from immich_gphotos.models import ErrorClass

OWNED = {"1": "AF1Qip-owned", "2": {"5": "Mine", "7": 2, "8": 1}}
OWNED_SHARED = {"1": "AF1Qip-mine-shared", "2": {"5": "Out", "7": 1, "8": 1, "13": [{"1": 12}, {"1": 15}]}}
JOINED = {"1": "AF1Qip-joined", "2": {"5": "Theirs", "7": 0, "8": 1, "13": [{"1": 12}], "20": {"1": 3}}}


def page(*albums, resume=None):
    root = {"3": list(albums)}
    if resume:
        root["1"] = resume
    return {"1": root}


def test_parse_albums_classifies_owned_and_joined():
    albums = {a.media_key: a for a in parse_albums([page(OWNED, OWNED_SHARED, JOINED)])}

    assert albums["AF1Qip-owned"].owned and not albums["AF1Qip-owned"].shared
    assert albums["AF1Qip-mine-shared"].owned and albums["AF1Qip-mine-shared"].shared
    joined = albums["AF1Qip-joined"]
    assert not joined.owned and joined.shared
    assert (joined.title, joined.item_count) == ("Theirs", 0)


def test_parse_albums_handles_a_single_dict_and_duplicates_and_junk():
    pages = [{"1": {"3": OWNED}}, page(OWNED, {"1": "", "2": {}}, {"no": "key"}, "junk"), {}, None]
    assert [a.media_key for a in parse_albums(pages)] == ["AF1Qip-owned"]


def test_list_albums_follows_resume_tokens(monkeypatch):
    class Api:
        calls: list = []

        def get_library_state(self, token):
            self.calls.append(("state", token))
            return page(OWNED, resume="r1")

        def get_library_page_init(self, token):
            self.calls.append(("page", token))
            return page(JOINED)

    class Inner:
        api = Api()

    gp = GpmcClient("auth")
    monkeypatch.setattr(GpmcClient, "_client", property(lambda self: Inner()))
    assert {a.media_key for a in gp.list_albums()} == {"AF1Qip-owned", "AF1Qip-joined"}
    assert Inner.api.calls == [("state", ""), ("page", "r1")]


def _http_error(status: int) -> requests.exceptions.HTTPError:
    response = requests.Response()
    response.status_code = status
    response._content = b"Requested entity was not found."
    return requests.exceptions.HTTPError(f"{status} Client Error", response=response)


@pytest.mark.parametrize(
    ("status", "expected"), [(403, ErrorClass.NO_PERMISSION), (404, ErrorClass.ALBUM_NOT_FOUND)]
)
def test_album_add_access_errors_never_halt_transfers(monkeypatch, status, expected):
    class Api:
        def add_media_to_album(self, album, keys):
            raise _http_error(status)

    class Inner:
        api = Api()

    gp = GpmcClient("auth")
    monkeypatch.setattr(GpmcClient, "_client", property(lambda self: Inner()))
    with pytest.raises(GPhotosError) as caught:
        gp.add_to_album("album", ["k"])
    assert caught.value.error_class is expected
    assert not expected.halts_transfer()


def test_other_http_errors_keep_their_normal_classification(monkeypatch):
    class Api:
        def add_media_to_album(self, album, keys):
            raise _http_error(503)

    class Inner:
        api = Api()

    gp = GpmcClient("auth")
    monkeypatch.setattr(GpmcClient, "_client", property(lambda self: Inner()))
    with pytest.raises(GPhotosError) as caught:
        gp.add_to_album("album", ["k"])
    assert caught.value.error_class is ErrorClass.TRANSIENT
    assert classify_gpmc_error(client_module._AlbumAccessError(403, "x")) is ErrorClass.NO_PERMISSION
