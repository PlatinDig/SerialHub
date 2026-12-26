from __future__ import annotations

import re
from typing import Any, Iterable

CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")

# TMDB returns genre names in English even with language=ru-RU for some
# series/translations. Map the complete TV genre list to Russian so neither the
# UI nor Jellyfin gets English labels.
GENRE_TRANSLATIONS = {
    "Action": "Боевик",
    "Action & Adventure": "Приключения",
    "Adventure": "Приключения",
    "Animation": "Анимация",
    "Anime": "Аниме",
    "Biography": "Биография",
    "Comedy": "Комедия",
    "Crime": "Криминал",
    "Documentary": "Документальный",
    "Drama": "Драма",
    "Family": "Семейный",
    "Fantasy": "Фэнтези",
    "Film-Noir": "Нуар",
    "Game Show": "ТВ-шоу",
    "History": "История",
    "Horror": "Ужасы",
    "Kids": "Детский",
    "Music": "Музыка",
    "Musical": "Мюзикл",
    "Mystery": "Детектив",
    "News": "Новости",
    "Reality": "Реалити-шоу",
    "Romance": "Мелодрама",
    "Sci-Fi": "Фантастика",
    "Sci-Fi & Fantasy": "Фантастика и фэнтези",
    "Science Fiction": "Фантастика",
    "Short": "Короткометражка",
    "Soap": "Мелодрама",
    "Sport": "Спорт",
    "Talk": "Ток-шоу",
    "Thriller": "Триллер",
    "TV Movie": "Телефильм",
    "War": "Военный",
    "War & Politics": "Военный",
    "Western": "Вестерн",
}

_GENERIC_SEASON_RE = re.compile(r"^(?:season|сезон)\s*\d+$", re.IGNORECASE)


def has_cyrillic(value: Any) -> bool:
    return bool(CYRILLIC_RE.search(str(value or "")))


def localize_genre(name: Any) -> str:
    clean = str(name or "").strip()
    if not clean:
        return ""
    return GENRE_TRANSLATIONS.get(clean, clean)


def localize_genres(genres: Iterable[Any] | None) -> list[str]:
    result: list[str] = []
    for genre in genres or []:
        name = localize_genre(genre)
        if name and name not in result:
            result.append(name)
    return result


def russian_season_name(number: int, name: Any = None) -> str:
    clean = str(name or "").strip()
    if clean and has_cyrillic(clean) and not _GENERIC_SEASON_RE.match(clean):
        return clean
    return f"Сезон {int(number)}"


def russian_episode_name(number: int, name: Any = None) -> str:
    clean = str(name or "").strip()
    if clean and has_cyrillic(clean):
        return clean
    return f"Серия {int(number)}"


def compact_seasons(details: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Keep the localized season/episode metadata needed for Jellyfin sync."""
    seasons: list[dict[str, Any]] = []
    for raw in (details or {}).get("seasons") or []:
        if not isinstance(raw, dict):
            continue
        try:
            number = int(raw.get("season_number") or 0)
        except (TypeError, ValueError):
            continue
        if number < 1:
            continue
        episodes: list[dict[str, Any]] = []
        for ep in raw.get("episodes") or []:
            if not isinstance(ep, dict):
                continue
            try:
                ep_number = int(ep.get("episode_number") or 0)
            except (TypeError, ValueError):
                continue
            if ep_number < 1:
                continue
            episodes.append(
                {
                    "episode_number": ep_number,
                    "name": str(ep.get("name") or ""),
                    "air_date": ep.get("air_date"),
                    "overview": str(ep.get("overview") or ""),
                }
            )
        seasons.append(
            {
                "season_number": number,
                "name": str(raw.get("name") or ""),
                "poster_path": raw.get("poster_path"),
                "overview": str(raw.get("overview") or ""),
                "episodes": episodes,
            }
        )
    seasons.sort(key=lambda item: int(item["season_number"]))
    return seasons
