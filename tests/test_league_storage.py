"""Rankings caches are keyed by league, and caches saved before that are labeled with the app's league."""
import json
import os
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import (
    Boolean, Column, DateTime, Integer, MetaData, Table, Text, UniqueConstraint, create_engine, inspect, text,
)

import database
from database import (
    get_all_season_weeks,
    get_available_seasons,
    get_available_weeks,
    get_discovered_seasons,
    get_rankings,
    get_season_sync_status_map,
    get_season_weeks,
    save_playoff_odds,
    save_rankings,
    save_season_weeks,
    upsert_season_sync_status,
)

MY_LEAGUE = "123"
OTHER_LEAGUE = "456"


def test_two_leagues_keep_separate_rankings_for_the_same_week():
    save_rankings(MY_LEAGUE, week=3, season=2025, rankings=[{"team_name": "Mine"}])
    save_rankings(OTHER_LEAGUE, week=3, season=2025, rankings=[{"team_name": "Theirs"}])
    # Saving one league's week again replaces only that league's row.
    save_rankings(OTHER_LEAGUE, week=3, season=2025, rankings=[{"team_name": "Theirs v2"}])

    assert get_rankings(MY_LEAGUE, 2025, 3)[0] == [{"team_name": "Mine"}]
    assert get_rankings(OTHER_LEAGUE, 2025, 3)[0] == [{"team_name": "Theirs v2"}]
    assert get_rankings("789", 2025, 3) == (None, None)


def test_available_seasons_and_weeks_are_per_league():
    save_rankings(MY_LEAGUE, week=1, season=2024, rankings=[])
    save_rankings(MY_LEAGUE, week=2, season=2024, rankings=[])
    save_rankings(OTHER_LEAGUE, week=5, season=2023, rankings=[])

    assert get_available_seasons(MY_LEAGUE) == [2024]
    assert get_available_seasons(OTHER_LEAGUE) == [2023]
    assert get_available_weeks(MY_LEAGUE, 2024) == [1, 2]
    assert get_available_weeks(OTHER_LEAGUE, 2024) == []


def test_season_weeks_and_sync_status_are_per_league():
    save_season_weeks(MY_LEAGUE, 2025, [{"week": 1, "label": "Week 1"}])
    save_season_weeks(OTHER_LEAGUE, 2025, [{"week": 1, "label": "Week 1"}, {"week": 2, "label": "Week 2"}])
    upsert_season_sync_status(MY_LEAGUE, 2025, discovered=True, status="available")
    upsert_season_sync_status(OTHER_LEAGUE, 2025, discovered=False, status="http_404")

    assert len(get_season_weeks(MY_LEAGUE, 2025)) == 1
    assert len(get_season_weeks(OTHER_LEAGUE, 2025)) == 2
    assert set(get_all_season_weeks(MY_LEAGUE)) == {2025}
    assert get_season_sync_status_map(MY_LEAGUE)[2025]["status"] == "available"
    assert get_season_sync_status_map(OTHER_LEAGUE)[2025]["status"] == "http_404"
    assert get_discovered_seasons(MY_LEAGUE) == [2025]
    assert get_discovered_seasons(OTHER_LEAGUE) == []


def test_league_id_as_int_or_string_is_the_same_league():
    save_rankings(123, week=1, season=2025, rankings=[{"team_name": "Mine"}])
    assert get_rankings("123", 2025, 1)[0] == [{"team_name": "Mine"}]


def test_league_id_is_required():
    with pytest.raises(ValueError):
        get_rankings(None, 2025, 1)
    with pytest.raises(ValueError):
        save_rankings("", week=1, season=2025, rankings=[])


@patch("app.fetch_espn_league_data", side_effect=RuntimeError("ESPN unavailable"))
def test_snapshot_does_not_use_another_leagues_cached_week(mock_fetch_espn):
    from app import ensure_week_snapshot

    save_season_weeks(OTHER_LEAGUE, 2025, [{"week": 1, "label": "Week 1"}])
    save_rankings(OTHER_LEAGUE, week=1, season=2025, rankings=[{"team_name": "Theirs"}])
    save_playoff_odds(OTHER_LEAGUE, 2025, 1, None)  # their week's title odds are worked out (it has none)

    # My league has nothing cached, so it has to go to ESPN (which fails here) instead of showing their week.
    assert ensure_week_snapshot(MY_LEAGUE, 2025, requested_week=1) is None
    mock_fetch_espn.assert_called_once()
    assert ensure_week_snapshot(OTHER_LEAGUE, 2025, requested_week=1).week == 1
    mock_fetch_espn.assert_called_once()


# --- Upgrading a database saved before multi-league support ---------------------------------------

