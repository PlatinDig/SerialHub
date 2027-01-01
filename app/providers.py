from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Iterable
from urllib.parse import quote, urljoin

import httpx
from bs4 import BeautifulSoup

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
    if not magnet and not download_url:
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
        digest = hashlib.sha1(f"{source}|{title}|{download_url or magnet}".encode()).hexdigest()[:20]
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
        url=is_http_url(payload.get("url"), max_length=1000),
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


def dedupe_releases(releases: Iterable[Release]) -> list[Release]:
    best: dict[str, Release] = {}
    for release in releases:
        key = _dedupe_key(release)
        current = best.get(key)
        if current is None or release.score > current.score:
            best[key] = release
    return list(best.values())


class ProviderManager:
    def __init__(self, settings: SettingsService):
        self.settings = settings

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
        if not cleaned:
            return SearchOutcome(providers={"rutor": {"configured": True, "ok": True, "count": 0}})

        cfg = self.settings.effective()
        rutor = RutorProvider(cfg["rutor_base_url"], cfg.get("rutor_mirrors"))
        providers: list[tuple[str, Any]] = [("rutor", rutor)]
        if cfg.get("prowlarr_url") and cfg.get("prowlarr_api_key"):
            providers.append(("prowlarr", ProwlarrProvider(cfg["prowlarr_url"], cfg["prowlarr_api_key"])))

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
                            self._run_provider(
                                name,
                                provider,
                                query,
                                client,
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
