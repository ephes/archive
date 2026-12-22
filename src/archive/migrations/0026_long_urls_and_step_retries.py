from importlib import import_module

from django.db import migrations, models

# SQLite rebuilds archive_item for the wider URL columns, which drops its search triggers.
RESTORE_FTS_TRIGGERS = import_module("archive.migrations.0022_item_transcript_job").RESTORE_FTS_TRIGGERS


class Migration(migrations.Migration):
    dependencies = [
        ("archive", "0025_backfill_publication_dates"),
    ]

    operations = [
        # Restore after a reverse table rebuild as well as the forward operations.
        migrations.RunSQL(sql=migrations.RunSQL.noop, reverse_sql=RESTORE_FTS_TRIGGERS),
        migrations.AddField(
            model_name="item",
            name="enrichment_retry_count",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="item",
            name="enrichment_retry_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="item",
            name="transcript_retry_count",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="item",
            name="article_audio_retry_count",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
        migrations.AlterField(
            model_name="item",
            name="original_url",
            field=models.URLField(max_length=2048),
        ),
        migrations.AlterField(
            model_name="item",
            name="audio_url",
            field=models.URLField(blank=True, max_length=2048),
        ),
        migrations.AlterField(
            model_name="item",
            name="media_url",
            field=models.URLField(blank=True, max_length=2048),
        ),
        # Whether an earlier failure reached a transcription service that charges is unknown.
        migrations.RunSQL(
            sql="UPDATE archive_item SET transcript_retry_count = 1 WHERE transcript_status = 'failed'",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RunSQL(sql=RESTORE_FTS_TRIGGERS, reverse_sql=migrations.RunSQL.noop),
    ]
