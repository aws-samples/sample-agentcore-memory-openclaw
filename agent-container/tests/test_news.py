"""The news digest: safe fetching, honest links, no repeats, chat controls."""

import json
import socket
from datetime import datetime, timedelta, timezone

import pytest

from gp_agent import news
from gp_agent.news import FeedError, Item, NewsSettings
from gp_agent.persona import NEWS_PERSONA
from gp_agent.runtime import AgentRuntime
from gp_agent.state import StateStore
from tests.test_google import FakeTable
from tests.test_runtime import FakeAgent, FakeMemory

NOW = datetime.now(timezone.utc)
PAYLOAD = {"user_id": "owner", "invocation_type": "cron", "task_type": news.TASK_TYPE}
RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Site &amp; Co</title><item><title>One &lt;b&gt;big&lt;/b&gt; thing</title>
<link>https://a.example/1?utm_source=rss&amp;id=7</link><description><![CDATA[<p>It   happened.</p>]]></description>
<pubDate>Thu, 24 Dec 2026 08:00:00 GMT</pubDate></item><item><title>Bad link</title><link>javascript:alert(1)</link></item></channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom</title><entry><title>Two</title><link rel="self" href="https://a.example/self"/>
<link rel="alternate" href="https://a.example/2"/><summary>S</summary><updated>2026-12-24T08:00:00Z</updated></entry></feed>"""


def _items(*names):
    return [Item(f"Site {n}", f"Title {n}", f"https://{n}.example/x", "text", NOW) for n in names]


class FakeNews:
    def __init__(self, settings=None):
        self.settings = settings or NewsSettings()

    def get(self, user_id):
        return NewsSettings(**json.loads(json.dumps(vars(self.settings))))

    def put(self, user_id, settings):
        self.settings = settings


def _rt(agent, store=None, state=None, memory=None):
    return AgentRuntime(memory=memory or FakeMemory(), agent=agent, base_persona="P", model_id="m",
                        state=state or StateStore(FakeTable()), news_store=store or FakeNews())


# -- feeds -------------------------------------------------------------------
def test_parses_rss_and_atom():
    title, items = news.parse_feed(RSS)
    assert title == "Site & Co" and len(items) == 1
    assert (items[0].title, items[0].summary, items[0].link) == (
        "One big thing", "It happened.", "https://a.example/1?id=7")
    assert items[0].published == datetime(2026, 12, 24, 8, tzinfo=timezone.utc)
    assert news.parse_feed(ATOM)[1][0].link == "https://a.example/2"


@pytest.mark.parametrize("data", [b"<html><body>hi</body></html>", b"nope",
                                  b'<!DOCTYPE x [<!ENTITY a "b">]><rss><channel/></rss>'])
def test_rejects_what_is_not_a_feed(data):
    with pytest.raises(FeedError):
        news.parse_feed(data)


@pytest.mark.parametrize("address", ["127.0.0.1", "169.254.169.254", "10.0.0.5", "::1", "fd00::1"])
def test_only_public_addresses(monkeypatch, address):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (address, 443))])
    with pytest.raises(FeedError, match="public internet"):
        news.check_public_url("https://sneaky.example/feed")
    with pytest.raises(FeedError):
        news._PublicRedirects().redirect_request(None, None, 302, "", {}, "http://sneaky.example/")


def test_only_web_addresses():
    for url in ("file:///etc/passwd", "ftp://a.example/x", "https://"):
        with pytest.raises(FeedError):
            news.check_public_url(url)


def test_finds_the_feed_a_site_advertises(monkeypatch):
    pages = {"https://site.example": b'<html><link rel="alternate" type="application/rss+xml" href="/f.xml"></html>',
             "https://site.example/f.xml": RSS}

    def download(url):
        if url not in pages:
            raise FeedError("no")
        return pages[url]
    monkeypatch.setattr(news, "_download", download)
    monkeypatch.setattr(news, "check_public_url", lambda url: None)
    assert news.find_feed("site.example") == {"name": "Site & Co", "url": "https://site.example/f.xml"}
    monkeypatch.setitem(pages, "https://site.example/f.xml", b"<html/>")
    with pytest.raises(FeedError):
        news.find_feed("site.example")
    # No feed of its own: a search of that site's articles.
    google = b"""<rss><channel><title>g</title><item><title>Big news - The Site</title><source>The Site</source>
    <link>https://news.google.com/rss/articles/X</link><description>Big news The Site</description></item></channel></rss>"""
    pages[news.SITE_SEARCH_URL + "site.example"] = google
    assert news.find_feed("https://www.site.example/news")["name"] == "The Site"
    item = news.parse_feed(google, "The Site")[1][0]
    assert (item.title, item.summary) == ("Big news", "")


