import pytest
from power_rankings_generator import (
    get_current_week,
    get_team_info,
    calculate_team_scores,
    calculate_ppg,
    calculate_consistency,
    calculate_overall_wins_and_losses,
    build_power_scores,
    rank_teams_by_score,
    calculate_power_rankings,
    parse_fantasypros_ros,
    rank_stat,
)


@pytest.fixture
def sample_schedule():
    return [
        {"matchupPeriodId": 1, "winner": "HOME"},
        {"matchupPeriodId": 1, "winner": "AWAY"},
        {"matchupPeriodId": 2, "winner": "HOME"},
        {"matchupPeriodId": 2, "winner": "UNDECIDED"},
    ]


@pytest.fixture
def sample_teams():
    return [
        {"id": 1, "name": "Team A", "record": {"overall": {"wins": 2, "losses": 0, "ties": 0}}},
        {"id": 2, "name": "Team B", "record": {"overall": {"wins": 1, "losses": 1, "ties": 0}}},
        {"id": 3, "name": "Team C", "record": {"overall": {"wins": 0, "losses": 2, "ties": 0}}},
    ]


@pytest.fixture
def sample_schedule_with_scores():
    return [
        {
            "matchupPeriodId": 1,
            "home": {"teamId": 1, "totalPoints": 100.0},
            "away": {"teamId": 2, "totalPoints": 90.0},
            "winner": "HOME",
        },
        {
            "matchupPeriodId": 1,
            "home": {"teamId": 3, "totalPoints": 80.0},
            "away": {"teamId": 4, "totalPoints": 85.0},
            "winner": "AWAY",
        },
    ]


def test_get_current_week(sample_schedule):
    assert get_current_week(sample_schedule) == 2


def test_get_team_info(sample_teams):
    team_info = get_team_info(sample_teams)
    assert team_info[1]["team_name"] == "Team A"
    assert team_info[1]["record_score"] == 1.0  # 2 wins
    assert team_info[2]["record_score"] == 0.5  # 1 win, 1 loss


def test_calculate_team_scores(sample_schedule_with_scores):
    team_scores = calculate_team_scores(sample_schedule_with_scores)
    assert team_scores[1] == [100.0]
    assert team_scores[2] == [90.0]
    assert team_scores[3] == [80.0]
    assert team_scores[4] == [85.0]


def test_calculate_ppg(sample_schedule_with_scores):
    team_scores = calculate_team_scores(sample_schedule_with_scores)
    ppg, ppg_ranks = calculate_ppg(team_scores)
    assert ppg[1] == 100.0
    assert ppg_ranks[1] == 1  # Best PPG
    assert ppg_ranks[2] == 2


def test_calculate_consistency(sample_schedule_with_scores):
    team_scores = calculate_team_scores(sample_schedule_with_scores)
    ppg, _ = calculate_ppg(team_scores)
    consistency_scores, consistency_ranks = calculate_consistency(ppg, team_scores)
    assert isinstance(consistency_scores[1], float)
    assert consistency_ranks[1] == 1  # Assuming calculation


def test_calculate_overall_wins_and_losses(sample_schedule_with_scores):
    overall_wins, overall_losses, overall_ranks = calculate_overall_wins_and_losses(sample_schedule_with_scores)
    assert overall_wins[1] == 3
    assert overall_losses[1] == 0
    assert overall_ranks[1] == 1 

def test_rank_stat():
    stat_dict = {1: 10, 2: 20, 3: 20}  # Ties
    ranks = rank_stat(stat_dict, reverse=True)
    assert ranks[2] == 1  # Highest
    assert ranks[3] == 1  # Tie
    assert ranks[1] == 3


def test_parse_fantasypros_ros():
    fpros_json = {
        "standings": [
            {"teamId": 1, "rank": 2},
            {"teamId": 2, "rank": 1},
        ]
    }
    teams = [{"id": 1}, {"id": 2}, {"id": 3}]
    ros_map = parse_fantasypros_ros(fpros_json, teams)
    assert ros_map[1] == 2
    assert ros_map[2] == 1
    assert ros_map[3] == 3  # Default


