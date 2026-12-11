import sys
import os
import uuid
from pathlib import Path
from hydrogram import Client, filters, idle
from hydrogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    InputMediaPhoto
)
import httpx
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Bot is alive and running!")
    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.environ.get("PORT", 10000))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
        main_logger.info(f"Health check HTTP server started on port {port}")
        server.serve_forever()
    except Exception as e:
        main_logger.error(f"Health server error: {e}")

from config import (
    BOT_TOKEN, API_ID, API_HASH, ADMIN_IDS, CHANNEL_ID, BASE_URL,
    QUEUE_MAX_CONCURRENCY, ANTIFLOOD_RATE, ANTIFLOOD_BURST, ANTIFLOOD_DUPLICATE_WINDOW,
    POLLER_ENABLED, POLLER_INTERVAL_MINUTES, POLLER_MAX_PAGES, POLLER_AUTO_CACHE,
    LOG_LEVEL, LOG_DIR,
)
from database import (
    get_album_by_url, save_album, update_telegram_file_id,
    search_albums, search_albums_advanced, search_albums_count, get_albums_stats,
)
from scraper import fetch_latest_albums, fetch_album_details
from task_queue import init_queue, shutdown_queue, get_queue, FloodWaitError
from antiflood import init_antiflood, get_antiflood
from stats import get_stats_manager
from poller import init_poller, shutdown_poller, get_poller
from logging_setup import setup_logging, get_loggers, log_event, LogContext

# Setup structured logging
main_logger, events_logger = setup_logging(
    log_dir=LOG_DIR,
    log_level=LOG_LEVEL,
)

import asyncio
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

