from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from app.config import DEFAULT_SETTINGS, EnvConfig
from app.providers import (
    MegaPeerProvider,
    PirateBayProvider,
    ProviderError,
    ProviderManager,
    Release,
    RuTrackerProvider,
    RutorProvider,
    TorrentGalaxyProvider,
    megapeer_category_ids,
    parse_megapeer_html,
    parse_megapeer_topic_magnet,
    parse_piratebay_results,
    parse_torrentgalaxy_date,
    parse_torrentgalaxy_html,
    release_from_public,
)
import app.providers as providers_module
from app.settings import SettingsService

HASH_A = "a" * 40
HASH_B = "b" * 40


MEGAPEER_HTML = """
<html><body>
<table>
  <tr class="table_fon">
    <td>4 Июл 26</td>
    <td colspan="2">
      <a href="/download/199226"><img alt="D" src="/pic/d_small.gif"></a>
      <a class="url" href="/torrent/199226/major-1-5-sezoni">Мажор [1-5 сезоны] (2014-2026) WEB-DLRip от ExKinoRay</a>
    </td>
    <td align="right">42.45 GB</td>
    <td align="center">
      <img alt="S" src="/pic/seed.gif"> <font color="#008000">9</font>
      <img alt="L" src="/pic/leech.gif"> <font color="#8b0000">15</font>
    </td>
  </tr>
  <tr class="table_hl">
    <td>24 Окт 26</td>
    <td colspan="2">
      <a class="url" href="/torrent/215996/slug">Мажор [5 сезон] (2026) WEBRip 720p</a>
    </td>
    <td align="right">79.78 MB</td>
    <td align="center"><font color="#008000">3</font> <font color="#8b0000">0</font></td>
  </tr>
  <tr class="table_fon">
    <td>без ссылки</td>
    <td colspan="2">Мусорная строка</td>
  </tr>
</table>
</body></html>
"""


RESULT_HASH = "c" * 40


def _tgx_row(
    *,
    post: str,
    title: str,
    category: str = "Movies",
    magnet: str | None = None,
    size: str = "2.5&nbsp;GB",
    seeders: int = 50,
    leechers: int = 5,
    date: str = "10/12/26 13:20",
) -> str:
    link = (
        f"magnet:?xt=urn:btih:{RESULT_HASH}&amp;dn=Matrix&amp;tr=udp%3A%2F%2Ftr.test%3A80"
        if magnet is None
        else magnet
    )
    return f"""
    <div class="tgxtablerow">
      <div class="tgxtablecell"><a href="/get-posts/category:{category}/">{category}</a></div>
      <div class="tgxtablecell">Verified</div>
      <div class="tgxtablecell"></div>
      <div class="tgxtablecell"><a href="/post-detail/{post}/slug/" title="{title}"><b>{title}</b></a></div>
      <div class="tgxtablecell"><a href="{link}">Magnet</a></div>
      <div class="tgxtablecell">-</div>
      <div class="tgxtablecell">uploader</div>
      <div class="tgxtablecell"><span class="badge">{size}</span></div>
      <div class="tgxtablecell">0</div>
      <div class="tgxtablecell">10</div>
      <div class="tgxtablecell">[<font color="green"><b>{seeders}</b></font>/<font color="#ff0000"><b>{leechers}</b></font>]</div>
      <div class="tgxtablecell"><small class="added-date">{date}</small></div>
      <div class="tgxtablecell"><table><tr><td>duplicate</td></tr></table></div>
    </div>"""


TGX_HTML = (
    "<html><body>"
    + _tgx_row(post="abc123", title="Matrix (1999) 1080p BluRay")
    + _tgx_row(post="music1", title="Some Album 2026 MP3", category="Music")
    + "</body></html>"
)


