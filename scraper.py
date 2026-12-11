import httpx
from bs4 import BeautifulSoup

BASE_URL = "https://mmsvibex.life"

async def fetch_latest_albums(page: int = 1):
    url = f"{BASE_URL}/page/{page}/?filter=latest" if page > 1 else f"{BASE_URL}/?filter=latest"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    
    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
        response = await client.get(url, headers=headers)
        if response.status_code != 200:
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
        return unique

async def fetch_album_details(album_url: str):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
        response = await client.get(album_url, headers=headers)
        if response.status_code != 200:
            return None
            
        soup = BeautifulSoup(response.text, 'html.parser')
        
        # Find video source
        video_url = None
        video_tag = soup.find('a', string=lambda t: t and 'Play video directly' in t)
        if video_tag and video_tag.has_attr('href'):
            video_url = video_tag['href']
        else:
            # fallback search for .mp4 link
            for a in soup.find_all('a', href=True):
                if a.has_attr('href') and '.mp4' in a['href']:
                    video_url = a['href']
                    break
                    
        # Find thumbnail/still images
        images = []
        for img in soup.find_all('img', src=True):
            src = img['src']
            if 'cdn.mmsvibex.fit' in src:
                images.append(src)
                
        return {
            "url": album_url,
            "video_url": video_url,
            "images": images[:5], # limit preview images
        }
