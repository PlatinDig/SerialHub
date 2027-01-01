from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from tests.conftest import make_hash, make_magnet, make_release, release_payload


def subscribe(client, **body):
    return client.post("/api/subscriptions", json=body)


def manual_payload(release, **extra):
    body = {"title": "Мажор", "release": release_payload(release)}
    body.update(extra)
    return body


# ---------------------------------------------------------------------------
# Basics
# ---------------------------------------------------------------------------


def test_health_status_and_static(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "app": "СериалХаб", "version": "1.6.5"}
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"

    r = client.get("/api/status")
    assert r.status_code == 200
    status = r.json()
    assert status["app"] == "СериалХаб"
    assert status["qbittorrent"] == {"configured": True, "ok": True, "version": "v5.0.0", "error": None}
    assert status["tmdb"] == {"configured": True}
    assert status["kinopoisk"] == {"configured": False}
    assert status["metadata"] == {"provider": "tmdb", "preferred": "tmdb"}
    assert status["rutor"] == {
        "configured": True,
        "base_url": "https://rutor.info",
        "mirrors": ["https://rutor.info", "https://rutor.is"],
    }
    assert status["megapeer"] == {
        "configured": True,
        "enabled": True,
        "base_url": "https://megapeer.vip",
        "mirrors": ["https://megapeer.vip", "https://megapeer.top"],
    }
    assert status["torrentgalaxy"] == {
        "configured": True,
        "enabled": True,
        "base_url": "https://torrentgalaxy.one",
        "mirrors": [
            "https://torrentgalaxy.one",
            "https://torrentgalaxy.online",
            "https://torrentgalaxy.info",
        ],
    }
    assert status["piratebay"] == {
        "configured": True,
        "enabled": True,
        "base_url": "https://apibay.org",
        "mirrors": ["https://apibay.org"],
    }
    assert status["prowlarr"] == {"configured": False}
    assert status["monitor"] == {"enabled": True, "interval_minutes": 30}
    assert status["scheduler_enabled"] is False

    index = client.get("/")
    assert index.status_code == 200
    assert "СериалХаб" in index.text
    assert "/static/js/app.js" in index.text

    for path in (
        "/static/js/app.js",
        "/static/js/catalog.js",
        "/static/css/styles.css",
        "/static/css/views.css",
        "/static/fonts/manrope-cyrillic.woff2",
        "/favicon.ico",
    ):
        asset = client.get(path)
        assert asset.status_code == 200, path
        assert len(asset.content) > 100, path


def test_status_reports_qbit_failure(client, fake_qbit):
    fake_qbit.down = True
    status = client.get("/api/status").json()
    assert status["qbittorrent"]["configured"] is True
    assert status["qbittorrent"]["ok"] is False
    assert "qBittorrent" in status["qbittorrent"]["error"]


def test_status_caches_qbit_probe_and_invalidates_on_settings_change(client, fake_qbit):
    fake_qbit.test_calls = 0
    for _ in range(3):
        status = client.get("/api/status").json()
        assert status["qbittorrent"]["ok"] is True
    # Repeated polling uses the cached probe instead of logging in every time.
    assert fake_qbit.test_calls == 1

    # Saving qBittorrent settings drops the cache so the next status is fresh.
    r = client.put("/api/settings", json={"qbittorrent_url": "http://qb-new:8080"})
    assert r.status_code == 200
    status = client.get("/api/status").json()
    assert status["qbittorrent"]["ok"] is True
    assert fake_qbit.test_calls == 2


@pytest.mark.asyncio
async def test_slow_qbit_does_not_block_status_and_subscriptions(app, fake_providers, fake_qbit):
    transport = httpx.ASGITransport(app=app)
    monitor = app.state.monitor
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
        created = await c.post("/api/subscriptions", json={"title": "Мажор", "tmdb_id": 200})
        assert created.status_code == 201
        sub_id = created.json()["subscription"]["id"]

        fake_qbit.delay = 0.6
        fake_qbit.test_calls = 0
        fake_qbit.torrents_info_calls = 0

        # /api/status waits at most PROBE_WAIT_SECONDS for a slow qBittorrent.
        started = time.monotonic()
        r = await c.get("/api/status")
        elapsed = time.monotonic() - started
        assert r.status_code == 200
        assert elapsed < 0.45
        # The UI is not re-probed on every poll while the first probe is still running.
        started = time.monotonic()
        r = await c.get("/api/status")
        assert r.status_code == 200
        assert time.monotonic() - started < 0.15
        assert fake_qbit.test_calls <= 1

        # Simulate the 2-second progress cache expiring.
        monitor._last_refresh = 0.0
        # /api/subscriptions kicks off a background sync and returns quickly.
        started = time.monotonic()
        r = await c.get("/api/subscriptions")
        elapsed = time.monotonic() - started
        assert r.status_code == 200
        assert elapsed < 0.35
        assert r.json()["items"][0]["id"] == sub_id
        # While the slow sync is in flight, the next poll answers from the cache at once.
        started = time.monotonic()
        r = await c.get("/api/subscriptions")
        assert r.status_code == 200
        assert time.monotonic() - started < 0.15
        assert monitor._refresh_task is not None and not monitor._refresh_task.done()

        # /api/stats uses the same non-blocking path.
        started = time.monotonic()
        r = await c.get("/api/stats")
        assert r.status_code == 200
        assert time.monotonic() - started < 0.15

        # Once the background refresh finishes, the stored progress is updated.
        await asyncio.sleep(0.7)
        state = monitor.downloads_refresh_state()
        assert state["ok"] is True and state["updated"] == 1
        assert fake_qbit.torrents_info_calls == 1

    await monitor.close()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_settings_mask_secrets_and_persist(client, app):
    values = client.get("/api/settings").json()["values"]
    assert "tmdb_api_key" not in values
    assert "qbittorrent_password" not in values
    assert "qbittorrent_api_key" not in values
    assert "prowlarr_api_key" not in values
    assert values["tmdb_api_key_set"] is True
    assert values["qbittorrent_password_set"] is False
    assert values["qbittorrent_api_key_set"] is False
    assert values["prowlarr_api_key_set"] is False
    assert values["qbittorrent_url"] == "http://localhost:8080"
    assert values["monitor_interval_minutes"] == 30

    r = client.put(
        "/api/settings",
        json={
            "qbittorrent_url": "http://qb.local:8080/",
            "qbittorrent_password": "s3cret",
            "qbittorrent_api_key": "qbt-api-key",
            "qbittorrent_save_path": "/downloads/Сериалы",
            "qbittorrent_tags": "serialhub,сериалы",
            "monitor_interval_minutes": 15,
            "monitor_enabled": False,
            "min_seeders_default": 4,
            "tmdb_api_key": "new-tmdb-key",
            "prowlarr_url": "http://prowlarr.local:9696/",
            "prowlarr_api_key": "prowlarr-key",
        },
    )
    assert r.status_code == 200
    values = r.json()["values"]
    assert values["qbittorrent_url"] == "http://qb.local:8080"
    assert values["qbittorrent_password_set"] is True
    assert values["qbittorrent_api_key_set"] is True
    assert "qbittorrent_api_key" not in values
    assert values["tmdb_api_key_set"] is True
    assert values["prowlarr_api_key_set"] is True
    assert values["monitor_interval_minutes"] == 15
    assert values["monitor_enabled"] is False
    assert values["qbittorrent_save_path"] == "/downloads/Сериалы"
    assert "qbittorrent_password" not in values and "tmdb_api_key" not in values and "prowlarr_api_key" not in values

    eff = app.state.settings.effective()
    assert eff["qbittorrent_password"] == "s3cret"
    assert eff["qbittorrent_api_key"] == "qbt-api-key"
    assert eff["tmdb_api_key"] == "new-tmdb-key"
    assert eff["prowlarr_api_key"] == "prowlarr-key"
    assert eff["prowlarr_url"] == "http://prowlarr.local:9696"

    status = client.get("/api/status").json()
    assert status["tmdb"]["configured"] is True
    assert status["prowlarr"]["configured"] is True
    assert status["monitor"] == {"enabled": False, "interval_minutes": 15}

    # Empty secret values mean "keep the stored one".
    r = client.put(
        "/api/settings",
        json={"qbittorrent_password": "", "qbittorrent_api_key": "  ", "tmdb_api_key": "   ", "prowlarr_api_key": ""},
    )
    assert r.status_code == 200
    values = r.json()["values"]
    assert values["qbittorrent_password_set"] is True
    assert values["qbittorrent_api_key_set"] is True
    assert values["tmdb_api_key_set"] is True
    assert values["prowlarr_api_key_set"] is True
    assert app.state.settings.effective()["qbittorrent_password"] == "s3cret"
    assert app.state.settings.effective()["qbittorrent_api_key"] == "qbt-api-key"

    # clear_fields removes secrets for good.
    r = client.put("/api/settings", json={"clear_fields": ["tmdb_api_key", "prowlarr_api_key", "qbittorrent_api_key"]})
    assert r.status_code == 200
    values = r.json()["values"]
    assert values["tmdb_api_key_set"] is False
    assert values["prowlarr_api_key_set"] is False
    assert values["qbittorrent_api_key_set"] is False
    assert values["qbittorrent_password_set"] is True
    eff = app.state.settings.effective()
    assert eff["tmdb_api_key"] == ""
    assert eff["prowlarr_api_key"] == ""
    assert eff["qbittorrent_api_key"] == ""
    assert client.get("/api/status").json()["tmdb"]["configured"] is False


