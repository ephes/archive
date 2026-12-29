"""Fetches foreign pages and media files through a disposable child process.

``direct_media_download`` does the network work in an isolated interpreter. Killing it
at the deadline ends every blocking call, including DNS, redirects and reads that keep
resetting socket timeouts. The body arrives as a temporary file that lives as long as
the context manager.
"""

from __future__ import annotations

import codecs
import json
import subprocess
import sys
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from email.message import Message
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from subprocess import run as run_download
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from typing import Any
from urllib.request import Request
from urllib.response import addinfourl

from archive.media_files import MediaArchivalError
from archive.media_types import DEFAULT_AUDIO_CONTENT_TYPE
from archive.x_posts import x_post_oembed_url, x_post_page

REQUEST_HEADERS = {
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    "User-Agent": "archive-bot/1.0 (+https://archive.home.xn--wersdrfer-47a.de/)",
}
OEMBED_REQUEST_HEADERS = {**REQUEST_HEADERS, "Accept": "application/json"}
# Common wrong spellings of audio/mpeg.
MP3_CONTENT_TYPE_ALIASES = frozenset({"audio/mp3", "audio/x-mp3"})
# A media server may stay silent this long before a download gives up on the
# connection, whatever remains of the step's elapsed budget.
MEDIA_STALL_TIMEOUT_SECONDS = 60
DIRECT_MEDIA_BUDGET_EXCEEDED = "Media source exceeded the elapsed download budget"
TEXT_INSTEAD_OF_MEDIA = "the source returned a text page instead of media"


class MetadataExtractionError(RuntimeError):
    # Fixed-shape fetch diagnostic (no URL, host or upstream text).
    safe_detail = "download failed"


class UnsupportedPageTypeError(MetadataExtractionError):
    """The address answered with something other than a readable page."""


class PageFetchTimeoutError(MetadataExtractionError):
    safe_detail = "exceeded the total timeout"

    def __init__(self) -> None:
        super().__init__("Metadata fetch exceeded the total timeout")


class MediaSizeLimitError(MediaArchivalError):
    """A direct download stopped at its caller-supplied byte budget."""


class RefusedMediaTypeError(MediaArchivalError):
    """The server declared a type the caller refused."""


