import hashlib
import json

from django.contrib.auth.forms import AuthenticationForm
from django.core import signing
from django.core.exceptions import ValidationError
from django.forms import CharField, HiddenInput, ModelForm, Textarea

from archive.media_archival import archive_media_source
from archive.media_storage import schedule_retired_source_media_cleanup
from archive.models import EnrichmentStatus, Item
from archive.step_state import (
    apply_operator_kind_override,
    mark_transcript_outdated,
    normalize_item_kind_dependent_statuses,
    reset_item_archive_for_source_change,
)

# Every status request for a running job moves these, about once a minute.
_POLL_SCHEDULE_FIELDS = frozenset({"transcript_poll_at", "article_audio_poll_at"})
_SOURCE_URL_FIELDS = frozenset({"original_url", "audio_url", "media_url"})


class ArchiveAuthenticationForm(AuthenticationForm):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.update(
            {
                "autocomplete": "username",
                "autocapitalize": "none",
                "autocorrect": "off",
                "spellcheck": "false",
            }
        )
        self.fields["password"].widget.attrs.update(
            {
                "autocomplete": "current-password",
            }
        )


class _MultilineField(CharField):
    """Text as stored: browsers submit its line breaks as CRLF, which alone is no edit."""

    def to_python(self, value):
        return super().to_python(value).replace("\r\n", "\n")

    def has_changed(self, initial, data) -> bool:
        return super().has_changed(self.to_python(initial), data)


_MULTILINE_FIELDS = ("short_summary", "long_summary", "transcript", "tags", "notes")


class ItemForm(ModelForm):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # ModelForm validation applies cleaned fields to the instance in place.
        self._initial_media_source = archive_media_source(self.instance)
        self.retired_archive_media_paths: tuple[str, ...] = ()

    class Meta:
        model = Item
        fields = (
            "original_url",
            "title",
            "short_summary",
            "long_summary",
            "transcript",
            "tags",
            "notes",
            "kind",
            "source",
            "audio_url",
            "media_url",
            "podcast_feed_policy",
            "is_public",
        )
        field_classes = dict.fromkeys(_MULTILINE_FIELDS, _MultilineField)
        widgets = {
            "short_summary": Textarea(attrs={"rows": 3}),
            "long_summary": Textarea(attrs={"rows": 6}),
            "transcript": Textarea(attrs={"rows": 16}),
            "tags": Textarea(attrs={"rows": 3}),
            "notes": Textarea(attrs={"rows": 5}),
        }

    def save(self, commit: bool = True) -> Item:
        item = super().save(commit=False)
        is_new = item.pk is None

        if "short_summary" in self.changed_data:
            item.short_summary_generated = False
        if "long_summary" in self.changed_data:
            item.long_summary_generated = False
        if "tags" in self.changed_data:
            item.tags_generated = False
        if "transcript" in self.changed_data:
            item.transcript_generated = False
            item.transcript_outdated = False
            item.transcript_status = EnrichmentStatus.COMPLETE
            item.transcript_error = ""
        if "kind" in self.changed_data:
            apply_operator_kind_override(item, item.kind)
        # Original URL, kind, audio URL and media URL all feed source selection.
        source_changed = not is_new and archive_media_source(item) != self._initial_media_source
        if source_changed:
            retired_paths, _ = reset_item_archive_for_source_change(item)
            if retired_paths:
                self.retired_archive_media_paths = retired_paths
            # A new kind alone may drop the source, but never picks other audio.
            if not _SOURCE_URL_FIELDS.isdisjoint(self.changed_data):
                mark_transcript_outdated(item)
        if is_new:
            normalize_item_kind_dependent_statuses(item)

        if commit:
            item.save()
            schedule_retired_source_media_cleanup(item, self.retired_archive_media_paths)
            self.save_m2m()
        return item


class ItemAdminForm(ItemForm):
    content_revision = CharField(required=False, widget=HiddenInput)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Cover all persisted state, including generated flags and worker leases,
        # except the poll schedule: a running job must not block every save.
        # Admin's POST transaction starts before loading this instance; SQLite's
        # configured IMMEDIATE mode holds the write reservation through save.
        state = [
            field.value_to_string(self.instance)
            for field in Item._meta.concrete_fields
            if field.name not in _POLL_SCHEDULE_FIELDS
        ]
        digest = hashlib.sha256(json.dumps(state).encode()).hexdigest()
        self._revision = f"{self.instance.pk}:{digest}"
        if self.instance.pk:
            self.initial["content_revision"] = self._signer().sign(self._revision)

    @staticmethod
    def _signer():
        return signing.Signer(salt="archive.admin.item")

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk:
            try:
                revision = self._signer().unsign(cleaned.get("content_revision", ""))
            except signing.BadSignature:
                revision = None
            if revision != self._revision:
                raise ValidationError(
                    "This item changed since you opened it. Your submitted values are "
                    "shown below and have not been saved. Copy your edits, reload the "
                    "item, and reapply them to the current content."
                )
        return cleaned
