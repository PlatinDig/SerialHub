from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from app.cache import (
    EMPTY_SEARCH_CACHE_SECONDS,
    ERROR_CACHE_SECONDS,
    ResponseCache,
    cached_call,
)
from app.config import DEFAULT_SETTINGS, EnvConfig
from app.db import Database
from app.kinopoisk import KINOPOISK_BASE, KinopoiskClient, KinopoiskError
from app.providers import (
    MegaPeerProvider,
    ProviderError,
    ProviderManager,
    Release,
    RutorProvider,
)
from app.tmdb import TMDBClient, TMDBError

HASH_A = "a" * 40
HASH_B = "b" * 40
HASH_C = "c" * 40


class _Settings:
    def __init__(self, **values: Any) -> None:
        self.values: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.values.update(
            {
                "megapeer_enabled": False,
                "torrentgalaxy_enabled": False,
                "piratebay_enabled": False,
            }
        )
        self.values.update(values)

    def effective(self) -> dict[str, Any]:
        return dict(self.values)


class _Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_cache(tmp_path, clock: _Clock) -> ResponseCache:
    db = Database(str(tmp_path / "cache.db"))
    return ResponseCache(db, clock=clock)


def _release(topic: int, title: str, *, info_hash: str = HASH_A) -> Release:
    return Release(
        id=f"rutor:{topic}",
        source="rutor",
        source_label="Rutor",
        title=title,
        url=f"https://rutor.info/torrent/{topic}",
        magnet=f"magnet:?xt=urn:btih:{info_hash}",
        info_hash=info_hash,
        seeders=10,
        leechers=1,
        published_at="2026-12-01",
        quality="1080p",
    )


def test_response_cache_persists_fresh_and_stale(tmp_path):
    clock = _Clock()
    db = Database(str(tmp_path / "cache.db"))
    cache = ResponseCache(db, clock=clock)
    cache.set("key", {"releases": [1, 2]}, 100, stale_seconds=1000)

    # Новый экземпляр читает запись из того же файла SQLite.
    reopened = ResponseCache(Database(str(tmp_path / "cache.db")), clock=clock)
    assert reopened.get_entry("key", ttl_seconds=100) == ({"releases": [1, 2]}, True)
    assert reopened.stats() == {"entries": 1, "fresh": 1, "stale": 0}

    clock.advance(101)
    assert reopened.get_entry("key", ttl_seconds=100) == ({"releases": [1, 2]}, False)
    assert reopened.get("key") is None
    assert reopened.get("key", allow_stale=True) == {"releases": [1, 2]}
    assert reopened.stats() == {"entries": 1, "fresh": 0, "stale": 1}

    # Уменьшение TTL на лету действует сразу.
    clock.now -= 50
    assert reopened.get_entry("key", ttl_seconds=30) == ({"releases": [1, 2]}, False)
    assert reopened.get_entry("key", ttl_seconds=60) == ({"releases": [1, 2]}, True)

    clock.advance(1000)
    assert reopened.get_entry("key") is None
    assert reopened.stats()["entries"] == 0


async def test_cached_call_deduplicates_concurrent_requests(tmp_path):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    inflight: dict[str, asyncio.Task[Any]] = {}
    calls = 0

    async def fetch() -> dict[str, int]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return {"value": calls}

    results = await asyncio.gather(
        *(cached_call(cache, inflight, "same", 60, fetch) for _ in range(5))
    )
    assert calls == 1
    assert results == [{"value": 1}] * 5

    # Следующий вызов после завершения берёт готовую запись из кэша.
    assert await cached_call(cache, inflight, "same", 60, fetch) == {"value": 1}
    assert calls == 1


async def test_cached_call_serves_stale_on_error_and_retries_later(tmp_path):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    inflight: dict[str, asyncio.Task[Any]] = {}
    calls = 0
    fail = False

    async def fetch() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if fail:
            raise RuntimeError("service down")
        return {"data": "ok"}

    assert await cached_call(cache, inflight, "meta", 60, fetch) == {"data": "ok"}
    assert calls == 1
    fail = True
    clock.advance(61)

    # Свежесть истекла — пробуем обновить, но при ошибке отдаём прошлую копию.
    assert await cached_call(cache, inflight, "meta", 60, fetch) == {"data": "ok"}
    assert calls == 2

    # Повторный запрос в течение короткого error-TTL не ходит в сервис.
    assert await cached_call(cache, inflight, "meta", 60, fetch) == {"data": "ok"}
    assert calls == 2

    # После error-TTL снова пробуем обновить.
    clock.advance(ERROR_CACHE_SECONDS + 1)
    assert await cached_call(cache, inflight, "meta", 60, fetch) == {"data": "ok"}
    assert calls == 3

    fail = False
    clock.advance(ERROR_CACHE_SECONDS + 1)
    assert await cached_call(cache, inflight, "meta", 60, fetch) == {"data": "ok"}
    assert calls == 4

    # use_cache=False принудительно идёт в сеть, не читая и не меняя кэш.
    fail = True
    with pytest.raises(RuntimeError):
        await cached_call(cache, inflight, "meta", 60, fetch, use_cache=False)
    assert calls == 5