app = Client(
    "mms_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)


def is_admin(user_id: int) -> bool:
    if not ADMIN_IDS:
        return True
    return user_id in ADMIN_IDS


# ==================== HELPER FUNCTIONS ====================

def generate_request_id() -> str:
    return str(uuid.uuid4())[:8]


async def check_antiflood(client: Client, callback_or_message, action: str) -> bool:
    """Check anti-flood middleware. Returns True if allowed, False if blocked."""
    user_id = callback_or_message.from_user.id
    antiflood = get_antiflood()
    allowed, wait, is_duplicate = antiflood.check(user_id, action)

    if is_duplicate:
        if isinstance(callback_or_message, CallbackQuery):
            await callback_or_message.answer("⏳ Please wait before repeating this action.", show_alert=True)
        else:
            await callback_or_message.reply("⏳ Please wait before repeating this action.")
        log_event(events_logger, action=action, status="duplicate_blocked", user_id=user_id)
        return False

    if not allowed:
        msg = f"⏱ Rate limited. Wait {wait:.1f}s."
        if isinstance(callback_or_message, CallbackQuery):
            await callback_or_message.answer(msg, show_alert=True)
        else:
            await callback_or_message.reply(msg)
        log_event(events_logger, action=action, status="rate_limited", user_id=user_id, details={"wait_seconds": wait})
        return False

    return True


async def publish_media_to_channel(client: Client, chat_id: str, title: str, details: dict, url: str) -> str:
    """
    Robustly publish video or photo gallery to Telegram channel via Hydrogram (supports up to 2GB files).
    Returns the telegram file_id on success.
    """
    media_type = details.get('media_type', 'video')
    video_url = details.get('video_url')
    images = details.get('images', [])

    sent_msg = None
    file_id = None

    if media_type == 'video' and video_url:
        scratch_dir = Path(os.environ.get("TMPDIR", "/home/demo/.hermes/cache/scratch"))
        scratch_dir.mkdir(parents=True, exist_ok=True)
        local_file = scratch_dir / f"mms_video_{uuid.uuid4().hex[:8]}.mp4"

        try:
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as http_client:
                async with http_client.stream("GET", video_url, headers=headers) as response:
                    if response.status_code != 200:
                        raise Exception(f"Failed to download video: HTTP {response.status_code}")
                    with open(local_file, "wb") as f:
                        async for chunk in response.aiter_bytes(chunk_size=8192):
                            f.write(chunk)

            try:
                sent_msg = await client.send_video(
                    chat_id=chat_id,
                    video=str(local_file),
                    caption=title,
                    supports_streaming=True
                )
                if sent_msg and sent_msg.video:
                    file_id = sent_msg.video.file_id
            except Exception as e:
                main_logger.warning(f"send_video failed ({e}), falling back to send_document")
                sent_msg = await client.send_document(
                    chat_id=chat_id,
                    document=str(local_file),
                    caption=title
                )
                if sent_msg and sent_msg.document:
                    file_id = sent_msg.document.file_id
        finally:
            if local_file.exists():
                try:
                    local_file.unlink()
                except Exception:
                    pass

    elif images:
        if len(images) == 1:
            sent_msg = await client.send_photo(
                chat_id=chat_id,
                photo=images[0],
                caption=title
            )
            if sent_msg and sent_msg.photo:
                file_id = sent_msg.photo.file_id
        else:
            media_group = [
                InputMediaPhoto(media=img, caption=title if i == 0 else "")
                for i, img in enumerate(images[:10])
            ]
            sent_msgs = await client.send_media_group(
                chat_id=chat_id,
                media=media_group
            )
            if sent_msgs and sent_msgs[0].photo:
                file_id = sent_msgs[0].photo.file_id

    if not file_id and not sent_msg:
        raise Exception("Could not extract video or images from URL")

    return file_id


async def forward_cached_media(client: Client, chat_id: str, file_id: str, title: str):
    """Forward cached media file_id with fallback across video, document, and photo methods."""
    try:
        await client.send_video(chat_id=chat_id, video=file_id, caption=title)
        return
    except Exception:
        pass
    try:
        await client.send_document(chat_id=chat_id, document=file_id, caption=title)
        return
    except Exception:
        pass
    await client.send_photo(chat_id=chat_id, photo=file_id, caption=title)


async def show_album_page(client: Client, message_or_callback, page: int, index: int = 0, is_edit: bool = False):
    request_id = generate_request_id()
    user_id = message_or_callback.from_user.id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="show_album_page"):
        albums = await fetch_latest_albums(page=page)
        if not albums:
            text = "No albums found on this page."
            if is_edit:
                await message_or_callback.edit_text(text)
            else:
                await message_or_callback.reply(text)
            return

        if index >= len(albums):
            index = len(albums) - 1
        if index < 0:
            index = 0

        item = albums[index]
        existing = await get_album_by_url(item['url'])
        db_status = "Cached in DB ✅" if (existing and existing.get('telegram_file_id')) else ("In DB (Pending) 🟡" if existing else "Not Scraped 🆕")

        text = (
            f"<b>Album {index + 1} of {len(albums)} (Page {page})</b>\n\n"
            f"<b>Title:</b> {item['title']}\n"
            f"<b>Status:</b> {db_status}\n"
            f"<b>URL:</b> {item['url']}"
        )

        keyboard_buttons = []

        if existing and existing.get('telegram_file_id'):
            keyboard_buttons.append([InlineKeyboardButton("📤 Send to Channel (Cached)", callback_data=f"send_{page}_{index}")])
        else:
            keyboard_buttons.append([InlineKeyboardButton("📥 Scrape & Publish", callback_data=f"scrape_{page}_{index}")])

        nav_row = []
        if index > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"page_{page}_{index-1}"))
        if index < len(albums) - 1:
            nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"page_{page}_{index+1}"))
        if nav_row:
            keyboard_buttons.append(nav_row)

        keyboard_buttons.append([
            InlineKeyboardButton("🔄 Page -1", callback_data=f"page_{max(1, page-1)}_0"),
            InlineKeyboardButton(f"Page {page}", callback_data="noop"),
            InlineKeyboardButton("Page +1 🔄", callback_data=f"page_{page+1}_0")
        ])

        keyboard = InlineKeyboardMarkup(keyboard_buttons)

        if is_edit:
            await message_or_callback.edit_text(text, reply_markup=keyboard, disable_web_page_preview=True)
        else:
            await message_or_callback.reply(text, reply_markup=keyboard, disable_web_page_preview=True)

        log_event(events_logger, action="show_album_page", status="success", user_id=user_id, request_id=request_id,
                  details={"page": page, "index": index, "album_url": item['url']})


