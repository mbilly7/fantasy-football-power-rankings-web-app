import os
import logging
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import click
import requests
from flask import Flask, jsonify, render_template, request
from dotenv import load_dotenv
from power_rankings_generator import calculate_power_rankings, is_playoff_matchup
from playoff_odds import calculate_title_odds
from database import (
    init_db,
    get_default_league_id,
    get_rankings,
    get_available_seasons,
    get_available_weeks,
    get_discovered_seasons,
    get_season_weeks,
    get_all_season_weeks,
    save_season_weeks,
    get_season_sync_status_map,
    upsert_season_sync_status,
    save_rankings,
    get_playoff_odds,
    save_playoff_odds,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(name)s:%(message)s",
    stream=sys.stdout,
    force=True,
)

app = Flask(__name__)
app.logger.setLevel(logging.INFO)
logger = logging.getLogger(__name__)
# Load .env before init_db(), which saves LEAGUE_ID as the default league (and labels rankings saved
# before multi-league support with it).
load_dotenv()
init_db()
EARLIEST_PLAUSIBLE_ESPN_SEASON = 2000
# ESPN's season endpoint 404s for seasons before this; they're only served by the leagueHistory endpoint.
FIRST_SEASON_ENDPOINT_SEASON = 2018
ESPN_FFL_API = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl"
# How often to re-check the current season with ESPN while it has no completed weeks yet.
CURRENT_SEASON_REPROBE_INTERVAL = timedelta(hours=1)
# Each week's rankings are posted once, on the Wednesday morning after the week ends (once waivers clear),
# and then kept as saved. From Monday until then, the page keeps showing the previous posted week.
POSTING_TIMEZONE = "America/New_York"
POSTING_WEEKDAY = 2  # Wednesday (Monday is 0)
POSTING_HOUR = 6
# If FantasyPros has no rest-of-season ranks when a regular-season week is due, keep trying for this long
# after the posting time, then post the week without them.
ROS_RETRY_WINDOW = timedelta(hours=24)


@dataclass(frozen=True)
class Config:
    league_id: str
    swid: Optional[str]
    espn_s2: Optional[str]
    fantasypros_key: Optional[str]


@dataclass(frozen=True)
class Selection:
    season: Optional[int]  # None means "latest known season"
    week: Optional[int]  # None means "latest completed week"


@dataclass(frozen=True)
class Snapshot:
    """
    The saved week of rankings to show. week is None when no week of the season has been posted yet.
    pending_week is the season's latest completed week while it waits to be posted, with pending_note saying when.
    """
    season: int
    week: Optional[int]
    pending_week: Optional[int] = None
    pending_note: Optional[str] = None


class RequestError(Exception):
    """Raised to end a request with a plain-text error response."""

    def __init__(self, message, status_code):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@app.errorhandler(RequestError)
def handle_request_error(error):
    return error.message, error.status_code


def current_year():
    return datetime.now(timezone.utc).year


def posting_timezone():
    try:
        return ZoneInfo(POSTING_TIMEZONE)
    except ZoneInfoNotFoundError:
        logger.warning("Time zone %s not found; using UTC-5 for posting times", POSTING_TIMEZONE)
        return timezone(timedelta(hours=-5), "ET")


def last_posting_time(now):
    """The most recent posting time (Wednesday 6 AM ET) at or before now, in ET."""
    local = now.astimezone(posting_timezone())
    days_back = (local.weekday() - POSTING_WEEKDAY) % 7
    posting_time = (local - timedelta(days=days_back)).replace(hour=POSTING_HOUR, minute=0, second=0, microsecond=0)
    if posting_time > local:
        posting_time -= timedelta(days=7)
    return posting_time


def is_before_posting_time(now):
    """
    True from Monday 00:00 ET until this week's posting time. A week that has just finished waits for
    waivers to clear, so it isn't posted yet.
    """
    local = now.astimezone(posting_timezone())
    return local.weekday() < POSTING_WEEKDAY or (local.weekday() == POSTING_WEEKDAY and local.hour < POSTING_HOUR)


