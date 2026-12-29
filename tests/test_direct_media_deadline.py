from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from email.message import Message
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request

import pytest
from django.core.files.storage import storages
from growing_budget import under_growing_budget

from archive import direct_media_download, media_archival, metadata, remote_fetch
from archive.media_archival import MediaArchivalError, archive_item_audio
from archive.media_storage import iter_archive_media_object_names
from archive.models import Item, ItemKind

# A slow answer takes nine budgets and a redirect chain more than two, but each single step
# stays well within one budget.
SLOW_STEPS = 90
REDIRECTS = 5


@pytest.fixture
def pace():
    """The slow answers' rhythm and what the server saw of them.

    ``requests``: paths asked for; ``steps``: slow steps begun; ``finished``: slow answers
    that reached their end.
    """

    def start(budget):
        pace.budget = budget
        pace.requests.clear()
        pace.steps.clear()

    def assert_cut_off():
        assert not pace.finished, "the download was not cut off at the deadline"
        # A busy machine only lowers the number of steps, ten per budget.
        assert len(pace.steps) < 30, "the download went on long after the deadline"
        assert len(pace.requests) == len(set(pace.requests)), "the download started again"

    pace = SimpleNamespace(
        budget=1.0,
        requests=[],
        steps=[],
        finished=[],
        start=start,
        assert_cut_off=assert_cut_off,
    )
    return pace


@pytest.fixture
def media_server(monkeypatch, pace):
    # The test server listens on loopback, which the fetch guard refuses by default.
    monkeypatch.setenv("ARCHIVE_FETCH_PRIVATE_HOSTS", "127.0.0.1")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _trickle(self, piece):
            for _ in range(SLOW_STEPS):
                self.wfile.write(piece)
                self.wfile.flush()
                pace.steps.append(self.path)
                time.sleep(pace.budget * 0.1)

        def do_GET(self):
            pace.requests.append(self.path)
            try:
                if self.path.startswith("/missing"):
                    self.send_error(404)
                    return
                if self.path.startswith("/redirect"):
                    pace.steps.append(self.path)
                    time.sleep(pace.budget * 0.4)
                    if len(self.path) >= len("/redirect.mp3" + "?hop" * REDIRECTS):
                        pace.finished.append(self.path)
                        self.send_error(404)
                        return
                    self.send_response(302)
                    self.send_header("Location", self.path + "?hop")
                    self.end_headers()
                    return
                if self.path.startswith("/headers"):
                    self.wfile.write(b"HTTP/1.0 200 OK\r\n")
                    self._trickle(b"X-Test: trickle\r\n")
                    self.wfile.write(b"Content-Type: audio/mpeg\r\n\r\n")
                    self.wfile.write(b"audio")
                    pace.finished.append(self.path)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.end_headers()
                if self.path.startswith("/fast"):
                    self.wfile.write(b"fast audio")
                else:
                    self._trickle(b"x")
                    pace.finished.append(self.path)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture(autouse=True)
def isolated_storage(settings, tmp_path):
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_media": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": str(tmp_path / "media")},
        },
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "path,kind",
    [
        ("/trickle.mp3", ItemKind.PODCAST_EPISODE),
        ("/trickle.mp4", ItemKind.VIDEO),
        ("/redirect.mp3", ItemKind.PODCAST_EPISODE),
        ("/headers.mp3", ItemKind.PODCAST_EPISODE),
    ],
)
def test_direct_download_has_total_deadline(media_server, pace, path, kind, monkeypatch, tmp_path):
    for module in ("media_archival", "remote_fetch"):
        monkeypatch.setattr(
            f"archive.{module}.TemporaryDirectory",
            partial(tempfile.TemporaryDirectory, dir=tmp_path),
        )
    item = Item.objects.create(original_url=media_server + path, kind=kind)

    def attempt(budget):
        pace.start(budget)
        with pytest.raises(MediaArchivalError, match="elapsed download budget"):
            archive_item_audio(item, timeout=budget)
        pace.assert_cut_off()

    under_growing_budget(attempt, reached=lambda: len(pace.steps) >= 2)
    assert not list(tmp_path.glob("archive-*"))
    assert not list(iter_archive_media_object_names())


@pytest.mark.django_db(transaction=True)
def test_fast_direct_download_is_archived(media_server):
    item = Item.objects.create(
        original_url=media_server + "/fast.mp3", kind=ItemKind.PODCAST_EPISODE
    )
    audio = archive_item_audio(item, timeout=30)
    with storages["archive_media"].open(audio.object_name) as source:
        assert source.read() == b"fast audio"


@pytest.mark.django_db(transaction=True)
def test_real_download_byte_limit_still_applies(media_server, settings):
    settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES = 3
    item = Item.objects.create(
        original_url=media_server + "/fast.mp3", kind=ItemKind.PODCAST_EPISODE
    )
    with pytest.raises(MediaArchivalError, match="3-byte archive limit"):
        archive_item_audio(item, timeout=30)
    assert not list(iter_archive_media_object_names())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("returncode,stdout", [(-9, ""), (1, "{}"), (0, "[]"), (0, "{}")])
