# CRM Registered-Times Switch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Book deployment time through the CRM's `POST /time-visu/registered-times`, based on the user's sample request, instead of `/time-visu/external/registered-times`.

**Architecture:** One saved CRM login token is shared through the database by the web app and the cron jobs, which may not share a filesystem. The booking flow on this branch (Mark Deployed, 8 h hold, Retry, one row per project) stays as it is. The roster sync starts storing each person's numeric CRM user id and machine id; the booking service builds the new body from those and the already imported project id; the CRM client adds the creator id from its own login.

**Tech Stack:** FastAPI, SQLAlchemy 2 (`Mapped`), Alembic, httpx (`MockTransport` in tests), pytest on SQLite.

**Spec:** `docs/superpowers/specs/2026-12-13-crm-time-booking-design.md`, starting with "Revision 2026-12-23".

## Global Constraints

- Work on `feature/crm-time-booking`, never on `master`.
- Write each test first and watch it fail. The **whole** suite (`.venv/bin/python -m pytest -q`) passes before every commit.
- Exactly one Alembic head. Do not edit revision `f3b8c2d9a1e7`: it is already pushed.
- Never run migrations or test writes against `deploy_tracker`; use a throwaway database.
- Tests never call the real CRM. Never put a bearer token in code, tests or docs.
- A CRM problem never stops a deployment from completing.
- Fixed values: `registerable_type` = `App\Models\TaskVisu\Project`, `registered_times_type` = `MACHINE` (this CRM defines employees as machines), activity type default = `"1"` (a string), path = `/time-visu/registered-times`.

## Review Focus

1. **Someone deploys before the roster sync has stored their ids.** Expected: failed booking that names the fix, nothing sent, Retry works after the sync. Pinned in Task 3 (`test_a_user_without_crm_ids_fails_without_calling_the_crm`).
2. **The CRM login response has no user id.** Expected: failed booking, never a null creator. Pinned in Task 3 (`test_book_time_refuses_to_send_without_a_creator_id`).
3. **The CRM rejects the data.** Laravel can answer a validation error with a redirect unless the request accepts JSON, which would hide the reason. Expected: the CRM's own message on the row. Pinned in Task 2 (`Accept` assertion).
4. **A server's `.env` still has the old path.** Expected: a visible failed booking, not a lost one. The existing non-2xx test covers it; Task 4 updates the path.
5. **The CRM recreates a person's machine with a new id.** Expected: the next roster sync replaces the stored id. Pinned in Task 1 (`test_sync_users_stores_and_refreshes_the_crm_machine_id`).
6. **The saved login token has expired.** The CRM answers 403 to an expired token unless the request accepts JSON, and only 401 triggers a new login. Expected: one new login, and the same call succeeds. Pinned in Task 2 (`test_an_expired_saved_token_is_replaced_by_one_new_login`).
7. **`TASK_API_BASE_URL` changes from the test to the production CRM.** Expected: the test token is never sent to production. Pinned in Task 2 (`test_a_saved_token_for_another_crm_or_account_is_ignored`).

## Before starting

- [x] Environment on this Mac (2026-12-23): `.venv` rebuilt with Python 3.12 through `uv`; PostgreSQL 16 from Homebrew on port 5432 with the role `deploy_tracker`. There is no Docker here, so replace the `docker exec … psql` commands in CLAUDE.md with `/opt/homebrew/opt/postgresql@16/bin/psql -h localhost -d postgres`.
- [x] Baseline on the untouched branch: 709 tests pass, one Alembic head, and the newest migration runs up, down and up again.
- [x] Id mapping, booking type, activity, decimals and comment checked in the CRM on 2026-12-23. The results are in the spec under "Checked in the CRM".
- [x] The tracker's own login works on `crm.test.local`, and `/odata/Machines` and `/odata/Users` return `id` (checked 2026-12-23).

---

### Task 1: Store each person's CRM user id and machine id

**Files:**
- Modify: `app/models/user.py`, `app/services/task_source.py` (`UserInfo`, `UserContactInfo`, `list_users`, `list_user_contacts`), `app/services/sync.py` (`sync_users`, `sync_user_contacts`)
- Create: `alembic/versions/b7d4e1f0a2c5_add_users_crm_ids.py`
- Test: `tests/test_task_source.py`, `tests/test_sync.py`

**Interfaces:**
- Produces: `User.crm_user_id: int | None`, `User.crm_machine_id: int | None`, `UserInfo.crm_machine_id: int | None = None`, `UserContactInfo.crm_user_id: int | None = None`

