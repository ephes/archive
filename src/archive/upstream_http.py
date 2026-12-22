"""Origin confinement for credential-bearing upstream requests."""

import json
import subprocess
import sys
from collections.abc import Iterable
from contextlib import contextmanager
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings
from django.http.request import validate_host


def _origin(url: str) -> tuple[str, str, int]:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError
        if parsed.username is not None or parsed.password is not None:
            raise ValueError
        return (
            parsed.scheme,
            parsed.hostname.lower(),
            parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80),
        )
    except ValueError as exc:
        raise OSError("Upstream URL must be HTTP(S) without userinfo") from exc


def api_url(base_url: str, path: str) -> str:
    """Resolve an API path, allowing only destinations on the configured origin."""
    target = urljoin(base_url.rstrip("/") + "/", path.strip())
    if _origin(target) != _origin(base_url):
        raise OSError("Upstream destination must match the configured API origin")
    return target


class _AuthenticatedRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            if _origin(newurl) != _origin(req.full_url):
                raise OSError("Authenticated upstream redirect changed origin")
        except OSError:
            fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_authenticated_url(request: Request, *, timeout: float):
    """Keep bearer credentials on their initial origin across every redirect."""
    _origin(request.full_url)
    return build_opener(_AuthenticatedRedirectHandler()).open(request, timeout=timeout)


def is_free_api(base_url: str) -> bool:
    """Whether the operator lists the API's host as free of charge per request."""
    try:
        host = urlsplit(base_url).hostname or ""
    except ValueError:
        return False
    return validate_host(host, settings.ARCHIVE_FREE_API_HOSTS)


@contextmanager
def open_authenticated_url(
    request: Request,
    *,
    timeout: float,
    max_bytes: int = 8 * 1024 * 1024,
    audio: bool = False,
    max_request_bytes: int = 32 * 1024 * 1024,
):
    """Bound DNS, headers, redirects, bodies and child teardown by one deadline.

    Only the disposable stdlib transport process performs network I/O. Killing and
    reaping it also closes its sockets, including a stalled resolver.
    Bodies stay on disk; credentials travel over stdin, never command arguments.
    The request cap includes framing such as multipart headers. Use
    max_request_bytes to set it independently of the response cap (max_bytes).
    """
    _origin(request.full_url)
    if type(max_request_bytes) is not int or max_request_bytes < 0:
        raise ValueError("Upstream request byte limit must be a nonnegative integer")
    deadline = monotonic() + timeout
    with TemporaryDirectory(prefix="archive-upstream-") as directory:
        path = Path(directory) / "body"
        request_path = Path(directory) / "request"
        request_headers = dict(request.header_items())
        if request.data is not None:
            chunks = (request.data,) if isinstance(request.data, bytes) else request.data
            if not isinstance(chunks, Iterable):
                raise OSError("Unsupported upstream request body")
            remaining_bytes = max_request_bytes
            with request_path.open("wb") as output:
                for chunk in chunks:
                    with memoryview(chunk) as view:
                        if view.nbytes > remaining_bytes:
                            raise OSError("Upstream request body exceeded staging byte limit")
                        remaining_bytes -= view.nbytes
                        output.write(view)
                    if monotonic() >= deadline:
                        raise OSError("Upstream exchange exceeded the total timeout")
            staged_length = str(request_path.stat().st_size)
            declared = request_headers.get("Content-length")
            if declared is not None:
                declared = declared.strip(" \t")
                if (
                    not declared.isascii()
                    or not declared.isdecimal()
                    or (declared.lstrip("0") or "0") != staged_length
                ):
                    raise OSError("Upstream request Content-Length did not match staged body")
            request_headers["Content-length"] = staged_length
        options = {
            "url": request.full_url,
            "headers": request_headers,
            "method": request.get_method(),
            "data_path": str(request_path) if request.data is not None else None,
            "path": str(path),
            "timeout": timeout,
            "max_bytes": max_bytes,
            "audio": audio,
        }
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise OSError("Upstream exchange exceeded the total timeout")
        try:
            result = subprocess.run(
                [sys.executable, "-I", str(Path(__file__).with_name("upstream_download.py"))],
                input=json.dumps(options),
                capture_output=True,
                text=True,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired as exc:
            raise OSError("Upstream exchange exceeded the total timeout") from exc
        if monotonic() >= deadline:
            raise OSError("Upstream exchange exceeded the total timeout")
        try:
            info = json.loads(result.stdout)
        except ValueError as exc:
            raise OSError("Upstream transport failed") from exc
        if result.returncode:
            raise OSError(info.get("error", "Upstream transport failed"))
        if "http_error" in info:
            raise HTTPError(
                request.full_url,
                info["http_error"],
                "Upstream error",
                Message(),
                BytesIO(),
            )
        headers = Message()
        for key, value in info["headers"]:
            headers[key] = value
        with path.open("rb") as source:
            yield SimpleNamespace(headers=headers, read=source.read)