@pytest.mark.parametrize(
    "patch",
    [
        {"monitor_interval_minutes": 1},
        {"monitor_interval_minutes": 1441},
        {"monitor_interval_minutes": "часто"},
        {"min_seeders_default": -1},
        {"min_seeders_default": 1001},
        {"qbittorrent_url": "localhost:8080"},
        {"qbittorrent_url": ""},
        {"rutor_base_url": "ftp://rutor.info"},
        {"rutor_mirrors": "https://rutor.info, ftp://bad.test"},
        {"rutor_mirrors": "https://rutor.info, not-a-url"},
        {"rutor_mirrors": "https://rutor.info?x=1"},
        {"prowlarr_url": "not a url"},
    ],
)
def test_settings_validation(client, patch):
    r = client.put("/api/settings", json=patch)
    assert r.status_code == 422
    assert "detail" in r.json()


def test_settings_normalizes_rutor_mirrors(client):
    r = client.put(
        "/api/settings",
        json={"rutor_mirrors": "https://rutor.info/, https://rutor.is\nhttps://rutor.info"},
    )
    assert r.status_code == 200
    assert r.json()["values"]["rutor_mirrors"] == "https://rutor.info, https://rutor.is"
    assert client.get("/api/settings").json()["values"]["rutor_mirrors"] == "https://rutor.info, https://rutor.is"
    # Empty list is allowed: only the primary address will be used.
    r = client.put("/api/settings", json={"rutor_mirrors": ""})
    assert r.status_code == 200
    assert r.json()["values"]["rutor_mirrors"] == ""


def test_settings_ignores_unknown_fields_and_allows_empty_prowlarr(client, app):
    r = client.put("/api/settings", json={"unknown_field": "x", "prowlarr_url": "", "monitor_interval_minutes": 60})
    assert r.status_code == 200
    assert r.json()["values"]["monitor_interval_minutes"] == 60
    assert "unknown_field" not in r.json()["values"]
    assert app.state.settings.effective()["prowlarr_url"] == ""


