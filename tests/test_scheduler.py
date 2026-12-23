from __future__ import annotations

import asyncio

import pytest

from app.scheduler import TICK_SECONDS, scheduler_loop


@pytest.mark.asyncio
async def test_scheduler_loop_runs_cycle_and_refreshes_downloads(monkeypatch: pytest.MonkeyPatch):
    calls: list[object] = []

    class FlakyMonitor:
        async def run_cycle(self, *, force: bool = False):
            calls.append(("cycle", force))
            raise RuntimeError("boom")  # must not kill the loop

        async def sync_downloads(self, *, force: bool = False, wait: float = 0.2):
            calls.append(("refresh", force, wait))
            return {"ok": True}

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        # First sleep = initial delay, second = end of the first iteration → stop.
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await scheduler_loop(FlakyMonitor())  # type: ignore[arg-type]

    assert calls == [("cycle", False), ("refresh", True, 0)]
    assert sleeps == [2, TICK_SECONDS]


@pytest.mark.asyncio
async def test_scheduler_loop_survives_refresh_errors(monkeypatch: pytest.MonkeyPatch):
    calls: list[object] = []

    class RefreshFails:
        async def run_cycle(self, *, force: bool = False):
            calls.append("cycle")
            return []

        async def sync_downloads(self, *, force: bool = False, wait: float = 0.2):
            calls.append("refresh")
            raise RuntimeError("qbit down")

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await scheduler_loop(RefreshFails())  # type: ignore[arg-type]

    # Two iterations completed before cancellation.
    assert calls == ["cycle", "refresh", "cycle", "refresh"]
    assert sleeps == [2, TICK_SECONDS, TICK_SECONDS]