def test_child_crash_reports_exit_code_and_diagnostic(monkeypatch, returncode, stdout):
    monkeypatch.setattr(
        "archive.remote_fetch.run_download",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr="traceback\nchild failed\n"
        ),
    )
    item = Item.objects.create(
        original_url="https://example.com/episode.mp3",
        kind=ItemKind.PODCAST_EPISODE,
    )
    with pytest.raises(MediaArchivalError, match=f"code {returncode}.*child failed"):
        archive_item_audio(item, timeout=30)
    assert not list(iter_archive_media_object_names())


@pytest.mark.django_db(transaction=True)
def test_http_failure_is_an_archival_error(media_server):
    item = Item.objects.create(
        original_url=media_server + "/missing.mp3",
        kind=ItemKind.PODCAST_EPISODE,
    )
    with pytest.raises(MediaArchivalError, match="HTTP Error 404"):
        archive_item_audio(item, timeout=30)
    assert not list(iter_archive_media_object_names())


@pytest.mark.django_db(transaction=True)
def test_direct_download_refuses_loopback_source_by_default(media_server, monkeypatch):
    monkeypatch.delenv("ARCHIVE_FETCH_PRIVATE_HOSTS")
    item = Item.objects.create(
        original_url=media_server + "/fast.mp3", kind=ItemKind.PODCAST_EPISODE
    )
    with pytest.raises(MediaArchivalError, match="non-public network address"):
        archive_item_audio(item, timeout=30)
    assert not list(iter_archive_media_object_names())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["/trickle.mp3", "/headers.mp3", "/redirect.mp3"])
def test_remote_transcription_source_obeys_pipeline_deadline(
    media_server, pace, path, monkeypatch, settings, tmp_path
):
    from archive.transcription_sources import TranscriptionGenerationError
    from archive.transcriptions import generate_item_transcript

    monkeypatch.setattr(
        "archive.remote_fetch.TemporaryDirectory",
        partial(tempfile.TemporaryDirectory, dir=tmp_path),
    )
    settings.ARCHIVE_TRANSCRIPTION_API_KEY = "synthetic"
    monkeypatch.setattr(
        "archive.transcriptions.request_transcription",
        lambda **kwargs: pytest.fail("a timed-out download must not reach transcription"),
    )
    item = Item.objects.create(
        original_url=media_server + "/page",
        audio_url=media_server + path,
        kind=ItemKind.PODCAST_EPISODE,
    )

    def attempt(budget):
        pace.start(budget)
        with pytest.raises(TranscriptionGenerationError, match="elapsed download budget"):
            generate_item_transcript(item, timeout=budget)
        pace.assert_cut_off()

    under_growing_budget(attempt, reached=lambda: len(pace.steps) >= 2)
    assert not list(tmp_path.glob("archive-*"))


@pytest.mark.django_db(transaction=True)
def test_remote_transcription_source_size_limit_uses_transcription_message(
    media_server, monkeypatch, settings
):
    from archive import transcription_sources
    from archive import transcriptions as tr

    monkeypatch.setattr(transcription_sources, "MAX_TRANSCRIPTION_BYTES", 3)
    settings.ARCHIVE_TRANSCRIPTION_API_KEY = "synthetic"
    item = Item.objects.create(
        original_url=media_server + "/page",
        audio_url=media_server + "/fast.mp3",
        kind=ItemKind.PODCAST_EPISODE,
    )
    with pytest.raises(
        transcription_sources.TranscriptionGenerationError, match="transcription limit"
    ):
        tr.generate_item_transcript(item, timeout=30)


@pytest.mark.django_db(transaction=True)
def test_fast_remote_transcription_source_is_loaded(media_server, monkeypatch, settings):
    from archive import transcriptions as tr

    settings.ARCHIVE_TRANSCRIPTION_API_KEY = "synthetic"
    seen = []
    monkeypatch.setattr(
        tr, "request_transcription", lambda **kwargs: seen.append(kwargs["media"]) or "words"
    )
    item = Item.objects.create(
        original_url=media_server + "/page",
        audio_url=media_server + "/fast.mp3",
        kind=ItemKind.PODCAST_EPISODE,
    )
    assert tr.generate_item_transcript(item, timeout=30) == "words"
    assert seen[0].payload == b"fast audio"
    assert seen[0].content_type == "audio/mpeg"


@pytest.mark.django_db(transaction=True)
def test_remote_transcription_failure_keeps_fixed_diagnostic(media_server, settings):
    from archive.transcription_sources import TranscriptionGenerationError
    from archive.transcriptions import generate_item_transcript

    settings.ARCHIVE_TRANSCRIPTION_API_KEY = "synthetic"
    item = Item.objects.create(
        original_url=media_server + "/page",
        audio_url=media_server + "/missing.mp3?signature=secret",
        kind=ItemKind.PODCAST_EPISODE,
    )
    with pytest.raises(TranscriptionGenerationError) as caught:
        generate_item_transcript(item, timeout=30)
    assert str(caught.value) == "Media download failed: HTTP 404"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("metadata_mode", [False, True], ids=["media", "metadata"])