def test_settings_connection_tests(client, app, fake_qbit, fake_providers, fake_tmdb):
    fake_providers.releases = [make_release(1, "Мажор [S05] (2026) WEBRip 1080p")]
    r = client.post(
        "/api/settings/test",
        json={
            "service": "qbittorrent",
            "overrides": {
                "qbittorrent_url": "http://override:8080",
                "qbittorrent_password": "pw",
                "qbittorrent_api_key": "override-key",
            },
        },
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert "v5.0.0" in r.json()["message"]
    assert fake_qbit.overrides == {
        "qbittorrent_url": "http://override:8080",
        "qbittorrent_password": "pw",
        "qbittorrent_api_key": "override-key",
    }

    fake_qbit.down = True
    r = client.post("/api/settings/test", json={"service": "qbittorrent"})
    assert r.status_code == 200
    assert r.json()["ok"] is False
    assert "qBittorrent" in r.json()["message"]
    fake_qbit.down = False

    r = client.post("/api/settings/test", json={"service": "tmdb"})
    assert r.json()["ok"] is True
    assert fake_tmdb.test_calls == 1

    r = client.post("/api/settings/test", json={"service": "tmdb", "overrides": {"tmdb_api_key": "override-key"}})
    assert r.json()["ok"] is True
    assert fake_tmdb.test_calls == 2

    r = client.post("/api/settings/test", json={"service": "rutor"})
    assert r.json()["ok"] is True
    assert "1" in r.json()["message"]

    r = client.post(
        "/api/settings/test",
        json={
            "service": "rutor",
            "overrides": {
                "rutor_base_url": "https://rutor.org",
                "rutor_mirrors": "https://rutor.info, https://rutor.is",
            },
        },
    )
    assert r.json()["ok"] is True
    assert "Rutor" in r.json()["message"]

    r = client.post("/api/settings/test", json={"service": "prowlarr"})
    assert r.json()["ok"] is False
    assert "Prowlarr" in r.json()["message"]

    client.put("/api/settings", json={"prowlarr_url": "http://p.local:9696", "prowlarr_api_key": "key"})
    r = client.post("/api/settings/test", json={"service": "prowlarr"})
    assert r.json()["ok"] is True
    assert "Prowlarr" in r.json()["message"]

    # Clearing TMDB key: test without override fails, with override succeeds.
    client.put("/api/settings", json={"clear_fields": ["tmdb_api_key"]})
    r = client.post("/api/settings/test", json={"service": "tmdb"})
    assert r.json() == {"ok": False, "message": "Сначала укажите API-ключ TMDB"}
    r = client.post("/api/settings/test", json={"service": "tmdb", "overrides": {"tmdb_api_key": "temp"}})
    assert r.json()["ok"] is True

    r = client.post("/api/settings/test", json={"service": "nope"})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Catalog & direct search
# ---------------------------------------------------------------------------


def test_catalog_requires_tmdb_key(client):
    client.put("/api/settings", json={"clear_fields": ["tmdb_api_key"]})

    r = client.get("/api/series/search")
    assert r.status_code == 503
    assert "TMDB" in r.json()["detail"]

    assert client.get("/api/series/100").status_code == 503
    assert client.get("/api/series/100/releases").status_code == 503
    r = subscribe(client, title="Мажор", tmdb_id=200)
    assert r.status_code == 400
    assert "TMDB" in r.json()["detail"]


def test_catalog_browse_and_detail(client, fake_providers):
    r = client.get("/api/series/search")
    assert r.status_code == 200
    data = r.json()
    assert data["filtered_russian"] is False
    assert {item["tmdb_id"] for item in data["results"]} == {100, 200}
    assert {item["title"] for item in data["results"]} == {"Химкинские ведьмы", "Мажор"}

    r = client.get("/api/series/search", params={"q": "мажор", "sort": "rating"})
    data = r.json()
    assert [item["title"] for item in data["results"]] == ["Мажор"]
    assert data["filtered_russian"] is True

    r = client.get("/api/series/200")
    assert r.status_code == 200
    detail = r.json()
    assert detail["title"] == "Мажор"
    assert detail["tracked_subscription_id"] is None
    assert [s["season_number"] for s in detail["seasons"]] == [1, 2]
    assert detail["metadata"]["season_episode_counts"] == {"1": 17, "2": 8}

    r = client.get("/api/series/999")
    assert r.status_code == 404

    # Once tracked, the detail endpoint reports the subscription id.
    r = subscribe(
        client,
        title="Мажор",
        tmdb_id=200,
        release=release_payload(make_release(1, "Мажор [S02E01] (2026) WEB-DL 1080p")),
    )
    assert r.status_code == 201
    sub_id = r.json()["subscription"]["id"]
    assert client.get("/api/series/200").json()["tracked_subscription_id"] == sub_id


def test_series_releases_filters_unrelated_titles(client, fake_providers):
    fake_providers.raw = True
    fake_providers.releases = [
        make_release(1, "Мажор [S05] (2026) WEBRip 1080p от ExKinoRay"),
        make_release(2, "Мажор [S04] (2025) WEBRip 720p"),
        make_release(3, "Форс-мажор [S01] (2017) WEB-DL 1080p"),
        make_release(4, "Мажоритарный [S01] (2024) WEB-DL 1080p"),
    ]
    r = client.get("/api/series/200/releases")
    assert r.status_code == 200
    data = r.json()
    assert data["series"] == {"source": "tmdb", "source_id": 200, "tmdb_id": 200, "title": "Мажор"}
    assert [item["id"] for item in data["results"]] == ["rutor:1", "rutor:2"]
    assert data["providers"]["rutor"]["count"] == 2
    assert fake_providers.calls == [["Мажор"]]
    assert fake_providers.scopes == [("series", "russian")]


def test_torrent_search_filters_and_warnings(client, fake_providers):
    fake_providers.raw = True
    fake_providers.releases = [
        make_release(1, "Мажор [S05] (2026) WEBRip 1080p", seeders=10),
        make_release(2, "Мажор [04x01-02 из 10] (2025) WEBRip 720p", seeders=2),
        make_release(3, "Мажор [S05] (2026) WEBRip 1080p", seeders=0),
        make_release(4, "Форс-мажор [S01] (2017) WEB-DL 1080p", seeders=99),
        make_release(5, "Мажор [S05] (2026) WEB-DL 2160p", seeders=7),
    ]

    r = client.get("/api/torrents/search", params={"q": "  Мажор  "})
    assert r.status_code == 200
    data = r.json()
    assert data["query"] == "Мажор"
    assert [item["id"] for item in data["results"]] == ["rutor:5", "rutor:4", "rutor:1", "rutor:3", "rutor:2"]
    assert data["providers"] == {"rutor": {"configured": True, "ok": True, "count": 5}}
    assert data["warnings"] == []
    assert fake_providers.calls[-1] == ["Мажор"]

    data = client.get(
        "/api/torrents/search",
        params={"q": "Мажор", "season": 5, "quality": "1080p", "min_seeders": 5},
    ).json()
    assert [item["id"] for item in data["results"]] == ["rutor:1"]
    assert data["providers"]["rutor"]["count"] == 1

    data = client.get("/api/torrents/search", params={"q": "Мажор", "season": 4}).json()
    assert [item["id"] for item in data["results"]] == ["rutor:2"]

    data = client.get("/api/torrents/search", params={"q": "Мажор", "quality": "2160p"}).json()
    assert [item["id"] for item in data["results"]] == ["rutor:5"]

    # Прямой поиск не фильтрует по названию сериала: остаётся только «Форс-мажор» с 99 сидами.
    data = client.get("/api/torrents/search", params={"q": "Мажор", "min_seeders": 50}).json()
    assert [item["id"] for item in data["results"]] == ["rutor:4"]

    assert client.get("/api/torrents/search", params={"q": "   "}).status_code == 422
    assert client.get("/api/torrents/search").status_code == 422

    fake_providers.mode = "unavailable"
    r = client.get("/api/torrents/search", params={"q": "Мажор"})
    assert r.status_code == 200
    data = r.json()
    assert data["results"] == []
    assert data["warnings"] == [{"source": "rutor", "message": "Rutor недоступен"}]
    assert data["providers"]["rutor"]["ok"] is False


# ---------------------------------------------------------------------------
# Subscriptions: creation & auto download
# ---------------------------------------------------------------------------


def test_create_subscription_with_release(client, fake_qbit, fake_tmdb):
    release = make_release(10, "Мажор [02x01-04 из 08] (2026) WEB-DL 1080p", seeders=12)
    r = subscribe(client, title="Мажор", tmdb_id=200, min_seeders=2, release=release_payload(release))
    assert r.status_code == 201
    body = r.json()
    assert body["created"] is True
    assert body["check"] is None
    sub = body["subscription"]
    assert sub["title"] == "Мажор"
    assert sub["tmdb_id"] == 200
    assert sub["seasons"] == [2]
    assert sub["quality"] == "1080p"
    assert sub["min_seeders"] == 2
    assert sub["monitored"] is True
    assert sub["covered"] == {"2": [[1, 4]]}
    assert sub["covered_episodes"] == 4
    assert sub["last_status"] == "ok"
    assert sub["last_error"] is None
    assert sub["last_checked_at"] is not None
    assert sub["next_episode"]["season_number"] == 1
    assert sub["genres"] == ["Детектив", "Комедия"]

    assert len(sub["downloads"]) == 1
    dl = sub["downloads"][0]
    assert dl["title"] == release.title
    assert dl["episodes"] == [[2, 1, 4]]
    assert dl["episodes_label"] == "S02E01–04"
    assert dl["info_hash"] == release.info_hash
    assert dl["status"] == "downloading"
    assert dl["progress"] == pytest.approx(0.25)
    assert dl["qbit_state"] == "downloading"

    assert len(fake_qbit.add_calls) == 1
    call = fake_qbit.add_calls[0]
    assert call["url"] == release.magnet
    assert call["category"] == ""
    assert "serialhub" in call["tags"].split(",")
    assert call["tag"].startswith(f"serialhub-{sub['id']}-")
    assert call["save_path"] == ""

    events = client.get("/api/events").json()["items"]
    assert [ev["kind"] for ev in events] == ["grab", "subscribe"]
    assert events[0]["subscription_id"] == sub["id"]
    assert events[0]["subscription_title"] == "Мажор"
    assert "S02E01–04" in events[0]["message"]

    # The release payload is public: no internal fields are exposed.
    assert "qbit_tag" not in dl
    assert "magnet" not in dl


def test_existing_subscription_accepts_new_release_and_merges_seasons(client, fake_qbit):
    first = make_release(10, "Мажор [02x01-04 из 08] (2026) WEB-DL 1080p")
    r = subscribe(client, title="Мажор", tmdb_id=200, release=release_payload(first))
    assert r.status_code == 201
    sub_id = r.json()["subscription"]["id"]

    # Same series, different season: reuses the subscription (200) and widens its seasons.
    second = make_release(11, "Мажор [S01] (2014) WEB-DL 1080p")
    r = subscribe(client, title="Мажор", tmdb_id=200, release=release_payload(second))
    assert r.status_code == 200
    body = r.json()
    assert body["created"] is False
    assert body["check"] is None
    sub = body["subscription"]
    assert sub["id"] == sub_id
    assert sub["seasons"] == [1, 2]
    assert sub["covered"] == {"1": [[1, 10]], "2": [[1, 4]]}
    assert len(sub["downloads"]) == 2
    assert {dl["episodes_label"] for dl in sub["downloads"]} == {"S01E01–10", "S02E01–04"}

    # Subscribing again without a release is a conflict.
    r = subscribe(client, title="Мажор", tmdb_id=200)
    assert r.status_code == 409
    assert "уже отслеживается" in r.json()["detail"]
    assert len(fake_qbit.add_calls) == 2


def test_auto_subscription_grabs_best_and_downloads_only_new_episodes(client, fake_providers, fake_tmdb, fake_qbit):
    fake_providers.releases = [
        make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20),
        make_release(2, "Мажор [S02] (2026) WEBRip 1080p", seeders=10),
        make_release(3, "Мажор [S02] (2026) WEB-DL 720p", seeders=100),
    ]
    r = subscribe(client, title="Мажор", tmdb_id=200)
    assert r.status_code == 201
    body = r.json()
    assert body["created"] is True
    check = body["check"]
    assert check["status"] == "ok"
    assert check["grabbed"][0]["title"] == "Мажор [S02] (2026) WEB-DL 1080p"
    assert len(check["grabbed"]) == 1
    sub = body["subscription"]
    assert sub["seasons"] == [2]
    # Only the 4 episodes that have already aired are covered, not the whole 8-episode season.
    assert sub["covered"] == {"2": [[1, 4]]}
    assert sub["covered_episodes"] == 4
    assert sub["downloads"][0]["episodes"] == [[2, 1, 4]]
    assert len(fake_qbit.add_calls) == 1

    # No new releases → repeated check grabs nothing.
    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    assert r.status_code == 200
    check = r.json()["check"]
    assert check["status"] == "ok"
    assert check["grabbed"] == []
    assert check["message"] == "Новых серий нет"
    assert len(fake_qbit.add_calls) == 1

    # New episodes air and a matching release appears.
    fake_tmdb.air_episode(200, 2, 5)
    fake_tmdb.air_episode(200, 2, 6)
    fake_providers.releases.append(make_release(4, "Мажор [S02E05-06] (2026) WEB-DL 1080p", seeders=15))
    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    check = r.json()["check"]
    assert check["status"] == "ok"
    assert [g["title"] for g in check["grabbed"]] == ["Мажор [S02E05-06] (2026) WEB-DL 1080p"]
    assert check["grabbed"][0]["episodes"] == [[2, 5, 6]]
    sub2 = r.json()["subscription"]
    assert sub2["covered"] == {"2": [[1, 6]]}
    assert sub2["covered_episodes"] == 6
    assert len(sub2["downloads"]) == 2
    assert len(fake_qbit.add_calls) == 2

    # Third check: the new release is fully covered now, nothing is re-downloaded.
    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    check = r.json()["check"]
    assert check["grabbed"] == []
    assert r.json()["subscription"]["covered"] == {"2": [[1, 6]]}
    assert len(fake_qbit.add_calls) == 2

    events = [e["kind"] for e in client.get("/api/events").json()["items"]]
    assert events.count("grab") == 2
    assert events.count("subscribe") == 1
    assert "info" in events  # "no new episodes" manual check is journaled


