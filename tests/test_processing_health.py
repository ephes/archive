from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta, timezone
from sqlite3 import SQLITE_LIMIT_VARIABLE_NUMBER
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.apps import apps as django_apps
from django.db import DatabaseError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from test_media_publication import fake_video_download

from archive.metadata import ExtractedMetadata
from archive.models import (
    ITEM_STEP_STATUS_FIELDS,
    EnrichmentStatus,
    Item,
    ItemKind,
    ProcessingEvent,
    ProcessingFailureItem,
    ProcessingStep,
    ProcessingStepState,
    WorkerHeartbeat,
)
from archive.processing_health import (
    HEARTBEAT_INTERVAL_SECONDS,
    Heartbeat,
    media_archive_step,
    processing_health_snapshot,
    record_step_outcome,
)
from archive.services import (
    _enrich_item_metadata_fields,
    enrich_item_media_archive,
    enrich_item_metadata,
)
from archive.step_state import HOLD_ARTICLE_AUDIO_ERROR
from archive.work_queue import RETRY_DELAYS, accept_given_up_steps, claim_pending_item

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
YOUTUBE = ProcessingStep.MEDIA_ARCHIVE_YOUTUBE
STEP_KEYS = {
    "successes",
    "failures",
    "last_success_at",
    "last_success_age_seconds",
    "last_failure_at",
    "failing_since",
    "failing_for_seconds",
    "failing_items",
    "given_up_items",
}


def _record(step, succeeded, item_id, hours_ago):
    record_step_outcome(
        step, succeeded=succeeded, item_id=item_id, now=NOW - timedelta(hours=hours_ago)
    )


@pytest.mark.django_db
def test_snapshot_reports_every_step_with_empty_state() -> None:
    snapshot = processing_health_snapshot(now=NOW)

    assert snapshot["generated_at"] == NOW.isoformat()
    assert snapshot["window_hours"] == 24
    assert set(snapshot["steps"]) == set(ProcessingStep.values)
    for step in snapshot["steps"].values():
        assert step == {
            "successes": 0,
            "failures": 0,
            "last_success_at": None,
            "last_success_age_seconds": None,
            "last_failure_at": None,
            "failing_since": None,
            "failing_for_seconds": 0,
            "failing_items": 0,
            "given_up_items": 0,
        }
    assert snapshot["worker"] == {"last_seen_at": None, "last_seen_age_seconds": None}


def _finished_item(name, **fields) -> Item:
    done = {field: EnrichmentStatus.COMPLETE for field in ITEM_STEP_STATUS_FIELDS}
    values = {"original_url": f"https://example.com/{name}", **done, **fields}
    return Item.objects.create(**values)


@pytest.mark.django_db
def test_given_up_items_count_only_failed_steps_without_another_attempt() -> None:
    failed = EnrichmentStatus.FAILED
    exhausted = len(RETRY_DELAYS) + 1
    audio = {"kind": ItemKind.PODCAST_EPISODE, "audio_url": "https://example.com/a.mp3"}
    archived = {**audio, "archived_audio_path": "items/1/audio/source.mp3"}
    video = {"kind": ItemKind.VIDEO, "original_url": "https://www.youtube.com/watch?v=abc"}
    article = {"kind": ItemKind.ARTICLE, "long_summary": "Text"}
    _finished_item("transcript", transcript_status=failed, **archived)
    _finished_item("media", media_archive_status=failed, media_archive_retry_count=4, **audio)
    _finished_item("speech", article_audio_status=failed, **article)
    _finished_item("page", enrichment_status=failed)
    _finished_item("summary", summary_status=failed, summary_retry_count=exhausted)
    _finished_item("youtube", media_archive_status=failed, media_archive_retry_count=4, **video)
    # Another attempt is due, nothing is left to do, or an operator holds the step.
    _finished_item("retry", media_archive_status=failed, media_archive_retry_count=3, **audio)
    _finished_item("later", enrichment_status=failed, enrichment_retry_at=NOW)
    _finished_item(
        "large",
        transcript_status=failed,
        media_archive_status=failed,
        media_archive_retry_count=1,
        **audio,
    )
    _finished_item("link", article_audio_status=failed, kind=ItemKind.LINK)
    _finished_item("read", transcript_status=failed, transcript="Text", **archived)
    _finished_item(
        "held",
        article_audio_status=failed,
        article_audio_error=HOLD_ARTICLE_AUDIO_ERROR,
        **article,
    )

    steps = processing_health_snapshot(now=NOW)["steps"]

    assert {step: values["given_up_items"] for step, values in steps.items()} == dict.fromkeys(
        ProcessingStep.values, 1
    )


