"""
Mention sync + post-mention performance snapshots (TKB-001).

Derives content_mentions rows from the two mention sources the pipelines
already produce — the mirrored ticker_insights docs (per-episode LLM ticker
extraction) and episode sector_exposures (deterministic alias matching) — then
computes 1D/5D/20D/60D trading-day returns from the warm stock_daily_closes
table. Mentions sync on ingest; performance snapshots remain periodic.
"""
import asyncio
import json
import logging
import math
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, List, Optional

from sqlalchemy import and_, case, or_, text
from sqlalchemy.orm import Session

from src.database.postgres import get_session
from src.database.models import (
    ContentMention,
    SectorPerformanceSnapshot,
    StockDailyClose,
    StockDailyOHLC,
    TickerPerformanceSnapshot,
)
from src.utils.market import infer_market, market_date

logger = logging.getLogger(__name__)

# Trading-day windows required by TKB-001 (rN = Nth trading day after baseline).
TRADING_WINDOWS = (1, 5, 20, 60)

# 60 trading days ≈ 85–90 calendar days; past this a window that is still missing
# probably never fills, so the mention only gets the capacity younger ones leave over.
RECOMPUTE_HORIZON_DAYS = 130

# These tickers have a stock_daily_ohlc bar on every session of their market, so their
# dates are the trading calendar (2330 from 2025-08-04, AAPL from 2019-11-05).
CALENDAR_TICKER = {"TW": "2330", "US": "AAPL"}

# How far back each sync cycle looks for new mentions.
SYNC_LOOKBACK_DAYS = 400
_MACRO_CLAIM_KEYS = ("display_name", "level_quoted", "direction_expected", "claim", "reasons",
                     "implication", "time_horizon", "quote", "start_time_s", "confidence")

# The pipeline's LLM ticker extractor doesn't emit a per-row confidence yet, so
# stamp a constant; sector exposures carry their own (alias match = 1.0).
LLM_TICKER_CONFIDENCE = 0.9

# Equal-weight sector returns are averaged over at most this many members.
MAX_SECTOR_MEMBERS = 10

# stock_daily_ohlc holds UNADJUSTED closes. A one-day close ratio outside this band
# can't be a TW move (±10% limit) — it's a split, capital change or bad tick (6669
# went 7800 -> 2610 on its 2026-09-02 3-for-1), so windows across it are NULLed.
# ponytail: no index cross-check (TW's limit makes one moot) and no split-factor
# back-adjustment (several breaks are one-day glitches that reverse); a real >60%
# US move is dropped too. Back-adjust from TWSE/TPEx reference prices if that bites.
PRICE_BREAK_BAND = (0.6, 1.6)

# 60 trading days fit in ~92 calendar days even across Lunar New Year.
PRICE_BREAK_REACH_DAYS = 100


def _canonical_ticker(raw: str) -> str:
    return (raw or "").upper().replace(".TW", "").strip()


def _parse_iso(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _parse_start_s(reasons: Any) -> Optional[float]:
    """First reason's start_time as seconds. The pipeline writes numbers in
    milliseconds (regen/schemas.py: "int — ms"); older docs carry H:MM:SS."""
    if isinstance(reasons, str):
        try:
            reasons = json.loads(reasons)
        except ValueError:
            return None
    if not isinstance(reasons, list) or not reasons:
        return None
    raw = reasons[0].get("start_time") if isinstance(reasons[0], dict) else None
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) / 1000.0
    text = str(raw).strip()
    try:
        if ":" not in text:  # a few docs stringify the ms integer ("3695725")
            return float(text) / 1000.0
        secs = 0.0
        for part in text.split(":"):
            secs = secs * 60 + float(part)
        return secs
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Source 1: ticker mentions from the pipeline-written ticker_insights table
# ---------------------------------------------------------------------------

def _fetch_recent_insight_rows(days: int) -> List[dict]:
    """Recent ticker_insights docs via the same read path /api/ticker-insights
    uses (Postgres mirror, or Firestore when the mirror flag is off). The flat
    public.ticker_insights table this used to query never existed on the VPS."""
    from src.services.postgres_mirror_service import content_read_service

    cutoff = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00")
    return content_read_service().query_collection_group(
        "tickers", filters=[("podcast_launch_time", ">=", cutoff)],
    )