def test_auto_subscription_does_not_redownload_covered_full_season_pack(client, fake_providers):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    r = subscribe(client, title="Мажор", tmdb_id=200)
    sub = r.json()["subscription"]
    assert sub["covered"] == {"2": [[1, 4]]}

    # Another release of the same full season: only the already aired part resolves → covered.
    fake_providers.releases.append(make_release(2, "Мажор [2 сезон] (2026) WEBRip 1080p", seeders=50))
    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    check = r.json()["check"]
    assert check["grabbed"] == []
    assert r.json()["subscription"]["covered"] == {"2": [[1, 4]]}


def test_manual_subscription_prefers_release_quality_and_works_without_tmdb(client):
    client.put("/api/settings", json={"clear_fields": ["tmdb_api_key"]})
    release = make_release(50, "Мажор [S05E01] (2026) WEBRip 720p", seeders=8)
    r = subscribe(client, title="Мажор", release=release_payload(release))
    assert r.status_code == 201
    sub = r.json()["subscription"]
    assert sub["tmdb_id"] is None
    assert sub["quality"] == "720p"
    assert sub["seasons"] == [5]
    assert sub["search_query"] == "Мажор"
    assert sub["covered"] == {"5": [[1, 1]]}
    assert sub["downloads"][0]["quality_label"] == "720p"

    # Adding another release to the existing subscription keeps its settings.
    r = subscribe(client, title="Мажор", release=release_payload(make_release(51, "Мажор [S05E02] (2026) WEBRip 720p")))
    assert r.status_code == 200
    sub = r.json()["subscription"]
    assert sub["quality"] == "720p"
    assert sub["covered"] == {"5": [[1, 2]]}
    assert len(sub["downloads"]) == 2

    # Same manual title, no release → duplicate.
    r = subscribe(client, title="  мажор  ")
    assert r.status_code == 409

    # An explicitly requested non-default quality is not overridden by the release.
    client.put("/api/settings", json={"tmdb_api_key": "key"})
    r = subscribe(
        client,
        title="Хирург",
        tmdb_id=100,
        quality="2160p",
        release=release_payload(make_release(52, "Хирург [S01E01] (2026) WEBRip 720p")),
    )
    assert r.status_code == 201
    assert r.json()["subscription"]["quality"] == "2160p"
    assert r.json()["subscription"]["title"] == "Химкинские ведьмы"


def test_unknown_parsed_release_is_downloadable_but_ignored_by_monitor(client, fake_providers):
    fake_providers.releases = [make_release(1, "Мажор (2026) WEB-DL 1080p", seeders=10)]
    release = make_release(5, "Мажор (2026) WEB-DL 1080p", seeders=10)
    r = subscribe(client, title="Мажор", release=release_payload(release))
    assert r.status_code == 201
    sub = r.json()["subscription"]
    assert sub["seasons"] == []
    assert sub["covered"] == {}
    dl = sub["downloads"][0]
    assert dl["episodes"] == []
    assert dl["episodes_label"] == "Без разбивки по сериям"

    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    check = r.json()["check"]
    assert check["status"] == "ok"
    assert check["grabbed"] == []
    assert r.json()["subscription"]["covered"] == {}


def test_auto_subscription_rejects_bad_candidates(client, fake_providers):
    fake_providers.raw = True
    fake_providers.releases = [
        make_release(1, "Мажор [S02] (2026) WEB-DL 720p", seeders=100),  # wrong quality
        make_release(2, "Мажор [S02] (2026) WEB-DL 1080p", seeders=2),  # few seeders
        make_release(3, "Мажор трейлер [S02] (2026) WEB-DL 1080p", seeders=50),  # trailer
        make_release(4, "Форс-мажор [S02] (2026) WEB-DL 1080p", seeders=50),  # different series
        make_release(5, "Мажор [S01-S02] (2026) WEB-DL 1080p", seeders=50),  # unwanted season in pack
        make_release(6, "Мажор [S02] (2026) WEB-DL 1080p", seeders=9),  # the only valid one
        make_release(7, "Мажор (2026) WEB-DL 1080p без сезона", seeders=40),  # unknown coverage
        make_release(8, "Химкинские ведьмы [02x01-05 из 17] (2026) WEBRip 720p", seeders=10),
    ]
    r = subscribe(client, title="Мажор", tmdb_id=200, min_seeders=5)
    assert r.status_code == 201
    body = r.json()
    assert [g["release_id"] for g in body["check"]["grabbed"]] == ["rutor:6"]
    assert body["subscription"]["covered"] == {"2": [[1, 4]]}

    # "any" quality accepts 720p as well, still respecting season + seeders.
    r = subscribe(client, title="Химкинские ведьмы", tmdb_id=100, quality="any", min_seeders=5, seasons=[2])
    assert r.status_code == 201
    grabbed_ids = [g["release_id"] for g in r.json()["check"]["grabbed"]]
    assert grabbed_ids == ["rutor:8"]  # the 720p release for season 2 is valid for "any"


