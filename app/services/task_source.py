"""Adapter for the in-house task/ticket system (project_plan.md, Section 6).

Nothing else in the app should call the in-house API directly — always go through
a TaskSourceProvider so the real implementation can be swapped without touching
routers or models. There are two call patterns, used at different times:

  * get_task() — on-demand, per-request, when a developer enters a Task ID.
  * list_users() / list_teams() / list_clients() — bulk, called once a day by a scheduled
    job (see app/services/sync.py) to refresh the local User/Team/Client tables.

InHouseTaskSourceProvider is a stub until the real API's base URL, auth method, and
response shapes are available (see project_plan.md, Section 12 — open inputs needed).
"""

from dataclasses import dataclass
from typing import Protocol

import httpx

from app.config import Settings
from app.services.crm_text import html_to_text


@dataclass
class TaskInfo:
    task_id: str
    title: str
    client_name: str
    developer_email: str


@dataclass
class UserInfo:
    source_system_id: str  # Machine entity's custom_id
    name: str
    machine_group_id: int | None = None
    email: str | None = None  # not in the Machines feed yet — see app/models/user.py
    crm_machine_id: int | None = None  # Machines.id


@dataclass
class ClientInfo:
    source_system_id: str
    name: str


@dataclass
class TeamInfo:
    id: int  # MachineGroups' own numeric id — also what Machines.machine_group_id references
    source_system_id: str  # custom_id, e.g. "MG-00001"
    name: str


@dataclass
class TeamLeadInfo:
    source_system_id: str  # custom_id — matches the same field on UserInfo from Machines
    name: str
    email: str | None = None
    username: str | None = None


@dataclass
class UserContactInfo:
    source_system_id: str  # custom_id — matches the same field on UserInfo from Machines
    name: str
    email: str | None = None
    username: str | None = None
    crm_user_id: int | None = None  # Users.id


# Deploy operations are matched by name, not by "pos" code — pos codes shift between
# orders (confirmed by the user), but these names are the stable identifier. Matched
# case-insensitively since the CRM's own casing is inconsistent ("Deployment Test
# system" vs "Deployment Live System").
DEPLOY_OPERATION_TARGETS_BY_NAME = {
    "deployment test system": "test",
    "deployment live system": "live",
}

# The CRM's own custom_id for the "Team Leads" userGroup — confirmed by the user. This is
# what list_team_leads() now keys off, not is_supervisor: is_supervisor is a much broader
# flag also set for QA, HR, Ticketing, and Development Management supervisors who are not
# team leads (confirmed by inspecting live /odata/Users data).
TEAM_LEAD_USER_GROUP_CUSTOM_ID = "UG-00002"

# salesStatus.id values for the CRM's Active/Potential/Tester customer categories
# (confirmed by the user) — list_clients() only pulls customers in one of these
# statuses, not the CRM's full customer list. Every other salesStatus (leads, churned
# accounts, CRM-side duplicate/import junk like "Linkedin Customer NNN" rows) is
# excluded — confirmed against live data: the unfiltered customer list has 8,478 rows
# with 41 colliding names, this filtered set has 44 rows with none.
CLIENT_SALES_STATUS_IDS = (14, 7, 24, 50, 51)


