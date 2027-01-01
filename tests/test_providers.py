from __future__ import annotations

from datetime import date, timedelta

import httpx
import pytest

from app.providers import (
    ProviderError,
    ProviderManager,
    ProwlarrProvider,
    Release,
    RutorProvider,
    SearchOutcome,
    dedupe_releases,
    extract_info_hash,
    format_size,
    infer_media_scope,
    is_animation_metadata,
    magnet_with_title,
    parse_prowlarr_results,
    parse_rutor_date,
    parse_rutor_html,
    parse_size_to_bytes,
    prowlarr_categories,
    release_from_public,
    rutor_category_ids,
)
from app.settings import SettingsService

HASH_A = "a" * 40
HASH_B = "b" * 40


RUTOR_HTML = f"""
<html><body>
<table id="index">
  <tr class="gai">
    <td>12 Дек 26</td>
    <td><a href="/torrent/100">Мажор [S05] (2026) WEBRip 1080p от ExKinoRay</a></td>
    <td><a href="magnet:?xt=urn:btih:{HASH_A}&amp;dn=rutor.info&amp;tr=udp%3A%2F%2Ftr.test%3A80">M</a>
        <a href="/download/100">D</a></td>
    <td>1.50&nbsp;GB</td>
    <td><span class="green">12</span> <span class="red">3</span></td>
  </tr>
  <tr class="tum">
    <td>Вчера</td>
    <td><a href="/torrent/200">Химкинские ведьмы [02x01-10 из 17] (2026) WEBRip 720p</a></td>
    <td><a href="/download/200">D</a></td>
    <td>2.4 GB</td>
    <td><span class="green">5</span></td>
  </tr>
  <tr class="gai">
    <td>12 Дек 26</td>
    <td><a href="/torrent/100">Дубликат того же топика</a></td>
    <td><a href="magnet:?xt=urn:btih:{HASH_B}">M</a></td>
    <td>1 GB</td>
    <td><span class="green">1</span></td>
  </tr>
  <tr class="gai">
    <td>12 Дек 26</td>
    <td><a href="/torrent/300">Без ссылок</a></td>
    <td></td>
    <td>1 GB</td>
    <td><span class="green">1</span></td>
  </tr>
  <tr class="gai">
    <td>12 Дек 26</td>
    <td>Просто текст без ссылки</td>
    <td></td>
    <td>1 GB</td>
    <td><span class="green">1</span></td>
  </tr>
  <tr class="tum">
    <td>12 Дек 26</td>
    <td><a href="/torrent/400">Сериал без magnet, только файл</a></td>
    <td><a href="/download/400">D</a></td>
    <td>700 MB</td>
    <td><span class="green">0</span></td>
  </tr>
</table>
</body></html>
"""


def test_extract_info_hash():
    assert extract_info_hash(f"magnet:?xt=urn:btih:{HASH_A}&dn=x") == HASH_A
    assert extract_info_hash(f"magnet:?xt=urn:btih:{HASH_B.upper()}") == HASH_B
    # Base32 (32 chars) hashes are accepted as well.
    assert extract_info_hash("magnet:?xt=urn:btih:" + "A" * 32) == "a" * 32
    assert extract_info_hash("https://example.com/file.torrent") is None
    assert extract_info_hash(None) is None
    assert extract_info_hash("") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.50 GB", int(1.5 * 1024**3)),
        ("700 MB", 700 * 1024**2),
        ("2,4 GB", int(2.4 * 1024**3)),
        ("1.2\u00a0TB", int(1.2 * 1024**4)),
        ("512 KB", 512 * 1024),
        ("1024 B", 1024),
        ("1.5 GiB", int(1.5 * 1024**3)),
        ("без размера", None),
        (None, None),
    ],
)
def test_parse_size_to_bytes(text, expected):
    assert parse_size_to_bytes(text) == expected


def test_format_size():
    assert format_size(None) == "—"
    assert format_size(0) == "—"
    assert format_size(512) == "512 Б"
    assert format_size(1536) == "1,50 КБ"
    assert format_size(1024**3) == "1,00 ГБ"