@pytest.mark.django_db
def test_accepting_given_up_steps_settles_them_and_keeps_the_error() -> None:
    item = _finished_item(
        "gone",
        kind=ItemKind.PODCAST_EPISODE,
        audio_url="https://example.com/gone.mp3",
        media_archive_status=EnrichmentStatus.FAILED,
        media_archive_retry_count=4,
        media_archive_error="HTTP 404",
        transcript_status=EnrichmentStatus.FAILED,
    )

    assert accept_given_up_steps(item) == ["media_archive", "transcript"]

    item.refresh_from_db()
    assert item.media_archive_status == item.transcript_status == EnrichmentStatus.COMPLETE
    assert item.media_archive_error == "HTTP 404"
    assert claim_pending_item() is None
    steps = processing_health_snapshot()["steps"]
    assert not any(values["given_up_items"] for values in steps.values())


@pytest.mark.django_db
def test_heartbeat_is_written_at_most_once_per_interval(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr("archive.processing_health.monotonic", lambda: clock[0])
    heartbeat = Heartbeat()
    heartbeat.beat()
    WorkerHeartbeat.objects.update(seen_at=NOW)
    clock[0] += HEARTBEAT_INTERVAL_SECONDS - 1
    heartbeat.beat()

    worker = processing_health_snapshot(now=NOW + timedelta(hours=4))["worker"]
    assert worker == {"last_seen_at": NOW.isoformat(), "last_seen_age_seconds": 4 * 3600}

    clock[0] += 1
    heartbeat.beat()
    assert WorkerHeartbeat.objects.get().seen_at > NOW


@pytest.mark.django_db
def test_failed_heartbeat_does_not_reach_the_worker_and_is_tried_again(monkeypatch) -> None:
    heartbeat = Heartbeat()
    with monkeypatch.context() as patch:
        patch.setattr(
            WorkerHeartbeat.objects, "using", Mock(side_effect=DatabaseError("database is locked"))
        )
        heartbeat.beat()
    heartbeat.beat()
    assert WorkerHeartbeat.objects.count() == 1


@pytest.mark.django_db(databases=["default", "secondary"], transaction=True)
def test_snapshot_uses_one_read_transaction_on_the_health_writer(settings, monkeypatch) -> None:
    class HealthRouter:
        def db_for_read(self, model, **hints):
            return "default"

        def db_for_write(self, model, **hints):
            return "secondary" if model is ProcessingStepState else None

    settings.DATABASE_ROUTERS = [HealthRouter()]
    monkeypatch.setattr("archive.processing_health.timezone.now", lambda: NOW)
    success_at = NOW - timedelta(hours=2)
    failure_at = NOW - timedelta(hours=1)
    record_step_outcome(YOUTUBE, succeeded=True, item_id=1, now=success_at, using="secondary")
    record_step_outcome(YOUTUBE, succeeded=False, item_id=2, now=failure_at)
    record_step_outcome(YOUTUBE, succeeded=False, item_id=3, now=NOW)

    with (
        CaptureQueriesContext(connection) as reader,
        CaptureQueriesContext(connections["secondary"]) as writer,
    ):
        step = processing_health_snapshot(NOW)["steps"][YOUTUBE]

    assert step == {
        "successes": 1,
        "failures": 2,
        "last_success_at": success_at.isoformat(),
        "last_success_age_seconds": 7200,
        "last_failure_at": NOW.isoformat(),
        "failing_since": failure_at.isoformat(),
        "failing_for_seconds": 3600,
        "failing_items": 2,
        "given_up_items": 0,
    }
    assert not reader.captured_queries
    sql = [query["sql"] for query in writer if query["sql"] != "BEGIN"]
    assert sql[0] == "BEGIN DEFERRED"
    assert [statement.split()[0] for statement in sql[1:]] == [
        "SELECT",
        "SELECT",
        "SELECT",
        "SELECT",
        "SELECT",
        "COMMIT",
    ]

    settings.DATABASE_ROUTERS = []
    assert processing_health_snapshot(NOW, using="secondary")["steps"][YOUTUBE] == step


@pytest.mark.django_db
def test_snapshot_ignores_historical_unknown_steps_under_sqlite_parameter_limit() -> None:
    obsolete_steps = [f"obsolete_{i}" for i in range(12)]
    ProcessingStepState.objects.bulk_create(
        ProcessingStepState(step=step, last_failure_at=NOW, failing_since=NOW)
        for step in obsolete_steps
    )
    ProcessingFailureItem.objects.bulk_create(
        ProcessingFailureItem(step=step, item_id=1) for step in obsolete_steps
    )
    ProcessingEvent.objects.bulk_create(
        ProcessingEvent(step=step, succeeded=False, item_id=1, occurred_at=NOW)
        for step in obsolete_steps
    )
    _record(YOUTUBE, False, 1, hours_ago=1)

    sqlite_connection = connection.connection
    previous_limit = sqlite_connection.setlimit(
        SQLITE_LIMIT_VARIABLE_NUMBER, len(ProcessingStep.values) + 2
    )
    try:
        steps = processing_health_snapshot(now=NOW)["steps"]
    finally:
        sqlite_connection.setlimit(SQLITE_LIMIT_VARIABLE_NUMBER, previous_limit)

    assert set(steps) == set(ProcessingStep.values)
    assert steps[YOUTUBE]["failures"] == 1
    assert steps[YOUTUBE]["failing_items"] == 1
    assert ProcessingStepState.objects.filter(step__in=obsolete_steps).count() == 12
    assert ProcessingFailureItem.objects.filter(step__in=obsolete_steps).count() == 12
    assert ProcessingEvent.objects.filter(step__in=obsolete_steps).count() == 12


@pytest.mark.django_db
def test_recording_unknown_step_does_not_write_health_rows(django_assert_num_queries) -> None:
    with django_assert_num_queries(0):
        _record("obsolete", False, 1, hours_ago=1)


@pytest.mark.django_db
def test_window_counts_exclude_older_events() -> None:
    _record(YOUTUBE, True, 1, hours_ago=30)
    _record(YOUTUBE, True, 2, hours_ago=5)
    _record(YOUTUBE, False, 3, hours_ago=25)
    _record(YOUTUBE, False, 3, hours_ago=2)
    _record(ProcessingStep.METADATA, False, 4, hours_ago=1)

    steps = processing_health_snapshot(now=NOW)["steps"]

    assert steps["media_archive_youtube"]["successes"] == 1
    assert steps["media_archive_youtube"]["failures"] == 1
    assert steps["metadata"]["failures"] == 1
    assert steps["summary"]["failures"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "now",
    [
        NOW.replace(tzinfo=None),
        datetime.min.replace(tzinfo=UTC),
        datetime(1, 1, 2, tzinfo=timezone(timedelta(hours=1))),
        datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))),
    ],
)
def test_snapshot_rejects_invalid_reference_before_any_query(now):
    _record(YOUTUBE, True, 1, hours_ago=1)

    with CaptureQueriesContext(connection) as queries:
        with pytest.raises(ValueError, match="^Invalid processing health reference clock$"):
            processing_health_snapshot(now)
    assert len(queries) == 0


