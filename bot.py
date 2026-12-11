import sys
import os
import uuid
import threading
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
from telethon import TelegramClient, events, Button
import httpx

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

# Background HTTP Health Server for Render port binding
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

client = TelegramClient('mms_bot_session', API_ID, API_HASH)


def is_admin(user_id: int) -> bool:
    if not ADMIN_IDS:
        return True
    return user_id in ADMIN_IDS


def get_target_channel():
    if isinstance(CHANNEL_ID, int):
        return CHANNEL_ID
    if str(CHANNEL_ID).lstrip('-').isdigit():
        return int(CHANNEL_ID)
    return CHANNEL_ID


def generate_request_id() -> str:
    return str(uuid.uuid4())[:8]


async def check_antiflood(event, action: str) -> bool:
    user_id = event.sender_id
    antiflood = get_antiflood()
    allowed, wait, is_duplicate = antiflood.check(user_id, action)

    if is_duplicate:
        await event.answer("⏳ Please wait before repeating this action.", alert=True)
        log_event(events_logger, action=action, status="duplicate_blocked", user_id=user_id)
        return False

    if not allowed:
        msg = f"⏱ Rate limited. Wait {wait:.1f}s."
        await event.answer(msg, alert=True)
        log_event(events_logger, action=action, status="rate_limited", user_id=user_id, details={"wait_seconds": wait})
        return False

    return True


async def publish_media_to_channel(tel_client: TelegramClient, chat_id, title: str, details: dict, url: str) -> str:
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

            sent_msg = await tel_client.send_file(
                chat_id,
                file=str(local_file),
                caption=title,
                supports_streaming=True
            )
            if sent_msg:
                file_id = getattr(sent_msg, 'id', None) or str(sent_msg)
        finally:
            if local_file.exists():
                try:
                    local_file.unlink()
                except Exception:
                    pass

    elif images:
        if len(images) == 1:
            sent_msg = await tel_client.send_file(
                chat_id,
                file=images[0],
                caption=title
            )
            if sent_msg:
                file_id = getattr(sent_msg, 'id', None)
        else:
            sent_msg = await tel_client.send_file(
                chat_id,
                file=images[:10],
                caption=title
            )
            if sent_msg:
                file_id = getattr(sent_msg, 'id', None)

    if not file_id and not sent_msg:
        raise Exception("Could not extract video or images from URL")

    return str(file_id or "uploaded")


async def forward_cached_media(tel_client: TelegramClient, chat_id, file_id: str, title: str):
    try:
        await tel_client.send_message(chat_id, title, file=file_id)
    except Exception as e:
        main_logger.warning(f"Forward cached failed: {e}")


async def show_album_page(event, page: int, index: int = 0, is_edit: bool = False):
    request_id = generate_request_id()
    user_id = event.sender_id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="show_album_page"):
        albums = await fetch_latest_albums(page=page)
        if not albums:
            text = "No albums found on this page."
            if is_edit:
                await event.edit(text)
            else:
                await event.respond(text)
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

        buttons = []
        if existing and existing.get('telegram_file_id'):
            buttons.append([Button.inline("📤 Send to Channel (Cached)", data=f"send_{page}_{index}".encode())])
        else:
            buttons.append([Button.inline("📥 Scrape & Publish", data=f"scrape_{page}_{index}".encode())])

        nav_row = []
        if index > 0:
            nav_row.append(Button.inline("⬅️ Prev", data=f"page_{page}_{index-1}".encode()))
        if index < len(albums) - 1:
            nav_row.append(Button.inline("Next ➡️", data=f"page_{page}_{index+1}".encode()))
        if nav_row:
            buttons.append(nav_row)

        buttons.append([
            Button.inline("🔄 Page -1", data=f"page_{max(1, page-1)}_0".encode()),
            Button.inline(f"Page {page}", data=b"noop"),
            Button.inline("Page +1 🔄", data=f"page_{page+1}_0".encode())
        ])

        if is_edit:
            await event.edit(text, parse_mode='html', buttons=buttons)
        else:
            await event.respond(text, parse_mode='html', buttons=buttons)


# ==================== COMMANDS ====================

@client.on(events.NewMessage(pattern=r'^/start', func=lambda e: e.is_private))
async def cmd_start(event):
    if not is_admin(event.sender_id):
        await event.respond("Unauthorized.")
        return
    await event.respond(
        "🤖 <b>MMS Scraper Admin Panel (Telethon)</b>\n\n"
        "<b>Commands:</b>\n"
        "/fetch - Browse latest albums with interactive pagination\n"
        "/fetchold [page] - Browse older pages\n"
        "/add [url] - Manually scrape and cache an album\n"
        "/search [query] - Search saved albums (interactive)\n"
        "/stats - Show detailed statistics\n"
        "/settings - Configure bot settings\n"
        "/poll - Trigger manual background poll\n",
        parse_mode='html'
    )


