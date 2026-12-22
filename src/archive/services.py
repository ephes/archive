from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import partial
from urllib.parse import urlsplit

from django.conf import settings
from django.db import router, transaction
from django.db.models import Case, F, Q, Value, When
from django.http.request import validate_host
from django.utils import timezone

from archive.article_audio import (
    ArticleAudioGenerationError,
    can_generate_article_audio,
    generate_item_article_audio,
    store_generated_article_audio,
)
from archive.classification import (
    CURRENT_CLASSIFICATION_ENGINE_VERSION,
    ClassificationDecision,
    MediaCandidate,
    classify_item,
)
from archive.classification import (
    infer_kind as classify_infer_kind,
)
from archive.media_archival import (
    archive_item_audio,
    archive_media_source,
    can_archive_audio,
)
from archive.media_storage import (
    delete_unreferenced_archive_media_paths,
    item_archive_media_paths,
    release_pending_archive_media_paths,
)
from archive.metadata import extract_metadata_from_url
from archive.models import EnrichmentStatus, Item, ItemKind, ProcessingStep
from archive.processing_health import media_archive_step, record_step_outcome
from archive.summaries import generate_item_summaries
from archive.transcription_config import (
    size_scaled_seconds,
    transcription_max_gap_seconds,
    transcription_max_job_age_seconds,
)
from archive.transcriptions import (
    BatchTranscriptionJob,
    TranscriptionGenerationError,
    TranscriptionJobFailed,
    TranscriptionPending,
    can_transcribe_item,
    generate_item_transcript,
    transcription_job_ref,
)

logger = logging.getLogger(__name__)
RETRY_DELAYS = (
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
)
SUMMARY_RETRY_DELAYS = RETRY_DELAYS
MEDIA_ARCHIVE_RETRY_DELAYS = RETRY_DELAYS
RETRY_MAY_COST = "Automatic retry cancelled: the configured API is no longer listed as free"
# A batch job may wait this long in Voxhelm's queue before it is given up.
TRANSCRIPT_JOB_MAX_WAIT_SECONDS = 24 * 60 * 60
TRANSCRIBABLE_ITEM_KINDS = (ItemKind.PODCAST_EPISODE, ItemKind.VIDEO)
SOURCE_VERSION_FIELDS = (
    "original_url",
    "kind",
    "audio_url",
    "media_url",
    "classification_rule",
    "classification_evidence",
    "classification_engine_version",
)


def _item_state(item: Item, fields) -> dict:
    return {field: deepcopy(getattr(item, field)) for field in fields}


SUMMARY_INPUT_FIELDS = (*SOURCE_VERSION_FIELDS, "title", "notes", "source", "author", "transcript")
TRANSCRIPT_SOURCE_FIELDS = (
    *SOURCE_VERSION_FIELDS,
    "archived_audio_path",
    "archived_video_path",
    "archived_audio_content_type",
    "archived_audio_size_bytes",
    "archived_video_content_type",
    "archived_video_size_bytes",
)
# The Voxhelm batch transcription job in flight, polled on later worker passes.
TRANSCRIPT_JOB_FIELDS = (
    "transcript_job_id",
    "transcript_job_ref",
    "transcript_job_submitted_at",
    "transcript_poll_at",
)


def _result_state(item: Item, stage: str, fields) -> dict:
    return _item_state(item, (*fields, f"{stage}_status", "processing_started_at"))


def _current_result(item: Item, stage: str, expected: dict) -> bool:
    """Under the row lock, retire old input without settling a newer attempt."""
    using = item._state.db or router.db_for_write(Item, instance=item)
    if _item_state(item, expected) == expected:
        return True
    status = f"{stage}_status"
    if (
        getattr(item, status) == expected[status]
        and item.processing_started_at == expected["processing_started_at"]
    ):
        setattr(item, status, EnrichmentStatus.PENDING)
        item.save(using=using, update_fields=[status])
    return False


WEEK_TOKEN_RE = re.compile(r"^(\d{4})-W(\d{2})$")


def infer_kind(url: str, explicit_kind: str = "", audio_url: str = "") -> str:
    return classify_infer_kind(url=url, explicit_kind=explicit_kind, audio_url=audio_url)


def _cleanup_retired_source_media(paths: tuple[str, ...], *, using: str) -> None:
    try:
        delete_unreferenced_archive_media_paths(paths, using=using)
    except Exception:
        # The row change has committed; retain objects for reference-safe recovery.
        # Never log storage exceptions or paths, which may contain private data.
        logger.warning("Retired source media cleanup failed; retry the orphan sweep.")


def reset_item_archive_for_source_change(
    *,
    item: Item,
    update_fields: list[str] | None = None,
) -> tuple[str, ...]:
    stale_paths = tuple(
        path for path in (item.archived_audio_path, item.archived_video_path) if path
    )
    pending_fields = update_fields if update_fields is not None else []
    _set_fields_if_changed(
        item=item,
        values={
            "archived_audio_path": "",
            "archived_audio_content_type": "",
            "archived_audio_size_bytes": 0,
            "archived_video_path": "",
            "archived_video_content_type": "",
            "archived_video_size_bytes": 0,
        },
        update_fields=pending_fields,
    )
    _normalize_media_archive_status_for_kind(item=item, update_fields=pending_fields)
    return stale_paths


def schedule_retired_source_media_cleanup(item: Item, paths: tuple[str, ...]) -> None:
    if not paths:
        return
    using = item._state.db or router.db_for_write(Item, instance=item)
    transaction.on_commit(
        partial(_cleanup_retired_source_media, paths, using=using),
        using=using,
    )


@dataclass(frozen=True)
class WeekPage:
    token: str
    year: int
    week: int
    starts_on: date
    ends_on: date

    @property
    def label(self) -> str:
        return f"Week {self.week}, {self.year}"


def _build_week_page(year: int, week: int) -> WeekPage:
    return WeekPage(
        token=f"{year:04d}-W{week:02d}",
        year=year,
        week=week,
        starts_on=date.fromisocalendar(year, week, 1),
        ends_on=date.fromisocalendar(year, week, 7),
    )


def to_week_page(value: datetime) -> WeekPage:
    year, week, _ = timezone.localtime(value).isocalendar()
    return _build_week_page(year, week)


def week_page_from_token(token: str) -> WeekPage:
    match = WEEK_TOKEN_RE.match(token)
    if match is None:
        raise ValueError("Invalid week token")

    return _build_week_page(int(match.group(1)), int(match.group(2)))


def week_bounds(page: WeekPage) -> tuple[datetime, datetime]:
    tz = timezone.get_current_timezone()
    starts_at = timezone.make_aware(datetime.combine(page.starts_on, time.min), tz)
    ends_at = timezone.make_aware(datetime.combine(page.ends_on + timedelta(days=1), time.min), tz)
    return starts_at, ends_at


def prepare_item_for_enrichment(item: Item) -> Item:
    if _has_full_metadata(item):
        item.enrichment_status = EnrichmentStatus.COMPLETE
        item.enrichment_error = ""
    else:
        item.enrichment_status = EnrichmentStatus.PENDING
        item.enrichment_error = ""
    item.enrichment_retry_count = 0
    item.enrichment_retry_at = None

    if _has_generated_summaries(item):
        item.summary_status = EnrichmentStatus.COMPLETE
        item.summary_error = ""
        item.summary_retry_count = 0
        item.summary_retry_at = None
    else:
        item.summary_status = EnrichmentStatus.PENDING
        item.summary_error = ""
        item.summary_retry_count = 0
        item.summary_retry_at = None

    if item.has_transcript:
        item.transcript_status = EnrichmentStatus.COMPLETE
        item.transcript_error = ""
        item.transcript_generated = bool(item.transcript_generated)
        _clear_transcript_job(item)
    else:
        item.transcript_status = EnrichmentStatus.PENDING
        item.transcript_error = ""
        # Keep a running batch job (it is polled, never uploaded again), but poll it now.
        item.transcript_poll_at = None
    item.transcript_retry_count = 0

    if item.has_archived_audio:
        item.media_archive_status = EnrichmentStatus.COMPLETE
        item.media_archive_error = ""
        item.media_archive_retry_count = 0
        item.media_archive_retry_at = None
    elif _supports_media_archive(item):
        item.media_archive_status = EnrichmentStatus.PENDING
        item.media_archive_error = ""
        item.media_archive_retry_count = 0
        item.media_archive_retry_at = None
    else:
        item.media_archive_status = EnrichmentStatus.COMPLETE
        item.media_archive_error = ""
        item.media_archive_retry_count = 0
        item.media_archive_retry_at = None

    if item.article_audio_status == EnrichmentStatus.FAILED:
        # Synthesize again: rows failed by older releases still name their dead job.
        # The kind may be provisional here, so do not depend on it.
        item.article_audio_job_id = ""
    if item.has_generated_article_audio:
        item.article_audio_status = EnrichmentStatus.COMPLETE
        item.article_audio_error = ""
        item.article_audio_generated = bool(item.article_audio_generated)
        item.article_audio_poll_at = None
    elif _supports_article_audio(item):
        item.article_audio_status = EnrichmentStatus.PENDING
        item.article_audio_error = ""
        item.article_audio_poll_at = None
    else:
        item.article_audio_status = EnrichmentStatus.COMPLETE
        item.article_audio_error = ""
        item.article_audio_poll_at = None
    item.article_audio_retry_count = 0
    return item


