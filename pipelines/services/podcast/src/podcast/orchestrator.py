"""Pipeline orchestrator: coordinates the full podcast processing flow."""

import json
import os
import sys
import tempfile
import traceback
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from src.pipeline import EpisodeProcessor, PipelineConfig
from src.pipeline.reconcile import reconcile_show_released_at_ms
from src.pipeline.steps import initialize_services
from src.pipeline.utils import (
    required_artifact_urls,
    required_episode_artifact_urls,
    retain_episode_audio,
)
from src.service.episode_ingest_lock import episode_ingest_lock

from .firestore_reprocessor import process_firestore_episode


def _load_podcasts_from_db() -> List[Dict] | None:
    """Load active shows from Postgres. Returns None if DB unavailable or empty."""
    try:
        import os
        db_url = os.environ.get("WIKI_DATABASE_URL")
        if not db_url:
            return None
        from shared.wiki_builder import get_show_repository
        repo = get_show_repository(db_url)
        if repo is None:
            return None
        shows = repo.list_shows(active_only=True)
        if not shows:
            return None
        print(f"Loaded {len(shows)} active show(s) from Postgres show registry")
        return [s.to_pipeline_config() for s in shows]
    except Exception as e:
        print(f"Warning: Could not load shows from DB, falling back to config file: {e}")
        return None


def _source_to_podcast(source: Dict) -> Dict:
    """Map a platform ContentSourcePublic record to the pipeline's podcast dict shape."""
    transcript_service = source.get("transcript_service")
    transcript_option = (
        {"transcript_service": transcript_service, "model": source.get("transcript_model")}
        if transcript_service
        else {}
    )
    return {
        "name": source.get("name"),
        "link": source.get("feed_url"),
        "spotify_show_link": source.get("spotify_url"),
        "transcript_option": transcript_option,
        "lookback_days": source.get("lookback_days"),
        "max_episodes": source.get("max_episodes"),
        # Legacy count field; the recency window is the real filter when lookback_days is set.
        "limit": source.get("max_episodes"),
    }


def _load_podcasts_from_platform() -> List[Dict] | None:
    """Load active podcast shows from the platform /api/sources.

    Returns None when the platform pull is disabled (TINBOKER_PLATFORM_API_URL unset)
    or unavailable, so the caller falls back to the Postgres registry / JSON config.
    """
    try:
        from shared.platform_client import fetch_sources
        items = fetch_sources("podcast")
        if not items:
            return None
        print(f"Loaded {len(items)} active podcast(s) from platform /api/sources")
        return [_source_to_podcast(s) for s in items]
    except Exception as e:
        print(f"Warning: Could not load podcasts from platform, falling back: {e}")
        return None


def load_podcasts_config(config_path: Path) -> List[Dict]:
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        podcasts = json.load(f)
    if not isinstance(podcasts, list):
        raise ValueError("Config file must contain a list of podcast objects")
    return podcasts


def create_podcast_config_mapping(config_path: Path) -> Dict[str, Dict]:
    try:
        podcasts = load_podcasts_config(config_path)
        mapping = {}
        for podcast in podcasts:
            name = podcast.get("name")
            transcript_option = podcast.get("transcript_option")
            if name and transcript_option:
                mapping[name] = transcript_option
        return mapping
    except Exception as e:
        print(f"Warning: Could not load podcast config mapping: {e}")
        return {}


class PipelineRunError(RuntimeError):
    """At least one show failed. Raised so the process exits non-zero — a scheduled run
    that accomplished nothing must not report success."""

    def __init__(self, shows: List[str]):
        super().__init__(f"{len(shows)} show(s) failed: {', '.join(shows)}")
        self.shows = shows


