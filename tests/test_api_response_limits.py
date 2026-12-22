import io
from email.message import Message
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from archive import (
    article_audio,
    summaries,
    transcription_api,
    transcription_sources,
)
from archive.api_responses import (
    MAX_API_JSON_DEPTH,
    MAX_API_RESPONSE_BYTES,
    InvalidAPIJSON,
    decode_api_json,
)


def test_decode_api_json_accepts_finite_exponents_near_float_limit():
    assert decode_api_json(b'{"numbers":[1.79e308,-1.79e308]}') == {
        "numbers": [1.79e308, -1.79e308]
    }


@pytest.mark.parametrize("payload", [b'{"numbers":[1e309]}', '{"numbers":[-1e309]}'])
def test_decode_api_json_rejects_overflowed_exponents(payload):
    with pytest.raises(InvalidAPIJSON, match="^Invalid upstream JSON$"):
        decode_api_json(payload)


def _nested(depth):
    return '{"a":' + "[" * (depth - 1) + "0" + "]" * (depth - 1) + "}"


def test_decode_api_json_accepts_nesting_up_to_the_limit():
    value = decode_api_json(_nested(MAX_API_JSON_DEPTH))
    for _ in range(MAX_API_JSON_DEPTH - 1):
        value = value["a"] if isinstance(value, dict) else value[0]
    assert value == [0]


@pytest.mark.parametrize("depth", [MAX_API_JSON_DEPTH + 1, 100_000])
def test_decode_api_json_rejects_deeper_nesting_on_every_interpreter(depth):
    # CPython 3.14.11 and 3.15 decode 100,000 levels without a RecursionError.
    with pytest.raises(InvalidAPIJSON, match="^Invalid upstream JSON$"):
        decode_api_json(_nested(depth))


def test_decode_api_json_finds_deep_nesting_after_wide_siblings():
    deep = "[" * MAX_API_JSON_DEPTH + "0" + "]" * MAX_API_JSON_DEPTH
    payload = '{"flat":[' + ",".join(["1"] * 10_000) + '],"later":[{},[],' + deep + "]}"
    with pytest.raises(InvalidAPIJSON, match="^Invalid upstream JSON$"):
        decode_api_json(payload)
    assert decode_api_json('{"flat":[' + ",".join(["1"] * 10_000) + "]}")["flat"][-1] == 1


class Response(io.BytesIO):
    def __init__(self, payload):
        super().__init__(payload)
        self.sizes = []
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"

    def read(self, size=-1):
        self.sizes.append(size)
        return super().read(size)


CALLS = [
    (
        article_audio,
        article_audio.ArticleAudioGenerationError,
        lambda: article_audio._request_json(Request("https://api.example/"), 1, "Audio"),
    ),
    (
        transcription_api,
        transcription_sources.TranscriptionGenerationError,
        lambda: transcription_api._request_json(
            Request("https://api.example/"), deadline=monotonic() + 1, error_prefix="Transcript"
        ),
    ),
    (summaries, summaries.SummaryGenerationError, lambda: summaries._request_summary("prompt", 1)),
    (
        transcription_api,
        transcription_sources.TranscriptionGenerationError,
        lambda: transcription_api.request_transcription(
            transcription_sources.DownloadedMedia("test.mp3", "audio/mpeg", b"audio"),
            "prompt",
            deadline=monotonic() + 1,
        ),
    ),
]


@pytest.mark.parametrize("module,error,call", CALLS)
def test_success_body_limit(monkeypatch, module, error, call):
    response = Response(b" " * (MAX_API_RESPONSE_BYTES + 1))
    monkeypatch.setattr(module, "urlopen", lambda *args, **kwargs: response)
    with pytest.raises(error, match="exceeded the 8 MiB limit"):
        call()
    assert response.sizes == [MAX_API_RESPONSE_BYTES + 1]


@pytest.mark.parametrize("module,error,call", CALLS)
def test_error_body_is_not_read(monkeypatch, module, error, call):
    response = Response(b"synthetic diagnostic")
    failure = HTTPError("https://api.example/", 500, "failed", response.headers, response)

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(module, "urlopen", fail)
    with pytest.raises(error, match="HTTP 500") as caught:
        call()
    assert response.sizes == []
    assert response.closed
    assert "synthetic diagnostic" not in str(caught.value)


@pytest.mark.parametrize("module", [article_audio, transcription_api])
def test_normal_json_and_exact_limit(monkeypatch, module):
    response = Response(b"{}" + b" " * (MAX_API_RESPONSE_BYTES - 2))
    monkeypatch.setattr(module, "urlopen", lambda *args, **kwargs: response)
    budget = {"timeout": 1} if module is article_audio else {"deadline": monotonic() + 1}
    request = Request("https://api.example/")
    assert module._request_json(request, error_prefix="API", **budget) == {}
    assert response.sizes == [MAX_API_RESPONSE_BYTES + 1]


def test_audio_artifact_error_body_is_not_read(monkeypatch, settings):
    settings.ARCHIVE_ARTICLE_AUDIO_API_KEY = "test"
    response = Response(b"synthetic diagnostic")
    failure = HTTPError("https://api.example/", 500, "failed", response.headers, response)

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(article_audio, "urlopen", fail)
    from archive.models import Item

    item = Item(article_audio_artifact_path="/artifact")
    with pytest.raises(article_audio.ArticleAudioGenerationError, match="HTTP 500"):
        article_audio.store_generated_article_audio(item)
    assert response.sizes == []
    assert response.closed
