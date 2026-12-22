from __future__ import annotations

from io import StringIO

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from archive.models import EnrichmentStatus, Item, PendingArchiveMediaUpload


@pytest.fixture(autouse=True)
def isolated_archive_media_storage(settings, tmp_path) -> None:
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_media": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": str(tmp_path / "archive-media")},
        },
    }


def _save_archive_media(path: str, payload: bytes = b"test-payload") -> None:
    _delete_archive_media(path)
    storages["archive_media"].save(path, ContentFile(payload))


def _delete_archive_media(*paths: str) -> None:
    for path in paths:
        if path and storages["archive_media"].exists(path):
            storages["archive_media"].delete(path)


@pytest.mark.django_db(transaction=True)
def test_item_delete_removes_archived_media_after_commit() -> None:
    item = Item.objects.create(
        original_url="https://example.com/delete-me",
        archived_audio_path="items/cleanup-delete/audio/source.mp3",
        archived_video_path="items/cleanup-delete/video/source.mp4",
    )
    _save_archive_media(item.archived_audio_path, b"audio")
    _save_archive_media(item.archived_video_path, b"video")

    with transaction.atomic():
        Item.objects.filter(pk=item.pk).delete()
        assert storages["archive_media"].exists(item.archived_audio_path) is True
        assert storages["archive_media"].exists(item.archived_video_path) is True

    assert storages["archive_media"].exists(item.archived_audio_path) is False
    assert storages["archive_media"].exists(item.archived_video_path) is False


@pytest.mark.django_db(transaction=True)
def test_item_delete_keeps_archive_media_when_still_referenced() -> None:
    shared_audio_path = "items/shared/audio/source.mp3"
    item = Item.objects.create(
        original_url="https://example.com/shared-a",
        archived_audio_path=shared_audio_path,
    )
    Item.objects.create(
        original_url="https://example.com/shared-b",
        archived_audio_path=shared_audio_path,
    )
    _save_archive_media(shared_audio_path, b"shared-audio")

    with transaction.atomic():
        item.delete()

    assert storages["archive_media"].exists(shared_audio_path) is True
    _delete_archive_media(shared_audio_path)


@pytest.mark.django_db
def test_item_delete_rollback_keeps_archived_media() -> None:
    item = Item.objects.create(
        original_url="https://example.com/delete-rollback",
        archived_audio_path="items/cleanup-rollback/audio/source.mp3",
    )
    item_pk = item.pk
    _save_archive_media(item.archived_audio_path, b"audio")

    with pytest.raises(RuntimeError, match="rollback"):
        with transaction.atomic():
            item.delete()
            raise RuntimeError("rollback")

    assert Item.objects.filter(pk=item_pk).exists() is True
    assert storages["archive_media"].exists(item.archived_audio_path) is True
    _delete_archive_media(item.archived_audio_path)


@pytest.mark.django_db
def test_cleanup_archive_media_orphans_dry_run_reports_without_deleting() -> None:
    referenced_path = "items/cleanup-command/audio/source.mp3"
    orphaned_path = "items/orphaned/audio/stale.mp3"
    Item.objects.create(
        original_url="https://example.com/cleanup-command",
        archived_audio_path=referenced_path,
    )
    _save_archive_media(referenced_path, b"referenced")
    _save_archive_media(orphaned_path, b"orphaned")

    stdout = StringIO()
    call_command("cleanup_archive_media_orphans", stdout=stdout)
    output = stdout.getvalue()

    assert f"ORPHAN {orphaned_path}" in output
    assert "Dry-run mode: reporting orphaned archive media objects only." in output
    assert "Summary: referenced=1 objects=2 orphaned=1 deleted=0 mode=dry-run" in output
    assert storages["archive_media"].exists(referenced_path) is True
    assert storages["archive_media"].exists(orphaned_path) is True

    _delete_archive_media(referenced_path, orphaned_path)


@pytest.mark.django_db
def test_cleanup_archive_media_orphans_reports_no_orphans() -> None:
    referenced_path = "items/cleanup-no-orphans/audio/source.mp3"
    Item.objects.create(
        original_url="https://example.com/cleanup-no-orphans",
        archived_audio_path=referenced_path,
    )
    _save_archive_media(referenced_path, b"referenced")

    stdout = StringIO()
    call_command("cleanup_archive_media_orphans", stdout=stdout)
    output = stdout.getvalue()

    assert "No orphaned archive media objects found." in output
    assert "Summary: referenced=1 objects=1 orphaned=0 deleted=0 mode=dry-run" in output
    assert storages["archive_media"].exists(referenced_path) is True

    _delete_archive_media(referenced_path)


