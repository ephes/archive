from django.urls import path

from archive.feeds import podcast_feed, rss_feed, weekly_items_json
from archive.item_api import api_create_item, api_update_item
from archive.public_audio import item_archived_audio, item_article_audio
from archive.views import (
    ArchiveLoginView,
    ArchiveLogoutView,
    ItemCreateView,
    item_detail,
    overview,
    processing_health,
    robots_txt,
    search,
)

app_name = "archive"

urlpatterns = [
    path("", overview, name="overview"),
    path("robots.txt", robots_txt, name="robots-txt"),
    path("search/", search, name="search"),
    path("api/items/", api_create_item, name="api-items"),
    path("api/items/<int:pk>/", api_update_item, name="api-item"),
    path("api/health/", processing_health, name="processing-health"),
    path("feeds/rss.xml", rss_feed, name="rss-feed"),
    path("feeds/rss/page/<int:page>.xml", rss_feed, name="rss-feed-page"),
    path("feeds/week/<str:week>.json", weekly_items_json, name="weekly-items-json"),
    path("feeds/podcast.xml", podcast_feed, name="podcast-feed"),
    path("feeds/podcast/page/<int:page>.xml", podcast_feed, name="podcast-feed-page"),
    path("items/new/", ItemCreateView.as_view(), name="item-new"),
    path("items/<int:pk>/audio/", item_archived_audio, name="item-archived-audio"),
    path("items/<int:pk>/article-audio/", item_article_audio, name="item-article-audio"),
    path("items/<int:pk>/", item_detail, name="item-detail"),
    path("accounts/login/", ArchiveLoginView.as_view(), name="login"),
    path("accounts/logout/", ArchiveLogoutView.as_view(), name="logout"),
]
