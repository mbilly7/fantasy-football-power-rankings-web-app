import logging
import statistics
from collections import defaultdict

logger = logging.getLogger(__name__)

BASE_WEIGHTS = {
    "record": 1.0,
    "overall": 1.0,
    "consistency": 1.0,
    "ppg": 1.0,
    "ros": 1.2,
}
# Record weight grows as the season progresses: week 1, week 2, then week 3 onward.
EARLY_RECORD_MULTIPLIERS = {1: 1.2, 2: 2.4}
FULL_RECORD_MULTIPLIER = 3.0
# Consistency needs a few games of variance before it means anything.
CONSISTENCY_MIN_WEEK = 3
DEFAULT_ROS_STRENGTH = 50

def get_current_week(schedule):
    """
    Returns the current week number based on the schedule.
    Only considers matchups with a decided winner.
    
    Args:
        schedule (list): List of matchup dictionaries.
    
    Returns:
        int: The highest matchupPeriodId with a decided winner.
    """
    return max(
        m["matchupPeriodId"]
        for m in schedule
        if m.get("winner") and m["winner"] != "UNDECIDED"
    )

def summarize_record(wins, losses, ties):
    """Format a win-loss-tie record and compute its win percentage (ties count as half a win)."""
    games_played = wins + losses + ties
    return {
        "record_str": f"{wins}-{losses}-{ties}",
        "record_score": (wins + 0.5 * ties) / games_played if games_played else 0,
        "games_played": games_played,
    }


def get_team_info(teams, records=None):
    """
    Extracts basic team information and computes record score.
    
    Args:
        teams (list): List of team dictionaries.
        records (dict, optional): Mapping of team ID to {"wins", "losses", "ties"}.
            Defaults to each team's current overall record from ESPN.
    
    Returns:
        dict: Mapping of team ID to team info dictionary.
    """
    team_info = {}
    for team in teams:
        tid = team["id"]
        record = records[tid] if records is not None else team["record"]["overall"]
        team_info[tid] = {
            "team_name": team["name"],
            **summarize_record(record["wins"], record["losses"], record["ties"]),
        }
    return team_info


def is_playoff_matchup(match):
    """Playoff and consolation matchups have a playoffTierType other than NONE."""
    return match.get("playoffTierType", "NONE") != "NONE"


def derive_records_from_schedule(teams, schedule):
    """Derive per-team regular-season record from played matchups in schedule (playoff games don't count)."""
    records = {team["id"]: {"wins": 0, "losses": 0, "ties": 0} for team in teams}

    for match in schedule:
        if is_playoff_matchup(match):
            continue
        home = match.get("home")
        away = match.get("away")
        winner = match.get("winner")
        if not home or not away or not winner or winner == "UNDECIDED":
            continue

        home_tid = home["teamId"]
        away_tid = away["teamId"]
        if home_tid not in records or away_tid not in records:
            continue
        if winner == "HOME":
            records[home_tid]["wins"] += 1
            records[away_tid]["losses"] += 1
        elif winner == "AWAY":
            records[away_tid]["wins"] += 1
            records[home_tid]["losses"] += 1
        elif winner == "TIE":
            records[home_tid]["ties"] += 1
            records[away_tid]["ties"] += 1

    return records

def get_weekly_scores(schedule):
    """
    Points scored by each team in each NFL week.

    Multi-week matchups (e.g. two-week playoff rounds) are split into their individual weeks
    using pointsByScoringPeriod, so every score covers exactly one week. Teams on a bye
    (a matchup with only a home side) still scored that week and are included.

    Args:
        schedule (list): List of matchup dictionaries.

    Returns:
        dict: {scoring_period: {team_id: points}}
    """
    weekly_scores = defaultdict(dict)
    for match in schedule:
        for side in ("home", "away"):
            team = match.get(side)
            if not team:
                continue
            points_by_period = team.get("pointsByScoringPeriod") or {
                match["matchupPeriodId"]: team["totalPoints"]
            }
            for period, points in points_by_period.items():
                weekly_scores[int(period)][team["teamId"]] = points
    return weekly_scores


