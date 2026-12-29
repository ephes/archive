"""Runs the processing steps of a claimed item.

Every step works on a snapshot outside any transaction, then locks the row and
publishes its result only if the inputs and the claim are still the ones it started
with. ``archive.work_queue`` decides which items are claimed, ``archive.step_state``
what a step's fields mean.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from datetime import timedelta
from functools import partial
from urllib.parse import urlsplit

from django.conf import settings
from django.db import router, transaction
from django.http.request import validate_host
from django.utils import timezone

from archive.article_audio import (
    ArticleAudioGenerationError,
    build_article_audio_script,
    generate_item_article_audio,
    store_generated_article_audio,
)
from archive.classification import MediaCandidate, classify_item
from archive.media_archival import archive_item_audio, archive_media_source, can_archive_audio
from archive.media_storage import (
    delete_unreferenced_archive_media_paths,
    item_archive_media_paths,
    release_pending_archive_media_paths,
)
from archive.metadata import extract_metadata_from_url
from archive.models import (
    ITEM_STEP_STATUS_FIELDS,
    EnrichmentStatus,
    Item,
    ItemKind,
    ProcessingStep,
)
from archive.processing_health import media_archive_step, record_step_outcome
from archive.step_state import (
    ARCHIVED_MEDIA_FIELDS,
    TRANSCRIPT_JOB_FIELDS,
    article_audio_target_status,
    change_fields,
    clean_step,
    has_generated_summaries,
    mark_transcript_outdated,
    normalize_media_archive_status,
    refresh_article_audio_state,
    refresh_media_archive_state,
    set_fields,
    set_item_classification,
    summary_generation_needed,
    summary_refreshes_from_transcript,
)
from archive.summaries import generate_item_summaries
from archive.transcription_api import TranscriptionJobFailed
from archive.transcription_config import (
    size_scaled_seconds,
    transcription_max_gap_seconds,
    transcription_max_job_age_seconds,
)
from archive.transcription_sources import TranscriptionGenerationError
from archive.transcriptions import (
    BatchTranscriptionJob,
    TranscriptionPending,
    can_transcribe_item,
    generate_item_transcript,
    transcription_job_ref,
)
from archive.work_queue import (
    article_audio_ready,
    next_retry_at,
    recover_processing_item,
    step_poll_due,
)

# Kept for the recovery command operators may have noted with this module.
from archive.work_queue import recover_processing_items as recover_processing_items

logger = logging.getLogger(__name__)
RETRY_MAY_COST = "Automatic retry cancelled: the configured API is no longer listed as free"
RENEWAL_MAY_COST = "The audio source changed, but a new transcript may cost money"
# A batch job may wait this long in Voxhelm's queue before it is given up.
TRANSCRIPT_JOB_MAX_WAIT_SECONDS = 24 * 60 * 60
# A speech job, waiting or running, is given up this long after Voxhelm created it.
ARTICLE_AUDIO_JOB_MAX_AGE_SECONDS = 24 * 60 * 60
SOURCE_VERSION_FIELDS = (
    "original_url",
    "kind",
    "audio_url",
    "media_url",
    "classification_rule",
    "classification_evidence",
    "classification_engine_version",
)
SUMMARY_INPUT_FIELDS = (*SOURCE_VERSION_FIELDS, "title", "notes", "source", "author", "transcript")
TRANSCRIPT_SOURCE_FIELDS = (*SOURCE_VERSION_FIELDS, *ARCHIVED_MEDIA_FIELDS)
_ARTICLE_AUDIO_INPUT_FIELDS = (
    "title",
    "short_summary",
    "long_summary",
    "notes",
    "summary_status",
    "article_audio_job_id",
    "article_audio_artifact_path",
    "article_audio_generated",
    "article_audio_poll_at",
)


def _database(item: Item) -> str:
    return item._state.db or router.db_for_write(Item, instance=item)


def _lock_and_refresh(item: Item, using: str) -> None:
    item.refresh_from_db(from_queryset=Item.objects.using(using).select_for_update())


def _item_state(item: Item, fields) -> dict:
    return {field: deepcopy(getattr(item, field)) for field in fields}


def _result_state(item: Item, stage: str, fields) -> dict:
    return _item_state(item, (*fields, f"{stage}_status", "processing_started_at"))


def _current_result(item: Item, stage: str, expected: dict) -> bool:
    """Under the row lock, retire old input without settling a newer attempt."""
    if _item_state(item, expected) == expected:
        return True
    _requeue_superseded_attempt(item, stage, expected)
    return False


def _requeue_superseded_attempt(item: Item, stage: str, expected: dict) -> None:
    """Run the step again if this attempt still holds it but its inputs changed.

    Otherwise the item would stay in processing, and out of the queue, until the
    worker's stale-processing window ends.
    """
    status = f"{stage}_status"
    if (
        getattr(item, status) != EnrichmentStatus.PROCESSING
        or expected[status] != EnrichmentStatus.PROCESSING
        or item.processing_started_at is None
        or item.processing_started_at != expected["processing_started_at"]
    ):
        return
    values: dict[str, object] = {status: EnrichmentStatus.PENDING}
    if stage == "transcript" and _nothing_to_transcribe(item):
        # The edit took the audio away, and the queue passes over such an item.
        values = clean_step("transcript", EnrichmentStatus.COMPLETE)
    if (
        stage == "article_audio"
        and item.article_audio_job_id == expected["article_audio_job_id"]
        and _speech_input_changed(item, expected)
    ):
        # The job reads the old text aloud, and its failed status requests say nothing
        # about the new text: the next pass submits that.
        values |= {
            "article_audio_job_id": "",
            "article_audio_poll_at": None,
            "article_audio_retry_count": 0,
        }
    item.save(using=_database(item), update_fields=set_fields(item, values))


def _speech_input_changed(item: Item, expected: dict) -> bool:
    """Whether an edit changed the stored text to speak, or the page to read it from."""
    fields = ("original_url", "kind", "title", "short_summary", "long_summary", "notes")
    before = Item(**{field: expected[field] for field in fields})
    return item.original_url != before.original_url or build_article_audio_script(
        item
    ) != build_article_audio_script(before)


def enrich_item_metadata(
    item: Item,
    timeout: int = 15,
    summary_timeout: int = 60,
    media_archive_timeout: int = 300,
    transcription_timeout: int = 300,
    article_audio_timeout: int = 30,
    should_stop: Callable[[], bool] = lambda: False,
) -> bool:
    using = _database(item)
    # Only resume stages acquired by this pass. Pending stages that become
    # eligible later must be acquired atomically before any external work.
    owned = {
        field
        for field in ITEM_STEP_STATUS_FIELDS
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
                _lock_and_refresh(item, using)
                current = getattr(item, field)
                if current == EnrichmentStatus.PROCESSING:
                    if field not in owned or item.processing_started_at != started_at:
                        continue
                elif current == EnrichmentStatus.PENDING:
                    if item.has_processing_status() and (
                        not owned or item.processing_started_at != started_at
                    ):
                        continue
                    if stage in {"transcript", "article_audio"} and not step_poll_due(
                        item, stage, timezone.now()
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
    using = _database(item)
    if not summary_generation_needed(item):
        captured_skip = _failure_state(item, "summary")
        with transaction.atomic(using=using):
            _lock_and_refresh(item, using)
            if not _current_result(item, "summary", captured_skip):
                return True
            if not summary_generation_needed(item):
                item.save(
                    using=using,
                    update_fields=set_fields(
                        item, clean_step("summary", EnrichmentStatus.COMPLETE)
                    ),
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

    results = {
        "short_summary": generated.short_summary,
        "long_summary": generated.long_summary,
        "tags": "\n".join(generated.tags),
    }
    with transaction.atomic(using=using):
        _lock_and_refresh(item, using)
        if not _current_result(item, "summary", result_state):
            return True
        update_fields: list[str] = []
        for field, result in results.items():
            stored = getattr(item, field), getattr(item, f"{field}_generated")
            # Never replace text entered by hand, before or during this attempt.
            if result and stored == captured[field] and (not stored[0] or stored[1]):
                update_fields += set_fields(item, {field: result, f"{field}_generated": True})

        if not has_generated_summaries(item):
            return _mark_summary_failure(
                item, "Summary response did not produce all required fields", expected=failure_state
            )

        update_fields += set_fields(item, clean_step("summary", EnrichmentStatus.COMPLETE))
        item.save(using=using, update_fields=update_fields)
        record_step_outcome(ProcessingStep.SUMMARY, succeeded=True, item_id=item.pk, using=using)
        return True


def enrich_item_transcript(item: Item, timeout: int = 300) -> bool:
    transcription_max_gap_seconds(settings.ARCHIVE_TRANSCRIPTION_MAX_GAP_SECONDS)
    transcription_max_job_age_seconds(settings.ARCHIVE_TRANSCRIPTION_MAX_JOB_AGE_SECONDS)
    using = _database(item)
    if _nothing_to_transcribe(item):
        captured_skip = _failure_state(item, "transcript")
        with transaction.atomic(using=using):
            _lock_and_refresh(item, using)
            if not _current_result(item, "transcript", captured_skip):
                return True
            if _nothing_to_transcribe(item):
                item.save(
                    using=using,
                    update_fields=set_fields(
                        item, clean_step("transcript", EnrichmentStatus.COMPLETE)
                    ),
                )
        return True

    result_state = _result_state(
        item, "transcript", (*TRANSCRIPT_SOURCE_FIELDS, *TRANSCRIPT_JOB_FIELDS)
    )
    failure_state = _failure_state(item, "transcript")
    audio_ref = transcription_job_ref(item)
    captured = (item.transcript, item.transcript_generated)
    stored_job = _stored_transcript_job(item)
    try:
        if stored_job is None:
            if not _is_free_api(settings.ARCHIVE_TRANSCRIPTION_API_BASE):
                if item.transcript_outdated:
                    refusal = TranscriptionGenerationError(RENEWAL_MAY_COST)
                    refusal.api_called = False
                    raise refusal
                if item.transcript_retry_count:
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
            audio_ref=audio_ref,
        )

    with transaction.atomic(using=using):
        _lock_and_refresh(item, using)
        if not _current_result(item, "transcript", result_state):
            return True
        values = clean_step("transcript", EnrichmentStatus.COMPLETE)
        values["transcript_retry_count"] = 0
        if (item.transcript, item.transcript_generated) == captured:
            values |= {
                "transcript": transcript,
                "transcript_generated": True,
                "transcript_outdated": False,
            }
        update_fields = set_fields(item, values)
        if summary_refreshes_from_transcript(item):
            update_fields += set_fields(item, clean_step("summary", EnrichmentStatus.PENDING))
        item.save(using=using, update_fields=update_fields)
        record_step_outcome(ProcessingStep.TRANSCRIPT, succeeded=True, item_id=item.pk, using=using)
        return True


def _nothing_to_transcribe(item: Item) -> bool:
    if item.transcript_outdated:
        # Until the new source is archived, other media of the item could stand in for it.
        return not item.has_archived_audio
    return item.has_transcript or not can_transcribe_item(item)


def _stored_transcript_job(item: Item) -> BatchTranscriptionJob | None:
    """Return the item's running batch job, unless it was made for an older source."""
    job_id = item.transcript_job_id.strip()
    if not job_id or item.transcript_job_ref != transcription_job_ref(item):
        return None
    return BatchTranscriptionJob(job_id=job_id, job_ref=item.transcript_job_ref)


