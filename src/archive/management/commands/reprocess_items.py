from __future__ import annotations

from datetime import datetime, timedelta
from itertools import count, islice

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from archive.media_archival import can_archive_audio
from archive.models import EnrichmentStatus, Item, ItemKind
from archive.services import summary_generation_needed
from archive.transcriptions import can_transcribe_item

STEPS = ("summary", "media_archive", "transcript", "article_audio")
MAX_SELECTED_ITEMS = 10_000
HOLD_ARTICLE_AUDIO_ERROR = (
    "Held by reprocess_items --hold-article-audio; "
    "release with reprocess_items --only article_audio"
)
STATUS_FIELDS = (
    "enrichment_status",
    "summary_status",
    "transcript_status",
    "media_archive_status",
    "article_audio_status",
)
IN_FLIGHT = Q(
    *(Q(**{field: EnrichmentStatus.PROCESSING}) for field in STATUS_FIELDS), _connector=Q.OR
)


def parse_item_ids(tokens: list[str]) -> list[int]:
    """Parse ``318`` / ``152-176`` into at most 10,000 sorted, unique item ids."""
    ids: set[int] = set()
    for token in tokens:
        for part in token.split(","):
            part = part.strip()
            if not part:
                continue
            start_text, separator, end_text = part.partition("-")
            try:
                start = int(start_text)
                end = int(end_text) if separator else start
            except ValueError as exc:
                raise CommandError(f"Invalid item id or range: {part!r}") from exc
            if start < 1 or end < start:
                raise CommandError(f"Invalid item id or range: {part!r}")
            range_size = end - start + 1
            if range_size > MAX_SELECTED_ITEMS:
                raise CommandError(f"--ids selects more than {MAX_SELECTED_ITEMS:,} unique items.")
            if len(ids) + range_size > MAX_SELECTED_ITEMS:
                # Only near the cap: count already selected ids in the range, iterating
                # over the smaller side (both are bounded by the cap).
                if range_size <= len(ids):
                    candidates = islice(count(start), range_size)
                    overlap = sum(item_id in ids for item_id in candidates)
                else:
                    overlap = sum(start <= item_id <= end for item_id in ids)
                if len(ids) + range_size - overlap > MAX_SELECTED_ITEMS:
                    raise CommandError(
                        f"--ids selects more than {MAX_SELECTED_ITEMS:,} unique items."
                    )
            ids.update(range(start, end + 1))
    if not ids:
        raise CommandError("No item ids given.")
    return sorted(ids)