@pytest.fixture(autouse=True)
def _reset_mirror_caches():
    caches = (
        providers_module._MEGAPEER_GOOD_MIRRORS,
        providers_module._TORRENTGALAXY_GOOD_MIRRORS,
        providers_module._PIRATEBAY_GOOD_MIRRORS,
    )
    for cache in caches:
        cache.clear()
    yield
    for cache in caches:
        cache.clear()


# ---------------------------------------------------------------------------
# MegaPeer
# ---------------------------------------------------------------------------


def test_megapeer_category_ids():
    assert megapeer_category_ids("series", "russian") == (5,)
    assert megapeer_category_ids("movie", "russian") == (79,)
    assert megapeer_category_ids("series", "foreign") == (6,)
    assert megapeer_category_ids("movie", "foreign") == (80,)
    assert megapeer_category_ids(None, "russian") == (5, 79)
    assert megapeer_category_ids(None, None) == (5, 6, 79, 80)
    assert megapeer_category_ids("series", "russian", animation=True) == (76,)


def test_parse_megapeer_html():
    releases = parse_megapeer_html(MEGAPEER_HTML, "https://megapeer.vip")
    by_id = {r.id: r for r in releases}
    assert set(by_id) == {"megapeer:199226", "megapeer:215996"}
    major = by_id["megapeer:199226"]
    assert major.source == "megapeer"
    assert major.source_label == "MegaPeer"
    assert major.title == "Мажор [1-5 сезоны] (2014-2026) WEB-DLRip от ExKinoRay"
    assert major.url == "https://megapeer.vip/torrent/199226/major-1-5-sezoni"
    assert major.download_url == "https://megapeer.vip/download/199226"
    assert major.magnet is None
    assert major.info_hash is None
    assert major.size_bytes == int(42.45 * 1024**3)
    assert major.seeders == 9 and major.leechers == 15
    assert major.published_at == "2026-07-04"
    assert major.quality == "unknown"

    second = by_id["megapeer:215996"]
    assert second.size_bytes == 83655393
    assert second.published_at == "2026-10-24"
    assert second.quality == "720p"


def test_parse_megapeer_topic_magnet():
    html = f'<a href="magnet:?xt=urn:btih:{HASH_A}&amp;dn=Major&amp;tr=udp%3A%2F%2Ftr.test%3A80">M</a>'
    magnet = parse_megapeer_topic_magnet(html)
    assert magnet == f"magnet:?xt=urn:btih:{HASH_A}&dn=Major&tr=udp%3A%2F%2Ftr.test%3A80"
    assert parse_megapeer_topic_magnet("<html>no magnet</html>") is None
    assert parse_megapeer_topic_magnet('<a href="magnet:bad">x</a>') is None