async def test_provider_search_cache_reuses_and_expires(tmp_path, monkeypatch):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    calls: list[str] = []

    async def fake_search(self, query, client=None, *, media_type=None, category=None, animation=False):
        del self, client, media_type, category, animation
        calls.append(query)
        return [_release(1, "Мажор [S05] (2026) WEBRip 1080p")]

    monkeypatch.setattr(RutorProvider, "search", fake_search)
    manager = ProviderManager(
        _Settings(rutor_base_url="https://rutor.test", rutor_mirrors=""),
        cache=cache,
    )

    first = await manager.search("Мажор", media_type="series", category="russian")
    second = await manager.search("  мажор ", media_type="series", category="russian")
    assert calls == ["Мажор"]
    assert [r.id for r in first.releases] == [r.id for r in second.releases] == ["rutor:1"]
    assert second.providers["rutor"] == {"configured": True, "ok": True, "count": 1}

    # Другой scope — отдельная запись кэша.
    await manager.search("Мажор", media_type="movie", category="foreign")
    assert len(calls) == 2

    # До истечения TTL запрос не повторяется.
    clock.advance(59 * 60)
    await manager.search("Мажор", media_type="series", category="russian")
    assert len(calls) == 2

    clock.advance(2 * 60)
    await manager.search("Мажор", media_type="series", category="russian")
    assert len(calls) == 3

    # Смена адреса/зеркал меняет отпечаток конфигурации и сбрасывает попадание.
    manager.settings.values["rutor_base_url"] = "https://rutor-mirror.test"
    await manager.search("Мажор", media_type="series", category="russian")
    assert len(calls) == 4


async def test_provider_search_serves_stale_when_source_fails(tmp_path, monkeypatch):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    calls: list[str] = []
    state = {"fail": False}

    async def fake_search(self, query, client=None, **kwargs):
        del self, client, kwargs
        calls.append(query)
        if state["fail"]:
            raise ProviderError("Rutor временно ограничил частоту запросов (429)")
        return [_release(1, "Мажор [S05] (2026) WEBRip 1080p")]

    monkeypatch.setattr(RutorProvider, "search", fake_search)
    manager = ProviderManager(_Settings(rutor_base_url="https://rutor.test"), cache=cache)
    first = await manager.search("Мажор")
    assert first.providers["rutor"]["ok"] is True
    assert calls == ["Мажор"]

    state["fail"] = True
    clock.advance(61 * 60)
    stale = await manager.search("Мажор")
    assert calls == ["Мажор", "Мажор"]
    assert stale.providers["rutor"]["ok"] is True
    assert [r.id for r in stale.releases] == ["rutor:1"]

    # В коротком окне после ошибки повторно к трекеру не ходим.
    again = await manager.search("Мажор")
    assert calls == ["Мажор", "Мажор"]
    assert [r.id for r in again.releases] == ["rutor:1"]

    clock.advance(ERROR_CACHE_SECONDS + 1)
    await manager.search("Мажор")
    assert len(calls) == 3


async def test_provider_search_caches_errors_briefly(tmp_path, monkeypatch):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    calls = 0

    async def failing_search(self, query, client=None, **kwargs):
        del self, query, client, kwargs
        nonlocal calls
        calls += 1
        raise ProviderError("Prowlarr отклонил API-ключ (401)")

    monkeypatch.setattr(RutorProvider, "search", failing_search)
    manager = ProviderManager(_Settings(rutor_base_url="https://rutor.test"), cache=cache)

    first = await manager.search("Мажор")
    assert calls == 1
    assert first.providers["rutor"]["ok"] is False
    assert first.warnings == [
        {"source": "rutor", "message": "Prowlarr отклонил API-ключ (401)"}
    ]

    # Повторный запрос в течение error-TTL берёт сохранённую ошибку.
    second = await manager.search("Мажор")
    assert calls == 1
    assert second.providers["rutor"]["ok"] is False
    assert second.warnings == first.warnings

    clock.advance(ERROR_CACHE_SECONDS + 1)
    await manager.search("Мажор")
    assert calls == 2


