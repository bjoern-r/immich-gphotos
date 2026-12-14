"""Files already-synced assets into the Google albums the account's rules choose.

Runs on the reconcile cadence (`BackgroundLoops.iterate`), never from the upload
path: an asset must be synced (have a Google media key) before it can be filed,
and rules are evaluated from Immich's current album/tag membership. The set
difference "matching and synced, minus already placed" makes rules retroactive
for free. Nothing is ever removed from a Google album.

The mirror-every-Immich-album rule is NOT handled here; it keeps running
through `sync.albums.AlbumMirror` with its own tables, on purpose.
"""

import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from immich_gphotos.clock import Clock
from immich_gphotos.config import AlbumRule, RetryPolicy, Settings
from immich_gphotos.gphotos.protocol import GooglePhotosClient, GPhotosError
from immich_gphotos.immich.protocol import ImmichClient, ImmichTag
from immich_gphotos.models import ErrorClass
from immich_gphotos.store.assets import AssetRepo
from immich_gphotos.store.events import EventRepo
from immich_gphotos.store.kv import CursorRepo
from immich_gphotos.store.routing import RoutingRepo
from immich_gphotos.sync.backoff import next_delay
from immich_gphotos.sync.selection import expand_tag_ids

GOOGLE_ALBUM_LIMIT = 20_000
ALBUM_BATCH = 500
DEFAULT_RULE_ID = "__default__"
STATUS_PREFIX = "album_rule:"

# Rule error codes shown in the UI.
ERR_NO_PERMISSION = "no_permission"
ERR_NOT_FOUND = "album_not_found"
ERR_OTHER = "error"


def status_key(rule_id: str) -> str:
    return f"{STATUS_PREFIX}{rule_id}"


@dataclass
class RuleStatus:
    last_run: str | None = None
    added_total: int = 0
    last_error: str | None = None
    album_full: bool = False
    failures: int = 0
    retry_after: str | None = None

    def to_json(self) -> str:
        return json.dumps(self.__dict__)

    @classmethod
    def from_json(cls, raw: str | None) -> "RuleStatus":
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
        except ValueError:
            return cls()
        if not isinstance(data, dict):
            return cls()
        known = {k: v for k, v in data.items() if k in cls().__dict__}
        return cls(**known)


@dataclass
class RouteResult:
    added: int = 0
    rules_run: int = 0
    errors: dict[str, str] = field(default_factory=dict)


@dataclass
class _Plan:
    rule_id: str
    name: str
    target: str
    asset_ids: list[str]


