"""The morning news digest: one section per topic the user follows.

A daily schedule (template.yaml) runs a cron turn with :data:`TASK_TYPE`. The
runtime fetches each topic's sites (RSS/Atom, or a news search), and the model
(no tools) groups the items into stories and says which topics each belongs to.
Code then builds the sections in topic order: a story appears once, in the first
(broadest) topic it fits, and later topics only point to it. The model also scores
each story's impact, which decides how many stories a topic gets that day. "Top"
means the highest impact, then covered by the most trusted newsrooms, then the
most outlets, then one the user prefers, then newest. The model writes each
section's paragraph.

Feed text is written by other people: it is wrapped as untrusted. Links and
article titles in the message come from the feeds, never from the model. Site
addresses come from chat, so only public addresses are ever fetched.
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import json
import logging
import re
import socket
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional

from .google import untrusted

logger = logging.getLogger("gp_agent.news")

TASK_TYPE = "news-digest"  # the hyphen keeps it apart from reminder labels
WINDOW_HOURS = 26
MAX_TOPICS = 10
MAX_SITES = 8  # per topic
PER_FEED = 20
BIG = 4  # impact (1 to 5) that makes a topic longer than usual
SECTION_QUIET = 3  # a topic with less real news is filled up to this with minor stories
SECTION_USUAL = 4  # summarized in a topic's paragraph
SECTION_MOST = 6  # the same, when that many are big
SECTION_ALSO = 4  # further stories, only named
DIGEST_MOST = 18  # summarized in the whole message
SECTION_LINKS = 3
SECTION_POINTERS = 2  # "already in World news"
MAX_TOLD = 40
MAX_FEED_BYTES = 3_000_000
FETCH_TIMEOUT_SECONDS = 8
MAX_NAME_CHARS = 40
MAX_FOCUS_CHARS = 200
KEEP_DAYS = 14  # how long sent links are remembered

# For topics without sites of their own: any subject, direct links to outlets.
SEARCH_URL = "https://www.bing.com/news/search?format=rss&setlang=en-us&qft=interval%3d%227%22&q="
# For sites that offer no feed. The links pass through Google News.
SITE_SEARCH_URL = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q=when:1d+site:"

# Checked or known to limit non-subscribers. Their articles still count and are
# summarized from the feed, but another outlet's link is used when there is one.
PAYWALLED = ("nytimes.com", "sfchronicle.com", "sfstandard.com", "theverge.com", "wsj.com", "ft.com",
             "economist.com", "bloomberg.com", "washingtonpost.com", "theatlantic.com", "wired.com",
             "newyorker.com", "latimes.com", "mercurynews.com", "bostonglobe.com", "theinformation.com")


# Newsrooms with their own reporters and corrections. Their coverage counts first
# and their article is linked first; other sites fill in what they don't cover.
TRUSTED = {
    "BBC": "bbc.co.uk bbc.com", "The Guardian": "theguardian.com", "New York Times": "nytimes.com",
    "Al Jazeera": "aljazeera.com", "NPR": "npr.org", "CBS News": "cbsnews.com", "PBS": "pbs.org",
    "Reuters": "reuters.com", "Associated Press": "apnews.com", "AP News": "apnews.com", "AFP": "afp.com",
    "Wall Street Journal": "wsj.com", "Washington Post": "washingtonpost.com", "Financial Times": "ft.com",
    "Bloomberg": "bloomberg.com", "The Economist": "economist.com", "ABC News": "abcnews.go.com",
    "NBC News": "nbcnews.com", "CNN": "cnn.com", "CNBC": "cnbc.com", "Politico": "politico.com",
    "Los Angeles Times": "latimes.com", "The Atlantic": "theatlantic.com", "ProPublica": "propublica.org",
    "The Times": "thetimes.com", "CBC": "cbc.ca", "Deutsche Welle": "dw.com", "France 24": "france24.com",
    "The Athletic": "theathletic.com", "ESPN": "espn.com", "Sky News": "news.sky.com",
    "Sky Sports": "skysports.com", "BBC Sport": "bbc.com", "Ars Technica": "arstechnica.com",
    "MIT Technology Review": "technologyreview.com", "Nature": "nature.com", "Science": "science.org",
    "San Francisco Chronicle": "sfchronicle.com", "KQED": "kqed.org", "Mercury News": "mercurynews.com",
    "Mission Local": "missionlocal.org", "SFGATE": "sfgate.com", "The San Francisco Standard": "sfstandard.com",
    "ABC7": "abc7news.com",
}
_TRUSTED_HOSTS = tuple(h for hosts in TRUSTED.values() for h in hosts.split())
_TRUSTED_NAMES = {n.lower().removeprefix("the ") for n in TRUSTED}


def new_topic(name: str, *sites: tuple[str, str], prefer: str = "") -> dict[str, Any]:
    """``search``: also find news on the topic by searching for its name."""
    return {"name": name, "focus": "", "search": not sites,
            "sites": [{"name": n, "url": u, "preferred": n == prefer} for n, u in sites]}


# Broadest first: the order decides where a story that fits several topics goes.
def default_topics() -> list[dict[str, Any]]:
    return [
        new_topic("World news",
                  ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"),
                  ("The Guardian", "https://www.theguardian.com/world/rss"),
                  ("New York Times", "https://rss.nytimes.com/services/xml/rss/nyt/World.xml"),
                  ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
                  ("NPR", "https://feeds.npr.org/1004/rss.xml"), prefer="BBC"),
        new_topic("US news",
                  ("NPR", "https://feeds.npr.org/1003/rss.xml"),
                  ("New York Times", "https://rss.nytimes.com/services/xml/rss/nyt/US.xml"),
                  ("The Guardian", "https://www.theguardian.com/us-news/rss"),
                  ("CBS News", "https://www.cbsnews.com/latest/rss/us")),
        new_topic("Technology news",
                  ("BBC", "https://feeds.bbci.co.uk/news/technology/rss.xml"),
                  ("The Guardian", "https://www.theguardian.com/technology/rss"),
                  ("New York Times", "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml"),
                  ("Wall Street Journal", "https://feeds.content.dowjones.io/public/rss/RSSWSJD"),
                  ("NPR", "https://feeds.npr.org/1019/rss.xml"),
                  ("MIT Technology Review", "https://www.technologyreview.com/feed/"),
                  ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index")),
        new_topic("San Francisco Bay Area news",
                  ("San Francisco Chronicle", SITE_SEARCH_URL + "sfchronicle.com"),
                  ("KQED", "https://ww2.kqed.org/news/feed"),
                  ("SFGATE", "https://www.sfgate.com/bayarea/feed/Bay-Area-News-429.php"),
                  ("The San Francisco Standard", "https://sfstandard.com/feed"),
                  ("Mission Local", "https://missionlocal.org/feed/"),
                  ("ABC7", "https://abc7news.com/feed/"), prefer="San Francisco Chronicle"),
    ]


class FeedError(Exception):
    """A feed that could not be read, safe to show the model."""


# ---------------------------------------------------------------------------
# Settings (user-settings table: kept, unlike the short-lived state table)
# ---------------------------------------------------------------------------
@dataclass
class NewsSettings:
    enabled: bool = True
    recap_day: str = "sunday"  # the digest is a week in review that day; "" = never
    topics: list[dict[str, Any]] = field(default_factory=default_topics)

    def find(self, name: str) -> Optional[dict[str, Any]]:
        """The topic called ``name`` (or the only one whose name contains it)."""
        wanted = name.strip().lower()
        exact = [t for t in self.topics if t["name"].lower() == wanted]
        near = [t for t in self.topics if wanted and wanted in t["name"].lower()]
        return (exact or (near if len(near) == 1 else [None]))[0]


def find_site(topic: dict[str, Any], value: str) -> Optional[dict[str, Any]]:
    """The topic's site meant by a name ("New York Times") or address ("nytimes.com")."""
    def squash(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    value = value.strip().lower()
    host = (urllib.parse.urlsplit(value if "://" in value else f"https://{value}").hostname or "").removeprefix("www.")
    is_address = "." in host and " " not in value
    names = [squash(value)] + ([squash(host.split(".")[0])] if is_address else [])
    exact = [s for s in topic["sites"] if squash(s["name"]) in names]
    near = [s for s in topic["sites"]
            if any(n and n in squash(s["name"]) for n in names) or (is_address and host in s["url"])]
    return exact[0] if len(exact) == 1 else near[0] if len(near) == 1 else None


class NewsStore:
    """Each user's :class:`NewsSettings`, as JSON in one attribute."""

    def __init__(self, table: Any) -> None:
        self._table = table  # boto3 DynamoDB Table resource

    @classmethod
    def from_env(cls) -> Optional["NewsStore"]:
        import os

        name = os.environ.get("USER_SETTINGS_TABLE")
        if not name:
            return None
        import boto3

        return cls(boto3.resource("dynamodb").Table(name))

    def get(self, user_id: str) -> NewsSettings:
        """Errors propagate: defaults must never overwrite the user's choices."""
        item = self._table.get_item(Key={"user_id": user_id}, ConsistentRead=True).get("Item") or {}
        return NewsSettings(**json.loads(item["news"])) if item.get("news") else NewsSettings()

    def put(self, user_id: str, settings: NewsSettings) -> None:
        self._table.update_item(
            Key={"user_id": user_id}, UpdateExpression="SET news = :n",
            ExpressionAttributeValues={":n": json.dumps(asdict(settings))})


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Item:
    source: str
    title: str
    link: str
    summary: str
    published: Optional[datetime]
    topic: str = ""
    preferred: bool = False
    paywalled: bool = False
    trusted: bool = False


def check_public_url(url: str) -> None:
    """Refuse anything but http(s) to a public address (no metadata service)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FeedError("That isn't a web address.")
    try:
        found = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError):
        raise FeedError(f"{parts.hostname} could not be found.") from None
    if not all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found):
        raise FeedError("That address isn't on the public internet.")


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_peer(connection: http.client.HTTPConnection) -> None:
    """A name can point somewhere else by the time it is used, so look again."""
    if not ipaddress.ip_address(connection.sock.getpeername()[0].split("%")[0]).is_global:
        connection.close()
        raise FeedError("That address isn't on the public internet.")


class _PublicHTTP(http.client.HTTPConnection):
    def connect(self) -> None:
        super().connect()
        _check_peer(self)


class _PublicHTTPS(http.client.HTTPSConnection):
    def connect(self) -> None:
        super().connect()
        _check_peer(self)


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):  # noqa: ANN001
        return self.do_open(_PublicHTTP, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):  # noqa: ANN001
        return self.do_open(_PublicHTTPS, req)


def public_opener(name: str) -> urllib.request.OpenerDirector:
    """Opens public addresses only, redirects included. ``name`` tells sites who asks."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _PublicRedirects(),
                                         _PublicHTTPHandler(), _PublicHTTPSHandler())
    opener.addheaders = [("User-Agent", f"Mozilla/5.0 (compatible; {name})")]
    return opener


