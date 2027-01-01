from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import DEFAULT_SETTINGS
from app.db import Database
from app.jellyfin import (
    JellyfinClient,
    JellyfinError,
    build_item_fields,
    match_series_items,
    resolve_image_url,
)
from app.settings import SettingsService
from tests.conftest import make_release, release_payload


def subscribe(client, **body):
    return client.post("/api/subscriptions", json=body)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_resolve_image_url():
    assert resolve_image_url("/poster.jpg") == "https://image.tmdb.org/t/p/w780/poster.jpg"
    assert (
        resolve_image_url("/backdrop.jpg", size="w1280")
        == "https://image.tmdb.org/t/p/w1280/backdrop.jpg"
    )
    yandex = "https://avatars.mds.yandex.net/get-kinopoisk-image/123/poster.jpg"
    assert resolve_image_url(yandex) == yandex

    # Only known image hosts are fetched (SSRF guard).
    assert resolve_image_url("http://127.0.0.1:8080/secret") is None
    assert resolve_image_url("http://169.254.169.254/latest/meta-data/") is None
    assert resolve_image_url("https://image.tmdb.org.evil.example/poster.jpg") is None
    assert resolve_image_url("https://evil.example/avatar.jpg") is None
    assert resolve_image_url("javascript:alert(1)") is None
    assert resolve_image_url("data:image/png;base64,AAAA") is None
    assert resolve_image_url("//evil.example/poster.jpg") is None
    assert resolve_image_url("/../secret.jpg") is None
    assert resolve_image_url("/poster.jpg?x=1") is None
    assert resolve_image_url("") is None
    assert resolve_image_url(None) is None


def test_build_item_fields():
    sub = {
        "title": "Мажор",
        "original_title": "Major",
        "year": 2026,
        "tmdb_id": 200,
        "kinopoisk_id": None,
        "metadata": {
            "overview": "Описание сериала.",
            "genres": ["Детектив", "Драма"],
            "vote_average": 8.14,
            "first_air_date": "2026-01-15",
        },
    }
    fields = build_item_fields(sub)
    assert fields == {
        "Name": "Мажор",
        "SortName": "Мажор",
        # Russian title is kept instead of the English original title.
        "OriginalTitle": "Мажор",
        "ProductionYear": 2026,
        "Overview": "Описание сериала.",
        "Genres": ["Детектив", "Драма"],
        "CommunityRating": 8.1,
        "PremiereDate": "2026-01-15T00:00:00.0000000Z",
        "ProviderIds": {"Tmdb": "200"},
    }

    localized = build_item_fields(
        {
            "title": "Мажор",
            "original_title": "Major",
            "year": 2026,
            "metadata": {"overview": "English overview", "genres": ["Crime"]},
        },
        details={
            "overview": "Русское описание из свежих метаданных.",
            "genres": ["Crime", "Drama", "Crime"],
        },
    )
    assert localized["Genres"] == ["Криминал", "Драма"]
    assert localized["Overview"] == "Русское описание из свежих метаданных."
    # English-only overview is not written over a Russian series.
    assert "Overview" not in build_item_fields(
        {
            "title": "Мажор",
            "metadata": {"overview": "English overview", "genres": ["Drama"]},
        }
    )

    kp_fields = build_item_fields(
        {
            "title": "Слово пацана",
            "original_title": "Слово пацана",
            "year": 2023,
            "kinopoisk_id": 300,
            "metadata": {},
        }
    )
    assert kp_fields == {
        "Name": "Слово пацана",
        "SortName": "Слово пацана",
        "ProductionYear": 2023,
        "ProviderIds": {"Kinopoisk": "300"},
    }
    assert build_item_fields({"title": "X", "year": "bad", "metadata": {"first_air_date": "nope"}}) == {
        "Name": "X",
        "SortName": "X",
    }


