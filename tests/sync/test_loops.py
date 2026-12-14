import threading
from datetime import timedelta

import pytest

from immich_gphotos.clock import FakeClock
from immich_gphotos.config import AlbumRule, AlbumRules, Settings
from immich_gphotos.store.db import connect
from immich_gphotos.store.events import EventRepo
from immich_gphotos.sync.loops import BackgroundLoops


class Spy:
    def __init__(self, **returns):
        self.calls = []
        self._returns = returns

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append(name)
            return self._returns.get(name)

        return record


class StubRuntime(Spy):
    paused_reason = None


class StubBackfill(Spy):
    def __init__(self, running: bool):
        super().__init__()
        self._running = running

    def is_running(self):
        return self._running

    def run_slice(self, pages=1):
        self.calls.append("run_slice")
        return None


class StubAssets(Spy):
    def requeue_stale_uploading(self, older_than):
        self.calls.append("requeue_stale_uploading")
        return 0


@pytest.fixture
def rig(tmp_path):
    clock = FakeClock()
    events = EventRepo(connect(tmp_path / "t.db"), clock)
    return clock, events


def loops(clock, events, settings, backfill_running=False, sweeper=None, assets=None):
    return BackgroundLoops(
        runtime=StubRuntime(),
        reconciler=Spy(),
        backfill=StubBackfill(backfill_running),
        album_mirror=Spy(),
        deletion_sweeper=sweeper or Spy(),
        settings=settings,
        clock=clock,
        events=events,
        assets=assets or StubAssets(),
    )


def test_first_iteration_reconciles_and_ticks(rig):
    clock, events = rig
    loop = loops(clock, events, Settings())
    ran = loop.iterate()
    assert ran["reconciled"] is True
    assert "tick" in loop._runtime.calls


def test_reconcile_waits_for_the_interval(rig):
    clock, events = rig
    loop = loops(clock, events, Settings(reconcile_interval=timedelta(minutes=15)))
    loop.iterate()
    clock.advance(timedelta(minutes=5))
    assert loop.iterate()["reconciled"] is False
    clock.advance(timedelta(minutes=11))
    assert loop.iterate()["reconciled"] is True


def test_backfill_slices_only_while_running(rig):
    clock, events = rig
    idle = loops(clock, events, Settings(), backfill_running=False)
    idle.iterate()
    assert "run_slice" not in idle._backfill.calls

    busy = loops(clock, events, Settings(), backfill_running=True)
    busy.iterate()
    assert "run_slice" in busy._backfill.calls


def test_albums_are_mirrored_only_when_the_mirror_rule_is_on(rig):
    clock, events = rig
    off = loops(clock, events, Settings(album_rules=AlbumRules(mirror_immich_albums=False)))
    off.iterate()
    assert off._album_mirror.calls == []

    on = loops(clock, events, Settings(album_rules=AlbumRules(mirror_immich_albums=True)))
    on.iterate()
    assert "sync_once" in on._album_mirror.calls


def test_album_router_runs_on_the_reconcile_cadence_only_when_rules_exist(rig):
    clock, events = rig
    rule = AlbumRule("r1", "r", "gp-1", immich_album_ids=frozenset({"alb"}))
    quiet = loops(clock, events, Settings(album_rules=AlbumRules()))
    quiet._album_router = Spy()
    quiet.iterate()
    assert quiet._album_router.calls == []

    active = loops(clock, events, Settings(album_rules=AlbumRules(rules=(rule,))))
    active._album_router = Spy()
    active.iterate()
    assert active._album_router.calls == ["sync_once"]
    active.iterate()  # not due again until the reconcile interval has passed
    assert active._album_router.calls == ["sync_once"]


def test_a_halting_router_error_pauses_the_runtime(rig):
    from immich_gphotos.gphotos.protocol import GPhotosError
    from immich_gphotos.models import ErrorClass

    clock, events = rig
    rule = AlbumRule("r1", "r", "gp-1", immich_album_ids=frozenset({"alb"}))
    active = loops(clock, events, Settings(album_rules=AlbumRules(rules=(rule,))))

    class Boom:
        def sync_once(self):
            raise GPhotosError("denied", ErrorClass.AUTH_INVALID)

    active._album_router = Boom()
    active._runtime.pause = lambda reason: active._runtime.calls.append(("pause", reason))
    active.iterate()
    assert any(c[0] == "pause" for c in active._runtime.calls if isinstance(c, tuple))


