"""Reads posts on X through its public oEmbed service.

X answers a request for a post with an empty application page titled "X"; author and
text appear only in a browser. The oEmbed service names both without a login. Its
answer becomes a small page, so that metadata, summary and article audio read a post
like any other shared link.
"""

from __future__ import annotations

import html
import json
import re
from urllib.parse import urlencode, urlsplit

_POST_HOSTS = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
    }
)
_POST_PATH_RE = re.compile(r"/(?:i/web|[^/]+)/status/([0-9]{1,20})(?:/.*)?")
_OEMBED_URL = "https://publish.x.com/oembed"
_TEXT_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.DOTALL)
# Shortened addresses of links, pictures and quoted posts; they say nothing by themselves.
_SHORT_LINK_RE = re.compile(r'<a href="https://t\.co/[^>]*>[^<]*</a>')
_TAG_RE = re.compile(r"<[^>]*>")


def x_post_oembed_url(url: str) -> str:
    """The oEmbed address of the post that ``url`` links to, or ``""`` for other links."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return ""
    match = _POST_PATH_RE.fullmatch(parts.path)
    if parts.scheme.lower() not in {"http", "https"} or host not in _POST_HOSTS or not match:
        return ""
    # The service knows a post by its id alone, but not every form of its address.
    post_url = f"https://x.com/i/status/{match[1]}"
    return f"{_OEMBED_URL}?{urlencode({'url': post_url, 'omit_script': 1, 'dnt': 'true'})}"


def x_post_page(payload: bytes) -> bytes:
    """An HTML page with the author and text of an oEmbed answer.

    Raises ``ValueError`` if the answer does not describe a post. Posts of more than
    about 280 characters arrive shortened. A post without text of its own (a picture, or
    a link to a long article on X) is no article: there would be nothing to read aloud.
    """
    try:
        post = json.loads(payload)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    if not isinstance(post, dict):
        raise ValueError("not an object")
    name, author_url, embed = (post.get(key) for key in ("author_name", "author_url", "html"))
    text = _TEXT_RE.search(embed) if isinstance(embed, str) else None
    if not isinstance(name, str) or not name.strip() or text is None:
        raise ValueError("author or text missing")
    handle = author_url.rstrip("/").rpartition("/")[2] if isinstance(author_url, str) else ""
    title = f"{name} (@{handle}) on X" if handle else f"{name} on X"
    body = _SHORT_LINK_RE.sub("", text[1]).strip()
    meta = {"og:title": title, "og:site_name": "X (formerly Twitter)", "author": name}
    if html.unescape(_TAG_RE.sub("", body)).strip():
        meta["og:type"] = "article"
    tags = "".join(
        f'<meta property="{key}" content="{html.escape(value)}">' for key, value in meta.items()
    )
    page = f"<html><head>{tags}</head><body><p>{body}</p></body></html>"
    return page.encode("utf-8", errors="replace")
