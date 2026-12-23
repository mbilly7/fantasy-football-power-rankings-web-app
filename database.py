import logging
import json
from datetime import datetime, timezone
import os
from sqlalchemy import create_engine, inspect, Column, Integer, DateTime, String, Text, text, UniqueConstraint, Boolean
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)
Base = declarative_base()

# Bound to an engine by init_db().
Session = sessionmaker()

# Bump whenever power_rankings_generator changes its output, so cached weeks are recomputed.
RANKINGS_VERSION = 3
# Bump whenever playoff_odds changes its output, so saved title odds are recalculated (rankings stay as saved).
PLAYOFF_ODDS_VERSION = 1

class WeeklyRankings(Base):
    __tablename__ = 'weekly_rankings'
    __table_args__ = (
        UniqueConstraint("league_id", "season", "week", name="uq_weekly_rankings_league_season_week"),
    )
    id = Column(Integer, primary_key=True)
    league_id = Column(String(64), nullable=False)  # ESPN league ID
    week = Column(Integer)
    season = Column(Integer)
    rankings = Column(Text)  # JSON string
    version = Column(Integer, nullable=True)  # RANKINGS_VERSION used to calculate the row
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class PlayoffOdds(Base):
    """
    Title odds saved with a week's rankings. odds is JSON: a list of teams still alive, or null for a week
    with no odds (the regular season wasn't over yet, or the bracket couldn't be worked out).
    """
    __tablename__ = "playoff_odds"
    league_id = Column(String(64), primary_key=True)
    season = Column(Integer, primary_key=True, autoincrement=False)
    week = Column(Integer, primary_key=True, autoincrement=False)
    odds = Column(Text)
    version = Column(Integer, nullable=True)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class League(Base):
    """A league the app serves. The default league is the one the home page shows."""
    __tablename__ = "leagues"
    id = Column(Integer, primary_key=True)
    espn_league_id = Column(String(64), nullable=False, unique=True)
    is_default = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class SeasonSyncStatus(Base):
    __tablename__ = "season_sync_status"
    league_id = Column(String(64), primary_key=True)
    season = Column(Integer, primary_key=True, autoincrement=False)
    discovered = Column(Boolean, default=False)
    backfilled = Column(Boolean, default=False)
    max_week_backfilled = Column(Integer, nullable=True)
    status = Column(Text, default="unknown")
    last_checked_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_backfilled_at = Column(DateTime(timezone=True), nullable=True)


class SeasonWeeks(Base):
    """The completed weeks of a season as shown in the week picker, saved from the last ESPN fetch."""
    __tablename__ = "season_weeks"
    league_id = Column(String(64), primary_key=True)
    season = Column(Integer, primary_key=True, autoincrement=False)
    weeks = Column(Text)  # JSON list of {"week": int, "label": str}
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


def _add_missing_columns(engine):
    """create_all() only creates missing tables, so add columns introduced after a table was created."""
    existing = {column["name"] for column in inspect(engine).get_columns("weekly_rankings")}
    if "version" not in existing:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE weekly_rankings ADD COLUMN version INTEGER"))
        logger.info("Added weekly_rankings.version column")


# Cache tables saved before rows were keyed by league. Their new keys all start with league_id.
LEAGUE_SCOPED_TABLES = (WeeklyRankings.__table__, SeasonSyncStatus.__table__, SeasonWeeks.__table__)


def _tables_without_league_id(engine):
    inspector = inspect(engine)
    return [
        table
        for table in LEAGUE_SCOPED_TABLES
        if inspector.has_table(table.name)
        and "league_id" not in {column["name"] for column in inspector.get_columns(table.name)}
    ]


def _drop_duplicate_weekly_rankings(connection, table_name):
    # Tables from before the unique constraint existed could hold more than one row per week. Keep the newest.
    connection.execute(text(
        f"DELETE FROM {table_name} WHERE id NOT IN "
        f"(SELECT MAX(id) FROM {table_name} GROUP BY season, week)"
    ))