@pytest.mark.django_db
@pytest.mark.parametrize("offset_hours", [0, 3])
def test_window_counts_include_both_boundaries_and_exclude_future_events(offset_hours) -> None:
    for occurred_at in (
        NOW - timedelta(hours=24, microseconds=1),
        NOW - timedelta(hours=24),
        NOW,
        NOW + timedelta(microseconds=1),
    ):
        for succeeded in (True, False):
            record_step_outcome(YOUTUBE, succeeded=succeeded, item_id=1, now=occurred_at)
    # A later failure advances the live streak independently of the event window.
    future = NOW + timedelta(seconds=1)
    record_step_outcome(YOUTUBE, succeeded=False, item_id=2, now=future)

    reference = NOW.astimezone(timezone(timedelta(hours=offset_hours)))
    snapshot = processing_health_snapshot(now=reference)
    step = snapshot["steps"][YOUTUBE]

    assert snapshot["generated_at"] == reference.isoformat()
    assert step["successes"] == 2
    assert step["failures"] == 2
    assert step["last_failure_at"] == future.isoformat()
    assert step["failing_since"] == future.isoformat()
    assert step["failing_items"] == 1


@pytest.mark.django_db
def test_failing_since_tracks_failures_after_the_latest_success() -> None:
    _record(YOUTUBE, True, 1, hours_ago=100)
    _record(YOUTUBE, False, 2, hours_ago=50)
    # Retries of the same item count as one failing item.
    _record(YOUTUBE, False, 2, hours_ago=49)
    _record(YOUTUBE, False, 2, hours_ago=47)
    _record(YOUTUBE, False, 3, hours_ago=10)

    youtube = processing_health_snapshot(now=NOW)["steps"]["media_archive_youtube"]

    assert youtube["last_success_at"] == (NOW - timedelta(hours=100)).isoformat()
    assert youtube["last_success_age_seconds"] == 100 * 3600
    assert youtube["last_failure_at"] == (NOW - timedelta(hours=10)).isoformat()
    assert youtube["failing_since"] == (NOW - timedelta(hours=50)).isoformat()
    assert youtube["failing_for_seconds"] == 50 * 3600
    assert youtube["failing_items"] == 2
    assert youtube["failures"] == 1


