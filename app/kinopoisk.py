from __future__ import annotations

import logging
import re
import time
from datetime import date
from typing import Any

import httpx

from .localization import compact_seasons, localize_genres
from .schedule import pick_next_episode
from .settings import SettingsService

logger = logging.getLogger("serialhub.kinopoisk")

KINOPOISK_BASE = "https://api.poiskkino.dev"
KINOPOISK_PAGE_SIZE = 20
# Demo/free tokens can only paginate through the first 10 pages.
KINOPOISK_MAX_PAGES = 10
# Number of catalog queries whose cursor chains + pages are kept in memory.
_CURSOR_CHAINS_LIMIT = 4

STATUS_LABELS = {
    "announced": "Анонсирован",
    "filming": "Съёмки",
    "completed": "Завершён",
    "post-production": "Постпродакшн",
    "pre-production": "Предпродакшн",
}

SORT_MAP = {
    "popular": {"sortField": "votes.kp", "sortType": "-1"},
    "new": {"sortField": "year", "sortType": "-1"},
    "rating": {"sortField": "rating.kp", "sortType": "-1", "rating.kp": "5-10"},
}

_IN_PRODUCTION_STATUSES = {"announced", "filming", "post-production", "pre-production"}

_MOVIE_FIELDS = [
    "id",
    "name",
    "alternativeName",
    "enName",
    "year",
    "description",
    "shortDescription",
    "poster",
    "backdrop",
    "rating",
    "votes",
    "genres",
    "countries",
    "isSeries",
    "type",
    "status",
    "releaseYears",
    "seasonsInfo",
    "premiere",
    "externalId",
    "seriesLength",
    "totalSeriesLength",
    "movieLength",
    "networks",
]

MEDIA_TYPES = ("series", "movie")
CATEGORIES = ("russian", "foreign", "all")

_SEASON_FIELDS = [
    "movieId",
    "number",
    "name",
    "enName",
    "episodesCount",
    "episodes",
    "poster",
    "description",
    "airDate",
    "duration",
]


class KinopoiskError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return 0


def _normalize_date(value: Any) -> str | None:
    """Bring Kinopoisk date strings (ISO or dd.mm.yyyy) to YYYY-MM-DD."""
    if not value:
        return None
    text = str(value).strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if match:
        return match.group(1)
    match = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})", text)
    if match:
        return f"{match.group(3)}-{match.group(2)}-{match.group(1)}"
    return None


def _image_url(image: Any, *, preview: bool = False) -> str | None:
    if not isinstance(image, dict):
        return None
    if preview:
        return image.get("previewUrl") or image.get("url")
    return image.get("url") or image.get("previewUrl")