def run_pipeline(
    config_file: Path = Path("podcasts_tw.json"),
    rerun_from: Optional[str] = None,
    transcript_service: str = "groq",
    use_file_mode: bool = False,
    reuse_existing_transcript: bool = False,
    episode_id: Optional[str] = None,
    fill_limit: bool = False,
    only_shows: Optional[List[str]] = None,
    since: Optional[str] = None,
    skip_summarize: bool = False,
    store_audio: bool = True,
) -> None:
    """Run the full podcast processing pipeline.

    ``only_shows`` (exact show names) restricts a feed run to those shows — used
    for ad-hoc single-show ingestion (e.g. pulling one freshly-published episode)
    without processing the whole roster.
    """
    print("=" * 60)
    print("Podcast Processing Pipeline")
    print("=" * 60)
    print(f"Config file: {config_file}")
    print(f"Transcript Service: {transcript_service}")
    print(f"Mode: {'File-based' if use_file_mode else 'Streaming'}")
    print(f"Rerun from: {rerun_from if rerun_from else 'Full pipeline'}")
    if episode_id:
        print(f"Episode ID: {episode_id} (fetching from Firestore)")
    print("=" * 60)

    base_config = PipelineConfig(
        config_file=config_file,
        podcast_name="",
        podcast_link="",
        stt_service_name=transcript_service,
        rerun_from=rerun_from,
        reuse_existing_transcript=reuse_existing_transcript,
        use_file_mode=use_file_mode,
        temp_dir=Path(tempfile.gettempdir()) / "podcast_downloader" if not use_file_mode else None,
    )

    print("\nInitializing services...")
    try:
        service_container = initialize_services(base_config)
        print("All services initialized successfully\n")
    except Exception as e:
        print("\nFatal error: Service initialization failed")
        print(f"  {e}")
        print("\nPipeline terminated. Please fix the errors above and try again.")
        sys.exit(1)

    podcast_config_mapping = create_podcast_config_mapping(config_file)

    podcasts = _load_podcasts_from_platform()
    if podcasts is None:
        podcasts = _load_podcasts_from_db()
    if podcasts is None:
        try:
            podcasts = load_podcasts_config(config_file)
        except Exception as e:
            print(f"Warning: Could not load podcasts config: {e}")
            podcasts = []

    if only_shows:
        wanted = set(only_shows)
        filtered = [p for p in podcasts if p.get("name") in wanted]
        missing = wanted - {p.get("name") for p in filtered}
        if missing:
            print(f"Warning: --show name(s) not found in active roster: {sorted(missing)}")
        podcasts = filtered
        print(f"Restricted to {len(podcasts)} show(s) via --show: {[p.get('name') for p in podcasts]}")

    if episode_id:
        _handle_firestore_mode(
            episode_id=episode_id,
            config_file=config_file,
            rerun_from=rerun_from,
            transcript_service=transcript_service,
            use_file_mode=use_file_mode,
            reuse_existing_transcript=reuse_existing_transcript,
            base_config=base_config,
            service_container=service_container,
            podcast_config_mapping=podcast_config_mapping,
            podcasts=podcasts,
        )
        return

    _handle_api_mode(
        podcasts=podcasts,
        config_file=config_file,
        rerun_from=rerun_from,
        transcript_service=transcript_service,
        use_file_mode=use_file_mode,
        reuse_existing_transcript=reuse_existing_transcript,
        fill_limit=fill_limit,
        since=since,
        skip_summarize=skip_summarize,
        store_audio=store_audio,
        base_config=base_config,
        service_container=service_container,
    )


def _handle_firestore_mode(
    episode_id: str,
    config_file: Path,
    rerun_from: Optional[str],
    transcript_service: str,
    use_file_mode: bool,
    reuse_existing_transcript: bool,
    base_config: PipelineConfig,
    service_container,
    podcast_config_mapping: Dict,
    podcasts: List[Dict],
) -> None:
    if not service_container.firebase_service:
        print("Error: Cannot fetch episode from Firestore without Firebase service")
        sys.exit(1)

    common_kwargs = dict(
        config_file=config_file,
        rerun_from=rerun_from,
        transcript_service=transcript_service,
        use_file_mode=use_file_mode,
        reuse_existing_transcript=reuse_existing_transcript,
        base_config=base_config,
        service_container=service_container,
        podcast_config_mapping=podcast_config_mapping,
        podcasts=podcasts,
    )

    try:
        if episode_id.lower() == "all":
            _process_all_firestore_episodes(service_container, common_kwargs)
        else:
            _process_single_firestore_episode(episode_id, service_container, common_kwargs)
    except Exception as e:
        print(f"Error fetching/processing episode from Firestore: {e}")
        traceback.print_exc()
        sys.exit(1)