def format_posting_time(posting_time):
    """e.g. "Wednesday, Dec 23 at 6 AM ET"."""
    hour = posting_time.hour % 12 or 12
    meridiem = "AM" if posting_time.hour < 12 else "PM"
    return f"{posting_time:%A, %b} {posting_time.day} at {hour} {meridiem} ET"


def format_last_updated(timestamp):
    if not timestamp:
        return None
    if timestamp.tzinfo:
        return timestamp.strftime("%Y-%m-%d %H:%M:%S %Z")
    return timestamp.strftime("%Y-%m-%d %H:%M:%S")

def fetch_espn_league_data(league_id, league_season, swid=None, espn_s2=None, timeout=10):
    """
    Fetch league JSON from ESPN.

    Args:
        league_id (str|int): ESPN league ID.
        league_season (str|int): Season year.
        swid (str, optional): SWID cookie value.
        espn_s2 (str, optional): espn_s2 cookie value.
        timeout (int, optional): Request timeout in seconds.

    Returns:
        dict: Parsed JSON response.
    """
    # mSettings has the playoff team count and round length, which title odds need.
    params = {"view": ["mMatchup", "mTeam", "mMatchupScore", "mSettings"]}
    is_history_season = int(league_season) < FIRST_SEASON_ENDPOINT_SEASON
    if is_history_season:
        url = f"{ESPN_FFL_API}/leagueHistory/{league_id}"
        params["seasonId"] = league_season
    else:
        url = f"{ESPN_FFL_API}/seasons/{league_season}/segments/0/leagues/{league_id}"
    cookies = {}
    if swid:
        cookies["SWID"] = swid
    if espn_s2:
        cookies["espn_s2"] = espn_s2

    logger.info("Fetching ESPN league data for league_id=%s season=%s", league_id, league_season)
    resp = requests.get(url, params=params, cookies=cookies, timeout=timeout)
    resp.raise_for_status()
    logger.info("Fetched ESPN league data for league_id=%s season=%s", league_id, league_season)
    data = resp.json()
    if is_history_season:
        # leagueHistory returns a list of matching seasons (empty if the league didn't exist yet).
        return data[0] if data else {}
    return data

def fetch_fantasypros_data(api_key=None, timeout=10):
    """
    Fetch raw FantasyPros league analysis JSON using the mpbnfl endpoint.

    Args:
        api_key (str, optional): Full FantasyPros key.
            If not provided the function will read FANTASYPROS_KEY
        timeout (int): Request timeout in seconds.

    Returns:
        dict: Parsed JSON response from FantasyPros on success.
        None: If no API key is available or the request fails (caller can handle retries/fallback).
    """
    if not (api_key or os.getenv("FANTASYPROS_KEY")):
        return None
    data, problem = request_fantasypros_data(api_key, timeout)
    if problem:
        logger.warning("FantasyPros: %s; ROS strength unavailable", problem)
    return data


def request_fantasypros_data(api_key=None, timeout=10):
    """
    Ask FantasyPros for the league's rest-of-season ranks.

    Returns:
        tuple: (data, problem). data is the JSON on success, else None. problem is None on success, else a short
        description of what went wrong that never contains the key, safe to log or print.
    """
    api_key = api_key or os.getenv("FANTASYPROS_KEY")
    if not api_key:
        return None, "no FANTASYPROS_KEY set"

    url = "https://mpbnfl.fantasypros.com/api/getLeagueAnalysisJSON"
    params = {"key": api_key, "period": "ros"}
    headers = {
        "User-Agent": "fantasy-rankings/1.0",
        "Accept": "application/json",
        "Referer": "https://www.fantasypros.com",
        "Origin": "https://www.fantasypros.com",
    }

    logger.info("Fetching FantasyPros data")
    # The key is a query parameter, and requests puts the full URL in its error messages,
    # so report only the status code or error type.
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except requests.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        return None, f"request failed with HTTP {status_code}"
    except (requests.RequestException, ValueError) as exc:
        return None, f"request failed ({type(exc).__name__})"
    if not isinstance(data, dict) or not data.get("standings"):
        # e.g. {"error": "no league with this key", "key": ...} with HTTP 200. The body can echo the key,
        # so describe it without the key.
        return None, describe_response_without_standings(data, api_key)
    logger.info("Fetched FantasyPros data")
    return data, None


