# Deployment Tracker

Internal tool for tracking developer deployment requests through approval and execution,
so nothing gets deployed without a Task ID and a recorded approval, and every request has
a full timestamp trail (submitted → approved → claimed → completed).

Full design and rationale: [project_plan.md](project_plan.md). Current status: basic
request/approval/deploy web UI and dashboard are up (Phase 1, partial Phase 2) — see
project_plan.md Section 11 for what's next.

## Prerequisites

- Python 3.10+
- Docker (for local Postgres)

## Quick start

```bash
# 1. Create a virtualenv and install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Copy the env template and fill in anything you have (CRM API creds, etc.)
cp .env.example .env

# 3. Start local Postgres (matches the credentials in .env.example)
docker compose up -d db

# 4. Apply migrations
alembic upgrade head

# 5. Run the app
uvicorn app.main:app --reload
```

Check it's alive:

```bash
curl http://127.0.0.1:8000/health      # app is up
curl http://127.0.0.1:8000/health/db   # app can reach Postgres
```

## Using the web UI

With the app running, open **http://127.0.0.1:8000** (or `:8010` under Docker) in a
browser — it redirects to `/dashboard`, or `/login` if you're not signed in. **Every
route requires login** — there's no public/anonymous view of the dashboard.

### Logging in for the first time (bootstrapping the first admin)

Login access is opt-in per user and granted by an admin — but the very first admin has
to come from somewhere, so that one bootstrap step is a CLI command instead:

```bash
source .venv/bin/activate
python -m app.cli sync-users   # if you haven't already — this is who create-admin can promote
python -m app.cli create-admin ahamad --username ahamad
# prompts for a password (or pass --password, e.g. in a non-interactive script)
```

The `identifier` argument is an existing user's `username` or CRM `custom_id` — this
command never creates a new person, only grants admin access + a password to someone
already synced from the CRM. Log in with that username/password; you'll immediately be
forced to `/change-password` before you can do anything else (see below).

### Once logged in

- **`/dashboard`** — current deployment status per client + system (Test/Live): Task ID,
  git branch, commit hash, version, who approved and deployed it, and when it was
  requested/deployed. Always shows the most recently *deployed* (not just requested)
  state per client/system pair — one row per client+system, ever.
- **`/dashboard/history`** — the full audit trail behind the row above: every completed
  deployment, newest first, not deduped to one-per-client+system. Same columns and
  filters as `/dashboard`.
- Both dashboards share a filter bar (Client, System, Task ID substring search) and an
  **Export to Excel** button that downloads the currently-filtered rows as `.xlsx`
  (`app/services/export.py`, via `openpyxl`) — the export always matches whatever's on
  screen, since it's built from the same filtered query, not a separate "export
  everything" path.
- **`/requests/new`** — submit a deployment request:
  - **Task ID** — type-to-search over the **positions of every open CRM order** (all
    teams), shown as `PR-04105 / 10 — BaseVisu (SCT Technology GmbH)` and kept fresh by
    the `sync-orders` sync below — not free text; add one or more. Multiple positions can
    be combined into a single request, but only if they're all for the **same client**
    (rejected client-side and re-checked server-side). There is no Test/Live rule: a CRM
    position doesn't say which system it's for, so the requester picks System. The
    combined Task IDs and modules are stored as comma-joined strings on the request
    (e.g. `"PR-03045, PR-03046"`). Adding the first task auto-fills Client (still
    editable); System is never pre-filled.
  - Client (dropdown of existing `clients`, or type a new name inline), System, git
    branch, commit hash, and version are all required. Changes description is optional.
  - **Requested by** is the logged-in user — not a field you fill in.