def test_parse_rutor_date():
    today = date.today()
    assert parse_rutor_date("Сегодня 14:30") == today.isoformat()
    assert parse_rutor_date("Вчера 09:12") == (today - timedelta(days=1)).isoformat()
    assert parse_rutor_date("12 Дек 26") == "2026-12-12"
    assert parse_rutor_date("5 мая 2024") == "2024-05-05"
    assert parse_rutor_date("12 Дек 2024 10:00") == "2024-12-12"
    assert parse_rutor_date("непонятно") is None
    assert parse_rutor_date(None) is None


def test_parse_rutor_html():
    releases = parse_rutor_html(RUTOR_HTML, "https://rutor.info/")
    by_id = {r.id: r for r in releases}
    assert set(by_id) == {"rutor:100", "rutor:200", "rutor:300", "rutor:400"}

    major = by_id["rutor:100"]
    assert major.source == "rutor"
    assert major.source_label == "Rutor"
    assert major.title == "Мажор [S05] (2026) WEBRip 1080p от ExKinoRay"
    assert major.url == "https://rutor.info/torrent/100"
    # Rutor's "dn=rutor.info" is replaced with the real release title; trackers survive.
    assert major.magnet == (
        f"magnet:?xt=urn:btih:{HASH_A}"
        "&dn=%D0%9C%D0%B0%D0%B6%D0%BE%D1%80%20%5BS05%5D%20%282026%29%20WEBRip%201080p%20%D0%BE%D1%82%20ExKinoRay"
        "&tr=udp%3A%2F%2Ftr.test%3A80"
    )
    assert "rutor.info" not in major.magnet
    assert major.info_hash == HASH_A
    assert major.download_url == "https://rutor.info/download/100"
    assert major.size_bytes == int(1.5 * 1024**3)
    assert major.seeders == 12
    assert major.leechers == 3
    assert major.published_at == "2026-12-12"
    assert major.quality == "1080p"
    assert major.source_type == "WEBRip"
    assert major.group == "ExKinoRay"
    assert major.parsed.full_seasons == [5]
    assert major.to_public()["quality_label"] == "1080p"
    assert major.fetch_url == major.magnet

    witches = by_id["rutor:200"]
    assert witches.seeders == 5
    assert witches.leechers == 0
    assert witches.quality == "720p"
    assert witches.magnet is None
    assert witches.download_url == "https://rutor.info/download/200"
    assert witches.parsed.ranges == [[2, 1, 10]]
    assert witches.parsed.total_hint == 17
    assert witches.fetch_url == witches.download_url
    assert witches.published_at == (date.today() - timedelta(days=1)).isoformat()

    fallback = by_id["rutor:400"]
    assert fallback.magnet is None
    assert fallback.info_hash is None
    assert fallback.quality == "unknown"
    assert fallback.size_bytes == 700 * 1024**2
    assert fallback.leechers == 0

    assert len(releases) == 4


def test_dedupe_releases_prefers_higher_score():
    low = Release(id="a", source="rutor", source_label="Rutor", title="x", quality="720p", seeders=5, info_hash=HASH_A)
    high = Release(id="b", source="prowlarr", source_label="Prowlarr", title="x", quality="1080p", seeders=1, info_hash=HASH_A)
    other = Release(id="c", source="rutor", source_label="Rutor", title="y", quality="1080p", seeders=9, info_hash=HASH_B)
    result = dedupe_releases([low, high, other])
    assert {r.id for r in result} == {"b", "c"}

    # Releases without a hash are deduped by id.
    x1 = Release(id="rutor:1", source="rutor", source_label="Rutor", title="x", quality="1080p", seeders=1)
    x2 = Release(id="rutor:1", source="rutor", source_label="Rutor", title="x", quality="1080p", seeders=10)
    assert [r.score for r in dedupe_releases([x1, x2])] == [x2.score]