def enrich_item_metadata(
    item: Item,
    timeout: int = 15,
    summary_timeout: int = 60,
    media_archive_timeout: int = 300,
    transcription_timeout: int = 300,
    article_audio_timeout: int = 30,
    should_stop: Callable[[], bool] = lambda: False,
) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    # Only resume stages acquired by this pass. Pending stages that become
    # eligible later must be acquired atomically before any external work.
    owned = {
        field
        for field in (
            "enrichment_status",
            "media_archive_status",
            "transcript_status",
            "summary_status",
            "article_audio_status",
        )
        if getattr(item, field) == EnrichmentStatus.PROCESSING
    }
    started_at = item.processing_started_at
    succeeded = True
    stages = (
        ("enrichment", _enrich_item_metadata_fields, timeout),
        ("media_archive", enrich_item_media_archive, media_archive_timeout),
        ("transcript", enrich_item_transcript, transcription_timeout),
        ("summary", enrich_item_summaries, summary_timeout),
        ("article_audio", enrich_item_article_audio, article_audio_timeout),
    )
    try:
        for stage, enrich, budget in stages:
            if should_stop():
                # Hand the steps not begun yet back to the queue; a restarted worker
                # would otherwise wait for this attempt's stale-processing window.
                if owned and started_at is not None:
                    recover_processing_item(item.pk, expected_started_at=started_at)
                break
            field = f"{stage}_status"
            with transaction.atomic(using=using):
                item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
                current = getattr(item, field)
                if current == EnrichmentStatus.PROCESSING:
                    if field not in owned or item.processing_started_at != started_at:
                        continue
                elif current == EnrichmentStatus.PENDING:
                    if item._has_processing_status() and (
                        not owned or item.processing_started_at != started_at
                    ):
                        continue
                    if stage == "transcript" and not _transcript_poll_due(item, timezone.now()):
                        continue
                    if stage == "article_audio" and not _article_audio_poll_due(
                        item, timezone.now()
                    ):
                        continue
                    setattr(item, field, EnrichmentStatus.PROCESSING)
                    item.processing_started_at = started_at
                    item.save(using=using, update_fields=[field, "processing_started_at"])
                    owned.add(field)
                    started_at = item.processing_started_at
                else:
                    continue
            succeeded = enrich(item=item, timeout=budget) and succeeded
    except Item.DoesNotExist:
        # Only the claimed row's deletion retires the pass. Other lookup bugs and
        # database failures still propagate to the caller.
        if Item.objects.using(using).filter(pk=item.pk).exists():
            raise
        return True

    return succeeded


def enrich_item_summaries(item: Item, timeout: int = 60) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    if not summary_generation_needed(item):
        captured_skip = _failure_state(item, "summary")
        with transaction.atomic(using=using):
            item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
            if _item_state(item, captured_skip) != captured_skip:
                return True
            if not summary_generation_needed(item):
                item.summary_status = EnrichmentStatus.COMPLETE
                item.summary_error = ""
                item.summary_retry_count = 0
                item.summary_retry_at = None
                item.save(
                    using=using,
                    update_fields=[
                        "summary_status",
                        "summary_error",
                        "summary_retry_count",
                        "summary_retry_at",
                    ],
                )
        return True

    result_state = _result_state(item, "summary", SUMMARY_INPUT_FIELDS)
    failure_state = _failure_state(item, "summary")
    captured = {
        field: (getattr(item, field), getattr(item, f"{field}_generated"))
        for field in ("short_summary", "long_summary", "tags")
    }
    try:
        generated = generate_item_summaries(item=item, timeout=timeout)
    except Exception as exc:
        logger.exception("Summary generation failed for item %s", item.pk)
        return _mark_summary_failure(item, str(exc), expected=failure_state)

    with transaction.atomic(using=using):
        item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
        if not _current_result(item, "summary", result_state):
            return True
        update_fields: list[str] = []
        if (
            (item.short_summary, item.short_summary_generated) == captured["short_summary"]
            and (not item.short_summary or item.short_summary_generated)
            and generated.short_summary
        ):
            item.short_summary = generated.short_summary
            item.short_summary_generated = True
            update_fields.extend(["short_summary", "short_summary_generated"])
        if (
            (item.long_summary, item.long_summary_generated) == captured["long_summary"]
            and (not item.long_summary or item.long_summary_generated)
            and generated.long_summary
        ):
            item.long_summary = generated.long_summary
            item.long_summary_generated = True
            update_fields.extend(["long_summary", "long_summary_generated"])
        if (
            (item.tags, item.tags_generated) == captured["tags"]
            and (not item.tags or item.tags_generated)
            and generated.tags
        ):
            item.tags = "\n".join(generated.tags)
            item.tags_generated = True
            update_fields.extend(["tags", "tags_generated"])

        if not _has_generated_summaries(item):
            return _mark_summary_failure(
                item, "Summary response did not produce all required fields", expected=failure_state
            )

        item.summary_status = EnrichmentStatus.COMPLETE
        item.summary_error = ""
        item.summary_retry_count = 0
        item.summary_retry_at = None
        update_fields.extend(
            ["summary_status", "summary_error", "summary_retry_count", "summary_retry_at"]
        )
        item.save(using=using, update_fields=sorted(set(update_fields)))
        record_step_outcome(ProcessingStep.SUMMARY, succeeded=True, item_id=item.pk, using=using)
        return True


def enrich_item_transcript(item: Item, timeout: int = 300) -> bool:
    transcription_max_gap_seconds(settings.ARCHIVE_TRANSCRIPTION_MAX_GAP_SECONDS)
    transcription_max_job_age_seconds(settings.ARCHIVE_TRANSCRIPTION_MAX_JOB_AGE_SECONDS)
    using = item._state.db or router.db_for_write(Item, instance=item)
    if item.has_transcript or not can_transcribe_item(item):
        captured_skip = _failure_state(item, "transcript")
        with transaction.atomic(using=using):
            item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
            if _item_state(item, captured_skip) != captured_skip:
                return True
            if item.has_transcript or not can_transcribe_item(item):
                item.transcript_status = EnrichmentStatus.COMPLETE
                item.transcript_error = ""
                _clear_transcript_job(item)
                item.save(
                    using=using,
                    update_fields=["transcript_status", "transcript_error", *TRANSCRIPT_JOB_FIELDS],
                )
        return True

    result_state = _result_state(
        item, "transcript", (*TRANSCRIPT_SOURCE_FIELDS, *TRANSCRIPT_JOB_FIELDS)
    )
    failure_state = _failure_state(item, "transcript")
    captured = (item.transcript, item.transcript_generated)
    stored_job = _stored_transcript_job(item)
    try:
        if stored_job is None:
            if item.transcript_retry_count and not _is_free_api(
                settings.ARCHIVE_TRANSCRIPTION_API_BASE
            ):
                raise TranscriptionGenerationError(RETRY_MAY_COST)
            transcript = generate_item_transcript(item=item, timeout=timeout)
        else:
            # Poll the running job; never upload the audio again for it.
            transcript = generate_item_transcript(item=item, timeout=timeout, batch_job=stored_job)
    except TranscriptionPending as pending:
        return _mark_transcript_pending(item, pending, expected=result_state)
    except Exception as exc:
        if stored_job is not None and not isinstance(exc, TranscriptionJobFailed):
            # The job may still finish; keep it and poll again until its maximum age.
            logger.warning("Transcript job poll failed for item %s: %s", item.pk, exc)
            return _mark_transcript_pending(
                item, TranscriptionPending(stored_job, poll_error=str(exc)), expected=result_state
            )
        logger.exception("Transcript generation failed for item %s", item.pk)
        return _mark_transcript_failure(
            item,
            str(exc),
            expected=failure_state,
            # The service itself gave up on a failed job, so the archive does not insist.
            retry=not isinstance(exc, TranscriptionJobFailed),
            api_called=getattr(exc, "api_called", True),
        )

    with transaction.atomic(using=using):
        item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
        if not _current_result(item, "transcript", result_state):
            return True
        if (item.transcript, item.transcript_generated) == captured:
            item.transcript = transcript
            item.transcript_generated = True
        item.transcript_status = EnrichmentStatus.COMPLETE
        item.transcript_error = ""
        item.transcript_retry_count = 0
        _clear_transcript_job(item)
        update_fields = [
            "transcript",
            "transcript_generated",
            "transcript_status",
            "transcript_error",
            "transcript_retry_count",
            *TRANSCRIPT_JOB_FIELDS,
        ]

        if _summary_should_refresh_from_transcript(item):
            item.summary_status = EnrichmentStatus.PENDING
            item.summary_error = ""
            item.summary_retry_count = 0
            item.summary_retry_at = None
            update_fields.extend(
                [
                    "summary_status",
                    "summary_error",
                    "summary_retry_count",
                    "summary_retry_at",
                ]
            )

        item.save(using=using, update_fields=sorted(set(update_fields)))
        record_step_outcome(ProcessingStep.TRANSCRIPT, succeeded=True, item_id=item.pk, using=using)
        return True


