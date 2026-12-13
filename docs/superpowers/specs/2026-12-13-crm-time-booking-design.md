# CRM time booking on deploy — design

Status: approach agreed with the user on 2026-12-13; builder review answered. Pending
final approval of this document.

## Why

DevOps time spent on deployments should land in the CRM's TimeVisu, booked against the
CRM project the deployed work belongs to, without anyone typing it in twice. The tracker
already knows who ran a deployment, when it started and when it was marked Deployed, and
(through the CRM orders import) which CRM orders/positions it covered. What it lacks is
each order's **task and project**, and a call into the CRM to book the time.

## Goals

1. **Orders import also brings in each order's task and project** — task custom id and
   project custom id (e.g. `P106`) stored on `crm_orders`.
2. **When a request is marked Deployed, book the time in the CRM**: one booking per
   distinct project behind the request's positions, each carrying the full duration.
3. **Hours are computed, not typed**: from the execution's `started_at` (Start clicked) to
   `completed_at` (Deployed clicked), **rounded up to the next 0.25 h** (7 min → 0.25,
   1 h 40 min → 1.75; never 0).
4. **A failed or skipped booking never blocks completion.** The request completes; a
   failed booking shows "Time not booked" with the reason and a **Retry** button.
5. **Over-long durations are not sent automatically.** Above a configurable limit
   (default **8 h**) the booking is held and flagged ("duration 15.5 h exceeds 8 h"), with
   a button to book it anyway.

## Non-goals

- No hours input, activity picker or comment field in the UI.
- No booking for failed / rolled-back / withdrawn requests — **completed only**.
- No display of task/project in the tracker beyond what booking needs (no picker or
  detail-page changes).
- No editing or deleting of a booking once sent; no sync of bookings back from the CRM.
- No change to the CRM codebase (the booking endpoint is being built separately).

## Anti-goals (would make this a failure even if it works)

- Completing a deployment fails, or rolls back, because the CRM is down or slow.
- The same time is booked twice for one request and project (e.g. Retry after success).
- A forgotten-open deployment silently books a day's worth of hours.
- The orders sync breaks or stops closing orders because the new task/project lookup
  failed.

## Constraints

- **The booking endpoint does not exist yet.** It is in development on another PC and
  not pushed. Its **path, auth and response shape are unknown**. Build against the
  payload below with the path in a setting; until that setting is filled in, booking is
  **off** (no calls, no rows, no UI).
- Expected request body (from the user):

  ```json
  {
    "type": "EMPLOYEE_MACHINE",
    "user_email": "msaikat@schertech.com",
    "project_custom_id": "P106",
    "machine_custom_id": "101009",
    "activity": "RGM",
    "date": "2026-12-13",
    "hours": 2.5,
    "comment": "Work item 1234 from DevOps"
  }
  ```

- CLAUDE.md rules apply: TDD with the test seen failing first, full suite green before
  any commit, exactly one Alembic head, migration verified up and down on a throwaway DB,
  never test against `deploy_tracker`. Tests use `httpx.MockTransport` like
  `tests/test_task_source.py` — never the real CRM.

## Approaches considered

**Where task/project come from**

- **A. Tracker-side lookup after the orders fetch (chosen).** Batched OData lookups into
  the CRM's Tasks / ProdOrders / Projects; no CRM change, works now. Cost: a few extra
  calls per 5-minute sync.
- B. CRM adds `task_custom_id` / `project_custom_id` to `/planvisu/orders/list`. Cleaner
  data, but the feature would wait on a CRM release on top of the booking endpoint.

**When the booking is sent**

- **X. Immediately after the Deployed commit, result recorded per project (chosen).** The
  engineer sees the outcome straight away; failures get Retry.
- Y. Deployed writes pending rows; a 5-minute cron sends and retries. Deployed click stays
  instant even with a slow CRM, but bookings lag and it's another cron line.

**Hours**: the user first picked "executor types it", then changed it to computed from
Start → Deployed. Rounding and the long-span rule were chosen after that change.

## Decided with the user

