"""Archives an item's audio: from an audio file, a video file or a YouTube page."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.request import Request

from django.conf import settings

from archive.classification import is_supported_video_page_url, resolve_media_sources_for_item
from archive.media_files import (
    BoundedFile,
    MediaArchivalError,
    discard_unpublished_upload,
    item_database,
    save_media_path,
    save_reserved_media_file,
    stored_copies_on_temp_volume,
    temp_space_admission,
)
from archive.media_process import MediaProcessError, run_media_command
from archive.media_types import (
    AUDIO_CONTENT_TYPE_SUFFIXES,
    DEFAULT_AUDIO_CONTENT_TYPE,
    GENERIC_CONTENT_TYPES,
    VIDEO_CONTENT_TYPE_SUFFIXES,
    audio_content_type,
    content_type_for_suffix,
    detect_audio_suffix,
    detect_suffix,
    detect_video_suffix,
)
from archive.models import Item
from archive.remote_fetch import (
    MEDIA_STALL_TIMEOUT_SECONDS,
    REQUEST_HEADERS,
    open_remote_media,
)

DEFAULT_EXTRACTED_AUDIO_SUFFIX = ".mp3"
YTDLP_AUDIO_ONLY_FORMAT = "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio[ext=mp4]/bestaudio"


YTDLP_RETRIES = 5

# archive/video_page_download.py exits with this status when a downloaded source
# passed max_source_bytes (it runs isolated and cannot share the constant).
VIDEO_PAGE_SOURCE_LIMIT_EXIT_CODE = 3


@dataclass(frozen=True)
class ArchivedAudio:
    object_name: str
    content_type: str
    size_bytes: int
    source_object_name: str = ""
    source_content_type: str = ""
    source_size_bytes: int = 0


class _VideoAtAudioAddress(MediaArchivalError):
    """The item's audio address delivered a video file."""


def archive_media_source(item: Item) -> tuple[str | None, str | None]:
    """Return the chosen source in its audio or video slot."""
    audio_url, video_url = resolve_media_sources_for_item(item)
    if audio_url is not None:
        return audio_url, None
    return None, video_url


def can_archive_audio(item: Item) -> bool:
    return any(archive_media_source(item))


def uses_supported_video_page_source(item: Item) -> bool:
    """Whether archival would download audio from a YouTube page through yt-dlp."""
    _, video_source_url = archive_media_source(item)
    return video_source_url is not None and is_supported_video_page_url(video_source_url)


def archive_item_audio(item: Item, timeout: int = 300) -> ArchivedAudio:
    deadline = monotonic() + timeout
    limit = settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES
    audio_source_url, video_source_url = archive_media_source(item)
    if audio_source_url is not None:
        # One temporary file (uploaded to storage directly) and one stored copy.
        with temp_space_admission(
            (1 + stored_copies_on_temp_volume(1)) * limit,
            purpose="Audio archival",
            timeout=_remaining_archive_time(deadline),
        ):
            try:
                return _archive_direct_audio(
                    item=item, source_url=audio_source_url, deadline=deadline
                )
            except _VideoAtAudioAddress:
                # A video podcast: download it again as a video and extract its audio.
                video_source_url = audio_source_url

    if video_source_url is not None:
        # Two temporary files: the downloaded source and the extracted audio (a
        # YouTube page: the download and its MP3 conversion). A direct video
        # stores both; a YouTube page stores only the audio.
        stored = 1 if is_supported_video_page_url(video_source_url) else 2
        with temp_space_admission(
            (2 + stored_copies_on_temp_volume(stored)) * limit,
            purpose="Video archival",
            timeout=_remaining_archive_time(deadline),
        ):
            return _archive_video_audio(item=item, source_url=video_source_url, deadline=deadline)

    raise MediaArchivalError("Item does not have an archivable audio source yet")


