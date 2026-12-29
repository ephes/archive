"""The pages of the site: overview, search, detail, capture form and login."""

from __future__ import annotations

import re

from django.contrib import messages
from django.contrib.auth.views import LoginView, LogoutView
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import connection
from django.db.models import Value
from django.db.models.functions import Coalesce, NullIf, Substr, TruncWeek
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET
from django.views.generic.edit import CreateView

from archive.capture import classify_and_capture_item
from archive.forms import ArchiveAuthenticationForm, ItemForm
from archive.models import Item
from archive.processing_health import processing_health_snapshot
from archive.transcript_display import split_transcript_for_display
from archive.weeks import to_week_page, week_bounds

OVERVIEW_PAGE_SIZE = 50
SEARCH_PAGE_SIZE = 20
SEARCH_EXCERPT_CHARS = 240
SEARCH_MAX_CHARS = 512
SEARCH_MAX_TERMS = 32
SEARCH_MAX_TERM_CHARS = 64
SEARCH_TOKEN_RE = re.compile(r"\w+")
SEARCH_LIMIT_MESSAGE = (
    f"Search allows at most {SEARCH_MAX_CHARS} characters, {SEARCH_MAX_TERMS} terms "
    f"and {SEARCH_MAX_TERM_CHARS} characters per term."
)


class ArchiveLoginView(LoginView):
    authentication_form = ArchiveAuthenticationForm
    template_name = "registration/login.html"


class ArchiveLogoutView(LogoutView):
    pass


def _build_week_navigation(items) -> list:
    weeks = (
        items.annotate(week_start=TruncWeek("shared_at", tzinfo=timezone.get_current_timezone()))
        .order_by("-week_start")
        .values_list("week_start", flat=True)
        .distinct()
    )
    return [to_week_page(week_start) for week_start in weeks]


def _build_search_match_query(raw_query: str) -> str:
    if len(raw_query) > SEARCH_MAX_CHARS:
        raise ValidationError(SEARCH_LIMIT_MESSAGE)
    tokens = SEARCH_TOKEN_RE.findall(raw_query.lower())
    if len(tokens) > SEARCH_MAX_TERMS or any(len(t) > SEARCH_MAX_TERM_CHARS for t in tokens):
        raise ValidationError(SEARCH_LIMIT_MESSAGE)
    return " AND ".join(f"{token}*" for token in tokens)


