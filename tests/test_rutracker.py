from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote_to_bytes

import httpx
import pytest

from app import providers as providers_module
from app.config import DEFAULT_SETTINGS
from app.providers import (
    ProviderError,
    ProviderManager,
    Release,
    RuTrackerProvider,
    parse_rutracker_search_html,
    parse_rutracker_topic_magnet,
    release_from_public,
    rutracker_category_ids,
)

HASH = "c" * 40

LOGIN_OK_HTML = '<html><body><a id="logged-in-username">Тест</a></body></html>'

SEARCH_HTML = """
<html><body>
<a id="logged-in-username">Тест</a>
<table id="tor-tbl">
  <tr>
    <td>1</td>
    <td class="t-title-col"><div class="t-title"><a class="tLink" data-topic_id="555"
      href="viewtopic.php?t=555">Мажор [S05] (2026) WEB-DL 1080p</a></div></td>
    <td>a</td><td>b</td>
    <td class="tor-size" data-ts_text="1610612736"><a class="tr-dl" href="dl.php?t=555">1.50 GB</a></td>
    <td>c</td>
    <td><b class="seedmed">12</b></td>
    <td class="leechmed">3</td>
    <td>5</td>
    <td data-ts_text="1767254400">02 Янв 26</td>
  </tr>
  <tr>
    <td>1</td>
    <td class="t-title-col"><div class="t-title"><a class="tLink"
      href="viewtopic.php?t=777">Химкинские ведьмы [S01] (2026) WEBRip 720p</a></div></td>
    <td>a</td><td>b</td>
    <td class="tor-size" data-ts_text="268435456"><a class="tr-dl" href="dl.php?t=777">256 MB</a></td>
    <td>c</td>
    <td><b class="seedmed">4</b></td>
    <td class="leechmed">1</td>
    <td>2</td>
    <td data-ts_text="1767254400">02 Янв 26</td>
  </tr>
  <tr>
    <td>1</td>
    <td class="t-title-col"><div class="t-title"><a class="tLink" data-topic_id="999"
      href="viewtopic.php?t=999">Модерируемая раздача без ссылки</a></div></td>
    <td>a</td><td>b</td>
    <td class="tor-size">1 GB</td>
    <td>c</td><td><b class="seedmed">0</b></td><td class="leechmed">0</td><td>0</td>
    <td data-ts_text="1767254400">02 Янв 26</td>
  </tr>
</table>
</body></html>
"""

SEARCH_HTML_MAGNET = f"""
<html><body><table id="tor-tbl"><tr>
  <td>1</td>
  <td class="t-title-col"><div class="t-title"><a class="tLink" data-topic_id="888"
    href="viewtopic.php?t=888">Мажор [S05] (2026) WEB-DL 1080p</a></div></td>
  <td>a</td><td>b</td>
  <td class="tor-size" data-ts_text="1073741824"><a
    href="magnet:?xt=urn:btih:{HASH}&amp;dn=rutracker.org">M</a></td>
  <td>c</td><td><b class="seedmed">7</b></td><td class="leechmed">2</td><td>1</td>
  <td data-ts_text="1767254400">02 Янв 26</td>
</tr></table></body></html>
"""

TOPIC_HTML = f"""
<html><body>
<table class="attach">
  <tr><td><a class="magnet-link"
    href="magnet:?xt=urn:btih:{HASH}&amp;dn=rutracker.org&amp;tr=udp%3A%2F%2Ftr.test%3A80">Magnet</a></td></tr>
</table>
</body></html>
"""


@pytest.fixture(autouse=True)
def _reset_mirror_cache():
    providers_module._RUTRACKER_GOOD_MIRRORS.clear()
    providers_module._RUTOR_GOOD_MIRRORS.clear()
    yield
    providers_module._RUTRACKER_GOOD_MIRRORS.clear()
    providers_module._RUTOR_GOOD_MIRRORS.clear()