@client.on(events.NewMessage(pattern=r'^/fetch', func=lambda e: e.is_private))
async def cmd_fetch(event):
    if not is_admin(event.sender_id):
        return
    await show_album_page(event, page=1, index=0, is_edit=False)


@client.on(events.NewMessage(pattern=r'^/fetchold', func=lambda e: e.is_private))
async def cmd_fetchold(event):
    if not is_admin(event.sender_id):
        return
    parts = event.text.split()
    page = 2
    if len(parts) > 1 and parts[1].isdigit():
        page = int(parts[1])
    await show_album_page(event, page=page, index=0, is_edit=False)


@client.on(events.NewMessage(pattern=r'^/stats', func=lambda e: e.is_private))
async def cmd_stats(event):
    if not is_admin(event.sender_id):
        return
    if not await check_antiflood(event, "stats"):
        return

    stats_manager = get_stats_manager()
    stats = await stats_manager.get_full_stats()

    runtime = stats["runtime"]
    db = stats["database"]
    queue = stats["queue"]

    text = (
        f"📊 <b>Bot Statistics (Telethon)</b>\n\n"
        f"<b>Runtime:</b>\n"
        f"  Uptime: {runtime['uptime']}\n"
        f"  Commands processed: {runtime['commands_processed']}\n\n"
        f"<b>Database:</b>\n"
        f"  Total albums: {db['total_albums']}\n"
        f"  Cached: {db['cached_albums']} ({db['cache_ratio']}%)\n"
        f"  Pending: {db['pending_albums']}\n\n"
        f"<b>Task Queue:</b>\n"
        f"  Queued: {queue['queued']}\n"
        f"  Running: {queue['running']}\n"
        f"  Completed: {queue['completed']}\n"
    )
    await event.respond(text, parse_mode='html')


@client.on(events.NewMessage(pattern=r'^/settings', func=lambda e: e.is_private))
async def cmd_settings(event):
    if not is_admin(event.sender_id):
        return
    poller = get_poller()
    status = poller.get_status()
    text = (
        f"⚙️ <b>Bot Settings</b>\n\n"
        f"<b>Background Poller:</b>\n"
        f"  Status: {'🟢 Enabled' if status['enabled'] else '🔴 Disabled'}\n"
        f"  Interval: {status['interval_minutes']} minutes\n"
    )
    buttons = [[Button.inline("🔄 Toggle Poller", data=b"settings_toggle_poller")]]
    await event.respond(text, parse_mode='html', buttons=buttons)


@client.on(events.NewMessage(pattern=r'^/poll', func=lambda e: e.is_private))
async def cmd_poll(event):
    if not is_admin(event.sender_id):
        return
    poller = get_poller()
    if not poller.enabled:
        await event.respond("Poller is disabled.")
        return
    await event.respond("🔄 Triggering manual poll...")
    result = await poller.trigger_manual_run()
    await event.respond(f"✅ Poll completed: found {result.get('new_albums', 0)} new albums")


@client.on(events.NewMessage(pattern=r'^/add', func=lambda e: e.is_private))
async def cmd_add(event):
    if not is_admin(event.sender_id):
        return
    parts = event.text.split(maxsplit=1)
    if len(parts) < 2:
        await event.respond("Usage: /add <url>")
        return
    url = parts[1].strip()

    request_id = generate_request_id()
    user_id = event.sender_id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="add"):
        existing = await get_album_by_url(url)
        if existing and existing.get('telegram_file_id'):
            await event.respond("Found in cache! Forwarding to channel...")
            await forward_cached_media(client, get_target_channel(), existing['telegram_file_id'], existing.get('title', url))
            return

        await event.respond("Queued for scraping...")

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

            file_id = await publish_media_to_channel(client, get_target_channel(), title, details, url)
            if file_id:
                await update_telegram_file_id(url, file_id)
                return {"success": True, "file_id": file_id}
            else:
                raise Exception("Failed to capture file_id")

        queue = get_queue()
        task = await queue.enqueue(
            name=f"add_{url}",
            coro_factory=scrape_and_publish,
            priority=5,
            user_id=user_id,
            metadata={"url": url},
        )
        await event.respond(f"✅ Scraping queued (task: {task.id}).")