def test_multi_season_pack_is_not_grabbed_for_single_season_subscription(
    client, fake_providers, fake_tmdb
):
    full_pack = make_release(
        2,
        "Мажор [00-02x01-24 из 30] (2014-2026) WEB-DL 1080p",
        seeders=500,
    )
    fake_providers.releases = [
        make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20),
        full_pack,
    ]
    r = subscribe(client, title="Мажор", tmdb_id=200)
    assert r.status_code == 201
    body = r.json()
    assert [g["title"] for g in body["check"]["grabbed"]] == [
        "Мажор [S02] (2026) WEB-DL 1080p"
    ]
    sub_id = body["subscription"]["id"]
    assert body["subscription"]["seasons"] == [2]
    assert set(body["subscription"]["covered"]) == {"2"}

    # A new episode aired: the monitor must keep choosing the season 2 release
    # instead of a multi-season pack with cumulative numbering.
    fake_tmdb.air_episode(200, 2, 5)
    fake_providers.releases.append(
        make_release(3, "Мажор [S02E05] (2026) WEB-DL 1080p", seeders=15)
    )
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    check = r.json()["check"]
    assert [g["title"] for g in check["grabbed"]] == [
        "Мажор [S02E05] (2026) WEB-DL 1080p"
    ]
    assert set(r.json()["subscription"]["covered"]) == {"2"}

    # If only the multi-season pack is available, nothing is downloaded.
    fake_providers.releases = [full_pack]
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    assert r.json()["check"]["grabbed"] == []


def test_legacy_multi_season_coverage_is_repaired_on_check(client, app, fake_providers):
    release = make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)
    r = subscribe(
        client,
        title="Мажор",
        tmdb_id=200,
        seasons=[2],
        release=release_payload(release),
    )
    assert r.status_code == 201
    sub = r.json()["subscription"]
    sub_id = sub["id"]
    download_id = sub["downloads"][0]["id"]

    # Simulate a database written by 1.4.3 before the parser fix: the
    # multi-season pack was stored as S02E01-24 and marked all 24 covered.
    db = app.state.db
    db.update_download(
        download_id,
        {
            "title": "Мажор [00-02x01-24 из 30] (2014-2026) WEB-DL 1080p",
            "episodes": [[2, 1, 24]],
        },
    )
    db.update_subscription(sub_id, {"covered": {"2": [[1, 24]]}})
    assert client.get(f"/api/subscriptions/{sub_id}").json()["subscription"]["covered"] == {
        "2": [[1, 24]]
    }

    fake_providers.releases = [
        make_release(
            3,
            "Мажор [00-02x01-24 из 30] (2014-2026) WEB-DL 1080p",
            seeders=500,
        ),
        make_release(2, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20),
    ]
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    body = r.json()
    assert [g["title"] for g in body["check"]["grabbed"]] == [
        "Мажор [S02] (2026) WEB-DL 1080p"
    ]
    assert body["subscription"]["covered"] == {"2": [[1, 4]]}
    old = next(d for d in body["subscription"]["downloads"] if d["id"] == download_id)
    assert old["episodes"] == []


def test_max_grabs_per_check(client, fake_providers, fake_qbit):
    fake_providers.releases = [
        make_release(200 + number, f"Мажор [S02E{number:02d}] (2026) WEB-DL 1080p", seeders=20 - number)
        for number in range(1, 7)
    ]
    r = subscribe(client, title="Мажор", tmdb_id=200, min_seeders=0)
    assert r.status_code == 201
    body = r.json()
    assert len(body["check"]["grabbed"]) == 5
    assert [g["episodes"][0][1] for g in body["check"]["grabbed"]] == [1, 2, 3, 4, 5]
    sub = body["subscription"]
    assert sub["covered"] == {"2": [[1, 5]]}
    # Parallel episode grabs are still downloading: none of them is cancelled.
    assert fake_qbit.delete_calls == []

    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    check = r.json()["check"]
    assert [g["episodes"][0][1] for g in check["grabbed"]] == [6]
    assert r.json()["subscription"]["covered"] == {"2": [[1, 6]]}
    assert fake_qbit.delete_calls == []


def test_new_release_removes_old_completed_torrent_but_keeps_files(
    client, fake_providers, fake_tmdb, fake_qbit
):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    sub_id = sub["id"]
    old_hash = sub["downloads"][0]["info_hash"]
    fake_qbit.set_state(old_hash, state="uploading", progress=1.0, downloaded=1_000_000_000, eta=0)

    fake_tmdb.air_episode(200, 2, 5)
    fake_providers.releases.append(make_release(4, "Мажор [S02E05] (2026) WEB-DL 1080p", seeders=15))
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    check = r.json()["check"]
    assert check["status"] == "ok"
    assert [g["title"] for g in check["grabbed"]] == ["Мажор [S02E05] (2026) WEB-DL 1080p"]

    # Old torrent is removed from qBittorrent, but its downloaded files are kept for Jellyfin.
    assert old_hash not in fake_qbit.torrents
    assert fake_qbit.delete_calls == [{"hashes": [old_hash], "delete_files": False}]

    sub2 = r.json()["subscription"]
    old_dl = next(d for d in sub2["downloads"] if d["info_hash"] == old_hash)
    assert old_dl["status"] == "replaced"
    assert old_dl["status_label"] == "Заменено новой раздачей"
    assert old_dl["episodes"] == [[2, 1, 4]]
    new_dl = next(d for d in sub2["downloads"] if d["info_hash"] != old_hash)
    assert new_dl["status"] == "downloading"
    assert new_dl["episodes"] == [[2, 5, 5]]
    assert sub2["covered"] == {"2": [[1, 5]]}

    events = client.get("/api/events", params={"subscription_id": sub_id}).json()["items"]
    assert any("Старый торрент удалён" in ev["message"] and "файлы сохранены" in ev["message"] for ev in events)

    # A progress refresh keeps the historical status: it does not become "not_found".
    client.post(f"/api/subscriptions/{sub_id}/check")
    refreshed = client.get(f"/api/subscriptions/{sub_id}").json()["subscription"]
    old_after = next(d for d in refreshed["downloads"] if d["info_hash"] == old_hash)
    assert old_after["status"] == "replaced"


def test_new_release_keeps_active_old_torrent_when_episodes_not_covered(
    client, fake_providers, fake_tmdb, fake_qbit
):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    sub_id = sub["id"]
    old_hash = sub["downloads"][0]["info_hash"]
    # Old torrent is still downloading (episodes 1-4 of season 2).
    fake_qbit.set_state(old_hash, state="downloading", progress=0.4)

    fake_tmdb.air_episode(200, 2, 5)
    fake_providers.releases.append(make_release(4, "Мажор [S02E05] (2026) WEB-DL 1080p", seeders=15))
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    assert [g["title"] for g in r.json()["check"]["grabbed"]] == [
        "Мажор [S02E05] (2026) WEB-DL 1080p"
    ]
    # The new single-episode release does not cover episodes 1-4 of the old torrent.
    assert old_hash in fake_qbit.torrents
    assert fake_qbit.delete_calls == []
    old_dl = next(d for d in r.json()["subscription"]["downloads"] if d["info_hash"] == old_hash)
    assert old_dl["status"] == "downloading"