def test_match_series_items_prefers_release_path_and_provider_ids():
    items = [
        {"Id": "a", "Name": "Мажор 2", "Path": "/media/Мажор 2 (2024)", "ProviderIds": {}, "ProductionYear": 2024},
        {
            "Id": "b",
            "Name": "Мажор [S02] (2026) WEB-DL 1080p",
            "Path": "/downloads/Мажор [S02] (2026) WEB-DL 1080p",
            "ProviderIds": {},
            "ProductionYear": 2026,
        },
        {"Id": "c", "Name": "Хирург", "Path": "/downloads/Хирург", "ProviderIds": {}},
        {"Id": "d", "Name": "Неизвестное название", "Path": "/elsewhere/x", "ProviderIds": {"Tmdb": "200"}},
    ]
    sub = {
        "title": "Мажор",
        "original_title": "Мажор",
        "year": 2026,
        "tmdb_id": 200,
        "downloads": [{"title": "Мажор [S02] (2026) WEB-DL 1080p"}],
    }
    matched = match_series_items(items, sub)
    assert [item["Id"] for item in matched] == ["b", "d"]

    # Fallback by title when there are no downloads/provider IDs.
    manual = match_series_items(items[:3], {"title": "Хирург", "downloads": []})
    assert [item["Id"] for item in manual] == ["c"]

    assert match_series_items(items, {"title": "Нет такого", "downloads": []}) == []
    assert match_series_items([], sub) == []


def _settings(tmp_path: Path, **overrides: str) -> SettingsService:
    defaults = dict(DEFAULT_SETTINGS)
    defaults.update(overrides)
    return SettingsService(Database(str(tmp_path / "jellyfin-test.db")), defaults)


