import json

import httpx
import pytest

from app.config import Settings
from app.services.task_source import (
    ClientInfo,
    InHouseTaskSourceProvider,
    TeamInfo,
    TeamLeadInfo,
    UserContactInfo,
    UserInfo,
)


def _make_provider(handler, token_store=None):
    settings = Settings(
        task_api_base_url="http://crm.test.local/api",
        task_api_username="ahamad",
        task_api_password="placeholder",
    )
    client = httpx.Client(base_url=settings.task_api_base_url, transport=httpx.MockTransport(handler))
    return InHouseTaskSourceProvider(settings, client=client, token_store=token_store)


def test_login_extracts_token_from_real_response_shape():
    def handler(request):
        assert request.url.path == "/api/login"
        assert json.loads(request.content) == {
            "username": "ahamad",
            "password": "placeholder",
            "ignorePermissions": True,
        }
        return httpx.Response(
            200,
            json={
                "user": {
                    "id": 59,
                    "custom_id": "101088",
                    "username": "ahamad",
                    "name": "Rajib Ahamad",
                    "permissions": [],
                    "machine_id": None,
                },
                "token": "1|fake-token-for-tests",
            },
        )

    provider = _make_provider(handler)
    assert provider._login() == "1|fake-token-for-tests"


def test_login_missing_token_field_raises_with_helpful_message():
    def handler(request):
        return httpx.Response(200, json={"unexpected": "shape"})

    provider = _make_provider(handler)
    with pytest.raises(RuntimeError, match="no top-level 'token' field"):
        provider._login()


def test_request_authenticates_lazily_and_sends_bearer_header():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        assert request.headers["authorization"] == "Bearer tok-1"
        return httpx.Response(200, json={"ok": True})

    provider = _make_provider(handler)
    response = provider._request("GET", "/some-resource")
    assert response.json() == {"ok": True}


def test_request_reauthenticates_once_on_401_then_succeeds():
    calls = {"login": 0, "data": 0}

    def handler(request):
        if request.url.path == "/api/login":
            calls["login"] += 1
            token = "tok-1" if calls["login"] == 1 else "tok-2"
            return httpx.Response(200, json={"token": token})
        calls["data"] += 1
        if request.headers["authorization"] == "Bearer tok-1":
            return httpx.Response(401, json={"error": "token expired"})
        return httpx.Response(200, json={"ok": True})

    provider = _make_provider(handler)
    response = provider._request("GET", "/some-resource")

    assert response.json() == {"ok": True}
    assert calls["login"] == 2
    assert calls["data"] == 2


class FakeTokenStore:
    def __init__(self, saved=None):
        self.saved = saved

    def load(self):
        return self.saved

    def save(self, token, crm_user_id):
        self.saved = (token, crm_user_id)


def _crm_like_handler(valid_token, calls, data_response=None):
    """Answers like the real CRM (checked 2026-12-23): a bad token is a 401 only when the
    request accepts JSON, and a 403 "Unauthorized" otherwise."""

    def handler(request):
        if request.url.path == "/api/login":
            calls.append("login")
            return httpx.Response(201, json={"token": valid_token, "user": {"id": 59}})
        calls.append("data")
        if request.headers["authorization"] != f"Bearer {valid_token}":
            wants_json = request.headers["accept"] == "application/json"
            return httpx.Response(401 if wants_json else 403, json="Unauthorized")
        return data_response or httpx.Response(200, json={"ok": True})

    return handler


def test_a_new_login_is_saved_with_the_account_id():
    calls, store = [], FakeTokenStore()

    _make_provider(_crm_like_handler("tok-1", calls), store)._request("GET", "/some-resource")

    assert calls == ["login", "data"]
    assert store.saved == ("tok-1", 59)


def test_a_saved_token_is_used_without_logging_in():
    calls = []
    provider = _make_provider(_crm_like_handler("tok-1", calls), FakeTokenStore(("tok-1", 59)))

    assert provider._request("GET", "/some-resource").json() == {"ok": True}
    assert calls == ["data"]
    assert provider._crm_user_id == 59


