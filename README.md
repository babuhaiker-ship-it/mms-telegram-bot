# MMS Telegram Scraper Bot

An interactive Telegram bot built with `aiogram` 3.x, `motor` (MongoDB), and `BeautifulSoup` to scrape, cache, and manage adult media content interactively without redundant downloads.

## Features
- **MongoDB Caching**: Avoids duplicate scraping and caches Telegram `file_id` so requested old albums are forwarded instantly without re-downloading.
- **Interactive Admin Controls**: Manage and publish posts directly via Telegram commands and inline keyboards.
- **Modular Structure**: Clean separation of concerns (`bot.py`, `scraper.py`, `database.py`, `config.py`).