class AlbumRouter:
    def __init__(
        self,
        immich: ImmichClient,
        gphotos: GooglePhotosClient,
        routing: RoutingRepo,
        assets: AssetRepo,
        cursors: CursorRepo,
        events: EventRepo,
        settings: Settings,
        clock: Clock,
        retry: RetryPolicy | None = None,
        rand: Callable[[], float] | None = None,
    ) -> None:
        self._immich = immich
        self._gphotos = gphotos
        self._routing = routing
        self._assets = assets
        self._cursors = cursors
        self._events = events
        self._rules = settings.album_rules
        self._clock = clock
        self._retry = retry or settings.retry
        self._rand = rand

    # -- status ----------------------------------------------------------------
    def status(self, rule_id: str) -> RuleStatus:
        return RuleStatus.from_json(self._cursors.get(status_key(rule_id)))

    def _save(self, rule_id: str, status: RuleStatus) -> None:
        self._cursors.set(status_key(rule_id), status.to_json())

    # -- planning --------------------------------------------------------------
    def plan(self) -> list[_Plan]:
        """What each target should still receive, per enabled rule plus the default.

        Raises if Immich cannot be asked: nothing is filed on a guess.
        """
        rules = [r for r in self._rules.rules if r.enabled]
        if not rules and not self._rules.default_target:
            return []
        synced = self._assets.synced_media_keys()
        if not synced:
            return []
        tags: list[ImmichTag] | None = None
        plans: list[_Plan] = []
        matched: set[str] = set()
        for rule in rules:
            if rule.tag_ids and tags is None:
                tags = self._immich.list_tags()
            ids = self._match(rule, tags or []) & synced.keys()
            matched |= ids
            plans.append(_Plan(rule.id, rule.name, rule.target, sorted(ids)))
        if self._rules.default_target:
            rest = sorted(synced.keys() - matched)
            plans.append(_Plan(DEFAULT_RULE_ID, "default album", self._rules.default_target, rest))
        return plans

    def _match(self, rule: AlbumRule, tags: list[ImmichTag]) -> set[str]:
        album_ids: set[str] = set()
        for album_id in rule.immich_album_ids:
            album_ids.update(self._immich.album_asset_ids(album_id))
        tag_ids: set[str] = set()
        for tag_id in expand_tag_ids(rule.tag_ids, tags):
            tag_ids.update(self._immich.tag_asset_ids(tag_id))
        if rule.immich_album_ids and rule.tag_ids:
            return album_ids & tag_ids if rule.combine == "all" else album_ids | tag_ids
        return album_ids if rule.immich_album_ids else tag_ids

    def pending(self) -> dict[str, int]:
        """Per rule id, how many synced assets still need filing (for the UI)."""
        out: dict[str, int] = {}
        for plan in self.plan():
            placed = self._routing.placed(plan.target)
            out[plan.rule_id] = sum(1 for a in plan.asset_ids if a not in placed)
        return out

    # -- running ---------------------------------------------------------------
    def refresh_albums(self) -> None:
        """Re-read Google's album list into the cache. Raises `GPhotosError`."""
        self._routing.replace_albums(self._gphotos.list_albums(), self._clock.now())

    def sync_once(self) -> RouteResult:
        result = RouteResult()
        now = self._clock.now()
        try:
            self.refresh_albums()
        except GPhotosError as exc:
            if exc.error_class.halts_transfer():
                raise
            # A stale cache still serves filing; only overflow decisions need it.
            self._events.add("warn", f"could not refresh the Google album list: {exc}")
        for plan in self.plan():
            status = self.status(plan.rule_id)
            if status.retry_after and now < datetime.fromisoformat(status.retry_after):
                continue
            result.rules_run += 1
            try:
                result.added += self._file(plan, status, now)
            except GPhotosError as exc:
                if exc.error_class.halts_transfer():
                    # Auth or quota problems concern the whole account, not this
                    # rule: let the loop's caller see them (and pause transfers).
                    self._save(plan.rule_id, status)
                    raise
                self._record_failure(plan, status, exc, now)
                result.errors[plan.rule_id] = status.last_error or ERR_OTHER
        return result

    def _record_failure(self, plan: _Plan, status: RuleStatus, exc: GPhotosError, now: datetime) -> None:
        code = {
            ErrorClass.NO_PERMISSION: ERR_NO_PERMISSION,
            ErrorClass.ALBUM_NOT_FOUND: ERR_NOT_FOUND,
        }.get(exc.error_class, ERR_OTHER)
        status.last_error = code
        status.last_run = now.isoformat()
        status.failures += 1
        delay = next_delay(status.failures, self._retry, rand=self._rand or random.random)
        status.retry_after = (now + max(delay, timedelta(minutes=1))).isoformat()
        self._save(plan.rule_id, status)
        self._events.add("warn", f"album rule '{plan.name or plan.rule_id}': {code} ({exc})")

    def _file(self, plan: _Plan, status: RuleStatus, now: datetime) -> int:
        media = self._assets.synced_media_keys()
        placed = self._routing.placed(plan.target)
        todo = [a for a in plan.asset_ids if a not in placed and a in media]
        added = 0
        status.album_full = False
        for start in range(0, len(todo), ALBUM_BATCH):
            batch = todo[start : start + ALBUM_BATCH]
            if not self._push(plan, batch, [media[a] for a in batch]):
                status.album_full = True
                self._events.add(
                    "warn",
                    f"album rule '{plan.name or plan.rule_id}': target album is full "
                    "and is not owned by this account, so no overflow album can be made",
                )
                break
            # Written only after Google accepted the batch (a crash re-adds, never skips).
            self._routing.mark_placed(plan.target, batch, plan.rule_id, self._clock.now())
            added += len(batch)
        status.added_total += added
        status.last_run = now.isoformat()
        status.last_error = None
        status.failures = 0
        status.retry_after = None
        self._save(plan.rule_id, status)
        return added

    def _push(self, plan: _Plan, assets: list[str], keys: list[str]) -> bool:
        """Add one batch to the target (or an overflow album). False when the
        target is full and cannot overflow."""
        album = self._routing.album(plan.target)
        chain = self._routing.overflow_chain(plan.target)
        base_count = album.item_count if album else 0
        n = len(keys)

        if not chain and base_count + n <= GOOGLE_ALBUM_LIMIT:
            self._gphotos.add_to_album(plan.target, keys)
            self._routing.bump_album_count(plan.target, n)
            return True
        if chain and chain[-1].item_count + n <= GOOGLE_ALBUM_LIMIT:
            last = chain[-1]
            self._gphotos.add_to_album(last.gp_album_key, keys)
            self._routing.bump_overflow(plan.target, last.position, n)
            return True
        # Full. Only an album this account owns can grow an overflow sibling.
        if album is None or not album.owned:
            return False
        position = (chain[-1].position + 1) if chain else 2
        new_key = self._gphotos.create_album(f"{album.title} ({position})", keys)
        self._routing.add_overflow(plan.target, position, new_key, n)
        return True