@pytest.mark.django_db
def test_success_clears_the_failing_state() -> None:
    _record(YOUTUBE, False, 2, hours_ago=50)
    _record(YOUTUBE, False, 3, hours_ago=10)
    _record(YOUTUBE, True, 4, hours_ago=1)

    youtube = processing_health_snapshot(now=NOW)["steps"]["media_archive_youtube"]

    assert youtube["failing_since"] is None
    assert youtube["failing_for_seconds"] == 0
    assert youtube["failing_items"] == 0
    assert youtube["last_success_age_seconds"] == 3600


@pytest.mark.django_db(transaction=True)
def test_pruning_failure_preserves_committed_success(monkeypatch, caplog) -> None:
    monkeypatch.setattr("archive.processing_health.timezone.now", lambda: NOW)
    _record(YOUTUBE, False, 2, hours_ago=1)
    calls = []

    def fail_pruning(*, cutoff, using):
        calls.append((cutoff, using, connection.in_atomic_block))
        raise DatabaseError("synthetic prune failure")

    monkeypatch.setattr("archive.processing_health._prune_events", fail_pruning)
    with transaction.atomic():
        _record(YOUTUBE, True, 3, hours_ago=0)

    assert ProcessingEvent.objects.filter(step=YOUTUBE, succeeded=True, occurred_at=NOW).exists()
    state = ProcessingStepState.objects.get(step=YOUTUBE)
    assert state.last_success_at == NOW
    assert state.failing_since is None
    assert not ProcessingFailureItem.objects.filter(step=YOUTUBE).exists()
    assert calls == [(NOW - timedelta(days=30), "default", False)]
    assert "Could not prune expired processing health events" in caplog.messages
    assert "Could not record processing health" not in caplog.text


@pytest.mark.django_db(databases=["default", "secondary"], transaction=True)
def test_delayed_outcome_prunes_on_its_database_without_resetting_the_streak(monkeypatch):
    using = "secondary"
    clock = NOW
    monkeypatch.setattr("archive.processing_health.timezone.now", lambda: clock)
    failure_at = NOW - timedelta(hours=1)
    old_success_at = NOW - timedelta(days=40)
    record_step_outcome(YOUTUBE, succeeded=False, item_id=1, now=failure_at, using=using)
    before = processing_health_snapshot(NOW, using=using)["steps"][YOUTUBE]

    events = ProcessingEvent.objects.using(using)
    expires_before_commit = events.create(
        step=YOUTUBE, succeeded=True, occurred_at=NOW - timedelta(days=30)
    )
    sentinel = ProcessingEvent.objects.create(
        step=YOUTUBE, succeeded=True, occurred_at=old_success_at
    )

    with transaction.atomic(using=using):
        record_step_outcome(YOUTUBE, succeeded=True, item_id=2, now=old_success_at, using=using)
        assert events.filter(item_id=2, occurred_at=old_success_at).exists()
        clock = NOW + timedelta(seconds=1)

    assert not events.filter(item_id=2).exists()
    assert not events.filter(pk=expires_before_commit.pk).exists()
    assert ProcessingEvent.objects.filter(pk=sentinel.pk).exists()
    assert processing_health_snapshot(NOW, using=using)["steps"][YOUTUBE] == before