FANTASYPROS_MESSAGE_FIELDS = ("error", "message", "msg", "status")
FANTASYPROS_MESSAGE_LIMIT = 200


def describe_response_without_standings(data, api_key):
    """
    Say why a FantasyPros response has no standings, in a line that never contains the key: its error message
    if it has one, and its field names (never their values) otherwise.
    """
    if not isinstance(data, dict):
        return f"response had no standings (body was a {type(data).__name__}, not an object)"

    def without_key(text):
        text = str(text).replace(api_key, "<key>")
        if len(text) > FANTASYPROS_MESSAGE_LIMIT:
            text = text[:FANTASYPROS_MESSAGE_LIMIT] + "..."
        return text

    parts = []
    for field in FANTASYPROS_MESSAGE_FIELDS:
        value = data.get(field)
        if isinstance(value, (str, int, float)) and str(value).strip():
            parts.append(f'{field}="{without_key(value)}"')
    if "standings" in data:
        standings = data["standings"]
        size = f" with {len(standings)} entries" if isinstance(standings, (list, dict)) else ""
        parts.append(f"standings is {type(standings).__name__}{size}")
    else:
        parts.append("no standings field")
    fields = ", ".join(sorted(without_key(name) for name in data)) or "none"
    parts.append(f"fields: {fields}")
    return "response had no standings (" + "; ".join(parts) + ")"


def fetch_season_or_record_failure(league_id, season, swid, espn_s2, http_status_prefix, error_status):
    """
    Fetch a season from ESPN, recording any failure in the season sync table.

    Returns:
        dict: ESPN league data, or None if the fetch failed.
    """
    try:
        return fetch_espn_league_data(league_id, season, swid=swid, espn_s2=espn_s2)
    except requests.HTTPError as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        logger.info("Season %s: ESPN returned HTTP %s", season, status_code)
        upsert_season_sync_status(
            league_id, season, discovered=False, status=f"{http_status_prefix}{status_code or 'error'}"
        )
    except Exception:
        logger.exception("Season %s: unexpected error fetching ESPN data", season)
        upsert_season_sync_status(league_id, season, discovered=False, status=error_status)
    return None


def extract_completed_weeks(season_data):
    return sorted(
        {
            matchup.get("matchupPeriodId")
            for matchup in season_data.get("schedule", [])
            if matchup.get("winner") and matchup.get("winner") != "UNDECIDED"
        }
    )


def is_season_in_progress(season_data):
    """True while the schedule still has unplayed head-to-head matchups (byes never get a winner)."""
    return any(
        "away" in matchup and matchup.get("winner") in (None, "UNDECIDED")
        for matchup in season_data.get("schedule", [])
    )


def is_regular_season_in_progress(season_data):
    """True while regular-season head-to-head matchups are still unplayed."""
    return any(
        "away" in matchup and not is_playoff_matchup(matchup) and matchup.get("winner") in (None, "UNDECIDED")
        for matchup in season_data.get("schedule", [])
    )


def describe_completed_weeks(season_data):
    """
    Week picker options for every completed matchup period, oldest first.

    Regular-season weeks are labeled "Week N". Playoff rounds are labeled by round and the NFL
    weeks they cover, since some seasons used two-week playoff matchups.

    Returns:
        list: [{"week": matchup_period, "label": str}]
    """
    schedule = season_data.get("schedule", [])
    regular_season_end = max(
        (m["matchupPeriodId"] for m in schedule if not is_playoff_matchup(m)), default=0
    )
    nfl_weeks = defaultdict(set)
    for match in schedule:
        for side in ("home", "away"):
            team = match.get(side) or {}
            nfl_weeks[match["matchupPeriodId"]].update(int(p) for p in team.get("pointsByScoringPeriod") or {})

    options = []
    for week in extract_completed_weeks(season_data):
        if week <= regular_season_end:
            label = f"Week {week}"
        else:
            span = sorted(nfl_weeks[week]) or [week]
            weeks_text = f"Week {span[0]}" if len(span) == 1 else f"Weeks {span[0]}–{span[-1]}"
            label = f"Playoffs Round {week - regular_season_end} ({weeks_text})"
        options.append({"week": week, "label": label})
    return options


