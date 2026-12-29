"""Tiny WSGI app for the gunicorn worker-model test: one slow stream, one fast route."""

import os
import time
from pathlib import Path

SLOW_CHUNK_DELAY_S = 0.1
SLOW_CHUNKS_AT_MOST = 300
CHUNK = b"x" * 1024
LAST_CHUNK = b"complete"


BIG_CHUNK = b"y" * (64 * 1024)
BIG_CHUNKS = 640  # 40 MiB, far more than socket buffers hold


def _app(environ, start_response):
    if environ.get("PATH_INFO") == "/big":
        start_response(
            "200 OK",
            [
                ("Content-Type", "application/octet-stream"),
                ("Content-Length", str(BIG_CHUNKS * len(BIG_CHUNK))),
            ],
        )
        return (BIG_CHUNK for _ in range(BIG_CHUNKS))
    if environ.get("PATH_INFO") == "/slow":
        # Streams until the test creates the release file.
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        control = Path(os.environ["PROBE_CONTROL_DIR"])

        def body():
            (control / "started").touch()
            for _ in range(SLOW_CHUNKS_AT_MOST):
                yield CHUNK
                if (control / "release").exists():
                    break
                time.sleep(SLOW_CHUNK_DELAY_S)
            yield LAST_CHUNK

        return body()
    start_response("200 OK", [("Content-Type", "text/plain"), ("Content-Length", "2")])
    return [b"ok"]


if os.environ.get("PROBE_SEND_TIMEOUT_S"):
    from config.client_timeouts import with_client_send_timeout

    app = with_client_send_timeout(_app, float(os.environ["PROBE_SEND_TIMEOUT_S"]))
else:
    app = _app
