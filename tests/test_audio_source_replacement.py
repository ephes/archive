"""An exchanged audio source: the generated transcript and summaries follow the new audio."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from worker_pass import enrich_pending_items

from archive import services, summaries, work_queue
from archive.media_archival import ArchivedAudio, MediaArchivalError, archive_media_source
from archive.metadata import ExtractedMediaCandidate, ExtractedMetadata
from archive.models import EnrichmentStatus as Status
from archive.models import Item, ItemKind
from archive.summaries import GeneratedSummary
from archive.transcription_api import TranscriptionJobFailed
from archive.transcription_sources import TranscriptionGenerationError
from archive.transcriptions import (
    BatchTranscriptionJob,
    TranscriptionPending,
    transcription_job_ref,
)

pytestmark = pytest.mark.django_db(transaction=True)

FREE = "http://voxhelm.example.ts.net:8787/v1"
PAID = "https://api.openai.com/v1"
NOTE = "earlier audio source"
OLD = "Old transcript\n\nin two paragraphs"


class Pipeline:
    """Records the calls of the steps; ``transcripts`` scripts the transcription results."""

    def __init__(self):
        self.transcripts = ["New transcript"]
        self.archive_error = None
        self.transcribed = 0
        self.jobs = []
        self.summarized = []
        self.spoken = 0

    def archive(self, item, timeout):
        if self.archive_error:
            raise self.archive_error
        return ArchivedAudio(f"items/{item.pk}/audio/new.mp3", "audio/mpeg", 1000)

    def transcribe(self, item, timeout, batch_job=None):
        self.transcribed += 1
        self.jobs.append(batch_job and batch_job.job_id)
        result = self.transcripts.pop(0) if len(self.transcripts) > 1 else self.transcripts[0]
        if result == "pending":
            job = BatchTranscriptionJob("job-1", transcription_job_ref(item))
            raise TranscriptionPending(job, state="running")
        if isinstance(result, Exception):
            raise result
        return result

    def summarize(self, item, timeout):
        self.summarized.append(item.transcript)
        return GeneratedSummary("New short", "New long", ("new",))

    def speak(self, item, timeout):
        self.spoken += 1
        raise AssertionError("no new article audio")


@pytest.fixture
def pipeline(monkeypatch, settings):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = FREE
    settings.ARCHIVE_TRANSCRIPTION_API_KEY = "key"
    steps = Pipeline()
    monkeypatch.setattr(services, "archive_item_audio", steps.archive)
    monkeypatch.setattr(services, "generate_item_transcript", steps.transcribe)
    monkeypatch.setattr(services, "generate_item_summaries", steps.summarize)
    monkeypatch.setattr(services, "generate_item_article_audio", steps.speak)
    return steps


def finished_episode(**fields):
    values = {
        "original_url": "https://example.com/episode",
        "audio_url": "https://example.com/wrong.mp3",
        "kind": ItemKind.PODCAST_EPISODE,
        "title": "Episode",
        "archived_audio_path": "items/1/audio/old.mp3",
        "archived_audio_content_type": "audio/mpeg",
        "archived_audio_size_bytes": 10,
        "transcript": OLD,
        "transcript_generated": True,
        "short_summary": "Old short",
        "long_summary": "Old long",
        "tags": "old\ntags",
        "short_summary_generated": True,
        "long_summary_generated": True,
        "tags_generated": True,
        "enrichment_status": Status.COMPLETE,
        "media_archive_status": Status.COMPLETE,
        "transcript_status": Status.COMPLETE,
        "summary_status": Status.COMPLETE,
        "article_audio_status": Status.COMPLETE,
    }
    return Item.objects.create(**{**values, **fields})


@pytest.fixture
def edit(client, editor_user):
    client.force_login(editor_user)

    def save(item, **changes):
        url = reverse("admin:archive_item_change", args=[item.pk])
        form = client.get(url).context["adminform"].form
        data = {name: form[name].value() for name in form.fields}
        # Like a browser, which submits line breaks in text areas as CRLF.
        data = {
            name: value.replace("\n", "\r\n") if isinstance(value, str) else value
            for name, value in data.items()
            if value is not None
        }
        assert client.post(url, {**data, **changes}).status_code == 302
        item.refresh_from_db()

    return save


def run_worker(item, passes=1):
    for _ in range(passes):
        for field in ("transcript_poll_at", "media_archive_retry_at", "summary_retry_at"):
            Item.objects.filter(**{f"{field}__isnull": False}).update(**{field: timezone.now()})
        enrich_pending_items(limit=10)
    item.refresh_from_db()


def test_new_source_renews_the_generated_transcript_and_summaries(pipeline, edit, client):
    item = finished_episode()
    edit(item, audio_url="https://example.com/right.mp3")

    # Until the worker is done, the item shows the old text and says so.
    assert (item.transcript, item.transcript_outdated) == (OLD, True)
    assert item.media_archive_status == Status.PENDING
    assert NOTE in client.get(item.get_absolute_url()).content.decode()

    run_worker(item)
    assert item.archived_audio_path.endswith("new.mp3")
    assert (item.transcript, item.transcript_generated) == ("New transcript", True)
    assert (item.transcript_status, item.transcript_outdated) == (Status.COMPLETE, False)
    assert (item.short_summary, item.long_summary, item.tags) == ("New short", "New long", "new")
    assert NOTE not in client.get(item.get_absolute_url()).content.decode()

    run_worker(item, passes=2)
    assert (pipeline.transcribed, pipeline.summarized) == (1, ["New transcript"])


def test_text_entered_by_hand_stays(pipeline, edit):
    item = finished_episode(
        transcript="Typed transcript", transcript_generated=False, short_summary_generated=False
    )
    edit(item, audio_url="https://example.com/right.mp3")
    run_worker(item, passes=2)
    assert item.archived_audio_path.endswith("new.mp3")
    assert (item.transcript, item.transcript_outdated) == ("Typed transcript", False)
    assert (item.short_summary, item.long_summary) == ("Old short", "Old long")
    assert (pipeline.transcribed, pipeline.summarized) == (0, [])


def test_summary_entered_by_hand_survives_the_new_transcript(pipeline, edit):
    item = finished_episode(short_summary="Typed short", short_summary_generated=False)
    edit(item, audio_url="https://example.com/right.mp3")
    run_worker(item)
    assert item.transcript == "New transcript"
    assert (item.short_summary, item.long_summary) == ("Typed short", "New long")


@pytest.mark.parametrize("when", ["with the source", "afterwards"])
def test_transcript_typed_in_during_the_exchange_wins(pipeline, edit, when):
    item = finished_episode()
    source = {"audio_url": "https://example.com/right.mp3"}
    if when == "with the source":
        edit(item, **source, transcript="Typed transcript")
    else:
        edit(item, **source)
        edit(item, transcript="Typed transcript")
    run_worker(item, passes=2)
    assert (item.transcript, item.transcript_generated) == ("Typed transcript", False)
    assert (item.transcript_status, item.transcript_outdated) == (Status.COMPLETE, False)
    assert pipeline.transcribed == 0


@pytest.mark.parametrize(
    "error,attempts",
    [(TranscriptionGenerationError("busy"), 4), (TranscriptionJobFailed("broken audio"), 1)],
)
def test_failed_transcription_keeps_the_old_text_marked(pipeline, edit, client, error, attempts):
    item = finished_episode()
    pipeline.transcripts = [error]
    edit(item, audio_url="https://example.com/right.mp3")
    run_worker(item, passes=6)
    assert pipeline.transcribed == attempts
    assert (item.transcript, item.transcript_outdated) == (OLD, True)
    assert (item.transcript_status, item.transcript_error) == (Status.FAILED, str(error))
    assert item.short_summary == "Old short"
    assert pipeline.summarized == []
    assert NOTE in client.get(item.get_absolute_url()).content.decode()


@pytest.mark.parametrize("tool", ["admin", "command"])
def test_reprocessing_keeps_the_old_text_until_the_new_one_arrives(
    pipeline, edit, monkeypatch, tool
):
    monkeypatch.setattr(
        services, "extract_metadata_from_url", lambda url, timeout: ExtractedMetadata(title="T")
    )
    item = finished_episode()
    pipeline.transcripts = [TranscriptionJobFailed("broken audio"), "New transcript"]
    edit(item, audio_url="https://example.com/right.mp3")
    run_worker(item)
    assert item.transcript_status == Status.FAILED

    if tool == "admin":
        work_queue.request_item_reprocess(item)
    else:
        out = StringIO()
        call_command("reprocess_items", "--ids", str(item.pk), "--only", "transcript", stdout=out)
        assert "cleared" not in out.getvalue()
    item.refresh_from_db()
    assert (item.transcript, item.transcript_generated) == (OLD, True)
    assert (item.transcript_status, item.transcript_outdated) == (Status.PENDING, True)

    run_worker(item)
    assert (item.transcript, item.transcript_outdated) == ("New transcript", False)
    assert item.short_summary == "New short"


def test_running_batch_job_keeps_the_old_text_marked(pipeline, edit):
    item = finished_episode()
    pipeline.transcripts = ["pending", "New transcript"]
    edit(item, audio_url="https://example.com/right.mp3")
    run_worker(item)
    assert (item.transcript, item.transcript_job_id) == (OLD, "job-1")
    assert (item.transcript_status, item.transcript_outdated) == (Status.PENDING, True)
    assert pipeline.summarized == []
    run_worker(item)
    assert (item.transcript, item.transcript_outdated) == ("New transcript", False)


def test_source_that_only_the_archive_can_supply(pipeline, edit):
    """A YouTube page is transcribed from its archived audio, here archived at the second try."""
    item = finished_episode(
        original_url="https://www.youtube.com/watch?v=oldvideo01",
        audio_url="",
        kind=ItemKind.VIDEO,
    )
    pipeline.archive_error = MediaArchivalError("HTTP 503")
    edit(item, original_url="https://www.youtube.com/watch?v=newvideo02")
    run_worker(item)
    assert (item.transcript, item.transcript_outdated) == (OLD, True)
    assert pipeline.transcribed == 0
    pipeline.archive_error = None
    run_worker(item)
    assert (item.transcript, item.transcript_outdated) == ("New transcript", False)
    assert item.short_summary == "New short"


def test_other_media_does_not_stand_in_for_audio_that_is_not_archived_yet(pipeline, edit):
    item = finished_episode(media_url="https://example.com/trailer.mp4")
    pipeline.archive_error = MediaArchivalError("HTTP 503")
    edit(item, audio_url="https://example.com/right.opus")
    run_worker(item)
    assert (item.transcript, item.transcript_outdated, pipeline.transcribed) == (OLD, True, 0)
    args = ("--ids", str(item.pk), "--only", "transcript", "--regenerate")
    call_command("reprocess_items", *args, stdout=StringIO())
    run_worker(item)
    assert (item.transcript, item.transcript_outdated, pipeline.transcribed) == (OLD, True, 0)
    pipeline.archive_error = None
    run_worker(item)
    assert (item.transcript, item.transcript_outdated) == ("New transcript", False)


def test_source_removed_first_and_replaced_later(pipeline, edit):
    item = finished_episode()
    edit(item, audio_url="")
    run_worker(item)
    assert (item.transcript, item.transcript_outdated) == (OLD, True)
    edit(item, audio_url="https://example.com/right.mp3")
    run_worker(item)
    assert (item.transcript, item.transcript_outdated) == ("New transcript", False)


@pytest.mark.parametrize(
    "changes",
    [
        {"notes": "Edited"},
        {"media_url": "https://example.com/other.mp4"},
        {"kind": ItemKind.ARTICLE},
    ],
)
def test_edit_that_keeps_the_audio_keeps_the_transcript(pipeline, edit, changes):
    item = finished_episode()
    edit(item, **changes)
    assert (item.transcript, item.transcript_outdated) == (OLD, False)
    assert (item.transcript_generated, item.tags_generated) == (True, True)
    assert item.transcript_status == Status.COMPLETE


def test_service_that_may_charge_is_not_asked(pipeline, edit, settings):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = PAID
    item = finished_episode()
    edit(item, audio_url="https://example.com/right.mp3")
    run_worker(item, passes=3)
    assert item.archived_audio_path.endswith("new.mp3")
    assert (item.transcript, item.transcript_outdated) == (OLD, True)
    assert item.transcript_status == Status.FAILED
    assert "may cost" in item.transcript_error
    assert item.transcript_retry_count == 0  # nothing was sent
    call_command("reprocess_items", "--ids", str(item.pk), "--only", "transcript")
    run_worker(item)
    assert (item.transcript_status, item.transcript_outdated) == (Status.FAILED, True)
    assert (pipeline.transcribed, pipeline.summarized) == (0, [])


def test_renewed_summary_makes_no_new_article_audio(pipeline, edit):
    item = finished_episode(
        kind=ItemKind.ARTICLE,
        classification_rule="operator_override",
        article_audio_generated=True,
        article_audio_artifact_path="/v1/jobs/old/artifacts/audio.mp3",
    )
    edit(item, audio_url="https://example.com/right.mp3")
    run_worker(item, passes=2)
    assert item.short_summary == "New short"
    assert item.article_audio_artifact_path == "/v1/jobs/old/artifacts/audio.mp3"
    assert pipeline.spoken == 0


def shared_audio_link(**fields):
    """Archived and transcribed from the shared link while its metadata still failed."""
    return finished_episode(
        original_url="https://example.com/shared.mp3",
        audio_url="",
        enrichment_status=Status.FAILED,
        enrichment_retry_count=1,
        enrichment_retry_at=timezone.now(),
        **fields,
    )


def find_metadata(monkeypatch, **found):
    metadata = ExtractedMetadata(title="Episode", **found)
    monkeypatch.setattr(services, "extract_metadata_from_url", lambda url, timeout: metadata)


@pytest.mark.parametrize(
    "transcript",
    [
        {},
        {
            "transcript": "",
            "transcript_generated": False,
            "transcript_status": Status.PENDING,
            "transcript_job_id": "job-1",
            "transcript_poll_at": timezone.now(),
        },
    ],
    ids=["transcribed", "job running"],
)
def test_audio_address_found_late_does_not_join_other_archived_audio(
    pipeline, monkeypatch, transcript
):
    other = "https://example.com/other.mp3"
    item = shared_audio_link(**transcript)
    if transcript:
        ref = transcription_job_ref(item)
        Item.objects.filter(pk=item.pk).update(transcript_job_ref=ref)
    find_metadata(
        monkeypatch,
        audio_url=other,
        media_url=other,
        media_candidates=(
            ExtractedMediaCandidate(other, "audio", "html_audio"),
            ExtractedMediaCandidate("https://example.com/second.mp3", "audio", "html_audio"),
        ),
    )
    run_worker(item, passes=2)
    assert (item.enrichment_status, item.title) == (Status.COMPLETE, "Episode")
    assert item.archived_audio_path == "items/1/audio/old.mp3"
    assert (item.audio_url, item.media_url) == ("", "")
    assert archive_media_source(item) == ("https://example.com/shared.mp3", None)
    # A running job is polled, not submitted again.
    assert pipeline.jobs == (["job-1"] if transcript else [])


def test_transcript_made_before_the_audio_address_was_found_is_renewed(pipeline, monkeypatch):
    """Archival had failed, so only the transcript belongs to the shared link."""
    item = shared_audio_link(
        archived_audio_path="",
        archived_audio_content_type="",
        archived_audio_size_bytes=0,
        media_archive_status=Status.FAILED,
        media_archive_retry_count=1,
        media_archive_retry_at=timezone.now(),
    )
    find_metadata(monkeypatch, audio_url="https://example.com/right.mp3")
    run_worker(item)
    assert item.archived_audio_path.endswith("new.mp3")
    assert (item.transcript, item.transcript_outdated) == ("New transcript", False)


@pytest.mark.parametrize(
    "original_url,found",
    [
        ("https://example.com/shared.mp3", {"audio_url": "https://example.com/shared.mp3"}),
        # The page names the same video by its embed address.
        (
            "https://www.youtube.com/watch?v=samevideo1",
            {"media_url": "https://www.youtube.com/embed/samevideo1"},
        ),
    ],
)
def test_late_metadata_without_other_audio_keeps_the_archive(
    pipeline, monkeypatch, original_url, found
):
    item = shared_audio_link()
    Item.objects.filter(pk=item.pk).update(original_url=original_url)
    find_metadata(monkeypatch, **found)
    run_worker(item, passes=2)
    assert item.enrichment_status == Status.COMPLETE
    assert item.archived_audio_path == "items/1/audio/old.mp3"
    assert (item.transcript, item.transcript_outdated, pipeline.transcribed) == (OLD, False, 0)
    assert item.audio_url == found.get("audio_url", "")


def test_items_exchanged_before_this_release_stay_untouched(pipeline):
    finished_episode(archived_audio_path="items/1/audio/new.mp3")
    assert work_queue.claim_pending_item() is None


def test_missing_summary_is_not_written_from_the_outdated_transcript():
    item = Item(title="Episode", transcript="Old transcript", transcript_generated=True)
    source = summaries.SummarySource()
    assert "Old transcript" in summaries._build_summary_prompt(item, source)
    item.transcript_outdated = True
    assert "Old transcript" not in summaries._build_summary_prompt(item, source)
