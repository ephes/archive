from __future__ import annotations

import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from django.contrib.auth.models import Permission
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from worker_pass import enrich_pending_items

from archive.article_audio import ArticleAudioJobUpdate
from archive.media_archival import ArchivedAudio
from archive.models import EnrichmentStatus, Item, ItemKind
from archive.services import (
    enrich_item_media_archive,
    enrich_item_summaries,
    enrich_item_transcript,
)
from archive.summaries import GeneratedSummary
from archive.transcriptions import (
    BatchTranscriptionJob,
    TranscriptionPending,
    transcription_job_ref,
)
from archive.work_queue import claim_pending_item, request_item_reprocess


def admin_data(response):
    form = response.context["adminform"].form
    return {name: form[name].value() for name in form.fields if form[name].value() is not None}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stage", ["summary", "transcript"])
def test_admin_rejects_stale_generated_content(client, editor_user, monkeypatch, stage):
    item = Item.objects.create(
        original_url="https://example.test/episode.mp3",
        audio_url="https://example.test/episode.mp3",
        kind=ItemKind.PODCAST_EPISODE,
    )
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["notes"] = "Keep my submitted notes"
    if stage == "summary":
        monkeypatch.setattr(
            "archive.services.generate_item_summaries",
            lambda **kwargs: GeneratedSummary("New short", "New long", ("new",)),
        )
        assert enrich_item_summaries(item)
    else:
        monkeypatch.setattr(
            "archive.services.generate_item_transcript", lambda **kwargs: "New transcript"
        )
        assert enrich_item_transcript(item)
    before = Item.objects.values().get(pk=item.pk)

    response = client.post(url, data)

    assert response.status_code == 200
    assert "changed since you opened" in str(response.context["adminform"].form.errors)
    assert response.context["adminform"].form["notes"].value() == data["notes"]
    assert Item.objects.values().get(pk=item.pk) == before
    # Redisplaying a conflict must not silently bless the old submitted text.
    again = client.post(url, admin_data(response))
    assert again.status_code == 200
    assert Item.objects.values().get(pk=item.pk) == before

    fresh = admin_data(client.get(url))
    fresh["notes"] = "Reviewed fresh content"
    assert client.post(url, fresh).status_code == 302
    item.refresh_from_db()
    assert item.notes == "Reviewed fresh content"
    if stage == "summary":
        assert item.short_summary == "New short"
        assert item.short_summary_generated
    else:
        assert item.transcript == "New transcript"
        assert item.transcript_generated


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stage", ["transcript", "article_audio"])
def test_admin_saves_while_a_running_job_is_polled(client, editor_user, monkeypatch, stage):
    submitted_at = timezone.now() - timedelta(minutes=5)
    item = Item.objects.create(
        original_url="https://example.test/item",
        kind=ItemKind.ARTICLE,
        audio_url="https://example.test/episode.mp3" if stage == "transcript" else "",
        enrichment_status=EnrichmentStatus.COMPLETE,
        summary_status=EnrichmentStatus.COMPLETE,
        media_archive_status=EnrichmentStatus.COMPLETE,
        transcript_status=EnrichmentStatus.COMPLETE,
        article_audio_status=EnrichmentStatus.COMPLETE,
    )
    setattr(item, f"{stage}_status", EnrichmentStatus.PENDING)
    if stage == "transcript":
        job = BatchTranscriptionJob("job-1", transcription_job_ref(item))
        item.transcript_job_id = job.job_id
        item.transcript_job_ref = job.job_ref
        item.transcript_job_submitted_at = submitted_at
    else:
        item.article_audio_job_id = "job-1"
    setattr(item, f"{stage}_poll_at", submitted_at)
    item.save()
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["title"] = "Edited during the job"

    def still_running(**kwargs):
        raise TranscriptionPending(kwargs["batch_job"])

    monkeypatch.setattr("archive.services.generate_item_transcript", still_running)
    monkeypatch.setattr(
        "archive.services.generate_item_article_audio",
        lambda **kwargs: ArticleAudioJobUpdate(job_id="job-1", state="running"),
    )
    assert enrich_pending_items() == 1
    polled = Item.objects.values().get(pk=item.pk)
    assert polled[f"{stage}_poll_at"] > timezone.now()

    assert client.post(url, data).status_code == 302

    # The save keeps the job and its next poll.
    assert Item.objects.values().get(pk=item.pk) == polled | {"title": data["title"]}


