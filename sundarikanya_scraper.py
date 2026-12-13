import httpx
from bs4 import BeautifulSoup
import logging
from logging_setup import get_loggers, log_event

logger, events_logger = get_loggers()


async def fetch_sundarikanya_latest_albums(page: int = 1):
    """Fetch latest albums from sundarikanya.ink."""
    url = "https://sundarikanya.ink/all-content-homepage/"
    if page > 1:
        url = f"https://sundarikanya.ink/all-content-homepage/page/{page}/"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        try:
            response = await client.get(url, headers=headers)
            if response.status_code != 200:
                log_event(
                    events_logger,
                    action="fetch_sundarikanya_latest_albums",
                    status="http_error",
                    details={"page": page, "status_code": response.status_code},
                    level=logging.WARNING,
                )
                return []

            soup = BeautifulSoup(response.text, 'html.parser')
            items = []

            for a in soup.find_all('a', href=True):
                href = a['href']
                if 'sundarikanya.ink' in href and not any(x in href for x in ['/page/', '/tag/', '/category/', 'sitemap', 'contact', 'mirror', 'pricing', '/search', 'all-content-homepage']):
                    title = a.get('title') or a.get_text(strip=True)
                    if href != 'https://sundarikanya.ink/' and title and len(title) > 3:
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
                action="fetch_sundarikanya_latest_albums",
                status="success",
                details={"page": page, "count": len(unique)},
            )
            return unique
        except Exception as e:
            log_event(
                events_logger,
                action="fetch_sundarikanya_latest_albums",
                status="exception",
                details={"page": page, "error": str(e)},
                level=logging.ERROR,
            )
            return []


async def fetch_sundarikanya_album_details(album_url: str):
    """Fetch video URLs and images from a sundarikanya.ink album page."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://sundarikanya.ink/",
    }

    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        try:
            response = await client.get(album_url, headers=headers)
            if response.status_code != 200:
                log_event(
                    events_logger,
                    action="fetch_sundarikanya_album_details",
                    status="http_error",
                    details={"url": album_url, "status_code": response.status_code},
                    level=logging.WARNING,
                )
                return None

            soup = BeautifulSoup(response.text, 'html.parser')

            # Extract title
            title_tag = soup.find('h1') or soup.find('meta', property='og:title')
            title = "Sundari Kanya Album"
            if title_tag:
                if title_tag.name == 'meta':
                    title = title_tag.get('content', 'Sundari Kanya Album').strip()
                else:
                    title = title_tag.get_text(strip=True)

            # Extract video URLs
            videos = []
            for v in soup.find_all(['video', 'source', 'iframe', 'a']):
                src = v.get('src') or v.get('href')
                if src and any(ext in src.lower() for ext in ['.mp4', '.mov', '.webm', 'embed', 'player', 'm3u8']):
                    if src not in videos:
                        videos.append(src)
            for video in soup.find_all('video'):
                for source in video.find_all('source'):
                    src = source.get('src')
                    if src and src not in videos:
                        videos.append(src)

            for idx, v_url in enumerate(videos):
                if v_url and not v_url.startswith('http'):
                    if v_url.startswith('//'):
                        videos[idx] = "https:" + v_url
                    else:
                        videos[idx] = "https://sundarikanya.ink" + v_url

            video_url = videos[0] if videos else None

            # Remove unrelated sections (related posts, sidebars, widgets, footers, comments)
            for unneeded in soup.find_all(['div', 'aside', 'section', 'footer'], class_=lambda c: c and any(k in str(c).lower() for k in ['relpost', 'related', 'sidebar', 'footer', 'widget', 'comment', 'share'])):
                unneeded.decompose()

            entry = soup.find('div', class_='entry-content') or soup.find('article') or soup
            images = []

            # Include og:image (featured image) if valid
            og_img = soup.find('meta', property='og:image')
            if og_img and og_img.get('content'):
                og_url = og_img['content']
                if og_url.startswith('http') and not any(x in og_url.lower() for x in ['.svg', '.ico', 'avatar', 'logo']):
                    images.append(og_url)

            if entry:
                for img in entry.find_all('img'):
                    src = img.get('data-src') or img.get('data-original') or img.get('src')
                    if src:
                        if not src.startswith('http'):
                            if src.startswith('//'):
                                src = "https:" + src
                            else:
                                src = "https://sundarikanya.ink" + src

                        if not any(x in src.lower() for x in ['.svg', '.ico', 'avatar', 'logo', 'banner', 'wp-content/themes', 'lazy_placeholder', 'emoji', 'minion-icon']):
                            if src not in images:
                                images.append(src)

            media_type = "video" if videos else ("photo" if images else "unknown")

            result = {
                "url": album_url,
                "media_type": media_type,
                "video_url": video_url,
                "videos": videos[:10],
                "images": images[:20],
                "title": title,
            }

            log_event(
                events_logger,
                action="fetch_sundarikanya_album_details",
                status="success" if (videos or images) else "no_media",
                details={"url": album_url, "videos_count": len(videos), "images_count": len(images)},
            )
            return result

        except Exception as e:
            log_event(
                events_logger,
                action="fetch_sundarikanya_album_details",
                status="exception",
                details={"url": album_url, "error": str(e)},
                level=logging.ERROR,
            )
            return None
