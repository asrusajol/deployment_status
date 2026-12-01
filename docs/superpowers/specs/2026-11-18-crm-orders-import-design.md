# CRM orders import — design

Status: approach agreed with the user on 2026-11-18 (new tables). Pending final approval
of this document.

## Why

The Task ID picker is fed by `deployable_tasks`, imported from `GET /api/get-orders`
filtered to Team Rajib's "Deployment Test system" / "Deployment Live System" operations.
That no longer fits:

- The CRM's operation names have changed, so filtering or classifying Test/Live by name
  silently drops or mislabels tasks.
- Every team's orders are wanted, not only machine group 13.
- The sync never marks anything finished. All 208 live `deployable_tasks` rows say
  `PLANNED`, yet none of them is still planned in the CRM (checked 2026-11-18: 206 are not
  in any open order, and 2 are `CLOSED` operations inside one).

## Goals

- Import **every open order, from every team**, with **all its positions** (and their
  operations), from `GET https://crm.schertech.com/api/planvisu/orders/list`.
- Page through it 40 at a time until the API's `@total` is reached. The stored open-order
  count must equal what PlanVisu's "Orders(N)" header shows.
- Never import an order with `is_closed: true`.
- When an order we already hold closes, **mark it closed**. Never delete it.
- The Task ID picker lists the **positions** of open orders (`PR-04105 / 10 — module`).

## Non-goals

- Changing the roster sync (users, teams, clients from `/odata/*`).
- Removing or changing `deployable_tasks` in this change; it is dropped in a later release.
- Filtering by team in the import.
- Working out Test/Live from CRM data. The requester picks the Environment.

## Anti-goals (a failure even if it "works")

- **Anything that already works breaking**, for existing requests in particular: their
  lists, history, export, dashboard, checklists, and the edit page of the ones still
  editable.
- Marking orders closed because a fetch was cut short (timeout, 500, short page).
- Breaking the deploy-team permission check (`app/auth.py:107`), which reuses
  `TASK_API_DEPLOYABLE_MACHINE_GROUP_ID`.
- Touching existing live data in the migration. It is add-only.

## The source, as observed (read-only probes, 2026-11-18)

```
GET /api/planvisu/orders/list?status=active&plantId=1&sort_by=id&sort_dir=desc&top=40&skip=0
Authorization: Bearer <token from POST /api/login>
→ { "value": [order, …], "@count": 103, "@total": 103 }
```

- `top`/`skip` (no `$`), under the `/api` root like `/login`. `top` really is honoured:
  `top=10` returned 10 rows and `top=100` returned 99 (all of them). The
  `InHouseTaskSourceProvider` docstring that says only `take` works was written for an
  earlier version of this endpoint. Correct it, and don't reuse `_rest_get_all()`
  (which sends `take`). A full run at 15:xx:
  `skip=0` → 40, `skip=40` → 40, `skip=80` → 23. That's 103 distinct orders and 134
  positions, matching the PlanVisu screen (Orders(103), newest PR-04105).
- `status=active` → only `is_closed: false`. `status=closed` → 1482. `status=all` → 1581.
- Earlier the same day it was 99. Orders PR-04102…04105 were created in between, so the
  total moves during the day and paging has to cope with that.
- Shape of one order:

```
order       id, custom_id ("PR-04100", not unique), name, is_closed,
            customer {id, name} (null on a few), source_type, source_id
 └ positions[]   id, pos ("10"), quantity, due_date, last_operation_end,
                 status, status_plan (133 × PLANNED, 1 × null), item {id, custom_id, name}
    └ operations[]  id, pos ("0020"), name, status, operationStatus, start, end, te, tr,
                    machine {id, custom_id, name, machineGroup {id, custom_id, name}}
```

- 10 orders have more than one position; none has zero.
- Leaving out `top` on the old `/get-orders` returns a 500 SQL error. Always send `top`.

## Approaches considered

**What the picker offers:**
- **Position (chosen).** Closest to today: requests already store `task_id` +
  `module_name`, which is order + module, and PlanVisu's own grid lists `PR-04105 - 10`.
- Operation: about 360 options, mostly Development/QA steps, the same module repeated.
- Order: loses the module, since an order can have several positions.

