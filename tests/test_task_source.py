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


def _make_provider(handler):
    settings = Settings(
        task_api_base_url="http://crm.test.local/api",
        task_api_username="ahamad",
        task_api_password="placeholder",
    )
    client = httpx.Client(base_url=settings.task_api_base_url, transport=httpx.MockTransport(handler))
    return InHouseTaskSourceProvider(settings, client=client)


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
        assert params["$select"] == "custom_id,name,machine_group_id"
        assert params["$orderby"] == "custom_id asc"
        return httpx.Response(
            200,
            json={
                "value": [
                    {"custom_id": "101088", "name": "Rajib Ahamad", "machine_group_id": 4},
                    {"custom_id": "101099", "name": "Farhan Ahmed", "machine_group_id": None},
                ]
            },
        )

    provider = _make_provider(handler)
    users = provider.list_users()

    assert users == [
        UserInfo(source_system_id="101088", name="Rajib Ahamad", machine_group_id=4),
        UserInfo(source_system_id="101099", name="Farhan Ahmed", machine_group_id=None),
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
        assert params["$select"] == "custom_id,name,email,username"
        return httpx.Response(
            200,
            json={
                "value": [
                    {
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
        UserContactInfo(source_system_id="101003", name="Biprojit Roy", email="bproy@schertech.com", username="biprojit")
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
