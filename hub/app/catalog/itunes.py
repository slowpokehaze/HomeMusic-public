"""iTunes Search API as a catalog supplement: releases the primary catalog misses (Dethalbum I is not on
Deezer at all). No key, generous limits, works directly; covers and 30-s previews are included."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

import httpx

from app.catalog.cache import cached
from app.catalog.models import CatalogAlbum, CatalogTrack
from app.config import CatalogCfg
from app.net import make_client, request_with_backoff
from app.catalog.musicbrainz import _norm_name, _similar

BASE_URL = "https://itunes.apple.com"
TTL_S = 86400


class ItunesError(Exception):
    """iTunes returned an unexpected response."""


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _cover(url: str | None, size: int = 600) -> str | None:
    """artworkUrl100 upscaled: the same template serves 100…10000000 px (…/600x600bb.jpg)."""
    return url.replace("100x100bb", f"{size}x{size}bb") if url else None


def _record_type(name: str) -> str:
    low = name.casefold()
    if low.endswith(" - single") or low.endswith("- single"):
        return "single"
    if low.endswith(" - ep") or low.endswith("- ep"):
        return "ep"
    return "album"


def map_album(c: dict[str, Any]) -> CatalogAlbum:
    rd = _parse_date(c.get("releaseDate"))
    return CatalogAlbum(
        ref=f"it:{c['collectionId']}", source="it", id=str(c["collectionId"]), title=c.get("collectionName") or "",
        artist=c.get("artistName") or "", record_type=_record_type(c.get("collectionName") or ""),
        release_date=rd, year=rd.year if rd else None,
        cover_url=_cover(c.get("artworkUrl100")), cover_small_url=_cover(c.get("artworkUrl100"), 250),
        nb_tracks=c.get("trackCount"),
        explicit=c.get("collectionExplicitness") == "explicit",
    )


def map_track(t: dict[str, Any], album: CatalogAlbum) -> CatalogTrack:
    explicit = t.get("trackExplicitness") == "explicit"
    return CatalogTrack(
        ref=f"it:{t['trackId']}", source="it", id=str(t["trackId"]), title=t.get("trackName") or "",
        artist=t.get("artistName") or album.artist, artists=[t.get("artistName") or album.artist],
        artist_ref=f"it:{t['artistId']}" if t.get("artistId") else None,
        album_ref=album.ref, album_title=album.title, album_artist=album.artist,
        duration_s=round(t["trackTimeMillis"] / 1000) if t.get("trackTimeMillis") else None,
        track_no=t.get("trackNumber"), disc_no=t.get("discNumber"),
        explicit=explicit if explicit is not None else None,
        release_date=_parse_date(t.get("releaseDate")) or album.release_date,
        cover_url=_cover(t.get("artworkUrl100")), cover_small_url=_cover(t.get("artworkUrl100"), 250),
        preview_url=t.get("previewUrl"),
    )


class ItunesClient:
    """Async iTunes Search client; results cached for one day."""

    def __init__(self, cfg: CatalogCfg, client: httpx.AsyncClient | None = None):
        self._own_client = client is None
        self._client = client or make_client(timeout=15)

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def _get(self, path: str, **params: Any) -> list[dict[str, Any]]:
        resp = await request_with_backoff(self._client, "GET", f"{BASE_URL}/{path}", params=params)
        if resp.status_code != 200:
            raise ItunesError(f"iTunes {path} -> HTTP {resp.status_code}")
        try:
            return (resp.json() or {}).get("results") or []
        except ValueError as e:
            raise ItunesError(f"iTunes {path}: invalid JSON") from e

    async def _artist_id(self, name: str) -> str | None:
        for variant in [name, *(name.split(": ", 1)[1:] if ": " in name else [])]:
            rows = await self._get("search", term=variant, entity="musicArtist", limit=3)
            artists = [r for r in rows if r.get("wrapperType") == "artist"]
            if artists and _similar(artists[0].get("artistName") or "", variant):
                return str(artists[0]["artistId"])
        return None

    async def artist_albums(self, name: str) -> list[CatalogAlbum]:
        """The artist's collections (albums, EPs, singles)."""

        async def produce() -> list[dict[str, Any]]:
            artist_id = await self._artist_id(name)
            if artist_id is None:
                return []
            rows = await self._get("lookup", id=artist_id, entity="album", limit=100)
            out, seen = [], set()
            for r in rows:
                if r.get("wrapperType") != "collection":
                    continue
                a = map_album(r)
                key = _norm_name(a.title)
                if key in seen:  # iTunes lists the same release as explicit and clean editions
                    continue
                seen.add(key)
                out.append(a.model_dump(mode="json"))
            return out

        rows = await cached(f"it:artist_albums:{_norm_name(name)}", TTL_S, produce)
        return [CatalogAlbum.model_validate(x) for x in rows]

    async def albums_not_in(self, name: str, existing: list[CatalogAlbum]) -> list[CatalogAlbum]:
        """`artist_albums` without the releases the primary catalog already has (same normalized title)."""
        try:
            extra = await self.artist_albums(name)
        except Exception:
            return []  # a catalog supplement must never break the page
        have = {_norm_name(a.title) for a in existing if a.title}
        return [a for a in extra if _norm_name(a.title) not in have]

    async def get_album(self, collection_id: str) -> CatalogAlbum:
        async def produce() -> dict[str, Any]:
            rows = await self._get("lookup", id=collection_id, entity="song", limit=200)
            collections = [r for r in rows if r.get("wrapperType") == "collection"]
            if not collections:
                raise ItunesError(f"iTunes collection {collection_id} not found")
            album = map_album(collections[0])
            album.tracks = [map_track(r, album) for r in rows if r.get("wrapperType") == "track"]
            album.tracks.sort(key=lambda t: (t.disc_no or 1, t.track_no or 0))
            return album.model_dump(mode="json")

        return CatalogAlbum.model_validate(await cached(f"it:album:{collection_id}", TTL_S, produce))

    async def artist_top(self, name: str, limit: int = 10) -> list[CatalogTrack]:
        """The artist's most popular songs (Apple's own ranking): releases the primary catalog's top misses,
        e.g. tracks from an album Deezer does not list. Errors are swallowed: a supplement must not break the page."""

        async def produce() -> list[dict[str, Any]]:
            artist_id = await self._artist_id(name)
            if artist_id is None:
                return []
            rows = await self._get("lookup", id=artist_id, entity="song", limit=limit)
            out: list[dict[str, Any]] = []
            for r in rows:
                if r.get("wrapperType") != "track":
                    continue
                album = CatalogAlbum(ref=f"it:{r.get('collectionId')}", source="it", id=str(r.get("collectionId")),
                                     title=r.get("collectionName") or "", artist=r.get("artistName") or "")
                out.append(map_track(r, album).model_dump(mode="json"))
            return out

        try:
            rows = await cached(f"it:artist_top:{_norm_name(name)}:{limit}", TTL_S, produce)
        except Exception:
            return []
        return [CatalogTrack.model_validate(x) for x in rows]

    async def get_track(self, track_id: str) -> CatalogTrack:
        """One track (with its album for the download meta)."""
        rows = await self._get("lookup", id=track_id)
        tracks = [r for r in rows if r.get("wrapperType") == "track"]
        if not tracks:
            raise ItunesError(f"iTunes track {track_id} not found")
        t = tracks[0]
        collections = [r for r in rows if r.get("wrapperType") == "collection"]
        album = map_album(collections[0]) if collections else None
        tr = map_track(t, album or CatalogAlbum(ref=f"it:{t.get('collectionId')}", source="it",
                                                id=str(t.get("collectionId")), title=t.get("collectionName") or "",
                                                artist=t.get("artistName") or ""))
        tr.album_title = t.get("collectionName") or tr.album_title
        tr.album_ref = f"it:{t['collectionId']}" if t.get("collectionId") else tr.album_ref
        return tr
