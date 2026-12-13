import sys
import os
import uuid
import hashlib
import threading
import asyncio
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

async def self_ping_task():
    """Background self-ping task to prevent free web service from sleeping after inactivity."""
    port = int(os.environ.get("PORT", 10000))
    url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("APP_URL") or f"http://127.0.0.1:{port}"
    while True:
        await asyncio.sleep(300)  # every 5 minutes
        try:
            async with httpx.AsyncClient(timeout=10.0) as hc:
                await hc.get(url)
                main_logger.info(f"Self-ping successful to {url}")
        except Exception as e:
            main_logger.warning(f"Self-ping warning: {e}")

client = TelegramClient('mms_bot_session', API_ID, API_HASH)

# Persistent URL Hash Mapping for Previews (survives restarts)
URL_HASH_MAP = {}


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


def make_progress_bar(percent: int) -> str:
    filled = int(percent / 10)
    return "█" * filled + "░" * (10 - filled)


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


async def publish_media_to_channel(tel_client: TelegramClient, chat_id, title: str, details: dict, url: str, mode: str = "all", progress_cb=None) -> str:
    video_url = details.get('video_url')
    videos = details.get('videos', [])
    if not videos and video_url:
        videos = [video_url]
    images = details.get('images', [])

    if mode == "video":
        images = []
    elif mode == "images":
        videos = []

    total_items = len(videos[:10]) + len(images[:10])
    if total_items == 0:
        raise Exception("No media items found for the selected mode.")

    file_ids = []
    scratch_dir = Path(os.environ.get("TMPDIR", "/home/demo/.hermes/cache/scratch"))
    scratch_dir.mkdir(parents=True, exist_ok=True)

    local_files = []
    is_erome = 'erome.com' in url.lower()
    referer = "https://www.erome.com/" if is_erome else BASE_URL
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": referer,
        "Accept": "*/*",
    }

    current_count = 0

    async def update_progress(action_desc, current, total):
        if progress_cb:
            pct = int((current / max(1, total)) * 80)
            bar = make_progress_bar(pct)
            try:
                await progress_cb(f"⏳ <code>[{bar}] {pct}%</code>\n{action_desc} ({current}/{total})")
            except Exception:
                pass

    # 1. Download videos
    if videos:
        for idx, v_url in enumerate(videos[:10]):
            current_count += 1
            await update_progress(f"📥 Downloading video {idx+1}", current_count, total_items)
            local_file = scratch_dir / f"mms_video_{uuid.uuid4().hex[:8]}.mp4"
            try:
                v_referer = "https://www.erome.com/" if 'erome.com' in v_url.lower() else referer
                v_headers = {**headers, "Referer": v_referer}
                async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as http_client:
                    async with http_client.stream("GET", v_url, headers=v_headers) as response:
                        if response.status_code == 200:
                            with open(local_file, "wb") as f:
                                async for chunk in response.aiter_bytes(chunk_size=8192):
                                    f.write(chunk)

                if local_file.exists() and local_file.stat().st_size >= 10240:
                    with open(local_file, "rb") as f:
                        header = f.read(100)
                        if b'<!DOCTYPE' not in header and b'<html' not in header:
                            local_files.append(str(local_file))
            except Exception as e:
                main_logger.warning(f"Video download failed {v_url}: {e}")

    # 2. Download images
    if images:
        for idx, img_url in enumerate(images[:10]):
            current_count += 1
            await update_progress(f"📥 Downloading image {idx+1}", current_count, total_items)
            img_file = scratch_dir / f"mms_img_{uuid.uuid4().hex[:8]}.jpg"
            try:
                img_referer = "https://www.erome.com/" if ('erome.com' in url.lower() or 'erome.com' in img_url.lower()) else BASE_URL
                img_headers = {"User-Agent": "Mozilla/5.0", "Referer": img_referer}
                async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as http_client:
                    img_resp = await http_client.get(img_url, headers=img_headers)
                    if img_resp.status_code == 200 and len(img_resp.content) > 1000:
                        with open(img_file, "wb") as f:
                            f.write(img_resp.content)
                        local_files.append(str(img_file))
            except Exception as e:
                main_logger.warning(f"Image download failed {img_url}: {e}")

    if not local_files:
        raise Exception("Could not download valid media files from URL")

    if progress_cb:
        await progress_cb("📤 <code>[████████░░] 85%</code>\nUploading media to Telegram channel...")

    # 3. Send media in groups of up to 10
    for i in range(0, len(local_files), 10):
        chunk = local_files[i:i+10]
        caption = title if i == 0 else ""
        try:
            if len(chunk) > 1:
                sent_msg = await tel_client.send_file(
                    chat_id,
                    file=chunk,
                    caption=caption,
                    supports_streaming=True
                )
                if sent_msg:
                    if isinstance(sent_msg, list):
                        file_ids.append(str(sent_msg[0].id))
                    else:
                        file_ids.append(str(sent_msg.id))
            else:
                sent_msg = await tel_client.send_file(
                    chat_id,
                    file=chunk[0],
                    caption=caption,
                    supports_streaming=True
                )
                if sent_msg:
                    file_ids.append(str(getattr(sent_msg, 'id', sent_msg)))
        except Exception as e:
            main_logger.warning(f"Failed to send media chunk: {e}")

    for path in local_files:
        try:
            Path(path).unlink()
        except Exception:
            pass

    if not file_ids:
        raise Exception("Failed to publish media group to channel")

    if progress_cb:
        await progress_cb("✅ <code>[██████████] 100%</code>\nSuccessfully published to channel!")

    return str(file_ids[0])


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
                try:
                    await event.edit(text)
                except Exception:
                    pass
            else:
                await event.respond(text)
            return

        if index >= len(albums):
            index = len(albums) - 1
        if index < 0:
            index = 0

        item = albums[index]
        url = item['url']
        url_hash = hashlib.md5(url.encode()).hexdigest()
        URL_HASH_MAP[url_hash] = url

        existing = await get_album_by_url(url)
        db_status = "Cached in DB ✅" if (existing and existing.get('telegram_file_id')) else ("In DB (Pending) 🟡" if existing else "Not Scraped 🆕")

        stats_mgr = get_stats_manager()
        full_stats = await stats_mgr.get_full_stats()
        rt = full_stats["runtime"]
        db_info = full_stats["database"]
        status_bar = f"📊 <code>DB: {db_info['total_albums']} ({db_info['cache_ratio']}% cached) | Uptime: {rt['uptime']}</code>\n"

        text = (
            f"{status_bar}\n"
            f"<b>Album {index + 1} of {len(albums)} (Page {page})</b>\n\n"
            f"<b>Title:</b> {item['title']}\n"
            f"<b>Status:</b> {db_status}\n"
            f"<b>URL:</b> {item['url']}"
        )

        buttons = []
        if existing and existing.get('telegram_file_id'):
            buttons.append([Button.inline("📤 Send to Channel (Cached)", data=f"send_{page}_{index}".encode())])
        else:
            buttons.append([Button.inline("📥 Scrape & Preview", data=f"preview_{url_hash}".encode())])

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
            try:
                await event.edit(text, parse_mode='html', buttons=buttons)
            except Exception:
                pass
        else:
            await event.respond(text, parse_mode='html', buttons=buttons)