- **`/requests`** — the queue. Each request moves through:

  `Pending Team Lead Approval` → `Pending Deployment` → `Deployed` (or `Rejected` off the first step)

  - **Approve/Reject** — only an `admin`, or a `team_lead` who belongs to the same team
    as the *requester* (matched by `machine_group_id`) — not just any team lead anywhere
    in the CRM roster, and not necessarily the deploy team either. Each team's own lead
    signs off on their own team's requests. Enforced server-side
    (`can_approve_deployment_request()` in `app/auth.py`) — a direct POST from anyone
    else gets a 403, not just a hidden button. Writes an `Approval` row attributed to
    whoever's actually logged in.
  - **Mark Deployed** — only an `admin`, or a member of the deploy team (`machine_group_id`
    matches `TASK_API_DEPLOYABLE_MACHINE_GROUP_ID`, i.e. MG-00013 / "Team Rajib" today;
    any role — membership is what matters, not being a team lead), can deploy
    (`require_deploy_team_member()`). Writes a `DeploymentExecution` row attributed to
    the logged-in user, and is what makes the deployment show up on `/dashboard`.
  - These are two different axes, deliberately kept independent: approval follows the
    *requester's* own team lead (whoever that is, per request), while deploying is
    always gated on membership in the one fixed deploy team regardless of who requested
    it. Only the deploy check reuses `TASK_API_DEPLOYABLE_MACHINE_GROUP_ID`; approval
    doesn't reference that setting at all.
  - The page reloads live — a WebSocket connection to `/ws/requests` (`app/ws.py`) gets a
    tiny "changed" ping the instant any request is created/approved/rejected/started/
    deployed/deleted, and the page just reloads on receipt, rather than blindly polling
    on a timer. Falls back to a 2-minute reload if the socket never connects at all
    (e.g. a proxy that doesn't forward WebSocket upgrades — see the nginx config's
    `location /ws/` block) or drops and can't reconnect. This only broadcasts to clients
    connected to the same worker process — fine for the single-process deployment this
    repo runs today, but see
    [`docs/websocket-scaling.md`](docs/websocket-scaling.md) before ever running this
    with multiple workers or replicas. Once you click **Enable Desktop
    Notifications**, the same ping also pops an OS-level notification (plus an audible
    beep either way) for
    events relevant to *you*: a new request lands that you personally can approve, or a
    request becomes ready to deploy and you're on the deploy team — either because an
    existing one flipped from Pending Approval to Pending Deployment, or because it's a
    **Database Dump & Restore** / **Test.local Deployment** request, which skip the
    approval stage entirely and land straight in Pending Deployment (so the
    pending-approval-to-approved transition never happens for them — the deploy team
    would otherwise never hear about a brand new one). This works via the browser's own
    Notification API — it fires as long as this tab is open somewhere, even
    minimized/backgrounded, but **not** after the tab or browser is fully closed (that
    needs real Web Push: a service worker, VAPID keys, and server-stored subscriptions,
    none of which exist here — and Web Push itself requires HTTPS, which this deployment
    deliberately doesn't have; see "Production deployment" below). Permission has to be
    granted once per browser via that button —
    browsers ignore permission requests that aren't tied to a click.
- **`/admin/users`** (admin only) — grant or reset a user's login access (sets/rehashes
  their password, forces `must_change_password` on next login), and change a user's role.
  This is also the only way `devops`/`admin` roles get assigned today — CRM sync only
  ever promotes `developer` → `team_lead` (see `sync_team_leads()` below), so before this
  page existed those two roles were permanently unreachable.
- **`/change-password`** — available any time from the nav, not just when forced.

This is a simplified one-step "mark deployed" flow rather than the full
claim → start → complete `DeploymentExecution` lifecycle described in project_plan.md
Section 5 — deliberately, to match what was actually asked for. Extending it to a real
claim/start/complete flow (so a request can be *in progress* between approval and
deployment, not just pending) is natural future work, not yet built.

Login itself is intentionally minimal for an internal tool: a signed session cookie
(Starlette's `SessionMiddleware`, keyed by `SESSION_SECRET_KEY` in `.env` — **must** be
overridden with a long random value outside local dev), bcrypt-hashed passwords, no
OAuth/SSO, no "remember me," no password-complexity rules beyond a length minimum.

## Running the whole stack in Docker

```bash
docker compose up -d --build
curl http://127.0.0.1:8010/health
curl http://127.0.0.1:8010/health/db
```

