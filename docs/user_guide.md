# Residency Scheduler User Guide

Choose a **Schedule month**. The same selection follows you between scheduling pages during your visit. Use **Residents** to see who is on the roster and who is an administrator. Administrators manage the roster and set the number of residents needed per call date on **Home** before publication.

## Availability & Preferences

Residents can manage their own requests. Administrators can help resolve conflicts and must explain changes they make to another resident’s required requests. The affected resident receives a notification.

### Dates & weekdays

Choose **On call** or **Off call** for a single date, an inclusive date range, or a recurring weekday. Dates refer to the date the shift starts. For example, August 14 through August 16 covers three call dates. A range can extend across months.

**Required** requests are enforced. **Preferred** requests can be missed to meet higher priorities. A label or note is optional and has no effect on scheduling. For manually entered vacation, select **Request Thursday before vacation** if you want the scheduler to consider that shift.

### Monthly rules

Use **City of Hope rotation** for a month with this rotation. One request sets exactly one eligible Friday and the following Saturday within that month, with all other call dates off. If no pair can meet all requirements, resolve the conflict before running the scheduler again.

Use the other monthly rules when you need time away for the whole month, a specific number of calls on one weekday, or a specific number of paired weekdays. Choose whether the rule is required or preferred.

### Personal scheduling priority

| Choice | What the scheduler favors after required rules, vacation Thursdays, and annual fairness |
| --- | --- |
| Spread my shifts out | Even gaps between call dates |
| Honor my requested dates | Preferred dates, even if some shifts are closer together |
| Group my shifts together | Longer stretches away from call |
| No preference | Preferred dates first, then even spacing |

### HH Vacation calendar

The app reads the connected HH Vacation calendar when an authorized user opens it and refreshes before generation or publication. The import matches surnames in event titles and ignores rotation details in parentheses. Admins can match ambiguous or unfamiliar events under **View and Generate Schedule → Calendar connections**. The last complete import remains visible while a match needs review.

Imported vacation dates are required time off. Each continuous vacation generates a request for the preceding Thursday, even if that Thursday falls in the previous month. The solver prioritizes the request when staffing and mandatory constraints allow. If requests compete, Ruiz, Park, and Reddy have the same first priority. Within either priority group, fewer Thursdays in the academic year comes first, followed by overall call fairness. Review automatic requests separately from manual entries and check the schedule for missed vacation Thursday requests.

## View and Generate Schedule

1. Review the calendar and existing schedule status.
2. Select **Run Scheduler** and confirm the month. Generation produces a draft for review.
3. Review coverage, conflicts, suggested corrections, unmet preferences, and projected workload. Apply a reassignment or swap to the draft as needed.
4. Publish the reviewed draft to the schedule calendar when coverage is correct. Publishing to Google Calendar establishes the confirmed schedule. An ICS download is a snapshot and does not publish the schedule.

A failed generation leaves the existing schedule available. Administrators can preview and restore recent drafts in **Schedule history**. Restoring shifts for an already published month goes through the approval workflow.

### Workload and fairness

The academic year starts on July 1. The workload view counts confirmed months before the selected month and shows the proposed assignments separately. The projection adds them once. Residents with zero assignments are included, and each resident’s expected share is equal within each shift type. Vacation and rotations limit when a resident can be assigned while their expected annual share stays the same.

| Shift type | Default workload points |
| --- | ---: |
| Monday–Wednesday | 1 |
| Thursday | 0.50 |
| Friday | 2 |
| Saturday | 2 |
| Sunday | 0.75 |
| Holiday | 2.50 |

An administrator can set weights for the academic year and designate holidays. A holiday counts only in the holiday category. Compare the counts, points, and deviations from the expected share together. Equal shift counts can carry different burdens. For example, switching a Thursday and a Saturday changes each resident’s burden by 1.50 points with the default weights.

Use **Compare Monthly Workloads** near the workload summary to look for similar published months for other residents in the same academic year. The comparison includes points, total shifts, shift types, holidays, and the most calls in a seven-day period. It adds the absolute differences in points, total calls and peak-week calls, plus half the difference for each shift type. A score of four or less counts as a close match. A comparison describes workload and does not establish that a particular schedule was fair.

### Changes after publishing

Residents can propose coverage or swaps involving their own shifts. Administrators can propose changes on behalf of anyone. Review the dates and workload impact before approving or declining. For resident approval, everyone giving up or taking call must approve the same proposal.

An administrator can use **Admin override** on a pending or declined proposal for the current published schedule. The administrator must enter a reason. The app records the override and notifies affected residents.

After the final approval or an admin override, the app verifies the change and sends it to the original schedule calendar. The last confirmed assignments stay visible until Google Calendar confirms the update. If publication is pending, the app retries on the next visit. A changed assignment or availability can make an approval outdated. Return to the request to review its status and submit a fresh proposal if needed.

Check in-app notifications for approval requests and other updates. When email delivery is configured, notifications that need action or announce a schedule change also arrive by email.

### Schedule history

Schedule history keeps three recent generated drafts per month, published versions and approved changes from the current and preceding academic years, and 30 days of solver diagnostics. Future schedules and pending work are protected. Cleanup removes app history only.

Older assignments require an admin to verify them against existing Google Calendar events. Missing or conflicting months are marked for review and excluded from historical workload calculations until confirmed. Check the history status before drawing conclusions from incomplete totals.
