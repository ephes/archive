from __future__ import annotations

import codecs
import ipaddress
import json
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from subprocess import run as run_download
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.request import Request

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from archive.direct_media_download import supports_metadata_content_type
from archive.json_objects import unique_json_object
from archive.models import Item

AUDIO_SUFFIXES = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav")
VIDEO_SUFFIXES = (".mp4", ".m4v", ".mov", ".webm", ".m3u8")
MAX_METADATA_BYTES = 1024 * 1024
MAX_JSONLD_DEPTH = 32
MAX_JSONLD_NODES = 10000
_METADATA_CHUNK_SIZE = 8192
_AUDIO_META_PROPERTIES = ("og:audio", "og:audio:url")
_AUTHOR_META_PROPERTIES = ("author", "article:author", "og:article:author")
_OTHER_MEDIA_META_PROPERTIES = (
    "twitter:player:stream",
    "og:video",
    "og:video:url",
)
REQUEST_HEADERS = {
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    "User-Agent": "archive-bot/1.0 (+https://archive.home.xn--wersdrfer-47a.de/)",
}


class MetadataExtractionError(RuntimeError):
    # Fixed-shape fetch diagnostic (no URL, host or upstream text).
    safe_detail = "download failed"


class UnsupportedPageTypeError(MetadataExtractionError):
    """The address answered with something other than a readable page."""


class PageFetchTimeoutError(MetadataExtractionError):
    safe_detail = "exceeded the total timeout"

    def __init__(self) -> None:
        super().__init__("Metadata fetch exceeded the total timeout")


# WDR/ARD mediathek pages embed the real enclosure in an inline (non-JSON-LD)
# script as a media object, e.g.
#   inlineMediaData["binaryImporter-…"] = { "mediaResource": { "dflt": {
#       "audioURL": "//wdrmedien-a.akamaihd.net/…_MP3-128.mp3" } } }
# Their og:audio tag deceptively points at the HTML page itself, so the
# enclosure is only discoverable from this script payload.
_ARD_MEDIA_AUDIO_URL_RE = re.compile(r'"audioURL"\s*:\s*("(?:[^"\\]|\\.)*")')


def _ard_audio_urls_from_script(blob: str) -> list[str]:
    """Audio enclosure URLs from a WDR/ARD inline media-object script blob.

    Scoped to scripts that actually define an ARD media resource so unrelated
    inline scripts that merely contain the substring are ignored.
    """
    if "mediaResource" not in blob:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for match in _ARD_MEDIA_AUDIO_URL_RE.finditer(blob):
        try:
            url = json.loads(match.group(1)).strip()
            url.encode("utf-8")  # Refuse unpaired JSON surrogate escapes before persistence.
        except ValueError:
            continue
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


@dataclass(frozen=True)
class ExtractedMetadata:
    title: str = ""
    source: str = ""
    author: str = ""
    original_published_at: datetime | None = None
    media_url: str = ""
    audio_url: str = ""
    kind_hint: str = ""
    media_candidates: tuple[ExtractedMediaCandidate, ...] = ()

    def __post_init__(self) -> None:
        # Display metadata is a Unicode prefix, never a truncated media identity.
        for field in ("title", "source", "author"):
            limit = Item._meta.get_field(field).max_length
            object.__setattr__(self, field, getattr(self, field)[:limit])


@dataclass(frozen=True)
class ExtractedMediaCandidate:
    url: str
    candidate_type: str
    detection_source: str


class _MediaContext:
    """One open ``<audio>`` or ``<video>`` element; closed contexts are pruned lazily."""

    __slots__ = ("is_open", "tag")

    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.is_open = True


