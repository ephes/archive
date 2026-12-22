"""Serves the audio of public items: archived media and generated article audio."""

from __future__ import annotations

import hashlib
import logging
from contextlib import suppress
from functools import wraps

from django.core.cache import cache
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotFound
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods

from archive.article_audio import store_generated_article_audio
from archive.media_files import MediaArchivalError, S3RangeReader, open_archived_audio
from archive.media_responses import ranged_file_response
from archive.models import Item

logger = logging.getLogger(__name__)

# Public audio is mutable (unpublication, replacement), so every reuse must be
# revalidated: caches may store it but must ask the origin, which rechecks
# visibility. The ETag binds the stored object generation for cheap 304s.
PUBLIC_AUDIO_CACHE_CONTROL = "public, no-cache"


def _public_audio_etag(
    route: str,
    pk: int,
    object_name: str,
    size: int,
    content_type: str,
    *,
    object_etag: str | None = None,
) -> str:
    parts = [route, str(pk), object_name, str(size), content_type]
    if object_etag is not None:
        parts.append(object_etag)
    identity = "\0".join(parts)
    return '"' + hashlib.sha256(identity.encode()).hexdigest()[:32] + '"'


def _uncacheable_public_audio_errors(view):
    """Error responses of public audio routes are never stored by caches."""

    @wraps(view)
    def wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        try:
            response = view(request, *args, **kwargs)
        except Http404:
            response = HttpResponseNotFound(
                "Audio is not available.", content_type="text/plain; charset=utf-8"
            )
        if response.status_code >= 400 and response.status_code != 416:
            response["Cache-Control"] = "no-store"
        return response

    return wrapped


@_uncacheable_public_audio_errors
@require_http_methods(["GET", "HEAD"])
def item_archived_audio(request: HttpRequest, pk: int) -> HttpResponse:
    item = get_object_or_404(Item, pk=pk, is_public=True)
    if not item.has_archived_audio:
        raise Http404("Archived audio is not available")

    # Storage open can block while publication or the archive metadata changes.
    current_audio = Item.objects.filter(
        pk=pk,
        is_public=True,
        archived_audio_path=item.archived_audio_path,
        archived_audio_size_bytes=item.archived_audio_size_bytes,
        archived_audio_content_type=item.archived_audio_content_type,
    )
    try:
        audio_file = open_archived_audio(item)
    except MediaArchivalError:
        if not current_audio.exists():
            raise Http404("Archived audio is not available") from None
        return HttpResponse(
            "Archived audio is temporarily unavailable.",
            status=502,
            headers={"Cache-Control": "no-store"},
        )

    try:
        if not current_audio.exists():
            raise Http404("Archived audio is not available")
    except BaseException:
        with suppress(Exception):
            audio_file.close()
        raise

    content_type = item.archived_audio_content_type or "audio/mpeg"
    return ranged_file_response(
        request,
        file_handle=audio_file,
        size=item.archived_audio_size_bytes,
        content_type=content_type,
        cache_control=PUBLIC_AUDIO_CACHE_CONTROL,
        etag=_public_audio_etag(
            "archived-audio",
            item.pk,
            item.archived_audio_path,
            item.archived_audio_size_bytes,
            content_type,
            object_etag=audio_file.object_etag if isinstance(audio_file, S3RangeReader) else None,
        ),
    )


# Anonymous requests start at most one upstream copy per item artifact and window
# (per server process); the copy holds a thread for up to 30 s and uses the API key.
ARTICLE_AUDIO_COPY_WINDOW_S = 60


class _ArticleAudioCopyDeferred(Exception):
    """A public copy of this artifact was already attempted within the window."""


def _admit_public_article_audio_copy(item: Item) -> bool:
    artifact = hashlib.sha256(item.article_audio_artifact_path.encode()).hexdigest()[:32]
    key = f"archive:article-audio-copy:{item.pk}:{artifact}"
    return cache.add(key, True, timeout=ARTICLE_AUDIO_COPY_WINDOW_S)


def _article_audio_unavailable() -> HttpResponse:
    response = HttpResponse(
        "Article audio is temporarily unavailable.",
        status=503,
        headers={"Cache-Control": "no-store"},
    )
    response["Retry-After"] = str(ARTICLE_AUDIO_COPY_WINDOW_S)
    return response


@_uncacheable_public_audio_errors
@require_http_methods(["GET", "HEAD"])
def item_article_audio(request: HttpRequest, pk: int) -> HttpResponse:
    item = get_object_or_404(Item, pk=pk, is_public=True)
    if not item.has_generated_article_audio:
        raise Http404("Article audio is not available")

    # Preparation can download remotely. Keep the request's artifact identity;
    # workers may still prepare private items independently of this public route.
    eligible = Item.objects.filter(
        pk=pk, is_public=True, article_audio_artifact_path=item.article_audio_artifact_path
    )
    try:
        if item.article_audio_file or _admit_public_article_audio_copy(item):
            store_generated_article_audio(item=item)
        else:
            # Another request copied or is copying this artifact; use a finished copy.
            item.refresh_from_db(
                fields=[
                    "article_audio_file",
                    "article_audio_size_bytes",
                    "article_audio_content_type",
                ]
            )
            if not item.article_audio_file:
                raise _ArticleAudioCopyDeferred
        current_copy = eligible.filter(article_audio_file=item.article_audio_file.name)
        if not item.article_audio_file or not current_copy.exists():
            raise Http404("Article audio is not available")
        audio_file = item.article_audio_file.open("rb")
    except Http404:
        raise
    except _ArticleAudioCopyDeferred:
        if not eligible.exists():
            raise Http404("Article audio is not available") from None
        return _article_audio_unavailable()
    except Exception as exc:
        if not eligible.exists():
            raise Http404("Article audio is not available") from None
        # Log only the exception class: messages may carry remote URLs or paths.
        with suppress(Exception):
            logger.warning(
                "Article audio is temporarily unavailable for item %s (%s)",
                item.pk,
                type(exc).__name__,
            )
        return _article_audio_unavailable()

    # Storage open may also block. Reauthorize immediately before handing the
    # acquired handle to the response, and close it on every refusal/error path.
    try:
        if not current_copy.exists():
            raise Http404("Article audio is not available")
    except BaseException:
        with suppress(Exception):
            audio_file.close()
        raise

    content_type = item.article_audio_content_type or "audio/mpeg"
    return ranged_file_response(
        request,
        file_handle=audio_file,
        size=item.article_audio_size_bytes or 0,
        content_type=content_type,
        cache_control=PUBLIC_AUDIO_CACHE_CONTROL,
        etag=_public_audio_etag(
            "article-audio",
            item.pk,
            item.article_audio_file.name,
            item.article_audio_size_bytes or 0,
            content_type,
        ),
    )