# ==================== COMMANDS ====================

@app.on_message(filters.command("start") & filters.private)
async def cmd_start(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        await message.reply("Unauthorized.")
        return
    await message.reply(
        "🤖 <b>MMS Scraper Admin Panel (Hydrogram)</b>\n\n"
        "<b>Commands:</b>\n"
        "/fetch - Browse latest albums with interactive pagination\n"
        "/fetchold [page] - Browse older pages\n"
        "/add [url] - Manually scrape and cache an album\n"
        "/search [query] - Search saved albums (interactive)\n"
        "/stats - Show detailed statistics\n"
        "/settings - Configure bot settings\n"
        "/poll - Trigger manual background poll\n"
    )


@app.on_message(filters.command("fetch") & filters.private)
async def cmd_fetch(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        return
    await show_album_page(client, message, page=1, index=0, is_edit=False)


@app.on_message(filters.command("fetchold") & filters.private)
async def cmd_fetchold(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    page = 2
    if len(parts) > 1 and parts[1].isdigit():
        page = int(parts[1])
    await show_album_page(client, message, page=page, index=0, is_edit=False)


@app.on_message(filters.command("stats") & filters.private)
async def cmd_stats(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        return

    if not await check_antiflood(client, message, "stats"):
        return

    stats_manager = get_stats_manager()
    stats = await stats_manager.get_full_stats()

    runtime = stats["runtime"]
    db = stats["database"]
    queue = stats["queue"]
    worker_status = stats["worker_status"]
    cron_status = stats["cron_status"]

    text = (
        f"📊 <b>Bot Statistics</b>\n\n"
        f"<b>Runtime:</b>\n"
        f"  Uptime: {runtime['uptime']}\n"
        f"  Commands processed: {runtime['commands_processed']}\n\n"
        f"<b>Scraping & Publishing:</b>\n"
        f"  Albums scraped (today/total): {runtime['albums_scraped_today']} / {runtime['albums_scraped_total']}\n"
        f"  Albums published (today/total): {runtime['albums_published_today']} / {runtime['albums_published_total']}\n"
        f"  Publish success rate: {runtime['publish_success_rate']}%\n"
        f"  Cache hit ratio: {runtime['cache_hit_ratio']}% (hits: {runtime['cache_hits']}, misses: {runtime['cache_misses']})\n"
        f"  Scrape failures: {runtime['scrape_failures']}\n"
        f"  Publish failures: {runtime['publish_failures']}\n"
        f"  FloodWait events: {runtime['floodwait_events']}\n\n"
        f"<b>Database:</b>\n"
        f"  Total albums: {db['total_albums']}\n"
        f"  Cached: {db['cached_albums']} ({db['cache_ratio']}%)\n"
        f"  Pending: {db['pending_albums']}\n"
        f"  Today: {db['today_total']} total, {db['today_cached']} cached\n\n"
        f"<b>Task Queue:</b>\n"
        f"  Queued: {queue['queued']}\n"
        f"  Running: {queue['running']}\n"
        f"  Completed: {queue['completed']}\n"
        f"  Max concurrency: {queue['max_concurrency']}\n"
        f"  Worker: {worker_status}\n\n"
        f"<b>Background Poller:</b>\n"
        f"  Status: {cron_status}\n"
    )

    if queue['active_tasks']:
        text += "\n<b>Active Tasks:</b>\n"
        for t in queue['active_tasks'][:5]:
            text += f"  • {t['name']} ({t['status']}) - {t['duration_ms']:.0f}ms\n"

    await message.reply(text)
    log_event(events_logger, action="stats", status="success", user_id=message.from_user.id)


@app.on_message(filters.command("settings") & filters.private)
async def cmd_settings(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        return

    poller = get_poller()
    status = poller.get_status()

    text = (
        f"⚙️ <b>Bot Settings</b>\n\n"
        f"<b>Background Poller:</b>\n"
        f"  Status: {'🟢 Enabled' if status['enabled'] else '🔴 Disabled'}\n"
        f"  Interval: {status['interval_minutes']} minutes\n"
        f"  Max pages: {status['max_pages']}\n"
        f"  Auto-cache: {'Yes' if status['auto_cache'] else 'No'}\n"
        f"  Last run: {status['last_run'] or 'Never'}\n"
        f"  Runs: {status['run_count']}, Errors: {status['error_count']}\n\n"
        f"<b>Task Queue:</b>\n"
        f"  Max concurrency: {QUEUE_MAX_CONCURRENCY}\n\n"
        f"<b>Anti-Flood:</b>\n"
        f"  Rate: {ANTIFLOOD_RATE} req/s\n"
        f"  Burst: {ANTIFLOOD_BURST}\n"
        f"  Duplicate window: {ANTIFLOOD_DUPLICATE_WINDOW}s\n\n"
        f"<b>Commands:</b>\n"
        f"  /poll - Trigger manual poll\n"
        f"  /poll_config [interval] [pages] [auto_cache:true|false] [enabled:true|false]"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Toggle Poller", callback_data="settings_toggle_poller")],
        [InlineKeyboardButton("⏱ Set Interval", callback_data="settings_set_interval")],
        [InlineKeyboardButton("📄 Set Max Pages", callback_data="settings_set_pages")],
        [InlineKeyboardButton("💾 Toggle Auto-Cache", callback_data="settings_toggle_autocache")],
    ])

    await message.reply(text, reply_markup=keyboard)


@app.on_message(filters.command("poll_config") & filters.private)
async def cmd_poll_config(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    poller = get_poller()

    interval = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else poller.interval_minutes
    pages = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else poller.max_pages
    auto_cache = poller.auto_cache
    enabled = poller.enabled

    for part in parts[3:]:
        if part.startswith("auto_cache:"):
            auto_cache = part.split(":")[1].lower() == "true"
        elif part.startswith("enabled:"):
            enabled = part.split(":")[1].lower() == "true"

    poller.configure(interval_minutes=interval, max_pages=pages, auto_cache=auto_cache, enabled=enabled)
    await message.reply(f"Poller configured: interval={interval}min, pages={pages}, auto_cache={auto_cache}, enabled={enabled}")


@app.on_message(filters.command("poll") & filters.private)
async def cmd_poll(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        return

    if not await check_antiflood(client, message, "poll"):
        return

    poller = get_poller()
    if not poller.enabled:
        await message.reply("Poller is disabled. Enable it in /settings first.")
        return

    await message.reply("🔄 Triggering manual poll...")
    result = await poller.trigger_manual_run()

    if "error" in result:
        await message.reply(f"❌ {result['error']}")
        return

    text = f"✅ Poll completed: found {result['new_albums']} new albums"
    if result['albums']:
        text += "\n\nNew albums:\n"
        for a in result['albums'][:10]:
            text += f"• {a['title']}\n"
    await message.reply(text)


# ==================== ADD COMMAND ====================

@app.on_message(filters.command("add") & filters.private)
async def cmd_add(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        return

    if not await check_antiflood(client, message, "add"):
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.reply("Usage: /add <url>")
        return
    url = parts[1].strip()

    request_id = generate_request_id()
    user_id = message.from_user.id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="add"):
        existing = await get_album_by_url(url)
        if existing and existing.get('telegram_file_id'):
            await message.reply("Found in MongoDB cache! Forwarding to channel...")
            await forward_cached_media(client, CHANNEL_ID, existing['telegram_file_id'], existing.get('title', url))

            stats_manager = get_stats_manager()
            stats_manager.record_publish(success=True, from_cache=True)

            log_event(events_logger, action="add_cached", status="success", user_id=user_id, request_id=request_id,
                      details={"url": url})
            return

        await message.reply("Queued for scraping...")

        async def scrape_and_publish():
            details = await fetch_album_details(url)
            if not details or (not details.get('video_url') and not details.get('images')):
                raise Exception("Could not extract video or images from URL")

            title = url.split('/')[-2].replace('-', ' ').title() if len(url.split('/')) > 2 else "MMS Album"
            album_data = {
                "title": title,
                "url": url,
                "media_type": details.get('media_type', 'video'),
                "video_url": details.get('video_url'),
                "images": details.get('images', []),
                "telegram_file_id": None,
                "status": "pending",
            }
            await save_album(album_data)

            file_id = await publish_media_to_channel(client, CHANNEL_ID, title, details, url)
            if file_id:
                await update_telegram_file_id(url, file_id)
                return {"success": True, "file_id": file_id}
            else:
                raise Exception("Published media but failed to capture file_id")

        queue = get_queue()
        task = await queue.enqueue(
            name=f"add_{url}",
            coro_factory=scrape_and_publish,
            priority=5,
            user_id=user_id,
            metadata={"url": url},
        )

        await message.reply(f"✅ Scraping queued (task: {task.id}). Check /stats for progress.")

        log_event(events_logger, action="add_queued", status="queued", user_id=user_id, request_id=request_id,
                  details={"task_id": task.id, "url": url})


# ==================== ENHANCED SEARCH ====================

@app.on_message(filters.command("search") & filters.private)
async def cmd_search(client: Client, message: Message):
    if not is_admin(message.from_user.id):
        return

    if not await check_antiflood(client, message, "search"):
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await show_search_help(message)
        return

    args = parts[1].split()
    query = ""
    status_filter = "all"
    page = 1

    for arg in args:
        if arg.startswith("status:"):
            status_filter = arg.split(":")[1]
        elif arg.startswith("page:"):
            page = int(arg.split(":")[1])
        else:
            query = arg if not query else f"{query} {arg}"

    await show_search_results(client, message, query, status_filter, page)


async def show_search_help(message: Message):
    text = (
        "🔍 <b>Search Usage:</b>\n\n"
        "<code>/search &lt;query&gt; [status:cached|pending|all] [page:N]</code>\n\n"
        "<b>Examples:</b>\n"
        "• <code>/search abc</code> - Search all\n"
        "• <code>/search abc status:cached</code> - Only cached\n"
        "• <code>/search abc status:pending page:2</code> - Pending, page 2"
    )
    await message.reply(text)


async def show_search_results(client: Client, message: Message, query: str, status_filter: str, page: int):
    limit = 10
    offset = (page - 1) * limit

    request_id = generate_request_id()
    user_id = message.from_user.id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="search"):
        results = await search_albums_advanced(query, status_filter, limit, offset)
        total = await search_albums_count(query, status_filter)
        total_pages = (total + limit - 1) // limit

        if not results:
            await message.reply("No matching albums found in MongoDB cache.")
            return

        text = f"🔍 <b>Search Results for '{query}' (page {page}/{total_pages}):</b>\n"
        text += f"<b>Filter:</b> {status_filter} | <b>Total:</b> {total}\n\n"

        keyboard_buttons = []

        for idx, r in enumerate(results, 1):
            cached = "✅ Cached" if r.get('telegram_file_id') else "🟡 Pending"
            text += f"{idx}. <b>{r['title']}</b> ({cached})\n<code>{r['url']}</code>\n\n"

            row = []
            if r.get('telegram_file_id'):
                row.append(InlineKeyboardButton("📤 Send", callback_data=f"search_send_{r['url']}"))
            else:
                row.append(InlineKeyboardButton("📥 Scrape", callback_data=f"search_scrape_{r['url']}"))
            keyboard_buttons.append(row)

        nav_row = []
        if page > 1:
            nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"search_page_{query}_{status_filter}_{page-1}"))
        if page < total_pages:
            nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"search_page_{query}_{status_filter}_{page+1}"))
        if nav_row:
            keyboard_buttons.append(nav_row)

        filter_row = [
            InlineKeyboardButton("All", callback_data=f"search_filter_{query}_all_1"),
            InlineKeyboardButton("Cached", callback_data=f"search_filter_{query}_cached_1"),
            InlineKeyboardButton("Pending", callback_data=f"search_filter_{query}_pending_1"),
        ]
        keyboard_buttons.append(filter_row)

        keyboard = InlineKeyboardMarkup(keyboard_buttons)
        await message.reply(text, reply_markup=keyboard, disable_web_page_preview=True)

        log_event(events_logger, action="search", status="success", user_id=user_id, request_id=request_id,
                  details={"query": query, "filter": status_filter, "page": page, "results": len(results), "total": total})


# ==================== CALLBACK QUERY HANDLER ====================

@app.on_callback_query()
async def cb_handler(client: Client, callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    data = callback.data

    if data == "noop" or data.endswith("_noop"):
        await callback.answer()
        return

    if data == "settings_toggle_poller":
        poller = get_poller()
        new_enabled = not poller.enabled
        poller.configure(enabled=new_enabled)
        status = "enabled" if new_enabled else "disabled"
        await callback.answer(f"Poller {status}")
        try:
            await callback.message.delete()
        except Exception:
            pass
        return

    if data == "settings_toggle_autocache":
        poller = get_poller()
        new_autocache = not poller.auto_cache
        poller.configure(auto_cache=new_autocache)
        status = "enabled" if new_autocache else "disabled"
        await callback.answer(f"Auto-cache {status}")
        try:
            await callback.message.delete()
        except Exception:
            pass
        return

    if data.startswith("page_"):
        parts = data.split("_")
        if len(parts) == 3:
            _, page_str, index_str = parts
            await show_album_page(client, callback.message, page=int(page_str), index=int(index_str), is_edit=True)
        await callback.answer()
        return

    if data.startswith("scrape_") or data.startswith("send_"):
        parts = data.split("_")
        action = parts[0]
        page = int(parts[1])
        index = int(parts[2])

        if not await check_antiflood(client, callback, action):
            return

        request_id = generate_request_id()
        user_id = callback.from_user.id

        with LogContext(main_logger, request_id=request_id, user_id=user_id, action=action):
            albums = await fetch_latest_albums(page=page)
            if not albums or index >= len(albums):
                await callback.answer("Album not found.", show_alert=True)
                return

            item = albums[index]
            url = item['url']
            existing = await get_album_by_url(url)

            if action == "send" and existing and existing.get('telegram_file_id'):
                await callback.answer("Forwarding from MongoDB cache...")
                await forward_cached_media(client, CHANNEL_ID, existing['telegram_file_id'], item['title'])
                await callback.message.reply(f"✅ Successfully sent cached album to {CHANNEL_ID}")

                stats_manager = get_stats_manager()
                stats_manager.record_publish(success=True, from_cache=True)
                return

            await callback.answer("Queued for scraping...")

            async def scrape_and_publish():
                details = await fetch_album_details(url)
                if not details or (not details.get('video_url') and not details.get('images')):
                    raise Exception("Could not extract video or images from URL")

                album_data = {
                    "title": item['title'],
                    "url": url,
                    "media_type": details.get('media_type', 'video'),
                    "video_url": details.get('video_url'),
                    "images": details.get('images', []),
                    "telegram_file_id": None,
                    "status": "pending",
                }
                await save_album(album_data)

                file_id = await publish_media_to_channel(client, CHANNEL_ID, item['title'], details, url)
                if file_id:
                    await update_telegram_file_id(url, file_id)
                    return {"success": True, "file_id": file_id}
                else:
                    raise Exception("Published media but failed to capture file_id")

            queue = get_queue()
            task = await queue.enqueue(
                name=f"scrape_publish_{url}",
                coro_factory=scrape_and_publish,
                priority=5,
                user_id=user_id,
                metadata={"url": url, "title": item['title'], "page": page, "index": index},
            )

            await callback.message.reply(f"✅ Scraping queued (task: {task.id}). Check /stats for progress.")
        return

    if data.startswith("search_page_") or data.startswith("search_filter_"):
        parts = data.split("_", 4)
        if len(parts) >= 5:
            _, _, query, status_filter, page_str = parts
            await show_search_results(client, callback.message, query, status_filter, int(page_str))
        await callback.answer()
        return

    if data.startswith("search_send_") or data.startswith("search_scrape_"):
        parts = data.split("_", 2)
        action = parts[1]
        url = parts[2]

        request_id = generate_request_id()
        user_id = callback.from_user.id

        with LogContext(main_logger, request_id=request_id, user_id=user_id, action=f"search_{action}"):
            existing = await get_album_by_url(url)

            if action == "send" and existing and existing.get('telegram_file_id'):
                await callback.answer("Forwarding from cache...")
                await forward_cached_media(client, CHANNEL_ID, existing['telegram_file_id'], existing.get('title', url))
                await callback.message.reply(f"✅ Sent to {CHANNEL_ID}")

                stats_manager = get_stats_manager()
                stats_manager.record_publish(success=True, from_cache=True)
                return

            await callback.answer("Queued for scraping...")

            async def scrape_and_publish():
                details = await fetch_album_details(url)
                if not details or (not details.get('video_url') and not details.get('images')):
                    raise Exception("Could not extract video or images from URL")

                title = existing.get('title') if (existing and existing.get('title')) else (url.split('/')[-2].replace('-', ' ').title() if len(url.split('/')) > 2 else "MMS Album")
                album_data = {
                    "title": title,
                    "url": url,
                    "media_type": details.get('media_type', 'video'),
                    "video_url": details.get('video_url'),
                    "images": details.get('images', []),
                    "telegram_file_id": None,
                    "status": "pending",
                }
                await save_album(album_data)

                file_id = await publish_media_to_channel(client, CHANNEL_ID, title, details, url)
                if file_id:
                    await update_telegram_file_id(url, file_id)
                    return {"success": True, "file_id": file_id}
                else:
                    raise Exception("Failed to capture file_id")

            queue = get_queue()
            task = await queue.enqueue(
                name=f"search_scrape_{url}",
                coro_factory=scrape_and_publish,
                priority=5,
                user_id=user_id,
                metadata={"url": url},
            )

            await callback.message.reply(f"✅ Scraping queued (task: {task.id})")
        return

    await callback.answer()


# ==================== MAIN ====================

async def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN":
        main_logger.error("Please configure BOT_TOKEN in .env")
        return

    main_logger.info("Starting MMS Scraper Bot (Hydrogram)...")

    # Start background health server for Render port binding
    threading.Thread(target=run_health_server, daemon=True).start()

    await init_queue(max_concurrency=QUEUE_MAX_CONCURRENCY)
    await init_antiflood(
        default_rate=ANTIFLOOD_RATE,
        default_burst=ANTIFLOOD_BURST,
        duplicate_window=ANTIFLOOD_DUPLICATE_WINDOW,
    )
    await init_poller(
        interval_minutes=POLLER_INTERVAL_MINUTES,
        max_pages=POLLER_MAX_PAGES,
        auto_cache=POLLER_AUTO_CACHE,
        enabled=POLLER_ENABLED,
    )

    main_logger.info("Bot started successfully (Hydrogram)")

    # Clear any conflicting webhooks so long-polling receives updates
    try:
        async with httpx.AsyncClient() as client:
            await client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/deleteWebhook?drop_pending_updates=true")
            main_logger.info("Cleared any active Telegram webhooks for polling")
    except Exception as e:
        main_logger.warning(f"Failed to clear webhook: {e}")

    try:
        await app.start()
        main_logger.info("Hydrogram client started, idling...")
        await idle()
    except Exception as e:
        main_logger.error(f"Runtime error: {e}")
    finally:
        try:
            await app.stop()
        except Exception:
            pass
        await shutdown_queue()
        await shutdown_poller()
        main_logger.info("Bot stopped")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