The `app` service uses `network_mode: host` — this is required so the container can
resolve `crm.test.local` (and anything else on the CRM's private network) through
whatever DNS server the host machine uses, instead of Docker's own isolated DNS.
Two consequences of that:

- No port remapping — the app binds directly to a host port (`8010` by default,
  override with `APP_PORT=1234 docker compose up`). Pick a free one if 8010 is taken.
- The app reaches Postgres via `localhost:5432`, not the `db` service name — host
  networking means it's no longer on the compose bridge network with `db`.

## Production deployment

This is the same `docker compose up -d --build` setup as local Docker above — there's no
separate prod-only compose file — but a few things need real values instead of the local
dev defaults before it's actually safe to expose to real users.

### 1. Get the code onto the server

```bash
git clone <this repo's URL> /opt/deployment-tracker
cd /opt/deployment-tracker
# Pin to a specific tag/commit rather than tracking a branch, so a deploy is a deliberate
# `git pull` + redeploy, not whatever happened to be on the branch tip:
git checkout v1.0.0
```

### 2. Configure `.env` with real secrets

```bash
cp .env.example .env
```

Then edit `.env` and set, at minimum:

- **`POSTGRES_PASSWORD`** — a real password, not `changeme`. This is the single source
  of truth for both the `db` service's own credentials and the `app` service's
  `DATABASE_URL` (see `docker-compose.yml`) — set it once here, nowhere else.
- **`SESSION_SECRET_KEY`** — signs the login session cookie; anyone who knows this value
  can forge a session. Generate one with:
  ```bash
  python3 -c "import secrets; print(secrets.token_hex(32))"
  ```
  There is no safe default for this in production — the value baked into `app/config.py`
  is deliberately obvious (`dev-only-insecure-secret-change-me`) so it's never mistaken
  for a real one.
- **`TASK_API_BASE_URL`**, **`TASK_API_USERNAME`**, **`TASK_API_PASSWORD`** — point these
  at the real CRM, not `crm.test.local` (the test/staging system). No code change is
  needed for this — it's the only thing that differs between environments.
- **`TASK_API_DEPLOYABLE_HALL_ID`** / **`TASK_API_DEPLOYABLE_MACHINE_GROUP_ID`** — only if
  this deployment is for a different team than the defaults (hall 5 / MG-00013).
- **`POSTGRES_PORT`** — only if 5432 is already taken on this host (common on a shared DB
  server). Change *only* this value, not the `db` service's `ports:` line directly — the
  app's `DATABASE_URL` is built from the same variable (`docker-compose.yml`), so the two
  can't drift apart. (This exact mismatch — `db` published to a non-default port while
  the app was still hardcoded to connect to 5432 — has actually happened and looks like a
  connection-refused crash loop on the `app` container with `db` itself perfectly healthy;
  if you see that, check `docker compose config` and confirm `DATABASE_URL`'s port matches
  what `db` actually publishes.)

`.env` is gitignored and — as of this cleanup — also excluded from the Docker build
context (`.dockerignore`), so it's never baked into an image layer; `docker-compose.yml`
passes it into the running container at deploy time instead (`env_file: .env`). Treat it
like any other production secret: readable only by whoever operates this server, never
committed, never pasted into a ticket/chat.

### 3. Put a reverse proxy in front of it — with TLS

The app itself only speaks plain HTTP on `APP_PORT` (`8010` by default). A reverse proxy
in front gives a stable hostname instead of `host:8010`, request logging, and a place to
stop exposing `${APP_PORT}` itself beyond `localhost`.

TLS specifically (not just "nice to have" here) is required for the desktop-notification
feature on `/requests` to work at all — browsers block the Notification permission
prompt entirely on insecure origins, and being internal-only network doesn't exempt an
origin from that; browsers only check `http:` vs `https:`. If this deployment has no
existing cert infrastructure (no internal CA), a self-signed cert is the pragmatic
choice — it's manually trusted once per browser (a "your connection isn't private"
click-through) rather than automatically, but that's a one-time step, not per visit.

A full nginx example, including the self-signed-cert generation command and the
HTTP→HTTPS redirect, is at
[`deploy/nginx/deployment.test.local.conf`](deploy/nginx/deployment.test.local.conf) —
copy it to `/etc/nginx/sites-available/`, adjust `server_name`, cert paths, and the
upstream port, symlink it into `sites-enabled/`, and reload nginx. Once it's live, set
`SESSION_COOKIE_HTTPS_ONLY=true` in `.env` (`app/config.py`) so the login session cookie
gets marked `Secure` to match — it defaults to `false` so local dev and any
not-yet-TLS deployment keep working unchanged.