@contextmanager
def _run_download_child(
    request: Request,
    *,
    timeout: float,
    timeout_error: Callable[[], Exception],
    stall_timeout: float | None = None,
    **options: object,
) -> Iterator[tuple[Path, subprocess.CompletedProcess[str], dict[str, Any] | None]]:
    """Yield the path of the fetched body, the finished child and its report, if readable."""
    deadline = monotonic() + timeout
    with TemporaryDirectory(prefix="archive-download-") as directory:
        path = Path(directory) / "source"
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise timeout_error()
        child_options = {
            "url": request.full_url,
            "headers": dict(request.header_items()),
            "path": str(path),
            "timeout": remaining if stall_timeout is None else min(remaining, stall_timeout),
            **options,
        }
        try:
            result = run_download(
                [sys.executable, "-I", str(Path(__file__).with_name("direct_media_download.py"))],
                input=json.dumps(child_options),
                capture_output=True,
                text=True,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired as exc:
            raise timeout_error() from exc
        if monotonic() >= deadline:
            raise timeout_error()
        try:
            report = json.loads(result.stdout)
        except (ValueError, TypeError):
            report = None
        yield path, result, report if isinstance(report, dict) else None


@contextmanager
def open_page(
    request: Request, *, timeout: float, max_bytes: int, plain_text: bool = False
) -> Iterator[SimpleNamespace]:
    """Fetch a page's first ``max_bytes`` within ``timeout`` seconds in total.

    ``plain_text`` is for reading the page's text: it also admits ``text/plain`` (the
    default for a missing type) and refuses a body cut off before its declared length.
    A post on X is read through X's oEmbed service, since its own page is empty.
    """
    oembed_url = x_post_oembed_url(request.full_url)
    with _run_download_child(
        Request(oembed_url, headers=OEMBED_REQUEST_HEADERS) if oembed_url else request,
        timeout=timeout,
        timeout_error=PageFetchTimeoutError,
        max_bytes=max_bytes,
        metadata=True,
        plain_text=plain_text,
        json=bool(oembed_url),
    ) as (path, result, report):
        if report is None:
            raise MetadataExtractionError("Metadata downloader returned an invalid result")
        if result.returncode:
            raise _page_error(report)
        final_url = report.get("url")
        content_type = report.get("content_type")
        charset = report.get("charset")
        if (
            not isinstance(final_url, str)
            or not isinstance(content_type, str)
            or not isinstance(charset, str)
        ):
            raise MetadataExtractionError("Metadata downloader returned invalid headers")
        headers = Message()
        if oembed_url:
            try:
                page = x_post_page(path.read_bytes())
            except ValueError as exc:
                raise MetadataExtractionError("X returned no readable post") from exc
            headers["Content-Type"] = "text/html; charset=utf-8"
            yield SimpleNamespace(url=request.full_url, headers=headers, read=BytesIO(page).read)
            return
        headers.set_type(content_type)
        headers.set_param("charset", charset)
        with path.open("rb") as source:
            yield SimpleNamespace(url=final_url, headers=headers, read=source.read)


def _page_error(report: dict[str, Any]) -> MetadataExtractionError:
    if report.get("unsupported_type") is True:
        return UnsupportedPageTypeError(f"Could not fetch metadata: {report.get('error')}")
    if isinstance(report.get("http_status"), int):
        message = f"HTTP {report['http_status']} while fetching metadata"
    elif isinstance(report.get("url_reason"), str):
        message = f"Could not fetch metadata: {report['url_reason']}"
    else:
        message = f"Could not fetch metadata: {str(report.get('error', 'download failed'))[:500]}"
    error = MetadataExtractionError(message)
    if isinstance(report.get("safe_error"), str):
        error.safe_detail = report["safe_error"]
    return error


@contextmanager
def open_remote_media(
    request: Request, *, timeout: float, max_bytes: int, refused_types: Collection[str] = ()
) -> Iterator[addinfourl]:
    """Fetch a complete media file of at most ``max_bytes`` within ``timeout`` seconds.

    A declared type in ``refused_types`` ends the request before its body is read.
    """
    with _run_download_child(
        request,
        timeout=timeout,
        timeout_error=lambda: MediaArchivalError(DIRECT_MEDIA_BUDGET_EXCEEDED),
        stall_timeout=MEDIA_STALL_TIMEOUT_SECONDS,
        max_bytes=max_bytes,
        refused_types=list(refused_types),
    ) as (path, result, report):
        if result.returncode and report is not None:
            raise _media_error(report) or _invalid_media_report(result)
        if report is None or not all(
            isinstance(report.get(key), str) for key in ("url", "content_type")
        ):
            raise _invalid_media_report(result)
        content_type = report["content_type"]
        if content_type in refused_types:
            # While a deploy replaces the files, a running worker can start an older
            # helper that does not know the refused types and downloads the body.
            raise RefusedMediaTypeError(f"Media download failed: Refused type: {content_type}")
        if _is_text_content_type(content_type):
            # A login or error page served with status 200 under a media URL.
            error = MediaArchivalError(f"Media download failed: {TEXT_INSTEAD_OF_MEDIA}")
            error.safe_detail = TEXT_INSTEAD_OF_MEDIA
            raise error
        headers = Message()
        headers["Content-Type"] = (
            DEFAULT_AUDIO_CONTENT_TYPE if content_type in MP3_CONTENT_TYPE_ALIASES else content_type
        )
        with path.open("rb") as source:
            yield addinfourl(source, headers, report["url"])


def _media_error(report: dict[str, Any]) -> MediaArchivalError | None:
    """The failure the child reports, or ``None`` if it names none."""
    detail = report.get("error")
    if not isinstance(detail, str) or not detail.strip():
        return None
    if report.get("limit_exceeded") is True:
        return MediaSizeLimitError(f"Media download failed: {detail}")
    if report.get("refused_type") is True:
        return RefusedMediaTypeError(f"Media download failed: {detail}")
    error = MediaArchivalError(f"Media download failed: {detail}")
    safe_detail = report.get("safe_error")
    if isinstance(safe_detail, str) and 0 < len(safe_detail) <= 200 and safe_detail.isprintable():
        error.safe_detail = safe_detail
    return error


def _invalid_media_report(result: subprocess.CompletedProcess[str]) -> MediaArchivalError:
    stderr_tail = result.stderr.strip().splitlines()[-1:] or ["no diagnostic output"]
    return MediaArchivalError(
        f"Media downloader exited with code {result.returncode} without a valid result: "
        f"{stderr_tail[0][-500:]}"
    )


def _is_text_content_type(content_type: str) -> bool:
    return content_type.startswith("text/") or content_type.endswith(
        ("/xml", "+xml", "/json", "+json")
    )


class _CharsetDeclarationParser(HTMLParser):
    """Finds the first ``<meta charset>`` or ``<meta http-equiv="Content-Type">``."""

    def __init__(self) -> None:
        super().__init__()
        self.charset = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag != "meta" or self.charset:
            return
        values = {key: value or "" for key, value in reversed(attrs)}
        charset = values.get("charset", "")
        if not charset and values.get("http-equiv", "").strip().lower() == "content-type":
            header = Message()
            header["Content-Type"] = values.get("content", "")
            charset = header.get_content_charset() or ""
        self.charset = charset.strip().lower()


_CHARSET_DECLARATION_BYTES = 1024


def declared_page_charset(payload: bytes) -> str:
    """The charset an HTML page declares in its first 1024 bytes, else ``utf-8``.

    For pages whose HTTP header names none. A declaration that cannot be true (UTF-16
    in a readable ASCII tag) or that Python cannot decode counts as missing.
    """
    if payload.startswith(codecs.BOM_UTF8):
        return "utf-8"
    parser = _CharsetDeclarationParser()
    parser.feed(payload[:_CHARSET_DECLARATION_BYTES].decode("latin-1"))
    try:
        b"a".decode(parser.charset)
        name = codecs.lookup(parser.charset).name
    except (LookupError, ValueError):
        return "utf-8"
    if name in {"iso8859-1", "ascii"}:
        # As in browsers: such pages use the Windows characters (quotes, dashes).
        return "cp1252"
    return "utf-8" if name.startswith(("utf-16", "utf-32")) else name
