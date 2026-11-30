from datetime import timedelta

import pytest
from django.utils import timezone

from archive.models import Item


@pytest.mark.django_db
def test_bulk_create_defaults_only_undated_public_items(client):
    shared_at = timezone.now()
    explicit_date = shared_at + timedelta(days=1)
    public, private, dated = Item.objects.bulk_create(
        [
            Item(original_url="https://example.com/public", title="Bulk public title", shared_at=shared_at),
            Item(original_url="https://example.com/private", title="Bulk private title", is_public=False),
            Item(original_url="https://example.com/dated", title="Bulk dated title", published_at=explicit_date),
        ]
    )

    for item in (public, private, dated):
        item.refresh_from_db()
    assert public.published_at == shared_at
    assert private.published_at is None
    assert dated.published_at == explicit_date
    feed = client.get("/feeds/rss.xml")
    assert feed.status_code == 200
    assert b"Bulk public title" in feed.content
    assert b"Bulk dated title" in feed.content
    assert b"Bulk private title" not in feed.content


@pytest.mark.django_db
def test_bulk_create_conflict_keeps_date_outside_update_fields():
    existing = Item.objects.create(original_url="https://example.com/existing")
    Item.objects.bulk_create(
        [Item(pk=existing.pk, original_url=existing.original_url, title="Replacement title")],
        update_conflicts=True,
        update_fields=["title"],
        unique_fields=["id"],
    )

    updated = Item.objects.get(pk=existing.pk)
    assert updated.title == "Replacement title"
    assert updated.published_at == existing.published_at
