import json
from datetime import timedelta
from xml.etree import ElementTree

import pytest
from django.utils import timezone
from test_attempt_ownership import idle_item

from archive import item_api, services, work_queue
from archive.article_audio import ArticleAudioJobUpdate
from archive.models import EnrichmentStatus as Status
from archive.models import Item, ItemKind, ProcessingEvent
from archive.summaries import GeneratedSummary

pytestmark = pytest.mark.django_db(transaction=True)
HEADERS = {"Authorization": "Bearer test-api-token"}
FREE = "http://voxhelm.example.ts.net:8787/v1"
PAID = "https://api.openai.com/v1"
STAGE_CALLS = {
    "summary": ("generate_item_summaries", services.enrich_item_summaries),
    "transcript": ("generate_item_transcript", services.enrich_item_transcript),
    "media_archive": ("archive_item_audio", services.enrich_item_media_archive),
    "article_audio": ("generate_item_article_audio", services.enrich_item_article_audio),
}


def attempt(stage):
    return idle_item(
        kind=ItemKind.ARTICLE if stage == "article_audio" else ItemKind.PODCAST_EPISODE,
        audio_url="" if stage == "article_audio" else "https://example.test/audio.mp3",
        short_summary="Article text" if stage == "article_audio" else "",
        **{f"{stage}_status": Status.PROCESSING},
    )


@pytest.mark.parametrize("stage", STAGE_CALLS)
@pytest.mark.parametrize("change", ["success", "source", "attempt", "input"])
def test_stale_failure_preserves_current_state(monkeypatch, settings, stage, change):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = settings.ARCHIVE_ARTICLE_AUDIO_API_BASE = FREE
    item = attempt(stage)
    updates = {"original_url": "https://example.test/changed"}
    if change == "success":
        updates = {f"{stage}_status": Status.COMPLETE}
        updates.update(
            {
                "summary": {
                    "short_summary": "New short",
                    "long_summary": "New long",
                    "tags": "new",
                    "summary_retry_count": 0,
                    "summary_retry_at": None,
                },
                "transcript": {"transcript": "New transcript", "transcript_generated": True},
                "media_archive": {
                    "archived_audio_path": "new/audio.mp3",
                    "media_archive_retry_count": 0,
                    "media_archive_retry_at": None,
                },
                "article_audio": {
                    "article_audio_job_id": "new-job",
                    "article_audio_generated": True,
                    "article_audio_artifact_path": "/new.mp3",
                    "article_audio_poll_at": None,
                },
            }[stage]
        )
    if change == "attempt":
        updates = {"processing_started_at": timezone.now() + timedelta(seconds=1)}
    if change == "input":
        updates = {
            "summary": {"transcript": "New summary input"},
            "transcript": {"archived_audio_path": "new/source.mp3"},
            "media_archive": {"archived_video_path": "new/source.mp4"},
            "article_audio": {"title": "New script title"},
        }[stage]
    snapshot = []

    def fail(**kwargs):
        Item.objects.filter(pk=item.pk).update(**updates)
        snapshot.append(Item.objects.get(pk=item.pk))
        raise OSError("old attempt failed")

    generator, enrich = STAGE_CALLS[stage]
    monkeypatch.setattr(services, generator, fail)
    enrich(item)
    item.refresh_from_db()
    assert snapshot
    assert not ProcessingEvent.objects.filter(item_id=item.pk).exists()
    for field in (*updates, f"{stage}_error"):
        assert getattr(item, field) == getattr(snapshot[0], field)
    if change in {"source", "input"}:
        # The attempt still holds the step: run it again with the new input right away.
        assert getattr(item, f"{stage}_status") == Status.PENDING
        assert item.processing_started_at is None
    else:
        assert getattr(item, f"{stage}_status") == getattr(snapshot[0], f"{stage}_status")
    if stage in {"summary", "media_archive"}:
        assert getattr(item, f"{stage}_retry_count") == 0


@pytest.mark.parametrize(
    "stage,updates,expected",
    [
        ("summary", {"title": "Edited"}, Status.PENDING),
        ("transcript", {"audio_url": "https://example.test/other.mp3"}, Status.PENDING),
        # Still nothing to transcribe: the queue would never pick a pending step up.
        ("transcript", {"kind": ItemKind.QUOTE}, Status.COMPLETE),
    ],
)
def test_edit_while_a_step_without_work_settles(monkeypatch, stage, updates, expected):
    item = idle_item(
        short_summary="Short",
        long_summary="Long",
        tags="tag",
        processing_started_at=timezone.now(),
        **{f"{stage}_status": Status.PROCESSING},
    )
    check = {"summary": "summary_generation_needed", "transcript": "_nothing_to_transcribe"}[stage]
    original = getattr(services, check)
    edits = []

    def edit_after_check(checked):
        result = original(checked)
        if not edits:
            edits.append(Item.objects.filter(pk=item.pk).update(**updates))
        return result

    monkeypatch.setattr(services, check, edit_after_check)
    assert STAGE_CALLS[stage][1](item)
    item.refresh_from_db()
    assert edits == [1]
    assert getattr(item, f"{stage}_status") == expected
    assert item.processing_started_at is None
    claimed = work_queue.claim_pending_item()
    assert (claimed is not None) == (expected == Status.PENDING)


