# External API calls

Every network call the Deployment Tracker makes to a system outside itself. There are
exactly two upstream systems, each wrapped in one adapter class:

| System | Adapter | Base URL | Auth |
|---|---|---|---|
| In-house CRM | `InHouseTaskSourceProvider` (`app/services/task_source.py`) | `TASK_API_BASE_URL` (e.g. `http://crm.test.local/api`) | `POST /login` → bearer token |
| Bitbucket Cloud | `BitbucketCloudProvider` (`app/services/bitbucket_source.py`) | `https://api.bitbucket.org/2.0` (fixed) | static bearer token |

Nothing else talks to the network: no SMTP, no LDAP, no webhooks, and the browser loads
no third-party assets (fonts and icons are served from `app/static/fonts/`). Client
system URLs on the Clients page are rendered as links only; the app never requests them.

All calls are **read-only** on the remote side, except the time booking sent when a request
is marked Deployed. None of them run while a page is being
rendered: they run from cron through `python -m app.cli …`, or from a click (the New
Request form's sync button, Mark Deployed, Retry), and write into local Postgres tables that the pages then read.

---

## When calls happen

| Trigger | Schedule | Calls, in order | Writes |
|---|---|---|---|
| `app.cli sync-roster` | cron `0 6 * * *` (README) | CRM login → `MachineGroups` → `Machines` → `Users` (contacts) → `Users` (team leads) → `Customers` | `teams`, `users`, `clients` |
| `app.cli sync-orders` (alias `deployable-tasks`) | cron `*/5 * * * *` | CRM login → `planvisu/orders/list?status=active` (paged) → `Tasks` / `ProdOrders` / `Projects` lookups for orders not checked yet | `crm_orders`, `crm_order_positions` |
| `POST /requests/{id}/deploy` (Mark Deployed) | on click, deploy team; **only when `TASK_API_TIME_BOOKING_PATH` is set** | lookups for any unchecked order of the request → one booking `POST` per project | `crm_orders`, `crm_time_bookings` |
| `POST /requests/{id}/crm-time/retry` | on click, deploy team | same as above, unbooked rows only | `crm_time_bookings` |
| `app.cli sync-bitbucket-main` | cron `*/5 * * * *` | Bitbucket `src/…/release.json` → `pullrequests` | `bitbucket_main_branch_status` (row id=1) |
| `app.cli backfill-crm-orders` | one-off, after the crm_orders migration | CRM login → `planvisu/orders/list?status=all` (paged) | `crm_orders`, `crm_order_positions`, `deployment_requests.crm_position_ids` |
| `POST /requests/new/sync-deployable-tasks` | on click, any logged-in user | same as `sync-orders` | same as `sync-orders` |
| `app.cli sync-users` / `sync-teams` / `sync-clients` | manual | the matching slice of `sync-roster` | as above |

"CRM login" in the table means *if needed*: the token is kept in `crm_api_session` (one row,
`app/services/crm_token_store.py`) and shared by the CLI and the web app until the CRM
rejects it, which happens after 12 hours. A token saved for another `TASK_API_BASE_URL` or
username is ignored. It is stored as plain text, so treat a database dump accordingly.

---

## Ready-to-use URLs

These are the exact requests the app sends, with every filter already in place and
URL-encoded. They were generated with httpx from the code's own parameters, so they match
byte for byte. They use the test CRM host `crm.test.local` and the default env values. For
the live system, swap the host only; leave the query strings alone.

Paged endpoints are shown for the first page. For the next page, raise `$skip` by 100
(OData) or `skip` by 40 (orders), and stop when a page comes back short.

### 1. Get a CRM token (needed by every CRM call below)

```bash
TOKEN=$(curl -s -X POST "http://crm.test.local/api/login" \
  -H "Content-Type: application/json" \
  -d '{"username":"<TASK_API_USERNAME>","password":"<TASK_API_PASSWORD>","ignorePermissions":true}' \
  | jq -r .token)
```

### 2. Teams: MachineGroups

```
http://crm.test.local/odata/MachineGroups?%24select=id%2Ccustom_id%2Cname&%24orderby=custom_id+asc&%24top=100&%24skip=0
```
```bash
curl -s -H "Authorization: Bearer $TOKEN" "http://crm.test.local/odata/MachineGroups?%24select=id%2Ccustom_id%2Cname&%24orderby=custom_id+asc&%24top=100&%24skip=0"
```

### 3. Users: Machines (active employees)

```
http://crm.test.local/odata/Machines?%24filter=is_active+eq+true&%24select=id%2Ccustom_id%2Cname%2Cmachine_group_id&%24orderby=custom_id+asc&%24top=100&%24skip=0
```
```bash
curl -s -H "Authorization: Bearer $TOKEN" "http://crm.test.local/odata/Machines?%24filter=is_active+eq+true&%24select=id%2Ccustom_id%2Cname%2Cmachine_group_id&%24orderby=custom_id+asc&%24top=100&%24skip=0"
```

### 4. User contact info: Users

```
http://crm.test.local/odata/Users?%24filter=is_active+eq+true&%24select=id%2Ccustom_id%2Cname%2Cemail%2Cusername&%24top=100&%24skip=0
```
```bash
curl -s -H "Authorization: Bearer $TOKEN" "http://crm.test.local/odata/Users?%24filter=is_active+eq+true&%24select=id%2Ccustom_id%2Cname%2Cemail%2Cusername&%24top=100&%24skip=0"
```

### 5. Team leads: Users with userGroup

The server returns every active user here. The app then keeps only those with a
`userGroup` whose `custom_id` is `UG-00002`. That last step happens in the app, not in the
URL.

```
http://crm.test.local/odata/Users?%24filter=is_active+eq+true&%24select=custom_id%2Cname%2Cemail%2Cusername&%24expand=userGroup&%24top=100&%24skip=0
```
```bash
curl -s -H "Authorization: Bearer $TOKEN" "http://crm.test.local/odata/Users?%24filter=is_active+eq+true&%24select=custom_id%2Cname%2Cemail%2Cusername&%24expand=userGroup&%24top=100&%24skip=0"
```

### 6. Clients: Customers (Active / Potential / Tester only)

```
http://crm.test.local/odata/Customers?%24filter=is_active+eq+true+and+%28%28%28salesStatus%2Fany%28a%3Aa%2Fid+eq+14%29%29+or+%28salesStatus%2Fany%28a%3Aa%2Fid+eq+7%29%29+or+%28salesStatus%2Fany%28a%3Aa%2Fid+eq+24%29%29+or+%28salesStatus%2Fany%28a%3Aa%2Fid+eq+50%29%29+or+%28salesStatus%2Fany%28a%3Aa%2Fid+eq+51%29%29%29%29&%24select=custom_id%2Cname&%24orderby=custom_id+asc&%24top=100&%24skip=0
```
```bash
curl -s -H "Authorization: Bearer $TOKEN" "http://crm.test.local/odata/Customers?%24filter=is_active+eq+true+and+%28%28%28salesStatus%2Fany%28a%3Aa%2Fid+eq+14%29%29+or+%28salesStatus%2Fany%28a%3Aa%2Fid+eq+7%29%29+or+%28salesStatus%2Fany%28a%3Aa%2Fid+eq+24%29%29+or+%28salesStatus%2Fany%28a%3Aa%2Fid+eq+50%29%29+or+%28salesStatus%2Fany%28a%3Aa%2Fid+eq+51%29%29%29%29&%24select=custom_id%2Cname&%24orderby=custom_id+asc&%24top=100&%24skip=0"
```

### 7. Open orders: planvisu/orders/list (the 5-minute sync)

```
http://crm.test.local/api/planvisu/orders/list?status=active&plantId=1&sort_by=id&sort_dir=desc&top=40&skip=0
```
```bash
curl -s -H "Authorization: Bearer $TOKEN" "http://crm.test.local/api/planvisu/orders/list?status=active&plantId=1&sort_by=id&sort_dir=desc&top=40&skip=0"
```

### 8. All orders, closed included (one-off backfill)

```
http://crm.test.local/api/planvisu/orders/list?status=all&plantId=1&sort_by=id&sort_dir=desc&top=40&skip=0
```
```bash
curl -s -H "Authorization: Bearer $TOKEN" "http://crm.test.local/api/planvisu/orders/list?status=all&plantId=1&sort_by=id&sort_dir=desc&top=40&skip=0"
```

### 9. Bitbucket: release version on main

```
https://api.bitbucket.org/2.0/repositories/SCT/shopfloor-suite/src/main/frontend-sap/src/assets/release.json
```
```bash
curl -s -H "Authorization: Bearer <BITBUCKET_API_TOKEN>" "https://api.bitbucket.org/2.0/repositories/SCT/shopfloor-suite/src/main/frontend-sap/src/assets/release.json"
```

### 10. Bitbucket: latest PR merged into main

```
https://api.bitbucket.org/2.0/repositories/SCT/shopfloor-suite/pullrequests?state=MERGED&q=destination.branch.name%3D%22main%22&sort=-updated_on
```
```bash
curl -s -H "Authorization: Bearer <BITBUCKET_API_TOKEN>" "https://api.bitbucket.org/2.0/repositories/SCT/shopfloor-suite/pullrequests?state=MERGED&q=destination.branch.name%3D%22main%22&sort=-updated_on"
```

---

## In-house CRM

### Configuration

| Env var | Default | Used for |
|---|---|---|
| `TASK_API_BASE_URL` | — (required; adapter raises `RuntimeError` if unset) | REST root, e.g. `http://crm.test.local/api` |
| `TASK_API_USERNAME` / `TASK_API_PASSWORD` | — | `/login` body |
| `TASK_API_IGNORE_PERMISSIONS` | `true` | `/login` body's `ignorePermissions` |
| `TASK_API_PLANT_ID` | `1` | `plantId` on the orders list |
| `TASK_API_DEPLOYABLE_HALL_ID` / `…_MACHINE_GROUP_ID` | `5` / `13` | only the retired `/get-orders` call (see below) |
| `TASK_API_SYNC_HOUR` | `6` | read into settings, not used by any code; the hour lives in the crontab |

### Two path roots on one host

The CRM serves REST endpoints under the base URL and OData endpoints **one level up**, at
the domain root:

- REST: `{TASK_API_BASE_URL}/login`, `{TASK_API_BASE_URL}/planvisu/orders/list`
- OData: `{TASK_API_BASE_URL minus trailing "/api"}/odata/…`

So with `TASK_API_BASE_URL=http://crm.test.local/api`, OData calls go to
`http://crm.test.local/odata/Machines`.

### Transport behaviour (all CRM calls)

- `httpx.Client`, **30 s** timeout, synchronous.
- Every call after login sends `Authorization: Bearer <token>` and `Accept: application/json`.
  The `Accept` matters: without it the CRM answers an expired token with 403, not 401.
- A **401** triggers one re-login (saving the new token) and one retry; a second failure
  raises. No other error is retried.
- Any other non-2xx raises `httpx.HTTPStatusError` (`raise_for_status`).
- OData lists are paged with `$top=100&$skip=N` and stop on the first page shorter
  than 100 rows. The code never relies on an `@odata.count` field.

### `POST {base}/login`

Request body (JSON):

```json
{ "username": "<TASK_API_USERNAME>", "password": "<TASK_API_PASSWORD>", "ignorePermissions": true }
```

Reads: top-level `token`, and `user.id` (the creator of time bookings). If `token` is missing, raises `RuntimeError` naming the keys it got
instead.

### `GET {root}/odata/MachineGroups` → teams

| Param | Value |
|---|---|
| `$select` | `id,custom_id,name` |
| `$orderby` | `custom_id asc` |

There's deliberately no `is_active` filter: a user can still point at an inactive team.
Reads from each item in `value[]`: `id`, `custom_id`, `name`. Upserts `teams` keyed on
`id`. Called by `list_teams()` → `sync_teams()`.

### `GET {root}/odata/Machines` → users

Employees are modelled as "Machines" in the CRM.

| Param | Value |
|---|---|
| `$filter` | `is_active eq true` |
| `$select` | `id,custom_id,name,machine_group_id` |
| `$orderby` | `custom_id asc` |

Reads: `id` (→ `users.crm_machine_id`), `custom_id`, `name`, `machine_group_id`. Upserts `users` keyed on
`source_system_id = custom_id`. New users get role `developer`; existing roles are never
changed. Called by `list_users()` → `sync_users()`.

### `GET {root}/odata/Users` → contact info

| Param | Value |
|---|---|
| `$filter` | `is_active eq true` |
| `$select` | `id,custom_id,name,email,username` |

Reads: `id` (→ `users.crm_user_id`), `custom_id`, `email`, `username`. Matches existing `users` by `custom_id` and
backfills email and username. Never creates users and never changes roles. Called by
`list_user_contacts()` → `sync_user_contacts()`.

### `GET {root}/odata/Users?$expand=userGroup` → team leads

Same entity as above, fetched a second time with groups expanded:

| Param | Value |
|---|---|
| `$filter` | `is_active eq true` |
| `$select` | `custom_id,name,email,username` |
| `$expand` | `userGroup` |

The filtering happens **client-side**: only users whose `userGroup[].custom_id` includes
`UG-00002` ("Team Leads") are kept. `is_supervisor` is deliberately not used, because QA,
HR and other supervisors have it too. Matching users are promoted `developer` →
`team_lead` and set as `teams.leader_user_id` for their own team. Called by
`list_team_leads()` → `sync_team_leads()`.

### `GET {root}/odata/Customers` → clients

| Param | Value |
|---|---|
| `$filter` | `is_active eq true and (((salesStatus/any(a:a/id eq 14)) or (salesStatus/any(a:a/id eq 7)) or (salesStatus/any(a:a/id eq 24)) or (salesStatus/any(a:a/id eq 50)) or (salesStatus/any(a:a/id eq 51))))` |
| `$select` | `custom_id,name` |
| `$orderby` | `custom_id asc` |

Sales status ids 14, 7, 24, 50, 51 are the CRM's Active, Potential and Tester categories
(`CLIENT_SALES_STATUS_IDS`). Without this filter the CRM returns about 8,500 rows, many of
them junk. Reads: `custom_id`, `name`. Upserts `clients`, matching on `source_system_id`
first and then on `name`, so clients created by hand get adopted. Called by
`list_clients()` → `sync_clients()`.

### `GET {base}/planvisu/orders/list` → CRM orders

The source for the request form's Task ID picker. It's the same endpoint the CRM's own
PlanVisu page uses. It sits on the REST root, not under OData.

| Param | Value |
|---|---|
| `status` | `active` (regular sync) or `all` (backfill) |
| `plantId` | `TASK_API_PLANT_ID` (1) |
| `sort_by` | `id` |
| `sort_dir` | `desc` |
| `top` | `40` (`ORDERS_PAGE_SIZE`, matches PlanVisu; note: **no** `$`) |
| `skip` | `0, 40, 80, …` |

Response fields read:

```
@total                                  # total order count, from the first page
value[]
  id, custom_id, name, is_closed, source_type, source_id
  customer { id, name }
  positions[]
    id, pos, quantity, due_date, status, status_plan
    item { id, custom_id, name }
    operations[]
      id, pos, name, status, start, end
      machine { custom_id, name, machineGroup { name } }
```

Paging and completeness (`list_orders()`):

- Stops on a page shorter than 40 rows, or after `@total // 40 + 5` calls (a guard
  against an API that keeps returning the same rows).
- Rows are de-duplicated by `id`, because an order created mid-run shifts later pages.
- The fetch counts as **complete** only if `@total > 0`, every page reported the same
  `@total`, and the number of distinct ids seen ≥ `@total`.
- Under `status=active`, closed rows count toward `@total` but aren't imported.

Effect (`sync_crm_orders()`): upserts each order and its positions. Positions that are
missing from the fetch are marked `is_active = false`, never deleted. Only on a
**complete** fetch are local open orders that are missing from it marked closed.
Everything commits in one transaction at the end, so a failed fetch writes nothing. The
CLI exits **1** when the fetch was incomplete. The backfill writes nothing at all unless
its `status=all` fetch is complete.

### Task / project lookups → `crm_orders.task_custom_id`, `project_custom_id`

After each orders sync (and at Mark Deployed for an order not looked up yet), for every
open order whose `project_checked_at` is empty. Ids go in chunks of 40 as
`id eq 1 or id eq 2 …`; `in` and `$expand` are deliberately not used (unconfirmed on this
OData server).

| Call | `$select` | Read |
|---|---|---|
| `GET {root}/odata/Tasks?$filter=id eq …` (orders whose `source_type` is `App\Models\TaskVisu\Task`; `source_id` = task id) | `id,custom_id,project_id` | task custom id, its project id |
| `GET {root}/odata/ProdOrders?$filter=id eq …` | `id,project_id` | the order's own project (fallback) |
| `GET {root}/odata/Projects?$filter=id eq …` | `id,custom_id` | project custom id, e.g. `P106` |

Project = the task's project, else the order's own. A failed lookup never undoes the
orders sync: the orders stay synced, the CLI prints `Task/project lookup failed: …` and
exits 1, and those orders are looked up again next run.

Example (first chunk):

```
http://crm.test.local/odata/Tasks?%24filter=id+eq+4523+or+id+eq+4530&%24select=id%2Ccustom_id%2Cproject_id&%24top=100&%24skip=0
```

### `POST {base}{TASK_API_TIME_BOOKING_PATH}` → time booking

Path: `/time-visu/registered-times`, the one the CRM's own Time Record page uses. Booking
stays off until `TASK_API_TIME_BOOKING_PATH` is set. Bearer token from `/login`; **10 s**
timeout; any non-2xx counts as failed.

```json
{
  "hours_split": 1.75,
  "user_id_creator": 59,
  "user_id": 123,
  "machine_id": 37,
  "registered_times_type": "EMPLOYEE_MACHINE",
  "project_id": 130,
  "registerable_id": 130,
  "registerable_type": "App\\Models\\TaskVisu\\Project",
  "standard_value_key_activity_type_id": "1",
  "task_id": null,
  "prod_order_pos_operation_id": null,
  "date": "2026-12-23",
  "comment": "Deployment request #1234 (PR-04100, Live) from DevOps"
}
```

- `user_id` / `machine_id`: `users.crm_user_id` / `crm_machine_id` of whoever clicked
  Deployed, filled by `sync-roster`. Missing → the booking fails without calling the CRM.
- `user_id_creator`: the account the tracker logs in with.
- `EMPLOYEE_MACHINE`: one entry that counts as both employee and machine hours, like the CRM's
  own Time Record page saves it. Entries booked before this change (2026-12-24) are `MACHINE`.
- `standard_value_key_activity_type_id`: `CRM_TIME_BOOKING_ACTIVITY_TYPE_ID`; 1 is `RGM`.
- These ids are only valid in the CRM they were synced from.
- No project (DB dump, test.local, orders without one): booked on
  `CRM_TIME_BOOKING_DEFAULT_PROJECT`, default `P009` "CRM - Internal". Its id is read first with
  `GET {root}/odata/Projects?$filter=custom_id eq 'P009'&$select=id,custom_id`.
- Verified on `crm.test.local`, 2026-12-23. The CRM accepts an exact duplicate, and its API does
  not enforce the 12 h daily limits shown on the Time Record page.

One call per distinct project behind the request, each with the full hours (Start →
Deployed, rounded up to 0.25 h). Over `CRM_TIME_BOOKING_MAX_HOURS` (8) nothing is sent
until someone clicks "Book anyway". Each outcome is a `crm_time_bookings` row
(`booked` / `failed` / `over_limit`); failures show "Time not booked" with Retry.

### Defined but not called

These are in `task_source.py` but nothing reaches them at runtime. They're listed so
nobody goes looking for traffic to them:

- **`GET {base}/get-orders`** (`list_deployable_tasks()`, params `halls`, `machineGroups`,
  `active`, `request_from=task_view`, `elapsedTime`, `name=deployment`, `$orderby=id desc`,
  `$count`, paged `$top`/`$skip`). Only `cmd_deployable_tasks()` calls it, and the
  `deployable-tasks` CLI name now runs `sync-orders` instead. It's kept until the
  `deployable_tasks` table is dropped.
- **`_rest_get_all()`**: a `take`/`skip` pager, kept for reference.
- **`get_task()` / `search_tasks()`**: raise `NotImplementedError`, because the CRM has
  no confirmed endpoint for them yet.

---

## Bitbucket Cloud

### Configuration

| Env var | Default | Used for |
|---|---|---|
| `BITBUCKET_API_TOKEN` | — (required; adapter raises `RuntimeError` if unset) | Repository or Workspace Access Token |
| `BITBUCKET_WORKSPACE` | `SCT` | path |
| `BITBUCKET_REPO_SLUG` | `shopfloor-suite` | path |
| `BITBUCKET_RELEASE_PATH` | `frontend-sap/src/assets/release.json` | path |
| `BITBUCKET_BRANCH` | `main` | path and PR filter |

### Transport behaviour

- `httpx.Client`, **10 s** timeout, base URL `https://api.bitbucket.org/2.0`.
- `Authorization: Bearer <BITBUCKET_API_TOKEN>` on every call. There's no login step and
  no 401 retry.
- Any non-2xx raises `httpx.HTTPStatusError`.
- It reads one fixed repo and branch. There's no per-client lookup.

### `GET /repositories/{workspace}/{repo}/src/{branch}/{release_path}`

Returns the raw `release.json` from the tip of `main`. Reads: top-level `release`, the
version string, or `null` if the key is absent.

### `GET /repositories/{workspace}/{repo}/pullrequests`

| Param | Value |
|---|---|
| `state` | `MERGED` |
| `q` | `destination.branch.name="main"` |
| `sort` | `-updated_on` |

Reads: `values[0].id`, the most recently merged PR into `main` regardless of what it
touched. It isn't paged: only the first page is read.

### Effect

`sync_bitbucket_main_status()` upserts the single `bitbucket_main_branch_status` row
(id=1): `version`, `pr_number`, and `last_synced_at`, which is bumped on every run.
`version_changed_at` moves only when a non-null version differs from the stored one.
Marking a Standard Deployment request as deployed snapshots this row; the app never calls
Bitbucket at that moment.

---

## Failure handling at a glance

| Failure | CLI (cron) | Web button |
|---|---|---|
| Missing base URL / token | `RuntimeError` at start, non-zero exit | error shown on `/requests/new?sync_error=…` |
| Timeout, connection error, non-2xx | exception, non-zero exit, nothing committed | same, via `sync_error` |
| CRM token expired mid-run | one re-login and retry, transparent | same |
| Orders fetch incomplete | rows seen are updated, nothing closed, exit 1 | rows updated, nothing closed, no error shown |

Tests stub both adapters with `httpx.MockTransport` (`tests/test_task_source.py`,
`tests/test_bitbucket_source.py`), so the suite never calls either system.
