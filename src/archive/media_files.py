"""Media files in the temporary directory and in the media storage.

Holds the host's temporary-space admission, uploads into reserved storage names and
opens stored audio and video. ``media_storage`` decides what may be deleted.
"""

from __future__ import annotations

import fcntl
import io
import logging
import os
import shutil
from contextlib import contextmanager, suppress
from operator import index
from pathlib import Path
from tempfile import gettempdir
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.files.base import File
from django.core.files.storage import storages
from django.db import transaction
from storages.backends.s3 import S3Storage, _filter_download_params

from archive.api_responses import safe_api_error
from archive.media_storage import (
    ARCHIVE_MEDIA_STORAGE_ALIAS,
    delete_unreferenced_archive_media_paths,
)
from archive.models import Item, PendingArchiveMediaUpload

logger = logging.getLogger(__name__)


class MediaArchivalError(RuntimeError):
    # Fixed-shape download diagnostic (no URL, host or upstream text), when known.
    safe_detail: str | None = None


class ArchiveMediaStorageKeyError(MediaArchivalError):
    """The storage backend saved outside the reserved upload namespace."""


TEMP_ADMISSION_POLL_SECONDS = 0.5


@contextmanager
def temp_space_admission(required_bytes: int, *, purpose: str, timeout: float):
    """Hold the host's media temporary-space admission while temporary files exist.

    One exclusive lock (``ARCHIVE_MEDIA_TEMP_LOCK_PATH``, next to the database by
    default) serializes media work across all workers of this Archive, so two of
    them cannot both pass the free-space check for the same capacity, even with
    separate private temporary directories. Waiting for it ends after ``timeout``
    seconds (the caller's remaining budget).
    """
    deadline = monotonic() + timeout
    lock_path = Path(settings.ARCHIVE_MEDIA_TEMP_LOCK_PATH)
    try:
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise MediaArchivalError(f"{purpose} could not open the temporary-space lock") from exc
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise MediaArchivalError(
                        f"{purpose} timed out waiting for other media work to release "
                        "temporary disk space"
                    ) from None
                sleep(min(TEMP_ADMISSION_POLL_SECONDS, max(deadline - monotonic(), 0)))
        if monotonic() >= deadline:
            # Acquired only after the budget ran out: do not start late work.
            raise MediaArchivalError(
                f"{purpose} timed out waiting for other media work to release temporary disk space"
            )
        ensure_temp_space(required_bytes, purpose=purpose)
        yield
    finally:
        # Closing releases the lock. Its outcome is separate from the media work,
        # which may already have written a reserved upload or raised a refusal.
        try:
            os.close(descriptor)
        except OSError:
            with suppress(Exception):
                logger.warning("Closing the media temporary-space lock failed")


def ensure_temp_space(required_bytes: int, *, purpose: str) -> None:
    """Refuse media work whose temporary files would leave less than the reserve free.

    Multi-gigabyte recordings pass through the temporary directory; filling the
    host's disk would also break the database and every other service there.
    """
    try:
        free = _temp_free_bytes()
    except OSError as exc:
        raise MediaArchivalError(f"{purpose} could not check temporary disk space") from exc
    needed = max(required_bytes, 0) + settings.ARCHIVE_MEDIA_TEMP_RESERVE_BYTES
    if free < needed:
        raise MediaArchivalError(
            f"{purpose} needs {needed} bytes of free temporary disk space "
            f"(including the {settings.ARCHIVE_MEDIA_TEMP_RESERVE_BYTES}-byte reserve), "
            f"but only {free} are free"
        )


def _temp_free_bytes() -> int:
    return shutil.disk_usage(gettempdir()).free


def stored_copies_on_temp_volume(copies: int) -> int:
    """Stored copies that land on the temporary directory's volume (local storage only).

    Filesystem storage copies each temporary file into its location while the
    temporary file still exists; object storage writes elsewhere.
    """
    storage = storages[ARCHIVE_MEDIA_STORAGE_ALIAS]
    location = getattr(storage, "location", None)
    if isinstance(storage, S3Storage) or not isinstance(location, str):
        return 0
    probe = Path(location)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        same_volume = probe.stat().st_dev == Path(gettempdir()).stat().st_dev
    except OSError:
        same_volume = True
    return copies if same_volume else 0