def test_an_expired_saved_token_is_replaced_by_one_new_login():
    calls, store = [], FakeTokenStore(("old", 59))

    response = _make_provider(_crm_like_handler("tok-2", calls), store)._request("GET", "/some-resource")

    assert response.json() == {"ok": True}
    assert calls == ["data", "login", "data"]
    assert store.saved == ("tok-2", 59)


@pytest.mark.parametrize("status", [403, 422, 500])
def test_other_errors_do_not_trigger_a_new_login(status):
    # Repeating a booking that failed for another reason could book it twice.
    calls = []
    handler = _crm_like_handler("tok-1", calls, httpx.Response(status, json={"message": "no"}))

    with pytest.raises(httpx.HTTPStatusError):
        _make_provider(handler, FakeTokenStore(("tok-1", 59)))._request("POST", "/some-resource")

    assert calls == ["data"]


def test_odata_get_all_pages_until_a_short_page_is_returned():
    # 5 total rows, page_size=2 -> pages of 2, 2, 1 across $skip=0,2,4
    all_rows = [{"id": i} for i in range(5)]

    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        skip = int(request.url.params["$skip"])
        top = int(request.url.params["$top"])
        page = all_rows[skip : skip + top]
        return httpx.Response(200, json={"value": page})

    provider = _make_provider(handler)
    rows = provider._odata_get_all("/odata/Whatever", {}, page_size=2)
    assert rows == all_rows


def test_list_users_filters_active_and_maps_machine_fields():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        # OData lives at the domain root, NOT under /api — see task_source.py's docstring.
        assert str(request.url).startswith("http://crm.test.local/odata/Machines")
        assert request.url.path == "/odata/Machines"
        params = request.url.params
        assert params["$filter"] == "is_active eq true"
        assert params["$select"] == "id,custom_id,name,machine_group_id"
        assert params["$orderby"] == "custom_id asc"
        return httpx.Response(
            200,
            json={
                "value": [
                    {"id": 37, "custom_id": "101088", "name": "Rajib Ahamad", "machine_group_id": 4},
                    {"id": 38, "custom_id": "101099", "name": "Farhan Ahmed", "machine_group_id": None},
                ]
            },
        )

    provider = _make_provider(handler)
    users = provider.list_users()

    assert users == [
        UserInfo(source_system_id="101088", name="Rajib Ahamad", machine_group_id=4, crm_machine_id=37),
        UserInfo(source_system_id="101099", name="Farhan Ahmed", machine_group_id=None, crm_machine_id=38),
    ]


def test_list_teams_has_no_is_active_filter_and_maps_group_fields():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        assert request.url.path == "/odata/MachineGroups"
        params = request.url.params
        # Unlike list_users(), no $filter here — see task_source.py's list_teams() comment.
        assert "$filter" not in params
        assert params["$select"] == "id,custom_id,name"
        return httpx.Response(
            200,
            json={
                "value": [
                    {"id": 1, "custom_id": "MG-00001", "name": "Team QA"},
                    {"id": 3, "custom_id": "MG-00003", "name": "Developer"},
                ]
            },
        )

    provider = _make_provider(handler)
    teams = provider.list_teams()

    assert teams == [
        TeamInfo(id=1, source_system_id="MG-00001", name="Team QA"),
        TeamInfo(id=3, source_system_id="MG-00003", name="Developer"),
    ]


def test_list_clients_filters_active_potential_tester_and_maps_customer_fields():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        # OData lives at the domain root, NOT under /api — same as Machines/MachineGroups.
        assert str(request.url).startswith("http://crm.test.local/odata/Customers")
        assert request.url.path == "/odata/Customers"
        params = request.url.params
        assert params["$filter"] == (
            "is_active eq true and "
            "(((salesStatus/any(a:a/id eq 14)) or (salesStatus/any(a:a/id eq 7)) or "
            "(salesStatus/any(a:a/id eq 24)) or (salesStatus/any(a:a/id eq 50)) or "
            "(salesStatus/any(a:a/id eq 51))))"
        )
        assert params["$select"] == "custom_id,name"
        assert params["$orderby"] == "custom_id asc"
        return httpx.Response(
            200,
            json={
                "value": [
                    {"custom_id": "C-00001", "name": "Intercable (ICT)"},
                    {"custom_id": "C-00002", "name": "Schertech GmbH"},
                ]
            },
        )

    provider = _make_provider(handler)
    clients = provider.list_clients()

    assert clients == [
        ClientInfo(source_system_id="C-00001", name="Intercable (ICT)"),
        ClientInfo(source_system_id="C-00002", name="Schertech GmbH"),
    ]