@client.on(events.NewMessage(pattern=r'^/search', func=lambda e: e.is_private))
async def cmd_search(event):
    if not is_admin(event.sender_id):
        return
    parts = event.text.split(maxsplit=1)
    if len(parts) < 2:
        await event.respond("Usage: /search <query>")
        return
    query = parts[1].strip()
    results = await search_albums_advanced(query, "all", 10, 0)
    if not results:
        await event.respond("No matching albums found.")
        return
    text = f"🔍 <b>Search Results for '{query}':</b>\n\n"
    buttons = []
    for idx, r in enumerate(results, 1):
        cached = "✅" if r.get('telegram_file_id') else "🟡"
        text += f"{idx}. {cached} <b>{r['title']}</b>\n<code>{r['url']}</code>\n\n"
        if r.get('telegram_file_id'):
            buttons.append([Button.inline(f"📤 Send #{idx}", data=f"search_send_{r['url']}".encode())])
    await event.respond(text, parse_mode='html', buttons=buttons)


# ==================== CALLBACK QUERY HANDLER ====================

@client.on(events.CallbackQuery)
async def cb_handler(event):
    if not is_admin(event.sender_id):
        await event.answer("Unauthorized", alert=True)
        return

    data = event.data.decode('utf-8')

    if data == "noop" or data.endswith("_noop"):
        await event.answer()
        return

    if data == "settings_toggle_poller":
        poller = get_poller()
        new_enabled = not poller.enabled
        poller.configure(enabled=new_enabled)
        await event.answer(f"Poller {'enabled' if new_enabled else 'disabled'}")
        return

    if data.startswith("page_"):
        parts = data.split("_")
        if len(parts) == 3:
            _, page_str, index_str = parts
            await show_album_page(event, page=int(page_str), index=int(index_str), is_edit=True)
        await event.answer()
        return

    if data.startswith("scrape_") or data.startswith("send_"):
        parts = data.split("_")
        action = parts[0]
        page = int(parts[1])
        index = int(parts[2])

        albums = await fetch_latest_albums(page=page)
        if not albums or index >= len(albums):
            await event.answer("Album not found.", alert=True)
            return

        item = albums[index]
        url = item['url']
        existing = await get_album_by_url(url)

        if action == "send" and existing and existing.get('telegram_file_id'):
            await event.answer("Forwarding from cache...")
            await forward_cached_media(client, get_target_channel(), existing['telegram_file_id'], item['title'])
            await event.respond(f"✅ Sent cached album to {get_target_channel()}")
            return

        await event.answer("Queued for scraping...")

        async def scrape_and_publish():
            details = await fetch_album_details(url)
            if not details or (not details.get('video_url') and not details.get('images')):
                raise Exception("Could not extract video or images")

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

            file_id = await publish_media_to_channel(client, get_target_channel(), item['title'], details, url)
            if file_id:
                await update_telegram_file_id(url, file_id)
                return {"success": True, "file_id": file_id}
            else:
                raise Exception("Failed to capture file_id")

        queue = get_queue()
        task = await queue.enqueue(
            name=f"scrape_publish_{url}",
            coro_factory=scrape_and_publish,
            priority=5,
            user_id=event.sender_id,
            metadata={"url": url},
        )
        await event.respond(f"✅ Scraping queued (task: {task.id}).")
        return

    if data.startswith("search_send_"):
        url = data.replace("search_send_", "")
        existing = await get_album_by_url(url)
        if existing and existing.get('telegram_file_id'):
            await event.answer("Forwarding from cache...")
            await forward_cached_media(client, get_target_channel(), existing['telegram_file_id'], existing.get('title', url))
            await event.respond(f"✅ Sent to {get_target_channel()}")
        else:
            await event.answer("Not found in cache.", alert=True)
        return

    await event.answer()


# ==================== MAIN ====================

async def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN":
        main_logger.error("Please configure BOT_TOKEN in .env")
        return

    main_logger.info("Starting MMS Scraper Bot (Telethon)...")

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

    # Clear webhook
    try:
        async with httpx.AsyncClient() as hc:
            await hc.get(f"https://api.telegram.org/bot{BOT_TOKEN}/deleteWebhook?drop_pending_updates=true")
            main_logger.info("Cleared Telegram webhooks for Telethon polling")
    except Exception as e:
        main_logger.warning(f"Failed to clear webhook: {e}")

    main_logger.info("Starting Telethon client with bot token...")
    await client.start(bot_token=BOT_TOKEN)
    main_logger.info("Telethon client started successfully, running until disconnected...")
    await client.run_until_disconnected()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
