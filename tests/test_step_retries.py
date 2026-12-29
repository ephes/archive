"""One transient failure must not end metadata, transcript or article audio for good."""

import json
import os
import socket
import subprocess
import sys
from datetime import timedelta
from io import StringIO
from pathlib import Path
from urllib.request import Request

import pytest
from django.core.management import call_command
from django.utils import timezone
from test_complete_media_responses import synthetic_public_response  # noqa: F401
from worker_pass import enrich_pending_items

from archive import article_audio, media_archival, services, work_queue
from archive.article_audio import ArticleAudioGenerationError, ArticleAudioJobUpdate
from archive.capture import capture_item
from archive.media_archival import ArchivedAudio, MediaArchivalError, archive_item_audio
from archive.metadata import ExtractedMetadata
from archive.models import EnrichmentStatus as Status
from archive.models import Item, ItemKind
from archive.remote_fetch import MetadataExtractionError
from archive.summaries import GeneratedSummary, SummaryGenerationError
from archive.transcription_api import TranscriptionJobFailed
from archive.transcription_sources import TranscriptionGenerationError
from archive.transcriptions import generate_item_transcript

pytestmark = pytest.mark.django_db(transaction=True)

FREE = "http://voxhelm.example.ts.net:8787/v1"
PAID = "https://api.openai.com/v1"


@pytest.fixture(autouse=True)
def pipeline(monkeypatch, settings):
    """Every stage succeeds unless a test replaces it; Voxhelm is free by default."""
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = FREE
    settings.ARCHIVE_TRANSCRIPTION_API_KEY = "key"
    settings.ARCHIVE_ARTICLE_AUDIO_API_BASE = FREE
    settings.ARCHIVE_ARTICLE_AUDIO_API_KEY = "key"
    monkeypatch.setattr(
        services, "extract_metadata_from_url", lambda url, timeout: ExtractedMetadata(title="T")
    )
    monkeypatch.setattr(
        services,
        "generate_item_summaries",
        lambda item, timeout: GeneratedSummary("Short.", "Long.", ("tag",)),
    )
    monkeypatch.setattr(services, "archive_item_audio", archived)
    monkeypatch.setattr(services, "store_generated_article_audio", lambda item, timeout: None)
    monkeypatch.setattr(article_audio, "_best_effort_article_audio_source_text", lambda **k: "Text")


def archived(item, timeout):
    return ArchivedAudio(f"items/{item.pk}/audio/source.mp3", "audio/mpeg", 1000)


def failing(calls, error, failures, result):
    """A stage that raises ``error`` for the first ``failures`` calls."""

    def stage(*args, **kwargs):
        calls.append(1)
        if len(calls) <= failures:
            raise error
        return result(*args, **kwargs)

    return stage


def run_pass():
    enrich_pending_items(limit=10)


def run_due_passes(item, passes=1):
    """Let every scheduled retry come due, then run the worker."""
    for _ in range(passes):
        due = timezone.now() - timedelta(seconds=1)
        for field in (
            "enrichment_retry_at",
            "summary_retry_at",
            "media_archive_retry_at",
            "transcript_poll_at",
            "article_audio_poll_at",
        ):
            Item.objects.filter(**{f"{field}__isnull": False}).update(**{field: due})
        run_pass()
    item.refresh_from_db()


def capture(**fields):
    fields.setdefault("original_url", "https://example.com/page")
    return capture_item(Item(**fields))[0]


def podcast():
    return capture(audio_url="https://example.com/ep.mp3", kind=ItemKind.PODCAST_EPISODE)


def article():
    return capture(kind=ItemKind.ARTICLE, classification_rule="explicit_kind")


# Transcript after a late archive


@pytest.mark.parametrize("base", [FREE, PAID])
def test_media_archived_on_a_retry_is_transcribed(monkeypatch, settings, base):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = base
    monkeypatch.setattr(
        services,
        "archive_item_audio",
        failing([], MediaArchivalError("Video page download failed"), 1, archived),
    )
    transcribed = []
    monkeypatch.setattr(
        services,
        "generate_item_transcript",
        lambda item, timeout: transcribed.append(item.archived_audio_path) or "Spoken text",
    )
    item = capture(original_url="https://www.youtube.com/watch?v=demo123", kind=ItemKind.VIDEO)

    run_pass()
    item.refresh_from_db()
    assert (item.media_archive_status, item.transcript) == (Status.FAILED, "")

    run_due_passes(item)
    assert transcribed == [item.archived_audio_path]
    assert (item.transcript_status, item.transcript) == (Status.COMPLETE, "Spoken text")