def _download(url: str) -> bytes:
    check_public_url(url)
    try:
        with public_opener("feed reader").open(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
            data = response.read(MAX_FEED_BYTES + 1)
    except FeedError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FeedError(f"The site didn't respond properly ({type(exc).__name__}).") from None
    if len(data) > MAX_FEED_BYTES:
        raise FeedError("That page is too large.")
    return data


def _plain(text: Optional[str], limit: int) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    return " ".join(html.unescape(text).split())[:limit]


def _date(value: str) -> Optional[datetime]:
    value = value.strip()
    try:
        when = parsedate_to_datetime(value) if "," in value else datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _clean_link(link: str) -> str:
    parts = urllib.parse.urlsplit(link.strip())
    if parts.hostname == "www.bing.com" and parts.path == "/news/apiclick.aspx":
        # The search feed wraps the article's own address.
        parts = urllib.parse.urlsplit(dict(urllib.parse.parse_qsl(parts.query)).get("url", ""))
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and not k.lower().startswith("at_")]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), ""))


SEARCH_SOURCE = "News search"


def parse_feed(data: bytes, source: str = "") -> tuple[str, list[Item]]:
    """``(feed title, items)`` from RSS 2.0, RSS 1.0 or Atom."""
    if b"<!ENTITY" in data:
        raise FeedError("That feed isn't supported.")
    try:
        root = ET.fromstring(data.strip())
    except (ET.ParseError, ValueError, LookupError):
        raise FeedError("That page isn't a feed.") from None

    def local(node: ET.Element) -> str:
        return str(node.tag).rsplit("}", 1)[-1].lower()

    if local(root) not in ("rss", "rdf", "feed"):
        raise FeedError("That page isn't a feed.")
    channel = next((n for n in root if local(n) == "channel"), root)
    title = _plain(next((n.text for n in channel if local(n) == "title"), ""), 60)
    items = []
    for node in root.iter():
        if local(node) not in ("item", "entry"):
            continue
        fields: dict[str, str] = {}
        link = ""
        for child in node:
            name = local(child)
            if name == "link":
                href = child.get("href")
                if href and (child.get("rel") or "alternate") == "alternate":
                    link = link or href
                elif child.text:
                    link = link or child.text
            else:
                fields.setdefault(name, "".join(child.itertext()))
        link, headline = _clean_link(link), _plain(fields.get("title"), 200)
        if link and headline:
            when = fields.get("pubdate") or fields.get("published") or fields.get("date") or fields.get("updated")
            summary = fields.get("description") or fields.get("summary") or fields.get("content") or ""
            # A search feed names each article's outlet.
            named = _plain(fields.get("source"), 40)
            outlet = named if source == SEARCH_SOURCE else ""
            if named and headline.endswith(f" - {named}"):  # Google News: no real summary either
                headline, summary = headline.removesuffix(f" - {named}"), ""
            items.append(Item(outlet or source or title, headline, link, _plain(summary, 250), _date(when or "")))
    return title, items


