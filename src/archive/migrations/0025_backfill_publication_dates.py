from django.db import migrations
from django.db.models import F

BATCH_SIZE = 500


def backfill_publication_dates(apps, schema_editor):
    Item = apps.get_model("archive", "Item")
    items = Item.objects.using(schema_editor.connection.alias)
    ids = items.order_by("pk").values_list("pk", flat=True)
    pending = items.filter(is_public=True, published_at__isnull=True)
    remaining = ids
    while batch := list(remaining[:BATCH_SIZE]):
        pending.filter(pk__in=batch).update(published_at=F("shared_at"))
        remaining = ids.filter(pk__gt=batch[-1])


class Migration(migrations.Migration):
    # Each batch commits separately. A retry skips already dated rows.
    atomic = False
    dependencies = [("archive", "0024_item_archive_public_week_order")]
    operations = [
        migrations.RunPython(backfill_publication_dates, migrations.RunPython.noop),
    ]