@pytest.mark.django_db
def test_cleanup_archive_media_orphans_delete_removes_only_orphans() -> None:
    referenced_audio_path = "items/cleanup-delete-command/audio/source.mp3"
    referenced_video_path = "items/cleanup-delete-command/video/source.mp4"
    orphaned_path = "items/orphaned/video/stale.mp4"
    Item.objects.create(
        original_url="https://example.com/cleanup-delete-command",
        archived_audio_path=referenced_audio_path,
        archived_video_path=referenced_video_path,
    )
    _save_archive_media(referenced_audio_path, b"referenced-audio")
    _save_archive_media(referenced_video_path, b"referenced-video")
    _save_archive_media(orphaned_path, b"orphaned-video")

    stdout = StringIO()
    call_command(
        "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=stdout
    )
    output = stdout.getvalue()

    assert f"ORPHAN {orphaned_path}" in output
    assert "Deleted 1 orphaned archive media object." in output
    assert "deleted=1 mode=delete" in output
    assert storages["archive_media"].exists(referenced_audio_path) is True
    assert storages["archive_media"].exists(referenced_video_path) is True
    assert storages["archive_media"].exists(orphaned_path) is False

    _delete_archive_media(referenced_audio_path, referenced_video_path)


@pytest.mark.django_db(databases=["default", "secondary"], transaction=True)
def test_orphan_sweep_uses_media_writer_for_inventory_and_delete(settings, monkeypatch):
    from archive.management.commands import cleanup_archive_media_orphans as command

    class MediaRouter:
        def db_for_read(self, model, **hints):
            return "default"

        def db_for_write(self, model, **hints):
            if model in (Item, PendingArchiveMediaUpload):
                return "secondary"
            return None

    settings.DATABASE_ROUTERS = [MediaRouter()]
    published = "items/published/source.mp3"
    reserved = "items/upload/source.mp3"
    published_later = "items/later/source.mp3"
    orphan = "items/orphan/source.mp3"
    for path in (published, reserved, published_later, orphan):
        _save_archive_media(path)
    attempt = timezone.now()
    item = Item.objects.using("secondary").create(
        original_url="https://example.test/published",
        archived_audio_path=published,
        is_public=True,
        media_archive_status=EnrichmentStatus.PROCESSING,
        processing_started_at=attempt,
    )
    PendingArchiveMediaUpload.objects.using("secondary").create(
        prefix="items/upload/", owner_item_id=item.pk, owner_attempt=attempt
    )

    dry_run = StringIO()
    call_command("cleanup_archive_media_orphans", stdout=dry_run)

    original_listing = command.iter_archive_media_object_names

    def list_after_publication():
        Item.objects.using("secondary").filter(pk=item.pk).update(
            archived_video_path=published_later
        )
        yield from original_listing()

    monkeypatch.setattr(command, "iter_archive_media_object_names", list_after_publication)
    applied = StringIO()
    call_command(
        "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=applied
    )

    storage = storages["archive_media"]
    assert all(storage.exists(path) for path in (published, reserved, published_later))
    assert not storage.exists(orphan)
    for output in (dry_run.getvalue(), applied.getvalue()):
        assert f"ORPHAN {published}" not in output
        assert f"ORPHAN {published_later}" in output
        assert "referenced=1 objects=4 orphaned=3" in output
    assert "deleted=0 mode=dry-run" in dry_run.getvalue()
    assert "deleted=1 mode=delete" in applied.getvalue()


def test_orphan_sweep_refuses_split_writers_before_inventory(settings, monkeypatch):
    from archive.management.commands import cleanup_archive_media_orphans as command

    class SplitRouter:
        def db_for_write(self, model, **hints):
            return "secondary" if model is PendingArchiveMediaUpload else None

    settings.DATABASE_ROUTERS = [SplitRouter()]

    def unexpected(*args, **kwargs):
        pytest.fail("inventory started with split writers")

    monkeypatch.setattr(command, "iter_archive_media_reference_paths", unexpected)
    with pytest.raises(CommandError, match="same database"):
        call_command("cleanup_archive_media_orphans", "--delete", stdout=StringIO())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("logging_fails", [False, True])