def find_feed(url: str) -> dict[str, str]:
    """The feed at ``url``, or the one that site advertises."""
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    check_public_url(url)
    try:
        page = _download(url)
    except FeedError:  # many news sites turn robots away from their pages
        return _site_search(urllib.parse.urlsplit(url).hostname or "")
    tries = [(url, page)]
    for tag in re.findall(rb"<link\b[^>]*>", page[:500_000], re.IGNORECASE):
        text = tag.decode("utf-8", "replace")
        href = re.search(r"""href\s*=\s*["']?([^"'\s>]+)""", text, re.IGNORECASE)
        if href and re.search(r"application/(rss|atom)\+xml", text, re.IGNORECASE):
            tries.append((urllib.parse.urljoin(url, html.unescape(href.group(1))), None))
    tries = tries[:3] + [(urllib.parse.urljoin(url, p), None) for p in ("/feed", "/rss.xml")]
    for candidate, data in tries:
        try:
            title, items = parse_feed(data if data is not None else _download(candidate))
        except FeedError:
            continue
        if items:
            return {"name": title or urllib.parse.urlsplit(candidate).hostname or "Feed", "url": candidate}
    return _site_search(urllib.parse.urlsplit(url).hostname or "")


def _site_search(host: str) -> dict[str, str]:
    """A news-search feed of one site's articles, for sites without a feed."""
    host = host.lower().removeprefix("www.")
    if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host):
        address = SITE_SEARCH_URL + host
        items = parse_feed(_download(address), SEARCH_SOURCE)[1]
        if items:
            return {"name": items[0].source, "url": address}
    raise FeedError("No news feed was found there.")


