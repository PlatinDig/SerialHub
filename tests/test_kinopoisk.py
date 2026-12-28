from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from app.kinopoisk import (
    KINOPOISK_BASE,
    KinopoiskClient,
    KinopoiskError,
    _normalize_date,
)


class DummySettings:
    def __init__(self, **values: Any) -> None:
        self.values: dict[str, Any] = {
            "kinopoisk_api_key": "kp-test-key",
            "kinopoisk_base_url": KINOPOISK_BASE,
            **values,
        }

    def effective(self) -> dict[str, Any]:
        return dict(self.values)


def make_client(handler, *, settings_values: dict[str, Any] | None = None, **kwargs: Any):
    requests: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    settings = DummySettings(**(settings_values or {}))
    client = KinopoiskClient(settings, transport=httpx.MockTransport(wrapped), **kwargs)
    return client, requests


def movie_doc(
    doc_id: int,
    name: str,
    *,
    countries: tuple[str, ...] = ("Россия",),
    rating_kp: float | None = 7.5,
    votes_kp: str = "1200",
    year: int = 2023,
    is_series: bool = True,
    type: str = "tv-series",
    status: str = "filming",
    poster: str | None = "https://img/poster.jpg",
) -> dict[str, Any]:
    return {
        "id": doc_id,
        "name": name,
        "alternativeName": f"{name} EN",
        "enName": f"{name} EN",
        "year": year,
        "description": f"Описание {name}",
        "shortDescription": None,
        "poster": {"url": poster, "previewUrl": poster} if poster else None,
        "backdrop": {
            "url": "https://img/backdrop.jpg",
            "previewUrl": "https://img/backdrop.jpg",
        },
        "rating": {"kp": rating_kp, "imdb": 7.0},
        "votes": {"kp": votes_kp, "imdb": 1000},
        "genres": [{"name": "драма"}],
        "countries": [{"name": country} for country in countries],
        "isSeries": is_series,
        "type": type,
        "status": status,
        "releaseYears": [{"start": year, "end": None}],
        "seasonsInfo": [{"number": 1, "episodesCount": 8}],
        "premiere": {"russia": f"{year}-09-01T00:00:00.000Z", "world": None},
        "externalId": {"tmdb": 555, "imdb": "tt123"},
        "seriesLength": 45,
        "totalSeriesLength": 360,
        "networks": {"items": [{"name": "Кинопоиск"}]},
    }


def test_normalize_date_formats():
    assert _normalize_date("2024-03-05T00:00:00.000Z") == "2024-03-05"
    assert _normalize_date("05.03.2024") == "2024-03-05"
    assert _normalize_date("2024") is None
    assert _normalize_date(None) is None
    assert _normalize_date("мусор") is None


async def test_requires_api_key():
    client, requests = make_client(
        lambda request: httpx.Response(200, json={}),
        settings_values={"kinopoisk_api_key": ""},
    )
    assert client.is_configured() is False
    with pytest.raises(KinopoiskError) as exc:
        await client.test_connection()
    assert exc.value.status_code == 503
    assert "Кинопоиск" in exc.value.message
    assert requests == []


async def test_test_connection_uses_token_endpoint():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-KEY"] == "kp-test-key"
        assert request.url.path == "/v1.5/token"
        return httpx.Response(
            200,
            json={
                "requestsLimit": 200,
                "requestsUsed": 42,
                "requestsRemaining": 158,
                "ttl": 3600,
            },
        )

    client, requests = make_client(handler)
    result = await client.test_connection()
    assert result["ok"] is True
    assert "158" in result["message"]
    assert "200" in result["message"]
    assert len(requests) == 1


async def test_custom_base_url_and_override():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"requestsLimit": 10, "requestsRemaining": 9})

    client, _ = make_client(
        handler, settings_values={"kinopoisk_base_url": "https://eu-api.poiskkino.dev/"}
    )
    await client.test_connection()
    assert seen[0].startswith("https://eu-api.poiskkino.dev/v1.5/token")
    assert "10" in (await client.test_connection())["message"]

    override_client, _ = make_client(handler, base_override="https://custom.example/")
    await override_client.test_connection()
    assert seen[-1].startswith("https://custom.example/v1.5/token")


@pytest.mark.parametrize(
    "status, body, expected_status, expected_fragment",
    [
        (401, {"message": "В запросе не указан токен!"}, 401, "отклонил API-ключ"),
        (403, {"message": "Превышен дневной лимит!"}, 403, "Превышен дневной лимит!"),
        (403, None, 403, "ограничил доступ"),
        (404, {"message": "not found"}, 404, "не найден"),
        (429, {"message": "slow down"}, 429, "ограничил частоту"),
        (500, {"message": "boom"}, 502, "boom"),
        (500, None, 502, "500"),
        (400, {"message": "Ошибка валидации полей запроса!"}, 502, "Ошибка валидации"),
    ],
)
async def test_error_mapping(status, body, expected_status, expected_fragment):
    def handler(request: httpx.Request) -> httpx.Response:
        if body is None:
            return httpx.Response(status, content=b"not json")
        return httpx.Response(status, json=body)

    client, _ = make_client(handler)
    with pytest.raises(KinopoiskError) as exc:
        await client.test_connection()
    assert exc.value.status_code == expected_status
    assert expected_fragment in exc.value.message


