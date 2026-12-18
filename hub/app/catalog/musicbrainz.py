"""MusicBrainz client (MBIDs): artist/album catalog supplement, recording and artist search. 1 request/s, mandatory User-Agent."""

from __future__ import annotations

import hashlib
import re
from datetime import date
from typing import Any

import httpx

from app.catalog.cache import cached
from app.catalog.models import CatalogAlbum, CatalogArtist, CatalogTrack, make_ref
from app.config import CatalogCfg
from app.net import RateLimiter, make_client, request_with_backoff

BASE_URL = "https://musicbrainz.org/ws/2"
COVERART_URL = "https://coverartarchive.org/release-group/{id}/front-{size}"
TTL_S = 86400
_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')
_WORDY = re.compile(r"[^a-zа-яё0-9]+", re.IGNORECASE)


class MusicBrainzError(Exception):
    """MusicBrainz returned an unexpected response."""


def _esc(s: str) -> str:
    return _LUCENE_SPECIAL.sub(r"\\\1", s.strip())


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) < 10:  # "1988" / "1988-01" are too coarse for a date
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _key(prefix: str, *parts: Any) -> str:
    raw = "|".join(" ".join(str(p).split()).casefold() for p in parts)
    if len(raw) > 200:
        raw = hashlib.sha1(raw.encode()).hexdigest()
    return f"{prefix}:{raw}"


def _credit_names(credits: list[dict[str, Any]]) -> list[str]:
    return [c.get("name") or (c.get("artist") or {}).get("name") or "" for c in credits if c]


def map_recording(r: dict[str, Any]) -> CatalogTrack:
    credits = r.get("artist-credit") or []
    names = [n for n in _credit_names(credits) if n]
    first_artist = (credits[0].get("artist") or {}) if credits else {}
    releases = r.get("releases") or []
    rel = releases[0] if releases else {}
    rel_names = [n for n in _credit_names(rel.get("artist-credit") or []) if n]
    track_no = disc_no = None
    media = rel.get("media") or []
    if media:
        disc_no = media[0].get("position")
        tr = (media[0].get("track") or [{}])[0]
        num = str(tr.get("number") or "")
        track_no = int(num) if num.isdigit() else None
    length = r.get("length")
    isrcs = r.get("isrcs") or []
    return CatalogTrack(
        ref=make_ref("mb", r["id"]),
        source="mb",
        id=r["id"],
        title=r.get("title") or "",
        artist=names[0] if names else "",
        artists=names,
        artist_ref=make_ref("mb", first_artist["id"]) if first_artist.get("id") else None,
        album_ref=make_ref("mb", rel["id"]) if rel.get("id") else None,
        album_title=rel.get("title"),
        album_artist=rel_names[0] if rel_names else None,
        duration_s=round(length / 1000) if isinstance(length, int | float) else None,
        track_no=track_no,
        disc_no=disc_no,
        isrc=isrcs[0] if isrcs else None,
        release_date=_parse_date(r.get("first-release-date")) or _parse_date(rel.get("date")),
    )


def map_mb_artist(a: dict[str, Any]) -> CatalogArtist:
    return CatalogArtist(ref=make_ref("mb", a["id"]), source="mb", id=a["id"], name=a.get("name") or "")


def _norm_name(s: str) -> str:
    return _WORDY.sub("", s.casefold())


def _similar(a: str, b: str) -> bool:
    na, nb = _norm_name(a), _norm_name(b)
    return bool(na) and bool(nb) and (na == nb or na in nb or nb in na)


def map_release_group(rg: dict[str, Any], artist_name: str) -> CatalogAlbum:
    ptype = (rg.get("primary-type") or "Album").casefold()
    rtype = {"album": "album", "single": "single", "ep": "ep"}.get(ptype, "compile")
    rd = _parse_date(rg.get("first-release-date"))
    return CatalogAlbum(
        ref=make_ref("mb", rg["id"]), source="mb", id=rg["id"], title=rg.get("title") or "",
        artist=artist_name, record_type=rtype, release_date=rd, year=rd.year if rd else None,
        cover_url=COVERART_URL.format(id=rg["id"], size=500),
        cover_small_url=COVERART_URL.format(id=rg["id"], size=250),
        nb_tracks=sum(m.get("track-count") or 0 for m in rg.get("media") or []) or None,
    )