def calculate_team_scores(schedule):
    """
    Collects each team's weekly scores.
    
    Args:
        schedule (list): List of matchup dictionaries.
    
    Returns:
        defaultdict: Mapping of team ID to list of scores, one per NFL week played.
    """
    team_scores = defaultdict(list)
    for _, scores in sorted(get_weekly_scores(schedule).items()):
        for tid, points in scores.items():
            team_scores[tid].append(points)
    return team_scores

def calculate_ppg(team_scores):
    """
    Calculate points-per-game (PPG) per team and return PPG values and PPG ranks.
    
    Args:
        team_scores (dict): Mapping of team ID to list of scores.
    
    Returns:
        tuple: (team_ppg, ppg_ranks)
            team_ppg (dict): {team_id: ppg}
            ppg_ranks (dict): {team_id: rank} (1 = best)
    """
    team_ppg = {tid: sum(scores) / len(scores) if scores else 0 for tid, scores in team_scores.items()}
    ppg_ranks = rank_stat(team_ppg, reverse=True)
    return team_ppg, ppg_ranks

def calculate_consistency(team_ppg, team_scores):
    """
    Calculate consistency score per team and return scores and ranks.
    
    Consistency formula: ((PPG - 3 * STDDEV) / (0.75 * league_avg_ppg))
    
    Args:
        team_ppg (dict): Mapping of team ID to PPG.
        team_scores (dict): Mapping of team ID to list of scores.
    
    Returns:
        tuple: (team_consistency_scores, consistency_ranks)
            team_consistency_scores (dict): raw consistency values
            consistency_ranks (dict): {team_id: rank} (1 = best)
    """
    team_stdev = {tid: statistics.stdev(scores) if len(scores) > 1 else 0 for tid, scores in team_scores.items()}
    league_avg_ppg = sum(team_ppg.values()) / len(team_ppg) if team_ppg else 0

    team_consistency_scores = {
        tid: ((team_ppg[tid] - 3 * team_stdev[tid]) / (0.75 * league_avg_ppg)) if league_avg_ppg else 0
        for tid in team_ppg
    }

    consistency_ranks = rank_stat(team_consistency_scores, reverse=True)
    return team_consistency_scores, consistency_ranks

def calculate_overall_wins_and_losses(schedule):
    """
    Calculates overall wins and losses for each team: each week, a team "beats" every
    team that scored less than it that week. Returns overall wins/losses plus overall
    ranks (ties allowed).
    
    Args:
        schedule (list): List of matchup dictionaries.
    
    Returns:
        tuple: (overall_wins, overall_losses, overall_ranks)
    """
    overall_wins = defaultdict(int)
    overall_losses = defaultdict(int)

    for scores in get_weekly_scores(schedule).values():
        sorted_week = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        for i, (tid, _) in enumerate(sorted_week):
            overall_wins[tid] += len(sorted_week) - 1 - i
            overall_losses[tid] += i

    overall_ranks = rank_stat(overall_wins, reverse=True)
    return overall_wins, overall_losses, overall_ranks

def rank_stat(stat_dict, reverse=True):
    """
    Assigns ranks to each team for a given stat.
    Lower rank is better (1 is best).
    Args:
        stat_dict (dict): Mapping of team ID to stat value.
        reverse (bool): If True, higher stat is better (rank 1). If False, lower stat is better.
    Returns:
        dict: Mapping of team ID to rank (1-based).
    """
    sorted_items = sorted(stat_dict.items(), key=lambda x: x[1], reverse=reverse)
    ranks = {}
    prev_value = None
    prev_rank = 0
    for idx, (tid, value) in enumerate(sorted_items, start=1):
        if value == prev_value:
            ranks[tid] = prev_rank
        else:
            ranks[tid] = idx
            prev_rank = idx
            prev_value = value
    return ranks