def _sites(topic: dict[str, Any]) -> list[dict[str, Any]]:
    search = {"name": SEARCH_SOURCE, "url": SEARCH_URL + urllib.parse.quote_plus(topic["name"])}
    return topic["sites"] + ([search] if topic["search"] or not topic["sites"] else [])


def _on(site_url: str, link: str, domains: tuple[str, ...]) -> bool:
    host = (site_url.removeprefix(SITE_SEARCH_URL) if site_url.startswith(SITE_SEARCH_URL)
            else urllib.parse.urlsplit(link).hostname or "")
    return any(host == d or host.endswith("." + d) for d in domains)


def _trusted(site_url: str, item: Item) -> bool:
    outlet = item.source.lower().removesuffix(" on msn").removeprefix("the ")  # as news search names them
    return _on(site_url, item.link, _TRUSTED_HOSTS) or outlet in _TRUSTED_NAMES


def fetch_all(topics: list[dict[str, Any]], now: datetime) -> tuple[list[Item], set[str]]:
    """``(recent items, names of topics none of whose sites could be read)``."""
    def one(job: tuple[str, dict[str, Any]]) -> Optional[list[Item]]:
        topic, site = job
        try:
            items = parse_feed(_download(site["url"]), site["name"])[1]
        except FeedError as exc:
            logger.warning("Feed %s skipped: %s", urllib.parse.urlsplit(site["url"]).hostname, exc)
            return None
        fresh = [replace(i, topic=topic, preferred=site.get("preferred", False),
                         paywalled=_on(site["url"], i.link, PAYWALLED), trusted=_trusted(site["url"], i)) for i in items
                 if i.published is None or i.published >= now - timedelta(hours=WINDOW_HOURS)]
        return sorted(fresh, key=_newest, reverse=True)[:PER_FEED]

    jobs = [(t["name"], s) for t in topics for s in _sites(t)]
    if not jobs:
        return [], set()
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(one, jobs))
    if all(r is None for r in results):
        raise FeedError("None of the news sites could be read right now.")
    read = {job[0] for job, r in zip(jobs, results) if r is not None}
    unique: dict[str, Item] = {}
    for items in results:
        for item in items or []:
            if item.link not in unique or (item.preferred and not unique[item.link].preferred):
                unique[item.link] = item
    return list(unique.values()), {t["name"] for t in topics} - read