def is_transient_failure(status):
    # A 404 means ESPN has no record of the season; auth/network errors may have been transient.
    return status in ("probe_error", "snapshot_fetch_error") or status.startswith(
        ("http_5", "history_http_5", "snapshot_http_5")
    )


def needs_probe(season, known, now, has_week_list=True):
    """
    Whether discovery should ask ESPN about a season, given its saved sync status (or None).
    Discovered seasons are re-probed once if their week picker options were never saved.
    """
    if known is None:
        return True
    if known["discovered"]:
        return not has_week_list
    if is_transient_failure(known["status"] or ""):
        return True
    if season < FIRST_SEASON_ENDPOINT_SEASON and (known["status"] or "").startswith("http_"):
        # Saved by the season endpoint, which can't serve this season. Retry once via leagueHistory.
        return True
    # The current season starts out unavailable (league not renewed yet, or no games played),
    # so unlike past seasons it can't be written off. Re-check it periodically.
    if season == now.year:
        last_checked_at = known.get("last_checked_at")
        if last_checked_at is None:
            return True
        if last_checked_at.tzinfo is None:  # SQLite returns naive datetimes; they are stored as UTC
            last_checked_at = last_checked_at.replace(tzinfo=timezone.utc)
        return now - last_checked_at >= CURRENT_SEASON_REPROBE_INTERVAL
    return False


def probe_season(league_id, season, swid=None, espn_s2=None):
    """Ask ESPN whether a season has completed weeks, recording the result. Returns True if it does."""
    # History seasons record their own status prefix, so 404s saved before they were fetched from
    # leagueHistory ("http_404") can be told apart and retried (see needs_probe).
    http_status_prefix = "history_http_" if season < FIRST_SEASON_ENDPOINT_SEASON else "http_"
    data = fetch_season_or_record_failure(
        league_id, season, swid, espn_s2, http_status_prefix=http_status_prefix, error_status="probe_error"
    )
    if data is None:
        return False

    week_options = describe_completed_weeks(data)
    if not week_options:
        logger.info("Season %s: ESPN responded but no completed weeks found", season)
        upsert_season_sync_status(league_id, season, discovered=False, status="no_completed_weeks")
        return False

    logger.info("Season %s: discovered with %d completed week(s)", season, len(week_options))
    save_season_weeks(league_id, season, week_options)
    upsert_season_sync_status(league_id, season, discovered=True, status="available")
    return True


def discover_available_seasons(league_id, swid=None, espn_s2=None):
    sync_map = get_season_sync_status_map(league_id)
    seasons_with_week_lists = set(get_all_season_weeks(league_id))
    discovered = []

    now = datetime.now(timezone.utc)

    for season in range(now.year, EARLIEST_PLAUSIBLE_ESPN_SEASON - 1, -1):
        known = sync_map.get(season)
        if not needs_probe(season, known, now, has_week_list=season in seasons_with_week_lists):
            if known["discovered"]:
                discovered.append(season)
            continue
        if known is not None:
            logger.info("Season %s: re-probing (previous status=%s)", season, known["status"])

        if probe_season(league_id, season, swid=swid, espn_s2=espn_s2):
            discovered.append(season)

    if not discovered:
        discovered = get_discovered_seasons(league_id)

    logger.info("Discovery complete — available seasons: %s", sorted(discovered, reverse=True))
    return sorted(set(discovered), reverse=True)