def test_list_team_leads_filters_by_team_leads_usergroup_membership():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        # /odata/Users is a distinct entity from /odata/Machines, matched by custom_id.
        assert request.url.path == "/odata/Users"
        params = request.url.params
        # No is_supervisor filter — that flag also covers QA/HR/Ticketing/Dev-management
        # supervisors who aren't team leads. userGroup is expanded so membership in the
        # "Team Leads" group (custom_id UG-00002) can be checked client-side instead.
        assert params["$filter"] == "is_active eq true"
        assert params["$select"] == "custom_id,name,email,username"
        assert params["$expand"] == "userGroup"
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "custom_id": "101088",
                        "name": "Rajib Ahamad",
                        "email": "rahamad@schertech.com",
                        "username": "ahamad",
                        "userGroup": [{"custom_id": "UG-00002", "name": "Team Leads"}],
                    },
                    # Supervisor of a different userGroup — must NOT be treated as a team
                    # lead just because is_supervisor would have been true for them.
                    {
                        "custom_id": "101009",
                        "name": "Hally Harald Gomes",
                        "email": "gharald@schertech.com",
                        "username": "gomes",
                        "userGroup": [{"custom_id": "UG-00004", "name": "HR Dhaka"}],
                    },
                    # No userGroup at all — must not blow up on a missing/empty list.
                    {
                        "custom_id": "101003",
                        "name": "Biprojit Roy",
                        "email": "bproy@schertech.com",
                        "username": "biprojit",
                        "userGroup": [],
                    },
                ]
            },
        )

    provider = _make_provider(handler)
    leads = provider.list_team_leads()

    assert leads == [
        TeamLeadInfo(source_system_id="101088", name="Rajib Ahamad", email="rahamad@schertech.com", username="ahamad")
    ]


def test_list_user_contacts_covers_everyone_active_with_no_supervisor_filter():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        assert request.url.path == "/odata/Users"
        params = request.url.params
        # Deliberately broader than list_team_leads() — no is_supervisor filter, since
        # this backfills contact info for every active person, not just supervisors.
        assert params["$filter"] == "is_active eq true"
        assert params["$select"] == "id,custom_id,name,email,username"
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": 123,
                        "custom_id": "101003",
                        "name": "Biprojit Roy",
                        "email": "bproy@schertech.com",
                        "username": "biprojit",
                    },
                ]
            },
        )

    provider = _make_provider(handler)
    contacts = provider.list_user_contacts()

    assert contacts == [
        UserContactInfo(source_system_id="101003", name="Biprojit Roy", email="bproy@schertech.com", username="biprojit", crm_user_id=123)
    ]


def test_rest_get_all_pages_via_take_skip_not_odata_style():
    all_rows = [{"id": i} for i in range(5)]

    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        # take/skip, not $top/$skip — this endpoint ignores OData-style params entirely.
        skip = int(request.url.params["skip"])
        take = int(request.url.params["take"])
        page = all_rows[skip : skip + take]
        return httpx.Response(200, json={"value": page, "@count": len(all_rows), "@total": len(all_rows)})

    provider = _make_provider(handler)
    rows = provider._rest_get_all("/planvisu/orders/list", {"status": "all"}, page_size=2)
    assert rows == all_rows