Equivalent minimal Caddy config (Caddy auto-provisions/renews certs itself — no manual
self-signed-cert step, but still needs its own internal-CA setup for a network with no
public DNS, which is out of scope here):

```
deployment.test.local {
  reverse_proxy 127.0.0.1:8010
}
```

### 4. Bring it up and bootstrap the first admin

```bash
docker compose up -d --build
curl http://127.0.0.1:8010/health      # app is up
curl http://127.0.0.1:8010/health/db   # app can reach Postgres

# One-time, from the host (or `docker compose exec app sh` then run without the prefix):
docker compose exec app python -m app.cli sync-users
docker compose exec app python -m app.cli sync-teams
docker compose exec app python -m app.cli create-admin <username> --username <username>
```

See "Logging in for the first time" above for what `create-admin` actually does.

### 5. Keep `crm_orders` current

The `sync-orders` sync (see "Importing open CRM orders" below) has to run on a schedule
for Task ID search to stay useful — the web app's "Sync Tasks Now" button only triggers
it on demand. Add the cron job from that section on the host (or in a sidecar
container), pointed at this same `.env`.

### 6. Keep the roster (users/teams/clients) current

Unlike `sync-orders`/`sync-bitbucket-main` above, roster data (employees, teams,
customers) doesn't need 5-minute freshness — the CRM's customer/team/employee lists
barely change intraday. Run `sync-roster` (chains `sync-teams` -> `sync-users` ->
`sync-clients` — see "Importing data from the CRM API" below) once a day instead, e.g.
before the workday starts:

```cron
0 6 * * * cd /path/to/Deployment_status && .venv/bin/python -m app.cli sync-roster >> /var/log/roster-sync.log 2>&1
```

One cron line covers all three roster syncs — don't add separate `sync-users`/
`sync-teams`/`sync-clients` cron entries alongside it, that just triples the CRM calls
for no freshness benefit.

### 7. Updating to a new release

```bash
cd /opt/deployment-tracker
git fetch --tags
git checkout v1.1.0            # or whatever the next tag is
docker compose up -d --build   # rebuilds the image; alembic upgrade head runs automatically
                                # on container start (see docker-compose.yml's command)
```

Migrations run automatically on every app container start — there's no separate manual
migration step, but it does mean a bad migration blocks startup rather than deploying
half-migrated; check `docker compose logs app` if the container doesn't come up after an
update.

### 8. Backups

Data lives in the `db_data` named volume. A simple logical backup (substitute your own
`POSTGRES_USER`/`POSTGRES_DB` from `.env` if you changed them from the defaults):

```bash
docker compose exec -T db pg_dump -U deploy_tracker deploy_tracker > "backup-$(date +%F).sql"
```

Restore into a fresh volume with `psql -U deploy_tracker -d deploy_tracker < backup-*.sql`
after `docker compose up -d db` on an empty `db_data` volume. Automate the backup command
above on a cron schedule and ship the output somewhere off this host — a lost volume with
no off-host copy is a full data loss, including every request/approval/deployment history
record.

### 9. Logs and monitoring

```bash
docker compose logs -f app   # follow the app's stdout/stderr
docker compose logs -f db    # Postgres logs
docker compose ps            # container status — restart: unless-stopped means a crashed
                              # container comes back on its own; ps shows if it's stuck restarting
```

There's no external log shipping or alerting wired up yet (project_plan.md Section 11,
Phase 4) — for now, monitoring this deployment means periodically checking `/health` and
`/health/db`, and `docker compose ps` for a container stuck in a restart loop.

## Running tests

```bash
source .venv/bin/activate
python -m pytest -q
```

Tests run against an isolated in-memory SQLite database (see `tests/conftest.py`) —
independent of whatever `DATABASE_URL` is set to, so they don't need Postgres running.

## Importing data from the CRM API

