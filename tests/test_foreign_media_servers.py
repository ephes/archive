"""Fetches of other people's pages and media, against real loopback servers."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.client import InvalidURL
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request

import pytest

from archive import media_archival, safe_fetch, summaries, video_page_download
from archive.media_archival import MediaArchivalError, archive_item_audio
from archive.metadata import extract_metadata_from_url
from archive.models import Item, ItemKind
from archive.safe_fetch import ascii_url, open_public_url
from archive.summaries import (
    SummaryGenerationError,
    SummarySource,
    extract_summary_source_from_url,
)
from archive.transcriptions import _download_remote_media


@pytest.fixture
def server(monkeypatch):
    """Answers by path; a reply is (headers, body) or a function taking the handler."""
    monkeypatch.setenv("ARCHIVE_FETCH_PRIVATE_HOSTS", "127.0.0.1")
    replies: dict = {}
    seen: list[tuple[str, str]] = []
    closing = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers["Host"]))
            self.close_connection = True
            reply = replies[self.path]
            try:
                if callable(reply):
                    reply(self)
                    return
                headers, body = reply
                self.send_response(302 if "Location" in headers else 200)
                for name, value in {"Content-Length": str(len(body)), **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(
        url=f"http://127.0.0.1:{httpd.server_port}",
        port=httpd.server_port,
        replies=replies,
        seen=seen,
        closing=closing,
    )
    closing.set()
    httpd.shutdown()
    httpd.server_close()
    thread.join()


def _podcast(url: str) -> Item:
    return Item.objects.create(
        original_url="https://example.com/episode",
        audio_url=url,
        kind=ItemKind.PODCAST_EPISODE,
    )


# Addresses with spaces or non-ASCII characters


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://example.com/K%C3%A4se?a=b%20c#x", "https://example.com/K%C3%A4se?a=b%20c#x"),
        ("https://example.com/Käse", "https://example.com/K%C3%A4se"),
        ("https://example.com/K%C3%A4se/Größe", "https://example.com/K%C3%A4se/Gr%C3%B6%C3%9Fe"),
        ("https://example.com/Folge 12.mp3", "https://example.com/Folge%2012.mp3"),
        ("https://example.com/?q=ä b&c=100%", "https://example.com/?q=%C3%A4%20b&c=100%"),
        ("https://müller.example:8443/a", "https://xn--mller-kva.example:8443/a"),
        ("http://[::1]:8080/ä", "http://[::1]:8080/%C3%A4"),
    ],
)
def test_ascii_url_encodes_only_what_http_cannot_carry(url, expected):
    assert ascii_url(url) == expected


@pytest.mark.parametrize("url", ["http://127.0.0.1/ä\r\nX-Injected: 1", "http://127.0.0.1/ä\tb"])
def test_control_characters_stay_refused(server, url):
    url = url.replace("127.0.0.1", f"127.0.0.1:{server.port}")
    assert ascii_url(url) == url
    with pytest.raises(InvalidURL):
        open_public_url(Request(url), timeout=2)
    assert server.seen == []


def test_page_with_umlaut_address_is_read(server):
    page = b"<html><head><title>Kaese</title></head><body><p>Text</p><audio src='a b.mp3'></audio>"
    server.replies["/wiki/K%C3%A4se"] = ({"Content-Type": "text/html"}, page)

    metadata = extract_metadata_from_url(f"{server.url}/wiki/Käse")

    assert metadata.title == "Kaese"
    # The stored media address keeps the page's spelling, so deduplication does not change.
    assert metadata.audio_url == f"{server.url}/wiki/a b.mp3"
    assert extract_summary_source_from_url(f"{server.url}/wiki/Käse").extracted_text == "Text"


@pytest.mark.django_db
def test_media_with_space_and_umlaut_is_archived(server):
    server.replies["/Folge%2012%20%C3%BC.mp3"] = ({"Content-Type": "audio/mpeg"}, b"audio")

    archived = archive_item_audio(_podcast(f"{server.url}/Folge 12 ü.mp3"))

    assert archived.object_name.endswith("/source.mp3")
    assert archived.size_bytes == 5


def test_unredirected_response_keeps_the_given_address(server):
    server.replies["/%C3%A4"] = ({"Content-Type": "text/html"}, b"page")
    server.replies["/moved/%C3%A4"] = ({"Location": "/%C3%A4"}, b"")

    with open_public_url(Request(f"{server.url}/ä"), timeout=2) as response:
        assert response.geturl() == f"{server.url}/ä"
    with open_public_url(Request(f"{server.url}/moved/ä"), timeout=2) as response:
        assert response.geturl() == f"{server.url}/%C3%A4"


def test_internationalized_host_is_sent_and_checked_in_ascii(server, monkeypatch):
    resolved = []

    def resolve(host, port):
        resolved.append(host)
        return [(2, 1, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(safe_fetch, "resolve_host", resolve)
    server.replies["/"] = ({"Content-Type": "text/html"}, b"page")
    url = f"http://müller.example:{server.port}/"

    with pytest.raises(OSError, match="non-public network address"):
        open_public_url(Request(url), timeout=2)
    assert server.seen == []

    monkeypatch.setenv("ARCHIVE_FETCH_PRIVATE_HOSTS", "xn--mller-kva.example")
    with open_public_url(Request(url), timeout=2) as response:
        assert response.read() == b"page"
    assert server.seen == [("/", f"xn--mller-kva.example:{server.port}")]
    assert set(resolved) == {"xn--mller-kva.example"}


@pytest.mark.parametrize("host", ["１２７.0.0.1", "127。0。0。1", "ⓛocalhost"])
def test_unicode_spellings_of_loopback_stay_blocked(server, monkeypatch, host):
    monkeypatch.delenv("ARCHIVE_FETCH_PRIVATE_HOSTS")
    with pytest.raises(OSError, match="non-public network address"):
        open_public_url(Request(f"http://{host}:{server.port}/"), timeout=2)
    assert server.seen == []


def test_unencodable_host_is_refused():
    with pytest.raises(safe_fetch.BlockedFetchError, match="Host name is not valid"):
        open_public_url(Request(f"http://{'ä' * 80}.example/"), timeout=2)


# Servers that stop sending


def _stall(server, content_type):
    def reply(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        handler.wfile.write(b"x" * 10)
        handler.wfile.flush()
        server.closing.wait(30)

    return reply


def _drip(server, step):
    def reply(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html" if step > 0.2 else "audio/mpeg")
        handler.send_header("Content-Length", "20")
        handler.end_headers()
        for _ in range(20):
            handler.wfile.write(b"x")
            handler.wfile.flush()
            if server.closing.wait(step):
                return

    return reply


@pytest.mark.django_db
def test_silent_media_server_ends_the_download_long_before_the_budget(server, monkeypatch):
    monkeypatch.setattr(media_archival, "MEDIA_STALL_TIMEOUT_SECONDS", 1)
    server.replies["/a.mp3"] = _stall(server, "audio/mpeg")
    started = time.monotonic()

    with pytest.raises(MediaArchivalError, match="timed out"):
        archive_item_audio(_podcast(f"{server.url}/a.mp3"), timeout=25)

    assert time.monotonic() - started < 10


@pytest.mark.django_db
def test_slow_but_steady_media_server_may_outlast_the_stall_limit(server, monkeypatch):
    monkeypatch.setattr(media_archival, "MEDIA_STALL_TIMEOUT_SECONDS", 1)
    server.replies["/a.mp3"] = _drip(server, 0.1)

    assert archive_item_audio(_podcast(f"{server.url}/a.mp3"), timeout=25).size_bytes == 20


def test_real_ytdlp_child_resumes_after_a_stalled_connection(server, tmp_path):
    body = bytes(range(256)) * 1000
    requests = []

    def reply(handler):
        requests.append(handler.headers["Range"])
        start = int((handler.headers["Range"] or "bytes=0-").split("=")[1].split("-")[0])
        handler.send_response(206 if start else 200)
        handler.send_header("Content-Type", "audio/mpeg")
        handler.send_header("Accept-Ranges", "bytes")
        if start:
            handler.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
        handler.send_header("Content-Length", str(len(body) - start))
        handler.end_headers()
        if len(requests) == 2:  # The first request only identifies the file.
            handler.wfile.write(body[:100_000])
            handler.wfile.flush()
            server.closing.wait(30)
            return
        handler.wfile.write(body[start:])

    server.replies["/a.mp3"] = reply
    request = {
        "url": f"{server.url}/a.mp3",
        "options": {
            "outtmpl": str(tmp_path / "source.%(ext)s"),
            "quiet": True,
            "noprogress": True,
            "no_warnings": True,
            "nopart": True,
            "socket_timeout": 1,
            "retries": media_archival.YTDLP_RETRIES,
        },
        "max_source_bytes": 10_000_000,
    }
    result = subprocess.run(
        [sys.executable, "-I", str(Path(video_page_download.__file__))],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert (tmp_path / "source.mp3").read_bytes() == body
    assert len(requests) == 3


# Media types


@pytest.mark.django_db
@pytest.mark.parametrize("declared", ["audio/mp3", "audio/x-mp3", "audio/mpeg"])
def test_mp3_type_spellings_are_archived_as_mpeg(server, declared):
    server.replies["/listen?id=1"] = ({"Content-Type": declared}, b"audio")

    archived = archive_item_audio(_podcast(f"{server.url}/listen?id=1"))

    assert archived.object_name.endswith("/source.mp3")
    assert archived.content_type == "audio/mpeg"
    media = _download_remote_media(f"{server.url}/listen?id=1", timeout=10)
    assert (media.filename, media.content_type) == ("transcription-input.mp3", "audio/mpeg")


@pytest.mark.django_db
@pytest.mark.parametrize("declared", ["application/octet-stream", "binary/octet-stream"])
def test_requested_file_name_decides_after_a_redirect_to_an_untyped_blob(server, declared):
    server.replies["/ep.m4a"] = ({"Location": "/blob/abc"}, b"")
    server.replies["/blob/abc"] = ({"Content-Type": declared}, b"audio")

    archived = archive_item_audio(_podcast(f"{server.url}/ep.m4a"))

    assert archived.object_name.endswith("/source.m4a")
    assert archived.content_type.startswith("audio/")
    media = _download_remote_media(f"{server.url}/ep.m4a", timeout=10)
    assert (media.filename, media.content_type) == ("transcription-input.m4a", "audio/mp4")


@pytest.mark.django_db
def test_untyped_direct_video_uses_the_requested_file_name(server, tmp_path):
    server.replies["/clip.mp4"] = ({"Location": "/blob/abc"}, b"")
    server.replies["/blob/abc"] = ({"Content-Type": "application/octet-stream"}, b"video")

    path, content_type, size = media_archival._download_direct_video_source(
        source_url=f"{server.url}/clip.mp4", temp_dir=tmp_path, timeout=10
    )

    assert (path.name, content_type, size) == ("source.mp4", "video/mp4", 5)


@pytest.mark.django_db
def test_specific_foreign_type_is_not_overruled_by_the_requested_file_name(server):
    server.replies["/ep.mp3"] = ({"Location": "/blob/abc"}, b"")
    server.replies["/blob/abc"] = ({"Content-Type": "image/png"}, b"image")

    with pytest.raises(MediaArchivalError, match="Unsupported media type for archival: image/png"):
        archive_item_audio(_podcast(f"{server.url}/ep.mp3"))


# The page behind a summary


def test_summary_source_has_one_total_time_limit(server):
    server.replies["/slow"] = _drip(server, 0.5)
    started = time.monotonic()

    with pytest.raises(SummaryGenerationError, match="exceeded the total timeout"):
        extract_summary_source_from_url(f"{server.url}/slow", timeout=2)

    assert time.monotonic() - started < 6


@pytest.mark.parametrize("declared", ["audio/mpeg", "video/mp4", "application/octet-stream"])
def test_non_text_summary_source_is_empty(server, declared):
    server.replies["/episode"] = ({"Content-Type": declared}, b"\0" * 2048)

    assert extract_summary_source_from_url(f"{server.url}/episode") == SummarySource()


def test_plain_text_summary_source_is_read(server):
    server.replies["/note"] = ({"Content-Type": "text/plain; charset=utf-8"}, "Größe".encode())

    assert extract_summary_source_from_url(f"{server.url}/note").extracted_text == "Größe"


def test_page_shorter_than_its_declared_length_is_refused(server):
    page = b"<html><body><p>Half an article"
    server.replies["/cut"] = ({"Content-Type": "text/html", "Content-Length": "1000"}, page)

    with pytest.raises(SummaryGenerationError, match="Could not fetch summary source"):
        extract_summary_source_from_url(f"{server.url}/cut")


def test_charset_with_a_nul_character_is_a_source_error(server):
    content_type = "text/html; charset*=utf-8''utf-8%00"
    server.replies["/"] = ({"Content-Type": content_type}, b"<p>Text</p>")

    with pytest.raises(SummaryGenerationError, match="charset is unsupported or invalid"):
        extract_summary_source_from_url(f"{server.url}/")


@pytest.mark.django_db
def test_page_that_breaks_off_does_not_fail_the_summary(server, monkeypatch, settings):
    def cut_off(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        handler.wfile.write(b"1000\r\n<html><body><p>Text")

    settings.ARCHIVE_SUMMARY_API_KEY = "synthetic"
    reply = '{"short_summary": "Kurz", "long_summary": "Lang", "tags": ["tag"]}'
    monkeypatch.setattr(summaries, "_request_summary", lambda **kwargs: reply)
    server.replies["/cut"] = cut_off
    item = Item.objects.create(original_url=f"{server.url}/cut", title="Titel")

    assert summaries.generate_item_summaries(item).short_summary == "Kurz"