class _Settings:
    def __init__(self, **values):
        self.values = dict(DEFAULT_SETTINGS)
        # Focus these tests on RuTracker/Rutor/Prowlarr aggregation.
        self.values.update(
            megapeer_enabled=False,
            torrentgalaxy_enabled=False,
            piratebay_enabled=False,
        )
        self.values.update(values)

    def effective(self):
        return dict(self.values)


def test_rutracker_category_ids():
    assert rutracker_category_ids("series", "russian")[0] == 9
    assert 189 in rutracker_category_ids("series", "foreign")
    assert 22 in rutracker_category_ids("movie", "russian")
    assert 7 in rutracker_category_ids("movie", "foreign")
    all_media = rutracker_category_ids(None, None)
    assert {22, 7, 9, 189}.issubset(set(all_media))
    assert 4 in rutracker_category_ids("movie", None, animation=True)
    animation_series = rutracker_category_ids("series", None, animation=True)
    assert 921 in animation_series and 33 in animation_series
    assert 22 not in animation_series
    animation_all = rutracker_category_ids(None, None, animation=True)
    assert {4, 921, 33}.issubset(set(animation_all))


def test_parse_rutracker_search_html():
    releases = parse_rutracker_search_html(SEARCH_HTML, "https://rutracker.org")
    by_id = {r.id: r for r in releases}
    assert set(by_id) == {"rutracker:555", "rutracker:777"}
    major = by_id["rutracker:555"]
    assert major.source == "rutracker"
    assert major.source_label == "RuTracker"
    assert major.title == "Мажор [S05] (2026) WEB-DL 1080p"
    assert major.url == "https://rutracker.org/forum/viewtopic.php?t=555"
    assert major.magnet is None and major.download_url is None
    assert major.size_bytes == 1610612736
    assert major.seeders == 12 and major.leechers == 3
    assert major.quality == "1080p"
    assert major.published_at == datetime.fromtimestamp(1767254400, tz=timezone.utc).isoformat(
        timespec="seconds"
    )
    witches = by_id["rutracker:777"]
    assert witches.url == "https://rutracker.org/forum/viewtopic.php?t=777"
    assert witches.seeders == 4
    assert witches.quality == "720p"

    inline = parse_rutracker_search_html(SEARCH_HTML_MAGNET, "https://rutracker.net/")
    assert len(inline) == 1
    assert inline[0].magnet and f"urn:btih:{HASH}" in inline[0].magnet
    assert "dn=" in inline[0].magnet
    assert inline[0].info_hash == HASH
    assert inline[0].url == "https://rutracker.net/forum/viewtopic.php?t=888"


def test_parse_rutracker_topic_magnet():
    magnet = parse_rutracker_topic_magnet(TOPIC_HTML)
    assert magnet and magnet.startswith("magnet:?xt=urn:btih:" + HASH)
    assert "&amp;" not in magnet
    assert parse_rutracker_topic_magnet("<html><body>нет ссылки</body></html>") is None


def test_release_from_public_allows_only_rutracker_topic_pages():
    release = release_from_public(
        {
            "id": "rutracker:555",
            "source": "rutracker",
            "title": "Мажор [S05] (2026) WEB-DL 1080p",
            "url": "https://rutracker.org/forum/viewtopic.php?t=555",
        }
    )
    assert release.url == "https://rutracker.org/forum/viewtopic.php?t=555"
    assert release.magnet is None and release.fetch_url is None

    with pytest.raises(ValueError):
        release_from_public(
            {
                "source": "rutracker",
                "title": "Мажор",
                "url": "https://rutracker.org/forum/index.php",
            }
        )
    with pytest.raises(ValueError):
        release_from_public(
            {
                "source": "rutor",
                "title": "Мажор",
                "url": "https://rutracker.org/forum/viewtopic.php?t=555",
            }
        )