def _topics(*names, sites=()):
    return [{"name": n, "focus": "", "search": not sites, "sites": list(sites)} for n in names]


def test_broken_sites_are_skipped_and_old_items_dropped(monkeypatch):
    def download(url):
        if "bad" in url:
            raise FeedError("down")
        return RSS
    monkeypatch.setattr(news, "_download", download)
    bad, good = {"name": "Bad", "url": "https://bad.example"}, {"name": "Good", "url": "https://good.example"}
    topics = _topics("A", sites=[bad, good]) + _topics("B", sites=[bad])
    at = datetime(2026, 12, 24, 16, tzinfo=timezone.utc)
    items, unread = news.fetch_all(topics, at)
    assert [(i.source, i.topic) for i in items] == [("Good", "A")] and unread == {"B"}
    assert news.fetch_all(topics, at + timedelta(days=2)) == ([], {"B"})
    with pytest.raises(FeedError):
        news.fetch_all(topics[1:], at)


def test_topic_without_sites_uses_news_search(monkeypatch):
    asked = []
    found = RSS.replace(b"https://a.example/1?utm_source=rss&amp;id=7",
                        b"http://www.bing.com/news/apiclick.aspx?x=1&amp;url=https%3a%2f%2fa.example%2f1")
    found = found.replace(b"</pubDate>", b"</pubDate><News:Source xmlns:News='n'>Yahoo Sports</News:Source>")
    monkeypatch.setattr(news, "_download", lambda url: asked.append(url) or found)
    items, _ = news.fetch_all(_topics("Formula 1"), datetime(2026, 12, 24, 16, tzinfo=timezone.utc))
    assert asked[0].endswith("&q=Formula+1")
    assert (items[0].source, items[0].link) == ("Yahoo Sports", "https://a.example/1")


# -- digest ------------------------------------------------------------------
def _pick(items, topics, label="Big thing", impact=3):
    return {"items": items, "topics": topics, "label": label, "impact": impact, "place": "text"}  # as in _items


def _sections(picks, items, topics):
    return news.build_sections(news.parse_grouping(json.dumps(picks), items, topics), topics)


def test_story_goes_in_the_broadest_topic_and_is_pointed_to_from_others():
    topics, items = _topics("World news", "US news", "Tech"), _items("a", "b", "c")
    sections = _sections([_pick([1], [2, 1], "Trade deal"), _pick([2], [2], "Storm")], items, topics)
    assert [[s.label for s in x.stories] for x in sections] == [["Trade deal"], ["Storm"], []]
    assert sections[1].pointers == [("Trade deal", "World news")]
    text = news.format_digest(sections, ["Deal https://evil.example/x done.", "Storm hits.", ""], set())
    world, us, tech = text.split("\n\n")[1:]
    assert "https://a.example/x" in world and "evil" not in text
    assert "Already covered in World news: Trade deal." in us and "https://a.example/x" not in us
    assert tech == "**Tech**\nNo news today."


def test_top_means_most_outlets_then_newest():
    topics = _topics("World news")
    old, new, x, y = _items("old", "new", "x", "y")
    items = [Item(**{**vars(old), "published": NOW - timedelta(hours=5)}), new, x, y]
    picks = [_pick([1], [1], "old"), _pick([2], [1], "new"), _pick([3, 4], [1], "two outlets")]
    assert [s.label for s in _sections(picks, items, topics)[0].stories] == ["two outlets", "new", "old"]


def test_preferred_then_free_articles_are_linked():
    a, b, c = _items("a", "b", "c")
    wall = Item(**{**vars(a), "paywalled": True, "published": NOW + timedelta(hours=1)})
    assert news.Story("s", [0], [wall, b]).best is b
    favorite = Item(**{**vars(wall), "preferred": True})
    assert news.Story("s", [0], [b, favorite]).best is favorite
    sections = _sections([_pick([1], [1], "newer"), _pick([2], [1], "favorite")],
                         [Item(**{**vars(c), "published": NOW + timedelta(hours=2)}), favorite], _topics("A"))
    assert [s.label for s in sections[0].stories] == ["favorite", "newer"]
    assert "(Site a, may need a subscription)" in news.format_digest(sections, ["x"], set())


