"""Transcribes an item: directly, or through a batch job for large audio."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from django.conf import settings

from archive.models import Item
from archive.transcription_api import (
    BatchTranscriptionJobUpdate,
    TranscriptionJobFailed,
    check_batch_transcript_coverage,
    normalize_transcript,
    poll_batch_transcription_job,
    request_transcription,
    stage_archived_audio_upload,
    submit_batch_transcription_job,
    transcription_task_ref,
)
from archive.transcription_config import size_scaled_seconds, transcription_max_gap_seconds
from archive.transcription_sources import (
    MAX_TRANSCRIPTION_BYTES,
    AudioRequiresBatchUpload,
    TranscriptionGenerationError,
    TranscriptionSource,
    converted_archived_audio,
    load_transcription_media,
    needs_conversion,
    oversized_archived_video_not_supported,
    remaining_time,
    select_transcription_source,
)


@dataclass(frozen=True)
class BatchTranscriptionJob:
    """A submitted Voxhelm batch job and the task_ref of the source it transcribes."""

    job_id: str
    job_ref: str


class TranscriptionPending(Exception):  # noqa: N818 - a state signal, not an error
    """A Voxhelm batch job is waiting or running; poll it again on a later pass."""

    def __init__(
        self,
        job: BatchTranscriptionJob,
        *,
        state: str = "",
        started_at: datetime | None = None,
        poll_error: str = "",
    ) -> None:
        super().__init__(f"Batch transcription job {job.job_id} is still running")
        self.job = job
        # As reported by this pass: "queued" or "running", or empty if unknown.
        self.state = state
        self.started_at = started_at
        # Set when this pass could not read the job's status or result evidence.
        self.poll_error = poll_error


def can_transcribe_item(item: Item) -> bool:
    return select_transcription_source(item) is not None


def transcription_job_ref(item: Item) -> str:
    """Return the batch task_ref of the item's current source, or "" without a source."""
    source = select_transcription_source(item)
    return "" if source is None else transcription_task_ref(item=item, source=source)


def staging_allowance_seconds(size_bytes: int) -> int:
    """Seconds a staged upload of ``size_bytes`` may take at the configured minimum rate."""
    return size_scaled_seconds(
        size_bytes, settings.ARCHIVE_TRANSCRIPTION_UPLOAD_MIN_BYTES_PER_SECOND
    )


def generate_item_transcript(
    item: Item,
    timeout: float = 300,
    *,
    batch_job: BatchTranscriptionJob | None = None,
) -> str:
    """Return the item's transcript, or raise ``TranscriptionPending`` for a running job.

    Oversized archived audio goes to a Voxhelm batch job. This call uploads the audio
    and submits the job, but never waits for it: it raises ``TranscriptionPending``
    with the job, which the caller stores and passes back as ``batch_job`` on a later
    pass. That pass makes one status request. A job made for an older source is
    ignored and the current source is transcribed afresh.
    """
    transcription_max_gap_seconds(settings.ARCHIVE_TRANSCRIPTION_MAX_GAP_SECONDS)
    started = monotonic()
    deadline = started + timeout
    api_key = settings.ARCHIVE_TRANSCRIPTION_API_KEY.strip()
    if not api_key:
        raise TranscriptionGenerationError("Transcription is not configured")

    source = select_transcription_source(item)
    if source is None:
        raise TranscriptionGenerationError("Item does not have a transcribable media source yet")

    if batch_job is not None and batch_job.job_ref == transcription_task_ref(
        item=item, source=source
    ):
        return _poll_stored_batch_transcription_job(job=batch_job, deadline=deadline)

    if not needs_conversion(source):
        return _transcribe_source(item=item, source=source, started=started, deadline=deadline)
    with converted_archived_audio(item=item, source=source, deadline=deadline) as converted:
        return _transcribe_source(item=item, source=converted, started=started, deadline=deadline)