def create_pre_league_schema(engine, with_rows=True):
    """The three cache tables exactly as earlier versions of database.py created them, plus some rows."""
    metadata = MetaData()
    weekly = Table(
        "weekly_rankings", metadata,
        Column("id", Integer, primary_key=True),
        Column("week", Integer),
        Column("season", Integer),
        Column("rankings", Text),
        Column("version", Integer, nullable=True),
        Column("updated_at", DateTime(timezone=True)),
        UniqueConstraint("week", "season", name="uq_weekly_rankings_week_season"),
    )
    sync = Table(
        "season_sync_status", metadata,
        Column("season", Integer, primary_key=True),
        Column("discovered", Boolean, default=False),
        Column("backfilled", Boolean, default=False),
        Column("max_week_backfilled", Integer, nullable=True),
        Column("status", Text, default="unknown"),
        Column("last_checked_at", DateTime(timezone=True)),
        Column("last_backfilled_at", DateTime(timezone=True), nullable=True),
    )
    weeks = Table(
        "season_weeks", metadata,
        Column("season", Integer, primary_key=True),
        Column("weeks", Text),
        Column("updated_at", DateTime(timezone=True)),
    )
    metadata.create_all(engine)
    if with_rows:
        now = datetime.now(timezone.utc)
        with engine.begin() as connection:
            connection.execute(weekly.insert(), [
                {"week": 1, "season": 2024, "rankings": json.dumps([{"team_name": "A"}]),
                 "version": database.RANKINGS_VERSION, "updated_at": now},
                {"week": 2, "season": 2024, "rankings": json.dumps([{"team_name": "B"}]),
                 "version": database.RANKINGS_VERSION, "updated_at": now},
            ])
            connection.execute(sync.insert(), [
                {"season": 2024, "discovered": True, "backfilled": True, "max_week_backfilled": 2,
                 "status": "snapshot_computed", "last_checked_at": now},
            ])
            connection.execute(weeks.insert(), [
                {"season": 2024, "weeks": json.dumps([{"week": 1, "label": "Week 1"}, {"week": 2, "label": "Week 2"}]),
                 "updated_at": now},
            ])


def assert_upgraded_with_rows_kept(engine):
    inspector = inspect(engine)
    for table in ("weekly_rankings", "season_sync_status", "season_weeks"):
        assert "league_id" in {c["name"] for c in inspector.get_columns(table)}
    assert inspector.get_pk_constraint("season_sync_status")["constrained_columns"] == ["league_id", "season"]
    assert inspector.get_pk_constraint("season_weeks")["constrained_columns"] == ["league_id", "season"]
    unique_keys = [set(c["column_names"]) for c in inspector.get_unique_constraints("weekly_rankings")]
    assert unique_keys == [{"league_id", "season", "week"}]

    # Existing rows now belong to my league, and nothing about them changed.
    assert get_rankings(MY_LEAGUE, 2024, 1)[0] == [{"team_name": "A"}]
    assert get_rankings(MY_LEAGUE, 2024, 2)[0] == [{"team_name": "B"}]
    assert get_available_weeks(MY_LEAGUE, 2024) == [1, 2]
    assert get_season_weeks(MY_LEAGUE, 2024) == [{"week": 1, "label": "Week 1"}, {"week": 2, "label": "Week 2"}]
    status = get_season_sync_status_map(MY_LEAGUE)[2024]
    assert status["backfilled"] is True and status["max_week_backfilled"] == 2

    # A second league can now save the same season and week, and new rows still get ids.
    save_rankings(OTHER_LEAGUE, week=1, season=2024, rankings=[{"team_name": "Theirs"}])
    save_rankings(MY_LEAGUE, week=3, season=2024, rankings=[{"team_name": "C"}])
    save_season_weeks(OTHER_LEAGUE, 2024, [])
    upsert_season_sync_status(OTHER_LEAGUE, 2024, discovered=True)
    assert get_rankings(OTHER_LEAGUE, 2024, 1)[0] == [{"team_name": "Theirs"}]
    assert get_rankings(MY_LEAGUE, 2024, 1)[0] == [{"team_name": "A"}]
    assert get_rankings(MY_LEAGUE, 2024, 3)[0] == [{"team_name": "C"}]


def test_init_db_labels_existing_sqlite_rows_with_the_league(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    old_engine = create_engine(url)
    create_pre_league_schema(old_engine)
    old_engine.dispose()

    engine = database.init_db(url, league_id=MY_LEAGUE)
    assert_upgraded_with_rows_kept(engine)
    # Starting again changes nothing.
    engine.dispose()
    engine = database.init_db(url, league_id=MY_LEAGUE)
    assert get_rankings(MY_LEAGUE, 2024, 1)[0] == [{"team_name": "A"}]
    engine.dispose()


def test_init_db_reads_league_from_environment(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    old_engine = create_engine(url)
    create_pre_league_schema(old_engine)
    old_engine.dispose()
    monkeypatch.setenv("LEAGUE_ID", MY_LEAGUE)

    engine = database.init_db(url)
    assert get_rankings(MY_LEAGUE, 2024, 1)[0] == [{"team_name": "A"}]
    engine.dispose()


def test_init_db_without_league_leaves_existing_rows_untouched(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    old_engine = create_engine(url)
    create_pre_league_schema(old_engine)
    monkeypatch.delenv("LEAGUE_ID", raising=False)

    with pytest.raises(RuntimeError, match="LEAGUE_ID"):
        database.init_db(url)

    inspector = inspect(old_engine)
    assert "league_id" not in {c["name"] for c in inspector.get_columns("weekly_rankings")}
    with old_engine.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM weekly_rankings")).scalar() == 2
    old_engine.dispose()


def test_init_db_upgrades_empty_old_tables_without_a_league(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    old_engine = create_engine(url)
    create_pre_league_schema(old_engine, with_rows=False)
    old_engine.dispose()
    monkeypatch.delenv("LEAGUE_ID", raising=False)

    engine = database.init_db(url)
    assert "league_id" in {c["name"] for c in inspect(engine).get_columns("season_weeks")}
    engine.dispose()


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="set TEST_POSTGRES_URL to an empty PostgreSQL database")
def test_init_db_labels_existing_postgres_rows_with_the_league():
    url = os.environ["TEST_POSTGRES_URL"]
    old_engine = create_engine(url)
    with old_engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS weekly_rankings, season_sync_status, season_weeks"))
    create_pre_league_schema(old_engine)
    old_engine.dispose()

    engine = database.init_db(url, league_id=MY_LEAGUE)
    try:
        assert_upgraded_with_rows_kept(engine)
    finally:
        database.Base.metadata.drop_all(engine)
        engine.dispose()
