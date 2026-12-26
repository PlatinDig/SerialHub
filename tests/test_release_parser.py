from __future__ import annotations

from datetime import date

import pytest

from app.release_parser import (
    FALLBACK_EPISODES_PER_SEASON,
    ParsedRelease,
    add_coverage,
    aired_episode_count,
    covered_episode_count,
    detect_group,
    detect_quality,
    detect_source_type,
    format_ranges,
    merge_ranges,
    missing_ranges,
    normalize_covered,
    parse_release,
    release_matches,
    resolve_release_ranges,
)

TODAY = date(2026, 12, 22)


# ---------------------------------------------------------------------------
# Title parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "ranges", "full_seasons", "total_hint"),
    [
        ("Мажор [S05] (2026) WEBRip 1080p от ExKinoRay", [], [5], None),
        ("Мажор [S05] (2026) WEBRip-HEVC 2160p от ExKinoRay | 4K | SDR", [], [5], None),
        ("Мажор [S01-04] (2014-2022) WEB-DL 1080p, WEBRip 1080p", [], [1, 2, 3, 4], None),
        ("Праздники [00-04x01-72 из 76] (2023-2026) WEB-DL 1080p от ExKinoRay", [], [1, 2, 3, 4], 76),
        ("Мажор [S01-04x01-72 из 76] (2014-2026) WEB-DL 1080p", [], [1, 2, 3, 4], 76),
        ("Химкинские ведьмы [02x01-10 из 17] (2026) WEBRip 1080p от Files-x", [[2, 1, 10]], [], 17),
        ("По следу огня [01-04 из 04] (2026) WEB-DLRip", [[1, 1, 4]], [], 4),
        ("Хирург [S02E01-08] (2026) WEB-DL 1080p", [[2, 1, 8]], [], None),
        ("Сериал (2024) WEB-DL 1080p | Серии 1-8 из 8", [[1, 1, 8]], [], 8),
        ("Сериал (2025) WEBRip 720p — 3-6 серия из 10", [[1, 3, 6]], [], 10),
        ("Сериал [2 сезон] (2025) WEB-DL 1080p", [], [2], None),
        ("Сериал [02х01-04 из 10] (2026) WEBRip 1080p", [[2, 1, 4]], [], 10),
        ("Сериал (2025) WEB-DL 1080p [S03] [E05]", [[3, 5, 5]], [], None),
        ("Сериал [E07] (2025) WEB-DL 1080p", [[1, 7, 7]], [], None),
        ("Сериал (2025) WEB-DL 1080p Серия 9", [[1, 9, 9]], [], None),
        ("Сериал [S02E05] (2025) WEB-DL 1080p", [[2, 5, 5]], [], None),
        ("Обычный фильм (2020) BDRip 1080p", [], [], None),
    ],
)
def test_parse_release(title, ranges, full_seasons, total_hint):
    parsed = parse_release(title)
    assert parsed.ranges == ranges
    assert parsed.full_seasons == full_seasons
    assert parsed.total_hint == total_hint


def test_parse_unknown_release():
    parsed = parse_release("Просто фильм (2020) BDRip 1080p")
    assert parsed.known is False
    assert parsed.seasons == []


def test_parsed_seasons_combines_ranges_and_full_seasons():
    parsed = ParsedRelease(ranges=[[2, 1, 4]], full_seasons=[1, 3])
    assert parsed.seasons == [1, 2, 3]
    assert parsed.known is True
    assert parsed.to_public()["seasons"] == [1, 2, 3]


# ---------------------------------------------------------------------------
# Matching and detection
# ---------------------------------------------------------------------------


def test_release_matches_requires_series_prefix():
    assert release_matches("Мажор [S05] (2026) WEBRip 1080p от ExKinoRay", ["Мажор"])
    assert release_matches("Химкинские ведьмы [02x01-10 из 17] (2026) WEBRip 1080p", ["Химкинские ведьмы"])
    assert not release_matches("Форс-мажор [01-10 из 10] (2017) WEB-DL 1080p от ExKinoRay", ["Мажор"])
    assert not release_matches("Мажоритарный [S01] (2024) WEB-DL 1080p", ["Мажор"])
    assert release_matches("Мажор [S05] (2026)", ["Неизвестно", "Мажор"])
    assert not release_matches("Мажор [S05] (2026)", [""])
    assert release_matches("Алеша [S01] (2025) WEB-DL 1080p", ["Алёша"])


