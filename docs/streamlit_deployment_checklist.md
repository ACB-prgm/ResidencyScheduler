# Streamlit Community Cloud Deployment Checklist

## Streamlit App Settings

- App URL: `https://huntingtonhealthresidencyscheduler.streamlit.app`
- Entrypoint file: `app.py`
- Python version: select `3.12` in Streamlit Community Cloud Advanced settings.
- Dependencies: use the root `requirements.txt`.
- System packages: no `packages.txt` is required for the current app.
- Secrets: paste the contents of the ignored local file `secrets/streamlit_cloud_secrets.toml` into the Streamlit Advanced settings Secrets field.

## Required Secrets

```toml
[connections.neon]
url = "postgresql+psycopg://USER:PASSWORD@HOST/DBNAME?sslmode=require"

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

[smtp]
host = "smtp.example.org"
port = 587
username = "scheduler@example.org"
password = "replace-with-sender-secret"
sender = "scheduler@example.org"
app_url = "https://huntingtonhealthresidencyscheduler.streamlit.app"
```

The deployed app can be public, but scheduler access is limited after Google sign-in to unique emails of active residents, plus `aaronbastian31@gmail.com`.

## Google Cloud Console

- Use a Web application OAuth client.
- Enable the Google Calendar API in the same Google Cloud project.
- OAuth consent app domain:
  - `huntingtonhealthresidencyscheduler.streamlit.app`
- OAuth consent policy links:
  - Privacy Policy: `https://github.com/ACB-prgm/ResidencyScheduler/blob/main/docs/privacy.md`
  - Terms of Service: `https://github.com/ACB-prgm/ResidencyScheduler/blob/main/docs/terms.md`
- Add authorized JavaScript origin:
  - `https://huntingtonhealthresidencyscheduler.streamlit.app`
- Add authorized redirect URIs:
  - `https://huntingtonhealthresidencyscheduler.streamlit.app/oauth2callback`
  - `https://huntingtonhealthresidencyscheduler.streamlit.app/component/streamlit_oauth.authorize_button`
- OAuth consent screen scopes:
  - `openid`
  - `email`
  - `profile`
  - `https://www.googleapis.com/auth/calendar.calendarlist.readonly`
  - `https://www.googleapis.com/auth/calendar.events`
- If the OAuth app is in Testing mode, add all intended users as test users or publish the OAuth app for broader access.

## Pre-Deploy Checks

Run these before merging deployment prep into `main`:

```bash
python -m compileall app.py pages residency_scheduler scripts tests
python -m pytest -q
git ls-files .streamlit/secrets.toml secrets NeonPostgres NeonPostgres.txt data '*.sqlite' '*.db'
```

The final command should print no real secrets or local database files.

## Migration and recovery

1. Before the first launch, save a restorable database backup. For Neon, rehearse the upgrade on an isolated branch. For SQLite, use a consistent SQLite backup with the app stopped. Keep the existing token encryption key available. Use test credentials and isolated calendars for rehearsals.
2. On the copy, initialize the schema with `python scripts/init_db.py`. Preview cleanup with `python -c "from residency_scheduler.history import cleanup; print(cleanup(preview=True))"`. The first authenticated app visit runs cleanup automatically. It keeps the current and preceding academic years, future months, open proposals, unfinished exports and unverified legacy records. Solver diagnostics expire after 30 days.
3. Open **View and Generate Schedule** as an admin. Under **Calendar connections**, select the schedule calendar and connect it for automatic publication. Share **HH Vacation** with event-title read access, select it separately, then refresh. Review unmatched events and the last successful import before using live schedules. Calendar authorization needs an offline refresh token. Disconnecting removes saved automation credentials. Signing out clears the sign-in token.
4. Check each existing saved month against the original call calendar with **Reconcile saved schedule**. Confirm a month as a draft only when it was never published. If a complete Google schedule differs from the local draft, use **Review differences with the published calendar** to preview and confirm its assignments. The app keeps the local draft. Resolve incomplete coverage, unknown residents and duplicates before confirmation. Only verified months count in annual totals. Historical drafts overwritten before this upgrade cannot be reconstructed from solver logs.
5. To roll back, stop the app and restore the previous code and database backup together. Review any Google events and messages sent since the backup before restarting automatic delivery. Restoring the database does not reverse external actions.

## Post-deploy checks

- Use an isolated call calendar, a vacation calendar named **HH Vacation**, and test resident addresses. Add an all-day vacation with a surname and a rotation in parentheses. Verify the inclusive dates and the preceding Thursday in **Availability & Preferences**. Confirm that the vacation calendar has no scheduler-created events.
- Run the scheduler, cancel once, then generate a draft. Verify the City of Hope weekend, request review, projections, and comparison. Check the draft restore controls.
- Publish the test month. Propose a swap and approve as each affected resident. Confirm the last approval updates only the intended shifts on the original calendar. Sign out as admin before the final approval to test the saved connection.
- Propose a second change and use **Admin override** with a reason. Check that the intended shifts update and the affected test residents see an in-app notification.
- Verify delivery through a STARTTLS SMTP account. Missing configuration or failed messages leave email queued. The app shows pending delivery counts to admins and retries during app use. Check recipient roster emails for duplicates. Verify that notification emails link to the signed-in app and omit private reasons.
- For a pending export, check the original calendar connection and current eligibility. Open the app again to retry. Check for partial Google changes before any manual intervention. While Streamlit is idle, queued work waits for the next visit.
