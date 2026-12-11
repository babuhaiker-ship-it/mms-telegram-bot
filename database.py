from motor.motor_asyncio import AsyncIOMotorClient
from config import MONGO_URI, DB_NAME
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional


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


# New functions for stats and advanced search

async def get_albums_count() -> int:
    """Get total album count."""
    return await albums_collection.count_documents({})


async def get_albums_stats() -> Dict[str, Any]:
    """Get comprehensive database statistics."""
    total = await albums_collection.count_documents({})
    cached = await albums_collection.count_documents({"telegram_file_id": {"$ne": None}})
    pending = await albums_collection.count_documents({"telegram_file_id": None})

    # Today's stats
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    today_total = await albums_collection.count_documents({"created_at": {"$gte": today_start}})
    today_cached = await albums_collection.count_documents({
        "telegram_file_id": {"$ne": None},
        "created_at": {"$gte": today_start}
    })

    return {
        "total_albums": total,
        "cached_albums": cached,
        "pending_albums": pending,
        "cache_ratio": round(cached / total * 100, 2) if total > 0 else 0,
        "today_total": today_total,
        "today_cached": today_cached,
    }


async def search_albums_advanced(
    query: str = "",
    status_filter: str = "all",  # all, cached, pending
    limit: int = 20,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """
    Advanced search with filters and pagination.
    status_filter: 'all', 'cached', 'pending'
    """
    filter_dict = {}

    if query:
        filter_dict["title"] = {"$regex": query, "$options": "i"}

    if status_filter == "cached":
        filter_dict["telegram_file_id"] = {"$ne": None}
    elif status_filter == "pending":
        filter_dict["telegram_file_id"] = None

    cursor = albums_collection.find(filter_dict).sort("created_at", -1).skip(offset).limit(limit)
    return await cursor.to_list(length=limit)


async def search_albums_count(
    query: str = "",
    status_filter: str = "all",
) -> int:
    """Get count for pagination."""
    filter_dict = {}

    if query:
        filter_dict["title"] = {"$regex": query, "$options": "i"}

    if status_filter == "cached":
        filter_dict["telegram_file_id"] = {"$ne": None}
    elif status_filter == "pending":
        filter_dict["telegram_file_id"] = None

    return await albums_collection.count_documents(filter_dict)