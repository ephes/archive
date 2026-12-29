"""Bounded urllib download, isolated so its parent can stop every blocking call."""

from __future__ import annotations

import gzip
import importlib.util
import json
import re
import sys
import zlib
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request

_ERROR_TEXT_LIMIT = 500


def supports_metadata_content_type(content_type: str) -> bool:
    """Admit normalized HTML and XML media types, including structured XML."""
    # A missing Content-Type defaults to text/plain in HTTPMessage and is refused.
    return content_type in {"text/html", "text/xml", "application/xml"} or bool(
        re.fullmatch(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*\+xml", content_type)
    )


def unpack_gzip(response: Any, max_bytes: int) -> Any:
    """The page response, or its unpacked prefix if the server sent gzip unasked.

    Reads and unpacks at most ``max_bytes`` each. A body that is not gzip despite
    its header is returned as it is; one that ends early is refused.
    """
    encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if encoding not in {"gzip", "x-gzip"}:
        return response
    body = response.read(max_bytes)
    if body.startswith(b"\x1f\x8b"):
        try:
            body = gzip.GzipFile(fileobj=BytesIO(body)).read(max_bytes)
        except (EOFError, gzip.BadGzipFile, zlib.error):
            raise OSError("Page body is not a complete gzip file") from None
    return BytesIO(body)


class _UnsupportedPageType(ValueError):
    """The response is not a page the caller can read."""


class _RefusedType(ValueError):
    """The media has a content type the caller does not want downloaded."""


class _LimitExceeded(ValueError):
    """The declared or observed body size exceeds the caller's byte budget."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(f"Media source exceeded the configured {max_bytes}-byte archive limit")


def _load_safe_fetch():
    # Isolated mode keeps this script's directory off sys.path, so load the
    # stdlib-only guard module by file path.
    spec = importlib.util.spec_from_file_location(
        "archive_safe_fetch", Path(__file__).with_name("safe_fetch.py")
    )
    if spec is None or spec.loader is None:
        raise ImportError("Cannot load the fetch guard")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _safe_error(exc: BaseException, blocked: type[BaseException] | None) -> str:
    """Fixed-shape diagnostic that never copies URLs, hosts or upstream text."""
    if isinstance(exc, HTTPError):
        code = exc.code
        return f"HTTP {code}" if isinstance(code, int) and 100 <= code <= 599 else "HTTP error"
    if isinstance(exc, URLError) and isinstance(exc.reason, BaseException):
        exc = exc.reason
    if blocked is not None and isinstance(exc, blocked):
        # The fetch guard raises only fixed policy texts.
        return f"blocked destination: {exc}"
    return f"transport error ({type(exc).__name__})"


def _full_media_length(response) -> int | None:
    if response.getcode() != 200 or "Content-Range" in response.headers:
        raise ValueError("Media source did not return a complete HTTP 200 representation")
    lengths = response.headers.get_all("Content-Length", [])
    if not lengths:
        return None
    raw = lengths[0].strip()
    if len(lengths) != 1 or not raw.isascii() or not raw.isdecimal():
        raise ValueError("Media source has an invalid Content-Length")
    try:
        return int(raw)
    except ValueError:
        raise ValueError("Media source has an invalid Content-Length") from None


def main() -> int:
    blocked: type[BaseException] | None = None
    exit_code = 1
    info: dict[str, str | int | bool]
    try:
        options = json.load(sys.stdin)
        request = Request(options["url"], headers=options["headers"])
        safe_fetch = _load_safe_fetch()
        blocked = getattr(safe_fetch, "BlockedFetchError", None)
        with safe_fetch.open_public_url(request, timeout=options["timeout"]) as response:
            metadata_mode = options.get("metadata", False)
            expected_size = None if metadata_mode else _full_media_length(response)
            max_bytes = options["max_bytes"]
            if expected_size is not None and expected_size > max_bytes:
                raise _LimitExceeded(max_bytes)
            content_type = response.headers.get_content_type()
            declared_type = response.headers.get("Content-Type", "").strip().lower()
            if not metadata_mode and not declared_type.startswith(content_type):
                # A missing or malformed header reads as text/plain; it says nothing
                # about the media.
                content_type = "application/octet-stream"
            if content_type in options.get("refused_types", ()):
                raise _RefusedType(f"Refused content type: {content_type}")
            if (
                metadata_mode
                and not supports_metadata_content_type(content_type)
                and not (options.get("plain_text", False) and content_type == "text/plain")
                and not (options.get("json", False) and content_type == "application/json")
            ):
                raise _UnsupportedPageType(f"Unsupported content type: {content_type}")
            body = unpack_gzip(response, max_bytes) if metadata_mode else response
            size = 0
            with Path(options["path"]).open("wb") as output:
                while not metadata_mode or size < max_bytes:
                    read_size = min(8192, max_bytes - size) if metadata_mode else 1024 * 1024
                    chunk = body.read(read_size)
                    if not chunk:
                        break
                    chunk_size = len(chunk)
                    if size + chunk_size > max_bytes:
                        raise _LimitExceeded(max_bytes)
                    if output.write(chunk) != chunk_size:
                        raise OSError("Short download stage write")
                    size += chunk_size
            if options.get("plain_text", False) and size < max_bytes and response.length:
                # Bounded reads end silently when the server closes too early.
                raise ValueError("Page body is incomplete")
            if not metadata_mode:
                if not size:
                    raise ValueError("Media source is empty")
                if expected_size is not None and size != expected_size:
                    raise ValueError("Media source download was incomplete")
            info = {
                "url": response.geturl(),
                "content_type": content_type,
                # Empty without a declaration in the header; the page may carry its own.
                "charset": response.headers.get_content_charset() or "",
            }
    except HTTPError as exc:
        info = {
            "error": str(exc)[:_ERROR_TEXT_LIMIT],
            "http_status": exc.code,
            "safe_error": _safe_error(exc, blocked),
        }
    except URLError as exc:
        info = {
            "error": str(exc)[:_ERROR_TEXT_LIMIT],
            "url_reason": str(exc.reason)[:_ERROR_TEXT_LIMIT],
            "safe_error": _safe_error(exc, blocked),
        }
    except _UnsupportedPageType as exc:
        info = {"error": str(exc)[:_ERROR_TEXT_LIMIT], "unsupported_type": True}
    except _RefusedType as exc:
        info = {"error": str(exc)[:_ERROR_TEXT_LIMIT], "refused_type": True}
    except _LimitExceeded as exc:
        info = {"error": str(exc), "limit_exceeded": True}
    except Exception as exc:
        info = {"error": str(exc)[:_ERROR_TEXT_LIMIT], "safe_error": _safe_error(exc, blocked)}
    else:
        exit_code = 0

    print(json.dumps(info))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