def open_archived_audio(item: Item):
    return _open_archived_file(item.archived_audio_path, label="audio")


def open_archived_video(item: Item):
    return _open_archived_file(item.archived_video_path, label="video")


def save_media_path(*, target_name: str, file_path: Path, using: str, owner: Item) -> str:
    with file_path.open("rb") as file_handle:
        return save_reserved_media_file(
            target_name=target_name,
            upload_name=file_path.name,
            file_handle=file_handle,
            using=using,
            owner=owner,
        )


def save_reserved_media_file(
    *,
    target_name: str,
    upload_name: str,
    file_handle,
    using: str,
    owner: Item | None = None,
) -> str:
    """Upload into a fresh reserved namespace owned by ``owner``'s current attempt.

    The reservation records the item and its ``processing_started_at`` attempt,
    the same value the publication fence checks, so the reservation can later be
    proven retired once that attempt is no longer current.
    """
    storage = storages[ARCHIVE_MEDIA_STORAGE_ALIAS]
    target = Path(target_name)
    prefix = f"{target.parent}/{uuid4().hex}/"
    # Commit the reservation before the first storage write. Outer application
    # transactions are rejected: their rollback could erase the protection.
    with transaction.atomic(using=using, durable=True):
        PendingArchiveMediaUpload.objects.using(using).create(
            prefix=prefix,
            owner_item_id=owner.pk if owner is not None else None,
            owner_attempt=owner.processing_started_at if owner is not None else None,
        )
    fresh_name = prefix + target.name
    try:
        stored_name = storage.save(fresh_name, File(file_handle, name=upload_name))
        if not _is_reserved_child_key(stored_name, prefix=prefix):
            # Only the reserved prefix is provably ours; a key elsewhere may name
            # another upload's object, so it is left to the orphan sweep.
            with suppress(Exception):
                logger.warning("Archive media storage returned a key outside its reservation")
            raise ArchiveMediaStorageKeyError(
                "Archive media storage key escaped its reserved upload namespace"
            )
        return stored_name
    except BaseException:
        discard_unpublished_upload(fresh_name, using=using)
        raise


def _is_reserved_child_key(stored_name: object, *, prefix: str) -> bool:
    """Whether ``stored_name`` is a direct child of the reserved ``prefix``.

    Reservations, publication release and orphan checks all derive the protecting
    prefix from the object's parent, so a nested, relocated, untrimmed or
    traversal key would leave the stored object unprotected.
    """
    if not isinstance(stored_name, str) or not stored_name.startswith(prefix):
        return False
    child = stored_name[len(prefix) :]
    return (
        bool(child)
        and child == child.strip()
        and child not in {".", ".."}
        and not any(char in child for char in ("/", "\\", "\0"))
    )


def item_database(item: Item) -> str:
    return item._state.db or "default"


def discard_unpublished_upload(object_name: str, *, using: str) -> None:
    if not object_name:
        return
    try:
        delete_unreferenced_archive_media_paths((object_name,), using=using, owns_reservation=True)
    except Exception:
        # The reservation stays behind and keeps protecting the object; a failing
        # log handler must not replace the upload error the caller re-raises.
        with suppress(Exception):
            logger.exception("Failed to discard unpublished archive media %s", object_name)


def _open_archived_file(path: str, *, label: str):
    normalized_path = path.strip()
    if not normalized_path:
        raise MediaArchivalError(f"Item does not have archived {label}")
    storage = storages[ARCHIVE_MEDIA_STORAGE_ALIAS]
    try:
        opened = storage.open(normalized_path, mode="rb")
        if isinstance(storage, S3Storage):
            # django-storages would copy the whole object into memory on first
            # read; stream it with ranged GETs instead.
            try:
                return S3RangeReader(
                    opened.obj,
                    extra_args=_filter_download_params(storage.get_object_parameters(opened.name)),
                )
            finally:
                # The wrapper only owns its local buffer.
                with suppress(Exception):
                    opened.close()
        return opened
    except OSError as exc:
        raise MediaArchivalError(f"Archived {label} open failed: {exc}") from exc
    except (BotoCoreError, ClientError) as exc:
        raise MediaArchivalError(f"Archived {label} open failed: {safe_api_error(exc)}") from None