@pytest.mark.django_db
@pytest.mark.parametrize("token", ["", "invalid", "another_item"])
def test_admin_requires_authentic_revision(client, editor_user, token):
    item = Item.objects.create(original_url="https://example.test/item")
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    if token == "another_item":
        other = Item.objects.create(original_url="https://example.test/other")
        token = admin_data(client.get(reverse("admin:archive_item_change", args=[other.pk])))[
            "content_revision"
        ]
    data.update(content_revision=token, notes="Must not save")
    assert client.post(url, data).status_code == 200
    item.refresh_from_db()
    assert item.notes == ""


@pytest.mark.django_db(transaction=True)
def test_reprocess_uses_current_media_and_defers_only_retired_names(monkeypatch):
    stale = Item.objects.create(
        original_url="https://example.test/story",
        archived_audio_path="old/audio.mp3",
    )
    Item.objects.filter(pk=stale.pk).update(
        archived_audio_path="current/audio.mp3", archived_video_path="current/video.mp4"
    )
    retired = []
    monkeypatch.setattr(
        "archive.media_storage.delete_unreferenced_archive_media_paths",
        lambda paths, **kwargs: retired.extend(paths),
    )
    request_item_reprocess(stale)
    stale.refresh_from_db()
    assert not stale.archived_audio_path
    assert not stale.archived_video_path
    assert set(retired) == {"current/audio.mp3", "current/video.mp4"}


@pytest.mark.django_db(transaction=True)
def test_reprocess_preserves_current_processing_attempt():
    stale = Item.objects.create(original_url="https://example.test/story")
    current = Item.objects.get(pk=stale.pk)
    current.media_archive_status = EnrichmentStatus.PROCESSING
    current.save()
    before = Item.objects.values().get(pk=stale.pk)
    request_item_reprocess(stale)
    assert Item.objects.values().get(pk=stale.pk) == before


@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
@pytest.mark.parametrize("operation", ["admin", "reprocess"])
def test_admin_worker_mutations_on_file_sqlite(tmp_path, journal, operation):
    # Separate process and connections exercise the real IMMEDIATE write boundary.
    script = r"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import django
django.setup()
from django.core.management import call_command
from django.contrib.auth import get_user_model
from django.db import connections, transaction
from django.test import Client
from django.test.utils import setup_test_environment
from django.urls import reverse
from archive.models import Item, ItemKind, EnrichmentStatus
from archive.work_queue import request_item_reprocess
setup_test_environment()
call_command("migrate", verbosity=0)
with connections["default"].cursor() as cursor:
    cursor.execute("PRAGMA journal_mode=" + JOURNAL)
user = get_user_model().objects.create_superuser(username="editor")
client = Client()
client.force_login(user)
item = Item.objects.create(original_url="https://example.test/story",
    archived_audio_path="old/audio.mp3")
url = reverse("admin:archive_item_change", args=[item.pk])
response = client.get(url)
form = response.context["adminform"].form
data = {name: form[name].value() for name in form.fields if form[name].value() is not None}
data["notes"] = "Submitted notes"
write_locked = Event()
mutation_started = Event()

