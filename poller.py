import asyncio
import logging
from typing import Optional, List, Dict, Any
from datetime import datetime

from config import BASE_URL, API_TIMEOUT
from scraper import fetch_latest_albums, fetch_album_details
from database import get_album_by_url, save_album
from task_queue import get_queue, FloodWaitError
from stats import get_stats_manager
from logging_setup import get_loggers, log_event

logger, events_logger = get_loggers()


class BackgroundPoller:
    """
    Background cron job that periodically checks BASE_URL for new albums
    and optionally pre-caches them.
    """

    def __init__(
        self,
        interval_minutes: int = 30,
        max_pages: int = 3,
        auto_cache: bool = False,
        enabled: bool = False,
    ):
        self.interval_minutes = interval_minutes
        self.max_pages = max_pages
        self.auto_cache = auto_cache
        self.enabled = enabled
        self.task: Optional[asyncio.Task] = None
        self.last_run: Optional[datetime] = None
        self.last_results: List[Dict] = []
        self.run_count = 0
        self.error_count = 0

    async def start(self):
        """Start the background poller."""
        if self.task and not self.task.done():
            logger.warning("Poller already running")
            return
        self.enabled = True
        self.task = asyncio.create_task(self._run_loop())
        logger.info(f"Background poller started (interval={self.interval_minutes}min, pages={self.max_pages}, auto_cache={self.auto_cache})")

    async def stop(self):
        """Stop the background poller."""
        self.enabled = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        logger.info("Background poller stopped")

    def configure(
        self,
        interval_minutes: Optional[int] = None,
        max_pages: Optional[int] = None,
        auto_cache: Optional[bool] = None,
        enabled: Optional[bool] = None,
    ):
        """Update poller configuration."""
        if interval_minutes is not None:
            self.interval_minutes = max(1, interval_minutes)
        if max_pages is not None:
            self.max_pages = max(1, max_pages)
        if auto_cache is not None:
            self.auto_cache = auto_cache
        if enabled is not None:
            self.enabled = enabled
            if self.enabled and (not self.task or self.task.done()):
                asyncio.create_task(self.start())
            elif not self.enabled and self.task and not self.task.done():
                asyncio.create_task(self.stop())
        logger.info(f"Poller config updated: interval={self.interval_minutes}, pages={self.max_pages}, auto_cache={self.auto_cache}, enabled={self.enabled}")

    def get_status(self) -> Dict[str, Any]:
        """Get current poller status."""
        return {
            "enabled": self.enabled,
            "interval_minutes": self.interval_minutes,
            "max_pages": self.max_pages,
            "auto_cache": self.auto_cache,
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "run_count": self.run_count,
            "error_count": self.error_count,
            "last_results_count": len(self.last_results),
        }

    async def _run_loop(self):
        """Main polling loop."""
        while self.enabled:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.error_count += 1
                logger.error(f"Poller error: {e}", exc_info=True)
                log_event(
                    events_logger,
                    action="poller_error",
                    status="error",
                    details={"error": str(e)},
                    level=logging.ERROR,
                )

            # Wait for next interval
            try:
                await asyncio.sleep(self.interval_minutes * 60)
            except asyncio.CancelledError:
                break

    async def _poll_once(self):
        """Single polling iteration."""
        self.last_run = datetime.utcnow()
        self.run_count += 1
        new_albums = []
        cached_count = 0

        log_event(
            events_logger,
            action="poller_run",
            status="started",
            details={"run": self.run_count, "max_pages": self.max_pages},
        )

        queue = get_queue()
        stats = get_stats_manager()

        for page in range(1, self.max_pages + 1):
            try:
                albums = await fetch_latest_albums(page=page)
                if not albums:
                    break

                for item in albums:
                    url = item['url']
                    existing = await get_album_by_url(url)

                    if not existing:
                        # New album found
                        new_albums.append(item)

                        if self.auto_cache:
                            # Queue scraping task
                            await queue.enqueue(
                                name=f"auto_cache_{url}",
                                coro_factory=lambda u=url: self._cache_album(u),
                                priority=10,  # Lower priority than user tasks
                                metadata={"url": url, "page": page},
                            )
                            cached_count += 1

            except FloodWaitError:
                # Re-raise to be handled by queue
                raise
            except Exception as e:
                logger.error(f"Poller error on page {page}: {e}")
                self.error_count += 1

        # Log results
        log_event(
            events_logger,
            action="poller_run",
            status="completed",
            details={
                "run": self.run_count,
                "new_albums_found": len(new_albums),
                "queued_for_cache": cached_count,
            },
        )

        self.last_results = new_albums[:20]  # Keep last 20 for display

        if new_albums:
            logger.info(f"Poller run {self.run_count}: found {len(new_albums)} new albums, queued {cached_count} for caching")
        else:
            logger.debug(f"Poller run {self.run_count}: no new albums")

    async def _cache_album(self, url: str) -> bool:
        """Scrape and cache a single album."""
        try:
            details = await fetch_album_details(url)
            if not details or not details.get('video_url'):
                return False

            # Get title from existing or fetch
            existing = await get_album_by_url(url)
            title = existing.get('title') if existing else url.split('/')[-2].replace('-', ' ').title()

            album_data = {
                "title": title,
                "url": url,
                "video_url": details['video_url'],
                "images": details['images'],
                "telegram_file_id": None,
                "status": "pending",
            }
            await save_album(album_data)
            return True
        except Exception as e:
            logger.error(f"Failed to cache album {url}: {e}")
            return False

    async def trigger_manual_run(self) -> Dict[str, Any]:
        """Trigger an immediate manual poll."""
        if not self.enabled:
            return {"error": "Poller is disabled"}
        await self._poll_once()
        return {
            "new_albums": len(self.last_results),
            "albums": self.last_results,
        }


# Global poller instance
_poller: Optional[BackgroundPoller] = None


def get_poller() -> BackgroundPoller:
    global _poller
    if _poller is None:
        _poller = BackgroundPoller()
    return _poller


async def init_poller(
    interval_minutes: int = 30,
    max_pages: int = 3,
    auto_cache: bool = False,
    enabled: bool = False,
) -> BackgroundPoller:
    global _poller
    _poller = BackgroundPoller(interval_minutes, max_pages, auto_cache, enabled)
    if enabled:
        await _poller.start()
    return _poller


async def shutdown_poller():
    global _poller
    if _poller:
        await _poller.stop()
        _poller = None