def _remaining_archive_time(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise MediaArchivalError("Media source exceeded the elapsed archival budget")
    return remaining


def _archive_direct_audio(item: Item, source_url: str, deadline: float) -> ArchivedAudio:
    request = Request(
        source_url,
        headers={
            **REQUEST_HEADERS,
            "Accept": "audio/*;q=1.0,application/octet-stream;q=0.8,*/*;q=0.1",
        },
    )
    try:
        with open_remote_media(
            request,
            timeout=_remaining_archive_time(deadline),
            max_bytes=settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES,
        ) as response:
            suffix, normalized_content_type = _downloaded_type(
                response, source_url, AUDIO_CONTENT_TYPE_SUFFIXES, label="media type"
            )
            # The downloader child already stopped at the byte limit; upload its
            # file as it is instead of copying it to a second temporary file.
            total_bytes = os.fstat(response.fileno()).st_size
            if total_bytes > settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES:
                raise MediaArchivalError(
                    "Audio source exceeded the configured "
                    f"{settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES}-byte archive limit"
                )
            object_name = f"items/{item.pk}/audio/source{suffix}"
            saved_name = save_reserved_media_file(
                target_name=object_name,
                upload_name=f"source{suffix}",
                file_handle=BoundedFile(response, total_bytes),
                using=item_database(item),
                owner=item,
            )
    except OSError as exc:
        raise MediaArchivalError(f"Audio archival download failed: {exc}") from exc

    return ArchivedAudio(
        object_name=saved_name,
        content_type=audio_content_type(object_name, normalized_content_type),
        size_bytes=total_bytes,
    )


def _archive_video_audio(item: Item, source_url: str, deadline: float) -> ArchivedAudio:
    if is_supported_video_page_url(source_url):
        return _archive_supported_video_page_audio(
            item=item,
            source_url=source_url,
            deadline=deadline,
        )

    try:
        with TemporaryDirectory(prefix="archive-media-") as temp_dir:
            temp_dir_path = Path(temp_dir)
            source_path, source_content_type, source_size_bytes = _download_video_source(
                source_url=source_url,
                temp_dir=temp_dir_path,
                timeout=_remaining_archive_time(deadline),
            )

            extracted_audio_path = temp_dir_path / f"extracted{DEFAULT_EXTRACTED_AUDIO_SUFFIX}"
            _extract_audio_with_ffmpeg(
                source_path=source_path,
                output_path=extracted_audio_path,
                timeout=_remaining_archive_time(deadline),
            )
            if not extracted_audio_path.exists():
                raise MediaArchivalError("Audio extraction did not produce an output file")

            audio_size_bytes = extracted_audio_path.stat().st_size
            if audio_size_bytes <= 0:
                raise MediaArchivalError("Audio extraction produced an empty output file")

            if audio_size_bytes >= settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES:
                raise MediaArchivalError("Audio extraction exceeded the configured output limit")

            source_object_name = f"items/{item.pk}/video/source{source_path.suffix}"
            audio_object_name = f"items/{item.pk}/audio/extracted{DEFAULT_EXTRACTED_AUDIO_SUFFIX}"
            saved_source_name = ""
            saved_audio_name = ""
            try:
                saved_source_name = save_media_path(
                    target_name=source_object_name,
                    file_path=source_path,
                    using=item_database(item),
                    owner=item,
                )
                saved_audio_name = save_media_path(
                    target_name=audio_object_name,
                    file_path=extracted_audio_path,
                    using=item_database(item),
                    owner=item,
                )
            except BaseException:
                discard_unpublished_upload(saved_audio_name, using=item_database(item))
                discard_unpublished_upload(saved_source_name, using=item_database(item))
                raise
    except OSError as exc:
        raise MediaArchivalError(f"Video archival failed: {exc}") from exc

    return ArchivedAudio(
        object_name=saved_audio_name,
        content_type=DEFAULT_AUDIO_CONTENT_TYPE,
        size_bytes=audio_size_bytes,
        source_object_name=saved_source_name,
        source_content_type=source_content_type,
        source_size_bytes=source_size_bytes,
    )


def _archive_supported_video_page_audio(
    item: Item,
    source_url: str,
    deadline: float,
) -> ArchivedAudio:
    try:
        with TemporaryDirectory(prefix="archive-media-") as temp_dir:
            temp_dir_path = Path(temp_dir)
            source_path, content_type, admitted = _download_supported_video_page_audio_source(
                source_url=source_url,
                temp_dir=temp_dir_path,
                timeout=_remaining_archive_time(deadline),
            )
            object_name = f"items/{item.pk}/audio/source{source_path.suffix}"
            try:
                source_file = open(
                    source_path,
                    "rb",
                    opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
                )
            except OSError:
                raise MediaArchivalError("Video page download output could not be opened") from None
            with source_file:
                opened = os.fstat(source_file.fileno())
                if (
                    not _is_regular_downloaded_output(opened)
                    or not os.path.samestat(admitted, opened)
                    or opened.st_size != admitted.st_size
                ):
                    raise MediaArchivalError("Video page download output changed before storage")
                saved_name = save_reserved_media_file(
                    target_name=object_name,
                    upload_name=source_path.name,
                    file_handle=BoundedFile(source_file, admitted.st_size),
                    using=item_database(item),
                    owner=item,
                )
    except OSError as exc:
        raise MediaArchivalError(f"Video archival failed: {exc}") from exc

    return ArchivedAudio(
        object_name=saved_name,
        content_type=content_type,
        size_bytes=admitted.st_size,
    )


def _download_video_source(
    *,
    source_url: str,
    temp_dir: Path,
    timeout: float,
) -> tuple[Path, str, int]:
    if not detect_video_suffix(source_url):
        raise MediaArchivalError("Item does not have a supported downloadable video source yet")
    request = Request(
        source_url,
        headers={
            **REQUEST_HEADERS,
            "Accept": "video/*;q=1.0,application/octet-stream;q=0.8,*/*;q=0.1",
        },
    )
    with open_remote_media(
        request, timeout=timeout, max_bytes=settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES
    ) as response:
        suffix, content_type = _downloaded_type(
            response, source_url, VIDEO_CONTENT_TYPE_SUFFIXES, label="video media type"
        )
        total_bytes = 0
        source_path = temp_dir / f"source{suffix}"
        with source_path.open("wb") as source_file:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES:
                    raise MediaArchivalError(
                        "Video source exceeded the configured "
                        f"{settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES}-byte archive limit"
                    )
                source_file.write(chunk)

    return source_path, content_type, total_bytes


def _downloaded_type(
    response, source_url: str, by_content_type: Mapping[str, str], *, label: str
) -> tuple[str, str]:
    """The file suffix and content type under which a download is stored."""
    content_type = (response.headers.get_content_type() or "").lower()
    final_url = response.geturl() or source_url
    if (
        content_type in VIDEO_CONTENT_TYPE_SUFFIXES
        and content_type not in by_content_type
        and detect_video_suffix(source_url)
    ):
        raise _VideoAtAudioAddress(f"Unsupported {label} for archival: {content_type}")
    suffix = detect_suffix(final_url, content_type, by_content_type=by_content_type)
    if content_type not in GENERIC_CONTENT_TYPES:
        if not suffix:
            raise MediaArchivalError(
                f"Unsupported {label} for archival: {content_type or 'unknown'}"
            )
        return suffix, content_type
    if not suffix:
        # A redirect to a nameless address: the requested one still names the type.
        suffix = detect_suffix(source_url, "", by_content_type=by_content_type)
    if not suffix:
        raise MediaArchivalError(f"Unsupported {label} for archival: {content_type}")
    return suffix, content_type_for_suffix(suffix, by_content_type)


def _download_supported_video_page_audio_source(
    *,
    source_url: str,
    temp_dir: Path,
    timeout: float,
) -> tuple[Path, str, os.stat_result]:
    output_template = str(temp_dir / "source.%(ext)s")
    options = {
        "ffmpeg_location": _youtube_dl_ffmpeg_location(
            settings.ARCHIVE_MEDIA_EXTRACTION_FFMPEG_BIN
        ),
        "format": YTDLP_AUDIO_ONLY_FORMAT,
        "max_filesize": settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES,
        "noplaylist": True,
        "nopart": True,
        # Keep the downloaded original next to its MP3 conversion, so the size
        # check after the run also sees a source that was briefly over the limit.
        "keepvideo": True,
        "no_warnings": True,
        "outtmpl": output_template,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "2",
            }
        ],
        "postprocessor_args": {
            "extractaudio+ffmpeg_o": ["-fs", str(settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES)]
        },
        # The child's stdout counts toward the diagnostic budget; as a library,
        # quiet alone still prints the progress bar, so turn it off explicitly.
        "noprogress": True,
        "quiet": True,
        "restrictfilenames": True,
        "socket_timeout": min(timeout, MEDIA_STALL_TIMEOUT_SECONDS),
        # Resume after a stalled or dropped connection; as a library, yt-dlp does not.
        "retries": YTDLP_RETRIES,
        "fragment_retries": YTDLP_RETRIES,
        # Fail (and try again later) rather than archive audio with a gap in it.
        "skip_unavailable_fragments": False,
    }
    js_runtimes = _youtube_dl_js_runtimes_option(settings.ARCHIVE_MEDIA_YTDLP_JS_RUNTIMES)
    if js_runtimes:
        options["js_runtimes"] = js_runtimes
    try:
        run_media_command(
            _video_page_download_command(),
            timeout=timeout,
            input_data=json.dumps(
                {
                    "url": source_url,
                    "options": options,
                    # Checked on disk before any yt-dlp fixup or conversion runs.
                    "max_source_bytes": settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES,
                }
            ).encode("utf-8"),
            # yt-dlp does not enforce max_filesize without a Content-Length: each
            # file (the source before conversion too) must stay within the limit,
            # and the download plus its MP3 conversion within the reserved space.
            output_dir=temp_dir,
            max_output_dir_bytes=2 * settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES,
            max_output_dir_file_bytes=settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES,
        )
    except MediaProcessError as exc:
        if str(exc) == "output limit" or exc.returncode == VIDEO_PAGE_SOURCE_LIMIT_EXIT_CODE:
            raise MediaArchivalError(
                "Video source exceeded the configured "
                f"{settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES}-byte archive limit"
            ) from None
        raise MediaArchivalError(f"Video page download {exc}") from None

    output = _find_downloaded_audio(temp_dir)
    if output is None:
        raise MediaArchivalError("Video page download did not produce a supported audio file")

    source_path, admitted = output
    size_bytes = admitted.st_size
    if size_bytes <= 0:
        raise MediaArchivalError("Video page download produced an empty audio file")
    if size_bytes >= settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES:
        raise MediaArchivalError(
            "Video source exceeded the configured "
            f"{settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES}-byte archive limit"
        )

    suffix = detect_audio_suffix(str(source_path))
    if not suffix:
        raise MediaArchivalError("Video page download produced an unsupported audio file")
    return source_path, content_type_for_suffix(suffix, AUDIO_CONTENT_TYPE_SUFFIXES), admitted