@pytest.mark.django_db(transaction=True)
def test_events_are_pruned_after_retention_but_state_is_kept(monkeypatch) -> None:
    monkeypatch.setattr("archive.processing_health.timezone.now", lambda: NOW)
    _record(YOUTUBE, True, 1, hours_ago=31 * 24)
    _record(ProcessingStep.METADATA, True, 2, hours_ago=0)

    assert not ProcessingEvent.objects.filter(step=YOUTUBE).exists()
    youtube = processing_health_snapshot(now=NOW)["steps"]["media_archive_youtube"]
    assert youtube["last_success_age_seconds"] == 31 * 24 * 3600


@pytest.mark.django_db(transaction=True)
def test_pruning_compacts_the_events_of_an_ongoing_failure_streak(monkeypatch) -> None:
    monkeypatch.setattr("archive.processing_health.timezone.now", lambda: NOW)
    _record(YOUTUBE, True, 1, hours_ago=40 * 24)
    _record(YOUTUBE, False, 2, hours_ago=39 * 24)
    _record(YOUTUBE, False, 3, hours_ago=38 * 24)
    _record(ProcessingStep.METADATA, True, 4, hours_ago=37 * 24)
    _record(ProcessingStep.METADATA, False, 5, hours_ago=36 * 24)
    _record(ProcessingStep.METADATA, True, 6, hours_ago=0)

    youtube = processing_health_snapshot(now=NOW)["steps"]["media_archive_youtube"]
    assert youtube["failing_items"] == 2
    assert youtube["failing_for_seconds"] == 39 * 24 * 3600
    # Events before the streak and of recovered steps still age out.
    assert list(ProcessingEvent.objects.values_list("item_id", flat=True)) == [6]
    assert set(
        ProcessingFailureItem.objects.filter(step=YOUTUBE).values_list("item_id", flat=True)
    ) == {2, 3}


@pytest.mark.django_db
def test_recording_errors_do_not_reach_the_processing_path(monkeypatch, caplog) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr("archive.processing_health._record_step_outcome", broken)

    record_step_outcome(YOUTUBE, succeeded=True, item_id=1)

    assert "Could not record processing health" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_metadata_commits_when_health_write_and_diagnostic_both_fail(monkeypatch) -> None:
    item = Item.objects.create(original_url="https://example.com/article")

    observations = []

    def fail_event_save(event, *args, **kwargs):
        saved_item = Item.objects.get(pk=item.pk)
        observations.append((connection.in_atomic_block, saved_item.enrichment_status))
        raise DatabaseError("synthetic health write failure")

    diagnostic = Mock(side_effect=RuntimeError("synthetic logging failure"))
    monkeypatch.setattr(
        "archive.services.extract_metadata_from_url",
        lambda url, timeout: ExtractedMetadata(title="Synthetic title"),
    )
    monkeypatch.setattr(ProcessingEvent, "save", fail_event_save)
    monkeypatch.setattr("archive.processing_health.logger.exception", diagnostic)

    assert _enrich_item_metadata_fields(item) is True

    assert observations == [(True, EnrichmentStatus.COMPLETE)]
    assert not connection.in_atomic_block
    item.refresh_from_db()
    assert item.enrichment_status == EnrichmentStatus.COMPLETE
    assert item.title == "Synthetic title"
    assert not ProcessingStepState.objects.filter(step=ProcessingStep.METADATA).exists()
    assert not ProcessingEvent.objects.exists()
    diagnostic.assert_called_once_with(
        "Could not record processing health for step %s", ProcessingStep.METADATA
    )