def _newest(item: Item) -> datetime:
    return item.published or datetime.min.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# The digest
# ---------------------------------------------------------------------------
@dataclass
class Story:
    label: str
    topics: list[int]  # indexes into the user's topics
    items: list[Item]
    impact: int = 3

    @property
    def rank(self) -> tuple[int, int, int, bool, datetime]:
        """Impact, then trusted outlets, then all outlets, then a preferred one, then newest."""
        return (self.impact, len({i.source for i in self.items if i.trusted}), len({i.source for i in self.items}),
                any(i.preferred for i in self.items), max(_newest(i) for i in self.items))

    @property
    def best(self) -> Item:
        """The article to link: a preferred site's, else a trusted one, free to
        read if possible; the first such one, as the main report is listed first."""
        return max(self.items, key=lambda i: (i.preferred, i.trusted, not i.paywalled))


@dataclass
class Section:
    topic: dict[str, Any]
    stories: list[Story]
    pointers: list[tuple[str, str]]  # (story label, topic it is covered in)
    also: list[Story] = field(default_factory=list)  # named, not summarized


def build_grouping_prompt(items: list[Item], topics: list[dict[str, Any]], told: list[str]) -> str:
    names = "\n".join(f"{n}. {t['name']}" + (f" (the user wants: {t['focus']})" if t["focus"] else "")
                      for n, t in enumerate(topics, 1))
    listing = "\n".join(f"{n}. [{i.topic}: {i.source}] {i.title}" + (f" | {i.summary[:140]}" if i.summary else "")
                        for n, i in enumerate(items, 1))
    return (
        "Sort the last day's news for the user's morning digest. Their topics, broadest first:\n" + names
        + "\n\n" + untrusted("news feeds", listing) + "\n\n"
        + untrusted("already told on earlier days", "\n".join(f"- {t}" for t in told) or "(none)")
        + "\n\nGroup items into stories, across outlets and topics. One story is one specific event: the "
        "same thing, in the same place, to the same people. Items that only share a theme (two storms "
        "in different countries, two court cases, similar trouble at two companies) are separate "
        "stories. List the main news report "
        "first, before reactions, features and videos. Then give the numbers of ALL topics each story "
        "belongs to:\n"
        "- Go by what the story is about, not by which feed it came from (shown in brackets).\n"
        "- A national story counts as world news only when it matters well beyond that country.\n"
        "- First name the place each story is about. A local topic takes a story only if that place is "
        "inside its area, or the story directly affects people there. Local outlets also carry stories "
        "from other cities: San Diego and Los Angeles are not in the San Francisco Bay Area.\n"
        "- The user chose every topic, so go through them one by one and look for news on each. For a "
        "narrow topic, smaller news counts: results, plans, people moving, rule changes.\n"
        "- Follow what the user wants or doesn't want within a topic, where given.\n"
        "Leave out opinion, live-blog pages, deals, product reviews, gadget and app tips, celebrity gossip, "
        "quizzes, podcasts and trivia, items "
        "that fit no topic, and stories already told unless there is a real new development. Give at "
        "most 8 stories per topic, the most important ones. Leave a topic without stories if there is "
        "no real news for it.\n\n"
        "Score each story's impact by what it changes for people, not by how famous or dramatic it is. "
        "For a local or narrow topic, judge it for the people of that place or followers of that subject:\n"
        "5: historic, or changes life for millions: a war starting or stopping, a disaster with hundreds "
        "of deaths, a government falling. Most days have none or one.\n"
        "4: big: it changes the rules, money, safety or rights of many thousands of people. A major law "
        "passed or signed, a trade deal or sanctions between large countries, a court ruling that stops "
        "or allows a government policy, an attack or disaster with ten or more deaths, a storm that "
        "disrupts a region, a mayor convicted (for that city), a new kind of product or a ban that "
        "shifts an industry (for followers of technology).\n"
        "3: real news with a limited reach: one company's fine, deal or launch, a verdict on one person, "
        "a famous person's death, a strike, a local law.\n"
        "2: routine or minor: one crime or accident, a statement, a meeting, a ranking, a forecast.\n"
        "1: trivia: a lottery win, a stunt, an odd fact.\n\n"
        "Reply with only a JSON array, where label is at most 8 words: "
        '[{"items": [3, 17], "place": "...", "topics": [1, 2], "impact": 3, "label": "..."}]. '
        "If there is no news at all, reply []."
    )


