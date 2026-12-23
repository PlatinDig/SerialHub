from __future__ import annotations

from copy import deepcopy
from typing import Any
from urllib.parse import urlparse

from .config import BOOL_FIELDS, DEFAULT_SETTINGS, INT_FIELDS, METADATA_PROVIDERS, SECRET_FIELDS
from .db import Database

URL_FIELDS = ("qbittorrent_url", "rutor_base_url", "prowlarr_url", "kinopoisk_base_url")


class SettingsError(ValueError):
    pass


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "да"}
    return bool(value)


def _validate_url(field: str, value: str, *, allow_empty: bool = False) -> str:
    value = (value or "").strip().rstrip("/")
    if not value:
        if allow_empty:
            return ""
        raise SettingsError(f"Поле «{field}» не может быть пустым")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SettingsError(f"Поле «{field}» должно быть полным URL, например http://localhost:8080")
    return value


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
                clean[key] = str(value).strip()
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
                allow_empty = key in {"prowlarr_url", "kinopoisk_base_url"}
                text = _validate_url(key, text, allow_empty=allow_empty)
            elif key in {"qbittorrent_username", "qbittorrent_save_path", "qbittorrent_category", "qbittorrent_tags"}:
                pass
            clean[key] = text

        for key in clear_fields or []:
            if key in SECRET_FIELDS:
                clean[key] = ""

        if clean:
            self.db.set_settings(clean)
        return self.public()
