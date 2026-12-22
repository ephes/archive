from __future__ import annotations

import json

import pytest

from archive.metadata import extract_metadata_from_html

BASE_URL = "https://example.com/post"
REFUSED = "javascript:alert(1)"


@pytest.mark.parametrize(
    "prop",
    ["og:audio", "og:audio:url", "twitter:player:stream", "og:video", "og:video:url"],
)
@pytest.mark.parametrize(
    "values",
    [(REFUSED, "/episode.mp3"), ("/episode.mp3", REFUSED), ("/episode.mp3", "/later.mp3")],
)
def test_repeated_media_property_keeps_first_admitted_value(prop, values) -> None:
    tags = "".join(f'<meta property="{prop}" content="{value}">' for value in values)
    html = (
        '<meta property="og:title" content="First title">'
        '<meta property="og:title" content="Second title">'
        f"{tags}<video src='/fallback.mp4'></video>"
    )

    result = extract_metadata_from_html(html, base_url=BASE_URL)

    assert result.media_url == "https://example.com/episode.mp3"
    assert result.title == "First title"


def test_refused_open_graph_hint_falls_through_to_the_next_admitted_hint() -> None:
    html = f"""
    <html><head>
      <meta property="og:audio" content="{REFUSED}">
      <meta property="og:audio:url" content="/media/episode.mp3">
    </head><body>
      <video src="https://cdn.example.com/lower-priority.mp4"></video>
    </body></html>
    """
    result = extract_metadata_from_html(html, base_url=BASE_URL)

    assert result.media_url == "https://example.com/media/episode.mp3"
    assert result.audio_url == "https://example.com/media/episode.mp3"


def test_media_property_priority_precedes_document_order() -> None:
    html = f"""
    <meta property="og:audio:url" content="/secondary.mp3">
    <meta property="og:audio" content="{REFUSED}">
    <meta property="og:audio" content="/preferred.mp3">
    """

    result = extract_metadata_from_html(html, base_url=BASE_URL)

    assert result.media_url == "https://example.com/preferred.mp3"


@pytest.mark.parametrize(
    "prop,expected_audio_url",
    [
        ("og:audio", "https://example.com/download?id=123"),
        ("og:audio:url", "https://example.com/download?id=123"),
        ("twitter:player:stream", ""),
        ("og:video", ""),
    ],
)
def test_extensionless_media_keeps_explicit_audio_evidence(prop, expected_audio_url) -> None:
    html = f"""
    <meta property="{prop}" content="{REFUSED}">
    <meta property="{prop}" content="/download?id=123">
    """

    result = extract_metadata_from_html(html, base_url=BASE_URL)

    assert result.media_url == "https://example.com/download?id=123"
    assert result.audio_url == expected_audio_url


def test_refused_jsonld_hint_falls_through_to_the_next_admitted_field() -> None:
    html = f"""
    <html><head>
      <script type="application/ld+json">
        {{"@type": "AudioObject", "contentUrl": "{REFUSED}",
          "embedUrl": "/media/episode.mp3"}}
      </script>
    </head><body>
      <video src="https://cdn.example.com/lower-priority.mp4"></video>
    </body></html>
    """
    result = extract_metadata_from_html(html, base_url=BASE_URL)

    assert result.media_url == "https://example.com/media/episode.mp3"
    assert result.audio_url == "https://example.com/media/episode.mp3"


def test_refused_first_html_audio_source_falls_through_to_the_next_one() -> None:
    html = f"""
    <html><body>
      <audio src="{REFUSED}"></audio>
      <audio><source src="/media/episode.mp3"></audio>
    </body></html>
    """
    result = extract_metadata_from_html(html, base_url=BASE_URL)

    assert result.audio_url == "https://example.com/media/episode.mp3"


def test_refused_first_html_video_source_falls_through_to_the_next_one() -> None:
    html = f"""
    <html><body>
      <video src="{REFUSED}"></video>
      <video src="/media/clip.mp4"></video>
    </body></html>
    """
    result = extract_metadata_from_html(html, base_url=BASE_URL)

    assert result.media_url == "https://example.com/media/clip.mp4"


def _jsonld_page(record: dict) -> str:
    return f'<script type="application/ld+json">{json.dumps(record)}</script>'


@pytest.mark.parametrize("field", ["associatedMedia", "contentUrl"])
@pytest.mark.parametrize(
    "entries",
    [
        [{"@type": "MediaObject", "contentUrl": "/media/episode.mp3"}],
        [{"@type": "AudioObject", "url": "/player", "contentUrl": "/media/episode.mp3"}],
        ["/media/episode.mp3"],
        [
            {"@type": "ImageObject", "url": "/cover.jpg"},
            {"@type": "MediaObject", "contentUrl": "http://[broken/first.mp3"},
            None,
            {"@type": "AudioObject", "contentUrl": "/media/episode.mp3"},
            {"@type": "AudioObject", "contentUrl": "/media/later.mp3"},
        ],
    ],
)
def test_jsonld_media_list_supplies_its_first_admitted_audio(field, entries) -> None:
    html = _jsonld_page({"@type": "PodcastEpisode", "name": "Episode", field: entries})

    result = extract_metadata_from_html(html, base_url=BASE_URL)

    assert result.media_url == "https://example.com/media/episode.mp3"
    assert result.audio_url == "https://example.com/media/episode.mp3"


@pytest.mark.parametrize(
    "fields",
    [
        {"url": ["/clip.mp4", "/media/episode.mp3"]},
        {"associatedMedia": {"contentUrl": ["/clip.mp4", "/media/episode.mp3"]}},
        {"associatedMedia": [{"contentUrl": ["/clip.mp4", "/media/episode.mp3"]}]},
        {"associatedMedia": [["/clip.mp4"], ["/media/episode.mp3"]]},
    ],
)
def test_every_jsonld_media_list_prefers_audio_over_video(fields) -> None:
    result = extract_metadata_from_html(_jsonld_page(fields), base_url=BASE_URL)

    assert result.media_url == "https://example.com/media/episode.mp3"
    assert result.audio_url == "https://example.com/media/episode.mp3"


@pytest.mark.parametrize(
    "headline", ["\ud800 broken", ["\ud800 broken"], ["\ud800 broken", "Usable"]]
)
def test_jsonld_text_that_cannot_be_stored_is_skipped(headline) -> None:
    record = {"headline": headline, "name": "Usable", "contentUrl": ["/\ud800.mp3", "/ok.mp3"]}

    result = extract_metadata_from_html(_jsonld_page(record), base_url=BASE_URL)

    assert result.title == "Usable"
    assert result.audio_url == "https://example.com/ok.mp3"


def test_jsonld_media_list_without_audio_falls_through() -> None:
    record = {
        "@type": "NewsArticle",
        "headline": ["Headline", "Alternative"],
        "associatedMedia": [
            {"@type": "ImageObject", "url": "/cover.jpg"},
            {"@type": "VideoObject", "contentUrl": "/clip.mp4"},
        ],
    }
    result = extract_metadata_from_html(_jsonld_page(record), base_url=BASE_URL)

    assert result.media_url == ""
    assert result.audio_url == ""
    assert result.title == "Headline"
