from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

from .config import APP_VERSION
from .localization import has_cyrillic, localize_genres
from .release_parser import normalize_text
from .security import is_http_url
from .settings import SettingsService

logger = logging.getLogger("serialhub.jellyfin")

TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"
ALLOWED_IMAGE_HOSTS = ("image.tmdb.org", "kinopoiskapiunofficial.tech")
ALLOWED_IMAGE_SUFFIXES = (".yandex.net",)
MAX_IMAGE_BYTES = 12 * 1024 * 1024
USER_AGENT = f"SerialHub/{APP_VERSION}"


class JellyfinError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _clean_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def resolve_image_url(raw: Any, *, size: str = "w780") -> str | None:
    """Turn a stored poster/backdrop value into an absolute image URL.

    Relative paths belong to TMDB. Absolute URLs are allowed only for known
    image hosts so a crafted subscription cannot make SerialHub fetch internal
    network addresses (SSRF).
    """
    value = str(raw or "").strip()
    if not value or len(value) > 2048:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_]+", str(size or "")):
        return None
    if value.startswith("/") and not value.startswith("//"):
        if any(ord(ch) <= 32 or ord(ch) == 127 for ch in value) or ".." in value:
            return None
        if not re.fullmatch(r"/[A-Za-z0-9._~/\-]+", value):
            return None
        return f"{TMDB_IMAGE_BASE}/{size}{value}"
    safe = is_http_url(value)
    if not safe:
        return None
    try:
        host = (urlsplit(safe).hostname or "").lower()
    except ValueError:
        return None
    if host in ALLOWED_IMAGE_HOSTS or any(host.endswith(suffix) for suffix in ALLOWED_IMAGE_SUFFIXES):
        return safe
    return None