def _is_free_api(base_url: str) -> bool:
    """Whether the operator lists the API's host as free of charge per request."""
    try:
        host = urlsplit(base_url).hostname or ""
    except ValueError:
        return False
    return validate_host(host, settings.ARCHIVE_FREE_API_HOSTS)


def _requeue_transcript_for_archived_media(item: Item) -> list[str]:
    """Transcribe the newly archived file when no earlier attempt produced its transcript.

    YouTube pages and large audio files have no transcribable source until then.
    """
    if _nothing_to_transcribe(item):
        return []
    if item.transcript_status not in {EnrichmentStatus.COMPLETE, EnrichmentStatus.FAILED}:
        # Queued, or waiting for a scheduled retry, which will use the archived file.
        return []
    if (
        # Also when an operator has accepted the failure.
        item.transcript_retry_count and not _is_free_api(settings.ARCHIVE_TRANSCRIPTION_API_BASE)
    ):
        # The one attempt at a service that may charge has been made.
        return []
    return set_fields(
        item, {**clean_step("transcript", EnrichmentStatus.PENDING), "transcript_retry_count": 0}
    )


def _mark_transcript_pending(item: Item, pending: TranscriptionPending, *, expected: dict) -> bool:
    """Store a running batch job and when to poll it; fail it once it is too old."""
    configured_max_age = transcription_max_job_age_seconds(
        settings.ARCHIVE_TRANSCRIPTION_MAX_JOB_AGE_SECONDS
    )
    using = _database(item)
    job = pending.job
    with transaction.atomic(using=using):
        _lock_and_refresh(item, using)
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
        submitted_at = item.transcript_job_submitted_at
        if (
            job.job_id != item.transcript_job_id
            or job.job_ref != item.transcript_job_ref
            or submitted_at is None
        ):
            submitted_at = now
        counted_from = submitted_at
        if pending.state != "running":
            # Waiting behind other jobs, or unknown because Voxhelm did not answer.
            max_age = max(max_age, TRANSCRIPT_JOB_MAX_WAIT_SECONDS)
        elif pending.started_at is not None:
            # The time in Voxhelm's queue does not count against a running job.
            counted_from = max(counted_from, pending.started_at)
        expired = (now - counted_from).total_seconds() >= max_age
        if expired:
            message = f"Batch transcription job {job.job_id} did not finish within {max_age:g} s"
            if pending.poll_error:
                message += f"; last status request: {pending.poll_error}"
            logger.warning("Transcript failed for item %s: %s", item.pk, message)
            values = {
                **clean_step(
                    "transcript",
                    EnrichmentStatus.COMPLETE
                    if item.has_current_transcript
                    else EnrichmentStatus.FAILED,
                ),
                "transcript_error": message,
            }
        else:
            values = {
                "transcript_status": EnrichmentStatus.PENDING,
                "transcript_error": pending.poll_error,
                "transcript_job_id": job.job_id,
                "transcript_job_ref": job.job_ref,
                "transcript_job_submitted_at": submitted_at,
                "transcript_poll_at": now
                + timedelta(seconds=settings.ARCHIVE_TRANSCRIPTION_POLL_SECONDS),
            }
        failed = expired or bool(pending.poll_error)
        if failed:
            record_step_outcome(
                ProcessingStep.TRANSCRIPT, succeeded=False, item_id=item.pk, using=using
            )
        else:
            logger.info("Transcript job %s for item %s is still running", job.job_id, item.pk)
        item.save(using=using, update_fields=set_fields(item, values))
        return not failed


