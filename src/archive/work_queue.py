"""The worker's queue: items whose steps are pending, claimed, stale or due again.

The queue is the item table itself. Eligibility exists twice, as SQL to find a
candidate and in Python to decide which of its steps start; each pair stands together
here and has to agree.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial

from django.db import router, transaction
from django.db.models import Case, F, Q, Value, When
from django.utils import timezone

from archive.article_audio import can_generate_article_audio
from archive.classification import classify_item
from archive.media_archival import can_archive_audio
from archive.media_storage import schedule_retired_source_media_cleanup
from archive.models import (
    ITEM_STEP_STATUS_FIELDS,
    ITEM_STEPS,
    EnrichmentStatus,
    Item,
    ItemKind,
)
from archive.step_state import (
    HOLD_ARTICLE_AUDIO_ERROR,
    prepare_item_for_enrichment,
    reset_item_archive_for_source_change,
    set_fields,
    set_item_classification,
    settled_downstream_steps,
)
from archive.transcriptions import can_transcribe_item

RETRY_DELAYS = (
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
)
TRANSCRIBABLE_ITEM_KINDS = (ItemKind.PODCAST_EPISODE, ItemKind.VIDEO)
STALE_RECOVERY_BATCH_SIZE = 100

# Any step of the item is being worked on.
IN_FLIGHT = Q(
    *(Q(**{field: EnrichmentStatus.PROCESSING}) for field in ITEM_STEP_STATUS_FIELDS),
    _connector=Q.OR,
)
# When a step may run next: a scheduled retry, or the next poll of a running job.
# (Metadata keeps its schedule separately from its status, so recovery leaves it alone.)
_RECOVERED_SCHEDULE_FIELDS = {
    "summary_retry_at": "summary_status",
    "media_archive_retry_at": "media_archive_status",
    "article_audio_poll_at": "article_audio_status",
    # A recovered transcript keeps its batch job and polls it on the next pass.
    "transcript_poll_at": "transcript_status",
}


def next_retry_at(retry_count: int) -> datetime | None:
    # retry_count tracks failures so far, including the one being recorded:
    # 1/2/3 map to the configured backoff slots, and 4 means retries are exhausted.
    if retry_count > len(RETRY_DELAYS):
        return None
    return timezone.now() + RETRY_DELAYS[retry_count - 1]


def _is_due(scheduled_at: datetime | None, now: datetime) -> bool:
    return scheduled_at is None or scheduled_at <= now


def _due_query(field: str, now: datetime) -> Q:
    return Q(**{f"{field}__isnull": True}) | Q(**{f"{field}__lte": now})


def step_poll_due(item: Item, step: str, now: datetime) -> bool:
    """Whether a pending transcript or article-audio step may run or be polled now."""
    return _is_due(getattr(item, f"{step}_poll_at"), now)


def _enrichment_query(now: datetime) -> Q:
    return Q(enrichment_status=EnrichmentStatus.PENDING) | Q(enrichment_retry_at__lte=now)


def _enrichment_should_start(item: Item, now: datetime) -> bool:
    return item.enrichment_status == EnrichmentStatus.PENDING or (
        item.enrichment_retry_at is not None and item.enrichment_retry_at <= now
    )


def _retried_step_query(step: str, now: datetime) -> Q:
    """Summaries and media archival: pending, or failed with a due retry left."""
    return Q(**{f"{step}_status": EnrichmentStatus.PENDING}) | (
        Q(**{f"{step}_status": EnrichmentStatus.FAILED})
        & Q(**{f"{step}_retry_count__lte": len(RETRY_DELAYS)})
        & _due_query(f"{step}_retry_at", now)
    )


def _retried_step_should_start(step: str, item: Item, now: datetime) -> bool:
    status = getattr(item, f"{step}_status")
    return status == EnrichmentStatus.PENDING or (
        status == EnrichmentStatus.FAILED
        and getattr(item, f"{step}_retry_count") <= len(RETRY_DELAYS)
        and _is_due(getattr(item, f"{step}_retry_at"), now)
    )


def _media_archive_should_start(item: Item, now: datetime) -> bool:
    return _retried_step_should_start("media_archive", item, now) and can_archive_audio(item)


def _transcript_query(now: datetime) -> Q:
    transcribable = (
        ~Q(archived_audio_path="")
        | ~Q(archived_video_path="")
        | ~Q(audio_url="")
        | ~Q(media_url="")
        | Q(kind__in=TRANSCRIBABLE_ITEM_KINDS)
    )
    return (
        Q(transcript_status=EnrichmentStatus.PENDING)
        & transcribable
        & _due_query("transcript_poll_at", now)
    )


def _transcript_should_start(item: Item, now: datetime) -> bool:
    return (
        item.transcript_status == EnrichmentStatus.PENDING
        and step_poll_due(item, "transcript", now)
        and can_transcribe_item(item)
    )


def _article_audio_query(now: datetime) -> Q:
    # SQLite's Django regex uses Python's Unicode whitespace rules, as does script admission.
    nonblank = r"\S"
    has_job_or_source = (
        Q(article_audio_job_id__regex=nonblank)
        | Q(long_summary__regex=nonblank)
        | Q(short_summary__regex=nonblank)
        | Q(notes__regex=nonblank)
    )
    return (
        Q(article_audio_status=EnrichmentStatus.PENDING)
        & Q(kind=ItemKind.ARTICLE)
        & Q(summary_status=EnrichmentStatus.COMPLETE)
        & has_job_or_source
        & _due_query("article_audio_poll_at", now)
    )


def _article_audio_should_start(item: Item, now: datetime) -> bool:
    return (
        item.article_audio_status == EnrichmentStatus.PENDING
        and step_poll_due(item, "article_audio", now)
        and item.kind == ItemKind.ARTICLE
        and article_audio_ready(item)
    )


def article_audio_ready(item: Item) -> bool:
    return item.summary_status == EnrichmentStatus.COMPLETE and (
        bool(item.article_audio_job_id.strip()) or can_generate_article_audio(item)
    )


# Per step: the SQL filter and the check of a loaded item.
_ELIGIBILITY: dict[str, tuple[Callable[[datetime], Q], Callable[[Item, datetime], bool]]] = {
    "enrichment": (_enrichment_query, _enrichment_should_start),
    "media_archive": (partial(_retried_step_query, "media_archive"), _media_archive_should_start),
    "transcript": (_transcript_query, _transcript_should_start),
    "summary": (
        partial(_retried_step_query, "summary"),
        partial(_retried_step_should_start, "summary"),
    ),
    "article_audio": (_article_audio_query, _article_audio_should_start),
}


# Items with a failed step, given up or not.
ANY_STEP_FAILED = Q(
    *(Q(**{field: EnrichmentStatus.FAILED}) for field in ITEM_STEP_STATUS_FIELDS),
    _connector=Q.OR,
)


def given_up_steps(item: Item) -> list[str]:
    """The item's failed steps that still have something to do but no attempt left.

    Article audio held by an operator is not among them, nor is a transcript while the
    media archival is still at it: once it succeeds, the transcript is tried again.
    """
    settled = {step for step, _ in settled_downstream_steps(item)}
    if item.media_archive_status != EnrichmentStatus.COMPLETE and _has_attempt_left(
        item, "media_archive"
    ):
        settled.add("transcript")
    return [
        step
        for step in ITEM_STEPS
        if getattr(item, f"{step}_status") == EnrichmentStatus.FAILED
        and step not in settled
        and not _has_attempt_left(item, step)
        and not (step == "article_audio" and item.article_audio_error == HOLD_ARTICLE_AUDIO_ERROR)
    ]


def _has_attempt_left(item: Item, step: str) -> bool:
    if step == "enrichment":
        return item.enrichment_retry_at is not None
    if step in {"summary", "media_archive"}:
        return getattr(item, f"{step}_retry_count") <= len(RETRY_DELAYS)
    # Transcripts and article audio wait for their next attempt as pending.
    return False


def accept_given_up_steps(item: Item, *, using: str | None = None) -> list[str]:
    """Settle the item's given-up steps without a result; return their names.

    The errors stay visible. Reprocessing the item starts the steps again.
    """
    using = using or item._state.db or "default"
    with transaction.atomic(using=using):
        item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
        if item.has_processing_status():
            return []
        steps = given_up_steps(item)
        if steps:
            values = {f"{step}_status": EnrichmentStatus.COMPLETE for step in steps}
            item.save(using=using, update_fields=set_fields(item, values))
    return steps


def claim_pending_item(*, exclude_ids: set[int] | None = None) -> Item | None:
    """Mark the oldest eligible item's due steps as processing and return the item."""
    using = router.db_for_write(Item)
    with transaction.atomic(using=using):
        now = timezone.now()
        eligible = Q()
        for query, _ in _ELIGIBILITY.values():
            eligible |= query(now)
        queryset = Item.objects.using(using).select_for_update().exclude(IN_FLIGHT).filter(eligible)
        if exclude_ids:
            queryset = queryset.exclude(pk__in=exclude_ids)
        item = queryset.order_by("shared_at", "id").first()
        if item is None:
            return None

        steps = [step for step, (_, starts) in _ELIGIBILITY.items() if starts(item, now)]
        if not steps:
            # SQL eligibility can include a stage that needs only normalization
            # (for example pending media with no supported source). Own that
            # stage too, so every returned claim has a recoverable timestamp.
            row = Item.objects.using(using).filter(pk=item.pk)
            steps = [
                step for step, (query, _) in _ELIGIBILITY.items() if row.filter(query(now)).exists()
            ][:1]
        if steps:
            update_fields = ["processing_started_at"]
            item.processing_started_at = timezone.now()
            for step in steps:
                values: dict[str, object] = {
                    f"{step}_status": EnrichmentStatus.PROCESSING,
                    f"{step}_error": "",
                }
                if step in {"enrichment", "summary", "media_archive"}:
                    values[f"{step}_retry_at"] = None
                update_fields += set_fields(item, values)
            item.save(using=using, update_fields=update_fields)
    return item


