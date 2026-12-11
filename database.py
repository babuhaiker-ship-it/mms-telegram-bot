from motor.motor_asyncio import AsyncIOMotorClient
from config import MONGO_URI, DB_NAME

client = AsyncIOMotorClient(MONGO_URI)
db = client[DB_NAME]

albums_collection = db["albums"]

async def get_album_by_url(url: str):
    return await albums_collection.find_one({"url": url})

async def save_album(album_data: dict):
    await albums_collection.update_one(
        {"url": album_data["url"]},
        {"$set": album_data},
        upsert=True
    )

async def update_telegram_file_id(url: str, file_id: str):
    await albums_collection.update_one(
        {"url": url},
        {"$set": {"telegram_file_id": file_id, "status": "published"}}
    )

async def search_albums(query: str, limit: int = 10):
    cursor = albums_collection.find({"title": {"$regex": query, "$options": "i"}}).limit(limit)
    return await cursor.to_list(length=limit)
