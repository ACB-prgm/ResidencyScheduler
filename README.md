# Residency Scheduler

Monthly trauma call scheduling with academic-year fairness and resident review.

The app uses:

- Streamlit for the UI
- Neon Postgres for durable persistence, with local SQLite fallback for tests and local read-through caching
- Google OAuth sign-in before scheduler access
- Google OR-Tools CP-SAT for schedule optimization
- FullCalendar schedule review and local ICS export

## Scheduling and review

Residents can see the active roster, set their own date requests and monthly rules, choose a spacing priority and compare workloads. Administrators configure staffing and annual shift weights, review drafts, and publish the initial schedule. See the [user guide](docs/user_guide.md).

The program schedules one or more residents per call date. Google Calendar represents calls as all-day entries. The existing ICS download uses the overnight 6 PM to 7 AM window. The burden model uses shift categories independently of the export window.

## Local Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_db.py
streamlit run app.py
```

Or use the local launcher after activating your environment:

```bash
bash scripts/run_app.sh
```

On Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python scripts\init_db.py
streamlit run app.py
```

## Data Storage

For deployment, configure Streamlit secrets with the Neon connection URL:

```toml
[connections.neon]
url = "postgresql+psycopg://USER:PASSWORD@HOST/DBNAME?sslmode=require"
```

For local development, mirror Streamlit Cloud by putting the primary database URL in `.streamlit/secrets.toml` under `connections.neon.url`. The app also accepts `RESIDENCY_SCHEDULER_DATABASE_URL`, `DATABASE_URL`, or `NEON_DATABASE_URL` for scripts and tests. When Neon is configured, it remains the source of truth and local SQLite is used only as a read-through cache to avoid repeated remote loads.

If no Neon/Postgres URL is configured, the app falls back to a local SQLite source database:

```text
data/residency_scheduler.sqlite
```

The local read-through cache is stored separately in:

```text
data/residency_scheduler_cache.sqlite
```

Set `RESIDENCY_SCHEDULER_DB` to use another SQLite file. Tests use this override to avoid touching the local app database.

Database files, local secrets, credentials, tokens, virtual environments, and build artifacts are ignored by git.

## Google Sign-In

The app requires Google sign-in before any scheduler page loads. Streamlit OIDC keeps the user's signed identity for up to 30 days, while Calendar access and refresh tokens are stored encrypted in Neon. Add both local callbacks to the Google OAuth Web application client:

```text
http://localhost:8501/oauth2callback
http://localhost:8501/component/streamlit_oauth.authorize_button
```

For Streamlit deployment, add both production callbacks:

```text
https://huntingtonhealthresidencyscheduler.streamlit.app/oauth2callback
https://huntingtonhealthresidencyscheduler.streamlit.app/component/streamlit_oauth.authorize_button
```

Configure deployment secrets:

```toml
[auth]
redirect_uri = "https://huntingtonhealthresidencyscheduler.streamlit.app/oauth2callback"
cookie_secret = "strong-random-cookie-signing-secret"
client_id = "..."
client_secret = "..."
server_metadata_url = "https://accounts.google.com/.well-known/openid-configuration"

[google]
client_id = "..."
client_secret = "..."
redirect_uri = "https://huntingtonhealthresidencyscheduler.streamlit.app"
token_encryption_key = "base64-url-safe-fernet-key"
```

For local development, use the same sections with `auth.redirect_uri = "http://localhost:8501/oauth2callback"` and `google.redirect_uri = "http://localhost:8501"`. Authenticated user details are cached in the Streamlit session, and roster authorization is checked against the current database. New browser sessions use Streamlit's OIDC cookie to identify the user, restore the encrypted Calendar token from Neon, refresh it when needed, and request Calendar authorization only when no usable refresh token remains.

An active resident with a unique roster email can sign in, view schedules, and manage their own availability. The administrator account `aaronbastian31@gmail.com` manages the roster, resolves conflicting requests, generates drafts, and connects calendars. Deactivating a resident removes their access and preserves their history.

Add these Google Calendar API scopes to the OAuth consent screen:

```text
https://www.googleapis.com/auth/calendar.calendarlist.readonly
https://www.googleapis.com/auth/calendar.events
```

## Scheduling priorities

1. Meet coverage, active roster, maximum shifts, required requests, rotation restrictions and imported vacation exclusions.
2. Favor pre-vacation Thursdays. Ruiz, Park and Reddy share first priority. Within each group, prior Thursday counts and then prior workload points break ties.
3. Minimize shortfalls against configured monthly minimums. Balance the projected academic-year count of each shift category and total calls, then minimize the absolute difference from equal weighted burden.
4. Apply individual priorities for date requests, even spacing or grouping. PGY breaks ordinary ties, with higher PGY protected from extra calls. A final pass can exchange unrestricted dates of the same type to improve gaps.

The search keeps the best cost it found at each stage as a bound for the next stage. A time-limited feasible solution can still leave avoidable differences. July resets historical counts. Spacing also considers calls near the end of the last confirmed calendar month.

## Calendar and notification setup

Follow the [deployment checklist](docs/streamlit_deployment_checklist.md) for SMTP, Google OAuth, migration, and recovery. Connect HH Vacation and the separate writable call calendar under **View and Generate Schedule → Calendar connections**. Each connection saves encrypted offline access until disconnected. The vacation connection only reads events.

Only confirmed publications count toward historical fairness. Google Calendar export establishes a published schedule. Later changes require approval from every affected resident or a recorded administrator override. App visits drive vacation updates, pending publication retries and cleanup. No background worker is required.

See the [privacy policy](docs/privacy.md) and [terms of service](docs/terms.md).

## Tests

```bash
python -m pytest -q
```

The test suite covers monthly schedule periods, seeded calendar months, request date ranges, vacation-derived Thursday preferences, hard assign requests, max-shift infeasibility, soft preferences, weekday-count and adjacent-pair rules, calendar summaries, manual edits, and Streamlit page smoke tests.