def enrich_item_media_archive(item: Item, timeout: int = 300) -> bool:
    using = _database(item)
    captured = _failure_state(item, "media_archive")
    if item.has_archived_audio or not can_archive_audio(item):
        with transaction.atomic(using=using):
            _lock_and_refresh(item, using)
            if _current_result(item, "media_archive", captured):
                changed = normalize_media_archive_status(item)
                if changed:
                    item.save(using=using, update_fields=changed)
        return True

    health_step = media_archive_step(item)
    try:
        archived_audio = archive_item_audio(item=item, timeout=timeout)
    except Exception as exc:
        # A failing log handler must not keep the refusal from being recorded.
        with suppress(Exception):
            logger.exception("Audio archival failed for item %s", item.pk)
        return _mark_media_archive_failure(item, str(exc), expected=captured)

    media_values = {
        "archived_audio_path": archived_audio.object_name,
        "archived_audio_content_type": archived_audio.content_type,
        "archived_audio_size_bytes": archived_audio.size_bytes,
        "archived_video_path": archived_audio.source_object_name,
        "archived_video_content_type": archived_audio.source_content_type,
        "archived_video_size_bytes": archived_audio.source_size_bytes,
        **clean_step("media_archive", EnrichmentStatus.COMPLETE),
    }
    published_fields = [
        *media_values,
        "transcript_status",
        "transcript_error",
        "transcript_retry_count",
        *TRANSCRIPT_JOB_FIELDS,
    ]
    old_values = {field: getattr(item, field) for field in published_fields}
    old_paths = item_archive_media_paths(item)
    new_paths = (archived_audio.object_name, archived_audio.source_object_name)
    try:
        # A durable boundary prevents a caller from rolling back after publication.
        with transaction.atomic(using=using, durable=True):
            _lock_and_refresh(item, using)
            published = _current_result(item, "media_archive", captured)
            if published:
                update_fields = set_fields(item, media_values)
                update_fields += _requeue_transcript_for_archived_media(item)
                item.save(using=using, update_fields=update_fields)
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
            set_fields(item, old_values)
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
    using = _database(item)
    captured = _item_state(
        item,
        (
            *SOURCE_VERSION_FIELDS,
            *_ARTICLE_AUDIO_INPUT_FIELDS,
            "article_audio_status",
            "article_audio_error",
            "processing_started_at",
        ),
    )
    # Local fast paths carry the same generation fence as upstream results.
    # Refresh under the write lock before either normalization or copy admission.
    if (
        item.has_generated_article_audio
        or item.kind != ItemKind.ARTICLE
        or not article_audio_ready(item)
    ):
        with transaction.atomic(using=using):
            _lock_and_refresh(item, using)
            if not _current_result(item, "article_audio", captured):
                return True
            values = clean_step("article_audio", article_audio_target_status(item))
            generated = item.has_generated_article_audio
            if generated:
                values["article_audio_generated"] = True
            changed = change_fields(item, values)
            if changed:
                item.save(using=using, update_fields=changed)
        if generated:
            _copy_article_audio(item, timeout)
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

    error_message = update.error_message
    if update.is_pending and update.created_at is not None:
        age = (timezone.now() - update.created_at).total_seconds()
        if age >= ARTICLE_AUDIO_JOB_MAX_AGE_SECONDS:
            # Voxhelm returns this same job for the same text until it ends there, so
            # submitting again now would not help.
            error_message = (
                f"Article audio job {update.job_id} did not finish within "
                f"{ARTICLE_AUDIO_JOB_MAX_AGE_SECONDS} s and is still {update.state} in Voxhelm"
            )
            logger.warning("Article audio failed for item %s: %s", item.pk, error_message)
    if error_message or not (update.is_complete or update.is_pending):
        return _mark_article_audio_failure(item, error_message, expected=captured, retry=False)
    with transaction.atomic(using=using):
        _lock_and_refresh(item, using)
        if not _current_result(item, "article_audio", captured):
            return True
        values = {
            "article_audio_job_id": update.job_id,
            "article_audio_error": "",
            "article_audio_retry_count": 0,
        }
        if update.is_complete:
            values |= {
                "article_audio_status": EnrichmentStatus.COMPLETE,
                "article_audio_artifact_path": update.artifact_path,
                "article_audio_generated": True,
                "article_audio_poll_at": None,
            }
        else:
            values |= {
                "article_audio_status": EnrichmentStatus.PENDING,
                "article_audio_poll_at": timezone.now()
                + timedelta(seconds=settings.ARCHIVE_ARTICLE_AUDIO_POLL_SECONDS),
            }
        item.save(using=using, update_fields=set_fields(item, values))
        if update.is_pending:
            return True

    record_step_outcome(ProcessingStep.ARTICLE_AUDIO, succeeded=True, item_id=item.pk, using=using)
    _copy_article_audio(item, timeout)
    return True