class S3RangeReader(io.RawIOBase):
    """Seekable, read-only view of an S3 object that never buffers the whole object.

    Each read continues one open ``GetObject`` stream from the current position.
    Reading the last byte or seeking elsewhere closes the stream. A later read
    before the end starts a new ranged request.
    ``size`` is the object length from the ``HeadObject`` made when it was opened.
    Every ranged request uses that object's ETag (``IfMatch``). The response must
    echo the ETag and return the requested ``Content-Range`` before any bytes
    are read.
    """

    def __init__(self, s3_object, *, extra_args: dict[str, object] | None = None) -> None:
        super().__init__()
        self._body: Any = None
        self._position = 0
        self._object = s3_object
        self.size = int(s3_object.content_length)
        etag = s3_object.e_tag
        if not isinstance(etag, str) or not etag:
            # Without a validator a same-length replacement could be stitched in.
            raise OSError("Archived media object has no ETag")
        self._etag = etag
        self._extra_args = dict(extra_args or {})

    @property
    def object_etag(self) -> str:
        """The object ETag captured at open and used for all range requests."""
        return self._etag

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        self._checkClosed()
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._checkClosed()
        if whence == io.SEEK_SET:
            position = offset
        elif whence == io.SEEK_CUR:
            position = self._position + offset
        elif whence == io.SEEK_END:
            position = self.size + offset
        else:
            raise ValueError(f"invalid whence ({whence})")
        if position < 0:
            raise OSError("Negative seek position")
        if position != self._position:
            self._close_body()
            self._position = position
        return self._position

    def readinto(self, buffer) -> int:
        self._checkClosed()
        wanted = min(len(buffer), self.size - self._position)
        if wanted <= 0:
            return 0
        try:
            body = self._body
            if body is None:
                body = self._body = self._open_range()
            data = body.read(wanted)
            if not data:
                raise OSError("Archived media ended before its recorded length")
            count = len(data)
            if count > wanted:
                raise OSError("Archived media returned more bytes than requested")
            buffer[:count] = data
        except (BotoCoreError, ClientError) as exc:
            self._close_body()
            raise OSError(f"Archived media read failed: {safe_api_error(exc)}") from None
        except BaseException:
            self._close_body()
            raise
        self._position += count
        if self._position == self.size:
            self._close_body()
        return count

    def close(self) -> None:
        if not self.closed:
            self._close_body()
        super().close()

    def _open_range(self):
        kwargs: dict[str, object] = {
            **self._extra_args,
            "Range": f"bytes={self._position}-",
            "IfMatch": self._etag,
        }
        response = self._object.get(**kwargs)
        body = response["Body"]
        expected = f"bytes {self._position}-{self.size - 1}/{self.size}"
        if response.get("ContentRange") != expected or response.get("ETag") != self._etag:
            try:
                body.close()
            except Exception:  # noqa: BLE001 - the mismatch is the error to report
                pass
            raise OSError("Archived media changed while it was read")
        return body

    def _close_body(self) -> None:
        body, self._body = self._body, None
        if body is not None:
            try:
                body.close()
            except Exception:  # noqa: BLE001 - closing a dropped stream must not mask the caller
                with suppress(Exception):
                    logger.warning("Closing an archived media stream failed")


class BoundedFile(io.RawIOBase):
    """Read exactly ``size`` bytes of an open local file for a storage upload."""

    def __init__(self, file_handle, size: int) -> None:
        super().__init__()
        self._file = file_handle
        self.size = size
        self._file.seek(0)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._file.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_END:
            position = self.size + index(offset)
            if position < 0:
                raise OSError("Negative seek position")
            return self._file.seek(position, io.SEEK_SET)
        return self._file.seek(offset, whence)

    def readinto(self, buffer) -> int:
        remaining = self.size - self._file.tell()
        if remaining <= 0 or not len(buffer):
            return 0
        # Uploaders such as multipart transfers read each part once, so a short
        # read must not pass for a complete part: fill the bounded request or fail.
        wanted = min(len(buffer), remaining)
        view = memoryview(buffer).cast("B")
        filled = 0
        while filled < wanted:
            data = self._file.read(wanted - filled)
            if not data:
                raise MediaArchivalError("Media upload stage ended before its admitted size")
            view[filled : filled + len(data)] = data
            filled += len(data)
        return filled
