"""What an item's fields say about its processing steps.

Each step of ``ITEM_STEPS`` keeps a status, the last error and its retry or poll
schedule on the item. This module decides those values. Its functions change the
item in memory only and return the names of the fields they set; the caller holds
the row lock and saves them.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime

from django.conf import settings

from archive.classification import CURRENT_CLASSIFICATION_ENGINE_VERSION, ClassificationDecision
from archive.media_archival import can_archive_audio
from archive.models import EnrichmentStatus, Item, ItemKind
from archive.transcriptions import can_transcribe_item
from archive.upstream_http import is_free_api

# No Voxhelm batch transcription job in flight. A stored job is polled on later passes.
_NO_TRANSCRIPT_JOB = {
    "transcript_job_id": "",
    "transcript_job_ref": "",
    "transcript_job_submitted_at": None,
    "transcript_poll_at": None,
}
TRANSCRIPT_JOB_FIELDS = tuple(_NO_TRANSCRIPT_JOB)
_NO_ARCHIVED_MEDIA = {
    "archived_audio_path": "",
    "archived_audio_content_type": "",
    "archived_audio_size_bytes": 0,
    "archived_video_path": "",
    "archived_video_content_type": "",
    "archived_video_size_bytes": 0,
}
ARCHIVED_MEDIA_FIELDS = tuple(_NO_ARCHIVED_MEDIA)

# The fields besides the status of a step without an error or a scheduled next attempt.
# The retry counts of transcripts and article audio are not among them: they survive a
# step that turns out to have nothing to do.
_CLEAN_STEP_FIELDS: dict[str, dict[str, object]] = {
    "enrichment": {
        "enrichment_error": "",
        "enrichment_retry_count": 0,
        "enrichment_retry_at": None,
    },
    "media_archive": {
        "media_archive_error": "",
        "media_archive_retry_count": 0,
        "media_archive_retry_at": None,
    },
    "transcript": {"transcript_error": "", **_NO_TRANSCRIPT_JOB},
    "summary": {"summary_error": "", "summary_retry_count": 0, "summary_retry_at": None},
    "article_audio": {"article_audio_error": "", "article_audio_poll_at": None},
}


def clean_step(step: str, status: object) -> dict[str, object]:
    """The step's fields with ``status`` and nothing left over from earlier attempts."""
    return {f"{step}_status": status, **_CLEAN_STEP_FIELDS[step]}


def set_fields(item: Item, values: Mapping[str, object]) -> list[str]:
    """Set the values and return all their field names."""
    for field, value in values.items():
        setattr(item, field, value)
    return list(values)


def change_fields(item: Item, values: Mapping[str, object]) -> list[str]:
    """Set the values and return the names of the fields that held something else."""
    return set_fields(
        item, {field: value for field, value in values.items() if getattr(item, field) != value}
    )


def media_archive_target_status(item: Item) -> object:
    if item.has_archived_audio or not can_archive_audio(item):
        return EnrichmentStatus.COMPLETE
    return EnrichmentStatus.PENDING


def article_audio_target_status(item: Item) -> object:
    if item.has_generated_article_audio or item.kind != ItemKind.ARTICLE:
        return EnrichmentStatus.COMPLETE
    return EnrichmentStatus.PENDING


def has_generated_summaries(item: Item) -> bool:
    return bool(item.short_summary.strip() and item.long_summary.strip() and item.tag_list)


def summary_generation_needed(item: Item) -> bool:
    if not has_generated_summaries(item):
        return True
    return (
        any((item.short_summary_generated, item.long_summary_generated, item.tags_generated))
        and item.has_current_transcript
    )


def summary_refreshes_from_transcript(item: Item) -> bool:
    """Whether a new transcript can improve a summary field that was not entered by hand."""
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


def prepare_item_for_enrichment(item: Item) -> list[str]:
    """Queue every step that still has something to do, with all its retries."""

    def status(done: bool) -> object:
        return EnrichmentStatus.COMPLETE if done else EnrichmentStatus.PENDING

    # Summaries still waiting to be refreshed from a transcript are not done yet.
    summaries_done = has_generated_summaries(item) and (
        item.summary_status == EnrichmentStatus.COMPLETE or not summary_generation_needed(item)
    )
    values = {
        **clean_step("enrichment", status(_has_full_metadata(item))),
        **clean_step("summary", status(summaries_done)),
        **clean_step("media_archive", media_archive_target_status(item)),
        **clean_step("transcript", status(item.has_current_transcript)),
        "transcript_retry_count": 0,
        **clean_step("article_audio", article_audio_target_status(item)),
        "article_audio_retry_count": 0,
    }
    if not item.has_current_transcript:
        # Keep a running batch job (it is polled, never uploaded again), but poll it now.
        for field in ("transcript_job_id", "transcript_job_ref", "transcript_job_submitted_at"):
            del values[field]
    if item.article_audio_status == EnrichmentStatus.FAILED:
        # Synthesize again: rows failed by older releases still name their dead job.
        # The kind may be provisional here, so do not depend on it.
        values["article_audio_job_id"] = ""
    return set_fields(item, values)


def refresh_media_archive_state(item: Item) -> list[str]:
    """Queue or settle media archival after new metadata or a new kind."""
    status = media_archive_target_status(item)
    if (
        status == EnrichmentStatus.PENDING
        and item.media_archive_status == EnrichmentStatus.PROCESSING
    ):
        # The running attempt has claimed this step too and takes it up next.
        status = EnrichmentStatus.PROCESSING
    return change_fields(item, clean_step("media_archive", status))


