"""Processing health: per-step outcome counters for monitoring.

The background worker records one event per attempted run of a processing step
(metadata extraction, media archival split into YouTube pages and other sources,
transcription, summaries, article audio). ``processing_health_snapshot`` turns
them into the JSON served at ``/api/health/``: success and failure
counts over a recent window, the latest success and failure per step, and how
long and across how many distinct items a step has been failing without any
success in between. It also counts the items whose step was given up, and says when
the worker last showed that it is running. Only step names, counts and timestamps
leave this module, never item titles, URLs or error messages.
"""

from __future__ import annotations

import logging
from collections import Counter
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from django.db import router, transaction
from django.db.models import Count
from django.utils import timezone

from archive.media_archival import uses_supported_video_page_source
from archive.models import (
    Item,
    ProcessingEvent,
    ProcessingFailureItem,
    ProcessingStep,
    ProcessingStepState,
    WorkerHeartbeat,
)
from archive.read_snapshot import snapshot_read_transaction
from archive.work_queue import ANY_STEP_FAILED, given_up_steps

logger = logging.getLogger(__name__)

HEALTH_WINDOW = timedelta(hours=24)
EVENT_RETENTION = timedelta(days=30)
EVENT_PRUNE_BATCH_SIZE = 100
HEARTBEAT_INTERVAL_SECONDS = 60


def media_archive_step(item: Item) -> str:
    if uses_supported_video_page_source(item):
        return ProcessingStep.MEDIA_ARCHIVE_YOUTUBE
    return ProcessingStep.MEDIA_ARCHIVE_OTHER


def _health_step(item: Item, step: str) -> str:
    """The reported step of an item's step."""
    if step == "enrichment":
        return ProcessingStep.METADATA
    return media_archive_step(item) if step == "media_archive" else step


class Heartbeat:
    """Records that the worker is running, at most once per interval."""

    def __init__(self) -> None:
        self._next_at = 0.0

    def beat(self) -> None:
        """Never raises into the worker; a failed write is tried again at the next call."""
        if monotonic() < self._next_at:
            return
        try:
            WorkerHeartbeat.objects.using(
                router.db_for_write(ProcessingStepState)
            ).update_or_create(pk=1, defaults={"seen_at": timezone.now()})
        except Exception:
            with suppress(Exception):
                logger.exception("Could not record the worker's heartbeat")
        else:
            self._next_at = monotonic() + HEARTBEAT_INTERVAL_SECONDS


def record_step_outcome(
    step: str,
    *,
    succeeded: bool,
    item_id: int | None,
    now: datetime | None = None,
    using: str | None = None,
) -> None:
    """Record one supported step run without raising into the processing path."""

    if step not in ProcessingStep.values:
        return

    try:
        _record_step_outcome(
            step,
            succeeded=succeeded,
            item_id=item_id,
            now=now,
            using=using or router.db_for_write(ProcessingStepState),
        )
    except Exception:
        with suppress(Exception):
            logger.exception("Could not record processing health for step %s", step)


def _record_step_outcome(
    step: str,
    *,
    succeeded: bool,
    item_id: int | None,
    now: datetime | None,
    using: str,
) -> None:
    with transaction.atomic(using=using):
        state, _ = (
            ProcessingStepState.objects.using(using).select_for_update().get_or_create(step=step)
        )
        # Stamp only after acquiring the write lock, so ordinary observations cannot reorder.
        occurred_at = now or timezone.now()
        watermark = max(
            (stamp for stamp in (state.last_success_at, state.last_failure_at) if stamp),
            default=None,
        )
        # Retain delayed observations as events, but never reverse the current projection.
        # Success wins a timestamp tie; tied failures still deduplicate distinct items.
        accepted = watermark is None or occurred_at >= watermark
        if accepted and succeeded:
            state.last_success_at = occurred_at
            state.failing_since = None
            ProcessingFailureItem.objects.using(using).filter(step=step).delete()
        elif accepted:
            state.last_failure_at = occurred_at
            if occurred_at == state.last_success_at:
                # Keep both outcome watermarks deterministic when success wins a tie.
                pass
            elif state.failing_since is None:
                state.failing_since = occurred_at
            if item_id is not None and occurred_at != state.last_success_at:
                ProcessingFailureItem.objects.using(using).get_or_create(step=step, item_id=item_id)
        state.save(using=using)
        ProcessingEvent.objects.using(using).create(
            step=step, succeeded=succeeded, item_id=item_id, occurred_at=occurred_at
        )
        transaction.on_commit(
            lambda: _prune_after_outcome(using=using),
            using=using,
        )


