import httpx
from bs4 import BeautifulSoup
import logging

from config import BASE_URL, API_TIMEOUT
from task_queue import FloodWaitError
from logging_setup import get_loggers, log_event
from erome_scraper import fetch_erome_album_details
from sundarikanya_scraper import fetch_sundarikanya_latest_albums, fetch_sundarikanya_album_details

logger, events_logger = get_loggers()


async def fetch_latest_albums(page: int = 1):
    """Fetch latest albums from a specific page, supporting mmsvibex or sundarikanya."""
    if 'sundarikanya.ink' in BASE_URL.lower():
        return await fetch_sundarikanya_latest_albums(page=page)

    url = f"{BASE_URL}/page/{page}/?filter=latest" if page > 1 else f"{BASE_URL}/?filter=latest"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT) as client:
        response = await client.get(url, headers=headers)
        if response.status_code != 200:
            log_event(
                events_logger,
                action="fetch_latest_albums",
                status="http_error",
                details={"page": page, "status_code": response.status_code},
                level=logging.WARNING,
            )
            return []

        soup = BeautifulSoup(response.text, 'html.parser')
        items = []

        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/page/' in href or 'privacy-policy' in href or 'content-complaint' in href:
                continue
            title = a.get('title') or a.get_text(strip=True)
            if href.startswith(BASE_URL) and title and len(title) > 5:
                items.append({"title": title, "url": href})

        # Deduplicate
        seen = set()
        unique = []
        for item in items:
            if item['url'] not in seen:
                seen.add(item['url'])
                unique.append(item)

        log_event(
            events_logger,
            action="fetch_latest_albums",
            status="success",
            details={"page": page, "count": len(unique)},
        )
        return unique


async def fetch_album_details(album_url: str):
    """Fetch video URL and/or images from album page, delegating to domain-specific scrapers if needed."""
    if 'erome.com' in album_url.lower():
        return await fetch_erome_album_details(album_url)
    if 'sundarikanya.ink' in album_url.lower():
        return await fetch_sundarikanya_album_details(album_url)

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    async with httpx.AsyncClient(follow_redirects=True, timeout=API_TIMEOUT) as client:
        response = await client.get(album_url, headers=headers)
        if response.status_code != 200:
            log_event(
                events_logger,
                action="fetch_album_details",
                status="http_error",
                details={"url": album_url, "status_code": response.status_code},
                level=logging.WARNING,
            )
            return None

        soup = BeautifulSoup(response.text, 'html.parser')

        # Find video source
        video_url = None
        video_tag = soup.find('a', string=lambda t: t and 'Play video directly' in t)
        if video_tag and video_tag.has_attr('href'):
            video_url = video_tag['href']
        else:
            # Fallback search for direct video link
            for a in soup.find_all('a', href=True):
                href_val = a['href']
                href_lower = href_val.lower()
                if '.mp4' in href_lower or '.mov' in href_lower or '.webm' in href_lower:
                    if href_val.startswith('http'):
                        video_url = href_val
                        break

        # Validate video_url must be a direct file link, not an html page
        if video_url and not any(ext in video_url.lower() for ext in ['.mp4', '.mov', '.webm', '.m3u8']):
            video_url = None

        # Find thumbnail/still/gallery images
        images = []
        for img in soup.find_all('img', src=True):
            src = img['src']
            if src.startswith('http') and ('cdn.' in src or 'mmsvibex' in src or 'uploads' in src or 'photo' in src):
                if src not in images and not src.endswith('.svg') and not src.endswith('.ico') and 'avatar' not in src:
                    images.append(src)

        # Determine media type (prefer photo gallery if video_url is not valid direct mp4)
        media_type = "video" if video_url else ("photo" if images else "unknown")

        result = {
            "url": album_url,
            "media_type": media_type,
            "video_url": video_url,
            "images": images[:10],  # limit preview images up to 10
        }

        log_event(
            events_logger,
            action="fetch_album_details",
            status="success" if (video_url or images) else "no_media",
            details={"url": album_url, "media_type": media_type, "has_video": bool(video_url), "images_count": len(images)},
        )
        return result
