from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SeasonNumber = Annotated[int, Field(ge=0, le=100)]


class ReleasePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(default=None, max_length=200)
    source: str = Field(default="rutor", min_length=1, max_length=50)
    source_label: str | None = Field(default=None, max_length=200)
    title: str = Field(min_length=1, max_length=500)
    url: str | None = Field(default=None, max_length=1000)
    magnet: str | None = Field(default=None, max_length=4000)
    download_url: str | None = Field(default=None, max_length=2000)
    info_hash: str | None = Field(default=None, max_length=64)
    size_bytes: int | None = Field(default=None, ge=0, le=10**15)
    size: str | None = Field(default=None, max_length=64)
    seeders: int = Field(default=0, ge=0, le=10_000_000)
    leechers: int = Field(default=0, ge=0, le=10_000_000)
    published_at: str | None = Field(default=None, max_length=64)
    quality: str | None = Field(default=None, max_length=32)
    source_type: str | None = Field(default=None, max_length=64)
    group: str | None = Field(default=None, max_length=200)


class SubscribeIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    original_title: str | None = Field(default=None, max_length=300)
    tmdb_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    kinopoisk_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    metadata_source: Literal["tmdb", "kinopoisk"] | None = None
    media_type: Literal["series", "movie"] = "series"
    is_animation: bool = False
    year: int | None = Field(default=None, ge=1800, le=2200)
    poster_path: str | None = Field(default=None, max_length=1000)
    search_query: str | None = Field(default=None, max_length=300)
    seasons: list[SeasonNumber] | None = Field(default=None, max_length=100)
    quality: str = Field(default="1080p", max_length=20)
    min_seeders: int = Field(default=1, ge=0, le=1000)
    monitored: bool = True
    release: ReleasePayload | None = None


class SubscriptionPatch(BaseModel):
    monitored: bool | None = None
    quality: str | None = Field(default=None, max_length=20)
    min_seeders: int | None = Field(default=None, ge=0, le=1000)
    seasons: list[SeasonNumber] | None = Field(default=None, max_length=100)


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    qbittorrent_url: str | None = Field(default=None, max_length=2048)
    qbittorrent_username: str | None = Field(default=None, max_length=256)
    qbittorrent_password: str | None = Field(default=None, max_length=4096)
    qbittorrent_api_key: str | None = Field(default=None, max_length=4096)
    qbittorrent_save_path: str | None = Field(default=None, max_length=2048)
    qbittorrent_category: str | None = Field(default=None, max_length=256)
    qbittorrent_tags: str | None = Field(default=None, max_length=1024)
    qbittorrent_verify_ssl: bool | None = None
    tmdb_api_key: str | None = Field(default=None, max_length=4096)
    kinopoisk_api_key: str | None = Field(default=None, max_length=4096)
    kinopoisk_base_url: str | None = Field(default=None, max_length=2048)
    kinopoisk_api: Literal["poiskkino", "kinopoiskapiunofficial"] | None = None
    metadata_provider: Literal["tmdb", "kinopoisk"] | None = None
    rutor_base_url: str | None = Field(default=None, max_length=2048)
    rutor_mirrors: str | None = Field(default=None, max_length=4096)
    rutracker_base_url: str | None = Field(default=None, max_length=2048)
    rutracker_mirrors: str | None = Field(default=None, max_length=4096)
    rutracker_username: str | None = Field(default=None, max_length=256)
    rutracker_password: str | None = Field(default=None, max_length=4096)
    rutracker_cookie: str | None = Field(default=None, max_length=4096)
    megapeer_enabled: bool | None = None
    megapeer_base_url: str | None = Field(default=None, max_length=2048)
    megapeer_mirrors: str | None = Field(default=None, max_length=4096)
    torrentgalaxy_enabled: bool | None = None
    torrentgalaxy_base_url: str | None = Field(default=None, max_length=2048)
    torrentgalaxy_mirrors: str | None = Field(default=None, max_length=4096)
    piratebay_enabled: bool | None = None
    piratebay_base_url: str | None = Field(default=None, max_length=2048)
    piratebay_mirrors: str | None = Field(default=None, max_length=4096)
    prowlarr_url: str | None = Field(default=None, max_length=2048)
    prowlarr_api_key: str | None = Field(default=None, max_length=4096)
    jellyfin_url: str | None = Field(default=None, max_length=2048)
    jellyfin_api_key: str | None = Field(default=None, max_length=4096)
    monitor_enabled: bool | None = None
    monitor_interval_minutes: int | None = None
    min_seeders_default: int | None = None
    search_cache_minutes: int | None = None
    metadata_cache_minutes: int | None = None
    catalog_cache_minutes: int | None = None
    clear_fields: list[str] = Field(default_factory=list, max_length=32)


class TestConnectionIn(BaseModel):
    service: Literal[
        "qbittorrent",
        "tmdb",
        "kinopoisk",
        "prowlarr",
        "rutor",
        "rutracker",
        "megapeer",
        "torrentgalaxy",
        "piratebay",
        "jellyfin",
    ]
    overrides: dict[str, Any] = Field(default_factory=dict, max_length=20)


class LoginIn(BaseModel):
    password: str = Field(min_length=1, max_length=1024)
