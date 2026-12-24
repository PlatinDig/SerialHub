from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from .settings import SettingsService

logger = logging.getLogger("serialhub.qbittorrent")


class QBittorrentError(Exception):
    pass


class TorrentExistsError(QBittorrentError):
    pass


def _clean_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _split_tags(*values: str | None) -> list[str]:
    tags: list[str] = []
    for value in values:
        for tag in str(value or "").split(","):
            tag = tag.strip()
            if tag and tag not in tags:
                tags.append(tag)
    return tags


class QBittorrentClient:
    def __init__(
        self,
        url: str,
        username: str,
        password: str,
        *,
        api_key: str = "",
        verify_ssl: bool = True,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.url = _clean_url(url)
        self.username = username or ""
        self.password = password or ""
        self.api_key = (api_key or "").strip()
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._authenticated = False
        # None → not chosen yet, "api_key" → Bearer/X-API-Key, "cookie" → SID, "anonymous" → localhost bypass.
        self._auth_mode: str | None = None
        self._auth_lock = asyncio.Lock()
        self._known_categories: set[str] = set()
        self._default_save_path: str | None = None

    @classmethod
    def from_settings(
        cls,
        settings: SettingsService,
        overrides: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> "QBittorrentClient":
        cfg = settings.effective()
        if overrides:
            for key, value in overrides.items():
                if value is not None and value != "":
                    cfg[key] = value
        return cls(
            cfg["qbittorrent_url"],
            cfg["qbittorrent_username"],
            cfg["qbittorrent_password"],
            api_key=str(cfg.get("qbittorrent_api_key") or ""),
            verify_ssl=bool(cfg.get("qbittorrent_verify_ssl", True)),
            timeout=timeout,
        )

    # ------------------------------------------------------------------
    # HTTP session / auth
    # ------------------------------------------------------------------

    def _new_http(self) -> httpx.AsyncClient:
        headers = {
            "Referer": self.url + "/",
            "Origin": self.url,
            "User-Agent": "SerialHub/1.2",
        }
        connect_timeout = min(2.0, float(self.timeout))
        kwargs: dict[str, Any] = {
            "base_url": self.url,
            "timeout": httpx.Timeout(self.timeout, connect=connect_timeout),
            "verify": self.verify_ssl,
            "headers": headers,
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = self._new_http()
            self._authenticated = False
            self._auth_mode = None
            self._known_categories.clear()
            self._default_save_path = None
        return self._http

    async def aclose(self) -> None:
        http = self._http
        self._http = None
        self._authenticated = False
        if http is not None and not http.is_closed:
            await http.aclose()

    async def _login_locked(self, http: httpx.AsyncClient) -> None:
        try:
            response = await http.post(
                "/api/v2/auth/login",
                data={"username": self.username, "password": self.password},
            )
        except httpx.TimeoutException as exc:
            raise QBittorrentError("qBittorrent не ответил вовремя. Проверьте адрес WebUI.") from exc
        except httpx.HTTPError as exc:
            raise QBittorrentError(
                f"Не удалось подключиться к qBittorrent ({exc.__class__.__name__}). Проверьте адрес и доступность WebUI."
            ) from exc
        if response.status_code == 403:
            raise QBittorrentError("qBittorrent отклонил вход (403): неверный логин/пароль или IP заблокирован.")
        if response.status_code == 401:
            raise QBittorrentError("qBittorrent не принял логин или пароль (401). Проверьте данные в настройках.")
        if response.status_code == 404:
            raise QBittorrentError("WebUI qBittorrent не найден по указанному адресу (404).")
        if response.status_code >= 400:
            raise QBittorrentError(f"qBittorrent ответил ошибкой {response.status_code} при входе.")
        if response.text.strip().lower().startswith("fails"):
            # A common local setup bypasses authentication for localhost. If the
            # API answers without a session, continue without credentials.
            try:
                probe = await http.get("/api/v2/app/version")
            except httpx.HTTPError:
                probe = None
            if probe is not None and probe.status_code == 200:
                self._auth_mode = "anonymous"
                return
            raise QBittorrentError("qBittorrent не принял логин или пароль.")
        self._auth_mode = "cookie"

    async def _ensure_auth(self, http: httpx.AsyncClient) -> None:
        if self._authenticated:
            return
        async with self._auth_lock:
            if self._authenticated:
                return
            if self.api_key and self._auth_mode is None:
                # API keys (qBittorrent 5.2+, WebAPI 2.14.1+) need no cookie login.
                self._auth_mode = "api_key"
                self._authenticated = True
                return
            await self._login_locked(http)
            self._authenticated = True

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        http = await self._get_http()
        await self._ensure_auth(http)
        extra_headers = dict(kwargs.pop("headers", None) or {})
        retried = False
        while True:
            headers = dict(extra_headers)
            if self._auth_mode == "api_key" and self.api_key:
                headers.setdefault("Authorization", f"Bearer {self.api_key}")
                headers.setdefault("X-API-Key", self.api_key)
            try:
                response = await http.request(method, path, headers=headers or None, **kwargs)
            except httpx.TimeoutException as exc:
                raise QBittorrentError("qBittorrent не ответил вовремя.") from exc
            except httpx.HTTPError as exc:
                raise QBittorrentError(f"Ошибка соединения с qBittorrent ({exc.__class__.__name__}).") from exc
            if response.status_code in (401, 403) and not retried and path != "/api/v2/auth/login":
                retried = True
                async with self._auth_lock:
                    if self._auth_mode == "api_key":
                        if not self.password:
                            raise QBittorrentError(
                                "qBittorrent отклонил API-ключ (401/403). Проверьте API-ключ в настройках WebUI "
                                "или укажите логин и пароль."
                            )
                        self._auth_mode = None
                        self._authenticated = False
                        try:
                            await self._login_locked(http)
                        except QBittorrentError as exc:
                            raise QBittorrentError(
                                f"qBittorrent отклонил API-ключ, а вход по логину и паролю не удался: {exc}"
                            ) from exc
                        self._authenticated = True
                    else:
                        self._authenticated = False
                        self._auth_mode = None
                        await self._login_locked(http)
                        self._authenticated = True
                continue
            if response.status_code == 403:
                raise QBittorrentError("qBittorrent запретил доступ (403). Проверьте логин/пароль и настройки WebUI.")
            if response.status_code == 401:
                raise QBittorrentError("qBittorrent отклонил запрос (401). Проверьте логин, пароль или API-ключ.")
            return response

    async def _default_save_path_cached(self) -> str:
        if self._default_save_path is not None:
            return self._default_save_path
        try:
            response = await self._request("GET", "/api/v2/app/preferences")
            if response.status_code != 200:
                return ""
            data = response.json()
        except (QBittorrentError, ValueError):
            # Don't cache a transient failure: the next add will retry.
            return ""
        path = str(data.get("save_path") or "").strip() if isinstance(data, dict) else ""
        self._default_save_path = path
        return path

    # ------------------------------------------------------------------
    # API methods
    # ------------------------------------------------------------------

    async def test_connection(self) -> dict[str, Any]:
        version_resp = await self._request("GET", "/api/v2/app/version")
        if version_resp.status_code >= 400:
            raise QBittorrentError(f"qBittorrent вернул ошибку {version_resp.status_code} при проверке версии.")
        transfer_resp = await self._request("GET", "/api/v2/transfer/info")
        transfer: dict[str, Any] = {}
        if transfer_resp.status_code == 200:
            try:
                transfer = transfer_resp.json()
            except ValueError:
                transfer = {}
        return {
            "ok": True,
            "version": version_resp.text.strip(),
            "transfer": {
                "dl_info_speed": transfer.get("dl_info_speed", 0),
                "up_info_speed": transfer.get("up_info_speed", 0),
                "dl_info_data": transfer.get("dl_info_data", 0),
                "up_info_data": transfer.get("up_info_data", 0),
            },
        }

    async def transfer_info(self) -> dict[str, Any]:
        response = await self._request("GET", "/api/v2/transfer/info")
        if response.status_code >= 400:
            raise QBittorrentError(f"qBittorrent вернул ошибку {response.status_code}.")
        try:
            return response.json()
        except ValueError as exc:
            raise QBittorrentError("qBittorrent вернул некорректный ответ.") from exc

    async def torrents_info(self, *, tag: str | None = None, hashes: list[str] | None = None) -> list[dict[str, Any]]:
        params: dict[str, str] = {}
        if tag:
            params["tag"] = tag
        if hashes:
            params["hashes"] = "|".join(h for h in hashes if h)
        return await self._torrents_info(params)

    async def _torrents_info(self, params: dict[str, str]) -> list[dict[str, Any]]:
        response = await self._request("GET", "/api/v2/torrents/info", params=params)
        if response.status_code >= 400:
            raise QBittorrentError(f"qBittorrent вернул ошибку {response.status_code} при запросе списка раздач.")
        try:
            data = response.json()
        except ValueError as exc:
            raise QBittorrentError("qBittorrent вернул некорректный список раздач.") from exc
        return data if isinstance(data, list) else []

    async def add_torrent(
        self,
        *,
        url: str,
        tag: str,
        save_path: str = "",
        category: str = "",
        tags: str = "",
    ) -> dict[str, Any] | None:
        """Add a magnet/torrent URL and return the matching torrent info if
        qBittorrent already shows it (used to learn the info hash)."""
        if not url:
            raise QBittorrentError("Пустая ссылка для добавления в qBittorrent.")
        # Always keep automatic torrent management off: otherwise qBittorrent
        # puts the torrent into an implicit "<save_path>/<category>" folder
        # (e.g. "Сериалы"), which Jellyfin then mistakes for a TV series.
        data: dict[str, str] = {
            "urls": url,
            "tags": ",".join(_split_tags(tags, tag)),
            "contentLayout": "Subfolder",
            "autoTMM": "false",
        }
        effective_save_path = (save_path or "").strip()
        if not effective_save_path:
            # Resolve qBittorrent's default folder explicitly so category paths
            # can never add an extra folder level inside the Jellyfin library.
            effective_save_path = await self._default_save_path_cached()
        if effective_save_path:
            data["savepath"] = effective_save_path
        if category:
            data["category"] = category

        if category and category not in self._known_categories:
            cat_resp = await self._request(
                "POST", "/api/v2/torrents/createCategory", data={"category": category}
            )
            if cat_resp.status_code in (200, 204, 409):
                self._known_categories.add(category)
            else:
                raise QBittorrentError(
                    f"Не удалось создать категорию «{category}» в qBittorrent (HTTP {cat_resp.status_code})."
                )
        response = await self._request("POST", "/api/v2/torrents/add", data=data)
        if response.status_code == 409:
            raise TorrentExistsError("Эта раздача уже есть в qBittorrent.")
        if response.status_code == 415:
            raise QBittorrentError("qBittorrent счёл торрент некорректным (415).")
        if response.status_code not in (200, 202):
            raise QBittorrentError(f"qBittorrent отклонил добавление раздачи (HTTP {response.status_code}).")
        text = response.text.strip().lower()
        if response.status_code == 200 and text.startswith("fails"):
            raise QBittorrentError("qBittorrent отклонил добавление раздачи (возможно, она уже добавлена).")
        # Fetch the torrent right away so we can store its info hash even
        # when the indexer gave us only an HTTP .torrent URL.
        try:
            torrents = await self._torrents_info({"tag": tag})
        except QBittorrentError:
            return None
        return torrents[0] if torrents else None

    async def delete_torrents(self, hashes: list[str], *, delete_files: bool = False) -> None:
        """Remove torrents from qBittorrent.

        By default downloaded files are kept on disk so episodes already
        imported by Jellyfin are not lost when a subscription gets a newer
        release.
        """
        clean = [str(value).strip().lower() for value in hashes if str(value or "").strip()]
        if not clean:
            return
        response = await self._request(
            "POST",
            "/api/v2/torrents/delete",
            data={
                "hashes": "|".join(dict.fromkeys(clean)),
                "deleteFiles": "true" if delete_files else "false",
            },
        )
        if response.status_code not in (200, 204):
            raise QBittorrentError(
                f"qBittorrent не смог удалить раздачу (HTTP {response.status_code})."
            )