def _stored_transcript_job(item: Item) -> BatchTranscriptionJob | None:
    """Return the item's running batch job, unless it was made for an older source."""
    job_id = item.transcript_job_id.strip()
    if not job_id or item.transcript_job_ref != transcription_job_ref(item):
        return None
    return BatchTranscriptionJob(job_id=job_id, job_ref=item.transcript_job_ref)


def _clear_transcript_job(item: Item) -> None:
    item.transcript_job_id = ""
    item.transcript_job_ref = ""
    item.transcript_job_submitted_at = None
    item.transcript_poll_at = None


def _is_free_api(base_url: str) -> bool:
    """Whether the operator lists the API's host as free of charge per request."""
    try:
        host = urlsplit(base_url).hostname or ""
    except ValueError:
        return False
    return validate_host(host, settings.ARCHIVE_FREE_API_HOSTS)


def _requeue_transcript_for_archived_media(item: Item) -> None:
    """Transcribe the newly archived file when no earlier attempt produced a transcript.

    YouTube pages and large audio files have no transcribable source until then.
    """
    if item.has_transcript or not can_transcribe_item(item):
        return
    if item.transcript_status not in {EnrichmentStatus.COMPLETE, EnrichmentStatus.FAILED}:
        # Queued, or waiting for a scheduled retry, which will use the archived file.
        return
    if (
        item.transcript_status == EnrichmentStatus.FAILED
        and item.transcript_retry_count
        and not _is_free_api(settings.ARCHIVE_TRANSCRIPTION_API_BASE)
    ):
        # The one attempt at a service that may charge has been made.
        return
    item.transcript_status = EnrichmentStatus.PENDING
    item.transcript_error = ""
    item.transcript_retry_count = 0
    _clear_transcript_job(item)


def _mark_transcript_pending(item: Item, pending: TranscriptionPending, *, expected: dict) -> bool:
    """Store a running batch job and when to poll it; fail it once it is too old."""
    configured_max_age = transcription_max_job_age_seconds(
        settings.ARCHIVE_TRANSCRIPTION_MAX_JOB_AGE_SECONDS
    )
    using = item._state.db or router.db_for_write(Item, instance=item)
    job = pending.job
    with transaction.atomic(using=using):
        item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
        if not _current_result(item, "transcript", expected):
            return True
        now = timezone.now()
        # A long recording's job may run longer than the fixed age: allow at least
        # its archived size at the configured minimum processing rate.
        max_age = max(
            configured_max_age,
            size_scaled_seconds(
                item.archived_audio_size_bytes,
                settings.ARCHIVE_TRANSCRIPTION_JOB_MIN_BYTES_PER_SECOND,
            ),
        )
        if (
            job.job_id != item.transcript_job_id
            or job.job_ref != item.transcript_job_ref
            or item.transcript_job_submitted_at is None
        ):
            item.transcript_job_submitted_at = now
        item.transcript_job_id = job.job_id
        item.transcript_job_ref = job.job_ref
        counted_from = item.transcript_job_submitted_at
        if pending.state != "running":
            # Waiting behind other jobs, or unknown because Voxhelm did not answer.
            max_age = max(max_age, TRANSCRIPT_JOB_MAX_WAIT_SECONDS)
        elif pending.started_at is not None:
            # The time in Voxhelm's queue does not count against a running job.
            counted_from = max(counted_from, pending.started_at)
        if (now - counted_from).total_seconds() >= max_age:
            message = f"Batch transcription job {job.job_id} did not finish within {max_age:g} s"
            if pending.poll_error:
                message += f"; last status request: {pending.poll_error}"
            logger.warning("Transcript failed for item %s: %s", item.pk, message)
            record_step_outcome(
                ProcessingStep.TRANSCRIPT, succeeded=False, item_id=item.pk, using=using
            )
            item.transcript_error = message
            item.transcript_status = (
                EnrichmentStatus.COMPLETE if item.has_transcript else EnrichmentStatus.FAILED
            )
            _clear_transcript_job(item)
        else:
            item.transcript_status = EnrichmentStatus.PENDING
            item.transcript_error = pending.poll_error
            item.transcript_poll_at = now + timedelta(
                seconds=settings.ARCHIVE_TRANSCRIPTION_POLL_SECONDS
            )
            if pending.poll_error:
                record_step_outcome(
                    ProcessingStep.TRANSCRIPT, succeeded=False, item_id=item.pk, using=using
                )
            else:
                logger.info("Transcript job %s for item %s is still running", job.job_id, item.pk)
        item.save(
            using=using,
            update_fields=["transcript_status", "transcript_error", *TRANSCRIPT_JOB_FIELDS],
        )
        return item.transcript_status == EnrichmentStatus.PENDING and not pending.poll_error


def enrich_item_media_archive(item: Item, timeout: int = 300) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    captured = _item_state(
        item,
        (
            *SOURCE_VERSION_FIELDS,
            "archived_audio_path",
            "archived_audio_content_type",
            "archived_audio_size_bytes",
            "archived_video_path",
            "archived_video_content_type",
            "archived_video_size_bytes",
            "media_archive_status",
            "processing_started_at",
        ),
    )
    if item.has_archived_audio or not _supports_media_archive(item):
        with transaction.atomic(using=using):
            item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
            if _current_result(item, "media_archive", captured):
                update_fields: list[str] = []
                _normalize_media_archive_status_for_kind(item=item, update_fields=update_fields)
                if update_fields:
                    item.save(using=using, update_fields=update_fields)
        return True

    health_step = media_archive_step(item)
    try:
        archived_audio = archive_item_audio(item=item, timeout=timeout)
    except Exception as exc:
        # A failing log handler must not keep the refusal from being recorded.
        with suppress(Exception):
            logger.exception("Audio archival failed for item %s", item.pk)
        return _mark_media_archive_failure(item, str(exc), expected=captured)

    published_fields = [
        "archived_audio_path",
        "archived_audio_content_type",
        "archived_audio_size_bytes",
        "archived_video_path",
        "archived_video_content_type",
        "archived_video_size_bytes",
        "media_archive_status",
        "media_archive_error",
        "media_archive_retry_count",
        "media_archive_retry_at",
        "transcript_status",
        "transcript_error",
        "transcript_retry_count",
        *TRANSCRIPT_JOB_FIELDS,
    ]
    old_values = {field: getattr(item, field) for field in published_fields}
    old_paths = item_archive_media_paths(item)
    new_paths = (archived_audio.object_name, archived_audio.source_object_name)
    using = item._state.db or router.db_for_write(Item, instance=item)
    try:
        # A durable boundary prevents a caller from rolling back after publication.
        with transaction.atomic(using=using, durable=True):
            item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
            published = _item_state(item, captured) == captured
            if published:
                item.archived_audio_path = archived_audio.object_name
                item.archived_audio_content_type = archived_audio.content_type
                item.archived_audio_size_bytes = archived_audio.size_bytes
                item.archived_video_path = archived_audio.source_object_name
                item.archived_video_content_type = archived_audio.source_content_type
                item.archived_video_size_bytes = archived_audio.source_size_bytes
                item.media_archive_status = EnrichmentStatus.COMPLETE
                item.media_archive_error = ""
                item.media_archive_retry_count = 0
                item.media_archive_retry_at = None
                _requeue_transcript_for_archived_media(item)
                item.save(using=using, update_fields=published_fields)
                # The reservations end in the transaction that commits the references,
                # so the new objects are never both unreserved and unreferenced.
                release_pending_archive_media_paths(new_paths, using=using)
                transaction.on_commit(
                    partial(delete_unreferenced_archive_media_paths, old_paths, using=using),
                    using=using,
                    robust=True,
                )
    except BaseException:
        # The commit may have completed before the failure surfaced (for example a
        # processing alarm during or after COMMIT), so nothing here may assume the
        # new objects are unpublished: only objects verified unreferenced go away.
        try:
            delete_unreferenced_archive_media_paths(new_paths, using=using, owns_reservation=True)
        except Exception:
            logger.exception("Failed to discard unpublished media for item %s", item.pk)
        # Leave the caller's instance matching whatever was actually committed.
        try:
            item.refresh_from_db(fields=published_fields)
        except Exception:
            for field, value in old_values.items():
                setattr(item, field, value)
        raise

    if not published:
        try:
            delete_unreferenced_archive_media_paths(new_paths, using=using, owns_reservation=True)
        except Exception:
            logger.exception("Failed to discard superseded media for item %s", item.pk)
        return True
    record_step_outcome(health_step, succeeded=True, item_id=item.pk, using=using)
    return True