@pytest.mark.django_db
def test_health_endpoint_is_public_and_exposes_counts_only(client) -> None:
    item = Item.objects.create(
        original_url="https://www.youtube.com/watch?v=secret123",
        title="Private looking title",
        kind=ItemKind.VIDEO,
    )
    record_step_outcome(YOUTUBE, succeeded=False, item_id=item.pk)

    response = client.get("/api/health/")

    assert response.status_code == 200
    assert response["Content-Type"] == "application/json"
    assert response["Cache-Control"] == "no-store"
    payload = response.json()
    assert set(payload) == {"generated_at", "window_hours", "worker", "steps"}
    assert set(payload["steps"]["media_archive_youtube"]) == STEP_KEYS
    assert payload["steps"]["media_archive_youtube"]["failures"] == 1
    assert payload["steps"]["media_archive_youtube"]["failing_items"] == 1
    body = response.content.decode()
    assert "secret123" not in body
    assert "Private looking title" not in body


@pytest.mark.django_db
def test_health_endpoint_rejects_writes(client) -> None:
    assert client.post("/api/health/").status_code == 405


@pytest.mark.django_db
def test_health_endpoint_query_count_is_bounded(client, django_assert_num_queries) -> None:
    for item_id in range(20):
        for step in ProcessingStep.values:
            record_step_outcome(step, succeeded=False, item_id=item_id)

    with django_assert_num_queries(5):
        assert client.get("/api/health/").status_code == 200


@pytest.mark.django_db
def test_media_archive_step_splits_youtube_pages_from_other_sources() -> None:
    youtube_page = Item(original_url="https://youtu.be/demo123", kind=ItemKind.VIDEO)
    youtube_media = Item(
        original_url="https://conference.example/talk",
        media_url="https://www.youtube.com/watch?v=demo123",
        kind=ItemKind.VIDEO,
    )
    direct_audio = Item(
        original_url="https://example.com/episode",
        audio_url="https://cdn.example.com/episode.mp3",
        kind=ItemKind.PODCAST_EPISODE,
    )

    assert media_archive_step(youtube_page) == YOUTUBE
    assert media_archive_step(youtube_media) == YOUTUBE
    assert media_archive_step(direct_audio) == ProcessingStep.MEDIA_ARCHIVE_OTHER


@pytest.mark.django_db
def test_youtube_archival_failure_is_recorded(monkeypatch) -> None:
    item = Item.objects.create(original_url="https://youtu.be/demo123", kind=ItemKind.VIDEO)

    def fail(item, timeout):
        raise RuntimeError("HTTP Error 403: Forbidden")

    monkeypatch.setattr("archive.services.archive_item_audio", fail)

    assert enrich_item_media_archive(item) is False

    event = ProcessingEvent.objects.get()
    assert (event.step, event.succeeded, event.item_id) == (YOUTUBE, False, item.pk)
    assert ProcessingStepState.objects.get(step=YOUTUBE).failing_since is not None


@pytest.mark.django_db(transaction=True)
def test_other_media_archival_success_is_recorded(monkeypatch) -> None:
    item = Item.objects.create(
        original_url="https://example.com/video.mp4",
        media_url="https://example.com/video.mp4",
        kind=ItemKind.VIDEO,
    )
    fake_video_download(monkeypatch, item)

    assert enrich_item_media_archive(item) is True

    event = ProcessingEvent.objects.get()
    assert (event.step, event.succeeded) == (ProcessingStep.MEDIA_ARCHIVE_OTHER, True)


@pytest.mark.django_db
def test_media_archival_without_an_attempt_records_nothing() -> None:
    item = Item.objects.create(original_url="https://example.com/article", kind=ItemKind.ARTICLE)

    assert enrich_item_media_archive(item) is True

    assert not ProcessingEvent.objects.exists()


@pytest.mark.django_db
def test_metadata_failure_is_recorded(monkeypatch) -> None:
    item = Item.objects.create(original_url="https://www.example.com/blocked")

    def blocked(url, timeout):
        raise RuntimeError("HTTP 403 while fetching metadata")

    monkeypatch.setattr("archive.services.extract_metadata_from_url", blocked)
    monkeypatch.setattr("archive.services.enrich_item_summaries", lambda **kwargs: True)
    monkeypatch.setattr("archive.services.enrich_item_article_audio", lambda **kwargs: True)

    enrich_item_metadata(item)

    assert ProcessingEvent.objects.filter(
        step=ProcessingStep.METADATA, succeeded=False, item_id=item.pk
    ).exists()


