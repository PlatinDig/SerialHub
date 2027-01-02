from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any

import httpx

from .cache import (
    DEFAULT_STALE_RETENTION_SECONDS,
    ResponseCache,
    cache_ttl_seconds,
    cached_call,
)
from .localization import localize_genres
from .schedule import pick_next_episode
from .settings import SettingsService

logger = logging.getLogger("serialhub.tmdb")

TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"

STATUS_LABELS = {
    "Returning Series": "Выходит",
    "Ended": "Завершён",
    "Canceled": "Отменён",
    "In Production": "В производстве",
    "Planned": "Запланирован",
    "Pilot": "Пилот",
    "Released": "Вышел",
    "Post Production": "Постпродакшн",
    "Rumored": "Слухи",
}

SORT_MAP = {
    "popular": {"sort_by": "popularity.desc"},
    "new": {"sort_by": "first_air_date.desc"},
    "rating": {"sort_by": "vote_average.desc", "vote_count.gte": "30"},
}

SORT_MAP_MOVIE = {
    "popular": {"sort_by": "popularity.desc"},
    "new": {"sort_by": "primary_release_date.desc"},
    "rating": {"sort_by": "vote_average.desc", "vote_count.gte": "30"},
}

MEDIA_TYPES = ("series", "movie")
CATEGORIES = ("russian", "foreign", "all")


class TMDBError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _year(value: str | None) -> int | None:
    if value and len(value) >= 4 and value[:4].isdigit():
        return int(value[:4])
    return None


def _country_codes(item: dict[str, Any]) -> list[str]:
    codes: list[str] = []
    for code in item.get("origin_country") or []:
        if code and str(code) not in codes:
            codes.append(str(code))
    for country in item.get("production_countries") or []:
        if isinstance(country, dict):
            code = country.get("iso_3166_1")
            if code and str(code) not in codes:
                codes.append(str(code))
    return codes


def _is_russian(item: dict[str, Any]) -> bool:
    return item.get("original_language") == "ru" or "RU" in _country_codes(item)


def _card(item: dict[str, Any], media_type: str = "series") -> dict[str, Any]:
    if media_type == "movie":
        title = item.get("title") or item.get("original_title") or "Без названия"
        original_title = item.get("original_title")
        date_value = item.get("release_date")
    else:
        title = item.get("name") or item.get("original_name") or "Без названия"
        original_title = item.get("original_name")
        date_value = item.get("first_air_date")
    countries = _country_codes(item)
    russian = _is_russian(item)
    card: dict[str, Any] = {
        "media_type": media_type,
        "tmdb_id": item.get("id"),
        "title": title,
        "original_title": original_title,
        "year": _year(date_value),
        "first_air_date": date_value,
        "release_date": date_value,
        "overview": item.get("overview") or "",
        "poster_path": item.get("poster_path"),
        "backdrop_path": item.get("backdrop_path"),
        "vote_average": round(float(item.get("vote_average") or 0), 1),
        "vote_count": int(item.get("vote_count") or 0),
        "popularity": round(float(item.get("popularity") or 0), 1),
        "original_language": item.get("original_language"),
        "origin_country": countries,
        "is_russian": russian,
    }
    if item.get("runtime") is not None:
        try:
            card["runtime"] = int(item.get("runtime") or 0)
        except (TypeError, ValueError):
            pass
    return card


def _matches_category(item: dict[str, Any], category: str) -> bool:
    if category == "russian":
        return _is_russian(item)
    if category == "foreign":
        return not _is_russian(item)
    return True


