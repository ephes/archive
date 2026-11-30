"""Synthetic remote-script decoding and resource-bound regressions."""

import json
import sys

import pytest

from archive import metadata as module


def extract(*blobs):
    html = '<meta name="author" content="Independent author">' + "".join(
        f'<script type="application/ld+json">{blob}</script>' for blob in blobs
    )
    return module.extract_metadata_from_html(html=html, base_url="https://example.com/page")


@pytest.mark.parametrize("wrapper", ["array", "graph"])
@pytest.mark.parametrize("depth", [80, 1500])
def test_jsonld_deep_blob_does_not_hide_independent_metadata(wrapper, depth):
    blob = '{"headline":"Refused"}'
    for _ in range(depth):
        blob = f"[{blob}]" if wrapper == "array" else '{"@graph":' + blob + "}"
    result = extract(blob, '{"headline":"Valid"}')
    assert result.title == "Valid"
    assert result.author == "Independent author"


def test_jsonld_huge_integer_does_not_hide_independent_metadata():
    previous = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(4300)
        result = extract('{"number":' + "9" * 5000 + "}", '{"headline":"Valid"}')
    finally:
        sys.set_int_max_str_digits(previous)
    assert result.title == "Valid"


@pytest.mark.parametrize("error", [ValueError, RecursionError, OverflowError])
def test_jsonld_decoder_resource_errors_are_local_to_blob(monkeypatch, error):
    loads = json.loads

    def decode(blob, **kwargs):
        if blob == "refuse":
            raise error("synthetic decoder refusal")
        return loads(blob, **kwargs)

    monkeypatch.setattr(module.json, "loads", decode)
    assert extract("refuse", '{"headline":"Valid"}').title == "Valid"


def test_jsonld_node_limit_refuses_whole_blob():
    blob = json.dumps([{"headline": "Refused"}] + [None] * 10000)
    assert extract(blob, '{"headline":"Valid"}').title == "Valid"


def test_jsonld_page_budget_caps_extraction_and_keeps_html_fallback(monkeypatch):
    monkeypatch.setattr(module, "MAX_JSONLD_NODES", 6)
    extracted = []
    extract_record = module._extract_from_jsonld_record

    def count_record(record, base_url):
        extracted.append(record)
        return extract_record(record, base_url)

    monkeypatch.setattr(module, "_extract_from_jsonld_record", count_record)
    valid = '{"@graph":[{}]}'
    late = '{"headline":"Over budget"}'
    html = "<title>HTML fallback</title>" + "".join(
        f'<script type="application/ld+json">{blob}</script>'
        for blob in (valid, valid, *([late] * 20))
    )
    result = module.extract_metadata_from_html(html=html, base_url="https://example.com/page")
    assert extracted == [{"@graph": [{}]}, {}, {"@graph": [{}]}, {}]
    assert result.title == "HTML fallback"


def test_jsonld_blob_exceeding_remaining_budget_does_not_hide_later_blob(monkeypatch):
    monkeypatch.setattr(module, "MAX_JSONLD_NODES", 4)
    result = extract('{"publisher":"First"}', '[{"headline":"Too large"}]', '{"headline":"Fits"}')
    assert result.source == "First"
    assert result.title == "Fits"


def test_jsonld_depth_bound_includes_nonrecord_fields():
    nested = "[" * 80 + '"author"' + "]" * 80
    assert (
        extract('{"headline":"Refused","author":' + nested + "}", '{"headline":"Valid"}').title
        == "Valid"
    )


def test_jsonld_walk_preserves_preorder_and_exact_bounds(monkeypatch):
    monkeypatch.setattr(module, "MAX_JSONLD_DEPTH", 3)
    blob = '[{"@graph":[{}]},{}]'
    assert module._admit_jsonld_blob(blob, 5) == ([{"@graph": [{}]}, {}, {}], 0)
    assert module._admit_jsonld_blob(blob, 4) == ([], 4)
    monkeypatch.setattr(module, "MAX_JSONLD_DEPTH", 1)
    assert module._admit_jsonld_blob(blob, 5) == ([], 5)


@pytest.mark.parametrize(
    "encoded,expected",
    [
        (
            r'"https:\/\/cdn.example.com\/a.mp3?x=1\u0026y=2"',
            "https://cdn.example.com/a.mp3?x=1&y=2",
        ),
        (r'"//cdn.example.com/a.mp3?q=\"quoted\""', 'https://cdn.example.com/a.mp3?q="quoted"'),
        (r'"https://cdn.example.com/a.mp3?q=\\u0026"', r"https://cdn.example.com/a.mp3?q=\u0026"),
        (r'"https://cdn.example.com/\q.mp3"', ""),
        ('"https://cdn.example.com/a\n.mp3"', ""),
        (r'"https://cdn.example.com/a\ud800.mp3"', ""),
        (r'"https://cdn.example.com/a\udfff.mp3"', ""),
        (r'"https://cdn.example.com/a\ud83d\ude00.mp3"', "https://cdn.example.com/a😀.mp3"),
        (r'"javascript:alert(1)"', ""),
        (r'"https://cdn.example.com/unterminated', ""),
    ],
)
def test_ard_audio_json_strings_are_decoded_once(encoded, expected):
    blob = '{"mediaResource":{"audioURL":' + encoded + "}}"
    result = module.extract_metadata_from_html(
        html=f"<script>{blob}</script>", base_url="https://example.com/page"
    )
    assert [candidate.url for candidate in result.media_candidates] == (
        [expected] if expected else []
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("member", ["@type", "url", "author", "nested", "escaped"])
def test_jsonld_duplicate_members_refuse_only_ambiguous_blob(member, reverse):
    first, second = (
        ('"VideoObject"', '"AudioObject"')
        if member == "@type"
        else ('"https://example.test/one"', '"https://example.test/two"')
    )
    if reverse:
        first, second = second, first
    key = "url" if member in {"nested", "escaped"} else member
    second_key = r"\u0075rl" if member == "escaped" else key
    duplicate = f'"{key}":{first},"{second_key}":{second}'
    if member == "nested":
        duplicate = '"unknown":[{' + duplicate + "}]"
    result = extract('{"headline":"Refused",' + duplicate + "}", '{"headline":"Valid"}')
    assert result.title == "Valid"
    assert result.author == "Independent author"
    assert result.kind_hint == result.media_url == result.audio_url == ""