def _transcribe_source(
    *, item: Item, source: TranscriptionSource, started: float, deadline: float
) -> str:
    prompt = _build_transcription_prompt(item=item)
    if source.kind == "archived_audio" and source.size_bytes > MAX_TRANSCRIPTION_BYTES:
        deadline = max(deadline, started + staging_allowance_seconds(source.size_bytes))
        raw_transcript = _request_staged_archived_audio_transcription(
            item=item, source=source, deadline=deadline
        )
    elif source.kind == "archived_video" and source.size_bytes > MAX_TRANSCRIPTION_BYTES:
        raise oversized_archived_video_not_supported()
    else:
        try:
            media = load_transcription_media(item=item, source=source, deadline=deadline)
        except TranscriptionGenerationError as exc:
            exc.api_called = False
            raise
        except AudioRequiresBatchUpload:
            deadline = max(deadline, started + staging_allowance_seconds(source.size_bytes))
            raw_transcript = _request_staged_archived_audio_transcription(
                item=item, source=source, deadline=deadline
            )
        else:
            raw_transcript = request_transcription(media=media, prompt=prompt, deadline=deadline)
    remaining_time(deadline)
    transcript = normalize_transcript(raw_transcript)
    if not transcript:
        raise TranscriptionGenerationError("Transcription response was empty")
    remaining_time(deadline)
    return transcript


def _build_transcription_prompt(item: Item) -> str:
    context = [
        "Transcribe the spoken audio faithfully in plain text.",
        "Preserve paragraph breaks when they are obvious from the speech.",
    ]
    if item.title.strip():
        context.append(f"Title: {item.title.strip()}")
    if item.source.strip():
        context.append(f"Source: {item.source.strip()}")
    if item.author.strip():
        context.append(f"Author: {item.author.strip()}")
    return "\n".join(context)


def _request_staged_archived_audio_transcription(
    *, item: Item, source: TranscriptionSource, deadline: float
) -> str:
    upload_id = stage_archived_audio_upload(item=item, source=source, deadline=deadline)
    update = submit_batch_transcription_job(
        item=item, source=source, upload_id=upload_id, deadline=deadline
    )
    job = BatchTranscriptionJob(
        job_id=update.job_id, job_ref=transcription_task_ref(item=item, source=source)
    )
    if update.is_pending:
        raise TranscriptionPending(job, state=update.state, started_at=update.started_at)
    try:
        return _finish_batch_transcription_job(update=update, deadline=deadline)
    except TranscriptionJobFailed:
        raise
    except TranscriptionGenerationError as exc:
        raise TranscriptionPending(job, poll_error=str(exc)) from None


def _poll_stored_batch_transcription_job(*, job: BatchTranscriptionJob, deadline: float) -> str:
    """One status request for a stored job; unreadable status or evidence stays pending."""
    try:
        update = poll_batch_transcription_job(job.job_id, deadline=deadline)
        if update.is_pending:
            raise TranscriptionPending(job, state=update.state, started_at=update.started_at)
        transcript = normalize_transcript(
            _finish_batch_transcription_job(update=update, deadline=deadline)
        )
        # Admission is the last step of the pass: an expired pass keeps the job.
        remaining_time(deadline)
    except (TranscriptionPending, TranscriptionJobFailed):
        raise
    except TranscriptionGenerationError as exc:
        raise TranscriptionPending(job, poll_error=str(exc)) from None
    if not transcript:
        raise TranscriptionJobFailed(f"Batch transcription job {job.job_id} returned no text")
    return transcript


def _finish_batch_transcription_job(*, update: BatchTranscriptionJobUpdate, deadline: float) -> str:
    if not update.is_complete:
        raise TranscriptionJobFailed(
            update.error_message or f"Batch transcription job {update.job_id} failed"
        )
    remaining_time(deadline)
    check_batch_transcript_coverage(completed=update, deadline=deadline)
    remaining_time(deadline)
    return update.transcript