def mark_season_backfilled(league_id, season, status):
    upsert_season_sync_status(
        league_id,
        season,
        discovered=True,
        backfilled=True,
        max_week_backfilled=max(get_available_weeks(league_id, season)),
        status=status,
    )


def ensure_week_snapshot(
    league_id, season, requested_week=None, swid=None, espn_s2=None, fantasypros_key=None, now=None
):
    """
    Find the saved week of rankings to show for a season, calculating and saving it from ESPN data if needed.
    Once a week is saved it is never recalculated.

    The latest completed week of a season still being played is only posted from its posting time
    (Wednesday 6 AM ET) on; until then the previous posted week is shown. See post_latest_week().

    Args:
        requested_week (int, optional): Week to load. Defaults to the latest completed week.
        now (datetime, optional): The current time (for tests). Defaults to now.

    Returns:
        Snapshot: The week to show, or None if the season/week has no completed data.
    """
    now = now or datetime.now(timezone.utc)
    # Fast path: if requesting a specific week that's already cached (along with the season's
    # week list for the picker, and the week's title odds if it can have any), skip all ESPN calls.
    saved_week_options = get_season_weeks(league_id, season)
    cached_week = None
    if requested_week is not None and saved_week_options is not None:
        cached_rankings, _ = get_rankings(league_id, season, requested_week)
        if cached_rankings:
            if not needs_title_odds(league_id, season, requested_week, saved_week_options):
                logger.info("Cache hit for season=%s week=%s — skipping ESPN fetch", season, requested_week)
                return Snapshot(season=season, week=requested_week)
            cached_week = Snapshot(season=season, week=requested_week)

    espn_data = fetch_season_or_record_failure(
        league_id, season, swid, espn_s2,
        http_status_prefix="snapshot_http_", error_status="snapshot_fetch_error",
    )
    if espn_data is None:
        # Title odds can wait for a later visit; the saved rankings can still be shown.
        return cached_week

    week_options = describe_completed_weeks(espn_data)
    if not week_options:
        upsert_season_sync_status(league_id, season, discovered=False, status="snapshot_no_completed_weeks")
        return None

    completed_weeks = [option["week"] for option in week_options]
    latest_week = completed_weeks[-1]
    # The saved week picker leaves out the latest week of a season in progress until that week is posted,
    # since pages for other weeks build the picker from it without asking ESPN.
    latest_posted = get_rankings(league_id, season, latest_week)[0] is not None
    if is_season_in_progress(espn_data) and not latest_posted:
        save_season_weeks(league_id, season, week_options[:-1])
    else:
        save_season_weeks(league_id, season, week_options)
    target_week = requested_week if requested_week is not None else latest_week
    if target_week not in completed_weeks:
        return None

    cached_rankings, _ = get_rankings(league_id, season, target_week)
    if cached_rankings:
        ensure_title_odds(league_id, season, espn_data, target_week)
        mark_season_backfilled(league_id, season, status="snapshot_cached")
        return Snapshot(season=season, week=target_week)

    if target_week == latest_week and is_season_in_progress(espn_data):
        return post_latest_week(league_id, season, espn_data, week_options, fantasypros_key, now)

    # A past week, or the end of a finished season. FantasyPros only has today's ROS ranks, which say
    # nothing about these weeks, so they're saved without ROS.
    save_week_rankings(league_id, season, espn_data, target_week)
    return Snapshot(season=season, week=target_week)


def save_week_rankings(league_id, season, espn_data, week, fpros_data=None):
    logger.info("Calculating rankings for season=%s week=%s", season, week)
    weekly_rankings = calculate_power_rankings(espn_data, fpros_json=fpros_data, target_week=week)
    save_rankings(league_id, week, season, weekly_rankings)
    save_playoff_odds(league_id, season, week, calculate_title_odds(espn_data, week))
    mark_season_backfilled(league_id, season, status="snapshot_computed")


def could_have_title_odds(week_options, week):
    """
    Title odds start with the last regular-season week. A week before the last regular-season week in the
    saved week list can't have any. Later weeks might, if the week list doesn't reach the playoffs yet.
    """
    regular_weeks = [option["week"] for option in week_options if not option["label"].startswith("Playoffs")]
    return not regular_weeks or week >= max(regular_weeks)


