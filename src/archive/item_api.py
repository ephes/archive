"""The JSON API with a token: capture an item, correct its kind."""

from __future__ import annotations

import hmac
import json
import re
from datetime import UTC

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.http import HttpRequest, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from archive.capture import classify_and_capture_item
from archive.json_objects import unique_json_object
from archive.models import Item, ItemKind
from archive.step_state import (
    OperatorOverrideConflict,
    apply_operator_kind_override,
    apply_quote_classifier_kind,
)

url_validator = URLValidator()
MAX_CAPTURE_BODY_BYTES = 1024 * 1024
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _api_request_is_authorized(request: HttpRequest) -> bool:
    auth_header = request.headers.get("Authorization", "")
    expected_header = f"Bearer {settings.ARCHIVE_API_TOKEN}"
    return bool(
        settings.ARCHIVE_API_TOKEN
        # Compare bytes: compare_digest raises TypeError on non-ASCII str.
        and hmac.compare_digest(auth_header.encode("utf-8"), expected_header.encode("utf-8"))
    )


def _read_capture_payload(request: HttpRequest) -> dict | JsonResponse:
    limit = MAX_CAPTURE_BODY_BYTES
    django_limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
    if django_limit is not None:
        limit = min(limit, django_limit)
    try:
        declared_length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared_length = 0
    if declared_length > limit:
        return JsonResponse({"error": "Request body too large"}, status=413)

    body = bytearray()
    while len(body) <= limit:
        try:
            chunk = request.read(limit + 1 - len(body))
        except OSError:  # Includes Django's UnreadablePostError.
            return JsonResponse({"error": "Could not read request body"}, status=400)
        if not chunk:
            break
        body.extend(chunk)
    if len(body) > limit:
        return JsonResponse({"error": "Request body too large"}, status=413)
    try:
        payload = json.loads(body or b"{}", object_pairs_hook=unique_json_object)
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    return payload


@csrf_exempt
@require_http_methods(["POST"])
def api_create_item(request: HttpRequest) -> JsonResponse:
    if not _api_request_is_authorized(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    payload = _read_capture_payload(request)
    if isinstance(payload, JsonResponse):
        return payload

    fields = {}
    for name in (
        "url",
        "title",
        "notes",
        "audio_url",
        "media_url",
        "source",
        "author",
        "kind",
        "original_published_at",
    ):
        value = payload.get(name)
        if value is None:
            value = ""
        if not isinstance(value, str) or _SURROGATE_RE.search(value):
            return JsonResponse({"error": f"Invalid {name}"}, status=400)
        model_name = "original_url" if name == "url" else name
        max_length = Item._meta.get_field(model_name).max_length
        if max_length is not None and len(value) > max_length:
            return JsonResponse({"error": f"Invalid {name}"}, status=400)
        fields[name] = value.strip()

    try:
        url_validator(fields["url"])
        for name in ("audio_url", "media_url"):
            if fields[name]:
                url_validator(fields[name])
    except ValidationError:
        return JsonResponse({"error": "Invalid or missing url"}, status=400)

    original_published_at = None
    if fields["original_published_at"]:
        try:
            original_published_at = parse_datetime(fields["original_published_at"])
            if original_published_at is None:
                raise ValueError("Invalid timestamp")
            if timezone.is_naive(original_published_at):
                original_published_at = timezone.make_aware(
                    original_published_at,
                    timezone.get_current_timezone(),
                )
            original_published_at = original_published_at.astimezone(UTC)
            # Detail templates also need to render the instant in the active timezone.
            timezone.localtime(original_published_at)
        except (ValueError, OverflowError):
            return JsonResponse({"error": "Invalid original_published_at"}, status=400)

    item = Item(
        original_url=fields["url"],
        title=fields["title"],
        notes=fields["notes"],
        audio_url=fields["audio_url"],
        media_url=fields["media_url"],
        source=fields["source"],
        author=fields["author"],
        original_published_at=original_published_at,
    )
    item, created = classify_and_capture_item(item, explicit_kind=fields["kind"])
    return JsonResponse(
        {
            "id": item.pk,
            "detail_url": request.build_absolute_uri(item.get_absolute_url()),
            "duplicate": not created,
        },
        status=201 if created else 200,
    )


@csrf_exempt
@require_http_methods(["PATCH"])
def api_update_item(request: HttpRequest, pk: int) -> JsonResponse:
    if not _api_request_is_authorized(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    payload = _read_capture_payload(request)
    if isinstance(payload, JsonResponse):
        return payload

    kind = str(payload.get("kind") or "").strip()
    if kind not in ItemKind.values:
        return JsonResponse({"error": "Invalid kind"}, status=400)

    with transaction.atomic():
        item = get_object_or_404(Item, pk=pk)
        classification_rule = str(payload.get("classification_rule") or "").strip()
        if classification_rule:
            if classification_rule != "quote_classifier" or kind != ItemKind.QUOTE:
                return JsonResponse({"error": "Invalid classification_rule"}, status=400)
            try:
                update_fields = apply_quote_classifier_kind(item)
            except OperatorOverrideConflict:
                return JsonResponse({"error": "Item has an operator override"}, status=409)
        else:
            update_fields = apply_operator_kind_override(item, kind)
        if update_fields:
            item.save(update_fields=update_fields)

    return JsonResponse(
        {
            "id": item.pk,
            "kind": item.kind,
            "kind_display": item.get_kind_display(),
        }
    )