def test_new_pack_replaces_active_old_torrent_covering_its_episodes(
    client, fake_providers, fake_tmdb, fake_qbit
):
    fake_providers.releases = [
        make_release(1, "Мажор [S02E01-04] (2026) WEB-DL 1080p", seeders=20)
    ]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    sub_id = sub["id"]
    old_hash = sub["downloads"][0]["info_hash"]
    fake_qbit.set_state(old_hash, state="downloading", progress=0.4)

    # Episode 5 airs and a full-season pack appears covering every old episode.
    fake_tmdb.air_episode(200, 2, 5)
    fake_providers.releases.append(
        make_release(5, "Мажор [S02] (2026) WEB-DL 1080p", seeders=50)
    )
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    assert old_hash not in fake_qbit.torrents
    assert fake_qbit.delete_calls == [{"hashes": [old_hash], "delete_files": False}]


def test_old_torrent_delete_error_does_not_cancel_grab(
    client, fake_providers, fake_tmdb, fake_qbit, monkeypatch
):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    sub_id = sub["id"]
    old_hash = sub["downloads"][0]["info_hash"]
    fake_qbit.set_state(old_hash, state="uploading", progress=1.0, eta=0)

    from app.qbittorrent import QBittorrentError

    async def failing_delete(hashes, *, delete_files=False):
        raise QBittorrentError("qBittorrent недоступен")

    monkeypatch.setattr(fake_qbit, "delete_torrents", failing_delete)

    fake_tmdb.air_episode(200, 2, 5)
    fake_providers.releases.append(make_release(4, "Мажор [S02E05] (2026) WEB-DL 1080p", seeders=15))
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    check = r.json()["check"]
    assert check["status"] == "ok"
    assert [g["title"] for g in check["grabbed"]] == ["Мажор [S02E05] (2026) WEB-DL 1080p"]
    # The new torrent was still added; the old one stays active and recorded as error log only.
    new_title = "Мажор [S02E05] (2026) WEB-DL 1080p"
    assert any(d["title"] == new_title for d in r.json()["subscription"]["downloads"])
    events = client.get("/api/events", params={"subscription_id": sub_id}).json()["items"]
    assert any("Не удалось удалить старые раздачи" in ev["message"] for ev in events)
    old_dl = next(d for d in r.json()["subscription"]["downloads"] if d["info_hash"] == old_hash)
    assert old_dl["status"] == "completed"


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


def test_qbit_failure_rolls_back_manual_subscription(client, fake_qbit):
    fake_qbit.down = True
    release = make_release(10, "Мажор [S02E01] (2026) WEB-DL 1080p")
    r = subscribe(client, title="Мажор", release=release_payload(release))
    assert r.status_code == 502
    assert r.json()["detail"].startswith("qBittorrent:")
    assert fake_qbit.add_calls == []

    assert client.get("/api/subscriptions").json()["items"] == []
    events = client.get("/api/events").json()["items"]
    kinds = [ev["kind"] for ev in events]
    assert "error" in kinds
    assert "subscribe" in kinds
    error_event = next(ev for ev in events if ev["kind"] == "error")
    assert "Не удалось добавить" in error_event["message"]
    assert error_event["subscription_title"] is None  # subscription was rolled back


def test_qbit_failure_during_initial_check_marks_error_but_keeps_subscription(client, fake_providers, fake_qbit):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    fake_qbit.down = True
    r = subscribe(client, title="Мажор", tmdb_id=200)
    assert r.status_code == 201
    body = r.json()
    assert body["check"]["status"] == "error"
    assert body["check"]["grabbed"] == []
    assert "qBittorrent" in body["check"]["message"]
    sub = body["subscription"]
    assert sub["last_status"] == "error"
    assert "qBittorrent" in sub["last_error"]
    assert sub["covered"] == {}
    assert client.get("/api/subscriptions").json()["items"][0]["id"] == sub["id"]

    # qBittorrent comes back: the next check grabs the release.
    fake_qbit.down = False
    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    check = r.json()["check"]
    assert check["status"] == "ok"
    assert len(check["grabbed"]) == 1
    assert r.json()["subscription"]["last_status"] == "ok"
    assert r.json()["subscription"]["covered"] == {"2": [[1, 4]]}


def test_provider_failures_mark_subscription_error(client, fake_providers):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p")]
    fake_providers.mode = "unavailable"
    r = subscribe(client, title="Мажор", tmdb_id=200)
    assert r.status_code == 201
    body = r.json()
    sub = body["subscription"]
    assert body["check"]["status"] == "error"
    assert body["check"]["message"] == "Rutor недоступен"
    assert body["check"]["warnings"] == [{"source": "rutor", "message": "Rutor недоступен"}]
    assert body["check"]["providers"]["rutor"]["ok"] is False
    assert sub["last_status"] == "error"
    assert sub["last_error"] == "Rutor недоступен"

    # A crash inside the provider manager is reported as a check error too.
    fake_providers.mode = "raise"
    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    assert r.status_code == 200
    check = r.json()["check"]
    assert check["status"] == "error"
    assert check["grabbed"] == []
    assert "RuntimeError" in check["message"]
    assert r.json()["subscription"]["last_status"] == "error"
    errors = [e for e in client.get("/api/events").json()["items"] if e["kind"] == "error"]
    assert len(errors) >= 2

    # Recovery clears the error.
    fake_providers.mode = "ok"
    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    assert r.json()["check"]["status"] == "ok"
    sub2 = r.json()["subscription"]
    assert sub2["last_status"] == "ok"
    assert sub2["last_error"] is None


# ---------------------------------------------------------------------------
# Manual grab
# ---------------------------------------------------------------------------


def test_manual_grab_endpoint(client, fake_qbit):
    first = make_release(10, "Мажор [S05E01] (2026) WEBRip 1080p")
    r = subscribe(client, title="Мажор", release=release_payload(first))
    sub = r.json()["subscription"]
    sub_id = sub["id"]
    assert sub["covered"] == {"5": [[1, 1]]}

    second = make_release(11, "Мажор [S05E02] (2026) WEBRip 1080p")
    r = client.post(f"/api/subscriptions/{sub_id}/grab", json=release_payload(second))
    assert r.status_code == 200
    body = r.json()
    assert body["download"]["title"] == second.title
    assert body["download"]["episodes"] == [[5, 2, 2]]
    assert body["download"]["episodes_label"] == "S05E02"
    assert body["subscription"]["covered"] == {"5": [[1, 2]]}
    assert len(body["subscription"]["downloads"]) == 2
    assert sub["downloads"][0]["info_hash"] != body["download"]["info_hash"]

    # Same release again → conflict, nothing is added twice.
    r = client.post(f"/api/subscriptions/{sub_id}/grab", json=release_payload(second))
    assert r.status_code == 409
    assert len(fake_qbit.add_calls) == 2

    # Release without magnet / .torrent URL.
    bad = {
        "id": "rutor:12",
        "source": "rutor",
        "source_label": "Rutor",
        "title": "Мажор [S05E03] (2026) WEBRip 1080p",
        "magnet": None,
        "download_url": None,
        "size": "1.5 GB",
    }
    r = client.post(f"/api/subscriptions/{sub_id}/grab", json=bad)
    assert r.status_code == 422

    # Missing title.
    r = client.post(f"/api/subscriptions/{sub_id}/grab", json={"magnet": make_magnet("x")})
    assert r.status_code == 422

    # Unknown subscription.
    third = make_release(13, "Мажор [S05E03] (2026) WEBRip 1080p")
    r = client.post("/api/subscriptions/9999/grab", json=release_payload(third))
    assert r.status_code == 404

    # The client cannot claim arbitrary coverage: the range is parsed from the title.
    fourth = make_release(14, "Мажор [S05E03-04] (2026) WEBRip 1080p")
    payload = release_payload(fourth)
    payload["episodes"] = [[5, 1, 30]]
    r = client.post(f"/api/subscriptions/{sub_id}/grab", json=payload)
    assert r.status_code == 200
    assert r.json()["download"]["episodes"] == [[5, 3, 4]]
    assert r.json()["subscription"]["covered"] == {"5": [[1, 4]]}