class _MetadataHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.media_meta: dict[str, list[str]] = {
            key: [] for key in (*_AUDIO_META_PROPERTIES, *_OTHER_MEDIA_META_PROPERTIES)
        }
        self.jsonld_blobs: list[str] = []
        self.media_candidates: list[ExtractedMediaCandidate] = []
        self._seen_media_candidates: set[ExtractedMediaCandidate] = set()
        self.saw_article_tag: bool = False
        self._in_title = False
        # Titles inside SVG name icons, except that of a page that is itself an SVG.
        self.svg_title_parts: list[str] = []
        self._is_svg_document: bool | None = None
        self._svg_depth = 0
        self._in_jsonld = False
        self._jsonld_parts: list[str] = []
        self._in_inline_script = False
        self._inline_script_parts: list[str] = []
        # Document order of open media contexts; the top entry is always open.
        self._media_context_stack: list[_MediaContext] = []
        # Open contexts per tag, innermost last, so a close finds its match in O(1).
        self._open_media_contexts: dict[str, list[_MediaContext]] = {
            "audio": [],
            "video": [],
        }
        self.head_closed: bool = False

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        attr_map = {
            key.lower(): value
            for key, value in attrs
            if key is not None and value is not None and value != ""
        }
        if self._is_svg_document is None:
            self._is_svg_document = tag == "svg"
        if tag == "svg":
            self._svg_depth += 1
            return

        if tag == "title":
            # Only the first nonblank title counts.
            if self._svg_depth:
                is_own_title = self._is_svg_document and self._svg_depth == 1
                self._in_title = is_own_title and not self.svg_title_parts
            else:
                self._in_title = not self.title_parts
            return

        if tag == "meta":
            content = (attr_map.get("content") or "").strip()
            if not content:
                return
            keys = {
                (attr_map.get(name) or "").strip().lower()
                for name in ("property", "name", "itemprop")
            }
            keys.discard("")
            for key in keys:
                if key in self.media_meta:
                    self.media_meta[key].append(content)
                elif key not in _AUTHOR_META_PROPERTIES or not _is_address(content):
                    self.meta.setdefault(key, content)
            return

        if tag == "article":
            self.saw_article_tag = True
            return

        if tag in {"audio", "video"}:
            context = _MediaContext(tag)
            self._media_context_stack.append(context)
            self._open_media_contexts[tag].append(context)
            src = (attr_map.get("src") or "").strip()
            if src:
                self._add_media_candidate(
                    url=src,
                    candidate_type="audio" if tag == "audio" else "video",
                    detection_source=f"html_{tag}",
                )
            return

        if tag == "source":
            parent_tag = self._media_context_stack[-1].tag if self._media_context_stack else ""
            src = (attr_map.get("src") or "").strip()
            if src and parent_tag in {"audio", "video"}:
                self._add_media_candidate(
                    url=src,
                    candidate_type="audio" if parent_tag == "audio" else "video",
                    detection_source=f"html_{parent_tag}",
                )
            return

        if tag == "script":
            script_type = (attr_map.get("type") or "").strip().lower()
            if "ld+json" in script_type:
                self._in_jsonld = True
                self._jsonld_parts = []
            else:
                # Capture inline (non-JSON-LD) script bodies so WDR/ARD media
                # objects embedded as plain JavaScript can be mined for the
                # real audio enclosure.
                self._in_inline_script = True
                self._inline_script_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "head":
            self.head_closed = True
            return
        if tag == "svg":
            self._svg_depth = max(0, self._svg_depth - 1)
            return
        if tag == "title":
            self._in_title = False
            return
        if tag in {"audio", "video"}:
            # Close the innermost open element of this tag, even out of order.
            open_contexts = self._open_media_contexts[tag]
            if open_contexts:
                open_contexts.pop().is_open = False
                stack = self._media_context_stack
                while stack and not stack[-1].is_open:
                    stack.pop()
            return
        if tag == "script" and self._in_jsonld:
            blob = "".join(self._jsonld_parts).strip()
            if blob:
                self.jsonld_blobs.append(blob)
            self._in_jsonld = False
            self._jsonld_parts = []
            return
        if tag == "script" and self._in_inline_script:
            blob = "".join(self._inline_script_parts)
            for audio_url in _ard_audio_urls_from_script(blob):
                self._add_media_candidate(
                    url=audio_url,
                    candidate_type="audio",
                    detection_source="ard_media_object",
                )
            self._in_inline_script = False
            self._inline_script_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title and data.strip():
            (self.svg_title_parts if self._svg_depth else self.title_parts).append(data)
        if self._in_jsonld:
            self._jsonld_parts.append(data)
        if self._in_inline_script:
            self._inline_script_parts.append(data)

    def _add_media_candidate(self, *, url: str, candidate_type: str, detection_source: str) -> None:
        candidate = ExtractedMediaCandidate(
            url=url,
            candidate_type=candidate_type,
            detection_source=detection_source,
        )
        if candidate not in self._seen_media_candidates:
            self._seen_media_candidates.add(candidate)
            self.media_candidates.append(candidate)


