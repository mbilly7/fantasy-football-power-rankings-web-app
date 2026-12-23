"""Title odds: each playoff team's chance to reach the final and win the title, saved with each posted week."""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

import app as app_module
from app import app as flask_app, ensure_week_snapshot
from database import get_playoff_odds, get_rankings, save_rankings, save_season_weeks
from playoff_odds import bracket_order, calculate_title_odds, win_probability

LEAGUE = "123"
SEASON = 2026
REGULAR_WEEKS = 4  # even, so alternating +/- weeks leave every team at its mean
WEDNESDAY_7AM = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def side(tid, points, period, weeks=1):
    return {
        "teamId": tid,
        "totalPoints": points * weeks,
        "pointsByScoringPeriod": {str(period * 10 + w): points for w in range(weeks)},
    }


def game(period, home, away=None, home_points=100.0, away_points=90.0, tier="NONE", winner=None, weeks=1):
    match = {
        "matchupPeriodId": period,
        "playoffTierType": tier,
        "winner": winner if winner is not None else ("HOME" if home_points > away_points else "AWAY"),
        "home": side(home, home_points, period, weeks),
    }
    if away is not None:
        match["away"] = side(away, away_points, period, weeks)
    return match


def bracket_game(period, home, away, winner=None, weeks=1):
    """A winners-bracket game; winner is a team id, or None for a game not played yet."""
    if winner is None:
        return game(period, home, away, 0.0, 0.0, tier="WINNERS_BRACKET", winner="UNDECIDED", weeks=weeks)
    home_points, away_points = (100.0, 90.0) if winner == home else (90.0, 100.0)  # winners score like a bye team
    return game(period, home, away, home_points, away_points, tier="WINNERS_BRACKET", weeks=weeks)


def league(team_count, playoff_count, means=None, playoff_games=(), settings=True, spread=10.0, weeks=1):
    """
    team_count teams (seeded by id) playing REGULAR_WEEKS regular-season weeks. Each team scores its mean
    +/- spread on alternate weeks, so every team has the same week-to-week variation.
    """
    means = means or {}
    teams = [{"id": tid, "name": f"Team {tid}", "playoffSeed": tid} for tid in range(1, team_count + 1)]
    schedule = []
    for week in range(1, REGULAR_WEEKS + 1):
        swing = spread if week % 2 else -spread
        for home in range(1, team_count + 1, 2):
            schedule.append(game(
                week, home, home + 1,
                means.get(home, 100.0) + swing, means.get(home + 1, 100.0) - swing,
                winner="HOME" if home < 3 else "AWAY",
            ))
    schedule.extend(playoff_games)
    data = {"teams": teams, "schedule": schedule}
    if settings:
        data["settings"] = {"scheduleSettings": {"playoffTeamCount": playoff_count, "playoffMatchupPeriodLength": weeks}}
    return data


def by_team(odds):
    return {row["team_id"]: row for row in odds}


def totals(odds):
    return sum(row["title_pct"] for row in odds), sum(row["final_pct"] for row in odds)


# --- The math ---------------------------------------------------------------------------------------

def test_bracket_order_matches_espns_fixed_bracket():
    assert bracket_order(2) == [1, 2]
    assert bracket_order(4) == [1, 4, 2, 3]
    assert bracket_order(8) == [1, 8, 4, 5, 2, 7, 3, 6]


def test_win_probability():
    ratings = {1: (110.0, 10.0), 2: (100.0, 10.0), 3: (100.0, 10.0), 4: (100.0, 0.0), 5: (90.0, 0.0)}
    assert win_probability(2, 3, ratings) == pytest.approx(0.5)
    assert win_probability(1, 2, ratings) == pytest.approx(1 - win_probability(2, 1, ratings))
    assert 0.5 < win_probability(1, 2, ratings) < 1
    # Over a two-week round the better team's edge adds up, so it's likelier to win.
    assert win_probability(1, 2, ratings, weeks=2) > win_probability(1, 2, ratings)
    # Teams that never vary: the higher scorer always wins.
    assert win_probability(4, 5, ratings) == 1.0
    assert win_probability(5, 4, ratings) == 0.0


def test_equal_teams_have_equal_odds_before_the_playoffs():
    odds = calculate_title_odds(league(team_count=8, playoff_count=4), target_week=REGULAR_WEEKS)

    assert [row["seed"] for row in odds] == [1, 2, 3, 4]  # only playoff teams, ties in seed order
    for row in odds:
        assert row["title_pct"] == 25.0
        assert row["final_pct"] == 50.0


def test_the_best_scoring_team_has_the_best_odds():
    data = league(team_count=8, playoff_count=4, means={3: 130.0})
    odds = calculate_title_odds(data, target_week=REGULAR_WEEKS)

    assert odds[0]["team_id"] == 3
    assert odds[0]["title_pct"] > 50
    title_total, final_total = totals(odds)
    assert title_total == pytest.approx(100, abs=0.2)
    assert final_total == pytest.approx(200, abs=0.2)
    # Seed 2 plays seed 3 in the semifinal, so it reaches the final less often than seed 1 does.
    teams = by_team(odds)
    assert teams[2]["final_pct"] < teams[1]["final_pct"]


