"""Which Immich workflows to register for an account, and keeping them in sync
with the upload selection.

The workflow only ever *reduces webhook traffic*. This service decides
eligibility itself for every path (webhook, reconcile, backfill), so a
workflow that filters too little is merely noisy, and one that is missing
altogether is covered by the reconciler. That is why every failure here is
recorded and swallowed by callers rather than failing a settings save.
"""

from dataclasses import dataclass

from immich_gphotos.config import Filters
from immich_gphotos.immich.protocol import ImmichError, WorkflowStep
from immich_gphotos.services import Services
from immich_gphotos.storage_keys import WORKFLOW_ID_KEY

TAG_FILTER_METHOD = "immich-plugin-core#assetTagFilter"
WORKFLOW_NAME = "Back up to Google Photos"
WEBHOOK_URL_KEY = "webhook_url"
# Whether the registered workflows carry a tag filter (reported to the UI).
WORKFLOW_FILTERED_KEY = "workflow_filtered"


@dataclass(frozen=True)
class WorkflowSpec:
    name: str
    trigger: str
    filter_steps: tuple[WorkflowStep, ...] = ()


def workflow_specs(filters: Filters, plugin_keys: set[str]) -> list[WorkflowSpec]:
    """The workflows an account needs for `filters`.

    - No tag rules, or any album include: one plain `AssetCreate` workflow.
      Immich workflows cannot express albums, so filtering there would drop
      album-selected assets that have no matching tag.
    - Tag include and/or exclude: `AssetCreate` fires before XMP-sourced tags
      exist, so a tag filter on it would halt every run. Use
      `AssetMetadataExtraction` and `AssetTagged` instead, each with the
      filter steps ahead of the webhook.
    - `assetTagFilter` missing on the server: fall back to the plain one.
    """
    plain = [WorkflowSpec(WORKFLOW_NAME, "AssetCreate")]
    has_tag_rules = bool(filters.tag_allowlist or filters.excluded_tags)
    if not has_tag_rules or filters.album_allowlist or TAG_FILTER_METHOD not in plugin_keys:
        return plain

    steps: list[WorkflowStep] = []
    if filters.tag_allowlist:
        steps.append(
            WorkflowStep(TAG_FILTER_METHOD, {"tags": sorted(filters.tag_allowlist), "matching": "any"})
        )
    if filters.excluded_tags:
        steps.append(
            WorkflowStep(TAG_FILTER_METHOD, {"tags": sorted(filters.excluded_tags), "matching": "none"})
        )
    return [
        WorkflowSpec(f"{WORKFLOW_NAME} (metadata extraction)", "AssetMetadataExtraction", tuple(steps)),
        WorkflowSpec(f"{WORKFLOW_NAME} (tagged)", "AssetTagged", tuple(steps)),
    ]


def sync_workflows(services: Services, public_url: str | None = None) -> list[str]:
    """Make Immich's workflows match the current selection and return the new ids.

    Order matters: create the new workflows, persist their ids, and only then
    delete the old ones, so a crash in between leaves duplicates (harmless --
    webhooks are idempotent) rather than no workflow at all. An old workflow
    that cannot be deleted stays in the stored list, so it is retried next
    time and still cleaned up when the account is removed.

    `public_url` is remembered; later calls (after a settings save) reuse it.
    Raises `ImmichError` if Immich refuses -- callers decide how loudly.
    """
    repo = services.settings_repo
    if public_url:
        repo.set(WEBHOOK_URL_KEY, public_url)
    url = public_url or repo.get(WEBHOOK_URL_KEY)
    immich = services.immich
    if not url or immich is None:
        return list(services.workflow_ids)

    specs = workflow_specs(services.settings.filters, immich.plugin_method_keys())
    old_ids = list(services.workflow_ids)
    new_ids = [
        immich.create_workflow(
            name=spec.name,
            url=str(url),
            header_name=services.webhook_header,
            header_value=services.webhook_secret,
            trigger=spec.trigger,
            filter_steps=spec.filter_steps,
        )
        for spec in specs
    ]
    repo.set(WORKFLOW_ID_KEY, new_ids)
    repo.set(WORKFLOW_FILTERED_KEY, any(spec.filter_steps for spec in specs))
    services.workflow_ids = list(new_ids)

    leftovers: list[str] = []
    for old in old_ids:
        try:
            immich.delete_workflow(old)
        except ImmichError as exc:
            leftovers.append(old)
            services.events.add("warn", f"could not delete old workflow {old}: {exc}")
    if leftovers:
        stored = new_ids + leftovers
        repo.set(WORKFLOW_ID_KEY, stored)
        services.workflow_ids = stored
    return new_ids


def sync_workflows_safely(services: Services) -> None:
    """`sync_workflows` for a settings save: a failure is a `warn` event, never
    an error -- the engine-side filter keeps everything correct regardless."""
    try:
        sync_workflows(services)
    except ImmichError as exc:
        services.events.add("warn", f"could not update the Immich workflow: {exc}")
