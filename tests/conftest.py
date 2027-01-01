from __future__ import annotations

import asyncio
import copy
import hashlib
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import DEFAULT_SETTINGS, EnvConfig
from app.kinopoisk import KinopoiskClient, KinopoiskError
from app.main import create_app
from app.jellyfin import JellyfinClient, JellyfinError
from app.providers import (
    MegaPeerProvider,
    PirateBayProvider,
    ProviderManager,
    ProwlarrProvider,
    Release,
    RuTrackerProvider,
    RutorProvider,
    SearchOutcome,
    TorrentGalaxyProvider,
    dedupe_releases,
    extract_info_hash,
    release_from_public,
)
from app.qbittorrent import QBittorrentClient, QBittorrentError, TorrentExistsError
from app.release_parser import release_matches
from app.tmdb import TMDBClient, TMDBError


# ---------------------------------------------------------------------------
# Release helpers
# ---------------------------------------------------------------------------


def make_hash(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()


def make_magnet(seed: str) -> str:
    return f"magnet:?xt=urn:btih:{make_hash(seed)}&dn=serialhub-test"


def make_release(
    topic: str | int,
    title: str,
    *,
    seeders: int = 10,
    leechers: int = 2,
    magnet: bool = True,
    download_url: str | None = None,
    published_at: str = "2026-12-01",
    size_bytes: int = 1_500_000_000,
) -> Release:
    payload: dict[str, Any] = {
        "id": f"rutor:{topic}",
        "source": "rutor",
        "source_label": "Rutor",
        "title": title,
        "url": f"https://rutor.info/torrent/{topic}",
        "seeders": seeders,
        "leechers": leechers,
        "published_at": published_at,
        "size_bytes": size_bytes,
    }
    if magnet:
        payload["magnet"] = make_magnet(str(topic))
    if download_url:
        payload["download_url"] = download_url
    return release_from_public(payload)


def release_payload(release: Release) -> dict[str, Any]:
    return release.to_public()


# ---------------------------------------------------------------------------
# Fake qBittorrent
# ---------------------------------------------------------------------------


class FakeQbit:
    def __init__(self) -> None:
        self.torrents: dict[str, dict[str, Any]] = {}
        self.add_calls: list[dict[str, Any]] = []
        self.delete_calls: list[dict[str, Any]] = []
        self.down = False
        self.overrides: dict[str, Any] | None = None
        self.version = "v5.0.0"
        self.delay = 0.0
        self.test_calls = 0
        self.torrents_info_calls = 0
        self.category_calls = 0

    async def _maybe_delay(self) -> None:
        if self.delay > 0:
            await asyncio.sleep(self.delay)

    def _hash_for(self, url: str) -> str:
        info_hash = extract_info_hash(url)
        if info_hash:
            return info_hash
        return make_hash(url)

    async def add_torrent(self, *, url: str, tag: str, save_path: str = "", category: str = "", tags: str = "") -> dict[str, Any]:
        await self._maybe_delay()
        if self.down:
            raise QBittorrentError("Не удалось подключиться к qBittorrent (ConnectError). Проверьте адрес и доступность WebUI.")
        self.add_calls.append({"url": url, "tag": tag, "save_path": save_path, "category": category, "tags": tags})
        if category:
            self.category_calls += 1
        info_hash = self._hash_for(url)
        if info_hash in self.torrents:
            raise TorrentExistsError("Эта раздача уже есть в qBittorrent.")
        all_tags = [part.strip() for part in f"{tags},{tag}".split(",") if part.strip()]
        torrent = {
            "hash": info_hash,
            "name": tag,
            "state": "downloading",
            "progress": 0.25,
            "downloaded": 250_000_000,
            "size": 1_000_000_000,
            "eta": 900,
            "num_seeds": 4,
            "dlspeed": 1_048_576,
            "tags": ",".join(dict.fromkeys(all_tags)),
        }
        self.torrents[info_hash] = torrent
        return dict(torrent)

    async def torrents_info(self, *, tag: str | None = None, hashes: list[str] | None = None) -> list[dict[str, Any]]:
        await self._maybe_delay()
        self.torrents_info_calls += 1
        if self.down:
            raise QBittorrentError("Не удалось подключиться к qBittorrent (ConnectError). Проверьте адрес и доступность WebUI.")
        items = [dict(t) for t in self.torrents.values()]
        if tag:
            items = [t for t in items if tag in [x.strip() for x in str(t.get("tags") or "").split(",")]]
        if hashes:
            wanted = set(hashes)
            items = [t for t in items if t["hash"] in wanted]
        return items

    async def delete_torrents(self, hashes: list[str], *, delete_files: bool = False) -> None:
        await self._maybe_delay()
        if self.down:
            raise QBittorrentError("Не удалось подключиться к qBittorrent (ConnectError). Проверьте адрес и доступность WebUI.")
        clean = [str(value).strip().lower() for value in hashes if str(value or "").strip()]
        self.delete_calls.append({"hashes": list(clean), "delete_files": delete_files})
        for info_hash in clean:
            self.torrents.pop(info_hash, None)

    async def test_connection(self) -> dict[str, Any]:
        await self._maybe_delay()
        self.test_calls += 1
        if self.down:
            raise QBittorrentError("Не удалось подключиться к qBittorrent (ConnectError). Проверьте адрес и доступность WebUI.")
        return {
            "ok": True,
            "version": self.version,
            "transfer": {"dl_info_speed": 0, "up_info_speed": 0, "dl_info_data": 0, "up_info_data": 0},
        }

    # test helpers ---------------------------------------------------------
    def set_state(self, info_hash: str, **fields: Any) -> None:
        self.torrents[info_hash].update(fields)


# ---------------------------------------------------------------------------
# Fake providers
# ---------------------------------------------------------------------------


class FakeProviders:
    def __init__(self) -> None:
        self.releases: list[Release] = []
        self.mode = "ok"  # ok | raise | unavailable
        self.raw = False  # when True, mimic a tracker returning every indexed release
        self.calls: list[list[str]] = []
        self.scopes: list[tuple[str | None, str | None]] = []
        self.animations: list[bool] = []

    def sync_search(self, queries: str | list[str]) -> list[Release]:
        names = [queries] if isinstance(queries, str) else list(queries)
        if self.raw:
            selected = list(self.releases)
        else:
            selected = [r for r in self.releases if release_matches(r.title, names)]
        return sorted(dedupe_releases(selected), key=lambda r: r.score, reverse=True)

    async def search(
        self,
        queries: str | list[str],
        *,
        timeout: float | None = None,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> SearchOutcome:
        del timeout
        names = [queries] if isinstance(queries, str) else list(queries)
        self.calls.append(names)
        self.scopes.append((media_type, category))
        self.animations.append(bool(animation))
        if self.mode == "raise":
            raise RuntimeError("boom")
        if self.mode == "unavailable":
            return SearchOutcome(
                releases=[],
                warnings=[{"source": "rutor", "message": "Rutor недоступен"}],
                providers={"rutor": {"configured": True, "ok": False, "count": 0, "error": "Rutor недоступен"}},
            )
        selected = self.sync_search(names)
        return SearchOutcome(
            releases=selected,
            warnings=[],
            providers={"rutor": {"configured": True, "ok": True, "count": len(selected)}},
        )


# ---------------------------------------------------------------------------
# Fake TMDB
# ---------------------------------------------------------------------------


def recompute_series_dates(data: dict[str, Any], today: date | None = None) -> None:
    today_iso = (today or date.today()).isoformat()
    counts: dict[str, int] = {}
    airdates: dict[str, list[str | None]] = {}
    future: list[dict[str, Any]] = []
    aired: list[dict[str, Any]] = []
    for season in data["seasons"]:
        season_key = str(season["season_number"])
        episodes = season["episodes"]
        counts[season_key] = len(episodes)
        airdates[season_key] = [ep.get("air_date") for ep in episodes]
        for ep in episodes:
            entry = {
                "season_number": season["season_number"],
                "episode_number": ep["episode_number"],
                "name": ep.get("name") or "",
                "air_date": ep.get("air_date"),
                "overview": ep.get("overview") or "",
            }
            if ep.get("air_date") and ep["air_date"] > today_iso:
                future.append(entry)
            elif ep.get("air_date"):
                aired.append(entry)
    future.sort(key=lambda e: (e["air_date"], e["season_number"], e["episode_number"]))
    aired.sort(key=lambda e: (e["air_date"], e["season_number"], e["episode_number"]))
    data["metadata"] = {"season_episode_counts": counts, "season_episode_airdates": airdates}
    data["next_episode_to_air"] = future[0] if future else None
    data["last_episode_to_air"] = aired[-1] if aired else None
    data["number_of_episodes"] = sum(counts.values())


def build_series(
    tmdb_id: int,
    title: str,
    *,
    total_hint: int = 17,
    total: int = 20,
    seasons: tuple[tuple[int, int], ...] = ((69, 17), (22, 8)),
    today: date | None = None,
) -> dict[str, Any]:
    """Build a TMDB-like series object.

    `seasons` is a tuple of (start_days_ago, episode_count) per season with
    weekly episodes. With the default values season 1 has 10 aired and 7 future
    episodes; season 2 has 4 aired and 4 future episodes.
    """
    today = today or date.today()
    season_list: list[dict[str, Any]] = []
    for index, (start_days_ago, count) in enumerate(seasons, start=1):
        start = today - timedelta(days=start_days_ago)
        episodes = []
        for number in range(1, count + 1):
            air = start + timedelta(days=7 * (number - 1))
            episodes.append(
                {
                    "episode_number": number,
                    "name": f"Серия {number}",
                    "air_date": air.isoformat(),
                    "overview": "",
                }
            )
        season_list.append(
            {
                "season_number": index,
                "name": f"Сезон {index}",
                "episode_count": count,
                "air_date": episodes[0]["air_date"],
                "poster_path": None,
                "overview": "",
                "episodes": episodes,
            }
        )
    data: dict[str, Any] = {
        "tmdb_id": tmdb_id,
        "media_type": "series",
        "title": title,
        "original_title": title,
        "year": today.year,
        "first_air_date": (today - timedelta(days=69)).isoformat(),
        "release_date": None,
        "overview": "Описание сериала для тестов.",
        "poster_path": "/poster.jpg",
        "backdrop_path": "/backdrop.jpg",
        "vote_average": 8.1,
        "vote_count": 42,
        "popularity": 99.5,
        "original_language": "ru",
        "origin_country": ["RU"],
        "is_russian": True,
        "status": "Returning Series",
        "status_label": "Выходит",
        "in_production": True,
        "number_of_seasons": len(season_list),
        "genres": ["Детектив", "Комедия"],
        "networks": ["ТНТ"],
        "episode_run_time": [48],
        "seasons": season_list,
        "homepage": "",
    }
    recompute_series_dates(data, today)
    return data


def build_movie(
    tmdb_id: int,
    title: str,
    *,
    original_language: str = "ru",
    origin_country: tuple[str, ...] = ("RU",),
    year: int = 2024,
    runtime: int = 112,
) -> dict[str, Any]:
    """Build a TMDB-like movie object."""
    release_date = f"{year}-05-01"
    return {
        "tmdb_id": tmdb_id,
        "source_id": tmdb_id,
        "media_type": "movie",
        "title": title,
        "original_title": title,
        "year": year,
        "first_air_date": release_date,
        "release_date": release_date,
        "overview": f"Описание фильма «{title}».",
        "poster_path": "/movie-poster.jpg",
        "backdrop_path": "/movie-backdrop.jpg",
        "vote_average": 7.4,
        "vote_count": 128,
        "popularity": 55.0,
        "original_language": original_language,
        "origin_country": list(origin_country),
        "is_russian": original_language == "ru" or "RU" in origin_country,
        "status": "Released",
        "status_label": "Вышел",
        "in_production": False,
        "number_of_seasons": 0,
        "number_of_episodes": 0,
        "genres": ["Драма"],
        "networks": ["Студия"],
        "episode_run_time": [],
        "runtime": runtime,
        "seasons": [],
        "next_episode_to_air": None,
        "last_episode_to_air": None,
        "homepage": "",
        "metadata": {
            "season_episode_counts": {},
            "season_episode_airdates": {},
            "runtime": runtime,
            "release_date": release_date,
        },
    }


def _is_russian_card(data: dict[str, Any]) -> bool:
    return data.get("original_language") == "ru" or "RU" in (data.get("origin_country") or [])


class FakeTMDB:
    def __init__(self) -> None:
        self.series: dict[int, dict[str, Any]] = {}
        self.movies: dict[int, dict[str, Any]] = {}
        self.test_calls = 0

    # sync helpers used by patched async methods ---------------------------
    def get_series_sync(self, tmdb_id: int, *, media_type: str = "series") -> dict[str, Any]:
        collection = self.movies if media_type == "movie" else self.series
        data = collection.get(int(tmdb_id))
        if data is None:
            message = "Фильм не найден в TMDB." if media_type == "movie" else "Сериал не найден в TMDB."
            raise TMDBError(message, 404)
        return copy.deepcopy(data)

    def refresh_sync(self, tmdb_id: int, *, media_type: str = "series") -> dict[str, Any]:
        if media_type == "movie":
            data = self.movies.get(int(tmdb_id))
            if data is None:
                raise TMDBError("Фильм не найден в TMDB.", 404)
            return {
                "next_episode_to_air": None,
                "last_episode_to_air": None,
                "status": data.get("status"),
                "status_label": data.get("status_label"),
                "overview": data.get("overview"),
                "vote_average": data.get("vote_average"),
                "backdrop_path": data.get("backdrop_path"),
            }
        data = self.series.get(int(tmdb_id))
        if data is None:
            raise TMDBError("Сериал не найден в TMDB.", 404)
        return {
            "next_episode_to_air": copy.deepcopy(data.get("next_episode_to_air")),
            "last_episode_to_air": copy.deepcopy(data.get("last_episode_to_air")),
            "status": data.get("status"),
            "status_label": data.get("status_label"),
        }

    def browse_sync(
        self,
        query: str | None = None,
        page: int = 1,
        sort: str = "popular",
        media_type: str = "series",
        category: str = "russian",
    ) -> dict[str, Any]:
        needle = (query or "").strip().lower()
        collection = self.movies if media_type == "movie" else self.series
        results = []
        for data in collection.values():
            if needle and needle not in data["title"].lower():
                continue
            russian = _is_russian_card(data)
            if category == "russian" and not russian:
                continue
            if category == "foreign" and russian:
                continue
            results.append(
                {
                    "tmdb_id": data["tmdb_id"],
                    "media_type": media_type,
                    "title": data["title"],
                    "original_title": data["original_title"],
                    "year": data["year"],
                    "first_air_date": data["first_air_date"],
                    "release_date": data.get("release_date") or data["first_air_date"],
                    "overview": data["overview"],
                    "poster_path": data["poster_path"],
                    "backdrop_path": data["backdrop_path"],
                    "vote_average": data["vote_average"],
                    "vote_count": data["vote_count"],
                    "popularity": data["popularity"],
                    "original_language": data["original_language"],
                    "origin_country": data["origin_country"],
                    "is_russian": russian,
                }
            )
        if sort == "new":
            results.sort(key=lambda item: item["release_date"] or "", reverse=True)
        elif sort == "rating":
            results.sort(key=lambda item: item["vote_average"], reverse=True)
        else:
            results.sort(key=lambda item: item["popularity"], reverse=True)
        return {
            "results": results,
            "page": page,
            "total_pages": 1,
            "total_results": len(results),
            "filtered_russian": (category == "russian") if needle else (category != "russian"),
            "sort": sort,
            "media_type": media_type,
            "category": category,
        }

    def test_sync(self) -> dict[str, Any]:
        self.test_calls += 1
        return {
            "ok": True,
            "message": "TMDB доступен, ключ рабочий",
            "sample": len(self.series) + len(self.movies),
        }

    def air_episode(self, tmdb_id: int, season_number: int, episode_number: int, air_date: str | None = None) -> None:
        """Mark an episode as aired today and refresh derived metadata."""
        data = self.series[int(tmdb_id)]
        target = None
        for season in data["seasons"]:
            if season["season_number"] == season_number:
                for ep in season["episodes"]:
                    if ep["episode_number"] == episode_number:
                        ep["air_date"] = air_date or date.today().isoformat()
                        target = ep
                # Keep episode list ordered by number (air dates may be non-monotonic in tests).
        if target is None:
            raise AssertionError("episode not found")
        recompute_series_dates(data)


# ---------------------------------------------------------------------------
# Fake Kinopoisk
# ---------------------------------------------------------------------------


def build_kp_series(
    kp_id: int,
    title: str,
    *,
    seasons: tuple[tuple[int, int], ...] = ((69, 17), (22, 8)),
    today: date | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Build a series object shaped like KinopoiskClient.get_series output."""
    data = build_series(kp_id, title, seasons=seasons, today=today)
    data.pop("tmdb_id", None)
    data.update(
        {
            "source": "kinopoisk",
            "source_id": kp_id,
            "kinopoisk_id": kp_id,
            "tmdb_id": None,
            "poster_path": "https://avatars.mds.yandex.net/kp-poster.jpg",
            "backdrop_path": "https://avatars.mds.yandex.net/kp-backdrop.jpg",
            "homepage": f"https://www.kinopoisk.ru/series/{kp_id}/",
            "original_language": "ru",
            "origin_country": ["RU"],
        }
    )
    data.update(overrides)
    return data


def build_kp_movie(
    kp_id: int,
    title: str,
    *,
    original_language: str = "ru",
    origin_country: tuple[str, ...] = ("RU",),
    year: int = 2024,
    runtime: int = 112,
) -> dict[str, Any]:
    """Build a Kinopoisk movie object shaped like KinopoiskClient.get_series output."""
    data = build_movie(
        kp_id,
        title,
        original_language=original_language,
        origin_country=origin_country,
        year=year,
        runtime=runtime,
    )
    data.pop("tmdb_id", None)
    data.update(
        {
            "source": "kinopoisk",
            "source_id": kp_id,
            "kinopoisk_id": kp_id,
            "tmdb_id": None,
            "poster_path": "https://avatars.mds.yandex.net/kp-movie-poster.jpg",
            "backdrop_path": "https://avatars.mds.yandex.net/kp-movie-backdrop.jpg",
            "homepage": f"https://www.kinopoisk.ru/film/{kp_id}/",
        }
    )
    return data


class FakeKinopoisk:
    def __init__(self) -> None:
        self.series: dict[int, dict[str, Any]] = {}
        self.movies: dict[int, dict[str, Any]] = {}
        self.test_calls = 0

    def get_series_sync(self, kp_id: int, *, media_type: str = "series") -> dict[str, Any]:
        collection = self.movies if media_type == "movie" else self.series
        data = collection.get(int(kp_id))
        if data is None:
            message = "Фильм не найден в Кинопоиске." if media_type == "movie" else "Сериал не найден в Кинопоиске."
            raise KinopoiskError(message, 404)
        return copy.deepcopy(data)

    def refresh_sync(self, kp_id: int, *, media_type: str = "series") -> dict[str, Any]:
        if media_type == "movie":
            data = self.movies.get(int(kp_id))
            if data is None:
                raise KinopoiskError("Фильм не найден в Кинопоиске.", 404)
            return {
                "next_episode_to_air": None,
                "last_episode_to_air": None,
                "status": data.get("status"),
                "status_label": data.get("status_label"),
                "overview": data.get("overview"),
                "vote_average": data.get("vote_average"),
                "backdrop_path": data.get("backdrop_path"),
            }
        data = self.series.get(int(kp_id))
        if data is None:
            raise KinopoiskError("Сериал не найден в Кинопоиске.", 404)
        return {
            "next_episode_to_air": copy.deepcopy(data.get("next_episode_to_air")),
            "last_episode_to_air": copy.deepcopy(data.get("last_episode_to_air")),
            "status": data.get("status"),
            "status_label": data.get("status_label"),
        }

    @staticmethod
    def _card(data: dict[str, Any], media_type: str = "series") -> dict[str, Any]:
        card = {
            "source": "kinopoisk",
            "source_id": data["kinopoisk_id"],
            "kinopoisk_id": data["kinopoisk_id"],
            "tmdb_id": None,
            "media_type": media_type,
            "title": data["title"],
            "original_title": data["original_title"],
            "year": data["year"],
            "first_air_date": data["first_air_date"],
            "release_date": data.get("release_date") or data["first_air_date"],
            "overview": data["overview"],
            "poster_path": data["poster_path"],
            "backdrop_path": data["backdrop_path"],
            "vote_average": data["vote_average"],
            "vote_count": data["vote_count"],
            "popularity": data["popularity"],
            "original_language": data["original_language"],
            "origin_country": data["origin_country"],
            "is_russian": data.get("is_russian", _is_russian_card(data)),
        }
        if media_type == "movie" and data.get("runtime"):
            card["runtime"] = data["runtime"]
        return card

    def browse_sync(
        self,
        query: str | None = None,
        page: int = 1,
        sort: str = "popular",
        media_type: str = "series",
        category: str = "russian",
    ) -> dict[str, Any]:
        needle = (query or "").strip().lower()
        collection = self.movies if media_type == "movie" else self.series
        results = []
        for data in collection.values():
            if needle and needle not in data["title"].lower():
                continue
            russian = data.get("is_russian", _is_russian_card(data))
            if category == "russian" and not russian:
                continue
            if category == "foreign" and russian:
                continue
            results.append(self._card(data, media_type))
        if sort == "new":
            results.sort(key=lambda item: item["first_air_date"] or "", reverse=True)
        elif sort == "rating":
            results.sort(key=lambda item: item["vote_average"], reverse=True)
        else:
            results.sort(key=lambda item: item["popularity"], reverse=True)
        return {
            "source": "kinopoisk",
            "results": results,
            "page": page,
            "total_pages": 1,
            "total_results": len(results),
            "filtered_russian": (category == "russian") if needle else (category != "russian"),
            "sort": sort,
            "media_type": media_type,
            "category": category,
        }

    def test_sync(self) -> dict[str, Any]:
        self.test_calls += 1
        return {
            "ok": True,
            "message": "Кинопоиск доступен, ключ рабочий",
            "sample": len(self.series) + len(self.movies),
        }

    def air_episode(self, kp_id: int, season_number: int, episode_number: int, air_date: str | None = None) -> None:
        data = self.series[int(kp_id)]
        target = None
        for season in data["seasons"]:
            if season["season_number"] == season_number:
                for ep in season["episodes"]:
                    if ep["episode_number"] == episode_number:
                        ep["air_date"] = air_date or date.today().isoformat()
                        target = ep
        if target is None:
            raise AssertionError("episode not found")
        recompute_series_dates(data)




# ---------------------------------------------------------------------------
# Fake Jellyfin
# ---------------------------------------------------------------------------


class FakeJellyfin:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.version = "10.10.5"
        self.server_name = "Test Jellyfin"
        self.down = False
        self.test_calls = 0
        self.test_configs: list[tuple[str, str]] = []
        self.refresh_calls = 0
        self.list_calls = 0
        self.season_list_calls = 0
        self.episode_list_calls = 0
        self.update_calls: list[tuple[str, dict[str, Any]]] = []
        self.image_calls: list[tuple[str, str, bytes, str, int | None]] = []
        self.image_downloads: list[str] = []
        self.image_payload = (b"\xff\xd8\xff\xd9fake-jpeg", "image/jpeg")
        self.image_error: str | None = None

    def _check_down(self) -> None:
        if self.down:
            raise JellyfinError("Не удалось подключиться к Jellyfin (ConnectError). Проверьте адрес и доступность сервера.")

    def add_series(self, item_id: str, name: str, path: str, **extra: Any) -> dict[str, Any]:
        item = {
            "Id": item_id,
            "Name": name,
            "Path": path,
            "Type": "Series",
            "ProviderIds": {},
            **extra,
        }
        self.items.append(item)
        return item

    def add_movie(self, item_id: str, name: str, path: str, **extra: Any) -> dict[str, Any]:
        item = {
            "Id": item_id,
            "Name": name,
            "Path": path,
            "Type": "Movie",
            "ProviderIds": {},
            **extra,
        }
        self.items.append(item)
        return item

    def add_season(self, item_id: str, series_id: str, number: int, name: str, **extra: Any) -> dict[str, Any]:
        item = {
            "Id": item_id,
            "ParentId": series_id,
            "Name": name,
            "IndexNumber": number,
            "Type": "Season",
            **extra,
        }
        self.items.append(item)
        return item

    def add_episode(
        self,
        item_id: str,
        series_id: str,
        season_number: int,
        episode_number: int,
        name: str,
        **extra: Any,
    ) -> dict[str, Any]:
        item = {
            "Id": item_id,
            "ParentId": series_id,
            "Name": name,
            "ParentIndexNumber": season_number,
            "IndexNumber": episode_number,
            "Type": "Episode",
            **extra,
        }
        self.items.append(item)
        return item

    def find(self, item_id: str) -> dict[str, Any] | None:
        for item in self.items:
            if str(item.get("Id")) == str(item_id):
                return item
        return None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> EnvConfig:
    defaults = dict(DEFAULT_SETTINGS)
    defaults["tmdb_api_key"] = "test-tmdb-key"
    return EnvConfig(
        database_path=str(tmp_path / "serialhub-test.db"),
        scheduler_enabled=False,
        images_cache_path=str(tmp_path / "images"),
        defaults=defaults,
    )


@pytest.fixture
def fake_qbit() -> FakeQbit:
    return FakeQbit()


@pytest.fixture
def fake_providers() -> FakeProviders:
    return FakeProviders()


@pytest.fixture
def fake_tmdb() -> FakeTMDB:
    fake = FakeTMDB()
    fake.series[100] = build_series(100, "Химкинские ведьмы")
    fake.series[200] = build_series(200, "Мажор")
    return fake


@pytest.fixture
def fake_kinopoisk() -> FakeKinopoisk:
    fake = FakeKinopoisk()
    fake.series[300] = build_kp_series(300, "Слово пацана")
    fake.series[400] = build_kp_series(400, "Мажор")
    return fake


@pytest.fixture
def fake_jellyfin() -> FakeJellyfin:
    return FakeJellyfin()


@pytest.fixture
def app(
    env: EnvConfig,
    monkeypatch: pytest.MonkeyPatch,
    fake_qbit: FakeQbit,
    fake_providers: FakeProviders,
    fake_tmdb: FakeTMDB,
    fake_kinopoisk: FakeKinopoisk,
    fake_jellyfin: FakeJellyfin,
):
    application = create_app(env, start_scheduler=False)

    def fake_from_settings(cls, settings, overrides=None, *, timeout: float = 15.0):
        fake_qbit.overrides = dict(overrides or {})
        return fake_qbit

    async def fake_get_series(self, tmdb_id: int, *, use_cache: bool = True, media_type: str = "series"):
        return fake_tmdb.get_series_sync(tmdb_id, media_type=media_type)

    async def fake_refresh_air_info(self, tmdb_id: int, *, media_type: str = "series"):
        return fake_tmdb.refresh_sync(tmdb_id, media_type=media_type)

    async def fake_browse(
        self,
        query=None,
        page: int = 1,
        sort: str = "popular",
        media_type: str = "series",
        category: str = "russian",
    ):
        return fake_tmdb.browse_sync(query, page, sort, media_type=media_type, category=category)

    async def fake_tmdb_test(self):
        return fake_tmdb.test_sync()

    async def fake_kp_get_series(self, kp_id: int, *, use_cache: bool = True, media_type: str = "series"):
        return fake_kinopoisk.get_series_sync(kp_id, media_type=media_type)

    async def fake_kp_refresh_air_info(self, kp_id: int, *, media_type: str = "series"):
        return fake_kinopoisk.refresh_sync(kp_id, media_type=media_type)

    async def fake_kp_browse(
        self,
        query=None,
        page: int = 1,
        sort: str = "popular",
        media_type: str = "series",
        category: str = "russian",
    ):
        return fake_kinopoisk.browse_sync(
            query, page, sort, media_type=media_type, category=category
        )

    async def fake_kp_test(self):
        return fake_kinopoisk.test_sync()

    async def fake_jf_test(self):
        fake_jellyfin.test_calls += 1
        fake_jellyfin.test_configs.append((self._url(), self._api_key()))
        fake_jellyfin._check_down()
        return {
            "ok": True,
            "version": fake_jellyfin.version,
            "server_name": fake_jellyfin.server_name,
            "message": f"Jellyfin {fake_jellyfin.version} ({fake_jellyfin.server_name}) на связи",
        }

    async def fake_jf_refresh(self):
        fake_jellyfin._check_down()
        fake_jellyfin.refresh_calls += 1

    async def fake_jf_list(self):
        fake_jellyfin._check_down()
        fake_jellyfin.list_calls += 1
        return copy.deepcopy(
            [item for item in fake_jellyfin.items if item.get("Type") == "Series"]
        )

    async def fake_jf_list_movies(self):
        fake_jellyfin._check_down()
        fake_jellyfin.list_calls += 1
        return copy.deepcopy(
            [item for item in fake_jellyfin.items if item.get("Type") == "Movie"]
        )

    async def fake_jf_seasons(self, series_id: str):
        fake_jellyfin._check_down()
        fake_jellyfin.season_list_calls += 1
        return copy.deepcopy(
            [
                item
                for item in fake_jellyfin.items
                if item.get("Type") == "Season" and str(item.get("ParentId")) == str(series_id)
            ]
        )

    async def fake_jf_episodes(self, series_id: str):
        fake_jellyfin._check_down()
        fake_jellyfin.episode_list_calls += 1
        return copy.deepcopy(
            [
                item
                for item in fake_jellyfin.items
                if item.get("Type") == "Episode" and str(item.get("ParentId")) == str(series_id)
            ]
        )

    async def fake_jf_update(self, item_id: str, fields: dict[str, Any]):
        fake_jellyfin._check_down()
        fake_jellyfin.update_calls.append((str(item_id), copy.deepcopy(fields)))
        item = fake_jellyfin.find(item_id)
        if item is not None:
            item.update(copy.deepcopy(fields))

    async def fake_jf_upload(self, item_id: str, image_type: str, data: bytes, content_type: str, *, index=None):
        fake_jellyfin._check_down()
        fake_jellyfin.image_calls.append((str(item_id), image_type, data, content_type, index))

    async def fake_jf_download(self, url: str, *, max_bytes: int = 12 * 1024 * 1024):
        fake_jellyfin._check_down()
        fake_jellyfin.image_downloads.append(url)
        if fake_jellyfin.image_error:
            raise JellyfinError(fake_jellyfin.image_error)
        return fake_jellyfin.image_payload

    async def fake_rutor_search(self, query: str, client=None, **kwargs):
        del client, kwargs
        return fake_providers.sync_search(query)

    async def fake_prowlarr_search(self, query: str, client=None, **kwargs):
        del client, kwargs
        return fake_providers.sync_search(query)

    monkeypatch.setattr(QBittorrentClient, "from_settings", classmethod(fake_from_settings))
    monkeypatch.setattr(ProviderManager, "search", fake_providers.search)

    async def fake_resolve_magnet(self, release, *, timeout=None):
        del self, timeout
        topic = str(release.id or release.url or "rutracker").split(":")[-1]
        return f"magnet:?xt=urn:btih:{make_hash('rutracker-' + topic)}&dn=serialhub-test"

    monkeypatch.setattr(ProviderManager, "resolve_magnet", fake_resolve_magnet)
    monkeypatch.setattr(TMDBClient, "get_series", fake_get_series)
    monkeypatch.setattr(TMDBClient, "refresh_air_info", fake_refresh_air_info)
    monkeypatch.setattr(TMDBClient, "browse", fake_browse)
    monkeypatch.setattr(TMDBClient, "test_connection", fake_tmdb_test)
    monkeypatch.setattr(KinopoiskClient, "get_series", fake_kp_get_series)
    monkeypatch.setattr(KinopoiskClient, "refresh_air_info", fake_kp_refresh_air_info)
    monkeypatch.setattr(KinopoiskClient, "browse", fake_kp_browse)
    monkeypatch.setattr(KinopoiskClient, "test_connection", fake_kp_test)
    monkeypatch.setattr(RutorProvider, "search", fake_rutor_search)
    monkeypatch.setattr(RuTrackerProvider, "search", fake_prowlarr_search)
    monkeypatch.setattr(MegaPeerProvider, "search", fake_prowlarr_search)
    monkeypatch.setattr(TorrentGalaxyProvider, "search", fake_prowlarr_search)
    monkeypatch.setattr(PirateBayProvider, "search", fake_prowlarr_search)
    monkeypatch.setattr(ProwlarrProvider, "search", fake_prowlarr_search)
    monkeypatch.setattr(JellyfinClient, "test_connection", fake_jf_test)
    monkeypatch.setattr(JellyfinClient, "refresh_library", fake_jf_refresh)
    monkeypatch.setattr(JellyfinClient, "list_series", fake_jf_list)
    monkeypatch.setattr(JellyfinClient, "list_movies", fake_jf_list_movies)
    monkeypatch.setattr(JellyfinClient, "list_seasons", fake_jf_seasons)
    monkeypatch.setattr(JellyfinClient, "list_episodes", fake_jf_episodes)
    monkeypatch.setattr(JellyfinClient, "update_item_metadata", fake_jf_update)
    monkeypatch.setattr(JellyfinClient, "upload_image", fake_jf_upload)
    monkeypatch.setattr(JellyfinClient, "download_image", fake_jf_download)

    application.state.fake_qbit = fake_qbit
    application.state.fake_providers = fake_providers
    application.state.fake_tmdb = fake_tmdb
    application.state.fake_kinopoisk = fake_kinopoisk
    application.state.fake_jellyfin = fake_jellyfin
    return application


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client