# ==================== COMMON URL HANDLER ====================

async def process_url_request(event, url: str):
    url_hash = hashlib.md5(url.encode()).hexdigest()
    URL_HASH_MAP[url_hash] = url

    request_id = generate_request_id()
    user_id = event.sender_id

    with LogContext(main_logger, request_id=request_id, user_id=user_id, action="process_url_request"):
        existing = await get_album_by_url(url)
        if existing and existing.get('telegram_file_id'):
            await event.respond("Found in cache! Forwarding to channel...")
            await forward_cached_media(client, get_target_channel(), existing['telegram_file_id'], existing.get('title', url))
            return

        status_msg = await event.respond("🔍 Analyzing URL and detecting media...")

        details = await fetch_album_details(url)
        if not details or (not details.get('video_url') and not details.get('images') and not details.get('videos')):
            await status_msg.edit("❌ Could not extract video or images from URL.")
            return

        title = details.get('title') or (url.split('/')[-2].replace('-', ' ').title() if len(url.split('/')) > 2 else "MMS Album")
        has_video = bool(details.get('video_url') or details.get('videos'))
        num_images = len(details.get('images', []))

        stats_mgr = get_stats_manager()
        full_stats = await stats_mgr.get_full_stats()
        rt = full_stats["runtime"]
        db_info = full_stats["database"]
        status_bar = f"📊 <code>DB: {db_info['total_albums']} | Uptime: {rt['uptime']}</code>\n"

        text = (
            f"{status_bar}\n"
            f"✅ <b>Media Detected Successfully!</b>\n\n"
            f"<b>Title:</b> {title}\n"
            f"<b>Videos Found:</b> {'🎥 Yes' if has_video else '0'}\n"
            f"<b>Images Found:</b> {num_images} 🖼\n\n"
            f"<b>Select what you want to send to {CHANNEL_ID}:</b>"
        )

        buttons = [
            [Button.inline("📤 Get All Media", data=f"pub_all_{url_hash}".encode())],
            [Button.inline("🎥 Video Only", data=f"pub_vid_{url_hash}".encode())],
            [Button.inline("🖼 Images Only", data=f"pub_img_{url_hash}".encode())],
        ]
        await status_msg.edit(text, parse_mode='html', buttons=buttons)