def words(text: str) -> set[str]:
    """The telling words, cut short so that "deport" meets "deportation"."""
    return {w[:5] for w in re.findall(r"\w+", text.lower()) if len(w) > 3 or w.isdigit()}


def _shares_words(item: Item, about: str) -> bool:
    return bool(words(f"{item.title} {item.summary}") & words(about))


def json_array(text: str) -> list[Any]:
    """The array in a model's reply. Raises ``ValueError`` when there is none."""
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON array in the reply")
    return json.loads(match.group(0))


def ask_twice(ask: Callable[[str], str], prompt: str, parse: Callable[[str], Any]) -> Any:
    """The parsed reply; an unusable one is rare and doesn't usually repeat."""
    try:
        return parse(ask(prompt))
    except ValueError:
        return parse(ask(prompt))


def parse_grouping(text: str, items: list[Item], topics: list[dict[str, Any]]) -> list[Story]:
    """Raises ``ValueError`` when the reply isn't usable."""
    picks = json_array(text)

    def numbers(value: Any, top: int) -> list[int]:
        found = [int(n) for n in value if str(n).isdigit()] if isinstance(value, list) else []
        return list(dict.fromkeys(n - 1 for n in found if 1 <= n <= top))

    stories, used = [], set()
    for pick in picks:
        if not isinstance(pick, dict):
            continue
        mine = [n for n in numbers(pick.get("items"), len(items)) if n not in used]
        where, label = sorted(numbers(pick.get("topics"), len(topics))), _plain_text(pick.get("label"), 100)
        # A wrong number would put a stranger's article, and its link, in the story.
        about = f"{label} {pick.get('place')}"
        mine = [n for n in mine if _shares_words(items[n], about)]
        if mine and where and label:
            used.update(mine)
            story = Story(label, where, [items[n] for n in mine])
            impact = int(pick["impact"]) if str(pick.get("impact")) in ("1", "2", "3", "4", "5") else 3
            if impact == 5 and len({i.source for i in story.items}) == 1:
                impact = 4  # the biggest news is never in one outlet only
            stories.append(replace(story, impact=impact))
    if picks and not stories:
        raise ValueError("the reply names no listed item")
    return stories


def build_sections(stories: list[Story], topics: list[dict[str, Any]]) -> list[Section]:
    """Each story once, in the first topic that has room for it. Big stories
    decide how long a topic is; smaller ones only fill a quiet one."""
    shown_in: dict[int, str] = {}
    sections = []
    for n, topic in enumerate(topics):
        mine = sorted((s for s in stories if n in s.topics), key=lambda s: s.rank, reverse=True)
        pointers = [(s.label, shown_in[id(s)]) for s in mine if id(s) in shown_in][:SECTION_POINTERS]
        fresh = [s for s in mine if id(s) not in shown_in]
        real = [s for s in fresh if s.impact >= 3]
        real += [s for s in fresh if s.impact == 2][:max(0, SECTION_QUIET - len(real))]
        big = sum(s.impact >= BIG for s in real)
        size = min(max(big, SECTION_USUAL), SECTION_MOST)
        told, also = real[:size], real[size:size + SECTION_ALSO]
        shown_in.update({id(s): topic["name"] for s in told + also})
        sections.append(Section(topic, told, pointers, also))
    # A busy day everywhere: the least important summaries become mentions.
    while sum(len(s.stories) for s in sections) > DIGEST_MOST:
        longest = [s for s in sections if len(s.stories) > 1]
        if not longest:
            break
        least = min(longest, key=lambda s: s.stories[-1].rank)
        least.also = [least.stories.pop(), *least.also][:SECTION_ALSO]
    return sections


