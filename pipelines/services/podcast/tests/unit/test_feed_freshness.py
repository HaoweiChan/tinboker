"""Publisher feeds should discover new episodes without replaying a large archive."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
from src.service import feed_source, rss_feed

FEEDS = {
    "財報狗": "feed.firstory.me",
    "財經一路發": "feed.firstory.me",
    "游庭皓的財經皓角": "feeds.soundcloud.com",
    "財女珍妮": "feeds.soundon.fm",
    "財經M平方": "feeds.soundon.fm",
}
RSS = b"""<rss><channel><item><title>EP101</title>
    <pubDate>Mon, 14 Dec 2026 07:00:00 +0800</pubDate>
    <enclosure url="https://example.org/new.mp3"/></item></channel></rss>"""


def response(status=200, body=RSS, **headers):
    res = requests.Response()
    res.status_code = status
    res._content = body
    res.headers.update(headers)
    return res


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("PODCAST_FEED_SOURCE", raising=False)
    rss_feed._feed_cache.cache_clear()
    yield
    rss_feed._feed_cache.cache_clear()


@pytest.mark.parametrize("name", FEEDS)
def test_canonical_first_with_bounded_json_and_mirror_fallback(name, monkeypatch):
    config = Path(__file__).resolve().parents[2] / "podcasts_tw.json"
    show = next(x for x in json.loads(config.read_text()) if x["name"] == name)
    assert show["lookback_days"] == 30
    url = feed_source.resolve_rss_url(show)
    assert url.startswith(f"https://{FEEDS[name]}/")
    get = Mock(side_effect=[response(), response(504)])
    mirror = Mock(return_value=[{"title": "old"}])
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(feed_source.download_podcasts, "fetch_episodes", mirror)
    ep = feed_source.fetch_feed_episodes(show)[0]
    assert ep["episodeNumber"] == 101
    assert ep["datePublished"] == "2026-12-13T23:00:00.000Z"
    assert get.call_args.args == (url,)
    mirror.assert_not_called()
    assert feed_source.fetch_feed_episodes(show) == [{"title": "old"}]
    mirror.assert_called_once_with(show["link"].rsplit("/", 1)[1])
    monkeypatch.setenv("PODCAST_FEED_SOURCE", "mirror")
    assert feed_source.fetch_feed_episodes(show) == [{"title": "old"}]
    assert get.call_count == 2


def test_revalidate_every_poll_and_keep_records_pristine(monkeypatch):
    first = response(ETag='"v1"')
    updated = response(body=RSS.replace(b"EP101", b"EP102"), ETag='"v2"')
    get = Mock(side_effect=[first, response(304), response(304), updated, response(304)])
    monkeypatch.setattr(requests, "get", get)
    url = "https://example.org/feed"
    rss_feed.fetch_episodes_from_rss(url)[0]["title"] = "processed"
    episodes = rss_feed.fetch_episodes_from_rss(url)
    assert episodes[0]["title"] == "EP101"
    episodes[0].clear()
    assert rss_feed.fetch_episodes_from_rss(url)[0]["title"] == "EP101"
    assert rss_feed.fetch_episodes_from_rss(url)[0]["title"] == "EP102"
    assert rss_feed.fetch_episodes_from_rss(url)[0]["title"] == "EP102"
    assert [c.kwargs["headers"] for c in get.call_args_list] == [
        {},
        *[{"If-None-Match": '"v1"'}] * 3,
        {"If-None-Match": '"v2"'},
    ]


def test_isolate_feeds_and_do_not_serve_stale_results_on_error(monkeypatch):
    stamp = "Mon, 14 Dec 2026 02:00:00 GMT"
    get = Mock(
        side_effect=[
            response(**{"Last-Modified": stamp}),
            response(304),
            response(304),
            requests.Timeout(),
            response(body=b"invalid"),
            response(**{"Cache-Control": "private, no-store", "ETag": '"v1"'}),
            response(304),
        ]
    )
    monkeypatch.setattr(requests, "get", get)
    fetch = rss_feed.fetch_episodes_from_rss
    assert fetch("one")
    assert not fetch("two")
    assert fetch("one")
    assert not fetch("one")
    assert not fetch("one")
    assert fetch("one")
    assert not fetch("one")
    assert get.call_args_list[1].kwargs["headers"] == {}
    assert get.call_args_list[2].kwargs["headers"] == {"If-Modified-Since": stamp}
    assert get.call_args_list[-1].kwargs["headers"] == {}
