from __future__ import annotations

from tests.conftest import build_kp_series, make_release, release_payload


def subscribe(client, **body):
    return client.post("/api/subscriptions", json=body)


def enable_kinopoisk(client, *, provider: str | None = "kinopoisk"):
    body = {"kinopoisk_api_key": "kp-test-key"}
    if provider is not None:
        body["metadata_provider"] = provider
    r = client.put("/api/settings", json=body)
    assert r.status_code == 200
    return r


# ---------------------------------------------------------------------------
# Settings / status
# ---------------------------------------------------------------------------


def test_kinopoisk_settings_secret_validation_and_status(client, app):
    values = client.get("/api/settings").json()["values"]
    assert values["kinopoisk_api_key_set"] is False
    assert values["kinopoisk_base_url"] == "https://api.poiskkino.dev"
    assert values["metadata_provider"] == "tmdb"
    assert client.get("/api/status").json()["metadata"] == {"provider": "tmdb", "preferred": "tmdb"}
    assert client.get("/api/status").json()["kinopoisk"] == {"configured": False}

    r = client.put(
        "/api/settings",
        json={
            "kinopoisk_api_key": "kp-secret",
            "metadata_provider": "kinopoisk",
            "kinopoisk_base_url": "https://eu-api.poiskkino.dev/",
        },
    )
    assert r.status_code == 200
    values = r.json()["values"]
    assert "kinopoisk_api_key" not in values
    assert values["kinopoisk_api_key_set"] is True
    assert values["kinopoisk_base_url"] == "https://eu-api.poiskkino.dev"
    assert values["metadata_provider"] == "kinopoisk"
    status = client.get("/api/status").json()
    assert status["kinopoisk"] == {"configured": True}
    assert status["metadata"] == {"provider": "kinopoisk", "preferred": "kinopoisk"}

    for patch in (
        {"metadata_provider": "imdb"},
        {"kinopoisk_base_url": "ftp://api.poiskkino.dev"},
    ):
        r = client.put("/api/settings", json=patch)
        assert r.status_code == 422
        assert "detail" in r.json()

    # Blank secret keeps the stored token.
    r = client.put("/api/settings", json={"kinopoisk_api_key": "   "})
    assert r.status_code == 200
    assert r.json()["values"]["kinopoisk_api_key_set"] is True
    assert app.state.settings.effective()["kinopoisk_api_key"] == "kp-secret"

    # Preferred provider without a key falls back to the other configured one.
    r = client.put("/api/settings", json={"clear_fields": ["kinopoisk_api_key"]})
    assert r.json()["values"]["kinopoisk_api_key_set"] is False
    status = client.get("/api/status").json()
    assert status["kinopoisk"] == {"configured": False}
    assert status["metadata"] == {"provider": "tmdb", "preferred": "kinopoisk"}

    # Preferred kinopoisk with a key, TMDB cleared → kinopoisk becomes active.
    enable_kinopoisk(client)
    client.put("/api/settings", json={"clear_fields": ["tmdb_api_key"]})
    status = client.get("/api/status").json()
    assert status["tmdb"] == {"configured": False}
    assert status["kinopoisk"] == {"configured": True}
    assert status["metadata"] == {"provider": "kinopoisk", "preferred": "kinopoisk"}

    # An empty base URL is allowed and means the default endpoint.
    r = client.put("/api/settings", json={"kinopoisk_base_url": ""})
    assert r.status_code == 200
    assert r.json()["values"]["kinopoisk_base_url"] == ""


def test_kinopoisk_connection_test(client, fake_kinopoisk):
    r = client.post("/api/settings/test", json={"service": "kinopoisk"})
    assert r.json() == {"ok": False, "message": "Сначала укажите API-ключ Кинопоиска"}

    r = client.post(
        "/api/settings/test",
        json={
            "service": "kinopoisk",
            "overrides": {"kinopoisk_api_key": "tmp-key", "kinopoisk_base_url": "https://eu-api.poiskkino.dev"},
        },
    )
    assert r.json()["ok"] is True
    assert "Кинопоиск" in r.json()["message"]
    assert fake_kinopoisk.test_calls == 1

    enable_kinopoisk(client)
    r = client.post("/api/settings/test", json={"service": "kinopoisk"})
    assert r.json()["ok"] is True
    assert fake_kinopoisk.test_calls == 2


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def test_kinopoisk_catalog_requires_key(client, fake_providers):
    r = client.get("/api/series/search", params={"source": "kinopoisk"})
    assert r.status_code == 503
    assert "Кинопоиск" in r.json()["detail"]
    assert client.get("/api/series/400", params={"source": "kinopoisk"}).status_code == 503
    assert client.get("/api/series/400/releases", params={"source": "kinopoisk"}).status_code == 503
    r = subscribe(client, title="Мажор", kinopoisk_id=400)
    assert r.status_code == 400
    assert "Кинопоиск" in r.json()["detail"]

    assert client.get("/api/series/search", params={"source": "imdb"}).status_code == 422