**How to store it (decided by the user: new tables):**
- **New tables `crm_orders` + `crm_order_positions` (chosen).** No existing data touched;
  the migration is add-only; rolling back is just reverting the code.
- Reuse `deployable_tasks` (rejected): needs 208 rows deleted and 48 request ids cleared,
  its ids (operation ids 1649–4708) overlap position ids, and a rollback would need a
  downgrade plus a backup.
- Raw JSON per order (rejected): searching and validation get awkward.

## Design

### Fetch — `app/services/task_source.py`

New dataclasses `CrmOrderInfo` / `CrmPositionInfo`, and a provider method
`list_open_orders() -> OpenOrdersFetch(orders, total, complete)`:

- `GET /planvisu/orders/list` with `status=active`, `plantId`, `sort_by=id`,
  `sort_dir=desc`, `top=40`, `skip=n`, through the existing `_request()` (login and 401
  retry).
- Read `@total` from the first page. Loop `skip += 40` until the number of **distinct**
  order ids collected reaches `@total`, or a page comes back empty. Add a hard page cap
  (`@total // 40 + 5`) so a misbehaving API can't loop forever.
- Dedupe by order id. Sorted by id desc, a new order created mid-run shifts every page by
  one and repeats a row; an order closing mid-run shifts the other way and can hide one.
- Skip orders with `is_closed: true` (the server already filters; this is a backstop).
- `complete = (distinct count >= @total)` and no exception. An HTTP error raises as it
  does today.
- Settings: `task_api_plant_id: int = 1` (`TASK_API_PLANT_ID`). The timeout goes from 10 s
  to 30 s for this client.
- The existing `list_deployable_tasks()` and `/get-orders` code stays untouched, but
  nothing calls it on a schedule any more.

### Storage — one add-only migration (on top of head `c6f2a9d4e1b7`)

`crm_orders`
- `id` — the CRM order id, PK, `autoincrement=False` (like `Team.id`)
- `custom_id` String(255), indexed, not unique; `name` String(500) nullable
- `customer_crm_id` Integer nullable, `customer_name` String(255) nullable
- `source_type` String(255) nullable, `source_id` Integer nullable
- `is_closed` Boolean, not null, default false; `closed_at` DateTime nullable
- `first_seen_at`, `last_synced_at` DateTime

`crm_order_positions`
- `id` — the CRM position id, PK, `autoincrement=False`
- `order_id` → FK `crm_orders.id`, indexed
- `pos` String(20), `item_crm_id` Integer nullable, `item_custom_id`, `item_name`
  String(255) nullable, `quantity` Integer nullable, `due_date` DateTime nullable,
  `status`, `status_plan` String(50) nullable
- `operations` JSON nullable — each operation's id, pos, name, status, start, end and
  machine (custom_id, name, machine group name). Stored, not shown yet.
- `is_active` Boolean default true — false once the position disappears from an order
  that's still open *(my call)*
- `last_synced_at` DateTime

`deployment_requests.crm_position_ids` — String(500), nullable, comma-joined position ids.
It does the same job for new requests that `deployable_task_ids` did for old ones. The
old column is kept as-is.

The JSON type must work on SQLite too, because tests build the schema with `create_all`.
SQLAlchemy's generic `JSON` does.

### Sync — `app/services/sync.py`, `sync_crm_orders(db, provider)`

- Upsert each fetched order and its positions (operations replaced wholesale as JSON).
- An order we held as closed that shows up open again is reopened (`is_closed=false`,
  `closed_at=null`) *(my call)*.
- Positions of a fetched order that are no longer in it: `is_active=false`.
- **Only when the fetch is `complete`:** every open `crm_orders` row not in this fetch
  gets `is_closed=true`, `closed_at=now`. An incomplete fetch upserts what it got, closes
  nothing, and says so in its result.
- One commit at the end. On an exception: roll back and re-raise, so a half-sync is never
  committed.
- Returns `created`, `updated`, `closed`, `total_reported`, `complete`.

### Triggers

- New CLI command `python -m app.cli sync-orders`. It prints `Synced N open orders
  (x new, y updated, z closed) — API total N, complete: yes/no` and exits non-zero when
  the fetch is incomplete, so cron logs show it.
