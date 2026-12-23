"""Each week's rankings are posted once, from the Wednesday 6 AM ET after the week ends, then kept as saved."""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

import app as app_module
from app import (
    app as flask_app,
    ensure_week_snapshot,
    format_posting_time,
    is_before_posting_time,
    last_posting_time,
)
from database import get_rankings

LEAGUE = "123"
SEASON = 2026
TEAMS = [{"id": i, "name": f"Team {i}", "record": {"overall": {"wins": 0, "losses": 0, "ties": 0}}} for i in (1, 2)]

# December 2026 is Eastern Standard Time (UTC-5).
TUESDAY_10AM = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
WEDNESDAY_559AM = datetime(2026, 12, 23, 10, 59, tzinfo=timezone.utc)
WEDNESDAY_6AM = datetime(2026, 12, 23, 11, 0, tzinfo=timezone.utc)
WEDNESDAY_7AM = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
THURSDAY_559AM = datetime(2026, 12, 24, 10, 59, tzinfo=timezone.utc)
THURSDAY_6AM = datetime(2026, 12, 24, 11, 0, tzinfo=timezone.utc)
FRIDAY_NOON = datetime(2026, 12, 25, 17, 0, tzinfo=timezone.utc)
NEXT_MONDAY_NOON = datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc)

FPROS = {"standings": [{"teamId": 1, "rank": 2}, {"teamId": 2, "rank": 1}]}


def matchup(week, winner, playoff=False):
    return {
        "matchupPeriodId": week,
        "playoffTierType": "WINNERS_BRACKET" if playoff else "NONE",
        "winner": winner,
        "home": {"teamId": 1, "totalPoints": 100.0 + week},
        "away": {"teamId": 2, "totalPoints": 90.0},
    }


def league(completed, regular_season_weeks, total_weeks):
    """ESPN data with weeks 1..completed played, out of total_weeks (playoffs after regular_season_weeks)."""
    schedule = [
        matchup(week, "HOME" if week <= completed else "UNDECIDED", playoff=week > regular_season_weeks)
        for week in range(1, total_weeks + 1)
    ]
    return {"teams": TEAMS, "schedule": schedule}


@pytest.fixture
def espn():
    with patch("app.fetch_espn_league_data") as mock_fetch:
        yield mock_fetch


@pytest.fixture
def fpros():
    with patch("app.fetch_fantasypros_data", return_value=FPROS) as mock_fetch:
        yield mock_fetch


def snapshot_at(now, week=None, key="key"):
    return ensure_week_snapshot(LEAGUE, SEASON, requested_week=week, fantasypros_key=key, now=now)


def saved_ros(week):
    rankings, _ = get_rankings(LEAGUE, SEASON, week)
    return None if rankings is None else sorted(team["ros_strength"] for team in rankings)


def test_posting_time_is_wednesday_6am_eastern():
    assert last_posting_time(WEDNESDAY_6AM) == WEDNESDAY_6AM
    assert last_posting_time(WEDNESDAY_559AM).day == 16
    assert last_posting_time(FRIDAY_NOON).day == 23
    assert format_posting_time(last_posting_time(FRIDAY_NOON)) == "Wednesday, Dec 23 at 6 AM ET"
    # Summer is Eastern Daylight Time (UTC-4): 6 AM ET is 10:00 UTC.
    assert last_posting_time(datetime(2026, 9, 16, 10, 0, tzinfo=timezone.utc)).day == 16
    assert last_posting_time(datetime(2026, 9, 16, 9, 59, tzinfo=timezone.utc)).day == 9


def test_before_posting_time_runs_from_monday_until_wednesday_6am():
    assert is_before_posting_time(TUESDAY_10AM)
    assert is_before_posting_time(WEDNESDAY_559AM)
    assert is_before_posting_time(NEXT_MONDAY_NOON)
    assert not is_before_posting_time(WEDNESDAY_6AM)
    assert not is_before_posting_time(FRIDAY_NOON)


def test_finished_week_waits_for_wednesday_and_page_shows_previous_week(espn, fpros):
    espn.return_value = league(completed=12, regular_season_weeks=14, total_weeks=17)

    snapshot = snapshot_at(TUESDAY_10AM)

    assert (snapshot.week, snapshot.pending_week) == (11, 12)
    assert snapshot.pending_note == "Week 12 rankings will be posted Wednesday, Dec 23 at 6 AM ET, after waivers clear."
    assert saved_ros(12) is None
    assert saved_ros(11) == ["N/A", "N/A"]  # never posted (new database), so saved now as a past week
    fpros.assert_not_called()

    assert snapshot_at(WEDNESDAY_559AM).week == 11