def test_top_seeds_get_byes_in_a_six_team_bracket():
    odds = calculate_title_odds(league(team_count=8, playoff_count=6), target_week=REGULAR_WEEKS)
    teams = by_team(odds)

    assert sorted(teams) == [1, 2, 3, 4, 5, 6]
    # The 1 and 2 seeds skip the first round, so they need one fewer win.
    assert teams[1]["final_pct"] == teams[2]["final_pct"] == 50.0
    assert teams[3]["final_pct"] == teams[4]["final_pct"] == 25.0
    assert teams[1]["title_pct"] == 25.0 and teams[6]["title_pct"] == 12.5
    assert totals(odds) == (100.0, 200.0)


def test_played_rounds_use_real_results():
    first_round = REGULAR_WEEKS + 1
    data = league(team_count=8, playoff_count=6, playoff_games=[
        game(first_round, 1, tier="WINNERS_BRACKET", winner="UNDECIDED"),  # bye
        game(first_round, 2, tier="WINNERS_BRACKET", winner="UNDECIDED"),  # bye
        bracket_game(first_round, 4, 5, winner=5),
        bracket_game(first_round, 3, 6, winner=6),
        game(first_round, 7, 8, tier="LOSERS_CONSOLATION_LADDER"),
        # The semifinals are already on ESPN's schedule, not played yet.
        bracket_game(first_round + 1, 1, 5),
        bracket_game(first_round + 1, 2, 6),
    ])

    teams = by_team(calculate_title_odds(data, target_week=first_round))
    assert sorted(teams) == [1, 2, 5, 6]  # 3 and 4 lost
    assert all(row["final_pct"] == 50.0 and row["title_pct"] == 25.0 for row in teams.values())

    # Looking back at the last regular-season week, nothing has been played yet.
    assert len(calculate_title_odds(data, target_week=REGULAR_WEEKS)) == 6


def test_finalists_and_champion():
    semis, final = REGULAR_WEEKS + 1, REGULAR_WEEKS + 2
    data = league(team_count=4, playoff_count=4, means={1: 120.0}, playoff_games=[
        bracket_game(semis, 1, 4, winner=1),
        bracket_game(semis, 2, 3, winner=3),
        bracket_game(final, 1, 3, winner=3),
        game(final, 4, 2, tier="WINNERS_CONSOLATION_LADDER"),  # third-place game
    ])

    after_semis = by_team(calculate_title_odds(data, target_week=semis))
    assert sorted(after_semis) == [1, 3]
    assert after_semis[1]["final_pct"] == after_semis[3]["final_pct"] == 100.0
    assert after_semis[1]["title_pct"] > after_semis[3]["title_pct"]

    assert calculate_title_odds(data, target_week=final) == [
        {"team_id": 3, "team_name": "Team 3", "seed": 3, "final_pct": 100.0, "title_pct": 100.0}
    ]


def test_two_week_rounds_favor_the_better_team_more():
    one_week = calculate_title_odds(league(4, 4, means={1: 115.0}), target_week=REGULAR_WEEKS)
    two_week = calculate_title_odds(league(4, 4, means={1: 115.0}, weeks=2), target_week=REGULAR_WEEKS)
    assert by_team(two_week)[1]["title_pct"] > by_team(one_week)[1]["title_pct"]


def test_no_odds_during_the_regular_season():
    data = league(team_count=4, playoff_count=4, playoff_games=[bracket_game(REGULAR_WEEKS + 1, 1, 4)])
    assert calculate_title_odds(data, target_week=REGULAR_WEEKS - 1) is None


def test_no_odds_without_seeds():
    data = league(team_count=4, playoff_count=4)
    for team in data["teams"]:
        del team["playoffSeed"]
    assert calculate_title_odds(data, target_week=REGULAR_WEEKS) is None


def test_playoff_team_count_falls_back_to_the_first_round():
    first_round = REGULAR_WEEKS + 1
    games = [
        game(first_round, 1, tier="WINNERS_BRACKET", winner="UNDECIDED"),  # bye
        game(first_round, 2, tier="WINNERS_BRACKET", winner="UNDECIDED"),  # bye
        bracket_game(first_round, 4, 5),
        bracket_game(first_round, 3, 6),
    ]
    odds = calculate_title_odds(league(8, 6, playoff_games=games, settings=False), target_week=REGULAR_WEEKS)
    assert len(odds) == 6
    assert by_team(odds)[1]["final_pct"] == 50.0