class TMDBClient:
    def __init__(
        self,
        settings: SettingsService,
        timeout: float = 20.0,
        key_override: str | None = None,
        cache: ResponseCache | None = None,
    ):
        self.settings = settings
        self.timeout = timeout
        self.key_override = key_override
        self.cache = cache
        self._inflight: dict[str, asyncio.Task[Any]] = {}
        self._series_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}

    def _cache_ttl(self, setting_key: str, default_minutes: int) -> float:
        return cache_ttl_seconds(self.settings, setting_key, default_minutes)

    def _api_key(self) -> str:
        if self.key_override is not None:
            return str(self.key_override).strip()
        return str(self.settings.effective().get("tmdb_api_key") or "").strip()

    def is_configured(self) -> bool:
        return bool(self._api_key())

    def _auth(self, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        key = self._api_key()
        if not key:
            raise TMDBError("TMDB API-ключ не настроен. Добавьте ключ в разделе «Настройки».", 503)
        if key.startswith("eyJ"):
            return params, {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        params = dict(params)
        params["api_key"] = key
        return params, {"Accept": "application/json"}

    async def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        not_found_message: str = "Сериал не найден в TMDB.",
    ) -> dict[str, Any]:
        base_params = {"language": "ru-RU"}
        base_params.update(params or {})
        auth_params, headers = self._auth(base_params)
        owns = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout)
        try:
            response = await http.get(f"{TMDB_BASE}{path}", params=auth_params, headers=headers)
        except httpx.TimeoutException as exc:
            raise TMDBError("TMDB не ответил вовремя. Попробуйте ещё раз.") from exc
        except httpx.HTTPError as exc:
            raise TMDBError(f"Не удалось подключиться к TMDB ({exc.__class__.__name__}).") from exc
        finally:
            if owns:
                await http.aclose()

        if response.status_code == 401:
            raise TMDBError("TMDB отклонил API-ключ. Проверьте ключ v3 или Read Access Token v4.", 401)
        if response.status_code == 404:
            raise TMDBError(not_found_message, 404)
        if response.status_code == 429:
            raise TMDBError("TMDB временно ограничил частоту запросов. Повторите через минуту.", 429)
        if response.status_code >= 400:
            raise TMDBError(f"TMDB ответил ошибкой {response.status_code}.", 502)
        try:
            return response.json()
        except ValueError as exc:
            raise TMDBError("TMDB вернул некорректный ответ.") from exc

    async def test_connection(self) -> dict[str, Any]:
        data = await self._get("/discover/tv", {"with_origin_country": "RU", "page": 1})
        return {"ok": True, "message": "TMDB доступен, ключ рабочий", "sample": len(data.get("results") or [])}

    async def browse(
        self,
        query: str | None,
        page: int = 1,
        sort: str = "popular",
        media_type: str = "series",
        category: str = "russian",
    ) -> dict[str, Any]:
        page = max(1, min(int(page), 500))
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        category = category if category in CATEGORIES else "russian"
        sort = sort if sort in (SORT_MAP_MOVIE if media_type == "movie" else SORT_MAP) else "popular"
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
        key = f"tmdb:v1:browse:{media_type}:{category}:{sort}:{page}:{query_norm}"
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
        page = max(1, min(int(page), 500))
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        category = category if category in CATEGORIES else "russian"
        sort_map = SORT_MAP_MOVIE if media_type == "movie" else SORT_MAP
        sort = sort if sort in sort_map else "popular"
        kind = "movie" if media_type == "movie" else "tv"
        date_field = "release_date" if media_type == "movie" else "first_air_date"
        params: dict[str, Any] = {"page": page, "include_adult": "false"}
        params.update(sort_map[sort])
        if query and query.strip():
            params.pop("sort_by", None)
            params.pop("vote_count.gte", None)
            params["query"] = query.strip()
            data = await self._get(f"/search/{kind}", params)
            raw = [
                item
                for item in (data.get("results") or [])
                if isinstance(item, dict) and _matches_category(item, category)
            ]
            if sort == "new":
                raw.sort(key=lambda x: x.get(date_field) or "", reverse=True)
            elif sort == "rating":
                raw.sort(key=lambda x: (float(x.get("vote_average") or 0), int(x.get("vote_count") or 0)), reverse=True)
            elif sort == "popular":
                raw.sort(key=lambda x: float(x.get("popularity") or 0), reverse=True)
            total_pages = min(int(data.get("total_pages") or 1), 20)
            results = [_card(item, media_type) for item in raw]
            total_results = len(results)
            filtered = category == "russian"
        else:
            if category == "russian":
                params["with_origin_country"] = "RU"
            data = await self._get(f"/discover/{kind}", params)
            raw = [
                item
                for item in (data.get("results") or [])
                if isinstance(item, dict) and _matches_category(item, category)
            ]
            results = [_card(item, media_type) for item in raw]
            total_pages = min(int(data.get("total_pages") or 1), 20)
            total_results = int(data.get("total_results") or len(results))
            filtered = category != "russian"
        return {
            "results": results,
            "page": page,
            "total_pages": total_pages,
            "total_results": total_results,
            "filtered_russian": filtered,
            "sort": sort,
            "media_type": media_type,
            "category": category,
        }

    @staticmethod
    def _episode_from_tmdb(ep: dict[str, Any] | None) -> dict[str, Any] | None:
        if not ep:
            return None
        return {
            "season_number": ep.get("season_number"),
            "episode_number": ep.get("episode_number"),
            "name": ep.get("name") or "",
            "air_date": ep.get("air_date"),
            "overview": ep.get("overview") or "",
        }

    async def get_series(
        self,
        tmdb_id: int,
        *,
        use_cache: bool = True,
        media_type: str = "series",
    ) -> dict[str, Any]:
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        if self.cache is None:
            return await self._get_series_impl(
                tmdb_id, use_cache=use_cache, media_type=media_type
            )
        if not use_cache:
            return await self._get_series_impl(tmdb_id, use_cache=False, media_type=media_type)
        ttl = self._cache_ttl("metadata_cache_minutes", 360)
        key = f"tmdb:v1:series:{media_type}:{int(tmdb_id)}"
        return await cached_call(
            self.cache,
            self._inflight,
            key,
            ttl,
            lambda: self._get_series_impl(tmdb_id, use_cache=False, media_type=media_type),
            stale_seconds=DEFAULT_STALE_RETENTION_SECONDS,
        )

    async def _get_series_impl(
        self,
        tmdb_id: int,
        *,
        use_cache: bool = True,
        media_type: str = "series",
    ) -> dict[str, Any]:
        import time as _time

        media_type = media_type if media_type in MEDIA_TYPES else "series"
        cache_key = (media_type, int(tmdb_id))
        if use_cache and cache_key in self._series_cache:
            cached_at, cached = self._series_cache[cache_key]
            if _time.monotonic() - cached_at < 600:
                return cached
        if media_type == "movie":
            data = await self._get(
                f"/movie/{int(tmdb_id)}",
                {"append_to_response": "external_ids"},
                not_found_message="Фильм не найден в TMDB.",
            )
            genres = localize_genres(
                g.get("name") for g in (data.get("genres") or []) if isinstance(g, dict) and g.get("name")
            )
            companies = [
                c.get("name")
                for c in (data.get("production_companies") or [])
                if isinstance(c, dict) and c.get("name")
            ]
            status = data.get("status") or ""
            runtime = None
            try:
                runtime = int(data.get("runtime") or 0) or None
            except (TypeError, ValueError):
                runtime = None
            base = _card(data, "movie")
            base.update(
                {
                    "overview": data.get("overview") or "",
                    "backdrop_path": data.get("backdrop_path"),
                    "status": status,
                    "status_label": STATUS_LABELS.get(status, status or "—"),
                    "in_production": False,
                    "number_of_seasons": 0,
                    "number_of_episodes": 0,
                    "genres": genres,
                    "networks": companies,
                    "episode_run_time": [],
                    "runtime": runtime,
                    "seasons": [],
                    "next_episode_to_air": None,
                    "last_episode_to_air": None,
                    "homepage": data.get("homepage") or "",
                    "metadata": {
                        "season_episode_counts": {},
                        "season_episode_airdates": {},
                        "runtime": runtime,
                    },
                }
            )
            self._series_cache[cache_key] = (_time.monotonic(), base)
            return base

        async with httpx.AsyncClient(timeout=self.timeout) as http:
            data = await self._get(
                f"/tv/{int(tmdb_id)}",
                {"append_to_response": "external_ids"},
                client=http,
            )
            raw_seasons = [
                s for s in (data.get("seasons") or []) if int(s.get("season_number") or 0) >= 1
            ]
            raw_seasons.sort(key=lambda s: int(s.get("season_number") or 0))
            raw_seasons = raw_seasons[:30]

            async def load_season(season_number: int) -> dict[str, Any] | None:
                try:
                    return await self._get(f"/tv/{int(tmdb_id)}/season/{season_number}", client=http)
                except TMDBError as exc:
                    logger.warning("TMDB season %s/%s failed: %s", tmdb_id, season_number, exc)
                    return None

            season_payloads = await asyncio.gather(
                *(load_season(int(s.get("season_number") or 0)) for s in raw_seasons),
                return_exceptions=True,
            )

        seasons: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        airdates: dict[str, list[str | None]] = {}
        all_episodes: list[dict[str, Any]] = []

        for raw_season, payload in zip(raw_seasons, season_payloads):
            number = int(raw_season.get("season_number") or 0)
            episodes_raw: list[dict[str, Any]] = []
            if isinstance(payload, dict):
                episodes_raw = sorted(
                    payload.get("episodes") or [], key=lambda ep: int(ep.get("episode_number") or 0)
                )
            if not episodes_raw:
                # Season details unavailable: fall back to the summary from /tv/{id}.
                count = int(raw_season.get("episode_count") or 0)
                counts[str(number)] = count
                airdates[str(number)] = []
                episodes_public: list[dict[str, Any]] = []
            else:
                episodes_dicts: list[dict[str, Any]] = []
                for raw_ep in episodes_raw:
                    ep = self._episode_from_tmdb(raw_ep) or {}
                    if ep.get("season_number") is None:
                        ep["season_number"] = number
                    episodes_dicts.append(ep)
                    all_episodes.append(ep)
                counts[str(number)] = len(episodes_dicts)
                airdates[str(number)] = [ep.get("air_date") for ep in episodes_dicts]
                episodes_public = [
                    {
                        "episode_number": ep.get("episode_number"),
                        "name": ep.get("name") or "",
                        "air_date": ep.get("air_date"),
                        "overview": ep.get("overview") or "",
                    }
                    for ep in episodes_dicts
                ]

            seasons.append(
                {
                    "season_number": number,
                    "name": raw_season.get("name") or f"Сезон {number}",
                    "episode_count": counts[str(number)],
                    "air_date": raw_season.get("air_date"),
                    "poster_path": raw_season.get("poster_path"),
                    "overview": raw_season.get("overview") or "",
                    "episodes": episodes_public,
                }
            )

        top_next = self._episode_from_tmdb(data.get("next_episode_to_air"))
        top_last = self._episode_from_tmdb(data.get("last_episode_to_air"))
        # The season endpoint may omit air dates for upcoming episodes while
        # /tv/{id} still knows next_episode_to_air — merge it so the known date
        # wins over an undated season entry.
        if top_next:
            all_episodes.append(top_next)
        if top_last:
            all_episodes.append(top_last)
        next_episode = pick_next_episode(all_episodes, today=date.today())
        if next_episode is None:
            next_episode = top_next
        last_episode = top_last

        genres = localize_genres(
            g.get("name") for g in (data.get("genres") or []) if isinstance(g, dict) and g.get("name")
        )
        networks = [n.get("name") for n in (data.get("networks") or []) if n.get("name")]
        status = data.get("status") or ""
        base = _card(data, "series")
        base.update(
            {
                "overview": data.get("overview") or "",
                "backdrop_path": data.get("backdrop_path"),
                "status": status,
                "status_label": STATUS_LABELS.get(status, status or "—"),
                "in_production": bool(data.get("in_production")),
                "number_of_seasons": len(seasons) or int(data.get("number_of_seasons") or 0),
                "number_of_episodes": sum(counts.values()),
                "genres": genres,
                "networks": networks,
                "episode_run_time": data.get("episode_run_time") or [],
                "seasons": seasons,
                "next_episode_to_air": next_episode,
                "last_episode_to_air": last_episode,
                "homepage": data.get("homepage") or "",
                "metadata": {
                    "season_episode_counts": counts,
                    "season_episode_airdates": airdates,
                },
            }
        )
        self._series_cache[cache_key] = (_time.monotonic(), base)
        return base

    async def refresh_air_info(self, tmdb_id: int, *, media_type: str = "series") -> dict[str, Any] | None:
        """Lightweight refresh used by the monitor: only /tv/{id} or /movie/{id}."""
        media_type = media_type if media_type in MEDIA_TYPES else "series"
        if self.cache is None:
            return await self._refresh_air_info_impl(tmdb_id, media_type=media_type)
        ttl = self._cache_ttl("metadata_cache_minutes", 360)
        key = f"tmdb:v1:air:{media_type}:{int(tmdb_id)}"
        return await cached_call(
            self.cache,
            self._inflight,
            key,
            ttl,
            lambda: self._refresh_air_info_impl(tmdb_id, media_type=media_type),
            stale_seconds=DEFAULT_STALE_RETENTION_SECONDS,
        )

    async def _refresh_air_info_impl(
        self, tmdb_id: int, *, media_type: str = "series"
    ) -> dict[str, Any] | None:
        if media_type == "movie":
            data = await self._get(f"/movie/{int(tmdb_id)}", not_found_message="Фильм не найден в TMDB.")
            return {
                "next_episode_to_air": None,
                "last_episode_to_air": None,
                "status": data.get("status") or "",
                "status_label": STATUS_LABELS.get(data.get("status") or "", data.get("status") or "—"),
                "overview": data.get("overview") or "",
                "vote_average": round(float(data.get("vote_average") or 0), 1),
                "backdrop_path": data.get("backdrop_path"),
            }
        data = await self._get(f"/tv/{int(tmdb_id)}")
        return {
            "next_episode_to_air": self._episode_from_tmdb(data.get("next_episode_to_air")),
            "last_episode_to_air": self._episode_from_tmdb(data.get("last_episode_to_air")),
            "status": data.get("status") or "",
            "status_label": STATUS_LABELS.get(data.get("status") or "", data.get("status") or "—"),
        }
