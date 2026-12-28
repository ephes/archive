from __future__ import annotations

from django.core.files.storage import storages
from django.db import models
from django.db.models.functions import Coalesce
from django.db.models.lookups import Exact
from django.urls import reverse
from django.utils import timezone

from archive.capture_identity import capture_url_digest


class ItemKind(models.TextChoices):
    PODCAST_EPISODE = "podcast_episode", "Podcast episode"
    VIDEO = "video", "Video"
    ARTICLE = "article", "Article"
    SOCIAL_POST = "social_post", "Social post"
    QUOTE = "quote", "Quote"
    LINK = "link", "Link"


class PodcastFeedPolicy(models.TextChoices):
    AUTO = "auto", "Automatic"
    INCLUDE = "include", "Include"
    EXCLUDE = "exclude", "Exclude"


class EnrichmentStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    PROCESSING = "processing", "Processing"
    COMPLETE = "complete", "Complete"
    FAILED = "failed", "Failed"


# An item's processing steps in the order the worker runs them. Each has the fields
# ``<step>_status`` and ``<step>_error``.
ITEM_STEPS = ("enrichment", "media_archive", "transcript", "summary", "article_audio")
ITEM_STEP_STATUS_FIELDS = tuple(f"{step}_status" for step in ITEM_STEPS)

# Shared links often carry long tracking parameters. This is also the longest URL
# Django's URLValidator accepts.
MAX_URL_LENGTH = 2048


def article_audio_storage():
    return storages["archive_media"]


class ItemQuerySet(models.QuerySet):
    """Keep persisted capture identities in sync through ordinary ORM writes."""

    def update(self, **kwargs):
        if "original_url" in kwargs:
            if isinstance(kwargs["original_url"], str):
                kwargs["capture_url_digest"] = capture_url_digest(kwargs["original_url"])
            elif "capture_url_digest" not in kwargs:
                raise ValueError("URL expression updates require a matching capture_url_digest")
        # Django also calls update() with CASE expressions for bulk_update().
        visibility = kwargs.get("is_public")
        if "is_public" not in kwargs and "published_at" in kwargs:
            visibility = models.F("is_public")
        is_expression = hasattr(visibility, "resolve_expression")
        if visibility is True or is_expression:
            date = kwargs.get("published_at", models.F("published_at"))
            shared = kwargs.get("shared_at", models.F("shared_at"))
            date_field = self.model._meta.get_field("published_at")
            if not hasattr(date, "resolve_expression"):
                date = models.Value(date, output_field=date_field)
            if not hasattr(shared, "resolve_expression"):
                shared = models.Value(shared, output_field=date_field)
            publication_date = Coalesce(date, shared, output_field=date_field)
            if is_expression:
                publication_date = models.Case(
                    models.When(Exact(visibility, True), then=publication_date),
                    default=date,
                    output_field=date_field,
                )
            kwargs["published_at"] = publication_date
        return super().update(**kwargs)

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        if update_conflicts and update_fields is not None:
            update_fields = set(update_fields)
            if "is_public" in update_fields and "published_at" not in update_fields:
                raise ValueError(
                    "Conflict updates of is_public require published_at in update_fields. "
                    "Use bulk_update() to preserve stored publication dates."
                )
        objs = list(objs)
        for obj in objs:
            obj.capture_url_digest = capture_url_digest(obj.original_url)
            if obj.is_public and obj.published_at is None:
                obj.published_at = obj.shared_at
        if update_fields is not None and "original_url" in update_fields:
            update_fields = set(update_fields) | {"capture_url_digest"}
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )

    def bulk_update(self, objs, fields, batch_size=None):
        objs = list(objs)
        fields = set(fields)
        if "original_url" in fields:
            for obj in objs:
                obj.capture_url_digest = capture_url_digest(obj.original_url)
            fields.add("capture_url_digest")
        return super().bulk_update(objs, fields, batch_size=batch_size)