def _add_league_id_sqlite(engine, tables, league_id):
    """SQLite can't change a table's keys in place, so rebuild each table and copy its rows over."""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        # Run the whole rebuild as one transaction, so a failure leaves the old tables as they were.
        connection.exec_driver_sql("BEGIN")
        try:
            for table in tables:
                old_name = f"{table.name}_before_league_id"
                old_columns = [column["name"] for column in inspect(connection).get_columns(table.name)]
                connection.exec_driver_sql(f"ALTER TABLE {table.name} RENAME TO {old_name}")
                if table.name == WeeklyRankings.__tablename__:
                    _drop_duplicate_weekly_rankings(connection, old_name)
                table.create(connection)
                copied = [name for name in old_columns if name in table.columns and name != "league_id"]
                column_list = ", ".join(copied)
                connection.execute(
                    text(
                        f"INSERT INTO {table.name} (league_id, {column_list}) "
                        f"SELECT :league_id, {column_list} FROM {old_name}"
                    ),
                    {"league_id": league_id},
                )
                connection.exec_driver_sql(f"DROP TABLE {old_name}")
            connection.exec_driver_sql("COMMIT")
        except Exception:
            connection.exec_driver_sql("ROLLBACK")
            raise


def _add_league_id_in_place(engine, tables, league_id):
    """Add league_id and switch each table's keys with ALTER TABLE (PostgreSQL), in one transaction."""
    quote = engine.dialect.identifier_preparer.quote
    with engine.begin() as connection:
        inspector = inspect(connection)
        for table in tables:
            name = table.name
            connection.execute(text(f"ALTER TABLE {name} ADD COLUMN league_id VARCHAR(64)"))
            connection.execute(text(f"UPDATE {name} SET league_id = :league_id"), {"league_id": league_id})
            connection.execute(text(f"ALTER TABLE {name} ALTER COLUMN league_id SET NOT NULL"))

            if name == WeeklyRankings.__tablename__:
                for constraint in inspector.get_unique_constraints(name):
                    if set(constraint["column_names"]) == {"season", "week"}:
                        connection.execute(text(f"ALTER TABLE {name} DROP CONSTRAINT {quote(constraint['name'])}"))
                _drop_duplicate_weekly_rankings(connection, name)
                connection.execute(text(
                    f"ALTER TABLE {name} ADD CONSTRAINT uq_weekly_rankings_league_season_week "
                    "UNIQUE (league_id, season, week)"
                ))
            else:
                primary_key = inspector.get_pk_constraint(name)
                if primary_key.get("name"):
                    connection.execute(text(f"ALTER TABLE {name} DROP CONSTRAINT {quote(primary_key['name'])}"))
                connection.execute(text(f"ALTER TABLE {name} ADD PRIMARY KEY (league_id, season)"))


def _add_league_ids(engine, league_id):
    """
    Key cache tables saved before multi-league support by league, labeling their existing rows with league_id
    (the league the app has always served, from LEAGUE_ID).

    Raises:
        RuntimeError: Existing rows need a league but league_id is not set. Nothing is changed.
    """
    tables = _tables_without_league_id(engine)
    if not tables:
        return

    with engine.connect() as connection:
        row_counts = {
            table.name: connection.execute(text(f"SELECT COUNT(*) FROM {table.name}")).scalar()
            for table in tables
        }
    if any(row_counts.values()) and not league_id:
        raise RuntimeError(
            "The rankings database has rows saved before league IDs were added. "
            "Set LEAGUE_ID so they can be labeled with your league."
        )

    if engine.dialect.name == "sqlite":
        _add_league_id_sqlite(engine, tables, league_id or "")
    else:
        _add_league_id_in_place(engine, tables, league_id or "")
    for table in tables:
        logger.info(
            "Added %s.league_id and labeled %s existing row(s) with league_id=%s",
            table.name,
            row_counts[table.name],
            league_id,
        )


def _seed_default_league(engine, league_id):
    """
    Make league_id (from LEAGUE_ID) the default league, adding it if it isn't saved yet.
    With no league_id the saved leagues are left as they are, so the app keeps serving its saved default.
    """
    if league_id is None or str(league_id).strip() == "":
        return
    league_id = _league_key(league_id)
    try:
        _save_default_league(engine, league_id)
    except IntegrityError:
        # Another worker starting at the same time added the league first. Its row is there now.
        _save_default_league(engine, league_id)


