from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_NAME = "СериалХаб"
APP_VERSION = "1.6.6"

QUALITY_VALUES = ("any", "2160p", "1080p", "720p", "sd")
SECRET_FIELDS = (
    "qbittorrent_password",
    "qbittorrent_api_key",
    "tmdb_api_key",
    "kinopoisk_api_key",
    "prowlarr_api_key",
    "jellyfin_api_key",
    "rutracker_password",
    "rutracker_cookie",
)
BOOL_FIELDS = (
    "monitor_enabled",
    "qbittorrent_verify_ssl",
    "megapeer_enabled",
    "torrentgalaxy_enabled",
    "piratebay_enabled",
)
METADATA_PROVIDERS = ("tmdb", "kinopoisk")
KINOPOISK_API_VARIANTS = ("poiskkino", "kinopoiskapiunofficial")
INT_FIELDS = {
    "monitor_interval_minutes": (5, 1440),
    "min_seeders_default": (0, 1000),
    "search_cache_minutes": (0, 1440),
    "metadata_cache_minutes": (0, 10080),
    "catalog_cache_minutes": (0, 1440),
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "qbittorrent_url": "http://localhost:8080",
    "qbittorrent_username": "admin",
    "qbittorrent_password": "",
    "qbittorrent_api_key": "",
    "qbittorrent_save_path": "",
    "qbittorrent_category": "",
    "qbittorrent_tags": "serialhub",
    "qbittorrent_verify_ssl": True,
    "tmdb_api_key": "",
    "kinopoisk_api_key": "",
    "kinopoisk_base_url": "https://api.poiskkino.dev",
    "kinopoisk_api": "poiskkino",
    "metadata_provider": "tmdb",
    "rutor_base_url": "https://rutor.info",
    "rutor_mirrors": "https://rutor.info, https://rutor.is",
    "rutracker_base_url": "https://rutracker.org",
    "rutracker_mirrors": "https://rutracker.org, https://rutracker.net",
    "rutracker_username": "",
    "rutracker_password": "",
    "rutracker_cookie": "",
    "megapeer_enabled": True,
    "megapeer_base_url": "https://megapeer.vip",
    "megapeer_mirrors": "https://megapeer.vip, https://megapeer.top",
    "torrentgalaxy_enabled": True,
    "torrentgalaxy_base_url": "https://torrentgalaxy.one",
    "torrentgalaxy_mirrors": "https://torrentgalaxy.one, https://torrentgalaxy.online, https://torrentgalaxy.info",
    "piratebay_enabled": True,
    "piratebay_base_url": "https://apibay.org",
    "piratebay_mirrors": "https://apibay.org",
    "prowlarr_url": "",
    "prowlarr_api_key": "",
    "jellyfin_url": "",
    "jellyfin_api_key": "",
    "monitor_enabled": True,
    "monitor_interval_minutes": 30,
    "min_seeders_default": 1,
    "search_cache_minutes": 60,
    "metadata_cache_minutes": 360,
    "catalog_cache_minutes": 30,
}

# Settings that live in the environment only and are never written to the DB.
ENV_ONLY_FIELDS = ("database_path", "scheduler_enabled", "images_cache_path")