def needs_title_odds(league_id, season, week, week_options):
    """True if a saved week could have title odds that haven't been worked out yet (e.g. saved before odds existed)."""
    return could_have_title_odds(week_options, week) and not get_playoff_odds(league_id, season, week)[0]


def ensure_title_odds(league_id, season, espn_data, week):
    """
    Work out and save title odds for a week whose rankings were saved without them. Only the odds are
    calculated: the saved rankings stay exactly as they were posted. Games after the week don't count, so the
    odds are what they were when the week was posted.
    """
    if not get_playoff_odds(league_id, season, week)[0]:
        save_playoff_odds(league_id, season, week, calculate_title_odds(espn_data, week))


def post_latest_week(league_id, season, espn_data, week_options, fantasypros_key, now):
    """
    Post (calculate and save, once) the latest completed week of a season still being played, if it's due.

    A week is due from the Wednesday 6 AM ET after it ends, when waivers have cleared. The scheduled
    /tasks/post-week call posts it then; any page load after that time posts it too, in case that call didn't run.
    Rest-of-season ranks from FantasyPros are today's ranks, so they're used for this week, the one being posted
    now, playoff rounds included. During the regular season the week waits up to a day for them. From the last
    regular-season week on it doesn't wait: the week is posted without them if FantasyPros has none.

    Returns:
        Snapshot: The posted week, or the previous posted week with a note while this one waits.
    """
    week = week_options[-1]["week"]
    label = week_options[-1]["label"]
    if is_before_posting_time(now):
        posting_time = last_posting_time(now) + timedelta(days=7)
        note = f"{label} rankings will be posted {format_posting_time(posting_time)}, after waivers clear."
        logger.info("Season=%s week=%s is not due until %s", season, week, posting_time.isoformat())
        return show_previous_posted_week(league_id, season, espn_data, week_options, week, note)

    fpros_data = fetch_fantasypros_data(fantasypros_key)
    wait_for_ros = is_regular_season_in_progress(espn_data)
    if wait_for_ros and fpros_data is None and (fantasypros_key or os.getenv("FANTASYPROS_KEY")):
        give_up_at = last_posting_time(now) + ROS_RETRY_WINDOW
        if now < give_up_at:
            logger.warning(
                "Not posting season=%s week=%s yet: no ROS ranks from FantasyPros. Trying again until %s",
                season, week, give_up_at.isoformat(),
            )
            note = (
                f"{label} rankings will be posted once FantasyPros has rest-of-season ranks, "
                f"by {format_posting_time(give_up_at)} at the latest."
            )
            return show_previous_posted_week(league_id, season, espn_data, week_options, week, note)
        logger.warning("Posting season=%s week=%s without ROS: FantasyPros still has no ranks", season, week)

    save_week_rankings(league_id, season, espn_data, week, fpros_data=fpros_data)
    save_season_weeks(league_id, season, week_options)
    logger.info("Posted rankings for season=%s week=%s (ROS %s)", season, week, "used" if fpros_data else "not used")
    return Snapshot(season=season, week=week)


def show_previous_posted_week(league_id, season, espn_data, week_options, pending_week, note):
    """The week before pending_week, with a note on when pending_week will be posted."""
    earlier_weeks = [option["week"] for option in week_options if option["week"] < pending_week]
    if not earlier_weeks:
        return Snapshot(season=season, week=None, pending_week=pending_week, pending_note=note)
    previous_week = earlier_weeks[-1]
    cached_rankings, _ = get_rankings(league_id, season, previous_week)
    if not cached_rankings:
        # Normally posted the Wednesday before. If it never was (e.g. a new database), save it now as a past week.
        save_week_rankings(league_id, season, espn_data, previous_week)
    else:
        ensure_title_odds(league_id, season, espn_data, previous_week)
    return Snapshot(season=season, week=previous_week, pending_week=pending_week, pending_note=note)