def _country_names(item: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for country in item.get("countries") or []:
        if isinstance(country, dict) and country.get("name"):
            names.append(str(country["name"]))
    return names


def _is_russian(item: dict[str, Any]) -> bool:
    names = _country_names(item)
    if not names:
        # The field may be omitted in a sparse response — do not discard blindly.
        return True
    return "Россия" in names


def _is_series_item(item: dict[str, Any]) -> bool:
    if item.get("isSeries") is True:
        return True
    return item.get("type") in {"tv-series", "animated-series"}


def _matches_media_type(item: dict[str, Any], media_type: str) -> bool:
    if media_type == "movie":
        return not _is_series_item(item)
    return _is_series_item(item)


def _matches_category(item: dict[str, Any], category: str) -> bool:
    if category == "russian":
        return _is_russian(item)
    if category == "foreign":
        return not _is_russian(item)
    return True


def _year_from(item: dict[str, Any]) -> int | None:
    year = item.get("year")
    if year is not None:
        try:
            return int(year)
        except (TypeError, ValueError):
            pass
    starts: list[int] = []
    for span in item.get("releaseYears") or []:
        if isinstance(span, dict) and span.get("start") is not None:
            try:
                starts.append(int(span["start"]))
            except (TypeError, ValueError):
                continue
    return min(starts) if starts else None


def _premiere_date(item: dict[str, Any]) -> str | None:
    premiere = item.get("premiere")
    if not isinstance(premiere, dict):
        return None
    for key in ("russia", "world", "digital"):
        value = _normalize_date(premiere.get(key))
        if value:
            return value
    return None


def _capitalize(name: str) -> str:
    return name[:1].upper() + name[1:] if name else name


def _card(item: dict[str, Any], media_type: str = "series") -> dict[str, Any]:
    rating = item.get("rating") or {}
    votes = item.get("votes") or {}
    vote_average = _to_float(rating.get("kp")) if isinstance(rating, dict) else None
    vote_count = _to_int(votes.get("kp")) if isinstance(votes, dict) else 0
    russian = _is_russian(item)
    premiere = _premiere_date(item)
    card: dict[str, Any] = {
        "source": "kinopoisk",
        "source_id": item.get("id"),
        "kinopoisk_id": item.get("id"),
        "tmdb_id": None,
        "media_type": media_type,
        "title": item.get("name")
        or item.get("alternativeName")
        or item.get("enName")
        or "Без названия",
        "original_title": item.get("alternativeName") or item.get("enName"),
        "year": _year_from(item),
        "first_air_date": premiere,
        "release_date": premiere,
        "overview": item.get("description") or item.get("shortDescription") or "",
        "poster_path": _image_url(item.get("poster")),
        "backdrop_path": _image_url(item.get("backdrop")),
        "vote_average": round(vote_average, 1) if vote_average is not None else 0.0,
        "vote_count": vote_count,
        "popularity": float(vote_count),
        "original_language": "ru" if russian else None,
        "origin_country": ["RU"] if russian else [],
        "is_russian": russian,
    }
    if media_type == "movie":
        runtime = _to_int(item.get("movieLength"))
        if runtime > 0:
            card["runtime"] = runtime
    return card


class KinopoiskClient:
    """Client for the unofficial Kinopoisk API (kinopoisk.dev / poiskkino.dev).

    Exposes the same high-level interface as ``TMDBClient`` so the catalog,
    subscription creation and monitor can use either metadata provider.
    """

    def __init__(
        self,
        settings: SettingsService,
        timeout: float = 20.0,
        key_override: str | None = None,
        base_override: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.timeout = timeout
        self.key_override = key_override
        self.base_override = base_override
        self.transport = transport
        self._series_cache: dict[int, tuple[float, dict[str, Any]]] = {}
        # Catalog pages are cursor-based in API v1.5, so we keep the cursor
        # chain and fetched pages for the last few queries in memory.
        self._movie_chains: dict[str, dict[str, Any]] = {}

    def _api_key(self) -> str:
        if self.key_override is not None:
            return str(self.key_override).strip()
        return str(self.settings.effective().get("kinopoisk_api_key") or "").strip()

    def _base_url(self) -> str:
        if self.base_override is not None and str(self.base_override).strip():
            return str(self.base_override).strip().rstrip("/")
        configured = str(self.settings.effective().get("kinopoisk_base_url") or "").strip()
        return (configured or KINOPOISK_BASE).rstrip("/")

    def is_configured(self) -> bool:
        return bool(self._api_key())

    async def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        not_found_message: str = "Сериал не найден в Кинопоиске.",
    ) -> dict[str, Any]:
        key = self._api_key()
        if not key:
            raise KinopoiskError(
                "Кинопоиск API-ключ не настроен. Добавьте ключ в разделе «Настройки».",
                503,
            )
        headers = {"X-API-KEY": key, "Accept": "application/json"}
        owns = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout, transport=self.transport)
        try:
            response = await http.get(
                f"{self._base_url()}{path}", params=params or {}, headers=headers
            )
        except httpx.TimeoutException as exc:
            raise KinopoiskError("Кинопоиск не ответил вовремя. Попробуйте ещё раз.") from exc
        except httpx.HTTPError as exc:
            raise KinopoiskError(
                f"Не удалось подключиться к Кинопоиску ({exc.__class__.__name__})."
            ) from exc
        finally:
            if owns:
                await http.aclose()

        detail = ""
        payload: Any = None
        try:
            payload = response.json()
            if isinstance(payload, dict):
                detail = str(payload.get("message") or "").strip()
        except ValueError:
            detail = ""

        if response.status_code == 401:
            raise KinopoiskError(
                "Кинопоиск отклонил API-ключ. Проверьте токен в личном кабинете poiskkino.dev.",
                401,
            )
        if response.status_code == 403:
            if detail:
                raise KinopoiskError(f"Кинопоиск ограничил доступ: {detail}", 403)
            raise KinopoiskError(
                "Кинопоиск ограничил доступ: проверьте тариф или лимит запросов.", 403
            )
        if response.status_code == 404:
            raise KinopoiskError(not_found_message, 404)
        if response.status_code == 429:
            raise KinopoiskError(
                "Кинопоиск временно ограничил частоту запросов. Повторите через минуту.", 429
            )
        if response.status_code >= 400:
            message = detail or f"Кинопоиск ответил ошибкой {response.status_code}."
            if detail:
                message = f"Кинопоиск: {detail}"
            raise KinopoiskError(message, 502)
        if response.status_code >= 200 and payload is None:
            raise KinopoiskError("Кинопоиск вернул некорректный ответ.")
        if not isinstance(payload, dict):
            raise KinopoiskError("Кинопоиск вернул некорректный ответ.")
        return payload

    async def test_connection(self) -> dict[str, Any]:
        # /v1.5/token does not consume the daily request quota.
        data = await self._get("/v1.5/token")
        remaining = data.get("requestsRemaining")
        limit = data.get("requestsLimit")
        if remaining is not None and limit is not None:
            message = (
                "Кинопоиск доступен, ключ рабочий. "
                f"Осталось запросов на сегодня: {_to_int(remaining)} из {_to_int(limit)}"
            )
        else:
            message = "Кинопоиск доступен, ключ рабочий"
        return {"ok": True, "message": message, "sample": remaining}

    async def _movie_page(
        self,
        params: dict[str, Any],
        page: int,
        chain_key: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        chain = self._movie_chains.get(chain_key)
        if chain is None:
            chain = {"next_cursor": None, "pages": {}, "exhausted": False, "total": None}
            self._movie_chains[chain_key] = chain
            while len(self._movie_chains) > _CURSOR_CHAINS_LIMIT:
                self._movie_chains.pop(next(iter(self._movie_chains)))
        while page not in chain["pages"]:
            if chain["exhausted"] or len(chain["pages"]) >= KINOPOISK_MAX_PAGES:
                return None, chain
            request_params = dict(params)
            if chain["next_cursor"]:
                request_params["next"] = chain["next_cursor"]
            if not chain["pages"]:
                request_params["withCount"] = "true"
            data = await self._get("/v1.5/movie", request_params)
            number = len(chain["pages"]) + 1
            chain["pages"][number] = data
            if chain["total"] is None and data.get("total") is not None:
                chain["total"] = _to_int(data.get("total"))
            next_cursor = data.get("next")
            if data.get("hasNext") and next_cursor:
                chain["next_cursor"] = str(next_cursor)
            else:
                chain["exhausted"] = True
        return chain["pages"][page], chain

    @staticmethod
    def _total_pages(chain: dict[str, Any], data: dict[str, Any], page: int) -> int:
        total = chain.get("total")
        if total:
            pages = (int(total) + KINOPOISK_PAGE_SIZE - 1) // KINOPOISK_PAGE_SIZE
        elif data.get("hasNext"):
            pages = page + 1
        else:
            pages = page
        return max(1, min(pages, KINOPOISK_MAX_PAGES))

    async def browse(
        self,
        query: str | None,
        page: int = 1,
        sort: str = "popular",
        media_type: str = "series",
        category: str = "russian",
    ) -> dict[str, Any]:
        page = max(1, min(int(page), KINOPOISK_MAX_PAGES))
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        category = category if category in CATEGORIES else "russian"
        sort = sort if sort in SORT_MAP else "popular"
        if query and query.strip():
            data = await self._get(
                "/v1.5/movie/search",
                {"query": query.strip(), "page": page, "limit": KINOPOISK_PAGE_SIZE},
            )
            raw = [
                item
                for item in (data.get("docs") or [])
                if isinstance(item, dict)
                and _matches_media_type(item, media_type)
                and _matches_category(item, category)
            ]
            if sort == "new":
                raw.sort(key=lambda item: _year_from(item) or 0, reverse=True)
            elif sort == "rating":
                raw.sort(
                    key=lambda item: _to_float((item.get("rating") or {}).get("kp")) or 0.0,
                    reverse=True,
                )
            results = [_card(item, media_type) for item in raw]
            total_pages = min(max(1, _to_int(data.get("pages")) or 1), KINOPOISK_MAX_PAGES)
            total_results = len(results)
            filtered = category == "russian"
        else:
            params: dict[str, Any] = {
                "limit": KINOPOISK_PAGE_SIZE,
                "selectFields": list(_MOVIE_FIELDS),
            }
            if media_type == "movie":
                params["type"] = "movie"
                params["isSeries"] = "false"
            else:
                params["type"] = "tv-series"
                params["isSeries"] = "true"
            if category == "russian":
                params["countries.name"] = "+Россия"
            params.update(SORT_MAP[sort])
            chain_key = f"browse:{media_type}:{category}:{sort}"
            data, chain = await self._movie_page(params, page, chain_key)
            if data is None:
                return {
                    "source": "kinopoisk",
                    "results": [],
                    "page": page,
                    "total_pages": page,
                    "total_results": 0,
                    "filtered_russian": category != "russian",
                    "sort": sort,
                    "media_type": media_type,
                    "category": category,
                }
            raw = [
                item
                for item in (data.get("docs") or [])
                if isinstance(item, dict)
                and _matches_media_type(item, media_type)
                and _matches_category(item, category)
            ]
            results = [_card(item, media_type) for item in raw]
            total_pages = self._total_pages(chain, data, page)
            total_results = chain.get("total") or len(results)
            filtered = category != "russian"
        return {
            "source": "kinopoisk",
            "results": results,
            "page": page,
            "total_pages": total_pages,
            "total_results": total_results,
            "filtered_russian": filtered,
            "sort": sort,
            "media_type": media_type,
            "category": category,
        }

    async def _fetch_seasons(self, kp_id: int, http: httpx.AsyncClient) -> list[dict[str, Any]]:
        docs: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(KINOPOISK_MAX_PAGES):
            params: dict[str, Any] = {
                "movieId": str(int(kp_id)),
                "limit": 250,
                "sortField": "number",
                "sortType": "1",
                "selectFields": list(_SEASON_FIELDS),
            }
            if cursor:
                params["next"] = cursor
            try:
                payload = await self._get("/v1.5/season", params, client=http)
            except KinopoiskError as exc:
                logger.warning("Kinopoisk seasons for %s failed: %s", kp_id, exc.message)
                break
            docs.extend(doc for doc in (payload.get("docs") or []) if isinstance(doc, dict))
            next_cursor = payload.get("next")
            if not payload.get("hasNext") or not next_cursor:
                break
            cursor = str(next_cursor)
        return docs

    @staticmethod
    def _episode_from_kp(season_number: int, ep: dict[str, Any]) -> dict[str, Any]:
        air_date = _normalize_date(ep.get("airDate") or ep.get("date"))
        return {
            "season_number": season_number,
            "episode_number": _to_int(ep.get("number")),
            "name": ep.get("name") or ep.get("enName") or "",
            "air_date": air_date,
            "overview": ep.get("description") or ep.get("enDescription") or "",
        }

    async def get_series(
        self,
        kp_id: int,
        *,
        use_cache: bool = True,
        media_type: str = "series",
    ) -> dict[str, Any]:
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        cache_key = (media_type, int(kp_id))
        if use_cache and cache_key in self._series_cache:
            cached_at, cached = self._series_cache[cache_key]
            if time.monotonic() - cached_at < 600:
                return cached
        not_found = (
            "Фильм не найден в Кинопоиске."
            if media_type == "movie"
            else "Сериал не найден в Кинопоиске."
        )
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as http:
            data = await self._get(
                f"/v1.5/movie/{int(kp_id)}",
                client=http,
                not_found_message=not_found,
            )
            season_docs: list[dict[str, Any]] = []
            if media_type == "series":
                season_docs = await self._fetch_seasons(int(kp_id), http)

        genres = localize_genres(
            _capitalize(str(genre.get("name")))
            for genre in (data.get("genres") or [])
            if isinstance(genre, dict) and genre.get("name")
        )
        networks_raw = data.get("networks") or {}
        if isinstance(networks_raw, dict):
            network_items = networks_raw.get("items") or []
        elif isinstance(networks_raw, list):
            network_items = networks_raw
        else:
            network_items = []
        networks = [
            str(item.get("name"))
            for item in network_items
            if isinstance(item, dict) and item.get("name")
        ]
        status = str(data.get("status") or "")
        external_tmdb_id = (
            (data.get("externalId") or {}).get("tmdb")
            if isinstance(data.get("externalId"), dict)
            else None
        )

        if media_type == "movie":
            runtime = _to_int(data.get("movieLength")) or None
            premiere = _premiere_date(data)
            base = _card(data, "movie")
            base.update(
                {
                    "overview": data.get("description") or data.get("shortDescription") or "",
                    "first_air_date": premiere,
                    "release_date": premiere,
                    "status": status,
                    "status_label": STATUS_LABELS.get(status, status or "—"),
                    "in_production": False,
                    "number_of_seasons": 0,
                    "number_of_episodes": 0,
                    "genres": genres,
                    "networks": networks,
                    "episode_run_time": [runtime] if runtime else [],
                    "runtime": runtime,
                    "seasons": [],
                    "next_episode_to_air": None,
                    "last_episode_to_air": None,
                    "homepage": f"https://www.kinopoisk.ru/film/{int(kp_id)}/",
                    "external_tmdb_id": external_tmdb_id,
                    "metadata": {
                        "season_episode_counts": {},
                        "season_episode_airdates": {},
                        "runtime": runtime,
                        "release_date": premiere,
                    },
                }
            )
            self._series_cache[cache_key] = (time.monotonic(), base)
            return base

        day = date.today().isoformat()
        counts: dict[str, int] = {}
        airdates: dict[str, list[str | None]] = {}
        seasons: list[dict[str, Any]] = []
        all_episodes: list[dict[str, Any]] = []

        season_docs.sort(key=lambda s: _to_int(s.get("number")))
        seen_seasons: set[int] = set()
        for doc in season_docs:
            number = _to_int(doc.get("number"))
            if number < 1 or number in seen_seasons:
                continue
            seen_seasons.add(number)
            episodes_raw = sorted(
                (ep for ep in (doc.get("episodes") or []) if isinstance(ep, dict)),
                key=lambda ep: _to_int(ep.get("number")),
            )
            episodes_dicts = [
                self._episode_from_kp(number, ep)
                for ep in episodes_raw
                if _to_int(ep.get("number")) >= 1
            ]
            counts[str(number)] = len(episodes_dicts) or _to_int(doc.get("episodesCount"))
            airdates[str(number)] = [ep.get("air_date") for ep in episodes_dicts]
            all_episodes.extend(episodes_dicts)
            season_air_date = _normalize_date(doc.get("airDate")) or next(
                (ep["air_date"] for ep in episodes_dicts if ep.get("air_date")), None
            )
            seasons.append(
                {
                    "season_number": number,
                    "name": doc.get("name") or f"Сезон {number}",
                    "episode_count": counts[str(number)],
                    "air_date": season_air_date,
                    "poster_path": _image_url(doc.get("poster")),
                    "overview": doc.get("description") or "",
                    "episodes": [
                        {
                            "episode_number": ep["episode_number"],
                            "name": ep["name"],
                            "air_date": ep["air_date"],
                            "overview": ep["overview"],
                        }
                        for ep in episodes_dicts
                    ],
                }
            )

        if not seasons:
            # Season endpoint may have no data: fall back to seasonsInfo on the card.
            info = sorted(
                (
                    item
                    for item in (data.get("seasonsInfo") or [])
                    if isinstance(item, dict) and _to_int(item.get("number")) >= 1
                ),
                key=lambda item: _to_int(item.get("number")),
            )
            for item in info:
                number = _to_int(item.get("number"))
                if number in seen_seasons:
                    continue
                seen_seasons.add(number)
                count = _to_int(item.get("episodesCount"))
                counts[str(number)] = count
                airdates[str(number)] = []
                seasons.append(
                    {
                        "season_number": number,
                        "name": f"Сезон {number}",
                        "episode_count": count,
                        "air_date": None,
                        "poster_path": None,
                        "overview": "",
                        "episodes": [],
                    }
                )

        seasons.sort(key=lambda season: int(season["season_number"]))

        aired = [ep for ep in all_episodes if ep.get("air_date") and ep["air_date"] <= day]
        aired.sort(
            key=lambda ep: (
                ep.get("air_date") or "",
                int(ep.get("season_number") or 0),
                int(ep.get("episode_number") or 0),
            )
        )
        next_episode = pick_next_episode(all_episodes, today=date.today())
        last_episode = self._public_episode(aired[-1]) if aired else None

        series_length = _to_float(data.get("seriesLength"))
        first_air_date = _premiere_date(data) or next(
            (
                season.get("air_date")
                for season in seasons
                if season.get("season_number") == 1 and season.get("air_date")
            ),
            None,
        )

        base = _card(data)
        base.update(
            {
                "overview": data.get("description") or data.get("shortDescription") or "",
                "first_air_date": first_air_date or base.get("first_air_date"),
                "release_date": first_air_date or base.get("release_date"),
                "status": status,
                "status_label": STATUS_LABELS.get(status, status or "—"),
                "in_production": status in _IN_PRODUCTION_STATUSES,
                "number_of_seasons": len(seasons),
                "number_of_episodes": sum(int(v or 0) for v in counts.values()),
                "genres": genres,
                "networks": networks,
                "episode_run_time": [int(series_length)] if series_length else [],
                "seasons": seasons,
                "next_episode_to_air": next_episode,
                "last_episode_to_air": last_episode,
                "homepage": f"https://www.kinopoisk.ru/series/{cache_key[1]}/",
                "external_tmdb_id": external_tmdb_id,
                "metadata": {
                    "season_episode_counts": counts,
                    "season_episode_airdates": airdates,
                },
            }
        )
        self._series_cache[cache_key] = (time.monotonic(), base)
        return base

    @staticmethod
    def _public_episode(ep: dict[str, Any]) -> dict[str, Any]:
        return {
            "season_number": ep.get("season_number"),
            "episode_number": ep.get("episode_number"),
            "name": ep.get("name") or "",
            "air_date": ep.get("air_date"),
            "overview": ep.get("overview") or "",
        }

    async def refresh_air_info(
        self,
        kp_id: int,
        *,
        media_type: str = "series",
    ) -> dict[str, Any] | None:
        """Refresh next/last episode and status for the monitor.

        Kinopoisk's card endpoint has no ready ``next_episode_to_air`` field, so
        we reload the movie with its seasons (bypassing the local cache).
        """
        details = await self.get_series(int(kp_id), use_cache=False, media_type=media_type)
        if media_type == "movie":
            return {
                "next_episode_to_air": None,
                "last_episode_to_air": None,
                "status": details.get("status") or "",
                "status_label": details.get("status_label") or "—",
                "season_episode_counts": {},
                "season_episode_airdates": {},
                "seasons": [],
                "overview": details.get("overview") or "",
                "vote_average": details.get("vote_average"),
                "backdrop_path": details.get("backdrop_path"),
                "runtime": details.get("runtime"),
            }
        return {
            "next_episode_to_air": details.get("next_episode_to_air"),
            "last_episode_to_air": details.get("last_episode_to_air"),
            "status": details.get("status") or "",
            "status_label": details.get("status_label") or "—",
            "season_episode_counts": (details.get("metadata") or {}).get("season_episode_counts") or {},
            "season_episode_airdates": (details.get("metadata") or {}).get("season_episode_airdates") or {},
            "seasons": compact_seasons(details),
            "overview": details.get("overview") or "",
            "vote_average": details.get("vote_average"),
            "backdrop_path": details.get("backdrop_path"),
        }
