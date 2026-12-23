from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ReleasePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    source: str = "rutor"
    source_label: str | None = None
    title: str
    url: str | None = None
    magnet: str | None = None
    download_url: str | None = None
    info_hash: str | None = None
    size_bytes: int | None = None
    size: str | None = None
    seeders: int = 0
    leechers: int = 0
    published_at: str | None = None
    quality: str | None = None
    source_type: str | None = None
    group: str | None = None


class SubscribeIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    original_title: str | None = None
    tmdb_id: int | None = None
    kinopoisk_id: int | None = None
    metadata_source: Literal["tmdb", "kinopoisk"] | None = None
    year: int | None = None
    poster_path: str | None = None
    search_query: str | None = None
    seasons: list[int] | None = None
    quality: str = "1080p"
    min_seeders: int = Field(default=1, ge=0, le=1000)
    monitored: bool = True
    release: ReleasePayload | None = None


class SubscriptionPatch(BaseModel):
    monitored: bool | None = None
    quality: str | None = None
    min_seeders: int | None = Field(default=None, ge=0, le=1000)
    seasons: list[int] | None = None


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    qbittorrent_url: str | None = None
    qbittorrent_username: str | None = None
    qbittorrent_password: str | None = None
    qbittorrent_api_key: str | None = None
    qbittorrent_save_path: str | None = None
    qbittorrent_category: str | None = None
    qbittorrent_tags: str | None = None
    qbittorrent_verify_ssl: bool | None = None
    tmdb_api_key: str | None = None
    kinopoisk_api_key: str | None = None
    kinopoisk_base_url: str | None = None
    metadata_provider: Literal["tmdb", "kinopoisk"] | None = None
    rutor_base_url: str | None = None
    prowlarr_url: str | None = None
    prowlarr_api_key: str | None = None
    monitor_enabled: bool | None = None
    monitor_interval_minutes: int | None = None
    min_seeders_default: int | None = None
    clear_fields: list[str] = Field(default_factory=list)


class TestConnectionIn(BaseModel):
    service: Literal["qbittorrent", "tmdb", "kinopoisk", "prowlarr", "rutor"]
    overrides: dict[str, Any] = Field(default_factory=dict)