@pytest.mark.asyncio
async def test_megapeer_search_encodes_cp1251_and_returns_rows():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=MEGAPEER_HTML.encode("cp1251"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = MegaPeerProvider("https://mp.test", timeout=5.0)
        releases = await provider.search(
            "Мажор", client=client, media_type="series", category="russian"
        )
    assert [r.id for r in releases] == ["megapeer:199226", "megapeer:215996"]
    assert len(seen) == 1
    assert seen[0].startswith("https://mp.test/browse.php?cat=5&search=")
    assert "%CC%E0%E6%EE%F0" in seen[0]
    assert provider.active_base_url == "https://mp.test"


@pytest.mark.asyncio
async def test_megapeer_empty_category_redirect_is_not_followed():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            302,
            headers={"Location": "/browse.php?search=%CC%E0%E6%EE%F0"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = MegaPeerProvider("https://mp.test", timeout=5.0)
        releases = await provider.search(
            "Мажор", client=client, media_type="series", category="russian"
        )
    assert releases == []
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_megapeer_falls_back_to_mirror():
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        if request.url.host == "https://mp.test" or request.url.host == "mp.test":
            return httpx.Response(503, text="down")
        return httpx.Response(200, content=MEGAPEER_HTML.encode("cp1251"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = MegaPeerProvider(
            "https://mp.test", "https://mp2.test", timeout=5.0
        )
        releases = await provider.search(
            "Мажор", client=client, media_type="movie", category="russian"
        )
    assert len(releases) == 2
    assert requested_hosts == ["mp.test", "mp2.test"]
    assert provider.active_base_url == "https://mp2.test"


@pytest.mark.asyncio
async def test_megapeer_reports_rate_limit_and_cloudflare():
    def rate_limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(rate_limited)) as client:
        with pytest.raises(ProviderError, match="429"):
            await MegaPeerProvider("https://mp.test", timeout=5.0).search(
                "Мажор", client=client, media_type="series", category="russian"
            )

    def cloudflare(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Just a moment... challenge-platform")

    async with httpx.AsyncClient(transport=httpx.MockTransport(cloudflare)) as client:
        with pytest.raises(ProviderError, match="Cloudflare"):
            await MegaPeerProvider("https://mp.test", timeout=5.0).search(
                "Мажор", client=client, media_type="series", category="russian"
            )


@pytest.mark.asyncio
async def test_megapeer_resolve_magnet_uses_only_configured_host():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        html = f'<a href="magnet:?xt=urn:btih:{HASH_A}&amp;dn=old">M</a>'
        return httpx.Response(200, text=html)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = MegaPeerProvider("https://mp.test", timeout=5.0)
        magnet = await provider.resolve_magnet(
            "http://evil.test/torrent/123/slug", title="Мажор 1080p", client=client
        )
    assert magnet.startswith(f"magnet:?xt=urn:btih:{HASH_A}")
    assert "dn=%D0%9C%D0%B0%D0%B6%D0%BE%D1%80" in magnet
    assert seen == ["https://mp.test/torrent/123"]
    with pytest.raises(ProviderError):
        await provider.resolve_magnet("https://mp.test/post/123", client=client)


# ---------------------------------------------------------------------------
# TorrentGalaxy
# ---------------------------------------------------------------------------


def test_parse_torrentgalaxy_html_and_date():
    assert parse_torrentgalaxy_date("10/12/26 13:20") == "2026-12-10"
    assert parse_torrentgalaxy_date("01/02/2025") == "2025-02-01"
    assert parse_torrentgalaxy_date("invalid") is None

    releases = parse_torrentgalaxy_html(TGX_HTML, "https://torrentgalaxy.one")
    # Music rows are not video releases.
    assert [r.id for r in releases] == ["torrentgalaxy:abc123"]
    release = releases[0]
    assert release.source == "torrentgalaxy"
    assert release.source_label == "TorrentGalaxy"
    assert release.title == "Matrix (1999) 1080p BluRay"
    assert release.url == "https://torrentgalaxy.one/post-detail/abc123/slug/"
    assert release.magnet is not None
    assert "&amp;" not in release.magnet
    assert release.info_hash == RESULT_HASH
    assert release.size_bytes == int(2.5 * 1024**3)
    assert release.seeders == 50 and release.leechers == 5
    assert release.published_at == "2026-12-10"
    assert release.quality == "1080p"


def test_parse_torrentgalaxy_skips_rows_without_magnet():
    html = _tgx_row(post="nomagnet", title="No magnet", magnet="")
    # An empty href attribute is not a magnet link, so the row is skipped.
    releases = parse_torrentgalaxy_html(html, "https://torrentgalaxy.one")
    assert releases == []


@pytest.mark.asyncio
async def test_torrentgalaxy_search_uses_cookie_and_category_path():
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        return httpx.Response(200, text=TGX_HTML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TorrentGalaxyProvider("https://tgx.test", timeout=5.0)
        releases = await provider.search(
            "Matrix", client=client, media_type="series"
        )
    assert [r.id for r in releases] == ["torrentgalaxy:abc123"]
    assert seen == [
        ("https://tgx.test/get-posts/category:TV/?keywords=Matrix&page=1", "tgok=1")
    ]


@pytest.mark.asyncio
async def test_torrentgalaxy_detects_js_challenge_and_falls_back():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "tgx.test":
            return httpx.Response(200, text="<html><script>tgok challenge</script></html>")
        return httpx.Response(200, text=TGX_HTML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TorrentGalaxyProvider(
            "https://tgx.test", "https://tgx2.test", timeout=5.0
        )
        releases = await provider.search("Matrix", client=client, media_type="movie")
    assert len(releases) == 1
    assert provider.active_base_url == "https://tgx2.test"


@pytest.mark.asyncio
async def test_torrentgalaxy_reports_js_challenge_without_mirrors():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><script>tgok challenge</script></html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ProviderError, match="JS-проверку"):
            await TorrentGalaxyProvider("https://tgx.test", timeout=5.0).search(
                "Matrix", client=client, media_type="movie"
            )


# ---------------------------------------------------------------------------
# The Pirate Bay
# ---------------------------------------------------------------------------


def _apibay_item(**overrides):
    item = {
        "id": "101",
        "name": "Мажор / Mazhor [S01-02] (2014-2016) HDTVRip 720p",
        "info_hash": HASH_A,
        "leechers": "4",
        "seeders": "25",
        "size": str(2 * 1024**3),
        "num_files": "12",
        "username": "uploader",
        "added": "1700000000",
        "status": "VIP",
        "category": "205",
        "imdb": "tt0000001",
    }
    item.update(overrides)
    return item


def test_parse_piratebay_results():
    items = [
        {"id": "0", "name": "No results returned", "info_hash": "", "category": "0"},
        _apibay_item(),
        _apibay_item(
            id="102",
            name="The Matrix (1999) 1080p",
            info_hash=HASH_B,
            category="207",
            seeders="80",
            leechers="10",
            added="1700003600",
        ),
        _apibay_item(id="103", name="Some Album 2026 MP3", info_hash="d" * 40, category="101"),
    ]
    releases = parse_piratebay_results(items, media_type=None)
    assert [r.id for r in releases] == ["piratebay:101", "piratebay:102"]
    series = releases[0]
    assert series.source == "piratebay"
    assert series.source_label == "The Pirate Bay"
    assert series.url is None and series.download_url is None
    assert series.info_hash == HASH_A
    assert series.magnet is not None and series.magnet.startswith(f"magnet:?xt=urn:btih:{HASH_A}")
    assert "dn=%D0%9C%D0%B0%D0%B6%D0%BE%D1%80" in series.magnet
    assert series.size_bytes == 2 * 1024**3
    assert series.seeders == 25 and series.leechers == 4
    assert series.published_at == "2023-11-14T22:13:20+00:00"
    assert series.quality == "720p"

    assert [r.id for r in parse_piratebay_results(items, media_type="series")] == ["piratebay:101"]
    assert [r.id for r in parse_piratebay_results(items, media_type="movie")] == ["piratebay:102"]
    with pytest.raises(ProviderError):
        parse_piratebay_results({"error": "bad"})


@pytest.mark.asyncio
async def test_piratebay_search_uses_api_bay_json():
    seen: list[tuple[str, dict[str, str]]] = []
    payload = [_apibay_item()]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), dict(request.url.params)))
        return httpx.Response(200, text=json.dumps(payload))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = PirateBayProvider("https://apibay.org", timeout=5.0)
        releases = await provider.search("Мажор", client=client, media_type="series")
    assert [r.id for r in releases] == ["piratebay:101"]
    assert seen[0][0].startswith("https://apibay.org/q.php?")
    assert seen[0][1] == {"q": "Мажор", "cat": "200"}


@pytest.mark.asyncio
async def test_piratebay_falls_back_to_mirror_and_reports_bad_json():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "apibay.test":
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, text=json.dumps([_apibay_item()]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = PirateBayProvider(
            "https://apibay.test", "https://apibay2.test", timeout=5.0
        )
        releases = await provider.search("Мажор", client=client, media_type="series")
    assert len(releases) == 1
    assert seen == ["apibay.test", "apibay2.test"]

    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_json)) as client:
        with pytest.raises(ProviderError, match="не JSON"):
            await PirateBayProvider("https://apibay.test", timeout=5.0).search(
                "Мажор", client=client, media_type="series"
            )


# ---------------------------------------------------------------------------
# Release payloads / lazy magnet / ProviderManager / settings
# ---------------------------------------------------------------------------


def test_release_from_public_accepts_megapeer_topic_url_only():
    release = release_from_public(
        {
            "source": "megapeer",
            "source_label": "MegaPeer",
            "title": "Мажор [S05] (2026) WEB-DL 1080p",
            "url": "https://megapeer.vip/torrent/123/slug",
        }
    )
    assert release.id.startswith("megapeer:")
    assert release.magnet is None
    assert release.url == "https://megapeer.vip/torrent/123/slug"
    # Digest includes the URL so two topic-only releases do not collide.
    other = release_from_public(
        {
            "source": "megapeer",
            "title": "Мажор [S05] (2026) WEB-DL 1080p",
            "url": "https://megapeer.vip/torrent/456/slug",
        }
    )
    assert other.id != release.id

    with pytest.raises(ValueError):
        release_from_public(
            {
                "source": "megapeer",
                "title": "Мажор",
                "url": "https://megapeer.vip/browse.php?search=x",
            }
        )
    with pytest.raises(ValueError):
        release_from_public(
            {
                "source": "megapeer",
                "title": "Мажор",
                "url": "javascript:alert(1)",
            }
        )


class _ManagerSettings:
    def __init__(self, **values):
        self.values = dict(DEFAULT_SETTINGS)
        self.values.update(values)

    def effective(self):
        return dict(self.values)


@pytest.mark.asyncio
async def test_provider_manager_enables_public_providers_by_default(monkeypatch):
    calls: list[str] = []

    async def fake_search(self, query, client=None, **kwargs):
        del query, client, kwargs
        calls.append(self.name)
        return []

    for cls in (RutorProvider, MegaPeerProvider, TorrentGalaxyProvider, PirateBayProvider):
        monkeypatch.setattr(cls, "search", fake_search)
    manager = ProviderManager(
        _ManagerSettings(
            rutor_base_url="https://rutor.test",
        )
    )
    outcome = await manager.search("Мажор", media_type="series", category="russian")
    assert set(outcome.providers) == {"rutor", "megapeer", "torrentgalaxy", "piratebay"}
    assert sorted(calls) == ["megapeer", "piratebay", "rutor", "torrentgalaxy"]

    empty = await manager.search(["  "])
    assert set(empty.providers) == {"rutor", "megapeer", "torrentgalaxy", "piratebay"}

    disabled = ProviderManager(
        _ManagerSettings(
            rutor_base_url="https://rutor.test",
            megapeer_enabled=False,
            torrentgalaxy_enabled=False,
            piratebay_enabled=False,
        )
    )
    outcome = await disabled.search("Мажор", media_type="series", category="russian")
    assert set(outcome.providers) == {"rutor"}
    empty = await disabled.search(["  "])
    assert empty.providers == {"rutor": {"configured": True, "ok": True, "count": 0}}


@pytest.mark.asyncio
async def test_provider_manager_resolves_megapeer_magnet(monkeypatch):
    calls: list[tuple[str, str, str | None]] = []

    async def fake_resolve(self, topic_url, *, title=None, client=None):
        del client
        calls.append((self.base_url, topic_url, title))
        return "magnet:?xt=urn:btih:" + HASH_A

    monkeypatch.setattr(MegaPeerProvider, "resolve_magnet", fake_resolve)
    release = Release(
        id="megapeer:123",
        source="megapeer",
        source_label="MegaPeer",
        title="Мажор [S05] 1080p",
        url="https://megapeer.vip/torrent/123/slug",
    )
    manager = ProviderManager(
        _ManagerSettings(
            megapeer_base_url="https://mp.test",
            megapeer_mirrors="https://mp.test, https://mp2.test",
        )
    )
    magnet = await manager.resolve_magnet(release, timeout=7.0)
    assert magnet == "magnet:?xt=urn:btih:" + HASH_A
    assert calls == [
        ("https://mp.test", "https://megapeer.vip/torrent/123/slug", "Мажор [S05] 1080p")
    ]

    disabled = ProviderManager(_ManagerSettings(megapeer_enabled=False))
    with pytest.raises(ProviderError, match="MegaPeer"):
        await disabled.resolve_magnet(release)


def test_public_providers_env_config():
    env = EnvConfig.from_env(
        {
            "MEGAPEER_ENABLED": "false",
            "MEGAPEER_BASE_URL": "https://mp.env",
            "MEGAPEER_MIRRORS": "https://mp.env, https://mp2.env",
            "TORRENTGALAXY_ENABLED": "0",
            "TORRENTGALAXY_BASE_URL": "https://tgx.env",
            "TORRENTGALAXY_MIRRORS": "https://tgx2.env",
            "PIRATEBAY_ENABLED": "no",
            "PIRATEBAY_BASE_URL": "https://pb.env",
            "PIRATEBAY_MIRRORS": "https://pb.env",
        }
    )
    assert env.defaults["megapeer_enabled"] is False
    assert env.defaults["megapeer_base_url"] == "https://mp.env"
    assert env.defaults["megapeer_mirrors"] == "https://mp.env, https://mp2.env"
    assert env.defaults["torrentgalaxy_enabled"] is False
    assert env.defaults["piratebay_enabled"] is False
    assert env.defaults["piratebay_base_url"] == "https://pb.env"


def test_public_providers_settings_status_and_validation(client, app):
    values = client.get("/api/settings").json()["values"]
    assert values["megapeer_enabled"] is True
    assert values["torrentgalaxy_enabled"] is True
    assert values["piratebay_enabled"] is True
    assert values["megapeer_base_url"] == "https://megapeer.vip"

    status = client.get("/api/status").json()
    assert status["megapeer"]["configured"] is True
    assert status["piratebay"]["configured"] is True

    r = client.put(
        "/api/settings",
        json={
            "megapeer_enabled": False,
            "megapeer_base_url": "https://mp.local/",
            "megapeer_mirrors": "https://mp.local/, https://mp2.local\nhttps://mp.local",
            "torrentgalaxy_base_url": "https://tgx.local",
            "torrentgalaxy_mirrors": "https://tgx.local, https://tgx2.local",
            "piratebay_base_url": "https://pb.local",
            "piratebay_mirrors": "",
        },
    )
    assert r.status_code == 200, r.text
    values = r.json()["values"]
    assert values["megapeer_enabled"] is False
    assert values["megapeer_base_url"] == "https://mp.local"
    assert values["megapeer_mirrors"] == "https://mp.local, https://mp2.local"
    assert values["torrentgalaxy_mirrors"] == "https://tgx.local, https://tgx2.local"
    assert values["piratebay_mirrors"] == ""
    eff = app.state.settings.effective()
    assert eff["piratebay_mirrors"] == ""
    status = client.get("/api/status").json()
    assert status["megapeer"] == {
        "configured": False,
        "enabled": False,
        "base_url": "https://mp.local",
        "mirrors": ["https://mp.local", "https://mp2.local"],
    }
    assert status["torrentgalaxy"]["configured"] is True
    assert status["torrentgalaxy"]["base_url"] == "https://tgx.local"

    for patch in (
        {"megapeer_base_url": ""},
        {"megapeer_base_url": "ftp://mp.local"},
        {"megapeer_mirrors": "https://mp.local, javascript:alert(1)"},
        {"torrentgalaxy_base_url": "javascript:alert(1)"},
        {"torrentgalaxy_mirrors": "https://tgx.local/path?x=1"},
        {"piratebay_base_url": ""},
        {"piratebay_mirrors": "https://pb.local, not-a-url"},
    ):
        r = client.put("/api/settings", json=patch)
        assert r.status_code == 422, patch


def test_public_providers_connection_test_endpoint(
    client, monkeypatch: pytest.MonkeyPatch
):
    calls: list[tuple[str, str, list[str], str, str | None, str | None]] = []

    async def fake_megapeer(self, query, client=None, **kwargs):
        del client
        calls.append(
            (
                "megapeer",
                self.base_url,
                list(self.mirrors),
                query,
                kwargs.get("media_type"),
                kwargs.get("category"),
            )
        )
        return []

    async def fake_tgx(self, query, client=None, **kwargs):
        del client, kwargs
        calls.append(("torrentgalaxy", self.base_url, list(self.mirrors), query, None, None))
        return []

    async def fake_pb(self, query, client=None, **kwargs):
        del client, kwargs
        calls.append(("piratebay", self.base_url, list(self.mirrors), query, None, None))
        return []

    monkeypatch.setattr(MegaPeerProvider, "search", fake_megapeer)
    monkeypatch.setattr(TorrentGalaxyProvider, "search", fake_tgx)
    monkeypatch.setattr(PirateBayProvider, "search", fake_pb)

    r = client.post(
        "/api/settings/test",
        json={
            "service": "megapeer",
            "overrides": {
                "megapeer_base_url": "https://mp.test/",
                "megapeer_mirrors": "https://mp.test, https://mp2.test",
            },
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert "MegaPeer" in r.json()["message"]
    assert calls[-1] == (
        "megapeer",
        "https://mp.test",
        ["https://mp2.test"],
        "Мажор",
        "series",
        "russian",
    )

    r = client.post(
        "/api/settings/test",
        json={
            "service": "torrentgalaxy",
            "overrides": {
                "torrentgalaxy_base_url": "https://tgx.test",
                "torrentgalaxy_mirrors": "https://tgx2.test",
            },
        },
    )
    assert r.json()["ok"] is True
    assert "TorrentGalaxy" in r.json()["message"]
    assert calls[-1][0] == "torrentgalaxy"

    r = client.post(
        "/api/settings/test",
        json={
            "service": "piratebay",
            "overrides": {
                "piratebay_base_url": "https://pb.test",
                "piratebay_mirrors": "",
            },
        },
    )
    assert r.json()["ok"] is True
    assert "Pirate Bay" in r.json()["message"]
    assert calls[-1] == ("piratebay", "https://pb.test", [], "Мажор", None, None)

    for payload in (
        {"service": "megapeer", "overrides": {"megapeer_mirrors": "https://bad.test?x=1"}},
        {"service": "torrentgalaxy", "overrides": {"rutor_base_url": "https://bad.test"}},
        {"service": "piratebay", "overrides": {"piratebay_base_url": "ftp://bad.test"}},
    ):
        r = client.post("/api/settings/test", json=payload)
        assert r.status_code == 422, payload


def test_manual_grab_megapeer_resolves_magnet_on_server(client, fake_qbit):
    payload = {
        "id": "megapeer:123",
        "source": "megapeer",
        "source_label": "MegaPeer",
        "title": "Мажор [S05E03] (2026) WEB-DL 1080p",
        "url": "https://megapeer.vip/torrent/123/slug",
        "seeders": 10,
        "size_bytes": 1024**3,
    }
    r = client.post(
        "/api/subscriptions",
        json={"title": "Мажор", "release": payload},
    )
    assert r.status_code == 201, r.text
    download = r.json()["subscription"]["downloads"][0]
    assert download["source"] == "megapeer"
    assert download["source_label"] == "MegaPeer"
    expected_hash = hashlib.sha1(b"rutracker-123").hexdigest()
    assert download["info_hash"] == expected_hash
    add_url = fake_qbit.add_calls[-1]["url"]
    assert add_url.startswith(f"magnet:?xt=urn:btih:{expected_hash}")
