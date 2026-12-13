from immich_gphotos.config import Filters
from immich_gphotos.models import NOT_SELECTED_REASON, TAG_EXCLUDED_REASON, Asset
from immich_gphotos.sync.selection import Selection

RAW_EXTENSIONS = frozenset(
    {
        ".arw",
        ".cr2",
        ".cr3",
        ".dng",
        ".nef",
        ".nrw",
        ".orf",
        ".pef",
        ".raf",
        ".raw",
        ".rw2",
        ".sr2",
        ".srw",
        ".x3f",
    }
)

SYNCABLE_VISIBILITY = frozenset({"timeline", "archive"})


def check_eligibility(asset: Asset, filters: Filters, selection: Selection | None = None) -> str | None:
    """Return None if the asset should be synced, else a stable reason string.

    Excluding every visibility except timeline/archive is what keeps extracted
    motion-photo and live-photo videos out: Immich marks those `hidden`, and the
    still image they belong to still carries the embedded video.

    `selection` is the upload selection already resolved to asset ids by
    `sync.selection.SelectionResolver` (the caller resolves once per tick).
    `Asset` carries no album or tag membership of its own -- Immich's search
    never returns tags, and albums are separate -- so membership is looked up
    by id rather than read off the asset. An excluded tag wins over any
    include; with `selection.included is None` there are no include rules and
    everything passes. `None` (no selection supplied) means no rules.

    Both selection reasons are *soft* (`models.SOFT_INELIGIBLE_REASONS`): the
    row can be reopened later, so a fail-closed answer for one tick is
    recoverable, never permanent.
    """
    if asset.visibility not in SYNCABLE_VISIBILITY:
        return asset.visibility
    if asset.visibility == "archive" and not filters.include_archived:
        return "archived"
    if asset.is_trashed:
        return "trashed"
    if asset.is_offline:
        return "offline"
    if asset.type not in filters.allowed_types:
        return "type_excluded"
    if (
        filters.max_size_bytes is not None
        and asset.size_bytes is not None
        and asset.size_bytes > filters.max_size_bytes
    ):
        return "too_large"
    if filters.skip_raw:
        _, dot, extension = asset.filename.lower().rpartition(".")
        if dot and f".{extension}" in RAW_EXTENSIONS:
            return "raw"
    if selection is not None:
        if asset.immich_id in selection.excluded:
            return TAG_EXCLUDED_REASON
        if selection.included is not None and asset.immich_id not in selection.included:
            return NOT_SELECTED_REASON
    return None
