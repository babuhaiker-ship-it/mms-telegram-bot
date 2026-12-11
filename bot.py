import sys
import uuid
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.storage.memory import MemoryStorage

from config import (
    BOT_TOKEN, ADMIN_IDS, CHANNEL_ID, BASE_URL,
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

router = Router()


def is_admin(user_id: int) -> bool:
    if not ADMIN_IDS:
        return True
    return user_id in ADMIN_IDS


# ==================== HELPER FUNCTIONS ====================

def generate_request_id() -> str:
    return str(uuid.uuid4())[:8]


async def check_antiflood(callback_or_message, action: str) -> bool:
    """Check anti-flood middleware. Returns True if allowed, False if blocked."""
    user_id = callback_or_message.from_user.id
    antiflood = get_antiflood()
    allowed, wait, is_duplicate = antiflood.check(user_id, action)

    if is_duplicate:
        await callback_or_message.answer("⏳ Please wait before repeating this action.", show_alert=True)
        log_event(events_logger, action=action, status="duplicate_blocked", user_id=user_id)
        return False

    if not allowed:
        await callback_or_message.answer(f"⏱ Rate limited. Wait {wait:.1f}s.", show_alert=True)
        log_event(events_logger, action=action, status="rate_limited", user_id=user_id, details={"wait_seconds": wait})
        return False

    return True


async def show_album_page(message_or_callback, page: int, index: int = 0, is_edit: bool = False):
    request_id = generate_request_id()
    user_id = message_or_callback.from_user.id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="show_album_page"):
        albums = await fetch_latest_albums(page=page)
        if not albums:
            text = "No albums found on this page."
            if is_edit:
                await message_or_callback.message.edit_text(text)
            else:
                await message_or_callback.answer(text)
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

        # Action row
        if existing and existing.get('telegram_file_id'):
            keyboard_buttons.append([InlineKeyboardButton(text="📤 Send to Channel (Cached)", callback_data=f"send_{page}_{index}")])
        else:
            keyboard_buttons.append([InlineKeyboardButton(text="📥 Scrape & Publish", callback_data=f"scrape_{page}_{index}")])

        # Navigation row
        nav_row = []
        if index > 0:
            nav_row.append(InlineKeyboardButton(text="⬅️ Prev", callback_data=f"page_{page}_{index-1}"))
        if index < len(albums) - 1:
            nav_row.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"page_{page}_{index+1}"))
        if nav_row:
            keyboard_buttons.append(nav_row)

        # Page jumping row
        keyboard_buttons.append([
            InlineKeyboardButton(text="🔄 Page -1", callback_data=f"page_{max(1, page-1)}_0"),
            InlineKeyboardButton(text=f"Page {page}", callback_data="noop"),
            InlineKeyboardButton(text="Page +1 🔄", callback_data=f"page_{page+1}_0")
        ])

        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)

        if is_edit:
            await message_or_callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML", disable_web_page_preview=True)
        else:
            await message_or_callback.answer(text, reply_markup=keyboard, parse_mode="HTML", disable_web_page_preview=True)

        log_event(events_logger, action="show_album_page", status="success", user_id=user_id, request_id=request_id,
                  details={"page": page, "index": index, "album_url": item['url']})


# ==================== COMMANDS ====================

@router.message(Command("start"))
async def cmd_start(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Unauthorized.")
        return
    await message.answer(
        "🤖 <b>MMS Scraper Admin Panel</b>\n\n"
        "<b>Commands:</b>\n"
        "/fetch - Browse latest albums with interactive pagination\n"
        "/fetchold [page] - Browse older pages\n"
        "/add [url] - Manually scrape and cache an album\n"
        "/search [query] - Search saved albums (interactive)\n"
        "/stats - Show detailed statistics\n"
        "/settings - Configure bot settings\n"
        "/poll - Trigger manual background poll\n",
        parse_mode="HTML"
    )


@router.message(Command("fetch"))
async def cmd_fetch(message: Message):
    if not is_admin(message.from_user.id):
        return
    await show_album_page(message, page=1, index=0, is_edit=False)


@router.message(Command("fetchold"))
async def cmd_fetchold(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    page = 2
    if len(parts) > 1 and parts[1].isdigit():
        page = int(parts[1])
    await show_album_page(message, page=page, index=0, is_edit=False)


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not await check_antiflood(message, "stats"):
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

    await message.answer(text, parse_mode="HTML")
    log_event(events_logger, action="stats", status="success", user_id=message.from_user.id)


@router.message(Command("settings"))
async def cmd_settings(message: Message):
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

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Toggle Poller", callback_data="settings_toggle_poller")],
        [InlineKeyboardButton(text="⏱ Set Interval", callback_data="settings_set_interval")],
        [InlineKeyboardButton(text="📄 Set Max Pages", callback_data="settings_set_pages")],
        [InlineKeyboardButton(text="💾 Toggle Auto-Cache", callback_data="settings_toggle_autocache")],
    ])

    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)