class MusicBrainzClient:
    """Async MusicBrainz search client; results cached for one day."""

    def __init__(self, cfg: CatalogCfg, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self._own_client = client is None
        self._client = client or make_client(
            headers={"User-Agent": cfg.musicbrainz_user_agent, "Accept": "application/json"}
        )
        if client is not None:
            self._client.headers["User-Agent"] = cfg.musicbrainz_user_agent
        self._limiter = RateLimiter(1.0)

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def _search(self, entity: str, query: str, limit: int) -> dict[str, Any]:
        resp = await request_with_backoff(
            self._client,
            "GET",
            f"{BASE_URL}/{entity}",
            limiter=self._limiter,
            params={"query": query, "fmt": "json", "limit": limit},
        )
        if resp.status_code != 200:
            raise MusicBrainzError(f"MB {entity} search -> HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as e:
            raise MusicBrainzError(f"MB {entity} search: invalid JSON") from e

    async def search_recordings(self, artist: str, title: str, limit: int = 5) -> list[CatalogTrack]:
        """Recordings matching title + artist (best score first)."""

        async def produce() -> list[dict[str, Any]]:
            query = f'recording:"{_esc(title)}" AND artist:"{_esc(artist)}"'
            data = await self._search("recording", query, limit)
            return [map_recording(r).model_dump(mode="json") for r in data.get("recordings") or []]

        rows = await cached(_key("mb:recordings", limit, artist, title), TTL_S, produce)
        return [CatalogTrack.model_validate(x) for x in rows]

    async def search_artists(self, q: str, limit: int = 5) -> list[CatalogArtist]:
        async def produce() -> list[dict[str, Any]]:
            data = await self._search("artist", _esc(q), limit)
            return [map_mb_artist(a).model_dump(mode="json") for a in data.get("artists") or []]

        rows = await cached(_key("mb:artists", limit, q), TTL_S, produce)
        return [CatalogArtist.model_validate(x) for x in rows]

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        """A lookup/browse call (params instead of a search query)."""
        resp = await request_with_backoff(
            self._client, "GET", f"{BASE_URL}/{path}", limiter=self._limiter, params={**params, "fmt": "json"},
        )
        if resp.status_code != 200:
            raise MusicBrainzError(f"MB {path} -> HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as e:
            raise MusicBrainzError(f"MB {path}: invalid JSON") from e

    @staticmethod
    def _name_variants(name: str) -> list[str]:
        """The name as is, then the tail after «:» — catalogs name soundtrack/side projects differently
        («Metalocalypse: Dethklok» here, plain «Dethklok» on MusicBrainz)."""
        variants = [name]
        if ": " in name:
            variants.append(name.split(": ", 1)[1])
        return variants

    async def _artist_id(self, name: str) -> str | None:
        for variant in self._name_variants(name):
            artists = (await self._search("artist", f'artist:"{_esc(variant)}"', 1)).get("artists") or []
            if artists and _similar(artists[0].get("name") or "", variant):
                return artists[0]["id"]
        return None

    async def artist_albums(self, name: str) -> list[CatalogAlbum]:
        """The artist's release-groups (albums, EPs, singles). A catalog supplement: the primary catalog misses
        releases (Dethalbum I is not on Deezer at all)."""

        async def produce() -> list[dict[str, Any]]:
            artist_id = await self._artist_id(name)
            if artist_id is None:
                return []
            data = await self._get("release-group", artist=artist_id, type="album|ep|single", limit=100)
            return [map_release_group(rg, name).model_dump(mode="json") for rg in data.get("release-groups") or []]

        rows = await cached(_key("mb:artist_albums", name), TTL_S, produce)
        return [CatalogAlbum.model_validate(x) for x in rows]

    async def albums_not_in(self, name: str, existing: list[CatalogAlbum]) -> list[CatalogAlbum]:
        """`artist_albums` without the releases the primary catalog already has (same normalized title)."""
        try:
            extra = await self.artist_albums(name)
        except Exception:
            return []  # a catalog supplement must never break the page
        have = {_norm_name(a.title) for a in existing if a.title}
        return [a for a in extra if _norm_name(a.title) not in have]

    async def get_album(self, rgid: str) -> CatalogAlbum:
        """A release-group with its tracklist: the best official release (most tracks), recordings as tracks."""

        async def produce() -> dict[str, Any]:
            rg = await self._get("release-group", rgid)
            rels = (await self._get("release", **{"release-group": rgid, "inc": "media", "limit": 50})
                    ).get("releases") or []
            official = [r for r in rels if r.get("status") == "Official"] or rels
            best = max(official, key=lambda r: (sum(m.get("track-count") or 0 for m in r.get("media") or []),
                                                r.get("date") or ""), default=None)
            if best is None:
                raise MusicBrainzError(f"MB release-group {rgid}: no releases")
            full = await self._get(f"release/{best['id']}", inc="recordings+artist-credits")
            credit = _credit_names(full.get("artist-credit"))
            artist_name = credit[0] if credit else ""
            album = map_release_group({**rg, "media": full.get("media") or []}, artist_name)
            tracks: list[CatalogTrack] = []
            for disc in full.get("media") or []:
                for tr in disc.get("tracks") or []:
                    rec = tr.get("recording") or {}
                    credits = rec.get("artist-credit") or full.get("artist-credit") or []
                    names = [n for n in _credit_names(credits) if n]
                    length = tr.get("length") or rec.get("length")
                    num = str(tr.get("number") or "")
                    tracks.append(CatalogTrack(
                        ref=make_ref("mb", rec["id"]) if rec.get("id") else make_ref("mb", f"{best['id']}:{tr.get('id')}"),
                        source="mb", id=(rec.get("id") or tr.get("id") or ""),
                        title=tr.get("title") or rec.get("title") or "",
                        artist=names[0] if names else artist_name,
                        artists=names,
                        artist_ref=make_ref("mb", credits[0]["artist"]["id"])
                        if credits and credits[0].get("artist", {}).get("id") else None,
                        album_ref=album.ref, album_title=album.title, album_artist=album.artist,
                        duration_s=round(length / 1000) if isinstance(length, int | float) else None,
                        track_no=int(num) if num.isdigit() else None, disc_no=disc.get("position"),
                        release_date=_parse_date(best.get("date")),
                    ))
            album.nb_tracks = len(tracks)
            album.tracks = tracks
            return album.model_dump(mode="json")

        album = CatalogAlbum.model_validate(await cached(_key("mb:album", rgid), TTL_S, produce))
        return album
