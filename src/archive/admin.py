import json

from django.contrib import admin
from django.db.models import Max

from archive.classification import (
    CURRENT_CLASSIFICATION_ENGINE_VERSION,
    classification_is_stale,
    podcast_feed_decision_for_item,
    selected_media_from_evidence,
)
from archive.forms import ItemAdminForm
from archive.media_storage import schedule_retired_source_media_cleanup
from archive.models import Item
from archive.step_state import describe_item_downstream_normalization
from archive.work_queue import (
    ReprocessItemDisappeared,
    accept_given_up_steps,
    request_item_reprocess,
)

REPROCESS_PAGE_SIZE = 200


@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    form = ItemAdminForm
    actions = ("reprocess_selected_items", "accept_selected_failures")
    list_display = (
        "display_title",
        "kind",
        "classification_rule",
        "classification_engine_status",
        "podcast_feed_policy",
        "podcast_feed_status",
        "is_public",
        "enrichment_status",
        "summary_status",
        "transcript_status",
        "media_archive_status",
        "article_audio_status",
        "source",
        "shared_at",
    )
    list_filter = (
        "kind",
        "classification_rule",
        "podcast_feed_policy",
        "is_public",
        "enrichment_status",
        "summary_status",
        "transcript_status",
        "transcript_outdated",
        "media_archive_status",
        "article_audio_status",
    )
    search_fields = (
        "title",
        "original_url",
        "source",
        "author",
        "notes",
        "short_summary",
        "long_summary",
        "transcript",
        "tags",
    )
    readonly_fields = (
        "shared_at",
        "published_at",
        "classification_engine_status",
        "classification_rule",
        "selected_media_diagnostic",
        "classification_evidence_pretty",
        "podcast_feed_diagnostic",
        "downstream_state_diagnostic",
        "enrichment_error",
        "summary_error",
        "transcript_outdated",
        "transcript_error",
        "media_archive_error",
        "article_audio_error",
        "enrichment_retry_count",
        "enrichment_retry_at",
        "summary_retry_count",
        "summary_retry_at",
        "media_archive_retry_count",
        "media_archive_retry_at",
        "transcript_job_id",
        "transcript_job_submitted_at",
        "transcript_poll_at",
        "transcript_retry_count",
        "article_audio_poll_at",
        "article_audio_retry_count",
    )

    def save_model(self, request, obj, form, change) -> None:
        super().save_model(request, obj, form, change)
        schedule_retired_source_media_cleanup(obj, form.retired_archive_media_paths)

    def get_view_on_site_url(self, obj=None):
        # A private item has no public page: "View on site" would end in a 404.
        if obj is not None and not obj.is_public:
            return None
        return super().get_view_on_site_url(obj)

    @admin.display(description="Podcast feed")
    def podcast_feed_status(self, obj: Item) -> str:
        decision = podcast_feed_decision_for_item(obj)
        return "eligible" if decision.eligible else decision.reason

    @admin.display(description="Classification engine")
    def classification_engine_status(self, obj: Item) -> str:
        freshness = "stale" if classification_is_stale(obj) else "current"
        return (
            f"{freshness} "
            f"(stored v{obj.classification_engine_version}, "
            f"current v{CURRENT_CLASSIFICATION_ENGINE_VERSION})"
        )

    @admin.display(description="Selected media")
    def selected_media_diagnostic(self, obj: Item) -> str:
        selected_media = selected_media_from_evidence(obj.classification_evidence)
        audio = selected_media["audio"] or "none"
        video = selected_media["video"] or "none"
        return f"audio={audio}; video={video}"

    @admin.display(description="Classification evidence")
    def classification_evidence_pretty(self, obj: Item) -> str:
        return json.dumps(obj.classification_evidence, indent=2, sort_keys=True)

    @admin.display(description="Podcast feed diagnostic")
    def podcast_feed_diagnostic(self, obj: Item) -> str:
        decision = podcast_feed_decision_for_item(obj)
        return f"{decision.reason} ({decision.enclosure_source or 'no enclosure'})"

    @admin.display(description="Downstream state")
    def downstream_state_diagnostic(self, obj: Item) -> str:
        changes = describe_item_downstream_normalization(obj)
        return "clean" if not changes else "\n".join(changes)

    @admin.action(permissions=["change"], description="Accept failed steps of selected items")
    def accept_selected_failures(self, request, queryset) -> None:
        # Read the rows before the first write transaction of the loop.
        items = list(queryset.only("pk"))
        accepted = sum(len(accept_given_up_steps(item)) for item in items)
        self.message_user(
            request, f"Accepted {accepted} failed step(s) of {len(items)} item(s) without a result."
        )

    @admin.action(permissions=["change"], description="Reprocess selected items")
    def reprocess_selected_items(self, request, queryset) -> None:
        count = 0
        skipped = 0
        disappeared = 0
        selected_ids = queryset.order_by("pk").values_list("pk", flat=True)
        horizon = selected_ids.aggregate(max_id=Max("pk"))["max_id"]
        if horizon is not None:
            using = selected_ids.db
            selected_ids = selected_ids.filter(pk__lte=horizon)
            while True:
                # Materialize each ID page before opening any SQLite write transactions.
                page = list(selected_ids[:REPROCESS_PAGE_SIZE])
                for pk in page:
                    try:
                        item = request_item_reprocess(Item(pk=pk), using=using)
                    except ReprocessItemDisappeared:
                        disappeared += 1
                        continue
                    if item.has_processing_status():
                        skipped += 1
                    else:
                        count += 1
                if len(page) < REPROCESS_PAGE_SIZE or page[-1] == horizon:
                    break
                selected_ids = selected_ids.filter(pk__gt=page[-1])
        self.message_user(
            request,
            f"Queued {count} item(s) for reprocessing. Skipped {skipped} active item(s). "
            f"Skipped {disappeared} disappeared item(s).",
        )