def recover_processing_items() -> int:
    """Return all claimed work to the queue; only while no worker is running."""
    return _recover_processing_items(IN_FLIGHT)


def recover_processing_item(item_id: int, *, expected_started_at: datetime | None) -> int:
    if expected_started_at is None:
        return 0
    return _recover_processing_items(
        Q(pk=item_id, processing_started_at=expected_started_at) & IN_FLIGHT
    )


def recover_stale_processing_items(*, stale_before: datetime) -> int:
    """Recover one oldest-first batch; later worker passes drain the backlog."""
    unowned_or_stale = Q(processing_started_at__isnull=True) | Q(
        processing_started_at__lte=stale_before
    )
    using = router.db_for_write(Item)
    with transaction.atomic(using=using):
        attempts = list(
            Item.objects.using(using)
            .select_for_update()
            .filter(IN_FLIGHT, unowned_or_stale)
            .order_by(F("processing_started_at").asc(nulls_first=True), "pk")
            .values_list("pk", "processing_started_at")[:STALE_RECOVERY_BATCH_SIZE]
        )
        if not attempts:
            return 0
        selected = Q()
        for pk, started_at in attempts:
            selected |= Q(pk=pk, processing_started_at=started_at)
        return _recover_processing_items(selected & IN_FLIGHT & unowned_or_stale)


