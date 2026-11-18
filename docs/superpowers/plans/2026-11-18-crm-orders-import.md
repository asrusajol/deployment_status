# CRM Orders Import Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the `deployable_tasks` import with an import of every open CRM order and its positions from `/planvisu/orders/list`, point the Task ID picker at positions, and backfill old requests onto the new tables, without breaking anything that works today.

**Architecture:** A new provider method pages `/planvisu/orders/list` until `@total`. A new sync upserts into two new tables (`crm_orders`, `crm_order_positions`) and closes orders that are missing from a *complete* fetch. The request form, validation and edit page switch from `DeployableTask` ids to position ids, held in a new `deployment_requests.crm_position_ids` column. A one-off backfill command maps the old operation ids to positions. `deployable_tasks` is left untouched, as a backup.

**Tech Stack:** FastAPI, SQLAlchemy 2 (`Mapped`), Alembic, Jinja, httpx (`MockTransport` in tests), pytest on SQLite (`Base.metadata.create_all`).

**Spec:** `docs/superpowers/specs/2026-11-18-crm-orders-import-design.md`. Read it first. It holds the observed API shape and every decision referenced below.

## Global Constraints

- Run tests with `.venv/bin/python -m pytest -q` (`python` is not on PATH). The **whole** suite must pass before every commit.
- Write each test first and watch it fail before writing the code.
- Work on branch `feature/crm-orders-import`, never on `master`.
- Endpoint: `GET {task_api_base_url}/planvisu/orders/list` with params `status`, `plantId`, `sort_by=id`, `sort_dir=desc`, `top=40`, `skip=n`. Use `top`/`skip` with no `$` prefix. Response: `{"value": [...], "@count": N, "@total": N}`.
- Page size is **40**. The fetch is complete only when the number of distinct order ids collected reaches `@total`.
- Never close orders after an incomplete fetch.
- The migration is **add-only**, on top of head `c6f2a9d4e1b7`, with revision id `d7a3f1c9e2b4` (checked free). Exactly one head afterwards.
- Do not modify or remove: `DeployableTask`, `deployable_tasks`, `deployment_requests.deployable_task_ids`, `sync_deployable_tasks()`, `list_deployable_tasks()`, `TASK_API_DEPLOYABLE_MACHINE_GROUP_ID` (used by `app/auth.py:107`). Their existing tests in `test_sync.py` / `test_task_source.py` keep passing unchanged.
- Never run migrations or writes against the `deploy_tracker` database to test something. Use a throwaway database (see CLAUDE.md).
- Code comments explain *why*, in the codebase's existing style.
- No hardcoded hex in CSS. This plan shouldn't need any CSS.

## Review Focus

1. **The CRM total changes during a run** (a new order shifts the pages, so a row repeats). Expected: deduped and still complete. Pinned in Task 2 (`test_list_orders_dedupes_rows_repeated_across_pages`).
2. **The CRM fails mid-run** (500 on page 2). Expected: nothing committed, no order closed, and the error surfaces. Pinned in Task 3 (`test_sync_crm_orders_commits_nothing_when_fetch_raises`).
3. **An order with no customer.** Expected: label shows `internal`, and two such picks count as the same client. Pinned in Task 5 (`test_new_request_form_labels_positions_without_customer_as_internal`).
4. **A returned request whose order has since closed.** Expected: the edit page still shows its pick and saving works. Pinned in Task 5 (`test_edit_keeps_stored_position_even_after_its_order_closed`).
5. **A position removed from a still-open order.** Expected: `is_active=false`, it drops out of the picker, and the row is kept. Pinned in Task 3 (`test_sync_crm_orders_deactivates_positions_dropped_from_an_open_order`).

---

### Task 1: Models, setting and migration

**Files:**
- Create: `app/models/crm_order.py`
- Modify: `app/models/__init__.py`, `app/models/deployment_request.py` (add a column after `deployable_task_ids`, line ~127), `app/config.py` (add a setting next to `task_api_deployable_*`), `.env.example`
- Create: `alembic/versions/d7a3f1c9e2b4_add_crm_orders_and_positions.py`
- Test: `tests/test_crm_order_models.py`