def load_config():
    """
    The league to show and how to reach it. The league comes from the leagues table (seeded from LEAGUE_ID
    when the app starts), falling back to LEAGUE_ID if no league is saved. SWID, ESPN_S2 and FANTASYPROS_KEY
    stay in the environment for now and belong to that league.
    """
    league_id = get_default_league_id()
    league_source = "leagues table"
    if not league_id and os.getenv("LEAGUE_ID", "").strip():
        league_id = os.getenv("LEAGUE_ID").strip()
        league_source = "LEAGUE_ID"
    config = Config(
        league_id=league_id,
        swid=os.getenv("SWID"),
        espn_s2=os.getenv("ESPN_S2"),
        fantasypros_key=os.getenv("FANTASYPROS_KEY"),
    )
    logger.info(
        "Request received — league_id=%s (from %s) SWID=%s ESPN_S2=%s FANTASYPROS_KEY=%s",
        config.league_id or "MISSING",
        league_source if config.league_id else "nowhere",
        "set" if config.swid else "MISSING",
        "set" if config.espn_s2 else "MISSING",
        "set" if config.fantasypros_key else "MISSING",
    )

    if not config.league_id:
        logger.error("Aborting: no league saved and LEAGUE_ID is not set in the environment")
        raise RequestError("No league is set up. Set LEAGUE_ID in the environment and restart the app.", 400)
    if not (config.swid and config.espn_s2):
        logger.warning("SWID/ESPN_S2 not set — requests may fail for private leagues")
    return config


def parse_selection(args):
    season_arg = args.get("season", "").strip()
    week_arg = args.get("week", "latest").strip().lower()
    logger.info("Query params — season=%r week=%r", season_arg or "(default)", week_arg)

    season = None
    if season_arg:
        try:
            season = int(season_arg)
        except ValueError:
            logger.warning("Invalid season param: %r", season_arg)
            raise RequestError("Invalid season query parameter", 400)

    week = None
    if week_arg not in {"", "latest"}:
        try:
            week = int(week_arg)
        except ValueError:
            week = 0
        if week <= 0:
            logger.warning("Invalid week param: %r", week_arg)
            raise RequestError("Invalid week query parameter", 400)

    return Selection(season=season, week=week)


def build_candidate_seasons(requested_season, known_seasons):
    """
    Seasons to try, in order. An explicit season is tried alone; otherwise start from the
    latest known season and fall back through older ones (including the year before, in
    case the newest season has no completed weeks yet).
    """
    if requested_season is not None:
        return [requested_season]

    default_season = known_seasons[0] if known_seasons else current_year()
    candidates = [default_season] + [s for s in known_seasons if s != default_season]
    if default_season - 1 not in candidates:
        candidates.append(default_season - 1)
    return candidates


def load_first_available_snapshot(config, candidate_seasons, week):
    for season in candidate_seasons:
        logger.info("Attempting snapshot for season=%s week=%s", season, week or "latest")
        snapshot = ensure_week_snapshot(
            config.league_id,
            season,
            requested_week=week,
            swid=config.swid,
            espn_s2=config.espn_s2,
            fantasypros_key=config.fantasypros_key,
        )
        if snapshot:
            return snapshot

    last_attempted_season = candidate_seasons[-1]
    if week is not None:
        logger.warning("No data for week=%s season=%s", week, last_attempted_season)
        raise RequestError(f"No completed data available for week {week} in season {last_attempted_season}", 404)
    logger.warning("No completed weeks found across all candidate seasons: %s", candidate_seasons)
    raise RequestError("No completed matchup weeks available for this season yet", 404)


def get_week_options(league_id, season):
    """Week picker options for a league's season, falling back to plain labels for its cached weeks."""
    return get_season_weeks(league_id, season) or [
        {"week": w, "label": f"Week {w}"} for w in get_available_weeks(league_id, season)
    ]


