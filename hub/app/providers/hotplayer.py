"""hotplayer.ru provider: search HTML (`/?s=<query>`) and a track page (`/?dl=<id>`) with a direct file link.

The search page lists `li.track` rows: `a.track__title` (href `/?dl=<id>`), `.track__artist`, `.track__duration`.
The track page (`article.dl-card`) has `data-duration`, the title/artist/cover and `a.dl-card__btn--download`
pointing to `https://d7.hotplayer.ru/downloadm/...mp3?...` — actually an MP4/AAC file (Content-Type audio/mp4)
with the full track (no Range support). The link is signed and may expire, so `fetch`/`stream` read the track page
afresh each time instead of trusting a remembered link.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from app.config import HotplayerCfg
from app.matching.normalize import normalize_artist, normalize_title
from app.matching.score import artist_sim, title_sim
from app.net import RateLimiter, make_client, request_with_backoff
from app.providers.base import Candidate, ProviderError, StreamSource, TrackQuery
from app.providers.hitmoz import ProgressCb, abs_url, download_audio, parse_duration

log = logging.getLogger(__name__)

MAX_PARALLEL_DOWNLOADS = 2
_DL_RE = re.compile(r"[?&]dl=(\d+)")
DEFAULT_BASE = "https://hotplayer.ru"
MATCH_FOR_FALLBACK = 0.85


def search_query(q: TrackQuery) -> str:
    """First query: `artist title [version]` (the site search tokenizes by spaces; a bare dash can bury results)."""
    return " ".join(p for p in (q.artist, q.title, q.version) if p).strip()


def fallback_queries(q: TrackQuery) -> list[str]:
    """Artist-only query when the combined one found nothing matching: hotplayer's search is loose and a
    combined query can be flooded by other tracks sharing one word (Кино Группа крови -> «группа Кино»)."""
    full = search_query(q)
    artist = " ".join((q.artist or "").split())
    if artist and artist.casefold() != full.casefold():
        return [artist]
    return []


def _looks_like(q: TrackQuery, c: Candidate) -> bool:
    if not q.artist or not q.title or not c.artist:
        return False
    return (
        artist_sim(normalize_artist(q.artist), normalize_artist(c.artist)) >= MATCH_FOR_FALLBACK
        and title_sim(normalize_title(q.title), normalize_title(c.title)) >= MATCH_FOR_FALLBACK
    )


def parse_search(html: str, base_url: str = DEFAULT_BASE) -> list[Candidate]:
    """Search page -> Candidates, in the site's order, without duplicates."""
    out: list[Candidate] = []
    seen: set[str] = set()
    for item in HTMLParser(html).css("li.track"):
        link = item.css_first("a.track__title[href*='?dl=']") or item.css_first("a[href*='?dl=']")
        if link is None:
            continue
        m = _DL_RE.search(link.attributes.get("href") or "")
        if not m or m.group(1) in seen:
            continue
        title = " ".join(link.text().split())
        if not title:
            continue
        dl_id = m.group(1)
        seen.add(dl_id)
        artists = [" ".join(a.text().split()) for a in item.css(".track__artist") if a.text().strip()]
        dur = item.css_first(".track__duration")
        cover = item.css_first(".track__cover img") or item.css_first("img")
        out.append(Candidate(
            provider="hotplayer",
            provider_id=dl_id,
            artist=", ".join(artists),
            title=title,
            duration_s=parse_duration(dur.text() if dur is not None else None),
            page_url=abs_url(f"/?dl={dl_id}", base_url) or f"{base_url}/?dl={dl_id}",
            cover_url=abs_url(cover.attributes.get("src"), base_url) if cover is not None else None,
        ))
    return out


def parse_download_page(html: str, base_url: str = DEFAULT_BASE) -> dict:
    """Track page (`/?dl=<id>`) -> download_url, title, artist, duration_s, cover_url (only what is present)."""
    p = HTMLParser(html)
    info: dict = {}
    btn = p.css_first("a.dl-card__btn--download[href]")
    if btn is not None:
        info["download_url"] = abs_url(btn.attributes.get("href"), base_url)
    card = p.css_first("article.dl-card") or p.css_first(".dl-card")
    if card is not None:
        duration = parse_duration(card.attributes.get("data-duration"))
        if duration:
            info["duration_s"] = duration
    title_el = p.css_first("h1.dl-card__heading .track__title") or p.css_first(".dl-card__heading .track__title") \
        or p.css_first("h1.dl-card__heading")
    if title_el is not None and (title := " ".join(title_el.text().split())):
        info["title"] = title
    artists = [" ".join(a.text().split()) for a in p.css(".dl-card__artists .track__artist") if a.text().strip()]
    if artists:
        info["artist"] = ", ".join(artists)
    img = p.css_first(".dl-card__cover img") or p.css_first(".dl-card img")
    if img is not None and img.attributes.get("src"):
        info["cover_url"] = abs_url(img.attributes.get("src"), base_url)
    return info