def _existing_keys(db: Session) -> set:
    return {k for (k,) in db.query(ContentMention.mention_key).all()}


def _delete_stale_mentions(
    db: Session, mention_type: str, current_keys: set[str], cutoff: datetime,
    episode_id: str | None = None,
) -> int:
    """Reconcile only the source window read by this pass; snapshots cascade.

    An empty source window is a failed or misconfigured read (the mirror always holds
    months of episodes), never "every mention went away" — so it deletes nothing.
    """
    if episode_id is not None:
        return db.query(ContentMention).filter(
            ContentMention.source_type == "podcast",
            ContentMention.episode_id == episode_id,
            ContentMention.mention_type == mention_type,
            ContentMention.mention_key.notin_(current_keys),
        ).delete(synchronize_session=False)
    if not current_keys:
        logger.warning("mention sync: empty %s source window, skipping stale-row cleanup", mention_type)
        return 0
    return db.query(ContentMention).filter(
        ContentMention.source_type == "podcast",
        ContentMention.mention_type == mention_type,
        ContentMention.mentioned_at >= cutoff,
        ContentMention.mention_key.notin_(current_keys),
    ).delete(synchronize_session=False)


def _lock_mention_sync(db: Session) -> None:
    # Full-window cleanup and ingest must read/write in order across environments.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                   {"key": "content-mentions-sync"})


def sync_ticker_mentions(db: Session, days: int = SYNC_LOOKBACK_DAYS) -> int:
    """Reconcile ticker mentions with current sources. Returns rows inserted.

    Existing rows follow their source: mention_start_s (heals the rows written while
    ms were stored as seconds), and the stance/thesis, which change when an episode is
    regenerated. After the first pass that is a no-op."""
    _lock_mention_sync(db)
    return _sync_ticker_rows(db, _fetch_recent_insight_rows(days), days)