def test_kinopoisk_catalog_and_fallback(client):
    # TMDB key is configured in the fixture; kinopoisk is not.
    r = client.get("/api/series/search", params={"source": "kinopoisk"})
    assert r.status_code == 503

    enable_kinopoisk(client, provider="tmdb")
    # Explicit source works even when TMDB is preferred.
    r = client.get("/api/series/search", params={"source": "kinopoisk"})
    assert r.status_code == 200
    data = r.json()
    assert data["source"] == "kinopoisk"
    assert data["provider_label"] == "Кинопоиск"
    assert {item["kinopoisk_id"] for item in data["results"]} == {300, 400}
    assert all(item["source"] == "kinopoisk" and item["source_id"] == item["kinopoisk_id"] for item in data["results"])

    r = client.get("/api/series/search", params={"q": "мажор", "source": "kinopoisk", "sort": "rating"})
    data = r.json()
    assert [item["title"] for item in data["results"]] == ["Мажор"]
    assert data["filtered_russian"] is True

    # Default source follows the preferred provider.
    assert client.get("/api/series/search").json()["source"] == "tmdb"
    client.put("/api/settings", json={"metadata_provider": "kinopoisk"})
    assert client.get("/api/series/search").json()["source"] == "kinopoisk"
    assert client.get("/api/series/search", params={"source": "tmdb"}).json()["source"] == "tmdb"

    # Detail and tracked marker are scoped by source + id.
    r = client.get("/api/series/400", params={"source": "kinopoisk"})
    assert r.status_code == 200
    detail = r.json()
    assert detail["source"] == "kinopoisk"
    assert detail["source_id"] == 400
    assert detail["kinopoisk_id"] == 400
    assert detail["tmdb_id"] is None
    assert detail["title"] == "Мажор"
    assert detail["homepage"] == "https://www.kinopoisk.ru/series/400/"
    assert detail["tracked_subscription_id"] is None
    assert detail["metadata"]["season_episode_counts"] == {"1": 17, "2": 8}

    # Kinopoisk id is unknown to TMDB; missing series is 404.
    assert client.get("/api/series/300", params={"source": "tmdb"}).status_code == 404
    assert client.get("/api/series/999", params={"source": "kinopoisk"}).status_code == 404

    r = subscribe(client, title="Мажор", kinopoisk_id=400, release=release_payload(make_release(1, "Мажор [S02] (2026) WEB-DL 1080p")))
    assert r.status_code == 201
    sub_id = r.json()["subscription"]["id"]

    r = client.get("/api/series/400", params={"source": "kinopoisk"})
    assert r.json()["tracked_subscription_id"] == sub_id
    # The same numeric id from another provider is not considered tracked.
    assert client.get("/api/series/400", params={"source": "tmdb"}).status_code == 404


def test_kinopoisk_series_releases(client, fake_providers):
    enable_kinopoisk(client)
    fake_providers.releases = [
        make_release(1, "Мажор [S02] (2026) WEB-DL 1080p"),
        make_release(2, "Мажор [S02] (2026) WEBRip 1080p"),
        make_release(3, "Форс-мажор [S01] (2017) WEB-DL 1080p"),
    ]
    r = client.get("/api/series/400/releases", params={"source": "kinopoisk"})
    assert r.status_code == 200
    data = r.json()
    assert data["series"] == {
        "source": "kinopoisk",
        "source_id": 400,
        "kinopoisk_id": 400,
        "title": "Мажор",
    }
    assert [item["id"] for item in data["results"]] == ["rutor:1", "rutor:2"]
    assert data["providers"]["rutor"]["count"] == 2


# ---------------------------------------------------------------------------
# Subscriptions & monitoring
# ---------------------------------------------------------------------------