# ==================== COMMANDS ====================

@client.on(events.NewMessage(pattern=r'^/start', func=lambda e: e.is_private))
async def cmd_start(event):
    if not is_admin(event.sender_id):
        await event.respond("Unauthorized.")
        return
    await event.respond(
        "🤖 <b>MMS Scraper Admin Panel (Telethon)</b>\n\n"
        "<b>Usage & Commands:</b>\n"
        "• <b>Send any link directly</b> (no /add needed) to instantly preview & post!\n"
        "/fetch - Browse latest albums with interactive pagination\n"
        "/fetchold [page] - Browse older pages\n"
        "/add [url] - Manually preview and select media to post\n"
        "/search [query] - Search saved albums (interactive)\n"
        "/status - Concise live status bar\n"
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


@client.on(events.NewMessage(pattern=r'^/status', func=lambda e: e.is_private))
async def cmd_status(event):
    if not is_admin(event.sender_id):
        return
    if not await check_antiflood(event, "status"):
        return

    stats_manager = get_stats_manager()
    stats = await stats_manager.get_full_stats()

    runtime = stats["runtime"]
    db = stats["database"]
    queue = stats["queue"]
    worker = stats.get("worker_status", "unknown")
    worker_icon = "🟢" if worker == "running" else "🔴"

    text = (
        f"🟢 <b>MMS Live Status Bar</b>\n"
        f"⏱ <code>Uptime:</code> {runtime['uptime']} | ⚡ <code>Cmds:</code> {runtime['commands_processed']}\n"
        f"📥 <code>DB:</code> {db['total_albums']} albums ({db['cache_ratio']}% cached)\n"
        f"⚙️ <code>Queue:</code> {queue['queued']} queued, {queue['running']} running | {worker_icon} <code>Worker:</code> {worker}"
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
        await event.respond("Usage: /add <url> (or simply send any link directly!)")
        return
    url = parts[1].strip()
    await process_url_request(event, url)


@client.on(events.NewMessage(func=lambda e: e.is_private and e.text and not e.text.startswith('/') and ('http://' in e.text or 'https://' in e.text)))
async def handle_direct_link(event):
    if not is_admin(event.sender_id):
        return
    words = event.text.split()
    url = None
    for w in words:
        if w.startswith('http://') or w.startswith('https://'):
            url = w.strip()
            break
    if not url:
        return
    await process_url_request(event, url)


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
            url_h = hashlib.md5(r['url'].encode()).hexdigest()
            URL_HASH_MAP[url_h] = r['url']
            buttons.append([Button.inline(f"📤 Send #{idx}", data=f"search_send_{url_h}".encode())])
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

    # Handle preview publication selection with real-time progress bar (pub_all_, pub_vid_, pub_img_)
    if data.startswith("pub_all_") or data.startswith("pub_vid_") or data.startswith("pub_img_"):
        prefix, url_hash = data.rsplit("_", 1)
        mode_map = {"pub_all": "all", "pub_vid": "video", "pub_img": "images"}
        mode = mode_map.get(prefix, "all")

        url = URL_HASH_MAP.get(url_hash)
        if not url:
            await event.answer("Session expired or unknown URL. Please send the link again.", alert=True)
            return

        await event.answer("🚀 Publishing selected media...")
        status_msg = await event.respond("⏳ <code>[░░░░░░░░░░] 0%</code>\nPreparing download...")

        async def prog_cb(text):
            try:
                await status_msg.edit(text, parse_mode='html')
            except Exception:
                pass

        try:
            details = await fetch_album_details(url)
            if not details or (not details.get('video_url') and not details.get('images') and not details.get('videos')):
                await status_msg.edit("❌ Could not extract video or images from URL.")
                return

            title = details.get('title') or (url.split('/')[-2].replace('-', ' ').title() if len(url.split('/')) > 2 else "MMS Album")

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

            file_id = await publish_media_to_channel(client, get_target_channel(), title, details, url, mode=mode, progress_cb=prog_cb)
            if file_id:
                await update_telegram_file_id(url, file_id)
                await status_msg.edit(f"✅ Successfully published to {CHANNEL_ID}!")
            else:
                await status_msg.edit("❌ Failed to publish media.")
        except Exception as e:
            await status_msg.edit(f"❌ Error publishing: {e}")
        return

    if data.startswith("preview_"):
        url_hash = data.replace("preview_", "")
        url = URL_HASH_MAP.get(url_hash)
        if not url:
            await event.answer("URL mapping not found.", alert=True)
            return

        await event.answer("Analyzing album...")
        status_msg = await event.respond("🔍 Analyzing album details...")
        details = await fetch_album_details(url)
        if not details or (not details.get('video_url') and not details.get('images') and not details.get('videos')):
            await status_msg.edit("❌ Could not extract media from URL.")
            return

        has_video = bool(details.get('video_url') or details.get('videos'))
        num_images = len(details.get('images', []))

        text = (
            f"✅ <b>Media Detected:</b> {url}\n\n"
            f"<b>Videos Found:</b> {'🎥 Yes' if has_video else '0'}\n"
            f"<b>Images Found:</b> {num_images} 🖼\n\n"
            f"<b>Select action for {CHANNEL_ID}:</b>"
        )
        buttons = [
            [Button.inline("📤 Get All Media", data=f"pub_all_{url_hash}".encode())],
            [Button.inline("🎥 Video Only", data=f"pub_vid_{url_hash}".encode())],
            [Button.inline("🖼 Images Only", data=f"pub_img_{url_hash}".encode())],
        ]
        await status_msg.edit(text, parse_mode='html', buttons=buttons)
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
        url_hash = hashlib.md5(url.encode()).hexdigest()
        URL_HASH_MAP[url_hash] = url
        existing = await get_album_by_url(url)

        if action == "send" and existing and existing.get('telegram_file_id'):
            await event.answer("Forwarding from cache...")
            await forward_cached_media(client, get_target_channel(), existing['telegram_file_id'], item['title'])
            await event.respond(f"✅ Sent cached album to {get_target_channel()}")
            return

        await event.answer("Analyzing album...")
        status_msg = await event.respond(f"🔍 Analyzing {item['title']}...")
        details = await fetch_album_details(url)
        if not details or (not details.get('video_url') and not details.get('images') and not details.get('videos')):
            await status_msg.edit("❌ Could not extract media.")
            return

        has_video = bool(details.get('video_url') or details.get('videos'))
        num_images = len(details.get('images', []))

        text = (
            f"✅ <b>Media Detected:</b> {item['title']}\n\n"
            f"<b>Videos Found:</b> {'🎥 Yes' if has_video else '0'}\n"
            f"<b>Images Found:</b> {num_images} 🖼\n\n"
            f"<b>Select action for {CHANNEL_ID}:</b>"
        )
        buttons = [
            [Button.inline("📤 Get All Media", data=f"pub_all_{url_hash}".encode())],
            [Button.inline("🎥 Video Only", data=f"pub_vid_{url_hash}".encode())],
            [Button.inline("🖼 Images Only", data=f"pub_img_{url_hash}".encode())],
        ]
        await status_msg.edit(text, parse_mode='html', buttons=buttons)
        return

    if data.startswith("search_send_"):
        url_hash = data.replace("search_send_", "")
        url = URL_HASH_MAP.get(url_hash)
        if not url:
            await event.answer("URL not found in session.", alert=True)
            return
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

    # Start background self-ping task to prevent 12-hour sleep/spin-down
    asyncio.create_task(self_ping_task())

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

    # Robust reconnect loop for Telethon to prevent going offline
    while True:
        try:
            main_logger.info("Starting Telethon client with bot token...")
            await client.start(bot_token=BOT_TOKEN)
            main_logger.info("Telethon client started successfully, running until disconnected...")
            await client.run_until_disconnected()
        except Exception as e:
            main_logger.error(f"Telethon disconnected with error: {e}. Reconnecting in 10 seconds...")
            await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(main())