@router.callback_query(F.data == "settings_toggle_poller")
async def cb_toggle_poller(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    poller = get_poller()
    new_enabled = not poller.enabled
    poller.configure(enabled=new_enabled)

    status = "enabled" if new_enabled else "disabled"
    await callback.answer(f"Poller {status}")
    await cmd_settings(callback.message)


@router.callback_query(F.data == "settings_toggle_autocache")
async def cb_toggle_autocache(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    poller = get_poller()
    new_autocache = not poller.auto_cache
    poller.configure(auto_cache=new_autocache)

    status = "enabled" if new_autocache else "disabled"
    await callback.answer(f"Auto-cache {status}")
    await cmd_settings(callback.message)


@router.message(Command("poll_config"))
async def cmd_poll_config(message: Message):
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
    await message.answer(f"Poller configured: interval={interval}min, pages={pages}, auto_cache={auto_cache}, enabled={enabled}")


@router.message(Command("poll"))
async def cmd_poll(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not await check_antiflood(message, "poll"):
        return

    poller = get_poller()
    if not poller.enabled:
        await message.answer("Poller is disabled. Enable it in /settings first.")
        return

    await message.answer("🔄 Triggering manual poll...")
    result = await poller.trigger_manual_run()

    if "error" in result:
        await message.answer(f"❌ {result['error']}")
        return

    text = f"✅ Poll completed: found {result['new_albums']} new albums"
    if result['albums']:
        text += "\n\nNew albums:\n"
        for a in result['albums'][:10]:
            text += f"• {a['title']}\n"
    await message.answer(text)


# ==================== NAVIGATION CALLBACKS ====================

@router.callback_query(F.data.startswith("page_"))
async def cb_navigate(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    if callback.data == "page_noop" or callback.data.endswith("_noop"):
        await callback.answer()
        return

    parts = callback.data.split("_")
    if len(parts) == 3:
        _, page_str, index_str = parts
        page = int(page_str)
        index = int(index_str)
        await show_album_page(callback, page=page, index=index, is_edit=True)
    await callback.answer()


# ==================== ACTION CALLBACKS (SCRAPE/SEND) ====================

@router.callback_query(F.data.startswith("scrape_") | F.data.startswith("send_"))
async def cb_action(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    if not await check_antiflood(callback, callback.data.split("_")[0]):
        return

    parts = callback.data.split("_")
    action = parts[0]
    page = int(parts[1])
    index = int(parts[2])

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
            await callback.bot.send_video(chat_id=CHANNEL_ID, video=existing['telegram_file_id'], caption=item['title'])
            await callback.message.answer(f"✅ Successfully sent cached album to {CHANNEL_ID}")

            stats_manager = get_stats_manager()
            stats_manager.record_publish(success=True, from_cache=True)

            log_event(events_logger, action="send_cached", status="success", user_id=user_id, request_id=request_id,
                      details={"url": url, "title": item['title']})
            return

        # Scrape & Publish - queue as background task
        await callback.answer("Queued for scraping...")

        async def scrape_and_publish():
            details = await fetch_album_details(url)
            if not details or not details['video_url']:
                raise Exception("Failed to extract video URL from page")

            album_data = {
                "title": item['title'],
                "url": url,
                "video_url": details['video_url'],
                "images": details['images'],
                "telegram_file_id": None,
                "status": "pending",
            }
            await save_album(album_data)

            # Send to Telegram Channel to cache file_id
            sent_msg = await callback.bot.send_video(chat_id=CHANNEL_ID, video=details['video_url'], caption=item['title'])
            if sent_msg.video:
                file_id = sent_msg.video.file_id
                await update_telegram_file_id(url, file_id)
                return {"success": True, "file_id": file_id}
            else:
                raise Exception("Published video but failed to capture file_id")

        queue = get_queue()
        task = await queue.enqueue(
            name=f"scrape_publish_{url}",
            coro_factory=scrape_and_publish,
            priority=5,
            user_id=user_id,
            metadata={"url": url, "title": item['title'], "page": page, "index": index},
        )

        await callback.message.answer(
            f"✅ Scraping queued (task: {task.id}).\n"
            f"Check /stats for progress."
        )

        log_event(events_logger, action="scrape_queued", status="queued", user_id=user_id, request_id=request_id,
                  details={"task_id": task.id, "url": url, "title": item['title']})


# ==================== ADD COMMAND ====================

@router.message(Command("add"))
async def cmd_add(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not await check_antiflood(message, "add"):
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Usage: /add <url>")
        return
    url = parts[1].strip()

    request_id = generate_request_id()
    user_id = message.from_user.id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="add"):
        existing = await get_album_by_url(url)
        if existing and existing.get('telegram_file_id'):
            await message.answer("Found in MongoDB cache! Forwarding to channel...")
            await message.bot.send_video(chat_id=CHANNEL_ID, video=existing['telegram_file_id'], caption=existing.get('title', url))

            stats_manager = get_stats_manager()
            stats_manager.record_publish(success=True, from_cache=True)

            log_event(events_logger, action="add_cached", status="success", user_id=user_id, request_id=request_id,
                      details={"url": url})
            return

        await message.answer("Queued for scraping...")

        async def scrape_and_publish():
            details = await fetch_album_details(url)
            if not details or not details['video_url']:
                raise Exception("Could not extract video from URL")

            title = url.split('/')[-2].replace('-', ' ').title()
            album_data = {
                "title": title,
                "url": url,
                "video_url": details['video_url'],
                "images": details['images'],
                "telegram_file_id": None,
                "status": "pending",
            }
            await save_album(album_data)

            sent_msg = await message.bot.send_video(chat_id=CHANNEL_ID, video=details['video_url'], caption=title)
            if sent_msg.video:
                file_id = sent_msg.video.file_id
                await update_telegram_file_id(url, file_id)
                return {"success": True, "file_id": file_id}
            else:
                raise Exception("Published video but failed to capture file_id")

        queue = get_queue()
        task = await queue.enqueue(
            name=f"add_{url}",
            coro_factory=scrape_and_publish,
            priority=5,
            user_id=user_id,
            metadata={"url": url},
        )

        await message.answer(f"✅ Scraping queued (task: {task.id}). Check /stats for progress.")

        log_event(events_logger, action="add_queued", status="queued", user_id=user_id, request_id=request_id,
                  details={"task_id": task.id, "url": url})


# ==================== ENHANCED SEARCH ====================

@router.message(Command("search"))
async def cmd_search(message: Message):
    if not is_admin(message.from_user.id):
        return

    if not await check_antiflood(message, "search"):
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await show_search_help(message)
        return

    # Parse: /search [query] [status:cached|pending|all] [page:N]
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

    await show_search_results(message, query, status_filter, page)


async def show_search_help(message: Message):
    text = (
        "🔍 <b>Search Usage:</b>\n\n"
        "<code>/search &lt;query&gt; [status:cached|pending|all] [page:N]</code>\n\n"
        "<b>Examples:</b>\n"
        "• <code>/search abc</code> - Search all\n"
        "• <code>/search abc status:cached</code> - Only cached\n"
        "• <code>/search abc status:pending page:2</code> - Pending, page 2"
    )
    await message.answer(text, parse_mode="HTML")


async def show_search_results(message: Message, query: str, status_filter: str, page: int):
    limit = 10
    offset = (page - 1) * limit

    request_id = generate_request_id()
    user_id = message.from_user.id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="search"):
        results = await search_albums_advanced(query, status_filter, limit, offset)
        total = await search_albums_count(query, status_filter)
        total_pages = (total + limit - 1) // limit

        if not results:
            await message.answer("No matching albums found in MongoDB cache.")
            return

        text = f"🔍 <b>Search Results for '{query}' (page {page}/{total_pages}):</b>\n"
        text += f"<b>Filter:</b> {status_filter} | <b>Total:</b> {total}\n\n"

        keyboard_buttons = []

        for idx, r in enumerate(results, 1):
            cached = "✅ Cached" if r.get('telegram_file_id') else "🟡 Pending"
            text += f"{idx}. <b>{r['title']}</b> ({cached})\n<code>{r['url']}</code>\n\n"

            # Action buttons for each result
            row = []
            if r.get('telegram_file_id'):
                row.append(InlineKeyboardButton(text="📤 Send", callback_data=f"search_send_{r['url']}"))
            else:
                row.append(InlineKeyboardButton(text="📥 Scrape", callback_data=f"search_scrape_{r['url']}"))
            keyboard_buttons.append(row)

        # Pagination
        nav_row = []
        if page > 1:
            nav_row.append(InlineKeyboardButton(text="⬅️ Prev", callback_data=f"search_page_{query}_{status_filter}_{page-1}"))
        if page < total_pages:
            nav_row.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"search_page_{query}_{status_filter}_{page+1}"))
        if nav_row:
            keyboard_buttons.append(nav_row)

        # Filter buttons
        filter_row = [
            InlineKeyboardButton(text="All", callback_data=f"search_filter_{query}_all_1"),
            InlineKeyboardButton(text="Cached", callback_data=f"search_filter_{query}_cached_1"),
            InlineKeyboardButton(text="Pending", callback_data=f"search_filter_{query}_pending_1"),
        ]
        keyboard_buttons.append(filter_row)

        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
        await message.answer(text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True)

        log_event(events_logger, action="search", status="success", user_id=user_id, request_id=request_id,
                  details={"query": query, "filter": status_filter, "page": page, "results": len(results), "total": total})


@router.callback_query(F.data.startswith("search_page_"))
async def cb_search_page(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    # Format: search_page_{query}_{status}_{page}
    parts = callback.data.split("_", 4)
    if len(parts) < 5:
        await callback.answer("Invalid callback", show_alert=True)
        return

    _, _, query, status_filter, page_str = parts
    page = int(page_str)

    await show_search_results(callback.message, query, status_filter, page)
    await callback.answer()


@router.callback_query(F.data.startswith("search_filter_"))
async def cb_search_filter(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    # Format: search_filter_{query}_{status}_{page}
    parts = callback.data.split("_", 4)
    if len(parts) < 5:
        await callback.answer("Invalid callback", show_alert=True)
        return

    _, _, query, status_filter, page_str = parts
    page = int(page_str)

    await show_search_results(callback.message, query, status_filter, page)
    await callback.answer()


@router.callback_query(F.data.startswith("search_send_") | F.data.startswith("search_scrape_"))
async def cb_search_action(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    parts = callback.data.split("_", 2)
    action = parts[1]
    url = parts[2]

    request_id = generate_request_id()
    user_id = callback.from_user.id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action=f"search_{action}"):
        existing = await get_album_by_url(url)

        if action == "send" and existing and existing.get('telegram_file_id'):
            await callback.answer("Forwarding from cache...")
            await callback.bot.send_video(chat_id=CHANNEL_ID, video=existing['telegram_file_id'], caption=existing.get('title', url))
            await callback.message.answer(f"✅ Sent to {CHANNEL_ID}")

            stats_manager = get_stats_manager()
            stats_manager.record_publish(success=True, from_cache=True)
            return

        # Scrape
        await callback.answer("Queued for scraping...")

        async def scrape_and_publish():
            details = await fetch_album_details(url)
            if not details or not details['video_url']:
                raise Exception("Failed to extract video URL")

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

            sent_msg = await callback.bot.send_video(chat_id=CHANNEL_ID, video=details['video_url'], caption=title)
            if sent_msg.video:
                file_id = sent_msg.video.file_id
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

        await callback.message.answer(f"✅ Scraping queued (task: {task.id})")


# ==================== MAIN ====================

async def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN":
        main_logger.error("Please configure BOT_TOKEN in .env")
        return

    # Initialize logging
    main_logger.info("Starting MMS Scraper Bot...")

    # Initialize components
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

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    # Startup
    main_logger.info("Bot started successfully")

    try:
        await dp.start_polling(bot)
    finally:
        await shutdown_queue()
        await shutdown_poller()
        await bot.session.close()
        main_logger.info("Bot stopped")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())