"""
Storage abstraction layer - supports both MongoDB and JSON file backends.
Set USE_MONGODB=false in .env to use JSON file storage (no MongoDB required).
"""

import json
import os
import asyncio
from datetime import datetime
from typing import List, Dict, Any, Optional
from pathlib import Path
from abc import ABC, abstractmethod

from config import MONGO_URI, DB_NAME, USE_MONGODB


class StorageBackend(ABC):
    """Abstract storage interface."""

    @abstractmethod
    async def get_album_by_url(self, url: str) -> Optional[Dict]:
        pass

    @abstractmethod
    async def save_album(self, album_data: dict) -> None:
        pass

    @abstractmethod
    async def update_telegram_file_id(self, url: str, file_id: str) -> None:
        pass

    @abstractmethod
    async def search_albums(self, query: str, limit: int = 10) -> List[Dict]:
        pass

    @abstractmethod
    async def get_albums_count(self) -> int:
        pass

    @abstractmethod
    async def get_albums_stats(self) -> Dict[str, Any]:
        pass

    @abstractmethod
    async def search_albums_advanced(
        self, query: str = "", status_filter: str = "all", limit: int = 20, offset: int = 0
    ) -> List[Dict]:
        pass

    @abstractmethod
    async def search_albums_count(self, query: str = "", status_filter: str = "all") -> int:
        pass


