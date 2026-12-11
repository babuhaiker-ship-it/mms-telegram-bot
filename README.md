# MMS Telegram Scraper Bot

An interactive Telegram bot built with `aiogram` 3.x, `motor` (MongoDB), and `BeautifulSoup` to scrape, cache, and manage adult media content interactively without redundant downloads.

## Features

- **MongoDB Caching**: Avoids duplicate scraping and caches Telegram `file_id` so requested old albums are forwarded instantly without re-downloading.
- **Interactive Admin Controls**: Manage and publish posts directly via Telegram commands and inline keyboards.
- **Modular Structure**: Clean separation of concerns (`bot.py`, `scraper.py`, `database.py`, `config.py`).

### New Features (v2.0)

1. **Background Worker & Queue with Rate Limiting / FloodWait Handling**
   - Async background queue with priority ordering
   - Automatic FloodWait retry with exponential backoff
   - Configurable concurrency limits (Semaphore)

2. **Structured JSONL Event & Error Logging**
   - Dual logging: human-readable (`logs/bot_log.log`) + structured JSONL (`logs/events_log.jsonl`)
   - Request IDs, user IDs, scrape success/failure, delivery metrics
   - Rotating file handlers with size limits

3. **Advanced Admin Statistics & Analytics (/stats)**
   - Total albums scraped today/all-time
   - Storage/cache hit ratio
   - Publishing success rate
   - Active worker status and queue depth

4. **Automated Background Polling / Cron Scraper**
   - Configurable interval, max pages, auto-cache toggle
   - `/poll` for manual trigger, `/settings` for configuration
   - Periodically checks BASE_URL for new albums

5. **Anti-Flood & Rate Limiting Middleware**
   - Per-user token bucket rate limiting
   - Duplicate request detection (same user + action within window)
   - Configurable rate, burst, and duplicate window

6. **Enhanced Search & Filtering (/search)**
   - Interactive paginated results with inline action buttons
   - Status filters: All, Cached Only, Pending Only
   - Per-result Scrape/Send buttons

## Commands

| Command | Description |
|---------|-------------|
| `/start` | Show help and available commands |
| `/fetch` | Browse latest albums (page 1) |
| `/fetchold [page]` | Browse specific page |
| `/add <url>` | Manually scrape and cache an album |
| `/search <query> [status:cached\|pending\|all] [page:N]` | Search with filters and pagination |
| `/stats` | Show comprehensive statistics |
| `/settings` | Configure bot settings (poller, queue, anti-flood) |
| `/poll` | Trigger manual background poll |
| `/poll_config [interval] [pages] [auto_cache:true\|false] [enabled:true\|false]` | Configure poller inline |

## Configuration

Copy `.env.example` to `.env` and configure:

```bash
cp .env.example .env
# Edit .env with your values
```

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `BOT_TOKEN` | required | Telegram Bot Token |
| `MONGO_URI` | `mongodb://localhost:27017` | MongoDB connection string |
| `DB_NAME` | `mms_bot_db` | Database name |
| `ADMIN_IDS` | empty | Comma-separated admin user IDs |
| `CHANNEL_ID` | required | Target channel username/ID |
| `API_TIMEOUT` | `15` | HTTP request timeout (seconds) |
| `BASE_URL` | `https://mmsvibex.life` | Source site URL |
| `QUEUE_MAX_CONCURRENCY` | `3` | Max concurrent background tasks |
| `QUEUE_MAX_RETRIES` | `3` | Max retries per task |
| `QUEUE_BASE_BACKOFF` | `1.0` | Base backoff for retries (seconds) |
| `QUEUE_MAX_BACKOFF` | `60.0` | Max backoff cap (seconds) |
| `ANTIFLOOD_RATE` | `1.0` | Requests per second per user |
| `ANTIFLOOD_BURST` | `3` | Burst allowance |
| `ANTIFLOOD_DUPLICATE_WINDOW` | `2.0` | Duplicate detection window (seconds) |
| `POLLER_ENABLED` | `false` | Enable background poller |
| `POLLER_INTERVAL_MINUTES` | `30` | Poll interval |
| `POLLER_MAX_PAGES` | `3` | Pages to check per poll |
| `POLLER_AUTO_CACHE` | `false` | Auto-queue new albums for caching |
| `LOG_LEVEL` | `INFO` | Log level (DEBUG, INFO, WARNING, ERROR) |
| `LOG_DIR` | `logs` | Log directory |

## Installation

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env
python bot.py
```

## Project Structure

```
mms-telegram-bot/
├── bot.py              # Main bot with all handlers
├── config.py           # Configuration from environment
├── database.py         # MongoDB operations
├── scraper.py          # Web scraping functions
├── task_queue.py       # Background task queue with FloodWait handling
├── antiflood.py        # Anti-flood middleware
├── stats.py            # Statistics tracking
├── poller.py           # Background cron poller
├── logging_setup.py    # Structured JSONL + human logging
├── requirements.txt
├── .env.example
└── logs/               # Created at runtime
    ├── bot_log.log     # Human-readable logs
    └── events_log.jsonl # Structured JSONL events
```

## Logs

- `logs/bot_log.log` - Human-readable rotating logs (10MB, 5 backups)
- `logs/events_log.jsonl` - Structured JSONL events (50MB, 10 backups)

Each JSONL line contains: timestamp, level, logger, message, module, function, line, request_id, user_id, action, status, duration_ms, details, exception.

## Background Processing Flow

1. User triggers scrape (via `/add`, `/fetch` buttons, or `/search`)
2. Task queued with priority (user tasks > auto-cache tasks)
3. Worker picks up task (respects concurrency limit)
4. On FloodWait: exponential backoff + retry (up to max_retries)
5. On success: saves to DB, publishes to channel, captures file_id
6. Stats updated, structured event logged

## License

MIT