@pytest.mark.parametrize("base", [FREE, PAID])
def test_large_audio_that_only_the_archive_can_supply_is_transcribed(monkeypatch, settings, base):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = base
    monkeypatch.setattr(
        services, "archive_item_audio", failing([], MediaArchivalError("HTTP 503"), 1, archived)
    )

    def transcribe(item, timeout):
        if not item.has_archived_audio:
            error = TranscriptionGenerationError("Media source exceeded 25 MiB")
            error.api_called = False
            raise error
        return "Spoken text"

    monkeypatch.setattr(services, "generate_item_transcript", transcribe)
    item = podcast()
    run_pass()
    run_due_passes(item)
    assert (item.transcript_status, item.transcript) == (Status.COMPLETE, "Spoken text")


@pytest.mark.parametrize("accepted", [False, True])
def test_late_archive_makes_no_second_attempt_at_a_paid_service(monkeypatch, settings, accepted):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = PAID
    monkeypatch.setattr(
        services, "archive_item_audio", failing([], MediaArchivalError("HTTP 503"), 1, archived)
    )
    calls: list[int] = []
    monkeypatch.setattr(
        services,
        "generate_item_transcript",
        failing(calls, TranscriptionGenerationError("HTTP 503"), 9, None),
    )
    item = podcast()
    run_pass()
    status = Status.COMPLETE if accepted else Status.FAILED
    Item.objects.filter(pk=item.pk).update(transcript_status=status)
    run_due_passes(item, passes=3)
    assert item.has_archived_audio
    assert len(calls) == 1
    assert (item.transcript_status, item.transcript_error) == (status, "HTTP 503")


def test_late_archive_keeps_a_transcript_entered_by_hand(monkeypatch):
    monkeypatch.setattr(
        services, "archive_item_audio", failing([], MediaArchivalError("HTTP 503"), 1, archived)
    )
    monkeypatch.setattr(
        services, "generate_item_transcript", failing([], AssertionError(), 9, None)
    )
    item = podcast()
    Item.objects.filter(pk=item.pk).update(transcript="By hand", transcript_status=Status.COMPLETE)
    run_pass()
    run_due_passes(item)
    assert item.has_archived_audio
    assert (item.transcript_status, item.transcript) == (Status.COMPLETE, "By hand")


# Transcript retries


