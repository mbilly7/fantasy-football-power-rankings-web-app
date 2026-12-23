"""
Title odds: each playoff team's chance to reach the final and to win the title.

The winners bracket is rebuilt from ESPN's playoff seeds and playoff team count, using ESPN's fixed bracket
(no reseeding; when the team count isn't a power of two, the top seeds get first-round byes). Rounds already
played use their real results. Every game still to play is decided by each team's scoring through the week
shown: a team's score in a round is treated as normally distributed, with its weekly mean and standard
deviation for each week of the round. The odds come from working through every way the rest of the bracket
can go, so they're exact for that model and the same every time they're calculated.
"""
import logging
import statistics
from math import erf, sqrt

from power_rankings_generator import calculate_team_scores, is_playoff_matchup

logger = logging.getLogger(__name__)

WINNERS_BRACKET = "WINNERS_BRACKET"


class BracketMismatch(Exception):
    """The schedule's winners-bracket games don't fit the bracket built from the seeds."""


def bracket_order(size):
    """Seeds in bracket order for a power-of-two bracket, e.g. 8 -> [1, 8, 4, 5, 2, 7, 3, 6]."""
    order = [1]
    while len(order) < size:
        slots = len(order) * 2
        order = [seed for top in order for seed in (top, slots + 1 - top)]
    return order


def regular_season_end(schedule):
    """The last regular-season matchup period (the same rule the week picker uses)."""
    return max((m["matchupPeriodId"] for m in schedule if not is_playoff_matchup(m)), default=0)


def playoff_team_count(data, schedule, first_playoff_period):
    """
    ESPN's playoff team count (settings.scheduleSettings.playoffTeamCount), or, if the settings weren't
    fetched, the number of teams listed in the first round of the winners bracket.
    """
    count = ((data.get("settings") or {}).get("scheduleSettings") or {}).get("playoffTeamCount")
    if count:
        return int(count)
    first_round_teams = {
        match[side]["teamId"]
        for match in schedule
        if match.get("matchupPeriodId") == first_playoff_period and match.get("playoffTierType") == WINNERS_BRACKET
        for side in ("home", "away")
        if match.get(side)
    }
    return len(first_round_teams) or None


def round_length(data, schedule, period):
    """How many NFL weeks a playoff round covers (two-week rounds score both weeks)."""
    lengths = [
        len(match[side].get("pointsByScoringPeriod") or {})
        for match in schedule
        if match.get("matchupPeriodId") == period
        for side in ("home", "away")
        if match.get(side)
    ]
    if lengths and max(lengths):
        return max(lengths)
    length = ((data.get("settings") or {}).get("scheduleSettings") or {}).get("playoffMatchupPeriodLength")
    return int(length) if length else 1


def normal_cdf(x):
    return 0.5 * (1 + erf(x / sqrt(2)))


def win_probability(team_a, team_b, ratings, weeks=1):
    """Chance team_a outscores team_b over a round of `weeks` weeks. ratings: {team_id: (mean, stdev)}."""
    mean_a, sd_a = ratings[team_a]
    mean_b, sd_b = ratings[team_b]
    spread = sqrt(sd_a ** 2 + sd_b ** 2)
    if spread == 0:
        return 1.0 if mean_a > mean_b else 0.0 if mean_a < mean_b else 0.5
    # Over k weeks the mean gap grows k times and the spread sqrt(k) times.
    return normal_cdf((mean_a - mean_b) * sqrt(weeks) / spread)


def team_ratings(schedule, team_ids):
    """
    (mean, stdev) of each team's weekly scores. A team with fewer than two scores gets the league's
    typical stdev, so its games aren't treated as certain.
    """
    team_scores = calculate_team_scores(schedule)
    stdevs = [statistics.stdev(scores) for scores in team_scores.values() if len(scores) > 1]
    league_stdev = statistics.mean(stdevs) if stdevs else 0.0
    ratings = {}
    for tid in team_ids:
        scores = team_scores.get(tid) or [0.0]
        ratings[tid] = (statistics.mean(scores), statistics.stdev(scores) if len(scores) > 1 else league_stdev)
    return ratings


def bracket_games(schedule, period):
    """Head-to-head winners-bracket games in a matchup period (byes have no away team)."""
    return [
        match
        for match in schedule
        if match.get("matchupPeriodId") == period
        and match.get("playoffTierType") == WINNERS_BRACKET
        and match.get("home")
        and match.get("away")
    ]


def find_game(games, team_a, team_b):
    """
    The game between team_a and team_b, or None if neither team is listed. Raises BracketMismatch if either
    one is listed against a different opponent.
    """
    for match in games:
        teams = {match["home"]["teamId"], match["away"]["teamId"]}
        if teams == {team_a, team_b}:
            return match
        if teams & {team_a, team_b}:
            raise BracketMismatch(f"teams {sorted(teams)} play each other, not {team_a} vs {team_b}")
    return None


