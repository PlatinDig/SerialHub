from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from datetime import date
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .cache import (
    DEFAULT_STALE_RETENTION_SECONDS,
    ResponseCache,
    cache_ttl_seconds,
    cached_call,
)
from .config import KINOPOISK_API_VARIANTS
from .localization import compact_seasons, localize_genres
from .schedule import pick_next_episode
from .settings import SettingsService

logger = logging.getLogger("serialhub.kinopoisk")

KINOPOISK_BASE = "https://api.poiskkino.dev"
KINOPOISK_UNOFFICIAL_BASE = "https://kinopoiskapiunofficial.tech"
KINOPOISK_PAGE_SIZE = 20
# Demo/free tokens of poiskkino.dev can only paginate through the first 10 pages.
KINOPOISK_MAX_PAGES = 10
# kinopoiskapiunofficial.tech returns at most 400 films (20 pages).
KINOPOISK_UNOFFICIAL_MAX_PAGES = 20
# Country id for Россия in kinopoiskapiunofficial.tech filters.
KINOPOISK_UNOFFICIAL_RUSSIA_ID = 34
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

_UNOFFICIAL_ORDER_MAP = {
    "popular": "NUM_VOTE",
    "new": "YEAR",
    "rating": "RATING",
}

_UNOFFICIAL_STATUS_MAP = {
    "ANNOUNCED": "announced",
    "FILMING": "filming",
    "COMPLETED": "completed",
    "POST_PRODUCTION": "post-production",
    "PRE_PRODUCTION": "pre-production",
    "UNKNOWN": "",
}

_UNOFFICIAL_SERIES_TYPES = {"TV_SERIES", "MINI_SERIES"}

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


def _unofficial_is_series(item: dict[str, Any]) -> bool:
    type_name = str(item.get("type") or "").upper()
    return (
        type_name in _UNOFFICIAL_SERIES_TYPES
        or item.get("serial") is True
        or item.get("isSeries") is True
    )


def _normalize_unofficial_film(item: dict[str, Any]) -> dict[str, Any]:
    """Adapt kinopoiskapiunofficial.tech film payloads to the internal shape."""
    countries = [
        {"name": str(entry.get("country") or entry.get("name"))}
        for entry in (item.get("countries") or [])
        if isinstance(entry, dict) and (entry.get("country") or entry.get("name"))
    ]
    genres = [
        {"name": str(entry.get("genre") or entry.get("name"))}
        for entry in (item.get("genres") or [])
        if isinstance(entry, dict) and (entry.get("genre") or entry.get("name"))
    ]
    is_series = _unofficial_is_series(item)
    production = str(item.get("productionStatus") or "").upper()
    status = _UNOFFICIAL_STATUS_MAP.get(production, "")
    if not status and item.get("completed") is True:
        status = "completed"

    poster_url = item.get("posterUrl") or item.get("posterUrlPreview")
    preview_url = item.get("posterUrlPreview") or poster_url
    backdrop_url = item.get("coverUrl") or poster_url
    film_length = _to_int(item.get("filmLength"))
    kinopoisk_id = item.get("kinopoiskId")
    if kinopoisk_id is None:
        kinopoisk_id = item.get("filmId")
    name_ru = item.get("nameRu")
    name_en = item.get("nameEn")
    name_original = item.get("nameOriginal")
    rating_kp = item.get("ratingKinopoisk")
    if rating_kp is None:
        rating_kp = item.get("rating")
    vote_count = item.get("ratingKinopoiskVoteCount")
    if vote_count is None:
        vote_count = item.get("ratingVoteCount")
    external_id: dict[str, Any] = {}
    if item.get("imdbId"):
        external_id["imdb"] = item.get("imdbId")

    doc: dict[str, Any] = {
        "id": kinopoisk_id,
        "name": name_ru or name_en or name_original or "Без названия",
        "alternativeName": name_original or name_en,
        "enName": name_en or name_original,
        "year": item.get("year") if item.get("year") is not None else item.get("startYear"),
        "description": item.get("description") or item.get("shortDescription") or "",
        "shortDescription": item.get("shortDescription"),
        "poster": {"url": poster_url, "previewUrl": preview_url} if poster_url else None,
        "backdrop": {"url": backdrop_url, "previewUrl": preview_url} if backdrop_url else None,
        "rating": {"kp": rating_kp, "imdb": item.get("ratingImdb")},
        "votes": {"kp": vote_count or 0},
        "genres": genres,
        "countries": countries,
        "isSeries": is_series,
        "type": "tv-series" if is_series else "movie",
        "status": status,
        "premiere": None,
        "externalId": external_id,
        "seriesLength": film_length if is_series and film_length > 0 else None,
        "movieLength": film_length if not is_series and film_length > 0 else None,
        "networks": [],
    }
    return doc