def test_transcript_recovers_from_one_failure(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(
        services,
        "generate_item_transcript",
        failing(calls, TranscriptionGenerationError("HTTP 503"), 1, lambda **k: "Spoken text"),
    )
    item = podcast()
    before = timezone.now()
    run_pass()
    item.refresh_from_db()
    assert (item.transcript_status, item.transcript_error) == (Status.PENDING, "HTTP 503")
    assert item.transcript_poll_at >= before + timedelta(minutes=5)

    run_pass()  # not due yet
    assert len(calls) == 1

    run_due_passes(item)
    assert (item.transcript_status, item.transcript) == (Status.COMPLETE, "Spoken text")
    assert (item.transcript_error, item.transcript_retry_count) == ("", 0)


@pytest.mark.parametrize(
    "base,error,attempts",
    [
        (FREE, TranscriptionGenerationError("HTTP 503"), 4),
        # The service has already given up on its job.
        (FREE, TranscriptionJobFailed("Batch transcription job failed"), 1),
        (PAID, TranscriptionGenerationError("HTTP 503"), 1),
        ("https://voxhelm.example.ts.net.evil.example/v1", TranscriptionGenerationError("x"), 1),
    ],
)
def test_transcript_attempts_are_bounded(monkeypatch, settings, base, error, attempts):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = base
    calls: list[int] = []
    monkeypatch.setattr(services, "generate_item_transcript", failing(calls, error, 99, None))
    item = podcast()
    run_pass()
    run_due_passes(item, passes=6)
    assert len(calls) == attempts
    assert (item.transcript_status, item.transcript_error) == (Status.FAILED, str(error))


def test_failed_download_is_told_apart_from_a_failed_request(monkeypatch):
    item = Item(pk=1, original_url="https://example.com/ep.mp3", kind=ItemKind.PODCAST_EPISODE)
    monkeypatch.setattr(
        "archive.transcription_sources.open_remote_media",
        failing([], MediaArchivalError("refused"), 9, None),
    )
    with pytest.raises(TranscriptionGenerationError) as failure:
        generate_item_transcript(item)
    assert failure.value.api_called is False


def test_late_archive_keeps_a_scheduled_transcript_retry(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(
        services,
        "generate_item_transcript",
        failing(calls, TranscriptionGenerationError("HTTP 503"), 99, None),
    )
    monkeypatch.setattr(
        services, "archive_item_audio", failing([], MediaArchivalError("HTTP 503"), 1, archived)
    )
    item = podcast()
    run_pass()
    Item.objects.update(media_archive_retry_at=timezone.now())
    run_pass()
    item.refresh_from_db()
    assert item.has_archived_audio
    assert (len(calls), item.transcript_retry_count) == (1, 1)
    assert (item.transcript_status, item.transcript_error) == (Status.PENDING, "HTTP 503")


def test_scheduled_retries_stop_when_the_api_may_charge(monkeypatch, settings, voxhelm):
    calls: list[int] = []
    monkeypatch.setattr(
        services,
        "generate_item_transcript",
        failing(calls, TranscriptionGenerationError("HTTP 503"), 99, None),
    )
    log, script = voxhelm
    script[:] = ["HTTP 503"] * 9
    episode = podcast()
    page = capture(
        original_url="https://example.com/other",
        kind=ItemKind.ARTICLE,
        classification_rule="explicit_kind",
    )
    run_pass()
    settings.ARCHIVE_FREE_API_HOSTS = []
    run_due_passes(episode, passes=3)
    page.refresh_from_db()
    assert (len(calls), log) == (1, ["submit"])
    assert (episode.transcript_status, episode.transcript_error) == (
        Status.FAILED,
        services.RETRY_MAY_COST,
    )
    assert (page.article_audio_status, page.article_audio_error) == (
        Status.FAILED,
        services.RETRY_MAY_COST,
    )


def test_rows_failed_before_the_retry_fields_stay_untouched(monkeypatch):
    monkeypatch.setattr(
        services, "generate_item_transcript", failing([], AssertionError(), 9, None)
    )
    Item.objects.create(
        original_url="https://example.com/old",
        audio_url="https://example.com/old.mp3",
        kind=ItemKind.PODCAST_EPISODE,
        archived_audio_path="items/1/audio/old.mp3",
        enrichment_status=Status.FAILED,
        transcript_status=Status.FAILED,
        summary_status=Status.COMPLETE,
        article_audio_status=Status.FAILED,
    )
    assert work_queue.claim_pending_item() is None


# Metadata retries


@pytest.mark.parametrize("title", ["", "From the share sheet"])
def test_metadata_recovers_from_one_failure(monkeypatch, title):
    calls: list[int] = []
    monkeypatch.setattr(
        services,
        "extract_metadata_from_url",
        failing(
            calls,
            MetadataExtractionError("HTTP 503"),
            1,
            lambda url, timeout: ExtractedMetadata(
                title="Page title", audio_url="https://example.com/ep.mp3"
            ),
        ),
    )
    monkeypatch.setattr(services, "generate_item_transcript", lambda item, timeout: "Spoken text")
    item = capture(title=title)
    run_pass()
    item.refresh_from_db()
    assert item.enrichment_status == (Status.COMPLETE if title else Status.FAILED)
    assert item.enrichment_error == "HTTP 503"
    run_pass()  # not due yet
    assert len(calls) == 1

    run_due_passes(item)
    assert item.title == (title or "Page title")
    assert item.audio_url == "https://example.com/ep.mp3"
    assert (item.enrichment_status, item.enrichment_error) == (Status.COMPLETE, "")
    assert (item.enrichment_retry_count, item.enrichment_retry_at) == (0, None)
    assert (item.has_archived_audio, item.transcript) == (True, "Spoken text")


def test_metadata_retry_keeps_the_schedule_of_failed_archival(monkeypatch):
    monkeypatch.setattr(
        services,
        "extract_metadata_from_url",
        failing([], MetadataExtractionError("x"), 1, lambda *a, **k: ExtractedMetadata(title="T")),
    )
    monkeypatch.setattr(
        services, "archive_item_audio", failing([], MediaArchivalError("HTTP 503"), 99, None)
    )
    monkeypatch.setattr(services, "generate_item_transcript", lambda item, timeout: "Spoken text")
    item = podcast()
    run_pass()
    item.refresh_from_db()
    due = item.media_archive_retry_at
    Item.objects.update(enrichment_retry_at=timezone.now())
    run_pass()
    item.refresh_from_db()
    assert (item.enrichment_status, item.media_archive_status) == (Status.COMPLETE, Status.FAILED)
    assert (item.media_archive_retry_count, item.media_archive_retry_at) == (1, due)


def test_metadata_retry_does_not_extend_a_retry_of_archival_due_with_it(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(
        services,
        "extract_metadata_from_url",
        failing([], MetadataExtractionError("x"), 1, lambda *a, **k: ExtractedMetadata(title="T")),
    )
    monkeypatch.setattr(
        services, "archive_item_audio", failing(calls, MediaArchivalError("HTTP 503"), 99, None)
    )
    monkeypatch.setattr(services, "generate_item_transcript", lambda item, timeout: "Spoken text")
    item = podcast()
    run_pass()
    run_due_passes(item)
    assert item.enrichment_error == ""
    assert (len(calls), item.media_archive_retry_count) == (2, 2)
    run_due_passes(item, passes=5)
    assert len(calls) == 4


@pytest.mark.parametrize("title", ["", "From the share sheet"])
def test_metadata_attempts_are_bounded(monkeypatch, title):
    calls: list[int] = []
    monkeypatch.setattr(
        services,
        "extract_metadata_from_url",
        failing(calls, MetadataExtractionError("HTTP 404"), 99, None),
    )
    item = capture(title=title)
    run_pass()
    run_due_passes(item, passes=6)
    assert len(calls) == 4
    assert item.enrichment_status == (Status.COMPLETE if title else Status.FAILED)
    assert item.enrichment_error == "HTTP 404"
    assert work_queue.claim_pending_item() is None


# Article audio


@pytest.fixture
def voxhelm(monkeypatch):
    """A scripted job API: each entry is a job state or an error message."""
    log: list[str] = []
    script: list[str] = []

    def answer(call, job_id):
        log.append(call)
        state = script.pop(0) if script else "succeeded"
        if state not in {"queued", "running", "succeeded", "failed"}:
            raise ArticleAudioGenerationError(state)
        path = "/v1/jobs/audio.mp3" if state == "succeeded" else ""
        return ArticleAudioJobUpdate(job_id, state, path, "failed" if state == "failed" else "")

    monkeypatch.setattr(
        article_audio,
        "_submit_synthesis_job",
        lambda *a, **k: answer("submit", f"job-{log.count('submit') + 1}"),
    )
    monkeypatch.setattr(
        article_audio,
        "_poll_synthesis_job",
        lambda job_id, **k: answer(f"poll {job_id}", job_id),
    )
    return log, script


@pytest.mark.parametrize("base", [FREE, PAID])
def test_article_audio_survives_a_failed_poll(voxhelm, settings, base):
    settings.ARCHIVE_ARTICLE_AUDIO_API_BASE = base
    log, script = voxhelm
    script[:] = ["queued", "HTTP 502", "running", "succeeded"]
    item = article()
    run_pass()
    run_due_passes(item)
    assert (item.article_audio_status, item.article_audio_error) == (Status.PENDING, "HTTP 502")
    run_due_passes(item, passes=2)
    assert log == ["submit", "poll job-1", "poll job-1", "poll job-1"]
    assert (item.article_audio_status, item.article_audio_error) == (Status.COMPLETE, "")
    assert item.article_audio_retry_count == 0


@pytest.mark.parametrize("base,submissions", [(FREE, 4), (PAID, 1)])
def test_article_audio_submissions_are_bounded(voxhelm, settings, base, submissions):
    settings.ARCHIVE_ARTICLE_AUDIO_API_BASE = base
    log, script = voxhelm
    script[:] = ["HTTP 503"] * 9
    item = article()
    run_pass()
    run_due_passes(item, passes=6)
    assert log == ["submit"] * submissions
    assert (item.article_audio_status, item.article_audio_error) == (Status.FAILED, "HTTP 503")


def test_article_audio_polls_are_bounded(voxhelm):
    log, script = voxhelm
    script[:] = ["queued", *["HTTP 502"] * 9]
    item = article()
    run_pass()
    run_due_passes(item, passes=6)
    assert log == ["submit", *["poll job-1"] * 4]
    assert (item.article_audio_status, item.article_audio_job_id) == (Status.FAILED, "")


@pytest.fixture
def job(monkeypatch):
    """The one open speech job: Voxhelm returns it for every request with the same text."""
    job = {"id": "job-1", "state": "queued", "requests": []}

    def answer(request, **kwargs):
        job["requests"].append(request.get_method())
        return {**job, "result": {"artifacts": {"mp3": "/v1/jobs/audio.mp3"}}}

    monkeypatch.setattr(article_audio, "_request_json", answer)
    return job


def hours_ago(hours):
    return (timezone.now() - timedelta(hours=hours)).isoformat()


@pytest.mark.parametrize("state", ["queued", "running"])
def test_article_audio_job_that_never_ends_fails_visibly(job, state):
    job["created_at"] = hours_ago(0)
    item = article()
    run_pass()
    job.update(state=state, created_at=hours_ago(23.9))
    run_due_passes(item)
    assert (item.article_audio_status, item.article_audio_error) == (Status.PENDING, "")

    job["created_at"] = hours_ago(24.1)
    run_due_passes(item, passes=3)
    assert job["requests"] == ["POST", "GET", "GET"]
    assert item.article_audio_status == Status.FAILED
    assert item.article_audio_error == (
        f"Article audio job job-1 did not finish within 86400 s and is still {state} in Voxhelm"
    )
    assert (item.article_audio_job_id, item.article_audio_poll_at) == ("", None)
    assert work_queue.given_up_steps(item) == ["article_audio"]


def test_article_audio_given_up_is_completed_by_a_restart_once_the_job_has_ended(job):
    job["created_at"] = hours_ago(25)
    item = article()
    run_pass()
    item.refresh_from_db()
    assert item.article_audio_status == Status.FAILED

    # Still open in Voxhelm: the restart gets the same job and says so at once.
    work_queue.request_item_reprocess(item)
    run_due_passes(item, passes=2)
    assert job["requests"] == ["POST", "POST"]
    assert item.article_audio_error.startswith("Article audio job job-1 did not finish")

    job["state"] = "succeeded"
    work_queue.request_item_reprocess(item)
    run_due_passes(item)
    assert (item.article_audio_status, item.article_audio_error) == (Status.COMPLETE, "")
    assert item.article_audio_artifact_path == "/v1/jobs/audio.mp3"


@pytest.mark.parametrize("created_at", [None, "", 5, "soon", "2026-02-31T00:00:00Z", "2026-02-01"])
def test_article_audio_job_without_a_usable_creation_time_is_kept(job, created_at):
    job["created_at"] = created_at
    item = article()
    run_pass()
    run_due_passes(item, passes=2)
    assert job["requests"] == ["POST", "GET", "GET"]
    assert (item.article_audio_status, item.article_audio_job_id) == (Status.PENDING, "job-1")


@pytest.mark.parametrize("tool", ["admin", "command"])
@pytest.mark.parametrize("legacy", [False, True])
def test_failed_article_audio_can_be_started_again(voxhelm, tool, legacy):
    log, script = voxhelm
    script[:] = ["queued", "failed", "queued"]
    item = article()
    run_pass()
    run_due_passes(item, passes=3)
    assert log == ["submit", "poll job-1"]
    assert (item.article_audio_status, item.article_audio_error) == (Status.FAILED, "failed")
    if legacy:
        Item.objects.filter(pk=item.pk).update(article_audio_job_id="job-1")

    if tool == "admin":
        work_queue.request_item_reprocess(item)
    else:
        call_command(
            "reprocess_items", "--ids", str(item.pk), "--only", "article_audio", stdout=StringIO()
        )
    run_pass()
    run_due_passes(item)
    assert log[2:] == ["submit", "poll job-2"]
    assert item.article_audio_status == Status.COMPLETE


def test_reprocessing_forgets_a_dead_job_while_the_kind_is_provisional(voxhelm, monkeypatch):
    log, _script = voxhelm
    monkeypatch.setattr(
        services,
        "extract_metadata_from_url",
        lambda url, timeout: ExtractedMetadata(title="T", kind_hint="article"),
    )
    item = capture()
    Item.objects.filter(pk=item.pk).update(
        kind=ItemKind.ARTICLE,
        classification_rule="metadata_article",
        article_audio_status=Status.FAILED,
        article_audio_job_id="job-dead",
    )
    work_queue.request_item_reprocess(item)
    assert item.kind == ItemKind.LINK
    run_pass()
    item.refresh_from_db()
    assert item.kind == ItemKind.ARTICLE
    assert log == ["submit"]


def test_metadata_retry_keeps_the_error_of_waiting_article_audio(voxhelm, monkeypatch):
    log, script = voxhelm
    script[:] = ["HTTP 503"]
    monkeypatch.setattr(
        services,
        "extract_metadata_from_url",
        failing([], MetadataExtractionError("x"), 1, lambda *a, **k: ExtractedMetadata(title="T")),
    )
    item = article()
    run_pass()
    Item.objects.update(enrichment_retry_at=timezone.now())
    run_pass()
    item.refresh_from_db()
    assert (item.enrichment_error, log) == ("", ["submit"])
    assert (item.article_audio_status, item.article_audio_error) == (Status.PENDING, "HTTP 503")


def test_metadata_retry_keeps_the_error_of_failed_article_audio(voxhelm, monkeypatch, settings):
    settings.ARCHIVE_ARTICLE_AUDIO_API_BASE = PAID
    log, script = voxhelm
    script[:] = ["HTTP 503"]
    monkeypatch.setattr(
        services,
        "extract_metadata_from_url",
        failing([], MetadataExtractionError("x"), 1, lambda *a, **k: ExtractedMetadata(title="T")),
    )
    item = article()
    run_pass()
    run_due_passes(item, passes=2)
    assert item.enrichment_error == ""
    assert log == ["submit"]
    assert (item.article_audio_status, item.article_audio_error) == (Status.FAILED, "HTTP 503")


# Summary refresh from a late transcript


@pytest.fixture
def late_transcript(monkeypatch):
    """The first summary is written without the transcript; ``refresh`` scripts later calls."""
    refresh: list[int] = []

    def start(item, failures):
        written = failing(
            refresh,
            SummaryGenerationError("HTTP 503"),
            failures,
            lambda item, timeout: GeneratedSummary("With transcript.", "Long.", ("tag",)),
        )
        monkeypatch.setattr(
            services,
            "generate_item_summaries",
            lambda item, timeout: (
                written(item, timeout)
                if item.transcript
                else GeneratedSummary("Without transcript.", "Long.", ("tag",))
            ),
        )
        monkeypatch.setattr(
            services,
            "generate_item_transcript",
            failing([], TranscriptionGenerationError("busy"), 1, lambda **k: "Spoken text"),
        )
        run_pass()
        item.refresh_from_db()
        assert (item.summary_status, item.short_summary) == (
            Status.COMPLETE,
            "Without transcript.",
        )
        Item.objects.filter(pk=item.pk).update(transcript_poll_at=timezone.now())
        run_pass()
        item.refresh_from_db()
        assert item.transcript == "Spoken text"
        return refresh

    return start


def test_summary_refresh_recovers_from_one_failure(late_transcript):
    before = timezone.now()
    item = podcast()
    refresh = late_transcript(item, failures=1)
    assert (item.summary_status, item.summary_error) == (Status.FAILED, "HTTP 503")
    assert (item.short_summary, item.summary_retry_count) == ("Without transcript.", 1)
    assert item.summary_retry_at >= before + timedelta(minutes=5)

    run_pass()  # not due yet
    assert len(refresh) == 1

    run_due_passes(item)
    assert (item.summary_status, item.short_summary) == (Status.COMPLETE, "With transcript.")
    assert (item.summary_error, item.summary_retry_count, item.summary_retry_at) == ("", 0, None)
    run_due_passes(item, passes=2)
    assert len(refresh) == 2


def test_summary_refresh_attempts_are_bounded_and_keep_the_old_text(late_transcript):
    item = podcast()
    refresh = late_transcript(item, failures=99)
    waits = []
    for _ in range(3):
        assert item.summary_status == Status.FAILED
        waits.append(round((item.summary_retry_at - timezone.now()).total_seconds() / 60))
        run_due_passes(item)
    assert waits == [5, 30, 120]
    run_due_passes(item, passes=3)
    assert len(refresh) == 4
    assert (item.summary_status, item.summary_error) == (Status.COMPLETE, "HTTP 503")
    assert (item.short_summary, item.summary_retry_at) == ("Without transcript.", None)
    assert work_queue.claim_pending_item() is None


def test_rows_settled_after_a_failed_refresh_stay_untouched():
    """Refreshes that failed in older releases are not made up for."""
    Item.objects.create(
        original_url="https://example.com/old",
        kind=ItemKind.PODCAST_EPISODE,
        transcript="Spoken text",
        transcript_generated=True,
        short_summary="Without transcript.",
        long_summary="Long.",
        tags="tag",
        short_summary_generated=True,
        long_summary_generated=True,
        tags_generated=True,
        summary_error="HTTP 503",
        enrichment_status=Status.COMPLETE,
        summary_status=Status.COMPLETE,
        transcript_status=Status.COMPLETE,
        media_archive_status=Status.COMPLETE,
        article_audio_status=Status.COMPLETE,
    )
    assert work_queue.claim_pending_item() is None


def test_reprocessing_keeps_a_summary_refresh_that_waits_for_its_retry(late_transcript):
    item = podcast()
    refresh = late_transcript(item, failures=1)
    work_queue.request_item_reprocess(item)
    run_pass()
    item.refresh_from_db()
    assert (item.summary_status, item.short_summary) == (Status.COMPLETE, "With transcript.")

    work_queue.request_item_reprocess(item)
    run_pass()
    assert len(refresh) == 2


@pytest.mark.parametrize("failures,retries", [(2, 2), (99, 3)])
def test_article_audio_waits_for_the_summary_refresh_and_is_made_once(
    voxhelm, late_transcript, failures, retries
):
    log, script = voxhelm
    script[:] = ["HTTP 503"]
    item = capture(
        kind=ItemKind.ARTICLE,
        classification_rule="explicit_kind",
        audio_url="https://example.com/ep.mp3",
    )
    late_transcript(item, failures)
    assert log == ["submit"]  # with the first summary, and failed
    for _ in range(retries):
        assert (item.summary_status, log) == (Status.FAILED, ["submit"])
        run_due_passes(item)
    assert item.summary_status == Status.COMPLETE
    run_due_passes(item, passes=3)
    assert log == ["submit", "submit"]
    assert item.article_audio_status == Status.COMPLETE


@pytest.mark.parametrize("failures", [1, 99])
def test_summary_refresh_makes_no_new_article_audio(voxhelm, late_transcript, failures):
    log, _script = voxhelm
    item = capture(
        kind=ItemKind.ARTICLE,
        classification_rule="explicit_kind",
        audio_url="https://example.com/ep.mp3",
    )
    late_transcript(item, failures)
    path = item.article_audio_artifact_path
    assert path
    run_due_passes(item, passes=5)
    assert (log, item.article_audio_artifact_path) == (["submit"], path)
    assert (item.summary_status, item.article_audio_status) == (Status.COMPLETE, Status.COMPLETE)


# Long links


def test_long_shared_link_is_captured(client, settings):
    settings.ARCHIVE_API_TOKEN = "token"
    url = "https://example.com/article?utm_campaign=" + "x" * 1000
    response = client.post(
        "/api/items/",
        json.dumps({"url": url}),
        content_type="application/json",
        headers={"Authorization": "Bearer token"},
    )
    assert response.status_code == 201
    assert Item.objects.get().original_url == url


# Text pages under media URLs


@pytest.mark.parametrize(
    "content_type,stored_type",
    [
        ("text/html; charset=utf-8", None),
        ("text/plain", None),
        ("application/xhtml+xml", None),
        ("application/json", None),
        ("audio/mpeg", "audio/mpeg"),
        ("application/octet-stream", "application/octet-stream"),
        # Missing and malformed headers say nothing about the body.
        (None, "application/octet-stream"),
        ("mp3", "application/octet-stream"),
    ],
)
def test_text_page_is_not_archived_as_audio(
    synthetic_public_response,  # noqa: F811
    content_type,
    stored_type,
):
    synthetic_public_response({"content_type": content_type})
    if stored_type is None:
        item = Item.objects.create(
            original_url="https://example.test/ep",
            audio_url="https://example.test/ep.mp3",
            kind=ItemKind.PODCAST_EPISODE,
        )
        with pytest.raises(MediaArchivalError, match="text page instead of media"):
            archive_item_audio(item)
    else:
        request = Request("https://example.test/ep.mp3")
        with media_archival.open_remote_media(request, timeout=30, max_bytes=1000) as response:
            assert response.headers.get_content_type() == stored_type


# Storage requests under the write lock


HANGING_STORAGE_SCRIPT = """
import socket
import django
django.setup()
from botocore.config import Config
from django.conf import settings
from django.core.files.storage import storages
from django.core.management import call_command
from archive.media_storage import delete_unreferenced_archive_media_paths

call_command("migrate", verbosity=0)
silent = socket.create_server(("127.0.0.1", PORT))  # accepts, never answers
locked, normal = storages["archive_media_locked"], storages["archive_media"]
assert (locked.bucket_name, locked.endpoint_url) == (normal.bucket_name, normal.endpoint_url)
assert locked.client_config.s3 == normal.client_config.s3 == {"addressing_style": "path"}
assert normal.client_config.read_timeout == 60
# One request must end before writers waiting for the lock give up. The configured limits
# prove that without the clock; the request itself then runs with a shorter one.
limits = locked.client_config
busy_timeout = settings.DATABASES["default"]["OPTIONS"]["timeout"]
assert limits.connect_timeout + limits.read_timeout < busy_timeout, limits
locked.client_config = limits.merge(Config(read_timeout=0.3))
try:
    delete_unreferenced_archive_media_paths(("items/1/audio/x.mp3",), owns_reservation=True)
except Exception as exc:
    assert "Timeout" in type(exc).__name__, repr(exc)
else:
    raise AssertionError("the storage never answered")
# A single attempt: every retry would have opened another connection.
silent.setblocking(False)
connections = 0
while True:
    try:
        silent.accept()
    except BlockingIOError:
        break
    connections += 1
assert connections == 1, connections
"""


def test_hanging_storage_releases_the_write_lock_within_the_busy_timeout(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    result = subprocess.run(
        [sys.executable, "-c", HANGING_STORAGE_SCRIPT.replace("PORT", str(port))],
        cwd=Path(__file__).resolve().parents[1] / "src" / "django",
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings.base",
            "DJANGO_DB_PATH": str(tmp_path / "db.sqlite3"),
            "ARCHIVE_MEDIA_STORAGE_BACKEND": "storages.backends.s3.S3Storage",
            "ARCHIVE_MEDIA_STORAGE_BUCKET_NAME": "bucket",
            "ARCHIVE_MEDIA_STORAGE_ENDPOINT_URL": f"http://127.0.0.1:{port}",
            "ARCHIVE_MEDIA_STORAGE_ACCESS_KEY_ID": "synthetic",
            "ARCHIVE_MEDIA_STORAGE_SECRET_ACCESS_KEY": "synthetic",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
