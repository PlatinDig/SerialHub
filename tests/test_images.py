from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

import app.images as images_module
from app.config import DEFAULT_SETTINGS
from app.db import Database
from app.images import ImageCacheService
from app.jellyfin import JellyfinError, fetch_remote_image
from app.settings import SettingsService
from app.tmdb import TMDBClient


@pytest.mark.asyncio
async def test_image_cache_prunes_oldest_files(tmp_path):
    cache = ImageCacheService(tmp_path / "images", max_files=2)

    async def fetch(url: str):
        return url.encode(), "image/jpeg"

    import os

    for index, name in enumerate(("a", "b", "c")):
        await cache.get(f"/{name}.jpg", size="w342", fetcher=fetch)
        digest = cache._digest(f"https://image.tmdb.org/t/p/w342/{name}.jpg")
        data_path = tmp_path / "images" / f"{digest}.bin"
        os.utime(data_path, (1000 + index, 1000 + index))
    files = sorted(path.name for path in (tmp_path / "images").glob("*.bin"))
    assert len(files) == 2
    assert cache.stats()["files"] == 2
    # The oldest entry (a.jpg) was pruned; the other two are still cached.
    for name in ("b", "c"):
        cached = cache._read_cached(cache._digest(f"https://image.tmdb.org/t/p/w342/{name}.jpg"))
        assert cached is not None


def test_image_proxy_serves_cached_image_with_public_cache_headers(
    client, app, env, monkeypatch
):
    calls: list[str] = []

    async def fake_fetch(
        url: str,
        *,
        timeout: float = 20.0,
        max_bytes: int = 12 * 1024 * 1024,
        transport=None,
        user_agent: str | None = None,
    ) -> tuple[bytes, str]:
        calls.append(url)
        return b"\xff\xd8\xff\xd9fake-jpeg", "image/jpeg"

    monkeypatch.setattr(images_module, "fetch_remote_image", fake_fetch)

    # Relative TMDB path goes through the cache proxy.
    r = client.get("/api/images", params={"path": "/poster.jpg", "size": "w342"})
    assert r.status_code == 200
    assert r.content == b"\xff\xd8\xff\xd9fake-jpeg"
    assert r.headers["content-type"] == "image/jpeg"
    cache_control = r.headers["cache-control"]
    assert "public" in cache_control and "no-store" not in cache_control
    assert calls == ["https://image.tmdb.org/t/p/w342/poster.jpg"]

    cached_files = list(Path(env.images_cache_path).glob("*.bin"))
    assert len(cached_files) == 1

    # The second request is served from the on-disk cache without a new fetch.
    r2 = client.get("/api/images", params={"path": "/poster.jpg", "size": "w342"})
    assert r2.status_code == 200
    assert r2.content == r.content
    assert calls == ["https://image.tmdb.org/t/p/w342/poster.jpg"]

    # A new service instance with the same cache directory also reuses the file.
    fresh = ImageCacheService(env.images_cache_path)
    data, content_type = asyncio.run(fresh.get("/poster.jpg", size="w342"))
    assert data == r.content and content_type == "image/jpeg"
    assert calls == ["https://image.tmdb.org/t/p/w342/poster.jpg"]

    # Kinopoisk/Yandex absolute URLs are allowlisted and passed unchanged.
    yandex = "https://avatars.mds.yandex.net/get-kinopoisk-image/1/poster.jpg"
    r3 = client.get("/api/images", params={"path": yandex})
    assert r3.status_code == 200
    assert calls[-1] == yandex

    kp_poster = "https://kinopoiskapiunofficial.tech/images/posters/kp/301.jpg"
    r4 = client.get("/api/images", params={"path": kp_poster})
    assert r4.status_code == 200
    assert calls[-1] == kp_poster

    # SSRF attempts are rejected before any network request.
    before = len(calls)
    for bad in (
        "http://127.0.0.1:8080/secret.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "https://image.tmdb.org.evil.example/poster.jpg",
        "https://kinopoiskapiunofficial.tech.evil.example/poster.jpg",
        "https://evilkinopoiskapiunofficial.tech/poster.jpg",
        "https://notyandex.net/poster.jpg",
        "file:///etc/passwd",
        "data:image/png;base64,AAAA",
    ):
        bad_r = client.get("/api/images", params={"path": bad})
        assert bad_r.status_code == 400, bad
    assert len(calls) == before

    # Upstream failures become 502 and are not cached.
    async def failing_fetch(*args, **kwargs):
        raise JellyfinError("Сервер изображений ответил ошибкой 500.")

    monkeypatch.setattr(images_module, "fetch_remote_image", failing_fetch)
    cached_before = len(list(Path(env.images_cache_path).glob("*.bin")))
    broken = client.get("/api/images", params={"path": "/broken.jpg", "size": "w342"})
    assert broken.status_code == 502
    assert len(list(Path(env.images_cache_path).glob("*.bin"))) == cached_before