- [ ] **Step 1: Write the failing tests**

In `tests/test_task_source.py`, extend the two existing tests:
- `test_list_users_filters_active_and_maps_machine_fields`: `$select` is `"id,custom_id,name,machine_group_id"`; the rows carry `"id": 37` and `"id": 38`; the expected `UserInfo`s have `crm_machine_id=37` and `38`.
- `test_list_user_contacts_covers_everyone_active_with_no_supervisor_filter`: `$select` is `"id,custom_id,name,email,username"`; the row carries `"id": 123`; the expected `UserContactInfo` has `crm_user_id=123`.

In `tests/test_sync.py`, add:

```python
def test_sync_users_stores_and_refreshes_the_crm_machine_id(db_session):
    for machine_id in (37, 41):
        sync_users(db_session, FakeProvider([UserInfo(source_system_id="101088", name="A", crm_machine_id=machine_id)]))
        assert db_session.query(User).one().crm_machine_id == machine_id


def test_sync_user_contacts_stores_the_crm_user_id_without_counting_it_as_backfilled(db_session):
    sync_users(db_session, FakeProvider([UserInfo(source_system_id="101088", name="A")]))
    result = sync_user_contacts(
        db_session, FakeProvider(user_contacts=[UserContactInfo(source_system_id="101088", name="A", crm_user_id=123)])
    )
    assert db_session.query(User).one().crm_user_id == 123
    assert result.backfilled == 0  # the CLI reports this number as "email/username updated"
```

- [ ] **Step 2: Run them.** `.venv/bin/python -m pytest -q tests/test_task_source.py tests/test_sync.py`. Expected: these four fail (unknown keyword / wrong `$select`).