def enrich_item_article_audio(item: Item, timeout: int = 30) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    captured = _item_state(
        item,
        (
            *SOURCE_VERSION_FIELDS,
            "title",
            "short_summary",
            "long_summary",
            "notes",
            "summary_status",
            "article_audio_job_id",
            "article_audio_artifact_path",
            "article_audio_status",
            "article_audio_error",
            "article_audio_generated",
            "article_audio_poll_at",
            "processing_started_at",
        ),
    )
    # Local fast paths carry the same generation fence as upstream results.
    # Refresh under the write lock before either normalization or copy admission.
    if (
        item.has_generated_article_audio
        or not _supports_article_audio(item)
        or not _article_audio_ready(item)
    ):
        using = item._state.db or router.db_for_write(Item, instance=item)
        with transaction.atomic(using=using):
            item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
            if _item_state(item, captured) != captured:
                return True
            generated = item.has_generated_article_audio
            target_status = (
                EnrichmentStatus.COMPLETE
                if generated or not _supports_article_audio(item)
                else EnrichmentStatus.PENDING
            )
            values: dict[str, object] = {
                "article_audio_status": target_status,
                "article_audio_error": "",
                "article_audio_poll_at": None,
            }
            if generated:
                values["article_audio_generated"] = True
            changed = [field for field, value in values.items() if getattr(item, field) != value]
            if changed:
                for field in changed:
                    setattr(item, field, values[field])
                item.save(using=using, update_fields=changed)
        if generated:
            try:
                store_generated_article_audio(item=item, timeout=timeout)
            except Exception:
                logger.exception(
                    "Article audio copy failed for item %s; lazy backfill will retry", item.pk
                )
        return True

    # Asking for a job's state is always free; submitting a new job may not be.
    retry = bool(item.article_audio_job_id.strip()) or _is_free_api(
        settings.ARCHIVE_ARTICLE_AUDIO_API_BASE
    )
    try:
        if item.article_audio_retry_count and not retry:
            raise ArticleAudioGenerationError(RETRY_MAY_COST)
        update = generate_item_article_audio(item=item, timeout=timeout)
    except Exception as exc:
        logger.exception("Article audio generation failed for item %s", item.pk)
        return _mark_article_audio_failure(item, str(exc), expected=captured, retry=retry)

    with transaction.atomic(using=using):
        item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
        if _item_state(item, captured) != captured:
            return True
        item.article_audio_error = ""
        item.article_audio_retry_count = 0
        if update.is_complete:
            item.article_audio_job_id = update.job_id
            item.article_audio_artifact_path = update.artifact_path
            item.article_audio_generated = True
            item.article_audio_status = EnrichmentStatus.COMPLETE
            item.article_audio_poll_at = None
            item.save(
                using=using,
                update_fields=[
                    "article_audio_job_id",
                    "article_audio_artifact_path",
                    "article_audio_generated",
                    "article_audio_status",
                    "article_audio_error",
                    "article_audio_poll_at",
                    "article_audio_retry_count",
                ],
            )
        elif update.is_pending:
            item.article_audio_job_id = update.job_id
            item.article_audio_status = EnrichmentStatus.PENDING
            item.article_audio_poll_at = _next_article_audio_poll_at()
            item.save(
                using=using,
                update_fields=[
                    "article_audio_job_id",
                    "article_audio_status",
                    "article_audio_error",
                    "article_audio_poll_at",
                    "article_audio_retry_count",
                ],
            )
            return True
        else:
            return _mark_article_audio_failure(
                item, update.error_message, expected=captured, retry=False
            )

    record_step_outcome(ProcessingStep.ARTICLE_AUDIO, succeeded=True, item_id=item.pk, using=using)
    try:
        store_generated_article_audio(item=item, timeout=timeout)
    except Exception:
        logger.exception("Article audio copy failed for item %s; lazy backfill will retry", item.pk)
    return True


def recover_processing_items() -> int:
    return _recover_processing_items(_processing_item_query())


def recover_processing_item(item_id: int, *, expected_started_at: datetime | None) -> int:
    if expected_started_at is None:
        return 0
    return _recover_processing_items(
        Q(pk=item_id, processing_started_at=expected_started_at) & _processing_item_query()
    )


STALE_RECOVERY_BATCH_SIZE = 100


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
            .filter(_processing_item_query(), unowned_or_stale)
            .order_by(F("processing_started_at").asc(nulls_first=True), "pk")
            .values_list("pk", "processing_started_at")[:STALE_RECOVERY_BATCH_SIZE]
        )
        if not attempts:
            return 0
        selected = Q()
        for pk, started_at in attempts:
            selected |= Q(pk=pk, processing_started_at=started_at)
        return _recover_processing_items(selected & _processing_item_query() & unowned_or_stale)


def _processing_item_query() -> Q:
    return (
        Q(enrichment_status=EnrichmentStatus.PROCESSING)
        | Q(summary_status=EnrichmentStatus.PROCESSING)
        | Q(transcript_status=EnrichmentStatus.PROCESSING)
        | Q(media_archive_status=EnrichmentStatus.PROCESSING)
        | Q(article_audio_status=EnrichmentStatus.PROCESSING)
    )


def _recover_processing_items(query: Q) -> int:
    using = router.db_for_write(Item)
    return (
        Item.objects.using(using)
        .filter(query)
        .update(
            enrichment_status=Case(
                When(
                    enrichment_status=EnrichmentStatus.PROCESSING,
                    then=Value(EnrichmentStatus.PENDING),
                ),
                default=F("enrichment_status"),
            ),
            summary_status=Case(
                When(
                    summary_status=EnrichmentStatus.PROCESSING,
                    then=Value(EnrichmentStatus.PENDING),
                ),
                default=F("summary_status"),
            ),
            transcript_status=Case(
                When(
                    transcript_status=EnrichmentStatus.PROCESSING,
                    then=Value(EnrichmentStatus.PENDING),
                ),
                default=F("transcript_status"),
            ),
            media_archive_status=Case(
                When(
                    media_archive_status=EnrichmentStatus.PROCESSING,
                    then=Value(EnrichmentStatus.PENDING),
                ),
                default=F("media_archive_status"),
            ),
            article_audio_status=Case(
                When(
                    article_audio_status=EnrichmentStatus.PROCESSING,
                    then=Value(EnrichmentStatus.PENDING),
                ),
                default=F("article_audio_status"),
            ),
            summary_retry_at=Case(
                When(summary_status=EnrichmentStatus.PROCESSING, then=Value(None)),
                default=F("summary_retry_at"),
            ),
            media_archive_retry_at=Case(
                When(media_archive_status=EnrichmentStatus.PROCESSING, then=Value(None)),
                default=F("media_archive_retry_at"),
            ),
            article_audio_poll_at=Case(
                When(article_audio_status=EnrichmentStatus.PROCESSING, then=Value(None)),
                default=F("article_audio_poll_at"),
            ),
            # A recovered transcript keeps its batch job and polls it on the next pass.
            transcript_poll_at=Case(
                When(transcript_status=EnrichmentStatus.PROCESSING, then=Value(None)),
                default=F("transcript_poll_at"),
            ),
            processing_started_at=Value(None),
        )
    )