def _process_all_firestore_episodes(service_container, common_kwargs: dict) -> None:
    print("Fetching all episodes from Firestore...")
    all_episodes = service_container.firebase_service.get_all_episodes()
    if not all_episodes:
        print("No episodes found in Firestore")
        sys.exit(1)

    print(f"Found {len(all_episodes)} episode(s) in Firestore\n")
    success_count = 0
    error_count = 0

    for idx, firestore_episode in enumerate(all_episodes, 1):
        ep_id = firestore_episode.get("id")
        ep_title = firestore_episode.get("episode_title", "Unknown")
        print(f"\n{'='*60}")
        print(f"Episode {idx}/{len(all_episodes)}: {ep_title}")
        print(f"Episode ID: {ep_id}")
        print(f"{'='*60}")

        try:
            success = process_firestore_episode(firestore_episode, ep_id, **common_kwargs)
            if success:
                success_count += 1
                print(f"Episode {idx} processed successfully")
            else:
                error_count += 1
                print(f"Episode {idx} failed")
        except Exception as e:
            error_count += 1
            print(f"Error processing episode {idx}: {e}")
            traceback.print_exc()

    print(f"\n{'='*60}")
    print("Processing Summary")
    print(f"{'='*60}")
    print(f"Total episodes: {len(all_episodes)}")
    print(f"Successful: {success_count}")
    print(f"Failed: {error_count}")
    print(f"{'='*60}")
    if error_count > 0:
        sys.exit(1)


def _process_single_firestore_episode(episode_id: str, service_container, common_kwargs: dict) -> None:
    print(f"Fetching episode {episode_id} from Firestore...")
    firestore_episode = service_container.firebase_service.get_episode_by_id(episode_id)
    if not firestore_episode:
        print(f"Episode not found in Firestore: {episode_id}")
        sys.exit(1)

    print(f"Found episode: {firestore_episode.get('episode_title', 'Unknown')}")
    success = process_firestore_episode(firestore_episode, episode_id, **common_kwargs)

    if success:
        print("\n" + "=" * 60)
        print("Pipeline completed successfully!")
        print("=" * 60)
    else:
        print("\n" + "=" * 60)
        print("Pipeline completed with errors")
        print("=" * 60)
        sys.exit(1)