@pytest.mark.asyncio
async def test_rutracker_login_and_search_with_credentials():
    seen = {"login": 0, "tracker": 0, "body": None, "cookie": None, "query": None}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/forum/login.php":
            seen["login"] += 1
            assert request.method == "POST"
            body = parse_qs(request.content.decode("ascii"), encoding="cp1251")
            seen["body"] = body
            return httpx.Response(
                200,
                text=LOGIN_OK_HTML,
                headers=[("set-cookie", "bb_session=abc123; Path=/; HttpOnly")],
            )
        if request.url.path == "/forum/tracker.php":
            seen["tracker"] += 1
            seen["cookie"] = request.headers.get("cookie")
            seen["query"] = request.url.query
            return httpx.Response(
                200,
                content=SEARCH_HTML.encode("cp1251"),
                headers={"content-type": "text/html; charset=windows-1251"},
            )
        raise AssertionError(f"unexpected URL: {request.url}")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider(
            "https://rutracker.org",
            username="Тест",
            password="пароль",
        )
        releases = await provider.search(
            "Мажор", client=client, media_type="series", category="russian"
        )

    assert seen["login"] == 1 and seen["tracker"] == 1
    assert seen["body"]["login_username"] == ["Тест"]
    assert seen["body"]["login_password"] == ["пароль"]
    assert seen["body"]["login"] == ["Login"]
    assert seen["cookie"] == "bb_session=abc123"
    query = seen["query"].decode("ascii")
    assert unquote_to_bytes(query.split("&")[0].split("=", 1)[1]).decode("cp1251") == "Мажор"
    assert "f=9" in query
    assert [r.id for r in releases] == ["rutracker:555", "rutracker:777"]


@pytest.mark.asyncio
async def test_rutracker_uses_cookie_without_login():
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("cookie")))
        assert request.method == "GET"
        return httpx.Response(200, text=SEARCH_HTML)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider(
            "https://rutracker.org",
            cookie="bb_session=xyz; cf_clearance=cf",
        )
        releases = await provider.search("Мажор", client=client)

    assert len(releases) == 2
    assert seen == [("rutracker.org", "bb_session=xyz; cf_clearance=cf")]


@pytest.mark.asyncio
async def test_rutracker_cookie_control_characters_are_stripped():
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, text=SEARCH_HTML)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider(
            "https://rutracker.org", cookie="bb_session=xyz\r\nX-Evil: 1\x00"
        )
        await provider.search("Мажор", client=client)
    assert seen == ["bb_session=xyzX-Evil: 1"]


@pytest.mark.asyncio
async def test_rutracker_login_rejected_shows_site_message():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/forum/login.php"
        return httpx.Response(
            200,
            text=(
                '<html><body><h4 class="warnColor1 tCenter mrg_16">Неверный логин или пароль</h4>'
                '<input name="login_username"></body></html>'
            ),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider(
            "https://rutracker.org", username="user", password="bad"
        )
        with pytest.raises(ProviderError) as excinfo:
            await provider.search("Мажор", client=client)
    assert "отклонил вход" in str(excinfo.value)
    assert "Неверный логин или пароль" in str(excinfo.value)


@pytest.mark.asyncio
async def test_rutracker_stale_cookie_requires_valid_session():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text='<html><body><form><input name="login_username"></form></body></html>',
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider(
            "https://rutracker.org", cookie="bb_session=stale"
        )
        with pytest.raises(ProviderError) as excinfo:
            await provider.search("Мажор", client=client)
    assert "Cookie" in str(excinfo.value)


@pytest.mark.asyncio
async def test_rutracker_cloudflare_error_is_clear():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"cf-mitigated": "challenge"},
            text="<html><body>Just a moment...</body></html>",
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider(
            "https://rutracker.org", cookie="bb_session=xyz"
        )
        with pytest.raises(ProviderError) as excinfo:
            await provider.search("Мажор", client=client)
    message = str(excinfo.value)
    assert "Cloudflare" in message
    assert "Cookie" in message and "Prowlarr" in message


@pytest.mark.asyncio
async def test_rutracker_falls_back_to_mirror_and_remembers_it():
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "one.test":
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment...")
        return httpx.Response(200, text=SEARCH_HTML)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider(
            "https://one.test",
            "https://one.test, https://two.test",
            cookie="bb_session=xyz",
        )
        releases = await provider.search("Мажор", client=client)
        assert len(releases) == 2
        assert provider.active_base_url == "https://two.test"
        assert hosts == ["one.test", "two.test"]
        assert releases[0].url.startswith("https://two.test/forum/")

        hosts.clear()
        second = await provider.search("Мажор", client=client)
        assert len(second) == 2
        assert hosts == ["two.test"]