def claim_pending_item(*, exclude_ids: set[int] | None = None) -> Item | None:
    using = router.db_for_write(Item)
    with transaction.atomic(using=using):
        eligible_at = timezone.now()
        queryset = (
            Item.objects.using(using)
            .select_for_update()
            .exclude(_processing_item_query())
            .filter(
                Q(enrichment_status=EnrichmentStatus.PENDING)
                | Q(enrichment_retry_at__lte=eligible_at)
                | _claimable_media_archive_query(eligible_at)
                | _claimable_transcript_query(eligible_at)
                | _claimable_summary_query(eligible_at)
                | _claimable_article_audio_query(eligible_at)
            )
        )
        if exclude_ids:
            queryset = queryset.exclude(pk__in=exclude_ids)
        item = queryset.order_by("shared_at", "id").first()
        if item is None:
            return None

        update_fields: list[str] = []
        if item.enrichment_status == EnrichmentStatus.PENDING or (
            item.enrichment_retry_at is not None and item.enrichment_retry_at <= eligible_at
        ):
            item.enrichment_status = EnrichmentStatus.PROCESSING
            item.enrichment_error = ""
            item.enrichment_retry_at = None
            update_fields.extend(["enrichment_status", "enrichment_error", "enrichment_retry_at"])
        if _summary_should_start(item, eligible_at):
            item.summary_status = EnrichmentStatus.PROCESSING
            item.summary_error = ""
            item.summary_retry_at = None
            update_fields.extend(["summary_status", "summary_error", "summary_retry_at"])
        if _media_archive_should_start(item, eligible_at):
            item.media_archive_status = EnrichmentStatus.PROCESSING
            item.media_archive_error = ""
            item.media_archive_retry_at = None
            update_fields.extend(
                ["media_archive_status", "media_archive_error", "media_archive_retry_at"]
            )
        if _transcript_should_start(item, eligible_at):
            item.transcript_status = EnrichmentStatus.PROCESSING
            item.transcript_error = ""
            update_fields.extend(["transcript_status", "transcript_error"])
        if _article_audio_should_start(item, eligible_at):
            item.article_audio_status = EnrichmentStatus.PROCESSING
            item.article_audio_error = ""
            update_fields.extend(["article_audio_status", "article_audio_error"])

        if not update_fields:
            # SQL eligibility can include a stage that needs only normalization
            # (for example pending media with no supported source). Own that
            # stage too, so every returned claim has a recoverable timestamp.
            for stage, query in (
                ("media_archive", _claimable_media_archive_query(eligible_at)),
                ("transcript", _claimable_transcript_query(eligible_at)),
                ("article_audio", _claimable_article_audio_query(eligible_at)),
            ):
                if Item.objects.using(using).filter(pk=item.pk).filter(query).exists():
                    setattr(item, f"{stage}_status", EnrichmentStatus.PROCESSING)
                    setattr(item, f"{stage}_error", "")
                    update_fields.extend([f"{stage}_status", f"{stage}_error"])
                    break
        if update_fields:
            item.processing_started_at = timezone.now()
            update_fields.append("processing_started_at")
            item.save(using=using, update_fields=sorted(set(update_fields)))
    return item


def enrich_pending_items(
    limit: int = 1,
    timeout: int = 15,
    summary_timeout: int = 60,
    media_archive_timeout: int = 300,
    transcription_timeout: int = 300,
    article_audio_timeout: int = 30,
) -> int:
    processed = 0
    for _ in range(limit):
        item = claim_pending_item()
        if item is None:
            break
        enrich_item_metadata(
            item=item,
            timeout=timeout,
            summary_timeout=summary_timeout,
            media_archive_timeout=media_archive_timeout,
            transcription_timeout=transcription_timeout,
            article_audio_timeout=article_audio_timeout,
        )
        processed += 1
    return processed


def _has_full_metadata(item: Item) -> bool:
    return all(
        (
            item.has_required_feed_metadata,
            item.source.strip(),
            item.author.strip(),
            item.original_published_at is not None,
            item.media_url.strip() or item.audio_url.strip(),
        )
    )


def _has_generated_summaries(item: Item) -> bool:
    return bool(item.short_summary.strip() and item.long_summary.strip() and item.tag_list)


def summary_generation_needed(item: Item) -> bool:
    if not _has_generated_summaries(item):
        return True
    return (
        any(
            (
                item.short_summary_generated,
                item.long_summary_generated,
                item.tags_generated,
            )
        )
        and item.has_transcript
    )


def _enrich_item_metadata_fields(item: Item, timeout: int = 15) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    captured = _failure_state(item, "enrichment")
    try:
        metadata = extract_metadata_from_url(item.original_url, timeout=timeout)
    except Exception as exc:
        logger.error("Metadata extraction failed for item %s (%s)", item.pk, type(exc).__name__)
        return _mark_metadata_failure(item, str(exc), expected=captured)

    with transaction.atomic(using=using):
        item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
        identity = ("original_url", "enrichment_status", "processing_started_at")
        if not _current_result(item, "enrichment", {key: captured[key] for key in identity}):
            return True
        previous_media_source = archive_media_source(item)
        update_fields: list[str] = []
        if not item.title and metadata.title:
            item.title = metadata.title
            update_fields.append("title")
        if not item.source and metadata.source:
            item.source = metadata.source
            update_fields.append("source")
        if not item.author and metadata.author:
            item.author = metadata.author
            update_fields.append("author")
        if item.original_published_at is None and metadata.original_published_at is not None:
            item.original_published_at = metadata.original_published_at
            update_fields.append("original_published_at")
        if not item.media_url and metadata.media_url:
            item.media_url = metadata.media_url
            update_fields.append("media_url")
        if not item.audio_url and metadata.audio_url:
            item.audio_url = metadata.audio_url
            update_fields.append("audio_url")

        decision = classify_item(
            original_url=item.original_url,
            current_kind=item.kind,
            audio_url=item.audio_url,
            media_url=item.media_url,
            kind_hint=metadata.kind_hint,
            metadata_candidates=tuple(
                MediaCandidate(
                    url=candidate.url,
                    candidate_type=candidate.candidate_type,
                    detection_source=candidate.detection_source,
                )
                for candidate in metadata.media_candidates
            ),
            existing_rule=item.classification_rule,
            existing_evidence=item.classification_evidence,
            metadata_signals={
                "html_media_candidates": [
                    {
                        "url": candidate.url,
                        "candidate_type": candidate.candidate_type,
                        "detection_source": candidate.detection_source,
                    }
                    for candidate in metadata.media_candidates
                ],
                "kind_hint": metadata.kind_hint,
            },
        )
        set_item_classification(item=item, decision=decision, update_fields=update_fields)

        item.enrichment_status = EnrichmentStatus.COMPLETE
        item.enrichment_error = ""
        item.enrichment_retry_count = 0
        item.enrichment_retry_at = None
        if (
            item.media_archive_status not in {EnrichmentStatus.FAILED, EnrichmentStatus.PROCESSING}
            or archive_media_source(item) != previous_media_source
        ):
            # A failed archival of the same source, or its retry claimed together with
            # this step, keeps its own count and schedule.
            _refresh_media_archive_state(item, update_fields)
        _refresh_article_audio_state(item, update_fields)
        update_fields.extend(
            [
                "enrichment_status",
                "enrichment_error",
                "enrichment_retry_count",
                "enrichment_retry_at",
            ]
        )
        item.save(using=using, update_fields=sorted(set(update_fields)))
        record_step_outcome(ProcessingStep.METADATA, succeeded=True, item_id=item.pk, using=using)
        return True


def _mark_metadata_failure(item: Item, error_message: str, *, expected: dict) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    with transaction.atomic(using=using):
        if not _refresh_current_failure(item, "enrichment", expected):
            # Changed inputs retire this failure; requeue the unchanged attempt
            # like the success path so the stage is not left in PROCESSING.
            if (
                item.enrichment_status == expected["enrichment_status"]
                and item.processing_started_at == expected["processing_started_at"]
            ):
                item.enrichment_status = EnrichmentStatus.PENDING
                item.save(using=using, update_fields=["enrichment_status"])
            return True
        item.enrichment_error = error_message
        if item.has_required_feed_metadata:
            item.enrichment_status = EnrichmentStatus.COMPLETE
        else:
            item.enrichment_status = EnrichmentStatus.FAILED
        # A shared title keeps the step complete, but the page may still name its media.
        item.enrichment_retry_count += 1
        item.enrichment_retry_at = _next_retry_at(item.enrichment_retry_count)
        item.save(
            using=using,
            update_fields=[
                "enrichment_status",
                "enrichment_error",
                "enrichment_retry_count",
                "enrichment_retry_at",
            ],
        )
        record_step_outcome(ProcessingStep.METADATA, succeeded=False, item_id=item.pk, using=using)
        return False


