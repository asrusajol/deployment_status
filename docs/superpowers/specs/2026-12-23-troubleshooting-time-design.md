# Support (troubleshooting time) — design

Called **Support** in the app since 2026-12-23, because audits and requests from developers
aren't troubleshooting. Code, tables and this file keep the first name.

Status: built on `feature/troubleshooting-time`. Plan approved by the user on 2026-12-23.

## Why

Time was only booked in the CRM for deployment requests. Troubleshooting takes from minutes
to days, stops and starts, and is often handed to a teammate halfway.

## What it does

- A **Support** page (`/support`), and a tab in New Request. The deploy team and admins open
  and work on jobs; everyone else can send a request and follow their own.
- A **request** goes to the whole deploy team, with a menu badge and the
  same desktop popup and beep as a deployment request. **Take it** starts that
  person's timer and removes it from the others' list; if two people click, only the first
  gets it. When everyone asked declines, it goes back to the team.
- A requester can withdraw a request until someone has worked on it. They see who has it and
  the result ("What was it?"), but no hours, internal notes or CRM text: our CRM login may
  read tasks they can't.
- **Assigning** while your own timer runs asks: hand over (pause it, preselected) or work
  together (keep it running).
- A job has a problem, an optional task (`T3139`) or order (`PR-03593`), and a project.
- The list is the same grid as Request (`grid.js`), with who asked and when. Sort, filter and
  search happen in the browser and survive the page reloading itself.
- Time is counted per person with Start / Pause / Resume. Starting one job pauses that
  person's other one, so no hour is counted twice.
- Finish shows the counted time per local day (`CRM_TIME_BOOKING_TIMEZONE`), rounded up to
  0.25 h per day. Every day can be corrected, added by hand or set to 0 (left out).
- Send books **one CRM entry per person per day**. Nothing is sent before that.
- Teammates are assigned with a note, then join (own timer, own hours, own entries) or
  decline with a reason. The job closes when everyone who joined has finished and nobody is
  still being waited for.

## Decisions

- **Not a request type.** Pauses, several days, several people and tasks without an order
  don't fit `deployment_requests` / `deployment_executions`, and deployments stay untouched.
  Only the CRM payload is shared (`time_payload()` in `app/services/crm_time_booking.py`).
- **Project:** chosen, else the task's or order's, else `CRM_TIME_BOOKING_DEFAULT_PROJECT`.
  When the CRM can't be asked, the timer still starts and the project must be chosen at
  Finish; it never falls back to the internal project silently.
- **Task link:** the entry's `task_id` is set when the time goes on the task's own project, or
  the task has none (both checked on `crm.test.local` 2026-12-23: accepted, and shown on the
  task). When it goes on a different project than the task's, the number is only in the
  comment. Whether the CRM would accept such a pair was not tested.
- **Title and description:** typing a T or PR number loads them (`GET /support/lookup`, deploy team only),
  and the title fills an empty Problem. The description is made from the CRM's HTML
  (`app/services/crm_text.py`), because its own plain version loses the line breaks. It is
  copied to the job when opened, and always shown as text.
- **Finish stops the timer when the hours page was opened,** so what was checked is booked.
- Over `CRM_TIME_BOOKING_MAX_HOURS` on one day needs a tick to confirm.
- **No hour twice:** the suggested hours leave out the time you were also deploying, because
  that books itself. An open deployment isn't subtracted (one left open by mistake would
  swallow everything); the page names it instead. Hours already saved are never changed.
- **Day's total:** the hours page shows what the CRM already has for you that day plus these
  hours, and asks "Overtime?" above the limit. It never blocks. Parallel deployments, ones for
  two projects and rounding up still add up in the deployment booking itself.
- No time in the future: no later day, and today never holds more hours than have passed.
- **Sending** locks and commits day by day: a double click books once, and Retry only sends
  what isn't booked. After a timeout or a 5xx the CRM may have saved the entry: it is sent
  again only once the person ticks that they checked the CRM. Resume, Save and Delete wait for
  a running send, so an entry the CRM got is never forgotten here.
- Sent days are locked and the job can't be resumed: corrections are made in the CRM.
- A job can be deleted by whoever opened it, or an admin, until something was sent, and never
  while a teammate has time on it.
- People on a job, its opener and admins can see it, and the deploy team can see every
  request. Everyone else gets a 404.

## Not included

Reports, approval, email alerts, and editing entries already in the CRM.