def test_magnet_with_title_rewrites_display_name():
    source = f"magnet:?xt=urn:btih:{HASH_A}&dn=rutor.info&tr=udp%3A%2F%2Ftr.test%3A80"
    fixed = magnet_with_title(source, "Мажор [S05] (2026) WEBRip 1080p")
    assert fixed.startswith(f"magnet:?xt=urn:btih:{HASH_A}&dn=%D0%9C")
    assert "rutor.info" not in fixed
    assert fixed.endswith("&tr=udp%3A%2F%2Ftr.test%3A80")
    assert extract_info_hash(fixed) == HASH_A
    # Idempotent: repeated normalization gives the same link.
    assert magnet_with_title(fixed, "Мажор [S05] (2026) WEBRip 1080p") == fixed
    # A magnet without xt still gets a dn; a magnet without a query gets one too.
    assert magnet_with_title(f"magnet:?tr=udp%3A%2F%2Ftr.test%3A80&dn=x", "Мажор") == (
        "magnet:?dn=%D0%9C%D0%B0%D0%B6%D0%BE%D1%80&tr=udp%3A%2F%2Ftr.test%3A80"
    )
    assert magnet_with_title("magnet:?", "Мажор") == "magnet:?dn=%D0%9C%D0%B0%D0%B6%D0%BE%D1%80"
    # Non-magnet URLs and empty titles are left untouched.
    assert magnet_with_title("https://x.test/1.torrent", "Мажор") == "https://x.test/1.torrent"
    assert magnet_with_title(source, "  ") == source
    assert magnet_with_title(None, "Мажор") is None


def test_release_from_public():
    magnet = f"magnet:?xt=urn:btih:{HASH_A}&dn=major"
    release = release_from_public(
        {
            "title": "Мажор [S05] (2026) WEBRip 1080p от ExKinoRay",
            "magnet": magnet,
            "source_label": "Rutor",
            "seeders": "7",
            "size": "1.50 GB",
            "published_at": "2026-12-01",
        }
    )
    assert release.id.startswith("rutor:")
    assert release.info_hash == HASH_A
    assert release.quality == "1080p"
    assert release.seeders == 7
    assert release.size_bytes == int(1.5 * 1024**3)
    # Manual releases have no tracker URL but still can be fetched by magnet;
    # the display name is rewritten to the release title.
    assert release.fetch_url != magnet
    assert release.fetch_url.startswith(f"magnet:?xt=urn:btih:{HASH_A}&dn=%D0%9C")
    assert "dn=major" not in release.fetch_url
    assert release.parsed.full_seasons == [5]

    # Non-magnet strings are ignored, valid .torrent URLs are kept.
    r2 = release_from_public({"title": "Мажор [S05] 2160p", "magnet": "http://not-a-magnet", "download_url": "https://x.test/1.torrent", "id": "rutor:1"})
    assert r2.magnet is None
    assert r2.id == "rutor:1"
    assert r2.quality == "2160p"
    assert r2.fetch_url == "https://x.test/1.torrent"

    # A bare info hash (as returned by Release.to_public()) is accepted as-is.
    r3 = release_from_public({"title": "Мажор [S05] 1080p", "magnet": magnet, "info_hash": HASH_B.upper()})
    assert r3.info_hash == HASH_B
    # Garbage info_hash is ignored and the magnet hash is used instead.
    r4 = release_from_public({"title": "Мажор [S05] 1080p", "magnet": magnet, "info_hash": "not-a-hash"})
    assert r4.info_hash == HASH_A

    with pytest.raises(ValueError):
        release_from_public({"title": "  ", "magnet": magnet})
    with pytest.raises(ValueError):
        release_from_public({"title": "Мажор [S05]", "magnet": "", "download_url": "ftp://x"})