def test_known_paywalls():
    walled = lambda site, link: news._on(site, link, news.PAYWALLED)
    assert walled("https://rss.nytimes.com/x", "https://www.nytimes.com/a")
    assert walled(news.SITE_SEARCH_URL + "sfchronicle.com", "https://news.google.com/rss/articles/X")
    assert not walled("https://feeds.bbci.co.uk/x", "https://www.bbc.co.uk/a")


def test_default_preferences():
    preferred = {t["name"]: [s["name"] for s in t["sites"] if s["preferred"]] for t in news.default_topics()}
    assert preferred["World news"] == ["BBC"]
    assert preferred["San Francisco Bay Area news"] == ["San Francisco Chronicle"]


def test_story_that_did_not_fit_in_a_broad_topic_moves_to_the_next():
    topics = _topics("World news", "US news")
    items = _items(*"abcdefghi")
    sections = _sections([_pick([n], [1, 2], f"s{n}") for n in range(1, 10)], items, topics)
    assert (len(sections[0].stories), len(sections[0].also), len(sections[1].stories)) == (4, 4, 1)
    assert len(sections[1].pointers) == news.SECTION_POINTERS


def test_unreachable_sites_are_not_called_no_news():
    sections = news.build_sections([], _topics("A", "B"))
    text = news.format_digest(sections, ["", ""], {"A"})
    assert "**A**\nI couldn't reach" in text and "**B**\nNo news today." in text


def test_unusable_replies_raise():
    topics = _topics("A")
    for reply in ("Nothing today", json.dumps([_pick([9], [1])]), json.dumps([_pick([1], [5])])):
        with pytest.raises(ValueError):
            news.parse_grouping(reply, _items("a"), topics)
    assert news.parse_grouping("[]", _items("a"), topics) == []


class NewsAgent(FakeAgent):
    """Sorts with ``picks``; writes a fixed paragraph."""

    def compose_reminder(self, *, system_prompt, message):
        super().compose_reminder(system_prompt=system_prompt, message=message)
        self.personas = [*getattr(self, "personas", []), system_prompt]
        return "It happened." if message.startswith("Write the") else self.reply


def test_digest_is_sent_once_and_stories_are_not_repeated(monkeypatch):
    monkeypatch.setattr(news, "fetch_all", lambda topics, now: (_items("a", "b"), set()))
    state, memory = StateStore(FakeTable()), FakeMemory()
    agent = NewsAgent(reply=json.dumps([_pick([1], [1])]))
    out = _rt(agent, state=state, memory=memory).handle_invocation(PAYLOAD)
    assert "**World news**\nIt happened.\n• Title a (Site a)\nhttps://a.example/x" in out["text"]
    assert "**US news**\nNo news today." in out["text"] and "<untrusted_data" in agent.reminder_calls[0]
    assert len(agent.reminder_calls) == 2 and memory.extract_flags == [False]
    assert agent.personas == ["P", NEWS_PERSONA]  # scoring needs the full persona, writing doesn't
    retry = NewsAgent(reply="[]")
    assert _rt(retry, state=state).handle_invocation(PAYLOAD)["text"] == out["text"] and not retry.reminder_calls
    # The next day the sent article is gone and its story is listed as told.
    state.put_daily("news", "owner", {**state.get_daily("news", "owner"), "date": "2026-01-01"})
    later = NewsAgent(reply="[]")
    assert _rt(later, state=state).handle_invocation(PAYLOAD)["text"].count("No news today.") == 4
    assert "Title a" not in later.reminder_calls[0] and "- Big thing" in later.reminder_calls[0]


def test_summaries_come_from_the_articles_not_the_label():
    story = news.Story("Leader signs bill", [0], _items("a"))
    prompt = news.build_paragraph_prompt(news.Section(_topics("A")[0], [story], [], []))
    assert "Title a" in prompt and "Leader signs bill" not in prompt