```bash
source .venv/bin/activate
python -m app.cli sync-users      # pulls employees (Machines), then matches+promotes team leads
python -m app.cli sync-teams      # pulls teams (MachineGroups) into the local Team table
python -m app.cli sync-clients    # pulls Active/Potential/Tester customers (/odata/Customers) into Client
python -m app.cli sync-roster     # runs all three of the above in one go (teams -> users -> clients)
python -m app.cli users-by-team   # prints every local user grouped by their team
```

`sync-roster` is the single entry point meant for a schedule (see "Keeping the roster
current" below) — it exists so the crontab only needs **one** new line for all three
roster syncs, instead of one line each. The three commands above still work standalone
for a one-off/manual run.

Safe to re-run any time — all syncs upsert by the CRM's own id, so re-running never
creates duplicates, and a manually-assigned role (`devops`/`admin`) or email you've set
locally is never overwritten by a later sync. `sync-clients` additionally falls back to
matching an existing client by name if it has no `source_system_id` yet (e.g. one
hand-created via the request form's "+ Add new client" before this sync ever ran) — that
row is adopted rather than duplicated, since `Client.name` is unique.

`sync-clients` deliberately does **not** pull the CRM's full customer list — it's scoped
server-side to customers whose `salesStatus` is Active, Potential, or Tester
(`CLIENT_SALES_STATUS_IDS` in `task_source.py`), confirmed by the user. This matters:
the unfiltered `/odata/Customers` list has 8,478 rows, 41 of which collide on `name`
across different CRM ids (duplicate/import junk — e.g. `"Linkedin Customer 103"`
entries) — that would violate `Client.name`'s uniqueness. The filtered set (44 rows as
of writing) has no collisions.

`sync-users` does two things in one run: pulls the Machines roster, then cross-references
the CRM's `/odata/Users` feed — expanded with `userGroup` — by `custom_id` and promotes
any matched `developer` to `team_lead`, backfilling `email`/`username` at the same time
(neither is in the Machines feed). Team Lead status comes from membership in the CRM's
"Team Leads" userGroup (`custom_id` `UG-00002`), not `is_supervisor` — that flag is also
set for QA, HR, Ticketing, and Development Management supervisors who aren't team leads
(confirmed by inspecting live data). It only ever promotes, never demotes — leaving the
"Team Leads" group in the CRM doesn't downgrade anyone here. A team lead with no matching
Machines record (non-factory staff — admins, sales, etc.) is skipped rather than creating
a new user from that feed alone.

Each promoted team lead is also recorded as their own team's leader: `Team.leader_user_id`
is set by resolving the lead's own `machine_group_id` (already synced onto their `User`
row from the same Machines record) to a local `Team`. Run `sync-teams` before `sync-users`
if you want this populated on a fresh database — a lead whose team hasn't been synced yet
is skipped rather than left half-wired, same as the "no matching Machines record" case
above.

## Importing open CRM orders

```bash
source .venv/bin/activate
python -m app.cli sync-orders
```

Pages `GET /api/planvisu/orders/list?status=active&plantId=…` 40 at a time (the same
call the CRM's own PlanVisu "Orders" grid makes) until it has seen the API's `@total`,
and upserts every open order — **every team's** — with all its positions (and their
operations, as JSON) into `crm_orders` / `crm_order_positions`. Orders we hold that are
no longer in the CRM's open list are **marked closed, never deleted** — but only when
the fetch was complete; a run cut short by a timeout or error updates what it saw and
closes nothing. It prints e.g.

```
Synced 103 open orders (4 new, 99 updated, 0 closed) — API total 103, complete: yes
```

and exits 1 when `complete: no`. The open count should match PlanVisu's "Orders(N)".

This is meant to be **run frequently** (every 5 minutes). Schedule it with cron:

```cron
*/5 * * * * cd /path/to/Deployment_status && .venv/bin/python -m app.cli sync-orders >> /var/log/sync-orders.log 2>&1
```

`deployable-tasks` is kept as a **deprecated alias** of `sync-orders`, so an existing
`*/5 … deployable-tasks` crontab line keeps working; switch it to `sync-orders` when
convenient. The old `deployable_tasks` table is no longer written or read by the app and
is dropped in a later release.

### Deploying the orders import (one time, per server)