_FAILURE_FIELDS = {
    "enrichment": ("title", "source", "author", "original_published_at"),
    "summary": (
        "title",
        "notes",
        "source",
        "author",
        "transcript",
        "transcript_generated",
        "short_summary",
        "long_summary",
        "tags",
        "short_summary_generated",
        "long_summary_generated",
        "tags_generated",
    ),
    "transcript": (
        "transcript",
        "transcript_generated",
        "archived_audio_path",
        "archived_video_path",
        "archived_audio_content_type",
        "archived_audio_size_bytes",
        "archived_video_content_type",
        "archived_video_size_bytes",
        *TRANSCRIPT_JOB_FIELDS,
    ),
    "media_archive": (
        "archived_audio_path",
        "archived_video_path",
        "archived_audio_content_type",
        "archived_audio_size_bytes",
        "archived_video_content_type",
        "archived_video_size_bytes",
    ),
    "article_audio": (
        "title",
        "short_summary",
        "long_summary",
        "notes",
        "summary_status",
        "article_audio_job_id",
        "article_audio_artifact_path",
        "article_audio_generated",
        "article_audio_poll_at",
    ),
}


def _failure_state(item: Item, stage: str) -> dict:
    return _item_state(
        item,
        (
            *SOURCE_VERSION_FIELDS,
            *_FAILURE_FIELDS[stage],
            f"{stage}_status",
            "processing_started_at",
        ),
    )


def _refresh_current_failure(item: Item, stage: str, expected: dict) -> bool:
    """Called inside the failure transaction; preserve newer work and edits."""
    using = item._state.db or router.db_for_write(Item, instance=item)
    fields = (*SOURCE_VERSION_FIELDS, *_FAILURE_FIELDS[stage])
    expected_status = expected[f"{stage}_status"]
    expected_started_at = expected["processing_started_at"]
    item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())
    current_status = getattr(item, f"{stage}_status")
    if _item_state(item, fields) != {field: expected[field] for field in fields}:
        return False
    if current_status != expected_status and current_status != EnrichmentStatus.FAILED:
        return False
    if item.processing_started_at != expected_started_at:
        return False
    return True


def _mark_summary_failure(item: Item, error_message: str, *, expected: dict) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    with transaction.atomic(using=using):
        if not _refresh_current_failure(item, "summary", expected):
            return True
        record_step_outcome(ProcessingStep.SUMMARY, succeeded=False, item_id=item.pk, using=using)
        item.summary_error = error_message
        item.summary_retry_count += 1
        if _has_generated_summaries(item):
            item.summary_status = EnrichmentStatus.COMPLETE
            item.summary_retry_count = 0
            item.summary_retry_at = None
        else:
            item.summary_status = EnrichmentStatus.FAILED
            item.summary_retry_at = _next_retry_at(item.summary_retry_count)
        item.save(
            using=using,
            update_fields=[
                "summary_status",
                "summary_error",
                "summary_retry_count",
                "summary_retry_at",
            ],
        )
        return False


def _mark_transcript_failure(
    item: Item, error_message: str, *, expected: dict, retry: bool, api_called: bool
) -> bool:
    free = _is_free_api(settings.ARCHIVE_TRANSCRIPTION_API_BASE)
    using = item._state.db or router.db_for_write(Item, instance=item)
    with transaction.atomic(using=using):
        if not _refresh_current_failure(item, "transcript", expected):
            return True
        record_step_outcome(
            ProcessingStep.TRANSCRIPT, succeeded=False, item_id=item.pk, using=using
        )
        item.transcript_error = error_message
        # A failed step has no job to poll; a retry transcribes afresh.
        _clear_transcript_job(item)
        if item.has_transcript:
            item.transcript_status = EnrichmentStatus.COMPLETE
        else:
            item.transcript_status = EnrichmentStatus.FAILED
            if free or api_called:
                item.transcript_retry_count += 1
            if free and retry:
                item.transcript_poll_at = _next_retry_at(item.transcript_retry_count)
                if item.transcript_poll_at is not None:
                    item.transcript_status = EnrichmentStatus.PENDING
        item.save(
            using=using,
            update_fields=[
                "transcript_status",
                "transcript_error",
                "transcript_retry_count",
                *TRANSCRIPT_JOB_FIELDS,
            ],
        )
        return False


def _mark_media_archive_failure(item: Item, error_message: str, *, expected: dict) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    with transaction.atomic(using=using):
        if not _refresh_current_failure(item, "media_archive", expected):
            return True
        record_step_outcome(media_archive_step(item), succeeded=False, item_id=item.pk, using=using)
        item.media_archive_error = error_message
        item.media_archive_retry_count += 1
        if item.has_archived_audio:
            item.media_archive_status = EnrichmentStatus.COMPLETE
            item.media_archive_retry_count = 0
            item.media_archive_retry_at = None
        else:
            item.media_archive_status = EnrichmentStatus.FAILED
            item.media_archive_retry_at = _next_retry_at(item.media_archive_retry_count)
        item.save(
            using=using,
            update_fields=[
                "media_archive_status",
                "media_archive_error",
                "media_archive_retry_count",
                "media_archive_retry_at",
            ],
        )
        return False


def _mark_article_audio_failure(
    item: Item, error_message: str, *, expected: dict, retry: bool
) -> bool:
    using = item._state.db or router.db_for_write(Item, instance=item)
    with transaction.atomic(using=using):
        if not _refresh_current_failure(item, "article_audio", expected):
            return True
        record_step_outcome(
            ProcessingStep.ARTICLE_AUDIO, succeeded=False, item_id=item.pk, using=using
        )
        item.article_audio_error = error_message
        item.article_audio_retry_count += 1
        item.article_audio_poll_at = (
            _next_retry_at(item.article_audio_retry_count) if retry else None
        )
        if item.article_audio_poll_at is not None:
            item.article_audio_status = EnrichmentStatus.PENDING
        else:
            item.article_audio_status = EnrichmentStatus.FAILED
            # Polling the job again leads nowhere; reprocessing submits a new one.
            item.article_audio_job_id = ""
        item.save(
            using=using,
            update_fields=[
                "article_audio_job_id",
                "article_audio_status",
                "article_audio_error",
                "article_audio_poll_at",
                "article_audio_retry_count",
            ],
        )
        return False


def _next_retry_at(retry_count: int) -> datetime | None:
    # retry_count tracks failures so far, including the one being recorded:
    # 1/2/3 map to the configured backoff slots, and 4 means retries are exhausted.
    if retry_count > len(RETRY_DELAYS):
        return None
    return timezone.now() + RETRY_DELAYS[retry_count - 1]


def _claimable_summary_query(now: datetime) -> Q:
    return Q(summary_status=EnrichmentStatus.PENDING) | (
        Q(summary_status=EnrichmentStatus.FAILED)
        & Q(summary_retry_count__lte=len(SUMMARY_RETRY_DELAYS))
        & (Q(summary_retry_at__isnull=True) | Q(summary_retry_at__lte=now))
    )


def _summary_should_start(item: Item, now: datetime) -> bool:
    if item.summary_status == EnrichmentStatus.PENDING:
        return True
    if item.summary_status != EnrichmentStatus.FAILED:
        return False
    if item.summary_retry_count > len(SUMMARY_RETRY_DELAYS):
        return False
    return item.summary_retry_at is None or item.summary_retry_at <= now


def _claimable_transcript_query(now: datetime) -> Q:
    transcribable_query = (
        ~Q(archived_audio_path="")
        | ~Q(archived_video_path="")
        | ~Q(audio_url="")
        | ~Q(media_url="")
        | Q(kind__in=TRANSCRIBABLE_ITEM_KINDS)
    )
    return (
        Q(transcript_status=EnrichmentStatus.PENDING)
        & transcribable_query
        & (Q(transcript_poll_at__isnull=True) | Q(transcript_poll_at__lte=now))
    )