def build_power_scores(team_info, stats, weights, current_week):
    """
    Combines all metrics to build a power score for each team using rank-based scoring.
    Lower PR score is better.

    Args:
        team_info (dict): Team info mapping.
        stats (dict): Dict containing per-team stats and ranks. Expected keys:
            - 'ppg', 'ppg_ranks'
            - 'consistency_scores', 'consistency_ranks'
            - 'overall_wins', 'overall_losses', 'overall_ranks'
            - 'ros_strength', 'ros_ranks'
        weights (dict): Weights for categories. Expected keys: 'record','overall','consistency','ppg','ros'
        current_week (int): Current week number.

    Returns:
        list: List of team power score dictionaries.
    """
    # record ranks derived from team_info
    record_ranks = rank_stat({tid: info["record_score"] for tid, info in team_info.items()}, reverse=True)

    power_scores = []
    for tid, info in team_info.items():
        record_val = record_ranks[tid] * weights.get("record", 1.0)
        overall_val = stats["overall_ranks"][tid] * weights.get("overall", 1.0)
        consistency_val = (
            stats["consistency_ranks"][tid] * weights.get("consistency", 1.0)
            if current_week >= CONSISTENCY_MIN_WEEK
            else 0
        )
        ppg_val = stats["ppg_ranks"][tid] * weights.get("ppg", 1.0)
        ros_val = stats["ros_ranks"][tid] * weights.get("ros", 1.0)

        pr_score = record_val + overall_val + consistency_val + ppg_val + ros_val

        power_scores.append({
            "team_id": tid,
            "team_name": info["team_name"],
            "record": info["record_str"],
            "overall_wins": f"{stats['overall_wins'][tid]}-{stats['overall_losses'][tid]}",
            "consistency": stats["consistency_ranks"].get(tid, None),
            "ppg": round(stats["ppg"].get(tid, 0), 2),
            "ros_strength": stats["ros_strength"].get(tid, DEFAULT_ROS_STRENGTH),
            "pr_score": round(pr_score, 2),
        })

    return power_scores

def rank_teams_by_score(power_scores):
    """
    Ranks teams by their power score and assigns rank and change.
    
    Args:
        power_scores (list): List of team power score dictionaries.
    
    Returns:
        list: Sorted list of team power score dictionaries with rank.
    """
    sorted_scores = sorted(power_scores, key=lambda x: x["pr_score"])
    for rank, entry in enumerate(sorted_scores, start=1):
        entry["power_rank"] = rank
        entry["change"] = "–"  # Placeholder
    return sorted_scores

def parse_fantasypros_ros(fpros_json, teams=None):
    """
    Parse FantasyPros league analysis JSON and return a mapping of team_id -> ROS rank.

    Assumes the fpros JSON contains a top-level 'standings' list where each entry
    includes 'teamId' and 'rank' (matches fpros-example.json). Returns a dict
    mapping team_id (int) -> rank (int). If `teams` is provided any missing team
    will be given the default rank = number of teams.
    """
    standings = fpros_json.get("standings", [])
    ros_map = {int(entry["teamId"]): int(entry["rank"]) for entry in standings}

    if teams:
        default_rank = len(teams)
        for team in teams:
            ros_map.setdefault(team["id"], default_rank)

    return ros_map

def resolve_ros(teams, fpros_json=None, ros_strength=None):
    """
    Choose the rest-of-season data source.

    Returns:
        tuple: (ros_strength_map, ros_ranks) — values to display and ranks to score with.
    """
    if fpros_json:
        # FantasyPros already provides ranks, so display and scoring use the same numbers.
        ros_ranks = parse_fantasypros_ros(fpros_json, teams=teams)
        return ros_ranks.copy(), ros_ranks
    if ros_strength is not None:
        return ros_strength, rank_stat(ros_strength, reverse=True)
    # For historical weeks where ROS data is not available, neutralize ROS scoring.
    return {team["id"]: "N/A" for team in teams}, {team["id"]: 1 for team in teams}


def parse_espn_playoff_odds(teams):
    """
    ESPN's own playoff odds (the ones on the league standings page), as a percent per team ID.

    ESPN works these out with its own season simulation and sends them, with the mStandings view, as
    teams[].currentSimulationResults.playoffPct. They're today's odds only. Returns an empty dict if ESPN
    sent none. The scale is checked rather than assumed: the odds of all teams add up to the number of
    playoff spots, so if no team is above 1 ESPN sent fractions (0.87), and otherwise percents (87).
    """
    raw = {}
    for team in teams:
        pct = (team.get("currentSimulationResults") or {}).get("playoffPct")
        if isinstance(pct, (int, float)) and not isinstance(pct, bool):
            raw[team["id"]] = float(pct)
    if not raw:
        return {}
    scale = 100.0 if max(raw.values()) <= 1 else 1.0
    return {tid: round(min(max(pct * scale, 0.0), 100.0), 1) for tid, pct in raw.items()}