def _copy_article_audio(item: Item, timeout: int) -> None:
    try:
        store_generated_article_audio(item=item, timeout=timeout)
    except Exception:
        logger.exception("Article audio copy failed for item %s; lazy backfill will retry", item.pk)


def _enrich_item_metadata_fields(item: Item, timeout: int = 15) -> bool:
    using = _database(item)
    captured = _failure_state(item, "enrichment")
    try:
        metadata = extract_metadata_from_url(item.original_url, timeout=timeout)
    except Exception as exc:
        logger.error("Metadata extraction failed for item %s (%s)", item.pk, type(exc).__name__)
        return _mark_metadata_failure(item, str(exc), expected=captured)

    with transaction.atomic(using=using):
        _lock_and_refresh(item, using)
        identity = ("original_url", "enrichment_status", "processing_started_at")
        if not _current_result(item, "enrichment", {key: captured[key] for key in identity}):
            return True
        previous_media_source = archive_media_source(item)
        other_audio_urls: set[str] = set()
        if item.has_archived_audio:
            # After failed attempts the shared link's own audio may be archived already.
            # Keep that copy, and no address of other audio beside it.
            page_audio = (c.url for c in metadata.media_candidates if c.candidate_type == "audio")
            other_audio_urls = {
                url for url in (metadata.audio_url, *page_audio) if url not in previous_media_source
            }
        update_fields: list[str] = []
        for field in (
            "title",
            "source",
            "author",
            "original_published_at",
            "media_url",
            "audio_url",
        ):
            found = getattr(metadata, field)
            if found and found not in other_audio_urls and not getattr(item, field):
                update_fields += set_fields(item, {field: found})
        audio_url_found = "audio_url" in update_fields

        candidates = tuple(
            MediaCandidate(
                url=candidate.url,
                candidate_type=candidate.candidate_type,
                detection_source=candidate.detection_source,
            )
            for candidate in metadata.media_candidates
            if candidate.url not in other_audio_urls
        )
        decision = classify_item(
            original_url=item.original_url,
            current_kind=item.kind,
            audio_url=item.audio_url,
            media_url=item.media_url,
            kind_hint=metadata.kind_hint,
            metadata_candidates=candidates,
            existing_rule=item.classification_rule,
            existing_evidence=item.classification_evidence,
            metadata_signals={
                "html_media_candidates": [candidate.as_dict() for candidate in candidates],
                "kind_hint": metadata.kind_hint,
            },
        )
        update_fields += set_item_classification(item, decision)
        update_fields += set_fields(item, clean_step("enrichment", EnrichmentStatus.COMPLETE))
        if (
            audio_url_found
            and not item.has_archived_audio
            and archive_media_source(item) != previous_media_source
        ):
            # The transcript may already have been made from the shared link itself.
            update_fields += mark_transcript_outdated(item)
        if (
            item.media_archive_status not in {EnrichmentStatus.FAILED, EnrichmentStatus.PROCESSING}
            or archive_media_source(item) != previous_media_source
        ):
            # A failed archival of the same source, or its retry claimed together with
            # this step, keeps its own count and schedule.
            update_fields += refresh_media_archive_state(item)
        update_fields += refresh_article_audio_state(item)
        item.save(using=using, update_fields=update_fields)
        record_step_outcome(ProcessingStep.METADATA, succeeded=True, item_id=item.pk, using=using)
        return True