def _video_page_download_command() -> list[str]:
    return [sys.executable, "-I", str(Path(__file__).with_name("video_page_download.py"))]


def _youtube_dl_js_runtimes_option(runtimes: list[str]) -> dict[str, dict[str, object]]:
    return {runtime: {} for runtime in runtimes if runtime}


def _youtube_dl_ffmpeg_location(ffmpeg_bin: str) -> str:
    resolved = shutil.which(ffmpeg_bin)
    if resolved:
        return str(Path(resolved).parent)
    return ffmpeg_bin


def _is_regular_downloaded_output(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _find_downloaded_audio(temp_dir: Path) -> tuple[Path, os.stat_result] | None:
    # yt-dlp keeps the original (keepvideo); prefer the MP3 conversion.
    converted = f"source{DEFAULT_EXTRACTED_AUDIO_SUFFIX}"
    for path in sorted(
        temp_dir.glob("source.*"), key=lambda path: (path.name != converted, path.name)
    ):
        if not detect_audio_suffix(path.name):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if _is_regular_downloaded_output(info):
            return path, info
    return None


def convert_audio_for_transcription(
    *, source_path: Path, output_path: Path, timeout: float
) -> None:
    """Write a compact mono MP3; speech recognition needs no more."""
    _extract_audio_with_ffmpeg(
        source_path=source_path,
        output_path=output_path,
        timeout=timeout,
        quality=("-ac", "1", "-b:a", "64k"),
        max_bytes=transcription_audio_limit(),
    )


def transcription_audio_limit() -> int:
    """Byte limit of a converted file: 1 GiB, about 37 hours."""
    return min(settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES, 1024**3)


def _extract_audio_with_ffmpeg(
    *,
    source_path: Path,
    output_path: Path,
    timeout: float,
    quality: tuple[str, ...] = ("-q:a", "2"),
    max_bytes: int | None = None,
) -> None:
    if max_bytes is None:
        max_bytes = settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES
    command = [
        settings.ARCHIVE_MEDIA_EXTRACTION_FFMPEG_BIN,
        "-nostdin",
        "-y",
        "-i",
        str(source_path),
        "-vn",
        "-acodec",
        "libmp3lame",
        *quality,
        "-fs",
        str(max_bytes),
        str(output_path),
    ]
    try:
        run_media_command(
            command,
            timeout=timeout,
            output_path=output_path,
            max_output_bytes=max_bytes,
        )
    except FileNotFoundError:
        raise MediaArchivalError(
            "Video audio extraction requires ffmpeg; configure "
            "ARCHIVE_MEDIA_EXTRACTION_FFMPEG_BIN or install ffmpeg"
        ) from None
    except MediaProcessError as exc:
        if str(exc) == "output limit":
            raise MediaArchivalError(
                "Audio extraction exceeded the configured output limit"
            ) from None
        raise MediaArchivalError(f"Video audio extraction {exc}") from None
