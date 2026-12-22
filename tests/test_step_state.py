"""The status rules shared by capture, the worker, the admin and the operator commands."""

import itertools
from datetime import timedelta

import pytest
from django.utils import timezone

from archive import work_queue
from archive.models import ITEM_STEPS, Item, ItemKind
from archive.models import EnrichmentStatus as Status
from archive.step_state import (
    OperatorOverrideConflict,
    apply_operator_kind_override,
    apply_quote_classifier_kind,
    describe_item_downstream_normalization,
    normalize_item_downstream_state,
    prepare_item_for_enrichment,
    refresh_article_audio_state,
    refresh_media_archive_state,
    reset_item_archive_for_source_change,
)

AUDIO = "https://example.test/episode.mp3"
NOW = timezone.now()


def article(**fields) -> Item:
    return Item(**{"original_url": "https://example.test/story", "kind": ItemKind.ARTICLE} | fields)


def episode(**fields) -> Item:
    values = {"original_url": AUDIO, "audio_url": AUDIO, "kind": ItemKind.PODCAST_EPISODE}
    return Item(**values | fields)


def test_prepare_queues_open_steps_with_all_retries_and_keeps_a_running_transcript_job() -> None:
    item = episode(
        transcript_job_id="job-1",
        transcript_job_ref="ref",
        transcript_job_submitted_at=NOW,
        transcript_poll_at=NOW,
        **{f"{step}_status": Status.FAILED for step in ITEM_STEPS},
        **{f"{step}_error": "failed" for step in ITEM_STEPS},
        **{f"{step}_retry_count": 4 for step in ITEM_STEPS},
        article_audio_job_id="dead-job",
    )

    prepare_item_for_enrichment(item)

    assert {step: getattr(item, f"{step}_status") for step in ITEM_STEPS} == {
        "enrichment": Status.PENDING,
        "media_archive": Status.PENDING,
        "transcript": Status.PENDING,
        "summary": Status.PENDING,
        "article_audio": Status.COMPLETE,
    }
    assert not any(getattr(item, f"{step}_error") for step in ITEM_STEPS)
    assert not any(getattr(item, f"{step}_retry_count") for step in ITEM_STEPS)
    assert item.article_audio_job_id == ""
    assert (item.transcript_job_id, item.transcript_job_submitted_at) == ("job-1", NOW)
    assert item.transcript_poll_at is None


def test_prepare_settles_finished_steps_and_forgets_the_transcript_job() -> None:
    item = article(
        title="Title",
        source="Source",
        author="Author",
        original_published_at=NOW,
        media_url="https://example.test/page",
        short_summary="Short",
        long_summary="Long",
        tags="tag",
        transcript="Words",
        transcript_job_id="job-1",
        article_audio_artifact_path="/v1/artifact.mp3",
    )

    prepare_item_for_enrichment(item)

    assert {getattr(item, f"{step}_status") for step in ITEM_STEPS} == {Status.COMPLETE}
    assert item.transcript_job_id == ""


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (Status.COMPLETE, Status.PENDING),
        (Status.FAILED, Status.PENDING),
        (Status.PROCESSING, Status.PROCESSING),
    ],
)
def test_new_source_restarts_archival_but_not_a_step_already_claimed(before, after) -> None:
    item = episode(
        media_archive_status=before,
        media_archive_error="failed",
        media_archive_retry_count=2,
        media_archive_retry_at=NOW,
    )

    changed = refresh_media_archive_state(item)

    assert item.media_archive_status == after
    assert (item.media_archive_error, item.media_archive_retry_count) == ("", 0)
    assert item.media_archive_retry_at is None
    assert ("media_archive_status" in changed) == (before != after)


def test_metadata_keeps_the_error_of_article_audio_waiting_for_its_retry() -> None:
    waiting = article(article_audio_status=Status.PENDING, article_audio_error="failed")
    assert refresh_article_audio_state(waiting) == []
    assert waiting.article_audio_error == "failed"

    no_article = article(
        kind=ItemKind.LINK, article_audio_status=Status.FAILED, article_audio_error="failed"
    )
    assert set(refresh_article_audio_state(no_article)) == {
        "article_audio_status",
        "article_audio_error",
    }
    assert no_article.article_audio_status == Status.COMPLETE


def test_downstream_description_names_exactly_what_normalization_changes() -> None:
    item = article(
        kind=ItemKind.LINK,
        transcript_status=Status.FAILED,
        transcript_error="failed",
        transcript_job_id="job-1",
        transcript_retry_count=3,
        media_archive_status=Status.PENDING,
        media_archive_retry_count=2,
        article_audio_status=Status.PENDING,
    )

    assert describe_item_downstream_normalization(item) == [
        "transcript: status: failed -> complete; error: failed -> none; job_id: job-1 -> none "
        "(item is not transcribable)",
        "media_archive: status: pending -> complete; retry_count: 2 -> 0 (item is not archivable)",
        "article_audio: status: pending -> complete (item is not article-audio eligible)",
    ]
    assert set(normalize_item_downstream_state(item)) == {
        "transcript_status",
        "transcript_error",
        "transcript_job_id",
        "media_archive_status",
        "media_archive_retry_count",
        "article_audio_status",
    }
    assert describe_item_downstream_normalization(item) == []
    assert item.transcript_retry_count == 3


def test_source_change_forgets_the_archived_media_and_queues_the_new_source() -> None:
    item = episode(archived_audio_path="old/audio.mp3", archived_audio_size_bytes=5)

    retired_paths, changed = reset_item_archive_for_source_change(item)

    assert retired_paths == ("old/audio.mp3",)
    assert set(changed) == {
        "archived_audio_path",
        "archived_audio_size_bytes",
        "media_archive_status",
    }
    assert item.media_archive_status == Status.PENDING


def test_classifier_may_not_replace_an_operator_kind() -> None:
    item = article(classification_evidence={"other": 1})
    apply_quote_classifier_kind(item)
    assert (item.kind, item.classification_rule) == (ItemKind.QUOTE, "quote_classifier")

    apply_operator_kind_override(item, "article")
    assert item.classification_rule == "operator_override"
    assert item.classification_evidence == {
        "other": 1,
        "quote_classifier": {"kind": "quote"},
        "operator_override": {"kind": "article"},
    }
    with pytest.raises(OperatorOverrideConflict):
        apply_quote_classifier_kind(item)
    assert item.kind == "article"


@pytest.mark.django_db
def test_the_queue_query_finds_every_step_the_worker_would_start() -> None:
    """The SQL filter may admit more than the Python check, but never less."""
    schedules = (None, NOW - timedelta(hours=1), NOW + timedelta(hours=1))
    sources = (episode, article)
    for make, status, at, retries in itertools.product(
        sources, Status.values, schedules, (0, 3, 4)
    ):
        item = make(
            notes="Text",
            **{f"{step}_status": status for step in ITEM_STEPS},
            **{f"{step}_retry_count": retries for step in ITEM_STEPS},
            enrichment_retry_at=at,
            summary_retry_at=at,
            media_archive_retry_at=at,
            transcript_poll_at=at,
            article_audio_poll_at=at,
        )
        for summary_status in {status, Status.COMPLETE}:
            item.pk = None
            item.summary_status = summary_status
            item.save()
            row = Item.objects.filter(pk=item.pk)
            for step, (query, starts) in work_queue._ELIGIBILITY.items():
                if starts(item, NOW):
                    assert row.filter(query(NOW)).exists(), (step, status, at, retries)