@pytest.mark.asyncio
async def test_jellyfin_client_http_protocol(tmp_path):
    settings = _settings(
        tmp_path,
        jellyfin_url="http://jellyfin.local:8096/",
        jellyfin_api_key="secret-key",
    )
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": dict(request.url.params),
                "headers": dict(request.headers),
                "body": request.content,
            }
        )
        if request.url.path == "/System/Info":
            assert request.headers["x-emby-token"] == "secret-key"
            assert 'Token="secret-key"' in request.headers["authorization"]
            return httpx.Response(200, json={"Version": "10.10.5", "ServerName": "Home"})
        if request.url.path == "/Library/Refresh":
            assert request.method == "POST"
            return httpx.Response(204)
        if request.url.path == "/Items":
            if request.method == "GET" and request.url.params.get("Ids") == "item-1":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {
                                "Id": "item-1",
                                "Name": "Мажор",
                                "Path": "/downloads/Мажор",
                                "ProductionYear": 2020,
                                "Overview": "Старое описание",
                                "Genres": ["Drama"],
                                "Tags": ["existing-tag"],
                                "ProviderIds": {"Imdb": "tt123"},
                                "LockData": False,
                                "Status": "Continuing",
                                "People": [{"Name": "Актёр"}],
                            }
                        ]
                    },
                )
            kind = request.url.params.get("IncludeItemTypes")
            if kind == "Season":
                return httpx.Response(
                    200,
                    json={"Items": [{"Id": "season-2", "Name": "Season 2", "IndexNumber": 2}]},
                )
            if kind == "Episode":
                return httpx.Response(
                    200,
                    json={
                        "Items": [
                            {
                                "Id": "episode-1",
                                "Name": "Pilot",
                                "ParentIndexNumber": 2,
                                "IndexNumber": 1,
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={"Items": [{"Id": "item-1", "Name": "Мажор", "Path": "/downloads/Мажор"}], "TotalRecordCount": 1},
            )
        if request.url.path == "/Items/item-1":
            assert request.method == "POST"
            payload = json.loads(request.content)
            # Jellyfin rejects partial DTOs with 500 when Tags/ProviderIds are absent.
            if not isinstance(payload.get("Tags"), list) or not isinstance(payload.get("ProviderIds"), dict):
                return httpx.Response(500)
            return httpx.Response(204)
        if request.url.path == "/Items/item-1/Images/Primary":
            assert request.method == "POST"
            assert request.headers["content-type"] == "image/jpeg"
            return httpx.Response(204)
        if request.url.path == "/Items/item-1/Images/Backdrop/0":
            assert request.method == "POST"
            return httpx.Response(204)
        return httpx.Response(404)

    client = JellyfinClient(settings, transport=httpx.MockTransport(handler))
    assert client.is_configured() is True

    info = await client.test_connection()
    assert info["ok"] is True
    assert info["version"] == "10.10.5"
    assert "Jellyfin 10.10.5 (Home)" in info["message"]

    await client.refresh_library()
    items = await client.list_series()
    assert items == [{"Id": "item-1", "Name": "Мажор", "Path": "/downloads/Мажор"}]
    items_call = next(call for call in calls if call["path"] == "/Items")
    assert items_call["query"]["Recursive"] == "true"
    assert items_call["query"]["IncludeItemTypes"] == "Series"
    assert "Path" in items_call["query"]["Fields"]

    seasons = await client.list_seasons("item-1")
    assert seasons == [{"Id": "season-2", "Name": "Season 2", "IndexNumber": 2}]
    episodes = await client.list_episodes("item-1")
    assert episodes[0]["ParentIndexNumber"] == 2 and episodes[0]["IndexNumber"] == 1
    season_call = next(
        call for call in calls if call["query"].get("IncludeItemTypes") == "Season"
    )
    assert season_call["query"]["ParentId"] == "item-1"

    await client.update_item_metadata(
        "item-1",
        {"Name": "Мажор", "ProductionYear": 2026, "ProviderIds": {"Tmdb": "200"}},
    )
    update_call = next(call for call in calls if call["path"] == "/Items/item-1")
    update_payload = json.loads(update_call["body"])
    assert update_payload["Name"] == "Мажор"
    assert update_payload["ProductionYear"] == 2026
    # Existing metadata is preserved instead of being wiped by a partial DTO.
    assert update_payload["Overview"] == "Старое описание"
    assert update_payload["Genres"] == ["Drama"]
    assert update_payload["Status"] == "Continuing"
    assert update_payload["Tags"] == ["existing-tag"]
    assert update_payload["ProviderIds"] == {"Imdb": "tt123", "Tmdb": "200"}
    assert "People" not in update_payload

    await client.upload_image("item-1", "Primary", b"jpeg-data", "image/jpeg")
    await client.upload_image("item-1", "Backdrop", b"jpeg-data", "image/jpeg", index=0)
    paths = [call["path"] for call in calls]
    assert "/Items/item-1/Images/Primary" in paths
    assert "/Items/item-1/Images/Backdrop/0" in paths
    await client.aclose()


@pytest.mark.asyncio
async def test_jellyfin_client_errors_and_image_download(tmp_path):
    settings = _settings(tmp_path, jellyfin_url="http://jellyfin.local:8096", jellyfin_api_key="key")

    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "denied"})

    client = JellyfinClient(settings, transport=httpx.MockTransport(unauthorized))
    with pytest.raises(JellyfinError) as exc:
        await client.test_connection()
    assert "API-ключ" in exc.value.message and exc.value.status_code == 401
    await client.aclose()

    def server_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = JellyfinClient(settings, transport=httpx.MockTransport(server_error))
    with pytest.raises(JellyfinError) as exc:
        await client.list_series()
    assert "500" in exc.value.message
    await client.aclose()

    def connect_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = JellyfinClient(settings, transport=httpx.MockTransport(connect_error))
    with pytest.raises(JellyfinError) as exc:
        await client.refresh_library()
    assert "Не удалось подключиться" in exc.value.message
    await client.aclose()

    # Image download goes to the external host without the Jellyfin API key.
    image_requests: list[httpx.Request] = []

    def image_handler(request: httpx.Request) -> httpx.Response:
        image_requests.append(request)
        return httpx.Response(200, content=b"jpeg-bytes", headers={"Content-Type": "image/jpeg"})

    image_client = JellyfinClient(settings, transport=httpx.MockTransport(image_handler))
    data, content_type = await image_client.download_image(
        "https://image.tmdb.org/t/p/w780/poster.jpg"
    )
    assert data == b"jpeg-bytes" and content_type == "image/jpeg"
    assert image_requests[0].url.host == "image.tmdb.org"
    assert "x-emby-token" not in image_requests[0].headers
    assert "authorization" not in image_requests[0].headers
    await image_client.aclose()

    def bad_image(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>", headers={"Content-Type": "text/html"})

    bad_client = JellyfinClient(settings, transport=httpx.MockTransport(bad_image))
    with pytest.raises(JellyfinError) as exc:
        await bad_client.download_image("https://image.tmdb.org/t/p/w780/poster.jpg")
    assert "не изображение" in exc.value.message
    await bad_client.aclose()

    empty_settings = _settings(tmp_path)
    empty_client = JellyfinClient(empty_settings)
    assert empty_client.is_configured() is False
    with pytest.raises(JellyfinError) as exc:
        await empty_client.test_connection()
    assert "не настроен" in exc.value.message
    await empty_client.aclose()


@pytest.mark.asyncio
async def test_jellyfin_client_overrides(tmp_path):
    settings = _settings(tmp_path)
    client = JellyfinClient(
        settings,
        url_override="http://override:8096/",
        api_key_override="override-key",
    )
    assert client._url() == "http://override:8096"
    assert client._api_key() == "override-key"
    assert client.is_configured() is True
    await client.aclose()


# ---------------------------------------------------------------------------
# API integration
# ---------------------------------------------------------------------------


def test_jellyfin_settings_validation_mask_and_status(client, app):
    values = client.get("/api/settings").json()["values"]
    assert values["jellyfin_url"] == ""
    assert values["jellyfin_api_key_set"] is False
    assert "jellyfin_api_key" not in values
    assert client.get("/api/status").json()["jellyfin"] == {"configured": False}

    for bad in ("localhost:8096", "ftp://jellyfin", "http://user:pass@jellyfin:8096"):
        r = client.put("/api/settings", json={"jellyfin_url": bad})
        assert r.status_code == 422, bad

    r = client.put(
        "/api/settings",
        json={"jellyfin_url": "http://jellyfin:8096/", "jellyfin_api_key": "jf-secret"},
    )
    assert r.status_code == 200
    values = r.json()["values"]
    assert values["jellyfin_url"] == "http://jellyfin:8096"
    assert values["jellyfin_api_key_set"] is True
    assert "jellyfin_api_key" not in values
    assert app.state.settings.effective()["jellyfin_api_key"] == "jf-secret"
    assert client.get("/api/status").json()["jellyfin"] == {"configured": True}

    # Empty secret value keeps the stored key.
    r = client.put("/api/settings", json={"jellyfin_api_key": ""})
    assert r.status_code == 200
    assert app.state.settings.effective()["jellyfin_api_key"] == "jf-secret"

    r = client.put("/api/settings", json={"clear_fields": ["jellyfin_api_key"]})
    assert r.status_code == 200
    assert r.json()["values"]["jellyfin_api_key_set"] is False
    assert app.state.settings.effective()["jellyfin_api_key"] == ""
    assert client.get("/api/status").json()["jellyfin"] == {"configured": False}

    # Empty URL is allowed (Jellyfin integration is optional).
    r = client.put("/api/settings", json={"jellyfin_url": ""})
    assert r.status_code == 200


def test_jellyfin_connection_test_endpoint(client, app, fake_jellyfin):
    r = client.post("/api/settings/test", json={"service": "jellyfin"})
    assert r.status_code == 200
    assert r.json() == {"ok": False, "message": "Укажите адрес Jellyfin и API-ключ"}

    r = client.post(
        "/api/settings/test",
        json={
            "service": "jellyfin",
            "overrides": {
                "jellyfin_url": "http://override:8096/",
                "jellyfin_api_key": "override-key",
            },
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["version"] == "10.10.5"
    assert "Jellyfin 10.10.5 (Test Jellyfin)" in body["message"]
    assert fake_jellyfin.test_calls == 1
    assert fake_jellyfin.test_configs[-1] == ("http://override:8096", "override-key")

    client.put(
        "/api/settings",
        json={"jellyfin_url": "http://saved:8096", "jellyfin_api_key": "saved-key"},
    )
    r = client.post("/api/settings/test", json={"service": "jellyfin"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert fake_jellyfin.test_configs[-1] == ("http://saved:8096", "saved-key")

    fake_jellyfin.down = True
    r = client.post("/api/settings/test", json={"service": "jellyfin"})
    assert r.status_code == 200
    assert r.json()["ok"] is False
    assert "Jellyfin" in r.json()["message"]
    fake_jellyfin.down = False

    assert client.post(
        "/api/settings/test",
        json={"service": "jellyfin", "overrides": {"jellyfin_url": "not-a-url"}},
    ).status_code == 422
    assert client.post(
        "/api/settings/test",
        json={"service": "jellyfin", "overrides": {"jellyfin_url": "http://jf", "evil": "x"}},
    ).status_code == 422


def test_manual_jellyfin_sync_applies_metadata_and_poster(
    client, app, fake_providers, fake_jellyfin
):
    client.put(
        "/api/settings",
        json={"jellyfin_url": "http://jellyfin:8096", "jellyfin_api_key": "jf-key"},
    )
    app.state.fake_tmdb.series[200]["year"] = 2026
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    created = subscribe(client, title="Мажор", tmdb_id=200)
    assert created.status_code == 201
    sub_id = created.json()["subscription"]["id"]

    fake_jellyfin.add_series(
        "jf-1",
        "Мажор [S02] (2026) WEB-DL 1080p",
        "/downloads/Мажор [S02] (2026) WEB-DL 1080p",
        ProductionYear=2026,
    )
    r = client.post(f"/api/subscriptions/{sub_id}/jellyfin")
    assert r.status_code == 200
    result = r.json()["jellyfin"]
    assert result["ok"] is True
    assert result["found"] == 1
    assert result["poster"] is True
    assert result["backdrop"] is True
    assert result["items"] == [{"id": "jf-1", "name": "Мажор [S02] (2026) WEB-DL 1080p"}]
    assert result["applied_at"]

    assert fake_jellyfin.refresh_calls == 1
    assert len(fake_jellyfin.update_calls) == 1
    item_id, fields = fake_jellyfin.update_calls[0]
    assert item_id == "jf-1"
    assert fields["Name"] == "Мажор"
    assert fields["ProductionYear"] == 2026
    assert fields["Overview"] == "Описание сериала для тестов."
    assert fields["Genres"] == ["Детектив", "Комедия"]
    assert fields["ProviderIds"] == {"Tmdb": "200"}
    assert fields["PremiereDate"].startswith("20")

    # Poster and backdrop were downloaded from TMDB and uploaded to Jellyfin.
    assert fake_jellyfin.image_downloads == [
        "https://image.tmdb.org/t/p/w780/poster.jpg",
        "https://image.tmdb.org/t/p/w1280/backdrop.jpg",
    ]
    assert [(c[0], c[1], c[4]) for c in fake_jellyfin.image_calls] == [
        ("jf-1", "Primary", None),
        ("jf-1", "Backdrop", 0),
    ]
    assert all(call[2] == fake_jellyfin.image_payload[0] for call in fake_jellyfin.image_calls)
    assert all(call[3] == "image/jpeg" for call in fake_jellyfin.image_calls)

    updated_item = fake_jellyfin.find("jf-1")
    assert updated_item is not None
    assert updated_item["Name"] == "Мажор"
    assert updated_item["ProductionYear"] == 2026

    sub = r.json()["subscription"]
    assert sub["jellyfin"]["ok"] is True
    assert sub["jellyfin"]["poster"] is True
    assert sub["jellyfin"]["applied_at"] == result["applied_at"]
    # Persisted in SQLite metadata as well.
    stored = app.state.db.get_subscription(sub_id)
    assert stored is not None and stored["metadata"]["jellyfin"]["ok"] is True

    events = client.get("/api/events", params={"subscription_id": sub_id}).json()["items"]
    jellyfin_events = [ev for ev in events if ev["kind"] == "jellyfin"]
    assert len(jellyfin_events) == 1
    assert "Jellyfin" in jellyfin_events[0]["message"] and "Мажор" in jellyfin_events[0]["message"]


def test_manual_jellyfin_sync_localizes_seasons_and_uses_latest_season_poster(
    client, app, fake_providers, fake_qbit, fake_jellyfin
):
    client.put(
        "/api/settings",
        json={"jellyfin_url": "http://jellyfin:8096", "jellyfin_api_key": "jf-key"},
    )
    series = app.state.fake_tmdb.series[200]
    series["genres"] = ["Crime", "Drama"]
    series["original_title"] = "Major"
    series["overview"] = "Русское описание сериала."
    latest = series["seasons"][-1]
    latest["name"] = "Season 2"
    latest["poster_path"] = "/season2.jpg"
    latest["episodes"][0]["name"] = "Pilot"
    latest["episodes"][1]["name"] = "Серия 2"
    latest["episodes"][1]["overview"] = "Описание второй серии."
    series["seasons"][0]["poster_path"] = "/season1.jpg"

    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    sub_id = sub["id"]

    fake_jellyfin.add_series("jf-1", "Мажор", "/downloads/Мажор")
    fake_jellyfin.add_season("jf-s1", "jf-1", 1, "Season 1")
    fake_jellyfin.add_season("jf-s2", "jf-1", 2, "Season 2")
    fake_jellyfin.add_episode("jf-e1", "jf-1", 2, 1, "Pilot")
    fake_jellyfin.add_episode("jf-e2", "jf-1", 2, 2, "Episode 2")

    r = client.post(f"/api/subscriptions/{sub_id}/jellyfin")
    assert r.status_code == 200
    result = r.json()["jellyfin"]
    assert result["ok"] is True
    assert result["poster"] is True
    assert result["season_poster"] is True
    assert result["poster_season"] == 2
    assert result["seasons_localized"] == 2
    assert result["episodes_localized"] == 2

    # Jellyfin Series Primary gets the latest season poster; each season gets its own.
    assert fake_jellyfin.image_downloads == [
        "https://image.tmdb.org/t/p/w780/season2.jpg",
        "https://image.tmdb.org/t/p/w1280/backdrop.jpg",
        "https://image.tmdb.org/t/p/w780/season1.jpg",
    ]
    assert [(c[0], c[1], c[4]) for c in fake_jellyfin.image_calls] == [
        ("jf-1", "Primary", None),
        ("jf-1", "Backdrop", 0),
        ("jf-s1", "Primary", None),
        ("jf-s2", "Primary", None),
    ]

    updates = {item_id: fields for item_id, fields in fake_jellyfin.update_calls}
    assert updates["jf-1"]["Genres"] == ["Криминал", "Драма"]
    assert updates["jf-1"]["OriginalTitle"] == "Мажор"
    assert updates["jf-1"]["Overview"] == "Русское описание сериала."
    assert updates["jf-s1"]["Name"] == "Сезон 1"
    assert updates["jf-s2"]["Name"] == "Сезон 2"
    assert updates["jf-e1"]["Name"] == "Серия 1"
    assert updates["jf-e2"] == {"Name": "Серия 2", "Overview": "Описание второй серии."}
    events = client.get("/api/events", params={"subscription_id": sub_id}).json()["items"]
    jellyfin_event = next(ev for ev in events if ev["kind"] == "jellyfin")
    assert "постер сезона 2" in jellyfin_event["message"]
    assert "сезонов: 2" in jellyfin_event["message"]
    assert "серий: 2" in jellyfin_event["message"]


def test_manual_jellyfin_sync_not_found_warnings_and_errors(
    client, app, fake_providers, fake_jellyfin, monkeypatch
):
    monkeypatch.setattr("app.monitor.JELLYFIN_MANUAL_ATTEMPTS", 1)
    monkeypatch.setattr("app.monitor.JELLYFIN_MANUAL_DELAY", 0.0)

    # Not configured → 400.
    rel = make_release(20, "Хирург [S01E01] (2026) WEBRip 1080p")
    manual = subscribe(client, title="Хирург", release=release_payload(rel)).json()["subscription"]
    r = client.post(f"/api/subscriptions/{manual['id']}/jellyfin")
    assert r.status_code == 400
    assert "не настроен" in r.json()["detail"]

    client.put(
        "/api/settings",
        json={"jellyfin_url": "http://jellyfin:8096", "jellyfin_api_key": "jf-key"},
    )
    assert client.post("/api/subscriptions/9999/jellyfin").status_code == 404

    # Item is not in Jellyfin yet.
    r = client.post(f"/api/subscriptions/{manual['id']}/jellyfin")
    assert r.status_code == 200
    result = r.json()["jellyfin"]
    assert result["ok"] is False
    assert "не найден" in result["error"]
    sub = r.json()["subscription"]
    assert sub["jellyfin"]["ok"] is False
    assert "не найден" in sub["jellyfin"]["error"]
    assert fake_jellyfin.refresh_calls == 1
    events = client.get("/api/events", params={"subscription_id": manual["id"]}).json()["items"]
    assert any(ev["kind"] == "error" and "Jellyfin" in ev["message"] for ev in events)

    # Metadata applies even if the poster cannot be downloaded; a warning is kept.
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    tmdb_sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    fake_jellyfin.add_series(
        "jf-2",
        "Мажор [S02] (2026) WEB-DL 1080p",
        "/downloads/Мажор [S02] (2026) WEB-DL 1080p",
    )
    fake_jellyfin.image_error = "Сервер изображений ответил ошибкой 404."
    r = client.post(f"/api/subscriptions/{tmdb_sub['id']}/jellyfin")
    assert r.status_code == 200
    result = r.json()["jellyfin"]
    assert result["ok"] is True
    assert result["poster"] is False
    assert any("Постер не загружен" in warning for warning in result["warnings"])
    assert any(item_id == "jf-2" for item_id, _ in fake_jellyfin.update_calls)
    fake_jellyfin.image_error = None

    # Jellyfin is unreachable.
    fake_jellyfin.down = True
    r = client.post(f"/api/subscriptions/{tmdb_sub['id']}/jellyfin")
    assert r.status_code == 200
    result = r.json()["jellyfin"]
    assert result["ok"] is False
    assert "Jellyfin" in result["error"]
    fake_jellyfin.down = False


def test_auto_jellyfin_sync_when_download_completes(
    client, app, fake_providers, fake_qbit, fake_jellyfin
):
    client.put(
        "/api/settings",
        json={"jellyfin_url": "http://jellyfin:8096", "jellyfin_api_key": "jf-key"},
    )
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    sub_id = sub["id"]
    info_hash = sub["downloads"][0]["info_hash"]
    fake_jellyfin.add_series(
        "jf-auto",
        "Мажор [S02] (2026) WEB-DL 1080p",
        "/downloads/Мажор [S02] (2026) WEB-DL 1080p",
    )

    # While downloading no Jellyfin calls are made.
    client.get("/api/subscriptions")
    time.sleep(0.05)
    assert fake_jellyfin.refresh_calls == 0
    assert fake_jellyfin.update_calls == []

    fake_qbit.set_state(info_hash, state="uploading", progress=1.0, downloaded=1_000_000_000, eta=0)
    deadline = time.monotonic() + 3.0
    jellyfin_state: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        client.get("/api/subscriptions")
        current = client.get(f"/api/subscriptions/{sub_id}").json()["subscription"]
        jellyfin_state = current.get("jellyfin")
        if jellyfin_state and jellyfin_state.get("ok"):
            break
        time.sleep(0.05)

    assert jellyfin_state is not None and jellyfin_state.get("ok") is True
    assert jellyfin_state["poster"] is True
    assert fake_jellyfin.refresh_calls >= 1
    assert [item_id for item_id, _ in fake_jellyfin.update_calls] == ["jf-auto"]
    assert fake_jellyfin.find("jf-auto")["Name"] == "Мажор"

    # Subsequent progress refreshes do not re-apply the same completed download.
    updates_before = len(fake_jellyfin.update_calls)
    refresh_before = fake_jellyfin.refresh_calls
    client.post(f"/api/subscriptions/{sub_id}/check")
    time.sleep(0.15)
    assert len(fake_jellyfin.update_calls) == updates_before
    assert fake_jellyfin.refresh_calls == refresh_before


def test_no_auto_jellyfin_sync_without_settings(
    client, app, fake_providers, fake_qbit, fake_jellyfin
):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    info_hash = sub["downloads"][0]["info_hash"]
    fake_jellyfin.add_series(
        "jf-any", "Мажор [S02] (2026) WEB-DL 1080p", "/downloads/Мажор [S02] (2026) WEB-DL 1080p"
    )
    fake_qbit.set_state(info_hash, state="uploading", progress=1.0)
    client.get("/api/subscriptions")
    time.sleep(0.1)
    assert fake_jellyfin.refresh_calls == 0
    assert fake_jellyfin.update_calls == []
    assert client.get(f"/api/subscriptions/{sub['id']}").json()["subscription"]["jellyfin"] is None


@pytest.mark.asyncio
async def test_jellyfin_client_recreates_http_client_when_settings_change(tmp_path):
    settings = _settings(tmp_path, jellyfin_url="http://one:8096", jellyfin_api_key="key-one")
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("x-emby-token")))
        return httpx.Response(200, json={"Version": "10.10.5", "ServerName": "Test"})

    client = JellyfinClient(settings, transport=httpx.MockTransport(handler))
    await client.test_connection()
    first_http = client._http
    assert first_http is not None

    settings.update({"jellyfin_url": "http://two:8096", "jellyfin_api_key": "key-two"})
    await client.test_connection()
    assert client._http is not None and client._http is not first_http
    assert seen[0] == ("http://one:8096/System/Info", "key-one")
    assert seen[1] == ("http://two:8096/System/Info", "key-two")
    await client.aclose()
