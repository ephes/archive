"""The public feeds: RSS, podcast RSS and the JSON of one week."""

from __future__ import annotations

from urllib.parse import urlencode

from django.core import signing
from django.core.paginator import EmptyPage, Page, Paginator
from django.db.models import Func, Q, Value
from django.db.models.functions import Trim
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET

from archive.classification import PodcastFeedDecision, podcast_feed_decision_for_item
from archive.models import Item, ItemKind, PodcastFeedPolicy
from archive.read_snapshot import snapshot_read_transaction
from archive.weeks import week_bounds, week_page_from_token

FEED_PAGE_SIZE = 50
# Match Python str.strip(), which defines blank titles in podcast eligibility.
_FEED_TITLE_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
WEEK_PAGE_SIZE = 50


def _public_feed_items():
    return (
        Item.objects.filter(is_public=True, published_at__isnull=False)
        .alias(feed_title=Func("title", Value(_FEED_TITLE_WHITESPACE), function="TRIM"))
        .exclude(feed_title="")
        .order_by("-published_at", "-id")
    )


def _public_podcast_feed_page(page: int) -> tuple[Page, dict[int, PodcastFeedDecision]]:
    candidates = (
        Item.objects.filter(
            is_public=True,
            published_at__isnull=False,
        )
        .exclude(podcast_feed_policy=PodcastFeedPolicy.EXCLUDE)
        .filter(
            Q(archived_audio_path__gt="")
            | Q(kind=ItemKind.ARTICLE, article_audio_artifact_path__gt="")
        )
        .annotate(feed_title=Trim("title"), feed_summary=Trim("short_summary"))
        .exclude(feed_title="")
        .exclude(feed_summary="")
        .order_by("-published_at", "-id")
    )
    # Python owns whitespace and generated-summary policy. Stream only its inputs;
    # keep the count and decisions for the selected page, then hydrate only that page.
    eligible_count = 0
    selected: dict[int, tuple[Item, PodcastFeedDecision]] = {}
    start = (page - 1) * FEED_PAGE_SIZE
    policy_fields = (
        "id",
        "is_public",
        "published_at",
        "title",
        "short_summary",
        "long_summary",
        "kind",
        "podcast_feed_policy",
        "archived_audio_path",
        "article_audio_artifact_path",
    )
    for item in candidates.only(*policy_fields).iterator(chunk_size=100):
        decision = podcast_feed_decision_for_item(item)
        if not decision.eligible:
            continue
        if start <= eligible_count < start + FEED_PAGE_SIZE:
            selected[item.pk] = (item, decision)
        eligible_count += 1

    page_obj = _feed_page(range(eligible_count), page)
    page_items = []
    decisions = {}
    for item in candidates.filter(pk__in=selected):
        scanned, decision = selected[item.pk]
        # The read snapshot excludes external edits. If the current transaction
        # wrote policy fields since selection, re-evaluate this changed row.
        if any(getattr(item, field) != getattr(scanned, field) for field in policy_fields):
            decision = podcast_feed_decision_for_item(item)
        if decision.eligible:
            page_items.append(item)
            decisions[item.pk] = decision
    page_obj.object_list = page_items
    return page_obj, decisions


def _feed_page(items, page: int):
    try:
        return Paginator(items, FEED_PAGE_SIZE).page(page)
    except EmptyPage as exc:
        raise Http404("Unknown feed page") from exc


def _xml_safe_text(value: str) -> str:
    """Replace XML 1.0-forbidden code points only at RSS serialization."""
    return "".join(
        char
        if (
            char in "\t\n\r"
            or " " <= char <= "\ud7ff"
            or "\ue000" <= char <= "\ufffd"
            or "\U00010000" <= char <= "\U0010ffff"
        )
        else "\ufffd"
        for char in value
    )


def _render_feed(
    request: HttpRequest,
    *,
    page_obj,
    canonical_view_name: str,
    paged_view_name: str,
    feed_title: str,
    feed_description: str,
    page_description: str,
    podcast_decisions: dict[int, PodcastFeedDecision] | None = None,
    feed_image_path: str | None = None,
) -> HttpResponse:
    page = page_obj.number
    if page_obj.paginator.count == 0:
        if page != 1:
            raise Http404("Unknown feed page")
        page_items = []
        newer_url = None
        older_url = None
    else:
        page_items = list(page_obj.object_list)
        newer_url = (
            request.build_absolute_uri(reverse(canonical_view_name))
            if page_obj.has_previous() and page - 1 == 1
            else (
                request.build_absolute_uri(reverse(paged_view_name, kwargs={"page": page - 1}))
                if page_obj.has_previous()
                else None
            )
        )
        older_url = (
            request.build_absolute_uri(reverse(paged_view_name, kwargs={"page": page + 1}))
            if page_obj.has_next()
            else None
        )

    if page <= 1:
        self_url = request.build_absolute_uri(reverse(canonical_view_name))
    else:
        self_url = request.build_absolute_uri(reverse(paged_view_name, kwargs={"page": page}))

    feed_items = []
    for item in page_items:
        entry = {
            "title": item.display_title,
            "link": request.build_absolute_uri(item.get_absolute_url()),
            "description": (
                item.short_summary.strip()
                if podcast_decisions is not None
                else item.feed_description
            ),
            "pub_date": item.feed_published_at,
            "kind": item.get_kind_display(),
        }
        if podcast_decisions is not None:
            entry.update(_podcast_enclosure_attributes(request, item, podcast_decisions[item.pk]))
        feed_items.append(
            {
                key: _xml_safe_text(value) if isinstance(value, str) else value
                for key, value in entry.items()
            }
        )

    return render(
        request,
        "archive/rss.xml",
        {
            "feed_title": feed_title if page == 1 else f"{feed_title} (page {page})",
            "feed_description": (
                feed_description if page == 1 else page_description.format(page=page)
            ),
            "site_url": request.build_absolute_uri(reverse("archive:overview")),
            "self_url": self_url,
            "previous_url": newer_url,
            "next_url": older_url,
            "last_build_date": page_items[0].feed_published_at if page_items else timezone.now(),
            "feed_items": feed_items,
            "feed_image_url": (
                request.build_absolute_uri(static(feed_image_path)) if feed_image_path else ""
            ),
        },
        content_type="application/rss+xml; charset=utf-8",
    )