def load_snapshot(config, selection):
    """
    The week to show for a selection, posting the latest week first if it's due.

    Returns:
        tuple: (snapshot, known_seasons)
    """
    discovered_seasons = discover_available_seasons(config.league_id, swid=config.swid, espn_s2=config.espn_s2)
    known_seasons = sorted(set(discovered_seasons + get_available_seasons(config.league_id)), reverse=True)
    logger.info("Known seasons: %s", known_seasons)

    candidate_seasons = build_candidate_seasons(selection.season, known_seasons)
    return load_first_available_snapshot(config, candidate_seasons, selection.week), known_seasons


@app.route("/")
def index():
    config = load_config()
    selection = parse_selection(request.args)
    snapshot, known_seasons = load_snapshot(config, selection)

    title_odds = None
    if snapshot.week is None:
        ranked_teams, saved_updated_at = [], None
    else:
        _, title_odds = get_playoff_odds(config.league_id, snapshot.season, snapshot.week)
        ranked_teams, saved_updated_at = get_rankings(config.league_id, snapshot.season, snapshot.week)
        if not ranked_teams:
            logger.error("Rankings missing from DB after snapshot — season=%s week=%s", snapshot.season, snapshot.week)
            raise RequestError("Unable to load rankings from cache after calculation", 500)

    available_seasons = sorted(set(known_seasons + [snapshot.season]), reverse=True)
    saved_week_options = get_all_season_weeks(config.league_id)
    # Lets the page swap the week picker's options when a different season is chosen.
    season_week_options = {season: saved_week_options.get(season) for season in available_seasons}
    # A week waiting to be posted stays out of the picker until it's posted.
    week_options = [
        option for option in get_week_options(config.league_id, snapshot.season)
        if option["week"] != snapshot.pending_week
    ]
    season_week_options[snapshot.season] = week_options
    week_labels = {option["week"]: option["label"] for option in week_options}

    logger.info("Rendering rankings for season=%s week=%s", snapshot.season, snapshot.week)
    return render_template(
        "index.html",
        teams=ranked_teams,
        last_updated=format_last_updated(saved_updated_at),
        available_seasons=available_seasons,
        week_options=week_options,
        season_week_options=season_week_options,
        selected_season=snapshot.season,
        selected_week=snapshot.week,
        selected_week_label=week_labels.get(snapshot.week, f"Week {snapshot.week}") if snapshot.week else None,
        pending_note=snapshot.pending_note,
        title_odds=title_odds,
    )


def post_due_week():
    """Post the default league's latest completed week if it's due. This is the same check a page load makes."""
    snapshot, _ = load_snapshot(load_config(), Selection(season=None, week=None))
    return {
        "season": snapshot.season,
        "posted_week": snapshot.week,
        "waiting_week": snapshot.pending_week,
        "note": snapshot.pending_note,
    }


@app.route("/tasks/post-week", methods=["POST"])
def post_week():
    """
    Called by the scheduled GitHub Actions workflow on Wednesday mornings. It needs no secret: it only does what
    a page load does, and posting happens once, at the posting time.
    """
    return jsonify(post_due_week())


@app.cli.command("post-week")
def post_week_command():
    """Post the latest completed week if it's due (flask --app app post-week)."""
    result = post_due_week()
    click.echo(f"Season {result['season']}: latest posted week is {result['posted_week']}.")
    if result["note"]:
        click.echo(result["note"])


@app.cli.command("check-fantasypros")
def check_fantasypros_command():
    """Ask FantasyPros for ROS ranks once and say what came back (flask --app app check-fantasypros)."""
    data, problem = request_fantasypros_data()
    if problem:
        click.echo(f"No ROS ranks from FantasyPros: {problem}.")
        if os.getenv("FANTASYPROS_KEY"):
            click.echo(
                "If the message points at the key or the league, open your league in FantasyPros My Playbook, "
                "refresh or re-sync it, and copy its current key into FANTASYPROS_KEY (locally and on Render)."
            )
        raise SystemExit(1)
    click.echo(f"FantasyPros has ROS ranks for {len(data['standings'])} teams.")


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5001)), debug=debug_mode)
