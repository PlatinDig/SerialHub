from __future__ import annotations

from datetime import date
from typing import Any


def _to_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return default


def _episode_key(ep: dict[str, Any]) -> tuple[int, int]:
    return (
        _to_int(ep.get("season_number")),
        _to_int(ep.get("episode_number")),
    )


def _clean_date(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    return text or None


def _episode_quality(ep: dict[str, Any]) -> tuple[int, int, int]:
    return (
        1 if _clean_date(ep.get("air_date")) else 0,
        1 if str(ep.get("name") or "").strip() else 0,
        1 if str(ep.get("overview") or "").strip() else 0,
    )


def _merge_episodes(target: dict[str, Any], source: dict[str, Any]) -> None:
    for key in ("air_date", "name", "overview"):
        value = _clean_date(source.get(key)) if key == "air_date" else str(source.get(key) or "").strip()
        if value and not (target.get(key) or ""):
            target[key] = value


def _public_episode(ep: dict[str, Any]) -> dict[str, Any]:
    return {
        "season_number": _episode_key(ep)[0],
        "episode_number": _episode_key(ep)[1],
        "name": str(ep.get("name") or ""),
        "air_date": _clean_date(ep.get("air_date")),
        "overview": str(ep.get("overview") or ""),
    }


def pick_next_episode(
    episodes: list[dict[str, Any]],
    *,
    today: date | None = None,
) -> dict[str, Any] | None:
    """Choose the next episode to air/expect.

    Providers sometimes know an episode exists but do not publish its air date
    yet (Kinopoisk in particular may fill dates only as episodes air).  In that
    case fall back to the first undated episode after the latest aired one.
    """
    today_iso = (today or date.today()).isoformat()
    merged: dict[tuple[int, int], dict[str, Any]] = {}
    for raw in episodes or []:
        if not isinstance(raw, dict):
            continue
        key = _episode_key(raw)
        if key[0] < 1 or key[1] < 1:
            continue
        episode = {
            "season_number": key[0],
            "episode_number": key[1],
            "name": str(raw.get("name") or ""),
            "air_date": _clean_date(raw.get("air_date")),
            "overview": str(raw.get("overview") or ""),
        }
        existing = merged.get(key)
        if existing is None:
            merged[key] = episode
        elif _episode_quality(episode) > _episode_quality(existing):
            _merge_episodes(episode, existing)
            merged[key] = episode
        else:
            _merge_episodes(existing, episode)

    all_episodes = list(merged.values())
    if not all_episodes:
        return None

    dated_future = [
        ep for ep in all_episodes if ep.get("air_date") and ep["air_date"] >= today_iso
    ]
    # A known future air date is always more useful than an undated episode:
    # providers often leave dates of already-aired episodes empty, and picking
    # the earliest undated episode would hide the real date of the next one.
    if dated_future:
        return _public_episode(
            min(dated_future, key=lambda ep: (ep["air_date"], _episode_key(ep)))
        )

    past = [ep for ep in all_episodes if ep.get("air_date") and ep["air_date"] < today_iso]
    if not past:
        # The series has not premiered yet and has no dates at all: show the
        # first known episode instead of nothing.
        undated = [ep for ep in all_episodes if not ep.get("air_date")]
        if not undated:
            return None
        return _public_episode(min(undated, key=_episode_key))

    anchor = max(past, key=lambda ep: (ep["air_date"], _episode_key(ep)))
    anchor_key = _episode_key(anchor)
    undated = [
        ep
        for ep in all_episodes
        if not ep.get("air_date") and _episode_key(ep) > anchor_key
    ]
    if not undated:
        return None
    return _public_episode(min(undated, key=_episode_key))


def episodes_from_metadata(metadata: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Rebuild episode entries from stored subscription metadata."""
    meta = metadata or {}
    airdates = meta.get("season_episode_airdates") or {}
    if not isinstance(airdates, dict):
        airdates = {}
    seasons = meta.get("seasons") or []
    if not isinstance(seasons, list):
        seasons = []

    by_key: dict[tuple[int, int], dict[str, Any]] = {}

    def entry(season: int, episode: int) -> dict[str, Any]:
        key = (season, episode)
        if key not in by_key:
            by_key[key] = {
                "season_number": season,
                "episode_number": episode,
                "name": "",
                "air_date": None,
                "overview": "",
            }
        return by_key[key]

    for season in seasons:
        if not isinstance(season, dict):
            continue
        number = _to_int(season.get("season_number"))
        if number < 1:
            continue
        for raw_ep in season.get("episodes") or []:
            if not isinstance(raw_ep, dict):
                continue
            ep_no = _to_int(raw_ep.get("episode_number"))
            if ep_no < 1:
                continue
            ep = entry(number, ep_no)
            ep["name"] = str(raw_ep.get("name") or "")
            ep["overview"] = str(raw_ep.get("overview") or "")
            if raw_ep.get("air_date"):
                ep["air_date"] = _clean_date(raw_ep.get("air_date"))

    for season_key, dates in airdates.items():
        number = _to_int(season_key)
        if number < 1 or not isinstance(dates, list):
            continue
        for index, value in enumerate(dates, start=1):
            ep = entry(number, index)
            if value:
                ep["air_date"] = _clean_date(value)

    for key_name in ("last_episode_to_air", "next_episode_to_air"):
        raw = meta.get(key_name)
        if not isinstance(raw, dict):
            continue
        season = _to_int(raw.get("season_number"))
        ep_no = _to_int(raw.get("episode_number"))
        if season < 1 or ep_no < 1:
            continue
        ep = entry(season, ep_no)
        _merge_episodes(ep, raw)

    return list(by_key.values())


def next_episode_from_metadata(
    metadata: dict[str, Any] | None,
    *,
    today: date | None = None,
) -> dict[str, Any] | None:
    """Next episode derived from saved metadata, including undated episodes."""
    meta = metadata or {}
    day = today or date.today()
    day_iso = day.isoformat()

    stored = meta.get("next_episode_to_air")
    stored_episode: dict[str, Any] | None = None
    if isinstance(stored, dict):
        air_date = _clean_date(stored.get("air_date"))
        if air_date is None or air_date >= day_iso:
            raw = {
                "season_number": stored.get("season_number"),
                "episode_number": stored.get("episode_number"),
                "name": stored.get("name"),
                "air_date": air_date,
                "overview": stored.get("overview"),
            }
            if _episode_key(raw)[0] >= 1 and _episode_key(raw)[1] >= 1:
                stored_episode = _public_episode(raw)

    if stored_episode is not None and stored_episode.get("air_date"):
        return stored_episode
    picked = pick_next_episode(episodes_from_metadata(meta), today=day)
    if picked is not None:
        return picked
    return stored_episode
