import time
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from dataclasses import dataclass, field
from collections import defaultdict
import logging

from database import get_albums_count, get_albums_stats
from task_queue import get_queue
from logging_setup import get_loggers, log_event

logger, events_logger = get_loggers()


@dataclass
class BotStats:
    """Runtime statistics tracker."""
    started_at: float = field(default_factory=time.time)
    albums_scraped_today: int = 0
    albums_scraped_total: int = 0
    albums_published_today: int = 0
    albums_published_total: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    scrape_failures: int = 0
    publish_failures: int = 0
    floodwait_events: int = 0
    commands_processed: int = 0
    last_reset: float = field(default_factory=time.time)

    def record_scrape(self, success: bool):
        if success:
            self.albums_scraped_today += 1
            self.albums_scraped_total += 1
        else:
            self.scrape_failures += 1

    def record_publish(self, success: bool, from_cache: bool = False):
        if success:
            self.albums_published_today += 1
            self.albums_published_total += 1
            if from_cache:
                self.cache_hits += 1
            else:
                self.cache_misses += 1
        else:
            self.publish_failures += 1

    def record_floodwait(self):
        self.floodwait_events += 1

    def record_command(self):
        self.commands_processed += 1

    def get_uptime_seconds(self) -> float:
        return time.time() - self.started_at

    def get_uptime_str(self) -> str:
        uptime = self.get_uptime_seconds()
        days = int(uptime // 86400)
        hours = int((uptime % 86400) // 3600)
        minutes = int((uptime % 3600) // 60)
        seconds = int(uptime % 60)
        parts = []
        if days:
            parts.append(f"{days}d")
        if hours:
            parts.append(f"{hours}h")
        if minutes:
            parts.append(f"{minutes}m")
        parts.append(f"{seconds}s")
        return " ".join(parts)

    def get_cache_hit_ratio(self) -> float:
        total = self.cache_hits + self.cache_misses
        if total == 0:
            return 0.0
        return self.cache_hits / total

    def get_publish_success_rate(self) -> float:
        total = self.albums_published_total + self.publish_failures
        if total == 0:
            return 0.0
        return self.albums_published_total / total

    def to_dict(self) -> Dict[str, Any]:
        return {
            "uptime": self.get_uptime_str(),
            "uptime_seconds": self.get_uptime_seconds(),
            "albums_scraped_today": self.albums_scraped_today,
            "albums_scraped_total": self.albums_scraped_total,
            "albums_published_today": self.albums_published_today,
            "albums_published_total": self.albums_published_total,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "cache_hit_ratio": round(self.get_cache_hit_ratio() * 100, 2),
            "scrape_failures": self.scrape_failures,
            "publish_failures": self.publish_failures,
            "floodwait_events": self.floodwait_events,
            "commands_processed": self.commands_processed,
            "publish_success_rate": round(self.get_publish_success_rate() * 100, 2),
        }


class StatsManager:
    """Manages bot statistics with daily rollover."""

    def __init__(self):
        self.stats = BotStats()
        self._last_daily_reset = time.time()

    async def get_full_stats(self) -> Dict[str, Any]:
        """Get comprehensive stats including DB and queue stats."""
        # Check for daily reset
        now = time.time()
        if now - self._last_daily_reset >= 86400:  # 24 hours
            self._reset_daily()

        # Get DB stats
        db_stats = await get_albums_stats()

        # Get queue stats
        queue = get_queue()
        queue_stats = queue.get_stats()

        # Worker status
        worker_status = "running" if queue.worker_task and not queue.worker_task.done() else "stopped"

        return {
            "runtime": self.stats.to_dict(),
            "database": db_stats,
            "queue": queue_stats,
            "worker_status": worker_status,
            "cron_status": "enabled" if getattr(self, "_cron_task", None) and not self._cron_task.done() else "disabled",
        }

    def _reset_daily(self):
        """Reset daily counters."""
        self.stats.albums_scraped_today = 0
        self.stats.albums_published_today = 0
        self._last_daily_reset = time.time()
        logger.info("Daily stats reset")

    def record_scrape(self, success: bool):
        self.stats.record_scrape(success)

    def record_publish(self, success: bool, from_cache: bool = False):
        self.stats.record_publish(success, from_cache)

    def record_floodwait(self):
        self.stats.record_floodwait()

    def record_command(self):
        self.stats.record_command()


# Global stats manager
_stats_manager: Optional[StatsManager] = None


def get_stats_manager() -> StatsManager:
    global _stats_manager
    if _stats_manager is None:
        _stats_manager = StatsManager()
    return _stats_manager