def _search_public_item_page(raw_query: str, number):
    match_query = _build_search_match_query(raw_query)
    if not match_query:
        return Paginator([], SEARCH_PAGE_SIZE).get_page(number)

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM archive_item_fts
            JOIN archive_item AS item ON item.id = archive_item_fts.rowid
            WHERE archive_item_fts MATCH %s
              AND item.is_public = 1
            """,
            [match_query],
        )
        result_count = cursor.fetchone()[0]
        # A range supplies exact pagination metadata without allocating matching ids.
        page_obj = Paginator(range(result_count), SEARCH_PAGE_SIZE).get_page(number)
        if not result_count:
            page_obj.object_list = []
            return page_obj
        cursor.execute(
            """
            SELECT item.id
            FROM archive_item_fts
            JOIN archive_item AS item ON item.id = archive_item_fts.rowid
            WHERE archive_item_fts MATCH %s
              AND item.is_public = 1
            ORDER BY bm25(archive_item_fts), item.shared_at DESC, item.id DESC
            LIMIT %s OFFSET %s
            """,
            [match_query, SEARCH_PAGE_SIZE, (page_obj.number - 1) * SEARCH_PAGE_SIZE],
        )
        page_obj.object_list = [row[0] for row in cursor.fetchall()]
        return page_obj


@require_GET
def overview(request: HttpRequest) -> HttpResponse:
    public_items = Item.objects.filter(is_public=True)
    week_pages = _build_week_navigation(public_items)
    requested_week = request.GET.get("week")

    if week_pages:
        if requested_week:
            current_index = next(
                (i for i, page in enumerate(week_pages) if page.token == requested_week), None
            )
            if current_index is None:
                return HttpResponseBadRequest("Unknown week")
        else:
            current_index = 0
        current_page = week_pages[current_index]
        starts_at, ends_at = week_bounds(current_page)
        items = (
            public_items.filter(shared_at__gte=starts_at, shared_at__lt=ends_at)
            .order_by("-shared_at", "-pk")
            .only(
                "id",
                "kind",
                "title",
                "original_url",
                "shared_at",
                "source",
                "short_summary",
                "notes",
            )
        )
        newer_page = week_pages[current_index - 1] if current_index > 0 else None
        older_page = week_pages[current_index + 1] if current_index + 1 < len(week_pages) else None
    else:
        current_page = None
        items = public_items.none()
        newer_page = None
        older_page = None

    page_obj = Paginator(items, OVERVIEW_PAGE_SIZE).get_page(request.GET.get("page") or 1)
    return render(
        request,
        "archive/overview.html",
        {
            "items": page_obj.object_list,
            "page_obj": page_obj,
            "current_page": current_page,
            "newer_page": newer_page,
            "older_page": older_page,
        },
    )


@require_GET
def search(request: HttpRequest) -> HttpResponse:
    raw_query = request.GET.get("q") or ""
    search_error = ""
    try:
        page_obj = _search_public_item_page(raw_query, request.GET.get("page") or 1)
    except ValidationError as exc:
        search_error = exc.messages[0]
        page_obj = Paginator([], SEARCH_PAGE_SIZE).get_page(1)
    items_by_id = (
        Item.objects.filter(is_public=True)
        .only("id", "kind", "title", "original_url", "shared_at", "source")
        .annotate(
            card_excerpt=Substr(
                Coalesce(
                    NullIf("short_summary", Value("")),
                    NullIf("notes", Value("")),
                    NullIf("long_summary", Value("")),
                    "transcript",
                ),
                1,
                SEARCH_EXCERPT_CHARS + 1,
            )
        )
        .in_bulk(page_obj.object_list)
    )
    results = [items_by_id[item_id] for item_id in page_obj.object_list if item_id in items_by_id]

    return render(
        request,
        "archive/search.html",
        {
            "search_query": raw_query[:SEARCH_MAX_CHARS].strip(),
            "search_error": search_error,
            "excerpt_chars": SEARCH_EXCERPT_CHARS,
            "results": results,
            "page_obj": page_obj,
            "result_count": page_obj.paginator.count,
        },
        status=400 if search_error else 200,
    )


@require_GET
def processing_health(request: HttpRequest) -> JsonResponse:
    """Unauthenticated processing health for monitoring: step counts and timestamps only."""
    response = JsonResponse(processing_health_snapshot())
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def robots_txt(request: HttpRequest) -> HttpResponse:
    return HttpResponse("User-agent: *\nDisallow: /\n", content_type="text/plain; charset=utf-8")


@require_GET
def item_detail(request: HttpRequest, pk: int) -> HttpResponse:
    item = get_object_or_404(Item, pk=pk, is_public=True)
    return render(
        request,
        "archive/detail.html",
        {
            "item": item,
            "transcript_paragraphs": split_transcript_for_display(item.transcript),
        },
    )


class ItemCreateView(CreateView):
    model = Item
    form_class = ItemForm
    template_name = "archive/item_form.html"

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if not request.user.is_authenticated:
            return redirect(f"{reverse('archive:login')}?next={request.path}")
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        item = form.save(commit=False)
        item, created = classify_and_capture_item(item, explicit_kind=item.kind)
        if not created:
            return self.render_to_response(self.get_context_data(form=form, duplicate_item=item))
        if not item.is_public:
            # The detail page answers 404 for private items, which looks like a failed save.
            messages.success(
                self.request,
                f"Saved as private item #{item.pk}. It has no public page; "
                "you find it in the admin.",
            )
            return redirect("archive:item-new")
        return redirect(item.get_absolute_url())