def test_kinopoisk_auto_subscription_and_duplicate(client, fake_providers, fake_qbit, fake_kinopoisk):
    enable_kinopoisk(client)
    fake_providers.releases = [
        make_release(1, "Мажор [S02] (2026) WEB-DL 1080p", seeders=20),
        make_release(2, "Мажор [S02] (2026) WEBRip 1080p", seeders=10),
        make_release(3, "Мажор [S01] (2014) WEB-DL 1080p", seeders=50),
    ]

    # metadata_source is inferred from kinopoisk_id alone.
    r = subscribe(client, title="Мажор", kinopoisk_id=400)
    assert r.status_code == 201
    body = r.json()
    assert body["created"] is True
    sub = body["subscription"]
    assert sub["id"] > 0
    assert sub["title"] == "Мажор"
    assert sub["metadata_source"] == "kinopoisk"
    assert sub["kinopoisk_id"] == 400
    assert sub["tmdb_id"] is None
    assert sub["seasons"] == [2]
    assert sub["covered"] == {"2": [[1, 4]]}
    assert sub["covered_episodes"] == 4
    assert sub["poster_path"] == "https://avatars.mds.yandex.net/kp-poster.jpg"
    assert sub["genres"] == ["Детектив", "Комедия"]
    assert sub["next_episode"]["season_number"] == 1
    assert sub["next_episode"]["episode_number"] == 11
    assert body["check"]["status"] == "ok"
    assert [g["title"] for g in body["check"]["grabbed"]] == ["Мажор [S02] (2026) WEB-DL 1080p"]
    assert len(fake_qbit.add_calls) == 1
    assert fake_providers.calls[-1] == ["Мажор"]

    # Same provider + id is a duplicate.
    r = subscribe(client, title="Мажор", kinopoisk_id=400)
    assert r.status_code == 409
    assert "уже отслеживается" in r.json()["detail"]

    # Same title without an id is matched by title to the kinopoisk subscription.
    r = subscribe(client, title="Мажор", release=release_payload(make_release(4, "Мажор [S02E05] (2026) WEB-DL 1080p")))
    assert r.status_code == 200
    assert r.json()["subscription"]["id"] == sub["id"]
    assert r.json()["created"] is False

    # A TMDB subscription for the same title is a separate entity.
    r = subscribe(client, title="Мажор", tmdb_id=200, release=release_payload(make_release(5, "Мажор [S01] (2014) WEB-DL 1080p")))
    assert r.status_code == 201
    tmdb_sub = r.json()["subscription"]
    assert tmdb_sub["id"] != sub["id"]
    assert tmdb_sub["metadata_source"] == "tmdb"
    assert tmdb_sub["tmdb_id"] == 200
    assert tmdb_sub["kinopoisk_id"] is None

    subs = client.get("/api/subscriptions").json()["items"]
    assert {(s["metadata_source"], s["tmdb_id"], s["kinopoisk_id"]) for s in subs} == {
        ("kinopoisk", None, 400),
        ("tmdb", 200, None),
    }


def test_kinopoisk_manual_release_and_monitor_refresh(client, fake_providers, fake_qbit, fake_kinopoisk):
    enable_kinopoisk(client)
    release = make_release(10, "Мажор [S02E01-04] (2026) WEB-DL 1080p", seeders=12)
    r = subscribe(client, title="Мажор", kinopoisk_id=400, release=release_payload(release))
    assert r.status_code == 201
    sub = r.json()["subscription"]
    assert sub["metadata_source"] == "kinopoisk"
    assert sub["seasons"] == [2]
    assert sub["covered"] == {"2": [[1, 4]]}

    # Manual check refreshes air dates via Kinopoisk and finds new episodes.
    fake_kinopoisk.air_episode(400, 2, 5)
    fake_providers.releases.append(make_release(11, "Мажор [S02E05] (2026) WEB-DL 1080p", seeders=9))
    r = client.post(f"/api/subscriptions/{sub['id']}/check")
    assert r.status_code == 200
    data = r.json()
    assert data["check"]["status"] == "ok"
    assert [g["title"] for g in data["check"]["grabbed"]] == ["Мажор [S02E05] (2026) WEB-DL 1080p"]
    assert data["subscription"]["covered"] == {"2": [[1, 5]]}
    assert data["subscription"]["covered_episodes"] == 5
    assert data["subscription"]["next_episode"]["season_number"] == 1
    assert data["subscription"]["next_episode"]["episode_number"] == 11
    assert len(fake_qbit.add_calls) == 2


