"""Reading one public web page as plain text.

No browser and no sign-in: a plain download, and Trafilatura picks out the main
text. A site that refuses is left alone.

Only links Andy was given are opened (:func:`known`): from the user's messages, a
search, the news or a page just read. A page could otherwise talk the model into
putting the user's details in an address and opening it. Links in email are never
known, since opening one can unsubscribe, sign in or confirm something.
"""

from __future__ import annotations

import html
import json
import logging
import re
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterable

from .news import FeedError, check_public_url, public_opener

logger = logging.getLogger("gp_agent.page")

PAGES_PER_TURN = 3
MAX_PAGE_BYTES = 3_000_000
MAX_CHARS = 15_000
MAX_PAGE_LINKS = 15
MIN_CHARS = 200  # less than this is a menu or a "turn on JavaScript" notice
MIN_PREVIEW_CHARS = 40
TIMEOUT_SECONDS = 10
KEPT_LINKS = 100  # remembered between messages, so "open the second one" works
_URL_RE = re.compile(r"https?://[^\s<>\"'\\]+")
_LOGIN_RE = re.compile(r"/(login|signin|sign-in)\b", re.IGNORECASE)
_DATA_RE = re.compile(rb"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.DOTALL | re.IGNORECASE)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\[\]]*)\]\(([^()\s]*(?:\([^()\s]*\)[^()\s]*)*)\)")


class PageError(Exception):
    """A page that could not be read, safe to show the model."""


@dataclass(frozen=True)
class Page:
    url: str
    title: str
    text: str
    links: list[tuple[str, str]] = field(default_factory=list)  # (words, address)


def _same(url: str) -> str:
    """The address without what doesn't change the page or copies badly."""
    return urllib.parse.urldefrag(url.strip().rstrip(".,;:!?*_")).url.rstrip("/")


def links_in(text: str) -> list[str]:
    return [url[:-1] if url.endswith(")") and "(" not in url else url for url in _URL_RE.findall(text)]


def note_links(state: Any, user_id: str, links: Iterable[str]) -> None:
    """Remember links Andy was shown, newest first."""
    if state is None:
        return
    try:
        old = state.get_daily("links", user_id).get("links", [])
        state.put_daily("links", user_id, {"links": list(dict.fromkeys([*links, *old]))[:KEPT_LINKS]})
    except Exception:  # noqa: BLE001 - the links still work in this turn
        logger.warning("Could not save links", exc_info=True)


def known(url: str, given: Iterable[str], state: Any, user_id: str) -> str:
    """The given link that ``url`` names, or ``""``."""
    wanted = _same(url)
    links = list(given)
    if state is not None and wanted not in map(_same, links):
        links += state.get_daily("links", user_id).get("links", [])
        links += state.get_daily("news", user_id).get("mentioned", {})  # sent in the digests
    return next((link for link in links if _same(link) == wanted), "")


def _download(url: str) -> tuple[str, bytes]:
    host = urllib.parse.urlsplit(url).hostname
    try:
        check_public_url(url)
        with public_opener("page reader").open(url, timeout=TIMEOUT_SECONDS) as response:
            kind = response.headers.get_content_type()
            if kind not in ("text/html", "application/xhtml+xml", "text/plain"):
                raise PageError(f"That link is a file ({kind}), not a web page.")
            return response.geturl(), response.read(MAX_PAGE_BYTES)
    except FeedError as exc:
        raise PageError(str(exc)) from None
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 402, 403, 429, 451):
            raise PageError(f"{host} doesn't let automated readers in.") from None
        raise PageError(f"{host} answered with error {exc.code}.") from None
    except (OSError, ValueError) as exc:
        raise PageError(f"{host} didn't respond properly ({type(exc).__name__}).") from None


def read(url: str) -> Page:
    """Raises :class:`PageError`."""
    final, data = _download(url)
    if _LOGIN_RE.search(urllib.parse.urlsplit(final).path) and _same(final) != _same(url):
        raise PageError(f"{urllib.parse.urlsplit(final).hostname} only shows that page to people who sign in.")
    return extract(final, data)


def facts(data: bytes) -> list[str]:
    """Ingredients and prices from the page's schema.org data: the main text
    often lacks them, without a sign that anything is missing."""
    found: list[str] = []

    def visit(node: Any, name: str = "") -> None:
        if isinstance(node, list):
            for item in node:
                visit(item, name)
        elif isinstance(node, dict):
            name = node["name"] if isinstance(node.get("name"), str) else name
            if isinstance(node.get("recipeIngredient"), list):
                found.append("Ingredients: " + "; ".join(str(i) for i in node["recipeIngredient"]))
            price = node.get("price") or node.get("lowPrice")
            if isinstance(price, (str, int, float)) and node.get("priceCurrency"):
                found.append(f"Price: {price} {node['priceCurrency']}" + (f" ({name})" if name else ""))
            for value in node.values():
                visit(value, name)

    for block in _DATA_RE.findall(data):
        try:
            visit(json.loads(block.decode("utf-8", "replace"), strict=False))
        except (ValueError, RecursionError):
            continue
    return [" ".join(html.unescape(f).split())[:2000] for f in dict.fromkeys(found)][:5]


def extract(url: str, data: bytes) -> Page:
    import trafilatura

    text = trafilatura.extract(data, url=url, include_links=True, include_tables=True, favor_recall=True) or ""
    links: dict[str, str] = {}

    def unlink(match: re.Match[str]) -> str:
        words, target = match.groups()
        target = urllib.parse.urljoin(url, html.unescape(target))
        if len(words) > 3 and target.startswith(("http://", "https://")) and _same(target) != _same(url):
            links.setdefault(target, " ".join(words.split())[:100])
        return words

    text = "\n".join([*facts(data), _MARKDOWN_LINK_RE.sub(unlink, text).strip()])
    metadata = trafilatura.extract_metadata(data)
    if len(text) < MIN_CHARS:
        # Social media: a public post still has the preview that apps show for a link.
        preview = " ".join(((metadata.description if metadata else "") or "").split())
        if len(preview) < MIN_PREVIEW_CHARS:
            raise PageError("That page has no readable text without a full browser.")
        text = f"[Only this short preview is readable, not the whole page.]\n{preview[:MAX_CHARS]}\n{text.strip()}"
    title = " ".join(((metadata.title if metadata else "") or "").split())[:200]
    return Page(url, title, text, [(words, link) for link, words in links.items() if len(link) <= 500][:MAX_PAGE_LINKS])


def format_page(page: Page) -> str:
    cut = "\n[The page goes on; only its beginning is shown.]" if len(page.text) > MAX_CHARS else ""
    listing = "\n".join(f"- {words}: {link}" for words, link in page.links)
    return (f"{page.title}\n{page.url}\n\n{page.text[:MAX_CHARS]}{cut}"
            + (f"\n\nLinks on the page:\n{listing}" if listing else ""))