# Besides the source version: what a failure must still match to be recorded.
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
        *ARCHIVED_MEDIA_FIELDS,
        *TRANSCRIPT_JOB_FIELDS,
    ),
    "media_archive": ARCHIVED_MEDIA_FIELDS,
    "article_audio": _ARTICLE_AUDIO_INPUT_FIELDS,
}


def _failure_state(item: Item, stage: str) -> dict:
    return _result_state(item, stage, (*SOURCE_VERSION_FIELDS, *_FAILURE_FIELDS[stage]))


def _refresh_current_failure(
    item: Item, stage: str, expected: dict, *, fields: tuple[str, ...] | None = None
) -> bool:
    """Called inside the failure transaction; preserve newer work and edits.

    ``fields`` narrows the inputs whose change makes the failure outdated.
    """
    if fields is None:
        fields = (*SOURCE_VERSION_FIELDS, *_FAILURE_FIELDS[stage])
    _lock_and_refresh(item, _database(item))
    if (
        _item_state(item, fields) == {field: expected[field] for field in fields}
        and getattr(item, f"{stage}_status")
        in {expected[f"{stage}_status"], EnrichmentStatus.FAILED}
        and item.processing_started_at == expected["processing_started_at"]
    ):
        return True
    _requeue_superseded_attempt(item, stage, expected)
    return False


