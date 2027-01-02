from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from html import unescape
from typing import Any, Iterable
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .cache import (
    DEFAULT_STALE_RETENTION_SECONDS,
    EMPTY_SEARCH_CACHE_SECONDS,
    ERROR_CACHE_SECONDS,
    MAGNET_CACHE_SECONDS,
    ResponseCache,
    cache_ttl_seconds,
    single_flight,
)
from .config import parse_url_list
from .release_parser import (
    QUALITY_LABELS,
    QUALITY_RANK,
    ParsedRelease,
    detect_group,
    detect_quality,
    detect_source_type,
    parse_release,
)
from .security import is_http_url
from .settings import SettingsService

logger = logging.getLogger("serialhub.providers")

# Providers that expose only a topic/release page in search results. Their
# magnet link is resolved server-side right before handing a torrent to
# qBittorrent (the request always goes to a configured base URL/mirror).
LAZY_MAGNET_SOURCES = ("rutracker", "megapeer")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 SerialHub/1.0"
)

RU_MONTHS = {
    "янв": 1,
    "фев": 2,
    "мар": 3,
    "апр": 4,
    "май": 5,
    "мая": 5,
    "июн": 6,
    "июл": 7,
    "авг": 8,
    "сен": 9,
    "окт": 10,
    "ноя": 11,
    "дек": 12,
}


class ProviderError(Exception):
    pass


def extract_info_hash(value: str | None) -> str | None:
    if not value:
        return None
    match = re.search(r"xt=urn:btih:([A-Za-z0-9]{32,40})", value, flags=re.IGNORECASE)
    return match.group(1).lower() if match else None


def magnet_with_title(url: str | None, title: str | None) -> str | None:
    """Rewrite the magnet display name (`dn`) to the human-readable release title.

    Trackers like Rutor put a constant `&dn=rutor.info` into every magnet link,
    so qBittorrent shows all torrents as "rutor.info" until (and sometimes even
    after) metadata is fetched. The info hash and trackers are kept intact.
    """
    if not url or not str(url).lower().startswith("magnet:"):
        return url
    clean_title = (title or "").strip()
    if not clean_title:
        return url
    head, sep, query = url.partition("?")
    if not sep:
        return f"{head}?dn={quote(clean_title, safe='')}"
    pairs: list[str] = []
    inserted = False
    for pair in query.split("&"):
        key = pair.split("=", 1)[0]
        if key.lower() == "dn":
            continue
        if not pair:
            continue
        pairs.append(pair)
        if key.lower() == "xt" and not inserted:
            pairs.append("dn=" + quote(clean_title, safe=""))
            inserted = True
    if not inserted:
        pairs.insert(0, "dn=" + quote(clean_title, safe=""))
    return f"{head}?{'&'.join(pairs)}"


def parse_size_to_bytes(text: str | None) -> int | None:
    if not text:
        return None
    clean = text.replace("\xa0", " ").strip()
    match = re.search(r"([\d.,]+)\s*([KMGTP]?i?B|B)\b", clean, flags=re.IGNORECASE)
    if not match:
        return None
    try:
        number = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    unit = match.group(2).upper().replace("IB", "B")
    power = {"B": 0, "KB": 1, "MB": 2, "GB": 3, "TB": 4, "PB": 5}.get(unit, 0)
    return int(number * (1024**power))


def format_size(size_bytes: int | None) -> str:
    if not size_bytes:
        return "—"
    value = float(size_bytes)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if value < 1024 or unit == "ТБ":
            if unit == "Б":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}".replace(".", ",")
        value /= 1024
    return "—"


def parse_rutor_date(text: str | None) -> str | None:
    if not text:
        return None
    clean = re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()
    today = date.today()
    low = clean.lower()
    if low.startswith("сегодня"):
        return today.isoformat()
    if low.startswith("вчера"):
        return date.fromordinal(today.toordinal() - 1).isoformat()
    match = re.match(r"(\d{1,2})\s+([A-Za-zА-Яа-яЁё]+)\s+(\d{2,4})", clean)
    if not match:
        return None
    month = RU_MONTHS.get(match.group(2).lower()[:3])
    if not month:
        return None
    year = int(match.group(3))
    if year < 100:
        year += 2000
    try:
        return date(year, month, int(match.group(1))).isoformat()
    except ValueError:
        return None