def _deployable_row(
    op_id,
    name,
    status_plan,
    order_id,
    task_id,
    pos="0040",
    order_name=None,
    customer_name=None,
    project_customer_name=None,
    item_custom_id=None,
    item_name=None,
    machine_custom_id=None,
    machine_name=None,
    due_date=None,
):
    return {
        "id": op_id,
        "name": name,
        "pos": pos,
        "status_plan": status_plan,
        "machine": ({"custom_id": machine_custom_id, "name": machine_name} if machine_custom_id else None),
        "prodOrderPos": {
            "due_date": due_date,
            "item": {"custom_id": item_custom_id, "name": item_name},
            "prodOrder": {
                "id": order_id,
                "custom_id": task_id,
                "name": order_name,
                "customer": {"name": customer_name} if customer_name else None,
                "source": {
                    "project": {"customer": {"name": project_customer_name}} if project_customer_name else None,
                },
            },
        },
    }


def test_list_deployable_tasks_extracts_planned_deploy_operations_by_name():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        assert request.url.path == "/api/get-orders"
        params = request.url.params
        assert params["halls"] == "5"
        assert params["machineGroups"] == "13"
        assert params["name"] == "deployment"
        return httpx.Response(
            200,
            json={
                "value": [
                    # pos deliberately not "0040" — matching must go by name, not by pos.
                    _deployable_row(
                        2060,
                        "Deployment Test system",
                        "PLANNED",
                        order_id=552,
                        task_id="PR-03045",
                        pos="0041",
                        order_name="Some order",
                        customer_name="VolaPlast GmbH & Co. KG",
                        item_custom_id="ReportV",
                        item_name="ReportVisu",
                        machine_custom_id="101088",
                        machine_name="Rajib Ahamad",
                        due_date="2026-08-04 00:00:00",
                    ),
                    _deployable_row(
                        2062,
                        "Deployment Live System",
                        "PLANNED",
                        order_id=552,
                        task_id="PR-03045",
                        pos="0061",
                        machine_custom_id="101088",
                        machine_name="Rajib Ahamad",
                    ),
                ],
                "@count": 2,
            },
        )

    provider = _make_provider(handler)
    tasks = provider.list_deployable_tasks()

    assert len(tasks) == 2
    test_task = next(t for t in tasks if t.target == "test")
    live_task = next(t for t in tasks if t.target == "live")

    assert test_task.operation_id == 2060
    assert test_task.order_id == 552
    assert test_task.task_id == "PR-03045"
    assert test_task.client_name == "VolaPlast GmbH & Co. KG"
    assert test_task.item_name == "ReportVisu"
    assert test_task.assigned_developer_custom_id == "101088"
    assert test_task.pos_id == "0041"  # informational only — not "0040"
    assert test_task.target_status == "PLANNED"

    assert live_task.operation_id == 2062
    assert live_task.pos_id == "0061"


def test_list_deployable_tasks_falls_back_to_source_project_customer():
    # Confirmed against the real /get-orders payload: order.customer is null on most
    # real orders — the client only shows up on order.source.project.customer instead.
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        return httpx.Response(
            200,
            json={
                "value": [
                    _deployable_row(
                        1811,
                        "Deployment Test system",
                        "PLANNED",
                        order_id=514,
                        task_id="PR-03007",
                        customer_name=None,
                        project_customer_name="AGVS Aluminium Werke GmbH Villingen",
                    ),
                ],
                "@count": 1,
            },
        )

    provider = _make_provider(handler)
    tasks = provider.list_deployable_tasks()

    assert len(tasks) == 1
    assert tasks[0].client_name == "AGVS Aluminium Werke GmbH Villingen"


def test_list_deployable_tasks_skips_operations_that_are_not_planned():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        return httpx.Response(
            200,
            json={
                "value": [
                    _deployable_row(
                        2064, "Deployment Test system", "IN_PRODUCTION", order_id=553, task_id="PR-03046"
                    ),
                ],
                "@count": 1,
            },
        )

    provider = _make_provider(handler)
    assert provider.list_deployable_tasks() == []