def test_calculate_power_rankings(sample_teams, sample_schedule_with_scores):
    data = {"teams": sample_teams, "schedule": sample_schedule_with_scores}
    ranked_teams = calculate_power_rankings(data)
    assert len(ranked_teams) == 3
    assert ranked_teams[0]["power_rank"] == 1
    assert "pr_score" in ranked_teams[0]

def test_build_power_scores(sample_teams):
    team_info = get_team_info(sample_teams)
    stats = {
        "ppg": {1: 100.0, 2: 90.0, 3: 80.0},
        "ppg_ranks": {1: 1, 2: 2, 3: 3},
        "consistency_scores": {1: 0.1, 2: 0.2, 3: 0.3},
        "consistency_ranks": {1: 3, 2: 2, 3: 1},
        "overall_wins": {1: 2, 2: 1, 3: 0},
        "overall_losses": {1: 0, 2: 1, 3: 2},
        "overall_ranks": {1: 1, 2: 2, 3: 3},
        "ros_strength": {1: 50, 2: 40, 3: 30},
        "ros_ranks": {1: 1, 2: 2, 3: 3},
        "record_ranks": {1: 1, 2: 2, 3: 3},
    }
    weights = {"record": 1.0, "overall": 1.0, "consistency": 1.0, "ppg": 1.0, "ros": 1.0}
    current_week = 3
    power_scores = build_power_scores(team_info, stats, weights, current_week)
    assert len(power_scores) == 3
    assert power_scores[0]["team_id"] == 1
    assert "pr_score" in power_scores[0]
    assert power_scores[0]["pr_score"] == 7.0  # 1+1+3+1+1


def test_rank_teams_by_score():
    power_scores = [
        {"team_id": 1, "pr_score": 10.0},
        {"team_id": 2, "pr_score": 5.0},
        {"team_id": 3, "pr_score": 15.0},
    ]
    ranked = rank_teams_by_score(power_scores)
    # Sorts by pr_score ascending (lower is better)
    assert ranked[0]["power_rank"] == 1
    assert ranked[0]["team_id"] == 2  # pr_score 5.0
    assert ranked[1]["team_id"] == 1  # 10.0
    assert ranked[2]["team_id"] == 3  # 15.0


def test_calculate_power_rankings_respects_target_week_records():
    teams = [
        {"id": 1, "name": "Team A", "record": {"overall": {"wins": 5, "losses": 0, "ties": 0}}},
        {"id": 2, "name": "Team B", "record": {"overall": {"wins": 0, "losses": 5, "ties": 0}}},
    ]
    schedule = [
        {
            "matchupPeriodId": 1,
            "home": {"teamId": 1, "totalPoints": 100.0},
            "away": {"teamId": 2, "totalPoints": 90.0},
            "winner": "HOME",
        },
        {
            "matchupPeriodId": 2,
            "home": {"teamId": 1, "totalPoints": 95.0},
            "away": {"teamId": 2, "totalPoints": 110.0},
            "winner": "AWAY",
        },
    ]
    data = {"teams": teams, "schedule": schedule}
    ranked_teams = calculate_power_rankings(data, target_week=1)
    records = {team["team_name"]: team["record"] for team in ranked_teams}

    assert records["Team A"] == "1-0-0"
    assert records["Team B"] == "0-1-0"


def test_calculate_power_rankings_uses_na_for_ros_without_fpros():
    teams = [
        {"id": 1, "name": "Team A", "record": {"overall": {"wins": 1, "losses": 0, "ties": 0}}},
        {"id": 2, "name": "Team B", "record": {"overall": {"wins": 0, "losses": 1, "ties": 0}}},
    ]
    schedule = [
        {
            "matchupPeriodId": 1,
            "home": {"teamId": 1, "totalPoints": 100.0},
            "away": {"teamId": 2, "totalPoints": 90.0},
            "winner": "HOME",
        }
    ]
    data = {"teams": teams, "schedule": schedule}
    ranked_teams = calculate_power_rankings(data, target_week=1, fpros_json=None)

    ros_values = {team["team_id"]: team["ros_strength"] for team in ranked_teams}
    assert ros_values[1] == "N/A"
    assert ros_values[2] == "N/A"
    