class Item(models.Model):
    objects = ItemQuerySet.as_manager()

    kind = models.CharField(
        max_length=32,
        choices=ItemKind.choices,
        default=ItemKind.LINK,
    )
    classification_engine_version = models.PositiveSmallIntegerField(default=1)
    classification_rule = models.CharField(max_length=64, blank=True)
    classification_evidence = models.JSONField(default=dict, blank=True)
    podcast_feed_policy = models.CharField(
        max_length=16,
        choices=PodcastFeedPolicy.choices,
        default=PodcastFeedPolicy.AUTO,
    )
    enrichment_status = models.CharField(
        max_length=16,
        choices=EnrichmentStatus.choices,
        default=EnrichmentStatus.PENDING,
    )
    summary_status = models.CharField(
        max_length=16,
        choices=EnrichmentStatus.choices,
        default=EnrichmentStatus.PENDING,
    )
    transcript_status = models.CharField(
        max_length=16,
        choices=EnrichmentStatus.choices,
        default=EnrichmentStatus.PENDING,
    )
    media_archive_status = models.CharField(
        max_length=16,
        choices=EnrichmentStatus.choices,
        default=EnrichmentStatus.COMPLETE,
    )
    article_audio_status = models.CharField(
        max_length=16,
        choices=EnrichmentStatus.choices,
        default=EnrichmentStatus.COMPLETE,
    )
    is_public = models.BooleanField(default=True)
    original_url = models.URLField(max_length=MAX_URL_LENGTH)
    capture_url_digest = models.CharField(max_length=64, default="", db_default="", editable=False)
    title = models.CharField(max_length=500, blank=True)
    shared_at = models.DateTimeField(default=timezone.now, db_index=True)
    published_at = models.DateTimeField(blank=True, null=True)
    short_summary = models.TextField(blank=True)
    long_summary = models.TextField(blank=True)
    transcript = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    tags = models.TextField(blank=True)
    audio_url = models.URLField(max_length=MAX_URL_LENGTH, blank=True)
    media_url = models.URLField(max_length=MAX_URL_LENGTH, blank=True)
    source = models.CharField(max_length=255, blank=True)
    author = models.CharField(max_length=255, blank=True)
    original_published_at = models.DateTimeField(blank=True, null=True)
    enrichment_error = models.TextField(blank=True)
    summary_error = models.TextField(blank=True)
    transcript_error = models.TextField(blank=True)
    media_archive_error = models.TextField(blank=True)
    article_audio_error = models.TextField(blank=True)
    processing_started_at = models.DateTimeField(blank=True, null=True, db_index=True)
    # db_default keeps inserts of an older release working after the migration.
    # A due retry time restarts metadata extraction whatever the status says; rows
    # without one (all rows from before these fields) are never retried.
    enrichment_retry_count = models.PositiveSmallIntegerField(default=0, db_default=0)
    enrichment_retry_at = models.DateTimeField(blank=True, null=True)
    summary_retry_count = models.PositiveSmallIntegerField(default=0)
    summary_retry_at = models.DateTimeField(blank=True, null=True)
    media_archive_retry_count = models.PositiveSmallIntegerField(default=0)
    media_archive_retry_at = models.DateTimeField(blank=True, null=True)
    short_summary_generated = models.BooleanField(default=False)
    long_summary_generated = models.BooleanField(default=False)
    tags_generated = models.BooleanField(default=False)
    transcript_generated = models.BooleanField(default=False)
    # The generated transcript belongs to an audio source the item no longer has. It stays
    # until the transcript of the current source replaces it.
    transcript_outdated = models.BooleanField(default=False, db_default=False)
    archived_audio_path = models.CharField(max_length=500, blank=True)
    archived_audio_content_type = models.CharField(max_length=100, blank=True)
    archived_audio_size_bytes = models.PositiveBigIntegerField(default=0)
    archived_video_path = models.CharField(max_length=500, blank=True)
    archived_video_content_type = models.CharField(max_length=100, blank=True)
    archived_video_size_bytes = models.PositiveBigIntegerField(default=0)
    article_audio_generated = models.BooleanField(default=False)
    article_audio_job_id = models.CharField(max_length=64, blank=True)
    article_audio_artifact_path = models.CharField(max_length=500, blank=True)
    article_audio_file = models.FileField(
        storage=article_audio_storage,
        upload_to="article-audio",
        max_length=500,
        blank=True,
        null=True,
    )
    article_audio_size_bytes = models.PositiveBigIntegerField(blank=True, null=True)
    article_audio_content_type = models.CharField(max_length=100, blank=True, null=True)
    # When to poll the job, or to submit again after a failed submission.
    article_audio_poll_at = models.DateTimeField(blank=True, null=True)
    article_audio_retry_count = models.PositiveSmallIntegerField(default=0, db_default=0)
    # A Voxhelm batch transcription job in flight: the worker polls it later instead
    # of waiting, and never uploads the audio again while the job id is stored.
    transcript_job_id = models.CharField(max_length=64, blank=True, default="", db_default="")
    # The job's task_ref, which fingerprints the transcription source it was made for.
    transcript_job_ref = models.CharField(max_length=128, blank=True, default="", db_default="")
    transcript_job_submitted_at = models.DateTimeField(blank=True, null=True)
    # When to poll the job, or to transcribe again after a failed attempt.
    transcript_poll_at = models.DateTimeField(blank=True, null=True)
    # Failed attempts. With a transcription service that may charge, an attempt that
    # never reached the service is not counted.
    transcript_retry_count = models.PositiveSmallIntegerField(default=0, db_default=0)

    class Meta:
        ordering = ("-shared_at", "-id")
        indexes = [
            models.Index(
                fields=["shared_at"],
                condition=models.Q(is_public=True),
                name="archive_public_week_order",
            ),
            models.Index(
                fields=["-published_at", "-id"],
                condition=models.Q(is_public=True, published_at__isnull=False),
                name="archive_public_feed_order",
            ),
            models.Index(
                fields=["capture_url_digest", "shared_at"], name="archive_capture_digest_time"
            ),
        ]

    def __str__(self) -> str:
        return self.display_title

    @property
    def display_title(self) -> str:
        return self.title or self.original_url

    @property
    def feed_description(self) -> str:
        if self.short_summary.strip():
            return self.short_summary.strip()
        if self.notes.strip():
            return self.notes.strip()
        if self.source.strip():
            return f"Archived from {self.source.strip()}."
        return f"Archived {self.get_kind_display().lower()}: {self.original_url}"

    @property
    def feed_published_at(self):
        return self.published_at or self.shared_at

    @property
    def has_required_feed_metadata(self) -> bool:
        return bool(self.title.strip())

    def get_absolute_url(self) -> str:
        return reverse("archive:item-detail", kwargs={"pk": self.pk})

    @property
    def tag_list(self) -> list[str]:
        raw_tags = self.tags.replace(",", "\n").splitlines()
        return [tag.strip() for tag in raw_tags if tag.strip()]

    @property
    def has_transcript(self) -> bool:
        return bool(self.transcript.strip())

    @property
    def has_current_transcript(self) -> bool:
        return self.has_transcript and not self.transcript_outdated

    @property
    def has_generated_article_audio(self) -> bool:
        return bool(self.article_audio_artifact_path.strip())

    @property
    def has_archived_audio(self) -> bool:
        return bool(self.archived_audio_path.strip())

    @property
    def has_archived_video(self) -> bool:
        return bool(self.archived_video_path.strip())

    @property
    def archived_audio_url(self) -> str:
        if not self.has_archived_audio:
            return ""
        return reverse("archive:item-archived-audio", kwargs={"pk": self.pk})

    @property
    def has_stable_audio_enclosure(self) -> bool:
        return self.has_archived_audio

    @property
    def stable_audio_enclosure_url(self) -> str:
        return self.archived_audio_url

    @property
    def stable_audio_content_type(self) -> str:
        if not self.has_stable_audio_enclosure:
            return ""
        return self.archived_audio_content_type or "audio/mpeg"

    @property
    def stable_audio_size_bytes(self) -> int:
        if not self.has_stable_audio_enclosure:
            return 0
        return self.archived_audio_size_bytes

    @property
    def playback_audio_url(self) -> str:
        if self.has_stable_audio_enclosure:
            return self.stable_audio_enclosure_url
        if self.has_generated_article_audio:
            return reverse("archive:item-article-audio", kwargs={"pk": self.pk})
        return self.audio_url

    @property
    def has_playable_audio(self) -> bool:
        return bool(self.playback_audio_url)

    def save(self, *args, **kwargs) -> None:
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            kwargs["update_fields"] = update_fields
            if not update_fields:
                return super().save(*args, **kwargs)

        if update_fields is None or "original_url" in update_fields:
            self.capture_url_digest = capture_url_digest(self.original_url)
            if update_fields is not None:
                update_fields.add("capture_url_digest")

        if self.is_public and self.published_at is None:
            self.published_at = self.shared_at
            if update_fields is not None:
                update_fields.add("published_at")

        target_processing_started_at = self._processing_started_at_value()
        if self.processing_started_at != target_processing_started_at:
            self.processing_started_at = target_processing_started_at
            if update_fields is not None:
                update_fields.add("processing_started_at")
        super().save(*args, **kwargs)

    def _processing_started_at_value(self):
        if self.has_processing_status():
            return self.processing_started_at or timezone.now()
        return None

    def has_processing_status(self) -> bool:
        return any(
            getattr(self, field) == EnrichmentStatus.PROCESSING for field in ITEM_STEP_STATUS_FIELDS
        )