| Question | Decision |
|---|---|
| Whose time | **Whoever clicked Deployed** (asked again after review: any deploy-team member may finish a request) |
| `user_email` / `machine_custom_id` | The same person: their email and their own CRM Machines `custom_id` (`users.source_system_id`). The example payload's values were illustrative |
| Task in the payload | **No — project only.** `task_custom_id` is imported and stored on orders (asked for) but not sent |
| Hours | `completed_at − started_at`, rounded **up** to 0.25 h |
| Over-long duration | Over the limit (default 8 h, configurable): not sent, flagged, can be booked anyway |
| Activity | Always `RGM` for now (will be defined later) — a setting, no UI |
| Several projects on one request | One booking **per distinct project, full hours each** |
| Trigger | `completed` only |
| No project / booking fails | Request still completes; failure shows "Time not booked" + Retry; no-project requests are simply skipped |
| Comment | `Deployment request #<id> (<order custom ids>, <Test/Live>) from DevOps` |
| Task/project in UI | Only used for booking |
| Project source | Tracker looks up (approach A) |
| Send when | Immediately (approach X) |
| Order with both a task project and its own project | **Task's project first**, fall back to the order's own `project_id` |

## Design

### 1. Task and project on `crm_orders`

New nullable columns on `crm_orders`: `task_custom_id`, `project_crm_id`,
`project_custom_id`, `project_checked_at` (set whenever a lookup for this order succeeded,
whether or not it found a project — distinguishes "CRM says no project" from "not looked
up yet"). (`source_id` already is the task's CRM id when the order came from a
task.)

`/planvisu/orders/list` returns `source_type` / `source_id` but no project. CRM facts
(shopfloor-suite, checked 2026-12-13):

- `source_type` for task-created orders is the PHP class string
  `App\Models\TaskVisu\Task` (`ProdOrderSourceType::TASK = Task::class`); then
  `source_id` is `tasks.id`.
- `tasks.project_id` → `projects.id`; `projects.custom_id` (unique) is the `P106` value.
  `tasks.custom_id` is unique too.
- `prod_orders.project_id` is a separate, nullable project link set when the order is
  created — independent of the task's.
- `Task`, `Project` and `ProdOrder` are all exposed via Lodata (`/odata/…`, domain root,
  like Machines).

After `list_orders()` returns, `sync_crm_orders()` resolves projects with three batched
lookups, through new `InHouseTaskSourceProvider` methods:

- Tasks by id (for orders whose `source_type` is the Task class): `id, custom_id,
  project_id`.
- ProdOrders by id (every fetched order): `id, project_id`.
- Projects: `id, custom_id` (small master table; fetch all, or by the ids collected above).

Resolution per order: `project = task.project_id or order.project_id`, then its
`custom_id`. Task custom id stored whenever the task resolved.

Use plain `$filter` with `id eq … or id eq …` (chunked to keep URLs reasonable) and
`$select`; **do not rely on `$expand` or the `in` operator** — neither is confirmed on
this OData server (the codebase already avoids server-side lambda filters for the same
reason). **Verify the exact query shapes against the test CRM before relying on them.**

If any lookup fails, the orders themselves still sync and close exactly as today; task/
project columns of affected orders keep their previous values; the CLI prints a warning
and exits 1 (so cron mail shows it), the web sync button shows the warning. *(Builder's
call made by Claude — not discussed with the user.)*

### 2. Booking records — new table `crm_time_bookings`

One row per (request, project). Columns: `id`, `request_id` (FK), `project_custom_id`,
`booked_for_user_id` (FK users), `hours` (Numeric(5,2)), `status`
(`booked` | `failed` | `over_limit`), `error` (text, nullable), `attempts`,
`last_attempt_at`, `booked_at` (nullable).
**Unique (`request_id`, `project_custom_id`)** — Retry updates the row, never inserts a
second, and a `booked` row is never re-sent.

### 3. What is sent

Built from the completed request:

| Field | Value |
|---|---|
| `type` | `"EMPLOYEE_MACHINE"` |
| `user_email` | `users.email` of the person who clicked **Deployed** |
| `machine_custom_id` | that user's `source_system_id` (their CRM Machines custom id) |
| `project_custom_id` | per distinct project of the request's `crm_position_ids` → positions → orders |
| `activity` | setting, default `"RGM"` |
| `date` | date of `completed_at` (`YYYY-MM-DD`) |
| `hours` | `ceil(minutes / 15) / 4`, minimum 0.25 |
| `comment` | `Deployment request #1234 (PR-04100, Live) from DevOps` — order custom ids of that project's positions, comma-joined; environment omitted if the request has none |

