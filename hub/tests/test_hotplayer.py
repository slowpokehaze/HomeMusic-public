"""hotplayer.ru: search-page and track-page parsing, the combined->artist-only search and its fallback."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import HotplayerCfg
from app.matching.normalize import normalize_artist
from app.providers.base import TrackQuery
from app.providers.hotplayer import HotplayerProvider, _looks_like, fallback_queries, parse_download_page, parse_search

FIXTURES = Path(__file__).parent / "fixtures" / "hotplayer"


def html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def egormozzy() -> TrackQuery:
    return TrackQuery(artist="EgorMozzy", title="Самый молодой", duration_s=147)


def test_parse_search() -> None:
    cands = parse_search(html("search_egormozzy.html"))
    assert len(cands) == 40  # the site's page size
    first = cands[0]
    assert (first.provider, first.provider_id, first.artist, first.title, first.duration_s) == (
        "hotplayer", "49320712181", "EgorMozzy", "Самый молодой", 147)
    assert first.page_url == "https://hotplayer.ru/?dl=49320712181"
    assert first.cover_url and first.cover_url.startswith("https://img.hotplayer.ru/")
    ids = [c.provider_id for c in cands]
    assert len(ids) == len(set(ids))  # no duplicates


def test_parse_search_artist_only_query_lists_that_artist() -> None:
    cands = parse_search(html("search_kino.html"))
    assert all("кино" in normalize_artist(c.artist).text for c in cands)


def test_parse_download_page() -> None:
    info = parse_download_page(html("track_egormozzy.html"))
    assert info["title"] == "Самый молодой"
    assert "EgorMozzy" in info["artist"]
    assert info["duration_s"] == 147
    assert info["download_url"].startswith("https://d7.hotplayer.ru/downloadm/")


def test_fallback_query_is_the_artist_alone() -> None:
    q = egormozzy()
    assert fallback_queries(q) == ["EgorMozzy"]
    assert fallback_queries(TrackQuery(artist="", title="Сталинки")) == []  # no artist: nothing to fall back to


def test_looks_like() -> None:
    cands = parse_search(html("search_egormozzy.html"))
    assert _looks_like(egormozzy(), cands[0])
    assert not _looks_like(egormozzy(), cands[1])  # IVAN IDAN — Самый молодой: the artist is different
    assert not _looks_like(TrackQuery(artist="", title="Самый молодой"), cands[0])  # no artist in the query


async def test_search_combined_query_that_finds_the_track_does_not_search_twice():
    p = HotplayerProvider(HotplayerCfg(), client=object())
    pages = {"EgorMozzy Самый молодой": html("search_egormozzy.html")}
    got: list[str] = []

    async def fake_get(path: str, params: dict | None = None):
        got.append((params or {}).get("s", ""))
        class R:  # minimal response stand-in
            text = pages.get((params or {}).get("s", ""), html("search_kino.html"))
        return R()

    p._get = fake_get  # type: ignore[method-assign]
    out = await p.search(egormozzy(), limit=10)
    assert got == ["EgorMozzy Самый молодой"]  # the fallback was not needed
    assert out[0].provider_id == "49320712181"
    assert len(out) == 10  # `limit` still bounds the results


async def test_search_falls_back_to_the_artist_when_the_combined_query_misses():
    p = HotplayerProvider(HotplayerCfg(), client=object())
    # «Кино Группа крови» floods the results with other artists' «кино» tracks; the artist query lists Кино
    pages = {"Кино Группа крови": html("search_kino.html"), "Кино": html("search_kino.html")}
    got: list[str] = []

    async def fake_get(path: str, params: dict | None = None):
        got.append((params or {}).get("s", ""))

        class R:
            text = pages.get((params or {}).get("s", ""), "")

        return R()

    p._get = fake_get  # type: ignore[method-assign]
    q = TrackQuery(artist="Кино", title="Группа крови", duration_s=285)
    out = await p.search(q, limit=10)
    assert got == ["Кино Группа крови", "Кино"]  # the fallback ran...
    assert all("кино" in normalize_artist(c.artist).text for c in out)  # ...and its results were used
    assert len(out) <= 10


async def test_search_deduplicates_across_queries_and_puts_matches_first(monkeypatch: pytest.MonkeyPatch):
    import app.providers.hotplayer as hp
    from app.providers.base import Candidate

    p = HotplayerProvider(HotplayerCfg(), client=object())
    gorod = Candidate(provider="hotplayer", provider_id="1", artist="Кино", title="Город", duration_s=140,
                      page_url="/?dl=1")
    pechal = Candidate(provider="hotplayer", provider_id="2", artist="Кино", title="Печаль", duration_s=200,
                       page_url="/?dl=2")
    got: list[str] = []

    async def fake_get(path: str, params: dict | None = None):
        got.append((params or {}).get("s", ""))

        class R:
            text = "page"

        return R()

    def fake_parse(text: str, base_url: str = ""):
        # the combined query found only a wrong title; the artist-only one repeats it and adds the right one
        return [gorod] if got[-1] != "Кино" else [gorod, pechal]

    p._get = fake_get  # type: ignore[method-assign]
    monkeypatch.setattr(hp, "parse_search", fake_parse)
    q = TrackQuery(artist="Кино", title="Печаль", duration_s=None)
    out = await p.search(q, limit=10)
    assert got == ["Кино Печаль", "Кино"]  # the combined query missed, the artist-only one found the track
    assert [c.provider_id for c in out] == ["2", "1"]  # the match first, and «Город» listed once despite both pages


async def test_enrich_reads_the_track_page(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.providers.base import Candidate

    p = HotplayerProvider(HotplayerCfg(), client=object())

    async def fake_get(path: str, params: dict | None = None):
        class R:
            text = html("track_egormozzy.html")

        return R()

    p._get = fake_get  # type: ignore[method-assign]
    c = Candidate(provider="hotplayer", provider_id="49320712181", artist="", title="", duration_s=None,
                  page_url="https://hotplayer.ru/?dl=49320712181")
    out = await p.enrich(c)
    assert out.enriched and out.download_url.startswith("https://d7.hotplayer.ru/downloadm/")
    assert (out.artist, out.title, out.duration_s) == ("EgorMozzy", "Самый молодой", 147)
    assert await p.direct_url(c) == out.download_url
