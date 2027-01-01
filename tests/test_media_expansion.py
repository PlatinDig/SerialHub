from __future__ import annotations

from pathlib import Path

import pytest

from app.images import ImageCacheError, ImageCacheService
from tests.conftest import (
    build_kp_movie,
    build_kp_series,
    build_movie,
    build_series,
    make_release,
    release_payload,
)


def subscribe(client, **body):
    return client.post("/api/subscriptions", json=body)


def enable_kinopoisk(client, provider: str = "kinopoisk"):
    r = client.put(
        "/api/settings",
        json={"kinopoisk_api_key": "kp-test-key", "metadata_provider": provider},
    )
    assert r.status_code == 200


def seed_foreign_series(data: dict, title: str, *, language: str = "en", country: str = "US"):
    data.update(
        {
            "title": title,
            "original_title": title,
            "original_language": language,
            "origin_country": [country],
            "is_russian": False,
        }
    )
    return data


def test_tmdb_catalog_movies_and_foreign_series(client, app):
    tmdb = app.state.fake_tmdb
    tmdb.movies[500] = build_movie(500, "Мастер и Маргарита")
    tmdb.movies[501] = build_movie(
        501, "Дюна", original_language="en", origin_country=("US",), runtime=155
    )
    tmdb.series[600] = seed_foreign_series(build_series(600, "Шерлок"), "Шерлок", language="en", country="GB")

    # Russian movies
    r = client.get("/api/series/search", params={"media_type": "movie", "category": "russian"})
    assert r.status_code == 200
    data = r.json()
    assert data["source"] == "tmdb"
    assert data["media_type"] == "movie"
    assert data["category"] == "russian"
    assert [item["title"] for item in data["results"]] == ["Мастер и Маргарита"]
    assert data["results"][0]["media_type"] == "movie"
    assert data["results"][0]["is_russian"] is True

    # Foreign movies
    r = client.get(
        "/api/series/search",
        params={"media_type": "movie", "category": "foreign", "q": "дюна"},
    )
    data = r.json()
    assert [item["title"] for item in data["results"]] == ["Дюна"]
    assert data["results"][0]["is_russian"] is False
    assert data["results"][0]["media_type"] == "movie"

    # Foreign series
    r = client.get(
        "/api/series/search",
        params={"media_type": "series", "category": "foreign", "q": "шерлок"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["media_type"] == "series"
    assert [item["title"] for item in data["results"]] == ["Шерлок"]
    assert data["results"][0]["media_type"] == "series"

    # All categories include both Russian and foreign titles.
    r = client.get(
        "/api/series/search",
        params={"media_type": "series", "category": "all"},
    )
    assert {item["title"] for item in r.json()["results"]} == {
        "Химкинские ведьмы",
        "Мажор",
        "Шерлок",
    }

    # Defaults stay backward compatible: series + russian.
    default = client.get("/api/series/search").json()
    assert default["media_type"] == "series"
    assert default["category"] == "russian"
    assert {item["title"] for item in default["results"]} == {"Химкинские ведьмы", "Мажор"}

    # Invalid filters are rejected.
    assert client.get("/api/series/search", params={"media_type": "anime"}).status_code == 422
    assert client.get("/api/series/search", params={"category": "other"}).status_code == 422
    assert client.get("/api/series/500", params={"media_type": "anime"}).status_code == 422

    # Movie detail and releases expose media_type and have no seasons.
    detail = client.get("/api/series/500", params={"media_type": "movie"}).json()
    assert detail["media_type"] == "movie"
    assert detail["title"] == "Мастер и Маргарита"
    assert detail["runtime"] == 112
    assert detail["seasons"] == []

    fake_providers = app.state.fake_providers
    fake_providers.releases = [make_release(1, "Мастер и Маргарита (2024) WEB-DL 1080p", seeders=30)]
    releases = client.get(
        "/api/series/500/releases", params={"media_type": "movie"}
    ).json()
    assert releases["series"]["media_type"] == "movie"
    assert [item["title"] for item in releases["results"]] == ["Мастер и Маргарита (2024) WEB-DL 1080p"]
    assert fake_providers.scopes[-1] == ("movie", "russian")


def test_foreign_harry_potter_releases_use_foreign_category(client, app, fake_providers):
    tmdb = app.state.fake_tmdb
    tmdb.movies[510] = build_movie(
        510,
        "Гарри Поттер и философский камень",
        original_language="en",
        origin_country=("GB",),
        year=2001,
    )
    tmdb.movies[510]["original_title"] = "Harry Potter and the Philosopher's Stone"
    tmdb.series[610] = seed_foreign_series(
        build_series(610, "Гарри Поттер"), "Гарри Поттер", language="en", country="GB"
    )
    tmdb.series[610]["original_title"] = "Harry Potter"

    fake_providers.raw = True
    movie_release = make_release(
        601,
        "Гарри Поттер и философский камень / Harry Potter and the Philosopher's Stone (2001) BDRemux 1080p",
        seeders=20,
    )
    series_release = make_release(
        602,
        "Гарри Поттер / Harry Potter [01x01-02 из 08] (2026) WEB-DL 1080p",
        seeders=15,
    )

    fake_providers.releases = [movie_release]
    movie = client.get("/api/series/510/releases", params={"media_type": "movie"}).json()
    assert movie["series"]["media_type"] == "movie"
    assert [item["id"] for item in movie["results"]] == ["rutor:601"]
    assert fake_providers.scopes[-1] == ("movie", "foreign")
    assert set(fake_providers.calls[-1]) == {
        "Гарри Поттер и философский камень",
        "Harry Potter and the Philosopher's Stone",
    }

    fake_providers.releases = [series_release]
    series = client.get("/api/series/610/releases", params={"media_type": "series"}).json()
    assert [item["id"] for item in series["results"]] == ["rutor:602"]
    assert fake_providers.scopes[-1] == ("series", "foreign")

    # Direct torrent search can narrow the category explicitly and rejects invalid values.
    data = client.get(
        "/api/torrents/search",
        params={"q": "Гарри Поттер", "media_type": "movie", "category": "foreign"},
    ).json()
    assert data["media_type"] == "movie"
    assert data["category"] == "foreign"
    assert fake_providers.scopes[-1] == ("movie", "foreign")
    assert client.get("/api/torrents/search", params={"q": "Гарри Поттер", "media_type": "anime"}).status_code == 422
    assert client.get("/api/torrents/search", params={"q": "Гарри Поттер", "category": "other"}).status_code == 422


def test_cartoon_and_anime_releases_use_animation_categories(client, app, fake_providers):
    tmdb = app.state.fake_tmdb
    tmdb.movies[520] = build_movie(
        520,
        "Головоломка 2",
        original_language="en",
        origin_country=("US",),
        year=2024,
    )
    tmdb.movies[520]["genres"] = ["Анимация", "Семейный"]
    tmdb.series[620] = build_series(620, "Маша и Медведь")
    tmdb.series[620]["genres"] = ["Мультфильм", "Детский"]
    tmdb.series[621] = seed_foreign_series(
        build_series(621, "Атака титанов"), "Атака титанов", language="ja", country="JP"
    )
    tmdb.series[621]["genres"] = ["Аниме", "Боевик"]

    fake_providers.raw = True
    movie_release = make_release(
        701, "Головоломка 2 / Inside Out 2 (2024) WEB-DL 1080p", seeders=30
    )
    russian_release = make_release(
        702, "Маша и Медведь [S01] (2026) WEB-DL 1080p", seeders=25
    )
    anime_release = make_release(
        703, "Атака титанов / Shingeki no Kyojin [S01] (2013) BDRip 1080p", seeders=20
    )

    fake_providers.releases = [movie_release]
    movie = client.get("/api/series/520/releases", params={"media_type": "movie"}).json()
    assert [item["id"] for item in movie["results"]] == ["rutor:701"]
    assert fake_providers.scopes[-1] == ("movie", "foreign")
    assert fake_providers.animations[-1] is True

    fake_providers.releases = [russian_release]
    series = client.get("/api/series/620/releases", params={"media_type": "series"}).json()
    assert [item["id"] for item in series["results"]] == ["rutor:702"]
    assert fake_providers.scopes[-1] == ("series", "russian")
    assert fake_providers.animations[-1] is True

    fake_providers.releases = [anime_release]
    anime = client.get("/api/series/621/releases", params={"media_type": "series"}).json()
    assert [item["id"] for item in anime["results"]] == ["rutor:703"]
    assert fake_providers.animations[-1] is True

    # Direct torrent search supports the animation filter explicitly.
    fake_providers.releases = [russian_release]
    data = client.get(
        "/api/torrents/search",
        params={"q": "Маша и Медведь", "animation": "true"},
    ).json()
    assert data["animation"] is True
    assert fake_providers.animations[-1] is True
    assert data["results"][0]["id"] == "rutor:702"

    # Subscription metadata stores is_animation and subsequent checks search animation categories.
    fake_providers.releases = [russian_release]
    r = subscribe(
        client,
        title="Маша и Медведь",
        tmdb_id=620,
        media_type="series",
        seasons=[],
        quality="1080p",
    )
    assert r.status_code == 201
    sub = r.json()["subscription"]
    assert sub["metadata"]["is_animation"] is True
    assert fake_providers.animations[-1] is True
    assert r.json()["check"]["grabbed"][0]["release_id"] == "rutor:702"

    # Manual subscription created from animation-filtered direct search keeps the flag.
    manual_release = make_release(704, "Ну, погоди! [S01] (2026) WEB-DL 1080p", seeders=10)
    fake_providers.releases = [manual_release]
    manual = subscribe(
        client,
        title="Ну, погоди!",
        media_type="series",
        is_animation=True,
        seasons=[],
        release=release_payload(manual_release),
    )
    assert manual.status_code == 201
    assert manual.json()["subscription"]["metadata"]["is_animation"] is True


def test_kinopoisk_catalog_movies_and_foreign_titles(client, app):
    enable_kinopoisk(client)
    kp = app.state.fake_kinopoisk
    kp.movies[700] = build_kp_movie(700, "Мастер и Маргарита")
    kp.movies[701] = build_kp_movie(
        701, "Дюна", original_language="en", origin_country=("US",), runtime=155
    )
    foreign_series = seed_foreign_series(
        build_kp_series(800, "Шерлок"), "Шерлок", language="en", country="GB"
    )
    foreign_series.update(
        {
            "poster_path": "https://avatars.mds.yandex.net/kp-sherlock.jpg",
            "backdrop_path": "https://avatars.mds.yandex.net/kp-sherlock-backdrop.jpg",
            "homepage": "https://www.kinopoisk.ru/series/800/",
        }
    )
    kp.series[800] = foreign_series

    r = client.get(
        "/api/series/search",
        params={"source": "kinopoisk", "media_type": "movie", "category": "foreign"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["media_type"] == "movie"
    assert [item["title"] for item in data["results"]] == ["Дюна"]
    assert data["results"][0]["is_russian"] is False

    r = client.get(
        "/api/series/search",
        params={"source": "kinopoisk", "media_type": "series", "category": "foreign", "q": "шерлок"},
    )
    data = r.json()
    assert [item["title"] for item in data["results"]] == ["Шерлок"]
    assert data["results"][0]["media_type"] == "series"

    r = client.get(
        "/api/series/search",
        params={"source": "kinopoisk", "media_type": "movie", "category": "russian", "q": "мастер"},
    )
    data = r.json()
    assert [item["title"] for item in data["results"]] == ["Мастер и Маргарита"]

    detail = client.get(
        "/api/series/700", params={"source": "kinopoisk", "media_type": "movie"}
    ).json()
    assert detail["media_type"] == "movie"
    assert detail["title"] == "Мастер и Маргарита"
    assert detail["runtime"] == 112
    assert detail["homepage"] == "https://www.kinopoisk.ru/film/700/"
    assert detail["seasons"] == []


def test_movie_subscription_with_release_skips_seasons(client, app, fake_providers, fake_qbit):
    fake_tmdb = app.state.fake_tmdb
    fake_tmdb.movies[500] = build_movie(500, "Мастер и Маргарита")
    release = make_release(42, "Мастер и Маргарита (2024) WEB-DL 1080p", seeders=40)
    fake_providers.releases = [release]

    r = subscribe(
        client,
        title="Мастер и Маргарита",
        tmdb_id=500,
        media_type="movie",
        seasons=[1, 2],
        release=release_payload(release),
    )
    assert r.status_code == 201
    body = r.json()
    sub = body["subscription"]
    assert sub["media_type"] == "movie"
    assert sub["seasons"] == []
    assert sub["movie_downloaded"] is True
    assert sub["covered_episodes"] == 0
    assert sub["downloads"][0]["episodes"] == []
    assert len(fake_qbit.add_calls) == 1

    detail = client.get("/api/series/500", params={"media_type": "movie"}).json()
    assert detail["tracked_subscription_id"] == sub["id"]

    # Series with the same TMDB id is a different media type and is not marked tracked.
    assert client.get("/api/series/500", params={"media_type": "series"}).status_code == 404

    stats = client.get("/api/stats").json()
    assert stats["movies_downloaded"] == 1
    assert stats["episodes_downloaded"] == 0

    # Checking a movie that already has a download does not grab a duplicate.
    fake_providers.releases = [make_release(43, "Мастер и Маргарита (2024) WEB-DL 1080p", seeders=50)]
    check = client.post(f"/api/subscriptions/{sub['id']}/check").json()
    assert check["check"]["grabbed"] == []
    assert len(fake_qbit.add_calls) == 1


def test_movie_auto_subscription_grabs_and_respects_quality(
    client, app, fake_providers, fake_qbit
):
    fake_tmdb = app.state.fake_tmdb
    fake_tmdb.movies[501] = build_movie(
        501, "Дюна", original_language="en", origin_country=("US",), runtime=155
    )
    fake_providers.releases = [
        make_release(50, "Дюна (2021) WEB-DL 1080p", seeders=5),
        make_release(51, "Дюна (2021) BDRemux 2160p", seeders=50),
    ]

    r = subscribe(
        client,
        title="Дюна",
        tmdb_id=501,
        media_type="movie",
        quality="1080p",
        seasons=[1],
    )
    assert r.status_code == 201
    sub = r.json()["subscription"]
    assert r.json()["check"]["grabbed"][0]["title"] == "Дюна (2021) WEB-DL 1080p"
    assert sub["seasons"] == []
    assert sub["movie_downloaded"] is True
    assert sub["downloads"][0]["episodes"] == []
    assert fake_providers.scopes[-1] == ("movie", "foreign")

    # Duplicate subscription for the same movie is rejected.
    again = subscribe(client, title="Дюна", tmdb_id=501, media_type="movie")
    assert again.status_code == 409
    assert "фильм" in again.json()["detail"].lower()


def test_movie_manual_release_added_to_existing_keeps_movie_without_seasons(
    client, app, fake_providers, fake_qbit
):
    fake_tmdb = app.state.fake_tmdb
    fake_tmdb.movies[500] = build_movie(500, "Мастер и Маргарита")
    fake_providers.releases = [make_release(60, "Мастер и Маргарита (2024) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мастер и Маргарита", tmdb_id=500, media_type="movie").json()["subscription"]
    assert sub["movie_downloaded"] is True

    # A second manual pick for the same movie adds a new download and still keeps seasons empty,
    # even if the release title accidentally contains a season-like token.
    extra = make_release(61, "Мастер и Маргарита (2024) [S01] WEB-DL 1080p", seeders=30)
    r = subscribe(
        client,
        title="Мастер и Маргарита",
        tmdb_id=500,
        media_type="movie",
        release=release_payload(extra),
    )
    assert r.status_code == 200
    updated = r.json()["subscription"]
    assert updated["seasons"] == []
    assert len(updated["downloads"]) == 2


def test_movie_jellyfin_sync_applies_fields_and_posters_with_image_cache(
    client, app, fake_providers, fake_jellyfin, env
):
    client.put(
        "/api/settings",
        json={"jellyfin_url": "http://jellyfin:8096", "jellyfin_api_key": "jf-key"},
    )
    fake_tmdb = app.state.fake_tmdb
    fake_tmdb.movies[500] = build_movie(500, "Мастер и Маргарита")
    release = make_release(70, "Мастер и Маргарита (2024) WEB-DL 1080p", seeders=30)
    fake_providers.releases = [release]
    created = subscribe(
        client,
        title="Мастер и Маргарита",
        tmdb_id=500,
        media_type="movie",
        release=release_payload(release),
    )
    assert created.status_code == 201
    sub_id = created.json()["subscription"]["id"]

    fake_jellyfin.add_movie(
        "movie-1",
        "Мастер и Маргарита (2024) WEB-DL 1080p",
        "/downloads/Мастер и Маргарита (2024) WEB-DL 1080p",
        ProductionYear=2024,
    )
    # A series with a similar name must not be matched for a movie subscription.
    fake_jellyfin.add_series("series-1", "Мастер и Маргарита", "/downloads/Мастер и Маргарита")

    r = client.post(f"/api/subscriptions/{sub_id}/jellyfin")
    assert r.status_code == 200
    result = r.json()["jellyfin"]
    assert result["ok"] is True
    assert result["found"] == 1
    assert result["items"] == [
        {"id": "movie-1", "name": "Мастер и Маргарита (2024) WEB-DL 1080p"}
    ]
    assert result["poster"] is True
    assert result["backdrop"] is True
    assert fake_jellyfin.season_list_calls == 0
    assert fake_jellyfin.episode_list_calls == 0

    item_id, fields = fake_jellyfin.update_calls[0]
    assert item_id == "movie-1"
    assert fields["Name"] == "Мастер и Маргарита"
    assert fields["ProductionYear"] == 2024
    assert fields["Overview"] == "Описание фильма «Мастер и Маргарита»."
    assert fields["ProviderIds"] == {"Tmdb": "500"}
    assert fields["PremiereDate"].startswith("2024-05-01")
    assert [(c[0], c[1]) for c in fake_jellyfin.image_calls] == [
        ("movie-1", "Primary"),
        ("movie-1", "Backdrop"),
    ]

    # Images are now stored in the on-disk cache under env.images_cache_path.
    cache_files = list(Path(env.images_cache_path).glob("*.bin"))
    assert len(cache_files) == 2

    # Retrying the sync reuses cached images and does not re-download from TMDB.
    client.post(f"/api/subscriptions/{sub_id}/jellyfin")
    assert len(fake_jellyfin.image_downloads) == 2


def test_movie_cleanup_replaces_old_torrent_and_keeps_files(
    client, app, fake_providers, fake_qbit
):
    fake_tmdb = app.state.fake_tmdb
    fake_tmdb.movies[500] = build_movie(500, "Мастер и Маргарита")
    first = make_release(80, "Мастер и Маргарита (2024) WEB-DL 1080p", seeders=30)
    fake_providers.releases = [first]
    sub = subscribe(client, title="Мастер и Маргарита", tmdb_id=500, media_type="movie").json()["subscription"]
    old_hash = sub["downloads"][0]["info_hash"]
    fake_qbit.set_state(old_hash, state="downloading", progress=0.4)

    second = make_release(81, "Мастер и Маргарита (2024) WEB-DL 1080p", seeders=40)
    r = client.post(
        f"/api/subscriptions/{sub['id']}/grab",
        json=release_payload(second),
    )
    assert r.status_code == 200
    assert len(fake_qbit.add_calls) == 2
    assert fake_qbit.delete_calls
    assert fake_qbit.delete_calls[0]["hashes"] == [old_hash.lower()]
    assert fake_qbit.delete_calls[0]["delete_files"] is False


@pytest.mark.asyncio
async def test_image_cache_service_rejects_bad_images(tmp_path):
    cache = ImageCacheService(tmp_path / "images", max_bytes=4)

    async def non_image(url: str):
        return b"jpeg", "text/html"

    with pytest.raises(ImageCacheError) as exc:
        await cache.get("/poster.jpg", size="w342", fetcher=non_image)
    assert "не изображение" in str(exc.value)

    async def too_big(url: str):
        return b"12345", "image/jpeg"

    with pytest.raises(ImageCacheError) as exc:
        await cache.get("/poster.jpg", size="w342", fetcher=too_big)
    assert "слишком большое" in str(exc.value).lower()

    with pytest.raises(ImageCacheError) as exc:
        await cache.get("http://127.0.0.1/secret.jpg", size="w342", fetcher=non_image)
    assert "Недопустимая" in str(exc.value)

    # Failed downloads are not written to the cache.
    assert list((tmp_path / "images").glob("*.bin")) == []
