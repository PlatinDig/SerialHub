from __future__ import annotations

import asyncio
import copy
import logging
import time
import uuid
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .config import QUALITY_VALUES
from .db import Database, utcnow
from .providers import (
    LAZY_MAGNET_SOURCES,
    ProviderError,
    ProviderManager,
    Release,
    extract_info_hash,
    format_size,
    infer_media_scope,
    is_animation_metadata,
    magnet_with_title,
)
from .qbittorrent import QBittorrentClient, QBittorrentError, TorrentExistsError
from .release_parser import (
    add_coverage,
    format_ranges,
    missing_ranges,
    normalize_text,
    parse_release,
    release_matches,
    resolve_release_ranges,
)
from .images import ImageCacheError, ImageCacheService
from .kinopoisk import KinopoiskClient, KinopoiskError
from .jellyfin import (
    JellyfinClient,
    JellyfinError,
    build_item_fields,
    match_series_items,
    resolve_image_url,
)
from .localization import (
    compact_seasons,
    has_cyrillic,
    localize_genres,
    russian_episode_name,
    russian_season_name,
)
from .settings import SettingsService
from .tmdb import TMDBClient, TMDBError

logger = logging.getLogger("serialhub.monitor")

MAX_GRABS_PER_CHECK = 5
REFRESH_CACHE_SECONDS = 2.0
# How long API requests are willing to wait for a background refresh. If
# qBittorrent is slow/unavailable the API answers immediately with the last
# known state instead of freezing the UI.
REFRESH_WAIT_SECONDS = 0.2
PROBE_WAIT_SECONDS = 0.3
QBIT_STATUS_TTL = 20.0
QBIT_TIMEOUT_SECONDS = 6.0
SLOW_CALL_SECONDS = 0.8
# Auto sync retries after a download completes: Jellyfin scans the library in
# the background, so the new series item may appear a few seconds later.
JELLYFIN_AUTO_ATTEMPTS = 8
JELLYFIN_AUTO_DELAY = 4.0
JELLYFIN_MANUAL_ATTEMPTS = 3
JELLYFIN_MANUAL_DELAY = 1.0
JELLYFIN_COMPLETED_STATES = {
    "uploading",
    "stalledUP",
    "forcedUP",
    "queuedUP",
    "checkingUP",
    "pausedUP",
    "stoppedUP",
}


class MonitorError(Exception):
    pass


class SubscriptionNotFoundError(MonitorError):
    pass


class DuplicateSubscriptionError(MonitorError):
    pass


class AlreadyDownloadedError(MonitorError):
    pass


class GrabError(MonitorError):
    pass


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_bad_release(title: str) -> bool:
    low = title.lower()
    return any(word in low for word in ("трейлер", "trailer", "тизер", "teaser"))


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _merge_episode_lists(
    old_episodes: Any,
    new_episodes: Any,
) -> list[dict[str, Any]]:
    """Merge episode lists without dropping known air dates or descriptions."""
    merged: dict[int, dict[str, Any]] = {}
    for source in (old_episodes or [], new_episodes or []):
        if not isinstance(source, list):
            continue
        for raw in source:
            if not isinstance(raw, dict):
                continue
            number = _int_or_none(raw.get("episode_number") or raw.get("number"))
            if number is None or number < 1:
                continue
            entry = merged.setdefault(
                number,
                {
                    "episode_number": number,
                    "name": "",
                    "air_date": None,
                    "overview": "",
                },
            )
            for key in ("name", "overview"):
                value = str(raw.get(key) or "").strip()
                if value:
                    entry[key] = value
            air_date = raw.get("air_date")
            if air_date:
                entry["air_date"] = str(air_date)
    return [merged[number] for number in sorted(merged)]


def _merge_seasons_metadata(old_seasons: Any, new_seasons: Any) -> list[dict[str, Any]]:
    """Merge fresh season metadata into stored metadata, keeping details on partial data."""
    old_by_number: dict[int, dict[str, Any]] = {}
    if isinstance(old_seasons, list):
        for raw in old_seasons:
            if not isinstance(raw, dict):
                continue
            number = _int_or_none(raw.get("season_number"))
            if number is not None and number >= 1:
                old_by_number[number] = raw

    merged: list[dict[str, Any]] = []
    if isinstance(new_seasons, list):
        for raw in new_seasons:
            if not isinstance(raw, dict):
                continue
            number = _int_or_none(raw.get("season_number"))
            if number is None or number < 1:
                continue
            old = old_by_number.pop(number, None)
            entry = copy.deepcopy(old) if isinstance(old, dict) else {}
            entry["season_number"] = number
            for key in ("name", "poster_path", "overview"):
                value = raw.get(key)
                if value not in (None, "", []):
                    entry[key] = value
            entry.setdefault("name", "")
            entry.setdefault("poster_path", None)
            entry.setdefault("overview", "")
            episodes = _merge_episode_lists(entry.get("episodes"), raw.get("episodes"))
            entry["episodes"] = episodes
            count = max(
                _int_or_none(entry.get("episode_count")) or 0,
                _int_or_none(raw.get("episode_count")) or 0,
                len(episodes),
            )
            entry["episode_count"] = count
            merged.append(entry)
    for number in sorted(old_by_number):
        merged.append(copy.deepcopy(old_by_number[number]))
    merged.sort(key=lambda item: int(item.get("season_number") or 0))
    return merged


def _merge_next_episode(
    old_next: Any,
    new_next: Any,
    today_iso: str,
) -> dict[str, Any] | None:
    """Choose the most informative next-episode record.

    A provider refresh that temporarily returns no episode or an undated one
    must not wipe a known future air date already stored for the subscription.
    """
    def valid(raw: Any) -> bool:
        return (
            isinstance(raw, dict)
            and bool(raw.get("season_number"))
            and bool(raw.get("episode_number"))
        )

    def dated_future(raw: Any) -> bool:
        return bool(
            valid(raw)
            and raw.get("air_date")
            and str(raw["air_date"]) >= today_iso
        )

    if dated_future(new_next):
        return copy.deepcopy(new_next)
    if dated_future(old_next):
        return copy.deepcopy(old_next)
    if valid(new_next):
        return copy.deepcopy(new_next)
    return None


def _is_legacy_multi_season_download(download: dict[str, Any]) -> bool:
    """Detect a multi-season pack that old versions stored as a single season.

    For example «Праздники [00-04x01-72 из 76]» used to be parsed as S04E01-72
    and marked season 4 episodes 1–72 as covered.  Such a download cannot be
    trusted for coverage: its stored episode list covers one season while the
    release itself spans several seasons.
    """
    episodes = download.get("episodes") or []
    if not isinstance(episodes, list) or not episodes:
        return False
    parsed = parse_release(str(download.get("title") or ""))
    if len(parsed.full_seasons) < 2 or parsed.ranges:
        return False
    stored_seasons: set[int] = set()
    for item in episodes:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        try:
            stored_seasons.add(int(item[0]))
        except (TypeError, ValueError):
            continue
    if len(stored_seasons) != 1:
        return False
    return stored_seasons.issubset(set(parsed.seasons))


