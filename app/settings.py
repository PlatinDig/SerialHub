from __future__ import annotations

from copy import deepcopy
from typing import Any

from .config import (
    BOOL_FIELDS,
    DEFAULT_SETTINGS,
    INT_FIELDS,
    KINOPOISK_API_VARIANTS,
    METADATA_PROVIDERS,
    SECRET_FIELDS,
    parse_url_list,
)
from .db import Database
from .security import validate_http_url

URL_FIELDS = (
    "qbittorrent_url",
    "rutor_base_url",
    "rutracker_base_url",
    "megapeer_base_url",
    "torrentgalaxy_base_url",
    "piratebay_base_url",
    "prowlarr_url",
    "kinopoisk_base_url",
    "jellyfin_url",
)
MIRROR_FIELDS = (
    "rutor_mirrors",
    "rutracker_mirrors",
    "megapeer_mirrors",
    "torrentgalaxy_mirrors",
    "piratebay_mirrors",
)
MAX_MIRRORS = 10
MAX_RUTOR_MIRRORS = MAX_MIRRORS


class SettingsError(ValueError):
    pass


def normalize_mirror_list(value: Any, *, max_items: int = MAX_MIRRORS) -> str:
    """Validate every mirror URL and return a normalized comma-separated list."""
    items = parse_url_list(value)
    validated: list[str] = []
    seen: set[str] = set()
    for item in items:
        url = validate_http_url(item)
        if url in seen:
            continue
        seen.add(url)
        validated.append(url)
    if len(validated) > max_items:
        raise ValueError(f"можно указать не более {max_items} зеркал")
    return ", ".join(validated)


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "да"}
    return bool(value)


def _validate_url(field: str, value: str, *, allow_empty: bool = False) -> str:
    try:
        return validate_http_url(value, allow_empty=allow_empty)
    except ValueError as exc:
        raise SettingsError(f"Поле «{field}»: {exc}") from exc


class SettingsService:
    """Merges environment defaults, values stored in SQLite and defaults."""

    def __init__(self, db: Database, env_defaults: dict[str, Any]):
        self.db = db
        self.env_defaults = deepcopy(env_defaults)

    def defaults(self) -> dict[str, Any]:
        values = deepcopy(DEFAULT_SETTINGS)
        values.update(self.env_defaults)
        return values

    def effective(self) -> dict[str, Any]:
        values = self.defaults()
        stored = self.db.get_stored_settings()
        for key in DEFAULT_SETTINGS:
            if key in stored:
                values[key] = stored[key]
        return values

    def public(self) -> dict[str, Any]:
        eff = self.effective()
        public: dict[str, Any] = {}
        for key, value in eff.items():
            if key in SECRET_FIELDS:
                continue
            public[key] = value
        public["qbittorrent_password_set"] = bool(eff.get("qbittorrent_password"))
        public["qbittorrent_api_key_set"] = bool(eff.get("qbittorrent_api_key"))
        public["tmdb_api_key_set"] = bool(eff.get("tmdb_api_key"))
        public["kinopoisk_api_key_set"] = bool(eff.get("kinopoisk_api_key"))
        public["prowlarr_api_key_set"] = bool(eff.get("prowlarr_api_key"))
        public["jellyfin_api_key_set"] = bool(eff.get("jellyfin_api_key"))
        public["rutracker_password_set"] = bool(eff.get("rutracker_password"))
        public["rutracker_cookie_set"] = bool(eff.get("rutracker_cookie"))
        return public

    def update(self, patch: dict[str, Any], clear_fields: list[str] | None = None) -> dict[str, Any]:
        clean: dict[str, Any] = {}

        for key, value in patch.items():
            if key not in DEFAULT_SETTINGS:
                continue
            if value is None:
                continue
            if key in SECRET_FIELDS:
                # Empty secret input in the UI means "keep the saved value".
                if isinstance(value, str) and value.strip() == "":
                    continue
                secret = str(value).strip()
                if len(secret) > 4096:
                    raise SettingsError(f"Слишком длинное значение поля «{key}»")
                clean[key] = secret
                continue
            if key in BOOL_FIELDS:
                clean[key] = _as_bool(value)
                continue
            if key == "metadata_provider":
                provider = str(value).strip().lower()
                if provider not in METADATA_PROVIDERS:
                    raise SettingsError(f"Неизвестный источник метаданных: {provider}")
                clean[key] = provider
                continue
            if key == "kinopoisk_api":
                variant = str(value).strip().lower()
                if variant not in KINOPOISK_API_VARIANTS:
                    raise SettingsError(f"Неизвестный сервис API Кинопоиска: {variant}")
                clean[key] = variant
                continue
            if key in MIRROR_FIELDS:
                try:
                    clean[key] = normalize_mirror_list(value)
                except ValueError as exc:
                    raise SettingsError(f"Поле «{key}»: {exc}") from exc
                continue
            if key in INT_FIELDS:
                low, high = INT_FIELDS[key]
                try:
                    number = int(value)
                except (TypeError, ValueError) as exc:
                    raise SettingsError(f"Поле «{key}» должно быть числом") from exc
                if number < low or number > high:
                    raise SettingsError(f"Поле «{key}» должно быть в диапазоне от {low} до {high}")
                clean[key] = number
                continue
            text = str(value).strip()
            if key in URL_FIELDS:
                allow_empty = key in {"prowlarr_url", "kinopoisk_base_url", "jellyfin_url"}
                text = _validate_url(key, text, allow_empty=allow_empty)
            elif len(text) > 2048:
                raise SettingsError(f"Слишком длинное значение поля «{key}»")
            clean[key] = text

        for key in clear_fields or []:
            if key in SECRET_FIELDS:
                clean[key] = ""

        if clean:
            self.db.set_settings(clean)
        return self.public()
