"""Which addresses found in a page or an item count as media references."""

from __future__ import annotations

import ipaddress
from urllib.parse import urljoin, urlparse

AUDIO_SUFFIXES = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav")
VIDEO_SUFFIXES = (".mp4", ".m4v", ".mov", ".webm", ".m3u8")


def normalize_media_url(value: str, base_url: str) -> str:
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


def looks_like_audio(url: str) -> bool:
    return urlparse(url).path.lower().endswith(AUDIO_SUFFIXES)


def looks_like_media(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(AUDIO_SUFFIXES + VIDEO_SUFFIXES)