def test_a_sentence_that_only_repeats_is_dropped():
    told = ("In Pakistan, a suicide bombing at a funeral in Khyber province killed at least 21 people, with no "
            "claim of responsibility.")
    again = "A suicide bombing at a funeral in Pakistan killed at least 21 people."
    update = "A suicide bombing at a funeral in Pakistan killed at least 25 people."
    assert news.drop_repeats(f"{told} {again} Floods hit Kinshasa.") == f"{told} Floods hit Kinshasa."
    for text in (f"{told} {update}", f"{again} {told}", "It rained. It rained.", ""):
        assert news.drop_repeats(text) == text


def test_an_empty_topic_gets_a_second_look():
    topics = _topics("World news", "Formula 1", "Chess", "Quiet")
    items = [Item(**{**vars(i), "topic": t}) for i, t in zip(_items("a", "b", "c"), ("World news", "Formula 1", "Chess"))]
    asked = []

    def ask(prompt):
        asked.append(prompt)
        if prompt.startswith("Write the"):
            return "Paragraph."
        if "Title a" in prompt:
            return json.dumps([_pick([1], [1, 2], "world story")])
        return json.dumps([_pick([1], [1], "race")] if "Title b" in prompt else [])
    sections = news.build_sections(news.find_stories(items, topics, [], ask), topics)
    paragraphs = news.write_paragraphs(sections, ask)
    assert [[s.label for s in x.stories] for x in sections] == [["world story"], ["race"], [], []]
    assert sections[1].pointers == [("world story", "World news")]  # only a pointer: still looked at again
    assert paragraphs == ["Paragraph.", "Paragraph.", "", ""] and len(asked) == 5


def test_an_unusable_reply_is_asked_again():
    topics = _topics("World news", "Chess")
    items = [Item(**{**vars(i), "topic": t}) for i, t in zip(_items("a", "b"), ("World news", "Chess"))]
    replies = {"Title a": ["Sorry, no.", json.dumps([_pick([1], [1], "world story")])], "Title b": ["Nothing.", "Nothing."]}

    def ask(prompt):
        return "Paragraph." if prompt.startswith("Write the") else replies["Title a" if "Title a" in prompt else "Title b"].pop(0)
    sections = news.build_sections(news.find_stories(items, topics, [], ask), topics)
    assert [[s.label for s in x.stories] for x in sections] == [["world story"], []]
    assert replies == {"Title a": [], "Title b": []}
    with pytest.raises(ValueError):
        news.find_stories(items, topics, [], lambda prompt: "Nothing.")


def test_off_means_off_and_failures_are_retried(monkeypatch):
    def fail(topics, now):
        raise FeedError("down")
    monkeypatch.setattr(news, "fetch_all", fail)
    assert _rt(FakeAgent(), FakeNews(NewsSettings(enabled=False))).handle_invocation(PAYLOAD)["text"] == ""
    assert _rt(FakeAgent()).handle_invocation(PAYLOAD)["ok"] is False


# -- chat controls -----------------------------------------------------------
def _chat(store, *calls):
    agent = FakeAgent(tool_calls=[("news_change", c) if isinstance(c, dict) else c for c in calls])
    out = _rt(agent, store).handle_invocation({"user_id": "owner", "message": "change my news"})
    return agent.tool_results, out["notices"]


def test_managing_topics(monkeypatch):
    monkeypatch.setattr("gp_agent.tools.find_feed", lambda url: {"name": "Wired", "url": "https://wired.example/f"})
    store = FakeNews()
    _, notices = _chat(
        store, {"action": "add_topic", "topic": "Formula 1"}, {"action": "add_topic", "topic": "Europe", "position": 2},
        {"action": "remove_topic", "topic": "bay area"}, {"action": "rename_topic", "topic": "US news", "value": "America"},
        {"action": "set_focus", "topic": "technology", "value": "mostly AI, no crypto"},
        {"action": "add_site", "topic": "Technology news", "value": "wired.example"},
        {"action": "remove_site", "topic": "Technology news", "value": "npr"},
        {"action": "move_topic", "topic": "Formula 1", "position": 1})
    topics = store.settings.topics
    assert [t["name"] for t in topics] == ["Formula 1", "World news", "Europe", "America", "Technology news"]
    assert topics[-1]["focus"] == "mostly AI, no crypto"
    assert [x["name"] for x in topics[-1]["sites"]] == ["BBC", "The Guardian", "New York Times", "Wall Street Journal",
                                                       "MIT Technology Review", "Ars Technica", "Wired"]
    assert len(notices) == 8 and notices[0] == "📰 News updated: added Formula 1 (number 5 of 5)"
    _chat(store, {"action": "prefer_site", "topic": "World news", "value": "guardian"},
          {"action": "unprefer_site", "topic": "World news", "value": "BBC"},
          {"action": "prefer_site", "topic": "Formula 1", "value": "wired.example"})
    topics = store.settings.topics
    assert [x["name"] for x in topics[1]["sites"] if x["preferred"]] == ["The Guardian"]
    assert topics[0]["search"] and topics[0]["sites"][0]["preferred"]  # searching goes on too
    _chat(store, {"action": "turn_off"})
    assert store.settings.enabled is False