1. Back up the database (`pg_dump`). The migration only adds tables and a column, but
   this is cheap insurance.
2. Check the live schema is on `c6f2a9d4e1b7` (`alembic current`). Then run `alembic
   upgrade head` **before** restarting the app (revision `d7a3f1c9e2b4`: creates
   `crm_orders`, `crm_order_positions`, adds `deployment_requests.crm_position_ids`). The
   old code ignores the new tables, but the new code needs them — restarting first gives
   500s on `/requests/new` until the migration runs. Then restart the app.
3. Optional: add `TASK_API_PLANT_ID=1` to `.env` (1 is the default).
4. Straight after the restart, run `python -m app.cli sync-orders` once (until it runs,
   the Task ID picker is empty). Check the open count equals PlanVisu's
   "Orders(N)" and the output says `complete: yes`.
5. Run `python -m app.cli backfill-crm-orders` once. It maps requests made before this
   change onto their CRM positions (fills only the new `crm_position_ids` column; nothing
   else on a request changes) and prints `Backfill: N orders imported, M requests
   updated, skipped: …`. Safe to re-run. Spot-check by editing a still-editable old
   request: its Task ID should already be selected.
6. Cron: the existing `deployable-tasks` line keeps working (alias). Switch it to the
   `sync-orders` line above any time. `sync-bitbucket-main` and `sync-roster` are
   unchanged.
7. Rollback: revert the code. The new tables and column can stay; the old code ignores
   them, and the old cron line then runs the old `/get-orders` sync again.

### Deploying CRM time booking (one time, per server)

Books each deployment's time in the CRM's TimeVisu when it is marked Deployed
(`docs/superpowers/specs/2026-12-13-crm-time-booking-design.md`).

1. Check the live schema is on `d7a3f1c9e2b4` (`alembic current`), then run `alembic
   upgrade head` **before** restarting (it ends at `e4a9c7b2d810`: new nullable columns on
   `crm_orders` and `users`, new tables `crm_time_bookings` and `crm_api_session`).
   Restarting first gives 500s and crashes the syncs until the migration runs. Then restart.
2. Run `python -m app.cli sync-roster` once. It stores each person's CRM user id and machine
   id; until then their bookings fail with "run the roster sync, then Retry".
3. From the next `sync-orders` run, each new order's task and project are looked up
   (`/odata/Tasks`, `/odata/ProdOrders`, `/odata/Projects`). If those calls fail, the
   orders still sync, but the run prints `Task/project lookup failed: …` and exits 1 —
   watch the first few runs' log.
