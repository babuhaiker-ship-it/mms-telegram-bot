import logging
import sys
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.storage.memory import MemoryStorage

from config import BOT_TOKEN, ADMIN_IDS, CHANNEL_ID
from database import get_album_by_url, save_album, update_telegram_file_id, search_albums
from scraper import fetch_latest_albums, fetch_album_details

logging.basicConfig(level=logging.INFO)
router = Router()

def is_admin(user_id: int) -> bool:
    if not ADMIN_IDS:
        return True
    return user_id in ADMIN_IDS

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
        "/search [query] - Search saved albums in MongoDB",
        parse_mode="HTML"
    )

async def show_album_page(message_or_callback, page: int, index: int = 0, is_edit: bool = False):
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

@router.callback_query(F.data.startswith("page_"))
async def cb_navigate(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return
    _, page_str, index_str = callback.data.split("_")
    page = int(page_str)
    index = int(index_str)
    await show_album_page(callback, page=page, index=index, is_edit=True)
    await callback.answer()

@router.callback_query(F.data.startswith("scrape_") or F.data.startswith("send_"))
async def cb_action(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Unauthorized", show_alert=True)
        return

    parts = callback.data.split("_")
    action = parts[0]
    page = int(parts[1])
    index = int(parts[2])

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
        return

    # Scrape & Publish
    await callback.answer("Scraping album details and video...")
    details = await fetch_album_details(url)
    if not details or not details['video_url']:
        await callback.message.answer("❌ Failed to extract video URL from page.")
        return

    album_data = {
        "title": item['title'],
        "url": url,
        "video_url": details['video_url'],
        "images": details['images'],
        "telegram_file_id": None,
        "status": "pending"
    }
    await save_album(album_data)

    # Send to Telegram Channel to cache file_id
    sent_msg = await callback.bot.send_video(chat_id=CHANNEL_ID, video=details['video_url'], caption=item['title'])
    if sent_msg.video:
        file_id = sent_msg.video.file_id
        await update_telegram_file_id(url, file_id)
        await callback.message.answer(f"✅ Scraped, cached in MongoDB, and published to {CHANNEL_ID}!")
    else:
        await callback.message.answer("⚠️ Published video but failed to capture file_id.")

@router.message(Command("add"))
async def cmd_add(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Usage: /add <url>")
        return
    url = parts[1].strip()

    existing = await get_album_by_url(url)
    if existing and existing.get('telegram_file_id'):
        await message.answer("Found in MongoDB cache! Forwarding to channel...")
        await message.bot.send_video(chat_id=CHANNEL_ID, video=existing['telegram_file_id'], caption=existing.get('title', url))
        return

    await message.answer("Scraping URL...")
    details = await fetch_album_details(url)
    if not details or not details['video_url']:
        await message.answer("Could not extract video from URL.")
        return

    title = url.split('/')[-2].replace('-', ' ').title()
    album_data = {
        "title": title,
        "url": url,
        "video_url": details['video_url'],
        "images": details['images'],
        "telegram_file_id": None,
        "status": "pending"
    }
    await save_album(album_data)

    sent_msg = await message.bot.send_video(chat_id=CHANNEL_ID, video=details['video_url'], caption=title)
    if sent_msg.video:
        file_id = sent_msg.video.file_id
        await update_telegram_file_id(url, file_id)
        await message.answer("Successfully scraped, cached, and published!")

@router.message(Command("search"))
async def cmd_search(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Usage: /search <query>")
        return
    query = parts[1].strip()
    results = await search_albums(query)
    if not results:
        await message.answer("No matching albums found in MongoDB cache.")
        return
    
    text = f"🔍 <b>Search Results for '{query}':</b>\n\n"
    for idx, r in enumerate(results, 1):
        cached = "✅ Cached" if r.get('telegram_file_id') else "🟡 Pending"
        text += f"{idx}. <b>{r['title']}</b> ({cached})\n<code>{r['url']}</code>\n\n"
    await message.answer(text, parse_mode="HTML")

async def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN":
        print("Please configure BOT_TOKEN in .env")
        return
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    
    await dp.start_polling(bot)

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