def _prowlarr_date(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        return text


@dataclass
class Release:
    id: str
    source: str
    source_label: str
    title: str
    url: str | None = None
    magnet: str | None = None
    download_url: str | None = None
    info_hash: str | None = None
    size_bytes: int | None = None
    seeders: int = 0
    leechers: int = 0
    published_at: str | None = None
    quality: str = "unknown"
    source_type: str | None = None
    group: str | None = None
    parsed: ParsedRelease = field(default_factory=ParsedRelease)

    @property
    def score(self) -> int:
        published_bonus = 0
        if self.published_at:
            try:
                dt = datetime.fromisoformat(self.published_at.replace("Z", "+00:00"))
                published_bonus = max(0, 9 - min(9, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).days // 30))
            except (ValueError, TypeError):
                published_bonus = 0
        return QUALITY_RANK.get(self.quality, 0) * 1_000_000 + min(self.seeders, 99_999) * 10 + published_bonus

    @property
    def fetch_url(self) -> str | None:
        return self.magnet or self.download_url

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "source_label": self.source_label,
            "title": self.title,
            "url": self.url,
            "magnet": self.magnet,
            "download_url": self.download_url,
            "info_hash": self.info_hash,
            "size_bytes": self.size_bytes,
            "size": format_size(self.size_bytes),
            "seeders": self.seeders,
            "leechers": self.leechers,
            "published_at": self.published_at,
            "quality": self.quality,
            "quality_label": QUALITY_LABELS.get(self.quality, self.quality),
            "source_type": self.source_type,
            "group": self.group,
            "parsed": self.parsed.to_public(),
            "score": self.score,
        }


def release_from_public(payload: dict[str, Any]) -> Release:
    """Rebuild a Release from a client payload (used for manual grabs)."""
    title = str(payload.get("title") or "").strip()
    if not title:
        raise ValueError("Не указано название раздачи")
    source = str(payload.get("source") or "rutor").strip()[:32] or "rutor"
    magnet = payload.get("magnet")
    download_url = payload.get("download_url")
    if magnet:
        magnet = str(magnet).strip()
        if not magnet.lower().startswith("magnet:") or any(ord(ch) < 32 for ch in magnet):
            magnet = None
    if download_url:
        download_url = is_http_url(str(download_url), max_length=2000)
    raw_url = is_http_url(payload.get("url"), max_length=1000)
    if not magnet and not download_url:
        # RuTracker and MegaPeer releases expose only the topic page: the
        # server resolves the magnet link right before handing the torrent
        # to qBittorrent. Only configured tracker hosts are requested for it.
        lazy_url = False
        if raw_url and source == "rutracker":
            lazy_url = bool(re.search(r"[?&]t=\d+", str(raw_url)))
        elif raw_url and source == "megapeer":
            lazy_url = bool(re.search(r"/torrent/\d+(?:/|$)", str(raw_url)))
        if not lazy_url:
            raise ValueError("У раздачи нет magnet-ссылки или URL для скачивания")
    if magnet:
        magnet = magnet_with_title(str(magnet), title)
    raw_hash = str(payload.get("info_hash") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9]{32,40}", raw_hash):
        # Clients echo back the bare hash from Release.to_public().
        info_hash = raw_hash.lower()
    else:
        info_hash = extract_info_hash(raw_hash) or extract_info_hash(str(magnet or ""))
    release_id = str(payload.get("id") or "").strip()
    if not release_id:
        digest = hashlib.sha1(
            f"{source}|{title}|{download_url or magnet or raw_url or ''}".encode()
        ).hexdigest()[:20]
        release_id = f"{source}:{digest}"
    parsed = parse_release(title)
    quality = str(payload.get("quality") or detect_quality(title))
    if quality not in QUALITY_RANK:
        quality = detect_quality(title)
    size_bytes = payload.get("size_bytes")
    try:
        size_bytes = int(size_bytes) if size_bytes is not None else parse_size_to_bytes(payload.get("size"))
    except (TypeError, ValueError):
        size_bytes = None
    if size_bytes is not None and size_bytes < 0:
        size_bytes = None
    try:
        seeders = max(0, int(payload.get("seeders") or 0))
    except (TypeError, ValueError):
        seeders = 0
    try:
        leechers = max(0, int(payload.get("leechers") or 0))
    except (TypeError, ValueError):
        leechers = 0
    published_at = payload.get("published_at")
    published_at = str(published_at).strip()[:64] if published_at else None
    source_type = str(payload.get("source_type") or detect_source_type(title) or "")[:64] or None
    group = str(payload.get("group") or detect_group(title) or "")[:200] or None
    return Release(
        id=release_id[:200],
        source=source,
        source_label=str(payload.get("source_label") or source)[:80],
        title=title[:500],
        url=raw_url,
        magnet=str(magnet)[:4000] if magnet else None,
        download_url=str(download_url)[:2000] if download_url else None,
        info_hash=info_hash,
        size_bytes=size_bytes,
        seeders=seeders,
        leechers=leechers,
        published_at=published_at,
        quality=quality,
        source_type=source_type,
        group=group,
        parsed=parsed,
    )


# ---------------------------------------------------------------------------
# Rutor
# ---------------------------------------------------------------------------


def parse_rutor_html(html: str, base_url: str) -> list[Release]:
    soup = BeautifulSoup(html, "html.parser")
    base = base_url.rstrip("/") + "/"
    releases: list[Release] = []
    seen: set[str] = set()

    for row in soup.select("#index tr.gai, #index tr.tum"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 4:
            continue
        title_link = row.select_one('a[href^="/torrent/"]')
        if title_link is None:
            continue
        href = title_link.get("href") or ""
        topic_match = re.search(r"/torrent/(\d+)", href)
        if not topic_match:
            continue
        topic_id = topic_match.group(1)
        if topic_id in seen:
            continue
        seen.add(topic_id)
        title = title_link.get_text(" ", strip=True)[:500]
        if not title:
            continue

        magnet_link = row.select_one('a[href^="magnet:"]')
        magnet = str(magnet_link.get("href")).strip() if magnet_link else None
        if magnet:
            magnet = magnet.replace("&amp;", "&")
            if any(ord(ch) < 32 for ch in magnet):
                magnet = None
            else:
                magnet = magnet_with_title(magnet[:4000], title)
        download_link = row.select_one('a[href*="/download/"]')
        download_url = (
            is_http_url(urljoin(base, str(download_link.get("href"))), max_length=2000)
            if download_link and download_link.get("href")
            else None
        )

        size_text = cells[-2].get_text(" ", strip=True)
        seeders_el = cells[-1].select_one("span.green")
        leechers_el = cells[-1].select_one("span.red")
        seeders = _first_int(seeders_el.get_text(" ", strip=True) if seeders_el else "")
        leechers = _first_int(leechers_el.get_text(" ", strip=True) if leechers_el else "")
        published_at = parse_rutor_date(cells[0].get_text(" ", strip=True))

        releases.append(
            Release(
                id=f"rutor:{topic_id}",
                source="rutor",
                source_label="Rutor",
                title=title,
                url=is_http_url(urljoin(base, href), max_length=1000),
                magnet=magnet,
                download_url=download_url,
                info_hash=extract_info_hash(magnet),
                size_bytes=parse_size_to_bytes(size_text),
                seeders=seeders,
                leechers=leechers,
                published_at=published_at,
                quality=detect_quality(title),
                source_type=detect_source_type(title),
                group=detect_group(title),
                parsed=parse_release(title),
            )
        )
    return releases


def _first_int(text: str) -> int:
    match = re.search(r"\d+", (text or "").replace("\xa0", " "))
    return int(match.group(0)) if match else 0


def _is_cloudflare_challenge(html: str) -> bool:
    low = (html or "").lower()
    return "just a moment" in low or "cf-chl" in low or "challenge-platform" in low


_MEDIA_TYPES = ("series", "movie")
_CATEGORIES = ("russian", "foreign", "all")

_ANIMATION_GENRE_MARKERS = (
    "анимац",
    "мульт",
    "аниме",
    "animation",
    "animated",
    "anime",
    "cartoon",
)


def is_animation_metadata(metadata: dict[str, Any] | None) -> bool:
    """Detect cartoons/anime from a metadata card, details object or subscription metadata."""
    data = metadata or {}
    if not isinstance(data, dict):
        return False
    if data.get("is_animation") is True or data.get("animation") is True:
        return True
    if str(data.get("type") or "").strip().lower() in {"animated-series", "animated_series"}:
        return True
    genres: list[Any] = []
    for key in ("genres", "genre"):
        value = data.get(key)
        if isinstance(value, (list, tuple, set)):
            genres.extend(value)
        elif value:
            genres.append(value)
    for entry in genres:
        if isinstance(entry, dict):
            name = entry.get("name") or entry.get("genre") or entry.get("title") or ""
        else:
            name = entry
        low = str(name or "").strip().lower()
        if low and any(marker in low for marker in _ANIMATION_GENRE_MARKERS):
            return True
    return False


def rutor_category_ids(
    media_type: str | None = None,
    category: str | None = None,
    *,
    animation: bool = False,
) -> tuple[int, ...]:
    """Map the app's catalog filters to Rutor search category IDs.

    Rutor categories used here:
      1  — зарубежные фильмы
      4  — зарубежные сериалы
      5  — наши фильмы
      16 — наши сериалы
      7  — мультипликация (мультфильмы и мультсериалы)
      10 — аниме
      0  — любая категория (когда тип/категория не выбраны)

    Cartoons and animated series live in separate Rutor sections regardless of
    their country, so for animation we search categories 7 and 10 instead of
    the live-action movie/series sections.
    """
    if animation:
        return (7, 10)
    media = media_type if media_type in _MEDIA_TYPES else None
    cat = category if category in _CATEGORIES else None
    if cat is None or cat == "all":
        if media == "movie":
            return (1, 5)
        if media == "series":
            return (4, 16)
        return (0,)
    if cat == "russian":
        if media == "movie":
            return (5,)
        if media == "series":
            return (16,)
        return (5, 16)
    if cat == "foreign":
        if media == "movie":
            return (1,)
        if media == "series":
            return (4,)
        return (1, 4)
    return (0,)


def prowlarr_categories(media_type: str | None = None) -> str:
    """Prowlarr's Newznab categories: 2000 — Movies, 5000 — TV."""
    if media_type == "movie":
        return "2000"
    if media_type == "series":
        return "5000"
    return "2000,5000"


def infer_media_scope(
    metadata: dict[str, Any] | None,
    media_type: str | None = None,
) -> tuple[str | None, str | None]:
    """Return (media_type, category) for a metadata card or stored subscription."""
    data = metadata or {}
    media = data.get("media_type") or media_type
    media = media if media in _MEDIA_TYPES else None
    is_russian = data.get("is_russian")
    if not isinstance(is_russian, bool):
        language = str(data.get("original_language") or "").strip().lower()
        countries = data.get("origin_country") or data.get("production_countries") or []
        codes: set[str] = set()
        if isinstance(countries, (list, tuple, set)):
            for entry in countries:
                if isinstance(entry, dict):
                    code = entry.get("iso_3166_1") or entry.get("code") or entry.get("name")
                else:
                    code = entry
                if code:
                    codes.add(str(code).strip().upper())
        if "RU" in codes or language == "ru":
            is_russian = True
        elif language or codes:
            is_russian = False
        else:
            is_russian = None
    category = None if is_russian is None else ("russian" if is_russian else "foreign")
    return media, category


_RUTOR_GOOD_MIRRORS: dict[tuple[str, ...], str] = {}


def _rutor_candidates(base_url: str, mirrors: Iterable[str] | str | None = None) -> list[str]:
    raw_mirrors = parse_url_list(mirrors) if isinstance(mirrors, str) else list(mirrors or ())
    result: list[str] = []
    seen: set[str] = set()
    for item in [base_url, *raw_mirrors]:
        url = str(item or "").strip().rstrip("/")
        if not url or url in seen:
            continue
        seen.add(url)
        result.append(url)
    return result


class RutorProvider:
    name = "rutor"
    label = "Rutor"

    def __init__(
        self,
        base_url: str,
        mirrors: Iterable[str] | str | None = None,
        timeout: float = 20.0,
    ):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.candidates = _rutor_candidates(self.base_url, mirrors)
        self.mirrors = self.candidates[1:]
        self.timeout = timeout
        self.active_base_url: str | None = None

    async def _fetch_category(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        category_id: int,
        query: str,
    ) -> list[Release]:
        url = f"{base_url}/search/0/{category_id}/000/0/{quote(query, safe='')}"
        try:
            response = await http.get(
                url,
                headers={"User-Agent": USER_AGENT},
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError("Rutor не ответил вовремя") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"Не удалось подключиться к Rutor: {exc.__class__.__name__}") from exc
        if response.status_code == 403:
            raise ProviderError(
                "Rutor вернул ошибку 403 — вероятно, Cloudflare-проверка. Попробуйте другое зеркало или Prowlarr."
            )
        if response.status_code >= 400:
            raise ProviderError(f"Rutor ответил ошибкой {response.status_code}")
        html = response.text
        if _is_cloudflare_challenge(html):
            raise ProviderError(
                "Rutor закрыт Cloudflare-проверкой. Укажите рабочее зеркало в настройках или используйте Prowlarr."
            )
        return parse_rutor_html(html, base_url)

    async def search(
        self,
        query: str,
        client: httpx.AsyncClient | None = None,
        *,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> list[Release]:
        query = query.strip()
        if not query:
            return []
        if not self.candidates:
            raise ProviderError("Не указан адрес Rutor")
        category_ids = rutor_category_ids(media_type, category, animation=animation)
        cache_key = tuple(self.candidates)
        candidates = list(self.candidates)
        remembered = _RUTOR_GOOD_MIRRORS.get(cache_key)
        if remembered and remembered in candidates and candidates[0] != remembered:
            candidates.remove(remembered)
            candidates.insert(0, remembered)
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT})
        collected: list[Release] = []
        try:
            for category_id in category_ids:
                category_errors: list[tuple[str, ProviderError]] = []
                for index, base_url in enumerate(candidates):
                    try:
                        releases = await self._fetch_category(http, base_url, category_id, query)
                    except ProviderError as exc:
                        category_errors.append((base_url, exc))
                        logger.info("Rutor mirror %s failed: %s", base_url, exc)
                        continue
                    collected.extend(releases)
                    self.active_base_url = base_url
                    if len(self.candidates) > 1:
                        _RUTOR_GOOD_MIRRORS[cache_key] = base_url
                    if index:
                        candidates.pop(index)
                        candidates.insert(0, base_url)
                    break
                else:
                    if collected:
                        break
                    if len(category_errors) == 1:
                        raise category_errors[0][1]
                    details = "; ".join(f"{url} — {exc}" for url, exc in category_errors)
                    raise ProviderError(f"Rutor недоступен ни на одном зеркале: {details}")
            return dedupe_releases(collected)
        finally:
            if owns_client:
                await http.aclose()


# ---------------------------------------------------------------------------
# RuTracker (optional, requires login or browser cookies)
# ---------------------------------------------------------------------------

_RUTRACKER_MOVIE_RUSSIAN = (22, 941, 1666, 376, 106, 100, 312, 1940)
_RUTRACKER_MOVIE_FOREIGN = (
    7,
    187,
    2090,
    2221,
    2091,
    2092,
    2093,
    2200,
    1950,
    252,
    2540,
    934,
    505,
    212,
    2459,
    1235,
    166,
    101,
    313,
    1457,
)
_RUTRACKER_SERIES_RUSSIAN = (9, 81, 812, 920)
_RUTRACKER_SERIES_FOREIGN = (
    189,
    842,
    235,
    242,
    819,
    1531,
    721,
    1102,
    1120,
    1214,
    489,
    387,
    1359,
)
_RUTRACKER_CARTOON_MOVIE = (4, 84, 2343, 930, 2365, 1900, 2258, 521, 208, 539, 2183, 209, 484, 822, 181)
_RUTRACKER_CARTOON_SERIES = (921, 815, 816, 1460, 498)
_RUTRACKER_ANIME = (33, 1106, 1105, 599, 1389, 1391, 2491, 1277, 2544, 1642, 1390, 404)


def _unique_ids(*groups: Iterable[int]) -> tuple[int, ...]:
    result: list[int] = []
    seen: set[int] = set()
    for group in groups:
        for item in group:
            value = int(item)
            if value not in seen:
                seen.add(value)
                result.append(value)
    return tuple(result)


def rutracker_category_ids(
    media_type: str | None = None,
    category: str | None = None,
    *,
    animation: bool = False,
) -> tuple[int, ...]:
    """Map catalog filters to RuTracker forum IDs for the `f=` search parameter.

    Core forums used here:
      22  — Наше кино, 7 — Зарубежное кино, 4 — Мультфильмы,
      9 — Русские сериалы, 189 — Зарубежные сериалы,
      921 — Мультсериалы, 33 — Аниме.
    Subforums are included because RuTracker search filters by exact forum IDs.
    """
    media = media_type if media_type in _MEDIA_TYPES else None
    cat = category if category in _CATEGORIES else None
    if animation:
        if media == "movie":
            return _unique_ids(_RUTRACKER_CARTOON_MOVIE)
        if media == "series":
            return _unique_ids(_RUTRACKER_CARTOON_SERIES, _RUTRACKER_ANIME)
        return _unique_ids(_RUTRACKER_CARTOON_MOVIE, _RUTRACKER_CARTOON_SERIES, _RUTRACKER_ANIME)

    movie_groups: tuple[Iterable[int], ...]
    series_groups: tuple[Iterable[int], ...]
    if cat == "russian":
        movie_groups = (_RUTRACKER_MOVIE_RUSSIAN,)
        series_groups = (_RUTRACKER_SERIES_RUSSIAN,)
    elif cat == "foreign":
        movie_groups = (_RUTRACKER_MOVIE_FOREIGN,)
        series_groups = (_RUTRACKER_SERIES_FOREIGN,)
    else:
        movie_groups = (_RUTRACKER_MOVIE_RUSSIAN, _RUTRACKER_MOVIE_FOREIGN)
        series_groups = (_RUTRACKER_SERIES_RUSSIAN, _RUTRACKER_SERIES_FOREIGN)

    if media == "movie":
        return _unique_ids(*movie_groups)
    if media == "series":
        return _unique_ids(*series_groups)
    return _unique_ids(*movie_groups, *series_groups)


def _rutracker_wildcard_query(query: str) -> str:
    search = re.sub(r"[^a-zA-Zа-яА-ЯёЁ0-9]+", "%", query.strip())
    return search.replace("-", " ") or query.strip()


def _decode_rutracker_response(response: httpx.Response) -> str:
    raw = response.content
    encoding = ""
    try:
        encoding = response.charset_encoding or ""
    except Exception:  # pragma: no cover - defensive around malformed headers
        encoding = ""
    candidates: list[str] = []
    if encoding:
        candidates.append(encoding)
    candidates.extend(["utf-8", "cp1251"])
    for item in candidates:
        try:
            return raw.decode(item)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("cp1251", errors="replace")


def _parse_rutracker_date(row: Any) -> str | None:
    cell = row.select_one("td:nth-of-type(10)")
    if cell is not None:
        raw = str(cell.get("data-ts_text") or "").strip()
        if re.fullmatch(r"\d{9,11}", raw):
            try:
                return datetime.fromtimestamp(int(raw), tz=timezone.utc).isoformat(timespec="seconds")
            except (ValueError, OSError, OverflowError):
                pass
        parsed = parse_rutor_date(cell.get_text(" ", strip=True))
        if parsed:
            return parsed
    for candidate in row.select("td[data-ts_text]"):
        raw = str(candidate.get("data-ts_text") or "").strip()
        if re.fullmatch(r"\d{10}", raw):
            try:
                return datetime.fromtimestamp(int(raw), tz=timezone.utc).isoformat(timespec="seconds")
            except (ValueError, OSError, OverflowError):
                continue
    return None


def parse_rutracker_search_html(html: str, base_url: str) -> list[Release]:
    soup = BeautifulSoup(html, "html.parser")
    site = base_url.rstrip("/") + "/"
    forum_base = site + "forum/"
    releases: list[Release] = []
    seen: set[str] = set()

    for row in soup.select("table#tor-tbl tr"):
        title_link = row.select_one("td.t-title-col a.tLink, a.tLink, a[data-topic_id]")
        if title_link is None:
            continue
        href = str(title_link.get("href") or "")
        topic_id = str(title_link.get("data-topic_id") or "").strip()
        if not topic_id:
            match = re.search(r"[?&]t=(\d+)", href)
            if match:
                topic_id = match.group(1)
        if not topic_id or topic_id in seen:
            continue
        magnet_link = row.select_one('a[href^="magnet:"]')
        download_link = row.select_one("td.tor-size a.tr-dl, a.tr-dl")
        if download_link is None and magnet_link is None:
            continue
        seen.add(topic_id)
        title = title_link.get_text(" ", strip=True)[:500]
        if not title:
            continue

        magnet = None
        if magnet_link is not None:
            raw_magnet = str(magnet_link.get("href") or "").strip().replace("&amp;", "&")
            if raw_magnet.lower().startswith("magnet:") and not any(ord(ch) < 32 for ch in raw_magnet):
                magnet = magnet_with_title(raw_magnet[:4000], title)

        size_cell = row.select_one("td.tor-size")
        size_bytes = None
        if size_cell is not None:
            raw_size = str(size_cell.get("data-ts_text") or "").strip()
            if re.fullmatch(r"\d+", raw_size):
                size_bytes = int(raw_size)
            else:
                size_bytes = parse_size_to_bytes(size_cell.get_text(" ", strip=True))

        seeders_el = row.select_one("b.seedmed, td.seedmed, td:nth-of-type(7) b")
        if seeders_el is None:
            seeders_el = row.select_one("td:nth-of-type(7)")
        leechers_el = row.select_one("b.leechmed, td.leechmed, td:nth-of-type(8)")
        seeders = _first_int(seeders_el.get_text(" ", strip=True) if seeders_el else "")
        leechers = _first_int(leechers_el.get_text(" ", strip=True) if leechers_el else "")

        topic_url = is_http_url(
            urljoin(forum_base, href or f"viewtopic.php?t={topic_id}"), max_length=1000
        )
        if topic_url is None:
            topic_url = is_http_url(f"{forum_base}viewtopic.php?t={topic_id}", max_length=1000)
        releases.append(
            Release(
                id=f"rutracker:{topic_id}",
                source="rutracker",
                source_label="RuTracker",
                title=title,
                url=topic_url,
                magnet=magnet,
                download_url=None,
                info_hash=extract_info_hash(magnet),
                size_bytes=size_bytes,
                seeders=seeders,
                leechers=leechers,
                published_at=_parse_rutracker_date(row),
                quality=detect_quality(title),
                source_type=detect_source_type(title),
                group=detect_group(title),
                parsed=parse_release(title),
            )
        )
    return releases


def parse_rutracker_topic_magnet(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    link = (
        soup.select_one('table.attach a.magnet-link[href^="magnet:"]')
        or soup.select_one('a.magnet-link[href^="magnet:"]')
        or soup.select_one('a[href^="magnet:"]')
    )
    if link is None:
        return None
    raw = str(link.get("href") or "").strip().replace("&amp;", "&")
    if not raw.lower().startswith("magnet:") or any(ord(ch) < 32 for ch in raw):
        return None
    return raw[:4000]


def _rutracker_auth_error_message(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    node = soup.select_one("h4.warnColor1.tCenter.mrg_16, div.msg-main")
    return node.get_text(" ", strip=True)[:300] if node else ""


def _is_rutracker_login_page(response: httpx.Response, html: str) -> bool:
    if "login.php" in str(response.url):
        return True
    for item in response.history:
        location = str(item.headers.get("location") or "")
        if "login.php" in location:
            return True
    return bool(re.search(r'name=["\']login_username["\']', html))


def _rutracker_html_error(response: httpx.Response, html: str) -> ProviderError | None:
    cf_header = str(response.headers.get("cf-mitigated") or "").lower()
    if response.status_code == 403 or cf_header or _is_cloudflare_challenge(html):
        if response.status_code == 403 or cf_header or "just a moment" in html.lower() or "cf-chl" in html.lower() or "challenge-platform" in html.lower():
            message = (
                "RuTracker закрыт Cloudflare-проверкой. Укажите рабочее зеркало, "
                "Cookie из браузера или используйте Prowlarr."
            )
            return ProviderError(message)
    if response.status_code == 429:
        return ProviderError("RuTracker ограничил частоту запросов (429). Попробуйте позже.")
    if response.status_code >= 400:
        return ProviderError(f"RuTracker ответил ошибкой {response.status_code}")
    return None


def _parse_cookie_header(value: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in str(value or "").split(";"):
        if "=" not in part:
            continue
        key, raw_value = part.split("=", 1)
        key = key.strip()
        if key:
            cookies[key] = raw_value.strip()
    return cookies


def _build_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{key}={value}" for key, value in cookies.items())


_RUTRACKER_GOOD_MIRRORS: dict[tuple[str, ...], str] = {}


class RuTrackerProvider:
    name = "rutracker"
    label = "RuTracker"

    def __init__(
        self,
        base_url: str,
        mirrors: Iterable[str] | str | None = None,
        *,
        username: str = "",
        password: str = "",
        cookie: str = "",
        timeout: float = 20.0,
    ):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.candidates = _rutor_candidates(self.base_url, mirrors)
        self.mirrors = self.candidates[1:]
        self.username = str(username or "").strip()
        self.password = str(password or "")
        raw_cookie = str(cookie or "").strip()
        self.override_cookie = "".join(
            ch for ch in raw_cookie if ord(ch) >= 32 and ord(ch) != 127
        )
        self.timeout = timeout
        self.active_base_url: str | None = None
        self._cookies: dict[str, str] = {}

    @property
    def configured(self) -> bool:
        return bool(self.override_cookie or (self.username and self.password))

    def _cookie_for(self, base_url: str) -> str:
        return self._cookies.get(base_url) or self.override_cookie

    def _collect_cookies(self, base_url: str, response: httpx.Response) -> str:
        merged = _parse_cookie_header(self._cookie_for(base_url))
        for item in [*response.history, response]:
            for key, value in item.cookies.items():
                merged[key] = value
        header = _build_cookie_header(merged)
        if header:
            self._cookies[base_url] = header
        return header

    async def _request(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        request_headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        if headers:
            request_headers.update(headers)
        cookie = self._cookie_for(base_url)
        if cookie:
            request_headers["Cookie"] = cookie
        try:
            if method == "POST":
                return await http.post(url, headers=request_headers, content=content, timeout=self.timeout)
            return await http.get(url, headers=request_headers, timeout=self.timeout)
        except httpx.TimeoutException as exc:
            raise ProviderError("RuTracker не ответил вовремя") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"Не удалось подключиться к RuTracker: {exc.__class__.__name__}") from exc

    def _checked_html(self, response: httpx.Response) -> str:
        html = _decode_rutracker_response(response)
        error = _rutracker_html_error(response, html)
        if error is not None:
            raise error
        return html

    async def _login(self, http: httpx.AsyncClient, base_url: str) -> None:
        if not (self.username and self.password):
            raise ProviderError(
                "Сессия RuTracker недействительна. Укажите Cookie из браузера или логин и пароль в настройках."
            )
        login_url = f"{base_url}/forum/login.php"
        fields = {
            "login_username": self.username,
            "login_password": self.password,
            "login": "Login",
            "redirect": "index.php",
        }
        try:
            body = urlencode(fields, encoding="cp1251").encode("ascii")
        except UnicodeEncodeError as exc:
            raise ProviderError("Логин или пароль RuTracker содержат неподдерживаемые символы") from exc
        response = await self._request(
            http,
            base_url,
            "POST",
            login_url,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": login_url,
                "Origin": base_url,
            },
            content=body,
        )
        html = self._checked_html(response)
        cookie_header = self._collect_cookies(base_url, response)
        has_session = "bb_session=" in cookie_header
        logged_in_marker = 'id="logged-in-username"' in html or "id='logged-in-username'" in html
        login_form = bool(re.search(r'name=["\']login_username["\']', html))
        if not (logged_in_marker or (has_session and not login_form)):
            message = _rutracker_auth_error_message(html)
            if message:
                raise ProviderError(f"RuTracker отклонил вход: {message}")
            raise ProviderError(
                "RuTracker отклонил вход. Проверьте логин и пароль или укажите Cookie из браузера."
            )

    async def _get_html(self, http: httpx.AsyncClient, base_url: str, url: str) -> str:
        if not self._cookie_for(base_url):
            if self.username and self.password:
                await self._login(http, base_url)
            else:
                raise ProviderError("Укажите логин и пароль или Cookie RuTracker в настройках")
        response = await self._request(http, base_url, "GET", url)
        html = self._checked_html(response)
        if _is_rutracker_login_page(response, html):
            if self.username and self.password:
                await self._login(http, base_url)
                response = await self._request(http, base_url, "GET", url)
                html = self._checked_html(response)
                if not _is_rutracker_login_page(response, html):
                    return html
            raise ProviderError(
                "Сессия RuTracker недействительна или истекла. Обновите Cookie из браузера или проверьте логин и пароль."
            )
        return html

    async def _fetch_search(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        category_ids: tuple[int, ...],
        query: str,
    ) -> list[Release]:
        wildcard = _rutracker_wildcard_query(query)
        try:
            encoded = quote(wildcard, safe="", encoding="cp1251")
        except UnicodeEncodeError as exc:
            raise ProviderError("Поисковый запрос содержит символы, несовместимые с RuTracker") from exc
        params = [f"nm={encoded}"]
        if category_ids:
            params.append("f=" + ",".join(str(item) for item in category_ids))
        url = f"{base_url}/forum/tracker.php?{'&'.join(params)}"
        html = await self._get_html(http, base_url, url)
        return parse_rutracker_search_html(html, base_url)

    def _ordered_candidates(self, preferred_url: str | None = None) -> list[str]:
        candidates = list(self.candidates)
        cache_key = tuple(self.candidates)
        preferred = preferred_url or _RUTRACKER_GOOD_MIRRORS.get(cache_key)
        if preferred:
            for base in list(candidates):
                if preferred == base or (preferred_url and preferred_url.startswith(base)):
                    if preferred_url:
                        preferred = base
                    candidates.remove(base)
                    candidates.insert(0, base)
                    break
        return candidates

    async def search(
        self,
        query: str,
        client: httpx.AsyncClient | None = None,
        *,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> list[Release]:
        query = query.strip()
        if not query:
            return []
        if not self.candidates:
            raise ProviderError("Не указан адрес RuTracker")
        if not self.configured:
            raise ProviderError("RuTracker не настроен: укажите логин и пароль или Cookie")
        category_ids = rutracker_category_ids(media_type, category, animation=animation)
        candidates = self._ordered_candidates()
        cache_key = tuple(self.candidates)
        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        errors: list[tuple[str, ProviderError]] = []
        try:
            for index, base_url in enumerate(candidates):
                try:
                    releases = await self._fetch_search(http, base_url, category_ids, query)
                except ProviderError as exc:
                    errors.append((base_url, exc))
                    logger.info("RuTracker mirror %s failed: %s", base_url, exc)
                    continue
                self.active_base_url = base_url
                if len(self.candidates) > 1:
                    _RUTRACKER_GOOD_MIRRORS[cache_key] = base_url
                if index:
                    candidates.pop(index)
                    candidates.insert(0, base_url)
                return dedupe_releases(releases)
            if len(errors) == 1:
                raise errors[0][1]
            details = "; ".join(f"{url} — {exc}" for url, exc in errors)
            raise ProviderError(f"RuTracker недоступен ни на одном зеркале: {details}")
        finally:
            if owns_client:
                await http.aclose()

    async def resolve_magnet(
        self,
        topic_url: str,
        *,
        title: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> str:
        if not self.configured:
            raise ProviderError("RuTracker не настроен: укажите логин и пароль или Cookie")
        match = re.search(r"[?&]t=(\d+)", str(topic_url or ""))
        if not match:
            raise ProviderError("Не удалось определить тему RuTracker по ссылке")
        topic_id = match.group(1)
        if not self.candidates:
            raise ProviderError("Не указан адрес RuTracker")
        # Never request an arbitrary host supplied by a client: only configured
        # base/mirror URLs are allowed (SSRF protection).
        candidates = self._ordered_candidates(str(topic_url or ""))
        cache_key = tuple(self.candidates)
        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        errors: list[tuple[str, ProviderError]] = []
        try:
            for index, base_url in enumerate(candidates):
                url = f"{base_url}/forum/viewtopic.php?t={topic_id}"
                try:
                    html = await self._get_html(http, base_url, url)
                    magnet = parse_rutracker_topic_magnet(html)
                    if not magnet:
                        raise ProviderError("На странице темы RuTracker не найдена magnet-ссылка")
                except ProviderError as exc:
                    errors.append((base_url, exc))
                    logger.info("RuTracker topic via %s failed: %s", base_url, exc)
                    continue
                self.active_base_url = base_url
                if len(self.candidates) > 1:
                    _RUTRACKER_GOOD_MIRRORS[cache_key] = base_url
                if index:
                    candidates.pop(index)
                    candidates.insert(0, base_url)
                return magnet_with_title(magnet, title) or magnet
            if len(errors) == 1:
                raise errors[0][1]
            details = "; ".join(f"{url} — {exc}" for url, exc in errors)
            raise ProviderError(f"RuTracker недоступен ни на одном зеркале: {details}")
        finally:
            if owns_client:
                await http.aclose()


# ---------------------------------------------------------------------------
# MegaPeer (public, Russian tracker, lazy magnet resolution)
# ---------------------------------------------------------------------------

_MEGAPEER_GOOD_MIRRORS: dict[tuple[str, ...], str] = {}


def megapeer_category_ids(
    media_type: str | None = None,
    category: str | None = None,
    *,
    animation: bool = False,
) -> tuple[int, ...]:
    """Map catalog filters to MegaPeer category IDs.

    MegaPeer categories used here:
      79 — Наши фильмы
      80 — Зарубежные фильмы
      5  — Наши сериалы
      6  — Зарубежные сериалы
      76 — Мультипликация (мультфильмы и мультсериалы)

    MegaPeer does not merge multiple category IDs in one request (``cat=79,80``
    behaves like a single category), so every group is fetched separately.
    There is no separate anime section: animation is searched in category 76.
    """
    if animation:
        return (76,)
    media = media_type if media_type in _MEDIA_TYPES else None
    cat = category if category in _CATEGORIES else None
    if cat == "russian":
        if media == "movie":
            return (79,)
        if media == "series":
            return (5,)
        return (5, 79)
    if cat == "foreign":
        if media == "movie":
            return (80,)
        if media == "series":
            return (6,)
        return (6, 80)
    if media == "movie":
        return (79, 80)
    if media == "series":
        return (5, 6)
    return (5, 6, 79, 80)


def _clean_magnet_link(raw: Any) -> str | None:
    text = str(raw or "").strip().replace("&amp;", "&")
    if not text.lower().startswith("magnet:?") or any(ord(ch) < 32 for ch in text):
        return None
    return text[:4000]


def parse_megapeer_html(html: str, base_url: str) -> list[Release]:
    soup = BeautifulSoup(html, "html.parser")
    site = base_url.rstrip("/") + "/"
    releases: list[Release] = []
    seen: set[str] = set()
    for row in soup.select("tr.table_fon, tr.table_hl"):
        title_link = row.select_one('a.url[href*="/torrent/"]') or row.select_one(
            'a[href*="/torrent/"]'
        )
        if title_link is None:
            continue
        href = str(title_link.get("href") or "")
        match = re.search(r"/torrent/(\d+)", href)
        if not match:
            continue
        topic_id = match.group(1)
        if topic_id in seen:
            continue
        title = title_link.get_text(" ", strip=True)[:500]
        if not title:
            continue
        seen.add(topic_id)

        magnet = None
        magnet_link = row.select_one('a[href^="magnet:"]')
        if magnet_link is not None:
            raw_magnet = _clean_magnet_link(magnet_link.get("href"))
            if raw_magnet:
                magnet = magnet_with_title(raw_magnet, title)

        download_link = row.select_one('a[href^="/download/"], a[href*="/download/"]')
        download_url = None
        if download_link is not None and download_link.get("href"):
            download_url = is_http_url(
                urljoin(site, str(download_link.get("href"))), max_length=2000
            )

        cells = row.find_all("td", recursive=False)
        date_text = cells[0].get_text(" ", strip=True) if cells else ""
        size_text = cells[-2].get_text(" ", strip=True) if len(cells) >= 3 else ""
        seeders_el = row.select_one('font[color="#008000"]')
        leechers_el = row.select_one('font[color="#8b0000"]')
        seeders = _first_int(seeders_el.get_text(" ", strip=True) if seeders_el else "")
        leechers = _first_int(leechers_el.get_text(" ", strip=True) if leechers_el else "")

        topic_url = is_http_url(urljoin(site, href), max_length=1000)
        if topic_url is None:
            topic_url = is_http_url(f"{site}torrent/{topic_id}", max_length=1000)
        releases.append(
            Release(
                id=f"megapeer:{topic_id}",
                source="megapeer",
                source_label="MegaPeer",
                title=title,
                url=topic_url,
                magnet=magnet,
                download_url=download_url,
                info_hash=extract_info_hash(magnet),
                size_bytes=parse_size_to_bytes(size_text),
                seeders=seeders,
                leechers=leechers,
                published_at=parse_rutor_date(date_text),
                quality=detect_quality(title),
                source_type=detect_source_type(title),
                group=detect_group(title),
                parsed=parse_release(title),
            )
        )
    return releases


def parse_megapeer_topic_magnet(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    link = soup.select_one('a[href^="magnet:"]')
    return _clean_magnet_link(link.get("href")) if link is not None else None


class MegaPeerProvider:
    name = "megapeer"
    label = "MegaPeer"

    def __init__(
        self,
        base_url: str,
        mirrors: Iterable[str] | str | None = None,
        timeout: float = 20.0,
    ):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.candidates = _rutor_candidates(self.base_url, mirrors)
        self.mirrors = self.candidates[1:]
        self.timeout = timeout
        self.active_base_url: str | None = None
        # MegaPeer rate-limits bursts (429), while ProviderManager searches
        # several titles/queries concurrently. Serialize HTTP requests.
        self._lock = asyncio.Lock()

    def _ordered_candidates(self, preferred_url: str | None = None) -> list[str]:
        candidates = list(self.candidates)
        cache_key = tuple(self.candidates)
        preferred = preferred_url or _MEGAPEER_GOOD_MIRRORS.get(cache_key)
        if preferred:
            for base in list(candidates):
                if preferred == base or (preferred_url and preferred_url.startswith(base)):
                    if preferred_url:
                        preferred = base
                    candidates.remove(base)
                    candidates.insert(0, base)
                    break
        return candidates

    async def _get(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        url: str,
        *,
        allow_redirects: bool = True,
    ) -> httpx.Response:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        current = url
        response: httpx.Response | None = None
        for _ in range(4):
            try:
                async with self._lock:
                    response = await http.get(
                        current,
                        headers=headers,
                        timeout=self.timeout,
                        follow_redirects=False,
                    )
            except httpx.TimeoutException as exc:
                raise ProviderError("MegaPeer не ответил вовремя") from exc
            except httpx.HTTPError as exc:
                raise ProviderError(
                    f"Не удалось подключиться к MegaPeer: {exc.__class__.__name__}"
                ) from exc
            if response.is_redirect or response.status_code in {301, 302, 303, 307, 308}:
                location = str(response.headers.get("location") or "").strip()
                if not location or not allow_redirects:
                    return response
                next_url = urljoin(current, location)
                if urlparse(next_url).netloc != urlparse(base_url).netloc:
                    raise ProviderError("MegaPeer перенаправил на неожиданный адрес")
                current = next_url
                continue
            return response
        return response  # pragma: no cover - defensive for redirect loops

    def _checked_html(self, response: httpx.Response) -> str:
        html = _decode_rutracker_response(response)
        cf_header = str(response.headers.get("cf-mitigated") or "").lower()
        if response.status_code == 403 or cf_header or _is_cloudflare_challenge(html):
            raise ProviderError(
                "MegaPeer закрыт Cloudflare-проверкой. Попробуйте другое зеркало "
                "в настройках или используйте Prowlarr."
            )
        if response.status_code == 429:
            raise ProviderError("MegaPeer ограничил частоту запросов (429). Попробуйте позже.")
        if response.status_code >= 400:
            raise ProviderError(f"MegaPeer ответил ошибкой {response.status_code}")
        return html

    async def _fetch_category(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        category_id: int,
        query: str,
    ) -> list[Release]:
        encoded = quote(query, safe="", encoding="cp1251", errors="replace")
        url = f"{base_url}/browse.php?cat={category_id}&search={encoded}"
        response = await self._get(http, base_url, url, allow_redirects=False)
        if response.is_redirect or response.status_code in {301, 302, 303, 307, 308}:
            location = str(response.headers.get("location") or "").strip()
            if not location:
                return []
            target = urljoin(url, location)
            # MegaPeer redirects to a category-less search when a category has
            # no matches; following it would return unrelated sections (music,
            # books, etc.). Treat such redirect as an empty category result.
            if str(category_id) not in parse_qs(urlparse(target).query).get("cat", []):
                return []
            response = await self._get(http, base_url, target, allow_redirects=True)
        html = self._checked_html(response)
        return parse_megapeer_html(html, base_url)

    async def search(
        self,
        query: str,
        client: httpx.AsyncClient | None = None,
        *,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> list[Release]:
        query = query.strip()
        if not query:
            return []
        if not self.candidates:
            raise ProviderError("Не указан адрес MegaPeer")
        category_ids = megapeer_category_ids(media_type, category, animation=animation)
        candidates = self._ordered_candidates()
        cache_key = tuple(self.candidates)
        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        collected: list[Release] = []
        try:
            for category_id in category_ids:
                category_errors: list[tuple[str, ProviderError]] = []
                for index, base_url in enumerate(candidates):
                    try:
                        releases = await self._fetch_category(http, base_url, category_id, query)
                    except ProviderError as exc:
                        category_errors.append((base_url, exc))
                        logger.info("MegaPeer mirror %s failed: %s", base_url, exc)
                        continue
                    collected.extend(releases)
                    self.active_base_url = base_url
                    if len(self.candidates) > 1:
                        _MEGAPEER_GOOD_MIRRORS[cache_key] = base_url
                    if index:
                        candidates.pop(index)
                        candidates.insert(0, base_url)
                    break
                else:
                    if collected:
                        break
                    if len(category_errors) == 1:
                        raise category_errors[0][1]
                    details = "; ".join(f"{url} — {exc}" for url, exc in category_errors)
                    raise ProviderError(f"MegaPeer недоступен ни на одном зеркале: {details}")
            return dedupe_releases(collected)
        finally:
            if owns_client:
                await http.aclose()

    async def resolve_magnet(
        self,
        topic_url: str,
        *,
        title: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> str:
        match = re.search(r"/torrent/(\d+)", str(topic_url or ""))
        if not match:
            raise ProviderError("Не удалось определить раздачу MegaPeer по ссылке")
        if not self.candidates:
            raise ProviderError("Не указан адрес MegaPeer")
        topic_id = match.group(1)
        # Never request the host from a client-provided URL: only configured
        # base/mirror addresses are used (SSRF protection).
        candidates = self._ordered_candidates(str(topic_url or ""))
        cache_key = tuple(self.candidates)
        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        errors: list[tuple[str, ProviderError]] = []
        try:
            for index, base_url in enumerate(candidates):
                url = f"{base_url}/torrent/{topic_id}"
                try:
                    response = await self._get(http, base_url, url, allow_redirects=True)
                    html = self._checked_html(response)
                    magnet = parse_megapeer_topic_magnet(html)
                    if not magnet:
                        raise ProviderError("На странице раздачи MegaPeer не найдена magnet-ссылка")
                except ProviderError as exc:
                    errors.append((base_url, exc))
                    logger.info("MegaPeer torrent via %s failed: %s", base_url, exc)
                    continue
                self.active_base_url = base_url
                if len(self.candidates) > 1:
                    _MEGAPEER_GOOD_MIRRORS[cache_key] = base_url
                if index:
                    candidates.pop(index)
                    candidates.insert(0, base_url)
                return magnet_with_title(magnet, title) or magnet
            if len(errors) == 1:
                raise errors[0][1]
            details = "; ".join(f"{url} — {exc}" for url, exc in errors)
            raise ProviderError(f"MegaPeer недоступен ни на одном зеркале: {details}")
        finally:
            if owns_client:
                await http.aclose()


# ---------------------------------------------------------------------------
# TorrentGalaxy (public, magnet links in search results)
# ---------------------------------------------------------------------------

_TORRENTGALAXY_GOOD_MIRRORS: dict[tuple[str, ...], str] = {}
_TGX_VIDEO_CATEGORIES = {
    "movies",
    "tv",
    "tv shows",
    "anime",
    "documentaries",
    "docus",
    "bollywood",
}


def parse_torrentgalaxy_date(text: str | None) -> str | None:
    if not text:
        return None
    clean = re.sub(r"\s+", " ", text).strip()
    match = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})(?:\s+(\d{1,2}):(\d{2}))?", clean)
    if not match:
        return None
    day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if year < 100:
        year += 2000
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def parse_torrentgalaxy_html(html: str, base_url: str) -> list[Release]:
    soup = BeautifulSoup(html, "html.parser")
    site = base_url.rstrip("/") + "/"
    releases: list[Release] = []
    seen: set[str] = set()
    for row in soup.select("div.tgxtablerow"):
        category_link = row.select_one('a[href*="category:"]')
        if category_link is not None:
            category_name = category_link.get_text(" ", strip=True).lower()
            if category_name and category_name not in _TGX_VIDEO_CATEGORIES:
                continue
        title_link = row.select_one('a[href^="/post-detail/"][title]') or row.select_one(
            'a[href^="/post-detail/"]'
        )
        if title_link is None:
            continue
        href = str(title_link.get("href") or "")
        title = str(title_link.get("title") or title_link.get_text(" ", strip=True)).strip()[:500]
        if not title:
            continue
        post_match = re.search(r"/post-detail/([^/?#]+)", href)
        post_id = post_match.group(1) if post_match else ""
        if post_id and post_id in seen:
            continue

        magnet_link = row.select_one('a[href^="magnet:"]')
        magnet = _clean_magnet_link(magnet_link.get("href")) if magnet_link is not None else None
        if magnet:
            magnet = magnet_with_title(magnet, title)
        download_link = row.select_one(
            'a[href$=".torrent"], a[href*="itorrents.org/torrent/"]'
        )
        download_url = None
        if download_link is not None and download_link.get("href"):
            download_url = is_http_url(
                urljoin(site, str(download_link.get("href"))), max_length=2000
            )
        if not magnet and not download_url:
            continue
        if post_id:
            seen.add(post_id)

        cells = row.find_all("div", class_="tgxtablecell", recursive=False)
        size_text = ""
        if len(cells) > 7:
            size_text = cells[7].get_text(" ", strip=True)
        else:
            size_el = row.select_one("span.badge")
            size_text = size_el.get_text(" ", strip=True) if size_el else ""
        seeders, leechers = 0, 0
        stats_text = cells[10].get_text(" ", strip=True) if len(cells) > 10 else ""
        match = re.search(r"\[\s*(\d+)\s*/\s*(\d+)\s*\]", stats_text)
        if not match:
            stats_el = row.select_one('span[title="Seeders/Leechers"]')
            match = re.search(
                r"\[\s*(\d+)\s*/\s*(\d+)\s*\]",
                stats_el.get_text(" ", strip=True) if stats_el is not None else "",
            )
        if match:
            seeders, leechers = int(match.group(1)), int(match.group(2))
        date_el = row.select_one("small.added-date")
        date_text = date_el.get_text(" ", strip=True) if date_el is not None else (
            cells[11].get_text(" ", strip=True) if len(cells) > 11 else ""
        )
        info_hash = extract_info_hash(magnet)
        release_key = post_id or info_hash or hashlib.sha1(f"{title}|{magnet}".encode()).hexdigest()[:16]
        url = is_http_url(urljoin(site, href), max_length=1000) if href else None
        releases.append(
            Release(
                id=f"torrentgalaxy:{release_key}",
                source="torrentgalaxy",
                source_label="TorrentGalaxy",
                title=title,
                url=url,
                magnet=magnet,
                download_url=download_url,
                info_hash=info_hash,
                size_bytes=parse_size_to_bytes(size_text),
                seeders=seeders,
                leechers=leechers,
                published_at=parse_torrentgalaxy_date(date_text),
                quality=detect_quality(title),
                source_type=detect_source_type(title),
                group=detect_group(title),
                parsed=parse_release(title),
            )
        )
    return releases


class TorrentGalaxyProvider:
    name = "torrentgalaxy"
    label = "TorrentGalaxy"

    def __init__(
        self,
        base_url: str,
        mirrors: Iterable[str] | str | None = None,
        timeout: float = 20.0,
    ):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.candidates = _rutor_candidates(self.base_url, mirrors)
        self.mirrors = self.candidates[1:]
        self.timeout = timeout
        self.active_base_url: str | None = None

    def _ordered_candidates(self) -> list[str]:
        candidates = list(self.candidates)
        remembered = _TORRENTGALAXY_GOOD_MIRRORS.get(tuple(self.candidates))
        if remembered and remembered in candidates and candidates[0] != remembered:
            candidates.remove(remembered)
            candidates.insert(0, remembered)
        return candidates

    @staticmethod
    def _search_path(media_type: str | None, animation: bool) -> str:
        if animation:
            return "/get-posts/"
        if media_type == "movie":
            return "/get-posts/category:Movies/"
        if media_type == "series":
            return "/get-posts/category:TV/"
        return "/get-posts/"

    def _checked_html(self, response: httpx.Response) -> str:
        html = _decode_rutracker_response(response)
        if response.status_code == 403 or _is_cloudflare_challenge(html):
            raise ProviderError(
                "TorrentGalaxy закрыт Cloudflare/JS-проверкой. Попробуйте другое зеркало "
                "в настройках или используйте Prowlarr."
            )
        if response.status_code == 429:
            raise ProviderError("TorrentGalaxy ограничил частоту запросов (429). Попробуйте позже.")
        if response.status_code >= 400:
            raise ProviderError(f"TorrentGalaxy ответил ошибкой {response.status_code}")
        low = html.lower()
        if "tgok" in low and "tgxtablerow" not in low and len(html) < 5000:
            raise ProviderError(
                "TorrentGalaxy вернул JS-проверку вместо результатов. Попробуйте другое зеркало."
            )
        return html

    async def search(
        self,
        query: str,
        client: httpx.AsyncClient | None = None,
        *,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> list[Release]:
        del category
        query = query.strip()
        if not query:
            return []
        if not self.candidates:
            raise ProviderError("Не указан адрес TorrentGalaxy")
        candidates = self._ordered_candidates()
        cache_key = tuple(self.candidates)
        path = self._search_path(media_type, animation)
        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        errors: list[tuple[str, ProviderError]] = []
        try:
            for index, base_url in enumerate(candidates):
                url = f"{base_url}{path}"
                try:
                    try:
                        response = await http.get(
                            url,
                            params={"keywords": query, "page": "1"},
                            headers={
                                "User-Agent": USER_AGENT,
                                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                                "Cookie": "tgok=1",
                            },
                            timeout=self.timeout,
                        )
                    except httpx.TimeoutException as exc:
                        raise ProviderError("TorrentGalaxy не ответил вовремя") from exc
                    except httpx.HTTPError as exc:
                        raise ProviderError(
                            f"Не удалось подключиться к TorrentGalaxy: {exc.__class__.__name__}"
                        ) from exc
                    html = self._checked_html(response)
                    releases = parse_torrentgalaxy_html(html, base_url)
                except ProviderError as exc:
                    errors.append((base_url, exc))
                    logger.info("TorrentGalaxy mirror %s failed: %s", base_url, exc)
                    continue
                self.active_base_url = base_url
                if len(self.candidates) > 1:
                    _TORRENTGALAXY_GOOD_MIRRORS[cache_key] = base_url
                if index:
                    candidates.pop(index)
                    candidates.insert(0, base_url)
                return dedupe_releases(releases)
            if len(errors) == 1:
                raise errors[0][1]
            details = "; ".join(f"{url} — {exc}" for url, exc in errors)
            raise ProviderError(f"TorrentGalaxy недоступен ни на одном зеркале: {details}")
        finally:
            if owns_client:
                await http.aclose()


# ---------------------------------------------------------------------------
# The Pirate Bay (public JSON API apibay.org)
# ---------------------------------------------------------------------------

_PIRATEBAY_GOOD_MIRRORS: dict[tuple[str, ...], str] = {}
_PIRATEBAY_TV_CATEGORIES = {205, 208, 212}
_PIRATEBAY_MOVIE_CATEGORIES = {201, 202, 207, 209, 210, 211}
_PIRATEBAY_TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.moeking.me:6969/announce",
)


def _piratebay_magnet(info_hash: str, name: str) -> str:
    parts = [
        f"xt=urn:btih:{info_hash}",
        f"dn={quote(name, safe='')}",
    ]
    parts.extend(f"tr={quote(tracker, safe='')}" for tracker in _PIRATEBAY_TRACKERS)
    return "magnet:?" + "&".join(parts)


def parse_piratebay_results(
    items: Any,
    base_url: str = "https://apibay.org",
    *,
    media_type: str | None = None,
) -> list[Release]:
    del base_url
    if not isinstance(items, list):
        raise ProviderError("Pirate Bay вернул неожиданный формат ответа")
    releases: list[Release] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        release_id = str(item.get("id") or "").strip()
        if not release_id or release_id == "0":
            continue
        name = unescape(str(item.get("name") or "")).strip()
        if not name or name.lower() == "no results returned":
            continue
        info_hash = str(item.get("info_hash") or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9]{32,40}", info_hash):
            continue
        try:
            category = int(str(item.get("category") or "").strip())
        except (TypeError, ValueError):
            category = 0
        if media_type == "movie" and category not in _PIRATEBAY_MOVIE_CATEGORIES:
            continue
        if media_type == "series" and category not in _PIRATEBAY_TV_CATEGORIES:
            continue
        if media_type not in _MEDIA_TYPES and category not in (
            _PIRATEBAY_MOVIE_CATEGORIES | _PIRATEBAY_TV_CATEGORIES
        ):
            continue
        try:
            size_bytes = int(str(item.get("size") or "").strip()) or None
        except (TypeError, ValueError):
            size_bytes = None
        try:
            seeders = max(0, int(str(item.get("seeders") or "0").strip()))
        except (TypeError, ValueError):
            seeders = 0
        try:
            leechers = max(0, int(str(item.get("leechers") or "0").strip()))
        except (TypeError, ValueError):
            leechers = 0
        published_at = None
        try:
            added = int(str(item.get("added") or "").strip())
        except (TypeError, ValueError):
            added = 0
        if added > 0:
            try:
                published_at = datetime.fromtimestamp(added, tz=timezone.utc).isoformat(
                    timespec="seconds"
                )
            except (ValueError, OSError, OverflowError):
                published_at = None
        title = name[:500]
        magnet = magnet_with_title(_piratebay_magnet(info_hash, title), title)
        releases.append(
            Release(
                id=f"piratebay:{release_id}",
                source="piratebay",
                source_label="The Pirate Bay",
                title=title,
                url=None,
                magnet=magnet,
                download_url=None,
                info_hash=info_hash,
                size_bytes=size_bytes,
                seeders=seeders,
                leechers=leechers,
                published_at=published_at,
                quality=detect_quality(title),
                source_type=detect_source_type(title),
                group=detect_group(title),
                parsed=parse_release(title),
            )
        )
    return releases


class PirateBayProvider:
    name = "piratebay"
    label = "Pirate Bay"

    def __init__(
        self,
        base_url: str,
        mirrors: Iterable[str] | str | None = None,
        timeout: float = 20.0,
    ):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.candidates = _rutor_candidates(self.base_url, mirrors)
        self.mirrors = self.candidates[1:]
        self.timeout = timeout
        self.active_base_url: str | None = None

    def _ordered_candidates(self) -> list[str]:
        candidates = list(self.candidates)
        remembered = _PIRATEBAY_GOOD_MIRRORS.get(tuple(self.candidates))
        if remembered and remembered in candidates and candidates[0] != remembered:
            candidates.remove(remembered)
            candidates.insert(0, remembered)
        return candidates

    async def search(
        self,
        query: str,
        client: httpx.AsyncClient | None = None,
        *,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> list[Release]:
        del category, animation
        query = query.strip()
        if not query:
            return []
        if not self.candidates:
            raise ProviderError("Не указан адрес Pirate Bay")
        candidates = self._ordered_candidates()
        cache_key = tuple(self.candidates)
        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        errors: list[tuple[str, ProviderError]] = []
        try:
            for index, base_url in enumerate(candidates):
                url = f"{base_url}/q.php"
                try:
                    try:
                        response = await http.get(
                            url,
                            params={"q": query, "cat": "200"},
                            headers={
                                "User-Agent": USER_AGENT,
                                "Accept": "application/json",
                            },
                            timeout=self.timeout,
                        )
                    except httpx.TimeoutException as exc:
                        raise ProviderError("Pirate Bay не ответил вовремя") from exc
                    except httpx.HTTPError as exc:
                        raise ProviderError(
                            f"Не удалось подключиться к Pirate Bay: {exc.__class__.__name__}"
                        ) from exc
                    if response.status_code == 403 or _is_cloudflare_challenge(response.text):
                        raise ProviderError(
                            "Pirate Bay закрыт Cloudflare-проверкой. Попробуйте другое зеркало "
                            "в настройках или используйте Prowlarr."
                        )
                    if response.status_code == 429:
                        raise ProviderError(
                            "Pirate Bay ограничил частоту запросов (429). Попробуйте позже."
                        )
                    if response.status_code >= 400:
                        raise ProviderError(
                            f"Pirate Bay ответил ошибкой {response.status_code}"
                        )
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        raise ProviderError("Pirate Bay вернул не JSON") from exc
                    releases = parse_piratebay_results(
                        payload, base_url, media_type=media_type
                    )
                except ProviderError as exc:
                    errors.append((base_url, exc))
                    logger.info("Pirate Bay mirror %s failed: %s", base_url, exc)
                    continue
                self.active_base_url = base_url
                if len(self.candidates) > 1:
                    _PIRATEBAY_GOOD_MIRRORS[cache_key] = base_url
                if index:
                    candidates.pop(index)
                    candidates.insert(0, base_url)
                return dedupe_releases(releases)
            if len(errors) == 1:
                raise errors[0][1]
            details = "; ".join(f"{url} — {exc}" for url, exc in errors)
            raise ProviderError(f"Pirate Bay недоступен ни на одном зеркале: {details}")
        finally:
            if owns_client:
                await http.aclose()


# ---------------------------------------------------------------------------
# Prowlarr (optional)
# ---------------------------------------------------------------------------


def parse_prowlarr_results(items: Any) -> list[Release]:
    if not isinstance(items, list):
        raise ProviderError("Prowlarr вернул неожиданный формат ответа")
    releases: list[Release] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        protocol = str(item.get("protocol") or "torrent").lower()
        if protocol != "torrent":
            continue
        title = str(item.get("title") or "").strip()[:500]
        if not title:
            continue
        info_hash = str(item.get("infoHash") or "").strip().lower() or None
        raw_magnet = str(item.get("magnetUrl") or "").strip()
        raw_guid = str(item.get("guid") or "").strip()
        raw_download = str(item.get("downloadUrl") or "").strip()
        magnet = None
        for candidate in (raw_magnet, raw_guid):
            if candidate.lower().startswith("magnet:") and not any(ord(ch) < 32 for ch in candidate):
                magnet = candidate[:4000]
                break
        if not info_hash:
            info_hash = extract_info_hash(magnet)
        if not magnet and info_hash:
            magnet = f"magnet:?xt=urn:btih:{info_hash}&dn={quote(title)}"
        elif magnet:
            magnet = magnet_with_title(magnet, title)
        download_url = is_http_url(raw_download, max_length=2000) or is_http_url(raw_magnet, max_length=2000)
        if not magnet and not download_url:
            download_url = is_http_url(raw_guid, max_length=2000)
        if not magnet and not download_url:
            continue
        info_url = is_http_url(item.get("infoUrl"), max_length=1000) or is_http_url(raw_guid, max_length=1000) or ""
        indexer = str(item.get("indexer") or "Prowlarr").strip()
        indexer_id = item.get("indexerId")
        if info_hash:
            release_id = f"prowlarr:{info_hash}"
        else:
            digest = hashlib.sha1(f"{indexer_id}|{title}|{download_url or magnet}".encode()).hexdigest()[:20]
            release_id = f"prowlarr:{digest}"
        try:
            seeders = max(0, int(item.get("seeders") or 0))
            leechers = max(0, int(item.get("leechers") or 0))
            size_bytes = int(item.get("size") or 0) or None
        except (TypeError, ValueError):
            seeders, leechers, size_bytes = 0, 0, None
        releases.append(
            Release(
                id=release_id,
                source="prowlarr",
                source_label=f"Prowlarr · {indexer}"[:80],
                title=title,
                url=info_url or None,
                magnet=magnet,
                download_url=download_url,
                info_hash=info_hash,
                size_bytes=size_bytes,
                seeders=seeders,
                leechers=leechers,
                published_at=_prowlarr_date(item.get("publishDate")),
                quality=detect_quality(title),
                source_type=detect_source_type(title),
                group=detect_group(title),
                parsed=parse_release(title),
            )
        )
    return releases


class ProwlarrProvider:
    name = "prowlarr"
    label = "Prowlarr"

    def __init__(self, base_url: str, api_key: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    async def search(
        self,
        query: str,
        client: httpx.AsyncClient | None = None,
        *,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> list[Release]:
        query = query.strip()
        if not query:
            return []
        # Prowlarr categories are type-based only; country is filtered by title,
        # and cartoons/anime stay inside the Movies/TV categories.
        del category, animation
        url = f"{self.base_url}/api/v1/search"
        params = {
            "query": query,
            "type": "search",
            "categories": prowlarr_categories(media_type),
            "limit": "100",
        }
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=self.timeout, follow_redirects=True)
        try:
            response = await http.get(
                url,
                params=params,
                headers={"X-Api-Key": self.api_key, "Accept": "application/json", "User-Agent": USER_AGENT},
            )
            if response.status_code == 401:
                raise ProviderError("Prowlarr отклонил API-ключ (401)")
            if response.status_code == 404:
                raise ProviderError("Prowlarr не найден по указанному адресу (404)")
            if response.status_code >= 400:
                raise ProviderError(f"Prowlarr ответил ошибкой {response.status_code}")
            try:
                payload = response.json()
            except ValueError as exc:
                raise ProviderError("Prowlarr вернул не JSON") from exc
            return parse_prowlarr_results(payload)
        except httpx.TimeoutException as exc:
            raise ProviderError("Prowlarr не ответил вовремя") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"Не удалось подключиться к Prowlarr: {exc.__class__.__name__}") from exc
        finally:
            if owns_client:
                await http.aclose()


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


@dataclass
class SearchOutcome:
    releases: list[Release] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_public(self) -> dict[str, Any]:
        return {
            "results": [release.to_public() for release in self.releases],
            "warnings": self.warnings,
            "providers": self.providers,
        }


def _dedupe_key(release: Release) -> str:
    if release.info_hash:
        return f"hash:{release.info_hash.lower()}"
    if release.source == "rutor":
        return f"id:{release.id}"
    return f"id:{release.id}"


def _setting_enabled(cfg: dict[str, Any], key: str) -> bool:
    value = cfg.get(key, True)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "да"}
    return bool(value)


def dedupe_releases(releases: Iterable[Release]) -> list[Release]:
    best: dict[str, Release] = {}
    for release in releases:
        key = _dedupe_key(release)
        current = best.get(key)
        if current is None or release.score > current.score:
            best[key] = release
    return list(best.values())


class ProviderManager:
    def __init__(self, settings: SettingsService, cache: ResponseCache | None = None):
        self.settings = settings
        self.cache = cache
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    @staticmethod
    def _provider_fingerprint(name: str, provider: Any) -> str:
        candidates = list(getattr(provider, "candidates", None) or [])
        payload: dict[str, Any] = {
            "name": name,
            "base": str(getattr(provider, "base_url", "") or ""),
            "candidates": candidates,
        }
        if name == "rutracker":
            creds = (
                f"{getattr(provider, 'username', '')}\0"
                f"{getattr(provider, 'password', '')}\0"
                f"{getattr(provider, 'override_cookie', '')}"
            )
            payload["auth"] = hashlib.sha256(creds.encode("utf-8")).hexdigest()[:16]
        elif name == "prowlarr":
            payload["key"] = hashlib.sha256(
                str(getattr(provider, "api_key", "") or "").encode("utf-8")
            ).hexdigest()[:16]
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _search_cache_key(
        self,
        name: str,
        provider: Any,
        query: str,
        *,
        media_type: str | None,
        category: str | None,
        animation: bool,
    ) -> str:
        fingerprint = self._provider_fingerprint(name, provider)
        query_norm = " ".join((query or "").strip().casefold().split())
        return (
            f"search:v1:{name}:{fingerprint}:{query_norm}:"
            f"{media_type or ''}:{category or ''}:{int(bool(animation))}"
        )

    def _magnet_cache_key(self, release: Release, provider: Any, topic_url: str) -> str:
        fingerprint = self._provider_fingerprint(release.source, provider)
        digest = hashlib.sha256(str(topic_url).encode("utf-8")).hexdigest()[:24]
        return f"magnet:v1:{release.source}:{fingerprint}:{digest}"

    @staticmethod
    def _decode_provider_cache(value: Any, name: str) -> list[Release]:
        if not isinstance(value, dict):
            raise ValueError("corrupted provider cache entry")
        if value.get("status") == "error":
            raise ProviderError(str(value.get("message") or f"{name}: ошибка поиска"))
        releases: list[Release] = []
        for item in value.get("releases") or []:
            if not isinstance(item, dict):
                continue
            try:
                releases.append(release_from_public(item))
            except (ValueError, TypeError):
                continue
        return releases

    @staticmethod
    def _decode_magnet_cache(value: Any, label: str) -> str:
        if isinstance(value, str):
            if value.lower().startswith("magnet:"):
                return value
            raise ValueError("corrupted magnet cache entry")
        if isinstance(value, dict) and value.get("status") == "error":
            raise ProviderError(str(value.get("message") or f"{label}: ошибка получения magnet"))
        raise ValueError("corrupted magnet cache entry")

    @staticmethod
    def _rutracker_provider(cfg: dict[str, Any]) -> RuTrackerProvider | None:
        base = str(cfg.get("rutracker_base_url") or "").strip()
        username = str(cfg.get("rutracker_username") or "").strip()
        password = str(cfg.get("rutracker_password") or "")
        cookie = str(cfg.get("rutracker_cookie") or "").strip()
        if not base or not (cookie or (username and password)):
            return None
        return RuTrackerProvider(
            base,
            cfg.get("rutracker_mirrors"),
            username=username,
            password=password,
            cookie=cookie,
        )

    @staticmethod
    def _megapeer_provider(cfg: dict[str, Any]) -> MegaPeerProvider | None:
        if not _setting_enabled(cfg, "megapeer_enabled"):
            return None
        base = str(cfg.get("megapeer_base_url") or "").strip()
        if not base:
            return None
        return MegaPeerProvider(base, cfg.get("megapeer_mirrors"))

    @staticmethod
    def _torrentgalaxy_provider(cfg: dict[str, Any]) -> TorrentGalaxyProvider | None:
        if not _setting_enabled(cfg, "torrentgalaxy_enabled"):
            return None
        base = str(cfg.get("torrentgalaxy_base_url") or "").strip()
        if not base:
            return None
        return TorrentGalaxyProvider(base, cfg.get("torrentgalaxy_mirrors"))

    @staticmethod
    def _piratebay_provider(cfg: dict[str, Any]) -> PirateBayProvider | None:
        if not _setting_enabled(cfg, "piratebay_enabled"):
            return None
        base = str(cfg.get("piratebay_base_url") or "").strip()
        if not base:
            return None
        return PirateBayProvider(base, cfg.get("piratebay_mirrors"))

    @classmethod
    def _public_providers(cls, cfg: dict[str, Any]) -> list[tuple[str, Any]]:
        providers: list[tuple[str, Any]] = [
            ("rutor", RutorProvider(cfg["rutor_base_url"], cfg.get("rutor_mirrors")))
        ]
        rutracker = cls._rutracker_provider(cfg)
        if rutracker is not None:
            providers.append(("rutracker", rutracker))
        for name, factory in (
            ("megapeer", cls._megapeer_provider),
            ("torrentgalaxy", cls._torrentgalaxy_provider),
            ("piratebay", cls._piratebay_provider),
        ):
            provider = factory(cfg)
            if provider is not None:
                providers.append((name, provider))
        if cfg.get("prowlarr_url") and cfg.get("prowlarr_api_key"):
            providers.append(
                ("prowlarr", ProwlarrProvider(cfg["prowlarr_url"], cfg["prowlarr_api_key"]))
            )
        return providers

    async def resolve_magnet(
        self,
        release: Release,
        *,
        timeout: float | None = None,
    ) -> str:
        cfg = self.settings.effective()
        topic_url = release.url or release.download_url or ""
        if release.source == "rutracker":
            provider: Any = self._rutracker_provider(cfg)
            if provider is None:
                raise ProviderError("RuTracker не настроен: укажите логин и пароль или Cookie")
        elif release.source == "megapeer":
            provider = self._megapeer_provider(cfg)
            if provider is None:
                raise ProviderError("MegaPeer отключён или не указан адрес MegaPeer")
        else:
            raise ProviderError(
                f"Источник «{release.source}» не поддерживает получение magnet по ссылке темы"
            )
        if timeout is not None:
            provider.timeout = timeout
        if self.cache is None or not topic_url:
            return await provider.resolve_magnet(topic_url, title=release.title)

        label = release.source_label or release.source
        key = self._magnet_cache_key(release, provider, topic_url)
        entry = self.cache.get_entry(key, ttl_seconds=MAGNET_CACHE_SECONDS)
        stale_magnet: str | None = None
        if entry is not None:
            value, fresh = entry
            if fresh:
                try:
                    return self._decode_magnet_cache(value, label)
                except ProviderError:
                    raise
                except ValueError:
                    pass
            elif isinstance(value, str) and value.lower().startswith("magnet:"):
                stale_magnet = value

        async def _fetch() -> str:
            try:
                magnet = await provider.resolve_magnet(topic_url, title=release.title)
            except Exception as exc:
                message = str(exc) if isinstance(exc, ProviderError) else f"{label}: {exc.__class__.__name__}"
                if stale_magnet is not None:
                    self.cache.set(
                        key,
                        stale_magnet,
                        ERROR_CACHE_SECONDS,
                        stale_seconds=max(MAGNET_CACHE_SECONDS, ERROR_CACHE_SECONDS),
                    )
                    logger.info("Serving cached magnet for %s after refresh failure: %s", label, message)
                    return stale_magnet
                self.cache.set(
                    key,
                    {"status": "error", "message": message},
                    ERROR_CACHE_SECONDS,
                    stale_seconds=ERROR_CACHE_SECONDS,
                )
                raise
            if not isinstance(magnet, str) or not magnet.lower().startswith("magnet:"):
                raise ProviderError(f"{label}: источник вернул некорректную magnet-ссылку")
            self.cache.set(
                key,
                magnet,
                MAGNET_CACHE_SECONDS,
                stale_seconds=MAGNET_CACHE_SECONDS,
            )
            return magnet

        try:
            return await single_flight(self._inflight, key, _fetch)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"{label}: не удалось получить magnet ({exc.__class__.__name__})") from exc

    async def search(
        self,
        queries: str | Iterable[str],
        *,
        timeout: float | None = None,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> SearchOutcome:
        if isinstance(queries, str):
            query_list = [queries]
        else:
            query_list = list(queries)
        media_type = media_type if media_type in _MEDIA_TYPES else None
        category = category if category in _CATEGORIES else None
        animation = bool(animation)
        cleaned: list[str] = []
        seen_queries: set[str] = set()
        for q in query_list:
            q = (q or "").strip()
            key = q.lower()
            if q and key not in seen_queries:
                seen_queries.add(key)
                cleaned.append(q)
        cfg = self.settings.effective()
        if not cleaned:
            statuses: dict[str, dict[str, Any]] = {
                name: {"configured": True, "ok": True, "count": 0}
                for name, _ in self._public_providers(cfg)
            }
            return SearchOutcome(providers=statuses)

        providers = self._public_providers(cfg)
        cache = self.cache
        search_ttl = (
            cache_ttl_seconds(self.settings, "search_cache_minutes", 60)
            if cache is not None
            else 0.0
        )

        outcome = SearchOutcome()
        statuses: dict[str, dict[str, Any]] = {
            name: {"configured": True, "ok": True, "count": 0} for name, _ in providers
        }
        warning_messages: set[str] = set()

        async with httpx.AsyncClient(
            timeout=timeout or 25.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        ) as client:
            tasks = []
            for query in cleaned:
                for name, provider in providers:
                    tasks.append(
                        (
                            name,
                            self._run_provider_cached(
                                name,
                                provider,
                                query,
                                client,
                                cache=cache,
                                search_ttl=search_ttl,
                                media_type=media_type,
                                category=category,
                                animation=animation,
                            ),
                        )
                    )
            results = await asyncio.gather(*(task for _, task in tasks), return_exceptions=True)

        collected: list[Release] = []
        for (name, _), result in zip(tasks, results):
            if isinstance(result, Exception):
                status = statuses[name]
                status["ok"] = False
                message = str(result) if isinstance(result, ProviderError) else f"{name}: {result.__class__.__name__}"
                status["error"] = message
                if message not in warning_messages:
                    warning_messages.add(message)
                    outcome.warnings.append({"source": name, "message": message})
                continue
            collected.extend(result)

        outcome.releases = sorted(dedupe_releases(collected), key=lambda r: r.score, reverse=True)
        for name in statuses:
            statuses[name]["count"] = sum(1 for r in outcome.releases if r.source == name)
        outcome.providers = statuses
        return outcome

    async def _run_provider_cached(
        self,
        name: str,
        provider: Any,
        query: str,
        client: httpx.AsyncClient,
        *,
        cache: ResponseCache | None,
        search_ttl: float,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> list[Release]:
        if cache is None or search_ttl <= 0:
            return await self._run_provider(
                name,
                provider,
                query,
                client,
                media_type=media_type,
                category=category,
                animation=animation,
            )
        key = self._search_cache_key(
            name,
            provider,
            query,
            media_type=media_type,
            category=category,
            animation=animation,
        )
        stale_payload: dict[str, Any] | None = None
        entry = cache.get_entry(key, ttl_seconds=search_ttl)
        if entry is not None:
            value, fresh = entry
            if fresh:
                try:
                    return self._decode_provider_cache(value, name)
                except ProviderError:
                    raise
                except ValueError:
                    stale_payload = None
            elif isinstance(value, dict) and value.get("status") == "ok":
                stale_payload = value

        async def _fetch() -> list[Release]:
            try:
                releases = await self._run_provider(
                    name,
                    provider,
                    query,
                    client,
                    media_type=media_type,
                    category=category,
                    animation=animation,
                )
            except Exception as exc:
                message = (
                    str(exc) if isinstance(exc, ProviderError) else f"{name}: {exc.__class__.__name__}"
                )
                if stale_payload is not None:
                    cache.set(
                        key,
                        stale_payload,
                        min(search_ttl, ERROR_CACHE_SECONDS),
                        stale_seconds=max(DEFAULT_STALE_RETENTION_SECONDS, search_ttl),
                    )
                    logger.warning(
                        "Provider %s failed for %r, serving cached results: %s",
                        name,
                        query,
                        message,
                    )
                    return self._decode_provider_cache(stale_payload, name)
                cache.set(
                    key,
                    {"status": "error", "message": message},
                    min(search_ttl, ERROR_CACHE_SECONDS),
                    stale_seconds=ERROR_CACHE_SECONDS,
                )
                raise
            payload = {"status": "ok", "releases": [r.to_public() for r in releases]}
            ttl = search_ttl
            if not releases:
                ttl = min(search_ttl, EMPTY_SEARCH_CACHE_SECONDS)
            cache.set(
                key,
                payload,
                ttl,
                stale_seconds=max(DEFAULT_STALE_RETENTION_SECONDS, search_ttl),
            )
            return releases

        return await single_flight(self._inflight, key, _fetch)

    @staticmethod
    async def _run_provider(
        name: str,
        provider: Any,
        query: str,
        client: httpx.AsyncClient,
        *,
        media_type: str | None = None,
        category: str | None = None,
        animation: bool = False,
    ) -> list[Release]:
        scope: dict[str, Any] = {}
        if media_type is not None:
            scope["media_type"] = media_type
        if category is not None:
            scope["category"] = category
        if animation:
            scope["animation"] = True
        try:
            if scope:
                return await provider.search(query, client=client, **scope)
            return await provider.search(query, client=client)
        except ProviderError:
            raise
        except Exception as exc:  # defensive: a broken parser must not kill the whole search
            logger.exception("Provider %s failed for query %r", name, query)
            raise ProviderError(f"{provider.label}: внутренняя ошибка поиска ({exc.__class__.__name__})") from exc
