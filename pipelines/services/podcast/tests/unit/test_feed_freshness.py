"""Publisher feeds should discover new episodes without replaying a large archive."""

import json
from contextlib import nullcontext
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


@pytest.mark.parametrize(
    ("window", "since", "expected"),
    [(None, None, ["new"]), (90, None, ["new", "old"]), (None, "2020-01-01", ["new", "old"])],
)
def test_scheduled_registry_respects_default_window(monkeypatch, tmp_path, window, since, expected):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from src.podcast import orchestrator

    now = datetime.now(timezone.utc)
    feed = [
        {"title": title, "datePublished": (now - timedelta(days=age)).isoformat()}
        for title, age in [("new", 2), ("old", 60)]
    ]
    show = {"name": "財報狗", "link": "https://example.com/list", "limit": 1}
    if window:
        show["lookback_days"] = window
    monkeypatch.setattr(feed_source, "fetch_feed_episodes", lambda show: feed)
    monkeypatch.setattr(orchestrator, "EpisodeProcessor", Mock())
    select = Mock(return_value=[])
    monkeypatch.setattr(orchestrator, "_filter_unprocessed_episodes", select)
    assert orchestrator._process_single_podcast(
        podcast=show,
        config_file=tmp_path / "other.json",
        rerun_from=None,
        transcript_service="local",
        use_file_mode=False,
        reuse_existing_transcript=False,
        fill_limit=True,
        base_config=SimpleNamespace(temp_dir=tmp_path),
        service_container=SimpleNamespace(firebase_service=None),
        since=since,
    )
    assert [ep["title"] for ep in select.call_args.args[0]] == expected


def test_scheduled_undated_feed_never_walks_the_full_archive():
    from src.podcast.orchestrator import _select_recent_episodes

    feed = [{"title": str(i)} for i in range(10)]
    assert (
        _select_recent_episodes(
            feed, lookback_days=30, max_episodes=None, legacy_limit=None, undated_limit=2
        )
        == feed[:2]
    )


def _aged_feed(*ages):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    return [
        {"title": f"{age}d", "datePublished": (now - timedelta(days=age)).isoformat()} for age in ages
    ]


@pytest.mark.parametrize("fill_limit", [True, False])
@pytest.mark.parametrize("since_days, cap, expected", [(90, 10, ["2d", "60d"]), (90, 1, ["2d"]), (None, 10, ["2d"])])
def test_since_replaces_the_window_in_both_modes(monkeypatch, tmp_path, fill_limit, since_days, cap, expected):
    """A 60-day-old episode asked for with --since was dropped by the 30-day window unless
    --fill-limit was passed too, and the run still reported success."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from src.podcast import orchestrator

    since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%Y-%m-%d") if since_days else None
    monkeypatch.setattr(feed_source, "fetch_feed_episodes", lambda show: _aged_feed(2, 60, 120))
    processor = Mock()
    monkeypatch.setenv("RECONCILE_RELEASE_DATES", "0")
    monkeypatch.setattr(orchestrator, "episode_ingest_lock", lambda *a: nullcontext(True))
    monkeypatch.setattr(orchestrator, "EpisodeProcessor", Mock(return_value=processor))
    monkeypatch.setattr(
        orchestrator, "_filter_unprocessed_episodes", lambda episodes, name, limit, *a, **k: episodes[:limit]
    )
    orchestrator._process_single_podcast(
        podcast={"name": "財報狗", "link": "https://example.com/list", "limit": cap, "lookback_days": 30},
        config_file=tmp_path / "other.json",
        rerun_from=None,
        transcript_service="local",
        use_file_mode=False,
        reuse_existing_transcript=False,
        fill_limit=fill_limit,
        base_config=SimpleNamespace(temp_dir=tmp_path),
        service_container=SimpleNamespace(firebase_service=None),
        since=since,
    )
    assert [call.args[0]["title"] for call in processor.process_episode.call_args_list] == expected


@pytest.mark.parametrize(
    "show, expected",
    [
        ({"name": "財報狗", "lookback_days": 30}, ["2d"]),
        ({"name": "財報狗"}, ["2d"]),  # registry fallback: the bundled window applies
        ({"name": "財報狗", "lookback_days": 90}, ["2d", "60d"]),
        ({"name": "no window configured"}, ["2d", "60d", "120d"]),
    ],
)
def test_watcher_uses_the_same_window_as_the_scheduled_ingest(monkeypatch, show, expected):
    from src import watcher
    from src.service import upload_to_firebase

    monkeypatch.setattr(feed_source, "fetch_feed_episodes", lambda show: _aged_feed(2, 60, 120, 150))
    firebase = Mock()
    firebase.get_episode_by_fields.return_value = None
    monkeypatch.setattr(upload_to_firebase, "FirebaseService", Mock(return_value=firebase))
    assert [ep["title"] for ep in watcher._find_new_episodes(show, limit=3)] == expected


@pytest.mark.parametrize("limit", [0, -1])
@pytest.mark.parametrize("feed", [[{"title": str(i)} for i in range(200)], _aged_feed(1, 2)])
def test_a_zero_watcher_cap_selects_nothing(monkeypatch, limit, feed):
    from src import watcher
    from src.service import upload_to_firebase

    monkeypatch.setattr(feed_source, "fetch_feed_episodes", lambda show: feed)
    firebase = Mock()
    firebase.get_episode_by_fields.return_value = None
    monkeypatch.setattr(upload_to_firebase, "FirebaseService", Mock(return_value=firebase))
    assert watcher._find_new_episodes({"name": "財報狗"}, limit=limit) == []