def build_weights(current_week, weights_override=None):
    """Category weights for the given week, with the record weight scaled up as the season progresses."""
    weights = BASE_WEIGHTS.copy()
    weights["record"] *= EARLY_RECORD_MULTIPLIERS.get(max(current_week, 1), FULL_RECORD_MULTIPLIER)
    if weights_override:
        weights.update(weights_override)
    return weights


def calculate_power_rankings(
    data, ros_strength=None, fpros_json=None, weights_override=None, target_week=None, include_playoff_odds=False
):
    """
    Calculate power rankings for all teams.

    This function orchestrates the entire power ranking computation:
    - Builds per-team info and per-team stats (PPG, consistency, overall wins/losses, ROS).
    - Converts raw stats into ranks (ties allowed) and combines those ranks using
      configured weights to produce a composite PR score (lower is better).
    - Returns a list of teams sorted by PR score with assigned power_rank values.

    Args:
        data (dict): Dictionary containing 'teams' (list of team dicts) and
                     'schedule' (list of matchup dicts).
        ros_strength (dict, optional): Rest-of-season roster strength keyed by team ID
                                       (higher is better). Ignored if fpros_json is given.
        fpros_json (dict, optional): FantasyPros league analysis JSON; its ranks are used
                                     for ROS strength when provided.
        weights_override (dict, optional): Category weights that replace the defaults.
        target_week (int, optional): Only use matchups up to and including this week.
        include_playoff_odds (bool, optional): Add ESPN's playoff odds to each team as "playoff_pct". They're
            today's odds, so only the week being posted now should ask for them. They're shown in the table
            but never count toward the PR score.

    If neither ROS source is provided, ROS shows "N/A" and does not affect scoring.

    Returns:
        list: Ranked list of team power score dictionaries (best team first).
    """
    teams = data["teams"]
    schedule = data["schedule"]

    if target_week is not None:
        schedule = [m for m in schedule if m.get("matchupPeriodId", 0) <= target_week]
        logger.info("Applied target_week=%s; processing %s matchup(s)", target_week, len(schedule))

    num_teams = len(teams)
    logger.info("Calculating power rankings for %s team(s)", num_teams)

    current_week = get_current_week(schedule)
    weights = build_weights(current_week, weights_override)
    ros_strength_map, ros_ranks = resolve_ros(teams, fpros_json=fpros_json, ros_strength=ros_strength)

    # Records come from the schedule (not teams[].record) so historical weeks are accurate.
    team_info = get_team_info(teams, records=derive_records_from_schedule(teams, schedule))
    team_scores = calculate_team_scores(schedule)
    team_ppg, ppg_ranks = calculate_ppg(team_scores)
    consistency_scores, consistency_ranks = calculate_consistency(team_ppg, team_scores)
    overall_wins, overall_losses, overall_ranks = calculate_overall_wins_and_losses(schedule)

    stats = {
        "ppg": team_ppg,
        "ppg_ranks": ppg_ranks,
        "consistency_scores": consistency_scores,
        "consistency_ranks": consistency_ranks,
        "overall_wins": overall_wins,
        "overall_losses": overall_losses,
        "overall_ranks": overall_ranks,
        "ros_strength": ros_strength_map,
        "ros_ranks": ros_ranks,
    }

    power_scores = build_power_scores(team_info, stats, weights, current_week)
    ranked_teams = rank_teams_by_score(power_scores)
    if include_playoff_odds:
        # Added after scoring and ranking, so ESPN's playoff odds can't affect the PR score.
        playoff_odds = parse_espn_playoff_odds(teams)
        for entry in ranked_teams:
            if entry["team_id"] in playoff_odds:
                entry["playoff_pct"] = playoff_odds[entry["team_id"]]
    logger.info("Finished calculating power rankings for %s team(s)", len(ranked_teams))

    return ranked_teams
