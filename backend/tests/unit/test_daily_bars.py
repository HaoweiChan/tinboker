"""Chart bars from Postgres with the upstream filling the tail (services/daily_bars.py).

Background, measured 2026-09-17: a Massive 429 storm after a deploy emptied NVDA's chart
while stock_daily_ohlc held the same year of bars (TW identical to FinMind, US identical to
Massive to the half-cent — except 2026-09-01, stored mid-session for four US tickers)."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.dialects import postgresql

from src.services import daily_bars
from src.services.data_collection_service import DataCollectionService, HistoryUnavailableError
from src.services.finmind_service import FinMindAPIError, FinMindAPIService
from src.services.massive_service import MassiveAPIError


def _bars(start: str, n: int, close: float = 100.0):
    d0 = datetime.strptime(start, "%Y-%m-%d")
    return [{"date": (d0 + timedelta(days=i)).strftime("%Y-%m-%d"), "open": close, "high": close + 1,
             "low": close - 1, "close": close + i, "volume": 1000} for i in range(n)]


# ── pure planning ──────────────────────────────────────────────────────────

def test_covers_allows_a_holiday_run_at_the_window_start():
    assert daily_bars.covers(_bars("2025-09-24", 3), "2025-09-17")      # 7 days late: covered
    assert not daily_bars.covers(_bars("2025-10-10", 3), "2025-09-17")  # 23 days late: not
    assert not daily_bars.covers([], "2025-09-17")


def test_us_always_refetches_a_two_week_tail_to_heal_intraday_rows():
    stored = _bars("2025-09-17", 355)  # last stored 2026-09-06
    assert daily_bars.fetch_from(stored, "2025-09-17", "2026-09-17", us=True) == "2026-09-03"
    # a store that stopped long ago still resumes from its own last day
    old = _bars("2025-09-17", 300)     # last stored 2026-07-13
    assert daily_bars.fetch_from(old, "2025-09-17", "2026-09-17", us=True) == old[-1]["date"]


def test_tw_only_fetches_what_is_newer_than_the_store():
    stored = _bars("2025-09-17", 364)  # last stored 2026-09-15
    assert daily_bars.fetch_from(stored, "2025-09-17", "2026-09-17", us=False) == "2026-09-15"


def test_without_coverage_the_whole_window_is_fetched():
    assert daily_bars.fetch_from(_bars("2026-06-01", 50), "2025-09-17", "2026-09-17", us=True) == "2025-09-17"


def test_merge_lets_the_upstream_win_shared_dates():
    stored = _bars("2026-09-01", 3, close=10.0)
    fetched = [{**stored[0], "close": 99.0}, {**stored[2], "date": "2026-09-04", "close": 7.0}]
    merged = daily_bars.merge(stored, fetched)
    assert [(b["date"], b["close"]) for b in merged] == [
        ("2026-09-01", 99.0), ("2026-09-02", 11.0), ("2026-09-03", 12.0), ("2026-09-04", 7.0)]


# ── write-back ─────────────────────────────────────────────────────────────

def test_write_back_upserts_closed_sessions_only(monkeypatch):
    executed = []

    class _Db:
        def execute(self, stmt):
            executed.append(stmt)

        def commit(self):
            pass

    monkeypatch.setattr(daily_bars, "get_session", lambda: iter([_Db()]))
    today_ny = datetime.now(timezone.utc).astimezone(daily_bars_ny()).strftime("%Y-%m-%d")
    bars = [{"date": "2026-09-01", "open": 1, "high": 2, "low": 1, "close": 1.5, "volume": 10},
            {"date": "2099-01-01", "open": 1, "high": 2, "low": 1, "close": 1.5, "volume": 10},  # not traded yet
            {"date": today_ny, "open": 1, "high": 2, "low": 1, "close": 1.5, "volume": 10}]
    from src.services.stock_close_refresh import close_is_final

    n = daily_bars.write_bars("NVDA", bars, source="massive")
    compiled = executed[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "ON CONFLICT (ticker, date) DO UPDATE" in sql and "trading_value" not in sql.split("DO UPDATE")[1]
    dates = {v for k, v in compiled.params.items() if k.startswith("date")}
    assert "2026-09-01" in dates and "2099-01-01" not in dates
    # today's bar is written only once the 16:00 New York session has closed
    assert (today_ny in dates) == close_is_final("NVDA", today_ny) and n == len(dates)


def daily_bars_ny():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York")


# ── wiring in DataCollectionService ────────────────────────────────────────

def _service():
    massive, finmind = Mock(), Mock()
    return DataCollectionService(massive_service=massive, finmind_service=finmind), massive, finmind


def _agg(date: str, close: float):
    ts = int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=daily_bars_ny()).timestamp() * 1000)
    return SimpleNamespace(timestamp=ts, open=close, high=close, low=close, close=close, volume=5)


def test_us_chart_reads_the_store_and_asks_massive_for_the_tail_only(monkeypatch):
    svc, massive, _ = _service()
    stored = _bars("2025-09-18", 350)  # covers the 1Y window
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: stored)
    written = []
    monkeypatch.setattr(daily_bars, "write_bars", lambda t, b, source: written.append((t, b, source)))
    massive.client.list_aggs.return_value = [_agg(stored[-1]["date"], 555.0)]

    history = SimpleNamespace(day=[], add_record=lambda r: history.day.append(r))
    svc._fill_us_daily("NVDA", history, "2025-09-17", "2026-09-17", 415)

    kwargs = massive.client.list_aggs.call_args.kwargs
    assert kwargs["from_"] >= "2026-09-01"  # a tail, not the whole year
    assert len(history.day) == 350 and history.day[-1].close == 555.0  # fetched value wins
    assert written and written[0][2] == "massive"


def test_us_chart_survives_a_massive_failure_on_stored_bars(monkeypatch):
    svc, massive, _ = _service()
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: _bars("2025-09-18", 350))
    monkeypatch.setattr(daily_bars, "write_bars", lambda *a, **k: pytest.fail("nothing to write"))
    massive.client.list_aggs.side_effect = RuntimeError("too many 429 error responses")

    history = SimpleNamespace(day=[], add_record=lambda r: history.day.append(r))
    svc._fill_us_daily("NVDA", history, "2025-09-17", "2026-09-17", 415)
    assert len(history.day) == 350


def test_us_failure_without_stored_coverage_still_raises(monkeypatch):
    svc, massive, _ = _service()
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: [])
    massive.client.list_aggs.side_effect = RuntimeError("429")
    history = SimpleNamespace(day=[], add_record=lambda r: history.day.append(r))
    with pytest.raises(RuntimeError):
        svc._fill_us_daily("NVDA", history, "2025-09-17", "2026-09-17", 415)


def test_tw_chart_asks_finmind_only_after_the_last_stored_day_and_never_writes(monkeypatch):
    svc, _, finmind = _service()
    stored = _bars("2025-09-18", 350)
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: stored)
    monkeypatch.setattr(daily_bars, "write_bars", lambda *a, **k: pytest.fail("TW store is fed by TWSE/TPEx"))
    finmind.get_daily_aggregates.return_value = []
    history = SimpleNamespace(day=[], add_record=lambda r: history.day.append(r))
    svc._fetch_finmind_daily_aggregates("2330", history, timeframe="1Y")
    assert finmind.get_daily_aggregates.call_args.kwargs["from_date"] == stored[-1]["date"]
    assert len(history.day) == 350


def test_provider_failure_falls_back_to_stored_bars_flagged_uncacheable(monkeypatch):
    svc, massive, _ = _service()
    massive.get_ticker_details.side_effect = MassiveAPIError("Could not fetch ticker details for NVDA")
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: _bars("2025-09-18", 250))
    monkeypatch.setattr(daily_bars, "display_name", lambda t: "輝達")
    stock = svc.collect_stock_data("NVDA", timeframe="1Y")
    assert stock and stock.from_stored_bars
    assert stock.metadata.stock_name == "輝達" and len(stock.stock_price_history.day) == 250
    assert stock.price == 100.0 + 249
    # intraday views don't fall back — a year of daily bars is not what they draw
    assert svc.collect_stock_data("NVDA", timeframe="1H") is None


@pytest.mark.asyncio
async def test_stock_service_serves_but_never_caches_a_stored_bar_fallback(monkeypatch):
    from unittest.mock import AsyncMock, patch
    from src.services.stock import StockService

    svc, massive, _ = _service()
    massive.get_ticker_details.side_effect = MassiveAPIError("429")
    # Dated from today backwards: a fixed start date drifts out of the 1Y window the
    # service filters on, and the test started failing on the day it aged past a year.
    recent = (datetime.now() - timedelta(days=249)).strftime("%Y-%m-%d")
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: _bars(recent, 250))
    monkeypatch.setattr(daily_bars, "display_name", lambda t: None)
    service = StockService(data_collection_service=svc)
    with patch("src.services.stock.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("src.services.stock.cache_set", new_callable=AsyncMock) as cache_set:
        detail = await service.get_stock_info_async("NVDA", timeframe="1Y")
    assert detail is not None and len(detail.chartData) == 250
    cache_set.assert_not_awaited()


# ── one-off repair ─────────────────────────────────────────────────────────

class _FlakyClient:
    """list_aggs that 429s for tickers in ``fail`` (``times`` times each)."""

    def __init__(self, fail=(), times=1):
        self.fail, self.times, self.calls = dict.fromkeys(fail, times), times, []

    def list_aggs(self, ticker, **kw):
        self.calls.append((ticker, kw["from_"], kw["to"]))
        if self.fail.get(ticker, 0) > 0:
            self.fail[ticker] -= 1
            raise RuntimeError("too many 429 error responses")
        return [_agg("2026-07-24", 180.0), _agg("2026-09-01", 459.61)]


@pytest.mark.asyncio
async def test_repair_refetches_every_stored_us_ticker_and_upserts(monkeypatch):
    monkeypatch.setattr(daily_bars, "us_tickers_in_store", lambda: ["AMD", "MSFT", "NVDA"])
    written = []
    monkeypatch.setattr(daily_bars, "write_bars", lambda t, b, source: written.append((t, [x["date"] for x in b])) or len(b))
    client = _FlakyClient(fail=["MSFT"], times=1)   # one 429, then fine
    state = await daily_bars.repair_us_bars(days=400, gap_seconds=0, backoff_seconds=0, massive=SimpleNamespace(client=client))
    assert state["running"] is False and state["done"] == 3 and state["failed"] == []
    assert [t for t, _ in written] == ["AMD", "MSFT", "NVDA"]
    assert written[0][1] == ["2026-07-24", "2026-09-01"]  # the gap and the intraday row come back
    assert [c[0] for c in client.calls].count("MSFT") == 2  # retried once
    assert state["written"] == 6


@pytest.mark.asyncio
async def test_repair_records_a_ticker_that_fails_twice_and_carries_on(monkeypatch):
    monkeypatch.setattr(daily_bars, "us_tickers_in_store", lambda: ["AMD", "NVDA"])
    monkeypatch.setattr(daily_bars, "write_bars", lambda t, b, source: len(b))
    state = await daily_bars.repair_us_bars(gap_seconds=0, backoff_seconds=0, massive=SimpleNamespace(client=_FlakyClient(fail=["AMD"], times=2)))
    assert state["done"] == 2 and [f["ticker"] for f in state["failed"]] == ["AMD"] and state["written"] == 2


@pytest.mark.asyncio
async def test_repair_endpoint_starts_one_job_only(monkeypatch):
    import asyncio
    from src.routers import admin_stock_bars

    gate = asyncio.Event()
    starts = []

    async def _slow(days):
        starts.append(days)
        await gate.wait()
        return {}

    monkeypatch.setattr(daily_bars, "repair_us_bars", _slow)
    monkeypatch.setattr(admin_stock_bars, "_task", None)
    first = await admin_stock_bars.start_repair(days=400, _=None)
    second = await admin_stock_bars.start_repair(days=400, _=None)
    await asyncio.sleep(0)
    assert first["started"] is True and second["started"] is False and starts == [400]
    gate.set()
    await admin_stock_bars._task


@pytest.mark.parametrize("timeframe, dates", [
    ("1W", ["2025-12-29", "2026-01-05"]),
    ("1M", ["2025-12-01", "2026-01-01"]),
])
def test_aggregate_calendar_periods_preserves_ohlcv(timeframe, dates):
    bars = [
        {"date": "2025-12-31", "open": 10, "high": 15, "low": 9, "close": 12, "volume": 100},
        {"date": "2026-01-02", "open": 12, "high": 18, "low": 11, "close": 16, "volume": 200},
        {"date": "2026-01-05", "open": 16, "high": 17, "low": 8, "close": 9, "volume": 300},
    ]
    result = daily_bars.aggregate(list(reversed(bars)), timeframe)
    assert [b["date"] for b in result] == dates
    if timeframe == "1W":
        assert result[0] == dict(date=dates[0], open=10, high=18, low=9, close=16, volume=300)
        assert result[1] == {**bars[2], "date": dates[1]}
    else:
        assert result[0] == {**bars[0], "date": dates[0]}
        assert result[1] == dict(date=dates[1], open=12, high=18, low=8, close=9, volume=500)
    assert bars[0]["date"] == "2025-12-31"


@pytest.mark.parametrize("ticker", ["MU", "2330"])
@pytest.mark.parametrize("timeframe", ["1W", "1M"])
@pytest.mark.asyncio
async def test_period_chart_uses_partial_daily_store_without_provider_calls(monkeypatch, ticker, timeframe):
    from unittest.mock import AsyncMock, patch
    from src.services.stock import StockService

    svc, massive, finmind = _service()
    # Only a few sessions exist, nowhere near the requested five/ten-year window.
    bars = _bars("2026-01-05", 3)
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: bars)
    monkeypatch.setattr(daily_bars, "display_name", lambda t: t)
    with patch("src.services.stock.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("src.services.stock.cache_set", new_callable=AsyncMock):
        detail = await StockService(svc).get_stock_info_async(ticker, timeframe=timeframe)
    assert detail is not None and len(detail.chartData) == 1
    assert detail.chartData[0].price == 102
    assert detail.price == 102
    assert detail.changePercent == pytest.approx(100 / 101)
    assert massive.mock_calls == []
    assert finmind.mock_calls == []


def test_stored_period_pagination_uses_exclusive_market_date(monkeypatch):
    svc, massive, _ = _service()
    read = Mock(return_value=_bars("2026-01-02", 1))
    massive.client.list_aggs.return_value = _raw()
    monkeypatch.setattr(daily_bars, "read_bars", read)
    monkeypatch.setattr(daily_bars, "display_name", lambda t: t)
    before = int(datetime(2026, 1, 5, tzinfo=daily_bars_ny()).timestamp() * 1000)
    stock = svc.collect_stock_data("MU", timeframe="1W", before=before)
    assert stock is not None
    assert read.call_args.args[2] == "2026-01-04"
    assert stock.stock_price_history.day[0].date == "2025-12-29"


@pytest.mark.parametrize("timeframe", ["1W", "1M"])
@pytest.mark.parametrize("before", [None, 1768003200000])
def test_tw_cold_store_aggregates_provider_daily_bars(monkeypatch, timeframe, before):
    monkeypatch.setattr(daily_bars, "display_name", lambda t: t)
    svc, _, finmind = _service()
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: [])
    bars = _bars("2026-01-05", 3)
    finmind.get_daily_aggregates.return_value = [
        {**bar, "timestamp": int(datetime.strptime(bar["date"], "%Y-%m-%d")
                                .replace(tzinfo=timezone.utc).timestamp() * 1000)}
        for bar in bars
    ]
    if before:
        history = svc.collect_stock_data("2330", timeframe=timeframe, before=before).stock_price_history
    else:
        history = SimpleNamespace(day=[], add_record=lambda r: history.day.append(r))
        svc._fetch_finmind_daily_aggregates("2330", history, timeframe=timeframe)
    assert len(history.day) == 1
    assert history.day[0].open == 100
    assert history.day[0].close == 102
    assert history.day[0].Trading_Volume == 3000
    assert history.day[0].date == ("2026-01-05" if timeframe == "1W" else "2026-01-01")


def test_stored_period_chart_survives_display_name_failure(monkeypatch):
    svc, massive, finmind = _service()
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: _bars("2026-01-05", 3))
    monkeypatch.setattr(daily_bars, "display_name", Mock(side_effect=RuntimeError("metadata unavailable")))
    stock = svc.collect_stock_data("MU", timeframe="1W")
    assert stock is not None and stock.metadata.stock_name == "MU"
    assert len(stock.stock_price_history.day) == 1 and stock.price == 102
    assert massive.mock_calls == finmind.mock_calls == []


# ── older chart pages (issue #662) ─────────────────────────────────────────
#
# Measured on dev 2026-12-24: 00981A asked for bars before its first bar got that same bar
# back every time, so the chart never stopped asking; NVDA got a 404 because the minute
# budget was spent, so the chart stopped for good.

def _ms(date: str, tz) -> int:
    return int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=tz).timestamp() * 1000)


def _raw(*aggs, **body):
    """A Massive HTTP 200 as list_aggs(raw=True) returns it."""
    rows = [{"t": a.timestamp, "o": a.open, "h": a.high, "l": a.low, "c": a.close, "v": a.volume} for a in aggs]
    body = {"status": "OK", "resultsCount": len(rows), **({"results": rows} if rows else {}), **body}
    return SimpleNamespace(status=200, headers={}, data=json.dumps(body).encode())


@pytest.fixture
def empty_store(monkeypatch):
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: [])
    monkeypatch.setattr(daily_bars, "display_name", lambda t: t)


def test_tw_page_excludes_the_bar_it_was_asked_from_and_ends(empty_store):
    svc, _, finmind = _service()
    finmind.get_daily_aggregates.return_value = []
    assert svc.collect_stock_data("00981A", timeframe="1D", before=_ms("2025-05-27", timezone.utc)) is None
    assert finmind.get_daily_aggregates.call_args.kwargs["to_date"] == "2025-05-26"


def test_us_page_costs_one_upstream_call_and_excludes_the_bar_it_was_asked_from(empty_store):
    svc, massive, _ = _service()
    massive.client.list_aggs.return_value = _raw(_agg("2025-05-29", 139.0), _agg("2025-05-30", 135.0))
    stock = svc.collect_stock_data("NVDA", timeframe="1D", before=_ms("2025-06-02", daily_bars_ny()))
    assert [b.date for b in stock.stock_price_history.day] == ["2025-05-29", "2025-05-30"]
    assert massive.client.list_aggs.call_args.kwargs["to"] == "2025-06-01"
    assert len(massive.mock_calls) == 1  # no details, snapshot or financials


def test_page_covered_by_the_store_makes_no_upstream_call(monkeypatch):
    svc, massive, finmind = _service()
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: _bars("2024-06-01", 365))
    monkeypatch.setattr(daily_bars, "display_name", lambda t: t)
    for ticker, tz in (("NVDA", daily_bars_ny()), ("2330", timezone.utc)):
        stock = svc.collect_stock_data(ticker, timeframe="1D", before=_ms("2025-06-01", tz))
        assert len(stock.stock_price_history.day) == 365
    assert massive.mock_calls == [] and finmind.mock_calls == []


def test_past_the_massive_plan_window_is_the_end_of_history(empty_store):
    svc, massive, _ = _service()
    massive.client.list_aggs.side_effect = RuntimeError(
        '{"status":"NOT_AUTHORIZED","message":"Your plan doesn\'t include this data timeframe."}')
    assert svc.collect_stock_data("NVDA", timeframe="1D", before=_ms("2024-12-24", daily_bars_ny())) is None


@pytest.mark.parametrize("stored", [
    [("2024-05-28", 1)],                       # only the far end: 2330 on review of #1040
    [("2024-05-28", 100), ("2025-04-01", 56)],  # a hole in the middle
    [("2025-04-01", 56)],                      # only the recent end
])
def test_a_store_with_a_hole_is_filled_by_one_request(monkeypatch, stored):
    svc, _, finmind = _service()
    held = [bar for start, n in stored for bar in _bars(start, n)]
    monkeypatch.setattr(daily_bars, "read_bars", lambda *a: held)
    monkeypatch.setattr(daily_bars, "display_name", lambda t: t)
    finmind.get_daily_aggregates.return_value = _bars("2024-05-28", 364)
    stock = svc.collect_stock_data("2330", timeframe="1D", before=_ms("2025-05-27", timezone.utc))
    days = [b.date for b in stock.stock_price_history.day]
    assert (len(days), days[0], days[-1]) == (364, "2024-05-28", "2025-05-26")
    finmind.get_daily_aggregates.assert_called_once()


def test_gapless_allows_the_longest_market_closure():
    # TW 2026: closed after 02-11, open again on 02-23
    bars = _bars("2026-01-05", 38) + _bars("2026-02-23", 30)
    assert bars[37]["date"] == "2026-02-11"
    assert daily_bars.gapless(bars, "2026-01-02", "2026-03-26")
    assert not daily_bars.gapless(bars, "2026-01-02", "2026-05-01")
    assert not daily_bars.gapless([], "2026-01-02", "2026-01-05")


@pytest.mark.parametrize("zone", ["UTC", "Asia/Taipei", "America/New_York"])
def test_tw_page_keeps_the_trading_date_in_any_host_time_zone(monkeypatch, empty_store, zone):
    import time

    finmind = FinMindAPIService.__new__(FinMindAPIService)
    row = {"date": "2025-05-26", "open": 1, "max": 2, "min": 1, "close": 2, "Trading_Volume": 5}
    monkeypatch.setattr(finmind, "_make_request", lambda params: {"status": 200, "data": [row]}, raising=False)
    svc = DataCollectionService(massive_service=Mock(), finmind_service=finmind)
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        page = svc.collect_stock_data("2330", timeframe="1D", before=1748304000000)
    finally:
        monkeypatch.undo()
        time.tzset()
    bar = page.stock_price_history.day[0]
    assert (bar.date, bar.timestamp) == ("2025-05-26", _ms("2025-05-26", timezone.utc))


@pytest.mark.parametrize("stamp_tz", ["America/New_York", "UTC"])
@pytest.mark.parametrize("day", ["2026-07-06", "2026-12-07"])  # Mondays, summer and winter time
def test_us_bar_keeps_its_session_date_however_massive_stamps_midnight(stamp_tz, day):
    # From 2026-12-07 every US bar was dated a day early: NVDA had bars on three Sundays.
    from zoneinfo import ZoneInfo

    agg = SimpleNamespace(timestamp=_ms(day, ZoneInfo(stamp_tz)), open=1, high=1, low=1, close=1, volume=1)
    client = Mock(**{"list_aggs.return_value": [agg]})
    assert [b["date"] for b in daily_bars.fetch_us_bars(client, "NVDA", day, day, 1)] == [day]


def test_other_refusals_are_not_the_end_of_history(empty_store):
    svc, massive, finmind = _service()
    denied = RuntimeError('{"status":"NOT_AUTHORIZED","message":"Unknown API Key"}')
    massive.client.list_aggs.side_effect = denied
    finmind.get_daily_aggregates.side_effect = denied
    for ticker in ("NVDA", "2330"):
        with pytest.raises(HistoryUnavailableError):
            svc.collect_stock_data(ticker, timeframe="1D", before=1748736000000)


def test_upstream_failure_is_not_the_end_of_history(empty_store):
    svc, massive, finmind = _service()
    massive.client.list_aggs.side_effect = MassiveAPIError("Massive minute budget spent")
    finmind.get_daily_aggregates.side_effect = FinMindAPIError("quota")
    for ticker in ("NVDA", "2330"):
        with pytest.raises(HistoryUnavailableError):
            svc.collect_stock_data(ticker, timeframe="1D", before=1748736000000)


@pytest.mark.parametrize("body, outcome", [
    (_raw(_agg("2025-05-30", 135.0)).data, ["2025-05-30"]),
    (_raw(_agg("2025-05-30", 135.0), status="DELAYED").data, ["2025-05-30"]),
    (_raw().data, None),
    (b'{"status":"ERROR","error":"quota"}', HistoryUnavailableError),
    (b'{"status":"NOT_AUTHORIZED","message":"Unknown API Key"}', HistoryUnavailableError),
    (b"{}", HistoryUnavailableError),
    (b"<html>gateway</html>", HistoryUnavailableError),
    (_raw(resultsCount=7).data, HistoryUnavailableError),
    (_raw(results=[{"t": 1748577600000}]).data, HistoryUnavailableError),
    (_raw(_agg("2025-05-30", 135.0), next_url="https://api.example/next").data, HistoryUnavailableError),
])
def test_massive_200_responses_through_the_real_sdk(empty_store, body, outcome):
    from massive import RESTClient

    client = RESTClient(api_key="test")
    client.client = Mock()
    client.client.request.side_effect = [SimpleNamespace(status=200, headers={}, data=body)]
    svc = DataCollectionService(massive_service=SimpleNamespace(client=client), finmind_service=Mock())
    args = dict(ticker="NVDA", timeframe="1D", before=_ms("2025-06-02", daily_bars_ny()))
    if outcome is HistoryUnavailableError:
        with pytest.raises(HistoryUnavailableError):
            svc.collect_stock_data(**args)
    else:
        stock = svc.collect_stock_data(**args)
        assert (stock and [b.date for b in stock.stock_price_history.day]) == outcome
    client.client.request.assert_called_once()


def _finmind_page(monkeypatch, *rows):
    finmind = FinMindAPIService.__new__(FinMindAPIService)
    monkeypatch.setattr(finmind, "_make_request", lambda params: {"status": 200, "data": list(rows)}, raising=False)
    svc = DataCollectionService(massive_service=Mock(), finmind_service=finmind)
    page = svc.collect_stock_data("1538", timeframe="1D", before=_ms("2025-06-03", timezone.utc))
    return page and [(b.date, b.close) for b in page.stock_price_history.day]


def _finmind_row(date, price):
    return {"date": date, "open": price, "max": price, "min": price, "close": price, "Trading_Volume": 1}


def test_finmind_page_keeps_only_real_bars_inside_the_window(monkeypatch, empty_store):
    # 1538 had 39 all-zero sessions in 2025; they are normal, not a malformed response
    good, halted, late = _finmind_row("2025-05-29", 28.0), _finmind_row("2025-06-02", 0.0), _finmind_row("2025-06-03", 29.0)
    assert _finmind_page(monkeypatch, good, halted, late) == [("2025-05-29", 28.0)]
    assert _finmind_page(monkeypatch, halted) is None
    for bad in ([late], [good, {"date": "2025-06-02"}]):
        with pytest.raises(HistoryUnavailableError):
            _finmind_page(monkeypatch, *bad)


def test_intraday_views_do_not_page_into_daily_bars():
    svc, massive, finmind = _service()
    for ticker in ("NVDA", "2330"):
        assert svc.collect_stock_data(ticker, timeframe="1H", before=1748736000000) is None
    assert massive.mock_calls == [] and finmind.mock_calls == []


def test_finmind_strict_tells_a_failed_request_from_an_empty_one(monkeypatch):
    svc = FinMindAPIService.__new__(FinMindAPIService)
    monkeypatch.setattr(svc, "_make_request", lambda params: None, raising=False)
    assert svc.get_daily_aggregates("2330") == []
    with pytest.raises(FinMindAPIError):
        svc.get_daily_aggregates("2330", strict=True)
    for malformed in ({"status": 200, "data": None}, {"status": 200},
                      {"status": 200, "data": [{"date": "not-a-date", "open": 1, "max": 1, "min": 1, "close": 1}]},
                      {"status": 200, "data": [{"date": "2025-06-02"}]},
                      {"status": 200, "data": [{"date": "2025-06-02", "open": 1, "max": 1, "min": 1, "close": None}]}):
        monkeypatch.setattr(svc, "_make_request", lambda params: malformed, raising=False)
        assert svc.get_daily_aggregates("2330") == []
        with pytest.raises((FinMindAPIError, KeyError, TypeError, ValueError)):
            svc.get_daily_aggregates("2330", strict=True)
    monkeypatch.setattr(svc, "_make_request", lambda params: {"status": 200, "data": []}, raising=False)
    assert svc.get_daily_aggregates("2330", strict=True) == []


@pytest.mark.parametrize("upstream, status", [
    (lambda **k: _raw(_agg("2025-05-30", 135.0)), 200),
    (lambda **k: _raw(), 404),
    (Mock(side_effect=MassiveAPIError("Massive minute budget spent")), 503),
])
def test_older_page_status_codes(monkeypatch, empty_store, upstream, status):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.routers import stock as router
    from src.services.stock import StockService

    svc, massive, _ = _service()
    massive.client.list_aggs = upstream
    monkeypatch.setattr(router, "stock_service", StockService(data_collection_service=svc))
    monkeypatch.setattr(router, "_canonical_tw_ticker", lambda t: t)
    app = FastAPI()
    app.include_router(router.router)
    # 1Y: the service's date filter counts back from today and must not empty an old page
    r = TestClient(app).get("/api/stocks/NVDA", params={"timeframe": "1Y", "before": 1748736000000})
    assert r.status_code == status
    if status == 200:
        assert [p["date"] for p in r.json()["chartData"]] == ["2025-05-30"]