@pytest.mark.django_db
def test_seed_migration_starts_youtube_clock_at_newest_archived_youtube_item() -> None:
    seed = importlib.import_module(
        "archive.migrations.0017_seed_youtube_media_archive_success"
    ).seed_youtube_media_archive_success
    Item.objects.create(
        original_url="https://youtu.be/older",
        archived_audio_path="items/1/audio/source.mp3",
        shared_at=NOW - timedelta(days=20),
    )
    Item.objects.create(
        original_url="https://conference.example/talk",
        media_url="https://www.youtube.com/watch?v=newer",
        archived_audio_path="items/2/audio/source.mp3",
        shared_at=NOW - timedelta(days=5),
    )
    Item.objects.create(
        original_url="https://example.com/episode",
        audio_url="https://cdn.example.com/episode.mp3",
        archived_audio_path="items/3/audio/source.mp3",
        shared_at=NOW - timedelta(days=1),
    )
    Item.objects.create(
        original_url="https://youtu.be/unarchived", shared_at=NOW - timedelta(hours=1)
    )

    seed(django_apps, SimpleNamespace(connection=connection))

    state = ProcessingStepState.objects.get(step=YOUTUBE)
    assert state.last_success_at == NOW - timedelta(days=5)
    assert state.failing_since is None


@pytest.mark.django_db
@pytest.mark.parametrize("newer_success", [False, True])
def test_older_outcome_cannot_reverse_newer_projection(newer_success) -> None:
    _record(YOUTUBE, newer_success, 1, hours_ago=1)
    before = processing_health_snapshot(NOW)["steps"][YOUTUBE]
    _record(YOUTUBE, not newer_success, 2, hours_ago=2)
    after = processing_health_snapshot(NOW)["steps"][YOUTUBE]
    for key in STEP_KEYS - {"successes", "failures"}:
        assert after[key] == before[key]
    assert ProcessingEvent.objects.filter(step=YOUTUBE).count() == 2
    assert after["successes"] == after["failures"] == 1


@pytest.mark.django_db
@pytest.mark.parametrize("success_first", [False, True])
def test_equal_timestamp_success_wins_and_failures_remain_events(success_first) -> None:
    for success in (success_first, not success_first):
        record_step_outcome(YOUTUBE, succeeded=success, item_id=1, now=NOW)
    record_step_outcome(YOUTUBE, succeeded=False, item_id=2, now=NOW)
    state = processing_health_snapshot(NOW)["steps"][YOUTUBE]
    assert state["failing_since"] is None
    assert state["failing_items"] == 0
    assert state["last_success_at"] == NOW.isoformat()
    assert state["last_failure_at"] == NOW.isoformat()
    assert ProcessingEvent.objects.filter(step=YOUTUBE).count() == 3


@pytest.mark.django_db
def test_equal_failure_observations_keep_distinct_streak_membership() -> None:
    for item_id in (1, 1, 2):
        record_step_outcome(YOUTUBE, succeeded=False, item_id=item_id, now=NOW)
    assert processing_health_snapshot(NOW)["steps"][YOUTUBE]["failing_items"] == 2


