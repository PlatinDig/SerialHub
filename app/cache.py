from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, TypeVar

from .db import Database

logger = logging.getLogger("serialhub.cache")

# Успешные ответы источников храним для повторного использования и как
# «последнюю известную копию» на случай блокировки/недоступности сервиса.
DEFAULT_STALE_RETENTION_SECONDS = 30 * 24 * 3600.0
# Ошибки источников (429, блокировки, сетевые сбои) кэшируются ненадолго,
# чтобы не долбить сервис на каждой проверке подписки.
ERROR_CACHE_SECONDS = 300.0
# Пустая выдача поиска кэшируется короче, чем непустая: новые раздачи должны
# появляться достаточно быстро, но не ценой запроса на каждый чих.
EMPTY_SEARCH_CACHE_SECONDS = 15 * 60.0
# Magnet-ссылка для темы трекера практически не меняется.
MAGNET_CACHE_SECONDS = 30 * 24 * 3600.0

T = TypeVar("T")


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ResponseCache:
    """Persistent JSON-кэш в SQLite с TTL и запасом «устаревших» данных.

    Свежая запись возвращается, пока не истёк ``ttl_seconds``. После этого
    данные ещё доступны как stale (до ``stale_until``) и используются как
    fallback, если обновление из внешнего сервиса не удалось.
    """

    def __init__(self, db: Database, *, clock: Callable[[], float] | None = None):
        self.db = db
        self.clock = clock or time.time

    def get_entry(
        self,
        key: str,
        *,
        ttl_seconds: float | None = None,
    ) -> tuple[Any, bool] | None:
        """Return ``(value, fresh)`` or ``None`` if the key is absent/expired beyond stale."""
        now = self.clock()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT value, created_at, expires_at, stale_until FROM cache_entries WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        stale_until = float(row["stale_until"] or 0.0)
        if now > stale_until:
            self.delete(key)
            return None
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            self.delete(key)
            return None
        created_at = float(row["created_at"] or 0.0)
        stored_expires = float(row["expires_at"] or 0.0)
        if ttl_seconds is not None:
            # Настройка TTL может меняться на лету: уменьшение срока действует
            # сразу, а сокращённый TTL (например, после ошибки) не продлевается.
            effective_expires = min(stored_expires, created_at + float(ttl_seconds))
            fresh = ttl_seconds > 0 and now < effective_expires
        else:
            fresh = now < stored_expires
        return value, fresh

    def get(self, key: str, *, allow_stale: bool = False) -> Any | None:
        entry = self.get_entry(key)
        if entry is None:
            return None
        value, fresh = entry
        if fresh or allow_stale:
            return value
        return None

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: float,
        *,
        stale_seconds: float | None = None,
    ) -> None:
        now = self.clock()
        ttl = max(0.0, float(ttl_seconds))
        stale_for = max(ttl, float(stale_seconds if stale_seconds is not None else DEFAULT_STALE_RETENTION_SECONDS))
        payload = _json_dump(value)
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO cache_entries(key, value, created_at, expires_at, stale_until) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "created_at = excluded.created_at, expires_at = excluded.expires_at, "
                "stale_until = excluded.stale_until",
                (key, payload, now, now + ttl, now + stale_for),
            )
            # Попутно чистим давно устаревшие записи.
            conn.execute("DELETE FROM cache_entries WHERE stale_until < ?", (now,))

    def delete(self, key: str) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM cache_entries WHERE key = ?", (key,))

    def clear(self) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM cache_entries")

    def prune(self) -> int:
        now = self.clock()
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM cache_entries WHERE stale_until < ?", (now,))
            return int(cur.rowcount or 0)

    def stats(self) -> dict[str, int]:
        now = self.clock()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END) AS fresh "
                "FROM cache_entries WHERE stale_until >= ?",
                (now, now),
            ).fetchone()
        total = int(row["total"] or 0) if row else 0
        fresh = int(row["fresh"] or 0) if row else 0
        return {"entries": total, "fresh": fresh, "stale": max(0, total - fresh)}


def cache_ttl_seconds(settings: Any, key: str, default_minutes: int) -> float:
    """Read a TTL setting (in minutes) from SettingsService-like object."""
    try:
        cfg = settings.effective()
        raw = cfg.get(key)
    except Exception:
        raw = None
    if raw is None or raw == "":
        minutes = default_minutes
    else:
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            minutes = default_minutes
    if minutes <= 0:
        return 0.0
    return float(minutes) * 60.0


async def single_flight(
    inflight: dict[str, asyncio.Task[Any]],
    key: str,
    factory: Callable[[], Awaitable[T]],
) -> T:
    """Deduplicate concurrent identical requests; one task serves all waiters."""
    task = inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(factory())
        inflight[key] = task

        def _cleanup(done: asyncio.Future[Any]) -> None:
            if inflight.get(key) is done:
                inflight.pop(key, None)
            if not done.cancelled():
                # Помечаем исключение полученным, чтобы не было warning'ов,
                # если все ожидающие уже отменились.
                try:
                    done.exception()
                except asyncio.CancelledError:
                    pass

        task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


async def cached_call(
    cache: ResponseCache | None,
    inflight: dict[str, asyncio.Task[Any]],
    key: str,
    ttl_seconds: float,
    fetch: Callable[[], Awaitable[T]],
    *,
    stale_seconds: float = DEFAULT_STALE_RETENTION_SECONDS,
    use_cache: bool = True,
) -> T:
    """Get-or-fetch with persistent cache, stale fallback and single-flight."""
    if cache is None or not use_cache or ttl_seconds <= 0:
        return await fetch()

    entry = cache.get_entry(key, ttl_seconds=ttl_seconds)
    stale_value: Any = None
    if entry is not None:
        value, fresh = entry
        if fresh:
            return value
        stale_value = value

    async def _fetch() -> T:
        nonlocal stale_value
        try:
            result = await fetch()
        except Exception:
            if stale_value is not None:
                # Отдаём последнюю известную копию и ненадолго откладываем
                # повторный запрос к проблемному сервису.
                retry_ttl = min(ttl_seconds, ERROR_CACHE_SECONDS)
                cache.set(
                    key,
                    stale_value,
                    retry_ttl,
                    stale_seconds=max(stale_seconds, ttl_seconds),
                )
                logger.info("Serving stale cached value for %s after refresh failure", key)
                return stale_value
            raise
        cache.set(key, result, ttl_seconds, stale_seconds=max(stale_seconds, ttl_seconds))
        return result

    return await single_flight(inflight, key, _fetch)