@contextmanager
def _open_metadata_url(
    request: Request,
    *,
    timeout: float,
    max_bytes: int | None = None,
    plain_text: bool = False,
):
    """Kill and reap the fetch subprocess at one whole-transfer deadline.

    ``plain_text`` is for reading the page's text: it also admits ``text/plain`` (the
    default for a missing type) and refuses a body cut off before its declared length.
    """
    deadline = monotonic() + timeout
    with TemporaryDirectory(prefix="archive-metadata-") as directory:
        path = Path(directory) / "source"
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise PageFetchTimeoutError
        options = {
            "url": request.full_url,
            "headers": dict(request.header_items()),
            "path": str(path),
            "timeout": remaining,
            "max_bytes": MAX_METADATA_BYTES if max_bytes is None else max_bytes,
            "metadata": True,
            "plain_text": plain_text,
        }
        try:
            result = run_download(
                [sys.executable, "-I", str(Path(__file__).with_name("direct_media_download.py"))],
                input=json.dumps(options),
                capture_output=True,
                text=True,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired as exc:
            raise PageFetchTimeoutError from exc
        if monotonic() >= deadline:
            raise PageFetchTimeoutError
        try:
            info = json.loads(result.stdout)
        except (ValueError, TypeError) as exc:
            raise MetadataExtractionError("Metadata downloader returned an invalid result") from exc
        if not isinstance(info, dict):
            raise MetadataExtractionError("Metadata downloader returned an invalid result")
        if result.returncode:
            if info.get("unsupported_type") is True:
                raise UnsupportedPageTypeError(f"Could not fetch metadata: {info.get('error')}")
            if isinstance(info.get("http_status"), int):
                message = f"HTTP {info['http_status']} while fetching metadata"
            elif isinstance(info.get("url_reason"), str):
                message = f"Could not fetch metadata: {info['url_reason']}"
            else:
                message = (
                    f"Could not fetch metadata: {str(info.get('error', 'download failed'))[:500]}"
                )
            error = MetadataExtractionError(message)
            if isinstance(info.get("safe_error"), str):
                error.safe_detail = info["safe_error"]
            raise error
        final_url = info.get("url")
        content_type = info.get("content_type")
        charset = info.get("charset")
        if (
            not isinstance(final_url, str)
            or not isinstance(content_type, str)
            or not isinstance(charset, str)
        ):
            raise MetadataExtractionError("Metadata downloader returned invalid headers")
        headers = Message()
        headers.set_type(content_type)
        headers.set_param("charset", charset)
        with path.open("rb") as source:
            yield SimpleNamespace(url=final_url, headers=headers, read=source.read)


def extract_metadata_from_url(url: str, timeout: int = 15) -> ExtractedMetadata:
    request = Request(url, headers=REQUEST_HEADERS)
    try:
        with _open_metadata_url(request, timeout=timeout) as response:
            content_type = response.headers.get_content_type()
            if not supports_metadata_content_type(content_type):
                raise MetadataExtractionError(f"Unsupported content type: {content_type}")
            charset = response.headers.get_content_charset() or ""
            parser = _stream_head_from_response(response, charset, MAX_METADATA_BYTES)
            # After redirects, relative links and the site name belong to the final page.
            base_url = response.url
    except HTTPError as exc:
        raise MetadataExtractionError(f"HTTP {exc.code} while fetching metadata") from exc
    except URLError as exc:
        raise MetadataExtractionError(f"Could not fetch metadata: {exc.reason}") from exc
    except OSError as exc:
        raise MetadataExtractionError(f"Could not fetch metadata: {exc}") from exc

    return _build_metadata_from_parser(parser, base_url=base_url)


def _stream_head_from_response(response, charset: str, max_bytes: int) -> _MetadataHTMLParser:
    """Feed the response body into the HTML parser one chunk at a time.

    Reads up to ``max_bytes`` of the response, feeding everything to the parser
    so that both ``<head>`` metadata and body-embedded ``<audio>``/``<video>`` tags
    within that window are captured.

    An incremental codec decoder is used so that multibyte characters (e.g. UTF-8
    sequences for non-ASCII titles) that happen to be split across two ``read()``
    calls are assembled correctly rather than replaced with substitution characters.
    Without a ``charset`` from the HTTP header, the page's own declaration counts.

    Using the HTML parser to detect ``</head>`` (rather than a raw byte search)
    means a literal ``</head>`` string inside ``<script>`` content does not trigger
    a false positive: Python's ``HTMLParser`` enters CDATA mode for ``<script>``
    and does not fire tag events for its raw content.

    Raises ``MetadataExtractionError`` when ``max_bytes`` is exhausted before a
    structural ``</head>`` is seen, preserving the hard size cap for pages whose
    head section is not reachable within the limit.
    """
    decoder = _FallbackIncrementalDecoder(charset or "utf-8")
    parser = _MetadataHTMLParser()
    total = 0

    while total < max_bytes:
        to_read = min(_METADATA_CHUNK_SIZE, max_bytes - total)
        chunk = response.read(to_read)
        if not chunk:
            break
        if not total and not charset:
            decoder = _FallbackIncrementalDecoder(declared_page_charset(chunk))
        total += len(chunk)
        parser.feed(decoder.decode(chunk))
    else:
        # The while condition became False: max_bytes reached without EOF.
        # HTMLParser can still hold already-read bytes in its buffer (it defers
        # scanning large <script> bodies, such as YouTube's ytcfg block), so
        # finish parsing what was read before deciding whether </head> fell
        # inside the window.
        parser.feed(decoder.decode(b"", final=True))
        parser.close()
        if not parser.head_closed:
            raise MetadataExtractionError("Metadata response exceeded 1 MiB limit")
        return parser

    parser.feed(decoder.decode(b"", final=True))
    parser.close()
    return parser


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


class _FallbackIncrementalDecoder:
    """Incremental decoder for a declared charset with a UTF-8 fallback.

    Unknown or non-text codecs fall back to UTF-8 up front. Some text codecs
    (``utf-16``/``utf-32`` without a BOM) still raise ``UnicodeError`` from the
    stream itself even with ``errors="replace"``. In that case decoding restarts
    with UTF-8 from the bytes that have not yet produced text, so the parser never
    sees partial output from the rejected codec.
    """

    def __init__(self, charset: str) -> None:
        try:
            # bytes.decode accepts only text encodings and skips validation on empty input.
            b"\0".decode(charset, errors="replace")
            self._decoder = codecs.getincrementaldecoder(charset)(errors="replace")
            self._fallen_back = False
        except (LookupError, ValueError):
            self._decoder = self._utf8()
            self._fallen_back = True
        self._undecoded = b""

    @staticmethod
    def _utf8() -> codecs.IncrementalDecoder:
        return codecs.getincrementaldecoder("utf-8")(errors="replace")

    def decode(self, data: bytes, final: bool = False) -> str:
        if self._fallen_back:
            return self._decoder.decode(data, final=final)
        try:
            text = self._decoder.decode(data, final=final)
        except UnicodeError:
            self._decoder = self._utf8()
            self._fallen_back = True
            data, self._undecoded = self._undecoded + data, b""
            return self._decoder.decode(data, final=final)
        self._undecoded = b"" if text else self._undecoded + data
        return text


def extract_metadata_from_html(html: str, base_url: str) -> ExtractedMetadata:
    parser = _MetadataHTMLParser()
    parser.feed(html)
    parser.close()
    return _build_metadata_from_parser(parser, base_url=base_url)


def _build_metadata_from_parser(parser: _MetadataHTMLParser, base_url: str) -> ExtractedMetadata:
    jsonld_metadata = _extract_jsonld_metadata(parser.jsonld_blobs, base_url=base_url)
    meta = parser.meta
    source_from_host = _humanize_host(base_url)
    title = _first_nonempty(
        meta.get("og:title"),
        meta.get("twitter:title"),
        jsonld_metadata.title,
        " ".join(part.strip() for part in parser.title_parts or parser.svg_title_parts),
    )
    source = _first_nonempty(
        meta.get("og:site_name"),
        meta.get("application-name"),
        meta.get("publisher"),
        jsonld_metadata.source,
        source_from_host,
    )
    author = _first_nonempty(
        *(meta.get(key) for key in _AUTHOR_META_PROPERTIES),
        jsonld_metadata.author,
    )
    original_published_at = _first_parsed_datetime(
        meta.get("article:published_time"),
        meta.get("og:published_time"),
        meta.get("date"),
        meta.get("pubdate"),
    )
    if original_published_at is None:
        original_published_at = jsonld_metadata.original_published_at
    og_audio_url = _first_admitted_url(
        *(value for key in _AUDIO_META_PROPERTIES for value in parser.media_meta[key]),
        base_url=base_url,
    )
    media_url = og_audio_url or _first_admitted_url(
        *(value for key in _OTHER_MEDIA_META_PROPERTIES for value in parser.media_meta[key]),
        jsonld_metadata.media_url,
        *(
            candidate.url
            for candidate in parser.media_candidates
            if candidate.candidate_type == "video"
        ),
        base_url=base_url,
    )
    audio_url = _first_admitted_url(
        jsonld_metadata.audio_url,
        *(
            candidate.url
            for candidate in parser.media_candidates
            if candidate.candidate_type == "audio"
        ),
        base_url=base_url,
    )
    if not audio_url:
        if _is_explicit_audio_evidence(og_audio_url, meta.get("og:audio:type", ""), base_url):
            audio_url = og_audio_url
        elif _looks_like_audio(media_url):
            audio_url = media_url

    kind_hint = _first_nonempty(
        _kind_hint_from_og_type(meta.get("og:type", "")),
        jsonld_metadata.kind_hint,
        "article" if parser.saw_article_tag else "",
    )
    media_candidates = tuple(
        ExtractedMediaCandidate(
            url=_normalize_url(candidate.url, base_url=base_url),
            candidate_type=candidate.candidate_type,
            detection_source=candidate.detection_source,
        )
        for candidate in parser.media_candidates
        if _normalize_url(candidate.url, base_url=base_url)
    )

    return ExtractedMetadata(
        title=title,
        source=source,
        author=author,
        original_published_at=original_published_at,
        media_url=media_url,
        audio_url=_normalize_url(audio_url, base_url=base_url),
        kind_hint=kind_hint,
        media_candidates=media_candidates,
    )


def _extract_jsonld_metadata(blobs: list[str], base_url: str) -> ExtractedMetadata:
    values: list[ExtractedMetadata] = []
    remaining_nodes = MAX_JSONLD_NODES
    for blob in blobs:
        if remaining_nodes == 0:
            break
        records, remaining_nodes = _admit_jsonld_blob(blob, remaining_nodes)
        for record in records:
            values.append(_extract_from_jsonld_record(record, base_url=base_url))

    title = _first_nonempty(*(value.title for value in values))
    source = _first_nonempty(*(value.source for value in values))
    author = _first_nonempty(*(value.author for value in values))
    published = next(
        (value.original_published_at for value in values if value.original_published_at),
        None,
    )
    media_url = _first_nonempty(*(value.media_url for value in values))
    audio_url = _first_nonempty(*(value.audio_url for value in values))
    kind_hint = _first_nonempty(*(value.kind_hint for value in values))
    return ExtractedMetadata(
        title=title,
        source=source,
        author=author,
        original_published_at=published,
        media_url=media_url,
        audio_url=audio_url,
        kind_hint=kind_hint,
    )


def _admit_jsonld_blob(blob: str, remaining_nodes: int) -> tuple[list[dict], int]:
    try:
        data = json.loads(blob, object_pairs_hook=unique_json_object)
    except (ValueError, RecursionError, OverflowError):
        return [], remaining_nodes

    records: list[dict] = []
    # Validate every value, including fields consumed by recursive scalar helpers.
    # Only root/list records and their @graph descendants supply metadata.
    stack = [(data, 0, True)]
    visited = 0
    while stack:
        value, depth, is_record = stack.pop()
        visited += 1
        if depth > MAX_JSONLD_DEPTH or visited > remaining_nodes:
            return [], remaining_nodes
        if isinstance(value, (list, dict)):
            if visited + len(stack) + len(value) > remaining_nodes:
                return [], remaining_nodes
            if isinstance(value, list):
                stack.extend((item, depth + 1, is_record) for item in reversed(value))
            else:
                if is_record:
                    records.append(value)
                stack.extend(
                    (item, depth + 1, is_record and key == "@graph")
                    for key, item in reversed(value.items())
                )

    return records, remaining_nodes - visited


# Records about the site, its publisher or an author; their name is not a page title.
_JSONLD_ENTITY_TYPES = ("organization", "corporation", "localbusiness", "website", "person")


def _is_jsonld_entity(value) -> bool:
    types = value if isinstance(value, list) else [value]
    return any(str(item).lower().endswith(_JSONLD_ENTITY_TYPES) for item in types if item)


def _extract_from_jsonld_record(record: dict, base_url: str) -> ExtractedMetadata:
    title = ""
    if not _is_jsonld_entity(record.get("@type")):
        title = _first_nonempty(
            _string_value(record.get("headline")),
            _string_value(record.get("name")),
            _string_value(record.get("title")),
        )
    source = _first_nonempty(
        _entity_name(record.get("publisher")),
        _entity_name(record.get("provider")),
        _entity_name(record.get("isPartOf")),
    )
    author = _first_nonempty(
        _author_name(record.get("author")),
        _author_name(record.get("creator")),
    )
    record_url = _jsonld_media_hint(record.get("url"), base_url=base_url)
    original_published_at = _first_parsed_datetime(
        _string_value(record.get("datePublished")),
        _string_value(record.get("dateCreated")),
        _string_value(record.get("uploadDate")),
    )

    media_url = _first_admitted_url(
        _jsonld_media_hint(record.get("contentUrl"), base_url=base_url),
        _jsonld_media_hint(record.get("embedUrl"), base_url=base_url),
        _jsonld_media_hint(record.get("associatedMedia"), base_url=base_url),
        record_url if _looks_like_media(record_url) else "",
        base_url=base_url,
    )
    audio_url = media_url if media_url and _looks_like_audio(media_url) else ""
    kind_hint = _kind_hint_from_jsonld_type(record.get("@type"))

    return ExtractedMetadata(
        title=title,
        source=source,
        author=author,
        original_published_at=original_published_at,
        media_url=media_url,
        audio_url=audio_url,
        kind_hint=kind_hint,
    )


def _kind_hint_from_jsonld_type(value) -> str:
    types = value if isinstance(value, list) else [value]
    lowered = {str(item).lower() for item in types if item}
    if {"videoobject", "movie", "clip"} & lowered:
        return "video"
    if {"audioobject", "podcastepisode", "episode"} & lowered:
        return "podcast_episode"
    if {"article", "newsarticle", "blogposting", "report"} & lowered:
        return "article"
    return ""


def _kind_hint_from_og_type(value: str) -> str:
    lowered = value.lower()
    if lowered.startswith("video"):
        return "video"
    if lowered.startswith("article"):
        return "article"
    if lowered.startswith("music") or lowered.startswith("audio"):
        return "podcast_episode"
    return ""


def _author_name(value) -> str:
    if isinstance(value, list):
        return _first_nonempty(*(_author_name(item) for item in value))
    name = _entity_name(value)
    return "" if _is_address(name) else name


def _is_address(value: str) -> bool:
    """Whether an author value is the address of a profile page instead of a name."""
    return bool(re.match(r"\s*(?:(?:https?:)?//|www\.)", value, re.IGNORECASE))


def _entity_name(value) -> str:
    if isinstance(value, list):
        return _first_nonempty(*(_entity_name(item) for item in value))
    if isinstance(value, dict):
        return _first_nonempty(
            _string_value(value.get("name")),
            _string_value(value.get("headline")),
        )
    return _string_value(value)


def _jsonld_media_hint(value, base_url: str) -> str:
    """The value's media reference; a list supplies only its first admitted audio.

    Lists mix covers, clips and enclosures, so any other entry says too little
    about the page itself.
    """
    if isinstance(value, dict):
        return _first_nonempty(
            _jsonld_media_hint(value.get("url"), base_url=base_url),
            _jsonld_media_hint(value.get("contentUrl"), base_url=base_url),
        )
    if not isinstance(value, list):
        return _string_value(value)
    for entry in value:
        hints = (entry.get("contentUrl"), entry.get("url")) if isinstance(entry, dict) else (entry,)
        for hint in hints:
            url = _normalize_url(_jsonld_media_hint(hint, base_url=base_url), base_url=base_url)
            if _looks_like_audio(url):
                return url
    return ""


def _string_value(value) -> str:
    if isinstance(value, list):
        return _first_nonempty(*(_string_value(item) for item in value))
    if isinstance(value, dict):
        return _string_value(value.get("url")) or _string_value(value.get("contentUrl"))
    if value is None:
        return ""
    text = str(value).strip()
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return ""  # An unpaired JSON surrogate escape cannot be stored.
    return text


def _first_parsed_datetime(*values: str | None) -> datetime | None:
    """First candidate that parses to a storable aware datetime, else ``None``.

    Publication dates are optional page hints. A date-shaped but impossible value
    (``2026-02-31``, hour 25, an offset pushing the instant past year 9999) only
    disqualifies that candidate; later candidates and other metadata still apply.
    """
    for value in values:
        if value and value.strip():
            parsed = _parse_datetime_value(value)
            if parsed is not None:
                return parsed
    return None


def _parse_datetime_value(value: str) -> datetime | None:
    """ISO datetime, then ISO date, then RFC 2822; ``None`` if none is valid.

    Each interpretation is isolated: an impossible value under one parser falls
    through to the next instead of aborting metadata extraction.
    """
    cleaned = value.strip()
    if not cleaned:
        return None

    for interpret in (_interpret_iso_datetime, _interpret_iso_date, _interpret_rfc_datetime):
        try:
            parsed = interpret(cleaned)
            if parsed is not None:
                parsed = _ensure_aware(parsed)
                # The stored instant must be representable in UTC.
                parsed.astimezone(UTC)
                return parsed
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
    return None


def _interpret_iso_datetime(value: str) -> datetime | None:
    return parse_datetime(value)


def _interpret_iso_date(value: str) -> datetime | None:
    parsed_date = parse_date(value)
    if parsed_date is None:
        return None
    return timezone.make_aware(
        datetime.combine(parsed_date, time.min),
        timezone.get_default_timezone(),
    )


def _interpret_rfc_datetime(value: str) -> datetime | None:
    return parsedate_to_datetime(value)


def _ensure_aware(value: datetime) -> datetime:
    if timezone.is_naive(value):
        return timezone.make_aware(value, timezone.get_default_timezone())
    return value


def _normalize_url(value: str, base_url: str) -> str:
    """Absolute http(s) URL for a media reference found in a page, or ``""``.

    Pages are untrusted: a ``javascript:``, ``data:`` or ``file:`` reference must
    not end up in a stored media URL that is later linked or fetched.
    """
    cleaned = value.strip()
    # Checked before parsing: urllib silently drops embedded tabs and newlines.
    if not cleaned or _has_forbidden_url_control(cleaned):
        return ""
    try:
        normalized = urljoin(base_url, cleaned)
        parsed = urlparse(normalized)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    if _has_forbidden_url_control(normalized) or not _is_valid_http_authority(parsed):
        return ""
    return normalized


# Characters that never appear in a usable host, whether reg-name or IDN.
_FORBIDDEN_HOST_CHARACTERS = frozenset(' "<>\\^`{|}%')


def _has_forbidden_url_control(url: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in url)


def _is_valid_http_authority(parsed) -> bool:
    """Hostname and port usable for an HTTP(S) request, via urllib's public API."""
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        # Out-of-range or non-numeric port, or a malformed bracketed host.
        return False
    if not hostname or port == 0:
        return False
    host_part = parsed.netloc.rpartition("@")[2]
    if host_part.startswith("["):
        # Only IPv6 literals: no IPvFuture forms, and no zone IDs (link-local,
        # never a public media host).
        if "%" in hostname:
            return False
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return False
        return True
    return not any(
        char in _FORBIDDEN_HOST_CHARACTERS or char in ":[]" or char.isspace() for char in hostname
    )


def _first_admitted_url(*values: str | None, base_url: str) -> str:
    """First hint, in priority order, that normalizes to an admitted media URL.

    A refused hint (for example a ``javascript:`` reference) must not hide a valid
    lower-priority hint from the same page.
    """
    for value in values:
        if value:
            normalized = _normalize_url(value, base_url=base_url)
            if normalized:
                return normalized
    return ""


def _first_nonempty(*values: str | None) -> str:
    for value in values:
        if value and value.strip():
            return value.strip()
    return ""


def _humanize_host(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


_NON_AUDIO_OG_AUDIO_TYPES = frozenset({"audio/vnd.facebook.bridge"})
_HTML_PATH_SUFFIXES = (".html", ".htm")


def _is_explicit_audio_evidence(url: str, declared_type: str, base_url: str) -> bool:
    """Whether an admitted og:audio URL may stand in for an audio enclosure.

    Some pages (WDR/ARD) point og:audio back at the HTML page itself, marked with
    the Facebook bridge type, so such values only remain generic media hints.
    """
    if not url:
        return False
    media_type = declared_type.split(";", 1)[0].strip().lower()
    if media_type and (
        not media_type.startswith("audio/") or media_type in _NON_AUDIO_OG_AUDIO_TYPES
    ):
        return False
    if urldefrag(url).url == urldefrag(base_url).url:
        return False
    return not urlparse(url).path.lower().endswith(_HTML_PATH_SUFFIXES)


def _looks_like_audio(url: str) -> bool:
    return urlparse(url).path.lower().endswith(AUDIO_SUFFIXES)


def _looks_like_media(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(AUDIO_SUFFIXES + VIDEO_SUFFIXES)