@pytest.mark.asyncio
async def test_rutracker_all_mirrors_failure_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "one.test":
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment...")
        return httpx.Response(502, text="bad gateway")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider(
            "https://one.test",
            "https://one.test, https://two.test",
            cookie="bb_session=xyz",
        )
        with pytest.raises(ProviderError) as excinfo:
            await provider.search("Мажор", client=client)
    message = str(excinfo.value)
    assert "ни на одном зеркале" in message
    assert "one.test" in message and "two.test" in message


@pytest.mark.asyncio
async def test_rutracker_resolve_magnet_ignores_untrusted_host_and_rewrites_dn():
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        assert request.url.path == "/forum/viewtopic.php"
        assert request.url.params.get("t") == "555"
        return httpx.Response(200, text=TOPIC_HTML)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        provider = RuTrackerProvider("https://rutracker.org", cookie="bb_session=xyz")
        magnet = await provider.resolve_magnet(
            "https://evil.internal/forum/viewtopic.php?t=555",
            title="Мажор [S05] (2026) WEB-DL 1080p",
            client=client,
        )
    assert hosts == ["rutracker.org"]
    assert magnet.startswith(f"magnet:?xt=urn:btih:{HASH}")
    assert "dn=%D0%9C%D0%B0%D0%B6%D0%BE%D1%80" in magnet
    assert "tr=udp" in magnet


@pytest.mark.asyncio
async def test_rutracker_resolve_magnet_requires_settings_and_topic():
    provider = RuTrackerProvider("https://rutracker.org")
    with pytest.raises(ProviderError):
        await provider.resolve_magnet("https://rutracker.org/forum/viewtopic.php?t=555")
    provider = RuTrackerProvider("https://rutracker.org", cookie="bb_session=xyz")
    with pytest.raises(ProviderError):
        await provider.resolve_magnet("https://rutracker.org/forum/index.php")


@pytest.mark.asyncio
async def test_provider_manager_includes_and_configures_rutracker(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple] = []

    async def fake_rutracker_search(self, query, client=None, **kwargs):
        del client
        calls.append(
            (
                query,
                kwargs,
                self.base_url,
                list(self.mirrors),
                self.username,
                self.password,
                self.override_cookie,
            )
        )
        return [
            Release(
                id="rutracker:555",
                source="rutracker",
                source_label="RuTracker",
                title="Мажор [S05] (2026) WEB-DL 1080p",
                url="https://rt.test/forum/viewtopic.php?t=555",
                seeders=10,
            )
        ]

    monkeypatch.setattr(RuTrackerProvider, "search", fake_rutracker_search)
    manager = ProviderManager(
        _Settings(
            rutracker_base_url="https://rt.test/",
            rutracker_mirrors="https://rt.test\nhttps://rt2.test/",
            rutracker_username="user",
            rutracker_password="secret",
        )
    )
    outcome = await manager.search(
        "Мажор", media_type="series", category="russian", animation=True
    )
    assert [r.id for r in outcome.releases] == ["rutracker:555"]
    assert outcome.providers["rutracker"]["ok"] is True
    assert outcome.providers["rutracker"]["count"] == 1
    assert calls == [
        (
            "Мажор",
            {"media_type": "series", "category": "russian", "animation": True},
            "https://rt.test",
            ["https://rt2.test"],
            "user",
            "secret",
            "",
        )
    ]