@pytest.mark.asyncio
async def test_fetch_remote_image_follows_allowlisted_redirects_and_blocks_ssrf():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        path = request.url.path
        if path.endswith("/redirect.jpg"):
            return httpx.Response(302, headers={"Location": "https://avatars.mds.yandex.net/ok.jpg"})
        if path.endswith("/evil.jpg"):
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/secret"})
        if path.endswith("/loop.jpg"):
            return httpx.Response(302, headers={"Location": "https://image.tmdb.org/t/p/w780/loop.jpg"})
        if path.endswith("/big.jpg"):
            return httpx.Response(200, content=b"1234567890", headers={"Content-Type": "image/jpeg"})
        return httpx.Response(200, content=b"jpeg-bytes", headers={"Content-Type": "image/jpeg"})

    transport = httpx.MockTransport(handler)

    data, content_type = await fetch_remote_image(
        "https://image.tmdb.org/t/p/w780/redirect.jpg", transport=transport
    )
    assert data == b"jpeg-bytes" and content_type == "image/jpeg"
    assert seen == [
        "https://image.tmdb.org/t/p/w780/redirect.jpg",
        "https://avatars.mds.yandex.net/ok.jpg",
    ]

    seen.clear()
    with pytest.raises(JellyfinError) as exc:
        await fetch_remote_image("https://image.tmdb.org/t/p/w780/evil.jpg", transport=transport)
    assert "недопустимый адрес" in exc.value.message
    # The disallowed target was never requested.
    assert seen == ["https://image.tmdb.org/t/p/w780/evil.jpg"]

    seen.clear()
    with pytest.raises(JellyfinError) as exc:
        await fetch_remote_image("https://image.tmdb.org/t/p/w780/loop.jpg", transport=transport)
    assert "редиректов" in exc.value.message
    assert len(seen) == 4

    with pytest.raises(JellyfinError) as exc:
        await fetch_remote_image(
            "https://image.tmdb.org/t/p/w780/big.jpg", max_bytes=4, transport=transport
        )
    assert "слишком большое" in exc.value.message.lower()


@pytest.mark.asyncio
async def test_tmdb_client_movie_catalog_and_details(tmp_path, monkeypatch):
    settings = SettingsService(
        Database(str(tmp_path / "tmdb.db")),
        {**DEFAULT_SETTINGS, "tmdb_api_key": "key"},
    )
    client = TMDBClient(settings)
    calls: list[tuple[str, dict[str, Any]]] = []
    movie_doc = {
        "id": 501,
        "title": "Дюна",
        "original_title": "Dune",
        "release_date": "2021-09-15",
        "overview": "Описание",
        "poster_path": "/dune.jpg",
        "backdrop_path": "/dune-backdrop.jpg",
        "vote_average": 8.0,
        "vote_count": 100,
        "popularity": 70.0,
        "original_language": "en",
        "origin_country": ["US"],
        "runtime": 155,
    }

    async def fake_get(self, path: str, params=None, **kwargs):
        calls.append((path, dict(params or {})))
        if path == "/discover/movie":
            return {"results": [movie_doc], "page": 1, "total_pages": 1, "total_results": 1}
        if path == "/movie/501":
            return {**movie_doc, "genres": [{"name": "Drama"}], "status": "Released"}
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(TMDBClient, "_get", fake_get)

    data = await client.browse(None, media_type="movie", category="foreign", sort="new")
    assert calls[-1][0] == "/discover/movie"
    assert calls[-1][1]["sort_by"] == "primary_release_date.desc"
    assert "with_origin_country" not in calls[-1][1]
    assert data["media_type"] == "movie"
    assert data["category"] == "foreign"
    assert data["filtered_russian"] is True
    assert data["results"][0]["title"] == "Дюна"
    assert data["results"][0]["media_type"] == "movie"
    assert data["results"][0]["release_date"] == "2021-09-15"

    await client.browse(None, media_type="movie", category="russian")
    assert calls[-1][0] == "/discover/movie"
    assert calls[-1][1]["with_origin_country"] == "RU"

    detail = await client.get_series(501, media_type="movie")
    assert calls[-1][0] == "/movie/501"
    assert detail["media_type"] == "movie"
    assert detail["title"] == "Дюна"
    assert detail["runtime"] == 155
    assert detail["seasons"] == []
    assert detail["number_of_seasons"] == 0
    assert detail["metadata"]["runtime"] == 155