def test_failed_transcript_of_audio_removed_meanwhile_is_settled(monkeypatch, settings):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = FREE
    item = attempt("transcript")

    def fail(**kwargs):
        Item.objects.filter(pk=item.pk).update(audio_url="", kind=ItemKind.LINK)
        raise OSError("request failed")

    monkeypatch.setattr(services, "generate_item_transcript", fail)
    services.enrich_item_transcript(item)
    item.refresh_from_db()
    assert (item.transcript_status, item.processing_started_at) == (Status.COMPLETE, None)


@pytest.mark.parametrize("outcome", ["exception", "failed"])
@pytest.mark.parametrize("change", ["media_url", "notes", "input"])
@pytest.mark.parametrize("stage", ["transcript", "article_audio"])
def test_paid_attempt_counts_unless_its_input_changed(
    monkeypatch, settings, stage, change, outcome
):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = settings.ARCHIVE_ARTICLE_AUDIO_API_BASE = PAID
    item = attempt(stage)
    Item.objects.filter(pk=item.pk).update(long_summary="Spoken text")
    item.refresh_from_db()
    updates = {
        # Neither the audio to transcribe nor the text to speak depends on these.
        "media_url": {"media_url": "https://example.test/page"},
        "notes": {"notes": "Edited"},
        "input": {
            "transcript": {"audio_url": "https://example.test/other.mp3"},
            "article_audio": {"long_summary": "Other text"},
        }[stage],
    }[change]

    def fail(**kwargs):
        Item.objects.filter(pk=item.pk).update(**updates)
        if outcome == "failed" and stage == "article_audio":
            return ArticleAudioJobUpdate("job", "failed", error_message="request failed")
        raise OSError("request failed")

    generator, enrich = STAGE_CALLS[stage]
    monkeypatch.setattr(services, generator, fail)
    enrich(item)
    item.refresh_from_db()
    expected = (Status.FAILED, 1, "request failed")
    if change == "input":
        expected = (Status.PENDING, 0, "")
    assert (
        getattr(item, f"{stage}_status"),
        getattr(item, f"{stage}_retry_count"),
        getattr(item, f"{stage}_error"),
    ) == expected
    assert item.processing_started_at is None


@pytest.mark.parametrize("stage", STAGE_CALLS)
def test_unclaimed_failure_does_not_restart_a_finished_step(monkeypatch, settings, stage):
    settings.ARCHIVE_TRANSCRIPTION_API_BASE = settings.ARCHIVE_ARTICLE_AUDIO_API_BASE = FREE
    item = attempt(stage)
    Item.objects.filter(pk=item.pk).update(
        **{f"{stage}_status": Status.COMPLETE}, processing_started_at=None
    )
    item.refresh_from_db()

    def fail(**kwargs):
        Item.objects.filter(pk=item.pk).update(original_url="https://example.test/changed")
        raise OSError("old attempt failed")

    generator, enrich = STAGE_CALLS[stage]
    monkeypatch.setattr(services, generator, fail)
    enrich(item)
    item.refresh_from_db()
    assert item.original_url == "https://example.test/changed"
    assert getattr(item, f"{stage}_status") == Status.COMPLETE


def test_text_edited_while_polling_is_spoken_by_a_new_job(monkeypatch, settings):
    settings.ARCHIVE_ARTICLE_AUDIO_API_BASE = PAID
    item = attempt("article_audio")
    Item.objects.filter(pk=item.pk).update(
        article_audio_job_id="old-job", article_audio_retry_count=1
    )
    item.refresh_from_db()
    requests = []

    def generate(item, timeout):
        requests.append((item.article_audio_job_id, item.short_summary))
        if len(requests) == 1:
            Item.objects.filter(pk=item.pk).update(short_summary="New text")
            return ArticleAudioJobUpdate("old-job", "succeeded", "/old.mp3")
        return ArticleAudioJobUpdate("new-job", "queued")

    monkeypatch.setattr(services, "generate_item_article_audio", generate)
    services.enrich_item_article_audio(item)
    claimed = work_queue.claim_pending_item()
    assert claimed is not None and claimed.article_audio_status == Status.PROCESSING
    services.enrich_item_article_audio(claimed)
    item.refresh_from_db()
    assert requests == [("old-job", "Article text"), ("", "New text")]
    assert (item.article_audio_job_id, item.article_audio_generated) == ("new-job", False)


@pytest.mark.parametrize("stage", ["summary", "media_archive"])
def test_failures_from_stale_instances_increment_current_retry_count(monkeypatch, stage):
    # Direct calls without a worker lease still serialize counter updates from
    # stale instances. Claimed attempts instead require an exact timestamp match.
    item = idle_item(
        kind=ItemKind.PODCAST_EPISODE,
        audio_url="https://example.test/audio.mp3",
        **{f"{stage}_status": Status.PENDING},
    )
    stale = Item.objects.get(pk=item.pk)
    generator, enrich = STAGE_CALLS[stage]

    def fail(**kwargs):
        raise OSError("synthetic failure")

    monkeypatch.setattr(services, generator, fail)
    before = timezone.now()
    assert not enrich(item)
    assert not enrich(stale)
    item.refresh_from_db()
    assert getattr(item, f"{stage}_retry_count") == 2
    assert getattr(item, f"{stage}_status") == Status.FAILED
    assert before + timedelta(minutes=30) <= getattr(item, f"{stage}_retry_at")
    assert getattr(item, f"{stage}_retry_at") < timezone.now() + timedelta(minutes=31)