def worker():
    db = connections["default"]
    def observe(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql == "BEGIN IMMEDIATE":
            write_locked.set()
            assert mutation_started.wait(5)
        return result
    try:
        with db.execute_wrapper(observe), transaction.atomic():
            Item.objects.filter(pk=item.pk).update(
                short_summary="Worker summary", short_summary_generated=True,
                summary_status=EnrichmentStatus.COMPLETE,
                kind=ItemKind.VIDEO, classification_rule="operator_override",
                media_url="https://example.test/new.mp4",
                archived_audio_path="new/audio.mp3",
                media_archive_status=EnrichmentStatus.COMPLETE)
    finally:
        db.close()

with ThreadPoolExecutor(max_workers=1) as pool:
    future = pool.submit(worker)
    assert write_locked.wait(5)
    db = connections["default"]
    def observe(execute, sql, params, many, context):
        if sql == "BEGIN IMMEDIATE":
            mutation_started.set()
        return execute(sql, params, many, context)
    # The stale instance/GET is already selected; worker holds the writer lock.
    # A reader without a write transaction would read the old committed row.
    if OPERATION == "reprocess":
        mutation_started.set()
    with db.execute_wrapper(observe):
        if OPERATION == "admin":
            response = client.post(url, data)
            assert response.status_code == 200
            assert "changed since you opened" in str(response.context["adminform"].form.errors)
        else:
            request_item_reprocess(item)
    future.result(timeout=10)
item.refresh_from_db()
assert item.short_summary == "Worker summary"
assert item.short_summary_generated
assert item.kind == ItemKind.VIDEO
assert item.classification_rule == "operator_override"
assert item.archived_audio_path == "new/audio.mp3"
connections.close_all()
"""
    script = f"JOURNAL = {journal!r}\nOPERATION = {operation!r}\n" + script
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1] / "src" / "django",
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings.test",
            "DJANGO_DB_PATH": str(tmp_path / "mutations.sqlite3"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.django_db
def test_admin_add_and_manual_override(client, editor_user):
    client.force_login(editor_user)
    response = client.get(reverse("admin:archive_item_add"))
    data = admin_data(response)
    data.update(original_url="https://example.test/new", title="New item")
    assert client.post(reverse("admin:archive_item_add"), data).status_code == 302
    item = Item.objects.get()
    Item.objects.filter(pk=item.pk).update(short_summary="Generated", short_summary_generated=True)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["short_summary"] = "Reviewed operator override"
    assert client.post(url, data).status_code == 302
    item.refresh_from_db()
    assert item.short_summary == "Reviewed operator override"
    assert not item.short_summary_generated


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("can_change", [False, True])
def test_admin_reprocess_requires_change_permission(client, django_user_model, can_change):
    staff = django_user_model.objects.create_user(username="staff", is_staff=True)
    staff.user_permissions.add(
        Permission.objects.get(content_type__app_label="archive", codename="view_item")
    )
    if can_change:
        staff.user_permissions.add(
            Permission.objects.get(content_type__app_label="archive", codename="change_item")
        )
    client.force_login(staff)
    item = Item.objects.create(
        original_url="https://example.test/reprocess", enrichment_status=EnrichmentStatus.COMPLETE
    )
    url = reverse("admin:archive_item_changelist")

    response = client.get(url)
    assert response.status_code == 200
    action_visible = b'<option value="reprocess_selected_items">' in response.content
    client.post(url, {"action": "reprocess_selected_items", "_selected_action": [item.pk]})
    item.refresh_from_db()
    assert item.enrichment_status == (
        EnrichmentStatus.PENDING if can_change else EnrichmentStatus.COMPLETE
    )
    assert action_visible == can_change


@pytest.mark.django_db(transaction=True)
def test_admin_accepts_the_failed_steps_of_selected_items(client, editor_user):
    client.force_login(editor_user)
    items = [
        Item.objects.create(
            original_url=f"https://example.test/{name}.mp3",
            audio_url=f"https://example.test/{name}.mp3",
            kind=ItemKind.PODCAST_EPISODE,
            enrichment_status=EnrichmentStatus.COMPLETE,
            summary_status=EnrichmentStatus.COMPLETE,
            transcript_status=EnrichmentStatus.FAILED,
        )
        for name in ("selected", "other")
    ]

    response = client.post(
        reverse("admin:archive_item_changelist"),
        {"action": "accept_selected_failures", "_selected_action": [items[0].pk]},
        follow=True,
    )

    assert b"Accepted 1 failed step(s) of 1 item(s)" in response.content
    for item in items:
        item.refresh_from_db()
    assert [item.transcript_status for item in items] == ["complete", "failed"]


@pytest.mark.django_db(transaction=True)
def test_admin_reprocess_pages_selected_ids_and_counts_disappeared(
    client, editor_user, monkeypatch
):
    client.force_login(editor_user)
    first, middle, last = [
        Item.objects.create(
            original_url=f"https://example.test/{n}", enrichment_status=EnrichmentStatus.COMPLETE
        )
        for n in range(3)
    ]
    selected = []

    def delete_before_reload(item, **kwargs):
        selected.append(item.pk)
        if item.pk == middle.pk:
            Item.objects.filter(pk=middle.pk).delete()
        return request_item_reprocess(item, **kwargs)

    monkeypatch.setattr("archive.admin.REPROCESS_PAGE_SIZE", 2, raising=False)
    monkeypatch.setattr("archive.admin.request_item_reprocess", delete_before_reload)
    with CaptureQueriesContext(connection) as queries:
        response = client.post(
            reverse("admin:archive_item_changelist"),
            {
                "action": "reprocess_selected_items",
                "_selected_action": [last.pk],
                "select_across": "1",
            },
            follow=True,
        )
    pages = [
        query["sql"]
        for query in queries
        if query["sql"].startswith('SELECT "archive_item"."id" AS "pk" FROM "archive_item"')
    ]
    assert len(pages) == 2
    assert all("ORDER BY 1 ASC LIMIT 2" in sql for sql in pages)
    assert selected == [first.pk, middle.pk, last.pk]
    assert b"Queued 2 item(s) for reprocessing. Skipped 0 active item(s)." in response.content
    assert b"Skipped 1 disappeared item(s)." in response.content
    assert not Item.objects.filter(pk=middle.pk).exists()
    for item in (first, last):
        item.refresh_from_db()
        assert item.enrichment_status == EnrichmentStatus.PENDING


@pytest.mark.django_db(transaction=True)
def test_admin_reprocess_selection_preserves_later_kind_media_and_active_attempt(
    client, editor_user, monkeypatch
):
    client.force_login(editor_user)
    items = [Item.objects.create(original_url=f"https://example.test/{n}") for n in range(2)]
    selected = []

    def publish_then_reprocess(stale, **kwargs):
        selected.append(stale.pk)
        Item.objects.filter(pk=stale.pk).update(
            kind=ItemKind.VIDEO,
            classification_rule="operator_override",
            media_url="https://example.test/new.mp4",
            archived_audio_path="new/audio.mp3",
            media_archive_status=(
                EnrichmentStatus.PROCESSING
                if stale.pk == items[1].pk
                else EnrichmentStatus.COMPLETE
            ),
        )
        return request_item_reprocess(stale, **kwargs)

    monkeypatch.setattr("archive.admin.request_item_reprocess", publish_then_reprocess)
    response = client.post(
        reverse("admin:archive_item_changelist"),
        {"action": "reprocess_selected_items", "_selected_action": [item.pk for item in items]},
        follow=True,
    )
    assert set(selected) == {item.pk for item in items}
    assert b"Queued 1 item(s) for reprocessing. Skipped 1 active item(s)." in response.content
    for item in items:
        item.refresh_from_db()
        assert item.kind == ItemKind.VIDEO
        assert item.archived_audio_path == "new/audio.mp3"
    assert items[1].media_archive_status == EnrichmentStatus.PROCESSING


@pytest.mark.django_db
def test_admin_revision_is_not_an_edit_in_history(client, editor_user):
    import json

    from django.contrib.admin.models import LogEntry

    client.force_login(editor_user)
    item = Item.objects.create(original_url="https://example.test/history")
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["notes"] = "Notes only"
    assert client.post(url, data).status_code == 302
    assert json.loads(LogEntry.objects.latest("id").change_message) == [
        {"changed": {"fields": ["Notes"]}}
    ]
    assert client.post(url, admin_data(client.get(url))).status_code == 302
    assert json.loads(LogEntry.objects.latest("id").change_message) == []


@pytest.mark.django_db(transaction=True)
def test_admin_replacing_audio_retires_archived_enclosure(client, editor_user):
    storage = storages["archive_media"]
    old_path = storage.save("archive/old.mp3", ContentFile(b"old audio"))
    item = Item.objects.create(
        original_url="https://example.test/episode",
        audio_url="https://example.test/old.mp3",
        kind=ItemKind.PODCAST_EPISODE,
        archived_audio_path=old_path,
        archived_audio_content_type="audio/mpeg",
        archived_audio_size_bytes=9,
        media_archive_status=EnrichmentStatus.PROCESSING,
        notes="Operator notes",
    )
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["audio_url"] = "https://example.test/replacement.mp3"
    assert client.post(url, data).status_code == 302

    # A worker with the old archived snapshot must not mark the replacement complete.
    assert enrich_item_media_archive(item)
    item.refresh_from_db()
    assert item.media_archive_status == EnrichmentStatus.PENDING
    assert (
        item.archived_audio_path,
        item.archived_audio_content_type,
        item.archived_audio_size_bytes,
    ) == ("", "", 0)
    assert item.notes == "Operator notes"
    assert client.get(reverse("archive:item-archived-audio", args=[item.pk])).status_code == 404
    assert not storage.exists(old_path)


@pytest.mark.django_db(transaction=True)
def test_admin_replacing_audio_fences_late_worker_result(client, editor_user, monkeypatch):
    item = Item.objects.create(
        original_url="https://example.test/episode",
        audio_url="https://example.test/old.mp3",
        kind=ItemKind.PODCAST_EPISODE,
        media_archive_status=EnrichmentStatus.PROCESSING,
    )
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["audio_url"] = "https://example.test/replacement.mp3"
    discarded = []

    def finish_old_download(**kwargs):
        assert client.post(url, data).status_code == 302
        return ArchivedAudio("archive/late.mp3", "audio/mpeg", 23)

    monkeypatch.setattr("archive.services.archive_item_audio", finish_old_download)
    monkeypatch.setattr(
        "archive.services.delete_unreferenced_archive_media_paths",
        lambda paths, **kwargs: discarded.extend(filter(None, paths)),
    )
    assert enrich_item_media_archive(item)
    item.refresh_from_db()
    assert item.media_archive_status == EnrichmentStatus.PENDING
    assert item.audio_url == data["audio_url"]
    assert item.archived_audio_path == ""
    assert discarded == ["archive/late.mp3"]


@pytest.mark.django_db(transaction=True)
def test_admin_replacing_video_resets_retry_and_fences_old_result(client, editor_user, monkeypatch):
    storage = storages["archive_media"]
    shared_path = storage.save("archive/shared.mp4", ContentFile(b"old video"))
    item = Item.objects.create(
        original_url="https://example.test/video",
        media_url="https://example.test/old.mp4",
        kind=ItemKind.VIDEO,
        enrichment_status=EnrichmentStatus.COMPLETE,
        summary_status=EnrichmentStatus.COMPLETE,
        transcript_status=EnrichmentStatus.COMPLETE,
        media_archive_status=EnrichmentStatus.PROCESSING,
        archived_video_path=shared_path,
        archived_video_content_type="video/mp4",
        archived_video_size_bytes=9,
    )
    Item.objects.create(
        original_url="https://example.test/shared",
        archived_video_path=shared_path,
        enrichment_status=EnrichmentStatus.COMPLETE,
        summary_status=EnrichmentStatus.COMPLETE,
        transcript_status=EnrichmentStatus.COMPLETE,
    )
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])

    def finish_old_download(**kwargs):
        # The old lease was recovered and put in backoff while its worker was running.
        Item.objects.filter(pk=item.pk).update(
            media_archive_status=EnrichmentStatus.FAILED,
            media_archive_error="Old source failed",
            media_archive_retry_count=1,
            media_archive_retry_at=timezone.now() + timedelta(hours=1),
            processing_started_at=None,
        )
        assert claim_pending_item() is None
        data = admin_data(client.get(url))
        data["media_url"] = "https://example.test/replacement.mp4"
        assert client.post(url, data).status_code == 302
        late_path = storage.save("archive/late.mp3", ContentFile(b"late result"))
        return ArchivedAudio(late_path, "audio/mpeg", 11)

    monkeypatch.setattr("archive.services.archive_item_audio", finish_old_download)
    assert enrich_item_media_archive(item)
    item.refresh_from_db()
    assert item.media_url == "https://example.test/replacement.mp4"
    assert item.media_archive_status == EnrichmentStatus.PENDING
    assert (
        item.media_archive_error,
        item.media_archive_retry_count,
        item.media_archive_retry_at,
    ) == ("", 0, None)
    assert (
        item.archived_video_path,
        item.archived_video_content_type,
        item.archived_video_size_bytes,
    ) == ("", "", 0)
    assert not item.has_archived_audio
    assert storage.exists(shared_path)
    assert not storage.exists("archive/late.mp3")

    claimed = claim_pending_item()
    assert claimed is not None
    assert claimed.pk == item.pk
    assert claimed.media_archive_status == EnrichmentStatus.PROCESSING


@pytest.mark.django_db
def test_admin_video_url_edit_preserves_archive_when_audio_remains_selected(client, editor_user):
    item = Item.objects.create(
        original_url="https://example.test/video",
        audio_url="https://example.test/selected.mp3",
        media_url="https://example.test/old.mp4",
        kind=ItemKind.VIDEO,
        archived_audio_path="archive/selected.mp3",
        archived_audio_content_type="audio/mpeg",
        archived_audio_size_bytes=9,
    )
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["media_url"] = "https://example.test/replacement.mp4"
    assert client.post(url, data).status_code == 302

    item.refresh_from_db()
    assert item.media_url == data["media_url"]
    assert item.media_archive_status == EnrichmentStatus.COMPLETE
    assert item.archived_audio_path == "archive/selected.mp3"
    assert item.archived_audio_size_bytes == 9


@pytest.mark.django_db(transaction=True)
def test_admin_original_url_edit_retires_archive_for_changed_video_page(client, editor_user):
    storage = storages["archive_media"]
    old_path = storage.save("archive/old-page.mp3", ContentFile(b"old audio"))
    item = Item.objects.create(
        original_url="https://www.youtube.com/watch?v=oldvideo01",
        kind=ItemKind.VIDEO,
        archived_audio_path=old_path,
        archived_audio_content_type="audio/mpeg",
        archived_audio_size_bytes=9,
    )
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["original_url"] = "https://www.youtube.com/watch?v=newvideo02"
    assert client.post(url, data).status_code == 302

    item.refresh_from_db()
    assert item.original_url == data["original_url"]
    assert item.media_archive_status == EnrichmentStatus.PENDING
    assert (
        item.archived_audio_path,
        item.archived_audio_content_type,
        item.archived_audio_size_bytes,
    ) == ("", "", 0)
    assert not storage.exists(old_path)


@pytest.mark.django_db
def test_admin_notes_edit_preserves_archive_for_unchanged_source(client, editor_user):
    item = Item.objects.create(
        original_url="https://www.youtube.com/watch?v=samevideo1",
        kind=ItemKind.VIDEO,
        archived_audio_path="archive/same.mp3",
        archived_audio_content_type="audio/mpeg",
        archived_audio_size_bytes=9,
    )
    client.force_login(editor_user)
    url = reverse("admin:archive_item_change", args=[item.pk])
    data = admin_data(client.get(url))
    data["notes"] = "Edited notes"
    assert client.post(url, data).status_code == 302

    item.refresh_from_db()
    assert item.media_archive_status == EnrichmentStatus.COMPLETE
    assert item.archived_audio_path == "archive/same.mp3"
