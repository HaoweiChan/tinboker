"""Cross-process exclusion for the two automatic episode ingestion paths."""

import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from src import watcher
from src.podcast import orchestrator
from src.service import feed_source
from src.service.episode_ingest_lock import episode_ingest_lock

SHOW = {"name": "Show", "link": "https://example.com/show"}
EPISODE = {"title": "Episode", "episodeNumber": 42}


@pytest.fixture(autouse=True)
def private_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(watcher.tempfile, "gettempdir", lambda: str(tmp_path))


def test_nonblocking_cross_process_and_cleanup(tmp_path):
    probe = """
from src.service.episode_ingest_lock import episode_ingest_lock
for name, title in [('Show','Episode'), ('Show','Other'), ('Other','Episode')]:
    with episode_ingest_lock(name, {'title': title}) as acquired:
        print(acquired)
"""
    with pytest.raises(RuntimeError, match="interrupted"):
        with episode_ingest_lock(SHOW["name"], EPISODE) as acquired:
            assert acquired
            child = subprocess.run(
                [sys.executable, "-c", probe], cwd=Path(__file__).parents[2],
                capture_output=True, check=True, text=True, timeout=10,
            )
            assert child.stdout.splitlines() == ["False", "True", "True"]
            raise RuntimeError("interrupted")
    with episode_ingest_lock(SHOW["name"], EPISODE) as acquired:
        assert acquired
    assert (tmp_path / ".cache/tinboker/episode-locks").stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_busy_watcher_defers_before_service_setup(monkeypatch, caplog):
    setup = Mock()
    monkeypatch.setattr("src.pipeline.steps.initialize_services", setup)
    worker = watcher.EpisodeWatcher()
    with episode_ingest_lock(SHOW["name"], EPISODE), caplog.at_level(logging.INFO):
        await worker._process_episode(SHOW, EPISODE)
    setup.assert_not_called()
    assert "Deferred busy episode" in caplog.text
    assert "Finished processing" not in caplog.text
    assert not worker.status.processing_now


def test_timer_defers_only_busy_episode_and_manual_rerun_is_unchanged(
    monkeypatch, tmp_path, capsys,
):
    other = {"title": "Other"}
    monkeypatch.setattr(feed_source, "fetch_feed_episodes", lambda show: [EPISODE, other])
    processor = Mock()
    monkeypatch.setattr(orchestrator, "EpisodeProcessor", lambda *args: processor)
    monkeypatch.setenv("RECONCILE_RELEASE_DATES", "0")
    kwargs = dict(
        podcast=SHOW, config_file=tmp_path / "test.json", transcript_service="local",
        use_file_mode=False, reuse_existing_transcript=False, fill_limit=True,
        base_config=SimpleNamespace(temp_dir=tmp_path),
        service_container=SimpleNamespace(firebase_service=None),
    )
    with episode_ingest_lock(SHOW["name"], EPISODE):
        assert orchestrator._process_single_podcast(rerun_from=None, **kwargs)
        processor.process_episode.assert_called_once_with(other)
        output = capsys.readouterr().out
        assert "Successful: 1" in output and "Deferred: 1" in output
        processor.reset_mock()
        assert orchestrator._process_single_podcast(rerun_from="summarize", **kwargs)
        assert processor.process_episode.call_count == 2


def test_watcher_holds_lock_inside_processing(monkeypatch):
    def process(episode):
        with episode_ingest_lock(SHOW["name"], episode) as acquired:
            assert not acquired
        return True

    monkeypatch.setattr("src.pipeline.steps.initialize_services", lambda config: None)
    monkeypatch.setattr("src.pipeline.EpisodeProcessor", lambda *args: SimpleNamespace(process_episode=process))
    assert watcher._run_pipeline_for_episode(SHOW, EPISODE)