def _mark_metadata_failure(item: Item, error_message: str, *, expected: dict) -> bool:
    using = _database(item)
    with transaction.atomic(using=using):
        if not _refresh_current_failure(item, "enrichment", expected):
            return True
        # A shared title keeps the step complete, but the page may still name its media.
        retry_count = item.enrichment_retry_count + 1
        values = {
            "enrichment_status": (
                EnrichmentStatus.COMPLETE
                if item.has_required_feed_metadata
                else EnrichmentStatus.FAILED
            ),
            "enrichment_error": error_message,
            "enrichment_retry_count": retry_count,
            "enrichment_retry_at": next_retry_at(retry_count),
        }
        item.save(using=using, update_fields=set_fields(item, values))
        record_step_outcome(ProcessingStep.METADATA, succeeded=False, item_id=item.pk, using=using)
        return False


def _failed_step_values(
    item: Item, stage: str, error_message: str, *, settled: bool
) -> dict[str, object]:
    """A failed summary or media archival: retried later unless an older result settles it."""
    if settled:
        values = clean_step(stage, EnrichmentStatus.COMPLETE)
    else:
        retry_count = getattr(item, f"{stage}_retry_count") + 1
        values = {
            f"{stage}_status": EnrichmentStatus.FAILED,
            f"{stage}_retry_count": retry_count,
            f"{stage}_retry_at": next_retry_at(retry_count),
        }
    return {**values, f"{stage}_error": error_message}