@pytest.mark.asyncio
async def test_provider_manager_skips_unconfigured_rutracker(monkeypatch: pytest.MonkeyPatch):
    async def fake_rutor(self, query, client=None, **kwargs):
        del self, query, client, kwargs
        return []

    monkeypatch.setattr("app.providers.RutorProvider.search", fake_rutor)
    manager = ProviderManager(_Settings(rutracker_username="user", rutracker_password=""))
    outcome = await manager.search("Мажор")
    assert "rutracker" not in outcome.providers
    empty = await manager.search(["  "])
    assert empty.providers == {"rutor": {"configured": True, "ok": True, "count": 0}}

    configured = ProviderManager(
        _Settings(rutracker_cookie="bb_session=xyz", prowlarr_url="http://p.test", prowlarr_api_key="k")
    )
    statuses = (await configured.search(["  "])).providers
    assert set(statuses) == {"rutor", "prowlarr", "rutracker"}
    assert statuses["rutracker"]["configured"] is True


@pytest.mark.asyncio
async def test_provider_manager_resolves_rutracker_magnet(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple] = []

    async def fake_resolve(self, topic_url, *, title=None, client=None):
        calls.append((topic_url, title, self.base_url, self.override_cookie))
        return "magnet:?xt=urn:btih:" + HASH

    monkeypatch.setattr(RuTrackerProvider, "resolve_magnet", fake_resolve)
    release = Release(
        id="rutracker:555",
        source="rutracker",
        source_label="RuTracker",
        title="Мажор [S05] 1080p",
        url="https://rt.test/forum/viewtopic.php?t=555",
    )
    manager = ProviderManager(
        _Settings(rutracker_base_url="https://rt.test", rutracker_cookie="bb_session=xyz")
    )
    magnet = await manager.resolve_magnet(release)
    assert magnet == "magnet:?xt=urn:btih:" + HASH
    assert calls == [
        ("https://rt.test/forum/viewtopic.php?t=555", "Мажор [S05] 1080p", "https://rt.test", "bb_session=xyz")
    ]

    with pytest.raises(ProviderError):
        await ProviderManager(_Settings()).resolve_magnet(release)
    other = Release(
        id="rutor:1", source="rutor", source_label="Rutor", title="Мажор", magnet="magnet:?xt=urn:btih:" + HASH
    )
    with pytest.raises(ProviderError):
        await manager.resolve_magnet(other)


# ---------------------------------------------------------------------------
# API / settings / download integration
# ---------------------------------------------------------------------------


def test_rutracker_settings_secrets_status_and_validation(client, app):
    values = client.get("/api/settings").json()["values"]
    assert values["rutracker_base_url"] == "https://rutracker.org"
    assert values["rutracker_mirrors"] == "https://rutracker.org, https://rutracker.net"
    assert values["rutracker_username"] == ""
    assert "rutracker_password" not in values and "rutracker_cookie" not in values
    assert values["rutracker_password_set"] is False
    assert values["rutracker_cookie_set"] is False

    status = client.get("/api/status").json()
    assert status["rutracker"] == {
        "configured": False,
        "base_url": "https://rutracker.org",
        "mirrors": ["https://rutracker.org", "https://rutracker.net"],
    }

    r = client.put(
        "/api/settings",
        json={
            "rutracker_base_url": "https://rt.local/",
            "rutracker_mirrors": "https://rt.local/, https://rt2.local\nhttps://rt.local",
            "rutracker_username": " user ",
            "rutracker_password": "pw",
            "rutracker_cookie": "bb_session=1; cf_clearance=2",
        },
    )
    assert r.status_code == 200
    values = r.json()["values"]
    assert values["rutracker_base_url"] == "https://rt.local"
    assert values["rutracker_mirrors"] == "https://rt.local, https://rt2.local"
    assert values["rutracker_username"] == "user"
    assert values["rutracker_password_set"] is True
    assert values["rutracker_cookie_set"] is True
    assert "rutracker_password" not in values and "rutracker_cookie" not in values
    eff = app.state.settings.effective()
    assert eff["rutracker_password"] == "pw"
    assert eff["rutracker_cookie"] == "bb_session=1; cf_clearance=2"
    assert client.get("/api/status").json()["rutracker"]["configured"] is True

    r = client.put(
        "/api/settings",
        json={"clear_fields": ["rutracker_password", "rutracker_cookie"]},
    )
    values = r.json()["values"]
    assert values["rutracker_password_set"] is False
    assert values["rutracker_cookie_set"] is False
    assert client.get("/api/status").json()["rutracker"]["configured"] is False

    for patch in (
        {"rutracker_base_url": ""},
        {"rutracker_base_url": "ftp://rutracker.org"},
        {"rutracker_mirrors": "https://rutracker.org, javascript:alert(1)"},
        {"rutracker_mirrors": "https://rutracker.org/path?x=1"},
    ):
        r = client.put("/api/settings", json=patch)
        assert r.status_code == 422, patch