def test_deletion_sweep_runs_only_when_enabled(rig):
    clock, events = rig
    off = loops(clock, events, Settings(deletions_enabled=False))
    off.iterate()
    assert off._deletion_sweeper.calls == []


def test_a_blocked_deletion_plan_is_reported_as_an_event(rig):
    clock, events = rig

    class BlockedSweeper:
        def plan(self):
            from immich_gphotos.sync.deletions import DeletionPlan

            return DeletionPlan(
                checksums=["x"], asset_ids=["a"], blocked=True, reason="absolute limit exceeded: 900 > 500"
            )

        def execute(self, plan):
            raise AssertionError("must not execute a blocked plan")

    loop = loops(clock, events, Settings(deletions_enabled=True), sweeper=BlockedSweeper())
    loop.iterate()
    assert any("absolute limit" in e["message"] for e in events.recent(10))


def test_a_paused_runtime_is_retried_after_the_cooldown(rig):
    """Without this the service would stay halted forever after one auth failure."""
    clock, events = rig

    class PausedRuntime(Spy):
        paused_reason = "auth_invalid"

        def resume(self):
            self.calls.append("resume")
            type(self).paused_reason = None

    loop = BackgroundLoops(
        runtime=PausedRuntime(),
        reconciler=Spy(),
        backfill=StubBackfill(False),
        album_mirror=Spy(),
        deletion_sweeper=Spy(),
        settings=Settings(),
        clock=clock,
        events=events,
        assets=StubAssets(),
    )
    assert loop.iterate()["resumed"] is False  # cooldown starts now
    clock.advance(timedelta(minutes=5))
    assert loop.iterate()["resumed"] is False
    clock.advance(timedelta(minutes=6))
    assert loop.iterate()["resumed"] is True
    PausedRuntime.paused_reason = "auth_invalid"  # restore for other tests


def test_a_tick_failure_does_not_abort_the_rest_of_the_iteration(rig):
    """I4: every other step in iterate() goes through _safely, but tick()
    did not -- a raise from it (I1's RuntimeError from a settings save
    racing an in-flight tick, an Immich failure inside the album allowlist
    resolution, or a sqlite error from mark_ineligible/
    media_key_for_checksum, both of which sit outside Worker.process's own
    try block) used to abort this whole iterate() call, skipping reconcile,
    stale-upload recovery, album sync, deletions and backfill for that
    pass."""
    clock, events = rig

    class FailingRuntime(Spy):
        paused_reason = None

        def tick(self):
            raise RuntimeError("boom")

    assets = StubAssets()
    loop = BackgroundLoops(
        runtime=FailingRuntime(),
        reconciler=Spy(),
        backfill=StubBackfill(False),
        album_mirror=Spy(),
        deletion_sweeper=Spy(),
        settings=Settings(),
        clock=clock,
        events=events,
        assets=assets,
    )

    ran = loop.iterate()

    assert ran["reconciled"] is True  # the rest of the pass still ran
    assert "requeue_stale_uploading" in assets.calls
    assert any("tick failed" in e["message"] for e in events.recent(10))


def test_run_forever_stops_when_the_event_is_set(rig):
    clock, events = rig
    loop = loops(clock, events, Settings())
    stop = threading.Event()
    calls = []

    def fake_sleep(_seconds):
        calls.append(1)
        if len(calls) >= 3:
            stop.set()

    loop.run_forever(stop, sleep=fake_sleep)
    assert len(calls) == 3


def test_stale_uploads_are_requeued_periodically(rig):
    """Correction 2: requeue_stale_uploading must run on the reconcile cadence too,
    not only once at startup in build_account_services -- otherwise a crash
    mid-upload strands assets in UPLOADING until someone notices and restarts
    the container."""
    clock, events = rig
    assets = StubAssets()
    loop = loops(clock, events, Settings(reconcile_interval=timedelta(minutes=15)), assets=assets)
    loop.iterate()
    assert "requeue_stale_uploading" in assets.calls

    assets.calls.clear()
    clock.advance(timedelta(minutes=5))
    loop.iterate()
    assert "requeue_stale_uploading" not in assets.calls  # only on the reconcile cadence

    clock.advance(timedelta(minutes=11))
    loop.iterate()
    assert "requeue_stale_uploading" in assets.calls