def _handle_api_mode(
    podcasts: List[Dict],
    config_file: Path,
    rerun_from: Optional[str],
    transcript_service: str,
    use_file_mode: bool,
    reuse_existing_transcript: bool,
    fill_limit: bool,
    base_config: PipelineConfig,
    service_container,
    since: Optional[str] = None,
    skip_summarize: bool = False,
    store_audio: bool = True,
) -> None:
    if not podcasts:
        try:
            podcasts = load_podcasts_config(config_file)
            print(f"Found {len(podcasts)} podcast(s) to process\n")
        except Exception as e:
            print(f"Error loading config: {e}")
            sys.exit(1)
    else:
        print(f"Found {len(podcasts)} podcast(s) to process\n")

    if not use_file_mode:
        temp_dir = Path(tempfile.gettempdir()) / "podcast_downloader"
        temp_dir.mkdir(parents=True, exist_ok=True)
        base_config.temp_dir = temp_dir

    failed_shows: List[str] = []
    for podcast in podcasts:
        ok = _process_single_podcast(
            podcast=podcast,
            config_file=config_file,
            rerun_from=rerun_from,
            transcript_service=transcript_service,
            use_file_mode=use_file_mode,
            reuse_existing_transcript=reuse_existing_transcript,
            fill_limit=fill_limit,
            since=since,
            skip_summarize=skip_summarize,
            store_audio=store_audio,
            base_config=base_config,
            service_container=service_container,
        )
        if not ok:
            failed_shows.append(str(podcast.get("name") or "?"))

    if not use_file_mode and base_config.temp_dir and base_config.temp_dir.exists():
        try:
            for file in base_config.temp_dir.glob("*"):
                if file.is_file():
                    file.unlink()
        except Exception as e:
            print(f"Warning: Failed to clean up temp directory: {e}")

    print("\n" + "=" * 60)
    if failed_shows:
        # Said "completed" and exited 0 no matter what, which is how the hourly DB-URL
        # failure went unnoticed: every show erroring still looked like a healthy run to
        # systemd and to anyone reading the last line.
        print(f"Pipeline finished with {len(failed_shows)} failing show(s): "
              f"{', '.join(failed_shows)}")
        print("=" * 60)
        raise PipelineRunError(failed_shows)
    print("Pipeline completed!")
    print("=" * 60)