- [ ] **Step 3: Implement.** Two nullable `Integer` columns on `User`, with no unique constraint and no foreign key (they are the CRM's ids, like `machine_group_id`). Add `id` to both `$select`s and map it. Both syncs assign the id on every run. Leave `list_team_leads()` alone: the contacts feed already covers team leads.

- [ ] **Step 4: Add the migration.** Revision `b7d4e1f0a2c5` (checked free), `down_revision = "f3b8c2d9a1e7"`: `upgrade` adds the two nullable columns to `users`, `downgrade` drops them.

- [ ] **Step 5: Verify the migration** on a throwaway `migcheck` database, using the commands in CLAUDE.md: `upgrade head`, `downgrade f3b8c2d9a1e7`, `upgrade head`, then drop the database. `alembic heads` prints only `b7d4e1f0a2c5`.

- [ ] **Step 6: Run the full suite, then commit.** `feat: store CRM user and machine ids from the roster sync`

---

### Task 2: Reuse the CRM login token

**Files:**
- Create: `app/models/crm_api_session.py`, `app/services/crm_token_store.py`, `alembic/versions/e4a9c7b2d810_add_crm_api_session.py`, `tests/test_crm_token_store.py`
- Modify: `app/services/task_source.py`, `app/models/__init__.py`, `app/cli.py` and `app/routers/dashboard.py` (every `InHouseTaskSourceProvider(settings)`)
- Test: `tests/test_task_source.py`, `tests/test_cli.py`

**Interfaces:**
- Produces:
  - `CrmApiSession` model, table `crm_api_session`, one row with `id = 1`: `base_url`, `username`, `token` (Text), `crm_user_id` (nullable Integer), `obtained_at`
  - `CrmTokenStore(settings, session_factory=SessionLocal)` with `load() -> tuple[str, int | None] | None` and `save(token: str, crm_user_id: int | None) -> None`
  - `crm_provider(settings) -> InHouseTaskSourceProvider`: the provider with a store, used by the CLI and the routes
  - `InHouseTaskSourceProvider(settings, client=None, token_store=None)`. Without a store it keeps the token in memory only, as today. It exposes the login account's id as `_crm_user_id`.

- [ ] **Step 1: Write the failing tests**

`tests/test_crm_token_store.py`, on an in-memory SQLite `session_factory`:
- `test_a_saved_token_is_loaded_by_another_store`: `save("tok-1", 59)`, then a second store's `load()` returns `("tok-1", 59)`.
- `test_saving_again_replaces_the_single_row`: after two saves there is one row, holding the newer token.
- `test_a_saved_token_for_another_crm_or_account_is_ignored`: `load()` is `None` for a store whose settings have a different `task_api_base_url`, and for one with a different `task_api_username`.

`tests/test_task_source.py`, with a small in-memory fake store:
- `test_a_saved_token_is_used_without_logging_in`: the store holds `("tok-1", 59)`; one `_request` succeeds with `Bearer tok-1` and `/login` is never called.
- `test_an_expired_saved_token_is_replaced_by_one_new_login`: the handler answers like the real CRM: a bad token gives 401 when `Accept` is `application/json`, otherwise 403. The store holds `("old", 59)`; login returns `tok-2`. Expected: the call succeeds, there is exactly one login, and the store now holds `("tok-2", 59)`.
- `test_other_errors_do_not_trigger_a_new_login`: with a saved token, a 403, a 422 and a 500 each raise `HTTPStatusError` after one request and no login.

- [ ] **Step 2: Run them.** Expected: all fail.

- [ ] **Step 3: Implement**

- `_auth_header()` also sends `Accept: application/json`, for every call. The comment gives the reason: without it, this CRM reports an expired token as 403, so the 401 retry never runs (checked 2026-12-23).
- `_request()` keeps its single retry on 401. Before its first login it tries the store; after every login it saves.
- `_login()` still returns the token, and sets `_crm_user_id` from the response's `user.id`.
- `CrmTokenStore` opens its own short database session, so saving a token never commits or rolls back a half-finished import.
- Do not check the token's age: the CRM decides when it has expired. Never log the token.
- Replace all nine `InHouseTaskSourceProvider(settings)` calls with `crm_provider(settings)`. The three patches in `tests/test_cli.py` then target `app.cli.crm_provider`.

- [ ] **Step 4: Add the migration.** Revision `e4a9c7b2d810` (checked free), `down_revision = "b7d4e1f0a2c5"`: create and drop `crm_api_session`. Verify up, down and up again on a throwaway database; `alembic heads` prints only `e4a9c7b2d810`.

- [ ] **Step 5: Run the full suite, then commit.** `feat: reuse the CRM login token across imports and bookings`

---

### Task 3: Send the new request body

**Files:**
- Modify: `app/services/crm_time_booking.py`, `app/services/task_source.py` (`book_time`), `app/config.py`, `.env.example`
- Test: `tests/test_crm_time_booking.py`, `tests/test_task_source.py`, `tests/test_dashboard.py`

**Interfaces:**
- Consumes: `User.crm_user_id`, `User.crm_machine_id` (Task 1); the provider's `_crm_user_id`, and the `Accept` header on every call (Task 2); `CrmOrder.project_crm_id` (exists)
- Produces: `Settings.crm_time_booking_activity_type_id: str = "1"` (replaces `crm_time_booking_activity`); `book_time(payload: dict) -> None` keeps its signature and adds `user_id_creator`

- [ ] **Step 1: Write the failing client tests** in `tests/test_task_source.py`

Replace `BOOKING` with the body the service will pass, which has no creator:

```python
BOOKING = {
    "hours_split": 1.75,
    "user_id": 123,
    "machine_id": 37,
    "project_id": 130,
    "registerable_id": 130,
    "registerable_type": "App\\Models\\TaskVisu\\Project",
    "registered_times_type": "MACHINE",
    "standard_value_key_activity_type_id": "1",
    "task_id": None,
    "prod_order_pos_operation_id": None,
    "date": "2026-12-23",
    "comment": "Deployment request #1 (PR-04100, Live) from DevOps",
}
```

- `test_book_time_posts_the_payload_with_the_bearer_token_and_a_short_timeout`: use the path `/time-visu/registered-times`; the login response is `{"token": "tok-1", "user": {"id": 59}}`; the expected body is `{**BOOKING, "user_id_creator": 59}`; also assert `request.headers["Accept"] == "application/json"`.
- `test_book_time_raises_on_a_rejected_booking`: give its login response `"user": {"id": 59}` too, so that it still reaches the 422.
- New `test_book_time_refuses_to_send_without_a_creator_id`: login returns only a token; `book_time(BOOKING)` raises `RuntimeError` matching `"user id"`, and no request reaches the booking path.

- [ ] **Step 2: Write the failing service tests** in `tests/test_crm_time_booking.py`

- Fixtures: `_seed(..., crm_user_id=123, crm_machine_id=37)` replaces `email` and `machine`. `_order` sets `project_crm_id` from `PROJECT_IDS = {"P106": 130, "P007": 7, "P900": 900}`.
- `test_books_one_booking_per_distinct_project_with_full_hours_each`: two payloads, for projects 7 and 130, each exactly `BOOKING`'s keys with `hours_split` 1.75, `user_id` 123, `machine_id` 37, `date` `"2026-12-13"`, `registerable_id == project_id`, and the same two comments the test expects today.
- Replace `test_a_user_without_email_or_crm_id_fails_without_calling_the_crm`:

```python
@pytest.mark.parametrize("missing", ["crm_user_id", "crm_machine_id"])
def test_a_user_without_crm_ids_fails_without_calling_the_crm(db, missing):
    request = _seed(db, **{missing: None})
    crm = FakeCrm()
    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)
    row = _rows(db)["P106"]
    assert row.status == "failed" and "run the roster sync, then Retry" in row.error
    assert crm.booked == []

    setattr(db.get(User, 3), missing, 55)
    db.commit()
    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)
    assert _rows(db)["P106"].status == "booked"
```

- Elsewhere in the file, read `p["project_id"]` instead of `p["project_custom_id"]` and `p["hours_split"]` instead of `p["hours"]`. Orders resolved through `OrderProjectInfo("T-4523", 9, "P106")` book project `9`.
- The two `booking_comment` tests stay as they are.

- [ ] **Step 3: Update the route tests** in `tests/test_dashboard.py`. `_seed_bookable_request` sets `project_crm_id=130`, deployer ids `(122, 36)` and finisher ids `(123, 37)`. `test_deploy_books_time_for_whoever_clicked_deployed` expects `(user_id, machine_id, project_id) == (123, 37, 130)`; `test_retry_resends_the_failed_booking_for_the_original_person` expects `user_id` 123.

- [ ] **Step 4: Run the three files.** Expected: the changed tests fail on the old payload, and nothing else fails.

- [ ] **Step 5: Implement**

- `app/config.py`: rename the setting as above. `.env.example`: `TASK_API_TIME_BOOKING_PATH=/time-visu/registered-times` and `CRM_TIME_BOOKING_ACTIVITY_TYPE_ID=1`.
- `book_time()` makes sure there is a token first (saved or new), raises `RuntimeError("CRM login response had no user id …")` when the id is missing, then posts `{**payload, "user_id_creator": <id>}` with the same 10 s timeout.
- `book_request_time()`: the per-project grouping also keeps each project's `project_crm_id`. `project_custom_id` stays the row's unique key, and the comment is built as today. Build the new body; the missing-id message is `"<name> has no CRM user id"` or `"… no CRM machine id"` followed by `" — run the roster sync, then Retry"`.

- [ ] **Step 6: Run the full suite, then commit.** `feat: book deploy time through /time-visu/registered-times`

---

### Task 4: Documentation, rollout and a live check

**Files:**
- Modify: `docs/external-apis.md`, `README.md` ("Deploying CRM time booking")

- [ ] **Step 1: Update `docs/external-apis.md`.** The Machines and contacts `$select`s and the "Reads" lines gain `id`, including the example URLs in the call list. Replace the booking section with the new path, body and creator source. Mark it "not yet verified" until Step 4 passes.

- [ ] **Step 2: Update the README rollout**, in this order: `alembic upgrade head` (now ends at `e4a9c7b2d810`), restart, `sync-roster` (fills in the ids), set `TASK_API_TIME_BOOKING_PATH=/time-visu/registered-times`, restart. Remove the text saying the endpoint is not live, and `CRM_TIME_BOOKING_ACTIVITY`. Add this warning: the ids are only valid in the CRM they came from, and an order's project is not looked up again once found. If `TASK_API_BASE_URL` has pointed to another CRM, do not switch booking on until the roster, orders and projects have been re-imported; otherwise time can land on the wrong person or project.

- [ ] **Step 3: Run the full suite, then commit.** `docs: CRM time booking through registered-times`

- [ ] **Step 4: Live check on `crm.test.local`.** The user approved test bookings there on 2026-12-23; that covers no other host. Use `TASK_API_BASE_URL=http://crm.test.local/api` for this run only (this Mac's `.env` points to `crm2`). Run the branch on port 8011 against a throwaway database, run `sync-roster` and `sync-orders`, and take one test request from Start to Deployed. A short run books 0.25 h, which also tests decimals. In the CRM, check the person, machine, project, date, comment and machine hours. A 403 means the tracker's login may not use this endpoint: stop and report. Also check that the imports and the booking used one login between them, and list the test entries created so the user can delete them. Then record the result in `docs/external-apis.md`.

- [ ] **Step 5: Settle the open questions** left in the spec's revision section with the CRM developer before setting the path in production.