def _claimable_media_archive_query(now: datetime) -> Q:
    return Q(media_archive_status=EnrichmentStatus.PENDING) | (
        Q(media_archive_status=EnrichmentStatus.FAILED)
        & Q(media_archive_retry_count__lte=len(MEDIA_ARCHIVE_RETRY_DELAYS))
        & (Q(media_archive_retry_at__isnull=True) | Q(media_archive_retry_at__lte=now))
    )


def _transcript_should_start(item: Item, now: datetime) -> bool:
    return (
        item.transcript_status == EnrichmentStatus.PENDING
        and _transcript_poll_due(item, now)
        and can_transcribe_item(item)
    )


def _transcript_poll_due(item: Item, now: datetime) -> bool:
    return item.transcript_poll_at is None or item.transcript_poll_at <= now


def _media_archive_should_start(item: Item, now: datetime) -> bool:
    if item.media_archive_status == EnrichmentStatus.PENDING:
        return _supports_media_archive(item)
    if item.media_archive_status != EnrichmentStatus.FAILED:
        return False
    if item.media_archive_retry_count > len(MEDIA_ARCHIVE_RETRY_DELAYS):
        return False
    if item.media_archive_retry_at is not None and item.media_archive_retry_at > now:
        return False
    return _supports_media_archive(item)


def _claimable_article_audio_query(now: datetime) -> Q:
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
        & (Q(article_audio_poll_at__isnull=True) | Q(article_audio_poll_at__lte=now))
    )


def _article_audio_should_start(item: Item, now: datetime) -> bool:
    if item.article_audio_status != EnrichmentStatus.PENDING:
        return False
    return (
        _article_audio_poll_due(item, now)
        and _supports_article_audio(item)
        and _article_audio_ready(item)
    )


def _article_audio_poll_due(item: Item, now: datetime) -> bool:
    return item.article_audio_poll_at is None or item.article_audio_poll_at <= now


def _summary_should_refresh_from_transcript(item: Item) -> bool:
    return any(
        (
            not item.short_summary,
            not item.long_summary,
            not item.tags,
            item.short_summary_generated,
            item.long_summary_generated,
            item.tags_generated,
        )
    )


def _supports_article_audio(item: Item) -> bool:
    return item.kind == ItemKind.ARTICLE


def _supports_media_archive(item: Item) -> bool:
    return can_archive_audio(item)


def _article_audio_ready(item: Item) -> bool:
    return item.summary_status == EnrichmentStatus.COMPLETE and (
        bool(item.article_audio_job_id.strip()) or can_generate_article_audio(item)
    )


def _next_article_audio_poll_at() -> datetime:
    return timezone.now() + timedelta(seconds=settings.ARCHIVE_ARTICLE_AUDIO_POLL_SECONDS)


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
        if item._has_processing_status():
            return item
        update_fields: list[str] = []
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
        set_item_classification(item=item, decision=decision, update_fields=update_fields)
        if (item.has_archived_audio or item.has_archived_video) and not _supports_media_archive(
            item
        ):
            paths = reset_item_archive_for_source_change(item=item, update_fields=update_fields)
            schedule_retired_source_media_cleanup(item, paths)
        prepare_item_for_enrichment(item)
        update_fields.extend(
            [
                "enrichment_status",
                "enrichment_error",
                "enrichment_retry_count",
                "enrichment_retry_at",
                "summary_status",
                "summary_error",
                "summary_retry_count",
                "summary_retry_at",
                "transcript_status",
                "transcript_error",
                "transcript_generated",
                "transcript_retry_count",
                *TRANSCRIPT_JOB_FIELDS,
                "media_archive_status",
                "media_archive_error",
                "media_archive_retry_count",
                "media_archive_retry_at",
                "article_audio_status",
                "article_audio_error",
                "article_audio_generated",
                "article_audio_job_id",
                "article_audio_poll_at",
                "article_audio_retry_count",
            ]
        )
        # Reprocess should always force a fresh metadata pass, even when the current
        # row already looks enrichment-complete.
        item.enrichment_status = EnrichmentStatus.PENDING
        item.enrichment_error = ""
        item.save(update_fields=sorted(set(update_fields)))
        return item


def describe_item_downstream_normalization(item: Item) -> list[str]:
    descriptions: list[str] = []
    _normalize_transcript_state_for_replay(item, descriptions=descriptions)
    _normalize_media_archive_state_for_replay(item, descriptions=descriptions)
    _normalize_article_audio_state_for_replay(item, descriptions=descriptions)
    return descriptions


def normalize_item_downstream_state(
    *,
    item: Item,
    update_fields: list[str] | None = None,
) -> list[str]:
    pending_fields = update_fields if update_fields is not None else []
    _normalize_transcript_state_for_replay(item, update_fields=pending_fields)
    _normalize_media_archive_state_for_replay(item, update_fields=pending_fields)
    _normalize_article_audio_state_for_replay(item, update_fields=pending_fields)
    return pending_fields


def _normalize_transcript_state_for_replay(
    item: Item,
    *,
    update_fields: list[str] | None = None,
    descriptions: list[str] | None = None,
) -> None:
    if item.has_transcript:
        _normalize_transcript_fields(
            item=item,
            reason="transcript already exists",
            update_fields=update_fields,
            descriptions=descriptions,
        )
        return

    if can_transcribe_item(item):
        return

    _normalize_transcript_fields(
        item=item,
        reason="item is not transcribable",
        update_fields=update_fields,
        descriptions=descriptions,
    )


def _normalize_transcript_fields(
    *,
    item: Item,
    reason: str,
    update_fields: list[str] | None = None,
    descriptions: list[str] | None = None,
) -> None:
    changes: list[str] = []
    _set_normalized_attr(
        item=item,
        field_name="transcript_status",
        value=EnrichmentStatus.COMPLETE,
        label="status",
        changes=changes,
        update_fields=update_fields,
    )
    _set_normalized_attr(
        item=item,
        field_name="transcript_error",
        value="",
        label="error",
        changes=changes,
        update_fields=update_fields,
    )
    for field_name, value in (
        ("transcript_job_id", ""),
        ("transcript_job_ref", ""),
        ("transcript_job_submitted_at", None),
        ("transcript_poll_at", None),
    ):
        _set_normalized_attr(
            item=item,
            field_name=field_name,
            value=value,
            label=field_name.removeprefix("transcript_"),
            changes=changes,
            update_fields=update_fields,
        )
    _append_normalization_description(
        feature="transcript",
        reason=reason,
        changes=changes,
        descriptions=descriptions,
    )


def _normalize_article_audio_state_for_replay(
    item: Item,
    *,
    update_fields: list[str] | None = None,
    descriptions: list[str] | None = None,
) -> None:
    if item.has_generated_article_audio:
        reason = "generated article audio already exists"
    elif not _supports_article_audio(item):
        reason = "item is not article-audio eligible"
    else:
        return

    changes: list[str] = []
    _set_normalized_attr(
        item=item,
        field_name="article_audio_status",
        value=EnrichmentStatus.COMPLETE,
        label="status",
        changes=changes,
        update_fields=update_fields,
    )
    _set_normalized_attr(
        item=item,
        field_name="article_audio_error",
        value="",
        label="error",
        changes=changes,
        update_fields=update_fields,
    )
    _set_normalized_attr(
        item=item,
        field_name="article_audio_poll_at",
        value=None,
        label="poll_at",
        changes=changes,
        update_fields=update_fields,
    )
    _append_normalization_description(
        feature="article_audio",
        reason=reason,
        changes=changes,
        descriptions=descriptions,
    )


def _normalize_media_archive_state_for_replay(
    item: Item,
    *,
    update_fields: list[str] | None = None,
    descriptions: list[str] | None = None,
) -> None:
    if item.has_archived_audio:
        reason = "archived audio already exists"
    elif not _supports_media_archive(item):
        reason = "item is not archivable"
    else:
        return

    changes: list[str] = []
    _set_normalized_attr(
        item=item,
        field_name="media_archive_status",
        value=EnrichmentStatus.COMPLETE,
        label="status",
        changes=changes,
        update_fields=update_fields,
    )
    _set_normalized_attr(
        item=item,
        field_name="media_archive_error",
        value="",
        label="error",
        changes=changes,
        update_fields=update_fields,
    )
    _set_normalized_attr(
        item=item,
        field_name="media_archive_retry_count",
        value=0,
        label="retry_count",
        changes=changes,
        update_fields=update_fields,
    )
    _set_normalized_attr(
        item=item,
        field_name="media_archive_retry_at",
        value=None,
        label="retry_at",
        changes=changes,
        update_fields=update_fields,
    )
    _append_normalization_description(
        feature="media_archive",
        reason=reason,
        changes=changes,
        descriptions=descriptions,
    )