def test_kinopoisk_preferred_but_missing_key_blocks_subscription(client):
    client.put("/api/settings", json={"clear_fields": ["tmdb_api_key"], "metadata_provider": "kinopoisk"})
    r = subscribe(client, title="Мажор", kinopoisk_id=400)
    assert r.status_code == 400
    assert "Кинопоиск" in r.json()["detail"]
    # Catalog default falls back to... nothing configured → reports kinopoisk error.
    r = client.get("/api/series/search")
    assert r.status_code == 503
    assert "Кинопоиск" in r.json()["detail"]


def test_kinopoisk_subscription_uses_explicit_source(client):
    enable_kinopoisk(client, provider="tmdb")
    r = subscribe(client, title="Мажор", kinopoisk_id=400, metadata_source="kinopoisk", seasons=[1], quality="720p")
    assert r.status_code == 201
    sub = r.json()["subscription"]
    assert sub["metadata_source"] == "kinopoisk"
    assert sub["seasons"] == [1]
    assert sub["quality"] == "720p"
    # Source set to kinopoisk without a kinopoisk id falls back to tmdb when tmdb_id is given.
    r = subscribe(client, title="Мажор", tmdb_id=200, metadata_source="kinopoisk", seasons=[1], release=release_payload(make_release(12, "Мажор [S01] (2014) WEB-DL 1080p")))
    assert r.status_code == 201
    sub = r.json()["subscription"]
    assert sub["metadata_source"] == "tmdb"
    assert sub["tmdb_id"] == 200

def test_kinopoisk_undated_next_episode_in_subscription_and_stats(client, fake_kinopoisk):
    enable_kinopoisk(client)
    data = build_kp_series(5401330, "Праздники", seasons=((30, 2), (3, 4)))
    season2 = data["seasons"][1]
    for episode in season2["episodes"][1:]:
        episode["air_date"] = None
    dates = [episode["air_date"] for episode in season2["episodes"]]
    data["metadata"]["season_episode_airdates"]["2"] = dates
    data["next_episode_to_air"] = None
    data["last_episode_to_air"] = {
        "season_number": 2,
        "episode_number": 1,
        "name": "Серия 1",
        "air_date": season2["episodes"][0]["air_date"],
        "overview": "",
    }
    fake_kinopoisk.series[5401330] = data

    r = subscribe(client, title="Праздники", kinopoisk_id=5401330)
    assert r.status_code == 201
    sub = r.json()["subscription"]
    assert sub["metadata"]["next_episode_to_air"] is None
    assert sub["next_episode"] == {
        "season_number": 2,
        "episode_number": 2,
        "name": "Серия 2",
        "air_date": None,
        "overview": "",
    }

    stats = client.get("/api/stats").json()
    assert len(stats["upcoming"]) == 1
    upcoming = stats["upcoming"][0]
    assert upcoming["subscription_id"] == sub["id"]
    assert upcoming["title"] == "Праздники"
    assert upcoming["season_number"] == 2
    assert upcoming["episode_number"] == 2
    assert upcoming["air_date"] is None


def test_monitor_keeps_known_future_air_date_when_refresh_is_undated(client, fake_kinopoisk):
    enable_kinopoisk(client)
    data = build_kp_series(5401330, "Праздники", seasons=((3, 4),))
    fake_kinopoisk.series[5401330] = data
    future = data["next_episode_to_air"]["air_date"]
    assert future

    r = subscribe(client, title="Праздники", kinopoisk_id=5401330)
    assert r.status_code == 201
    sub_id = r.json()["subscription"]["id"]
    assert r.json()["subscription"]["next_episode"]["air_date"] == future

    # Provider refresh temporarily returns the same episode without a date.
    data["next_episode_to_air"] = {
        "season_number": 1,
        "episode_number": 2,
        "name": "Серия 2",
        "air_date": None,
        "overview": "",
    }
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    sub = r.json()["subscription"]
    assert sub["metadata"]["next_episode_to_air"]["air_date"] == future
    assert sub["next_episode"]["air_date"] == future

    # A completely empty refresh also keeps the known date.
    data["next_episode_to_air"] = None
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    sub = r.json()["subscription"]
    assert sub["metadata"]["next_episode_to_air"]["air_date"] == future
    assert sub["next_episode"]["air_date"] == future