def _recover_processing_items(query: Q) -> int:
    def if_processing(status_field: str, value: object, unchanged_field: str) -> Case:
        return Case(
            When(**{status_field: EnrichmentStatus.PROCESSING}, then=Value(value)),
            default=F(unchanged_field),
        )

    using = router.db_for_write(Item)
    return (
        Item.objects.using(using)
        .filter(query)
        .update(
            **{
                field: if_processing(field, EnrichmentStatus.PENDING, field)
                for field in ITEM_STEP_STATUS_FIELDS
            },
            **{
                field: if_processing(status_field, None, field)
                for field, status_field in _RECOVERED_SCHEDULE_FIELDS.items()
            },
            processing_started_at=Value(None),
        )
    )


class ReprocessItemDisappeared(Item.DoesNotExist):  # type: ignore[name-defined]
    """The selected item disappeared before the locked reprocess reload."""


def request_item_reprocess(item: Item, *, using: str | None = None) -> Item:
    using = using or item._state.db or "default"
    with transaction.atomic(using=using):
        try:
            item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
        except Item.DoesNotExist as exc:
            raise ReprocessItemDisappeared(*exc.args) from exc
        # A selected instance may predate a newly claimed worker attempt. Leave
        # its lease and publication ownership intact; retry after it finishes.
        if item.has_processing_status():
            return item
        # Reprocess first recomputes the cheap classification/media-resolution view from
        # currently stored fields so stale archived source media can be dropped before a
        # fresh metadata fetch runs. Items that depend on new metadata hints may
        # therefore pass through a transient generic kind until enrichment completes.
        decision = classify_item(
            original_url=item.original_url,
            current_kind=item.kind,
            audio_url=item.audio_url,
            media_url=item.media_url,
            existing_rule=item.classification_rule,
            existing_evidence=item.classification_evidence,
        )
        update_fields = set_item_classification(item, decision)
        if (item.has_archived_audio or item.has_archived_video) and not can_archive_audio(item):
            retired_paths, changed = reset_item_archive_for_source_change(item)
            update_fields += changed
            schedule_retired_source_media_cleanup(item, retired_paths)
        update_fields += prepare_item_for_enrichment(item)
        # Reprocess should always force a fresh metadata pass, even when the current
        # row already looks enrichment-complete.
        update_fields += set_fields(item, {"enrichment_status": EnrichmentStatus.PENDING})
        item.save(update_fields=update_fields)
        return item