class Command(BaseCommand):
    help = (
        "Re-queue one failed processing step for specific items so the worker retries it. "
        "Only the named step is reset; other steps and metadata stay untouched."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--ids",
            nargs="+",
            required=True,
            help=(
                "Item ids and inclusive ranges, e.g. --ids 318 152-176; at most 10,000 unique ids."
            ),
        )
        parser.add_argument(
            "--only",
            choices=STEPS,
            required=True,
            help="The single step to re-queue.",
        )
        parser.add_argument(
            "--stagger",
            type=int,
            default=0,
            help=(
                "Seconds between the scheduled retry times of consecutive items, so the "
                "worker does not hit an upstream API with all of them at once. Default 0. "
                "Not available for article_audio."
            ),
        )
        parser.add_argument(
            "--hold-article-audio",
            action="store_true",
            help=(
                "With --only summary: mark the pending, not yet submitted article audio of "
                "re-queued articles as failed so a successful summary does not start paid "
                "text-to-speech. Release later with --only article_audio."
            ),
        )
        parser.add_argument(
            "--regenerate",
            action="store_true",
            help=(
                "With --only transcript: also re-queue complete transcripts the archive "
                "generated itself, clearing the stored text so the worker transcribes again. "
                "With --only summary: also re-queue complete summaries the archive generated "
                "and can refresh from a transcript; the old ones stay until new ones succeed. "
                "Text entered by hand is never touched."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would change without writing anything.",
        )

    def handle(self, *args, **options) -> None:
        step: str = options["only"]
        stagger: int = options["stagger"]
        dry_run: bool = options["dry_run"]
        hold_article_audio: bool = options["hold_article_audio"]
        regenerate: bool = options["regenerate"]
        if stagger < 0:
            raise CommandError("--stagger must be zero or positive.")
        if hold_article_audio and step != "summary":
            raise CommandError("--hold-article-audio only applies to --only summary.")
        if stagger and step == "article_audio":
            # The worker runs pending article audio whenever it processes the item for
            # another step, so a poll time cannot reliably delay it.
            raise CommandError("--stagger does not apply to --only article_audio.")
        if stagger and step == "transcript":
            # Transcription has no retry time: the worker claims every pending transcript.
            raise CommandError("--stagger does not apply to --only transcript.")
        if regenerate and step not in {"transcript", "summary"}:
            raise CommandError("--regenerate only applies to --only transcript or summary.")
        if regenerate and stagger:
            # A complete summary is re-queued as pending, which has no retry time.
            raise CommandError("--stagger does not apply to --regenerate.")

        item_ids = parse_item_ids(options["ids"])
        items = Item.objects.in_bulk(item_ids)
        now = timezone.now()
        skip_reasons = {
            item_id: _skip_reason(item, step, regenerate=regenerate)
            for item_id, item in items.items()
        }
        eligible_count = sum(not reason for reason in skip_reasons.values())
        try:
            # With nonnegative staggering, the last prospective retry bounds all
            # earlier ones. Concurrent skips can only shorten this schedule.
            now + timedelta(seconds=stagger * max(eligible_count - 1, 0))
        except OverflowError as exc:
            raise CommandError(
                "--stagger puts the retry schedule outside the datetime range."
            ) from exc
        prefix = "[dry-run] " if dry_run else ""
        queued = skipped = held = 0
        last_item_id: int | None = None
        mode = "dry-run" if dry_run else "apply"
        caller_transaction = not dry_run and not transaction.get_autocommit()

        def write_receipt(message: str) -> None:
            try:
                self.stdout.write(message)
                self.stdout.flush()
            except (OSError, ValueError) as exc:
                pending = (
                    " Changes are pending in the caller's transaction."
                    if caller_transaction
                    else ""
                )
                raise CommandError(
                    f"Reprocessing output failed. mode={mode} "
                    f"queued={queued} held={held} skipped={skipped} "
                    f"last_item={last_item_id or '-'}.{pending}"
                ) from exc

        for item_id in item_ids:
            last_item_id = item_id
            item = items.get(item_id)
            if item is None:
                skipped += 1
                write_receipt(f"{prefix}item {item_id}: skipped, not found")
                continue
            reason = skip_reasons[item_id]
            if reason:
                skipped += 1
                write_receipt(f"{prefix}item {item_id}: skipped, {reason}")
                continue

            due_at = now + timedelta(seconds=stagger * queued)
            hold = hold_article_audio and _article_audio_holdable(item)
            if not dry_run and not _requeue(item_id, step, due_at, hold, regenerate=regenerate):
                skipped += 1
                write_receipt(f"item {item_id}: skipped, {step} changed concurrently")
                continue
            queued += 1
            if step == "article_audio":
                line = f"{prefix}item {item_id}: article_audio failed -> pending"
            elif step == "transcript":
                line = f"{prefix}item {item_id}: transcript {item.transcript_status} -> pending" + (
                    "; generated transcript cleared" if item.has_transcript else ""
                )
            elif step == "summary" and item.summary_status == EnrichmentStatus.COMPLETE:
                line = f"{prefix}item {item_id}: summary complete -> pending"
            else:
                line = (
                    f"{prefix}item {item_id}: {step} failed "
                    f"(retries {getattr(item, f'{step}_retry_count')}) -> queued, "
                    f"due {due_at.isoformat()}"
                )
            if hold:
                held += 1
                line += "; article audio pending -> held"
            write_receipt(line)

        verb = "Would re-queue" if dry_run else "Re-queued"
        summary = f"{prefix}{verb} {step} for {queued} item(s), skipped {skipped}"
        if hold_article_audio:
            summary += f", article audio held for {held}"
        write_receipt(self.style.SUCCESS(summary + "."))


def _skip_reason(item: Item, step: str, *, regenerate: bool = False) -> str:
    if any(getattr(item, field) == EnrichmentStatus.PROCESSING for field in STATUS_FIELDS):
        return "the worker is processing it, try again later"
    status = getattr(item, f"{step}_status")
    if step == "transcript" and regenerate and status == EnrichmentStatus.COMPLETE:
        if item.has_transcript and not item.transcript_generated:
            return "transcript was not generated by the archive"
    elif step == "summary" and regenerate and status == EnrichmentStatus.COMPLETE:
        if not _has_generated_summary(item):
            return "summary was not generated by the archive"
        if not summary_generation_needed(item):
            return "summary has nothing to regenerate"
    elif status != EnrichmentStatus.FAILED:
        return f"{step} is {status}, not failed"
    if step == "transcript" and not can_transcribe_item(item):
        return "transcript has no transcribable media source"
    if step == "media_archive" and (item.has_archived_audio or not can_archive_audio(item)):
        return "media archival has nothing to archive"
    if step == "article_audio" and (
        item.kind != ItemKind.ARTICLE or item.has_generated_article_audio
    ):
        return "article audio not applicable"
    if step == "article_audio" and item.article_audio_job_id:
        # Releasing would only re-poll the old synthesis job, not synthesize again.
        return "article audio has an earlier synthesis job"
    return ""


def _has_generated_summary(item: Item) -> bool:
    return item.short_summary_generated or item.long_summary_generated or item.tags_generated


GENERATED_SUMMARY = (
    Q(short_summary_generated=True) | Q(long_summary_generated=True) | Q(tags_generated=True)
)


def _article_audio_holdable(item: Item) -> bool:
    return (
        item.kind == ItemKind.ARTICLE
        and item.article_audio_status == EnrichmentStatus.PENDING
        and not item.has_generated_article_audio
        and not item.article_audio_job_id
    )


def _requeue(
    item_id: int,
    step: str,
    due_at: datetime,
    hold_article_audio: bool,
    *,
    regenerate: bool = False,
) -> bool:
    """Reset one failed step (or, with ``regenerate``, a complete transcript or summary)
    unless the item changed or the worker claimed it meanwhile.

    A worker holding the item would save its stale in-memory state afterwards (for
    example put held article audio back to pending), so in-flight items are skipped.
    """
    with transaction.atomic():
        idle_item = Item.objects.filter(pk=item_id).exclude(IN_FLIGHT)
        if hold_article_audio:
            held = idle_item.filter(
                kind=ItemKind.ARTICLE,
                article_audio_status=EnrichmentStatus.PENDING,
                article_audio_artifact_path="",
                article_audio_job_id="",
            ).update(
                article_audio_status=EnrichmentStatus.FAILED,
                article_audio_error=HOLD_ARTICLE_AUDIO_ERROR,
                article_audio_poll_at=None,
            )
            if not held:
                transaction.set_rollback(True)
                return False
        failed_step = idle_item.filter(**{f"{step}_status": EnrichmentStatus.FAILED})
        if step == "transcript":
            # enrich_item_transcript keeps any stored transcript, so regenerating clears it.
            requeueable = Q(transcript_status=EnrichmentStatus.FAILED)
            if regenerate:
                requeueable |= Q(
                    transcript_status=EnrichmentStatus.COMPLETE, transcript_generated=True
                ) | Q(transcript_status=EnrichmentStatus.COMPLETE, transcript="")
            updated = (
                idle_item.filter(requeueable)
                .exclude(transcript_generated=False, transcript__gt="")
                .update(
                    transcript="",
                    transcript_generated=False,
                    transcript_status=EnrichmentStatus.PENDING,
                    transcript_error="",
                    # Transcribe afresh: never resume an earlier batch job.
                    transcript_job_id="",
                    transcript_job_ref="",
                    transcript_job_submitted_at=None,
                    transcript_poll_at=None,
                )
            )
        elif step == "article_audio":
            updated = failed_step.filter(article_audio_job_id="").update(
                article_audio_status=EnrichmentStatus.PENDING,
                article_audio_error="",
                article_audio_poll_at=None,
            )
        else:
            # A failed step with retries left and a due retry time is how the worker
            # itself schedules a retry; resetting the counter restores the full backoff.
            updated = failed_step.update(**{f"{step}_retry_count": 0, f"{step}_retry_at": due_at})
            if not updated and step == "summary" and regenerate:
                # The worker keeps the old summaries and replaces only generated fields.
                current = idle_item.filter(
                    GENERATED_SUMMARY, summary_status=EnrichmentStatus.COMPLETE
                )
                item = current.first()
                if item is not None and summary_generation_needed(item):
                    updated = current.update(
                        summary_status=EnrichmentStatus.PENDING,
                        summary_retry_count=0,
                        summary_retry_at=None,
                    )
        if not updated:
            transaction.set_rollback(True)
        return bool(updated)
