"""File types the archive stores or transcribes, by content type and file suffix."""

from __future__ import annotations

import mimetypes
from collections.abc import Collection, Mapping
from urllib.parse import urlparse

DEFAULT_AUDIO_CONTENT_TYPE = "audio/mpeg"
# Types that say nothing about the media; the file name in the address decides then.
GENERIC_CONTENT_TYPES = frozenset({"application/octet-stream", "binary/octet-stream"})
AUDIO_CONTENT_TYPE_SUFFIXES = {
    "audio/aac": ".aac",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/mpga": ".mpga",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
    "audio/x-m4a": ".m4a",
}
VIDEO_CONTENT_TYPE_SUFFIXES = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-m4v": ".m4v",
}


def detect_suffix(
    url: str,
    content_type: str,
    *,
    by_content_type: Mapping[str, str],
    suffixes: Collection[str] | None = None,
) -> str:
    """The accepted suffix of the address or, failing that, of the content type, or ``""``.

    ``suffixes`` are the accepted ones where they are more than ``by_content_type`` names.
    """
    accepted = by_content_type.values() if suffixes is None else suffixes
    path = urlparse(url).path.lower()
    for suffix in accepted:
        if path.endswith(suffix):
            return suffix
    if content_type in by_content_type:
        return by_content_type[content_type]
    guessed_suffix = mimetypes.guess_extension(content_type or "", strict=False) or ""
    return guessed_suffix if guessed_suffix in accepted else ""


def detect_audio_suffix(url: str, content_type: str = "") -> str:
    return detect_suffix(url, content_type, by_content_type=AUDIO_CONTENT_TYPE_SUFFIXES)


def detect_video_suffix(url: str, content_type: str = "") -> str:
    return detect_suffix(url, content_type, by_content_type=VIDEO_CONTENT_TYPE_SUFFIXES)


def audio_content_type(name: str, content_type: str) -> str:
    """The content type of an audio file; a known suffix corrects a type that is not audio.

    Servers send ``.m4a`` as ``video/mp4``, and Voxhelm refuses such an upload as a video.
    """
    suffix = "" if content_type.startswith("audio/") else detect_audio_suffix(name)
    return content_type_for_suffix(suffix, AUDIO_CONTENT_TYPE_SUFFIXES) if suffix else content_type


def content_type_for_suffix(suffix: str, by_content_type: Mapping[str, str]) -> str:
    return next(content_type for content_type, known in by_content_type.items() if known == suffix)
