"""Behaviour of the site's own CSS and JavaScript."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / "src/archive/static/archive"

SUBMIT_TWICE = """
const listeners = [];
const form = {addEventListener: (type, listener) => listeners.push([type, listener])};
globalThis.document = {
    querySelectorAll: (selector) => (selector === 'form[method="post"]' ? [form] : []),
};
require(process.argv[1]);
const sent = [100, 250, 1900, 2200].map((timeStamp) => {
    let prevented = false;
    for (const [type, listener] of listeners) {
        if (type === "submit") listener({timeStamp, preventDefault: () => { prevented = true; }});
    }
    return !prevented;
});
console.log(JSON.stringify(sent));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run base.js")
def test_double_click_submits_a_form_once_and_a_later_click_again() -> None:
    result = subprocess.run(
        ["node", "-e", SUBMIT_TWICE, str(ASSETS / "base.js")],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    assert json.loads(result.stdout) == [True, False, False, True]


@pytest.mark.parametrize("box", [".hero", ".card", ".detail", ".form-card", ".empty"])
def test_long_words_wrap_in_every_content_box(box: str) -> None:
    css = (ASSETS / "base.css").read_text()

    wrapping = [
        selectors
        for selectors, rules in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if "overflow-wrap: anywhere" in rules
    ]

    assert any(box in re.split(r"[\s,]+", selectors) for selectors in wrapping)
