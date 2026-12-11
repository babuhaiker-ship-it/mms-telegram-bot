import httpx
from bs4 import BeautifulSoup
import logging

from logging_setup import get_loggers, log_event

logger, events_logger = get_loggers()


async def fetch_erome_album_details(album_url: str):
    """Fetch video URLs and images from an Erome.com album page."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://www.erome.com/",
    }

    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        try:
            response = await client.get(album_url, headers=headers)
            if response.status_code != 200:
                log_event(
                    events_logger,
                    action="fetch_erome_album_details",
                    status="http_error",
                    details={"url": album_url, "status_code": response.status_code},
                    level=logging.WARNING,
                )
                return None

            soup = BeautifulSoup(response.text, 'html.parser')

            # Extract title
            title_tag = soup.find('h1', class_='title') or soup.find('meta', property='og:title')
            title = "Erome Album"
            if title_tag:
                if title_tag.name == 'meta':
                    title = title_tag.get('content', 'Erome Album').strip()
                else:
                    title = title_tag.get_text(strip=True)

            # Extract video URLs robustly
            video_url = None
            for video in soup.find_all('video'):
                for source in video.find_all('source'):
                    src = source.get('src')
                    if src and ('mp4' in src or 'v.erome.com' in src):
                        video_url = src
                        break
                if video_url:
                    break

                v_src = video.get('src')
                if v_src and ('mp4' in v_src or 'v.erome.com' in v_src):
                    video_url = v_src
                    break

            if not video_url:
                for tag in soup.find_all(['source', 'a', 'div', 'iframe']):
                    src = tag.get('src') or tag.get('href') or tag.get('data-video')
                    if src and ('v.erome.com' in src or '.mp4' in src):
                        video_url = src
                        break

            if video_url and not video_url.startswith('http'):
                if video_url.startswith('//'):
                    video_url = "https:" + video_url
                else:
                    video_url = "https://www.erome.com" + video_url

            # Extract images from media groups / album containers
            images = []
            for img in soup.find_all('img'):
                src = img.get('data-src') or img.get('data-original') or img.get('src')
                if src:
                    if not src.startswith('http'):
                        if src.startswith('//'):
                            src = "https:" + src
                        else:
                            src = "https://www.erome.com" + src

                    if 'erome.com' in src or 'cdn' in src:
                        if src not in images and not any(ext in src.lower() for ext in ['.svg', '.ico', 'avatar', 'logo']):
                            images.append(src)

            media_type = "video" if video_url else ("photo" if images else "unknown")

            result = {
                "url": album_url,
                "media_type": media_type,
                "video_url": video_url,
                "images": images[:20],
                "title": title,
            }

            log_event(
                events_logger,
                action="fetch_erome_album_details",
                status="success" if (video_url or images) else "no_media",
                details={"url": album_url, "has_video": bool(video_url), "images_count": len(images)},
            )
            return result

        except Exception as e:
            log_event(
                events_logger,
                action="fetch_erome_album_details",
                status="exception",
                details={"url": album_url, "error": str(e)},
                level=logging.ERROR,
            )
            return None