@pytest.mark.parametrize("restart", [False, True])
def test_snapshot_is_one_wal_read_transaction(tmp_path, restart) -> None:
    import os
    import subprocess
    import sys
    from pathlib import Path

    script = r"""
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
import django
django.setup()
from django.conf import settings
from django.core.management import call_command
from django.db import connection
from archive.processing_health import processing_health_snapshot, record_step_outcome

call_command('migrate', verbosity=0)
with connection.cursor() as cursor:
    cursor.execute('PRAGMA journal_mode=WAL')
    assert cursor.fetchone()[0] == 'wal'
now = datetime(2026, 11, 7, 12, tzinfo=UTC)
record_step_outcome('summary', succeeded=False, item_id=1, now=now-timedelta(hours=2))
before = processing_health_snapshot(now)
writer = sqlite3.connect(settings.DATABASES['default']['NAME'], timeout=2)
changed = False
restart = sys.argv[1] == 'True'
def interleave(execute, sql, params, many, context):
    global changed
    if not changed and 'SELECT' in sql and 'archive_processingevent' in sql:
        changed = True
        stamp = connection.ops.adapt_datetimefield_value(now - timedelta(hours=1))
        with writer:
            writer.execute(
                'UPDATE archive_processingstepstate '
                'SET last_success_at=?, failing_since=NULL WHERE step=?', (stamp, 'summary'))
            writer.execute('DELETE FROM archive_processingfailureitem WHERE step=?', ('summary',))
            writer.execute(
                'INSERT INTO archive_processingevent (step,succeeded,item_id,occurred_at) '
                'VALUES (?,?,?,?)', ('summary', True, 2, stamp))
            if restart:
                writer.execute(
                    'UPDATE archive_processingstepstate '
                    'SET last_failure_at=?, failing_since=? WHERE step=?',
                    (stamp, stamp, 'summary'))
                for pk in (2, 3):
                    writer.execute(
                        'INSERT INTO archive_processingfailureitem (step,item_id) VALUES (?,?)',
                        ('summary', pk))
        assert not writer.in_transaction
    return execute(sql, params, many, context)
with connection.execute_wrapper(interleave):
    observed = processing_health_snapshot(now)
assert changed, 'writer interleaving never ran'
assert observed == before, (observed, before)
assert connection.get_autocommit()
after = processing_health_snapshot(now)['steps']['summary']
assert after['successes'] == 1
assert after['failing_items'] == (2 if restart else 0)
# Errors also release the read transaction and restore autocommit.
def broken(execute, sql, params, many, context):
    if 'SELECT' in sql and 'archive_processingevent' in sql:
        raise RuntimeError('synthetic read failure')
    return execute(sql, params, many, context)
try:
    with connection.execute_wrapper(broken):
        processing_health_snapshot(now)
except RuntimeError:
    pass
else:
    raise AssertionError('synthetic failure did not execute')
assert connection.get_autocommit()
assert not connection.connection.in_transaction
writer.close()
connection.close()
"""
    env = os.environ.copy()
    env.update(
        DJANGO_SETTINGS_MODULE="config.settings.test",
        DJANGO_DB_PATH=str(tmp_path / "health.sqlite3"),
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(restart)],
        env=env,
        cwd=Path(__file__).resolve().parents[1] / "src" / "django",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.django_db(transaction=True)
def test_retention_backlog_drains_in_bounded_batches_without_changing_health(monkeypatch) -> None:
    # A long-running streak outlives the event history that supplied its members.
    monkeypatch.setattr("archive.processing_health.timezone.now", lambda: NOW - timedelta(days=40))
    _record(YOUTUBE, False, 7, hours_ago=40 * 24)
    monkeypatch.setattr("archive.processing_health.timezone.now", lambda: NOW)
    old = NOW - timedelta(days=31)
    backlog = ProcessingEvent.objects.bulk_create(
        ProcessingEvent(step=YOUTUBE, succeeded=False, item_id=7, occurred_at=old)
        for _ in range(204)
    )
    cutoff = NOW - timedelta(days=30)
    previous_ids = list(
        ProcessingEvent.objects.filter(occurred_at__lt=cutoff)
        .order_by("occurred_at", "pk")
        .values_list("pk", flat=True)
    )
    assert len(previous_ids) == len(backlog) + 1
    expected = None
    for remaining in (105, 5, 0):
        _record(ProcessingStep.METADATA, True, 8, hours_ago=0)
        expired_ids = list(
            ProcessingEvent.objects.filter(occurred_at__lt=cutoff)
            .order_by("occurred_at", "pk")
            .values_list("pk", flat=True)
        )
        assert len(expired_ids) == remaining
        assert expired_ids == previous_ids[100:]
        previous_ids = expired_ids
        observed = processing_health_snapshot(NOW)["steps"][YOUTUBE]
        if expected is None:
            expected = observed
        assert observed == expected
        assert observed["failing_items"] == 1
        assert observed["failures"] == 0
        assert observed["failing_since"] == (NOW - timedelta(days=40)).isoformat()
    assert ProcessingEvent.objects.filter(occurred_at=NOW).count() == 3