class MonitorService:
    def __init__(
        self,
        db: Database,
        settings: SettingsService,
        providers: ProviderManager,
        tmdb: TMDBClient,
        kinopoisk: KinopoiskClient | None = None,
        jellyfin: JellyfinClient | None = None,
        images: ImageCacheService | None = None,
    ):
        self.db = db
        self.settings = settings
        self.providers = providers
        self.tmdb = tmdb
        self.kinopoisk = kinopoisk
        self.jellyfin = jellyfin
        self.images = images
        self.lock = asyncio.Lock()
        self._jellyfin_lock = asyncio.Lock()
        self._jellyfin_tasks: set[asyncio.Task[Any]] = set()
        self._refresh_lock = asyncio.Lock()
        self._last_refresh = 0.0
        self._last_refresh_result: dict[str, Any] | None = None
        self._refresh_slow = False
        self._refresh_task: asyncio.Task[Any] | None = None
        # Reused qBittorrent client (keeps cookies / API key session alive).
        self._qbit_client: Any | None = None
        self._qbit_client_key: tuple[Any, ...] | None = None
        # Cached /api/status probe for qBittorrent.
        self._qbit_status: dict[str, Any] = {"key": None, "at": 0.0, "data": None}
        self._qbit_status_task: asyncio.Task[Any] | None = None
        self._qbit_task_key: tuple[Any, ...] | None = None
        self._qbit_probe_slow = False

    async def close(self) -> None:
        """Stop background tasks and release the shared HTTP client."""
        for attr in ("_refresh_task", "_qbit_status_task"):
            task = getattr(self, attr)
            setattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        jellyfin_tasks = list(self._jellyfin_tasks)
        self._jellyfin_tasks.clear()
        for task in jellyfin_tasks:
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        client = self._qbit_client
        self._qbit_client = None
        self._qbit_client_key = None
        if client is not None:
            close = getattr(client, "aclose", None)
            if callable(close):
                with suppress(Exception):
                    await close()
        if self.jellyfin is not None:
            close = getattr(self.jellyfin, "aclose", None)
            if callable(close):
                with suppress(Exception):
                    await close()

    @staticmethod
    def _qbit_config_key(cfg: dict[str, Any]) -> tuple[Any, ...]:
        return (
            str(cfg.get("qbittorrent_url") or ""),
            str(cfg.get("qbittorrent_username") or ""),
            str(cfg.get("qbittorrent_password") or ""),
            str(cfg.get("qbittorrent_api_key") or ""),
            bool(cfg.get("qbittorrent_verify_ssl", True)),
        )

    async def _qbit_client_for(self, cfg: dict[str, Any]) -> Any:
        key = self._qbit_config_key(cfg)
        if self._qbit_client is not None and self._qbit_client_key == key:
            return self._qbit_client
        old = self._qbit_client
        self._qbit_client = None
        self._qbit_client_key = None
        if old is not None:
            close = getattr(old, "aclose", None)
            if callable(close):
                with suppress(Exception):
                    await close()
        client = QBittorrentClient.from_settings(self.settings, timeout=QBIT_TIMEOUT_SECONDS)
        self._qbit_client = client
        self._qbit_client_key = key
        return client

    def invalidate_qbit_status(self) -> None:
        self._qbit_status = {"key": None, "at": 0.0, "data": None}
        self._qbit_probe_slow = False

    async def _run_qbit_probe(self, key: tuple[Any, ...], cfg: dict[str, Any]) -> None:
        started = time.monotonic()
        try:
            client = await self._qbit_client_for(cfg)
            info = await client.test_connection()
            data: dict[str, Any] = {
                "configured": True,
                "ok": True,
                "version": info.get("version"),
                "error": None,
            }
        except QBittorrentError as exc:
            data = {"configured": True, "ok": False, "version": None, "error": str(exc)}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("qBittorrent status probe failed: %s", exc)
            data = {
                "configured": True,
                "ok": False,
                "version": None,
                "error": f"Не удалось проверить qBittorrent: {exc}",
            }
        elapsed = time.monotonic() - started
        if self._qbit_task_key == key:
            self._qbit_status = {"key": key, "at": time.monotonic(), "data": data}
            self._qbit_probe_slow = elapsed > SLOW_CALL_SECONDS or not data["ok"]

    async def qbit_status(self, *, wait: float = PROBE_WAIT_SECONDS) -> dict[str, Any]:
        """Cached qBittorrent status that never blocks the UI for long."""
        cfg = self.settings.effective()
        key = self._qbit_config_key(cfg)
        cached = self._qbit_status
        now = time.monotonic()
        if cached["data"] is not None and cached["key"] == key and now - cached["at"] < QBIT_STATUS_TTL:
            return dict(cached["data"])
        task = self._qbit_status_task
        if task is None or task.done() or self._qbit_task_key != key:
            self._qbit_task_key = key
            self._qbit_status_task = asyncio.create_task(
                self._run_qbit_probe(key, cfg), name="serialhub-qbit-status"
            )
            task = self._qbit_status_task
        if wait > 0 and not self._qbit_probe_slow:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=wait)
            if not task.done():
                # Don't make every following poll wait again while the probe is slow.
                self._qbit_probe_slow = True
        cached = self._qbit_status
        if cached["data"] is not None and cached["key"] == key:
            return dict(cached["data"])
        return {"configured": True, "ok": False, "version": None, "error": None}

    # ------------------------------------------------------------------
    # Jellyfin metadata sync
    # ------------------------------------------------------------------

    def _schedule_jellyfin_sync(self, sub_id: int) -> None:
        task = asyncio.create_task(
            self._run_jellyfin_sync(sub_id), name=f"serialhub-jellyfin-{sub_id}"
        )
        self._jellyfin_tasks.add(task)
        task.add_done_callback(self._jellyfin_tasks.discard)

    async def _run_jellyfin_sync(self, sub_id: int) -> None:
        try:
            await self.sync_jellyfin_subscription(
                sub_id,
                refresh_library=True,
                attempts=JELLYFIN_AUTO_ATTEMPTS,
                delay=JELLYFIN_AUTO_DELAY,
                manual=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Jellyfin auto sync crashed for subscription %s", sub_id)

    async def sync_jellyfin_now(self, sub_id: int) -> dict[str, Any]:
        """Manual sync triggered by the UI: rescans the library and retries a few times."""
        return await self.sync_jellyfin_subscription(
            sub_id,
            refresh_library=True,
            attempts=JELLYFIN_MANUAL_ATTEMPTS,
            delay=JELLYFIN_MANUAL_DELAY,
            manual=True,
        )

    async def _load_jellyfin_details(self, sub: dict[str, Any]) -> dict[str, Any] | None:
        source = self._sub_source(sub)
        media_type = sub.get("media_type") or "series"
        try:
            if (
                source == "kinopoisk"
                and sub.get("kinopoisk_id")
                and self.kinopoisk is not None
                and self.kinopoisk.is_configured()
            ):
                return await self.kinopoisk.get_series(
                    int(sub["kinopoisk_id"]), media_type=media_type
                )
            if source == "tmdb" and sub.get("tmdb_id") and self.tmdb.is_configured():
                return await self.tmdb.get_series(
                    int(sub["tmdb_id"]), media_type=media_type
                )
        except (TMDBError, KinopoiskError) as exc:
            logger.info("Jellyfin metadata refresh failed for %s: %s", sub.get("title"), exc.message)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Jellyfin metadata refresh crashed for %s", sub.get("title"))
        return None

    @staticmethod
    def _apply_details_to_sub(
        sub: dict[str, Any],
        details: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        meta = copy.deepcopy(sub.get("metadata") or {})
        is_movie = (sub.get("media_type") or "series") == "movie"
        seasons = [] if is_movie else compact_seasons(details)
        if not details:
            return {**sub, "metadata": meta}, ([] if is_movie else list(meta.get("seasons") or []))
        for key in (
            "overview",
            "genres",
            "first_air_date",
            "release_date",
            "runtime",
            "backdrop_path",
            "vote_average",
            "status",
            "status_label",
            "networks",
        ):
            value = details.get(key)
            if value in (None, "", []):
                continue
            meta[key] = localize_genres(value) if key == "genres" else value
        if is_animation_metadata(details):
            meta["is_animation"] = True
        elif details.get("genres") and "is_animation" in meta:
            meta["is_animation"] = False
        if is_movie:
            meta["seasons"] = []
        elif seasons:
            meta["seasons"] = seasons
        else:
            seasons = list(meta.get("seasons") or [])

        title = str(sub.get("title") or "").strip()
        detail_title = str(details.get("title") or "").strip()
        if detail_title and (not title or has_cyrillic(detail_title) or not has_cyrillic(title)):
            title = detail_title
        updated = {
            **sub,
            "title": title,
            "original_title": details.get("original_title") or sub.get("original_title"),
            "year": details.get("year") or sub.get("year"),
            "poster_path": details.get("poster_path") or sub.get("poster_path"),
            "metadata": meta,
        }
        return updated, seasons

    @staticmethod
    def _as_int(value: Any) -> int | None:
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    async def sync_jellyfin_subscription(
        self,
        sub_id: int,
        *,
        refresh_library: bool = False,
        attempts: int = 1,
        delay: float = 0.0,
        manual: bool = True,
    ) -> dict[str, Any]:
        """Apply Russian title, genres, seasons, episodes and posters to Jellyfin."""
        if self.jellyfin is None or not self.jellyfin.is_configured():
            return {
                "ok": False,
                "error": "Jellyfin не настроен: укажите адрес и API-ключ в настройках.",
            }
        async with self._jellyfin_lock:
            sub = self.db.get_subscription(sub_id)
            if not sub:
                raise SubscriptionNotFoundError("Подписка не найдена")
            downloads = self.db.list_downloads(sub_id)
            match_sub = {**sub, "downloads": downloads}
            media_type = sub.get("media_type") or "series"
            is_movie = media_type == "movie"

            def remember(payload: dict[str, Any]) -> None:
                meta = copy.deepcopy(sub.get("metadata") or {})
                meta["jellyfin"] = payload
                self.db.update_subscription(sub_id, {"metadata": meta})
                sub["metadata"] = meta

            try:
                if refresh_library:
                    await self.jellyfin.refresh_library()
                details = await self._load_jellyfin_details(sub)
                if details:
                    effective_sub, seasons = self._apply_details_to_sub(sub, details)
                    self.db.update_subscription(
                        sub_id,
                        {
                            "metadata": effective_sub["metadata"],
                            "poster_path": effective_sub.get("poster_path"),
                        },
                    )
                    sub = effective_sub
                    match_sub = {**sub, "downloads": downloads}
                else:
                    seasons = list((sub.get("metadata") or {}).get("seasons") or [])

                matched: list[dict[str, Any]] = []
                for attempt in range(max(1, int(attempts))):
                    if is_movie:
                        items = await self.jellyfin.list_movies()
                    else:
                        items = await self.jellyfin.list_series()
                    matched = match_series_items(items, match_sub)
                    if matched:
                        break
                    if attempt + 1 < int(attempts) and delay > 0:
                        await asyncio.sleep(delay)
                if not matched:
                    error = (
                        "Фильм пока не найден в библиотеке Jellyfin. Убедитесь, что папка загрузок "
                        "добавлена в медиатеку «Фильмы», и запустите сканирование."
                        if is_movie
                        else "Сериал пока не найден в библиотеке Jellyfin. Убедитесь, что папка загрузок "
                        "добавлена в медиатеку «Сериалы», и запустите сканирование."
                    )
                    previous = (sub.get("metadata") or {}).get("jellyfin") or {}
                    remember({"ok": False, "error": error, "found": 0, "checked_at": utcnow()})
                    if manual or previous.get("error") != error:
                        self.db.add_event(
                            "error",
                            f"Jellyfin: не удалось применить метаданные для «{sub['title']}» — {error}",
                            sub_id,
                        )
                    return {"ok": False, "error": error, "found": 0}

                fields = build_item_fields(sub, details)
                warnings: list[str] = []
                image_cache: dict[tuple[str, str], tuple[bytes, str] | None] = {}

                async def fetch_image(
                    raw_path: Any,
                    *,
                    size: str,
                    label: str,
                ) -> tuple[bytes, str] | None:
                    value = str(raw_path or "").strip()
                    if not value:
                        return None
                    key = (value, size)
                    if key in image_cache:
                        return image_cache[key]
                    url = resolve_image_url(value, size=size)
                    if not url:
                        image_cache[key] = None
                        return None
                    try:
                        if self.images is not None:
                            data_and_type = await self.images.get(
                                value,
                                size=size,
                                fetcher=lambda target: self.jellyfin.download_image(target),
                            )
                        else:
                            data_and_type = await self.jellyfin.download_image(url)
                    except (JellyfinError, ImageCacheError) as exc:
                        message = getattr(exc, "message", None) or str(exc)
                        warnings.append(f"{label} не загружен: {message}")
                        image_cache[key] = None
                        return None
                    image_cache[key] = data_and_type
                    return data_and_type

                ordered_seasons = sorted(
                    (season for season in seasons if self._as_int(season.get("season_number"))),
                    key=lambda season: int(season["season_number"]),
                    reverse=True,
                )
                season_poster_path: str | None = None
                season_poster_number: int | None = None
                for season in ordered_seasons:
                    poster_candidate = str(season.get("poster_path") or "").strip()
                    if poster_candidate:
                        season_poster_path = poster_candidate
                        season_poster_number = int(season["season_number"])
                        break

                candidates: list[tuple[str, str, bool]] = []
                if season_poster_path:
                    candidates.append((season_poster_path, "Постер последнего сезона", True))
                series_poster = str(sub.get("poster_path") or "").strip()
                if series_poster and series_poster != (season_poster_path or ""):
                    candidates.append((series_poster, "Постер", False))
                if not candidates:
                    warnings.append("Постер не задан у фильма." if is_movie else "Постер не задан у сериала.")

                poster_bytes: bytes | None = None
                poster_type = ""
                used_season_poster = False
                for raw_path, label, is_season in candidates:
                    result = await fetch_image(raw_path, size="w780", label=label)
                    if result is not None:
                        poster_bytes, poster_type = result
                        used_season_poster = is_season
                        break

                backdrop_result = await fetch_image(
                    (sub.get("metadata") or {}).get("backdrop_path"),
                    size="w1280",
                    label="Фон",
                )
                backdrop_bytes, backdrop_type = backdrop_result if backdrop_result else (None, "")

                seasons_by_number = {
                    int(season["season_number"]): season
                    for season in seasons
                    if self._as_int(season.get("season_number"))
                }

                applied_items: list[dict[str, Any]] = []
                seasons_localized = 0
                episodes_localized = 0
                for item in matched:
                    item_id = str(item.get("Id") or item.get("id"))
                    await self.jellyfin.update_item_metadata(item_id, fields)
                    if poster_bytes:
                        await self.jellyfin.upload_image(
                            item_id, "Primary", poster_bytes, poster_type
                        )
                    if backdrop_bytes:
                        await self.jellyfin.upload_image(
                            item_id, "Backdrop", backdrop_bytes, backdrop_type, index=0
                        )
                    applied_items.append(
                        {"id": item_id, "name": item.get("Name") or item.get("name") or ""}
                    )

                    season_items: list[dict[str, Any]] = []
                    if not is_movie:
                        try:
                            season_items = await self.jellyfin.list_seasons(item_id)
                        except JellyfinError as exc:
                            warnings.append(f"Сезоны Jellyfin не получены: {exc.message}")
                    for season_item in season_items:
                        season_id = str(season_item.get("Id") or season_item.get("id") or "").strip()
                        number = self._as_int(
                            season_item.get("IndexNumber")
                            if season_item.get("IndexNumber") is not None
                            else season_item.get("ParentIndexNumber")
                        )
                        if not season_id or number is None or number < 1:
                            continue
                        season_meta = seasons_by_number.get(number) or {}
                        season_fields: dict[str, Any] = {
                            "Name": russian_season_name(number, season_meta.get("name"))
                        }
                        overview = str(season_meta.get("overview") or "").strip()
                        if overview and has_cyrillic(overview):
                            season_fields["Overview"] = overview[:4000]
                        await self.jellyfin.update_item_metadata(season_id, season_fields)
                        seasons_localized += 1
                        season_poster = str(season_meta.get("poster_path") or "").strip()
                        if season_poster:
                            season_image = await fetch_image(
                                season_poster,
                                size="w780",
                                label=f"Постер сезона {number}",
                            )
                            if season_image is not None:
                                await self.jellyfin.upload_image(
                                    season_id, "Primary", season_image[0], season_image[1]
                                )

                    episode_items: list[dict[str, Any]] = []
                    if not is_movie:
                        try:
                            episode_items = await self.jellyfin.list_episodes(item_id)
                        except JellyfinError as exc:
                            warnings.append(f"Серии Jellyfin не получены: {exc.message}")
                    for episode_item in episode_items:
                        episode_id = str(episode_item.get("Id") or episode_item.get("id") or "").strip()
                        season_number = self._as_int(episode_item.get("ParentIndexNumber"))
                        episode_number = self._as_int(episode_item.get("IndexNumber"))
                        if not episode_id or season_number is None or episode_number is None:
                            continue
                        if season_number < 1 or episode_number < 1:
                            continue
                        episode_meta: dict[str, Any] = {}
                        season_meta = seasons_by_number.get(season_number) or {}
                        for candidate_ep in season_meta.get("episodes") or []:
                            if self._as_int(candidate_ep.get("episode_number")) == episode_number:
                                episode_meta = candidate_ep
                                break
                        episode_fields: dict[str, Any] = {
                            "Name": russian_episode_name(episode_number, episode_meta.get("name"))
                        }
                        ep_overview = str(episode_meta.get("overview") or "").strip()
                        if ep_overview and has_cyrillic(ep_overview):
                            episode_fields["Overview"] = ep_overview[:4000]
                        await self.jellyfin.update_item_metadata(episode_id, episode_fields)
                        episodes_localized += 1
            except JellyfinError as exc:
                error = str(exc)
                previous = (sub.get("metadata") or {}).get("jellyfin") or {}
                remember({"ok": False, "error": error, "found": 0, "checked_at": utcnow()})
                if manual or previous.get("error") != error:
                    self.db.add_event(
                        "error",
                        f"Jellyfin: не удалось применить метаданные для «{sub['title']}» — {error}",
                        sub_id,
                    )
                return {"ok": False, "error": error, "found": 0}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Jellyfin metadata sync failed for %s", sub_id)
                error = f"Ошибка обращения к Jellyfin ({exc.__class__.__name__})"
                previous = (sub.get("metadata") or {}).get("jellyfin") or {}
                remember({"ok": False, "error": error, "found": 0, "checked_at": utcnow()})
                if manual or previous.get("error") != error:
                    self.db.add_event(
                        "error",
                        f"Jellyfin: не удалось применить метаданные для «{sub['title']}» — {error}",
                        sub_id,
                    )
                return {"ok": False, "error": error, "found": 0}

            applied_at = utcnow()
            result_payload = {
                "ok": True,
                "found": len(applied_items),
                "items": applied_items,
                "title": fields.get("Name"),
                "poster": bool(poster_bytes),
                "season_poster": bool(used_season_poster),
                "poster_season": season_poster_number if used_season_poster else None,
                "backdrop": bool(backdrop_bytes),
                "seasons_localized": seasons_localized,
                "episodes_localized": episodes_localized,
                "warnings": warnings,
                "applied_at": applied_at,
                "checked_at": applied_at,
            }
            remember(result_payload)
            pieces = ["название", "год", "описание"]
            if poster_bytes:
                pieces.append(
                    f"постер сезона {season_poster_number}"
                    if used_season_poster
                    else "постер"
                )
            if backdrop_bytes:
                pieces.append("фон")
            if seasons_localized:
                pieces.append(f"сезонов: {seasons_localized}")
            if episodes_localized:
                pieces.append(f"серий: {episodes_localized}")
            self.db.add_event(
                "jellyfin",
                f"Jellyfin: метаданные применены для «{sub['title']}» — {', '.join(pieces)}"
                f" (карточек: {len(applied_items)})",
                sub_id,
            )
            logger.info(
                "Applied Jellyfin metadata for subscription %s to %s item(s)",
                sub_id,
                len(applied_items),
            )
            return {"ok": True, **result_payload}

    # ------------------------------------------------------------------
    # Creation / subscription management
    # ------------------------------------------------------------------

    def _repair_legacy_coverage(self, sub: dict[str, Any]) -> bool:
        """Rebuild covered episodes if a legacy multi-season pack polluted it."""
        sub_id = int(sub["id"])
        downloads = self.db.list_downloads(sub_id)
        legacy_ids = {
            int(download["id"])
            for download in downloads
            if _is_legacy_multi_season_download(download)
        }
        if not legacy_ids:
            return False
        ranges: list[list[int]] = []
        for download in downloads:
            if int(download["id"]) in legacy_ids:
                self.db.update_download(download["id"], {"episodes": []})
                continue
            for item in download.get("episodes") or []:
                if not isinstance(item, (list, tuple)) or len(item) < 3:
                    continue
                try:
                    ranges.append([int(item[0]), int(item[1]), int(item[2])])
                except (TypeError, ValueError):
                    continue
        covered = add_coverage({}, ranges)
        self.db.update_subscription(sub_id, {"covered": covered})
        sub["covered"] = covered
        self.db.add_event(
            "info",
            f"Исправлено покрытие серий для «{sub['title']}»: мног-сезонная раздача "
            "больше не считается одним сезоном.",
            sub_id,
        )
        return True

    def repair_legacy_coverage(self) -> int:
        """Repair all subscriptions affected by the old multi-season parsing bug."""
        repaired = 0
        for sub in self.db.list_subscriptions():
            if self._repair_legacy_coverage(sub):
                repaired += 1
        return repaired

    @staticmethod
    def _sub_source(sub: dict[str, Any]) -> str:
        source = sub.get("metadata_source")
        if source in {"tmdb", "kinopoisk"}:
            return source
        return "kinopoisk" if sub.get("kinopoisk_id") and not sub.get("tmdb_id") else "tmdb"

    def _find_existing(
        self,
        provider: str,
        provider_id: int | None,
        search_query: str,
        media_type: str = "series",
    ) -> dict[str, Any] | None:
        subs = self.db.list_subscriptions()
        if provider_id is not None:
            id_field = "kinopoisk_id" if provider == "kinopoisk" else "tmdb_id"
            for sub in subs:
                if (
                    self._sub_source(sub) == provider
                    and sub.get(id_field) == provider_id
                    and (sub.get("media_type") or "series") == media_type
                ):
                    return sub
            return None
        normalized = normalize_text(search_query)
        for sub in subs:
            if (sub.get("media_type") or "series") != media_type:
                continue
            candidates = {
                normalize_text(sub.get("search_query") or ""),
                normalize_text(sub.get("title") or ""),
            }
            if normalized and normalized in candidates:
                return sub
        return None

    async def create_subscription(self, data: dict[str, Any], release: Release | None = None) -> tuple[dict[str, Any], bool, dict[str, Any] | None]:
        """Create a subscription or reuse an existing one for the same series.

        Returns (subscription, created, check_summary).
        If `release` is given it is downloaded immediately. Otherwise an
        initial monitor check is run synchronously and grabs the best releases.
        """
        quality = data.get("quality") or "1080p"
        if quality not in QUALITY_VALUES:
            raise MonitorError("Недопустимое значение качества")
        min_seeders = max(0, int(data.get("min_seeders", 1)))
        provider = data.get("metadata_source")
        if provider not in {"tmdb", "kinopoisk"}:
            provider = (
                "kinopoisk"
                if data.get("kinopoisk_id") is not None and data.get("tmdb_id") is None
                else "tmdb"
            )
        provider_id = data.get("kinopoisk_id") if provider == "kinopoisk" else data.get("tmdb_id")
        media_type = data.get("media_type") or "series"
        if media_type not in {"series", "movie"}:
            media_type = "series"
        is_movie = media_type == "movie"
        search_query = (data.get("search_query") or data.get("title") or "").strip()
        title = (data.get("title") or search_query).strip()
        if not title:
            raise MonitorError("Не указано название фильма" if is_movie else "Не указано название сериала")
        if release and not search_query:
            search_query = title

        async with self.lock:
            existing = self._find_existing(provider, provider_id, search_query, media_type)
            if existing and release is not None:
                sub = await self._add_release_to_existing_locked(existing, release)
                return sub, False, None
            if existing and release is None:
                raise DuplicateSubscriptionError(
                    "Этот фильм уже отслеживается" if is_movie else "Этот сериал уже отслеживается"
                )

            parsed_seasons = release.parsed.seasons if (release and not is_movie) else []
            seasons = data.get("seasons")
            if is_movie:
                seasons = []
            elif seasons is None:
                seasons = parsed_seasons
            seasons = sorted({int(s) for s in (seasons or []) if int(s) >= 1})

            metadata = copy.deepcopy(data.get("metadata") or {})
            if is_movie:
                metadata.setdefault("media_type", "movie")
            sub = self.db.create_subscription(
                {
                    "title": title,
                    "original_title": data.get("original_title"),
                    "tmdb_id": data.get("tmdb_id") if provider == "tmdb" else None,
                    "kinopoisk_id": data.get("kinopoisk_id") if provider == "kinopoisk" else None,
                    "metadata_source": provider,
                    "media_type": media_type,
                    "year": data.get("year"),
                    "poster_path": data.get("poster_path"),
                    "search_query": search_query or title,
                    "seasons": seasons,
                    "quality": quality,
                    "min_seeders": min_seeders,
                    "monitored": bool(data.get("monitored", True)),
                    "metadata": metadata,
                }
            )
            self.db.add_event(
                "subscribe",
                f"Фильм добавлен в отслеживание: «{title}»"
                if is_movie
                else f"Сериал добавлен в отслеживание: «{title}»",
                sub["id"],
            )

            if release is not None:
                try:
                    await self._grab_release_locked(sub, release, resolved_ranges=None)
                except Exception:
                    # A manual subscription must not exist if its initial grab failed.
                    self.db.delete_subscription(sub["id"])
                    raise
                sub = self.db.get_subscription(sub["id"]) or sub
                return sub, True, None

            summary = await self._check_locked(sub, manual=True, initial=True, refresh_meta=False)
            sub = self.db.get_subscription(sub["id"]) or sub
            return sub, True, summary

    async def _add_release_to_existing_locked(self, sub: dict[str, Any], release: Release) -> dict[str, Any]:
        parsed_seasons = set() if (sub.get("media_type") or "series") == "movie" else set(release.parsed.seasons)
        if parsed_seasons:
            if sub["seasons"]:  # [] means all seasons, keep it that way
                merged = sorted(set(sub["seasons"]) | parsed_seasons)
                if merged != sub["seasons"]:
                    self.db.update_subscription(sub["id"], {"seasons": merged})
                    sub["seasons"] = merged
        try:
            await self._grab_release_locked(sub, release, resolved_ranges=None)
        except Exception:
            raise
        return self.db.get_subscription(sub["id"]) or sub

    async def grab_release(self, sub_id: int, release: Release) -> dict[str, Any]:
        async with self.lock:
            sub = self.db.get_subscription(sub_id)
            if not sub:
                raise SubscriptionNotFoundError("Подписка не найдена")
            return await self._grab_release_locked(sub, release, resolved_ranges=None)

    def _record_error(self, sub: dict[str, Any], message: str, *, manual: bool) -> None:
        should_log = manual or sub.get("last_status") != "error" or sub.get("last_error") != message
        if should_log:
            self.db.add_event("error", f"Ошибка проверки «{sub['title']}»: {message}", sub["id"])

    async def _grab_release_locked(
        self,
        sub: dict[str, Any],
        release: Release,
        *,
        resolved_ranges: list[list[int]] | None = None,
    ) -> dict[str, Any]:
        sub_id = int(sub["id"])
        info_hash = (release.info_hash or "").lower() or None
        existing = self.db.find_download_by_release(release.id, info_hash)
        if existing is not None:
            raise AlreadyDownloadedError("Эта раздача уже была добавлена ранее")

        if release.source in LAZY_MAGNET_SOURCES and not release.magnet:
            # RuTracker and MegaPeer expose only the topic page in search
            # results. Resolve the magnet server-side (only configured
            # base/mirror hosts are requested) before handing it to qBittorrent.
            label = release.source_label or release.source
            try:
                resolved_magnet = await self.providers.resolve_magnet(release)
            except ProviderError as exc:
                self.db.add_event(
                    "error",
                    f"Не удалось получить magnet {label} для «{release.title}»: {exc}",
                    sub_id,
                )
                raise GrabError(f"{label}: {exc}") from exc
            release.magnet = magnet_with_title(resolved_magnet, release.title) or resolved_magnet
            release.info_hash = extract_info_hash(release.magnet) or release.info_hash

        fetch_url = release.fetch_url
        if not fetch_url:
            raise GrabError("У раздачи нет magnet-ссылки или URL для скачивания")
        # Rutor magnets carry "dn=rutor.info"; rewrite it so qBittorrent (and
        # therefore Jellyfin) sees the real release name instead.
        fetch_url = magnet_with_title(fetch_url, release.title) or fetch_url

        media_type = sub.get("media_type") or "series"
        is_movie = media_type == "movie"
        if is_movie:
            resolved: list[list[int]] = []
        else:
            resolved = (
                [list(map(int, r)) for r in resolved_ranges]
                if resolved_ranges is not None
                else resolve_release_ranges(release.parsed, sub.get("metadata") or {})
            )

        cfg = self.settings.effective()
        base_tags = str(cfg.get("qbittorrent_tags") or "")
        qbit_tag = f"serialhub-{sub_id}-{uuid.uuid4().hex[:8]}"
        tags = ",".join(part for part in ("serialhub", base_tags) if part)
        client = await self._qbit_client_for(cfg)
        try:
            torrent = await client.add_torrent(
                url=fetch_url,
                tag=qbit_tag,
                save_path=str(cfg.get("qbittorrent_save_path") or ""),
                category=str(cfg.get("qbittorrent_category") or ""),
                tags=tags,
            )
        except TorrentExistsError as exc:
            self.db.add_event("error", f"Не удалось добавить «{release.title}» в qBittorrent: {exc}", sub_id)
            raise GrabError(str(exc)) from exc
        except QBittorrentError as exc:
            self.db.add_event("error", f"Не удалось добавить «{release.title}» в qBittorrent: {exc}", sub_id)
            raise GrabError(str(exc)) from exc

        if not info_hash and torrent and torrent.get("hash"):
            info_hash = str(torrent["hash"]).lower()
        if info_hash:
            duplicate = self.db.find_download_by_hash(info_hash)
            if duplicate is not None:
                raise AlreadyDownloadedError("Эта раздача уже была добавлена ранее")

        added_at = utcnow()
        qbit_fields = _qbit_fields(torrent) if torrent else {}
        download = self.db.add_download(
            {
                "subscription_id": sub_id,
                "release_id": release.id,
                "info_hash": info_hash,
                "title": release.title,
                "source": release.source,
                "source_label": release.source_label,
                "url": release.url,
                "magnet": release.magnet,
                "download_url": release.download_url,
                "size_bytes": release.size_bytes,
                "quality": release.quality,
                "episodes": resolved,
                "qbit_tag": qbit_tag,
                "added_at": added_at,
            }
        )
        if qbit_fields:
            qbit_fields["qbit_updated_at"] = added_at
            self.db.update_download(download["id"], qbit_fields)
            download = self.db.get_download(download["id"]) or download

        if is_movie:
            current = self.db.get_subscription(sub_id) or sub
            meta = copy.deepcopy(current.get("metadata") or {})
            meta["movie_downloaded"] = True
            meta["movie_download_id"] = download["id"]
            self.db.update_subscription(
                sub_id,
                {
                    "metadata": meta,
                    "last_status": "ok",
                    "last_error": None,
                    "last_checked_at": added_at,
                },
            )
            sub["metadata"] = meta
        elif resolved:
            current = self.db.get_subscription(sub_id) or sub
            covered = add_coverage(current.get("covered") or {}, resolved)
            self.db.update_subscription(
                sub_id,
                {"covered": covered, "last_status": "ok", "last_error": None, "last_checked_at": added_at},
            )
            sub["covered"] = covered
        else:
            self.db.update_subscription(
                sub_id, {"last_status": "ok", "last_error": None, "last_checked_at": added_at}
            )

        episode_label = (
            format_ranges(resolved)
            if resolved
            else ("фильм" if is_movie else "без разбивки по сериям")
        )
        self.db.add_event(
            "grab",
            f"Добавлено в qBittorrent: «{release.title}» — {episode_label}, {format_size(release.size_bytes)}",
            sub_id,
        )
        logger.info("Grabbed %s for subscription %s (%s)", release.title, sub_id, episode_label)
        await self._cleanup_old_torrents(
            sub_id,
            new_download=download,
            new_ranges=resolved,
            client=client,
        )
        return download

    async def _cleanup_old_torrents(
        self,
        sub_id: int,
        *,
        new_download: dict[str, Any],
        new_ranges: list[list[int]],
        client: Any,
    ) -> None:
        """Remove superseded torrents of the same subscription from qBittorrent.

        Completed torrents are always removed (files stay on disk for
        Jellyfin). Incomplete torrents are removed only when the new release
        covers all of their episodes, so parallel per-episode grabs in one
        check are not cancelled.
        """
        old_downloads = [
            old
            for old in self.db.list_downloads(sub_id)
            if int(old.get("id") or 0) != int(new_download.get("id") or 0)
            and str(old.get("qbit_state") or "") not in {"replaced", "not_found"}
        ]
        if not old_downloads:
            return
        torrents: list[dict[str, Any]] | None = None
        try:
            # Fetch every torrent: subscriptions may use a custom tag setting,
            # and matching by hash/tag is enough to find the old ones.
            torrents = await client.torrents_info()
        except QBittorrentError:
            torrents = None
        by_hash: dict[str, dict[str, Any]] = {}
        by_tag: dict[str, dict[str, Any]] = {}
        for torrent in torrents or []:
            info_hash = str(torrent.get("hash") or "").lower()
            if info_hash:
                by_hash[info_hash] = torrent
            for tag in str(torrent.get("tags") or "").split(","):
                clean_tag = tag.strip()
                if clean_tag:
                    by_tag[clean_tag] = torrent

        new_covered = add_coverage({}, new_ranges) if new_ranges else {}
        sub = self.db.get_subscription(sub_id) or {}
        is_movie = (sub.get("media_type") or "series") == "movie"
        to_delete: list[tuple[dict[str, Any], str]] = []
        for old in old_downloads:
            old_hash = str(old.get("info_hash") or "").lower()
            torrent = by_hash.get(old_hash) if old_hash else None
            if torrent is None and old.get("qbit_tag"):
                torrent = by_tag.get(str(old["qbit_tag"]).strip())
            if torrents is not None and torrent is None:
                # Already absent from qBittorrent — nothing to delete there.
                continue
            state = str(
                (torrent or {}).get("state")
                or old.get("qbit_state")
                or ""
            )
            completed = state in JELLYFIN_COMPLETED_STATES
            old_episodes = old.get("episodes") or []
            covered = bool(
                is_movie
                or (
                    new_ranges
                    and old_episodes
                    and not missing_ranges(old_episodes, new_covered)
                )
            )
            if not completed and not covered:
                continue
            delete_hash = str((torrent or {}).get("hash") or old_hash or "").lower()
            if not delete_hash:
                continue
            to_delete.append((old, delete_hash))
        if not to_delete:
            return
        hashes = [hash_value for _, hash_value in to_delete]
        try:
            await client.delete_torrents(hashes, delete_files=False)
        except QBittorrentError as exc:
            self.db.add_event(
                "error",
                f"Не удалось удалить старые раздачи из qBittorrent: {exc}",
                sub_id,
            )
            return
        now = utcnow()
        for old, _ in to_delete:
            self.db.update_download(
                old["id"],
                {"qbit_state": "replaced", "qbit_updated_at": now},
            )
            self.db.add_event(
                "info",
                f"Старый торрент удалён из qBittorrent (файлы сохранены): «{old['title']}»",
                sub_id,
            )

    # ------------------------------------------------------------------
    # Monitoring
    # ------------------------------------------------------------------

    def _is_due(self, sub: dict[str, Any], interval_minutes: int) -> bool:
        if not sub.get("monitored"):
            return False
        last = _parse_iso(sub.get("last_checked_at"))
        if last is None:
            return True
        return datetime.now(timezone.utc) - last >= timedelta(minutes=interval_minutes)

    async def check_subscription(self, sub_id: int, *, manual: bool = False) -> dict[str, Any]:
        async with self.lock:
            return await self._check_locked_by_id(sub_id, manual=manual, initial=False, refresh_meta=True)

    async def _check_locked_by_id(
        self, sub_id: int, *, manual: bool, initial: bool, refresh_meta: bool
    ) -> dict[str, Any]:
        sub = self.db.get_subscription(sub_id)
        if not sub:
            raise SubscriptionNotFoundError("Подписка не найдена")
        return await self._check_locked(sub, manual=manual, initial=initial, refresh_meta=refresh_meta)

    async def _check_locked(
        self,
        sub: dict[str, Any],
        *,
        manual: bool,
        initial: bool,
        refresh_meta: bool,
    ) -> dict[str, Any]:
        sub_id = int(sub["id"])
        title = sub["title"]
        started = time.monotonic()

        # 0. Repair coverage polluted by an old multi-season pack misparse.
        self._repair_legacy_coverage(sub)

        # 1. Refresh air dates / next episode from the metadata provider (best effort).
        if refresh_meta:
            source = self._sub_source(sub)
            media_type = sub.get("media_type") or "series"
            air = None
            try:
                if (
                    source == "kinopoisk"
                    and sub.get("kinopoisk_id")
                    and self.kinopoisk is not None
                    and self.kinopoisk.is_configured()
                ):
                    air = await self.kinopoisk.refresh_air_info(
                        int(sub["kinopoisk_id"]), media_type=media_type
                    )
                elif source == "tmdb" and sub.get("tmdb_id") and self.tmdb.is_configured():
                    air = await self.tmdb.refresh_air_info(
                        int(sub["tmdb_id"]), media_type=media_type
                    )
            except (TMDBError, KinopoiskError) as exc:
                logger.info("Metadata refresh failed for %s: %s", title, exc.message)
            if air:
                meta = copy.deepcopy(sub.get("metadata") or {})
                today_iso = date.today().isoformat()
                meta["next_episode_to_air"] = _merge_next_episode(
                    meta.get("next_episode_to_air"),
                    air.get("next_episode_to_air"),
                    today_iso,
                )
                last = air.get("last_episode_to_air")
                meta["last_episode_to_air"] = last or meta.get("last_episode_to_air")
                meta["status_label"] = air.get("status_label") or meta.get("status_label")
                for extra_key in ("overview", "vote_average", "backdrop_path", "runtime"):
                    extra_value = air.get(extra_key)
                    if extra_value not in (None, "", []):
                        meta[extra_key] = extra_value
                air_counts = air.get("season_episode_counts")
                if isinstance(air_counts, dict) and air_counts:
                    counts = dict(meta.get("season_episode_counts") or {})
                    for season_key, value in air_counts.items():
                        number = _int_or_none(value)
                        if number is None or number < 0:
                            number = 0
                        previous = _int_or_none(counts.get(season_key)) or 0
                        if number > 0 or season_key not in counts:
                            counts[season_key] = max(previous, number)
                    meta["season_episode_counts"] = counts
                air_dates = air.get("season_episode_airdates")
                if isinstance(air_dates, dict) and air_dates:
                    airdates = dict(meta.get("season_episode_airdates") or {})
                    for season_key, values in air_dates.items():
                        if not isinstance(values, list) or not values:
                            # A failed/empty season response must not erase dates.
                            continue
                        dates = list(airdates.get(season_key) or [])
                        if len(dates) < len(values):
                            dates.extend([None] * (len(values) - len(dates)))
                        for index, value in enumerate(values):
                            if value:
                                dates[index] = value
                        airdates[season_key] = dates
                    meta["season_episode_airdates"] = airdates
                air_seasons = air.get("seasons")
                if isinstance(air_seasons, list) and air_seasons:
                    meta["seasons"] = _merge_seasons_metadata(
                        meta.get("seasons"), air_seasons
                    )
                # Keep the aired-episode map fresh so full-season packs are
                # expanded to the number of episodes that have really aired.
                if last and last.get("season_number") is not None and last.get("episode_number"):
                    try:
                        season_key = str(int(last["season_number"]))
                        ep_no = int(last["episode_number"])
                        airdates = meta.setdefault("season_episode_airdates", {})
                        dates = list(airdates.get(season_key) or [])
                        if len(dates) < ep_no:
                            dates.extend([None] * (ep_no - len(dates)))
                        if last.get("air_date"):
                            dates[ep_no - 1] = last["air_date"]
                            for idx in range(ep_no - 1):
                                if dates[idx] is None:
                                    dates[idx] = last["air_date"]
                        airdates[season_key] = dates
                        counts = meta.setdefault("season_episode_counts", {})
                        counts[season_key] = max(int(counts.get(season_key) or 0), ep_no)
                    except (TypeError, ValueError):
                        pass
                self.db.update_subscription(sub_id, {"metadata": meta})
                sub["metadata"] = meta

        # 2. Search indexers in the matching Rutor/Prowlarr category:
        #    foreign movies/series must not be looked up only in «Наши сериалы».
        queries: list[str] = []
        for value in (sub.get("search_query"), title):
            value = (value or "").strip()
            if value and value.lower() not in {q.lower() for q in queries}:
                queries.append(value)
        metadata = sub.get("metadata") or {}
        media_type = sub.get("media_type") or "series"
        scope_media_type, scope_category = infer_media_scope(metadata, media_type)
        animation = is_animation_metadata(metadata)

        try:
            outcome = await self.providers.search(
                queries,
                media_type=scope_media_type,
                category=scope_category,
                animation=animation,
            )
        except Exception as exc:  # defensive: provider manager is designed not to raise
            logger.exception("Provider search crashed for %s", title)
            message = f"Поиск раздач завершился ошибкой ({exc.__class__.__name__})"
            self._record_error(sub, message, manual=manual)
            self.db.update_subscription(
                sub_id, {"last_checked_at": utcnow(), "last_status": "error", "last_error": message}
            )
            return {
                "subscription_id": sub_id,
                "status": "error",
                "grabbed": [],
                "message": message,
                "warnings": [],
                "providers": {},
            }

        names = [name for name in (sub.get("search_query"), title, sub.get("original_title")) if name]
        is_movie = media_type == "movie"
        movie_covered = is_movie and bool(metadata.get("movie_downloaded"))
        wanted_seasons = set(sub.get("seasons") or [])
        wanted_quality = sub.get("quality") or "1080p"
        min_seeders = int(sub.get("min_seeders") or 0)

        candidates: list[tuple[Release, list[list[int]]]] = []
        for release in outcome.releases:
            if _is_bad_release(release.title):
                continue
            if not release_matches(release.title, names):
                continue
            if release.seeders < min_seeders:
                continue
            if wanted_quality != "any" and release.quality != wanted_quality:
                continue
            if is_movie:
                if movie_covered:
                    continue
                candidates.append((release, []))
                continue
            if not release.parsed.known:
                continue
            release_seasons = set(release.parsed.seasons)
            if wanted_seasons and not release_seasons.issubset(wanted_seasons):
                continue
            resolved = resolve_release_ranges(release.parsed, metadata)
            if not resolved:
                continue
            if not missing_ranges(resolved, sub.get("covered")):
                continue
            candidates.append((release, resolved))

        any_provider_ok = any(p.get("ok") for p in outcome.providers.values()) or not outcome.providers
        warnings = list(outcome.warnings)

        if not any_provider_ok:
            message = warnings[0]["message"] if warnings else "Ни один источник раздач не ответил"
            self._record_error(sub, message, manual=manual)
            self.db.update_subscription(
                sub_id, {"last_checked_at": utcnow(), "last_status": "error", "last_error": message}
            )
            return {
                "subscription_id": sub_id,
                "status": "error",
                "grabbed": [],
                "message": message,
                "warnings": warnings,
                "providers": outcome.providers,
            }

        # 3. Greedily grab the best releases that still add uncovered episodes.
        #    The ordering comes from ProviderManager (quality, seeders, freshness).
        grabbed: list[dict[str, Any]] = []
        grab_errors: list[str] = []
        covered = sub.get("covered") or {}
        tried: set[str] = set()

        while len(grabbed) < MAX_GRABS_PER_CHECK:
            chosen: tuple[Release, list[list[int]]] | None = None
            for release, resolved in candidates:
                key = f"{release.id}|{release.info_hash or ''}"
                if key in tried:
                    continue
                tried.add(key)
                if is_movie:
                    if bool((sub.get("metadata") or {}).get("movie_downloaded")):
                        break
                    chosen = (release, [])
                    break
                if missing_ranges(resolved, covered):
                    chosen = (release, resolved)
                    break
            if chosen is None:
                break
            release, resolved = chosen
            try:
                download = await self._grab_release_locked(sub, release, resolved_ranges=resolved)
                grabbed.append(download)
                if is_movie:
                    break
                covered = add_coverage(covered, resolved)
                sub["covered"] = covered
            except AlreadyDownloadedError:
                continue
            except GrabError as exc:
                grab_errors.append(str(exc))
                continue

        now = utcnow()
        if grab_errors and not grabbed:
            message = grab_errors[0]
            # The detailed failure was already written to the journal by _grab_release_locked.
            self.db.update_subscription(sub_id, {"last_checked_at": now, "last_status": "error", "last_error": message})
            status = "error"
        else:
            status = "ok"
            # Partial provider failures are kept as a non-fatal note.
            note = warnings[0]["message"] if warnings else None
            self.db.update_subscription(sub_id, {"last_checked_at": now, "last_status": "ok", "last_error": note})
            if manual and not grabbed:
                self.db.add_event(
                    "info",
                    f"Проверено: новых раздач фильма «{title}» не найдено"
                    if is_movie
                    else f"Проверено: новых серий для «{title}» не найдено",
                    sub_id,
                )
            message = note or (
                "Добавлено раздач: " + str(len(grabbed))
                if grabbed
                else ("Новых раздач фильма нет" if is_movie else "Новых серий нет")
            )

        return {
            "subscription_id": sub_id,
            "status": status,
            "grabbed": grabbed,
            "message": message,
            "warnings": warnings,
            "providers": outcome.providers,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    async def run_cycle(self, *, force: bool = False) -> list[dict[str, Any]]:
        interval = int(self.settings.effective().get("monitor_interval_minutes") or 30)
        summaries: list[dict[str, Any]] = []
        for sub in self.db.list_subscriptions():
            if not sub.get("monitored"):
                continue
            if not force and not self._is_due(sub, interval):
                continue
            # Lock per subscription so UI actions (delete, manual check, new
            # subscription) don't wait for the whole multi-series cycle.
            async with self.lock:
                current = self.db.get_subscription(sub["id"])
                if not current or not current.get("monitored"):
                    continue
                if not force and not self._is_due(current, interval):
                    continue
                try:
                    summary = await self._check_locked(
                        current, manual=force, initial=False, refresh_meta=True
                    )
                except Exception as exc:
                    logger.exception("Check failed for subscription %s", sub["id"])
                    message = f"Внутренняя ошибка проверки: {exc.__class__.__name__}"
                    self._record_error(current, message, manual=force)
                    self.db.update_subscription(
                        sub["id"], {"last_checked_at": utcnow(), "last_status": "error", "last_error": message}
                    )
                    summary = {
                        "subscription_id": sub["id"],
                        "status": "error",
                        "grabbed": [],
                        "message": message,
                        "warnings": [],
                        "providers": {},
                    }
                summaries.append(summary)
        return summaries

    # ------------------------------------------------------------------
    # qBittorrent progress
    # ------------------------------------------------------------------

    def _remember_refresh(self, result: dict[str, Any], *, slow: bool) -> None:
        self._last_refresh_result = dict(result)
        self._refresh_slow = slow

    def downloads_refresh_state(self) -> dict[str, Any]:
        if self._last_refresh_result is not None:
            return dict(self._last_refresh_result)
        return {"ok": True, "error": None, "updated": 0, "pending": True}

    def _schedule_downloads_refresh(self, *, force: bool = False) -> None:
        task = self._refresh_task
        if task is not None and not task.done():
            return
        if not force and time.monotonic() - self._last_refresh < REFRESH_CACHE_SECONDS:
            return
        self._refresh_task = asyncio.create_task(
            self._background_refresh(force), name="serialhub-qbit-refresh"
        )

    async def _background_refresh(self, force: bool) -> None:
        try:
            await self.refresh_downloads(force=force)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("qBittorrent progress sync crashed")

    async def sync_downloads(self, *, force: bool = False, wait: float = REFRESH_WAIT_SECONDS) -> dict[str, Any]:
        """Refresh progress in the background and return the last known state.

        Fast local qBittorrent answers within `wait`; a slow or unreachable
        instance never blocks the HTTP handler for longer than that.
        """
        self._schedule_downloads_refresh(force=force)
        task = self._refresh_task
        if task is not None and not task.done() and wait > 0 and not self._refresh_slow:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=wait)
            if not task.done():
                # Slow qBittorrent: answer subsequent requests from the cache.
                self._refresh_slow = True
        return self.downloads_refresh_state()

    async def refresh_downloads(self, *, force: bool = False) -> dict[str, Any]:
        if not force and time.monotonic() - self._last_refresh < REFRESH_CACHE_SECONDS:
            return {"ok": True, "error": None, "skipped": True}
        async with self._refresh_lock:
            if not force and time.monotonic() - self._last_refresh < REFRESH_CACHE_SECONDS:
                return {"ok": True, "error": None, "skipped": True}
            downloads = self.db.list_downloads()
            started = time.monotonic()
            self._last_refresh = started
            if not downloads:
                result = {"ok": True, "error": None, "updated": 0}
                self._remember_refresh(result, slow=False)
                return result
            try:
                cfg = self.settings.effective()
                client = await self._qbit_client_for(cfg)
                torrents = await client.torrents_info(tag="serialhub")
            except QBittorrentError as exc:
                result = {"ok": False, "error": str(exc), "updated": 0}
                self._remember_refresh(result, slow=True)
                return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("qBittorrent progress sync failed")
                result = {
                    "ok": False,
                    "error": f"Ошибка синхронизации с qBittorrent ({exc.__class__.__name__})",
                    "updated": 0,
                }
                self._remember_refresh(result, slow=True)
                return result
            by_hash: dict[str, dict[str, Any]] = {}
            for torrent in torrents:
                h = str(torrent.get("hash") or "").lower()
                if h:
                    by_hash[h] = torrent
            now = utcnow()
            updated = 0
            newly_completed: set[int] = set()
            for download in downloads:
                if str(download.get("qbit_state") or "") == "replaced":
                    continue
                torrent = None
                h = (download.get("info_hash") or "").lower()
                if h:
                    torrent = by_hash.get(h)
                if torrent is None and download.get("qbit_tag"):
                    for item in torrents:
                        tags = [t.strip() for t in str(item.get("tags") or "").split(",")]
                        if download["qbit_tag"] in tags:
                            torrent = item
                            break
                fields: dict[str, Any] = {"qbit_updated_at": now}
                if torrent is None:
                    fields["qbit_state"] = "not_found"
                else:
                    fields.update(_qbit_fields(torrent))
                    found_hash = str(torrent.get("hash") or "").lower()
                    if found_hash and not download.get("info_hash"):
                        fields["info_hash"] = found_hash
                    previous_state = str(download.get("qbit_state") or "")
                    if (
                        fields.get("qbit_state") in JELLYFIN_COMPLETED_STATES
                        and previous_state not in JELLYFIN_COMPLETED_STATES
                    ):
                        newly_completed.add(int(download["subscription_id"]))
                    updated += 1
                self.db.update_download(download["id"], fields)
            if (
                newly_completed
                and self.jellyfin is not None
                and self.jellyfin.is_configured()
            ):
                for sub_id in sorted(newly_completed):
                    self._schedule_jellyfin_sync(sub_id)
            result = {"ok": True, "error": None, "updated": updated}
            self._remember_refresh(result, slow=(time.monotonic() - started) > SLOW_CALL_SECONDS)
            return result


def _qbit_fields(torrent: dict[str, Any]) -> dict[str, Any]:
    def _int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _float(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    eta = torrent.get("eta")
    return {
        "qbit_state": str(torrent.get("state") or ""),
        "qbit_progress": max(0.0, min(1.0, _float(torrent.get("progress")))),
        "qbit_downloaded": max(0, _int(torrent.get("downloaded"))),
        "qbit_size": max(0, _int(torrent.get("size"))),
        "qbit_eta": _int(eta) if eta is not None and _int(eta) >= 0 else None,
        "qbit_num_seeds": _int(torrent.get("num_seeds")) if torrent.get("num_seeds") is not None else None,
        "qbit_dlspeed": max(0, _int(torrent.get("dlspeed"))),
    }