def parse_url_list(value: Any) -> list[str]:
    """Split a comma/whitespace/newline separated URL list, keeping order and dropping duplicates."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        parts: list[str] = []
        for item in value:
            parts.extend(re.split(r"[,;\s]+", str(item or "")))
    else:
        parts = re.split(r"[,;\s]+", str(value))
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        item = part.strip().rstrip("/")
        if not item or item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _env_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "да"}


@dataclass
class EnvConfig:
    database_path: str = "./data/serialhub.db"
    scheduler_enabled: bool = True
    images_cache_path: str = "./data/images"
    defaults: dict[str, Any] = field(default_factory=dict)
    auth_password: str = ""
    allowed_hosts: tuple[str, ...] = ()
    cookie_secure: bool = False

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "EnvConfig":
        env = os.environ if environ is None else environ
        defaults = dict(DEFAULT_SETTINGS)
        mapping = {
            "QBITTORRENT_URL": ("qbittorrent_url", str),
            "QBITTORRENT_USERNAME": ("qbittorrent_username", str),
            "QBITTORRENT_PASSWORD": ("qbittorrent_password", str),
            "QBITTORRENT_API_KEY": ("qbittorrent_api_key", str),
            "QBITTORRENT_SAVE_PATH": ("qbittorrent_save_path", str),
            "QBITTORRENT_CATEGORY": ("qbittorrent_category", str),
            "QBITTORRENT_TAGS": ("qbittorrent_tags", str),
            "RUTOR_BASE_URL": ("rutor_base_url", str),
            "RUTOR_MIRRORS": ("rutor_mirrors", str),
            "RUTRACKER_BASE_URL": ("rutracker_base_url", str),
            "RUTRACKER_MIRRORS": ("rutracker_mirrors", str),
            "RUTRACKER_USERNAME": ("rutracker_username", str),
            "RUTRACKER_PASSWORD": ("rutracker_password", str),
            "RUTRACKER_COOKIE": ("rutracker_cookie", str),
            "MEGAPEER_BASE_URL": ("megapeer_base_url", str),
            "MEGAPEER_MIRRORS": ("megapeer_mirrors", str),
            "TORRENTGALAXY_BASE_URL": ("torrentgalaxy_base_url", str),
            "TORRENTGALAXY_MIRRORS": ("torrentgalaxy_mirrors", str),
            "PIRATEBAY_BASE_URL": ("piratebay_base_url", str),
            "PIRATEBAY_MIRRORS": ("piratebay_mirrors", str),
            "TMDB_API_KEY": ("tmdb_api_key", str),
            "KINOPOISK_API_KEY": ("kinopoisk_api_key", str),
            "KINOPOISK_BASE_URL": ("kinopoisk_base_url", str),
            "KINOPOISK_API": ("kinopoisk_api", str),
            "METADATA_PROVIDER": ("metadata_provider", str),
            "PROWLARR_URL": ("prowlarr_url", str),
            "PROWLARR_API_KEY": ("prowlarr_api_key", str),
            "JELLYFIN_URL": ("jellyfin_url", str),
            "JELLYFIN_API_KEY": ("jellyfin_api_key", str),
        }
        for env_key, (setting_key, caster) in mapping.items():
            value = env.get(env_key)
            if value is not None and value.strip() != "":
                defaults[setting_key] = caster(value.strip())

        if "QBITTORRENT_VERIFY_SSL" in env:
            defaults["qbittorrent_verify_ssl"] = _env_bool(env.get("QBITTORRENT_VERIFY_SSL"), True)
        if "MONITOR_ENABLED" in env:
            defaults["monitor_enabled"] = _env_bool(env.get("MONITOR_ENABLED"), True)
        for env_key, setting_key in (
            ("MEGAPEER_ENABLED", "megapeer_enabled"),
            ("TORRENTGALAXY_ENABLED", "torrentgalaxy_enabled"),
            ("PIRATEBAY_ENABLED", "piratebay_enabled"),
        ):
            if env_key in env:
                defaults[setting_key] = _env_bool(env.get(env_key), True)
        for env_key, setting_key in (
            ("MONITOR_INTERVAL_MINUTES", "monitor_interval_minutes"),
            ("SEARCH_CACHE_MINUTES", "search_cache_minutes"),
            ("METADATA_CACHE_MINUTES", "metadata_cache_minutes"),
            ("CATALOG_CACHE_MINUTES", "catalog_cache_minutes"),
        ):
            if env.get(env_key):
                try:
                    defaults[setting_key] = int(env[env_key])
                except ValueError:
                    pass

        db_path = env.get("DATABASE_PATH", "./data/serialhub.db")
        images_path = env.get("IMAGES_CACHE_PATH", "./data/images")
        allowed_hosts = tuple(
            item.strip().lower()
            for item in str(env.get("SERIALHUB_ALLOWED_HOSTS") or "").split(",")
            if item.strip()
        )
        return cls(
            database_path=str(Path(db_path).expanduser()),
            scheduler_enabled=_env_bool(env.get("SCHEDULER_ENABLED"), True),
            images_cache_path=str(Path(images_path).expanduser()),
            defaults=defaults,
            auth_password=str(env.get("SERIALHUB_PASSWORD") or ""),
            allowed_hosts=allowed_hosts,
            cookie_secure=_env_bool(env.get("SERIALHUB_COOKIE_SECURE"), False),
        )