@dataclass
class DeployableTaskInfo:
    """One deployable unit: a single "Deployment Test system" or "Deployment Live System"
    operation, matched by name — not by "pos" code.

    Sourced from /get-orders (see InHouseTaskSourceProvider.list_deployable_tasks()), which
    returns a flat, already-filtered (name=deployment) list of just these two operation
    types — unlike the earlier /planvisu/orders/list source, it does not include the
    preceding QA/gate operation at all, so there is deliberately no gate_status/is_ready
    concept here anymore (confirmed with the user after this endpoint switch): this is a
    flat list of currently-PLANNED deploy operations, not a readiness gate.

    task_id (the order's custom_id, e.g. "PR-03045") is what a developer references, but
    it's NOT guaranteed unique across orders — two distinct orders can share the same
    custom_id. order_id (the CRM's own internal order id) is what actually disambiguates
    them; operation_id is what disambiguates individual deploy operations and is what this
    table is keyed on (see DeployableTask), so this duplication never causes a data
    collision — it only matters for a human trying to tell two same-numbered orders apart.
    """

    operation_id: int  # the CRM's own operation id — used as our local PK, like Team.id
    order_id: int  # the CRM's own order id — disambiguates orders sharing the same task_id
    task_id: str  # order's custom_id, e.g. "PR-03045" — what a developer references
    order_name: str | None
    client_name: str | None  # order.customer.name, nullable — some orders have no customer
    item_custom_id: str | None
    item_name: str | None
    pos_id: str  # the CRM's raw pos code at import time — informational only, NOT stable
    target: str  # "test" or "live" — derived from the operation's name, not pos_id
    target_status: str  # the deploy operation's own status_plan — always "PLANNED" (filtered)
    assigned_developer_custom_id: str | None  # operation.machine.custom_id
    assigned_developer_name: str | None
    due_date: str | None  # prodOrderPos.due_date, for context/sorting


# /planvisu/orders/list returns 40 orders per page in the CRM's own PlanVisu grid; we ask
# for the same so a run looks like someone scrolling that grid.
ORDERS_PAGE_SIZE = 40


@dataclass
class CrmPositionInfo:
    id: int  # the CRM's position id — CrmOrderPosition's PK
    pos: str  # position number within the order, e.g. "10"
    item_crm_id: int | None
    item_custom_id: str | None
    item_name: str | None  # the module, e.g. "BaseVisu"
    quantity: int | None
    due_date: str | None
    status: str | None
    status_plan: str | None
    # Each operation flattened to the fields worth keeping: id, pos, name, status, start,
    # end, machine_custom_id, machine_name, machine_group_name.
    operations: list[dict]


@dataclass
class CrmOrderInfo:
    id: int  # the CRM's order id — CrmOrder's PK
    custom_id: str  # "PR-04100" — NOT unique across orders
    name: str | None
    is_closed: bool
    customer_crm_id: int | None
    customer_name: str | None
    source_type: str | None
    source_id: int | None
    positions: list[CrmPositionInfo]


@dataclass
class OrderProjectInfo:
    """An order's task and project, as resolved by lookup_order_projects(). All None means
    the lookup worked and the CRM simply has no task/project for that order."""

    task_custom_id: str | None
    project_crm_id: int | None
    project_custom_id: str | None


@dataclass
class TaskRef:
    """A CRM task found by the number people use for it ("T3139")."""

    id: int
    custom_id: str
    project_custom_id: str | None
    # Only with find_task(with_text=True).
    title: str | None = None
    description: str | None = None


# Ids per `id eq … or …` filter, so a URL never grows past what a proxy accepts.
ODATA_ID_CHUNK = 40


@dataclass
class OrdersFetch:
    orders: list[CrmOrderInfo]
    total: int  # the API's own @total on the first page
    # True only when every one of `total` orders was seen. sync_crm_orders() closes
    # missing orders only on a complete fetch, so a cut-short run can never close an
    # order that is still open.
    complete: bool


def _flatten_operation(op: dict) -> dict:
    machine = op.get("machine") or {}
    group = machine.get("machineGroup") or {}
    return {
        "id": op["id"],
        "pos": op.get("pos"),
        "name": op.get("name"),
        "status": op.get("status"),
        "start": op.get("start"),
        "end": op.get("end"),
        "machine_custom_id": machine.get("custom_id"),
        "machine_name": machine.get("name"),
        "machine_group_name": group.get("name"),
    }


def _order_info(row: dict) -> CrmOrderInfo:
    customer = row.get("customer") or {}
    positions = []
    for position in row.get("positions") or []:
        item = position.get("item") or {}
        positions.append(
            CrmPositionInfo(
                id=position["id"],
                pos=str(position["pos"]),
                item_crm_id=item.get("id"),
                item_custom_id=item.get("custom_id"),
                item_name=item.get("name"),
                quantity=position.get("quantity"),
                due_date=position.get("due_date"),
                status=position.get("status"),
                status_plan=position.get("status_plan"),
                operations=[_flatten_operation(op) for op in position.get("operations") or []],
            )
        )
    return CrmOrderInfo(
        id=row["id"],
        custom_id=str(row["custom_id"]),
        name=row.get("name"),
        is_closed=bool(row.get("is_closed")),
        customer_crm_id=customer.get("id"),
        customer_name=customer.get("name"),
        source_type=row.get("source_type"),
        source_id=row.get("source_id"),
        positions=positions,
    )


