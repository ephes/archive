"""Chooses and loads the audio of an item for the transcription API."""

from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlparse
from urllib.request import Request

from django.conf import settings

from archive.api_responses import safe_api_error
from archive.classification import resolve_media_sources_for_item
from archive.media_archival import convert_audio_for_transcription, transcription_audio_limit
from archive.media_files import (
    MediaArchivalError,
    open_archived_audio,
    open_archived_video,
    temp_space_admission,
)
from archive.media_types import GENERIC_CONTENT_TYPES, audio_content_type, detect_suffix
from archive.models import Item
from archive.remote_fetch import (
    DIRECT_MEDIA_BUDGET_EXCEEDED,
    REQUEST_HEADERS,
    MediaSizeLimitError,
    open_remote_media,
)

MAX_TRANSCRIPTION_BYTES = 25 * 1024 * 1024
SUPPORTED_SUFFIXES = {
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".mp4": "video/mp4",
    ".mpeg": "audio/mpeg",
    ".mpga": "audio/mpeg",
    ".oga": "audio/ogg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
}
CONTENT_TYPE_SUFFIXES = {
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/mpga": ".mpga",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}
# Archived formats that transcription APIs refuse; they are sent as MP3.
CONVERTED_SUFFIXES = (".aac", ".opus")
CONVERTED_CONTENT_TYPES = frozenset({"audio/aac", "audio/opus"})


class TranscriptionGenerationError(RuntimeError):
    # False when the attempt ended before anything was sent to the transcription API.
    api_called = True


class AudioRequiresBatchUpload(RuntimeError):
    pass


@dataclass(frozen=True)
class DownloadedMedia:
    filename: str
    content_type: str
    payload: bytes


@dataclass(frozen=True)
class TranscriptionSource:
    kind: str
    location: str
    # As stored: it identifies the job, so a correction here would transcribe again.
    content_type: str = ""
    size_bytes: int = 0
    # Set for a temporary MP3: the archived audio, which still identifies the job.
    converted_from: TranscriptionSource | None = None

    @property
    def media_type(self) -> str:
        """The content type to send, corrected for audio stored under another type."""
        content_type = self.content_type.lower()
        if self.kind != "archived_audio":
            return content_type
        return audio_content_type(self.location, content_type)


def select_transcription_source(item: Item) -> TranscriptionSource | None:
    archived_audio_path = item.archived_audio_path.strip()
    if archived_audio_path:
        return TranscriptionSource(
            kind="archived_audio",
            location=archived_audio_path,
            content_type=item.archived_audio_content_type.strip(),
            size_bytes=item.archived_audio_size_bytes,
        )

    archived_video_path = item.archived_video_path.strip()
    if archived_video_path:
        return TranscriptionSource(
            kind="archived_video",
            location=archived_video_path,
            content_type=item.archived_video_content_type.strip(),
            size_bytes=item.archived_video_size_bytes,
        )

    source_url = _select_remote_transcription_source_url(item)
    if source_url is None:
        return None
    return TranscriptionSource(kind="remote_url", location=source_url)


def _select_remote_transcription_source_url(item: Item) -> str | None:
    audio_source_url, video_source_url = resolve_media_sources_for_item(item)
    for candidate in (audio_source_url, video_source_url):
        if candidate and _looks_like_media_url(candidate):
            return candidate
    return None


def _looks_like_media_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return any(path.endswith(suffix) for suffix in SUPPORTED_SUFFIXES)


def detect_transcription_suffix(url: str, content_type: str) -> str:
    return detect_suffix(
        url, content_type, by_content_type=CONTENT_TYPE_SUFFIXES, suffixes=SUPPORTED_SUFFIXES
    )


def load_transcription_media(
    *, item: Item, source: TranscriptionSource, deadline: float
) -> DownloadedMedia:
    remaining_time(deadline)
    if source.kind == "remote_url":
        return _download_remote_media(source_url=source.location, deadline=deadline)
    return _read_archived_media(item=item, source=source, deadline=deadline)


def _download_remote_media(source_url: str, *, deadline: float) -> DownloadedMedia:
    request = Request(
        source_url,
        headers={
            **REQUEST_HEADERS,
            "Accept": "audio/*,video/*;q=0.9,*/*;q=0.8",
        },
    )
    budget = remaining_time(deadline)
    try:
        # A disposable child process performs the fetch and is killed at the
        # remaining pipeline budget, so DNS, redirects and drip-fed bodies all
        # count against the one elapsed deadline.
        with open_remote_media(
            request, timeout=budget, max_bytes=MAX_TRANSCRIPTION_BYTES
        ) as response:
            content_type = (response.headers.get_content_type() or "").lower()
            final_url = response.geturl() or source_url
            suffix = detect_transcription_suffix(url=final_url, content_type=content_type)
            if not suffix and content_type in GENERIC_CONTENT_TYPES:
                suffix = detect_transcription_suffix(url=source_url, content_type="")
            if not suffix:
                raise TranscriptionGenerationError(
                    f"Unsupported media type for transcription: {content_type or 'unknown'}"
                )
            payload = response.read(MAX_TRANSCRIPTION_BYTES + 1)
    except MediaSizeLimitError:
        raise TranscriptionGenerationError(
            "Media source exceeded 25 MiB transcription limit"
        ) from None
    except MediaArchivalError as exc:
        raise TranscriptionGenerationError(_safe_download_failure(exc)) from None
    except OSError as exc:
        raise TranscriptionGenerationError(
            f"Media download failed: {safe_api_error(exc)}"
        ) from None

    if len(payload) > MAX_TRANSCRIPTION_BYTES:
        raise TranscriptionGenerationError("Media source exceeded 25 MiB transcription limit")

    guessed_content_type = content_type or SUPPORTED_SUFFIXES[suffix]
    if guessed_content_type in GENERIC_CONTENT_TYPES:
        guessed_content_type = SUPPORTED_SUFFIXES[suffix]

    return DownloadedMedia(
        filename=f"transcription-input{suffix}",
        content_type=guessed_content_type,
        payload=payload,
    )


def _safe_download_failure(exc: MediaArchivalError) -> str:
    # The downloader's raw messages can name hosts or upstream text; only fixed
    # texts reach the stored transcription error.
    if exc.safe_detail:
        return f"Media download failed: {exc.safe_detail}"
    if str(exc) == DIRECT_MEDIA_BUDGET_EXCEEDED:
        return DIRECT_MEDIA_BUDGET_EXCEEDED
    return "Media download failed: transport error"


def _read_archived_media(
    item: Item, source: TranscriptionSource, *, deadline: float
) -> DownloadedMedia:
    source_label = "audio" if source.kind == "archived_audio" else "video"
    content_type = source.media_type
    suffix = detect_transcription_suffix(url=source.location, content_type=content_type)
    if not suffix:
        raise TranscriptionGenerationError(
            f"Unsupported archived {source_label} type for transcription: "
            f"{content_type or source.location or 'unknown'}"
        )

    if source.size_bytes > MAX_TRANSCRIPTION_BYTES:
        if source.kind == "archived_audio":
            raise AudioRequiresBatchUpload
        raise oversized_archived_video_not_supported()

    try:
        with closing(
            open_transcription_audio(item, source)
            if source.kind == "archived_audio"
            else open_archived_video(item)
        ) as media_file:
            if source.size_bytes > 0:
                # Raw storage readers may return short chunks before EOF.
                # Keep the existing cap that routes oversized audio to staging.
                read_limit = MAX_TRANSCRIPTION_BYTES + 1
                with BytesIO() as buffer:
                    while buffer.tell() < read_limit:
                        remaining_time(deadline)
                        chunk = media_file.read(read_limit - buffer.tell())
                        if not chunk:
                            break
                        buffer.write(chunk)
                    payload = buffer.getvalue()
            else:
                payload = media_file.read(MAX_TRANSCRIPTION_BYTES + 1)
    except MediaArchivalError as exc:
        raise TranscriptionGenerationError(str(exc)) from exc
    except OSError as exc:
        raise TranscriptionGenerationError(
            f"Archived {source_label} read failed: {safe_api_error(exc)}"
        ) from None

    if len(payload) > MAX_TRANSCRIPTION_BYTES:
        if source.kind == "archived_audio":
            raise AudioRequiresBatchUpload
        raise oversized_archived_video_not_supported()
    if source.size_bytes > 0 and len(payload) != source.size_bytes:
        raise TranscriptionGenerationError(f"Archived {source_label} length mismatch")

    guessed_content_type = content_type or SUPPORTED_SUFFIXES[suffix]
    if guessed_content_type == "application/octet-stream":
        guessed_content_type = SUPPORTED_SUFFIXES[suffix]

    return DownloadedMedia(
        filename=f"transcription-input{suffix}",
        content_type=guessed_content_type,
        payload=payload,
    )


def oversized_archived_video_not_supported() -> TranscriptionGenerationError:
    return TranscriptionGenerationError(
        "Archived video exceeded 25 MiB sync transcription limit, and Voxhelm batch "
        "uploaded video transcription is not supported yet"
    )


def needs_conversion(source: TranscriptionSource) -> bool:
    if source.kind != "archived_audio":
        return False
    content_type = source.media_type
    suffix = detect_transcription_suffix(url=source.location, content_type=content_type)
    # Some APIs take WebM audio, but Voxhelm does not.
    return suffix == ".webm" or (
        not suffix
        and (
            source.location.lower().endswith(CONVERTED_SUFFIXES)
            or content_type in CONVERTED_CONTENT_TYPES
        )
    )


@contextmanager
def converted_archived_audio(*, item: Item, source: TranscriptionSource, deadline: float):
    """Yield a temporary MP3 of the archived audio as the source to transcribe."""
    if not 0 < source.size_bytes <= settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES:
        raise _conversion_error("archived length is unknown or exceeds the limit")
    with ExitStack() as resources:
        try:
            # The archived file, its MP3 and the spooled request body of a staged upload.
            resources.enter_context(
                temp_space_admission(
                    source.size_bytes + 2 * transcription_audio_limit(),
                    purpose="Audio conversion",
                    timeout=remaining_time(deadline),
                )
            )
            directory = Path(
                resources.enter_context(TemporaryDirectory(prefix="archive-transcription-"))
            )
            original, converted = directory / "original", directory / "source.mp3"
            _copy_archived_audio(item=item, source=source, path=original, deadline=deadline)
            convert_audio_for_transcription(
                source_path=original, output_path=converted, timeout=remaining_time(deadline)
            )
            size_bytes = converted.stat().st_size
            original.unlink()
        except MediaArchivalError as exc:
            raise _conversion_error(str(exc)) from None
        except OSError as exc:
            raise _conversion_error(safe_api_error(exc)) from None
        except TranscriptionGenerationError as exc:
            exc.api_called = False
            raise
        if not size_bytes:
            raise _conversion_error("empty output")
        yield TranscriptionSource(
            kind="archived_audio",
            location=str(converted),
            content_type="audio/mpeg",
            size_bytes=size_bytes,
            converted_from=source,
        )


def _conversion_error(detail: str) -> TranscriptionGenerationError:
    error = TranscriptionGenerationError(f"Audio conversion for transcription failed: {detail}")
    error.api_called = False
    return error


def _copy_archived_audio(
    *, item: Item, source: TranscriptionSource, path: Path, deadline: float
) -> None:
    copied = 0
    with closing(open_archived_audio(item)) as archived, path.open("wb") as output:
        while copied <= source.size_bytes:
            remaining_time(deadline)
            # At most one extra byte, to detect a replaced or growing object.
            chunk = archived.read(min(1024 * 1024, source.size_bytes - copied + 1))
            if not chunk:
                break
            output.write(chunk)
            copied += len(chunk)
    if copied != source.size_bytes:
        raise TranscriptionGenerationError("Archived audio length mismatch")


def open_transcription_audio(item: Item, source: TranscriptionSource):
    if source.converted_from is not None:
        return Path(source.location).open("rb")
    return open_archived_audio(item)


def remaining_time(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TranscriptionGenerationError("Transcription pipeline timeout exceeded")
    return remaining
