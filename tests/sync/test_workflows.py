from dataclasses import replace

import pytest

from immich_gphotos.clock import FakeClock
from immich_gphotos.config import Filters, Settings
from immich_gphotos.immich.fake import FakeImmichClient
from immich_gphotos.immich.protocol import ImmichError
from immich_gphotos.services import Services
from immich_gphotos.storage_keys import WORKFLOW_ID_KEY, read_workflow_ids
from immich_gphotos.store.albums import AlbumRepo
from immich_gphotos.store.assets import AssetRepo
from immich_gphotos.store.db import connect
from immich_gphotos.store.events import EventRepo
from immich_gphotos.store.kv import CursorRepo, SettingRepo
from immich_gphotos.sync.workflows import TAG_FILTER_METHOD, sync_workflows, workflow_specs

WITH_FILTER = {"immich-plugin-core#webhook", TAG_FILTER_METHOD}
URL = "http://igp:8080/hooks/immich/a"


def test_no_rules_gives_one_plain_asset_create_workflow():
    (spec,) = workflow_specs(Filters(), WITH_FILTER)
    assert spec.trigger == "AssetCreate" and spec.filter_steps == ()


def test_an_album_include_keeps_the_plain_workflow_even_with_tag_rules():
    f = Filters(album_allowlist=frozenset({"al"}), tag_allowlist=frozenset({"t"}))
    (spec,) = workflow_specs(f, WITH_FILTER)
    assert spec.trigger == "AssetCreate" and spec.filter_steps == ()


def test_tag_include_makes_two_workflows_with_an_any_filter():
    specs = workflow_specs(Filters(tag_allowlist=frozenset({"t2", "t1"})), WITH_FILTER)
    assert [s.trigger for s in specs] == ["AssetMetadataExtraction", "AssetTagged"]
    for spec in specs:
        (step,) = spec.filter_steps
        assert step.method == TAG_FILTER_METHOD
        assert step.config == {"tags": ["t1", "t2"], "matching": "any"}


def test_include_then_exclude_steps_in_that_order():
    f = Filters(tag_allowlist=frozenset({"a"}), excluded_tags=frozenset({"b"}))
    spec = workflow_specs(f, WITH_FILTER)[0]
    assert [s.config["matching"] for s in spec.filter_steps] == ["any", "none"]


def test_excludes_alone_use_only_a_none_filter():
    spec = workflow_specs(Filters(excluded_tags=frozenset({"b"})), WITH_FILTER)[0]
    assert [s.config["matching"] for s in spec.filter_steps] == ["none"]


def test_missing_tag_filter_plugin_falls_back_to_plain():
    (spec,) = workflow_specs(Filters(excluded_tags=frozenset({"b"})), {"immich-plugin-core#webhook"})
    assert spec.trigger == "AssetCreate"


@pytest.fixture
def services(tmp_path):
    conn = connect(tmp_path / "t.db")
    clock = FakeClock()
    return Services(
        assets=AssetRepo(conn, clock),
        albums=AlbumRepo(conn),
        cursors=CursorRepo(conn),
        settings_repo=SettingRepo(conn),
        events=EventRepo(conn, clock),
        runtime=None,
        settings=Settings(),
        webhook_secret="s",
        clock=clock,
        immich=FakeImmichClient(method_keys=WITH_FILTER),
    )


def test_sync_creates_new_workflows_before_deleting_old_ones(services):
    services.workflow_ids = ["old-1"]
    services.settings_repo.set(WORKFLOW_ID_KEY, ["old-1"])
    services.settings = replace(services.settings, filters=Filters(tag_allowlist=frozenset({"t"})))

    ids = sync_workflows(services, public_url=URL)

    assert ids == ["wf-1", "wf-2"]
    assert services.immich.events == ["create:wf-1", "create:wf-2", "delete:old-1"]
    assert read_workflow_ids(services.settings_repo) == ["wf-1", "wf-2"]
    assert services.workflow_ids == ["wf-1", "wf-2"]


def test_legacy_single_string_id_is_read_as_one_item_list_and_replaced(services):
    services.settings_repo.set(WORKFLOW_ID_KEY, "legacy-wf")
    services.workflow_ids = read_workflow_ids(services.settings_repo)
    assert services.workflow_ids == ["legacy-wf"]

    sync_workflows(services, public_url=URL)

    assert services.immich.deleted_workflows == ["legacy-wf"]
    assert read_workflow_ids(services.settings_repo) == ["wf-1"]


def test_an_undeletable_old_workflow_stays_recorded(services):
    services.workflow_ids = ["stuck"]

    def refuse(workflow_id):
        raise ImmichError("nope", 500)

    services.immich.delete_workflow = refuse
    ids = sync_workflows(services, public_url=URL)
    assert ids == ["wf-1"]
    assert services.workflow_ids == ["wf-1", "stuck"]


def test_creation_failure_leaves_the_old_workflows_untouched(services):
    services.workflow_ids = ["old-1"]

    def refuse(**kwargs):
        raise ImmichError("nope", 500)

    services.immich.create_workflow = refuse
    with pytest.raises(ImmichError):
        sync_workflows(services, public_url=URL)
    assert services.workflow_ids == ["old-1"]
    assert services.immich.deleted_workflows == []


def test_without_a_known_webhook_url_nothing_happens(services):
    assert sync_workflows(services) == []
    assert services.immich.created_workflows == []
