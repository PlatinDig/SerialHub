"""Parsing of torrent release titles and episode coverage arithmetic.

Rutor (and most Russian trackers) put season/episode information in the title:
  «Мажор [S05] (2026) WEBRip 1080p от ExKinoRay»
  «Химкинские ведьмы [02x01-10 из 17] (2026) WEBRip 1080p от Files-x»
  «По следу огня [01-04 из 04] (2026) WEB-DLRip»
  «Первый отдел [S01-05] (2020-2025) WEB-DLRip-AVC»
This module turns those titles into normalized episode ranges and answers
whether a release contains anything not downloaded yet.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable

FALLBACK_EPISODES_PER_SEASON = 30

QUALITY_RANK: dict[str, int] = {
    "unknown": 0,
    "sd": 1,
    "720p": 2,
    "1080p": 3,
    "2160p": 4,
}

QUALITY_LABELS: dict[str, str] = {
    "any": "Любое",
    "2160p": "2160p / 4K",
    "1080p": "1080p",
    "720p": "720p",
    "sd": "SD",
    "unknown": "Не указано",
}

_RANGE_RE = re.compile(r"\s*[-–—]\s*")
_SEASON_X_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*[xх]\s*(\d{1,3})(?:\s*[-–—]\s*(\d{1,3}))?(?:\s*из\s*(\d{1,3}))?",
    re.IGNORECASE,
)
# Multi-season packs with cumulative episode numbering on Rutor:
# «[00-04x01-72 из 76]» means seasons 0–4 combined, not season 4 alone.
_SEASON_RANGE_X_RE = re.compile(
    r"\bS?(\d{1,2})\s*[-–—]\s*S?(\d{1,2})\s*[xх]\s*(\d{1,3})"
    r"(?:\s*[-–—]\s*(\d{1,3}))?(?:\s*из\s*(\d{1,3}))?",
    re.IGNORECASE,
)
_SXXEYY_RE = re.compile(
    r"\bS(\d{1,2})\s*[.\-_ ]?\s*E(\d{1,3})(?:\s*[-–—]\s*E?(\d{1,3}))?",
    re.IGNORECASE,
)
_SEASON_RE = re.compile(r"\bS(\d{1,2})(?:\s*[-–—]\s*S?(\d{1,2}))?\b", re.IGNORECASE)
_WORDS_EPISODES_RE = re.compile(
    r"(?:серии?|эпизоды?)\s*(\d{1,3})\s*[-–—]\s*(\d{1,3})(?:\s*из\s*(\d{1,3}))?",
    re.IGNORECASE,
)
_WORDS_EPISODES_REV_RE = re.compile(
    r"(\d{1,3})\s*[-–—]\s*(\d{1,3})\s*(?:серия|серии|серий|эпизод(?:а|ов)?)"
    r"(?:\s*из\s*(\d{1,3}))?",
    re.IGNORECASE,
)
_WORD_SINGLE_EPISODE_RE = re.compile(r"(?:серия|эпизод)\s*(\d{1,3})\b", re.IGNORECASE)
_BRACKET_EPISODES_RE = re.compile(r"^\s*(\d{1,2})\s*[-–—]\s*(\d{1,2})(?:\s*из\s*(\d{1,3}))?\s*$")
_SEASON_WORD_RE = re.compile(r"(\d{1,2})\s*[-–—]?\s*(?:й\s+)?сезон", re.IGNORECASE)
_BRACKET_RE = re.compile(r"\[([^\]]+)\]")
_BRACKET_SINGLE_EP_RE = re.compile(r"^\s*(?:E|Ep\.?|Эп\.?)\s*(\d{1,3})\s*$", re.IGNORECASE)


@dataclass
class ParsedRelease:
    ranges: list[list[int]] = field(default_factory=list)  # [season, start, end]
    full_seasons: list[int] = field(default_factory=list)
    total_hint: int | None = None

    @property
    def seasons(self) -> list[int]:
        seasons = {r[0] for r in self.ranges} | set(self.full_seasons)
        return sorted(seasons)

    @property
    def known(self) -> bool:
        return bool(self.ranges or self.full_seasons)

    def to_public(self) -> dict[str, Any]:
        return {
            "ranges": self.ranges,
            "full_seasons": self.full_seasons,
            "seasons": self.seasons,
            "total_hint": self.total_hint,
        }


def normalize_text(value: str) -> str:
    value = (value or "").lower().replace("ё", "е")
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def release_matches(title: str, names: Iterable[str]) -> bool:
    """True when every meaningful word of at least one known series name is
    present in the release title."""
    # Release titles on trackers start with the show name («Мажор [S05]…»).
    # Requiring a prefix match prevents «Форс-мажор» from matching «Мажор».
    normalized_title = normalize_text(title)
    for name in names:
        normalized_name = normalize_text(name)
        if not normalized_name:
            continue
        if normalized_title == normalized_name or normalized_title.startswith(normalized_name + " "):
            return True
    return False


def detect_quality(title: str) -> str:
    low = title.lower()
    if re.search(r"2160p|\b4k\b|\buhd\b|3840x2160", low):
        return "2160p"
    if re.search(r"1080p|1920x1080", low):
        return "1080p"
    if re.search(r"720p|1280x720", low):
        return "720p"
    if re.search(r"480p|\b\d{3}x\d{3}\b|dvdrip|satrip|vhsrip|tvr?ip|camrip", low):
        return "sd"
    return "unknown"


def detect_source_type(title: str) -> str | None:
    patterns = [
        (r"WEB[- ]?DL(?:Rip)?", "WEB-DL"),
        (r"WEB[- ]?Rip", "WEBRip"),
        (r"HDTVRip", "HDTVRip"),
        (r"HDTV", "HDTV"),
        (r"BDRip|BLURay", "BDRip"),
        (r"DVDRip", "DVDRip"),
        (r"SATRip", "SATRip"),
        (r"HDRip", "HDRip"),
    ]
    for pattern, label in patterns:
        if re.search(pattern, title, flags=re.IGNORECASE):
            return label
    return None


def detect_group(title: str) -> str | None:
    clean = re.sub(r"\[[^\]]*\]", " ", title)
    clean = re.sub(r"\([^)]*\)", " ", clean)
    match = re.search(r"\bот\s+(.+)$", clean, flags=re.IGNORECASE)
    if not match:
        return None
    group = match.group(1).split("|")[0].strip(" .-–—")
    group = re.sub(r"\s+", " ", group)
    if not group or len(group) > 60:
        return None
    return group


def _fix_cyrillic_x(title: str) -> str:
    # 02х01-10 -> 02x01-10 (Cyrillic «х» between digits)
    title = re.sub(r"(?<=\d)\s*[хХ]\s*(?=\d)", "x", title)
    return title


def _expand_seasons(start: int, end: int | None) -> list[int]:
    if end is None:
        return [start] if 1 <= start <= 50 else []
    lo, hi = min(start, end), max(start, end)
    if lo < 1:
        lo = 1
    hi = min(hi, 50)
    return list(range(lo, hi + 1))


def _find_season_hint(title: str) -> int | None:
    match = _SEASON_RE.search(_fix_cyrillic_x(title))
    if match:
        return int(match.group(1))
    match = _SEASON_WORD_RE.search(title)
    if match:
        return int(match.group(1))
    return None


def _range(season: int, start: int, end: int | None = None) -> list[int] | None:
    end = start if end is None else end
    lo, hi = min(start, end), max(start, end)
    if season < 0 or lo < 1 or hi < lo:
        return None
    return [season, lo, hi]


def parse_release(title: str) -> ParsedRelease:
    """Extract season/episode coverage from a release title.

    Priority:
      1. Explicit episode ranges (S01E01, 02x01-10, «Серии 1-8 из 8», [01-04 из 04])
      2. Full-season markers (S05, S01-05, «2 сезон»)
      3. Unknown (manual download still possible, auto-monitor ignores it)
    """
    raw = title or ""
    text = _fix_cyrillic_x(raw)
    brackets = [b.strip() for b in _BRACKET_RE.findall(raw)]
    season_hint = _find_season_hint(raw)

    # 1a. SxxEyy / SxxEyy-Ezz (the cleanest form)
    m = _SXXEYY_RE.search(text)
    if m:
        season = int(m.group(1))
        rng = _range(season, int(m.group(2)), int(m.group(3)) if m.group(3) else None)
        if rng:
            return ParsedRelease(ranges=[rng])

    # 1a-bis. Multi-season pack with a leading season range: 00-04x01-72 из 76.
    # Episode numbers in such packs span all seasons, so expand the pack into
    # full seasons and let metadata decide how many episodes have aired.
    m = _SEASON_RANGE_X_RE.search(text)
    if m:
        seasons = _expand_seasons(int(m.group(1)), int(m.group(2)))
        if seasons:
            hint = int(m.group(5)) if m.group(5) else None
            return ParsedRelease(full_seasons=seasons, total_hint=hint)

    # 1b. 02x01-10 из 17 / 07х01-20
    m = _SEASON_X_RE.search(text)
    if m:
        season = int(m.group(1))
        rng = _range(season, int(m.group(2)), int(m.group(3)) if m.group(3) else None)
        if rng:
            hint = int(m.group(4)) if m.group(4) else None
            return ParsedRelease(ranges=[rng], total_hint=hint)

    # 1c. «Серии 1-8 из 8» / «1-8 серия из 8»
    for regex in (_WORDS_EPISODES_RE, _WORDS_EPISODES_REV_RE):
        m = regex.search(text)
        if m:
            season = season_hint or 1
            rng = _range(season, int(m.group(1)), int(m.group(2)))
            if rng:
                hint = int(m.group(3)) if m.group(3) else None
                return ParsedRelease(ranges=[rng], total_hint=hint)

    # 1d. Bare episode range in its own bracket: [01-04 из 04], [01-20]
    for chunk in brackets:
        m = _BRACKET_EPISODES_RE.match(chunk)
        if m:
            season = season_hint or 1
            rng = _range(season, int(m.group(1)), int(m.group(2)))
            if rng:
                hint = int(m.group(3)) if m.group(3) else None
                return ParsedRelease(ranges=[rng], total_hint=hint)

    # 1e. Single episode without season: [E05] / «Серия 5»
    for chunk in brackets:
        m = _BRACKET_SINGLE_EP_RE.match(chunk)
        if m:
            rng = _range(season_hint or 1, int(m.group(1)))
            if rng:
                return ParsedRelease(ranges=[rng])
    m = _WORD_SINGLE_EPISODE_RE.search(text)
    if m:
        rng = _range(season_hint or 1, int(m.group(1)))
        if rng:
            return ParsedRelease(ranges=[rng])

    # 2a. Season range / single season: [S05], [S01-05 + ...]
    m = _SEASON_RE.search(text)
    if m:
        seasons = _expand_seasons(int(m.group(1)), int(m.group(2)) if m.group(2) else None)
        if seasons:
            return ParsedRelease(full_seasons=seasons)

    # 2b. «2 сезон»
    m = _SEASON_WORD_RE.search(text)
    if m:
        season = int(m.group(1))
        if 1 <= season <= 50:
            return ParsedRelease(full_seasons=[season])

    return ParsedRelease()


# ---------------------------------------------------------------------------
# Coverage arithmetic.  covered = {"2": [[1, 10]], ...} (inclusive, merged)
# ---------------------------------------------------------------------------


def merge_ranges(ranges: Iterable[Iterable[int]]) -> list[list[int]]:
    cleaned: list[list[int]] = []
    for item in ranges:
        season, start, end = int(item[0]), int(item[1]), int(item[2])
        lo, hi = min(start, end), max(start, end)
        if lo >= 1:
            cleaned.append([season, lo, hi])
    cleaned.sort(key=lambda r: (r[0], r[1], r[2]))
    merged: list[list[int]] = []
    for rng in cleaned:
        if merged and merged[-1][0] == rng[0] and rng[1] <= merged[-1][2] + 1:
            merged[-1][2] = max(merged[-1][2], rng[2])
        else:
            merged.append(rng)
    return merged


def normalize_covered(covered: dict[str, Any] | None) -> dict[str, list[list[int]]]:
    result: dict[str, list[list[int]]] = {}
    if not covered:
        return result
    all_ranges: list[list[int]] = []
    for season_key, items in covered.items():
        try:
            season = int(season_key)
        except (TypeError, ValueError):
            continue
        for item in items or []:
            if isinstance(item, (list, tuple)) and len(item) >= 3:
                all_ranges.append([season, int(item[1]), int(item[2])])
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                all_ranges.append([season, int(item[0]), int(item[1])])
    for rng in merge_ranges(all_ranges):
        result.setdefault(str(rng[0]), []).append(rng[1:])
    return result


def add_coverage(covered: dict[str, Any] | None, new_ranges: Iterable[Iterable[int]]) -> dict[str, list[list[int]]]:
    current = normalize_covered(covered)
    all_ranges: list[list[int]] = []
    for season_key, items in current.items():
        for start, end in items:
            all_ranges.append([int(season_key), start, end])
    for item in new_ranges:
        all_ranges.append([int(item[0]), int(item[1]), int(item[2])])
    grouped: dict[str, list[list[int]]] = {}
    for rng in merge_ranges(all_ranges):
        grouped.setdefault(str(rng[0]), []).append([rng[1], rng[2]])
    return grouped


def missing_ranges(candidate: Iterable[Iterable[int]], covered: dict[str, Any] | None) -> list[list[int]]:
    """Parts of candidate ranges that are not yet present in covered."""
    current = normalize_covered(covered)
    missing: list[list[int]] = []
    for item in merge_ranges(candidate):
        season, start, end = int(item[0]), int(item[1]), int(item[2])
        existing = current.get(str(season), [])
        cursor = start
        for cov_start, cov_end in existing:
            if cov_end < cursor:
                continue
            if cov_start > end:
                break
            if cov_start > cursor:
                missing.append([season, cursor, min(end, cov_start - 1)])
            cursor = max(cursor, cov_end + 1)
            if cursor > end:
                break
        if cursor <= end:
            missing.append([season, cursor, end])
    return missing


def covered_episode_count(covered: dict[str, Any] | None) -> int:
    current = normalize_covered(covered)
    return sum(end - start + 1 for items in current.values() for start, end in items)


def aired_episode_count(metadata: dict[str, Any] | None, season: int, today: date | None = None) -> int:
    """How many episodes of a season have already aired according to metadata.

    Full-season packs on Rutor are sometimes updated while a season is still
    airing, so we must only mark already aired episodes as covered.  Otherwise
    future episodes would be skipped by the monitor.
    """
    metadata = metadata or {}
    total = 0
    try:
        total = int((metadata.get("season_episode_counts") or {}).get(str(season)) or 0)
    except (TypeError, ValueError):
        total = 0
    dates = (metadata.get("season_episode_airdates") or {}).get(str(season))
    if dates:
        today_iso = (today or date.today()).isoformat()
        aired = sum(1 for value in dates if value and value <= today_iso)
        if aired > 0:
            return aired
        # TMDB sometimes has no air dates at all for a season; trust the total.
        return total or FALLBACK_EPISODES_PER_SEASON
    if total > 0:
        return total
    return FALLBACK_EPISODES_PER_SEASON


def resolve_release_ranges(
    parsed: ParsedRelease,
    metadata: dict[str, Any] | None = None,
    today: date | None = None,
) -> list[list[int]]:
    """Turn parsed title data into concrete inclusive episode ranges.

    Explicit episode ranges are kept as-is.  Full-season markers are expanded
    using the number of *already aired* episodes from metadata, with a safe
    fallback when metadata is unavailable.
    """
    ranges: list[list[int]] = [[int(r[0]), int(r[1]), int(r[2])] for r in parsed.ranges]
    for season in parsed.full_seasons:
        count = aired_episode_count(metadata, season, today=today)
        count = max(1, int(count))
        ranges.append([int(season), 1, count])
    return merge_ranges(ranges)


def format_ranges(ranges: Iterable[Iterable[int]]) -> str:
    """Compact human-readable label: S02E01–10, S01E01–17."""
    parts: list[str] = []
    for season, start, end in merge_ranges(ranges):
        if start == end:
            parts.append(f"S{season:02d}E{start:02d}")
        else:
            parts.append(f"S{season:02d}E{start:02d}–{end:02d}")
    return ", ".join(parts)