4. Booking stays **off** until `.env` has
   `TASK_API_TIME_BOOKING_PATH=/time-visu/registered-times`. Optional:
   `CRM_TIME_BOOKING_ACTIVITY_TYPE_ID` (default `1`, the CRM's `RGM`),
   `CRM_TIME_BOOKING_DEFAULT_PROJECT` (default `P009`, "CRM - Internal", for requests without
   any project), `CRM_TIME_BOOKING_MAX_HOURS` (default 8) and `CRM_TIME_BOOKING_TIMEZONE`
   (default `Asia/Dhaka`). Then restart.
5. Rollback: revert the code. The new columns and tables can stay; the old code ignores
   them.

**Never point a database filled from one CRM at another.** `crm.test.local` is filled from a
dump of production, so older ids match, but anything created since the dump can differ. An
order's project is not looked up again once found, so time could be booked on the wrong
person or project. Give production its own database, filled from the production CRM.

The CRM login token is kept in `crm_api_session` in plain text and works for up to 12 hours,
so treat database dumps as sensitive.

### Deploying Support (one time, per server)

Support requests to the deploy team, with time counted per person and booked in the CRM
(`docs/superpowers/specs/2026-12-23-troubleshooting-time-design.md`). It uses the time booking
settings above; there are no new ones.

1. Back up the database.
2. Build the new image, then run `alembic upgrade head` with it **before** restarting (it adds
   four `troubleshooting_*` tables, ending at `f4a1d9c3b7e6`). Then restart.
3. Rollback: with the new image, run `alembic downgrade e4a9c7b2d810`, **then** start the old
   one, which doesn't know the new revision. This deletes the support records here,
   but not the entries already in the CRM.

## Syncing shopfloor-suite's main-branch release status

```bash
source .venv/bin/activate
python -m app.cli sync-bitbucket-main
```

Pulls `shopfloor-suite`'s `main` branch `release.json` (release version) and its latest
merged PR from the Bitbucket Cloud API, upserting them into a single cached row. The
Release Tracker tab reads this cached row (not live from Bitbucket) when a Standard
Deployment request is marked deployed.

This is also meant to be **run frequently** (e.g. every 5 minutes) so the cache stays
current. Schedule it with cron, alongside the `sync-orders` entry above:

```cron
*/5 * * * * cd /path/to/Deployment_status && .venv/bin/python -m app.cli sync-bitbucket-main >> /var/log/bitbucket-main-sync.log 2>&1
```

## Project layout

```
app/
  main.py        FastAPI app + health endpoints; wires up SessionMiddleware, static
                 files, and all three routers; translates NotAuthenticatedError into a
                 redirect to /login or /change-password
  auth.py        Password hashing (bcrypt, not passlib — see requirements.txt) and the
                 require_login/require_admin/require_approver dependencies every
                 protected route uses
  cli.py         Operational commands: sync-users, sync-teams, sync-clients, sync-roster, users-by-team,
                 sync-orders (alias: deployable-tasks), backfill-crm-orders, create-admin
                 (bootstraps the first admin)
  config.py      Settings, loaded from .env
  database.py    SQLAlchemy engine/session setup
  models/        SQLAlchemy models (User, Team, Client, CrmOrder/CrmOrderPosition, DeployableTask
                 (legacy, frozen), DeploymentRequest,
                 Approval, DeploymentExecution, AuditLog — see project_plan.md Section 5)
  services/
    task_source.py   Adapter to the in-house CRM API (login, OData pagination,
                      take/skip pagination, list_users(), list_teams(), list_team_leads(),
                      list_orders() for /planvisu/orders/list — Section 6)
    sync.py           Upserts CRM data into local tables, incl. supervisor -> team_lead
                      promotion, sync_crm_orders() and the one-off backfill_crm_orders()
    reports.py        Read-only queries, e.g. users_by_team()
    dashboard.py      current_deployment_status() — the query behind /dashboard
  routers/
    auth.py      Login, logout, change-password
    admin.py     Admin-only: grant/reset a user's login access, change roles
    dashboard.py The rest of the web UI: dashboard, request form, approve/reject/deploy
  templates/       Jinja2 templates rendered by the routers above (server-rendered,
                   no separate frontend build)
  static/          style.css — plain CSS, no framework
  schemas/       Pydantic request/response models (empty — no JSON API yet, the web UI
                 uses HTML forms directly)
alembic/         Migrations
tests/           pytest suite
docker-compose.yml  Postgres + app container, local dev and production alike (see
                    "Production deployment" above)
.dockerignore    Keeps .env/.git/.venv/tests out of the built image — see "Production
                 deployment" above for why this matters
.env.example     Template for .env (gitignored) — real secrets never committed
.claude/skills/deployment-request-intake/  Claude Code skill for parsing raw
  deployment-request text into structured fields until the app's intake exists
```

## Working with the in-house CRM API

- Base URL, auth (`/login` → bearer token), and endpoints go in `.env` — never commit
  real credentials; `.env` is gitignored, `.env.example` is the template.
- Employees are modeled as `Machine` entities, and teams as `MachineGroup` entities, in
  the CRM's OData API — `list_users()`/`list_teams()` query `/odata/Machines` and
  `/odata/MachineGroups`, not `/Users`/`/Teams`. See `task_source.py` for why.
- There's also a *separate* `/odata/Users` entity (same people, different entity, matched
  by `custom_id`) — that one carries `email`/`username` and a nested `userGroup` array
  (via `$expand=userGroup`), which `list_team_leads()` filters client-side for membership
  in the "Team Leads" group (`custom_id` `UG-00002`) to identify team leads. Machines has
  neither field. `is_supervisor` was tried first but rejected — it's also set for QA, HR,
  Ticketing, and Development Management supervisors, not just team leads.
