"""The app's league is saved in the leagues table, seeded from LEAGUE_ID, with LEAGUE_ID as a fallback."""
import os
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, inspect, text

import database
from app import RequestError, Snapshot, app as flask_app, load_config
from database import League, get_default_league_id

MY_LEAGUE = "123"
NEW_LEAGUE = "456"


def saved_leagues():
    with database.Session() as session:
        return sorted((league.espn_league_id, league.is_default) for league in session.query(League).all())


def restart(url, league_id=None):
    """Start the app's database again, as a deploy or restart would."""
    database.init_db(url, league_id=league_id).dispose()


def test_no_league_is_saved_without_league_id():
    assert get_default_league_id() is None
    assert saved_leagues() == []


def test_init_db_saves_league_id_as_the_default_league(tmp_path):
    url = f"sqlite:///{tmp_path / 'rankings.db'}"
    restart(url, league_id=MY_LEAGUE)

    assert saved_leagues() == [(MY_LEAGUE, True)]
    assert get_default_league_id() == MY_LEAGUE


def test_init_db_reads_league_id_from_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAGUE_ID", f" {MY_LEAGUE} ")
    restart(f"sqlite:///{tmp_path / 'rankings.db'}")

    assert saved_leagues() == [(MY_LEAGUE, True)]


def test_restarting_with_the_same_league_id_changes_nothing(tmp_path):
    url = f"sqlite:///{tmp_path / 'rankings.db'}"
    restart(url, league_id=MY_LEAGUE)
    restart(url, league_id=int(MY_LEAGUE))  # ESPN-style int is the same league
    restart(url, league_id=MY_LEAGUE)

    assert saved_leagues() == [(MY_LEAGUE, True)]


def test_restarting_without_league_id_keeps_the_saved_league(tmp_path):
    url = f"sqlite:///{tmp_path / 'rankings.db'}"
    restart(url, league_id=MY_LEAGUE)
    restart(url, league_id=None)

    assert saved_leagues() == [(MY_LEAGUE, True)]
    assert get_default_league_id() == MY_LEAGUE


def test_changing_league_id_switches_the_default_and_keeps_the_old_league(tmp_path):
    url = f"sqlite:///{tmp_path / 'rankings.db'}"
    restart(url, league_id=MY_LEAGUE)
    restart(url, league_id=NEW_LEAGUE)

    assert saved_leagues() == [(MY_LEAGUE, False), (NEW_LEAGUE, True)]
    assert get_default_league_id() == NEW_LEAGUE

    # Switching back reuses the saved row.
    restart(url, league_id=MY_LEAGUE)
    assert saved_leagues() == [(MY_LEAGUE, True), (NEW_LEAGUE, False)]


def test_existing_database_gets_a_leagues_table_and_keeps_its_rankings(tmp_path):
    """A database from step 1 (cache tables keyed by league, no leagues table) upgrades on start."""
    url = f"sqlite:///{tmp_path / 'rankings.db'}"
    engine = database.init_db(url, league_id=MY_LEAGUE)
    database.save_rankings(MY_LEAGUE, week=1, season=2025, rankings=[{"team_name": "Mine"}])
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE leagues"))
    engine.dispose()

    restart(url, league_id=MY_LEAGUE)

    assert saved_leagues() == [(MY_LEAGUE, True)]
    assert database.get_rankings(MY_LEAGUE, 2025, 1)[0] == [{"team_name": "Mine"}]


# --- load_config: which league a page load uses ------------------------------------------------------

def test_load_config_uses_the_saved_league_without_league_id(tmp_path, monkeypatch):
    restart(f"sqlite:///{tmp_path / 'rankings.db'}", league_id=MY_LEAGUE)
    monkeypatch.delenv("LEAGUE_ID", raising=False)

    assert load_config().league_id == MY_LEAGUE


def test_load_config_prefers_the_saved_league_over_a_changed_league_id(tmp_path, monkeypatch):
    # LEAGUE_ID is read when the app starts; changing it takes effect on the next restart.
    restart(f"sqlite:///{tmp_path / 'rankings.db'}", league_id=MY_LEAGUE)
    monkeypatch.setenv("LEAGUE_ID", NEW_LEAGUE)

    assert load_config().league_id == MY_LEAGUE