def test_parse_prowlarr_results():
    items = [
        {
            "title": "Мажор [S05] (2026) WEB-DL 1080p",
            "protocol": "torrent",
            "infoHash": HASH_A.upper(),
            "guid": "https://tracker.test/t/1",
            "indexer": "Rutor",
            "indexerId": 3,
            "seeders": "15",
            "leechers": 2,
            "size": 2147483648,
            "publishDate": "2026-12-01T10:00:00Z",
            "infoUrl": "https://tracker.test/t/1",
        },
        {
            # Magnet lives in guid; seeders cannot be parsed.
            "title": "Химкинские ведьмы [S01] (2026) WEBRip 720p",
            "protocol": "torrent",
            "guid": f"magnet:?xt=urn:btih:{HASH_B}&dn=witches",
            "indexer": "Kinozal",
            "seeders": "n/a",
            "size": 0,
        },
        {
            # Only an HTTP .torrent URL is available.
            "title": "Первый отдел [S01-05] (2020-2025) WEB-DLRip",
            "protocol": "torrent",
            "downloadUrl": "https://tracker.test/download/5",
            "guid": "https://tracker.test/t/5",
            "indexer": "Rutor",
        },
        {"title": "Usenet release", "protocol": "usenet", "guid": "https://x.test/1"},
        {"title": "No links at all", "protocol": "torrent", "guid": "not a url"},
        "garbage",
    ]
    releases = parse_prowlarr_results(items)
    assert len(releases) == 3

    first = releases[0]
    assert first.id == f"prowlarr:{HASH_A}"
    assert first.source == "prowlarr"
    assert first.source_label == "Prowlarr · Rutor"
    assert first.info_hash == HASH_A
    assert first.magnet.startswith(f"magnet:?xt=urn:btih:{HASH_A}&dn=")
    assert "WEB-DL%201080p" in first.magnet
    assert first.url == "https://tracker.test/t/1"
    assert first.seeders == 15
    assert first.leechers == 2
    assert first.size_bytes == 2147483648
    assert first.published_at == "2026-12-01T10:00:00+00:00"
    assert first.quality == "1080p"
    assert first.parsed.full_seasons == [5]

    second = releases[1]
    assert second.info_hash == HASH_B
    assert second.magnet.startswith("magnet:?xt=urn:btih:" + HASH_B)
    assert second.seeders == 0
    assert second.size_bytes is None
    assert second.url is None

    third = releases[2]
    assert third.info_hash is None
    assert third.download_url == "https://tracker.test/download/5"
    assert third.url == "https://tracker.test/t/5"
    assert third.id.startswith("prowlarr:")
    assert third.parsed.full_seasons == [1, 2, 3, 4, 5]

    with pytest.raises(ProviderError):
        parse_prowlarr_results({"not": "a list"})


@pytest.mark.asyncio
async def test_rutor_provider_search_with_mock_transport():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=RUTOR_HTML)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        releases = await RutorProvider("https://mirror.test/").search("Мажор", client=client)

    assert [r.id for r in releases] == ["rutor:100", "rutor:200", "rutor:300", "rutor:400"]
    assert releases[0].url == "https://mirror.test/torrent/100"
    assert releases[0].download_url == "https://mirror.test/download/100"
    assert len(seen) == 1
    # Without filters Rutor searches all categories (not only «Наши сериалы»).
    assert str(seen[0].url).startswith("https://mirror.test/search/0/0/000/0/")
    assert "User-Agent" in seen[0].headers


def test_rutor_and_prowlarr_category_mapping():
    assert rutor_category_ids("movie", "foreign") == (1,)
    assert rutor_category_ids("series", "foreign") == (4,)
    assert rutor_category_ids("movie", "russian") == (5,)
    assert rutor_category_ids("series", "russian") == (16,)
    assert rutor_category_ids("movie", "all") == (1, 5)
    assert rutor_category_ids("series", "all") == (4, 16)
    assert rutor_category_ids(None, None) == (0,)
    # Cartoons and anime live in their own Rutor sections regardless of country/type.
    assert rutor_category_ids("movie", "foreign", animation=True) == (7, 10)
    assert rutor_category_ids("series", "russian", animation=True) == (7, 10)
    assert rutor_category_ids(None, None, animation=True) == (7, 10)
    assert is_animation_metadata({"genres": ["Анимация", "Комедия"]}) is True
    assert is_animation_metadata({"genres": ["Мультфильм"]}) is True
    assert is_animation_metadata({"genres": [{"name": "Anime"}]}) is True
    assert is_animation_metadata({"is_animation": True}) is True
    assert is_animation_metadata({"type": "animated-series"}) is True
    assert is_animation_metadata({"genres": ["Драма"]}) is False
    assert is_animation_metadata(None) is False
    assert prowlarr_categories("movie") == "2000"
    assert prowlarr_categories("series") == "5000"
    assert prowlarr_categories(None) == "2000,5000"
    assert infer_media_scope({"media_type": "movie", "is_russian": False}) == ("movie", "foreign")
    assert infer_media_scope({"media_type": "series", "original_language": "ru"}) == ("series", "russian")
    assert infer_media_scope({"media_type": "movie"}) == ("movie", None)