def test_duplicate_info_hash_is_rejected_across_subscriptions(client, fake_qbit):
    magnet = make_magnet("shared")
    shared_hash = make_hash("shared")
    first = make_release(10, "Мажор [S01E01] (2026) WEBRip 1080p")
    # Replace the magnet with a deterministic shared one.
    first_payload = release_payload(first)
    first_payload["magnet"] = magnet
    first_payload["info_hash"] = shared_hash
    r = subscribe(client, title="Мажор", release=first_payload)
    assert r.status_code == 201
    sub_id = r.json()["subscription"]["id"]

    other_payload = release_payload(make_release(11, "Хирург [S01E01] (2026) WEBRip 1080p"))
    other_payload["magnet"] = magnet
    other_payload["info_hash"] = shared_hash
    r = subscribe(client, title="Хирург", release=other_payload)
    assert r.status_code == 409
    assert "уже была добавлена" in r.json()["detail"]
    # The rolled back subscription must not stay in the database.
    assert [s["title"] for s in client.get("/api/subscriptions").json()["items"]] == ["Мажор"]

    # Manual grab of a release with the same hash into the existing subscription is rejected.
    r = client.post(f"/api/subscriptions/{sub_id}/grab", json=other_payload)
    assert r.status_code == 409
    assert len(fake_qbit.add_calls) == 1


# ---------------------------------------------------------------------------
# PATCH / pause / check-all / delete
# ---------------------------------------------------------------------------


def test_patch_subscription(client):
    release = make_release(10, "Мажор [S05E01] (2026) WEBRip 1080p")
    sub = subscribe(client, title="Мажор", release=release_payload(release)).json()["subscription"]
    sub_id = sub["id"]

    r = client.patch(f"/api/subscriptions/{sub_id}", json={"monitored": False, "quality": "720p", "min_seeders": 3, "seasons": [5, 6, 6, 0]})
    assert r.status_code == 200
    updated = r.json()["subscription"]
    assert updated["monitored"] is False
    assert updated["quality"] == "720p"
    assert updated["quality_label"] == "720p"
    assert updated["min_seeders"] == 3
    assert updated["seasons"] == [5, 6]
    assert updated["next_check_at"] is None

    # Re-enable and switch to "any" quality.
    r = client.patch(f"/api/subscriptions/{sub_id}", json={"monitored": True, "quality": "any"})
    updated = r.json()["subscription"]
    assert updated["monitored"] is True
    assert updated["quality"] == "any"
    assert updated["next_check_at"] is not None

    assert client.patch(f"/api/subscriptions/{sub_id}", json={"quality": "4k"}).status_code == 422
    assert client.patch(f"/api/subscriptions/{sub_id}", json={"min_seeders": 1001}).status_code == 422
    assert client.patch("/api/subscriptions/9999", json={"monitored": False}).status_code == 404
    assert client.get(f"/api/subscriptions/{sub_id}").json()["subscription"]["seasons"] == [5, 6]


def test_paused_subscription_skipped_by_cycle_but_manual_check_works(client, fake_providers):
    first = make_release(10, "Мажор [S05E01] (2026) WEBRip 1080p")
    sub = subscribe(client, title="Мажор", release=release_payload(first)).json()["subscription"]
    sub_id = sub["id"]
    fake_providers.releases = [first, make_release(11, "Мажор [S05E02] (2026) WEBRip 1080p")]

    client.patch(f"/api/subscriptions/{sub_id}", json={"monitored": False})
    r = client.post("/api/subscriptions/check-all")
    assert r.status_code == 200
    assert r.json() == {"checked": 0, "results": []}
    assert len(sub["downloads"]) == 1

    # Manual check ignores the pause.
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    check = r.json()["check"]
    assert len(check["grabbed"]) == 1
    assert r.json()["subscription"]["covered"] == {"5": [[1, 2]]}
    assert r.json()["subscription"]["monitored"] is False

    # Re-enable: check-all picks up the next episode.
    client.patch(f"/api/subscriptions/{sub_id}", json={"monitored": True})
    fake_providers.releases.append(make_release(12, "Мажор [S05E03] (2026) WEBRip 1080p"))
    r = client.post("/api/subscriptions/check-all")
    body = r.json()
    assert body["checked"] == 1
    assert [g["title"] for g in body["results"][0]["grabbed"]] == ["Мажор [S05E03] (2026) WEBRip 1080p"]
    assert body["results"][0]["subscription_id"] == sub_id
    assert body["results"][0]["status"] == "ok"


def test_check_all_handles_several_subscriptions(client, fake_providers):
    major = make_release(10, "Мажор [S05E01] (2026) WEBRip 1080p")
    surgeon = make_release(20, "Хирург [S01E01] (2026) WEBRip 1080p")
    squad = make_release(30, "Первый отдел [S01E01] (2026) WEBRip 1080p")
    sub_a = subscribe(client, title="Мажор", release=release_payload(major)).json()["subscription"]
    sub_b = subscribe(client, title="Хирург", release=release_payload(surgeon)).json()["subscription"]
    sub_c = subscribe(client, title="Первый отдел", monitored=False, release=release_payload(squad)).json()["subscription"]

    fake_providers.releases = [
        major,
        surgeon,
        squad,
        make_release(11, "Мажор [S05E02] (2026) WEBRip 1080p"),
        make_release(21, "Хирург [S01E02] (2026) WEBRip 1080p"),
        make_release(31, "Первый отдел [S01E02] (2026) WEBRip 1080p"),
    ]
    r = client.post("/api/subscriptions/check-all")
    assert r.status_code == 200
    body = r.json()
    assert body["checked"] == 2
    by_sub = {item["subscription_id"]: item for item in body["results"]}
    assert set(by_sub) == {sub_a["id"], sub_b["id"]}
    assert [g["title"] for g in by_sub[sub_a["id"]]["grabbed"]] == ["Мажор [S05E02] (2026) WEBRip 1080p"]
    assert [g["title"] for g in by_sub[sub_b["id"]]["grabbed"]] == ["Хирург [S01E02] (2026) WEBRip 1080p"]
    # "grabbed" inside check summaries is serialized like regular downloads.
    assert by_sub[sub_a["id"]]["grabbed"][0]["episodes_label"] == "S05E02"

    subs = {s["id"]: s for s in client.get("/api/subscriptions").json()["items"]}
    assert subs[sub_a["id"]]["covered"] == {"5": [[1, 2]]}
    assert subs[sub_b["id"]]["covered"] == {"1": [[1, 2]]}
    assert subs[sub_c["id"]]["covered"] == {"1": [[1, 1]]}

    # Nothing new on a second run → checked, but no grabs.
    r = client.post("/api/subscriptions/check-all")
    body = r.json()
    assert body["checked"] == 2
    assert all(item["grabbed"] == [] for item in body["results"])