Booked under **whoever clicked Deployed** (the deploy route's `current_user`), stored as
`booked_for_user_id`. The duration is still Start → Deployed even when Start was clicked
by someone else (user's decision). Retry keeps the stored `booked_for_user_id`; it does
not re-attribute to whoever clicks Retry.

A request with no `crm_position_ids` books nothing and gets no rows.

**Unresolved projects** *(Claude's call, from the builder review — a silent skip here would
break the anti-goals)*: at Deployed, any of the request's orders with
`project_checked_at IS NULL` are looked up live (same lookups as the sync, just those
orders), and the result is saved onto `crm_orders`. Then:

- order checked, has a project → booked as normal;
- order checked, CRM says no project → skipped, no row (the user's "no project = skip");
- live lookup failed → **one `failed` row with `project_custom_id` NULL** and reason
  "project could not be looked up"; Retry re-runs the lookup and, once resolved, replaces
  it with the real per-project rows. Postgres treats NULLs as distinct in the unique key,
  so "at most one NULL-project row per request" is enforced in code.

Positions with a project are booked even if others on the same request have none.

If the Deployed-clicker has no `email` or no `source_system_id`, the booking row is
`failed` with that reason (Retry works once a roster sync fills it in).

### 4. When it is sent

In `POST /requests/{id}/deploy`, **after** the existing `db.commit()` that completes the
request: compute bookings, send each to the CRM, store the outcome. The completion is
already committed, so no CRM outcome can undo it. Errors from the booking step are caught
and recorded, never raised to the user as a 500.

- Duration over the limit → row `over_limit`, nothing sent.
- 2xx → `booked`. Anything else (non-2xx, timeout, connection error) → `failed` with a
  short reason (status code + start of the body, or the exception text).
- Booking calls use a **10 s timeout** each (the provider's 30 s is sized for big order
  pages; the user is waiting on this click). *(Claude's call.)*
- The existing Deployed toast gains a suffix: "— time booked (1.75 h)" or "— time not
  booked: <reason>".

### 5. Retry / book anyway

New route `POST /requests/{id}/crm-time/retry`, gated by `require_deploy_team_member`
(same as Deployed). Re-sends every `failed` row of that request; for `over_limit` rows it
**sends the computed hours as-is** (this is the "book anyway"). `booked` rows are never
touched. Recomputes the payload from current data (so a fixed email/project is picked up)
except `hours`, which stays as stored.

UI: on a completed request's row, when any booking is `failed` or `over_limit`, show a red
warning marker beside the "Deployed" tag (`.crm-time-unbooked`, screen-reader text "Time not
booked", reason(s) in its `title`) and a **Retry** icon button in the Action column (label
"Book anyway" when every unbooked row is `over_limit`). *(Changed from a second
`.st-tag` after the browser check: two tags clip each other in the fixed-width Status
column.)* Successful bookings show nothing. *(Claude's call: failure-only display,
per "only used for booking".)* Check both themes.

### 6. Settings (`app/config.py` + `.env.example`)

| Setting | Default | Meaning |
|---|---|---|
| `task_api_time_booking_path` | `None` | Path of the booking endpoint under `TASK_API_BASE_URL`. **Unset = feature off.** |
| `crm_time_booking_activity` | `"RGM"` | `activity` value |
| `crm_time_booking_max_hours` | `8` | Over this, hold and flag instead of sending |

Auth: assume the same bearer token as every other CRM call (via the provider's
`_request`, with its 401 re-login). **To confirm with the endpoint's author.**

### 7. Migration

One revision on top of `d7a3f1c9e2b4`: add the three `crm_orders` columns, create
`crm_time_bookings`. Up/down verified on a throwaway database.

### 8. Docs

Update `docs/external-apis.md` with the three lookups and the booking call (marked
"pending endpoint").

## Open — to confirm with the CRM endpoint's author before switching it on

1. Path, HTTP method (assumed `POST`), and auth (assumed the `/login` bearer token).
2. Response on success and on validation failure (assumed: 2xx = booked).
3. **Idempotency.** A booking that times out may have been stored by the CRM anyway; a
   Retry would then book it twice. Ideal: the endpoint accepts a client reference (e.g.
   `external_ref: "dt-<request>-<project>"`) and ignores repeats. Until then this risk
   is accepted and noted on the Retry button's `title`.
4. **Per-day hour limits.** The CRM has per-day limits for employees and machines
   (default 12 h, enabled — settings migration
   `2026_08_23_000000_add_time_visu_hour_limits_to_settings_table.php`), today enforced only
   by the SAP frontend. If the new endpoint enforces them, "full hours per project" on a
   multi-project request can exceed the day's limit and fail on every Retry. Ask whether it
   will, and what error it returns.

## Left to the builder

- Exact provider method names, chunk size for id filters, and module layout (follow
  `task_source.py` / `sync.py` patterns).
- Whether the project lookup fetches all Projects or only collected ids.
- Wording of failure reasons, within the formats above.
- Local-time vs UTC for `date` (use the app server's local date of `completed_at`).