def test_no_odds_when_espns_bracket_doesnt_match():
    first_round = REGULAR_WEEKS + 1
    # The seeds say 1 vs 4 and 2 vs 3, but ESPN pairs them differently.
    wrong_pairing = league(4, 4, playoff_games=[bracket_game(first_round, 1, 3), bracket_game(first_round, 2, 4)])
    assert calculate_title_odds(wrong_pairing, target_week=REGULAR_WEEKS) is None

    missing_result = league(4, 4, playoff_games=[bracket_game(first_round, 1, 4, winner=1)])
    assert calculate_title_odds(missing_result, target_week=first_round) is None


# --- Saved with each posted week -------------------------------------------------------------------

@pytest.fixture
def espn():
    with patch("app.fetch_espn_league_data") as mock_fetch:
        yield mock_fetch


def playoff_league():
    """Round 1 (week 4) is played; the semifinals (week 5) and final (week 6) aren't."""
    first_round = REGULAR_WEEKS + 1
    return league(team_count=8, playoff_count=6, playoff_games=[
        game(first_round, 1, tier="WINNERS_BRACKET", winner="UNDECIDED"),
        game(first_round, 2, tier="WINNERS_BRACKET", winner="UNDECIDED"),
        bracket_game(first_round, 4, 5, winner=4),
        bracket_game(first_round, 3, 6, winner=3),
        bracket_game(first_round + 1, 1, 4),
        bracket_game(first_round + 1, 2, 3),
        bracket_game(first_round + 2, 1, 2),
    ])


def test_posting_a_week_saves_its_odds(espn):
    espn.return_value = playoff_league()

    snapshot = ensure_week_snapshot(LEAGUE, SEASON, now=WEDNESDAY_7AM)
    assert snapshot.week == REGULAR_WEEKS + 1

    saved, odds = get_playoff_odds(LEAGUE, SEASON, REGULAR_WEEKS + 1)
    assert saved and sorted(row["team_id"] for row in odds) == [1, 2, 3, 4]
    # A regular-season week has no odds, and that's saved too, so it isn't worked out again.
    ensure_week_snapshot(LEAGUE, SEASON, requested_week=1, now=WEDNESDAY_7AM)
    assert get_playoff_odds(LEAGUE, SEASON, 1) == (True, None)


def test_a_week_posted_before_odds_existed_gets_them_without_changing_its_rankings(espn):
    week = REGULAR_WEEKS + 1
    posted = [{"team_id": 1, "team_name": "Team 1", "power_rank": 1}]
    save_rankings(LEAGUE, week, SEASON, posted)
    save_season_weeks(LEAGUE, SEASON, [{"week": 1, "label": "Week 1"}, {"week": week, "label": "Playoffs Round 1"}])
    _, posted_at = get_rankings(LEAGUE, SEASON, week)
    espn.return_value = playoff_league()

    assert ensure_week_snapshot(LEAGUE, SEASON, requested_week=week, now=WEDNESDAY_7AM).week == week
    assert get_rankings(LEAGUE, SEASON, week) == (posted, posted_at)
    assert len(get_playoff_odds(LEAGUE, SEASON, week)[1]) == 4

    # From then on the week comes straight from the database.
    espn.reset_mock()
    ensure_week_snapshot(LEAGUE, SEASON, requested_week=week, now=WEDNESDAY_7AM)
    espn.assert_not_called()

    # Weeks before the end of the regular season never need ESPN for odds.
    save_rankings(LEAGUE, 1, SEASON, posted)
    ensure_week_snapshot(LEAGUE, SEASON, requested_week=1, now=WEDNESDAY_7AM)
    espn.assert_not_called()


def test_a_saved_week_still_shows_when_espn_is_down(espn):
    week = REGULAR_WEEKS + 1
    save_rankings(LEAGUE, week, SEASON, [{"team_name": "Team 1"}])
    save_season_weeks(LEAGUE, SEASON, [{"week": week, "label": "Playoffs Round 1"}])
    espn.side_effect = RuntimeError("ESPN unavailable")

    assert ensure_week_snapshot(LEAGUE, SEASON, requested_week=week, now=WEDNESDAY_7AM).week == week
    assert get_playoff_odds(LEAGUE, SEASON, week) == (False, None)  # tried again on a later visit


def test_page_shows_title_odds_for_playoff_weeks(monkeypatch, espn):
    monkeypatch.setenv("LEAGUE_ID", LEAGUE)
    espn.return_value = playoff_league()
    real_datetime = app_module.datetime

    class FrozenDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return WEDNESDAY_7AM if tz is None else WEDNESDAY_7AM.astimezone(tz)

    with patch("app.discover_available_seasons", return_value=[SEASON]), patch("app.datetime", FrozenDatetime):
        client = flask_app.test_client()
        playoff_page = client.get("/").get_data(as_text=True)
        regular_page = client.get(f"/?season={SEASON}&week=1").get_data(as_text=True)

    assert 'id="title-odds"' in playoff_page
    assert "after Playoffs Round 1" in playoff_page
    assert "Team 5" not in playoff_page.split('id="title-odds"')[1].split("</table>")[0]  # knocked out
    assert 'id="title-odds"' not in regular_page