def test_rutracker_connection_test_endpoint(client, monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple] = []

    async def fake_search(self, query, client=None, **kwargs):
        del client, kwargs
        calls.append(
            (self.base_url, list(self.mirrors), self.username, self.password, self.override_cookie, query)
        )
        return []

    monkeypatch.setattr(RuTrackerProvider, "search", fake_search)

    r = client.post("/api/settings/test", json={"service": "rutracker"})
    assert r.json() == {"ok": False, "message": "Укажите логин и пароль или Cookie RuTracker"}

    r = client.post(
        "/api/settings/test",
        json={
            "service": "rutracker",
            "overrides": {
                "rutracker_base_url": "https://rt.test",
                "rutracker_mirrors": "https://rt.test, https://rt2.test",
                "rutracker_username": "user",
                "rutracker_password": "pw",
            },
        },
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert "RuTracker" in r.json()["message"]
    assert calls[-1] == (
        "https://rt.test",
        ["https://rt2.test"],
        "user",
        "pw",
        "",
        "Мажор",
    )

    r = client.post(
        "/api/settings/test",
        json={"service": "rutracker", "overrides": {"rutracker_cookie": "bb_session=xyz"}},
    )
    assert r.json()["ok"] is True
    assert calls[-1][4] == "bb_session=xyz"

    r = client.post(
        "/api/settings/test",
        json={"service": "rutracker", "overrides": {"rutracker_mirrors": "https://bad.test?x=1"}},
    )
    assert r.status_code == 422


def test_manual_grab_rutracker_resolves_magnet_on_server(client, fake_qbit):
    payload = {
        "id": "rutracker:555",
        "source": "rutracker",
        "source_label": "RuTracker",
        "title": "Мажор [S05E01] (2026) WEB-DL 1080p",
        "url": "https://rutracker.org/forum/viewtopic.php?t=555",
        "seeders": 10,
        "size_bytes": 1024**3,
    }
    r = client.post(
        "/api/subscriptions",
        json={"title": "Мажор", "release": payload},
    )
    assert r.status_code == 201, r.text
    subscription = r.json()["subscription"]
    download = subscription["downloads"][0]
    assert download["source"] == "rutracker"
    assert download["source_label"] == "RuTracker"
    assert download["url"] == "https://rutracker.org/forum/viewtopic.php?t=555"
    expected_hash = hashlib.sha1(b"rutracker-555").hexdigest()
    assert download["info_hash"] == expected_hash
    add_url = fake_qbit.add_calls[-1]["url"]
    assert add_url.startswith(f"magnet:?xt=urn:btih:{expected_hash}")
    assert add_url.count("dn=") == 1
    assert "%D0%9C%D0%B0%D0%B6%D0%BE%D1%80" in add_url


def test_manual_grab_rutracker_resolution_failure_returns_502(
    client, monkeypatch: pytest.MonkeyPatch
):
    async def fake_resolve(self, release, *, timeout=None):
        del self, release, timeout
        raise ProviderError("RuTracker закрыт Cloudflare-проверкой")

    monkeypatch.setattr(ProviderManager, "resolve_magnet", fake_resolve)
    payload = {
        "id": "rutracker:556",
        "source": "rutracker",
        "source_label": "RuTracker",
        "title": "Мажор [S05E02] (2026) WEB-DL 1080p",
        "url": "https://rutracker.org/forum/viewtopic.php?t=556",
        "seeders": 10,
    }
    r = client.post(
        "/api/subscriptions",
        json={"title": "Мажор", "release": payload},
    )
    assert r.status_code == 502
    assert "RuTracker" in r.json()["detail"]
    assert "Cloudflare" in r.json()["detail"]