def refresh_article_audio_state(item: Item) -> list[str]:
    """Queue or settle article audio after new metadata or a new kind."""
    status = article_audio_target_status(item)
    if status == EnrichmentStatus.COMPLETE:
        return change_fields(item, clean_step("article_audio", status))
    if item.article_audio_status == EnrichmentStatus.COMPLETE:
        return change_fields(item, {"article_audio_status": status, "article_audio_error": ""})
    # Keep the error of a failed step or of one waiting for its retry.
    return []


def normalize_media_archive_status(item: Item) -> list[str]:
    return change_fields(item, clean_step("media_archive", media_archive_target_status(item)))


def normalize_item_kind_dependent_statuses(item: Item) -> list[str]:
    """Restart or settle the steps whose applicability depends on the item's kind."""
    return normalize_media_archive_status(item) + change_fields(
        item, clean_step("article_audio", article_audio_target_status(item))
    )


def reset_item_archive_for_source_change(item: Item) -> tuple[tuple[str, ...], list[str]]:
    """Forget the archived media; return its retired storage paths and the changed fields."""
    retired_paths = tuple(
        path for path in (item.archived_audio_path, item.archived_video_path) if path
    )
    changed = change_fields(item, _NO_ARCHIVED_MEDIA)
    return retired_paths, changed + normalize_media_archive_status(item)


def renew_transcript_for_source_change(item: Item) -> list[str]:
    """Mark a generated transcript of the previous audio source and queue its replacement.

    The old text stays until the new one is there; that also refreshes generated summaries.
    """
    if not (item.has_transcript and item.transcript_generated):
        return []
    # Without a transcribable source yet, archiving the new one queues the step.
    ready = can_transcribe_item(item)
    values = {
        **clean_step(
            "transcript", EnrichmentStatus.PENDING if ready else EnrichmentStatus.COMPLETE
        ),
        "transcript_retry_count": 0,
        "transcript_outdated": True,
    }
    if not is_free_api(settings.ARCHIVE_TRANSCRIPTION_API_BASE):
        values["transcript_status"] = EnrichmentStatus.FAILED
        values["transcript_error"] = (
            "The audio source changed; the transcription API may charge, "
            "so no new transcript was requested"
        )
    return set_fields(item, values)


def _settled_downstream_steps(item: Item) -> Iterator[tuple[str, str]]:
    """Steps after the metadata that have nothing left to do, each with the reason."""
    if item.has_current_transcript:
        yield "transcript", "transcript already exists"
    elif not can_transcribe_item(item):
        yield "transcript", "item is not transcribable"
    if item.has_archived_audio:
        yield "media_archive", "archived audio already exists"
    elif not can_archive_audio(item):
        yield "media_archive", "item is not archivable"
    if item.has_generated_article_audio:
        yield "article_audio", "generated article audio already exists"
    elif item.kind != ItemKind.ARTICLE:
        yield "article_audio", "item is not article-audio eligible"


def normalize_item_downstream_state(item: Item) -> list[str]:
    """Mark the settled steps complete without queueing any work."""
    changed: list[str] = []
    for step, _ in _settled_downstream_steps(item):
        changed += change_fields(item, clean_step(step, EnrichmentStatus.COMPLETE))
    return changed


def describe_item_downstream_normalization(item: Item) -> list[str]:
    """What ``normalize_item_downstream_state`` would change, one line per step."""
    descriptions: list[str] = []
    for step, reason in _settled_downstream_steps(item):
        changes = [
            f"{field.removeprefix(f'{step}_')}: "
            f"{_display_value(getattr(item, field))} -> {_display_value(value)}"
            for field, value in clean_step(step, EnrichmentStatus.COMPLETE).items()
            if getattr(item, field) != value
        ]
        if changes:
            descriptions.append(f"{step}: {'; '.join(changes)} ({reason})")
    return descriptions


def _display_value(value: object) -> str:
    if value in {"", None}:
        return "none"
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def set_item_classification(item: Item, decision: ClassificationDecision) -> list[str]:
    return change_fields(
        item,
        {
            "kind": decision.kind,
            "classification_rule": decision.rule,
            "classification_evidence": decision.evidence,
            "classification_engine_version": CURRENT_CLASSIFICATION_ENGINE_VERSION,
        },
    )


class OperatorOverrideConflict(ValueError):  # noqa: N818 - names the conflict it reports
    """A classifier may not replace the kind an operator chose."""


def apply_operator_kind_override(item: Item, kind: str) -> list[str]:
    if kind not in ItemKind.values:
        raise ValueError("Invalid item kind")
    return _set_kind(item, kind, rule="operator_override")


def apply_quote_classifier_kind(item: Item) -> list[str]:
    if item.classification_rule == "operator_override":
        raise OperatorOverrideConflict
    return _set_kind(item, ItemKind.QUOTE, rule="quote_classifier")


def _set_kind(item: Item, kind: object, *, rule: str) -> list[str]:
    """Record a kind decided outside the classification engine, with its evidence."""
    evidence = (
        item.classification_evidence if isinstance(item.classification_evidence, dict) else {}
    )
    changed = change_fields(
        item,
        {
            "kind": kind,
            "classification_rule": rule,
            "classification_engine_version": CURRENT_CLASSIFICATION_ENGINE_VERSION,
            "classification_evidence": {**evidence, rule: {"kind": kind}},
        },
    )
    return changed + normalize_item_kind_dependent_statuses(item)