def _normalize_unofficial_seasons(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Adapt kinopoiskapiunofficial.tech seasons payloads to the internal shape."""
    docs: list[dict[str, Any]] = []
    for season in payload.get("items") or []:
        if not isinstance(season, dict):
            continue
        episodes: list[dict[str, Any]] = []
        for episode in season.get("episodes") or []:
            if not isinstance(episode, dict):
                continue
            number = _to_int(episode.get("episodeNumber") or episode.get("number"))
            if number < 1:
                continue
            episodes.append(
                {
                    "number": number,
                    "name": episode.get("nameRu") or episode.get("nameEn") or "",
                    "airDate": _normalize_date(episode.get("releaseDate") or episode.get("airDate")),
                    "description": episode.get("synopsis") or episode.get("description") or "",
                }
            )
        episodes.sort(key=lambda entry: entry["number"])
        dates = [entry["airDate"] for entry in episodes if entry.get("airDate")]
        docs.append(
            {
                "number": _to_int(season.get("number")),
                "episodesCount": len(episodes),
                "episodes": episodes,
                "airDate": min(dates) if dates else None,
            }
        )
    return docs


class KinopoiskClient:
    """Client for Kinopoisk metadata APIs.

    Supports both Kinopoisk Dev (``api.poiskkino.dev``, API v1.5) and
    Kinopoisk API Unofficial (``kinopoiskapiunofficial.tech``, API v2.2).
    Exposes the same high-level interface as ``TMDBClient`` so the catalog,
    subscription creation and monitor can use either metadata provider.
    """

    def __init__(
        self,
        settings: SettingsService,
        timeout: float = 20.0,
        key_override: str | None = None,
        base_override: str | None = None,
        variant_override: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        cache: ResponseCache | None = None,
    ):
        self.settings = settings
        self.timeout = timeout
        self.key_override = key_override
        self.base_override = base_override
        self.variant_override = str(variant_override or "").strip().lower() or None
        self.transport = transport
        self.cache = cache
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._series_cache: dict[tuple[str, str, int], tuple[float, dict[str, Any]]] = {}
        # Catalog pages are cursor-based in API v1.5, so we keep the cursor
        # chain and fetched pages for the last few queries in memory.
        self._movie_chains: dict[str, dict[str, Any]] = {}

    def _api_key(self) -> str:
        if self.key_override is not None:
            return str(self.key_override).strip()
        return str(self.settings.effective().get("kinopoisk_api_key") or "").strip()

    @staticmethod
    def _is_unofficial_host(base: str) -> bool:
        try:
            host = (urlsplit(base).hostname or "").lower()
        except ValueError:
            return False
        return host == "kinopoiskapiunofficial.tech" or host.endswith(".kinopoiskapiunofficial.tech")

    def _configured_base(self) -> str:
        if self.base_override is not None and str(self.base_override).strip():
            return str(self.base_override).strip().rstrip("/")
        configured = str(self.settings.effective().get("kinopoisk_base_url") or "").strip()
        return configured.rstrip("/")

    def _configured_variant(self) -> str:
        if self.variant_override in KINOPOISK_API_VARIANTS:
            return self.variant_override
        configured = str(self.settings.effective().get("kinopoisk_api") or "").strip().lower()
        return configured if configured in KINOPOISK_API_VARIANTS else "poiskkino"

    def _api_variant(self) -> str:
        base = self._configured_base()
        if self._is_unofficial_host(base):
            return "kinopoiskapiunofficial"
        return self._configured_variant()

    def _is_unofficial(self) -> bool:
        return self._api_variant() == "kinopoiskapiunofficial"

    def _cache_namespace(self) -> str:
        variant = self._api_variant()
        base_hash = hashlib.sha256(self._configured_base().encode("utf-8")).hexdigest()[:12]
        return f"{variant}:{base_hash}"

    def _cache_ttl(self, setting_key: str, default_minutes: int) -> float:
        return cache_ttl_seconds(self.settings, setting_key, default_minutes)

    def _base_url(self) -> str:
        base = self._configured_base()
        if self._api_variant() == "kinopoiskapiunofficial":
            if not base or base in {KINOPOISK_BASE, "https://eu-api.poiskkino.dev"}:
                return KINOPOISK_UNOFFICIAL_BASE
            return base
        return base or KINOPOISK_BASE

    def _max_pages(self) -> int:
        return KINOPOISK_UNOFFICIAL_MAX_PAGES if self._is_unofficial() else KINOPOISK_MAX_PAGES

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
            site = (
                "kinopoiskapiunofficial.tech"
                if self._is_unofficial()
                else "poiskkino.dev"
            )
            raise KinopoiskError(
                f"Кинопоиск отклонил API-ключ. Проверьте токен в личном кабинете {site}.",
                401,
            )
        if response.status_code == 402 and self._is_unofficial():
            if detail:
                raise KinopoiskError(f"Кинопоиск ограничил доступ: {detail}", 403)
            raise KinopoiskError(
                "Кинопоиск ограничил доступ: превышен лимит запросов (дневной или общий).",
                403,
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
        if self._is_unofficial():
            key = self._api_key()
            if not key:
                raise KinopoiskError(
                    "Кинопоиск API-ключ не настроен. Добавьте ключ в разделе «Настройки».",
                    503,
                )
            data = await self._get(
                f"/api/v1/api_keys/{quote(key, safe='')}",
                not_found_message="API-ключ Кинопоиска не найден.",
            )
            daily = data.get("dailyQuota") if isinstance(data.get("dailyQuota"), dict) else {}
            value = daily.get("value")
            used = daily.get("used")
            remaining = None
            if value is not None:
                remaining = max(0, _to_int(value) - _to_int(used))
            account = str(data.get("accountType") or "").strip()
            if remaining is not None and value is not None:
                message = (
                    "Кинопоиск доступен, ключ рабочий. "
                    f"Осталось запросов на сегодня: {remaining} из {_to_int(value)}"
                )
                if account:
                    message += f" (тариф {account})"
            else:
                message = "Кинопоиск доступен, ключ рабочий"
                if account:
                    message += f" (тариф {account})"
            return {"ok": True, "message": message, "sample": remaining}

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
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        category = category if category in CATEGORIES else "russian"
        sort = sort if sort in SORT_MAP else "popular"
        page = max(1, min(int(page), self._max_pages()))
        if self.cache is None:
            return await self._browse_impl(
                query,
                page=page,
                sort=sort,
                media_type=media_type,
                category=category,
            )
        ttl = self._cache_ttl("catalog_cache_minutes", 30)
        query_norm = " ".join((query or "").strip().casefold().split())
        key = (
            f"kinopoisk:v1:browse:{self._cache_namespace()}:{media_type}:"
            f"{category}:{sort}:{page}:{query_norm}"
        )
        return await cached_call(
            self.cache,
            self._inflight,
            key,
            ttl,
            lambda: self._browse_impl(
                query,
                page=page,
                sort=sort,
                media_type=media_type,
                category=category,
            ),
            stale_seconds=DEFAULT_STALE_RETENTION_SECONDS,
        )

    async def _browse_impl(
        self,
        query: str | None,
        page: int = 1,
        sort: str = "popular",
        media_type: str = "series",
        category: str = "russian",
    ) -> dict[str, Any]:
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        category = category if category in CATEGORIES else "russian"
        sort = sort if sort in SORT_MAP else "popular"
        page = max(1, min(int(page), self._max_pages()))
        if self._is_unofficial():
            return await self._browse_unofficial(
                query,
                page=page,
                sort=sort,
                media_type=media_type,
                category=category,
            )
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

    async def _browse_unofficial(
        self,
        query: str | None,
        *,
        page: int,
        sort: str,
        media_type: str,
        category: str,
    ) -> dict[str, Any]:
        query_text = (query or "").strip()
        params: dict[str, Any] = {
            "page": page,
            "type": "TV_SERIES" if media_type == "series" else "FILM",
            "order": _UNOFFICIAL_ORDER_MAP.get(sort, "NUM_VOTE"),
        }
        if query_text:
            params["keyword"] = query_text
        if category == "russian":
            params["countries"] = KINOPOISK_UNOFFICIAL_RUSSIA_ID
        data = await self._get("/api/v2.2/films", params)
        raw_docs = [
            _normalize_unofficial_film(item)
            for item in (data.get("items") or [])
            if isinstance(item, dict)
        ]
        filtered_docs = [
            doc
            for doc in raw_docs
            if _matches_media_type(doc, media_type) and _matches_category(doc, category)
        ]
        if query_text:
            if sort == "new":
                filtered_docs.sort(key=lambda doc: _year_from(doc) or 0, reverse=True)
            elif sort == "rating":
                filtered_docs.sort(
                    key=lambda doc: _to_float((doc.get("rating") or {}).get("kp")) or 0.0,
                    reverse=True,
                )
        results = [_card(doc, media_type) for doc in filtered_docs]
        total = _to_int(data.get("total"))
        total_pages = _to_int(data.get("totalPages"))
        if total_pages <= 0 and total > 0:
            total_pages = (total + KINOPOISK_PAGE_SIZE - 1) // KINOPOISK_PAGE_SIZE
        total_pages = max(1, min(total_pages or 1, self._max_pages()))
        filtered = (category == "russian") if query_text else (category != "russian")
        return {
            "source": "kinopoisk",
            "results": results,
            "page": page,
            "total_pages": total_pages,
            "total_results": total or len(results),
            "filtered_russian": filtered,
            "sort": sort,
            "media_type": media_type,
            "category": category,
        }

    async def _fetch_seasons(self, kp_id: int, http: httpx.AsyncClient) -> list[dict[str, Any]]:
        if self._is_unofficial():
            try:
                payload = await self._get(
                    f"/api/v2.2/films/{int(kp_id)}/seasons",
                    client=http,
                )
            except KinopoiskError as exc:
                logger.warning("Kinopoisk seasons for %s failed: %s", kp_id, exc.message)
                return []
            return _normalize_unofficial_seasons(payload)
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
        if self.cache is None:
            return await self._get_series_impl(kp_id, use_cache=use_cache, media_type=media_type)
        if not use_cache:
            return await self._get_series_impl(kp_id, use_cache=False, media_type=media_type)
        ttl = self._cache_ttl("metadata_cache_minutes", 360)
        key = f"kinopoisk:v1:series:{self._cache_namespace()}:{media_type}:{int(kp_id)}"
        return await cached_call(
            self.cache,
            self._inflight,
            key,
            ttl,
            lambda: self._get_series_impl(kp_id, use_cache=False, media_type=media_type),
            stale_seconds=DEFAULT_STALE_RETENTION_SECONDS,
        )

    async def _get_series_impl(
        self,
        kp_id: int,
        *,
        use_cache: bool = True,
        media_type: str = "series",
    ) -> dict[str, Any]:
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        cache_key = (self._api_variant(), media_type, int(kp_id))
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
            if self._is_unofficial():
                raw_data = await self._get(
                    f"/api/v2.2/films/{int(kp_id)}",
                    client=http,
                    not_found_message=not_found,
                )
                data = _normalize_unofficial_film(raw_data)
            else:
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
                "homepage": f"https://www.kinopoisk.ru/series/{int(kp_id)}/",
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
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        if self.cache is None:
            return await self._refresh_air_info_impl(int(kp_id), media_type=media_type)
        ttl = self._cache_ttl("metadata_cache_minutes", 360)
        key = f"kinopoisk:v1:air:{self._cache_namespace()}:{media_type}:{int(kp_id)}"
        return await cached_call(
            self.cache,
            self._inflight,
            key,
            ttl,
            lambda: self._refresh_air_info_impl(int(kp_id), media_type=media_type),
            stale_seconds=DEFAULT_STALE_RETENTION_SECONDS,
        )

    async def _refresh_air_info_impl(
        self,
        kp_id: int,
        *,
        media_type: str = "series",
    ) -> dict[str, Any] | None:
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
