import time
import uuid
from typing import Dict, Optional
from dataclasses import dataclass, field
from collections import defaultdict


@dataclass
class RateLimitBucket:
    """Token bucket for rate limiting."""
    tokens: float
    max_tokens: int
    refill_rate: float  # tokens per second
    last_refill: float = field(default_factory=time.time)

    def consume(self, tokens: int = 1) -> bool:
        """Try to consume tokens. Returns True if allowed."""
        self._refill()
        if self.tokens >= tokens:
            self.tokens -= tokens
            return True
        return False

    def _refill(self):
        now = time.time()
        elapsed = now - self.last_refill
        self.tokens = min(self.max_tokens, self.tokens + elapsed * self.refill_rate)
        self.last_refill = now

    def time_until_ready(self, tokens: int = 1) -> float:
        """Seconds until enough tokens are available."""
        self._refill()
        if self.tokens >= tokens:
            return 0.0
        return (tokens - self.tokens) / self.refill_rate


class AntiFloodMiddleware:
    """
    Anti-flood protection for Telegram callbacks and commands.
    - Per-user rate limiting with token bucket
    - Duplicate request detection (same user + same action within window)
    - Configurable limits per action type
    """

    def __init__(
        self,
        default_rate: float = 1.0,      # requests per second
        default_burst: int = 3,         # burst allowance
        duplicate_window: float = 2.0,  # seconds to detect duplicates
    ):
        self.buckets: Dict[int, RateLimitBucket] = {}
        self.default_rate = default_rate
        self.default_burst = default_burst
        self.duplicate_window = duplicate_window
        self.last_request: Dict[str, float] = {}  # key: "user_id:action" -> timestamp

    def _get_bucket(self, user_id: int) -> RateLimitBucket:
        if user_id not in self.buckets:
            self.buckets[user_id] = RateLimitBucket(
                tokens=self.default_burst,
                max_tokens=self.default_burst,
                refill_rate=self.default_rate,
            )
        return self.buckets[user_id]

    def check_rate_limit(self, user_id: int, tokens: int = 1) -> tuple[bool, float]:
        """
        Check if user can make request.
        Returns (allowed, wait_seconds_if_denied).
        """
        bucket = self._get_bucket(user_id)
        if bucket.consume(tokens):
            return True, 0.0
        wait = bucket.time_until_ready(tokens)
        return False, wait

    def check_duplicate(self, user_id: int, action: str) -> bool:
        """
        Check if this is a duplicate request (same user + action within window).
        Returns True if duplicate detected.
        """
        key = f"{user_id}:{action}"
        now = time.time()
        last = self.last_request.get(key, 0)

        if now - last < self.duplicate_window:
            return True

        self.last_request[key] = now
        return False

    def check(self, user_id: int, action: str, tokens: int = 1) -> tuple[bool, float, bool]:
        """
        Full anti-flood check.
        Returns (allowed, wait_seconds, is_duplicate).
        """
        is_duplicate = self.check_duplicate(user_id, action)
        if is_duplicate:
            return False, 0.0, True

        allowed, wait = self.check_rate_limit(user_id, tokens)
        return allowed, wait, False

    def cleanup_old(self, max_age: float = 300.0):
        """Clean up old buckets and duplicate records."""
        now = time.time()
        # Clean buckets
        for uid, bucket in list(self.buckets.items()):
            if now - bucket.last_refill > max_age:
                del self.buckets[uid]
        # Clean duplicate records
        for key, ts in list(self.last_request.items()):
            if now - ts > max_age:
                del self.last_request[key]


# Global middleware instance
_antiflood: Optional[AntiFloodMiddleware] = None


def get_antiflood() -> AntiFloodMiddleware:
    global _antiflood
    if _antiflood is None:
        _antiflood = AntiFloodMiddleware()
    return _antiflood


async def init_antiflood(
    default_rate: float = 1.0,
    default_burst: int = 3,
    duplicate_window: float = 2.0,
) -> AntiFloodMiddleware:
    global _antiflood
    _antiflood = AntiFloodMiddleware(default_rate, default_burst, duplicate_window)
    return _antiflood