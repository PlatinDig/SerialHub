from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SUBSCRIPTION_JSON_FIELDS = {"seasons_json", "covered_json", "metadata_json"}
DOWNLOAD_JSON_FIELDS = {"episodes_json"}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_load(value: Any, fallback: Any) -> Any:
    if value is None or value == "":
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


class Database:
    def __init__(self, path: str):
        self.path = path
        try:
            Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(
                f"Не удалось создать каталог для базы данных {path}: {exc}. "
                "В Docker смонтируйте каталог данных: -v ./data:/data."
            ) from exc
        try:
            self._init_schema()
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "unable to open database file" in message or "readonly" in message:
                raise RuntimeError(
                    f"Не удалось открыть базу данных {path} для записи. Проверьте права на каталог "
                    "и файл базы: контейнер работает от uid 1000 (serialhub), а после обновления "
                    "со старых версий каталог ./data может принадлежать root. "
                    "Исправьте на хосте: sudo chown -R 1000:1000 ./data"
                ) from exc
            raise

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=20)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 20000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    original_title TEXT,
                    tmdb_id INTEGER,
                    kinopoisk_id INTEGER,
                    metadata_source TEXT NOT NULL DEFAULT 'tmdb',
                    media_type TEXT NOT NULL DEFAULT 'series',
                    year INTEGER,
                    poster_path TEXT,
                    search_query TEXT NOT NULL,
                    seasons_json TEXT NOT NULL DEFAULT '[]',
                    quality TEXT NOT NULL DEFAULT '1080p',
                    min_seeders INTEGER NOT NULL DEFAULT 1,
                    monitored INTEGER NOT NULL DEFAULT 1,
                    covered_json TEXT NOT NULL DEFAULT '{}',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    last_checked_at TEXT,
                    last_status TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS downloads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
                    release_id TEXT NOT NULL,
                    info_hash TEXT,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'rutor',
                    source_label TEXT,
                    url TEXT,
                    magnet TEXT,
                    download_url TEXT,
                    size_bytes INTEGER,
                    quality TEXT,
                    episodes_json TEXT NOT NULL DEFAULT '[]',
                    qbit_tag TEXT,
                    added_at TEXT NOT NULL,
                    qbit_state TEXT,
                    qbit_progress REAL NOT NULL DEFAULT 0,
                    qbit_downloaded INTEGER NOT NULL DEFAULT 0,
                    qbit_size INTEGER NOT NULL DEFAULT 0,
                    qbit_eta INTEGER,
                    qbit_num_seeds INTEGER,
                    qbit_dlspeed INTEGER,
                    qbit_updated_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_downloads_sub ON downloads(subscription_id);
                CREATE INDEX IF NOT EXISTS idx_downloads_hash ON downloads(info_hash);
                CREATE INDEX IF NOT EXISTS idx_downloads_release ON downloads(release_id);
                CREATE INDEX IF NOT EXISTS idx_downloads_tag ON downloads(qbit_tag);

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subscription_id INTEGER REFERENCES subscriptions(id) ON DELETE SET NULL,
                    kind TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at DESC);

                CREATE TABLE IF NOT EXISTS cache_entries (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    stale_until REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_cache_stale ON cache_entries(stale_until);
                """
            )
            # Lightweight migrations for databases created by older versions.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(subscriptions)").fetchall()}
            if "kinopoisk_id" not in columns:
                conn.execute("ALTER TABLE subscriptions ADD COLUMN kinopoisk_id INTEGER")
            if "metadata_source" not in columns:
                conn.execute(
                    "ALTER TABLE subscriptions ADD COLUMN metadata_source TEXT NOT NULL DEFAULT 'tmdb'"
                )
            if "media_type" not in columns:
                conn.execute(
                    "ALTER TABLE subscriptions ADD COLUMN media_type TEXT NOT NULL DEFAULT 'series'"
                )
            conn.execute(
                "UPDATE subscriptions SET metadata_source = 'kinopoisk' "
                "WHERE kinopoisk_id IS NOT NULL AND metadata_source = 'tmdb'"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_subscriptions_tmdb ON subscriptions(tmdb_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_subscriptions_kp ON subscriptions(kinopoisk_id)"
            )

    # ---------- settings ----------

    def get_stored_settings(self) -> dict[str, Any]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        result: dict[str, Any] = {}
        for row in rows:
            result[row["key"]] = _json_load(row["value"], row["value"])
        return result

    def set_settings(self, values: dict[str, Any]) -> None:
        if not values:
            return
        with self.connect() as conn:
            conn.executemany(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [(key, _json_dump(value)) for key, value in values.items()],
            )

    # ---------- subscriptions ----------

    @staticmethod
    def _decode_subscription(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        item["seasons"] = _json_load(item.pop("seasons_json", "[]"), [])
        item["covered"] = _json_load(item.pop("covered_json", "{}"), {})
        item["metadata"] = _json_load(item.pop("metadata_json", "{}"), {})
        item["monitored"] = bool(item.get("monitored"))
        item["media_type"] = item.get("media_type") or "series"
        return item

    @staticmethod
    def _encode_subscription_fields(fields: dict[str, Any]) -> dict[str, Any]:
        out = dict(fields)
        for key in ("seasons", "covered", "metadata"):
            if key in out:
                out[f"{key}_json"] = _json_dump(out.pop(key))
        if "monitored" in out:
            out["monitored"] = 1 if out["monitored"] else 0
        return out

    def create_subscription(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utcnow()
        payload = {
            "title": data["title"],
            "original_title": data.get("original_title"),
            "tmdb_id": data.get("tmdb_id"),
            "kinopoisk_id": data.get("kinopoisk_id"),
            "metadata_source": data.get("metadata_source") or "tmdb",
            "media_type": data.get("media_type") or "series",
            "year": data.get("year"),
            "poster_path": data.get("poster_path"),
            "search_query": data.get("search_query") or data["title"],
            "seasons": data.get("seasons", []),
            "quality": data.get("quality", "1080p"),
            "min_seeders": int(data.get("min_seeders", 1)),
            "monitored": bool(data.get("monitored", True)),
            "covered": data.get("covered", {}),
            "metadata": data.get("metadata", {}),
            "created_at": now,
            "updated_at": now,
        }
        encoded = self._encode_subscription_fields(payload)
        columns = ", ".join(encoded.keys())
        placeholders = ", ".join("?" for _ in encoded)
        with self.connect() as conn:
            cur = conn.execute(
                f"INSERT INTO subscriptions ({columns}) VALUES ({placeholders})",
                tuple(encoded.values()),
            )
            sub_id = cur.lastrowid
        sub = self.get_subscription(int(sub_id))
        assert sub is not None
        return sub

    def get_subscription(self, sub_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()
        return self._decode_subscription(row)

    def list_subscriptions(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM subscriptions ORDER BY created_at DESC, id DESC").fetchall()
        return [self._decode_subscription(row) for row in rows if row is not None]  # type: ignore[misc]

    def update_subscription(self, sub_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "title",
            "original_title",
            "tmdb_id",
            "kinopoisk_id",
            "metadata_source",
            "media_type",
            "year",
            "poster_path",
            "search_query",
            "seasons",
            "quality",
            "min_seeders",
            "monitored",
            "covered",
            "metadata",
            "last_checked_at",
            "last_status",
            "last_error",
        }
        clean = {key: value for key, value in fields.items() if key in allowed}
        if not clean:
            return self.get_subscription(sub_id)
        clean = self._encode_subscription_fields(clean)
        clean["updated_at"] = utcnow()
        assignments = ", ".join(f"{key} = ?" for key in clean)
        with self.connect() as conn:
            cur = conn.execute(
                f"UPDATE subscriptions SET {assignments} WHERE id = ?",
                (*clean.values(), sub_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_subscription(sub_id)

    def delete_subscription(self, sub_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))
            return cur.rowcount > 0

    # ---------- downloads ----------

    @staticmethod
    def _decode_download(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["episodes"] = _json_load(item.pop("episodes_json", "[]"), [])
        return item

    def add_download(self, data: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "subscription_id": data["subscription_id"],
            "release_id": data["release_id"],
            "info_hash": data.get("info_hash"),
            "title": data["title"],
            "source": data.get("source", "rutor"),
            "source_label": data.get("source_label"),
            "url": data.get("url"),
            "magnet": data.get("magnet"),
            "download_url": data.get("download_url"),
            "size_bytes": data.get("size_bytes"),
            "quality": data.get("quality"),
            "episodes_json": _json_dump(data.get("episodes", [])),
            "qbit_tag": data.get("qbit_tag"),
            "added_at": data.get("added_at") or utcnow(),
        }
        columns = ", ".join(payload.keys())
        placeholders = ", ".join("?" for _ in payload)
        with self.connect() as conn:
            cur = conn.execute(
                f"INSERT INTO downloads ({columns}) VALUES ({placeholders})",
                tuple(payload.values()),
            )
            download_id = cur.lastrowid
        download = self.get_download(int(download_id))
        assert download is not None
        return download

    def get_download(self, download_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone()
        return self._decode_download(row) if row else None

    def list_downloads(self, subscription_id: int | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if subscription_id is None:
                rows = conn.execute(
                    "SELECT * FROM downloads ORDER BY added_at DESC, id DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM downloads WHERE subscription_id = ? ORDER BY added_at DESC, id DESC",
                    (subscription_id,),
                ).fetchall()
        return [self._decode_download(row) for row in rows]

    def find_download_by_hash(self, info_hash: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM downloads WHERE lower(info_hash) = lower(?) ORDER BY id LIMIT 1",
                (info_hash,),
            ).fetchone()
        return self._decode_download(row) if row else None

    def find_download_by_release(self, release_id: str, info_hash: str | None = None) -> dict[str, Any] | None:
        with self.connect() as conn:
            if info_hash:
                row = conn.execute(
                    "SELECT * FROM downloads WHERE lower(info_hash) = lower(?) ORDER BY id LIMIT 1",
                    (info_hash,),
                ).fetchone()
                if row:
                    return self._decode_download(row)
            row = conn.execute(
                "SELECT * FROM downloads WHERE release_id = ? AND (info_hash IS NULL OR ? IS NULL) "
                "ORDER BY id LIMIT 1",
                (release_id, info_hash),
            ).fetchone()
        return self._decode_download(row) if row else None

    def update_download(self, download_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        clean = dict(fields)
        if "episodes" in clean:
            clean["episodes_json"] = _json_dump(clean.pop("episodes"))
        assignments = ", ".join(f"{key} = ?" for key in clean)
        with self.connect() as conn:
            conn.execute(
                f"UPDATE downloads SET {assignments} WHERE id = ?",
                (*clean.values(), download_id),
            )

    # ---------- events ----------

    def add_event(self, kind: str, message: str, subscription_id: int | None = None) -> dict[str, Any]:
        created_at = utcnow()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO events(subscription_id, kind, message, created_at) VALUES (?, ?, ?, ?)",
                (subscription_id, kind, message, created_at),
            )
            event_id = cur.lastrowid
            # Keep the journal bounded.
            conn.execute(
                "DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 500)"
            )
        return {
            "id": int(event_id),
            "subscription_id": subscription_id,
            "kind": kind,
            "message": message,
            "created_at": created_at,
        }

    def list_events(self, limit: int = 50, subscription_id: int | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        with self.connect() as conn:
            if subscription_id is None:
                rows = conn.execute(
                    "SELECT e.*, s.title AS subscription_title, s.poster_path AS subscription_poster "
                    "FROM events e LEFT JOIN subscriptions s ON s.id = e.subscription_id "
                    "ORDER BY e.id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT e.*, s.title AS subscription_title, s.poster_path AS subscription_poster "
                    "FROM events e LEFT JOIN subscriptions s ON s.id = e.subscription_id "
                    "WHERE e.subscription_id = ? ORDER BY e.id DESC LIMIT ?",
                    (subscription_id, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    # ---------- aggregates ----------

    def count_subscriptions(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM subscriptions").fetchone()
        return int(row["c"]) if row else 0