def _sync_ticker_rows(
    db: Session, rows: List[dict], days: int, episode_id: str | None = None,
) -> int:
    stored_query = db.query(
        ContentMention.mention_key, ContentMention.mention_start_s,
        ContentMention.sentiment_label, ContentMention.thesis,
    )
    if episode_id is not None:
        stored_query = stored_query.filter(ContentMention.episode_id == episode_id)
    stored = {
        key: (start_s, label, thesis)
        for key, start_s, label, thesis in stored_query
    }
    seen = set(stored)
    current_keys: set[str] = set()
    inserted = healed = 0
    for row in rows:
        ticker = _canonical_ticker(row.get("ticker") or "")
        row_episode_id = (row.get("episode_id") or "").strip()
        if episode_id is not None and row_episode_id != episode_id:
            continue
        mentioned_at = _parse_iso(row.get("podcast_launch_time"))
        if not ticker or not row_episode_id or mentioned_at is None:
            continue
        key = f"{row_episode_id}:ticker:{ticker}"
        current_keys.add(key)
        start_s = _parse_start_s(row.get("reasons"))
        if key in seen:
            old_start, old_label, old_thesis = stored.get(key, (None, None, None))
            changes = {}
            if start_s is not None and old_start != start_s:
                changes["mention_start_s"] = start_s
            if row.get("sentiment_label") != old_label:
                changes["sentiment_label"] = row.get("sentiment_label")
            if row.get("bluf_thesis") != old_thesis:
                changes["thesis"] = row.get("bluf_thesis")
            if changes:
                db.query(ContentMention).filter(ContentMention.mention_key == key).update(changes)
                healed += 1
            continue
        seen.add(key)
        db.add(ContentMention(
            mention_key=key,
            episode_id=row_episode_id,
            source_type="podcast",
            podcaster=row.get("podcaster"),
            mention_type="ticker",
            ticker=ticker,
            market=infer_market(ticker),
            mentioned_at=mentioned_at,
            mention_start_s=start_s,
            confidence=LLM_TICKER_CONFIDENCE,
            extraction_method="pipeline_llm",
            sentiment_label=row.get("sentiment_label"),
            thesis=row.get("bluf_thesis"),
        ))
        inserted += 1
    # Match the midnight boundary used by the insight query, including empty results.
    cutoff = (datetime.utcnow() - timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    _delete_stale_mentions(db, "ticker", current_keys, cutoff, episode_id)
    if episode_id is None:
        db.commit()
    return inserted


# ---------------------------------------------------------------------------
# Source 2: sector mentions from episode sector_exposures
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _scan_episodes() -> tuple:
    """``(sector_records, macro_records)`` from ONE projected episode scan — the read
    path the sector board already uses, widened by one field locally so the board's own
    scans stay lean. Cached for the cycle (``run_sync_cycle`` clears it): the scan is
    ~6,800 documents and both passes want it."""
    from src.services.podcast import PodcastService

    service = PodcastService()
    docs = service.firestore_service.stream_documents_projected(
        "episodes", list(service._SECTOR_SCAN_FIELDS) + ["macro_claims"],
    )
    return _episode_records(docs)


def _episode_records(docs: List[dict]) -> tuple[List[dict], List[dict]]:
    from src.services.macro_data import SERIES
    from src.services.podcast import PodcastService

    service = PodcastService()
    records: List[dict] = []
    macro: List[dict] = []
    for doc in docs:
        if doc.get("retracted_at"):
            continue
        episode_id = doc.get("id") or ""
        if not episode_id:
            continue
        release_ms = service._dict_release_ms(doc)
        for claim in doc.get("macro_claims") or []:
            indicator = str((claim or {}).get("indicator_id") or "").upper()
            # Only indicators with a data series: anything else has no card and no page.
            if indicator in SERIES and (claim.get("claim") or "").strip():
                macro.append({
                    "episode_id": episode_id, "podcaster": doc.get("podcast_name"),
                    "mentioned_at": datetime.utcfromtimestamp(release_ms / 1000),
                    "indicator_id": indicator, **{k: claim.get(k) for k in _MACRO_CLAIM_KEYS},
                })
        for entry in doc.get("sector_exposures") or []:
            exposure_id = (entry.get("exposure_id") or "").strip()
            if not exposure_id:
                continue
            members = [
                _canonical_ticker(t.get("ticker") or "")
                for t in (entry.get("resolved_tickers") or [])
                if isinstance(t, dict) and t.get("ticker")
            ]
            records.append({
                "episode_id": episode_id,
                "podcaster": doc.get("podcast_name"),
                "exposure_id": exposure_id,
                "display_name": entry.get("display_name") or exposure_id,
                "confidence": entry.get("confidence"),
                "mentioned_at": datetime.utcfromtimestamp(release_ms / 1000),
                "members": [m for m in members if m][:MAX_SECTOR_MEMBERS],
                "mention_text": entry.get("mention_text"),
            })
    return records, macro


def _scan_sector_exposures() -> List[dict]:
    """One flat record per (episode, exposure)."""
    return _scan_episodes()[0]


def _scan_macro_claims() -> List[dict]:
    """One flat record per (episode, indicator) — the pipeline's macro_extractor output."""
    return _scan_episodes()[1]


def sync_sector_mentions(db: Session, days: int = SYNC_LOOKBACK_DAYS) -> int:
    """Reconcile sector mentions with current sources. Returns rows inserted."""
    _lock_mention_sync(db)
    try:
        records = _scan_sector_exposures()
    except Exception as e:
        logger.warning("mention sync: sector exposure scan failed: %s", e)
        db.rollback()
        return 0
    return _sync_sector_records(db, records, days)


def _sync_sector_records(
    db: Session, records: List[dict], days: int, episode_id: str | None = None,
) -> int:
    cutoff = datetime.utcnow() - timedelta(days=days)
    query = db.query(ContentMention)
    if episode_id is not None:
        query = query.filter(ContentMention.episode_id == episode_id)
    stored = {row.mention_key: row for row in query}
    seen = set(stored)
    current_keys: set[str] = set()
    inserted = 0
    for rec in records:
        if episode_id is not None and rec["episode_id"] != episode_id:
            continue
        if episode_id is None and rec["mentioned_at"] < cutoff:
            continue
        # Episodes list the same exposure_id more than once (2,179 pairs on
        # 2026-09-05); with autoflush off a per-row lookup missed those and the
        # whole pass died on the unique key at commit.
        key = f"{rec['episode_id']}:sector:{rec['exposure_id']}"
        if key in current_keys:
            continue
        current_keys.add(key)
        confidence = rec.get("confidence")
        values = {
            "display_name": rec.get("display_name"),
            "confidence": float(confidence) if confidence is not None else 1.0,
            "payload": {"members": rec.get("members") or [],
                        "mention_text": rec.get("mention_text")},
        }
        if key in seen:
            existing = stored[key]
            if _sector_members(existing) != values["payload"]["members"]:
                db.query(SectorPerformanceSnapshot).filter(
                    SectorPerformanceSnapshot.mention_id == existing.id,
                ).delete(synchronize_session=False)
            for field, value in values.items():
                if getattr(existing, field) != value:
                    setattr(existing, field, value)
            continue
        seen.add(key)
        db.add(ContentMention(
            mention_key=key,
            episode_id=rec["episode_id"],
            source_type="podcast",
            podcaster=rec.get("podcaster"),
            mention_type="sector",
            exposure_id=rec["exposure_id"],
            mentioned_at=rec["mentioned_at"],
            extraction_method="alias_match",
            **values,
        ))
        inserted += 1
    _delete_stale_mentions(db, "sector", current_keys, cutoff, episode_id)
    if episode_id is None:
        db.commit()
    return inserted


def sync_episode_mentions(episode_id: str) -> dict:
    """Reconcile one persisted episode, without scanning or pruning other episodes.

    Source read failures propagate before any deletion. An existing episode with an
    empty extraction is authoritative, so regeneration can remove all its mentions.
    """
    from src.services.postgres_mirror_service import content_read_service

    for db in get_session():
        try:
            _lock_mention_sync(db)
            reader = content_read_service()
            doc = reader.get_document("episodes", episode_id)
            if doc is None:
                raise ValueError(f"Episode {episode_id} not found")
            rows = reader.query_collection_group(
                "tickers", filters=[("episode_id", "==", episode_id)],
            )
            records, _ = _episode_records([{**doc, "id": episode_id}])
            if doc.get("retracted_at"):
                rows = []
            stats = {
                "ticker_mentions": _sync_ticker_rows(db, rows, SYNC_LOOKBACK_DAYS, episode_id),
                "sector_mentions": _sync_sector_records(db, records, SYNC_LOOKBACK_DAYS, episode_id),
            }
            db.commit()
            return stats
        except Exception:
            db.rollback()
            raise
    raise RuntimeError("Mention sync database session unavailable")


# ---------------------------------------------------------------------------
# Post-mention returns (1D / 5D / 20D / 60D trading days)
# ---------------------------------------------------------------------------

def _closes_from(db: Session, ticker: str, since: str) -> List[tuple]:
    """(date, close) pairs for a ticker from ``since`` on, ascending, from BOTH warm
    tables: ``stock_daily_closes`` (per-tracked-ticker, thin before mid-2026) and
    ``stock_daily_ohlc`` (whole TW market from the TWSE/TPEx history feeds, plus the
    yfinance bars the US warmers write). The close-only table wins on a shared date."""
    if infer_market(ticker) not in {"TW", "US"}:
        return []
    merged: dict[str, float] = {}
    for row in (
        db.query(StockDailyOHLC.date, StockDailyOHLC.close)
        .filter(StockDailyOHLC.ticker == ticker, StockDailyOHLC.date >= since)
        .all()
    ):
        merged[row[0]] = row[1]
    for row in (
        db.query(StockDailyClose.date, StockDailyClose.close)
        .filter(StockDailyClose.ticker == ticker, StockDailyClose.date >= since)
        .all()
    ):
        merged[row[0]] = row[1]
    # yfinance bars carry NaN closes; a NaN is a missing day, not a price.
    return sorted((d, c) for d, c in merged.items() if c is not None and math.isfinite(c))


def _is_price_break(prev: float, cur: float) -> bool:
    return prev > 0 and cur > 0 and not (PRICE_BREAK_BAND[0] <= cur / prev <= PRICE_BREAK_BAND[1])


def _sessions_after(db: Session, market: str, since: str, mention_date: str) -> List[str]:
    """The market's session dates after ``mention_date``, ascending. Empty when the
    calendar has no session between ``since`` and ``mention_date`` either: it does not
    reach back that far, so its first date would not be the first session."""
    # ponytail: one short indexed read per scored ticker; cache the dates per cycle if the
    # snapshot pass gets slow.
    dates = [d for (d,) in (
        db.query(StockDailyOHLC.date)
        .filter(StockDailyOHLC.ticker == CALENDAR_TICKER.get(market), StockDailyOHLC.date >= since)
        .order_by(StockDailyOHLC.date)
        .limit(TRADING_WINDOWS[-1] + 8)  # ``since`` is 7 days back: 8 dates at most before the first
    )]
    if not dates or dates[0] > mention_date:
        return []
    return [d for d in dates if d > mention_date]


def compute_trading_day_returns(db: Session, ticker: str, mention_date: str) -> dict:
    """Baseline close + rN percent returns for the given (ticker, mention date).

    Baseline = last close on/before mention_date (7-day lookback covers holiday
    stretches). rN = the ticker's close on the market's Nth session after mention_date.
    A window with no close on that exact session stays None: counting the ticker's own
    rows instead ran past gaps in its history, so 00981A's 60-day return for 2026-06-04
    was priced on 12-02 rather than 08-31.
    """
    out: dict[str, Any] = {"baseline_close": None, "price_break_date": None}
    for n in TRADING_WINDOWS:
        out[f"r{n}d"] = None
    window_start = (
        datetime.strptime(mention_date, "%Y-%m-%d") - timedelta(days=7)
    ).strftime("%Y-%m-%d")
    baseline: Optional[float] = None
    following: dict[str, float] = {}
    for date, close in _closes_from(db, ticker, window_start):
        if date <= mention_date:
            baseline = close
        else:
            following[date] = close
    if not baseline or baseline <= 0:
        return out
    out["baseline_close"] = baseline
    # Windows that reach the first break would compare pre- and post-split prices.
    prev = baseline
    for date, close in following.items():
        if _is_price_break(prev, close):
            out["price_break_date"] = date
            break
        prev = close
    sessions = _sessions_after(db, infer_market(ticker), window_start, mention_date)
    for n in TRADING_WINDOWS:
        if len(sessions) < n:
            break
        day = sessions[n - 1]
        if following.get(day) and not (out["price_break_date"] and day >= out["price_break_date"]):
            out[f"r{n}d"] = round((following[day] - baseline) / baseline * 100, 2)
    return out


def _mentions_needing_snapshot(db: Session, mention_type: str, snap_model, no_data_col, limit: int):
    """Up to ``limit`` mentions whose snapshot is missing, has no price data yet
    (``no_data_col`` is NULL/0 — closes may have been backfilled since) or is incomplete.

    Young mentions with a window that may have elapsed go first; the rest share what is
    left. Both groups go least recently scored first, so every needy mention gets a turn.
    Newest first did not: mentions with nothing new to score filled every cycle, and by
    2026-12-26 some 2,000 with a window ready to score had waited since early November."""
    now = datetime.utcnow()
    windows = [(n, getattr(snap_model, f"r{n}d")) for n in TRADING_WINDOWS]
    # n sessions span at least n // 5 * 7 - 2 calendar days (a Sunday mention to a Friday
    # close); one more off for the time of day. A missing snapshot has every window NULL.
    due = and_(
        ContentMention.mentioned_at >= now - timedelta(days=RECOMPUTE_HORIZON_DAYS),
        or_(*[
            and_(col.is_(None), ContentMention.mentioned_at <= now - timedelta(days=n // 5 * 7 - 3))
            for n, col in windows
        ]),
    )
    return (
        db.query(ContentMention)
        .outerjoin(snap_model, snap_model.mention_id == ContentMention.id)
        .filter(ContentMention.mention_type == mention_type)
        .filter(or_(
            snap_model.id.is_(None),
            no_data_col.is_(None),
            no_data_col == 0,
            *[col.is_(None) for _, col in windows],
        ))
        .order_by(
            case((due, 0), else_=1),
            snap_model.computed_at.asc().nullsfirst(),
            ContentMention.mentioned_at.desc(),
        )
        .limit(limit)
        .all()
    )


def compute_ticker_snapshots(db: Session, limit: int = 5000) -> int:
    """(Re)compute ticker performance snapshots for mentions that still need one."""
    mentions = _mentions_needing_snapshot(
        db, "ticker", TickerPerformanceSnapshot, TickerPerformanceSnapshot.baseline_close, limit,
    )
    for mention in mentions:
        _score_ticker_mention(db, mention)
    if mentions:
        db.commit()
    return len(mentions)


def _score_ticker_mention(db: Session, mention: ContentMention) -> None:
    snap = (
        db.query(TickerPerformanceSnapshot)
        .filter(TickerPerformanceSnapshot.mention_id == mention.id)
        .first()
    )
    mention_date = market_date(mention.mentioned_at, mention.market or infer_market(mention.ticker))
    returns = compute_trading_day_returns(db, mention.ticker, mention_date)
    if snap is None:
        snap = TickerPerformanceSnapshot(mention_id=mention.id, ticker=mention.ticker)
        db.add(snap)
    snap.mention_date = mention_date
    snap.baseline_close = returns["baseline_close"]
    snap.price_break_date = returns["price_break_date"]
    for n in TRADING_WINDOWS:
        setattr(snap, f"r{n}d", returns[f"r{n}d"])
    snap.computed_at = datetime.utcnow()


def compute_sector_snapshots(db: Session, limit: int = 5000) -> int:
    """(Re)compute sector snapshots: equal-weight average over resolved members."""
    mentions = _mentions_needing_snapshot(
        db, "sector", SectorPerformanceSnapshot, SectorPerformanceSnapshot.member_count, limit,
    )
    for mention in mentions:
        _score_sector_mention(db, mention)
    if mentions:
        db.commit()
    return len(mentions)


def _sector_members(mention: ContentMention) -> List[str]:
    return ((mention.payload or {}).get("members") or [])[:MAX_SECTOR_MEMBERS]


def _score_sector_mention(db: Session, mention: ContentMention) -> None:
    snap = (
        db.query(SectorPerformanceSnapshot)
        .filter(SectorPerformanceSnapshot.mention_id == mention.id)
        .first()
    )
    member_returns = [
        compute_trading_day_returns(db, m, market_date(mention.mentioned_at, infer_market(m)))
        for m in _sector_members(mention)
    ]
    member_returns = [r for r in member_returns if r["baseline_close"] is not None]
    if snap is None:
        snap = SectorPerformanceSnapshot(mention_id=mention.id, exposure_id=mention.exposure_id)
        db.add(snap)
    # ponytail: sector taxonomy is ic.tpex (Taiwan-only), so the row date is Taipei's.
    snap.mention_date = market_date(mention.mentioned_at, "TW")
    snap.member_count = len(member_returns)
    # A member whose window crosses a break drops out of that window's average.
    snap.price_break_date = min(
        (r["price_break_date"] for r in member_returns if r["price_break_date"]), default=None,
    )
    for n in TRADING_WINDOWS:
        vals = [r[f"r{n}d"] for r in member_returns if r[f"r{n}d"] is not None]
        setattr(snap, f"r{n}d", round(sum(vals) / len(vals), 2) if vals else None)
    snap.computed_at = datetime.utcnow()


# ---------------------------------------------------------------------------
# Re-score snapshots scored across a price break before breaks were detected
# ---------------------------------------------------------------------------

def detect_price_breaks(db: Session, since: str) -> List[tuple]:
    """(ticker, date) of every out-of-band one-day close ratio in the whole-market
    stock_daily_ohlc table from ``since`` on."""
    rows = db.execute(text(
        "SELECT ticker, date, prev, close FROM ("
        "  SELECT ticker, date, close,"
        "         LAG(close) OVER (PARTITION BY ticker ORDER BY date) AS prev"
        "  FROM stock_daily_ohlc WHERE date >= :since) t "
        "WHERE prev > 0 AND close > 0 AND (close / prev < :lo OR close / prev > :hi) "
        "ORDER BY date, ticker"
    ), {"since": since, "lo": PRICE_BREAK_BAND[0], "hi": PRICE_BREAK_BAND[1]}).all()
    # Postgres sorts NaN above every number, so NaN closes slip through the SQL filter.
    return [(t, d) for t, d, p, c in rows if math.isfinite(p) and math.isfinite(c)]


def rescore_price_break_snapshots(db: Session) -> dict:
    """Re-score snapshots whose mention sits within 60 trading days before a detected
    break and that were scored without seeing it (``price_break_date`` NULL). Scoring
    stamps the break date, so each row is re-scored once. Incomplete rows are re-scored
    by the normal pass anyway; this reaches the completed history.

    The snapshots are read once and matched to the breaks here. A query per break loaded
    every sector mention of its last 100 days each time: with 3,322 breaks, about ten
    minutes of full CPU per cycle.

    ponytail: a candidate whose break lies past its 60th close still gets the date
    stamped (the scan runs to today), so nothing loops; a break visible only in
    stock_daily_ohlc but overridden by stock_daily_closes re-scores each cycle."""
    now = datetime.utcnow()
    since = (now - timedelta(days=SYNC_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    oldest = (now - timedelta(days=SYNC_LOOKBACK_DAYS + PRICE_BREAK_REACH_DAYS)).strftime("%Y-%m-%d")
    breaks: dict[str, List[str]] = {}
    for ticker, break_date in detect_price_breaks(db, since):
        breaks.setdefault(ticker, []).append(break_date)

    def reaches_break(mention_date: str, tickers: List[str]) -> bool:
        dates = [d for t in tickers for d in breaks.get(t, ())]
        if not dates:
            return False
        last = (
            datetime.strptime(mention_date, "%Y-%m-%d") + timedelta(days=PRICE_BREAK_REACH_DAYS)
        ).strftime("%Y-%m-%d")
        return any(mention_date < d <= last for d in dates)

    def unstamped(snap_model, *columns):
        return (
            db.query(snap_model.mention_id, snap_model.mention_date, *columns)
            .join(ContentMention, ContentMention.id == snap_model.mention_id)
            .filter(snap_model.price_break_date.is_(None), snap_model.mention_date >= oldest)
            .all()
        )

    ticker_ids = [
        r.mention_id for r in unstamped(TickerPerformanceSnapshot, TickerPerformanceSnapshot.ticker)
        if reaches_break(r.mention_date, [r.ticker])
    ]
    # Members live in the mention payload, so the membership filter runs here.
    sector_ids = [
        r.mention_id for r in unstamped(SectorPerformanceSnapshot, ContentMention.payload)
        if reaches_break(r.mention_date, _sector_members(r))
    ]
    for ids, score in ((ticker_ids, _score_ticker_mention), (sector_ids, _score_sector_mention)):
        for mention in db.query(ContentMention).filter(ContentMention.id.in_(ids)).all():
            score(db, mention)
    db.commit()
    return {"price_break_ticker_rescored": len(ticker_ids), "price_break_sector_rescored": len(sector_ids)}


def sync_macro_mentions(db: Session, days: int = SYNC_LOOKBACK_DAYS) -> int:
    """Upsert macro claims into content_mentions (``mention_type="macro"``).

    ``exposure_id`` carries the indicator id — it is the indexed non-ticker subject
    column, so "every episode on US10Y" is the same query shape as a sector's.
    ``start_time_s`` is already SECONDS (the pipeline resolved it from the sentence
    index); it must NOT pass through ``_parse_start_s``, which divides by 1000.
    """
    try:
        records = _scan_macro_claims()
    except Exception as e:
        logger.warning("mention sync: macro claim scan failed: %s", e)
        return 0
    cutoff = datetime.utcnow() - timedelta(days=days)
    seen = _existing_keys(db)
    inserted = 0
    for rec in records:
        if rec["mentioned_at"] < cutoff:
            continue
        key = f"{rec['episode_id']}:macro:{rec['indicator_id']}"
        if key in seen:
            continue
        seen.add(key)
        start_s, confidence = rec.get("start_time_s"), rec.get("confidence")
        db.add(ContentMention(
            mention_key=key,
            episode_id=rec["episode_id"],
            source_type="podcast",
            podcaster=rec.get("podcaster"),
            mention_type="macro",
            exposure_id=rec["indicator_id"],
            display_name=rec.get("display_name") or rec["indicator_id"],
            mentioned_at=rec["mentioned_at"],
            mention_start_s=float(start_s) if isinstance(start_s, (int, float)) else None,
            confidence=float(confidence) if confidence is not None else 1.0,
            extraction_method="pipeline_llm",
            sentiment_label=rec.get("direction_expected"),      # UP / DOWN / FLAT / UNCLEAR
            thesis=(rec.get("claim") or "").strip(),
            payload={k: rec.get(k) for k in ("level_quoted", "reasons", "implication", "time_horizon", "quote")},
        ))
        inserted += 1
    if inserted:
        db.commit()
    return inserted


# ---------------------------------------------------------------------------
# Periodic runner
# ---------------------------------------------------------------------------

def run_sync_cycle() -> dict:
    """One full sync + snapshot pass. Sync (blocking DB/IO) — call off-loop.

    The production safety net shares a reconciliation lock with ingest callbacks;
    price-history and performance work runs after that lock is released."""
    stats = {"ticker_mentions": 0, "sector_mentions": 0, "macro_mentions": 0, "us_history_bars": 0,
             "ticker_snapshots": 0, "sector_snapshots": 0}
    _scan_episodes.cache_clear()       # one episode scan per cycle, shared by sector + macro
    for session in get_session():
        try:
            stats["ticker_mentions"] = sync_ticker_mentions(session)
        except Exception as e:
            logger.warning("mention sync: ticker mention pass failed: %s", e)
            session.rollback()
        try:
            stats["sector_mentions"] = sync_sector_mentions(session)
        except Exception as e:
            logger.warning("mention sync: sector mention pass failed: %s", e)
            session.rollback()
        try:
            stats["macro_mentions"] = sync_macro_mentions(session)
        except Exception as e:
            logger.warning("mention sync: macro mention pass failed: %s", e)
            session.rollback()
        # End the open transaction: the yfinance backfill below takes minutes, and an
        # idle-in-transaction session gets killed by Postgres before the snapshot pass.
        session.commit()
        try:
            # Closes first, so the snapshots below can score old US calls this cycle.
            from src.services.stock_close_refresh import backfill_us_mention_history
            stats["us_history_bars"] = backfill_us_mention_history()
        except Exception as e:
            logger.warning("mention sync: US history backfill failed: %s", e)
        try:
            stats["ticker_snapshots"] = compute_ticker_snapshots(session)
        except Exception as e:
            logger.warning("mention sync: ticker snapshot pass failed: %s", e)
            session.rollback()
        try:
            stats["sector_snapshots"] = compute_sector_snapshots(session)
        except Exception as e:
            logger.warning("mention sync: sector snapshot pass failed: %s", e)
            session.rollback()
        try:
            stats.update(rescore_price_break_snapshots(session))
        except Exception as e:
            logger.warning("mention sync: price-break rescore pass failed: %s", e)
            session.rollback()
        break
    return stats


async def run_periodic_mention_sync(interval_hours: float = 6.0) -> None:
    """Daily-batch loop (default every 6h, matching the close refresher so new
    closes get folded into snapshots the same day). Never raises."""
    await asyncio.sleep(180)  # let startup + close refresher settle first
    while True:
        try:
            stats = await asyncio.to_thread(run_sync_cycle)
            logger.info("mention sync cycle: %s", stats)
        except Exception as e:
            logger.warning("mention sync cycle failed: %s", e)
        await asyncio.sleep(interval_hours * 3600)