def test_quality_detection():
    assert detect_quality("Мажор (2026) WEBRip-HEVC 2160p") == "2160p"
    assert detect_quality("Мажор (2026) 4K HDR") == "2160p"
    assert detect_quality("Мажор (2026) WEBRip 1080p") == "1080p"
    assert detect_quality("Мажор (2026) WEB-DL 720p") == "720p"
    assert detect_quality("Мажор (2014) DVDRip") == "sd"
    assert detect_quality("Мажор (2014) без пометок") == "unknown"


def test_source_type_and_group_detection():
    title = "Мажор [S05] (2026) WEBRip 1080p от ExKinoRay"
    assert detect_source_type(title) == "WEBRip"
    assert detect_group(title) == "ExKinoRay"
    assert detect_source_type("Химкинские ведьмы [01-04 из 04] (2026) WEB-DLRip") == "WEB-DL"
    assert detect_source_type("Мажор WEB-DL 1080p") == "WEB-DL"
    assert detect_source_type("Мажор WEBRip 1080p") == "WEBRip"
    assert detect_source_type("Мажор (2014) без пометок") is None
    assert detect_group("Мажор [S05] (2026) WEBRip 1080p | перевод") is None
    assert detect_group("Мажор [S05] (2026) WEBRip 1080p от MediaClub | DVP") == "MediaClub"


# ---------------------------------------------------------------------------
# Coverage arithmetic
# ---------------------------------------------------------------------------


def test_merge_ranges_joins_adjacent_and_overlapping():
    assert merge_ranges([[2, 5, 8], [1, 3, 4], [1, 1, 2], [2, 9, 9], [1, 10, 12], [2, 1, 1]]) == [
        [1, 1, 4],
        [1, 10, 12],
        [2, 1, 1],
        [2, 5, 9],
    ]
    assert merge_ranges([[1, 5, 3]]) == [[1, 3, 5]]
    assert merge_ranges([[1, 0, 3]]) == []


def test_add_coverage_and_normalize():
    assert add_coverage({}, [[1, 1, 4], [1, 3, 6]]) == {"1": [[1, 6]]}
    assert add_coverage({"1": [[1, 4]]}, [[1, 6, 8]]) == {"1": [[1, 4], [6, 8]]}
    assert add_coverage({"1": [[1, 4]]}, [[1, 5, 8]]) == {"1": [[1, 8]]}
    # Handles the alternative [start, end] shape and string season keys.
    assert normalize_covered({"2": [[3, 5], [1, 2]], "bad": [[1, 2]], "1": []}) == {"2": [[1, 5]]}
    assert normalize_covered(None) == {}
    assert normalize_covered({}) == {}


def test_missing_ranges():
    assert missing_ranges([[1, 1, 10]], {"1": [[1, 4]]}) == [[1, 5, 10]]
    assert missing_ranges([[1, 1, 10]], {"1": [[1, 10]]}) == []
    assert missing_ranges([[1, 1, 10]], {"1": [[4, 6]]}) == [[1, 1, 3], [1, 7, 10]]
    assert missing_ranges([[1, 1, 10]], {}) == [[1, 1, 10]]
    assert missing_ranges([[2, 1, 4], [1, 5, 6]], {"2": [[2, 3]], "1": [[1, 6]]}) == [[2, 1, 1], [2, 4, 4]]
    assert missing_ranges([[2, 1, 4], [1, 5, 6]], {"2": [[1, 4]], "1": [[1, 4]]}) == [[1, 5, 6]]
    assert missing_ranges([[2, 1, 4]], {"1": [[1, 4]], "2": [[1, 4]]}) == []
    assert missing_ranges([[1, 1, 10]], {"1": [[12, 15]]}) == [[1, 1, 10]]


