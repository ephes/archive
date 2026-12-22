from importlib import import_module

from django.db import migrations, models

# SQLite rebuilds archive_item for the new column, which drops its search triggers.
RESTORE_FTS_TRIGGERS = import_module("archive.migrations.0022_item_transcript_job").RESTORE_FTS_TRIGGERS


class Migration(migrations.Migration):
    dependencies = [
        ("archive", "0026_long_urls_and_step_retries"),
    ]

    operations = [
        # Restore after a reverse table rebuild as well as the forward AddField.
        migrations.RunSQL(sql=migrations.RunSQL.noop, reverse_sql=RESTORE_FTS_TRIGGERS),
        migrations.AddField(
            model_name="item",
            name="transcript_outdated",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.RunSQL(sql=RESTORE_FTS_TRIGGERS, reverse_sql=migrations.RunSQL.noop),
    ]