@pytest.mark.asyncio
async def test_rutor_provider_scoped_categories_for_foreign_titles():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text=RUTOR_HTML)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = RutorProvider("https://mirror.test/")
        await provider.search("Гарри Поттер", client=client, media_type="movie", category="foreign")
        assert len(seen) == 1
        assert "/search/0/1/000/0/" in seen[0]

        seen.clear()
        releases = await provider.search(
            "Гарри Поттер", client=client, media_type="series", category="foreign"
        )
        assert [r.id for r in releases] == ["rutor:100", "rutor:200", "rutor:300", "rutor:400"]
        assert len(seen) == 1
        assert "/search/0/4/000/0/" in seen[0]

        # Category «all» for a known media type checks both Russian and foreign sections.
        seen.clear()
        await provider.search("Мажор", client=client, media_type="movie", category="all")
        assert len(seen) == 2
        assert "/search/0/1/000/0/" in seen[0]
        assert "/search/0/5/000/0/" in seen[1]

        # Cartoons/anime are searched in «Мультипликация» (7) and «Аниме» (10).
        seen.clear()
        releases = await provider.search(
            "Маша и Медведь", client=client, media_type="series", category="russian", animation=True
        )
        assert [r.id for r in releases] == ["rutor:100", "rutor:200", "rutor:300", "rutor:400"]
        assert len(seen) == 2
        assert "/search/0/7/000/0/" in seen[0]
        assert "/search/0/10/000/0/" in seen[1]


@pytest.mark.asyncio
async def test_rutor_provider_errors_and_empty_query():
    assert await RutorProvider("https://rutor.test").search("   ") == []

    def respond(status: int, text: str):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text=text)

        return httpx.MockTransport(handler)

    async with httpx.AsyncClient(transport=respond(403, "Forbidden")) as client:
        with pytest.raises(ProviderError, match="403"):
            await RutorProvider("https://rutor.test").search("Мажор", client=client)

    async with httpx.AsyncClient(transport=respond(503, "nope")) as client:
        with pytest.raises(ProviderError, match="503"):
            await RutorProvider("https://rutor.test").search("Мажор", client=client)

    async with httpx.AsyncClient(transport=respond(200, "<title>Just a moment...</title>")) as client:
        with pytest.raises(ProviderError, match="Cloudflare"):
            await RutorProvider("https://rutor.test").search("Мажор", client=client)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as client:
        with pytest.raises(ProviderError, match="ConnectError"):
            await RutorProvider("https://rutor.test").search("Мажор", client=client)


