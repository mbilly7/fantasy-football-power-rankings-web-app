# Fantasy Football Power Rankings Web App

https://fantasy-football-power-rankings-web-app.onrender.com

A web application that generates and displays fantasy football power rankings based on real-time data from ESPN and FantasyPros APIs. The app calculates composite scores using metrics like record, PPG, consistency, overall wins, and ROS strength to rank teams in a league.

## Features

### Implemented
- **Data Integration**: Fetches league data from the ESPN Fantasy API and roster strength from FantasyPros.
- **Power Rankings Calculation**: Computes rankings using weighted metrics (record, PPG, consistency, overall wins, ROS strength) with tie-handling for accurate positioning.
- **Table Display**: Presents rankings in a clean, sortable table with columns for team name, record, overall wins, consistency, PPG, ROS strength, and PR score.
- **Historical Picker**: Season/week selectors cover historical seasons and regular-season weeks; week snapshots are calculated on demand and then served from cache.
- **Weekly Posting**: Each week's rankings are posted once, on the Wednesday at 6 AM ET after the week ends (after waivers clear), then saved and never recalculated. See [Weekly posting](#weekly-posting).
- **ESPN Playoff %**: A Playoff % column shows ESPN's own playoff odds, the ones on ESPN's league standings page. It's for reference only and never counts toward the PR score. See below under weekly posting.
- **Title Odds**: From the last regular-season week on, a table above the rankings shows each team still alive in the playoffs and its chance to reach the final and win the title. See [Title odds](#title-odds).

## Screenshots
![Fantasy Football Power Rankings](screenshots/app-screenshot.png)

### Future Enhancements
- Graph showing power rankings of each team over time
- Explanations of each column
- Displays of other stats, like records for example
- Historical stats
- AI-generated summary of each week's rankings

## Tech Stack
- **Backend**: Python, Flask
- **APIs**: ESPN Fantasy API, FantasyPros API
- **Frontend**: HTML, Jinja2 templates
- **Deployment**: Render (or similar cloud platform)

## Prerequisites
- Python 3.8+
- Environment variables for API keys and league details (see Setup)

## Setup
1. Clone the repository:
   ```bash
   git clone https://github.com/yourusername/fantasy-football-power-rankings-web-app.git
   cd fantasy-football-power-rankings-web-app
   ```

2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

3. Create a .env file with the following variables:
   ```
   SWID=your_espn_swid
   ESPN_S2=your_espn_s2
   LEAGUE_ID=your_league_id
   FANTASYPROS_KEY=your_fantasypros_key
   ```
   Season/week are selected in the UI and default to the latest available cached or completed data.

   On startup the app saves `LEAGUE_ID` in its database (the `leagues` table) as the default league, and every page load reads the league from there. `LEAGUE_ID` is needed for the first start; after that the saved league keeps working without it. Changing `LEAGUE_ID` and restarting switches the default league (the old league's row and cached rankings stay saved). `SWID`, `ESPN_S2` and `FANTASYPROS_KEY` are still read from the environment and apply to the default league.

4. Run the app locally:
   ```bash
   python app.py
   ```
   Visit `http://localhost:5000` to view the rankings.

## Weekly posting
The latest completed week of a season in progress is calculated and saved once, from **Wednesday 6 AM ET** on. From Monday until then, the page keeps showing the previous week, with a note saying when the new week will be posted, and the new week stays out of the week picker. Past weeks and finished seasons are still calculated on demand the first time they're viewed, then served from the database.

- **When it's posted:** the GitHub Actions workflow in `.github/workflows/post-weekly-rankings.yml` calls `POST /tasks/post-week` every Wednesday morning from September through January (it doesn't run in the offseason). If that call doesn't run, the first page visit after 6 AM ET posts the week instead. To post by hand, run the workflow from the Actions tab, or locally run `flask --app app post-week`.
- **ROS strength:** FantasyPros only has today's rest-of-season ranks, so they're used for the week being posted now, playoff rounds included, and never for past weeks. If FantasyPros has no ranks when a regular-season week is due, the app keeps trying on later requests and posts the week without ROS from Thursday 6 AM ET. From the last regular-season week on, the week is posted on time without ROS instead of waiting.
- **ESPN Playoff %:** ESPN sends its playoff odds (`teams[].currentSimulationResults.playoffPct`, from the `mStandings` view) as today's odds only, so like ROS they're saved with the regular-season week being posted now and never with past weeks or playoff rounds. Weeks without them hide the column. They're added after the PR score is worked out, so they can't change the rankings.
- **Changing the time:** `POSTING_WEEKDAY`, `POSTING_HOUR` and `POSTING_TIMEZONE` in `app.py`, plus the workflow's schedule (in UTC).

## Title odds
Title odds are worked out for the last regular-season week and every playoff round, and saved with that week's rankings when it's posted, so each Wednesday keeps the odds it had then.

- **Bracket:** rebuilt from ESPN's playoff seeds and playoff team count, as ESPN's fixed bracket (no reseeding; top seeds get byes when the team count isn't a power of two). If the winners-bracket games on ESPN's schedule don't fit that bracket, no odds are shown for the week.
- **Games already played** count as played. Each game still to play is decided by both teams' scoring through the week shown: a team's score is treated as normally distributed with its weekly average and standard deviation, over every week of the round.
- **Exact, not random:** the odds come from working out every way the rest of the bracket can go, so they're the same every time.
- **Weeks posted before title odds existed** get their odds the first time they're viewed. Only the odds are worked out; the posted rankings don't change. The model lives in `playoff_odds.py`, and bumping `PLAYOFF_ODDS_VERSION` in `database.py` recalculates saved odds.

## Testing
Run the unit tests to validate the core functionality:
```bash
python -m pytest tests/
```

The database migration test for PostgreSQL runs only when `TEST_POSTGRES_URL` points at an empty PostgreSQL database (it drops and recreates the rankings tables there):
```bash
TEST_POSTGRES_URL=postgresql://user@localhost/rankings_test python -m pytest tests/
```

## Deployment
The app is deployed on Render. To deploy your own instance:
- Push code to a GitHub repository.
- Connect the repo to Render, set environment variables, and deploy as a Python web service.
- Use the start command: `gunicorn --bind 0.0.0.0:$PORT app:app` (add `gunicorn` to requirements.txt).

## Contributing
Contributions are welcome! Please open an issue or submit a pull request for bug fixes, features, or improvements.

## License
This project is licensed under the MIT License. See `LICENSE` for details.
