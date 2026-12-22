"""Client of the transcription API: direct requests and Voxhelm batch jobs."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlparse
from urllib.request import Request

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from archive.api_responses import (
    InvalidAPIJSON,
    decode_api_json,
    read_api_response,
    safe_api_error,
)
from archive.media_files import MediaArchivalError, temp_space_admission
from archive.models import Item
from archive.transcription_config import transcription_max_gap_seconds
from archive.transcription_sources import (
    SUPPORTED_SUFFIXES,
    DownloadedMedia,
    TranscriptionGenerationError,
    TranscriptionSource,
    detect_transcription_suffix,
    open_transcription_audio,
    remaining_time,
)
from archive.upstream_http import api_url
from archive.upstream_http import open_authenticated_url as urlopen
from archive.upstream_jobs import artifact_path, wire_id, wire_state


class TranscriptionJobFailed(TranscriptionGenerationError):
    """The batch job can never yield a usable transcript; a retry needs a new job."""


@dataclass(frozen=True)
class BatchTranscriptionJobUpdate:
    job_id: str
    state: str
    transcript: str = ""
    error_message: str = ""
    json_artifact_path: str = ""
    media_duration_seconds: float | None = None
    started_at: datetime | None = None

    @property
    def is_complete(self) -> bool:
        return self.state == "succeeded" and bool(self.transcript)

    @property
    def is_pending(self) -> bool:
        return self.state in {"queued", "running"}


def request_transcription(media: DownloadedMedia, prompt: str, *, deadline: float) -> str:
    remaining_time(deadline)
    fields = {
        "model": settings.ARCHIVE_TRANSCRIPTION_MODEL,
    }
    if prompt.strip():
        fields["prompt"] = prompt.strip()

    boundary, request_body = _encode_multipart_formdata(fields=fields, media=media)
    request = Request(
        _api_url("audio/transcriptions"),
        data=request_body,
        headers={
            "Authorization": f"Bearer {settings.ARCHIVE_TRANSCRIPTION_API_KEY}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=remaining_time(deadline)) as response:
            payload = read_api_response(response)
            content_type = (response.headers.get_content_type() or "").lower()
    except OSError as exc:
        raise TranscriptionGenerationError(
            f"Transcription API request failed: {safe_api_error(exc)}"
        ) from None

    if "json" not in content_type:
        return payload.decode("utf-8", errors="replace")

    try:
        parsed = decode_api_json(payload)
    except InvalidAPIJSON:
        raise TranscriptionGenerationError("Transcription API returned invalid JSON") from None

    transcript = parsed.get("text") if isinstance(parsed, dict) else None
    if not isinstance(transcript, str):
        raise TranscriptionGenerationError(
            "Transcription API response did not include transcript text"
        )
    return transcript


def _encode_multipart_formdata(fields: dict[str, str], media: DownloadedMedia) -> tuple[str, bytes]:
    boundary = f"archive-{uuid.uuid4().hex}"
    body: list[bytes] = []
    for key, value in fields.items():
        body.extend(
            [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode(),
                value.encode("utf-8"),
                b"\r\n",
            ]
        )
    body.extend(
        [
            _multipart_prefix(
                boundary=boundary,
                field_name="file",
                filename=media.filename,
                content_type=media.content_type,
            ),
            media.payload,
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
    )
    return boundary, b"".join(body)


def stage_archived_audio_upload(*, item: Item, source: TranscriptionSource, deadline: float) -> str:
    """Upload the archived audio and return the service's upload identifier."""
    suffix = detect_transcription_suffix(
        url=source.location, content_type=source.content_type.lower()
    )
    if not suffix:
        raise TranscriptionGenerationError("Unsupported archived audio type for transcription")

    if not 0 < source.size_bytes <= settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES:
        raise TranscriptionGenerationError("Archived audio staging length exceeds archive limit")
    # The request body is spooled to one temporary file before it is sent; hold
    # the temporary-space admission until that file is gone.
    with ExitStack() as admission:
        # Converted audio is sent under the admission of its conversion.
        if source.converted_from is None:
            try:
                admission.enter_context(
                    temp_space_admission(
                        source.size_bytes,
                        purpose="Archived audio staging",
                        timeout=remaining_time(deadline),
                    )
                )
            except MediaArchivalError as exc:
                raise TranscriptionGenerationError(str(exc)) from None
        remaining_time(deadline)
        return _send_staged_upload(item=item, source=source, suffix=suffix, deadline=deadline)