**Interfaces:**
- Produces:
  - `CrmOrder` (`__tablename__ = "crm_orders"`) with columns:
    - `id` (PK, `autoincrement=False`)
    - `custom_id: str` (indexed)
    - `name: str|None`
    - `customer_crm_id: int|None`, `customer_name: str|None`
    - `source_type: str|None`, `source_id: int|None`
    - `is_closed: bool` (default False), `closed_at: datetime|None`
    - `first_seen_at: datetime|None`, `last_synced_at: datetime|None`
    - relationship `positions` (ordered by `pos`)
  - `CrmOrderPosition` (`"crm_order_positions"`) with columns:
    - `id` (PK, `autoincrement=False`)
    - `order_id` (FK `crm_orders.id`, indexed)
    - `pos: str`
    - `item_crm_id: int|None`, `item_custom_id: str|None`, `item_name: str|None`
    - `quantity: int|None`, `due_date: datetime|None`
    - `status: str|None`, `status_plan: str|None`
    - `operations` (`sqlalchemy.JSON`, nullable)
    - `is_active: bool` (default True)
    - `last_synced_at`
    - relationship `order`
    - properties `client_name -> str|None` (the order's `customer_name`) and `label -> str`, formatted `"{order.custom_id} / {pos} — {item_name or '?'} ({customer_name or 'internal'})"`
  - Constant `FINISHED_POSITION_STATUSES = ("CLOSED", "DELETED", "FINISHED")` in `app/models/crm_order.py`.
  - `DeploymentRequest.crm_position_ids: Mapped[str|None]` (String(500)).
  - `Settings.task_api_plant_id: int = 1`.

- [ ] **Step 1: Write failing tests** in `tests/test_crm_order_models.py`, using the `db_session` pattern from `tests/test_dashboard.py:39`:
  - `test_order_with_positions_round_trips_including_operations_json`: save an order with 2 positions, one with `operations=[{"id": 7174, "name": "Development"}]`. Reload it and assert `order.positions[0].operations[0]["id"] == 7174` and `[p.pos for p in order.positions] == ["10", "20"]`.
  - `test_position_label_and_client_name`: assert `label == "PR-04100 / 10 — BaseVisu (SCT Technology GmbH)"`. With `customer_name=None` and `item_name=None`, assert `label == "PR-04100 / 10 — ? (internal)"` and `client_name is None`.
  - `test_deployment_request_has_crm_position_ids_column`: set `"891,892"`, then reload and compare.
  - `test_plant_id_setting_defaults_to_1`: `Settings().task_api_plant_id == 1`.
- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/test_crm_order_models.py -q`. Expected: FAIL (ImportError on `app.models.crm_order`).
- [ ] **Step 3: Implement** the models, export them from `app/models/__init__.py`, add the column and the setting, and add `TASK_API_PLANT_ID=1` with a one-line comment to `.env.example`.
- [ ] **Step 4: Write the migration** `d7a3f1c9e2b4`. `down_revision = "c6f2a9d4e1b7"`, docstring saying why (spec link).
  - `upgrade`: `create_table` for both tables (FK and indexes included), then `add_column("deployment_requests", crm_position_ids)`.
  - `downgrade`: the exact reverse.
  - Use `sa.JSON()` for `operations`.
- [ ] **Step 5: Run** the new tests, then `.venv/bin/python -m alembic heads`. Expected: PASS, and exactly one head, `d7a3f1c9e2b4`.
- [ ] **Step 6: Verify the migration on a throwaway database.**
  - Create `migcheck` as in CLAUDE.md.
  - Run `upgrade head`, then `downgrade c6f2a9d4e1b7`, then `upgrade head` again, then drop `migcheck`.
  - Expected: all three commands succeed.
- [ ] **Step 7: Run the full suite**, then commit `feat: crm_orders/crm_order_positions tables and crm_position_ids column`.

---

### Task 2: Provider — `list_orders()`

**Files:**
- Modify: `app/services/task_source.py`
  - Add dataclasses after `DeployableTaskInfo`.
  - Add the method to the `TaskSourceProvider` protocol and to `InHouseTaskSourceProvider`.
  - Correct the class docstring's claim that `/planvisu/orders/list` only accepts `take`.
- Test: `tests/test_task_source.py` (append, reusing `_make_provider`)

**Interfaces:**
- Produces:
  - `CrmPositionInfo(id: int, pos: str, item_crm_id: int|None, item_custom_id: str|None, item_name: str|None, quantity: int|None, due_date: str|None, status: str|None, status_plan: str|None, operations: list[dict])`
    - Each operation dict keeps `id, pos, name, status, start, end`, plus `machine_custom_id`, `machine_name`, `machine_group_name`, flattened from `machine` / `machine.machineGroup`.
  - `CrmOrderInfo(id: int, custom_id: str, name: str|None, is_closed: bool, customer_crm_id: int|None, customer_name: str|None, source_type: str|None, source_id: int|None, positions: list[CrmPositionInfo])`
  - `OrdersFetch(orders: list[CrmOrderInfo], total: int, complete: bool)`
  - `InHouseTaskSourceProvider.list_orders(status: str = "active") -> OrdersFetch`
  - Module constant `ORDERS_PAGE_SIZE = 40`.

- [ ] **Step 1: Write failing tests.** Each uses an `httpx.MockTransport` handler that answers `/api/login` with a token and `/api/planvisu/orders/list` from a list of pages keyed by `skip`. Write a small `_orders_page(ids, total)` helper that builds minimal order dicts in the observed shape (spec "The source, as observed").
  - `test_list_orders_sends_planvisu_params`: assert the first request's query is `status=active`, `plantId=1`, `sort_by=id`, `sort_dir=desc`, `top=40`, `skip=0`, and that there are **no** `$top`/`take` keys.
  - `test_list_orders_pages_by_40_until_total`: totals 103, pages of 40/40/23. Assert skips requested `[0, 40, 80]`, `len(orders) == 103`, `total == 103`, `complete is True`.
  - `test_list_orders_dedupes_rows_repeated_across_pages`: total 3. Page 0 = ids [3, 2], page 2 (skip=2) = [2, 1]. Note: page size is 40 in real use, so for this test monkeypatch `task_source.ORDERS_PAGE_SIZE` to 2. Assert ids `[3, 2, 1]` and `complete`.
  - `test_list_orders_stops_on_empty_page_and_reports_incomplete`: total 5, page 0 has 2 rows, page 1 is empty. Assert `complete is False` and 2 orders.
  - `test_list_orders_page_cap_stops_a_runaway_api`: the API always returns the same 2 ids with total 10 (page size patched to 2). Assert it stops, makes at most `10 // 2 + 5` calls, and `complete is False`.
  - `test_list_orders_active_skips_closed_orders`: a row with `is_closed: true` is excluded when `status="active"`, and included when `status="all"`.
  - `test_list_orders_maps_nested_fields`:
    - customer comes from `order.customer`
    - position item comes from `position.item`
    - operation machine fields are flattened
    - an order with `customer: null` gives `customer_crm_id is None`
- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/test_task_source.py -q`. Expected: the new tests FAIL with AttributeError on `list_orders`.
- [ ] **Step 3: Implement `list_orders()`.**
  - Use `self._request("GET", "/planvisu/orders/list", params=...)`, which gives login and 401 retry.
  - Page cap: `total // ORDERS_PAGE_SIZE + 5` calls.
  - Collect into a dict keyed by order id, keeping first-seen order.
  - `complete = len(seen) >= total`. Count closed orders skipped under `active` toward `seen`, so skipping one doesn't make the fetch look incomplete.
  - Map with `.get()` everywhere except `id`, `custom_id` and `pos`.
  - For this provider's own client, raise the timeout to 30 s: `httpx.Client(..., timeout=30.0)` when `client` is None.
- [ ] **Step 4: Run** `tests/test_task_source.py`. Expected: all PASS, old tests included.
- [ ] **Step 5: Full suite**, then commit `feat: list_orders() pages /planvisu/orders/list until @total`.

---

### Task 3: Sync — `sync_crm_orders()`

**Files:**
- Modify: `app/services/sync.py` (new code after `sync_deployable_tasks`; leave that function as is)
- Test: `tests/test_sync.py` (append; extend `FakeProvider` with `list_orders(status="active")`, which returns a canned `OrdersFetch` or raises)

**Interfaces:**
- Consumes: `OrdersFetch`, `CrmOrderInfo`, `CrmPositionInfo` (Task 2); `CrmOrder`, `CrmOrderPosition` (Task 1).
- Produces:
  - `CrmOrderSyncResult(created: int, updated: int, closed: int, total_reported: int, complete: bool)` with a property `open_count = created + updated`
  - `sync_crm_orders(db: Session, provider: TaskSourceProvider) -> CrmOrderSyncResult`
  - `upsert_crm_order(db: Session, info: CrmOrderInfo, now: datetime) -> bool` (True if created). Task 6 reuses it.
  - Reuse the existing `_parse_due_date()` for `due_date`.

- [ ] **Step 1: Write failing tests:**
  - `test_sync_crm_orders_creates_orders_and_positions`: 2 orders, 3 positions. Assert row counts, field values, the operations JSON, `first_seen_at` set, and result `created=2, updated=0, closed=0, complete=True`.
  - `test_sync_crm_orders_updates_existing_without_touching_first_seen_at`.
  - `test_sync_crm_orders_closes_open_orders_missing_from_a_complete_fetch`: the DB has orders 1 and 2 open, the fetch has only 1. Assert order 2 `is_closed`, `closed_at` set, `closed=1`.
  - `test_sync_crm_orders_closes_nothing_when_fetch_incomplete`: same setup with `complete=False`. Order 2 stays open, `closed=0`, `complete=False`.
  - `test_sync_crm_orders_reopens_an_order_that_comes_back`: order 1 stored closed and fetched open. Assert `is_closed False` and `closed_at None`.
  - `test_sync_crm_orders_deactivates_positions_dropped_from_an_open_order`: stored positions 10 and 11, fetch has only 10. Assert 11 `is_active False` and still present.
  - `test_sync_crm_orders_commits_nothing_when_fetch_raises`: the provider raises `httpx.HTTPStatusError`. `pytest.raises`, then order 2 is still open and there are no new rows.
  - `test_sync_crm_orders_leaves_already_closed_orders_alone`: a closed order missing from the fetch keeps its original `closed_at`.
- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/test_sync.py -q`. Expected: the new tests FAIL with ImportError.
- [ ] **Step 3: Implement.**
  - One `datetime.now(timezone.utc)` per run.
  - Close only when `fetch.complete`, using a single query for open orders whose id isn't in the fetched set.
  - One `db.commit()` at the end. Call `provider.list_orders()` before any write, so a raise leaves the session clean. Also wrap the writes in `try/except: db.rollback(); raise`.
- [ ] **Step 4: Run** `tests/test_sync.py`. Expected: all PASS.
- [ ] **Step 5: Full suite**, then commit `feat: sync_crm_orders upserts open orders and closes missing ones on a complete fetch`.

---

### Task 4: CLI `sync-orders`, the `deployable-tasks` alias, and the Sync button

**Files:**
- Modify: `app/cli.py`
  - New `cmd_sync_orders`.
  - Register `sync-orders`.
  - Re-point the existing `deployable-tasks` parser (line ~269) to `cmd_sync_orders`, with help text saying it's a deprecated alias.
  - Keep the old `cmd_deployable_tasks` function but leave it unregistered, so it's easy to revert.
- Modify: `app/routers/dashboard.py:74` (import) and `:283-307`. The button route keeps its URL and calls `sync_crm_orders`. The notice becomes `f"Synced {n} open orders from the CRM."`
- Test: `tests/test_cli.py` (new), `tests/test_dashboard.py` (update the two `sync_deployable_tasks_now_*` tests, lines 697-737)

**Interfaces:**
- Consumes: `sync_crm_orders`, `CrmOrderSyncResult` (Task 3).
- Produces: CLI output line `Synced {open_count} open orders ({created} new, {updated} updated, {closed} closed) — API total {total_reported}, complete: {yes|no}`. Exit code 1 when not complete.

- [ ] **Step 1: Write failing tests.**
  - In `tests/test_cli.py`, monkeypatch `app.cli.sync_crm_orders`, `app.cli.InHouseTaskSourceProvider` and `app.cli.SessionLocal`, then call `app.cli.main()` with patched `sys.argv`:
    - `test_sync_orders_prints_summary`
    - `test_sync_orders_exits_nonzero_when_incomplete` (`pytest.raises(SystemExit)` with code 1)
    - `test_deployable_tasks_command_is_an_alias_for_sync_orders` (asserts `sync_crm_orders` was called and `sync_deployable_tasks` was not)
  - In `test_dashboard.py`, change both tests to monkeypatch `app.routers.dashboard.sync_crm_orders`. The fake result has `open_count = 5`. Assert `/requests/new?synced=5` and `"Synced 5 open orders from the CRM."`
- [ ] **Step 2: Run** both files. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** both files. Expected: PASS.
- [ ] **Step 5: Full suite**, then commit `feat: sync-orders command (deployable-tasks kept as alias) and Sync button use the orders import`.

---

### Task 5: Picker, validation, create and edit on positions

**Files:**
- Modify: `app/routers/dashboard.py`
  - `_request_form_context` (~line 245)
  - `_parse_deployable_task_ids` → rename to `_parse_id_list`, same behaviour
  - `_ValidatedStandardRequestFields` / `_validate_standard_request_fields` (~line 335-420)
  - `create_request` (~line 485-525)
  - the edit context (~line 1326-1365)
  - `edit_request` (~line 1395-1460)
- Modify: `app/templates/request_form.html`, `app/templates/request_edit.html`
- Test: `tests/test_dashboard.py` (replace the `_add_deployable_task` helper and its ~20 uses; update the 18 posts of `deployable_task_ids`), `tests/test_request_edit_type_aware.py:377`

**Interfaces:**
- Consumes: `CrmOrder`, `CrmOrderPosition`, `FINISHED_POSITION_STATUSES` (Task 1).
- Produces:
  - Form field `crm_position_ids`, a comma-separated list of position ids. It replaces `deployable_task_ids` in both forms.
  - Helper `pickable_positions_query(db)`: active positions of orders with `is_closed = false` whose `status` is null or not in `FINISHED_POSITION_STATUSES`, ordered by `due_date` (nulls last), then `CrmOrder.custom_id`. Eager-load `order` with `joinedload` (one label per row).
  - `_ValidatedStandardRequestFields.positions: list[CrmOrderPosition]` (replaces `deployable_tasks`).
  - `_validate_standard_request_fields(db, crm_position_ids, client_id, new_client_name, git_branch, commit_hash, version, already_stored_ids: frozenset[int] = frozenset())`. Ids in `already_stored_ids` only need to exist. Every other id must be pickable.
  - Template context key `positions` (replaces `deployable_tasks`). Each `<option>` has `data-id` (the position id) and `data-client-name`, and its value is `position.label`. **No `data-target`.**
  - `initial_selected_tasks` items: `{"id", "clientName", "label"}`, with no `target`.

- [ ] **Step 1: Rework the test helpers first.**
  - Add `_add_position(session, *, id, task_id, client_name, item_name="Some Item", pos="10", order_closed=False, is_active=True, status="PLANNED")`. It creates or reuses a `CrmOrder` keyed by `task_id` and adds a `CrmOrderPosition`.
  - Switch every test that called `_add_deployable_task` to it, and every `"deployable_task_ids"` form key to `"crm_position_ids"`.
  - Assertions on `request.task_id` / `request.module_name` stay identical. That's the proof that stored request text is unchanged.
- [ ] **Step 2: Replace or add the behaviour tests:**
  - `test_new_request_form_lists_positions_with_order_pos_module_and_client`: assert `"PR-03045 / 10 — Some Item (CRM)"` is in the datalist. Scope the assertion to the `<datalist id="deployable_tasks_list">` block with a regex, not the whole page. (CLAUDE.md: a past test matched a JSON blob elsewhere.)
  - `test_new_request_form_excludes_closed_orders_inactive_and_finished_positions`: replaces `test_new_request_form_only_lists_planned_tasks`.
  - `test_new_request_form_labels_positions_without_customer_as_internal`: replaces `..._encodes_empty_client_name_for_internal_tasks`. Also assert two customer-less picks pass the same-client check.
  - `test_create_request_allows_positions_with_different_systems`: replaces `test_create_request_rejects_tasks_with_different_targets`. Pick two positions of the same client and expect 303.
  - `test_edit_request_allows_mixed_systems`: replaces `test_edit_request_rejects_tasks_with_different_targets`.
  - `test_create_request_stores_crm_position_ids_and_not_deployable_task_ids`.
  - `test_create_request_rejects_position_of_closed_order`.
  - `test_edit_form_preselects_stored_positions`: request `crm_position_ids="891"`, and its label appears in the initial-selection JSON.
  - `test_edit_keeps_stored_position_even_after_its_order_closed`: the order is closed, so it's absent from the picker query but still preselected. Posting the same id gives 303.
  - `test_edit_rejects_newly_added_position_of_closed_order`.
  - `test_new_request_form_has_no_target_data_on_options`: no `data-target=` inside the datalist block.
- [ ] **Step 3: Run** `.venv/bin/python -m pytest tests/test_dashboard.py tests/test_request_edit_type_aware.py -q`. Expected: FAIL (the old code reads `DeployableTask` and `deployable_task_ids`).
- [ ] **Step 4: Implement the router changes.**
  - Remove the same-target rule. Keep the same-client rule, comparing `position.client_name`, where `None == None` counts as the same client.
  - `task_id = ", ".join(p.order.custom_id ...)` and `module_name = ", ".join(p.item_name or "?" ...)`, keeping today's format.
  - Write `crm_position_ids`. Never write `deployable_task_ids`.
  - On edit, `already_stored_ids` = the request's parsed `crm_position_ids`. The edit context shows the pickable positions plus any stored ones that are missing (same rule as today's `combined_by_id`).
- [ ] **Step 5: Implement the template changes.**
  - Hidden input `name="crm_position_ids"`.
  - Datalist options as described in Interfaces.
  - In the inline JS of both templates, remove `data-target` reading, Environment pre-fill (`request_form.html` ~line 343) and the target-mix block (`request_form.html` ~417, `request_edit.html` ~331). Keep the client pre-fill and the client-mix block.
  - The Sync button form stays as it is.
- [ ] **Step 6: Run** both files. Expected: PASS.
- [ ] **Step 7: Full suite.** Watch for `test_request_search.py` / `test_export.py`; they read `task_id` text and should be unaffected. Then commit `feat: Task ID picker, validation and edit use CRM positions`.

---

### Task 6: Backfill command `backfill-crm-orders`

**Files:**
- Modify: `app/services/sync.py` (new function), `app/cli.py` (new command)
- Test: `tests/test_sync.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `provider.list_orders(status="all")` (Task 2), `upsert_crm_order` (Task 3), `DeployableTask` (read-only).
- Produces:
  - `BackfillResult(orders_imported: int, requests_updated: int, skipped_request_ids: list[int], complete: bool)`
  - `backfill_crm_orders(db: Session, provider: TaskSourceProvider) -> BackfillResult`
  - CLI output `Backfill: {orders_imported} orders imported, {requests_updated} requests updated, skipped: {ids or "none"}`. Exit 1 if the fetch is incomplete.

- [ ] **Step 1: Write failing tests:**
  - `test_backfill_maps_old_operation_ids_to_positions`:
    - `DeployableTask` 2838 and 2846.
    - Requests with `deployable_task_ids="2838"` and `"2846,2838"`.
    - The fetch has an order with positions 891 (operation 2838) and 892 (operation 2846), `is_closed=True`.
    - Assert `crm_position_ids` is `"891"` and `"892,891"`, both orders are stored closed, `requests_updated=2`.
  - `test_backfill_leaves_deployable_task_ids_and_text_untouched`.
  - `test_backfill_never_overwrites_existing_crm_position_ids`.
  - `test_backfill_skips_request_with_unmappable_id`: lists its id in `skipped_request_ids` and leaves the column null.
  - `test_backfill_is_idempotent`: a second run gives `requests_updated=0` with the same rows.
  - `test_backfill_writes_nothing_when_fetch_incomplete`.
  - `test_backfill_only_imports_orders_behind_old_rows`: an unrelated order in the fetch is not stored.
  - `test_backfill_cli_exits_nonzero_when_incomplete`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
  - Map operation id to `(order_info, position_id)` from `fetch.orders[*].positions[*].operations[*]["id"]`.
  - Upsert only the orders that hold an operation id present in `deployable_tasks`.
  - A closed order's `closed_at` = the run time, set only when the row is new.
  - Dedupe each request's mapped ids, keeping their order.
  - One commit.
  - Register `backfill-crm-orders` in `app/cli.py`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Full suite**, then commit `feat: backfill-crm-orders maps old requests onto CRM positions`.

---

### Task 7: Docs, full verification, and a local run on 8011

**Files:**
- Modify: `README.md`
  - §5 becomes "Keep `crm_orders` current".
  - The crontab line becomes `sync-orders`, with a note that `deployable-tasks` still works as an alias.
  - The `/requests/new` Task ID bullet.
  - The CLI list.
  - The pagination notes near line 516, adding `/planvisu/orders/list` `top`/`skip` (40).
  - A "Deploying the orders import" checklist copied from the spec's "Live server" steps 1–6.
- Modify: `app/models/deployment_request.py` comments that say `deployable_task_ids` drives the edit form; they should now mention `crm_position_ids`.

- [ ] **Step 1: Make the doc edits.**
- [ ] **Step 2: Run** `.venv/bin/python -m pytest -q`. Expected: all pass, 0 skipped.
- [ ] **Step 3: Run** `.venv/bin/python -m alembic heads`. Expected: one head, `d7a3f1c9e2b4`.
- [ ] **Step 4: Local run against a copy, not `deploy_tracker`.**
  1. Create `crmcheck` with `pg_dump deploy_tracker | psql crmcheck` inside the db container.
  2. Run `alembic upgrade head` on it.
  3. Run `sync-orders` against it. Expected: open count equals PlanVisu's "Orders(N)" and `complete: yes`.
  4. Run `backfill-crm-orders`. Expected: about 48 requests updated and 0 skipped.
  5. Start the app on 8011 against `crmcheck`.
- [ ] **Step 5: Browser check in both themes (`?theme=standard`, `?theme=schertech`) on 8011.**
  - `/requests/new`: the picker lists positions, picking one fills Client but not Environment, and two Test/Live picks of the same client are allowed.
  - Edit #65: PR-03162 / 10 is preselected.
  - The Sync button shows the notice.
  - Compare against 8010.
- [ ] **Step 6: Commit** `docs: orders import README, deploy checklist`. Leave 8011 and `crmcheck` running for the user's check. Drop `crmcheck` and stop 8011 only after the user has looked.
