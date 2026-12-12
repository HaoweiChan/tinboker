"""anyio 3.x could leak the cancellation behind an httpx timeout into the calling task.

The next ``await`` then raised CancelledError, which ``except Exception`` does not catch, so
a periodic worker ended without a log line. That stopped the Threads insight snapshots on
2026-12-02. With anyio 3.7.1 most of the workers below end up cancelled.
"""
import asyncio
import random
import time

import httpx


async def test_periodic_loop_survives_connect_timeouts():
    rng = random.Random(1)

    async def drop_handshake(_reader, writer):
        # Hang up right around the client's deadline, so both land on the same loop tick.
        await asyncio.sleep(rng.uniform(0.02, 0.06))
        writer.close()

    async def worker():
        for _ in range(25):
            try:
                async with httpx.AsyncClient(timeout=0.04, verify=False) as client:
                    await client.get(url)
            except Exception:
                pass
            await asyncio.sleep(0.001)
        return "alive"

    async def stall_loop():
        while True:
            time.sleep(rng.uniform(0, 0.03))  # sync work on the loop, as in production
            await asyncio.sleep(rng.uniform(0, 0.01))

    server = await asyncio.start_server(drop_handshake, "127.0.0.1", 0)
    url = f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
    stall = asyncio.create_task(stall_loop())
    try:
        results = await asyncio.gather(
            *(asyncio.create_task(worker()) for _ in range(20)), return_exceptions=True
        )
    finally:
        stall.cancel()
        server.close()
    assert results == ["alive"] * 20
