import logging
import sys
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.storage.memory import MemoryStorage

from config import BOT_TOKEN, ADMIN_IDS, CHANNEL_ID
from database import get_album_by_url, save_album, update_telegram_file_id
from scraper import fetch_latest_albums, fetch_album_details

logging.basicConfig(level=logging.INFO)
router = Router()

def admin_only(message: Message) -> bool:
    if ADMIN_IDS and message.from_user.id not in ADMIN_IDS:
        return False
    return True

@router.message(Command("start"))
async def cmd_start(message: Message):
    if ADMIN_IDS and message.from_user.id not in ADMIN_IDS:
        await message.answer("Unauthorized.")
        return
    await message.answer(
        "Welcome Admin!\nCommands:\n/fetch - Fetch latest albums\n/add <url> - Ingest single album"
    )

@router.message(Command("fetch"))
async def cmd_fetch(message: Message):
    if ADMIN_IDS and message.from_user.id not in ADMIN_IDS:
        return
    
    albums = await fetch_latest_albums(page=1)
    if not albums:
        await message.answer("Failed to fetch or no albums found.")
        return
        
    # Show first item with interactive buttons
    item = albums[0]
    existing = await get_album_by_url(item['url'])
    status = "Already in DB ✅" if existing else "New 🆕"
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 Publish / Send", callback_data=f"pub_{item['url'][:30]}")],
        [InlineKeyboardButton(text="➡️ Next", callback_data="next_1")]
    ])
    
    await message.answer(f"<b>{item['title']}</b>\nStatus: {status}\nURL: {item['url']}", reply_markup=keyboard, parse_mode="HTML")

@router.message(Command("add"))
async def cmd_add(message: Message):
    if ADMIN_IDS and message.from_user.id not in ADMIN_IDS:
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Please provide a URL: /add <url>")
        return
    url = parts[1].strip()
    
    existing = await get_album_by_url(url)
    if existing and existing.get('telegram_file_id'):
        await message.answer("Album already exists in DB with cached file ID! Forwarding from cache...")
        await message.bot.send_video(chat_id=CHANNEL_ID, video=existing['telegram_file_id'], caption=existing['title'])
        return
        
    details = await fetch_album_details(url)
    if not details or not details['video_url']:
        await message.answer("Could not extract video from URL.")
        return
        
    album_data = {
        "title": url.split('/')[-2].replace('-', ' ').title(),
        "url": url,
        "video_url": details['video_url'],
        "images": details['images'],
        "telegram_file_id": None,
        "status": "pending"
    }
    await save_album(album_data)
    
    # Send to channel to cache file_id
    sent_msg = await message.bot.send_video(chat_id=CHANNEL_ID, video=details['video_url'], caption=album_data['title'])
    if sent_msg.video:
        file_id = sent_msg.video.file_id
        await update_telegram_file_id(url, file_id)
        await message.answer("Successfully scraped, cached, and published to channel!")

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