@pytest.mark.parametrize("change,reply", [
    ({"action": "add_topic", "topic": "us NEWS"}, "Already following"), ({"action": "add_topic"}, "Which topic"),
    ({"action": "remove_topic", "topic": "news"}, "No single topic"), ({"action": "explode", "topic": "US news"}, "That change"),
    ({"action": "remove_site", "topic": "US news", "value": "zzz"}, "No single site"),
    ({"action": "set_focus", "topic": "US news", "value": "card 4111 1111 1111 1111"}, "Refused")])
def test_bad_changes_save_nothing(change, reply):
    store = FakeNews()
    results, notices = _chat(store, change)
    assert results[0].startswith(reply) and not notices and store.settings == NewsSettings()


def test_topic_limit():
    store = FakeNews(NewsSettings(topics=_topics(*(f"T{n}" for n in range(news.MAX_TOPICS)))))
    assert "must drop one" in _chat(store, {"action": "add_topic", "topic": "More"})[0][0]


def test_news_text_cannot_change_the_settings(monkeypatch):
    monkeypatch.setattr("gp_agent.tools.fetch_all", lambda topics, now: (_items("a", "b"), set()))
    store = FakeNews()
    results, _ = _chat(store, ("news_latest", {"about": "title a"}), {"action": "turn_off"})
    assert "<untrusted_data" in results[0] and "https://a.example/x" in results[0]
    assert results[1].startswith("Not allowed") and store.settings.enabled


def test_settings_list_every_topic():
    results, _ = _chat(FakeNews(), {"action": "add_topic", "topic": "Chess"}, ("news_settings", {}))
    assert "4. San Francisco Bay Area news | San Francisco Chronicle (preferred), KQED" in results[1]


def test_store_round_trip():
    class Table:
        item = {"user_id": "owner", "persona_mode": "standard"}

        def get_item(self, Key, ConsistentRead):
            return {"Item": self.item}

        def update_item(self, Key, UpdateExpression, ExpressionAttributeValues):
            self.item["news"] = ExpressionAttributeValues[":n"]
    store = news.NewsStore(Table())
    assert store.get("owner") == NewsSettings()
    store.put("owner", NewsSettings(enabled=False, topics=[]))
    assert store.get("owner") == NewsSettings(enabled=False, topics=[])


def test_server_builds_the_google_connector(monkeypatch):
    import boto3

    from gp_agent import server
    monkeypatch.setattr(boto3, "client", lambda *a, **k: object())
    monkeypatch.setattr(boto3, "resource", lambda *a, **k: type("R", (), {"Table": lambda self, name: object()})())
    for name in ("GOOGLE_WORKLOAD", "GOOGLE_PROVIDER", "GOOGLE_RETURN_URL", "GOOGLE_CONNECT_URL", "STATE_TABLE",
                 "USER_SETTINGS_TABLE", "MEMORY_ID"):
        monkeypatch.setenv(name, "x")
    makers = [f for n, f in vars(server).items() if callable(f) and "google" in n.lower() and "Auth" not in n]
    assert makers and all(f() is not None for f in makers)


def test_find_site_by_name_or_address():
    topics = {t["name"]: t for t in news.default_topics()}
    name = lambda topic, value: (news.find_site(topics[topic], value) or {}).get("name")
    for value in ("New York Times", "nytimes.com", "https://www.nytimes.com/"):
        assert name("US news", value) == "New York Times"
    assert name("World news", "bbc.com") == "BBC" and name("World news", "theguardian.com") == "The Guardian"
    assert name("San Francisco Bay Area news", "sfchronicle.com") == "San Francisco Chronicle"
    assert name("World news", "wsj.com") is None and name("World news", "") is None