def test_delete_subscription_keeps_journal_history(client, fake_qbit):
    release = make_release(10, "Мажор [S05E01] (2026) WEBRip 1080p")
    sub = subscribe(client, title="Мажор", release=release_payload(release)).json()["subscription"]
    sub_id = sub["id"]

    r = client.delete(f"/api/subscriptions/{sub_id}")
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert client.get(f"/api/subscriptions/{sub_id}").status_code == 404
    assert client.get("/api/subscriptions").json()["items"] == []
    # Downloads are removed by cascade; qBittorrent is not touched.
    assert len(fake_qbit.torrents) == 1

    events = client.get("/api/events").json()["items"]
    assert events[0]["kind"] == "delete"
    assert "Мажор" in events[0]["message"]
    assert events[0]["subscription_id"] is None
    assert events[0]["subscription_title"] is None
    assert {ev["kind"] for ev in events} == {"delete", "grab", "subscribe"}

    assert client.delete(f"/api/subscriptions/{sub_id}").status_code == 404


def test_subscription_not_found_endpoints(client):
    assert client.get("/api/subscriptions/999").status_code == 404
    assert client.post("/api/subscriptions/999/check").status_code == 404
    assert client.patch("/api/subscriptions/999", json={"monitored": True}).status_code == 404
    assert client.delete("/api/subscriptions/999").status_code == 404
    release = make_release(1, "Мажор [S01E01] (2026) WEBRip 1080p")
    assert client.post("/api/subscriptions/999/grab", json=release_payload(release)).status_code == 404


# ---------------------------------------------------------------------------
# Progress, stats, journal
# ---------------------------------------------------------------------------


def test_download_progress_stats_and_upcoming(client, fake_providers, fake_qbit):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    sub_id = sub["id"]
    dl = sub["downloads"][0]
    info_hash = dl["info_hash"]
    assert dl["status"] == "downloading"
    assert dl["status_label"] == "Скачивается"
    assert dl["qbit_state"] == "downloading"

    stats = client.get("/api/stats").json()
    assert stats["subscriptions_total"] == 1
    assert stats["subscriptions_active"] == 1
    assert stats["downloads_total"] == 1
    assert stats["downloads_downloading"] == 1
    assert stats["downloads_completed"] == 0
    assert stats["episodes_downloaded"] == 4
    assert stats["qbit"]["ok"] is True
    assert stats["qbit"]["updated"] == 1
    assert len(stats["upcoming"]) == 1
    upcoming = stats["upcoming"][0]
    assert upcoming["subscription_id"] == sub_id
    assert upcoming["title"] == "Мажор"
    assert upcoming["season_number"] == 1
    assert upcoming["episode_number"] == 11
    assert upcoming["air_date"] > __import__("datetime").date.today().isoformat()

    # Download completes in qBittorrent.
    fake_qbit.set_state(info_hash, state="uploading", progress=1.0, downloaded=1_000_000_000, eta=0)
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    dl = r.json()["subscription"]["downloads"][0]
    assert dl["status"] == "completed"
    assert dl["status_label"] == "Скачано · раздаётся"
    assert dl["progress"] == 1.0
    assert dl["eta"] == 0
    stats = client.get("/api/stats").json()
    assert stats["downloads_downloading"] == 0
    assert stats["downloads_completed"] == 1

    # qBittorrent reports an error state.
    fake_qbit.set_state(info_hash, state="error")
    dl = client.post(f"/api/subscriptions/{sub_id}/check").json()["subscription"]["downloads"][0]
    assert dl["status"] == "error"
    assert dl["status_label"] == "Ошибка"
    assert dl["qbit_state"] == "error"

    # Paused download.
    fake_qbit.set_state(info_hash, state="pausedDL", progress=0.5)
    dl = client.post(f"/api/subscriptions/{sub_id}/check").json()["subscription"]["downloads"][0]
    assert dl["status"] == "paused"
    assert dl["status_label"] == "На паузе"
    assert dl["progress"] == 0.5

    # Torrent disappears from qBittorrent (removed by the user).
    del fake_qbit.torrents[info_hash]
    dl = client.post(f"/api/subscriptions/{sub_id}/check").json()["subscription"]["downloads"][0]
    assert dl["status"] == "not_found"
    assert dl["status_label"] == "Не найдена в qBittorrent"
    assert dl["qbit_state"] == "not_found"


def test_download_progress_falls_back_to_tag_lookup(client, fake_providers, fake_qbit):
    fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
    sub = subscribe(client, title="Мажор", tmdb_id=200).json()["subscription"]
    info_hash = sub["downloads"][0]["info_hash"]
    # Simulate a hash mismatch (e.g. .torrent URL learned after insertion): find by unique tag.
    torrent = fake_qbit.torrents.pop(info_hash)
    fake_qbit.torrents["f" * 40] = {**torrent, "hash": "f" * 40, "state": "uploading", "progress": 1.0}
    dl = client.post(f"/api/subscriptions/{sub['id']}/check").json()["subscription"]["downloads"][0]
    assert dl["status"] == "completed"


@pytest.mark.asyncio
async def test_refresh_downloads_reports_qbit_outage(app, fake_providers, fake_qbit):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        fake_providers.releases = [make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20)]
        r = await c.post("/api/subscriptions", json={"title": "Мажор", "tmdb_id": 200})
        assert r.status_code == 201
        sub_id = r.json()["subscription"]["id"]
        monitor = app.state.monitor

        res = await monitor.refresh_downloads(force=True)
        assert res["ok"] is True
        assert res["updated"] == 1

        fake_qbit.down = True
        res = await monitor.refresh_downloads(force=True)
        assert res["ok"] is False
        assert "qBittorrent" in res["error"]
        assert res["updated"] == 0

        # Cached result within the 2 second window.
        cached = await monitor.refresh_downloads()
        assert cached["ok"] is True and cached["skipped"] is True

        # Stored download keeps its last known qBittorrent state after an outage.
        subs = (await c.get("/api/subscriptions")).json()
        dl = subs["items"][0]["downloads"][0]
        assert dl["qbit_state"] == "downloading"
        assert dl["subscription_id"] == sub_id


def test_events_endpoint(client, fake_providers):
    assert client.get("/api/events").json() == {"items": []}

    rel_a = make_release(10, "Мажор [S05E01] (2026) WEBRip 1080p")
    rel_b = make_release(11, "Мажор [S05E02] (2026) WEBRip 1080p")
    sub_a = subscribe(client, title="Мажор", release=release_payload(rel_a)).json()["subscription"]
    sub_b = subscribe(client, title="Хирург", release=release_payload(make_release(20, "Хирург [S01E01] (2026) WEBRip 1080p"))).json()["subscription"]
    fake_providers.releases = [rel_a, rel_b]
    client.post(f"/api/subscriptions/{sub_a['id']}/check")

    items = client.get("/api/events").json()["items"]
    # Newest first: grab(A S05E02), grab(B), subscribe(B), grab(A), subscribe(A).
    assert [ev["kind"] for ev in items] == ["grab", "grab", "subscribe", "grab", "subscribe"]
    for ev in items:
        assert set(ev) >= {"id", "subscription_id", "kind", "message", "created_at", "subscription_title", "subscription_poster"}
    assert items[0]["subscription_title"] == "Мажор"
    assert items[1]["subscription_title"] == "Хирург"
    assert items[3]["subscription_title"] == "Мажор"

    only_a = client.get("/api/events", params={"subscription_id": sub_a["id"]}).json()["items"]
    assert len(only_a) == 3
    assert all(ev["subscription_id"] == sub_a["id"] for ev in only_a)
    assert all(ev["subscription_title"] == "Мажор" for ev in only_a)

    limited = client.get("/api/events", params={"limit": 1}).json()["items"]
    assert len(limited) == 1
    assert limited[0]["id"] == items[0]["id"]

    assert client.get("/api/events", params={"limit": 0}).status_code == 422
    assert client.get("/api/events", params={"limit": 500}).status_code == 422