- **The old command name `deployable-tasks` becomes an alias for `sync-orders`** *(my
  call)*. The live server's existing `*/5` crontab line keeps working, so the deploy does
  not depend on editing cron at the same moment. The README tells admins to switch the
  line to `sync-orders` when convenient.
- The "Sync" button on `/requests/new` (`POST /requests/new/sync-deployable-tasks`, same
  URL kept) calls `sync_crm_orders()`. The notice reads "Synced N open orders from the
  CRM."

### Picker and validation — `dashboard.py`, `request_form.html`, `request_edit.html`

- **Finished positions are hidden** (found in the user's check, 2026-11-18): the CRM leaves a
  finished position's own `status` at `PLANNED` (PR-03457 / 10–60). A position is
  `is_finished` when it has operations and every one is `CLOSED` or `DELETED`; the sync
  stores the flag. Live: hides 28 of 133 open-order positions; a position with no
  operations stays visible.
- Options: every **active, unfinished position of an open order** whose `status` is not one of
  `CLOSED`, `DELETED`, `FINISHED` (a null status counts as open), ordered by due date then
  order number. All 133 positions observed were `PLANNED` and one was null; the exclusion
  list is a safeguard *(my call)*. Label `PR-04105 / 10 — BaseVisu (SCT Technology GmbH)`, with `internal` when
  there's no customer. `data-id` is the position id; `data-client-name` as today.
- Validation (`_validate_standard_request_fields`) now reads positions:
  - at least one pick
  - every **newly added** id exists, is active, belongs to an open order, and isn't
    finished
  - on edit, ids **already stored on the request** only need to exist, even if their
    order has since closed. The edit picker keeps showing them as selected (as
    `combined_by_id` does today for stale tasks). Otherwise a returned request whose
    order closed could never be saved *(my call)*.
  - all picks share one client
  - **removed:** the same-Test/Live rule
- The picker's JavaScript no longer pre-fills Environment and no longer blocks mixing on
  target. Picking a task still pre-fills Client.
- Saved on create and edit: `task_id` = order `custom_id`s joined with ", ";
  `module_name` = `item_name`s joined (format unchanged); `crm_position_ids` = the picks.
  New code never writes `deployable_task_ids`. Existing values stay as they are.
- The form posts one hidden field, `crm_position_ids`, which replaces
  `deployable_task_ids` in the form.

### Old requests — backfilled (decided by the user, 2026-11-18)

Old requests are moved onto the new tables by a one-off command, so every request (old
and new) uses `crm_position_ids` and there is no legacy code path in the picker or
validation.

Verified on 2026-11-18 (read-only): `status=all` returns 1,585 orders and 6,769
operations in 16 calls of 100 (19 s). **All 208 old operation ids, including the 23
distinct ids used by the 48 requests, were found.** #85 (2838) → position 891
(PR-03161, closed); #65 (2846) → position 892 (PR-03162, closed).

`python -m app.cli backfill-crm-orders`:
1. Fetch every order with `status=all` (same paging rule: until `@total`). Build a map
   from operation id to (position, order).
2. Upsert the order behind each `deployable_tasks` row into `crm_orders` /
   `crm_order_positions`, with the CRM's real `is_closed` (almost all closed, so
   `closed_at` = run time).
3. For each request with `deployable_task_ids` and **no** `crm_position_ids` yet, map
   each old id to its position id and write `crm_position_ids`, deduped in the original
   order. Skip a request if any of its ids can't be mapped.
4. Never change `deployable_task_ids`, `task_id`, `module_name` or anything else. Never
   overwrite a `crm_position_ids` that's already set. Safe to run again.
5. Print counts: orders and positions imported, requests updated, requests skipped
   (with ids).
6. It refuses to run (exit non-zero, nothing written) if the `status=all` fetch is
   incomplete.

Why a command and not part of the migration: a migration can't call the CRM. The
migration stays add-only.

After the backfill, editing #65 pre-fills PR-03162 / position 892 from the new tables.
Its order is closed, but already-stored picks are accepted (see Validation).

- Lists, history, the export, the dashboard and checklists read the request's own
  `task_id` / `module_name` text. They are unaffected either way.