def test_post_delete_storage_failure_is_recoverable(monkeypatch, caplog, logging_fails):
    path = "items/failed-cleanup/audio.mp3"
    item = Item.objects.create(
        original_url="https://example.com/cleanup-fault", archived_audio_path=path
    )
    pk = item.pk
    _save_archive_media(path)
    storage = storages["archive_media"]
    original_delete = storage.delete
    faults, callbacks = [], []

    def fail_delete(name):
        faults.append(name)
        raise RuntimeError("private-backend-details")

    def fail_warning(message):
        raise RuntimeError("logging unavailable")

    monkeypatch.setattr(storage, "delete", fail_delete)
    if logging_fails:
        monkeypatch.setattr("archive.signals.logger.warning", fail_warning)
    with transaction.atomic():
        item.delete()
        transaction.on_commit(lambda: callbacks.append(True))
    assert faults == [path]
    assert callbacks == [True]
    assert not Item.objects.filter(pk=pk).exists()
    assert storage.exists(path)
    if not logging_fails:
        assert "orphan sweep" in caplog.text
    assert "private-backend-details" not in caplog.text
    assert path not in caplog.text

    monkeypatch.setattr(storage, "delete", original_delete)
    call_command(
        "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=StringIO()
    )
    assert not storage.exists(path)


@pytest.mark.django_db
def test_orphan_inventory_bounds_live_candidates_and_reference_queries(monkeypatch):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    count = 5000
    live = peak = 0

    class Candidate(str):
        def __new__(cls, value):
            nonlocal live, peak
            result = super().__new__(cls, value)
            live += 1
            peak = max(peak, live)
            return result

        def __del__(self):
            nonlocal live
            live -= 1

    def listing():
        for number in range(count):
            yield Candidate(f"items/{number:05}/audio.mp3")

    class Sink(StringIO):
        def write(self, value):
            # Keep summary lines only, so the test output cannot grow with inventory.
            if not value.startswith("ORPHAN "):
                return super().write(value)
            return len(value)

    Item.objects.create(
        original_url="https://example.com/inventory",
        archived_audio_path="items/00000/audio.mp3",
        archived_video_path="items/00000/audio.mp3",
    )
    monkeypatch.setattr(
        "archive.management.commands.cleanup_archive_media_orphans.iter_archive_media_object_names",
        listing,
    )
    output = Sink()
    with CaptureQueriesContext(connection) as queries:
        call_command("cleanup_archive_media_orphans", stdout=output)
    assert peak < 500, f"retained {peak} candidates at once"
    assert "referenced=1 objects=5000 orphaned=4999 deleted=0 mode=dry-run" in output.getvalue()
    assert len(queries) < 100  # Batches, rather than one query per object.
    assert not any(q["sql"].startswith(("INSERT", "UPDATE", "DELETE")) for q in queries)


@pytest.mark.django_db
def test_orphan_report_is_sorted_unique_and_counts_all_references(monkeypatch):
    Item.objects.create(
        original_url="https://example.com/refs-a",
        archived_audio_path="shared",
        archived_video_path="missing",
    )
    Item.objects.create(original_url="https://example.com/refs-b", article_audio_file="shared")
    monkeypatch.setattr(
        "archive.management.commands.cleanup_archive_media_orphans.iter_archive_media_object_names",
        lambda: iter(["z", "shared", "a", "z"]),
    )
    output = StringIO()
    call_command("cleanup_archive_media_orphans", stdout=output)
    assert [s for s in output.getvalue().splitlines() if s.startswith("ORPHAN ")] == [
        "ORPHAN a",
        "ORPHAN z",
    ]
    assert "referenced=2 objects=3 orphaned=2 deleted=0" in output.getvalue()


@pytest.mark.django_db(transaction=True)
def test_incomplete_inventory_never_starts_deletion(monkeypatch):
    deleted = []

    def listing():
        yield "orphan"
        raise ValueError("incomplete listing")

    monkeypatch.setattr(
        "archive.management.commands.cleanup_archive_media_orphans.iter_archive_media_object_names",
        listing,
    )
    monkeypatch.setattr(
        "archive.management.commands.cleanup_archive_media_orphans.delete_unreferenced_archive_media_paths",
        lambda paths: deleted.extend(paths),
    )
    with pytest.raises(ValueError, match="incomplete listing"):
        call_command(
            "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=StringIO()
        )
    assert deleted == []


