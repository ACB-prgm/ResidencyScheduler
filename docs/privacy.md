# Privacy Policy

Effective date: July 3, 2026

Residency Scheduler is an internal scheduling application for creating, reviewing, and publishing residency call schedules. This policy explains what information the app collects, how it is used, and how users can request access or deletion.

## Information We Collect

The app may collect and store:

- Google account information used for sign-in, including name, email address, Google account identifier, profile image URL, OAuth scopes, and OAuth tokens.
- Resident roster information entered by users, including resident names, email addresses, PGY level, shift limits, active status, and calendar display color.
- Scheduling information, including entered requests, vacation dates imported from the administrator-selected calendar, schedule versions, proposed changes, approvals, notifications, solver diagnostics, and Google Calendar event IDs.
- Application settings such as selected calendar month, Google Calendar selection, and deployment/database settings.

The app does not intentionally collect patient information and should not be used to store patient health information.

## How We Use Information

Information is used to:

- Authenticate users with Google.
- Generate and review resident call schedules.
- Store schedule data in the configured database.
- Publish generated call schedules to a selected Google Calendar.
- Add assigned residents as attendees on Google Calendar events when their email address is present.
- Maintain audit and troubleshooting data such as solver run status and warnings.
- Read HH Vacation calendar events to identify resident vacation dates and request a preceding Thursday call.
- Notify affected residents of approval requests, rule corrections, and schedule changes.

## Google User Data

The app uses Google OAuth for sign-in, vacation import, and schedule publication. Google user data is used only to provide the scheduling functionality users request.

The app may request these Google scopes:

- `openid`
- `email`
- `profile`
- `https://www.googleapis.com/auth/calendar.calendarlist.readonly`
- `https://www.googleapis.com/auth/calendar.events`

Calendar access is used to list calendars and read events from the administrator-selected HH Vacation and schedule calendars. The app uses event titles and dates to match vacation entries to residents. The vacation calendar is a read-only source for the app. On the separate schedule calendar, the app can create, update, or delete Residency Scheduler events to publish the reviewed schedule or an approved change. The app does not sell Google user data and does not use Google user data for advertising.

The app's use and transfer of information received from Google APIs adheres to the Google API Services User Data Policy, including the Limited Use requirements.

## Data Sharing

The app shares data only as needed to provide scheduling functionality:

- With Google Calendar, when a user publishes a schedule or when a resident email is added as an event attendee.
- With the configured database provider for durable app storage.
- With hosting infrastructure used to run the app.
- With the configured email provider, when the app sends residents a notification. Emails identify the scheduling action and can link to the signed-in app. Private request reasons and vacation details are viewed in the app.

The app does not sell personal information.

## Data Storage and Security

Production data is stored in the configured Postgres database. The app stores persistent calendar connections encrypted so sync and publication can continue when the connecting administrator is signed out. OAuth sign-in token payloads are encrypted before storage when a token encryption secret is configured. Local development files and credentials are excluded from git through `.gitignore`.

No system can guarantee perfect security. Users should avoid entering patient information, passwords, or other unrelated sensitive information into free-text fields.

## Data Retention and Deletion

The app keeps up to three recent generated drafts per retained month, published versions and approved changes for the current and preceding academic years and future months, and 30 days of solver diagnostics. Pending approvals and unfinished calendar updates are preserved while open. Cleanup applies to app history. User and roster data may be retained while the app is in use. Users may request deletion of their stored user profile and OAuth token data.

## User Choices

Users can revoke Google access from their Google Account permissions page. Administrators can disconnect the saved calendar connections in the app. Revoking a calendar connection pauses its import or publication until an administrator reconnects it.

## Contact

For privacy questions, access requests, or deletion requests, contact the application administrator for this deployment.

## Changes

This policy may be updated as the app changes. Material changes should be reviewed before deploying a new production version.