def test_list_deployable_tasks_keeps_rows_not_named_a_deploy_operation():
    # The name-based test/live filter was removed (confirmed with the user: real
    # /get-orders data isn't reliably limited to just "Deployment Test system"/
    # "Deployment Live System", so it was silently dropping legitimate rows) — the
    # hall/machineGroup server-side scope plus the PLANNED check are the only filters
    # now. A non-matching name still comes through, just with target="unknown".
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        return httpx.Response(
            200,
            json={
                "value": [
                    _deployable_row(2051, "QualiVisu Internal - WP1", "PLANNED", order_id=551, task_id="PR-03044"),
                ],
                "@count": 1,
            },
        )

    provider = _make_provider(handler)
    results = provider.list_deployable_tasks()
    assert len(results) == 1
    assert results[0].target == "unknown"


def test_list_deployable_tasks_handles_missing_customer_and_machine():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        return httpx.Response(
            200,
            json={
                "value": [
                    _deployable_row(2070, "Deployment Test system", "PLANNED", order_id=554, task_id="PR-03047"),
                ],
                "@count": 1,
            },
        )

    provider = _make_provider(handler)
    tasks = provider.list_deployable_tasks()

    assert len(tasks) == 1
    assert tasks[0].client_name is None
    assert tasks[0].assigned_developer_custom_id is None
    assert tasks[0].assigned_developer_name is None


# --- list_orders(): /planvisu/orders/list (docs/superpowers/specs/2026-11-18-crm-orders-import-design.md)


def _order_row(order_id, *, is_closed=False, customer=True, positions=None):
    return {
        "id": order_id,
        "custom_id": f"PR-{order_id:05d}",
        "name": None,
        "is_closed": is_closed,
        "customer": {"id": 3083, "name": "SCT Technology GmbH"} if customer else None,
        "source_type": "App\\Models\\TaskVisu\\Task",
        "source_id": 4523,
        "positions": positions
        if positions is not None
        else [
            {
                "id": order_id * 10,
                "pos": "10",
                "quantity": 8,
                "due_date": "2026-12-10 00:00:00",
                "status": "PLANNED",
                "status_plan": "PLANNED",
                "item": {"id": 3, "custom_id": "BaseV", "name": "BaseVisu"},
                "operations": [
                    {
                        "id": order_id * 100,
                        "pos": "0020",
                        "name": "Development & QA gate 1",
                        "status": "SUSPENDED",
                        "start": "2026-11-18 10:10:00",
                        "end": "2026-11-19 12:10:00",
                        "machine": {
                            "id": 43,
                            "custom_id": "102027",
                            "name": "Md. Golam Mostafa",
                            "machineGroup": {"id": 7, "custom_id": "MG-00007", "name": "Team Shakib"},
                        },
                    }
                ],
            }
        ],
    }


def _orders_handler(pages_by_skip, total, calls):
    """Answers /api/login, and /api/planvisu/orders/list from pages_by_skip (skip -> list of
    order ids or full rows). Records every list request's query params into `calls`."""

    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "1|t"})
        assert request.url.path == "/api/planvisu/orders/list"
        params = dict(request.url.params)
        calls.append(params)
        rows = pages_by_skip.get(int(params["skip"]), [])
        rows = [_order_row(r) if isinstance(r, int) else r for r in rows]
        return httpx.Response(200, json={"value": rows, "@count": total, "@total": total})

    return handler


def test_list_orders_sends_planvisu_params():
    calls = []
    provider = _make_provider(_orders_handler({0: [1]}, 1, calls))
    provider.list_orders()
    assert calls[0] == {
        "status": "active",
        "plantId": "1",
        "sort_by": "id",
        "sort_dir": "desc",
        "top": "40",
        "skip": "0",
    }


def test_list_orders_pages_by_40_until_total():
    ids = list(range(103, 0, -1))
    pages = {0: ids[:40], 40: ids[40:80], 80: ids[80:]}
    calls = []
    fetch = _make_provider(_orders_handler(pages, 103, calls)).list_orders()
    assert [c["skip"] for c in calls] == ["0", "40", "80"]
    assert len(fetch.orders) == 103
    assert fetch.total == 103
    assert fetch.complete is True