- Two separate path roots on the same host: auth/REST lives under `{base_url}` (e.g.
  `/api/login`), but OData endpoints live at the domain root, one level up
  (`/odata/...`, not `/api/odata/...`).
- A third pagination style: `/planvisu/orders/list` (used by `list_orders()`) is plain
  REST under `{base_url}` (like `/login`) with `top`/`skip` (no `$`) and the total in
  `@total`. An earlier version of it only honoured `take`/`skip`; re-checked 2026-11-18,
  `top` works and is what PlanVisu itself sends (40 per page).
- A fourth pagination style: `/get-orders` (used by `list_deployable_tasks()`) is under
  `{base_url}` like `/login`, but takes OData-style `$top`/`$skip` params like the
  domain-root endpoints do — see `_rest_odata_get_all()` in `task_source.py`.
- `User.machine_group_id` is deliberately **not** a DB-level foreign key to `Team.id` —
  it's the CRM's raw id, and the CRM's own referential integrity (renamed/deactivated/
  deleted teams) is outside our control. `User.team` resolves it at the ORM level
  instead, so a dangling id just means `user.team is None`, never a broken sync.
  `Team.leader_user_id` is the opposite case: it references `users.id`, a locally-owned,
  app-generated primary key, so it *does* get a real DB-level foreign key.
- Still needed before Phase 3 is complete: the single-order task-lookup endpoint
  (`get_task()`/`search_tasks()`, project_plan.md, Section 12). The client-list endpoint
  (`list_clients()`/`sync-clients`, `/odata/Customers`) is done.

## Status / what's implemented so far

- [x] Project skeleton, models, Alembic migrations (Phase 0)
- [x] Postgres wired up for local dev and matching production, incl. Docker host networking
      so the app can resolve the CRM's private DNS (`crm.test.local`)
- [x] CRM API auth (login → bearer token, auto re-auth on 401)
- [x] `list_users()` / `sync-users` via `/odata/Machines`
- [x] `list_teams()` / `sync-teams` via `/odata/MachineGroups`, plus `users-by-team` report
- [x] `list_team_leads()` via `/odata/Users` (`userGroup` membership in "Team Leads",
      `custom_id` `UG-00002`) — auto-promotes matched developers to `team_lead`,
      backfills email/username, and sets `Team.leader_user_id` for each lead's own team
- [x] `list_user_contacts()` via `/odata/Users` (unfiltered) — backfills email/username
      for every user, not just supervisors
- [x] `list_clients()` / `sync-clients` via `/odata/Customers`
- [x] `list_orders()` / `sync-orders` via `/planvisu/orders/list` — every open order (all
      teams) with its positions; closes orders missing from a complete fetch. Replaced
      `list_deployable_tasks()` / `/get-orders` (kept, unused, until the table is dropped)
- [ ] `get_task()` (single-order lookup) — waiting on endpoint details
- [x] Request form, approval queue (Phase 1) — server-rendered web UI, no separate
      frontend build; see "Using the web UI" above
- [x] Live deployment-status dashboard per client/system (branch, commit, who/when),
      plus a full filterable `/dashboard/history` audit trail and an Excel (`.xlsx`)
      export of either view's current filter
- [x] Task ID sourced from CRM order positions (type-to-search, constrained to a real
      open position both client- and server-side — not free text), with support for
      combining multiple same-client positions into one request — see "Using the web UI"
- [x] Login (session cookie, bcrypt password hashes), forced password change on first
      login, self-service change-password, admin-only user management (`/admin/users`)
      to grant/reset access and assign roles, `create-admin` CLI to bootstrap the first
      admin. Approvals and deploys are now attributed to the logged-in user automatically
      — no more picking a name from a dropdown.
- [x] Approve/Reject is scoped to the requester's own team lead
      (`can_approve_deployment_request()`), and Mark Deployed to deploy-team membership
      (`require_deploy_team_member()`) — both in `app/auth.py`, not just any team
      lead/user anywhere in the CRM roster
- [ ] Full claim → start → complete execution tracking (Phase 2) — currently a single
      "mark deployed" step instead of separate claim/start/complete states
- [ ] Daily User/Team/Client sync job (currently on-demand via CLI), notifications, SLA
      dashboard (Phase 3–4)
