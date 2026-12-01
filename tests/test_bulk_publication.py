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
            Item(
                original_url="https://example.com/public",
                title="Bulk public title",
                shared_at=shared_at,
            ),
            Item(
                original_url="https://example.com/private",
                title="Bulk private title",
                is_public=False,
            ),
            Item(
                original_url="https://example.com/dated",
                title="Bulk dated title",
                published_at=explicit_date,
            ),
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


@pytest.mark.django_db
def test_bulk_upsert_requires_explicit_publication_date_field():
    shared_at = timezone.now()
    rows = Item.objects.bulk_create(
        [
            Item(
                original_url=f"https://example.com/{label}",
                is_public=is_public,
                shared_at=shared_at,
                published_at=date,
            )
            for label, is_public, date in [
                ("undated", False, None),
                ("scheduled", False, shared_at + timedelta(days=1)),
                ("published", True, shared_at - timedelta(days=1)),
            ]
        ]
    )
    replacements = [Item(pk=row.pk, original_url=row.original_url) for row in rows]
    with pytest.raises(ValueError, match=r"is_public.*published_at"):
        Item.objects.bulk_create(
            replacements,
            update_conflicts=True,
            update_fields=["is_public"],
            unique_fields=["id"],
        )

    for row in rows:
        stored = Item.objects.get(pk=row.pk)
        assert (stored.is_public, stored.published_at) == (row.is_public, row.published_at)

    replacements[0].published_at = shared_at
    Item.objects.bulk_create(
        replacements[:1],
        update_conflicts=True,
        update_fields=["is_public", "published_at"],
        unique_fields=["id"],
    )
    rows[0].refresh_from_db()
    assert rows[0].is_public
    assert rows[0].published_at == shared_at


@pytest.mark.django_db
def test_bulk_publish_matches_save_and_preserves_dates(client):
    shared_at = timezone.now()
    existing_date = shared_at + timedelta(days=1)
    first, dated, private = Item.objects.bulk_create(
        [
            Item(
                original_url="https://example.com/first",
                title="Bulk published today",
                shared_at=shared_at,
                is_public=False,
            ),
            Item(
                original_url="https://example.com/dated",
                title="Bulk published tomorrow",
                published_at=existing_date,
                is_public=False,
            ),
            Item(
                original_url="https://example.com/private", title="Still private", is_public=False
            ),
        ]
    )
    ordinary = Item.objects.create(
        original_url="https://example.com/ordinary",
        title="Published through save",
        shared_at=shared_at,
        is_public=False,
    )
    ordinary.is_public = True
    ordinary.save(update_fields=["is_public"])

    first.is_public = dated.is_public = True
    first.shared_at -= timedelta(days=2)  # This field is excluded from the write.
    dated.published_at = None  # The stored date is authoritative.
    Item.objects.bulk_update([first, dated, private], ["is_public"], batch_size=1)

    for item in (first, dated, private):
        item.refresh_from_db()
    assert first.published_at == ordinary.published_at == shared_at
    assert dated.published_at == existing_date
    assert private.published_at is None
    content = client.get("/feeds/rss.xml").content
    assert (
        content.index(b"Bulk published tomorrow")
        < content.index(b"Published through save")
        < content.index(b"Bulk published today")
    )
    assert b"Still private" not in content


@pytest.mark.django_db
def test_bulk_publish_with_explicit_date_fields():
    item = Item.objects.create(original_url="https://example.com/edit", is_public=False)
    item.is_public = True
    item.shared_at += timedelta(days=1)
    Item.objects.bulk_update([item], ["is_public", "shared_at", "published_at"])
    item.refresh_from_db()
    assert item.published_at == item.shared_at

    explicit_date = item.shared_at + timedelta(days=2)
    item.published_at = explicit_date
    Item.objects.bulk_update([item], ["is_public", "published_at"])
    item.refresh_from_db()
    assert item.published_at == explicit_date