@pytest.mark.parametrize("short_write", [False, True], ids=["complete", "short"])
def test_stage_write_must_persist_the_whole_chunk(
    monkeypatch, settings, metadata_mode, short_write
):
    url = "https://example.test/source"
    prefix = b"<head><title>Example</title></head>" if metadata_mode else b"audio"
    body = prefix + b"<body>Outside the metadata window</body>" if metadata_mode else prefix
    settings.ARCHIVE_MEDIA_ARCHIVE_MAX_BYTES = len(prefix)
    monkeypatch.setattr(metadata, "MAX_METADATA_BYTES", len(prefix))
    staged = []

    class Response(BytesIO):
        headers = Message()
        headers["Content-Type"] = "text/html" if metadata_mode else "audio/mpeg"
        headers["Content-Length"] = str(len(body))

        def getcode(self):
            return 200

        def geturl(self):
            return url

    @contextmanager
    def open_stage(path, mode):
        with path.open(mode) as output:
            yield SimpleNamespace(
                write=lambda chunk: output.write(chunk[:-1] if short_write else chunk)
            )

    def run_download(command, **kwargs):
        path = Path(json.loads(kwargs["input"])["path"])
        stdout = StringIO()
        with monkeypatch.context() as child:
            child.setattr(sys, "stdin", StringIO(kwargs["input"]))
            child.setattr(sys, "stdout", stdout)
            child.setattr(
                direct_media_download,
                "_load_safe_fetch",
                lambda: SimpleNamespace(open_public_url=lambda *args, **kwargs: Response(body)),
            )
            child.setattr(
                direct_media_download,
                "Path",
                lambda name: SimpleNamespace(open=lambda mode: open_stage(Path(name), mode)),
            )
            status = direct_media_download.main()
        staged.append((path, status, json.loads(stdout.getvalue()), path.read_bytes()))
        return subprocess.CompletedProcess(command, status, stdout.getvalue(), "")

    monkeypatch.setattr(remote_fetch, "run_download", run_download)
    monkeypatch.setattr(remote_fetch, "run_download", run_download)
    if metadata_mode:
        if short_write:
            with pytest.raises(
                remote_fetch.MetadataExtractionError, match="Short download stage write"
            ):
                metadata.extract_metadata_from_url(url)
        else:
            assert metadata.extract_metadata_from_url(url).title == "Example"
    else:
        item = Item.objects.create(original_url=url, audio_url=url, kind=ItemKind.PODCAST_EPISODE)
        if short_write:
            with pytest.raises(MediaArchivalError, match="Short download stage write"):
                archive_item_audio(item)
            assert not list(iter_archive_media_object_names())
        else:
            audio = archive_item_audio(item)
            with storages["archive_media"].open(audio.object_name) as source:
                assert source.read() == prefix

    [(path, status, receipt, written)] = staged
    assert not path.parent.exists()
    if short_write:
        assert status == 1
        assert receipt == {
            "error": "Short download stage write",
            "safe_error": "transport error (OSError)",
        }
        assert written == prefix[:-1]
    else:
        assert status == 0
        assert receipt["url"] == url
        assert written == prefix


def test_direct_media_response_close_failure_keeps_one_receipt_and_removes_stage(monkeypatch):
    script = """
import runpy, sys
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
main = runpy.run_path(sys.argv[1])['main']

class Response(BytesIO):
    headers = Message()
    headers['Content-Type'] = 'audio/mpeg'
    headers['Content-Length'] = '5'
    def getcode(self): return 200
    def geturl(self): return 'https://example.test/audio.mp3'
    def __exit__(self, *args):
        super().__exit__(*args)
        raise OSError('synthetic response close fault ' + 'x' * 10000)

main.__globals__['_load_safe_fetch'] = lambda: SimpleNamespace(
    open_public_url=lambda *args, **kwargs: Response(b'audio')
)
raise SystemExit(main())
"""
    staged = []

    def run(command, **kwargs):
        assert command[-1].endswith("direct_media_download.py")
        path = Path(json.loads(kwargs["input"])["path"])
        staged.append(path)
        result = subprocess.run([sys.executable, "-I", "-c", script, command[-1]], **kwargs)
        assert path.read_bytes() == b"audio"
        assert result.returncode == 1
        receipt = json.loads(result.stdout)
        assert receipt["safe_error"] == "transport error (OSError)"
        assert len(result.stdout) < 1024
        return result

    monkeypatch.setattr(remote_fetch, "run_download", run)
    with pytest.raises(
        MediaArchivalError, match="^Media download failed: synthetic response close"
    ):
        with media_archival.open_remote_media(
            Request("https://example.test/audio.mp3"), timeout=30, max_bytes=32
        ):
            pytest.fail("download published despite a failed response close")
    assert len(staged) == 1
    assert not staged[0].parent.exists()
