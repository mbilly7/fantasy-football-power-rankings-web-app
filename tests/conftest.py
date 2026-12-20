import os

# Keep app.py's import-time init_db() off the real rankings.db. Set before any test module imports app.
os.environ["DATABASE_URL"] = "sqlite://"

import pytest
import database


@pytest.fixture(autouse=True)
def test_db(monkeypatch):
    """Point the database module at a fresh in-memory SQLite DB for every test, then restore the previous binding."""
    # app.py loads a local .env when it's imported. Start every test without its league, cookies or FantasyPros
    # key, so tests never use real settings (or call FantasyPros with a real key). Tests set what they need.
    for name in ("LEAGUE_ID", "SWID", "ESPN_S2", "FANTASYPROS_KEY"):
        monkeypatch.delenv(name, raising=False)
    previous_bind = database.Session.kw.get("bind")
    engine = database.init_db("sqlite://")
    yield engine
    database.Base.metadata.drop_all(engine)
    engine.dispose()
    database.Session.configure(bind=previous_bind)