def test_preferring_a_followed_site_does_not_add_it_twice():
    store = FakeNews()
    results, _ = _chat(store, {"action": "prefer_site", "topic": "US news", "value": "nytimes.com"},
                       {"action": "add_site", "topic": "US news", "value": "nytimes.com"},
                       {"action": "remove_topic", "topic": "Mission Local"})
    assert len(store.settings.topics[1]["sites"]) == 4 and store.settings.topics[1]["sites"][1]["preferred"]
    assert "already includes" in results[1] and "not a topic" in results[2]


def test_trusted_newsrooms_come_first():
    trusted = lambda source, link, site="https://www.bing.com/news": news._trusted(site, Item(source, "t", link, "", NOW))
    assert trusted("BBC", "https://www.bbc.co.uk/a") and trusted("Reuters on MSN", "https://www.msn.com/a")
    assert trusted("x", "https://news.google.com/a", news.SITE_SEARCH_URL + "apnews.com")
    assert not trusted("TechCrunch", "https://techcrunch.com/a") and not trusted("x", "https://notbbc.com/a")
    assert all(trusted(s["name"], "https://unknown.example/a", s["url"])
               for t in news.default_topics() for s in t["sites"])
    a, b, c = _items("a", "b", "c")
    good = Item(**{**vars(c), "trusted": True, "paywalled": True})
    assert news.Story("s", [0], [a, good]).best is good
    sections = _sections([_pick([1, 2], [1], "two blogs"), _pick([3], [1], "newsroom")], [a, b, good], _topics("A"))
    assert [s.label for s in sections[0].stories] == ["newsroom", "two blogs"]


def _sizes(*impacts):
    items = _items(*(f"s{n}" for n in range(len(impacts))))
    picks = [_pick([n], [1], f"s{n}", i) for n, i in enumerate(impacts, 1)]
    section = _sections(picks, items, _topics("A"))[0]
    return [s.impact for s in section.stories], [s.impact for s in section.also]


def test_big_stories_make_a_topic_longer():
    assert _sizes(3, 4, 3, 3, 3, 2, 1) == ([4, 3, 3, 3], [3])
    assert _sizes(4, 4, 4, 4, 4, 3, 2) == ([4] * 5, [3])
    assert _sizes(*[4] * 8) == ([4] * 6, [4] * 2)
    assert _sizes(3, 2, 2, 2) == ([3, 2, 2], []) and _sizes(2, 2, 1) == ([2, 2], [])  # quiet days
    assert _sizes(1) == ([], [])


def test_an_article_about_something_else_is_not_linked():
    items = [Item("a", "Judge pauses deportation of refugees", "https://a.example/1", "", NOW),
             Item("b", "Party publishes blocklist", "https://b.example/2", "Shelter is on it.", NOW)]
    story = news.parse_grouping(json.dumps([_pick([2, 1], [1], "Refugees win deport ruling")]), items, _topics("A"))[0]
    assert [i.source for i in story.items] == ["a"]
    with pytest.raises(ValueError):
        news.parse_grouping(json.dumps([_pick([2], [1], "Refugees win deport ruling")]), items, _topics("A"))


def test_impact_five_needs_two_outlets_and_nonsense_is_average():
    topics, items = _topics("A"), _items("a", "b", "c")
    read = lambda items_, impact: news.parse_grouping(json.dumps([_pick(items_, [1], "x", impact)]), items, topics)[0].impact
    assert (read([1], 5), read([1, 2], 5), read([1], "huge"), read([1], "2")) == (4, 5, 3, 2)


def test_a_busy_day_everywhere_is_capped():
    topics = _topics(*"ABCDE")
    items = _items(*(f"s{n}" for n in range(25)))
    picks = [_pick([n + 1], [n // 5 + 1], f"s{n}", 5 if n < 5 else 4) for n in range(25)]
    sections = _sections([{**p, "items": p["items"]} for p in picks], items, topics)
    assert sum(len(s.stories) for s in sections) == news.DIGEST_MOST and all(s.stories for s in sections)
    assert sum(len(s.stories) + len(s.also) for s in sections) == 25
    text = news.format_digest(sections, ["p"] * 5, set())
    assert "\nAlso: s" in text


def test_fewer_topics_never_loop():
    topics = _topics(*(f"T{n}" for n in range(20)))
    items = _items(*(f"s{n}" for n in range(20)))
    assert len(_sections([_pick([n], [n], f"s{n}") for n in range(1, 21)], items, topics)) == 20