def test_week_is_posted_at_wednesday_6am_with_ros_and_never_recalculated(espn, fpros):
    espn.return_value = league(completed=12, regular_season_weeks=14, total_weeks=17)

    snapshot = snapshot_at(WEDNESDAY_6AM)

    assert (snapshot.week, snapshot.pending_week) == (12, None)
    assert saved_ros(12) == [1, 2]
    fpros.assert_called_once()

    fpros.reset_mock()
    with patch("app.calculate_power_rankings") as calculate:
        assert snapshot_at(FRIDAY_NOON).week == 12
        assert snapshot_at(NEXT_MONDAY_NOON).week == 12
    calculate.assert_not_called()
    fpros.assert_not_called()


def test_last_regular_season_week_is_posted_with_ros(espn, fpros):
    # Week 14 ended the regular season and the playoffs are being played.
    espn.return_value = league(completed=14, regular_season_weeks=14, total_weeks=17)

    snapshot = snapshot_at(FRIDAY_NOON)

    assert snapshot.week == 14
    assert saved_ros(14) == [1, 2]
    fpros.assert_called_once()


def test_playoff_rounds_are_posted_on_wednesday_too(espn, fpros):
    espn.return_value = league(completed=15, regular_season_weeks=14, total_weeks=17)

    waiting = snapshot_at(TUESDAY_10AM)
    assert (waiting.week, waiting.pending_week) == (14, 15)
    assert waiting.pending_note.startswith("Playoffs Round 1 (Week 15) rankings will be posted Wednesday")

    assert snapshot_at(WEDNESDAY_6AM).week == 15
    assert saved_ros(15) == [1, 2]  # FantasyPros' ranks are today's, so they fit the round being posted now
    fpros.assert_called_once()


def test_playoff_rounds_dont_wait_for_fantasypros(espn, fpros):
    espn.return_value = league(completed=15, regular_season_weeks=14, total_weeks=17)
    fpros.return_value = None

    posted = snapshot_at(WEDNESDAY_6AM)
    assert (posted.week, posted.pending_week) == (15, None)
    assert saved_ros(15) == ["N/A", "N/A"]


def test_final_week_of_a_finished_season_is_saved_as_before(espn, fpros):
    espn.return_value = league(completed=17, regular_season_weeks=14, total_weeks=17)

    assert snapshot_at(TUESDAY_10AM).week == 17
    assert saved_ros(17) == ["N/A", "N/A"]


def test_waits_for_fantasypros_until_thursday_then_posts_without_ros(espn, fpros):
    espn.return_value = league(completed=12, regular_season_weeks=14, total_weeks=17)
    fpros.return_value = None

    waiting = snapshot_at(WEDNESDAY_7AM)
    assert (waiting.week, waiting.pending_week) == (11, 12)
    assert "by Thursday, Dec 24 at 6 AM ET at the latest" in waiting.pending_note
    assert saved_ros(12) is None

    assert snapshot_at(THURSDAY_559AM).week == 11

    posted = snapshot_at(THURSDAY_6AM)
    assert (posted.week, posted.pending_week) == (12, None)
    assert saved_ros(12) == ["N/A", "N/A"]


def test_posts_without_ros_when_no_fantasypros_key_is_set(espn, fpros):
    espn.return_value = league(completed=12, regular_season_weeks=14, total_weeks=17)
    fpros.return_value = None

    assert snapshot_at(WEDNESDAY_7AM, key=None).week == 12
    assert saved_ros(12) == ["N/A", "N/A"]


def test_asking_for_the_waiting_week_shows_the_previous_week(espn, fpros):
    espn.return_value = league(completed=12, regular_season_weeks=14, total_weeks=17)
    snapshot_at(TUESDAY_10AM)

    snapshot = snapshot_at(TUESDAY_10AM, week=12)

    assert (snapshot.week, snapshot.pending_week) == (11, 12)
    assert saved_ros(12) is None


def test_first_week_of_the_season_shows_only_the_note(espn, fpros):
    espn.return_value = league(completed=1, regular_season_weeks=14, total_weeks=17)

    snapshot = snapshot_at(TUESDAY_10AM)

    assert (snapshot.week, snapshot.pending_week) == (None, 1)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("LEAGUE_ID", LEAGUE)
    monkeypatch.setenv("FANTASYPROS_KEY", "key")
    with patch("app.discover_available_seasons", return_value=[SEASON]):
        yield flask_app.test_client()