def _process_single_podcast(
    podcast: Dict,
    config_file: Path,
    rerun_from: Optional[str],
    transcript_service: str,
    use_file_mode: bool,
    reuse_existing_transcript: bool,
    fill_limit: bool,
    base_config: PipelineConfig,
    service_container,
    since: Optional[str] = None,
    skip_summarize: bool = False,
    store_audio: bool = True,
) -> None:
    name = podcast.get("name")
    link = podcast.get("link")
    # ``or 2`` not ``get(..., 2)``: the platform /api/sources path always writes a
    # "limit" key (from max_episodes, which is optional there), so the key exists with
    # value None and the get-default never fires. That None reached
    # _filter_unprocessed_episodes and raised on ``len(...) >= None``, failing every
    # show on every scheduled run. Guarding here covers all three sources of this dict
    # (platform API, Postgres registry, JSON config).
    limit = podcast.get("limit") or 2
    # --since is a deliberate backfill: its floor replaces the rolling window, which would
    # otherwise drop the very episodes it asks for. The count cap still applies.
    lookback_days = None if since else podcast.get("lookback_days")
    max_episodes = podcast.get("max_episodes")
    spotify_show_link = podcast.get("spotify_show_link")
    transcript_option = podcast.get("transcript_option", {})

    if not name or not link:
        print("Warning: Skipping invalid podcast entry (missing 'name' or 'link')")
        return

    podcast_transcript_service = transcript_option.get("transcript_service", transcript_service)
    podcast_transcript_model = transcript_option.get("model", None)

    print(f"\n{'='*60}")
    print(f"Processing: {name}")
    print(f"URL: {link}")
    if lookback_days:
        cap_note = f", max {max_episodes}" if max_episodes else ""
        print(f"Window: last {lookback_days} day(s){cap_note}")
    else:
        print(f"Limit: {limit} episodes")
    print(f"{'='*60}")

    try:
        from src.service.feed_source import fetch_feed_episodes, resolve_rss_url

        source = "canonical RSS" if resolve_rss_url(podcast) else "mirror"
        print(f"Fetching episode list ({source})...")
        episodes = fetch_feed_episodes(podcast)

        if not episodes:
            print("No episodes found or error fetching episodes")
            return

        print(f"Found {len(episodes)} episodes from {source}")

        # Keep the full feed (every episode + its true datePublished) before the
        # window/limit narrowing below — the reconcile pass needs all of it.
        feed_episodes = list(episodes)

        if since:
            kept = _apply_backfill_floor(episodes, since)
            print(f"Backfill floor {since}: kept {len(kept)} of {len(episodes)} episode(s)")
            episodes = kept

        if fill_limit:
            if not since:
                lookback_days = _lookback_days(podcast)
            # The scheduled ingest runs --fill-limit on every tick. Without the source's
            # recency window it walks each feed backwards until it runs dry: CNBC's
            # 2,244-episode feed was being summarized 16/day back toward 2017, every one
            # retracted on arrival (outside the release window). A deliberate backfill
            # passes --since, which opts out of the window.
            if lookback_days:
                episodes = _select_recent_episodes(
                    episodes, lookback_days=lookback_days, max_episodes=None, legacy_limit=None,
                    undated_limit=max_episodes or limit,
                )
            episodes = _filter_unprocessed_episodes(
                episodes, name, max_episodes or limit, service_container,
                required_urls=lambda episode: required_artifact_urls(
                    skip_summarize=skip_summarize,
                    store_audio=retain_episode_audio(episode, store_audio),
                ),
            )
        elif lookback_days or max_episodes:
            episodes = _select_recent_episodes(
                episodes,
                lookback_days=lookback_days,
                max_episodes=max_episodes,
                legacy_limit=limit,
            )
            print(f"Selected {len(episodes)} episode(s) to process")
        elif limit and limit > 0:
            episodes = episodes[:limit]
            print(f"Limited to latest {len(episodes)} episodes")

        podcast_config = PipelineConfig(
            config_file=config_file,
            podcast_name=name,
            podcast_link=link,
            spotify_show_link=spotify_show_link,
            episode_limit=max_episodes or limit,
            stt_service_name=podcast_transcript_service,
            stt_model=podcast_transcript_model,
            rerun_from=rerun_from,
            reuse_existing_transcript=reuse_existing_transcript,
            use_file_mode=use_file_mode,
            fill_limit=fill_limit,
            skip_summarize=skip_summarize,
            store_audio=store_audio,
            temp_dir=base_config.temp_dir,
        )

        processor = EpisodeProcessor(podcast_config, service_container)

        if not episodes:
            print("No episodes to process")
            return True

        successful = 0
        failed = 0
        deferred = 0
        scheduled = fill_limit and not (rerun_from or reuse_existing_transcript or since)
        for api_episode_data in episodes:
            guard = episode_ingest_lock(name, api_episode_data) if scheduled else nullcontext(True)
            with guard as acquired:
                if not acquired:
                    print(f"Deferred busy episode: [{name}] {api_episode_data.get('title')}")
                    deferred += 1
                    continue
                success = processor.process_episode(api_episode_data)
            if success:
                successful += 1
            else:
                failed += 1

        print(f"\nSummary for {name}:")
        print(f"  Successful: {successful}")
        print(f"  Failed: {failed}")
        if deferred:
            print(f"  Deferred: {deferred}")
        print(f"  Total: {len(episodes)}")

        # Self-heal released_at_ms for this show's already-ingested episodes
        # against the feed's true datePublished. Gated on actual ingest activity
        # (successful > 0) so idle 10-minute runs add no Firestore reads; new
        # episodes drop only a few times a week per show. Best-effort: a failure
        # here must never fail the run. Disable with RECONCILE_RELEASE_DATES=0.
        if successful > 0 and os.environ.get("RECONCILE_RELEASE_DATES", "1") != "0":
            try:
                reconcile_show_released_at_ms(
                    service_container.firebase_service, name, feed_episodes
                )
            except Exception as e:  # noqa: BLE001
                print(f"  [reconcile] skipped for {name} (non-critical): {e}")

        return True

    except Exception as e:
        # Keep going: one unreachable feed should not stop the rest of the roster. The
        # caller counts this and the process exits non-zero, so a scheduled run that
        # accomplished nothing is not reported as a success.
        print(f"Error processing podcast {name}: {e}")
        traceback.print_exc()
        return False