class PendingArchiveMediaUpload(models.Model):
    """A durable reservation protecting an upload until publication or compensation.

    ``owner_item_id``/``owner_attempt`` record the item and the processing attempt
    (``Item.processing_started_at``) whose publication fence the upload must pass.
    Once that attempt is no longer the item's current one, the upload can never be
    published and the reservation is provably retired. Reservations without an
    owner attempt (legacy rows, unclaimed direct callers) are never auto-retired.
    """

    prefix = models.CharField(max_length=512, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    owner_item_id = models.BigIntegerField(blank=True, null=True)
    owner_attempt = models.DateTimeField(blank=True, null=True)


class ProcessingStep(models.TextChoices):
    """Worker processing steps reported by the processing health endpoint.

    Media archival is split by source: ``media_archive_youtube`` covers YouTube
    pages downloaded through yt-dlp, ``media_archive_other`` everything else.
    """

    METADATA = "metadata"
    MEDIA_ARCHIVE_YOUTUBE = "media_archive_youtube"
    MEDIA_ARCHIVE_OTHER = "media_archive_other"
    TRANSCRIPT = "transcript"
    SUMMARY = "summary"
    ARTICLE_AUDIO = "article_audio"


class ProcessingStepState(models.Model):
    """The latest outcome of one processing step, kept for as long as the step exists."""

    step = models.CharField(max_length=32, choices=ProcessingStep.choices, primary_key=True)
    last_success_at = models.DateTimeField(blank=True, null=True)
    last_failure_at = models.DateTimeField(blank=True, null=True)
    # The first failure after the latest success; cleared by the next success.
    failing_since = models.DateTimeField(blank=True, null=True)


class ProcessingEvent(models.Model):
    """One attempted run of a processing step; pruned after a retention window."""

    step = models.CharField(max_length=32, choices=ProcessingStep.choices)
    succeeded = models.BooleanField()
    item_id = models.PositiveIntegerField(blank=True, null=True)
    occurred_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=["occurred_at"], name="archive_proc_event_time"),
            models.Index(
                fields=["step", "succeeded", "occurred_at"], name="archive_proc_event_step"
            ),
        ]


class ProcessingFailureItem(models.Model):
    """Exact membership of an ongoing streak, bounded by distinct failed items."""

    step = models.CharField(max_length=32, choices=ProcessingStep.choices)
    item_id = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["step", "item_id"], name="archive_failure_step_item")
        ]


class WorkerHeartbeat(models.Model):
    """When the background worker last showed that it is running (a single row)."""

    seen_at = models.DateTimeField()