def at(now):
    """Run app code as if it were now."""
    real_datetime = app_module.datetime

    class FrozenDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    return patch("app.datetime", FrozenDatetime)


def test_page_shows_note_and_hides_waiting_week_from_picker(client, espn, fpros):
    espn.return_value = league(completed=12, regular_season_weeks=14, total_weeks=17)
    frozen = at(TUESDAY_10AM)
    with frozen:
        response = client.get("/")

    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Showing season 2026, Week 11." in html
    assert "Week 12 rankings will be posted Wednesday, Dec 23 at 6 AM ET" in html
    assert '<option value="12"' not in html
    assert '<option value="11" selected' in html


def test_waiting_week_stays_out_of_picker_on_other_weeks_pages(client, espn, fpros):
    espn.return_value = league(completed=12, regular_season_weeks=14, total_weeks=17)
    with at(TUESDAY_10AM):
        client.get("/")
        first_visit = client.get("/?season=2026&week=7").get_data(as_text=True)  # calculates and saves week 7
        espn.reset_mock()
        second_visit = client.get("/?season=2026&week=7").get_data(as_text=True)  # from the database
    espn.assert_not_called()

    for html in (first_visit, second_visit):
        assert "Showing season 2026, Week 7." in html
        assert '<option value="11"' in html
        assert '<option value="12"' not in html
        assert '"week": 12' not in html  # nor in the options the season picker swaps in

    with at(WEDNESDAY_6AM):
        client.get("/")
        html = client.get("/?season=2026&week=7").get_data(as_text=True)
    assert '<option value="12"' in html


def test_page_before_any_week_is_posted(client, espn, fpros):
    espn.return_value = league(completed=1, regular_season_weeks=14, total_weeks=17)
    frozen = at(TUESDAY_10AM)
    with frozen:
        response = client.get("/")

    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "No rankings have been posted for season 2026 yet." in html
    assert "Week 1 rankings will be posted" in html
    assert 'id="rankings-table"' not in html


def test_post_week_endpoint_posts_the_due_week(client, espn, fpros):
    espn.return_value = league(completed=12, regular_season_weeks=14, total_weeks=17)

    frozen = at(WEDNESDAY_559AM)
    with frozen:
        early = client.post("/tasks/post-week").get_json()
    assert early["posted_week"] == 11 and early["waiting_week"] == 12

    frozen = at(WEDNESDAY_6AM)
    with frozen:
        on_time = client.post("/tasks/post-week").get_json()
    assert on_time == {"season": 2026, "posted_week": 12, "waiting_week": None, "note": None}
    assert saved_ros(12) == [1, 2]

    assert client.get("/tasks/post-week").status_code == 405


def test_post_week_command(monkeypatch, espn, fpros):
    monkeypatch.setenv("LEAGUE_ID", LEAGUE)
    espn.return_value = league(completed=14, regular_season_weeks=14, total_weeks=17)
    frozen = at(FRIDAY_NOON)
    with patch("app.discover_available_seasons", return_value=[SEASON]), frozen:
        result = flask_app.test_cli_runner().invoke(args=["post-week"])

    assert result.exit_code == 0, result.output
    assert "Season 2026: latest posted week is 14." in result.output


def saved_playoff_pct(week):
    rankings, _ = get_rankings(LEAGUE, SEASON, week)
    return None if rankings is None else sorted((team.get("playoff_pct") for team in rankings), key=str)


def league_with_espn_odds(completed, regular_season_weeks, total_weeks):
    data = league(completed, regular_season_weeks, total_weeks)
    data["teams"] = [
        {**team, "currentSimulationResults": {"playoffPct": pct}} for team, pct in zip(TEAMS, (0.25, 0.75))
    ]
    return data


def test_week_posted_now_saves_espn_playoff_odds(espn, fpros):
    espn.return_value = league_with_espn_odds(completed=12, regular_season_weeks=14, total_weeks=17)

    assert snapshot_at(WEDNESDAY_6AM).week == 12

    assert saved_playoff_pct(12) == [25.0, 75.0]

    # A past week saved now doesn't get them: ESPN's odds are today's, not week 11's.
    assert snapshot_at(FRIDAY_NOON, week=11).week == 11
    assert saved_playoff_pct(11) == [None, None]


def test_playoff_round_is_posted_without_espn_playoff_odds(espn, fpros):
    espn.return_value = league_with_espn_odds(completed=15, regular_season_weeks=14, total_weeks=17)

    assert snapshot_at(FRIDAY_NOON).week == 15

    assert saved_playoff_pct(15) == [None, None]
