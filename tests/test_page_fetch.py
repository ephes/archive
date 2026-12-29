"""Redirected and unrequested gzip pages, fetched from a real loopback server."""

from __future__ import annotations

import gzip
import os
import threading
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO

import pytest

from archive.direct_media_download import unpack_gzip
from archive.metadata import extract_metadata_from_url
from archive.remote_fetch import MetadataExtractionError
from archive.summaries import (
    MAX_SUMMARY_SOURCE_BYTES,
    SummaryGenerationError,
    extract_summary_source_from_url,
)

PAGE = (
    "<html><head><title>Folge 1</title></head>"
    "<body><p>Ein Absatz über die Folge.</p><audio src='audio.mp3'></audio></body></html>"
).encode()
PACKED = gzip.compress(PAGE)
BODIES = {
    "/podcast/folge-1/": (PAGE, None),
    "/gzip/": (PACKED, "gzip"),
    "/x-gzip/": (PACKED, "X-GZIP"),
    "/mislabelled/": (PAGE, "gzip"),
    "/two-members/": (gzip.compress(PAGE[:60]) + gzip.compress(PAGE[60:]), "gzip"),
    "/broken/": (PACKED[:10] + b"\xff" * 40, "gzip"),
    "/bad-header/": (b"\x1f\x8b" + b"\xff" * 40, "gzip"),
    "/cut-off/": (PACKED[:-20], "gzip"),
    "/bomb/": (
        gzip.compress(b"<html><head>" + b" " * (8 * MAX_SUMMARY_SOURCE_BYTES)),
        "gzip",
    ),
    "/large/": (gzip.compress(PAGE + os.urandom(1024).hex().encode() * 1024), "gzip"),
}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/s/abc":
            self.send_response(302)
            self.send_header(
                "Location", f"http://localhost:{self.server.server_port}/podcast/folge-1/"
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body, encoding = BODIES[self.path]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("ARCHIVE_FETCH_PRIVATE_HOSTS", "127.0.0.1,localhost")
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_relative_media_links_resolve_against_the_redirect_target(server):
    result = extract_metadata_from_url(f"{server}/s/abc")

    final_host = server.replace("http://127.0.0.1", "localhost")
    assert result.title == "Folge 1"
    assert result.audio_url == f"http://{final_host}/podcast/folge-1/audio.mp3"
    assert result.source == final_host


@pytest.mark.parametrize(
    "path", ["/gzip/", "/x-gzip/", "/two-members/", "/mislabelled/", "/large/"]
)
def test_metadata_reads_unrequested_gzip(server, path):
    result = extract_metadata_from_url(server + path)

    assert result.title == "Folge 1"
    assert result.audio_url == f"{server}{path}audio.mp3"


@pytest.mark.parametrize("path", ["/gzip/", "/x-gzip/", "/two-members/", "/mislabelled/"])
def test_summary_source_reads_unrequested_gzip(server, path):
    source = extract_summary_source_from_url(server + path)

    assert source.extracted_text == "Ein Absatz über die Folge."


def test_unpacked_size_keeps_the_page_limits(server):
    with pytest.raises(MetadataExtractionError, match="exceeded 1 MiB limit"):
        extract_metadata_from_url(f"{server}/bomb/")
    # Article audio never reads a cut-off page; summaries use the first 1 MiB.
    with pytest.raises(SummaryGenerationError, match="exceeded 1 MiB limit"):
        extract_summary_source_from_url(f"{server}/large/")
    source = extract_summary_source_from_url(f"{server}/large/", truncate_oversized=True)
    assert "Ein Absatz über die Folge." in source.extracted_text


@pytest.mark.parametrize("path", ["/broken/", "/bad-header/", "/cut-off/"])
def test_broken_or_cut_off_gzip_is_a_fetch_failure(server, path):
    with pytest.raises(MetadataExtractionError, match="Page body is not a complete gzip file"):
        extract_metadata_from_url(server + path)
    with pytest.raises(SummaryGenerationError, match="Could not fetch summary source"):
        extract_summary_source_from_url(server + path)


def test_unpacking_bounds_the_bytes_read_and_returned():
    response = BytesIO(gzip.compress(b"x" * 100_000))
    response.headers = Message()
    response.headers["Content-Encoding"] = "gzip"
    assert unpack_gzip(response, 1000).read() == b"x" * 1000

    response.headers.replace_header("Content-Encoding", "identity")
    assert unpack_gzip(response, 1000) is response