def test_list_orders_dedupes_rows_repeated_across_pages(monkeypatch):
    # A new order created mid-run shifts every id-desc page by one, so the next page
    # repeats the previous page's last row.
    monkeypatch.setattr("app.services.task_source.ORDERS_PAGE_SIZE", 2)
    calls = []
    fetch = _make_provider(_orders_handler({0: [3, 2], 2: [2, 1]}, 3, calls)).list_orders()
    assert [o.id for o in fetch.orders] == [3, 2, 1]
    assert fetch.complete is True


def test_list_orders_stops_on_empty_page_and_reports_incomplete():
    calls = []
    fetch = _make_provider(_orders_handler({0: [5, 4]}, 5, calls)).list_orders()
    assert [o.id for o in fetch.orders] == [5, 4]
    assert fetch.complete is False


def test_list_orders_page_cap_stops_a_runaway_api(monkeypatch):
    monkeypatch.setattr("app.services.task_source.ORDERS_PAGE_SIZE", 2)
    calls = []
    same_two = {skip: [2, 1] for skip in range(0, 1000, 2)}
    fetch = _make_provider(_orders_handler(same_two, 10, calls)).list_orders()
    assert len(calls) <= 10 // 2 + 5
    assert fetch.complete is False


def test_list_orders_active_skips_closed_orders():
    rows = [_order_row(2), _order_row(1, is_closed=True)]
    active = _make_provider(_orders_handler({0: rows}, 2, [])).list_orders()
    assert [o.id for o in active.orders] == [2]
    assert active.complete is True  # the skipped closed row still counts toward @total

    everything = _make_provider(_orders_handler({0: rows}, 2, [])).list_orders(status="all")
    assert [o.id for o in everything.orders] == [2, 1]
    assert everything.orders[1].is_closed is True


def test_list_orders_maps_nested_fields():
    rows = [_order_row(1616), _order_row(1617, customer=False)]
    fetch = _make_provider(_orders_handler({0: rows}, 2, [])).list_orders()
    order = fetch.orders[0]
    assert (order.id, order.custom_id, order.customer_crm_id, order.customer_name) == (
        1616,
        "PR-01616",
        3083,
        "SCT Technology GmbH",
    )
    assert (order.source_type, order.source_id, order.is_closed) == ("App\\Models\\TaskVisu\\Task", 4523, False)
    position = order.positions[0]
    assert (position.id, position.pos, position.item_crm_id, position.item_custom_id, position.item_name) == (
        16160,
        "10",
        3,
        "BaseV",
        "BaseVisu",
    )
    assert (position.quantity, position.due_date, position.status, position.status_plan) == (
        8,
        "2026-12-10 00:00:00",
        "PLANNED",
        "PLANNED",
    )
    assert position.operations == [
        {
            "id": 161600,
            "pos": "0020",
            "name": "Development & QA gate 1",
            "status": "SUSPENDED",
            "start": "2026-11-18 10:10:00",
            "end": "2026-11-19 12:10:00",
            "machine_custom_id": "102027",
            "machine_name": "Md. Golam Mostafa",
            "machine_group_name": "Team Shakib",
        }
    ]
    assert fetch.orders[1].customer_crm_id is None
    assert fetch.orders[1].customer_name is None


def test_list_orders_treats_an_empty_total_as_incomplete():
    # A wrong plantId or a CRM hiccup answering @total=0 must never look like "every order
    # closed" — sync_crm_orders() would then close everything we hold.
    fetch = _make_provider(_orders_handler({}, 0, [])).list_orders()
    assert fetch.orders == []
    assert fetch.complete is False


def test_list_orders_is_incomplete_when_an_order_appears_mid_list_during_the_run(monkeypatch):
    # Reviewer repro: list [10, 8, 6, 4], @total 4. After page 1, order 7 is reopened and
    # lands mid-list, pushing 4 off the last page. Counting alone reaches 4 ([10, 8, 7, 6])
    # and would call it complete — and the sync would then close order 4, which is open.
    monkeypatch.setattr("app.services.task_source.ORDERS_PAGE_SIZE", 2)
    state = {"calls": 0}

    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "1|t"})
        state["calls"] += 1
        listing, total = ([10, 8, 6, 4], 4) if state["calls"] == 1 else ([10, 8, 7, 6, 4], 5)
        skip = int(request.url.params["skip"])
        rows = [_order_row(i) for i in listing[skip : skip + 2]]
        return httpx.Response(200, json={"value": rows, "@count": total, "@total": total})

    fetch = _make_provider(handler).list_orders()
    assert fetch.complete is False