def _send_staged_upload(
    *, item: Item, source: TranscriptionSource, suffix: str, deadline: float
) -> str:
    filename = _transcription_source_filename(source=source, default_suffix=suffix)
    content_type = source.content_type.lower() or SUPPORTED_SUFFIXES[suffix]
    boundary = f"archive-{uuid.uuid4().hex}"
    body = _iter_file_multipart_formdata(
        boundary=boundary,
        field_name="file",
        filename=filename,
        content_type=content_type,
        file_opener=lambda: open_transcription_audio(item, source),
        expected_size=source.size_bytes,
        deadline=deadline,
    )
    content_length = _multipart_content_length(
        boundary=boundary,
        field_name="file",
        filename=filename,
        content_type=content_type,
        payload_size=source.size_bytes,
    )
    request = Request(
        _api_url("uploads"),
        data=body,
        headers={
            "Authorization": f"Bearer {settings.ARCHIVE_TRANSCRIPTION_API_KEY}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(content_length),
        },
        method="POST",
    )
    try:
        payload = _request_json(
            request=request,
            deadline=deadline,
            error_prefix="Archived audio staging failed",
            max_request_bytes=content_length,
        )
    except BaseException:
        # A failed transport may retain a request with a suspended body iterator.
        with suppress(Exception):
            body.close()
        raise
    else:
        body.close()
    try:
        return wire_id(payload.get("id"))
    except ValueError:
        raise TranscriptionGenerationError("Invalid upstream upload identifier") from None


def _transcription_source_filename(*, source: TranscriptionSource, default_suffix: str) -> str:
    location = source.location.strip()
    parsed_path = urlparse(location).path
    filename = parsed_path.rsplit("/", 1)[-1] if parsed_path else location.rsplit("/", 1)[-1]
    return filename or f"transcription-input{default_suffix}"


def _iter_file_multipart_formdata(
    *,
    boundary: str,
    field_name: str,
    filename: str,
    content_type: str,
    file_opener,
    expected_size: int,
    deadline: float,
):
    prefix = _multipart_prefix(
        boundary=boundary, field_name=field_name, filename=filename, content_type=content_type
    )
    suffix = f"\r\n--{boundary}--\r\n".encode()

    def body():
        yield prefix
        total = 0
        try:
            remaining_time(deadline)
            with closing(file_opener()) as file_handle:
                while True:
                    remaining_time(deadline)
                    # Read at most one extra byte to detect a replaced/growing object.
                    budget = min(expected_size, settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES)
                    chunk = file_handle.read(min(1024 * 1024, budget - total + 1))
                    remaining_time(deadline)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > budget:
                        raise TranscriptionGenerationError("Archived audio staging length mismatch")
                    yield chunk
                if total != expected_size:
                    raise TranscriptionGenerationError("Archived audio staging length mismatch")
        except MediaArchivalError as exc:
            raise TranscriptionGenerationError(str(exc)) from exc
        except OSError as exc:
            raise TranscriptionGenerationError(
                f"Archived audio read failed: {safe_api_error(exc)}"
            ) from None
        remaining_time(deadline)
        yield suffix

    return body()