def _save_default_league(engine, league_id):
    with sessionmaker(bind=engine)() as session:
        league = session.query(League).filter_by(espn_league_id=league_id).first()
        if league is None:
            league = League(espn_league_id=league_id)
            session.add(league)
            session.flush()
            logger.info("Added league_id=%s to the leagues table", league_id)
        if not league.is_default:
            session.query(League).filter(League.espn_league_id != league_id, League.is_default.is_(True)).update(
                {League.is_default: False}, synchronize_session=False
            )
            league.is_default = True
            logger.info("Set league_id=%s as the default league", league_id)
        session.commit()


def init_db(database_url=None, league_id=None):
    """
    Connect to the database, create any missing tables, and bind Session to it.

    Args:
        database_url (str, optional): SQLAlchemy URL. Defaults to DATABASE_URL, then a local SQLite file.
            "sqlite://" gives an in-memory database shared by all sessions (useful for tests).
        league_id (str, optional): League to label rows saved before tables were keyed by league,
            and to save as the default league. Defaults to LEAGUE_ID.

    Returns:
        Engine: The engine Session is now bound to.
    """
    url = database_url or os.getenv("DATABASE_URL", "sqlite:///rankings.db")
    league_id = league_id or os.getenv("LEAGUE_ID")
    engine_options = {}
    if url in ("sqlite://", "sqlite:///:memory:"):
        # Each new connection to an in-memory SQLite DB would otherwise get its own empty database.
        engine_options = {"poolclass": StaticPool, "connect_args": {"check_same_thread": False}}
    engine = create_engine(url, **engine_options)
    safe_url = engine.url.render_as_string(hide_password=True)

    try:
        Base.metadata.create_all(engine)
        _add_missing_columns(engine)
        _add_league_ids(engine, str(league_id) if league_id else None)
        _seed_default_league(engine, league_id)
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Failed to connect to rankings database at %s", safe_url)
        raise

    Session.configure(bind=engine)
    logger.info("Connected to rankings database at %s", safe_url)
    return engine


def _league_key(league_id):
    """League IDs come from the environment as strings and from ESPN as ints; store them one way."""
    if league_id is None or str(league_id).strip() == "":
        raise ValueError("league_id is required")
    return str(league_id).strip()


def get_default_league_id():
    """The ESPN league ID of the default league, or None if no league is saved yet."""
    with Session() as session:
        league = session.query(League).filter_by(is_default=True).order_by(League.id).first()
        return league.espn_league_id if league else None


def save_rankings(league_id, week, season, rankings):
    league_id = _league_key(league_id)
    with Session() as session:
        deleted = (
            session.query(WeeklyRankings).filter_by(league_id=league_id, week=week, season=season).delete()
        )
        session.add(
            WeeklyRankings(
                league_id=league_id,
                week=week,
                season=season,
                rankings=json.dumps(rankings),
                version=RANKINGS_VERSION,
            )
        )
        session.commit()
    logger.info(
        "Saved %s ranking row(s) for league_id=%s season=%s week=%s (replaced %s existing row(s))",
        len(rankings),
        league_id,
        season,
        week,
        deleted,
    )


def get_rankings(league_id, season, week):
    """
    Rankings for one week of a league's season, as (rankings, updated_at), or (None, None) if not cached.
    Rows calculated by an older RANKINGS_VERSION count as not cached.
    """
    league_id = _league_key(league_id)
    with Session() as session:
        entry = (
            session.query(WeeklyRankings)
            .filter_by(league_id=league_id, season=season, week=week, version=RANKINGS_VERSION)
            .first()
        )

    if not entry:
        logger.info("No cached rankings found for league_id=%s season=%s week=%s", league_id, season, week)
        return None, None

    logger.info(
        "Loaded cached rankings for league_id=%s season=%s week=%s updated_at=%s",
        league_id,
        season,
        week,
        entry.updated_at,
    )
    return json.loads(entry.rankings), entry.updated_at


def get_available_seasons(league_id):
    league_id = _league_key(league_id)
    with Session() as session:
        rows = (
            session.query(WeeklyRankings.season)
            .filter_by(league_id=league_id)
            .distinct()
            .order_by(WeeklyRankings.season.desc())
            .all()
        )
    seasons = [int(season) for (season,) in rows]
    logger.info("Loaded %s available season(s) for league_id=%s", len(seasons), league_id)
    return seasons