@pytest.mark.asyncio
async def test_rutor_provider_falls_back_to_mirrors_on_errors():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        host = request.url.host
        if host == "dead.test":
            raise httpx.ConnectError("no route", request=request)
        if host == "blocked.test":
            return httpx.Response(403, text="Forbidden")
        if host == "cloudflare.test":
            return httpx.Response(200, text="<title>Just a moment...</title>")
        if host == "slow.test":
            raise httpx.ReadTimeout("timeout", request=request)
        if host == "broken.test":
            return httpx.Response(503, text="nope")
        return httpx.Response(200, text=RUTOR_HTML)

    provider = RutorProvider(
        "https://dead.test/",
        [
            "https://blocked.test",
            "https://cloudflare.test",
            "https://slow.test",
            "https://broken.test",
            "https://good.test/",
        ],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        releases = await provider.search("Мажор", client=client)

    assert [r.id for r in releases] == ["rutor:100", "rutor:200", "rutor:300", "rutor:400"]
    assert releases[0].url == "https://good.test/torrent/100"
    assert releases[0].download_url == "https://good.test/download/100"
    assert provider.active_base_url == "https://good.test"
    assert seen == [
        "dead.test",
        "blocked.test",
        "cloudflare.test",
        "slow.test",
        "broken.test",
        "good.test",
    ]


@pytest.mark.asyncio
async def test_rutor_provider_remembers_working_mirror():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "sticky-dead.test":
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(200, text=RUTOR_HTML)

    mirrors = ["https://sticky-good.test"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await RutorProvider("https://sticky-dead.test", mirrors).search("Мажор", client=client)
        assert seen == ["sticky-dead.test", "sticky-good.test"]
        seen.clear()
        second = RutorProvider("https://sticky-dead.test", mirrors)
        await second.search("Мажор", client=client)
        assert seen == ["sticky-good.test"]
        assert second.active_base_url == "https://sticky-good.test"


@pytest.mark.asyncio
async def test_rutor_provider_reports_all_mirrors_failed_and_dedupes():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "fail1.test":
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(503, text="nope")

    provider = RutorProvider(
        "https://fail1.test/",
        ["https://fail1.test", "https://fail2.test/"],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ProviderError) as exc:
            await provider.search("Мажор", client=client)

    message = str(exc.value)
    assert "fail1.test" in message
    assert "fail2.test" in message
    assert "403" in message
    assert "503" in message
    # Duplicate base/mirror URLs are requested only once.
    assert seen == ["fail1.test", "fail2.test"]


@pytest.mark.asyncio
async def test_prowlarr_provider_search_with_mock_transport():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json=[
                {
                    "title": "Мажор [S05] (2026) WEB-DL 1080p",
                    "protocol": "torrent",
                    "infoHash": HASH_A,
                    "indexer": "Rutor",
                    "seeders": 4,
                }
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        releases = await ProwlarrProvider("https://prowlarr.test/", "secret-key").search("Мажор", client=client)

    assert len(releases) == 1
    assert releases[0].id == f"prowlarr:{HASH_A}"
    assert len(seen) == 1
    assert seen[0].headers["X-Api-Key"] == "secret-key"
    assert dict(seen[0].url.params) == {
        "query": "Мажор",
        "type": "search",
        "categories": "2000,5000",
        "limit": "100",
    }
    assert seen[0].url.path == "/api/v1/search"

    seen.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ProwlarrProvider("https://prowlarr.test/", "secret-key")
        await provider.search("Дюна", client=client, media_type="movie", category="foreign")
        assert dict(seen[0].url.params)["categories"] == "2000"
        await provider.search("Мажор", client=client, media_type="series", category="russian")
        assert dict(seen[1].url.params)["categories"] == "5000"


@pytest.mark.asyncio
async def test_prowlarr_provider_errors():
    def respond(status: int, body: str = ""):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text=body)

        return httpx.MockTransport(handler)

    async with httpx.AsyncClient(transport=respond(401)) as client:
        with pytest.raises(ProviderError, match="401"):
            await ProwlarrProvider("https://p.test", "bad").search("Мажор", client=client)

    async with httpx.AsyncClient(transport=respond(404)) as client:
        with pytest.raises(ProviderError, match="404"):
            await ProwlarrProvider("https://p.test", "bad").search("Мажор", client=client)

    async with httpx.AsyncClient(transport=respond(200, "not-json")) as client:
        with pytest.raises(ProviderError, match="JSON"):
            await ProwlarrProvider("https://p.test", "bad").search("Мажор", client=client)

    async with httpx.AsyncClient(transport=respond(500)) as client:
        with pytest.raises(ProviderError, match="500"):
            await ProwlarrProvider("https://p.test", "bad").search("Мажор", client=client)


# ---------------------------------------------------------------------------
# ProviderManager aggregation
# ---------------------------------------------------------------------------


class _FakeSettings:
    def __init__(self, **overrides):
        self.values = {
            "rutor_base_url": "https://rutor.test",
            "prowlarr_url": "",
            "prowlarr_api_key": "",
        }
        self.values.update(overrides)

    def effective(self):
        return dict(self.values)


def _release(topic: int, title: str, quality: str = "1080p", seeders: int = 5, info_hash: str | None = None) -> Release:
    return Release(
        id=f"rutor:{topic}",
        source="rutor",
        source_label="Rutor",
        title=title,
        quality=quality,
        seeders=seeders,
        info_hash=info_hash or (f"{topic:040x}"),
    )


@pytest.mark.asyncio
async def test_provider_manager_aggregates_dedupes_and_sorts(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str]] = []
    p1 = _release(1, "Мажор [S05] (2026) WEBRip 720p", quality="720p", seeders=50, info_hash=HASH_A)
    p1_better = _release(2, "Мажор [S05] (2026) WEBRip 1080p", quality="1080p", seeders=1, info_hash=HASH_A)
    p2 = _release(3, "Мажор [S04] (2025) WEB-DL 1080p", quality="1080p", seeders=30, info_hash=HASH_B)

    async def fake_rutor_search(self, query, client=None):
        calls.append(("rutor", query))
        return [p1] if query == "Мажор" else [p1_better, p2]

    monkeypatch.setattr(RutorProvider, "search", fake_rutor_search)

    manager = ProviderManager(_FakeSettings())
    outcome = await manager.search([" Мажор ", "мажор", "Мажор 2", ""])

    # Duplicate queries (case-insensitive) and empty values are cleaned up.
    assert calls == [("rutor", "Мажор"), ("rutor", "Мажор 2")]
    # The 720p copy of hash A is deduped in favour of the 1080p copy.
    assert [r.title for r in outcome.releases] == [
        "Мажор [S04] (2025) WEB-DL 1080p",  # 30 seeders
        "Мажор [S05] (2026) WEBRip 1080p",  # 1 seeder
    ]
    assert outcome.warnings == []
    assert outcome.providers == {"rutor": {"configured": True, "ok": True, "count": 2}}
    public = outcome.to_public()
    assert len(public["results"]) == 2
    assert public["results"][0]["quality_label"] == "1080p"
    assert public["results"][0]["id"] == "rutor:3"


@pytest.mark.asyncio
async def test_provider_manager_passes_media_scope_to_providers(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str, str | None, str | None]] = []

    async def fake_rutor(self, query, client=None, *, media_type=None, category=None):
        del self, client
        calls.append(("rutor", query, media_type, category))
        return [_release(20, "Гарри Поттер (2001) WEB-DL 1080p")]

    async def fake_prowlarr(self, query, client=None, *, media_type=None, category=None):
        del self, client
        calls.append(("prowlarr", query, media_type, category))
        return []

    monkeypatch.setattr(RutorProvider, "search", fake_rutor)
    monkeypatch.setattr(ProwlarrProvider, "search", fake_prowlarr)
    manager = ProviderManager(_FakeSettings(prowlarr_url="https://p.test", prowlarr_api_key="key"))
    outcome = await manager.search(
        ["Гарри Поттер", "Harry Potter"], media_type="movie", category="foreign"
    )
    assert len(outcome.releases) == 1
    assert calls == [
        ("rutor", "Гарри Поттер", "movie", "foreign"),
        ("prowlarr", "Гарри Поттер", "movie", "foreign"),
        ("rutor", "Harry Potter", "movie", "foreign"),
        ("prowlarr", "Harry Potter", "movie", "foreign"),
    ]