def test_monitor_metadata_merge_preserves_dates_and_episode_details(
    client, fake_kinopoisk, monkeypatch
):
    enable_kinopoisk(client)
    data = build_kp_series(5401330, "Праздники", seasons=((4, 4),))
    fake_kinopoisk.series[5401330] = data
    episode = data["seasons"][0]["episodes"][-1]
    next_episode = data["seasons"][0]["episodes"][1]
    future = episode["air_date"]
    next_date = next_episode["air_date"]
    assert future and next_date
    original_last = data["last_episode_to_air"]

    r = subscribe(client, title="Праздники", kinopoisk_id=5401330)
    assert r.status_code == 201
    sub_id = r.json()["subscription"]["id"]
    seasons = r.json()["subscription"]["metadata"]["seasons"]
    assert seasons[0]["episodes"][-1]["air_date"] == future

    # A partial provider response must not erase known dates or episode metadata.
    def partial_refresh(kp_id: int, **_kwargs):
        return {
            "next_episode_to_air": {
                "season_number": 1,
                "episode_number": 2,
                "name": "Серия 2",
                "air_date": None,
                "overview": "",
            },
            "last_episode_to_air": original_last,
            "status": "completed",
            "status_label": "Завершён",
            "season_episode_counts": {"1": 0},
            "season_episode_airdates": {
                "1": [None, None, None, None],
            },
            "seasons": [
                {
                    "season_number": 1,
                    "name": "Сезон 1",
                    "episode_count": 0,
                    "overview": "",
                    "poster_path": None,
                    "episodes": [
                        {
                            "episode_number": number,
                            "name": "",
                            "air_date": None,
                            "overview": "",
                        }
                        for number in range(1, 5)
                    ],
                }
            ],
        }

    monkeypatch.setattr(fake_kinopoisk, "refresh_sync", partial_refresh)
    r = client.post(f"/api/subscriptions/{sub_id}/check")
    assert r.status_code == 200
    sub = r.json()["subscription"]
    airdates = sub["metadata"]["season_episode_airdates"]["1"]
    assert airdates[-1] == future
    assert sub["metadata"]["season_episode_counts"]["1"] == 4
    episodes = sub["metadata"]["seasons"][0]["episodes"]
    assert episodes[-1]["air_date"] == future
    assert episodes[0]["name"] == "Серия 1"
    assert sub["next_episode"]["episode_number"] == 2
    assert sub["next_episode"]["air_date"] == next_date


# ---------------------------------------------------------------------------
# Kinopoisk API Unofficial settings
# ---------------------------------------------------------------------------


def test_kinopoisk_api_variant_setting_and_test_override(client, fake_kinopoisk):
    values = client.get("/api/settings").json()["values"]
    assert values["kinopoisk_api"] == "poiskkino"

    r = client.put(
        "/api/settings",
        json={
            "kinopoisk_api": "kinopoiskapiunofficial",
            "kinopoisk_base_url": "https://kinopoiskapiunofficial.tech",
            "kinopoisk_api_key": "unofficial-key",
        },
    )
    assert r.status_code == 200
    values = r.json()["values"]
    assert values["kinopoisk_api"] == "kinopoiskapiunofficial"
    assert values["kinopoisk_base_url"] == "https://kinopoiskapiunofficial.tech"
    assert values["kinopoisk_api_key_set"] is True

    for patch in (
        {"kinopoisk_api": "unknown"},
        {"kinopoisk_base_url": "ftp://kinopoiskapiunofficial.tech"},
    ):
        r = client.put("/api/settings", json=patch)
        assert r.status_code == 422

    # Unsave-test overrides may switch the API variant without saving it.
    before_calls = fake_kinopoisk.test_calls
    r = client.post(
        "/api/settings/test",
        json={
            "service": "kinopoisk",
            "overrides": {
                "kinopoisk_api_key": "tmp-key",
                "kinopoisk_base_url": "https://kinopoiskapiunofficial.tech",
                "kinopoisk_api": "kinopoiskapiunofficial",
            },
        },
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert fake_kinopoisk.test_calls == before_calls + 1

    r = client.post(
        "/api/settings/test",
        json={"service": "kinopoisk", "overrides": {"kinopoisk_api": "bad"}},
    )
    assert r.status_code == 422