def test_two_week_playoff_matchup_counts_as_two_weeks_and_not_in_record():
    teams = [
        {"id": 1, "name": "Team A", "record": {"overall": {"wins": 0, "losses": 0, "ties": 0}}},
        {"id": 2, "name": "Team B", "record": {"overall": {"wins": 0, "losses": 0, "ties": 0}}},
    ]
    schedule = [
        {
            "matchupPeriodId": 1,
            "playoffTierType": "NONE",
            "home": {"teamId": 1, "totalPoints": 100.0, "pointsByScoringPeriod": {"1": 100.0}},
            "away": {"teamId": 2, "totalPoints": 90.0, "pointsByScoringPeriod": {"1": 90.0}},
            "winner": "HOME",
        },
        {
            "matchupPeriodId": 2,
            "playoffTierType": "WINNERS_BRACKET",
            "home": {"teamId": 1, "totalPoints": 210.0, "pointsByScoringPeriod": {"2": 100.0, "3": 110.0}},
            "away": {"teamId": 2, "totalPoints": 230.0, "pointsByScoringPeriod": {"2": 120.0, "3": 110.0}},
            "winner": "AWAY",
        },
    ]

    ranked = {t["team_id"]: t for t in calculate_power_rankings({"teams": teams, "schedule": schedule}, target_week=2)}

    # Three NFL weeks of scoring, not two matchups
    assert ranked[1]["ppg"] == round((100 + 100 + 110) / 3, 2)
    assert ranked[2]["ppg"] == round((90 + 120 + 110) / 3, 2)
    # The playoff loss doesn't change the regular-season record
    assert ranked[1]["record"] == "1-0-0"
    assert ranked[2]["record"] == "0-1-0"


def test_overall_wins_include_teams_on_bye():
    schedule = [
        {
            "matchupPeriodId": 1,
            "home": {"teamId": 1, "totalPoints": 100.0},
            "away": {"teamId": 2, "totalPoints": 90.0},
            "winner": "HOME",
        },
        {"matchupPeriodId": 1, "home": {"teamId": 3, "totalPoints": 95.0}, "winner": "UNDECIDED"},  # bye
    ]
    overall_wins, overall_losses, _ = calculate_overall_wins_and_losses(schedule)
    assert (overall_wins[1], overall_losses[1]) == (2, 0)
    assert (overall_wins[3], overall_losses[3]) == (1, 1)
    assert (overall_wins[2], overall_losses[2]) == (0, 2)


def _odds_league(pcts):
    teams = [
        {"id": tid, "name": f"Team {tid}", "record": {"overall": {"wins": 0, "losses": 0, "ties": 0}},
         "currentSimulationResults": {"playoffPct": pct}}
        for tid, pct in pcts.items()
    ]
    schedule = [{
        "matchupPeriodId": 1, "playoffTierType": "NONE", "winner": "HOME",
        "home": {"teamId": 1, "totalPoints": 120.0}, "away": {"teamId": 2, "totalPoints": 90.0},
    }]
    return {"teams": teams, "schedule": schedule}


def test_parse_espn_playoff_odds_reads_fractions_and_percents():
    from power_rankings_generator import parse_espn_playoff_odds
    fractions = [{"id": 1, "currentSimulationResults": {"playoffPct": 0.873}},
                 {"id": 2, "currentSimulationResults": {"playoffPct": 0.127}}]
    percents = [{"id": 1, "currentSimulationResults": {"playoffPct": 87.3}},
                {"id": 2, "currentSimulationResults": {"playoffPct": 12.7}}]
    assert parse_espn_playoff_odds(fractions) == {1: 87.3, 2: 12.7}
    assert parse_espn_playoff_odds(percents) == {1: 87.3, 2: 12.7}
    assert parse_espn_playoff_odds([{"id": 1}, {"id": 2, "currentSimulationResults": {}}]) == {}


def test_espn_playoff_odds_are_shown_but_never_change_the_score():
    # Team 2 has much better ESPN playoff odds, but loses the only game.
    data = _odds_league({1: 0.05, 2: 0.95})
    without = calculate_power_rankings(data)
    with_odds = calculate_power_rankings(data, include_playoff_odds=True)

    assert [(t["team_id"], t["pr_score"], t["power_rank"]) for t in with_odds] == \
        [(t["team_id"], t["pr_score"], t["power_rank"]) for t in without]
    assert {t["team_id"]: t["playoff_pct"] for t in with_odds} == {1: 5.0, 2: 95.0}
    assert all("playoff_pct" not in t for t in without)