async def test_provider_search_empty_results_have_shorter_ttl(tmp_path, monkeypatch):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    calls = 0

    async def empty_search(self, query, client=None, **kwargs):
        del self, query, client, kwargs
        nonlocal calls
        calls += 1
        return []

    monkeypatch.setattr(RutorProvider, "search", empty_search)
    manager = ProviderManager(_Settings(rutor_base_url="https://rutor.test"), cache=cache)
    await manager.search("Мажор")
    assert calls == 1

    clock.advance(EMPTY_SEARCH_CACHE_SECONDS + 1)
    await manager.search("Мажор")
    assert calls == 2


async def test_resolve_magnet_is_cached(tmp_path, monkeypatch):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    calls: list[str] = []

    async def fake_resolve(self, topic_url, *, title=None, client=None):
        del self, title, client
        calls.append(topic_url)
        return f"magnet:?xt=urn:btih:{HASH_B}"

    monkeypatch.setattr(MegaPeerProvider, "resolve_magnet", fake_resolve)
    manager = ProviderManager(
        _Settings(
            megapeer_enabled=True,
            megapeer_base_url="https://mp.test",
            megapeer_mirrors="https://mp.test, https://mp2.test",
        ),
        cache=cache,
    )
    release = Release(
        id="megapeer:123",
        source="megapeer",
        source_label="MegaPeer",
        title="Мажор [S05] 1080p",
        url="https://megapeer.vip/torrent/123/slug",
    )
    first = await manager.resolve_magnet(release)
    second = await manager.resolve_magnet(release)
    assert first == second == f"magnet:?xt=urn:btih:{HASH_B}"
    assert calls == ["https://megapeer.vip/torrent/123/slug"]


async def test_tmdb_metadata_and_catalog_are_cached_with_stale_fallback(tmp_path, monkeypatch):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    settings = _Settings(tmdb_api_key="key")
    client = TMDBClient(settings, cache=cache)

    calls: list[str] = []
    fail = {"value": False}
    series_doc = {
        "id": 100,
        "name": "Мажор",
        "original_name": "Major",
        "first_air_date": "2026-01-01",
        "overview": "Описание",
        "poster_path": "/major.jpg",
        "vote_average": 8.0,
        "vote_count": 100,
        "popularity": 50.0,
        "original_language": "ru",
        "origin_country": ["RU"],
        "seasons": [
            {
                "season_number": 1,
                "name": "Сезон 1",
                "episode_count": 1,
                "air_date": "2026-01-01",
                "poster_path": None,
                "overview": "",
            }
        ],
    }
    search_doc = {
        "results": [series_doc],
        "page": 1,
        "total_pages": 1,
        "total_results": 1,
    }

    async def fake_get(self, path, params=None, **kwargs):
        del self, params, kwargs
        calls.append(path)
        if fail["value"]:
            raise TMDBError("TMDB временно ограничил частоту запросов. Повторите через минуту.", 429)
        if path == "/tv/100":
            return series_doc
        if path == "/tv/100/season/1":
            return {
                "episodes": [
                    {
                        "season_number": 1,
                        "episode_number": 1,
                        "name": "Серия 1",
                        "air_date": "2026-01-01",
                        "overview": "",
                    }
                ]
            }
        if path == "/search/tv":
            return search_doc
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(TMDBClient, "_get", fake_get)

    first = await client.get_series(100)
    second = await client.get_series(100)
    assert first["title"] == second["title"] == "Мажор"
    assert calls.count("/tv/100") == 1
    assert calls.count("/tv/100/season/1") == 1

    calls.clear()
    page1 = await client.browse("Мажор", media_type="series", category="all")
    page2 = await client.browse(" мажор ", media_type="series", category="all")
    assert [r["tmdb_id"] for r in page1["results"]] == [100]
    assert [r["tmdb_id"] for r in page2["results"]] == [100]
    assert calls == ["/search/tv"]

    # После истечения metadata-TTL ошибка источника не должна ломать карточку:
    # отдаётся последняя сохранённая копия и повторный запрос откладывается.
    calls.clear()
    fail["value"] = True
    clock.advance(361 * 60)
    stale = await client.get_series(100)
    assert stale["title"] == "Мажор"
    assert calls == ["/tv/100"]
    again = await client.get_series(100)
    assert again["title"] == "Мажор"
    assert calls == ["/tv/100"]

    # Каталог тоже переживает ошибку за счёт stale-копии.
    fail["value"] = False
    fail["value"] = True
    clock.advance(31 * 60)
    fallback_page = await client.browse("Мажор", media_type="series", category="all")
    assert [r["tmdb_id"] for r in fallback_page["results"]] == [100]