def build_item_fields(
    sub: dict[str, Any],
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the Jellyfin BaseItemDto patch for a subscription.

    Fields are kept in Russian: fresh provider details (if supplied) take
    precedence over stored metadata, English TMDB genres are translated and an
    English original title is not written over a Russian series title.
    """
    meta = dict(sub.get("metadata") or {})
    if details:
        for key in ("overview", "genres", "vote_average", "first_air_date", "release_date", "runtime"):
            value = details.get(key)
            if value not in (None, "", []):
                meta[key] = value
    fields: dict[str, Any] = {}

    title = str(sub.get("title") or (details or {}).get("title") or "").strip()
    if title:
        fields["Name"] = title
        fields["SortName"] = title

    original = str((details or {}).get("original_title") or sub.get("original_title") or "").strip()
    if original and original != title:
        if has_cyrillic(original) or not has_cyrillic(title):
            fields["OriginalTitle"] = original
        else:
            # The UI/library title is Russian — do not add an English original title.
            fields["OriginalTitle"] = title

    try:
        year = int(sub.get("year")) if sub.get("year") is not None else None
    except (TypeError, ValueError):
        year = None
    if year and 1800 <= year <= 2200:
        fields["ProductionYear"] = year

    overview = str(meta.get("overview") or "").strip()
    if overview and (has_cyrillic(overview) or not has_cyrillic(title)):
        fields["Overview"] = overview[:4000]

    genres = localize_genres(meta.get("genres") or [])
    if genres:
        fields["Genres"] = genres[:20]

    try:
        rating = float(meta.get("vote_average") or 0)
    except (TypeError, ValueError):
        rating = 0.0
    if rating > 0:
        fields["CommunityRating"] = round(rating, 1)

    air_date = str(meta.get("first_air_date") or meta.get("release_date") or "").strip()
    if air_date:
        try:
            date.fromisoformat(air_date[:10])
        except ValueError:
            pass
        else:
            fields["PremiereDate"] = f"{air_date[:10]}T00:00:00.0000000Z"

    provider_ids: dict[str, str] = {}
    if sub.get("tmdb_id"):
        try:
            provider_ids["Tmdb"] = str(int(sub["tmdb_id"]))
        except (TypeError, ValueError):
            pass
    if sub.get("kinopoisk_id"):
        try:
            provider_ids["Kinopoisk"] = str(int(sub["kinopoisk_id"]))
        except (TypeError, ValueError):
            pass
    if provider_ids:
        fields["ProviderIds"] = provider_ids

    return fields


def _normalize_segment(value: str) -> str:
    return normalize_text(value)


def match_series_items(items: list[dict[str, Any]], sub: dict[str, Any]) -> list[dict[str, Any]]:
    """Pick Jellyfin Series items belonging to a subscription.

    Matching is based on Jellyfin provider IDs (strongest), downloaded release
    folder names inside the item path, and finally the series title.
    """
    names = [
        name
        for name in dict.fromkeys(
            [
                _normalize_segment(str(sub.get("title") or "")),
                _normalize_segment(str(sub.get("original_title") or "")),
            ]
        )
        if name
    ]
    release_names = [
        name
        for name in dict.fromkeys(
            _normalize_segment(str(download.get("title") or ""))
            for download in (sub.get("downloads") or [])
        )
        if name
    ]
    tmdb_id = str(sub.get("tmdb_id") or "").strip()
    kinopoisk_id = str(sub.get("kinopoisk_id") or "").strip()
    try:
        sub_year = int(sub.get("year")) if sub.get("year") is not None else None
    except (TypeError, ValueError):
        sub_year = None

    media_type = sub.get("media_type") or "series"
    expected_types = {"Movie"} if media_type == "movie" else {"Series"}
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("Type") or item.get("type") or "").strip()
        if item_type and item_type not in expected_types:
            continue
        item_id = str(item.get("Id") or item.get("id") or "").strip()
        if not item_id:
            continue
        provider_ids_raw = item.get("ProviderIds") or {}
        provider_ids: dict[str, str] = {}
        if isinstance(provider_ids_raw, dict):
            provider_ids = {str(key).lower(): str(value) for key, value in provider_ids_raw.items()}

        score = 0
        if tmdb_id and provider_ids.get("tmdb") == tmdb_id:
            score += 100
        if kinopoisk_id and provider_ids.get("kinopoisk") == kinopoisk_id:
            score += 100

        name_norm = _normalize_segment(str(item.get("Name") or item.get("name") or ""))
        path = str(item.get("Path") or item.get("path") or "").replace("\\", "/")
        segments = [
            _normalize_segment(segment)
            for segment in path.split("/")
            if segment.strip()
        ]
        if release_names and any(
            release in name_norm or any(release in segment for segment in segments)
            for release in release_names
        ):
            score += 60
        if names and any(
            candidate == name_norm
            or any(segment == candidate or segment.startswith(candidate + " ") for segment in segments)
            or re.search(rf"(?<!\w){re.escape(candidate)}(?!\w)", name_norm)
            for candidate in names
        ):
            score += 30

        if score > 0 and sub_year:
            try:
                item_year = int(item.get("ProductionYear") or item.get("production_year") or 0)
            except (TypeError, ValueError):
                item_year = 0
            if item_year and item_year == sub_year:
                score += 5

        if score > 0:
            scored.append((score, item_id, item))

    if not scored:
        return []
    strong = [entry for entry in scored if entry[0] >= 60]
    if strong:
        chosen = strong
    else:
        best = max(entry[0] for entry in scored)
        chosen = [entry for entry in scored if entry[0] == best]
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _, item_id, item in chosen:
        if item_id in seen:
            continue
        seen.add(item_id)
        result.append(item)
    return result


class JellyfinClient:
    def __init__(
        self,
        settings: SettingsService,
        *,
        url_override: str | None = None,
        api_key_override: str | None = None,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.timeout = timeout
        self._url_override = url_override
        self._api_key_override = api_key_override
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._http_config: tuple[str, str] | None = None

    def _url(self) -> str:
        if self._url_override is not None:
            return _clean_url(self._url_override)
        cfg = self.settings.effective()
        return _clean_url(str(cfg.get("jellyfin_url") or ""))

    def _api_key(self) -> str:
        if self._api_key_override is not None:
            value = self._api_key_override
        else:
            value = self.settings.effective().get("jellyfin_api_key") or ""
        return str(value).strip().replace("\r", "").replace("\n", "")

    def is_configured(self) -> bool:
        return bool(self._url() and self._api_key())

    def _new_http(self) -> httpx.AsyncClient:
        url = self._url()
        api_key = self._api_key()
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "X-Emby-Token": api_key,
            "Authorization": f'MediaBrowser Token="{api_key}", Client="SerialHub", Device="SerialHub", Version="{APP_VERSION}"',
        }
        kwargs: dict[str, Any] = {
            "base_url": url,
            "timeout": httpx.Timeout(self.timeout, connect=min(3.0, float(self.timeout))),
            "headers": headers,
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _get_http(self) -> httpx.AsyncClient:
        config = (self._url(), self._api_key())
        if self._http is not None and self._http_config != config:
            await self.aclose()
        if self._http is None or self._http.is_closed:
            self._http = self._new_http()
            self._http_config = config
        return self._http

    async def aclose(self) -> None:
        http = self._http
        self._http = None
        self._http_config = None
        if http is not None and not http.is_closed:
            await http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if not self._url() or not self._api_key():
            raise JellyfinError("Jellyfin не настроен: укажите адрес и API-ключ в настройках.", 503)
        http = await self._get_http()
        try:
            response = await http.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise JellyfinError("Jellyfin не ответил вовремя. Проверьте адрес сервера.") from exc
        except httpx.HTTPError as exc:
            raise JellyfinError(
                f"Не удалось подключиться к Jellyfin ({exc.__class__.__name__}). Проверьте адрес и доступность сервера."
            ) from exc
        if response.status_code in (401, 403):
            raise JellyfinError(
                "Jellyfin отклонил API-ключ (401/403). Создайте ключ в Jellyfin: Dashboard → API Keys.",
                401,
            )
        if response.status_code >= 400:
            raise JellyfinError(f"Jellyfin ответил ошибкой {response.status_code}.", 502)
        return response

    async def test_connection(self) -> dict[str, Any]:
        response = await self._request("GET", "/System/Info")
        try:
            data = response.json()
        except ValueError as exc:
            raise JellyfinError("Jellyfin вернул некорректный ответ.") from exc
        if not isinstance(data, dict):
            data = {}
        version = str(data.get("Version") or "").strip()
        server_name = str(data.get("ServerName") or "").strip()
        label = f"Jellyfin {version}".strip() if version else "Jellyfin"
        if server_name:
            label = f"{label} ({server_name})"
        return {
            "ok": True,
            "version": version or None,
            "server_name": server_name or None,
            "message": f"{label} на связи",
        }

    async def refresh_library(self) -> None:
        await self._request("POST", "/Library/Refresh")

    async def _list_items(self, params: dict[str, str], *, error_message: str) -> list[dict[str, Any]]:
        response = await self._request("GET", "/Items", params=params)
        try:
            data = response.json()
        except ValueError as exc:
            raise JellyfinError(error_message) from exc
        items = data.get("Items") if isinstance(data, dict) else None
        return [item for item in (items or []) if isinstance(item, dict)]

    async def list_series(self) -> list[dict[str, Any]]:
        return await self._list_items(
            {
                "Recursive": "true",
                "IncludeItemTypes": "Series",
                "Fields": "Path,ProviderIds,ProductionYear,Overview,OriginalTitle,Genres",
                "Limit": "1000",
            },
            error_message="Jellyfin вернул некорректный список сериалов.",
        )

    async def list_movies(self) -> list[dict[str, Any]]:
        return await self._list_items(
            {
                "Recursive": "true",
                "IncludeItemTypes": "Movie",
                "Fields": "Path,ProviderIds,ProductionYear,Overview,OriginalTitle,Genres,PremiereDate",
                "Limit": "1000",
            },
            error_message="Jellyfin вернул некорректный список фильмов.",
        )

    async def list_seasons(self, series_id: str) -> list[dict[str, Any]]:
        return await self._list_items(
            {
                "ParentId": str(series_id),
                "Recursive": "true",
                "IncludeItemTypes": "Season",
                "Fields": "Overview,Path,ProviderIds",
                "Limit": "500",
            },
            error_message="Jellyfin вернул некорректный список сезонов.",
        )

    async def list_episodes(self, series_id: str) -> list[dict[str, Any]]:
        return await self._list_items(
            {
                "ParentId": str(series_id),
                "Recursive": "true",
                "IncludeItemTypes": "Episode",
                "Fields": "Overview,Path,ProviderIds",
                "Limit": "5000",
            },
            error_message="Jellyfin вернул некорректный список серий.",
        )

    async def get_item(self, item_id: str) -> dict[str, Any]:
        """Load the current Jellyfin item DTO.

        Jellyfin's POST /Items/{id} replaces the whole DTO and crashes (500)
        when Tags or ProviderIds are missing, so updates must merge into the
        current object. /Items?Ids=... works with an API key (unlike
        /Items/{id}, which expects a user context).
        """
        response = await self._request(
            "GET",
            "/Items",
            params={
                "Ids": str(item_id),
                "Recursive": "true",
                "Fields": "Path,ProviderIds,ProductionYear,Overview,OriginalTitle,Genres,Tags,SortName,DateCreated",
                "EnableImages": "false",
                "EnableUserData": "false",
            },
        )
        try:
            data = response.json()
        except ValueError as exc:
            raise JellyfinError("Jellyfin вернул некорректные данные элемента.") from exc
        items = data.get("Items") if isinstance(data, dict) else None
        for item in items or []:
            if isinstance(item, dict) and str(item.get("Id") or item.get("id") or "") == str(item_id):
                return item
        if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
            return items[0]
        raise JellyfinError("Jellyfin не вернул данные элемента для обновления.")

    async def update_item_metadata(self, item_id: str, fields: dict[str, Any]) -> None:
        current = await self.get_item(item_id)
        payload = dict(current)
        # These collections are only touched by Jellyfin when non-null. Do not
        # echo them back so existing people/studios/taglines stay untouched.
        for key in (
            "People",
            "Studios",
            "Taglines",
            "ProductionLocations",
            "AlbumArtists",
            "ArtistItems",
        ):
            payload.pop(key, None)
        # Empty lock/day lists would otherwise overwrite existing values.
        for key in ("LockedFields", "AirDays"):
            if payload.get(key) in (None, []):
                payload.pop(key, None)

        patch = dict(fields)
        patch_provider_ids = patch.pop("ProviderIds", None)
        existing_provider_ids = payload.get("ProviderIds")
        merged_provider_ids: dict[str, str] = {}
        if isinstance(existing_provider_ids, dict):
            merged_provider_ids.update(
                {
                    str(key): str(value)
                    for key, value in existing_provider_ids.items()
                    if value is not None and str(value) != ""
                }
            )
        if isinstance(patch_provider_ids, dict):
            merged_provider_ids.update(
                {
                    str(key): str(value)
                    for key, value in patch_provider_ids.items()
                    if value is not None and str(value) != ""
                }
            )
        payload.update(patch)
        payload["ProviderIds"] = merged_provider_ids

        tags = payload.get("Tags")
        if isinstance(tags, list):
            payload["Tags"] = [str(tag) for tag in tags if tag is not None]
        else:
            payload["Tags"] = []

        await self._request("POST", f"/Items/{quote(str(item_id), safe='')}", json=payload)

    async def upload_image(
        self,
        item_id: str,
        image_type: str,
        data: bytes,
        content_type: str,
        *,
        index: int | None = None,
    ) -> None:
        path = f"/Items/{quote(str(item_id), safe='')}/Images/{quote(image_type, safe='')}"
        if index is not None:
            path += f"/{int(index)}"
        await self._request(
            "POST",
            path,
            content=data,
            headers={"Content-Type": content_type or "image/jpeg"},
        )

    async def download_image(
        self,
        url: str,
        *,
        max_bytes: int = MAX_IMAGE_BYTES,
    ) -> tuple[bytes, str]:
        """Download a poster/backdrop from an external image host.

        A separate HTTP client without Jellyfin credentials is used so the API
        key is never sent to third-party servers. Redirects are followed
        manually and every target is checked against the image host allowlist.
        """
        return await fetch_remote_image(
            url,
            timeout=float(self.timeout),
            max_bytes=max_bytes,
            transport=self._transport,
        )


async def fetch_remote_image(
    url: str,
    *,
    timeout: float = 20.0,
    max_bytes: int = MAX_IMAGE_BYTES,
    transport: httpx.AsyncBaseTransport | None = None,
    user_agent: str = USER_AGENT,
) -> tuple[bytes, str]:
    """Fetch an image from an allowlisted host, validating every redirect hop."""
    safe = resolve_image_url(url)
    if not safe:
        raise JellyfinError("Некорректная ссылка на изображение.")
    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(min(20.0, float(timeout)), connect=min(5.0, float(timeout))),
        "follow_redirects": False,
        "headers": {"User-Agent": user_agent, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"},
    }
    if transport is not None:
        kwargs["transport"] = transport
    current = safe
    try:
        async with httpx.AsyncClient(**kwargs) as http:
            for _ in range(4):
                async with http.stream("GET", current) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location") or ""
                        if not location:
                            raise JellyfinError("Сервер изображений вернул редирект без адреса.")
                        next_url = resolve_image_url(urljoin(str(response.url), location))
                        if not next_url:
                            raise JellyfinError("Редирект изображения ведёт на недопустимый адрес.")
                        current = next_url
                        continue
                    if response.status_code != 200:
                        raise JellyfinError(f"Сервер изображений ответил ошибкой {response.status_code}.")
                    content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                    if not content_type.startswith("image/"):
                        raise JellyfinError("Сервер изображений вернул не изображение.")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise JellyfinError("Изображение слишком большое.")
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    if not data:
                        raise JellyfinError("Сервер изображений вернул пустой файл.")
                    return data, content_type
    except JellyfinError:
        raise
    except httpx.TimeoutException as exc:
        raise JellyfinError("Сервер изображений не ответил вовремя.") from exc
    except httpx.HTTPError as exc:
        raise JellyfinError(f"Не удалось загрузить изображение ({exc.__class__.__name__}).") from exc
    raise JellyfinError("Слишком много редиректов при загрузке изображения.")
