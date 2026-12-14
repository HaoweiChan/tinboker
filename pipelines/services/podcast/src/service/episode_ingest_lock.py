"""Coordinate the watcher and scheduled ingest on the same media host."""

import fcntl
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def episode_ingest_lock(show: str, episode: dict) -> Iterator[bool]:
    """Try once, leaving a busy episode to its owner or the next poll."""
    # The stable ID uses the title before the number. RSS and mirror URLs differ.
    identity = episode.get("title") or episode.get("episodeNumber")
    key = hashlib.sha256(f"{show}\0{identity}".encode()).hexdigest()
    directory = Path.home() / ".cache" / "tinboker" / "episode-locks"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Closing releases the lock even after an exception. Keep the inode so concurrent
    # callers never acquire different locks by racing an unlink.
    with (directory / key).open("ab") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