def _prune_after_outcome(*, using: str) -> None:
    try:
        _prune_events(cutoff=timezone.now() - EVENT_RETENTION, using=using)
    except Exception:
        with suppress(Exception):
            logger.warning("Could not prune expired processing health events")


def _prune_events(*, cutoff: datetime, using: str = "default") -> None:
    """Prune old attempts; exact streak membership lives independently of retries."""
    expired = (
        ProcessingEvent.objects.using(using)
        .filter(occurred_at__lt=cutoff)
        .order_by("occurred_at", "pk")
        .values("pk")[:EVENT_PRUNE_BATCH_SIZE]
    )
    ProcessingEvent.objects.using(using).filter(pk__in=expired).delete()


def processing_health_snapshot(
    now: datetime | None = None, *, using: str | None = None
) -> dict[str, Any]:
    """Bound event totals by now, while reading the current durable streak state."""
    now = now or timezone.now()
    try:
        if timezone.is_naive(now):
            raise ValueError
        reference = now.astimezone(UTC)
        window_start = reference - HEALTH_WINDOW
    except (OverflowError, ValueError):
        raise ValueError("Invalid processing health reference clock") from None
    supported_steps = ProcessingStep.values
    using = using or router.db_for_write(ProcessingStepState)
    with snapshot_read_transaction(using=using):
        states = {
            state.step: state
            for state in ProcessingStepState.objects.using(using).filter(step__in=supported_steps)
        }
        counts: dict[tuple[str, bool], int] = {
            (row["step"], row["succeeded"]): row["total"]
            for row in ProcessingEvent.objects.using(using)
            .filter(step__in=supported_steps, occurred_at__range=(window_start, reference))
            .values("step", "succeeded")
            .annotate(total=Count("id"))
        }

        active_steps = [step for step, state in states.items() if state.failing_since is not None]
        failing_counts = {}
        if active_steps:
            # Membership already enforces each state's cutoff and resets on success.
            failing_counts = {
                row["step"]: row["total"]
                for row in ProcessingFailureItem.objects.using(using)
                .filter(step__in=active_steps)
                .values("step")
                .annotate(total=Count("item_id"))
            }
        seen_at = (
            WorkerHeartbeat.objects.using(using).values_list("seen_at", flat=True).filter(pk=1)
        ).first()
        given_up = Counter(
            _health_step(item, step)
            for item in Item.objects.using(using).filter(ANY_STEP_FAILED)
            for step in given_up_steps(item)
        )

    steps: dict[str, dict[str, Any]] = {}
    for step in supported_steps:
        state = states.get(step)
        last_success_at = state.last_success_at if state else None
        last_failure_at = state.last_failure_at if state else None
        failing_since = state.failing_since if state else None
        steps[step] = {
            "successes": counts.get((step, True), 0),
            "failures": counts.get((step, False), 0),
            "last_success_at": _isoformat(last_success_at),
            "last_success_age_seconds": _age_seconds(last_success_at, reference),
            "last_failure_at": _isoformat(last_failure_at),
            "failing_since": _isoformat(failing_since),
            "failing_for_seconds": _age_seconds(failing_since, reference) or 0,
            "failing_items": failing_counts.get(step, 0),
            "given_up_items": given_up[step],
        }

    return {
        "generated_at": now.isoformat(),
        "window_hours": int(HEALTH_WINDOW.total_seconds() // 3600),
        "worker": {
            "last_seen_at": _isoformat(seen_at),
            "last_seen_age_seconds": _age_seconds(seen_at, reference),
        },
        "steps": steps,
    }


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _age_seconds(value: datetime | None, now: datetime) -> int | None:
    if value is None:
        return None
    return max(0, int((now - value).total_seconds()))