@pytest.mark.parametrize("delete", [False, True])
def test_negative_orphan_age_is_rejected_before_any_work(monkeypatch, delete):
    from django.core.management.base import CommandError

    def unexpected(*args, **kwargs):
        pytest.fail("negative age performed storage or database work")

    monkeypatch.setattr(
        "archive.management.commands.cleanup_archive_media_orphans.iter_archive_media_object_names",
        unexpected,
    )
    args = ["--min-age-seconds", "-1"] + (["--delete"] if delete else [])
    with pytest.raises(CommandError, match="non-negative"):
        call_command("cleanup_archive_media_orphans", *args, stdout=StringIO())


@pytest.mark.django_db(transaction=True)
def test_orphan_age_errors_retain_objects_and_continue(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from archive.management.commands import cleanup_archive_media_orphans as command

    now = datetime(2026, 1, 2, tzinfo=UTC)
    old = now - timedelta(seconds=3601)
    cutoff = now - timedelta(seconds=3600)

    class OverflowingTime(datetime):
        def __rsub__(self, other):
            raise OverflowError("unusable backend timestamp")

    times = {
        "missing": FileNotFoundError("private storage details"),
        "naive": datetime(2020, 1, 1),
        "not-date": "yesterday",
        "null": None,
        "overflow": OverflowingTime(2020, 1, 1, tzinfo=UTC),
        "old": old,
        "cutoff": cutoff,
        "young": now,
        "future": now + timedelta(days=1),
    }

    def modified_time(name):
        value = times[name]
        if isinstance(value, Exception):
            raise value
        return value

    storage = storages["archive_media"]
    for name in times:
        _save_archive_media(name)
    monkeypatch.setattr(command.timezone, "now", lambda: now)
    monkeypatch.setattr(storage, "get_modified_time", modified_time)
    stdout, stderr = StringIO(), StringIO()
    call_command("cleanup_archive_media_orphans", "--delete", stdout=stdout, stderr=stderr)
    assert {name for name in times if not storage.exists(name)} == {"old", "cutoff"}
    assert "deleted=2 mode=delete failed=0 too_young=2 age_unknown=5" in stdout.getvalue()
    assert "Deleted " not in stdout.getvalue()
    assert stderr.getvalue() == "Deferred 5 orphaned archive media candidates (age_unknown).\n"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("padding", ["\t", "\n", "\x1c", "\u3000"])
def test_sweep_preserves_whitespace_normalized_references(monkeypatch, padding):
    path = "items/padded/audio.mp3"
    Item.objects.create(
        original_url="https://example.com/padded", archived_audio_path=padding + path + padding
    )
    _save_archive_media(path)
    out = StringIO()
    call_command("cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=out)
    assert storages["archive_media"].exists(path)
    assert "referenced=1 objects=1 orphaned=0 deleted=0" in out.getvalue()


@pytest.mark.parametrize("depth", [1, 1200])
def test_storage_listing_handles_deep_trees_without_recursion(monkeypatch, depth):
    from archive.media_storage import iter_archive_media_object_names

    calls = []

    def listdir(prefix):
        calls.append(prefix)
        level = prefix.count("/") + 1 if prefix else 0
        return (["d"], []) if level < depth else ([], ["audio.mp3"])

    monkeypatch.setattr(storages["archive_media"], "listdir", listdir)
    assert list(iter_archive_media_object_names()) == ["d/" * depth + "audio.mp3"]
    assert len(calls) == depth + 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("child", ["", ".", "..", "/", "items/child", "items", "a\\b", "a\x00b"])
def test_invalid_storage_listing_never_reaches_delete(monkeypatch, child):
    calls, deleted = [], []

    def listdir(prefix):
        calls.append(prefix)
        if len(calls) > 3:
            pytest.fail("listing did not reject a non-advancing child promptly")
        if prefix == "":
            return ["items"], ["orphan.mp3"]
        if child == "items":
            # A backend returning the current full prefix (contains a separator).
            if prefix == "items":
                return ["nested"], []
            return [prefix], []
        return [child], []

    monkeypatch.setattr(storages["archive_media"], "listdir", listdir)
    monkeypatch.setattr(
        "archive.management.commands.cleanup_archive_media_orphans.delete_unreferenced_archive_media_paths",
        lambda paths: deleted.extend(paths),
    )
    with pytest.raises(ValueError, match="Invalid archive media listing"):
        call_command(
            "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=StringIO()
        )
    assert deleted == []
    assert len(calls) <= 3


@pytest.mark.django_db(transaction=True)
def test_disappearing_storage_subtree_aborts_before_delete(monkeypatch):
    deleted = []

    def listdir(prefix):
        if not prefix:
            return ["gone"], ["orphan.mp3"]
        raise FileNotFoundError("private backend path")

    monkeypatch.setattr(storages["archive_media"], "listdir", listdir)
    monkeypatch.setattr(
        "archive.management.commands.cleanup_archive_media_orphans.delete_unreferenced_archive_media_paths",
        lambda paths: deleted.extend(paths),
    )
    with pytest.raises(ValueError, match="Incomplete archive media listing") as caught:
        call_command(
            "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=StringIO()
        )
    assert "private backend path" not in str(caught.value)
    assert deleted == []


@pytest.mark.django_db(transaction=True)
def test_kind_change_cleanup_failure_preserves_committed_outcome(monkeypatch, caplog):
    from archive.models import ItemKind
    from archive.work_queue import request_item_reprocess

    audio_path = "items/kind-change/private-audio.mp3"
    video_path = "items/kind-change/private-video.mp4"
    item = Item.objects.create(
        original_url="https://example.com/story",
        kind=ItemKind.VIDEO,
        classification_rule="media_candidate_video",
        archived_audio_path=audio_path,
        archived_video_path=video_path,
    )
    keeper = Item.objects.create(
        original_url="https://example.com/keeper",
        archived_audio_path=audio_path,
    )
    _save_archive_media(audio_path)
    _save_archive_media(video_path)
    storage = storages["archive_media"]
    original_delete = storage.delete
    attempts, callbacks = [], []

    def fail_delete(name):
        attempts.append(name)
        raise OSError("private-backend-url")

    monkeypatch.setattr(storage, "delete", fail_delete)
    with transaction.atomic():
        result = request_item_reprocess(item)
        transaction.on_commit(lambda: callbacks.append("committed"))
    assert result.pk == item.pk
    item.refresh_from_db()
    assert item.kind == ItemKind.LINK
    assert not item.archived_audio_path and not item.archived_video_path
    assert attempts == [video_path]
    assert callbacks == ["committed"]
    assert storage.exists(audio_path) and storage.exists(video_path)
    assert "orphan sweep" in caplog.text
    assert not any(text in caplog.text for text in (audio_path, video_path, "private-backend-url"))

    monkeypatch.setattr(storage, "delete", original_delete)
    call_command(
        "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=StringIO()
    )
    assert not storage.exists(video_path)
    assert storage.exists(audio_path)
    assert Item.objects.get(pk=keeper.pk).archived_audio_path == audio_path


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("backend", ["filesystem", "s3"])
def test_orphan_sweep_storage_failure_continues_then_retry_converges(monkeypatch, backend):
    from botocore.exceptions import ClientError
    from django.core.management.base import CommandError

    from archive.management.commands import cleanup_archive_media_orphans as command
    from archive.models import PendingArchiveMediaUpload

    storage = storages["archive_media"]
    paths = ("a.mp3", "b.mp3", "c.mp3", "d-current.mp3", "reserved/e.mp3")
    for path in paths:
        _save_archive_media(path)
    listing = command.iter_archive_media_object_names

    def list_then_protect():
        yield from listing()
        # References/reservations appear after the initial reference snapshot.
        Item.objects.create(
            original_url="https://example.com/late-reference", archived_audio_path="d-current.mp3"
        )
        PendingArchiveMediaUpload.objects.create(prefix="reserved/")

    monkeypatch.setattr(command, "iter_archive_media_object_names", list_then_protect)
    original_delete = storage.delete
    attempted = []

    def failing_delete(path):
        attempted.append(path)
        if path == "b.mp3":
            if backend == "s3":
                raise ClientError(
                    {"Error": {"Code": "ServiceUnavailable", "Message": "CANARY_STORAGE_SECRET"}},
                    "DeleteObject",
                )
            raise OSError("CANARY_STORAGE_SECRET")
        original_delete(path)

    monkeypatch.setattr(storage, "delete", failing_delete)
    out, err = StringIO(), StringIO()
    with pytest.raises(CommandError, match="incomplete") as caught:
        call_command(
            "cleanup_archive_media_orphans",
            "--delete",
            "--min-age-seconds",
            "0",
            stdout=out,
            stderr=err,
        )
    assert caught.value.returncode == 1
    assert "deleted=2 failed=1" in str(caught.value)
    assert attempted == ["a.mp3", "b.mp3", "c.mp3"]
    assert {path for path in paths if storage.exists(path)} == {
        "b.mp3",
        "d-current.mp3",
        "reserved/e.mp3",
    }
    assert (
        "Summary: referenced=0 objects=5 orphaned=5 deleted=2 mode=delete failed=1"
        in out.getvalue()
    )
    assert "CANARY_STORAGE_SECRET" not in out.getvalue() + err.getvalue() + str(caught.value)
    assert "Deleted 2 orphaned" not in out.getvalue()  # No misleading success banner.

    monkeypatch.setattr(command, "iter_archive_media_object_names", listing)
    monkeypatch.setattr(storage, "delete", original_delete)
    retry = StringIO()
    call_command(
        "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=retry
    )
    assert not storage.exists("b.mp3")
    assert storage.exists("d-current.mp3") and storage.exists("reserved/e.mp3")
    assert "deleted=1 mode=delete failed=0" in retry.getvalue()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stage", ["candidate", "footer"])
def test_orphan_sweep_reports_settled_deletions_when_output_fails(stage):
    from django.core.management.base import CommandError

    class FailingReceipt(StringIO):
        def write(self, message):
            if stage == "candidate" and message.startswith("ORPHAN b.mp3"):
                raise BrokenPipeError("synthetic private stream label")
            return super().write(message)

        def flush(self):
            if stage == "footer" and "Summary:" in self.getvalue():
                raise ValueError("synthetic private stream label")
            return super().flush()

    storage = storages["archive_media"]
    _save_archive_media("a.mp3")
    _save_archive_media("b.mp3")
    args = ["--delete", "--min-age-seconds", "0"]
    deleted = 1 if stage == "candidate" else 2

    with pytest.raises(CommandError, match=rf"output failed.*deleted={deleted} failed=0") as caught:
        call_command("cleanup_archive_media_orphans", *args, stdout=FailingReceipt())

    assert "synthetic private stream label" not in str(caught.value)
    assert not storage.exists("a.mp3")
    assert storage.exists("b.mp3") is (stage == "candidate")
    retry = StringIO()
    call_command("cleanup_archive_media_orphans", *args, stdout=retry)
    assert "ORPHAN a.mp3" not in retry.getvalue()
    assert f"deleted={2 - deleted} mode=delete failed=0" in retry.getvalue()
    assert not storage.exists("b.mp3")


@pytest.mark.django_db(transaction=True)
def test_orphan_sweep_reports_storage_delete_when_database_commit_fails(monkeypatch):
    from django.core.management.base import CommandError
    from django.db import DatabaseError, connection

    def fail_commit():
        raise DatabaseError("synthetic private database detail")

    storage = storages["archive_media"]
    _save_archive_media("a.mp3")
    _save_archive_media("b.mp3")
    with monkeypatch.context() as patch:
        patch.setattr(connection, "commit", fail_commit)
        with pytest.raises(CommandError, match=r"incomplete.*deleted=1 failed=0") as caught:
            call_command(
                "cleanup_archive_media_orphans",
                "--delete",
                "--min-age-seconds",
                "0",
                stdout=StringIO(),
            )
    assert "synthetic private database detail" not in str(caught.value)
    assert not storage.exists("a.mp3")
    assert storage.exists("b.mp3")


@pytest.mark.django_db(transaction=True)
def test_orphan_sweep_does_not_swallow_database_failure(monkeypatch):
    from django.db import DatabaseError

    from archive.management.commands import cleanup_archive_media_orphans as command

    _save_archive_media("orphan.mp3")

    def fail_database(*args, **kwargs):
        raise DatabaseError("synthetic database failure")

    monkeypatch.setattr(command, "delete_unreferenced_archive_media_paths", fail_database)
    with pytest.raises(DatabaseError):
        call_command(
            "cleanup_archive_media_orphans", "--delete", "--min-age-seconds", "0", stdout=StringIO()
        )
    assert storages["archive_media"].exists("orphan.mp3")