def test_load_config_falls_back_to_league_id_when_no_league_is_saved(monkeypatch):
    monkeypatch.setenv("LEAGUE_ID", MY_LEAGUE)

    assert load_config().league_id == MY_LEAGUE


def test_load_config_keeps_cookies_and_fantasypros_key_from_environment(tmp_path, monkeypatch):
    restart(f"sqlite:///{tmp_path / 'rankings.db'}", league_id=MY_LEAGUE)
    monkeypatch.setenv("SWID", "swid")
    monkeypatch.setenv("ESPN_S2", "s2")
    monkeypatch.setenv("FANTASYPROS_KEY", "fpros")

    config = load_config()
    assert (config.swid, config.espn_s2, config.fantasypros_key) == ("swid", "s2", "fpros")


def test_load_config_without_any_league_is_an_error(monkeypatch):
    monkeypatch.setenv("LEAGUE_ID", "  ")

    with pytest.raises(RequestError) as error:
        load_config()
    assert error.value.status_code == 400
    assert "LEAGUE_ID" in error.value.message


@patch("app.get_all_season_weeks", return_value={})
@patch("app.get_season_weeks", return_value=[{"week": 1, "label": "Week 1"}])
@patch("app.get_rankings")
@patch("app.ensure_week_snapshot", return_value=Snapshot(season=2025, week=1))
@patch("app.get_available_seasons", return_value=[2025])
@patch("app.discover_available_seasons", return_value=[2025])
def test_home_page_shows_the_saved_league_without_league_id(
    mock_discover, _mock_seasons, mock_snapshot, mock_get_rankings, _mock_weeks, _mock_all_weeks, tmp_path, monkeypatch
):
    restart(f"sqlite:///{tmp_path / 'rankings.db'}", league_id=MY_LEAGUE)
    monkeypatch.delenv("LEAGUE_ID", raising=False)
    mock_get_rankings.return_value = ([{
        "power_rank": 1, "team_name": "Team A", "record": "1-0-0", "overall_wins": "1-0",
        "consistency": 1, "ppg": 100.0, "ros_strength": "N/A", "pr_score": 5.2,
    }], None)

    response = flask_app.test_client().get("/")

    assert response.status_code == 200
    assert mock_discover.call_args.args[0] == MY_LEAGUE
    assert mock_snapshot.call_args.args[0] == MY_LEAGUE
    mock_get_rankings.assert_called_once_with(MY_LEAGUE, 2025, 1)


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="set TEST_POSTGRES_URL to an empty PostgreSQL database")
def test_leagues_table_on_postgres():
    url = os.environ["TEST_POSTGRES_URL"]
    engine = create_engine(url)
    database.Base.metadata.drop_all(engine)
    engine.dispose()
    try:
        restart(url, league_id=MY_LEAGUE)
        restart(url, league_id=NEW_LEAGUE)
        restart(url, league_id=None)
        assert saved_leagues() == [(MY_LEAGUE, False), (NEW_LEAGUE, True)]
        assert "leagues" in inspect(database.Session.kw["bind"]).get_table_names()
    finally:
        engine = create_engine(url)
        database.Base.metadata.drop_all(engine)
        engine.dispose()


def test_seeding_survives_another_worker_adding_the_league_first(tmp_path):
    url = f"sqlite:///{tmp_path / 'rankings.db'}"
    restart(url, league_id=MY_LEAGUE)
    real_save = database._save_default_league
    calls = []

    def save_after_losing_race(engine, league_id):
        calls.append(league_id)
        if len(calls) == 1:
            raise database.IntegrityError("INSERT INTO leagues", {}, Exception("duplicate key"))
        return real_save(engine, league_id)

    with patch("database._save_default_league", side_effect=save_after_losing_race):
        restart(url, league_id=MY_LEAGUE)

    assert len(calls) == 2
    assert saved_leagues() == [(MY_LEAGUE, True)]