class MongoStorage(StorageBackend):
    """MongoDB storage backend."""

    def __init__(self):
        from motor.motor_asyncio import AsyncIOMotorClient
        self.client = AsyncIOMotorClient(MONGO_URI)
        self.db = self.client[DB_NAME]
        self.collection = self.db["albums"]

    async def get_album_by_url(self, url: str) -> Optional[Dict]:
        return await self.collection.find_one({"url": url})

    async def save_album(self, album_data: dict) -> None:
        # Add created_at if not present
        if "created_at" not in album_data:
            album_data["created_at"] = datetime.utcnow()
        await self.collection.update_one(
            {"url": album_data["url"]},
            {"$set": album_data},
            upsert=True
        )

    async def update_telegram_file_id(self, url: str, file_id: str) -> None:
        await self.collection.update_one(
            {"url": url},
            {"$set": {"telegram_file_id": file_id, "status": "published"}}
        )

    async def search_albums(self, query: str, limit: int = 10) -> List[Dict]:
        cursor = self.collection.find({"title": {"$regex": query, "$options": "i"}}).limit(limit)
        return await cursor.to_list(length=limit)

    async def get_albums_count(self) -> int:
        return await self.collection.count_documents({})

    async def get_albums_stats(self) -> Dict[str, Any]:
        total = await self.collection.count_documents({})
        cached = await self.collection.count_documents({"telegram_file_id": {"$ne": None}})
        pending = await self.collection.count_documents({"telegram_file_id": None})

        today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        today_total = await self.collection.count_documents({"created_at": {"$gte": today_start}})
        today_cached = await self.collection.count_documents({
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
        self, query: str = "", status_filter: str = "all", limit: int = 20, offset: int = 0
    ) -> List[Dict]:
        filter_dict = {}
        if query:
            filter_dict["title"] = {"$regex": query, "$options": "i"}
        if status_filter == "cached":
            filter_dict["telegram_file_id"] = {"$ne": None}
        elif status_filter == "pending":
            filter_dict["telegram_file_id"] = None

        cursor = self.collection.find(filter_dict).sort("created_at", -1).skip(offset).limit(limit)
        return await cursor.to_list(length=limit)

    async def search_albums_count(self, query: str = "", status_filter: str = "all") -> int:
        filter_dict = {}
        if query:
            filter_dict["title"] = {"$regex": query, "$options": "i"}
        if status_filter == "cached":
            filter_dict["telegram_file_id"] = {"$ne": None}
        elif status_filter == "pending":
            filter_dict["telegram_file_id"] = None
        return await self.collection.count_documents(filter_dict)


class JSONStorage(StorageBackend):
    """JSON file storage backend (no MongoDB required)."""

    def __init__(self, filepath: str = "data/albums.json"):
        self.filepath = Path(filepath)
        self.filepath.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._data: Dict[str, Dict] = {}
        self._loaded = False

    async def _load(self):
        """Load data from file."""
        if self._loaded:
            return
        async with self._lock:
            if self._loaded:
                return
            if self.filepath.exists():
                try:
                    with open(self.filepath, 'r', encoding='utf-8') as f:
                        raw = json.load(f)
                        self._data = {item['url']: item for item in raw if 'url' in item}
                except (json.JSONDecodeError, KeyError):
                    self._data = {}
            self._loaded = True

    async def _save(self):
        """Save data to file."""
        async with self._lock:
            with open(self.filepath, 'w', encoding='utf-8') as f:
                json.dump(list(self._data.values()), f, ensure_ascii=False, indent=2, default=str)

    def _matches_filter(self, item: Dict, query: str, status_filter: str) -> bool:
        if query and query.lower() not in item.get('title', '').lower():
            return False
        if status_filter == "cached" and not item.get('telegram_file_id'):
            return False
        if status_filter == "pending" and item.get('telegram_file_id'):
            return False
        return True

    async def get_album_by_url(self, url: str) -> Optional[Dict]:
        await self._load()
        return self._data.get(url)

    async def save_album(self, album_data: dict) -> None:
        await self._load()
        if "created_at" not in album_data:
            album_data["created_at"] = datetime.utcnow().isoformat()
        self._data[album_data["url"]] = album_data
        await self._save()

    async def update_telegram_file_id(self, url: str, file_id: str) -> None:
        await self._load()
        if url in self._data:
            self._data[url]["telegram_file_id"] = file_id
            self._data[url]["status"] = "published"
            await self._save()

    async def search_albums(self, query: str, limit: int = 10) -> List[Dict]:
        await self._load()
        results = [
            item for item in self._data.values()
            if query.lower() in item.get('title', '').lower()
        ]
        return results[:limit]

    async def get_albums_count(self) -> int:
        await self._load()
        return len(self._data)

    async def get_albums_stats(self) -> Dict[str, Any]:
        await self._load()
        total = len(self._data)
        cached = sum(1 for item in self._data.values() if item.get('telegram_file_id'))
        pending = total - cached

        today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        today_total = 0
        today_cached = 0
        for item in self._data.values():
            created = item.get('created_at')
            if created:
                try:
                    if isinstance(created, str):
                        created_dt = datetime.fromisoformat(created.replace('Z', '+00:00'))
                    else:
                        created_dt = created
                    if created_dt >= today_start:
                        today_total += 1
                        if item.get('telegram_file_id'):
                            today_cached += 1
                except (ValueError, AttributeError):
                    pass

        return {
            "total_albums": total,
            "cached_albums": cached,
            "pending_albums": pending,
            "cache_ratio": round(cached / total * 100, 2) if total > 0 else 0,
            "today_total": today_total,
            "today_cached": today_cached,
        }

    async def search_albums_advanced(
        self, query: str = "", status_filter: str = "all", limit: int = 20, offset: int = 0
    ) -> List[Dict]:
        await self._load()
        filtered = [
            item for item in self._data.values()
            if self._matches_filter(item, query, status_filter)
        ]
        # Sort by created_at descending
        filtered.sort(key=lambda x: x.get('created_at', ''), reverse=True)
        return filtered[offset:offset + limit]

    async def search_albums_count(self, query: str = "", status_filter: str = "all") -> int:
        await self._load()
        return sum(
            1 for item in self._data.values()
            if self._matches_filter(item, query, status_filter)
        )


# Global storage instance
_storage: Optional[StorageBackend] = None


def get_storage() -> StorageBackend:
    """Get the configured storage backend with automatic JSON fallback."""
    global _storage
    if _storage is None:
        if USE_MONGODB:
            try:
                _storage = MongoStorage()
            except Exception:
                _storage = JSONStorage()
        else:
            _storage = JSONStorage()
    return _storage


# Backward-compatible functions (delegate to storage)
async def get_album_by_url(url: str):
    return await get_storage().get_album_by_url(url)


async def save_album(album_data: dict):
    return await get_storage().save_album(album_data)


async def update_telegram_file_id(url: str, file_id: str):
    return await get_storage().update_telegram_file_id(url, file_id)


async def search_albums(query: str, limit: int = 10):
    return await get_storage().search_albums(query, limit)


async def get_albums_count() -> int:
    return await get_storage().get_albums_count()


async def get_albums_stats() -> Dict[str, Any]:
    return await get_storage().get_albums_stats()


async def search_albums_advanced(
    query: str = "",
    status_filter: str = "all",
    limit: int = 20,
    offset: int = 0,
) -> List[Dict]:
    return await get_storage().search_albums_advanced(query, status_filter, limit, offset)


async def search_albums_count(query: str = "", status_filter: str = "all") -> int:
    return await get_storage().search_albums_count(query, status_filter)