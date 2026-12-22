from __future__ import annotations

import asyncio
import copy
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import QUALITY_VALUES
from .db import Database, utcnow
from .providers import ProviderManager, Release, format_size
from .qbittorrent import QBittorrentClient, QBittorrentError, TorrentExistsError
from .release_parser import (
    add_coverage,
    format_ranges,
    missing_ranges,
    normalize_text,
    release_matches,
    resolve_release_ranges,
)
from .kinopoisk import KinopoiskClient, KinopoiskError
from .settings import SettingsService
from .tmdb import TMDBClient, TMDBError

logger = logging.getLogger("serialhub.monitor")

MAX_GRABS_PER_CHECK = 5
REFRESH_CACHE_SECONDS = 2.0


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


class MonitorService:
    def __init__(
        self,
        db: Database,
        settings: SettingsService,
        providers: ProviderManager,
        tmdb: TMDBClient,
        kinopoisk: KinopoiskClient | None = None,
    ):
        self.db = db
        self.settings = settings
        self.providers = providers
        self.tmdb = tmdb
        self.kinopoisk = kinopoisk
        self.lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._last_refresh = 0.0

    # ------------------------------------------------------------------
    # Creation / subscription management
    # ------------------------------------------------------------------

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
    ) -> dict[str, Any] | None:
        subs = self.db.list_subscriptions()
        if provider_id is not None:
            id_field = "kinopoisk_id" if provider == "kinopoisk" else "tmdb_id"
            for sub in subs:
                if self._sub_source(sub) == provider and sub.get(id_field) == provider_id:
                    return sub
            return None
        normalized = normalize_text(search_query)
        for sub in subs:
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
        search_query = (data.get("search_query") or data.get("title") or "").strip()
        title = (data.get("title") or search_query).strip()
        if not title:
            raise MonitorError("Не указано название сериала")
        if release and not search_query:
            search_query = title

        async with self.lock:
            existing = self._find_existing(provider, provider_id, search_query)
            if existing and release is not None:
                sub = await self._add_release_to_existing_locked(existing, release)
                return sub, False, None
            if existing and release is None:
                raise DuplicateSubscriptionError("Этот сериал уже отслеживается")

            parsed_seasons = release.parsed.seasons if release else []
            seasons = data.get("seasons")
            if seasons is None:
                seasons = parsed_seasons
            seasons = sorted({int(s) for s in seasons if int(s) >= 1})

            sub = self.db.create_subscription(
                {
                    "title": title,
                    "original_title": data.get("original_title"),
                    "tmdb_id": data.get("tmdb_id") if provider == "tmdb" else None,
                    "kinopoisk_id": data.get("kinopoisk_id") if provider == "kinopoisk" else None,
                    "metadata_source": provider,
                    "year": data.get("year"),
                    "poster_path": data.get("poster_path"),
                    "search_query": search_query or title,
                    "seasons": seasons,
                    "quality": quality,
                    "min_seeders": min_seeders,
                    "monitored": bool(data.get("monitored", True)),
                    "metadata": data.get("metadata") or {},
                }
            )
            self.db.add_event("subscribe", f"Сериал добавлен в отслеживание: «{title}»", sub["id"])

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
        parsed_seasons = set(release.parsed.seasons)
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

        fetch_url = release.fetch_url
        if not fetch_url:
            raise GrabError("У раздачи нет magnet-ссылки или URL для скачивания")

        resolved = (
            [list(map(int, r)) for r in resolved_ranges]
            if resolved_ranges is not None
            else resolve_release_ranges(release.parsed, sub.get("metadata") or {})
        )

        cfg = self.settings.effective()
        base_tags = str(cfg.get("qbittorrent_tags") or "")
        qbit_tag = f"serialhub-{sub_id}-{uuid.uuid4().hex[:8]}"
        tags = ",".join(part for part in ("serialhub", base_tags) if part)
        client = QBittorrentClient.from_settings(self.settings)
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

        if resolved:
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

        episode_label = format_ranges(resolved) if resolved else "без разбивки по сериям"
        self.db.add_event(
            "grab",
            f"Добавлено в qBittorrent: «{release.title}» — {episode_label}, {format_size(release.size_bytes)}",
            sub_id,
        )
        logger.info("Grabbed %s for subscription %s (%s)", release.title, sub_id, episode_label)
        return download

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

        # 1. Refresh air dates / next episode from the metadata provider (best effort).
        if refresh_meta:
            source = self._sub_source(sub)
            air = None
            try:
                if (
                    source == "kinopoisk"
                    and sub.get("kinopoisk_id")
                    and self.kinopoisk is not None
                    and self.kinopoisk.is_configured()
                ):
                    air = await self.kinopoisk.refresh_air_info(int(sub["kinopoisk_id"]))
                elif source == "tmdb" and sub.get("tmdb_id") and self.tmdb.is_configured():
                    air = await self.tmdb.refresh_air_info(int(sub["tmdb_id"]))
            except (TMDBError, KinopoiskError) as exc:
                logger.info("Metadata refresh failed for %s: %s", title, exc.message)
            if air:
                meta = copy.deepcopy(sub.get("metadata") or {})
                meta["next_episode_to_air"] = air.get("next_episode_to_air")
                last = air.get("last_episode_to_air")
                meta["last_episode_to_air"] = last or meta.get("last_episode_to_air")
                meta["status_label"] = air.get("status_label") or meta.get("status_label")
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

        # 2. Search indexers.
        queries: list[str] = []
        for value in (sub.get("search_query"), title):
            value = (value or "").strip()
            if value and value.lower() not in {q.lower() for q in queries}:
                queries.append(value)

        try:
            outcome = await self.providers.search(queries)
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
        metadata = sub.get("metadata") or {}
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
                if missing_ranges(resolved, covered):
                    chosen = (release, resolved)
                    break
            if chosen is None:
                break
            release, resolved = chosen
            try:
                download = await self._grab_release_locked(sub, release, resolved_ranges=resolved)
                grabbed.append(download)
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
                self.db.add_event("info", f"Проверено: новых серий для «{title}» не найдено", sub_id)
            message = note or ("Добавлено раздач: " + str(len(grabbed)) if grabbed else "Новых серий нет")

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
        async with self.lock:
            for sub in self.db.list_subscriptions():
                if not sub.get("monitored"):
                    continue
                if not force and not self._is_due(sub, interval):
                    continue
                try:
                    summary = await self._check_locked(sub, manual=force, initial=False, refresh_meta=True)
                except Exception as exc:
                    logger.exception("Check failed for subscription %s", sub["id"])
                    message = f"Внутренняя ошибка проверки: {exc.__class__.__name__}"
                    self._record_error(sub, message, manual=force)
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

    async def refresh_downloads(self, *, force: bool = False) -> dict[str, Any]:
        if not force and time.monotonic() - self._last_refresh < REFRESH_CACHE_SECONDS:
            return {"ok": True, "error": None, "skipped": True}
        async with self._refresh_lock:
            if not force and time.monotonic() - self._last_refresh < REFRESH_CACHE_SECONDS:
                return {"ok": True, "error": None, "skipped": True}
            downloads = self.db.list_downloads()
            self._last_refresh = time.monotonic()
            if not downloads:
                return {"ok": True, "error": None, "updated": 0}
            try:
                client = QBittorrentClient.from_settings(self.settings, timeout=10.0)
                torrents = await client.torrents_info(tag="serialhub")
            except QBittorrentError as exc:
                return {"ok": False, "error": str(exc), "updated": 0}
            by_hash: dict[str, dict[str, Any]] = {}
            for torrent in torrents:
                h = str(torrent.get("hash") or "").lower()
                if h:
                    by_hash[h] = torrent
            now = utcnow()
            updated = 0
            for download in downloads:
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
                    updated += 1
                self.db.update_download(download["id"], fields)
            return {"ok": True, "error": None, "updated": updated}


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
