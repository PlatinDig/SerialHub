from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from app.qbittorrent import QBittorrentClient, QBittorrentError, TorrentExistsError

HASH_A = "a" * 40
HASH_B = "b" * 40


class DummySettings:
    def __init__(self, **values: Any) -> None:
        self.values: dict[str, Any] = {
            "qbittorrent_url": "http://qb.test:8080",
            "qbittorrent_username": "admin",
            "qbittorrent_password": "pw",
            "qbittorrent_api_key": "",
            "qbittorrent_verify_ssl": True,
            **values,
        }

    def effective(self) -> dict[str, Any]:
        return dict(self.values)


def make_client(handler, **kwargs: Any) -> tuple[QBittorrentClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = QBittorrentClient(
        "http://qb.test:8080",
        kwargs.pop("username", "admin"),
        kwargs.pop("password", "pw"),
        transport=httpx.MockTransport(wrapped),
        timeout=3.0,
        **kwargs,
    )
    return client, seen


def form_of(request: httpx.Request) -> dict[str, str]:
    parsed = parse_qs(request.content.decode("utf-8"))
    return {key: values[0] for key, values in parsed.items()}


def test_from_settings_reads_api_key_and_overrides():
    settings = DummySettings(qbittorrent_api_key="saved-key")
    client = QBittorrentClient.from_settings(settings)  # type: ignore[arg-type]
    assert client.api_key == "saved-key"
    assert client.url == "http://qb.test:8080"
    client2 = QBittorrentClient.from_settings(settings, overrides={"qbittorrent_api_key": "override"})  # type: ignore[arg-type]
    assert client2.api_key == "override"
    # Empty override values do not erase stored settings.
    client3 = QBittorrentClient.from_settings(settings, overrides={"qbittorrent_api_key": ""})  # type: ignore[arg-type]
    assert client3.api_key == "saved-key"


@pytest.mark.asyncio
async def test_api_key_auth_skips_login_and_reuses_session():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers.get("Authorization") == "Bearer secret-key"
        assert request.headers.get("X-API-Key") == "secret-key"
        if request.url.path == "/api/v2/app/version":
            return httpx.Response(200, text="v5.2.2")
        if request.url.path == "/api/v2/transfer/info":
            return httpx.Response(200, json={"dl_info_speed": 10})
        if request.url.path == "/api/v2/torrents/info":
            return httpx.Response(200, json=[{"hash": HASH_A, "name": "Мажор"}])
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(200, text="Ok.")
        return httpx.Response(404)

    client, requests_seen = make_client(handler, api_key="secret-key")
    try:
        info = await client.test_connection()
        assert info["version"] == "v5.2.2"
        assert info["transfer"]["dl_info_speed"] == 10
        torrents = await client.torrents_info(tag="serialhub")
        assert torrents[0]["hash"] == HASH_A
        transfer = await client.transfer_info()
        assert transfer["dl_info_speed"] == 10
        first_http = client._http
        assert first_http is not None
        # The session (HTTP client) is cached between calls, no re-login happens.
        assert client._http is first_http
        assert all(r.url.path != "/api/v2/auth/login" for r in requests_seen)
        assert len(requests_seen) == 4
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_delete_torrents_keeps_files_by_default():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v2/torrents/delete":
            return httpx.Response(200)
        return httpx.Response(404)

    client, _ = make_client(handler, api_key="secret-key")
    try:
        await client.delete_torrents([HASH_A, HASH_B, HASH_A])
        await client.delete_torrents([HASH_B], delete_files=True)
        delete_calls = [r for r in seen if r.url.path == "/api/v2/torrents/delete"]
        assert len(delete_calls) == 2
        first = form_of(delete_calls[0])
        assert first == {"hashes": f"{HASH_A}|{HASH_B}", "deleteFiles": "false"}
        second = form_of(delete_calls[1])
        assert second == {"hashes": HASH_B, "deleteFiles": "true"}
        # Empty hash lists do not hit qBittorrent.
        await client.delete_torrents([])
        assert len([r for r in seen if r.url.path == "/api/v2/torrents/delete"]) == 2

        async def failing(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

        bad_client, _ = make_client(failing, api_key="secret-key")
        try:
            with pytest.raises(QBittorrentError):
                await bad_client.delete_torrents([HASH_A])
        finally:
            await bad_client.aclose()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_api_key_rejected_falls_back_to_login_and_cookie():
    seen: list[httpx.Request] = []
    state = {"logged_in": False}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v2/auth/login":
            # The login request must not carry the API key header, otherwise
            # qBittorrent treats it as an API-key request and rejects it.
            assert "authorization" not in request.headers
            assert "x-api-key" not in request.headers
            data = form_of(request)
            assert data == {"username": "admin", "password": "pw"}
            state["logged_in"] = True
            return httpx.Response(200, text="Ok.", headers={"Set-Cookie": "SID=session1; path=/"})
        if request.headers.get("Authorization") == "Bearer bad-key":
            return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="qBittorrent"'})
        if "SID=session1" in request.headers.get("Cookie", ""):
            if request.url.path == "/api/v2/app/version":
                return httpx.Response(200, text="v5.2.2")
            if request.url.path == "/api/v2/transfer/info":
                return httpx.Response(200, json={})
            if request.url.path == "/api/v2/torrents/info":
                return httpx.Response(200, json=[])
        return httpx.Response(403)

    client, _ = make_client(handler, api_key="bad-key", password="pw")
    try:
        info = await client.test_connection()
        assert info["version"] == "v5.2.2"
        assert await client.torrents_info() == []
        # Login happened exactly once; the cookie-based session is reused.
        logins = [r for r in seen if r.url.path == "/api/v2/auth/login"]
        assert len(logins) == 1
        assert state["logged_in"] is True
        api_calls = [r for r in seen if r.url.path.startswith("/api/v2/") and r.url.path != "/api/v2/auth/login"]
        # First call rejected by API key, then retried with cookie; later calls use cookie only.
        assert all("SID=session1" in r.headers.get("Cookie", "") for r in api_calls[1:])
        assert all("authorization" not in r.headers for r in api_calls[1:])
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_api_key_rejected_without_password_reports_api_key_error():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v2/auth/login":
            raise AssertionError("fallback login must not be attempted without a password")
        return httpx.Response(401)

    client, _ = make_client(handler, api_key="bad-key", password="")
    try:
        with pytest.raises(QBittorrentError) as exc:
            await client.test_connection()
        assert "API-ключ" in str(exc.value)
        assert len(seen) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_cookie_session_logs_in_once_and_relogs_after_expiry():
    seen: list[httpx.Request] = []
    state = {"valid_sid": "sid-1", "logins": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v2/auth/login":
            state["logins"] += 1
            if state["logins"] > 1:
                state["valid_sid"] = "sid-2"
            return httpx.Response(
                204 if state["logins"] > 1 else 200,
                headers={"Set-Cookie": f"SID={state['valid_sid']}; path=/"},
            )
        if f"SID={state['valid_sid']}" not in request.headers.get("Cookie", ""):
            return httpx.Response(403)
        if request.url.path == "/api/v2/app/version":
            return httpx.Response(200, text="v5.0.0")
        if request.url.path == "/api/v2/transfer/info":
            return httpx.Response(200, json={})
        if request.url.path == "/api/v2/torrents/info":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    client, _ = make_client(handler)
    try:
        assert (await client.test_connection())["version"] == "v5.0.0"
        await client.torrents_info()
        await client.torrents_info()
        assert state["logins"] == 1

        # Simulate an expired session: the next call is rejected with 403,
        # the client logs in again and transparently retries the request.
        state["valid_sid"] = "sid-expired"
        state["logins"] = 1
        assert await client.torrents_info() == []
        assert state["logins"] == 2
        assert (await client.test_connection())["version"] == "v5.0.0"
        assert state["logins"] == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_add_torrent_forces_manual_save_path_and_caches_category():
    seen: list[httpx.Request] = []
    state = {"categories": set(), "adds": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v2/app/preferences":
            return httpx.Response(200, json={"save_path": "/downloads"})
        if request.url.path == "/api/v2/torrents/createCategory":
            data = form_of(request)
            category = data["category"]
            if category in state["categories"]:
                return httpx.Response(409)
            state["categories"].add(category)
            return httpx.Response(200)
        if request.url.path == "/api/v2/torrents/add":
            data = form_of(request)
            state["adds"].append(data)
            if "failing" in data["urls"]:
                return httpx.Response(200, text="Fails.")
            return httpx.Response(200, text="Ok.")
        if request.url.path == "/api/v2/torrents/info":
            tag = request.url.params.get("tag")
            return httpx.Response(200, json=[{"hash": HASH_A, "name": "Мажор", "tags": tag}])
        return httpx.Response(404)

    client, requests_seen = make_client(handler, api_key="key")
    try:
        first = await client.add_torrent(
            url=f"magnet:?xt=urn:btih:{HASH_A}&dn=%D0%9C%D0%B0%D0%B6%D0%BE%D1%80",
            tag="serialhub-1-abcd1234",
            category="Сериалы",
            tags="serialhub",
        )
        assert first is not None and first["hash"] == HASH_A
        add = state["adds"][0]
        # Explicit default save path + autoTMM=false: no implicit "<path>/Сериалы" folder.
        assert add["savepath"] == "/downloads"
        assert add["autoTMM"] == "false"
        assert add["contentLayout"] == "Subfolder"
        assert add["category"] == "Сериалы"
        assert add["tags"] == "serialhub,serialhub-1-abcd1234"
        assert add["urls"].startswith(f"magnet:?xt=urn:btih:{HASH_A}&dn=")

        # Second add: the category and preferences are cached, no extra requests.
        second = await client.add_torrent(
            url=f"magnet:?xt=urn:btih:{HASH_B}&dn=x",
            tag="serialhub-1-efgh5678",
            category="Сериалы",
        )
        assert second is not None
        paths = [r.url.path for r in requests_seen]
        assert paths.count("/api/v2/app/preferences") == 1
        assert paths.count("/api/v2/torrents/createCategory") == 1
        # Explicit save_path wins over the default one.
        third = await client.add_torrent(
            url=f"magnet:?xt=urn:btih:{HASH_A}&dn=y",
            tag="serialhub-2-abcd1234",
            save_path="/media/shows",
            category="Сериалы",
        )
        assert third is not None
        assert state["adds"][2]["savepath"] == "/media/shows"
        assert state["adds"][2]["autoTMM"] == "false"

        with pytest.raises(QBittorrentError):
            await client.add_torrent(url="magnet:?xt=urn:btih:ccc&dn=failing", tag="t", category="Сериалы")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_add_torrent_maps_conflict_and_bad_request():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/app/preferences":
            return httpx.Response(200, json={"save_path": "/downloads"})
        if request.url.path == "/api/v2/torrents/createCategory":
            return httpx.Response(200)
        if request.url.path == "/api/v2/torrents/add":
            return httpx.Response(409)
        return httpx.Response(404)

    client, _ = make_client(handler, api_key="key")
    try:
        with pytest.raises(TorrentExistsError):
            await client.add_torrent(url=f"magnet:?xt=urn:btih:{HASH_A}&dn=x", tag="t", category="c")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_login_failure_messages():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(200, text="Fails.")
        return httpx.Response(403)

    client, _ = make_client(handler, password="wrong")
    try:
        with pytest.raises(QBittorrentError) as exc:
            await client.test_connection()
        assert "логин или пароль" in str(exc.value)
    finally:
        await client.aclose()