async def test_invalid_json_success_response():
    client, _ = make_client(
        lambda request: httpx.Response(200, content=b"<html>oops</html>")
    )
    with pytest.raises(KinopoiskError) as exc:
        await client.test_connection()
    assert exc.value.status_code == 502
    assert "некорректный ответ" in exc.value.message


async def test_browse_uses_v15_cursor_pagination():
    pages = {
        None: {
            "docs": [
                movie_doc(1, "Мажор"),
                movie_doc(2, "Фильм", is_series=False, type="movie"),
                movie_doc(3, "Без страны", countries=()),
            ],
            "limit": 20,
            "next": "cur-2",
            "prev": None,
            "hasNext": True,
            "hasPrev": False,
            "total": 25,
        },
        "cur-2": {
            "docs": [movie_doc(4, "Слово пацана")],
            "limit": 20,
            "next": None,
            "prev": "cur-1",
            "hasNext": False,
            "hasPrev": True,
            "total": 25,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1.5/movie"
        assert request.headers["X-API-KEY"] == "kp-test-key"
        params = request.url.params
        assert params.get("type") == "tv-series"
        assert params.get("isSeries") == "true"
        assert params.get("countries.name") == "+Россия"
        assert params.get("sortField") == "votes.kp"
        assert params.get("sortType") == "-1"
        assert params.get("limit") == "20"
        fields = params.get_list("selectFields")
        for field in ("id", "name", "poster", "rating", "votes", "countries", "isSeries"):
            assert field in fields
        cursor = params.get("next")
        if cursor is None:
            assert params.get("withCount") == "true"
        else:
            assert params.get("withCount") is None
        return httpx.Response(200, json=pages[cursor])

    client, requests = make_client(handler)
    data = await client.browse(None, page=1, sort="popular")
    assert data["source"] == "kinopoisk"
    # Non-series docs are filtered out; sparse docs without countries are kept.
    assert [r["kinopoisk_id"] for r in data["results"]] == [1, 3]
    card = data["results"][0]
    assert card["source"] == "kinopoisk"
    assert card["source_id"] == 1
    assert card["tmdb_id"] is None
    assert card["title"] == "Мажор"
    assert card["original_title"] == "Мажор EN"
    assert card["year"] == 2023
    assert card["first_air_date"] == "2023-09-01"
    assert card["poster_path"] == "https://img/poster.jpg"
    assert card["backdrop_path"] == "https://img/backdrop.jpg"
    assert card["vote_average"] == 7.5
    assert card["vote_count"] == 1200
    assert card["origin_country"] == ["RU"]
    assert data["total_pages"] == 2
    assert data["total_results"] == 25
    assert data["filtered_russian"] is False
    assert len(requests) == 1

    data2 = await client.browse(None, page=2, sort="popular")
    assert [r["title"] for r in data2["results"]] == ["Слово пацана"]
    assert data2["total_pages"] == 2
    assert len(requests) == 2

    # Fetched pages are cached: going back and forth makes no extra requests.
    again = await client.browse(None, page=1, sort="popular")
    assert [r["title"] for r in again["results"]] == ["Мажор", "Без страны"]
    await client.browse(None, page=2, sort="popular")
    assert len(requests) == 2

    # Page beyond the end returns empty results without another request.
    beyond = await client.browse(None, page=5, sort="popular")
    assert beyond["results"] == []
    assert len(requests) == 2


async def test_browse_sort_params():
    captured: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "docs": [],
                "limit": 20,
                "next": None,
                "prev": None,
                "hasNext": False,
                "hasPrev": False,
                "total": 0,
            },
        )

    client, _ = make_client(handler)
    await client.browse(None, page=1, sort="new")
    assert captured[-1]["sortField"] == "year"
    assert captured[-1]["sortType"] == "-1"

    client2, _ = make_client(handler)
    await client2.browse(None, page=1, sort="rating")
    assert captured[-1]["sortField"] == "rating.kp"
    assert captured[-1]["sortType"] == "-1"
    assert captured[-1]["rating.kp"] == "5-10"

    # Unknown sort falls back to popular.
    client3, _ = make_client(handler)
    await client3.browse(None, page=1, sort="unknown")
    assert captured[-1]["sortField"] == "votes.kp"


