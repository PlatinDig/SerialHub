from __future__ import annotations

import asyncio
import logging

from .monitor import MonitorService

logger = logging.getLogger("serialhub.scheduler")

TICK_SECONDS = 15


async def scheduler_loop(monitor: MonitorService) -> None:
    """Periodic monitor + qBittorrent progress sync.

    The monitor itself decides whether a subscription is due based on
    last_checked_at and the current monitor_interval_minutes setting, so
    changing the interval in the UI takes effect without a restart.
    """
    await asyncio.sleep(2)
    while True:
        try:
            summaries = await monitor.run_cycle()
            if summaries:
                logger.info("Monitor cycle finished: %s checks", len(summaries))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Monitor cycle crashed")
        try:
            # Start the sync in the background: a slow or unreachable
            # qBittorrent must not delay the next subscription check.
            await monitor.sync_downloads(force=True, wait=0)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("qBittorrent progress sync crashed")
        await asyncio.sleep(TICK_SECONDS)