def test_incomplete_generated_summary_leaves_a_failed_retryable_stage(monkeypatch):
    item = attempt("summary")
    monkeypatch.setattr(
        services, "generate_item_summaries", lambda **k: GeneratedSummary("New short", "", ("tag",))
    )
    assert not services.enrich_item_summaries(item)
    item.refresh_from_db()
    assert item.summary_status == Status.FAILED
    assert item.summary_retry_count == 1


@pytest.mark.parametrize("method", ["post", "patch"])
@pytest.mark.parametrize("shape", ["array", "object"])
def test_deep_api_json_is_a_controlled_400(client, method, shape):
    item = idle_item()
    url = "/api/items/" if method == "post" else f"/api/items/{item.pk}/"
    payload = (
        "[" * 10000 + "0" + "]" * 10000
        if shape == "array"
        else '{"nested":' * 10000 + "0" + "}" * 10000
    )
    before = Item.objects.count()
    response = getattr(client, method)(
        url, data=payload, content_type="application/json", headers=HEADERS
    )
    assert response.status_code == 400
    assert Item.objects.count() == before
    item.refresh_from_db()
    assert item.kind == ItemKind.LINK


@pytest.mark.parametrize("method", ["post", "patch"])
def test_decoder_recursion_uses_invalid_json_contract_and_auth_first(client, monkeypatch, method):
    item = idle_item()
    url = "/api/items/" if method == "post" else f"/api/items/{item.pk}/"
    real_loads = json.loads
    calls = []

    def decode(value, *args, **kwargs):
        if value == b"synthetic recursion":
            calls.append(value)
            raise RecursionError("private body diagnostic")
        return real_loads(value, *args, **kwargs)

    monkeypatch.setattr(item_api.json, "loads", decode)
    request = getattr(client, method)
    assert (
        request(url, data=b"synthetic recursion", content_type="application/json").status_code
        == 401
    )
    assert not calls
    response = request(
        url, data=b"synthetic recursion", content_type="application/json", headers=HEADERS
    )
    assert response.status_code == 400
    assert response.json() == {"error": "Invalid JSON"}
    assert calls == [b"synthetic recursion"]


@pytest.mark.parametrize("feed", ["rss", "podcast"])
def test_rss_replaces_forbidden_xml_characters_without_changing_stored_text(client, feed):
    title = "Title\x01 & Grüße 😀"
    description = "Résumé\x0b <ok> \ufffe"
    item = idle_item(
        kind=ItemKind.PODCAST_EPISODE,
        title=title,
        short_summary=description,
        long_summary=description,
        archived_audio_path="synthetic/audio.mp3",
        archived_audio_content_type="audio/mpeg\x01",
        archived_audio_size_bytes=7,
    )
    response = client.get(f"/feeds/{feed}.xml")
    assert response.status_code == 200
    root = ElementTree.fromstring(response.content)
    entry = root.find("channel/item")
    assert entry is not None
    assert entry.findtext("title") == "Title\ufffd & Grüße 😀"
    assert entry.findtext("description") == "Résumé\ufffd <ok> \ufffd"
    if feed == "podcast":
        assert entry.find("enclosure").get("type") == "audio/mpeg\ufffd"
    item.refresh_from_db()
    assert item.title == title
    assert item.short_summary == item.long_summary == description


@pytest.mark.parametrize("stage", ["summary", "media_archive"])
def test_recovered_attempt_cannot_change_a_newer_settled_failure(monkeypatch, stage):
    old = attempt(stage)
    old_started_at = old.processing_started_at
    assert work_queue.recover_processing_item(old.pk, expected_started_at=old_started_at) == 1
    newer = work_queue.claim_pending_item()
    assert newer.pk == old.pk
    assert newer.processing_started_at != old_started_at
    generator, enrich = STAGE_CALLS[stage]

    def fail_newer(**kwargs):
        raise OSError("newer failure")

    monkeypatch.setattr(services, generator, fail_newer)
    assert not enrich(newer)
    settled = Item.objects.get(pk=old.pk)
    assert settled.processing_started_at is None
    events = ProcessingEvent.objects.filter(item_id=old.pk).count()

    def fail_older(**kwargs):
        raise OSError("older failure")

    monkeypatch.setattr(services, generator, fail_older)
    assert enrich(old)
    current = Item.objects.get(pk=old.pk)
    assert getattr(current, f"{stage}_retry_count") == 1
    assert getattr(current, f"{stage}_error") == "newer failure"
    assert getattr(current, f"{stage}_retry_at") == getattr(settled, f"{stage}_retry_at")
    assert ProcessingEvent.objects.filter(item_id=old.pk).count() == events