@pytest.mark.asyncio
async def test_provider_manager_passes_rutor_mirrors(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[str, list[str]]] = []

    async def fake_rutor(self, query, client=None):
        del query, client
        seen.append((self.base_url, list(self.mirrors)))
        return []

    monkeypatch.setattr(RutorProvider, "search", fake_rutor)
    manager = ProviderManager(
        _FakeSettings(
            rutor_base_url="https://base.test/",
            rutor_mirrors="https://m1.test/, https://m2.test\nhttps://m1.test",
        )
    )
    outcome = await manager.search("Мажор")
    assert outcome.releases == []
    assert seen == [("https://base.test", ["https://m1.test", "https://m2.test"])]


@pytest.mark.asyncio
async def test_provider_manager_passes_animation_flag_to_providers(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str, bool]] = []

    async def fake_rutor(self, query, client=None, *, media_type=None, category=None, animation=False):
        del self, client, media_type, category
        calls.append(("rutor", query, animation))
        return [_release(21, "Маша и Медведь [S01] (2026) WEB-DL 1080p")]

    async def fake_prowlarr(self, query, client=None, *, media_type=None, category=None, animation=False):
        del self, client, media_type, category
        calls.append(("prowlarr", query, animation))
        return []

    monkeypatch.setattr(RutorProvider, "search", fake_rutor)
    monkeypatch.setattr(ProwlarrProvider, "search", fake_prowlarr)
    manager = ProviderManager(_FakeSettings(prowlarr_url="https://p.test", prowlarr_api_key="key"))
    outcome = await manager.search(
        "Маша и Медведь", media_type="series", category="russian", animation=True
    )
    assert len(outcome.releases) == 1
    assert calls == [
        ("rutor", "Маша и Медведь", True),
        ("prowlarr", "Маша и Медведь", True),
    ]