class TaskSourceProvider(Protocol):
    def get_task(self, task_id: str) -> TaskInfo | None: ...

    def search_tasks(self, query: str) -> list[TaskInfo]: ...

    def list_users(self) -> list[UserInfo]: ...

    def list_clients(self) -> list[ClientInfo]: ...

    def list_teams(self) -> list[TeamInfo]: ...

    def list_team_leads(self) -> list[TeamLeadInfo]: ...

    def list_user_contacts(self) -> list[UserContactInfo]: ...

    def list_deployable_tasks(self) -> list[DeployableTaskInfo]: ...

    def list_orders(self, status: str = "active") -> OrdersFetch: ...

    def lookup_order_projects(self, orders: dict[int, int | None]) -> dict[int, "OrderProjectInfo"]: ...

    def find_task(self, custom_id: str, with_text: bool = False) -> "TaskRef | None": ...

    def project_id(self, custom_id: str) -> int: ...

    def book_time(self, payload: dict) -> None: ...

    def day_hours(self, user_id: int, day: str) -> float: ...


def _extract_token(payload: dict) -> str:
    token = payload.get("token")
    if not token:
        raise RuntimeError(
            "CRM API login response had no top-level 'token' field. Got keys: "
            f"{list(payload.keys())} — the response shape may have changed; "
            "update _extract_token() to match."
        )
    return token


class TokenStore(Protocol):
    """Where a login token outlives this process — app/services/crm_token_store.py."""

    def load(self) -> tuple[str, int | None] | None: ...

    def save(self, token: str, crm_user_id: int | None) -> None: ...


