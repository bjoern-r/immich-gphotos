"""Resolves the upload selection (Immich album ids, tag ids) to asset ids.

`Asset` carries neither album membership nor tags -- Immich's search never
returns tags and albums are a separate resource -- so the engine asks Immich
once per window and hands the answer to `check_eligibility`.
"""

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from immich_gphotos.clock import Clock
from immich_gphotos.config import Filters
from immich_gphotos.immich.protocol import ImmichClient, ImmichTag

# Under a backlog `Runtime.tick` claims work every couple of seconds; paging
# every selected album and tag on each of those ticks is pure waste, and a
# minute of staleness is harmless because soft-ineligible rows are reopened by
# the per-reconcile sweep anyway.
CACHE_TTL = timedelta(seconds=60)


@dataclass(frozen=True)
class Selection:
    """`included is None` means no include rules (everything passes)."""

    included: frozenset[str] | None = None
    excluded: frozenset[str] = frozenset()


def expand_tag_ids(selected: frozenset[str], tags: list[ImmichTag]) -> frozenset[str]:
    """Each selected tag id plus every descendant.

    Matches Immich's own `assetTagFilter`: a tag `Family` also covers
    `Family/Kids`. Hierarchy lives in the tag `value` path, so a descendant is
    any tag whose value starts with `<value>/`.
    """
    by_id = {t.id: t for t in tags}
    prefixes = [by_id[i].value for i in selected if i in by_id]
    out = set(selected)
    for tag in tags:
        if any(tag.value == v or tag.value.startswith(v + "/") for v in prefixes):
            out.add(tag.id)
    return frozenset(out)


class SelectionResolver:
    def __init__(self, immich: ImmichClient, filters: Filters, clock: Clock) -> None:
        self._immich = immich
        self._filters = filters
        self._clock = clock
        self._lock = threading.Lock()
        self._cached: Selection | None = None
        self._cached_at: datetime | None = None

    @property
    def has_rules(self) -> bool:
        f = self._filters
        return bool(f.album_allowlist or f.tag_allowlist or f.excluded_tags)

    def resolve(self) -> Selection:
        """The current selection. Raises if Immich cannot be asked -- callers
        must fail closed rather than treat an error as "no rules"."""
        if not self.has_rules:
            return Selection()
        with self._lock:
            now = self._clock.now()
            if self._cached is not None and self._cached_at is not None and now - self._cached_at < CACHE_TTL:
                return self._cached
            selection = self._fetch()
            self._cached, self._cached_at = selection, now
            return selection

    def _fetch(self) -> Selection:
        f = self._filters
        tags: list[ImmichTag] = []
        if f.tag_allowlist or f.excluded_tags:
            tags = self._immich.list_tags()

        included: set[str] | None = None
        if f.album_allowlist or f.tag_allowlist:
            included = set()
            for album_id in f.album_allowlist or ():
                included.update(self._immich.album_asset_ids(album_id))
            for tag_id in expand_tag_ids(f.tag_allowlist or frozenset(), tags):
                included.update(self._immich.tag_asset_ids(tag_id))

        excluded: set[str] = set()
        for tag_id in expand_tag_ids(f.excluded_tags, tags):
            excluded.update(self._immich.tag_asset_ids(tag_id))

        return Selection(None if included is None else frozenset(included), frozenset(excluded))
