from __future__ import annotations

from datetime import date, timedelta

from app.schedule import next_episode_from_metadata, pick_next_episode


def test_pick_next_episode_prefers_known_future_date_over_undated():
    today = date.today()
    past = (today - timedelta(days=5)).isoformat()
    future = (today + timedelta(days=3)).isoformat()
    episodes = [
        {"season_number": 4, "episode_number": 1, "air_date": past},
        {"season_number": 4, "episode_number": 2, "air_date": None},
        {"season_number": 4, "episode_number": 3, "air_date": None},
        {"season_number": 4, "episode_number": 4, "air_date": future},
    ]
    picked = pick_next_episode(episodes, today=today)
    assert picked == {
        "season_number": 4,
        "episode_number": 4,
        "name": "",
        "air_date": future,
        "overview": "",
    }


def test_pick_next_episode_falls_back_to_undated_when_no_future_dates():
    today = date.today()
    past = (today - timedelta(days=5)).isoformat()
    episodes = [
        {"season_number": 4, "episode_number": 1, "air_date": past},
        {"season_number": 4, "episode_number": 2, "air_date": None},
        {"season_number": 4, "episode_number": 3, "air_date": None},
    ]
    picked = pick_next_episode(episodes, today=today)
    assert picked == {
        "season_number": 4,
        "episode_number": 2,
        "name": "",
        "air_date": None,
        "overview": "",
    }


def test_pick_next_episode_sorts_known_future_dates():
    today = date.today()
    later = (today + timedelta(days=8)).isoformat()
    sooner = (today + timedelta(days=2)).isoformat()
    episodes = [
        {"season_number": 2, "episode_number": 1, "air_date": later},
        {"season_number": 2, "episode_number": 2, "air_date": sooner},
    ]
    picked = pick_next_episode(episodes, today=today)
    assert picked["episode_number"] == 2
    assert picked["air_date"] == sooner


def test_next_episode_from_metadata_without_stored_next():
    today = date.today()
    past = (today - timedelta(days=5)).isoformat()
    metadata = {
        "next_episode_to_air": None,
        "last_episode_to_air": {
            "season_number": 4,
            "episode_number": 1,
            "name": "Серия 1",
            "air_date": past,
            "overview": "",
        },
        "season_episode_counts": {"4": 3},
        "season_episode_airdates": {"4": [past, None, None]},
        "seasons": [
            {
                "season_number": 4,
                "episodes": [
                    {"episode_number": 1, "name": "Серия 1", "overview": ""},
                    {"episode_number": 2, "name": "Серия 2", "overview": ""},
                    {"episode_number": 3, "name": "Серия 3", "overview": ""},
                ],
            }
        ],
    }
    picked = next_episode_from_metadata(metadata, today=today)
    assert picked == {
        "season_number": 4,
        "episode_number": 2,
        "name": "Серия 2",
        "air_date": None,
        "overview": "",
    }


def test_next_episode_from_metadata_falls_back_to_stored_future():
    today = date.today()
    future = (today + timedelta(days=1)).isoformat()
    stored = {
        "season_number": 1,
        "episode_number": 3,
        "name": "Серия 3",
        "air_date": future,
        "overview": "",
    }
    metadata = {"next_episode_to_air": stored}
    assert next_episode_from_metadata(metadata, today=today) == stored
    metadata["next_episode_to_air"] = {**stored, "air_date": (today - timedelta(days=1)).isoformat()}
    assert next_episode_from_metadata(metadata, today=today) is None


def test_next_episode_from_metadata_ignores_stored_undated_when_future_date_exists():
    today = date.today()
    past = (today - timedelta(days=10)).isoformat()
    future = (today + timedelta(days=4)).isoformat()
    metadata = {
        "next_episode_to_air": {
            "season_number": 4,
            "episode_number": 2,
            "name": "Серия 2",
            "air_date": None,
            "overview": "",
        },
        "season_episode_counts": {"4": 4},
        "season_episode_airdates": {"4": [past, None, None, future]},
        "seasons": [
            {
                "season_number": 4,
                "episodes": [
                    {"episode_number": 1, "name": "Серия 1", "air_date": past},
                    {"episode_number": 2, "name": "Серия 2", "air_date": None},
                    {"episode_number": 3, "name": "Серия 3", "air_date": None},
                    {"episode_number": 4, "name": "Серия 4", "air_date": future},
                ],
            }
        ],
    }
    picked = next_episode_from_metadata(metadata, today=today)
    assert picked["season_number"] == 4
    assert picked["episode_number"] == 4
    assert picked["air_date"] == future


def test_pick_next_episode_falls_back_to_first_undated_for_unreleased_series():
    today = date.today()
    episodes = [
        {"season_number": 4, "episode_number": 1, "air_date": None},
        {"season_number": 4, "episode_number": 2, "air_date": None},
    ]
    picked = pick_next_episode(episodes, today=today)
    assert picked == {
        "season_number": 4,
        "episode_number": 1,
        "name": "",
        "air_date": None,
        "overview": "",
    }