@pytest.mark.asyncio
async def test_provider_manager_reports_partial_and_total_failures(monkeypatch: pytest.MonkeyPatch):
    async def fake_rutor(self, query, client=None):
        return [_release(10, "Мажор [S05] (2026) WEBRip 1080p")]

    async def fake_prowlarr_fail(self, query, client=None):
        raise ProviderError("Prowlarr отклонил API-ключ (401)")

    monkeypatch.setattr(RutorProvider, "search", fake_rutor)
    monkeypatch.setattr(ProwlarrProvider, "search", fake_prowlarr_fail)

    manager = ProviderManager(
        _FakeSettings(prowlarr_url="https://p.test", prowlarr_api_key="key")
    )
    outcome = await manager.search("Мажор")
    assert len(outcome.releases) == 1
    assert outcome.providers["rutor"]["ok"] is True
    assert outcome.providers["rutor"]["count"] == 1
    assert outcome.providers["prowlarr"]["ok"] is False
    assert outcome.providers["prowlarr"]["count"] == 0
    assert outcome.warnings == [{"source": "prowlarr", "message": "Prowlarr отклонил API-ключ (401)"}]

    async def fake_rutor_fail(self, query, client=None):
        raise ProviderError("Rutor не ответил вовремя")

    async def fake_prowlarr_fail2(self, query, client=None):
        raise ProviderError("Prowlarr отклонил API-ключ (401)")

    monkeypatch.setattr(RutorProvider, "search", fake_rutor_fail)
    monkeypatch.setattr(ProwlarrProvider, "search", fake_prowlarr_fail2)
    failing = await manager.search("Мажор")
    assert failing.releases == []
    assert {w["source"] for w in failing.warnings} == {"rutor", "prowlarr"}
    assert all(info["ok"] is False for info in failing.providers.values())


@pytest.mark.asyncio
async def test_provider_manager_wraps_unexpected_errors(monkeypatch: pytest.MonkeyPatch):
    async def crash(self, query, client=None):
        raise ValueError("bad html")

    monkeypatch.setattr(RutorProvider, "search", crash)
    manager = ProviderManager(_FakeSettings())
    outcome = await manager.search("Мажор")
    assert outcome.releases == []
    assert outcome.providers["rutor"]["ok"] is False
    assert "ValueError" in outcome.providers["rutor"]["error"]
    assert outcome.warnings and "ValueError" in outcome.warnings[0]["message"]

    empty = await manager.search(["", "   "])
    assert empty.releases == []
    assert empty.providers == {"rutor": {"configured": True, "ok": True, "count": 0}}


@pytest.mark.asyncio
async def test_provider_manager_real_rutor_with_mock_transport(monkeypatch: pytest.MonkeyPatch):
    """End-to-end through ProviderManager with only the HTTP layer mocked."""
    real_search = RutorProvider.search

    async def patched_search(self, query, client=None):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=RUTOR_HTML)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
            return await real_search(self, query, client=mock_client)

    monkeypatch.setattr(RutorProvider, "search", patched_search)
    manager = ProviderManager(_FakeSettings())
    outcome = await manager.search("Мажор")
    assert [r.id for r in outcome.releases] == ["rutor:100", "rutor:200", "rutor:300", "rutor:400"]
    # Sorted by quality rank then seeders: 1080p first, then 720p, then unknown.
    assert [r.quality for r in outcome.releases] == ["1080p", "720p", "unknown", "unknown"]
    assert outcome.providers["rutor"]["count"] == 4
