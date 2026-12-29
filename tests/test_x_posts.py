"""Posts on X, whose own pages are empty without a browser, read through oEmbed."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from archive import x_posts
from archive.metadata import extract_metadata_from_url
from archive.remote_fetch import MetadataExtractionError
from archive.summaries import SummaryGenerationError, extract_summary_source_from_url

POST_URL = "https://x.com/ada/status/1234567890123456789?s=12"
SHORT_LINK = '<a href="https://t.co/Abc123">https://t.co/Abc123</a>'


def _answer(text: str, **changes) -> bytes:
    embed = (
        f'<blockquote class="twitter-tweet"><p lang="de" dir="ltr">{text}</p>&mdash; Ada &lt;3 '
        '(@ada) <a href="https://x.com/ada/status/1">December 20, 2026</a></blockquote>\n'
    )
    post = {"author_name": 'Ada "<3"', "author_url": "https://x.com/ada", "html": embed}
    return json.dumps({**post, **changes}).encode()


@pytest.fixture
def oembed(monkeypatch):
    """A loopback oEmbed service; tests set its answer and see the posts asked for."""

    class Handler(BaseHTTPRequestHandler):
        status = 200
        body = _answer("Erste Zeile &amp; mehr<br><br>Zweite Zeile " + SHORT_LINK)
        asked: list[str] = []

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.asked.append(parse_qs(urlsplit(self.path).query)["url"][0])
            self.send_response(self.status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(self.body)))
            self.end_headers()
            self.wfile.write(self.body)

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    monkeypatch.setenv("ARCHIVE_FETCH_PRIVATE_HOSTS", "127.0.0.1")
    monkeypatch.setattr(x_posts, "_OEMBED_URL", f"http://127.0.0.1:{httpd.server_port}/oembed")
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield Handler
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_post_gets_its_author_and_text(oembed):
    result = extract_metadata_from_url(POST_URL)
    source = extract_summary_source_from_url(POST_URL)

    assert result.title == 'Ada "<3" (@ada) on X'
    assert result.author == 'Ada "<3"'
    assert result.source == "X (formerly Twitter)"
    assert result.kind_hint == "article"
    assert source.extracted_text == "Erste Zeile & mehr Zweite Zeile"
    assert oembed.asked == ["https://x.com/i/status/1234567890123456789"] * 2


@pytest.mark.parametrize("text", [SHORT_LINK, f"{SHORT_LINK}<br><br>&nbsp;{SHORT_LINK}"])
def test_post_without_text_of_its_own_is_no_article(oembed, text):
    oembed.body = _answer(text)

    result = extract_metadata_from_url(POST_URL)

    assert result.title == 'Ada "<3" (@ada) on X'
    assert result.kind_hint == ""
    assert extract_summary_source_from_url(POST_URL).extracted_text == ""


def test_missing_post_fails_instead_of_being_titled_x(oembed):
    oembed.status = 404

    with pytest.raises(MetadataExtractionError, match="HTTP 404"):
        extract_metadata_from_url(POST_URL)
    with pytest.raises(SummaryGenerationError, match="HTTP 404"):
        extract_summary_source_from_url(POST_URL)


@pytest.mark.parametrize(
    "body",
    [b"<html></html>", b"[]", _answer("Text", author_name=None), _answer("Text", html="Text")],
)
def test_unusable_answer_is_a_fetch_failure(oembed, body):
    oembed.body = body

    with pytest.raises(MetadataExtractionError, match="X returned no readable post"):
        extract_metadata_from_url(POST_URL)


@pytest.mark.parametrize(
    "url",
    [
        "https://twitter.com/ada/status/12",
        "https://mobile.twitter.com/ada/status/12",
        "https://x.com/i/web/status/12",
        "https://X.com/ada/status/12/photo/1",
    ],
)
def test_other_addresses_of_a_post(url):
    assert "x.com%2Fi%2Fstatus%2F12&" in x_posts.x_post_oembed_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/ada",
        "https://x.com/ada/status/12abc",
        "https://example.org/ada/status/12",
        "https://x.com.example.org/ada/status/12",
        "https://[x.com/ada/status/12",
    ],
)
def test_other_links_are_fetched_themselves(url):
    assert x_posts.x_post_oembed_url(url) == ""