# --- task/project lookup + time booking (docs/superpowers/specs/2026-12-13-crm-time-booking-design.md)

from app.services.task_source import OrderProjectInfo  # noqa: E402


def _odata_rows_by_id(request, rows):
    # Serves `$filter=id eq 1 or id eq 2` lookups from a dict of rows keyed by id.
    wanted = {int(part.split(" eq ")[1]) for part in request.url.params["$filter"].split(" or ")}
    return httpx.Response(200, json={"value": [row for row_id, row in rows.items() if row_id in wanted]})


def test_lookup_order_projects_prefers_the_task_project_and_falls_back_to_the_order():
    calls = []

    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        calls.append((request.url.path, request.url.params["$select"]))
        if request.url.path == "/odata/Tasks":
            return _odata_rows_by_id(request, {4523: {"id": 4523, "custom_id": "T-4523", "project_id": 9}})
        if request.url.path == "/odata/ProdOrders":
            return _odata_rows_by_id(
                request, {1: {"id": 1, "project_id": 5}, 2: {"id": 2, "project_id": 5}, 3: {"id": 3, "project_id": None}}
            )
        if request.url.path == "/odata/Projects":
            return _odata_rows_by_id(request, {9: {"id": 9, "custom_id": "P106"}, 5: {"id": 5, "custom_id": "P007"}})
        raise AssertionError(f"unexpected call {request.url}")

    provider = _make_provider(handler)
    result = provider.lookup_order_projects({1: 4523, 2: None, 3: None})

    assert result == {
        1: OrderProjectInfo(task_custom_id="T-4523", project_crm_id=9, project_custom_id="P106"),
        2: OrderProjectInfo(task_custom_id=None, project_crm_id=5, project_custom_id="P007"),
        # Looked up fine, the CRM just has no project for it — still in the result.
        3: OrderProjectInfo(task_custom_id=None, project_crm_id=None, project_custom_id=None),
    }
    assert calls == [
        ("/odata/Tasks", "id,custom_id,project_id"),
        ("/odata/ProdOrders", "id,project_id"),
        ("/odata/Projects", "id,custom_id"),
    ]


def test_lookup_order_projects_chunks_long_id_lists():
    filters = []

    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        if request.url.path == "/odata/ProdOrders":
            filters.append(request.url.params["$filter"])
        return httpx.Response(200, json={"value": []})

    provider = _make_provider(handler)
    provider.lookup_order_projects({order_id: None for order_id in range(1, 42)})

    assert len(filters) == 2
    assert filters[0].startswith("id eq 1 or id eq 2 or ")
    assert filters[1] == "id eq 41"


def test_lookup_order_projects_raises_when_the_crm_fails():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        return httpx.Response(500, json={"message": "boom"})

    provider = _make_provider(handler)
    with pytest.raises(httpx.HTTPStatusError):
        provider.lookup_order_projects({1: 4523})


def _make_booking_provider(handler):
    settings = Settings(
        task_api_base_url="http://crm.test.local/api",
        task_api_username="ahamad",
        task_api_password="placeholder",
        task_api_time_booking_path="/time-visu/registered-times",
    )
    client = httpx.Client(base_url=settings.task_api_base_url, transport=httpx.MockTransport(handler))
    return InHouseTaskSourceProvider(settings, client=client)


BOOKING = {
    "hours_split": 1.75,
    "user_id": 123,
    "machine_id": 37,
    "project_id": 130,
    "registerable_id": 130,
    "registerable_type": "App\\Models\\TaskVisu\\Project",
    "registered_times_type": "EMPLOYEE_MACHINE",
    "standard_value_key_activity_type_id": "1",
    "task_id": None,
    "prod_order_pos_operation_id": None,
    "date": "2026-12-23",
    "comment": "Deployment request #1 (PR-04100, Live) from DevOps",
}