def _parse_episode_date(value) -> Optional[datetime]:
    """Parse an episode ``datePublished`` (ISO 8601, e.g. ``2026-06-03T07:34:50.000Z``).

    Returns a timezone-aware UTC datetime, or None when the value is missing/unparseable.
    """
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _apply_backfill_floor(episodes: List[Dict], since: str) -> List[Dict]:
    """Drop feed episodes published before ``since`` (``YYYY-MM-DD``, UTC).

    The floor for this roster is 2020-02-27 — Gooaye 股癌 EP1. Some shows' feeds
    reach further back than that; without a floor a backfill run would walk into
    content older than anything the site covers.

    An episode with no parseable date is KEPT: silently skipping undated content
    would be worse than processing a few episodes past the line, and the dedup
    check downstream still stops anything being processed twice.
    """
    floor = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
    return [
        ep for ep in episodes
        if (_parse_episode_date(ep.get("datePublished")) or floor) >= floor
    ]


def _lookback_days(podcast: Dict) -> Optional[int]:
    """The show's recency window in days, or None for no window.

    The registry fallback omits windows. Use the show's bundled policy then, before
    searching a publisher's full archive for unfinished episodes.
    """
    if podcast.get("lookback_days") is not None:
        return podcast["lookback_days"]
    defaults = load_podcasts_config(Path(__file__).resolve().parents[2] / "podcasts_tw.json")
    return next((s.get("lookback_days") for s in defaults if s.get("name") == podcast.get("name")), None)


def _select_recent_episodes(
    episodes: List[Dict],
    *,
    lookback_days: Optional[int],
    max_episodes: Optional[int],
    legacy_limit: Optional[int],
    undated_limit: Optional[int] = None,
) -> List[Dict]:
    """Select episodes by recency window, then cap.

    The source API returns episodes newest-first. When ``lookback_days`` is set we keep
    only episodes whose ``datePublished`` falls within the window; if NONE of the
    episodes carry a parseable date we fall back to the count cap so a feed/API change
    can't silently stall ingestion. ``max_episodes`` (else ``legacy_limit``) caps the
    result to the most-recent N.
    """
    cap = max_episodes or legacy_limit
    if lookback_days and lookback_days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        dated = [(ep, _parse_episode_date(ep.get("datePublished"))) for ep in episodes]
        if not any(dt is not None for _, dt in dated):
            # Scheduled runs cap *unprocessed* items after selecting the window.
            # Without dates only inspect the newest N, even if already processed.
            cap = undated_limit or cap
            print(
                f"Warning: no parseable datePublished on {len(episodes)} episode(s); "
                f"falling back to count cap ({cap})"
            )
            return episodes[:cap] if cap else episodes
        kept = [ep for ep, dt in dated if dt is not None and dt >= cutoff]
        print(f"Recency window {lookback_days}d: kept {len(kept)} of {len(episodes)} episode(s)")
        if cap and cap > 0 and len(kept) > cap:
            kept = kept[:cap]
            print(f"Capped to {cap} most-recent episode(s)")
        return kept
    if cap and cap > 0:
        return episodes[:cap]
    return episodes


def _filter_unprocessed_episodes(
    episodes, name, limit, service_container, required_urls=None
) -> list:
    total_episodes = len(episodes)
    non_processed = []
    checked_count = 0
    for episode in episodes:
        checked_count += 1
        if service_container.firebase_service:
            existing = service_container.firebase_service.get_episode_by_fields(
                podcast_name=name,
                episode_title=episode.get("title"),
                episode_number=episode.get("episodeNumber"),
            )
            if not existing:
                existing = service_container.firebase_service.get_episode_by_title_and_number(
                    episode_title=episode.get("title"),
                    episode_number=episode.get("episodeNumber"),
                )
            required = required_urls(episode) if callable(required_urls) else (required_urls or required_artifact_urls())
            if existing:
                required = required_episode_artifact_urls(existing, default=required)
            if existing and all(existing.get(f) for f in required):
                continue
        non_processed.append(episode)
        if len(non_processed) >= limit:
            break

    print(f"Found {len(non_processed)} non-processed episodes (checked {checked_count} out of {total_episodes} total)")
    return non_processed
