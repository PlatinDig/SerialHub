from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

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
        verify_ssl: bool = True,
        timeout: float = 15.0,
    ):
        self.url = _clean_url(url)
        self.username = username or ""
        self.password = password or ""
        self.verify_ssl = verify_ssl
        self.timeout = timeout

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
            verify_ssl=bool(cfg.get("qbittorrent_verify_ssl", True)),
            timeout=timeout,
        )

    def _make_http(self) -> httpx.AsyncClient:
        headers = {
            "Referer": self.url + "/",
            "Origin": self.url,
            "User-Agent": "SerialHub/1.0",
        }
        return httpx.AsyncClient(
            base_url=self.url,
            timeout=self.timeout,
            verify=self.verify_ssl,
            headers=headers,
            follow_redirects=False,
        )

    async def _login(self, http: httpx.AsyncClient) -> None:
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
                return
            raise QBittorrentError("qBittorrent не принял логин или пароль.")

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[httpx.AsyncClient]:
        async with self._make_http() as http:
            await self._login(http)
            yield http

    @staticmethod
    async def _call(http: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await http.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise QBittorrentError("qBittorrent не ответил вовремя.") from exc
        except httpx.HTTPError as exc:
            raise QBittorrentError(f"Ошибка соединения с qBittorrent ({exc.__class__.__name__}).") from exc
        if response.status_code == 403:
            raise QBittorrentError("qBittorrent запретил доступ (403). Проверьте логин/пароль и настройки WebUI.")
        return response

    async def test_connection(self) -> dict[str, Any]:
        async with self._session() as http:
            version_resp = await self._call(http, "GET", "/api/v2/app/version")
            if version_resp.status_code >= 400:
                raise QBittorrentError(f"qBittorrent вернул ошибку {version_resp.status_code} при проверке версии.")
            transfer_resp = await self._call(http, "GET", "/api/v2/transfer/info")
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
        async with self._session() as http:
            response = await self._call(http, "GET", "/api/v2/transfer/info")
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
        async with self._session() as http:
            return await self._torrents_info(http, params)

    @staticmethod
    async def _torrents_info(http: httpx.AsyncClient, params: dict[str, str]) -> list[dict[str, Any]]:
        response = await QBittorrentClient._call(http, "GET", "/api/v2/torrents/info", params=params)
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
        data: dict[str, str] = {
            "urls": url,
            "tags": ",".join(_split_tags(tags, tag)),
            "contentLayout": "Subfolder",
        }
        if save_path:
            data["savepath"] = save_path
            data["autoTMM"] = "false"
        if category:
            data["category"] = category

        async with self._session() as http:
            if category:
                cat_resp = await self._call(http, "POST", "/api/v2/torrents/createCategory", data={"category": category})
                if cat_resp.status_code not in (200, 204, 409):
                    raise QBittorrentError(
                        f"Не удалось создать категорию «{category}» в qBittorrent (HTTP {cat_resp.status_code})."
                    )
            response = await self._call(http, "POST", "/api/v2/torrents/add", data=data)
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
                torrents = await self._torrents_info(http, {"tag": tag})
            except QBittorrentError:
                return None
            return torrents[0] if torrents else None