def test_book_time_posts_the_payload_with_the_bearer_token_and_a_short_timeout():
    seen = {}

    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1", "user": {"id": 59}})
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["auth"] = request.headers["Authorization"]
        seen["accept"] = request.headers["Accept"]
        seen["body"] = json.loads(request.content)
        seen["timeout"] = request.extensions["timeout"]["read"]
        return httpx.Response(201, json={"message": "ok"})

    _make_booking_provider(handler).book_time(BOOKING)

    assert seen == {
        "method": "POST",
        "path": "/api/time-visu/registered-times",
        "auth": "Bearer tok-1",
        "accept": "application/json",
        "body": {**BOOKING, "user_id_creator": 59},
        "timeout": 10.0,
    }


def test_book_time_raises_on_a_rejected_booking():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1", "user": {"id": 59}})
        return httpx.Response(422, json={"message": "Unknown project"})

    with pytest.raises(httpx.HTTPStatusError):
        _make_booking_provider(handler).book_time(BOOKING)


def test_book_time_refuses_to_send_without_a_creator_id():
    def handler(request):
        assert request.url.path == "/api/login", "nothing may be booked without a creator"
        return httpx.Response(200, json={"token": "tok-1"})

    with pytest.raises(RuntimeError, match="user id"):
        _make_booking_provider(handler).book_time(BOOKING)


def test_project_id_looks_up_the_crm_id_by_project_number():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        assert request.url.path == "/odata/Projects"
        assert request.url.params["$filter"] == "custom_id eq 'P009'"
        return httpx.Response(200, json={"value": [{"id": 9, "custom_id": "P009"}]})

    assert _make_provider(handler).project_id("P009") == 9


def test_project_id_names_the_project_the_crm_does_not_have():
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        return httpx.Response(200, json={"value": []})

    with pytest.raises(RuntimeError, match="no project P999"):
        _make_provider(handler).project_id("P999")


@pytest.mark.parametrize("with_text", [False, True])
def test_find_task_reads_the_project_and_only_on_request_the_text(with_text):
    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        if request.url.path == "/odata/Projects":
            return httpx.Response(200, json={"value": [{"id": 69, "custom_id": "P069"}]})
        assert request.url.params["$filter"] == "custom_id eq 'T3134'"
        fields = request.url.params["$select"].split(",")
        assert ("description" in fields) == with_text
        row = {"id": 3525, "custom_id": "T3134", "project_id": 69, "name": "PersonalVisu", "description": "<p>A</p><p>B</p>"}
        return httpx.Response(200, json={"value": [{field: row[field] for field in fields}]})

    task = _make_provider(handler).find_task("T3134", with_text=with_text)
    assert (task.id, task.custom_id, task.project_custom_id) == (3525, "T3134", "P069")
    assert (task.title, task.description) == (("PersonalVisu", "A\nB") if with_text else (None, None))


def test_day_hours_adds_project_and_task_entries_once():
    """The CRM lists entries by type, and gives one that has both in both lists."""
    lists = {
        "App\\Models\\TaskVisu\\Project": [
            {"machine_registered_time_id": 1, "user_registered_time_id": None, "hours_split": 2.25},
            {"machine_registered_time_id": 2, "user_registered_time_id": None, "hours_split": "0.5"},
        ],
        "App\\Models\\TaskVisu\\Task": [
            {"machine_registered_time_id": 2, "user_registered_time_id": None, "hours_split": "0.5"},
            {"machine_registered_time_id": None, "user_registered_time_id": 2, "hours_split": 1},
        ],
    }

    def handler(request):
        if request.url.path == "/api/login":
            return httpx.Response(200, json={"token": "tok-1"})
        assert request.url.path == "/api/time-visu/registered-times" and request.method == "GET"
        assert (request.url.params["user_id"], request.url.params["date"]) == ("123", "2026-12-23")
        return httpx.Response(200, json={"data": lists[request.url.params["registerable_type"]]})

    provider = _make_provider(handler)
    provider._time_booking_path = "/time-visu/registered-times"
    assert provider.day_hours(123, "2026-12-23") == 3.75