def game_winner(match):
    winner = match.get("winner")
    if winner == "HOME":
        return match["home"]["teamId"]
    if winner == "AWAY":
        return match["away"]["teamId"]
    return None


def play_round_game(side_a, side_b, period, target_week, played, upcoming, ratings, weeks):
    """
    Winner chances for one bracket game. side_a and side_b are {team_id: chance of being in this game}.
    Returns (winner chances, loser) where loser is set only for a game already played.
    """
    if not side_a or not side_b:  # a first-round bye
        return dict(side_a or side_b), None
    single_a = next(iter(side_a)) if len(side_a) == 1 else None
    single_b = next(iter(side_b)) if len(side_b) == 1 else None

    if period <= target_week:
        # Already played by the week shown, so both teams are known and ESPN has the result.
        if single_a is None or single_b is None:
            raise BracketMismatch(f"round in matchup period {period} was played but earlier results are missing")
        match = find_game(played, single_a, single_b)
        winner = game_winner(match) if match else None
        if winner is None:
            raise BracketMismatch(f"no result for {single_a} vs {single_b} in matchup period {period}")
        return {winner: 1.0}, single_b if winner == single_a else single_a

    if single_a is not None and single_b is not None:
        find_game(upcoming, single_a, single_b)  # if ESPN has set this game already, check it's the same one

    winners = {}
    for team_a, chance_a in side_a.items():
        for team_b, chance_b in side_b.items():
            meet = chance_a * chance_b
            a_wins = win_probability(team_a, team_b, ratings, weeks)
            winners[team_a] = winners.get(team_a, 0.0) + meet * a_wins
            winners[team_b] = winners.get(team_b, 0.0) + meet * (1 - a_wins)
    return winners, None


def calculate_title_odds(data, target_week):
    """
    Title odds for the teams still alive in the winners bracket after target_week.

    Args:
        data (dict): ESPN league data: 'teams' (with playoffSeed), 'schedule' and, ideally, 'settings'.
        target_week (int): The matchup period shown. Only games through it count as played.

    Returns:
        list | None: [{"team_id", "team_name", "seed", "final_pct", "title_pct"}], best title odds first,
            or None before the regular season is over or if the bracket can't be worked out.
    """
    schedule = data.get("schedule") or []
    regular_end = regular_season_end(schedule)
    if not regular_end or target_week < regular_end:
        return None

    count = playoff_team_count(data, schedule, regular_end + 1)
    seeds = {team.get("playoffSeed"): team for team in data.get("teams") or []}
    if not count or count < 2 or any(seed not in seeds for seed in range(1, count + 1)):
        logger.info("No title odds for week %s: playoff seeds or team count unavailable", target_week)
        return None

    size = 1
    while size < count:
        size *= 2
    rounds = size.bit_length() - 1
    bracket_teams = {seeds[seed]["id"]: seed for seed in range(1, count + 1)}

    played_schedule = [m for m in schedule if m.get("matchupPeriodId", 0) <= target_week]
    ratings = team_ratings(played_schedule, bracket_teams)

    sides = [{seeds[seed]["id"]: 1.0} if seed <= count else {} for seed in bracket_order(size)]
    eliminated = set()
    final_chances = {}
    try:
        for round_number in range(1, rounds + 1):
            period = regular_end + round_number
            if round_number == rounds:
                for side in sides:
                    for tid, chance in side.items():
                        final_chances[tid] = chance
            played = bracket_games(played_schedule, period)
            upcoming = bracket_games(schedule, period)
            weeks = round_length(data, schedule, period)
            next_sides = []
            for side_a, side_b in zip(sides[::2], sides[1::2]):
                winners, loser = play_round_game(
                    side_a, side_b, period, target_week, played, upcoming, ratings, weeks
                )
                if loser is not None:
                    eliminated.add(loser)
                next_sides.append(winners)
            sides = next_sides
    except BracketMismatch as exc:
        logger.warning("No title odds for week %s: bracket doesn't match ESPN's schedule (%s)", target_week, exc)
        return None

    title_chances = sides[0]
    names = {team["id"]: team.get("name", "") for team in data["teams"]}
    odds = [
        {
            "team_id": tid,
            "team_name": names[tid],
            "seed": seed,
            "final_pct": round(100 * final_chances.get(tid, 0.0), 1),
            "title_pct": round(100 * title_chances.get(tid, 0.0), 1),
        }
        for tid, seed in bracket_teams.items()
        if tid not in eliminated
    ]
    odds.sort(key=lambda row: (-title_chances.get(row["team_id"], 0.0), row["seed"]))
    return odds