def test_covered_episode_count():
    assert covered_episode_count({"1": [[1, 4], [6, 8]], "2": [[1, 2]]}) == 9
    assert covered_episode_count({}) == 0
    assert format_ranges([[1, 1, 10], [2, 1, 1], [2, 3, 5]]) == "S01E01–10, S02E01, S02E03–05"


# ---------------------------------------------------------------------------
# Resolving full seasons using TMDB metadata
# ---------------------------------------------------------------------------


def make_metadata(counts: dict[str, int], airdates: dict[str, list[str | None]]) -> dict:
    return {"season_episode_counts": {k: v for k, v in counts.items()}, "season_episode_airdates": airdates}


@pytest.mark.parametrize(
    ("dates", "count", "expected"),
    [
        # 10 of 17 dates are in the past relative to TODAY.
        ([f"2026-10-{d:02d}" for d in range(1, 11)] + ["2026-12-29"] * 7, 17, 10),
        # Every episode aired.
        ([f"2026-01-{d:02d}" for d in range(1, 21)], 20, 20),
        # Today counts as aired.
        (["2026-12-22"], 5, 1),
    ],
)
def test_aired_episode_count_uses_air_dates(dates, count, expected):
    meta = make_metadata({"1": count}, {"1": dates})
    assert aired_episode_count(meta, 1, today=TODAY) == expected


def test_aired_episode_count_fallbacks():
    assert aired_episode_count({}, 1, today=TODAY) == FALLBACK_EPISODES_PER_SEASON
    assert aired_episode_count(make_metadata({"1": 12}, {}), 1, today=TODAY) == 12
    # No air dates at all in TMDB: trust the episode count.
    assert aired_episode_count(make_metadata({"1": 8}, {"1": []}), 1, today=TODAY) == 8
    # Dates exist, but all are in the future: fall back to the known total.
    assert aired_episode_count(make_metadata({"1": 8}, {"1": ["2027-01-01"] * 8}), 1, today=TODAY) == 8
    assert aired_episode_count(make_metadata({"1": 0}, {"1": ["2027-01-01"]}), 1, today=TODAY) == FALLBACK_EPISODES_PER_SEASON


def test_resolve_full_season_uses_aired_episodes_only():
    dates = [f"2026-10-{d:02d}" for d in range(1, 11)] + ["2027-01-05"] * 7
    meta = make_metadata({"1": 17}, {"1": dates})
    parsed = parse_release("Химкинские ведьмы [S01] (2026) WEBRip 1080p")
    assert resolve_release_ranges(parsed, meta, today=TODAY) == [[1, 1, 10]]


def test_resolve_explicit_range_is_kept_as_is():
    meta = make_metadata({"2": 17}, {"2": ["2026-10-01"] * 10})
    parsed = parse_release("Химкинские ведьмы [02x01-10 из 17] (2026) WEBRip 1080p")
    assert resolve_release_ranges(parsed, meta, today=TODAY) == [[2, 1, 10]]


def test_resolve_multi_season_pack_and_fallback():
    dates = [f"2026-11-{d:02d}" for d in range(1, 7)] + ["2027-02-01"] * 6
    meta = make_metadata({"1": 12, "2": 12, "3": 6}, {"1": dates, "2": dates[:4] + ["2027-02-01"] * 3, "3": dates})
    parsed = parse_release("Мажор [S01-04] (2014-2022) WEB-DL 1080p")
    resolved = resolve_release_ranges(parsed, meta, today=TODAY)
    assert resolved == [[1, 1, 6], [2, 1, 4], [3, 1, 6], [4, 1, FALLBACK_EPISODES_PER_SEASON]]

    # Without metadata every full season expands to the safety fallback.
    assert resolve_release_ranges(parsed, {}, today=TODAY) == [[s, 1, FALLBACK_EPISODES_PER_SEASON] for s in (1, 2, 3, 4)]


def test_multi_season_cumulative_pack_is_not_misread_as_last_season():
    parsed = parse_release(
        "Праздники [00-04x01-72 из 76] (2023-2026) WEB-DL 1080p от ExKinoRay"
    )
    assert parsed.ranges == []
    assert parsed.full_seasons == [1, 2, 3, 4]
    assert parsed.seasons == [1, 2, 3, 4]
    assert parsed.total_hint == 76