async def test_kinopoisk_series_air_and_browse_are_cached(tmp_path):
    clock = _Clock()
    cache = _make_cache(tmp_path, clock)
    settings = _Settings(
        kinopoisk_api_key="kp-test-key",
        kinopoisk_base_url=KINOPOISK_BASE,
        kinopoisk_api="poiskkino",
    )
    calls: list[str] = []
    fail = {"value": False}
    movie = {
        "id": 501,
        "name": "Дюна",
        "alternativeName": "Dune",
        "enName": "Dune",
        "year": 2021,
        "description": "Описание",
        "shortDescription": None,
        "poster": {"url": "https://img/poster.jpg"},
        "backdrop": {"url": "https://img/backdrop.jpg"},
        "rating": {"kp": 8.0, "imdb": 8.0},
        "votes": {"kp": 1000, "imdb": 1000},
        "genres": [{"name": "фантастика"}],
        "countries": [{"name": "США"}],
        "isSeries": False,
        "type": "movie",
        "status": "completed",
        "releaseYears": [{"start": 2021, "end": 2021}],
        "seasonsInfo": [],
        "premiere": {"russia": "2021-09-16T00:00:00.000Z", "world": None},
        "externalId": {"tmdb": 438631},
        "movieLength": 155,
        "networks": {"items": []},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if fail["value"]:
            return httpx.Response(429, json={"message": "slow down"})
        if request.url.path == "/v1.5/movie/501":
            return httpx.Response(200, json=movie)
        if request.url.path == "/v1.5/movie/search":
            return httpx.Response(
                200,
                json={"docs": [movie], "pages": 1, "page": 1},
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    client = KinopoiskClient(
        settings,
        transport=httpx.MockTransport(handler),
        cache=cache,
    )

    first = await client.get_series(501, media_type="movie")
    second = await client.get_series(501, media_type="movie")
    assert first["title"] == second["title"] == "Дюна"
    assert calls == ["/v1.5/movie/501"]

    # refresh_air_info для Кинопоиска принудительно читает карточку, но сам
    # результат тоже кэшируется для мониторинга.
    air1 = await client.refresh_air_info(501, media_type="movie")
    air2 = await client.refresh_air_info(501, media_type="movie")
    assert air1["status"] == air2["status"] == "completed"
    assert calls == ["/v1.5/movie/501", "/v1.5/movie/501"]

    # Поиск по каталогу кэшируется отдельно.
    calls.clear()
    r1 = await client.browse("Дюна", media_type="movie", category="all")
    r2 = await client.browse("дюна", media_type="movie", category="all")
    assert [r["kinopoisk_id"] for r in r1["results"]] == [501]
    assert [r["kinopoisk_id"] for r in r2["results"]] == [501]
    assert calls == ["/v1.5/movie/search"]

    # После TTL ошибка 429 не ломает карточку — используется stale-копия.
    fail["value"] = True
    calls.clear()
    clock.advance(361 * 60)
    stale = await client.get_series(501, media_type="movie")
    assert stale["title"] == "Дюна"
    assert calls == ["/v1.5/movie/501"]
    again = await client.get_series(501, media_type="movie")
    assert again["title"] == "Дюна"
    assert calls == ["/v1.5/movie/501"]


def test_cache_settings_env_and_validation():
    env = EnvConfig.from_env(
        {
            "SEARCH_CACHE_MINUTES": "15",
            "METADATA_CACHE_MINUTES": "90",
            "CATALOG_CACHE_MINUTES": "10",
        }
    )
    assert env.defaults["search_cache_minutes"] == 15
    assert env.defaults["metadata_cache_minutes"] == 90
    assert env.defaults["catalog_cache_minutes"] == 10
    assert DEFAULT_SETTINGS["search_cache_minutes"] == 60
    assert DEFAULT_SETTINGS["metadata_cache_minutes"] == 360
    assert DEFAULT_SETTINGS["catalog_cache_minutes"] == 30


def test_cache_settings_api(client):
    values = client.get("/api/settings").json()["values"]
    assert values["search_cache_minutes"] == 60
    assert values["metadata_cache_minutes"] == 360
    assert values["catalog_cache_minutes"] == 30

    r = client.put(
        "/api/settings",
        json={
            "search_cache_minutes": 15,
            "metadata_cache_minutes": 0,
            "catalog_cache_minutes": 5,
        },
    )
    assert r.status_code == 200
    updated = r.json()["values"]
    assert updated["search_cache_minutes"] == 15
    assert updated["metadata_cache_minutes"] == 0
    assert updated["catalog_cache_minutes"] == 5

    for patch in (
        {"search_cache_minutes": 1441},
        {"search_cache_minutes": -1},
        {"metadata_cache_minutes": 10081},
        {"catalog_cache_minutes": "часто"},
    ):
        r = client.put("/api/settings", json=patch)
        assert r.status_code == 422, patch