def _multipart_content_length(
    *,
    boundary: str,
    field_name: str,
    filename: str,
    content_type: str,
    payload_size: int,
) -> int:
    prefix = _multipart_prefix(
        boundary=boundary, field_name=field_name, filename=filename, content_type=content_type
    )
    suffix = f"\r\n--{boundary}--\r\n".encode()
    return len(prefix) + payload_size + len(suffix)


def _multipart_prefix(*, boundary: str, field_name: str, filename: str, content_type: str) -> bytes:
    # Unicode filenames are UTF-8, as for the existing browser-style multipart wire.
    if (
        not filename
        or len(filename) > 255
        or any(ord(char) < 32 or ord(char) == 127 or char in '"\\' for char in filename)
        or not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", content_type)
        or field_name != "file"
        or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", boundary)
    ):
        raise TranscriptionGenerationError("Invalid multipart filename or content type")
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode()


def submit_batch_transcription_job(
    *,
    item: Item,
    source: TranscriptionSource,
    upload_id: str,
    deadline: float,
) -> BatchTranscriptionJobUpdate:
    request_body = json.dumps(
        {
            "job_type": "transcribe",
            "priority": "normal",
            "lane": "batch",
            "backend": "auto",
            "model": settings.ARCHIVE_TRANSCRIPTION_MODEL,
            "input": {"kind": "upload", "upload_id": upload_id},
            "output": {"formats": ["text", "json"]},
            "context": {"producer": "archive", "item_id": item.pk},
            "task_ref": transcription_task_ref(item=item, source=source),
        }
    ).encode("utf-8")
    request = Request(
        _api_url("jobs"),
        data=request_body,
        headers={
            "Authorization": f"Bearer {settings.ARCHIVE_TRANSCRIPTION_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    payload = _request_json(
        request=request,
        deadline=deadline,
        error_prefix="Batch transcription job submission failed",
    )
    return _parse_batch_transcription_job_update(payload)


def transcription_task_ref(*, item: Item, source: TranscriptionSource) -> str:
    source = source.converted_from or source
    source_fingerprint = hashlib.sha256(
        "|".join(
            (
                source.kind,
                source.location.strip(),
                source.content_type.strip(),
                str(source.size_bytes),
            )
        ).encode()
    ).hexdigest()[:16]
    return f"archive-item-{item.pk}-transcript-{source_fingerprint}"


def poll_batch_transcription_job(job_id: str, *, deadline: float) -> BatchTranscriptionJobUpdate:
    try:
        job_id = wire_id(job_id)
    except ValueError:
        raise TranscriptionGenerationError("Invalid upstream job identifier") from None
    request = Request(
        _api_url(f"jobs/{job_id}"),
        headers={"Authorization": f"Bearer {settings.ARCHIVE_TRANSCRIPTION_API_KEY}"},
    )
    payload = _request_json(
        request=request,
        deadline=deadline,
        error_prefix="Batch transcription job status request failed",
    )
    # Check identity first: another job's result must not decide this job's fate.
    try:
        polled_id = wire_id(payload.get("id"))
    except ValueError:
        raise TranscriptionGenerationError("Invalid upstream job envelope") from None
    if polled_id != job_id:
        raise TranscriptionGenerationError("Upstream poll job identity mismatch")
    return _parse_batch_transcription_job_update(payload)


def _parse_batch_transcription_job_update(
    payload: dict[str, object],
) -> BatchTranscriptionJobUpdate:
    try:
        job_id = wire_id(payload.get("id"))
        state = wire_state(payload.get("state"))
    except ValueError:
        raise TranscriptionGenerationError("Invalid upstream job envelope") from None

    if state == "succeeded":
        # A succeeded job keeps its result, so a malformed one never becomes usable.
        result = payload.get("result")
        if not isinstance(result, dict):
            raise TranscriptionJobFailed("Batch transcription job result was missing")
        text = result.get("text")
        if not isinstance(text, str) or not text.strip():
            raise TranscriptionJobFailed("Batch transcription job did not return transcript text")
        artifacts = result.get("artifacts")
        json_artifact_path = ""
        # Explicit nulls mean "no artifact", as for older services; only a
        # present value of the wrong type is a malformed envelope.
        if artifacts is not None and not isinstance(artifacts, dict):
            raise TranscriptionJobFailed("Invalid JSON segment artifact container")
        if isinstance(artifacts, dict) and artifacts.get("json") is not None:
            try:
                json_artifact_path = artifact_path(artifacts["json"])
            except ValueError:
                raise TranscriptionJobFailed("Invalid JSON segment artifact path") from None
        metadata = result.get("metadata")
        media_duration_seconds = None
        if isinstance(metadata, dict) and "media_duration_seconds" in metadata:
            # Voxhelm's separate duration_seconds is derived from segment ends.
            media_duration_seconds = _seconds(metadata["media_duration_seconds"])
            if media_duration_seconds is None:
                raise TranscriptionJobFailed(
                    "Batch transcription result has invalid measured duration"
                )
        return BatchTranscriptionJobUpdate(
            job_id=job_id,
            state=state,
            transcript=text.strip(),
            json_artifact_path=json_artifact_path,
            media_duration_seconds=media_duration_seconds,
        )

    if state == "failed":
        return BatchTranscriptionJobUpdate(
            job_id=job_id,
            state=state,
            error_message="Batch transcription job failed",
        )

    return BatchTranscriptionJobUpdate(
        job_id=job_id, state=state, started_at=_aware_datetime(payload.get("started_at"))
    )


def _aware_datetime(value: object) -> datetime | None:
    try:
        parsed = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed if parsed is not None and timezone.is_aware(parsed) else None


def check_batch_transcript_coverage(
    *, completed: BatchTranscriptionJobUpdate, deadline: float
) -> None:
    """Reject a batch transcript whose segments leave a long stretch of audio uncovered.

    whisper.cpp splits long audio across processors and ignores a failing worker thread:
    the job still succeeds, but whole parts of the audio are missing from the text.
    """
    max_gap_seconds = transcription_max_gap_seconds(settings.ARCHIVE_TRANSCRIPTION_MAX_GAP_SECONDS)
    if max_gap_seconds <= 0:
        return
    if not completed.json_artifact_path:
        raise TranscriptionJobFailed(
            f"Batch transcription job {completed.job_id} is missing its JSON segment artifact; "
            "retry with a service that provides segment evidence, or explicitly disable "
            "coverage checking with ARCHIVE_TRANSCRIPTION_MAX_GAP_SECONDS<=0"
        )

    request = Request(
        _api_url(completed.json_artifact_path),
        headers={"Authorization": f"Bearer {settings.ARCHIVE_TRANSCRIPTION_API_KEY}"},
    )
    payload = _request_json(
        request=request,
        deadline=deadline,
        error_prefix="Batch transcription segment download failed",
        # A finished job's artifact does not change; only transport errors may pass.
        invalid_payload_error=TranscriptionJobFailed,
    )
    artifact_text = payload.get("text")
    normalized = normalize_transcript(artifact_text) if isinstance(artifact_text, str) else ""
    if not normalized or normalized != normalize_transcript(completed.transcript):
        raise TranscriptionJobFailed("Batch transcription artifact text does not match its result")
    # Verbose JSON need not carry an ID, but supplied job identity must agree.
    for key in ("job_id", "id"):
        if key not in payload:
            continue
        try:
            artifact_job_id = wire_id(payload[key])
        except ValueError:
            raise TranscriptionJobFailed(
                "Batch transcription artifact job identity is invalid"
            ) from None
        if artifact_job_id != completed.job_id:
            raise TranscriptionJobFailed("Batch transcription artifact job identity does not match")
    try:
        gaps = find_transcript_gaps(
            payload.get("segments"),
            max_gap_seconds=max_gap_seconds,
            media_duration_seconds=completed.media_duration_seconds,
        )
    except TranscriptionGenerationError as exc:
        raise TranscriptionJobFailed(f"Batch transcription evidence: {exc}") from None
    if not gaps:
        return
    start, end = max(gaps, key=lambda gap: gap[1] - gap[0])
    raise TranscriptionJobFailed(
        f"Batch transcription job {completed.job_id} is incomplete: {len(gaps)} stretch(es) "
        f"of audio longer than {max_gap_seconds:g} s have no transcript, the longest from "
        f"{_format_seconds(start)} to {_format_seconds(end)}"
    )


def find_transcript_gaps(
    segments: object,
    *,
    max_gap_seconds: float,
    media_duration_seconds: float | None = None,
) -> list[tuple[float, float]]:
    """Return ``(start, end)`` stretches longer than ``max_gap_seconds`` without a segment.

    Reject malformed evidence and measure coverage from the union of positive spans.
    An admitted media duration also bounds the trailing gap.
    """
    max_gap_seconds = transcription_max_gap_seconds(max_gap_seconds)
    if max_gap_seconds <= 0:
        return []
    if not isinstance(segments, list) or not segments:
        raise TranscriptionGenerationError("Batch transcription segment list was unreadable")
    intervals: list[tuple[float, float]] = []
    for segment in segments:
        if not isinstance(segment, dict):
            raise TranscriptionGenerationError("Batch transcription segment was unreadable")
        start, end = _seconds(segment.get("start")), _seconds(segment.get("end"))
        if start is None or end is None or start > end:
            raise TranscriptionGenerationError("Batch transcription segment times were invalid")
        if start < end:
            intervals.append((start, end))
    if not intervals:
        raise TranscriptionGenerationError("Batch transcription segments lacked a positive span")

    intervals.sort()
    gaps: list[tuple[float, float]] = []
    covered_until = 0.0
    for start, end in intervals:
        if start - covered_until > max_gap_seconds:
            gaps.append((covered_until, start))
        covered_until = max(covered_until, end)
    if (
        media_duration_seconds is not None
        and media_duration_seconds - covered_until > max_gap_seconds
    ):
        gaps.append((covered_until, media_duration_seconds))
    return gaps


def _seconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _format_seconds(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"


def normalize_transcript(value: str) -> str:
    cleaned_lines: list[str] = []
    saw_blank = False
    for raw_line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        normalized = re.sub(r"[ \t]+", " ", raw_line).strip()
        if not normalized:
            if cleaned_lines and not saw_blank:
                cleaned_lines.append("")
            saw_blank = True
            continue
        cleaned_lines.append(normalized)
        saw_blank = False
    return "\n".join(cleaned_lines).strip()


def _request_json(
    request: Request,
    *,
    deadline: float,
    error_prefix: str,
    invalid_payload_error: type[TranscriptionGenerationError] = TranscriptionGenerationError,
    max_request_bytes: int | None = None,
) -> dict[str, object]:
    try:
        budget = remaining_time(deadline)
        exchange = (
            urlopen(request, timeout=budget)
            if max_request_bytes is None
            else urlopen(request, timeout=budget, max_request_bytes=max_request_bytes)
        )
        with exchange as response:
            payload = decode_api_json(read_api_response(response))
    except OSError as exc:
        raise TranscriptionGenerationError(f"{error_prefix}: {safe_api_error(exc)}") from None
    except InvalidAPIJSON:
        raise invalid_payload_error(f"{error_prefix}: invalid JSON response") from None

    remaining_time(deadline)
    if not isinstance(payload, dict):
        raise invalid_payload_error(f"{error_prefix}: response was not an object")
    return payload


def _api_url(path: str) -> str:
    try:
        return api_url(settings.ARCHIVE_TRANSCRIPTION_API_BASE, path)
    except OSError as exc:
        raise TranscriptionGenerationError(safe_api_error(exc)) from None