@require_GET
def rss_feed(request: HttpRequest, page: int = 1) -> HttpResponse:
    if page == 1 and request.path != reverse("archive:rss-feed"):
        return redirect("archive:rss-feed", permanent=True)
    with snapshot_read_transaction():
        return _render_feed(
            request,
            page_obj=_feed_page(_public_feed_items(), page),
            canonical_view_name="archive:rss-feed",
            paged_view_name="archive:rss-feed-page",
            feed_title="Archive",
            feed_description="Public archive feed for links, episodes, videos, and articles.",
            page_description="Archive feed page {page}.",
        )


@require_GET
def podcast_feed(request: HttpRequest, page: int = 1) -> HttpResponse:
    if page == 1 and request.path != reverse("archive:podcast-feed"):
        return redirect("archive:podcast-feed", permanent=True)
    with snapshot_read_transaction():
        page_obj, decisions = _public_podcast_feed_page(page)
        return _render_feed(
            request,
            page_obj=page_obj,
            canonical_view_name="archive:podcast-feed",
            paged_view_name="archive:podcast-feed-page",
            feed_title="Archive Podcast",
            feed_description=(
                "Podcast-style archive feed for items with stable local audio enclosures."
            ),
            page_description="Archive podcast feed page {page}.",
            podcast_decisions=decisions,
            feed_image_path="archive/podcast-cover.png",
        )


@require_GET
def weekly_items_json(request: HttpRequest, week: str) -> JsonResponse:
    try:
        page = week_page_from_token(week)
    except ValueError:
        return JsonResponse({"error": "Invalid week"}, status=400)

    starts_at, ends_at = week_bounds(page)
    items = Item.objects.filter(
        is_public=True,
        shared_at__gte=starts_at,
        shared_at__lt=ends_at,
    ).order_by("shared_at", "id")
    cursor = request.GET.get("cursor")
    if cursor is not None:
        try:
            if len(cursor) > 256:
                raise ValueError
            shared_at, item_id = signing.loads(cursor, salt=f"week-json:{page.token}")
            shared_at = parse_datetime(shared_at)
            if (
                shared_at is None
                or timezone.is_naive(shared_at)
                or type(item_id) is not int
                or not 0 < item_id < 2**63
            ):
                raise ValueError
        except (signing.BadSignature, ValueError, TypeError):
            return JsonResponse({"error": "Invalid cursor"}, status=400)
        items = items.filter(Q(shared_at__gt=shared_at) | Q(shared_at=shared_at, id__gt=item_id))
    page_items = list(
        items.only(
            "id",
            "kind",
            "classification_rule",
            "title",
            "original_url",
            "short_summary",
            "tags",
            "source",
            "author",
            "shared_at",
            "published_at",
        )[: WEEK_PAGE_SIZE + 1]
    )
    next_url = None
    if len(page_items) > WEEK_PAGE_SIZE:
        page_items = page_items[:WEEK_PAGE_SIZE]
        last = page_items[-1]
        next_cursor = signing.dumps(
            [last.shared_at.isoformat(), last.pk], salt=f"week-json:{page.token}"
        )
        next_url = request.path + "?" + urlencode({"cursor": next_cursor})

    return JsonResponse(
        {
            "week": page.token,
            "next": next_url,
            "items": [
                {
                    "id": item.pk,
                    "kind": item.kind,
                    "kind_display": item.get_kind_display(),
                    "classification_rule": item.classification_rule,
                    "title": item.display_title,
                    "original_url": item.original_url,
                    "short_summary": item.short_summary,
                    "tags": item.tag_list,
                    "source": item.source,
                    "author": item.author,
                    "shared_at": item.shared_at.isoformat(),
                    "published_at": item.published_at.isoformat() if item.published_at else None,
                }
                for item in page_items
            ],
        }
    )


def _podcast_enclosure_attributes(
    request: HttpRequest, item: Item, decision: PodcastFeedDecision
) -> dict[str, str | int]:
    if decision.enclosure_source == "generated_article_audio":
        return {
            "enclosure_url": request.build_absolute_uri(
                reverse("archive:item-article-audio", kwargs={"pk": item.pk})
            ),
            "enclosure_type": item.article_audio_content_type or "audio/mpeg",
            "enclosure_length": item.article_audio_size_bytes or 0,
        }
    return {
        "enclosure_url": request.build_absolute_uri(item.stable_audio_enclosure_url),
        "enclosure_type": item.stable_audio_content_type,
        "enclosure_length": item.stable_audio_size_bytes,
    }