def get_available_weeks(league_id, season):
    league_id = _league_key(league_id)
    with Session() as session:
        rows = (
            session.query(WeeklyRankings.week)
            .filter_by(league_id=league_id, season=season)
            .distinct()
            .order_by(WeeklyRankings.week.asc())
            .all()
        )
    weeks = [int(week) for (week,) in rows]
    logger.info("Loaded %s available week(s) for league_id=%s season=%s", len(weeks), league_id, season)
    return weeks


def get_season_sync_status_map(league_id):
    league_id = _league_key(league_id)
    with Session() as session:
        rows = session.query(SeasonSyncStatus).filter_by(league_id=league_id).all()
        return {
            int(row.season): {
                "discovered": bool(row.discovered),
                "backfilled": bool(row.backfilled),
                "max_week_backfilled": row.max_week_backfilled,
                "status": row.status,
                "last_checked_at": row.last_checked_at,
            }
            for row in rows
        }


def upsert_season_sync_status(
    league_id,
    season,
    discovered=None,
    backfilled=None,
    max_week_backfilled=None,
    status=None,
    checked=True,
):
    """Create or update a league season's sync row. Fields left as None are not changed."""
    league_id = _league_key(league_id)
    now = datetime.now(timezone.utc)
    with Session() as session:
        row = session.get(SeasonSyncStatus, (league_id, season))
        if row is None:
            row = SeasonSyncStatus(league_id=league_id, season=season)
            session.add(row)

        if discovered is not None:
            row.discovered = bool(discovered)
        if backfilled is not None:
            row.backfilled = bool(backfilled)
        if max_week_backfilled is not None:
            row.max_week_backfilled = int(max_week_backfilled)
        if status is not None:
            row.status = status
        if checked:
            row.last_checked_at = now
        if backfilled:
            row.last_backfilled_at = now

        session.commit()


def get_discovered_seasons(league_id):
    league_id = _league_key(league_id)
    with Session() as session:
        rows = (
            session.query(SeasonSyncStatus.season)
            .filter_by(league_id=league_id, discovered=True)
            .order_by(SeasonSyncStatus.season.desc())
            .all()
        )
    return [int(season) for (season,) in rows]


def save_season_weeks(league_id, season, weeks):
    league_id = _league_key(league_id)
    with Session() as session:
        row = session.get(SeasonWeeks, (league_id, season)) or SeasonWeeks(league_id=league_id, season=season)
        row.weeks = json.dumps(weeks)
        row.updated_at = datetime.now(timezone.utc)
        session.add(row)
        session.commit()


def get_season_weeks(league_id, season):
    """The saved week picker options for a league's season, or None if the season hasn't been fetched yet."""
    league_id = _league_key(league_id)
    with Session() as session:
        row = session.get(SeasonWeeks, (league_id, season))
        return json.loads(row.weeks) if row else None


def get_all_season_weeks(league_id):
    """Saved week picker options for every season of a league that has them, as {season: options}."""
    league_id = _league_key(league_id)
    with Session() as session:
        return {
            row.season: json.loads(row.weeks)
            for row in session.query(SeasonWeeks).filter_by(league_id=league_id).all()
        }


def save_playoff_odds(league_id, season, week, odds):
    """Save a week's title odds (a list of teams, or None for a week without odds)."""
    league_id = _league_key(league_id)
    with Session() as session:
        row = session.get(PlayoffOdds, (league_id, season, week)) or PlayoffOdds(
            league_id=league_id, season=season, week=week
        )
        row.odds = json.dumps(odds)
        row.version = PLAYOFF_ODDS_VERSION
        row.updated_at = datetime.now(timezone.utc)
        session.add(row)
        session.commit()
    logger.info(
        "Saved title odds for league_id=%s season=%s week=%s (%s)",
        league_id, season, week, f"{len(odds)} team(s)" if odds else "none",
    )


def get_playoff_odds(league_id, season, week):
    """
    A week's saved title odds as (saved, odds). saved is False if they haven't been worked out for this week
    (or were by an older PLAYOFF_ODDS_VERSION); odds is None for a week without odds.
    """
    league_id = _league_key(league_id)
    with Session() as session:
        row = session.get(PlayoffOdds, (league_id, season, week))
        if row is None or row.version != PLAYOFF_ODDS_VERSION:
            return False, None
        return True, json.loads(row.odds)