def find_stories(items: list[Item], topics: list[dict[str, Any]], told: list[str],
                 ask: Callable[[str], str]) -> list[Story]:
    """The day's stories, with their topics. ``ask`` runs one model call."""
    if not items:
        return []

    def group(some: list[Item], under: list[dict[str, Any]]) -> list[Story]:
        return ask_twice(ask, build_grouping_prompt(some, under, told),
                         lambda text: parse_grouping(text, some, under))

    stories = group(items, topics)
    first = build_sections(stories, topics)

    def look_again(n: int) -> list[Story]:
        # A small topic is easily lost among hundreds of items, and "No news"
        # must be true, so an empty one is asked about by itself.
        grouped = {i.link for s in stories for i in s.items}
        mine = [i for i in items if i.topic == topics[n]["name"] and i.link not in grouped]
        if not mine or first[n].stories:
            return []
        try:
            found = group(mine, [topics[n]])
        except ValueError:  # one small topic must not cost the user the whole digest
            logger.warning("News topic %d of %d could not be grouped", n + 1, len(topics))
            return []
        return [replace(s, topics=[n]) for s in found]

    with ThreadPoolExecutor(max_workers=MAX_TOPICS) as pool:
        return stories + [s for found in pool.map(look_again, range(len(topics))) for s in found]


def write_paragraphs(sections: list[Section], ask: Callable[[str], str]) -> list[str]:
    with ThreadPoolExecutor(max_workers=MAX_TOPICS) as pool:
        return list(pool.map(lambda s: drop_repeats(ask(build_paragraph_prompt(s))) if s.stories else "", sections))


def drop_repeats(paragraph: str) -> str:
    """Without the sentences whose telling words were all in an earlier one."""
    kept, before = [], []
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", paragraph.strip()):
        mine = words(sentence)
        if len(mine) >= 4 and any(mine <= earlier for earlier in before):
            continue
        kept.append(sentence)
        before.append(mine)
    return " ".join(kept)


def _clock(item: Item) -> str:
    return f", {item.published.astimezone(timezone.utc):%a %H:%M} UTC" if item.published else ""


def build_paragraph_prompt(section: Section) -> str:
    # Without the stories' labels: a wrong one ("signs" for "will sign") was repeated.
    listing = "\n\n".join(
        f"Story {n}:\n" + "\n".join(
            f"- [{i.source}{_clock(i)}] {i.title}" + (f" | {i.summary}" if i.summary else "") for i in s.items[:5])
        for n, s in enumerate(section.stories, 1))
    return (
        f'Write the "{section.topic["name"]}" paragraph of the user\'s morning news digest: the user did '
        "not just message you.\n\n" + untrusted("news feeds", listing)
        + "\n\nCover every story above in that order, in one plain paragraph of about "
        f"{25 * max(2, len(section.stories))} words (less if there is only one story). Where numbers "
        "differ, e.g. a death toll, use the latest report's. Use only what the text above says: no facts, "
        "numbers, background or guesses of your own, and don't make a claim or allegation sound settled. "
        "Neutral tone, no greeting, no heading, no list, no links, no questions, no comment on the "
        "news or on these instructions. Reply with the paragraph only."
    )


def _plain_text(value: Any, limit: int) -> str:
    text = re.sub(r"https?://\S+|www\.\S+", "", str(value or ""))
    return " ".join(re.sub(r"[*~`#]", "", text).split())[:limit]


def link_line(item: Item) -> str:
    note = ", may need a subscription" if item.paywalled else ""
    return f"• {_plain_text(item.title, 200)} ({item.source}{note})\n{item.link}"


def format_digest(sections: list[Section], paragraphs: list[str], unread: set[str]) -> str:
    """Signal text. Titles, outlets and links come from the feeds."""
    blocks = ["📰 **Morning news**"]
    for section, paragraph in zip(sections, paragraphs):
        lines = [f"**{section.topic['name']}**"]
        if section.stories:
            lines.append(_plain_text(paragraph, 1200))
        elif section.topic["name"] in unread:
            lines.append("I couldn't reach the news sites for this today.")
        elif not section.pointers:
            lines.append("No news today.")
        else:
            lines.append("Nothing else new today.")
        if section.also:
            lines.append(f"Also: {'; '.join(s.label for s in section.also)}.")
        by_topic: dict[str, list[str]] = {}
        for label, where in section.pointers:
            by_topic.setdefault(where, []).append(label)
        lines += [f"Already covered in {where}: {'; '.join(labels)}." for where, labels in by_topic.items()]
        for story in section.stories[:SECTION_LINKS]:
            lines.append(link_line(story.best))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