def _mark_summary_failure(item: Item, error_message: str, *, expected: dict) -> bool:
    using = _database(item)
    with transaction.atomic(using=using):
        if not _refresh_current_failure(item, "summary", expected):
            return True
        record_step_outcome(ProcessingStep.SUMMARY, succeeded=False, item_id=item.pk, using=using)
        # Summaries written before the transcript arrived stay, but replacing them is
        # retried like a first summary before the step settles for them.
        retries_left = next_retry_at(item.summary_retry_count + 1) is not None
        values = _failed_step_values(
            item,
            "summary",
            error_message,
            settled=has_generated_summaries(item) and not retries_left,
        )
        item.save(using=using, update_fields=set_fields(item, values))
        return False


def _mark_media_archive_failure(item: Item, error_message: str, *, expected: dict) -> bool:
    using = _database(item)
    with transaction.atomic(using=using):
        if not _refresh_current_failure(item, "media_archive", expected):
            return True
        record_step_outcome(media_archive_step(item), succeeded=False, item_id=item.pk, using=using)
        values = _failed_step_values(
            item, "media_archive", error_message, settled=item.has_archived_audio
        )
        item.save(using=using, update_fields=set_fields(item, values))
        return False


def _mark_transcript_failure(
    item: Item,
    error_message: str,
    *,
    expected: dict,
    retry: bool,
    api_called: bool,
    audio_ref: str,
) -> bool:
    free = _is_free_api(settings.ARCHIVE_TRANSCRIPTION_API_BASE)
    using = _database(item)
    with transaction.atomic(using=using):
        fields = None
        if api_called and not free:
            _lock_and_refresh(item, using)
            if transcription_job_ref(item) == audio_ref:
                # An edit that leaves the audio alone must not buy a second attempt.
                fields = ("transcript", "transcript_generated", *TRANSCRIPT_JOB_FIELDS)
        if not _refresh_current_failure(item, "transcript", expected, fields=fields):
            return True
        record_step_outcome(
            ProcessingStep.TRANSCRIPT, succeeded=False, item_id=item.pk, using=using
        )
        retry_count = item.transcript_retry_count
        # A failed step has no job to poll; a retry transcribes afresh.
        values = {
            **clean_step("transcript", EnrichmentStatus.COMPLETE),
            "transcript_error": error_message,
        }
        if not item.has_current_transcript:
            values["transcript_status"] = EnrichmentStatus.FAILED
            if free or api_called:
                retry_count += 1
            if free and retry:
                values["transcript_poll_at"] = next_retry_at(retry_count)
                if values["transcript_poll_at"] is not None:
                    values["transcript_status"] = EnrichmentStatus.PENDING
        values["transcript_retry_count"] = retry_count
        item.save(using=using, update_fields=set_fields(item, values))
        return False


def _mark_article_audio_failure(
    item: Item, error_message: str, *, expected: dict, retry: bool
) -> bool:
    using = _database(item)
    with transaction.atomic(using=using):
        fields = None
        if not retry:
            _lock_and_refresh(item, using)
            if not _speech_input_changed(item, expected):
                # An edit that leaves the text alone must not buy a second attempt.
                fields = ("article_audio_job_id", "article_audio_artifact_path")
        if not _refresh_current_failure(item, "article_audio", expected, fields=fields):
            return True
        record_step_outcome(
            ProcessingStep.ARTICLE_AUDIO, succeeded=False, item_id=item.pk, using=using
        )
        retry_count = item.article_audio_retry_count + 1
        poll_at = next_retry_at(retry_count) if retry else None
        values = {
            "article_audio_status": EnrichmentStatus.PENDING,
            "article_audio_error": error_message,
            "article_audio_poll_at": poll_at,
            "article_audio_retry_count": retry_count,
        }
        if poll_at is None:
            values["article_audio_status"] = EnrichmentStatus.FAILED
            # Polling the job again leads nowhere; reprocessing submits a new one.
            values["article_audio_job_id"] = ""
        item.save(using=using, update_fields=set_fields(item, values))
        return False