class HotplayerProvider:
    """hotplayer.ru: search with `?s=`, the track page `?dl=<id>` gives a signed direct link to the full file."""

    name = "hotplayer"
    streams = True

    def __init__(self, cfg: HotplayerCfg, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.base_url = (cfg.base_url or DEFAULT_BASE).rstrip("/")
        self._own_client = client is None
        self.client = client or make_client(headers={"Accept-Language": "ru-RU,ru;q=0.9"})
        self.limiter = RateLimiter(cfg.rate_per_sec)
        self.download_sem = asyncio.Semaphore(MAX_PARALLEL_DOWNLOADS)
        self.retries = 3
        self.base_delay = 1.5

    async def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        try:
            resp = await request_with_backoff(
                self.client,
                "GET",
                self.base_url + path,
                params=params,
                limiter=self.limiter,
                retries=self.retries,
                base_delay=self.base_delay,
            )
        except httpx.HTTPError as e:
            raise ProviderError(f"hotplayer.ru: ошибка сети: {e!r}") from e
        if resp.status_code != 200:
            raise ProviderError(f"hotplayer.ru: HTTP {resp.status_code} на {path}")
        return resp

    async def search(self, q: TrackQuery, limit: int = 10) -> list[Candidate]:
        full = search_query(q)
        if not full:
            return []
        results: list[Candidate] = []
        seen: set[str] = set()
        for query in (full, *fallback_queries(q)):
            resp = await self._get("/", {"s": query})
            for c in parse_search(resp.text, self.base_url):
                if c.provider_id not in seen:
                    seen.add(c.provider_id)
                    results.append(c)
            if any(_looks_like(q, c) for c in results):
                break
        # A match found on the fallback query must not be cut off by `limit`: matched candidates go first.
        matched = [c for c in results if _looks_like(q, c)]
        return (matched + [c for c in results if c not in matched])[:limit]

    async def track_page(self, c: Candidate) -> dict:
        """The download page of `c`: fresh `download_url` plus title/artist/duration/cover details."""
        resp = await self._get("/", {"dl": c.provider_id})
        return parse_download_page(resp.text, self.base_url)

    async def direct_url(self, c: Candidate) -> str:
        """A fresh signed file URL from the track page."""
        info = await self.track_page(c)
        url = info.get("download_url")
        if not url:
            raise ProviderError(f"hotplayer.ru: нет ссылки на скачивание для {c.provider_id}")
        return url

    async def enrich(self, c: Candidate) -> Candidate:
        if c.enriched and c.download_url:
            return c
        info = await self.track_page(c)
        if not info.get("download_url"):
            raise ProviderError(f"hotplayer.ru: нет ссылки на скачивание для {c.provider_id}")
        return c.model_copy(update={
            "enriched": True,
            "download_url": info["download_url"],
            "artist": c.artist or info.get("artist", ""),
            "title": c.title or info.get("title", ""),
            "duration_s": c.duration_s or info.get("duration_s"),
            "cover_url": c.cover_url or info.get("cover_url"),
        })

    async def fetch(self, c: Candidate, dest_dir: Path, on_progress: ProgressCb | None = None) -> Path:
        """Download the full file to `dest_dir/hotplayer_<id>.m4a` (the site labels the MP4/AAC file `.mp3`)."""
        dest = Path(dest_dir) / f"hotplayer_{c.provider_id}.m4a"
        async with self.download_sem:
            url = await self.direct_url(c)
            return await download_audio(
                self.client,
                url,
                dest,
                limiter=self.limiter,
                on_progress=on_progress,
                retries=self.retries,
                base_delay=self.base_delay,
                label="hotplayer.ru",
            )

    async def stream(self, c: Candidate) -> StreamSource:
        """A fresh signed file URL for listening through the Hub (the Hub makes its own server copy)."""
        return StreamSource(url=await self.direct_url(c), client=self.client, media_type="audio/mp4")

    async def aclose(self) -> None:
        if self._own_client:
            await self.client.aclose()