def _refresh_article_audio_state(item: Item, update_fields: list[str]) -> None:
    if item.has_generated_article_audio:
        if item.article_audio_status != EnrichmentStatus.COMPLETE:
            item.article_audio_status = EnrichmentStatus.COMPLETE
            update_fields.append("article_audio_status")
        if item.article_audio_error:
            item.article_audio_error = ""
            update_fields.append("article_audio_error")
        if item.article_audio_poll_at is not None:
            item.article_audio_poll_at = None
            update_fields.append("article_audio_poll_at")
        return

    if _supports_article_audio(item):
        if item.article_audio_status == EnrichmentStatus.COMPLETE:
            item.article_audio_status = EnrichmentStatus.PENDING
            update_fields.append("article_audio_status")
            if item.article_audio_error:
                item.article_audio_error = ""
                update_fields.append("article_audio_error")
        # Otherwise keep the error of a failed step or of one waiting for its retry.
        return

    if item.article_audio_status != EnrichmentStatus.COMPLETE:
        item.article_audio_status = EnrichmentStatus.COMPLETE
        update_fields.append("article_audio_status")
    if item.article_audio_error:
        item.article_audio_error = ""
        update_fields.append("article_audio_error")
    if item.article_audio_poll_at is not None:
        item.article_audio_poll_at = None
        update_fields.append("article_audio_poll_at")


def _refresh_media_archive_state(item: Item, update_fields: list[str]) -> None:
    if item.has_archived_audio:
        if item.media_archive_status != EnrichmentStatus.COMPLETE:
            item.media_archive_status = EnrichmentStatus.COMPLETE
            update_fields.append("media_archive_status")
        if item.media_archive_error:
            item.media_archive_error = ""
            update_fields.append("media_archive_error")
        if item.media_archive_retry_count:
            item.media_archive_retry_count = 0
            update_fields.append("media_archive_retry_count")
        if item.media_archive_retry_at is not None:
            item.media_archive_retry_at = None
            update_fields.append("media_archive_retry_at")
        return

    if _supports_media_archive(item):
        if item.media_archive_status == EnrichmentStatus.COMPLETE:
            item.media_archive_status = EnrichmentStatus.PENDING
            update_fields.append("media_archive_status")
        if item.media_archive_error:
            item.media_archive_error = ""
            update_fields.append("media_archive_error")
        if item.media_archive_status == EnrichmentStatus.FAILED:
            item.media_archive_status = EnrichmentStatus.PENDING
            update_fields.append("media_archive_status")
        if item.media_archive_retry_count:
            item.media_archive_retry_count = 0
            update_fields.append("media_archive_retry_count")
        if item.media_archive_retry_at is not None:
            item.media_archive_retry_at = None
            update_fields.append("media_archive_retry_at")
        return

    if item.media_archive_status != EnrichmentStatus.COMPLETE:
        item.media_archive_status = EnrichmentStatus.COMPLETE
        update_fields.append("media_archive_status")
    if item.media_archive_error:
        item.media_archive_error = ""
        update_fields.append("media_archive_error")
    if item.media_archive_retry_count:
        item.media_archive_retry_count = 0
        update_fields.append("media_archive_retry_count")
    if item.media_archive_retry_at is not None:
        item.media_archive_retry_at = None
        update_fields.append("media_archive_retry_at")


def _set_normalized_attr(
    *,
    item: Item,
    field_name: str,
    value: object,
    label: str,
    changes: list[str],
    update_fields: list[str] | None = None,
) -> None:
    current_value = getattr(item, field_name)
    if current_value == value:
        return
    changes.append(
        f"{label}: {_display_normalized_value(current_value)} -> {_display_normalized_value(value)}"
    )
    if update_fields is not None:
        setattr(item, field_name, value)
        update_fields.append(field_name)


def _append_normalization_description(
    *,
    feature: str,
    reason: str,
    changes: list[str],
    descriptions: list[str] | None = None,
) -> None:
    if descriptions is None or not changes:
        return
    descriptions.append(f"{feature}: {'; '.join(changes)} ({reason})")


def _display_normalized_value(value: object) -> str:
    if value in {"", None}:
        return "none"
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _apply_classification_decision(
    *,
    item: Item,
    decision: ClassificationDecision,
    update_fields: list[str],
) -> None:
    if decision.kind != item.kind:
        item.kind = decision.kind
        update_fields.append("kind")
    if decision.rule != item.classification_rule:
        item.classification_rule = decision.rule
        update_fields.append("classification_rule")
    if decision.evidence != item.classification_evidence:
        item.classification_evidence = decision.evidence
        update_fields.append("classification_evidence")
    if item.classification_engine_version != CURRENT_CLASSIFICATION_ENGINE_VERSION:
        item.classification_engine_version = CURRENT_CLASSIFICATION_ENGINE_VERSION
        update_fields.append("classification_engine_version")


def set_item_classification(
    *,
    item: Item,
    decision: ClassificationDecision,
    update_fields: list[str] | None = None,
) -> list[str]:
    pending_fields = update_fields if update_fields is not None else []
    _apply_classification_decision(
        item=item,
        decision=decision,
        update_fields=pending_fields,
    )
    return pending_fields


def apply_operator_kind_override(
    *,
    item: Item,
    kind: str,
    update_fields: list[str] | None = None,
) -> list[str]:
    if kind not in ItemKind.values:
        raise ValueError("Invalid item kind")

    pending_fields = update_fields if update_fields is not None else []
    if item.kind != kind:
        item.kind = kind
        pending_fields.append("kind")
    if item.classification_rule != "operator_override":
        item.classification_rule = "operator_override"
        pending_fields.append("classification_rule")
    if item.classification_engine_version != CURRENT_CLASSIFICATION_ENGINE_VERSION:
        item.classification_engine_version = CURRENT_CLASSIFICATION_ENGINE_VERSION
        pending_fields.append("classification_engine_version")

    evidence = (
        item.classification_evidence if isinstance(item.classification_evidence, dict) else {}
    )
    override_evidence = {
        **evidence,
        "operator_override": {
            "kind": kind,
        },
    }
    if item.classification_evidence != override_evidence:
        item.classification_evidence = override_evidence
        pending_fields.append("classification_evidence")

    normalize_item_kind_dependent_statuses(item=item, update_fields=pending_fields)
    return pending_fields


def normalize_item_kind_dependent_statuses(
    *,
    item: Item,
    update_fields: list[str] | None = None,
) -> list[str]:
    pending_fields = update_fields if update_fields is not None else []
    _normalize_media_archive_status_for_kind(item=item, update_fields=pending_fields)
    _normalize_article_audio_status_for_kind(item=item, update_fields=pending_fields)
    return pending_fields


def _normalize_article_audio_status_for_kind(
    *,
    item: Item,
    update_fields: list[str],
) -> None:
    status = (
        EnrichmentStatus.PENDING if item.kind == ItemKind.ARTICLE else EnrichmentStatus.COMPLETE
    )
    if item.has_generated_article_audio:
        status = EnrichmentStatus.COMPLETE

    _set_fields_if_changed(
        item=item,
        values={
            "article_audio_status": status,
            "article_audio_error": "",
            "article_audio_poll_at": None,
        },
        update_fields=update_fields,
    )


def _normalize_media_archive_status_for_kind(
    *,
    item: Item,
    update_fields: list[str],
) -> None:
    status = EnrichmentStatus.PENDING if can_archive_audio(item) else EnrichmentStatus.COMPLETE
    if item.has_archived_audio:
        status = EnrichmentStatus.COMPLETE

    _set_fields_if_changed(
        item=item,
        values={
            "media_archive_status": status,
            "media_archive_error": "",
            "media_archive_retry_count": 0,
            "media_archive_retry_at": None,
        },
        update_fields=update_fields,
    )


def _set_fields_if_changed(
    *,
    item: Item,
    values: dict[str, object],
    update_fields: list[str],
) -> None:
    for field_name, value in values.items():
        _set_field_if_changed(
            item=item,
            field_name=field_name,
            value=value,
            update_fields=update_fields,
        )


def _set_field_if_changed(
    *,
    item: Item,
    field_name: str,
    value: object,
    update_fields: list[str],
) -> None:
    if getattr(item, field_name) == value:
        return
    setattr(item, field_name, value)
    update_fields.append(field_name)