async def test_browse_search_filters_russian_series_and_sorts_locally():
    docs = [
        movie_doc(1, "Мажор", rating_kp=7.1, year=2014),
        movie_doc(2, "Мажор: Фильм", rating_kp=8.5, year=2024),
        movie_doc(3, "Иностранный", rating_kp=9.0, year=2025, countries=("США",)),
        movie_doc(4, "Документальный", rating_kp=9.5, year=2025, is_series=False, type="movie"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1.5/movie/search"
        assert request.url.params.get("query") == "мажор"
        assert request.url.params.get("page") == "2"
        assert request.url.params.get("limit") == "20"
        return httpx.Response(
            200,
            json={"docs": docs, "total": 100, "limit": 20, "page": 2, "pages": 15},
        )

    client, _ = make_client(handler)
    data = await client.browse(" мажор ", page=2, sort="rating")
    assert data["filtered_russian"] is True
    assert data["total_pages"] == 10
    assert [r["title"] for r in data["results"]] == ["Мажор: Фильм", "Мажор"]
    assert all(r["source"] == "kinopoisk" and r["source_id"] == r["kinopoisk_id"] for r in data["results"])


async def test_get_series_builds_seasons_airdates_and_metadata():
    today = date.today()
    past = today - timedelta(days=14)
    future = today + timedelta(days=7)
    movie = movie_doc(777, "Слово пацана", year=2023)

    seasons_page_1 = {
        "docs": [
            {
                "movieId": 777,
                "number": 2,
                "name": "Сезон 2",
                "episodesCount": 2,
                "episodes": [
                    {
                        "number": 1,
                        "name": "Серия 1",
                        "airDate": f"{future.isoformat()}T00:00:00.000Z",
                        "description": "Будущая",
                    },
                    {
                        "number": 2,
                        "name": "Серия 2",
                        "date": past.strftime("%d.%m.%Y"),
                        "description": "Прошлая",
                    },
                ],
                "poster": {"url": "https://img/s2.jpg"},
                "description": "Второй сезон",
                "airDate": future.isoformat(),
            }
        ],
        "limit": 250,
        "next": "season-cur-2",
        "prev": None,
        "hasNext": True,
        "hasPrev": False,
        "total": None,
    }
    seasons_page_2 = {
        "docs": [
            {
                "movieId": 777,
                "number": 1,
                "name": "Сезон 1",
                "episodesCount": 1,
                "episodes": [
                    {
                        "number": 1,
                        "name": "Первая серия",
                        "airDate": (past - timedelta(days=7)).isoformat(),
                        "description": "Начало",
                    }
                ],
                "poster": {"url": "https://img/s1.jpg"},
                "description": "",
                "airDate": (past - timedelta(days=7)).isoformat(),
            }
        ],
        "limit": 250,
        "next": None,
        "prev": "x",
        "hasNext": False,
        "hasPrev": True,
        "total": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.5/movie/777":
            return httpx.Response(200, json=movie)
        if request.url.path == "/v1.5/season":
            params = request.url.params
            assert params.get("movieId") == "777"
            assert params.get("sortField") == "number"
            assert params.get("sortType") == "1"
            assert "episodes" in params.get_list("selectFields")
            if params.get("next") == "season-cur-2":
                return httpx.Response(200, json=seasons_page_2)
            return httpx.Response(200, json=seasons_page_1)
        raise AssertionError(f"unexpected request: {request.url}")

    client, requests = make_client(handler)
    data = await client.get_series(777)
    assert data["kinopoisk_id"] == 777
    assert data["tmdb_id"] is None
    assert data["title"] == "Слово пацана"
    assert data["poster_path"] == "https://img/poster.jpg"
    assert data["status"] == "filming"
    assert data["status_label"] == "Съёмки"
    assert data["in_production"] is True
    assert data["genres"] == ["Драма"]
    assert data["networks"] == ["Кинопоиск"]
    assert data["episode_run_time"] == [45]
    assert data["homepage"] == "https://www.kinopoisk.ru/series/777/"
    assert data["external_tmdb_id"] == 555
    assert data["number_of_seasons"] == 2
    assert data["number_of_episodes"] == 3
    assert [s["season_number"] for s in data["seasons"]] == [1, 2]
    assert data["seasons"][1]["episode_count"] == 2
    assert data["seasons"][1]["poster_path"] == "https://img/s2.jpg"
    season2 = data["seasons"][1]
    assert [ep["air_date"] for ep in season2["episodes"]] == [
        future.isoformat(),
        past.isoformat(),
    ]
    assert data["metadata"]["season_episode_counts"] == {"1": 1, "2": 2}
    assert data["metadata"]["season_episode_airdates"] == {
        "1": [(past - timedelta(days=7)).isoformat()],
        "2": [future.isoformat(), past.isoformat()],
    }
    assert data["next_episode_to_air"] == {
        "season_number": 2,
        "episode_number": 1,
        "name": "Серия 1",
        "air_date": future.isoformat(),
        "overview": "Будущая",
    }
    assert data["last_episode_to_air"] == {
        "season_number": 2,
        "episode_number": 2,
        "name": "Серия 2",
        "air_date": past.isoformat(),
        "overview": "Прошлая",
    }
    assert len(requests) == 3

    # Cached result does not hit the API.
    cached = await client.get_series(777)
    assert cached["title"] == "Слово пацана"
    assert len(requests) == 3

    # refresh_air_info bypasses the cache and returns the monitor payload.
    air = await client.refresh_air_info(777)
    assert len(requests) == 6
    assert air["next_episode_to_air"]["season_number"] == 2
    assert air["next_episode_to_air"]["episode_number"] == 1
    assert air["last_episode_to_air"]["episode_number"] == 2
    assert air["status"] == "filming"
    assert air["status_label"] == "Съёмки"


async def test_get_series_prefers_known_future_date_over_undated_episode():
    today = date.today()
    past = today - timedelta(days=10)
    future = today + timedelta(days=5)
    movie = movie_doc(5401330, "Праздники")

    season4 = {
        "movieId": 5401330,
        "number": 4,
        "name": "Сезон 4",
        "episodesCount": 4,
        "episodes": [
            {"number": 1, "name": "Серия 1", "airDate": past.isoformat()},
            {"number": 2, "name": "Серия 2", "airDate": None},
            {"number": 3, "name": "Серия 3"},
            {"number": 4, "name": "Серия 4", "airDate": future.isoformat()},
        ],
        "airDate": past.isoformat(),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.5/movie/5401330":
            return httpx.Response(200, json=movie)
        assert request.url.path == "/v1.5/season"
        return httpx.Response(
            200,
            json={"docs": [season4], "limit": 250, "next": None, "hasNext": False},
        )

    client, _ = make_client(handler)
    data = await client.get_series(5401330)
    assert data["next_episode_to_air"] == {
        "season_number": 4,
        "episode_number": 4,
        "name": "Серия 4",
        "air_date": future.isoformat(),
        "overview": "",
    }
    assert data["last_episode_to_air"]["season_number"] == 4
    assert data["last_episode_to_air"]["episode_number"] == 1
    assert data["metadata"]["season_episode_airdates"]["4"] == [
        past.isoformat(),
        None,
        None,
        future.isoformat(),
    ]

    air = await client.refresh_air_info(5401330)
    assert air["next_episode_to_air"]["episode_number"] == 4
    assert air["next_episode_to_air"]["air_date"] == future.isoformat()
    assert air["season_episode_airdates"]["4"] == data["metadata"]["season_episode_airdates"]["4"]
    assert [ep["episode_number"] for ep in air["seasons"][0]["episodes"]] == [1, 2, 3, 4]
    assert air["seasons"][0]["episodes"][3]["air_date"] == future.isoformat()


async def test_get_series_uses_undated_episode_only_when_no_future_dates():
    today = date.today()
    past = today - timedelta(days=10)
    movie = movie_doc(5401330, "Праздники")
    season4 = {
        "movieId": 5401330,
        "number": 4,
        "name": "Сезон 4",
        "episodesCount": 3,
        "episodes": [
            {"number": 1, "name": "Серия 1", "airDate": past.isoformat()},
            {"number": 2, "name": "Серия 2", "airDate": None},
            {"number": 3, "name": "Серия 3", "airDate": None},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.5/movie/5401330":
            return httpx.Response(200, json=movie)
        return httpx.Response(200, json={"docs": [season4], "hasNext": False})

    client, _ = make_client(handler)
    data = await client.get_series(5401330)
    assert data["next_episode_to_air"]["episode_number"] == 2
    assert data["next_episode_to_air"]["air_date"] is None


async def test_get_series_falls_back_to_seasons_info_when_season_endpoint_fails():
    movie = movie_doc(888, "Мажор")
    movie["seasonsInfo"] = [
        {"number": 2, "episodesCount": 8},
        {"number": 1, "episodesCount": 17},
        {"number": 0, "episodesCount": 1},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.5/movie/888":
            return httpx.Response(200, json=movie)
        assert request.url.path == "/v1.5/season"
        return httpx.Response(500, json={"message": "internal"})

    client, _ = make_client(handler)
    data = await client.get_series(888)
    assert [s["season_number"] for s in data["seasons"]] == [1, 2]
    assert data["metadata"]["season_episode_counts"] == {"1": 17, "2": 8}
    assert data["metadata"]["season_episode_airdates"] == {"1": [], "2": []}
    assert data["number_of_episodes"] == 25
    assert data["next_episode_to_air"] is None
    assert data["last_episode_to_air"] is None
    assert [s["episode_count"] for s in data["seasons"]] == [17, 8]


async def test_get_series_404():
    client, requests = make_client(
        lambda request: httpx.Response(404, json={"message": "not found"})
    )
    with pytest.raises(KinopoiskError) as exc:
        await client.get_series(1)
    assert exc.value.status_code == 404
    assert len(requests) == 1


async def test_browse_movies_and_categories():
    movie_ru = movie_doc(11, "Мастер и Маргарита", is_series=False, type="movie", year=2024)
    movie_foreign = movie_doc(
        12, "Дюна", is_series=False, type="movie", countries=("США",), year=2021
    )
    movie_foreign["movieLength"] = 155
    series_doc = movie_doc(13, "Сериал")

    captured: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.url.path, dict(request.url.params)))
        return httpx.Response(
            200,
            json={
                "docs": [movie_ru, movie_foreign, series_doc],
                "limit": 20,
                "next": None,
                "prev": None,
                "hasNext": False,
                "hasPrev": False,
                "total": 3,
            },
        )

    client, _ = make_client(handler)

    foreign = await client.browse(None, media_type="movie", category="foreign")
    path, params = captured[-1]
    assert path == "/v1.5/movie"
    assert params["type"] == "movie"
    assert params["isSeries"] == "false"
    assert "countries.name" not in params
    assert foreign["media_type"] == "movie"
    assert foreign["category"] == "foreign"
    assert foreign["filtered_russian"] is True
    assert [item["title"] for item in foreign["results"]] == ["Дюна"]
    card = foreign["results"][0]
    assert card["media_type"] == "movie"
    assert card["is_russian"] is False
    assert card["origin_country"] == []
    assert card["runtime"] == 155

    russian = await client.browse(None, media_type="movie", category="russian")
    path, params = captured[-1]
    assert path == "/v1.5/movie"
    assert params["type"] == "movie"
    assert params["countries.name"] == "+Россия"
    assert russian["filtered_russian"] is False
    assert [item["title"] for item in russian["results"]] == ["Мастер и Маргарита"]
    assert russian["results"][0]["is_russian"] is True
    assert russian["results"][0]["origin_country"] == ["RU"]

    # Search filters by media type and category on the client side.
    found = await client.browse("дюна", media_type="movie", category="foreign")
    assert captured[-1][0] == "/v1.5/movie/search"
    assert captured[-1][1]["query"] == "дюна"
    assert found["media_type"] == "movie"
    assert found["category"] == "foreign"
    assert [item["title"] for item in found["results"]] == ["Дюна"]
    assert found["results"][0]["media_type"] == "movie"


async def test_get_series_movie_builds_card_without_seasons():
    doc = movie_doc(
        900,
        "Дюна",
        is_series=False,
        type="movie",
        countries=("США",),
        status="released",
        year=2021,
    )
    doc["movieLength"] = 155
    doc["genre"] = None
    doc["premiere"] = {"russia": "2021-09-16T00:00:00.000Z", "world": None}

    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        assert request.url.path == "/v1.5/movie/900"
        return httpx.Response(200, json=doc)

    client, _ = make_client(handler)
    data = await client.get_series(900, media_type="movie")
    assert requested == ["/v1.5/movie/900"]
    assert data["media_type"] == "movie"
    assert data["title"] == "Дюна"
    assert data["source"] == "kinopoisk"
    assert data["kinopoisk_id"] == 900
    assert data["runtime"] == 155
    assert data["release_date"] == "2021-09-16"
    assert data["first_air_date"] == "2021-09-16"
    assert data["seasons"] == []
    assert data["number_of_seasons"] == 0
    assert data["number_of_episodes"] == 0
    assert data["next_episode_to_air"] is None
    assert data["last_episode_to_air"] is None
    assert data["homepage"] == "https://www.kinopoisk.ru/film/900/"
    assert data["is_russian"] is False
    assert data["metadata"]["season_episode_counts"] == {}
    assert data["metadata"]["runtime"] == 155


async def test_get_series_movie_404_message():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "not found"})

    client, requests = make_client(handler)
    with pytest.raises(KinopoiskError) as exc:
        await client.get_series(901, media_type="movie")
    assert exc.value.status_code == 404
    assert exc.value.message == "Фильм не найден в Кинопоиске."
    assert len(requests) == 1


# ---------------------------------------------------------------------------
# Kinopoisk API Unofficial (kinopoiskapiunofficial.tech)
# ---------------------------------------------------------------------------

UNOFFICIAL_BASE = "https://kinopoiskapiunofficial.tech"


def make_unofficial_client(handler, **kwargs: Any):
    return make_client(
        handler,
        settings_values={"kinopoisk_api": "kinopoiskapiunofficial"},
        **kwargs,
    )


async def test_unofficial_connection_quota_and_endpoint_detection():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["X-API-KEY"] == "kp-test-key"
        assert request.url.path == "/api/v1/api_keys/kp-test-key"
        return httpx.Response(
            200,
            json={
                "accountType": "FREE",
                "dailyQuota": {"value": 500, "used": 12},
                "totalQuota": {"value": 1000, "used": 20},
            },
        )

    client, _ = make_unofficial_client(handler)
    # Even with the default poiskkino URL stored, the explicit variant wins.
    result = await client.test_connection()
    assert result["ok"] is True
    assert result["sample"] == 488
    assert "488" in result["message"] and "500" in result["message"]
    assert "FREE" in result["message"]
    assert str(seen[0].url).startswith(f"{UNOFFICIAL_BASE}/api/v1/api_keys/")

    # The hostname in the base URL enables the unofficial API automatically.
    detected, detected_requests = make_client(
        handler,
        settings_values={"kinopoisk_base_url": "https://kinopoiskapiunofficial.tech/"},
    )
    result = await detected.test_connection()
    assert result["ok"] is True
    assert detected_requests[0].url.host == "kinopoiskapiunofficial.tech"


@pytest.mark.parametrize(
    "status, body, expected_status, expected_fragment",
    [
        (401, {"message": "Пустой или неправильный токен"}, 401, "отклонил API-ключ"),
        (402, {"message": "Превышен дневной лимит"}, 403, "Превышен дневной лимит"),
        (402, None, 403, "превышен лимит запросов"),
        (403, {"message": "Пользователь неактивен"}, 403, "Пользователь неактивен"),
        (404, {"message": "not found"}, 404, "API-ключ Кинопоиска не найден"),
        (429, {"message": "slow down"}, 429, "ограничил частоту"),
        (500, {"message": "boom"}, 502, "boom"),
        (500, None, 502, "500"),
    ],
)
async def test_unofficial_error_mapping(status, body, expected_status, expected_fragment):
    def handler(request: httpx.Request) -> httpx.Response:
        if body is None:
            return httpx.Response(status, content=b"not json")
        return httpx.Response(status, json=body)

    client, _ = make_unofficial_client(handler)
    with pytest.raises(KinopoiskError) as exc:
        await client.test_connection()
    assert exc.value.status_code == expected_status
    assert expected_fragment in exc.value.message
    if status == 401:
        assert "kinopoiskapiunofficial.tech" in exc.value.message


async def test_unofficial_browse_series_movie_categories_and_search():
    captured: list[tuple[str, dict[str, str]]] = []
    items = [
        {
            "kinopoiskId": 100,
            "nameRu": "Мажор",
            "nameEn": "Major",
            "nameOriginal": "Мажор",
            "type": "TV_SERIES",
            "year": 2014,
            "ratingKinopoisk": 7.4,
            "ratingKinopoiskVoteCount": 5000,
            "countries": [{"country": "Россия"}],
            "genres": [{"genre": "драма"}],
            "posterUrl": "https://kinopoiskapiunofficial.tech/images/posters/kp/100.jpg",
            "posterUrlPreview": "https://kinopoiskapiunofficial.tech/images/posters/kp_small/100.jpg",
        },
        {
            "kinopoiskId": 101,
            "nameRu": "Иностранный сериал",
            "nameEn": "Foreign Show",
            "nameOriginal": "Foreign Show",
            "type": "TV_SERIES",
            "year": 2024,
            "ratingKinopoisk": 8.6,
            "countries": [{"country": "США"}],
            "genres": [{"genre": "драма"}],
            "posterUrl": "https://kinopoiskapiunofficial.tech/images/posters/kp/101.jpg",
        },
        {
            "kinopoiskId": 102,
            "nameRu": "Не сериал",
            "nameEn": "Film",
            "nameOriginal": "Film",
            "type": "FILM",
            "year": 2020,
            "countries": [{"country": "Россия"}],
            "genres": [{"genre": "комедия"}],
            "posterUrl": "https://kinopoiskapiunofficial.tech/images/posters/kp/102.jpg",
        },
        {
            "kinopoiskId": 103,
            "nameRu": "Дюна",
            "nameEn": "Dune",
            "nameOriginal": "Dune",
            "type": "FILM",
            "year": 2021,
            "ratingKinopoisk": 8.0,
            "countries": [{"country": "США"}],
            "genres": [{"genre": "фантастика"}],
            "posterUrl": "https://kinopoiskapiunofficial.tech/images/posters/kp/103.jpg",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v2.2/films"
        assert request.headers["X-API-KEY"] == "kp-test-key"
        captured.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"items": items, "total": 450, "totalPages": 23})

    client, requests = make_unofficial_client(handler)

    russian = await client.browse(None, page=1, sort="popular", media_type="series", category="russian")
    params = captured[-1][1]
    assert params["page"] == "1"
    assert params["type"] == "TV_SERIES"
    assert params["order"] == "NUM_VOTE"
    assert params["countries"] == "34"
    assert [r["title"] for r in russian["results"]] == ["Мажор"]
    card = russian["results"][0]
    assert card["source"] == "kinopoisk"
    assert card["source_id"] == card["kinopoisk_id"] == 100
    assert card["media_type"] == "series"
    assert card["title"] == "Мажор"
    assert card["original_title"] == "Мажор"
    assert card["year"] == 2014
    assert card["is_russian"] is True
    assert card["origin_country"] == ["RU"]
    assert card["poster_path"] == "https://kinopoiskapiunofficial.tech/images/posters/kp/100.jpg"
    assert card["vote_average"] == 7.4
    assert card["vote_count"] == 5000
    assert russian["filtered_russian"] is False
    # The unofficial API is limited to 400 films (20 pages).
    assert russian["total_pages"] == 20
    assert russian["total_results"] == 450

    foreign = await client.browse(None, page=2, sort="new", media_type="series", category="foreign")
    params = captured[-1][1]
    assert params["page"] == "2"
    assert params["order"] == "YEAR"
    assert "countries" not in params
    assert [r["title"] for r in foreign["results"]] == ["Иностранный сериал"]
    assert foreign["results"][0]["is_russian"] is False
    assert foreign["results"][0]["origin_country"] == []
    assert foreign["filtered_russian"] is True

    movie = await client.browse(None, page=1, sort="rating", media_type="movie", category="all")
    params = captured[-1][1]
    assert params["type"] == "FILM"
    assert params["order"] == "RATING"
    assert "countries" not in params
    assert [r["title"] for r in movie["results"]] == ["Не сериал", "Дюна"]
    assert all(r["media_type"] == "movie" for r in movie["results"])
    assert movie["filtered_russian"] is True

    found = await client.browse(" мажор ", page=1, sort="rating", media_type="series", category="russian")
    params = captured[-1][1]
    assert params["keyword"] == "мажор"
    assert params["type"] == "TV_SERIES"
    assert [r["title"] for r in found["results"]] == ["Мажор"]
    assert found["filtered_russian"] is True
    assert len(requests) == 4


async def test_unofficial_get_series_and_refresh_air_info():
    today = date.today()
    past = today - timedelta(days=10)
    future = today + timedelta(days=5)

    film = {
        "kinopoiskId": 777,
        "nameRu": "Слово пацана",
        "nameEn": "The Boy's Word",
        "nameOriginal": "Слово пацана. Кровь на асфальте",
        "type": "TV_SERIES",
        "year": None,
        "startYear": 2023,
        "endYear": 2023,
        "filmLength": None,
        "ratingKinopoisk": 8.1,
        "ratingKinopoiskVoteCount": 12345,
        "ratingImdb": 7.9,
        "imdbId": "tt1234567",
        "posterUrl": "https://kinopoiskapiunofficial.tech/images/posters/kp/777.jpg",
        "posterUrlPreview": "https://kinopoiskapiunofficial.tech/images/posters/kp_small/777.jpg",
        "coverUrl": "https://avatars.mds.yandex.net/get-ott/777/orig",
        "countries": [{"country": "Россия"}],
        "genres": [{"genre": "драма"}],
        "productionStatus": "COMPLETED",
        "completed": True,
        "webUrl": "https://www.kinopoisk.ru/series/777/",
    }
    seasons = {
        "items": [
            {
                "number": 2,
                "episodes": [
                    {
                        "seasonNumber": 2,
                        "episodeNumber": 1,
                        "nameRu": "Серия 1",
                        "nameEn": "Episode 1",
                        "synopsis": "Будущая",
                        "releaseDate": future.isoformat(),
                    }
                ],
            },
            {
                "number": 1,
                "episodes": [
                    {
                        "seasonNumber": 1,
                        "episodeNumber": 1,
                        "nameRu": "Первая серия",
                        "nameEn": None,
                        "synopsis": "Начало",
                        "releaseDate": past.isoformat(),
                    },
                    {
                        "seasonNumber": 1,
                        "episodeNumber": 2,
                        "nameRu": None,
                        "nameEn": "Episode 2",
                        "synopsis": None,
                        "releaseDate": None,
                    },
                ],
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2.2/films/777":
            return httpx.Response(200, json=film)
        if request.url.path == "/api/v2.2/films/777/seasons":
            return httpx.Response(200, json=seasons)
        raise AssertionError(f"unexpected request: {request.url}")

    client, requests = make_unofficial_client(handler)
    data = await client.get_series(777)
    assert data["source"] == "kinopoisk"
    assert data["kinopoisk_id"] == 777
    assert data["tmdb_id"] is None
    assert data["title"] == "Слово пацана"
    assert data["original_title"] == "Слово пацана. Кровь на асфальте"
    assert data["year"] == 2023
    assert data["first_air_date"] == past.isoformat()
    assert data["release_date"] == past.isoformat()
    assert data["status"] == "completed"
    assert data["status_label"] == "Завершён"
    assert data["in_production"] is False
    assert data["genres"] == ["Драма"]
    assert data["vote_average"] == 8.1
    assert data["vote_count"] == 12345
    assert data["poster_path"] == "https://kinopoiskapiunofficial.tech/images/posters/kp/777.jpg"
    assert data["backdrop_path"] == "https://avatars.mds.yandex.net/get-ott/777/orig"
    assert data["homepage"] == "https://www.kinopoisk.ru/series/777/"
    assert data["number_of_seasons"] == 2
    assert data["number_of_episodes"] == 3
    assert [s["season_number"] for s in data["seasons"]] == [1, 2]
    assert data["seasons"][0]["episode_count"] == 2
    assert [ep["episode_number"] for ep in data["seasons"][0]["episodes"]] == [1, 2]
    assert data["seasons"][0]["episodes"][1]["name"] == "Episode 2"
    assert data["metadata"]["season_episode_counts"] == {"1": 2, "2": 1}
    assert [ep["air_date"] for ep in data["seasons"][0]["episodes"]] == [past.isoformat(), None]
    assert [ep["air_date"] for ep in data["seasons"][1]["episodes"]] == [future.isoformat()]
    assert data["next_episode_to_air"]["season_number"] == 2
    assert data["next_episode_to_air"]["episode_number"] == 1
    assert data["last_episode_to_air"]["season_number"] == 1
    assert data["last_episode_to_air"]["episode_number"] == 1
    assert len(requests) == 2

    # Cached card does not hit the API.
    cached = await client.get_series(777)
    assert cached["title"] == "Слово пацана"
    assert len(requests) == 2

    air = await client.refresh_air_info(777)
    assert len(requests) == 4
    assert air["next_episode_to_air"]["air_date"] == future.isoformat()
    assert air["season_episode_counts"] == {"1": 2, "2": 1}
    assert air["status"] == "completed"


async def test_unofficial_movie_card_and_404_messages():
    film = {
        "kinopoiskId": 900,
        "nameRu": "Дюна",
        "nameEn": "Dune",
        "nameOriginal": "Dune",
        "type": "FILM",
        "year": 2021,
        "filmLength": 155,
        "ratingKinopoisk": 8.0,
        "ratingKinopoiskVoteCount": 90000,
        "posterUrl": "https://kinopoiskapiunofficial.tech/images/posters/kp/900.jpg",
        "coverUrl": "https://avatars.mds.yandex.net/get-ott/900/orig",
        "countries": [{"country": "США"}],
        "genres": [{"genre": "фантастика"}],
        "productionStatus": "COMPLETED",
        "completed": True,
    }
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/api/v2.2/films/900":
            return httpx.Response(200, json=film)
        if request.url.path == "/api/v2.2/films/901":
            return httpx.Response(404, json={"message": "not found"})
        raise AssertionError(f"unexpected request: {request.url}")

    client, _ = make_unofficial_client(handler)
    data = await client.get_series(900, media_type="movie")
    assert requested == ["/api/v2.2/films/900"]
    assert data["media_type"] == "movie"
    assert data["title"] == "Дюна"
    assert data["runtime"] == 155
    assert data["seasons"] == []
    assert data["number_of_seasons"] == 0
    assert data["number_of_episodes"] == 0
    assert data["is_russian"] is False
    assert data["homepage"] == "https://www.kinopoisk.ru/film/900/"
    assert data["metadata"]["runtime"] == 155
    assert data["metadata"]["season_episode_counts"] == {}
    assert data["status"] == "completed"
    assert data["status_label"] == "Завершён"

    with pytest.raises(KinopoiskError) as exc:
        await client.get_series(901, media_type="movie")
    assert exc.value.status_code == 404
    assert exc.value.message == "Фильм не найден в Кинопоиске."

    with pytest.raises(KinopoiskError) as exc:
        await client.get_series(901, media_type="series")
    assert exc.value.status_code == 404
    assert exc.value.message == "Сериал не найден в Кинопоиске."


async def test_unofficial_seasons_failure_keeps_card():
    film = {
        "kinopoiskId": 888,
        "nameRu": "Мажор",
        "nameEn": "Major",
        "nameOriginal": "Мажор",
        "type": "TV_SERIES",
        "startYear": 2014,
        "ratingKinopoisk": 7.4,
        "countries": [{"country": "Россия"}],
        "genres": [{"genre": "драма"}],
        "productionStatus": "COMPLETED",
        "completed": True,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2.2/films/888":
            return httpx.Response(200, json=film)
        assert request.url.path == "/api/v2.2/films/888/seasons"
        return httpx.Response(500, json={"message": "internal"})

    client, _ = make_unofficial_client(handler)
    data = await client.get_series(888)
    assert data["title"] == "Мажор"
    assert data["seasons"] == []
    assert data["number_of_seasons"] == 0
    assert data["number_of_episodes"] == 0
    assert data["next_episode_to_air"] is None