class InHouseTaskSourceProvider:
    """Talks to the in-house CRM API at settings.task_api_base_url.

    Auth flow (confirmed): POST {base_url}/login with
    {username, password, ignorePermissions} returns {"token": "...", "user": {...}}.
    The token is sent as `Authorization: Bearer <token>` on every subsequent call.
    The token lasts 12 hours. With a token_store it is reused across runs, and replaced
    automatically when a call comes back 401; without one, each run logs in on first use.

    The API has two separate path roots under the same host (confirmed by testing
    against the real system): auth/REST endpoints live under {base_url} (e.g.
    {base_url}/login), but OData endpoints live at the domain root, one level up
    (e.g. {base_url minus "/api"}/odata/Machines, NOT {base_url}/odata/Machines).
    _odata_get_all() builds an absolute URL for that reason instead of a relative
    path — httpx uses an absolute URL as-is and ignores the client's base_url.

    A third pagination style is /planvisu/orders/list, used by list_orders(): plain `top`/
    `skip` (no `$`), under the same {base_url} REST root as /login, with the total in
    `@total`. An earlier version of this endpoint was found to honour only `take`/`skip`;
    re-checked 2026-11-18 against the live CRM, `top=10` returns 10 rows and `top=100`
    returns them all, so `top` is what PlanVisu itself sends and what we send.
    _rest_get_all() (take/skip) is kept for reference only — nothing calls it.

    A fourth style is used by /get-orders (used by list_deployable_tasks()): OData-style
    `$top`/`$skip`/`$orderby` params, but under {base_url} (like /login), not the domain
    root (unlike Machines/Users/MachineGroups) — see _rest_odata_get_all().

    get_task / search_tasks still need real endpoint paths and response shapes from the
    CRM API before they can be implemented — see project_plan.md, Section 12.
    list_users(), list_teams(), list_team_leads(), list_user_contacts(),
    list_deployable_tasks(), and list_clients() are done.
    """

    def __init__(
        self, settings: Settings, client: httpx.Client | None = None, token_store: TokenStore | None = None
    ):
        if not settings.task_api_base_url:
            raise RuntimeError(
                "task_api_base_url is not configured. Set it in .env once the in-house "
                "task API's base URL is available (project_plan.md, Section 12)."
            )
        self._username = settings.task_api_username
        self._password = settings.task_api_password
        self._ignore_permissions = settings.task_api_ignore_permissions
        self._deployable_hall_id = settings.task_api_deployable_hall_id
        self._deployable_machine_group_id = settings.task_api_deployable_machine_group_id
        self._plant_id = settings.task_api_plant_id
        self._time_booking_path = settings.task_api_time_booking_path
        base_url = settings.task_api_base_url.rstrip("/")
        # 30 s, not 10: a /planvisu/orders/list page carries every position and operation
        # of 40 orders, noticeably heavier than the OData feeds this client was sized for.
        self._client = client or httpx.Client(base_url=base_url, timeout=30.0)
        self._odata_base_url = base_url[: -len("/api")] if base_url.endswith("/api") else base_url
        self._token: str | None = None
        # The login account's own Users.id, known once there is a token.
        self._crm_user_id: int | None = None
        self._token_store = token_store

    def _login(self) -> str:
        response = self._client.post(
            "/login",
            json={
                "username": self._username,
                "password": self._password,
                "ignorePermissions": self._ignore_permissions,
            },
        )
        response.raise_for_status()
        payload = response.json()
        self._crm_user_id = (payload.get("user") or {}).get("id")
        return _extract_token(payload)

    def _new_token(self) -> None:
        self._token = self._login()
        if self._token_store is not None:
            self._token_store.save(self._token, self._crm_user_id)

    def _ensure_token(self) -> None:
        if self._token is not None:
            return
        saved = self._token_store.load() if self._token_store is not None else None
        if saved is not None:
            self._token, self._crm_user_id = saved
        else:
            self._new_token()

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        self._ensure_token()
        response = self._client.request(method, path, headers=self._auth_header(), **kwargs)
        if response.status_code == 401:
            # Token likely expired — re-authenticate once and retry before giving up. Only on
            # 401: repeating a booking that failed for another reason could book it twice.
            self._new_token()
            response = self._client.request(method, path, headers=self._auth_header(), **kwargs)
        response.raise_for_status()
        return response

    def _auth_header(self) -> dict[str, str]:
        # Without this Accept the CRM reports an expired token as 403, not 401 (checked
        # 2026-12-23), so _request() would never log in again.
        return {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}

    def _odata_get_all(self, path: str, params: dict, page_size: int = 100) -> list[dict]:
        """Page through an OData $top/$skip listing and return every 'value' row.

        Stops once a page comes back shorter than page_size, rather than trusting an
        @odata.count-style field — that field's exact name isn't confirmed yet, and
        page-length is true regardless of which OData count convention the API uses.

        Uses self._odata_base_url (domain root), not self._client's own base_url
        (which points at /api) — see the class docstring for why they differ.
        """
        items: list[dict] = []
        skip = 0
        url = f"{self._odata_base_url}{path}"
        while True:
            page_params = {**params, "$top": page_size, "$skip": skip}
            response = self._request("GET", url, params=page_params)
            page = response.json().get("value", [])
            items.extend(page)
            if len(page) < page_size:
                return items
            skip += page_size

    def _rest_get_all(self, path: str, params: dict, page_size: int = 40) -> list[dict]:
        """Page through a take/skip listing under {base_url} (not OData) and return every 'value' row.

        Distinct from _odata_get_all(): relative path (uses self._client's own base_url
        directly, since this lives under /api like /login does, not at the domain root),
        and take/skip instead of $top/$skip — confirmed empirically against the real
        endpoint (page/offset/other common names are silently ignored; only this works).
        """
        items: list[dict] = []
        skip = 0
        while True:
            page_params = {**params, "take": page_size, "skip": skip}
            response = self._request("GET", path, params=page_params)
            page = response.json().get("value", [])
            items.extend(page)
            if len(page) < page_size:
                return items
            skip += page_size

    def _rest_odata_get_all(self, path: str, params: dict, page_size: int = 100) -> list[dict]:
        """Page through a $top/$skip listing under {base_url} (not domain root) and return every 'value' row.

        Distinct from _odata_get_all() (domain root) and _rest_get_all() (take/skip):
        /get-orders lives under {base_url} like /login, but takes OData-style $top/$skip
        params like the domain-root endpoints do — confirmed against the real endpoint.
        """
        items: list[dict] = []
        skip = 0
        while True:
            page_params = {**params, "$top": page_size, "$skip": skip}
            response = self._request("GET", path, params=page_params)
            page = response.json().get("value", [])
            items.extend(page)
            if len(page) < page_size:
                return items
            skip += page_size

    def _odata_rows_by_id(self, path: str, ids, select: str) -> dict[int, dict]:
        """Fetch rows by id, chunked. Plain `id eq … or …`, deliberately not `in` or $expand:
        neither is confirmed on this OData server (same caution as list_team_leads())."""
        ids = sorted(set(ids))
        rows: dict[int, dict] = {}
        for start in range(0, len(ids), ODATA_ID_CHUNK):
            chunk = ids[start : start + ODATA_ID_CHUNK]
            id_filter = " or ".join(f"id eq {row_id}" for row_id in chunk)
            for row in self._odata_get_all(path, {"$filter": id_filter, "$select": select}):
                rows[row["id"]] = row
        return rows

    def lookup_order_projects(self, orders: dict[int, int | None]) -> dict[int, OrderProjectInfo]:
        """Task and project for each order, keyed by order id.

        `orders` maps each CRM order id to its source task id (None when the order was not
        created from a task). The project is the task's, falling back to the order's own
        project_id (decided with the user). Raises on any CRM error, so callers can tell
        "no project" (in the result, all None) from "couldn't look it up" (exception).
        """
        tasks = self._odata_rows_by_id(
            "/odata/Tasks", (task_id for task_id in orders.values() if task_id), "id,custom_id,project_id"
        )
        prod_orders = self._odata_rows_by_id("/odata/ProdOrders", orders.keys(), "id,project_id")
        project_ids = {row.get("project_id") for row in [*tasks.values(), *prod_orders.values()]} - {None}
        projects = self._odata_rows_by_id("/odata/Projects", project_ids, "id,custom_id")

        result: dict[int, OrderProjectInfo] = {}
        for order_id, task_id in orders.items():
            task = tasks.get(task_id) if task_id else None
            project_id = (task or {}).get("project_id") or prod_orders.get(order_id, {}).get("project_id")
            project = projects.get(project_id) if project_id else None
            result[order_id] = OrderProjectInfo(
                task_custom_id=str(task["custom_id"]) if task and task.get("custom_id") else None,
                project_crm_id=project_id if project else None,
                project_custom_id=str(project["custom_id"]) if project else None,
            )
        return result

    def find_task(self, custom_id: str, with_text: bool = False) -> TaskRef | None:
        """The task with this number, e.g. "T3139", and its project. None when the CRM has
        no such task; raises when it couldn't be asked. The caller checks the number's
        format — it goes into the filter as is. The title and description are only fetched
        when asked for: a description can be megabytes of pasted images."""
        fields = "id,custom_id,project_id" + (",name,description" if with_text else "")
        rows = self._odata_get_all("/odata/Tasks", {"$filter": f"custom_id eq '{custom_id}'", "$select": fields})
        if not rows:
            return None
        project_id = rows[0].get("project_id")
        project = self._odata_rows_by_id("/odata/Projects", [project_id], "id,custom_id").get(project_id) if project_id else None
        return TaskRef(
            rows[0]["id"], str(rows[0]["custom_id"]), str(project["custom_id"]) if project else None,
            title=rows[0].get("name"), description=html_to_text(rows[0].get("description")),
        )

    def project_id(self, custom_id: str) -> int:
        """The CRM's own id of the project with this number, e.g. "P009"."""
        rows = self._odata_get_all("/odata/Projects", {"$filter": f"custom_id eq '{custom_id}'", "$select": "id,custom_id"})
        if not rows:
            raise RuntimeError(f"the CRM has no project {custom_id}")
        return rows[0]["id"]

    def book_time(self, payload: dict) -> None:
        """POST one time booking, created by the account the tracker logs in with. Raises on
        anything but 2xx (via _request).

        10 s, not the client's 30: someone is waiting on the Deployed click.
        """
        if not self._time_booking_path:
            raise RuntimeError("task_api_time_booking_path is not configured.")
        self._ensure_token()
        if self._crm_user_id is None:
            raise RuntimeError("CRM login response had no user id to book the time as")
        self._request(
            "POST", self._time_booking_path, json={**payload, "user_id_creator": self._crm_user_id}, timeout=10.0
        )

    def day_hours(self, user_id: int, day: str) -> float:
        """Every hour the CRM has for this person (Users.id) on this day, whoever entered it.

        Asked for by type because the CRM requires one, and an entry with both a project and
        a task is in both answers. Not /odata/UserRegisteredTimes: it leaves out the MACHINE
        entries, which are the ones we book (checked on crm.test.local 2026-12-23).
        """
        if not self._time_booking_path:
            raise RuntimeError("task_api_time_booking_path is not configured.")
        entries = {}
        for kind in ("Project", "Task"):
            response = self._request("GET", self._time_booking_path, timeout=10.0, params={
                "user_id": user_id, "date": day, "registerable_type": f"App\\Models\\TaskVisu\\{kind}",
            })
            for row in response.json()["data"]:
                entries[row.get("machine_registered_time_id"), row.get("user_registered_time_id")] = row
        return sum(float(row.get("hours_split") or 0) for row in entries.values())

    def get_task(self, task_id: str) -> TaskInfo | None:
        raise NotImplementedError(
            "Need the real task-lookup endpoint path + response shape from the CRM API "
            "(project_plan.md, Section 12) — auth is wired up and ready to use via self._request()."
        )

    def search_tasks(self, query: str) -> list[TaskInfo]:
        raise NotImplementedError(
            "Need the real task-search endpoint path + response shape from the CRM API."
        )

    def list_users(self) -> list[UserInfo]:
        # Employees are modeled as Machine entities in this system (confirmed by the user).
        # $filter excludes inactive/terminated employees; $select keeps the payload to just
        # the fields we currently use, rather than the full $expand chain in the original example.
        rows = self._odata_get_all(
            "/odata/Machines",
            {
                "$filter": "is_active eq true",
                "$select": "id,custom_id,name,machine_group_id",
                "$orderby": "custom_id asc",
            },
        )
        return [
            UserInfo(
                source_system_id=str(row["custom_id"]),
                name=row["name"],
                machine_group_id=row.get("machine_group_id"),
                crm_machine_id=row["id"],
            )
            for row in rows
        ]

    def list_clients(self) -> list[ClientInfo]:
        # /odata/Customers, domain root like Machines/MachineGroups — confirmed against
        # the real endpoint. Scoped to Active/Potential/Tester customers only
        # (CLIENT_SALES_STATUS_IDS above), same salesStatus/any(...) filter shape
        # confirmed against the real endpoint (not a plain `eq` — salesStatus is a
        # to-many navigation property). The CRM exposes far more per-customer fields
        # (address, contact info, revenue figures, ...) than this app currently needs;
        # only custom_id/name are pulled here, matching what the local Client table
        # stores today (app/models/client.py) — widen $select/ClientInfo if a future
        # feature needs more.
        status_filter = " or ".join(
            f"(salesStatus/any(a:a/id eq {status_id}))" for status_id in CLIENT_SALES_STATUS_IDS
        )
        rows = self._odata_get_all(
            "/odata/Customers",
            {
                "$filter": f"is_active eq true and (({status_filter}))",
                "$select": "custom_id,name",
                "$orderby": "custom_id asc",
            },
        )
        return [
            ClientInfo(source_system_id=str(row["custom_id"]), name=row["name"])
            for row in rows
        ]

    def list_teams(self) -> list[TeamInfo]:
        # Deliberately no is_active filter, unlike list_users(): users.machine_group_id
        # is a raw id with no DB-level FK (see app/models/user.py), but we still want every
        # team a user's machine_group_id could possibly point at to resolve — including
        # ones that have since gone inactive — rather than silently excluding them here.
        rows = self._odata_get_all(
            "/odata/MachineGroups",
            {
                "$select": "id,custom_id,name",
                "$orderby": "custom_id asc",
            },
        )
        return [
            TeamInfo(id=row["id"], source_system_id=str(row["custom_id"]), name=row["name"])
            for row in rows
        ]

    def list_team_leads(self) -> list[TeamLeadInfo]:
        # This is a distinct Users entity from Machines — same underlying people (matched
        # by custom_id), but this feed carries email/username, which Machines doesn't.
        #
        # Team Lead status comes from membership in the "Team Leads" userGroup (custom_id
        # UG-00002), not is_supervisor — is_supervisor is set for QA, HR, Ticketing, and
        # Development Management supervisors too, not just team leads (confirmed by the
        # user, and by inspecting live data: e.g. a user in the "HR Dhaka" userGroup has
        # is_supervisor=true but is not a team lead). $expand pulls in each user's
        # userGroup memberships so we can filter on custom_id client-side — there's no
        # evidence this OData server supports server-side any()/lambda filtering on
        # expanded navigation properties, so this is deliberately client-side rather than
        # a fancier $filter expression.
        rows = self._odata_get_all(
            "/odata/Users",
            {
                "$filter": "is_active eq true",
                "$select": "custom_id,name,email,username",
                "$expand": "userGroup",
            },
        )
        return [
            TeamLeadInfo(
                source_system_id=str(row["custom_id"]),
                name=row["name"],
                email=row.get("email"),
                username=row.get("username"),
            )
            for row in rows
            if any(
                group.get("custom_id") == TEAM_LEAD_USER_GROUP_CUSTOM_ID
                for group in (row.get("userGroup") or [])
            )
        ]

    def list_user_contacts(self) -> list[UserContactInfo]:
        # Same /odata/Users entity as list_team_leads(), but deliberately no is_supervisor
        # filter here — this covers every active person (developers, QA, DevOps, team
        # leads alike), since Machines carries neither email nor username for anyone.
        # This is purely a contact-info backfill; it never touches role — see
        # sync_user_contacts() in app/services/sync.py for why that's kept separate
        # from the supervisor-driven promotion in sync_team_leads().
        rows = self._odata_get_all(
            "/odata/Users",
            {
                "$filter": "is_active eq true",
                "$select": "id,custom_id,name,email,username",
            },
        )
        return [
            UserContactInfo(
                source_system_id=str(row["custom_id"]),
                name=row["name"],
                email=row.get("email"),
                username=row.get("username"),
                crm_user_id=row["id"],
            )
            for row in rows
        ]

    def list_deployable_tasks(self) -> list[DeployableTaskInfo]:
        # /get-orders returns a flat list of operations, already scoped server-side to
        # this team's hall + machine group (name=deployment is sent too, but is no longer
        # relied on as a hard filter — see below). Unlike the earlier /planvisu/orders/list
        # source, there is no nested operations-per-position list here, so the preceding
        # QA/gate operation isn't available at all — this is a flat "currently planned
        # deploy operations" list, not a readiness gate (confirmed with the user after
        # this endpoint switch).
        #
        # We filter to status_plan == "PLANNED" ourselves rather than trust the params
        # alone, since matching client-side is cheap and doesn't depend on the server
        # filter staying exactly as observed.
        rows = self._rest_odata_get_all(
            "/get-orders",
            {
                "halls": self._deployable_hall_id,
                "machineGroups": self._deployable_machine_group_id,
                "active": "true",
                "request_from": "task_view",
                "elapsedTime": "true",
                "name": "deployment",
                "$orderby": "id desc",
                "$count": "true",
            },
        )

        results: list[DeployableTaskInfo] = []
        for row in rows:
            if row.get("status_plan") != "PLANNED":
                continue
            # No longer filtering rows out for not matching a known deploy-operation name —
            # the hall/machineGroup server-side scope plus the PLANNED check above are the
            # only filters now (confirmed with the user: real /get-orders data isn't reliably
            # limited to just "Deployment Test system"/"Deployment Live System", so the old
            # name-based filter was silently dropping legitimate rows). The name is still used
            # to classify test/live when it matches a known pattern; anything else falls back
            # to "unknown" rather than being excluded.
            target = DEPLOY_OPERATION_TARGETS_BY_NAME.get((row.get("name") or "").strip().lower(), "unknown")
            position = row.get("prodOrderPos") or {}
            order = position.get("prodOrder") or {}
            # order.customer is null on most real orders (confirmed against live /get-orders
            # data) — the client only shows up on order.customer for a minority of rows.
            # For the rest, it's one level deeper: order.source.project.customer, since
            # source is the originating CRM task and project is what actually carries the
            # client relationship.
            source = order.get("source") or {}
            project = source.get("project") or {}
            customer = order.get("customer") or project.get("customer") or {}
            item = position.get("item") or {}
            machine = row.get("machine") or {}
            results.append(
                DeployableTaskInfo(
                    operation_id=row["id"],
                    order_id=order["id"],
                    task_id=str(order["custom_id"]),
                    order_name=order.get("name"),
                    client_name=customer.get("name") if customer else None,
                    item_custom_id=item.get("custom_id"),
                    item_name=item.get("name"),
                    pos_id=row.get("pos", ""),
                    target=target,
                    target_status=row.get("status_plan", ""),
                    assigned_developer_custom_id=machine.get("custom_id") if machine else None,
                    assigned_developer_name=machine.get("name") if machine else None,
                    due_date=position.get("due_date"),
                )
            )
        return results

    def list_orders(self, status: str = "active") -> OrdersFetch:
        """Every order in `status` ("active" for the regular sync, "all" for the one-off
        backfill), each with all its positions and their operations.

        Pages by ORDERS_PAGE_SIZE until the number of distinct order ids seen reaches the
        API's @total. Sorted id desc, so an order created mid-run shifts every later page
        by one (a row repeats — deduped here) and one closed mid-run shifts them the other
        way (a row can be missed — the fetch then ends short of @total and reports
        complete=False). An empty page ends the run early; a hard page cap stops an API
        that keeps returning the same rows.
        """
        seen: dict[int, CrmOrderInfo | None] = {}
        total = 0
        totals_agree = True
        skip = 0
        calls = 0
        max_calls = None
        while True:
            response = self._request(
                "GET",
                "/planvisu/orders/list",
                params={
                    "status": status,
                    "plantId": self._plant_id,
                    "sort_by": "id",
                    "sort_dir": "desc",
                    "top": ORDERS_PAGE_SIZE,
                    "skip": skip,
                },
            )
            calls += 1
            payload = response.json()
            page_total = int(payload.get("@total") or 0)
            if max_calls is None:
                total = page_total
                max_calls = total // ORDERS_PAGE_SIZE + 5
            elif page_total != total:
                # The list changed under us (an order created, reopened or closed). Any
                # row inserted mid-list pushes a real row past the page we'd stop on, so
                # the count alone can't prove nothing was missed: report incomplete and
                # let the next run (5 minutes later) close what's really gone.
                totals_agree = False
            page = payload.get("value") or []
            for row in page:
                if row["id"] in seen:
                    continue
                # A closed row under status=active is still one of @total, so it's
                # recorded as seen (None) — otherwise skipping it would make every
                # fetch that meets one look incomplete.
                if status == "active" and row.get("is_closed"):
                    seen[row["id"]] = None
                else:
                    seen[row["id"]] = _order_info(row)
            # Stop on a short page (the end of the list), not on reaching the count — a
            # row pushed down by a mid-run insert is still on the next page.
            if len(page) < ORDERS_PAGE_SIZE or calls >= max_calls:
                break
            skip += ORDERS_PAGE_SIZE

        orders = [order for order in seen.values() if order is not None]
        # total == 0 is never "complete": see test_list_orders_treats_an_empty_total_as_incomplete.
        return OrdersFetch(orders=orders, total=total, complete=total > 0 and totals_agree and len(seen) >= total)