- If the backfill is skipped or a request can't be mapped, editing it shows an empty
  picker and the requester picks again. Nothing else changes for that request.
- The regular `sync-orders` never closes or reopens backfilled orders unless they show
  up in the open list. A closed order missing from the open fetch just stays closed.
- `deployable_tasks` is frozen: not written, not read by the app. It stays as a backup
  until the next release.

### Config

- Keep `TASK_API_DEPLOYABLE_MACHINE_GROUP_ID` — `app/auth.py:107` uses it for the deploy
  team. Renaming it is a separate follow-up.
- `TASK_API_DEPLOYABLE_HALL_ID` is no longer used by the import. Keep it until the old
  code is removed.
- New `TASK_API_PLANT_ID=1`, added to `.env.example`.

## Deployment and cron notes

**Local (this machine)**
- No crontab entry runs the task sync here (only `sync-bitbucket-main`). For local
  checking, run it by hand:
  `docker exec deployment_status-app-1 python -m app.cli sync-orders`
  or press Sync on `/requests/new`.
- Migrations: check `upgrade` and `downgrade` on a throwaway database first. Then
  run `alembic upgrade head` against the local `deploy_tracker` only with the user's go-ahead,
  since it's the team's real data (add-only, but still).

**Live server — to do at deploy time**
1. Back up the database (`pg_dump`). The migration is add-only, but this is cheap insurance.
2. Run `alembic upgrade head` **before** restarting the app on the new code (the new
   code needs the tables; the old code ignores them), then restart. It creates
   `crm_orders` and `crm_order_positions` and adds `deployment_requests.crm_position_ids`.
3. Add `TASK_API_PLANT_ID=1` to the server's `.env` (optional: 1 is the default).
4. Run `python -m app.cli sync-orders` once by hand. Check that the open count equals
   PlanVisu's "Orders(N)" and the output says `complete: yes`.
4b. Run `python -m app.cli backfill-crm-orders` once. Expect 48 requests updated and 0
   skipped (as of 2026-11-18). Spot-check by editing #65: PR-03162 / 10 should be
   pre-selected.
5. Cron: the existing line
   `*/5 * * * * … python -m app.cli deployable-tasks >> /var/log/deployable-tasks.log 2>&1`
   keeps working through the alias. Recommended edit, any time after the deploy:
   `*/5 * * * * cd /path/to/Deployment_status && .venv/bin/python -m app.cli sync-orders >> /var/log/sync-orders.log 2>&1`
   Unchanged: `sync-bitbucket-main` (every 5 min) and `sync-roster` (daily).
6. Rollback: revert the code. The new tables and column can stay; the old code ignores
   them. The old cron line then runs the old `deployable-tasks` sync again.

**Later release (not this one)**
- Drop `deployable_tasks` and `deployment_requests.deployable_task_ids` with a forward
  migration, once the backfill has run on live. Remove `list_deployable_tasks()`, the
  backfill command,
  and the alias, and rename `TASK_API_DEPLOYABLE_MACHINE_GROUP_ID`.

## Testing

- Tests first, each seen to fail before the code is written, against a fake provider:
  - paging until `@total`
  - duplicate rows across pages
  - an empty or short final page (incomplete fetch, closes nothing)
  - the page cap
  - `is_closed` rows skipped
  - closing, reopening, and positions disappearing
  - picker contents and label
  - same-client validation; mixed Test/Live picks now allowed
  - `crm_position_ids` saved on create and edit
  - backfill: maps old ids to positions, skips unmappable requests, never overwrites
    an existing `crm_position_ids`, leaves `deployable_task_ids` untouched, is
    idempotent, refuses to write on an incomplete fetch
  - editing a backfilled request pre-fills its (closed-order) position and saves
  - the CLI alias
- Existing tests that assert the old picker behaviour are updated to the new behaviour.
  Tests that cover old requests stay, and must keep passing.
- Full suite: `.venv/bin/python -m pytest -q`. Exactly one Alembic head. Migration
  up/down checked on a throwaway database.
- Browser: new request and edit request in both themes, run side by side on 8011.

## Left to the builder

Exact column lengths, index names, UI wording, CLI output format, and how the fake
provider is structured in tests.
