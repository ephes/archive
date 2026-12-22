"""Claim and run items like one worker pass, without the command's signals and output."""

from archive.services import enrich_item_metadata
from archive.work_queue import claim_pending_item


def enrich_pending_items(limit: int = 1) -> int:
    processed = 0
    while processed < limit and (item := claim_pending_item()) is not None:
        enrich_item_metadata(item=item)
        processed += 1
    return processed