def test_run_forever_survives_a_bad_iteration(rig, caplog):
    """Correction 3: one exception from iterate() must not kill the background
    thread -- otherwise backups silently stop while the rest of the service
    looks healthy. The failure must be logged (through the redacting logger)
    so it is observable, without a supervisor being built."""
    clock, events = rig
    loop = loops(clock, events, Settings())

    attempts = {"n": 0}

    def bad_iterate():
        attempts["n"] += 1
        raise RuntimeError("boom")

    loop.iterate = bad_iterate

    calls = []
    stop = threading.Event()

    def fake_sleep(_seconds):
        calls.append(1)
        if len(calls) >= 3:
            stop.set()

    with caplog.at_level("ERROR"):
        loop.run_forever(stop, sleep=fake_sleep)

    assert attempts["n"] == 3
    assert any(record.exc_info and "boom" in str(record.exc_info[1]) for record in caplog.records)


def test_selection_sweep_reopens_assets_added_to_an_album_without_any_updated_at_change(tmp_path):
    """Adding an asset to an album changes nothing in Immich's timestamps, so
    only the per-reconcile sweep can notice. End to end with a real Runtime."""
    from datetime import UTC, datetime

    from immich_gphotos.config import Filters, RetryPolicy
    from immich_gphotos.gphotos.fake import FakeGooglePhotosClient
    from immich_gphotos.immich.fake import FakeImmichClient
    from immich_gphotos.models import Asset, AssetState, Priority
    from immich_gphotos.store.assets import AssetRepo
    from immich_gphotos.sync.bytes import ByteResolver
    from immich_gphotos.sync.runtime import Runtime
    from immich_gphotos.sync.selection import SelectionResolver
    from immich_gphotos.sync.worker import Worker

    clock = FakeClock(datetime(2026, 9, 17, 12, tzinfo=UTC))
    conn = connect(tmp_path / "t.db")
    assets = AssetRepo(conn, clock)
    events = EventRepo(conn, clock)
    filters = Filters(album_allowlist=frozenset({"album-1"}))
    settings = Settings(filters=filters, reconcile_interval=timedelta(minutes=15))
    immich = FakeImmichClient(albums={"album-1": []})
    resolver = SelectionResolver(immich, filters, clock)
    worker = Worker(
        assets,
        FakeGooglePhotosClient(),
        ByteResolver(immich, scratch=tmp_path / "s"),
        filters,
        RetryPolicy(jitter=0.0),
        clock,
    )
    runtime = Runtime(assets, worker, settings, clock, events, resolver=resolver)
    loop = BackgroundLoops(
        runtime=runtime,
        reconciler=Spy(),
        backfill=StubBackfill(False),
        album_mirror=Spy(),
        deletion_sweeper=Spy(),
        settings=settings,
        clock=clock,
        events=events,
        assets=assets,
        resolver=resolver,
    )
    asset = Asset(
        "a1", "sum-a1", "a1.jpg", "IMAGE", 1, "2026-09-17T10:00:00Z", None, "timeline", False, False
    )
    assets.upsert_pending(asset, Priority.BACKFILL)

    loop.iterate()
    assert assets.get("a1").state == AssetState.INELIGIBLE
    assert assets.get("a1").ineligible_reason == "not_selected"

    immich.albums["album-1"].append("a1")  # no updatedAt change, no upsert
    clock.advance(timedelta(minutes=16))  # next reconcile; also past the cache TTL
    loop.iterate()  # sweep reopens it ...
    loop.iterate()  # ... and the next tick syncs it

    assert assets.get("a1").state == AssetState.SYNCED


def test_a_failing_selection_sweep_is_recorded_and_does_not_stop_the_pass(rig):
    clock, events = rig

    class Boom:
        has_rules = True

        def resolve(self):
            raise RuntimeError("immich down")

    loop = loops(clock, events, Settings())
    loop._resolver = Boom()
    loop.iterate()
    assert any("selection sweep failed" in e["message"] for e in events.recent(10))
