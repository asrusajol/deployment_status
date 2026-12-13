import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — registers all models on Base.metadata
from app.config import get_settings
from app.database import Base
from app.models.bitbucket_main_branch_status import BitbucketMainBranchStatus
from app.models.client import Client
from app.models.client_system_url import ClientSystemUrl
from app.models.client_version_status import ClientVersionStatus
from app.models.crm_order import CrmOrder, CrmOrderPosition
from app.models.deployment_execution import DeploymentExecution, ExecutionStatus
from app.models.deployment_request import DeploymentEnvironment, DeploymentRequest, RequestStatus, RequestType
from app.models.request_return import RequestReturn
from app.models.user import User, UserRole
from app.services.dashboard import current_deployment_status, deployment_history
from tests.conftest import DEFAULT_TEST_PASSWORD, login_as, make_user

# Matches whatever machine_group_id the app is actually configured to treat as "the
# deploy team" (task_api_deployable_machine_group_id, default 13 / "Team Rajib") — this
# is who's allowed to deploy (require_deploy_team_member), a *different* axis from who's
# allowed to approve (can_approve_deployment_request, which follows the REQUESTER's own
# team instead — see the real bug this was fixed for: a team lead of an unrelated team
# couldn't approve their own team's request because approval was wrongly scoped to this
# one team too). Pulled from settings rather than hardcoded so these tests can't
# silently drift from app/auth.py.
DEPLOY_TEAM_MACHINE_GROUP_ID = get_settings().task_api_deployable_machine_group_id
# Deliberately far from DEPLOY_TEAM_MACHINE_GROUP_ID so tests can't accidentally collide
# with it regardless of what that setting's default happens to be.
REQUESTER_TEAM_MACHINE_GROUP_ID = DEPLOY_TEAM_MACHINE_GROUP_ID + 1000


@pytest.fixture()
def db_session():
    """Standalone in-memory DB for unit-testing current_deployment_status() directly,
    without going through the HTTP layer (same pattern as tests/test_reports.py)."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _completed_request(db, *, client_id, environment, git_branch, commit_hash, requester_id, completed_at):
    request = DeploymentRequest(
        task_id="PR-1",
        client_id=client_id,
        environment=environment,
        git_branch=git_branch,
        commit_hash=commit_hash,
        requested_by=requester_id,
        status=RequestStatus.completed,
        created_at=completed_at - timedelta(hours=1),
    )
    db.add(request)
    db.flush()
    db.add(
        DeploymentExecution(
            request_id=request.id,
            executed_by=requester_id,
            claimed_at=completed_at,
            started_at=completed_at,
            completed_at=completed_at,
            status=ExecutionStatus.completed,
        )
    )
    return request


def _add_position(
    session,
    *,
    id,
    task_id,
    client_name,
    item_name="Some Item",
    pos="10",
    order_closed=False,
    is_active=True,
    status="PLANNED",
    is_finished=False,
):
    """Seed one CRM order position — what the Task ID picker offers since the switch to
    the /planvisu/orders/list import. Positions sharing a task_id share one CrmOrder
    (tracked on session.info, since the `web` session doesn't autoflush)."""
    orders = session.info.setdefault("crm_orders", {})
    order = orders.get(task_id)
    if order is None:
        order = CrmOrder(id=1000 + len(orders), custom_id=task_id, customer_name=client_name, is_closed=order_closed)
        session.add(order)
        orders[task_id] = order
    position = CrmOrderPosition(
        id=id, pos=pos, item_name=item_name, is_active=is_active, status=status, is_finished=is_finished
    )
    order.positions.append(position)
    return position


def _task_picker_block(html):
    """Just the Task ID <datalist> — assertions about picker options must not match text
    elsewhere on the page (CLAUDE.md: a test once passed by matching a JSON blob)."""
    match = re.search(r'<datalist id="deployable_tasks_list">(.*?)</datalist>', html, re.S)
    assert match, "Task ID datalist not found"
    return match.group(1)


def _initial_selected_tasks(html):
    match = re.search(r"var selectedTasks = (\[.*?\]);", html, re.S)
    assert match, "edit form's initial selectedTasks JSON not found"
    return json.loads(match.group(1))


def _active_requests_data(response_text):
    # Pulls out list_requests()'s active_requests_json data island (request_list.html) —
    # the desktop-notification script's actual data source, independent of whichever
    # page of the table happens to be rendered. See app/routers/dashboard.py.
    match = re.search(
        r'<script type="application/json" id="active-requests-data">(.*?)</script>',
        response_text,
        re.DOTALL,
    )
    assert match, "active-requests-data script tag not found in response"
    return json.loads(match.group(1))


# --- current_deployment_status() unit tests -------------------------------------------


def test_current_deployment_status_empty_when_nothing_completed(db_session):
    assert current_deployment_status(db_session) == []


def test_current_deployment_status_returns_completed_deployment(db_session):
    db_session.add(Client(id=1, name="CRM"))
    db_session.add(User(id=1, name="Rajib Ahamad", role=UserRole.developer))
    db_session.commit()
    _completed_request(
        db_session,
        client_id=1,
        environment=DeploymentEnvironment.live,
        git_branch="release/v12",
        commit_hash="a1b2c3d",
        requester_id=1,
        completed_at=datetime(2026, 7, 30, 9, 0, tzinfo=timezone.utc),
    )
    db_session.commit()

    rows = current_deployment_status(db_session)

    assert len(rows) == 1
    assert rows[0].client_name == "CRM"
    assert rows[0].environment == "live"
    assert rows[0].git_branch == "release/v12"
    assert rows[0].commit_hash == "a1b2c3d"
    assert rows[0].deployed_by == "Rajib Ahamad"


def test_current_deployment_status_includes_requested_by(db_session):
    db_session.add(Client(id=1, name="CRM"))
    db_session.add(User(id=1, name="Alice Requester", role=UserRole.developer))
    db_session.add(User(id=2, name="Bob Deployer", role=UserRole.developer))
    db_session.commit()
    request = DeploymentRequest(
        task_id="PR-1", client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requested_by=1,
        status=RequestStatus.completed, created_at=datetime(2026, 7, 29, tzinfo=timezone.utc),
    )
    db_session.add(request)
    db_session.flush()
    db_session.add(
        DeploymentExecution(
            request_id=request.id,
            executed_by=2,
            claimed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
            started_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
            completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
            status=ExecutionStatus.completed,
        )
    )
    db_session.commit()

    rows = current_deployment_status(db_session)

    assert rows[0].requested_by == "Alice Requester"
    assert rows[0].deployed_by == "Bob Deployer"


def test_current_deployment_status_orders_latest_deployed_first(db_session):
    db_session.add(Client(id=1, name="CRM"))
    db_session.add(Client(id=2, name="Acme Corp"))
    db_session.add(User(id=1, name="Rajib Ahamad", role=UserRole.developer))
    db_session.commit()
    older = datetime(2026, 7, 1, tzinfo=timezone.utc)
    newer = datetime(2026, 7, 30, tzinfo=timezone.utc)
    _completed_request(
        db_session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v11", commit_hash="old0000", requester_id=1, completed_at=older,
    )
    _completed_request(
        db_session, client_id=2, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="new1111", requester_id=1, completed_at=newer,
    )
    db_session.commit()

    rows = current_deployment_status(db_session)

    # CRM's own deployment is older than Acme's, so Acme (the more recently deployed
    # client) sorts first, not alphabetically.
    assert [r.client_name for r in rows] == ["Acme Corp", "CRM"]


def test_current_deployment_status_picks_latest_per_client_and_environment(db_session):
    db_session.add(Client(id=1, name="CRM"))
    db_session.add(User(id=1, name="Rajib Ahamad", role=UserRole.developer))
    db_session.commit()
    older = datetime(2026, 7, 1, tzinfo=timezone.utc)
    newer = datetime(2026, 7, 30, tzinfo=timezone.utc)
    _completed_request(
        db_session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v11", commit_hash="old0000", requester_id=1, completed_at=older,
    )
    _completed_request(
        db_session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="new1111", requester_id=1, completed_at=newer,
    )
    db_session.commit()

    rows = current_deployment_status(db_session)

    assert len(rows) == 1
    assert rows[0].git_branch == "release/v12"
    assert rows[0].commit_hash == "new1111"


def test_current_deployment_status_keeps_test_and_live_separate(db_session):
    db_session.add(Client(id=1, name="CRM"))
    db_session.add(User(id=1, name="Rajib Ahamad", role=UserRole.developer))
    db_session.commit()
    now = datetime(2026, 7, 30, tzinfo=timezone.utc)
    _completed_request(
        db_session, client_id=1, environment=DeploymentEnvironment.test,
        git_branch="develop", commit_hash="test0001", requester_id=1, completed_at=now,
    )
    _completed_request(
        db_session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="live0001", requester_id=1, completed_at=now,
    )
    db_session.commit()

    rows = current_deployment_status(db_session)

    assert {(r.environment, r.git_branch) for r in rows} == {("test", "develop"), ("live", "release/v12")}


def test_current_deployment_status_ignores_rejected_and_pending_requests(db_session):
    db_session.add(Client(id=1, name="CRM"))
    db_session.add(User(id=1, name="Rajib Ahamad", role=UserRole.developer))
    db_session.commit()
    db_session.add(
        DeploymentRequest(
            task_id="PR-2",
            client_id=1,
            environment=DeploymentEnvironment.live,
            git_branch="feature/broken",
            commit_hash="dead000",
            requested_by=1,
            status=RequestStatus.rejected,
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.add(
        DeploymentRequest(
            task_id="PR-3",
            client_id=1,
            environment=DeploymentEnvironment.live,
            git_branch="feature/pending",
            commit_hash="ffff000",
            requested_by=1,
            status=RequestStatus.pending_approval,
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    assert current_deployment_status(db_session) == []


def test_current_deployment_status_filters_by_client_environment_task_id(db_session):
    db_session.add(Client(id=1, name="CRM"))
    db_session.add(Client(id=2, name="Acme Corp"))
    db_session.add(User(id=1, name="Rajib Ahamad", role=UserRole.developer))
    db_session.commit()
    now = datetime(2026, 7, 30, tzinfo=timezone.utc)
    crm_live = _completed_request(
        db_session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1, completed_at=now,
    )
    crm_live.task_id = "PR-03045"
    acme_test = _completed_request(
        db_session, client_id=2, environment=DeploymentEnvironment.test,
        git_branch="develop", commit_hash="deadbee", requester_id=1, completed_at=now,
    )
    acme_test.task_id = "PR-99999"
    db_session.commit()

    assert [r.client_name for r in current_deployment_status(db_session, client_id=1)] == ["CRM"]
    assert [r.client_name for r in current_deployment_status(db_session, environment=DeploymentEnvironment.test)] == [
        "Acme Corp"
    ]
    assert [r.client_name for r in current_deployment_status(db_session, task_id="03045")] == ["CRM"]
    assert current_deployment_status(db_session, client_id=1, environment=DeploymentEnvironment.test) == []


# --- deployment_history() unit tests ---------------------------------------------------


def test_deployment_history_returns_every_deployment_not_just_latest(db_session):
    db_session.add(Client(id=1, name="CRM"))
    db_session.add(User(id=1, name="Rajib Ahamad", role=UserRole.developer))
    db_session.commit()
    older = datetime(2026, 7, 1, tzinfo=timezone.utc)
    newer = datetime(2026, 7, 30, tzinfo=timezone.utc)
    _completed_request(
        db_session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v11", commit_hash="old0000", requester_id=1, completed_at=older,
    )
    _completed_request(
        db_session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="new1111", requester_id=1, completed_at=newer,
    )
    db_session.commit()

    rows = deployment_history(db_session)

    assert [r.commit_hash for r in rows] == ["new1111", "old0000"]  # newest first, both kept


# --- Web UI (router) tests, now behind login ------------------------------------------


def test_protected_routes_redirect_anonymous_visitors_to_login(web):
    client, _session = web
    for path in ("/dashboard", "/requests", "/requests/new"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303, path
        assert response.headers["location"] == "/login", path


def test_home_redirects_to_dashboard_regardless_of_login(web):
    client, _session = web
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/dashboard"


def test_dashboard_shows_empty_state_when_nothing_deployed(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.get("/dashboard")

    assert response.status_code == 200
    assert "No deployments have completed yet" in response.text


def _seed_two_completed_deployments(session):
    session.add(Client(id=1, name="CRM"))
    session.add(Client(id=2, name="Acme Corp"))
    session.commit()
    _completed_request(
        session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1,
        completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
    ).task_id = "PR-03045"
    _completed_request(
        session, client_id=2, environment=DeploymentEnvironment.test,
        git_branch="develop", commit_hash="deadbee", requester_id=1,
        completed_at=datetime(2026, 7, 29, tzinfo=timezone.utc),
    ).task_id = "PR-99999"
    session.commit()


def test_dashboard_shows_url_column_with_copy_button(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    request = _completed_request(
        session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1,
        completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
    )
    request.server = "http://crm-live.local"
    session.add(Client(id=1, name="CRM"))
    session.commit()
    login_as(client, "rajib")

    response = client.get("/dashboard")

    assert "<th>URL</th>" in response.text
    assert 'href="http://crm-live.local"' in response.text
    assert 'data-copy="http://crm-live.local"' in response.text


def _client_with_two_urls(session, environment=DeploymentEnvironment.live):
    session.add(Client(id=1, name="CRM"))
    session.add(ClientSystemUrl(client_id=1, environment=environment, label="Line 1", url="http://line1.local"))
    session.add(ClientSystemUrl(client_id=1, environment=environment, label="Line 2", url="http://line2.local"))


def test_dashboard_lists_every_url_a_client_has_for_that_system(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _completed_request(
        session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1,
        completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
    )
    _client_with_two_urls(session)
    session.commit()
    login_as(client, "rajib")

    body = client.get("/dashboard").text

    # Both listed, each with its own copy button and its label.
    assert 'href="http://line1.local"' in body
    assert 'href="http://line2.local"' in body
    assert 'data-copy="http://line1.local"' in body
    assert 'data-copy="http://line2.local"' in body
    assert "Line 1" in body and "Line 2" in body


def test_history_does_not_list_every_client_url(web):
    """History rows describe one past deployment — listing every candidate URL would
    imply the deploy went to all of them."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    request = _completed_request(
        session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1,
        completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
    )
    request.server = "http://line2.local"
    _client_with_two_urls(session)
    session.commit()
    login_as(client, "rajib")

    body = client.get("/dashboard/history").text

    assert 'href="http://line2.local"' in body  # the one actually recorded
    assert 'href="http://line1.local"' not in body


def test_dashboard_keeps_the_single_url_layout_when_a_client_has_one(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _completed_request(
        session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1,
        completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
    )
    session.add(Client(id=1, name="CRM"))
    session.add(ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.live, url="http://only.local"))
    session.commit()
    login_as(client, "rajib")

    body = client.get("/dashboard").text

    assert 'href="http://only.local"' in body
    assert "url-stack" not in body


def test_dashboard_history_shows_url_column(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    request = _completed_request(
        session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1,
        completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
    )
    request.server = "http://crm-live.local"
    session.add(Client(id=1, name="CRM"))
    session.commit()
    login_as(client, "rajib")

    response = client.get("/dashboard/history")

    assert "<th>URL</th>" in response.text
    assert 'href="http://crm-live.local"' in response.text


def test_dashboard_export_xlsx_includes_url_column(web):
    from io import BytesIO

    from openpyxl import load_workbook

    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    request = _completed_request(
        session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1,
        completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
    )
    request.server = "http://crm-live.local"
    session.add(Client(id=1, name="CRM"))
    session.commit()
    login_as(client, "rajib")

    response = client.get("/dashboard/export.xlsx")

    workbook = load_workbook(BytesIO(response.content))
    sheet = workbook.active
    header_row = [cell.value for cell in sheet[1]]
    assert header_row[2] == "URL"
    data_row = [cell.value for cell in sheet[2]]
    assert data_row[2] == "http://crm-live.local"


def _status_table(text):
    """The Current Deployment Status table only — the overview above it (Recent
    deployments, Setup health) covers everything and ignores the table's filters."""
    start = text.index('class="status-table deployment-table"')
    return text[start:text.index("</table>", start)]


def test_dashboard_filters_by_client(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_two_completed_deployments(session)
    login_as(client, "rajib")

    response = client.get("/dashboard", params={"client_id": "1"})

    assert response.status_code == 200
    # "Acme Corp" itself still appears in the client filter dropdown — check the row data
    # (branch/task id), not the client name, to actually confirm the table is filtered.
    table = _status_table(response.text)
    assert "release/v12" in table
    assert "develop" not in table


def test_dashboard_client_filter_is_a_type_to_search_input_prefilled_when_selected(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_two_completed_deployments(session)
    login_as(client, "rajib")

    response = client.get("/dashboard", params={"client_id": "1"})

    assert response.status_code == 200
    assert 'id="client_name_filter"' in response.text
    assert 'id="client_options_list"' in response.text
    assert 'value="CRM"' in response.text  # prefilled from the selected client_id
    assert '<li class="combobox-option" data-id="1">CRM</li>' in response.text
    assert '<li class="combobox-option" data-id="2">Acme Corp</li>' in response.text
    assert '<li class="combobox-option" data-id="">All clients</li>' in response.text
    assert 'type="hidden" name="client_id" id="client_id" value="1"' in response.text


def test_dashboard_filters_by_task_id_substring(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_two_completed_deployments(session)
    login_as(client, "rajib")

    response = client.get("/dashboard", params={"task_id": "03045"})

    assert response.status_code == 200
    table = _status_table(response.text)
    assert "PR-03045" in table
    assert "PR-99999" not in table


def test_dashboard_history_lists_every_deployment(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_two_completed_deployments(session)
    login_as(client, "rajib")

    response = client.get("/dashboard/history")

    assert response.status_code == 200
    assert "CRM" in response.text
    assert "Acme Corp" in response.text


def test_dashboard_export_xlsx_returns_workbook_with_filtered_rows(web):
    from io import BytesIO

    from openpyxl import load_workbook

    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_two_completed_deployments(session)
    login_as(client, "rajib")

    response = client.get("/dashboard/export.xlsx", params={"client_id": "1"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    workbook = load_workbook(BytesIO(response.content))
    sheet = workbook.active
    rows = list(sheet.iter_rows(values_only=True))
    assert rows[0][0] == "Client"  # header row
    assert rows[1][0] == "CRM"
    assert len(rows) == 2  # header + the one filtered row, Acme excluded


def test_dashboard_history_export_xlsx_includes_every_deployment(web):
    from io import BytesIO

    from openpyxl import load_workbook

    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_two_completed_deployments(session)
    login_as(client, "rajib")

    response = client.get("/dashboard/history/export.xlsx")

    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content))
    sheet = workbook.active
    client_names = {row[0] for row in sheet.iter_rows(min_row=2, values_only=True)}
    assert client_names == {"CRM", "Acme Corp"}


def test_new_request_form_lists_clients_and_deployable_tasks(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests/new")

    assert response.status_code == 200
    assert "CRM" in response.text
    assert "PR-03045" in response.text
    assert "+ Add new client" in response.text
    assert "Rajib Ahamad" in response.text  # static "Requested by" field, not a dropdown
    assert "requested_by" not in response.text  # no such form field anymore


def test_new_request_form_excludes_inactive_clients(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    session.add(Client(id=2, name="Deactivated Co", is_active=False))
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests/new")

    assert response.status_code == 200
    assert "CRM" in response.text
    assert "Deactivated Co" not in response.text


def test_new_request_form_excludes_closed_orders_inactive_and_finished_positions(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    _add_position(session, id=100, task_id="PR-OPEN", client_name="CRM")
    _add_position(session, id=101, task_id="PR-CLOSED", client_name="CRM", order_closed=True)
    _add_position(session, id=102, task_id="PR-GONE", client_name="CRM", is_active=False)
    _add_position(session, id=103, task_id="PR-FINISHED", client_name="CRM", status="CLOSED")
    _add_position(session, id=104, task_id="PR-NOSTATUS", client_name="CRM", status=None)
    _add_position(session, id=105, task_id="PR-ALLOPSDONE", client_name="CRM", is_finished=True)
    session.commit()
    login_as(client, "rajib")

    picker = _task_picker_block(client.get("/requests/new").text)

    assert "PR-OPEN" in picker
    assert "PR-NOSTATUS" in picker  # a null status counts as open
    for hidden in ("PR-CLOSED", "PR-GONE", "PR-FINISHED", "PR-ALLOPSDONE"):
        assert hidden not in picker


def test_new_request_form_lists_positions_with_order_pos_module_and_client(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM", pos="10")
    session.commit()
    login_as(client, "rajib")

    picker = _task_picker_block(client.get("/requests/new").text)

    assert 'value="PR-03045 / 10 — Some Item (CRM)"' in picker
    assert 'data-id="100"' in picker


def test_new_request_form_labels_positions_without_customer_as_internal(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    _add_position(session, id=100, task_id="PR-INTERNAL", client_name=None)
    session.commit()
    login_as(client, "rajib")

    picker = _task_picker_block(client.get("/requests/new").text)

    assert 'value="PR-INTERNAL / 10 — Some Item (internal)"' in picker


def test_new_request_form_has_no_target_data_on_options(web):
    # Test/Live is no longer derived from the CRM (operation names changed) — the
    # requester picks Environment, so nothing on an option may pre-fill it.
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    session.commit()
    login_as(client, "rajib")

    picker = _task_picker_block(client.get("/requests/new").text)

    assert "data-id=" in picker  # guard: the block really is the populated picker
    assert "data-target" not in picker


def test_new_request_form_encodes_empty_client_name_for_internal_tasks(web):
    # Regression guard for a bug where the auto-fill JS's `if (clientName)` check treated
    # an empty string the same as "no data" and skipped resetting the Client field — the
    # template must render an explicit empty data-client-name (not omit the attribute or
    # fall back to some placeholder text) so the script can tell "this task has no
    # client" apart from "no task selected yet."
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    _add_position(session, id=100, task_id="PR-INTERNAL", client_name=None)
    _add_position(session, id=101, task_id="PR-CLIENT", client_name="Acme Corp")
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests/new")

    assert 'data-id="100"' in response.text
    assert 'data-client-name=""' in response.text  # the internal task's explicit empty value
    assert 'data-id="101"' in response.text
    assert 'data-client-name="Acme Corp"' in response.text


def test_sync_deployable_tasks_now_requires_login(web):
    client, _session = web
    response = client.post("/requests/new/sync-deployable-tasks", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_sync_deployable_tasks_now_shows_success_notice(web, monkeypatch):
    # Doesn't hit the real CRM — monkeypatches the sync function itself (this
    # environment can't reach the CRM API anyway), just checks the button's redirect +
    # flash-message wiring in app/routers/dashboard.py's sync_deployable_tasks_now().
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    class FakeResult:
        open_count = 5
        project_lookup_error = None

    monkeypatch.setattr("app.routers.dashboard.sync_crm_orders", lambda db, provider: FakeResult())

    response = client.post("/requests/new/sync-deployable-tasks", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/requests/new?synced=5"
    follow_up = client.get(response.headers["location"])
    assert "Synced 5 open orders from the CRM." in follow_up.text


def test_sync_deployable_tasks_now_warns_when_the_project_lookup_failed(web, monkeypatch):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    class FakeResult:
        open_count = 5
        project_lookup_error = "ConnectError: down"

    monkeypatch.setattr("app.routers.dashboard.sync_crm_orders", lambda db, provider: FakeResult())

    response = client.post("/requests/new/sync-deployable-tasks", follow_redirects=True)

    assert "Synced 5 open orders from the CRM." in response.text
    assert "task/project lookup failed: ConnectError: down" in response.text


def test_sync_deployable_tasks_now_shows_error_on_failure(web, monkeypatch):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    def _raise(db, provider):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("app.routers.dashboard.sync_crm_orders", _raise)

    response = client.post("/requests/new/sync-deployable-tasks", follow_redirects=False)

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/requests/new?sync_error=")
    follow_up = client.get(location)
    assert "Could not sync from the CRM" in follow_up.text
    assert "connection refused" in follow_up.text


def test_create_request_uses_deployable_task_and_logged_in_user(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    request = session.query(DeploymentRequest).one()
    assert request.status == RequestStatus.pending_approval
    assert request.task_id == "PR-03045"  # copied from the position's order, not typed
    assert request.module_name == "Some Item"  # copied from the position's item_name
    assert request.client_id == 1
    assert request.requested_by == 1  # the logged-in user, not a form field
    assert request.version == "V12"


def test_create_request_stores_selected_server_url(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    session.add(
        ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.live, label="Line 1", url="http://crm-live.local")
    )
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
            "server": "http://crm-live.local",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    request = session.query(DeploymentRequest).one()
    assert request.server == "http://crm-live.local"


def test_new_request_form_embeds_client_system_urls_for_the_server_dropdown(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    session.add(
        ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.live, label="Line 1", url="http://crm-live.local")
    )
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests/new")

    assert response.status_code == 200
    assert 'id="server_url"' in response.text
    assert 'data-client-id="1"' in response.text
    assert 'data-environment="live"' in response.text
    assert 'data-label="Line 1"' in response.text
    assert 'data-url="http://crm-live.local"' in response.text


def test_create_request_rejects_unknown_deployable_task(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "999",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
    )

    assert response.status_code == 400
    assert "Select at least one Task ID from the list" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_request_rejects_blank_deployable_task_ids(web):
    # Mirrors what the hidden field looks like when nothing was ever successfully added
    # from the Task ID search box (request_form.html's JS).
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
    )

    assert response.status_code == 400
    assert "Select at least one Task ID from the list" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_request_combines_multiple_tasks_for_the_same_client(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM", item_name="Interface")
    _add_position(session, id=101, task_id="PR-03046", client_name="CRM", item_name="Reports")
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100,101",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    request = session.query(DeploymentRequest).one()
    assert request.task_id == "PR-03045, PR-03046"
    assert request.module_name == "Interface, Reports"


def test_create_request_rejects_tasks_from_different_clients(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    _add_position(session, id=101, task_id="PR-99999", client_name="Acme Corp")
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100,101",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
    )

    assert response.status_code == 400
    assert "must belong to the same client" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_request_allows_positions_with_different_systems(web):
    # The old same-Test/Live rule is gone: a position has no system of its own any more
    # (the operation names that encoded it changed), and the request's single
    # Environment is chosen by the requester.
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-02960", client_name="CRM", pos="10")
    _add_position(session, id=101, task_id="PR-02960", client_name="CRM", pos="20")
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100,101",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert session.query(DeploymentRequest).one().task_id == "PR-02960, PR-02960"


def test_create_request_treats_two_customerless_positions_as_the_same_client(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-04001", client_name=None)
    _add_position(session, id=101, task_id="PR-04002", client_name=None)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100,101",
            "client_id": "1",
            "environment": "test",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303


def test_create_request_stores_crm_position_ids_and_not_deployable_task_ids(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    _add_position(session, id=101, task_id="PR-03046", client_name="CRM")
    session.commit()
    login_as(client, "rajib")

    client.post(
        "/requests",
        data={
            "crm_position_ids": "101,100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
        follow_redirects=False,
    )

    request = session.query(DeploymentRequest).one()
    assert request.crm_position_ids == "101,100"
    assert request.deployable_task_ids is None


def test_create_request_rejects_position_of_closed_order(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM", order_closed=True)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
    )

    assert response.status_code == 400
    assert "Select at least one Task ID from the list" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_request_ignores_duplicate_task_ids_in_the_list(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100,100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "V12",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    request = session.query(DeploymentRequest).one()
    assert request.task_id == "PR-03045"


def test_create_request_missing_version_rerenders_form_with_error(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v12",
            "commit_hash": "a1b2c3d",
            "version": "  ",
        },
    )

    assert response.status_code == 400
    assert session.query(DeploymentRequest).count() == 0


def test_create_request_with_new_client_name_creates_client_on_the_fly(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    _add_position(session, id=100, task_id="PR-03045", client_name="Acme Corp")
    session.commit()
    login_as(client, "rajib")
    assert session.query(Client).count() == 0

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100",
            "client_id": "__new__",
            "new_client_name": "  Acme Corp  ",
            "environment": "test",
            "git_branch": "develop",
            "commit_hash": "abc1234",
            "version": "V1",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    new_client = session.query(Client).one()
    assert new_client.name == "Acme Corp"  # whitespace stripped
    request = session.query(DeploymentRequest).one()
    assert request.client_id == new_client.id


def test_create_request_missing_client_selection_rerenders_form_with_error(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests",
        data={
            "crm_position_ids": "100",
            "client_id": "",
            "environment": "test",
            "git_branch": "develop",
            "commit_hash": "abc1234",
            "version": "V1",
        },
    )

    assert response.status_code == 400
    assert "Select a client" in response.text
    assert session.query(DeploymentRequest).count() == 0


def _seed_pending_request(session):
    session.add(Client(id=1, name="CRM"))
    # Requester and Lead share a team that is deliberately NOT the deploy team — approval
    # follows the requester's own team (can_approve_deployment_request), which is a
    # different axis from who's allowed to deploy (require_deploy_team_member, scoped to
    # DEPLOY_TEAM_MACHINE_GROUP_ID specifically). Mixing these up was the actual bug.
    make_user(
        session, id=1, name="Requester", username="requester", password=DEFAULT_TEST_PASSWORD,
        machine_group_id=REQUESTER_TEAM_MACHINE_GROUP_ID,
    )
    make_user(
        session, id=2, name="Lead", role=UserRole.team_lead, username="lead", password=DEFAULT_TEST_PASSWORD,
        machine_group_id=REQUESTER_TEAM_MACHINE_GROUP_ID,
    )
    # Deployer belongs to the deploy team, not the requester's team — required for
    # deploy to succeed under require_deploy_team_member() (app/auth.py).
    make_user(
        session, id=3, name="Deployer", username="deployer", password=DEFAULT_TEST_PASSWORD,
        machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID,
    )
    session.commit()
    request = DeploymentRequest(
        task_id="PR-03045",
        module_name="Interface",
        client_id=1,
        environment=DeploymentEnvironment.live,
        git_branch="release/v12",
        commit_hash="a1b2c3d",
        version="V12",
        requested_by=1,
        status=RequestStatus.pending_approval,
        created_at=datetime.now(timezone.utc),
    )
    session.add(request)
    session.commit()
    return request


def test_requests_queue_hides_approve_reject_from_non_approvers(web):
    client, session = web
    _seed_pending_request(session)
    login_as(client, "requester")  # plain developer, not a team_lead/admin

    response = client.get("/requests")

    assert response.status_code == 200
    assert "Awaiting the requester's team lead" in response.text
    assert 'action="/requests/1/approve"' not in response.text


def test_requests_queue_shows_approve_reject_to_team_lead(web):
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")

    response = client.get("/requests")

    assert 'action="/requests/1/approve"' in response.text
    assert 'action="/requests/1/reject"' in response.text


def test_requests_queue_active_requests_data_feeds_desktop_notifications(web):
    # The client-side JS in request_list.html reads this JSON data island (not the
    # table rows — see list_requests()'s active_requests_json, which is deliberately
    # pagination-independent) to detect two events across page reloads: a new request
    # this user can approve, and a request moving pending_approval -> approved that this
    # user can deploy.
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")

    response = client.get("/requests")

    active = _active_requests_data(response.text)
    assert len(active) == 1
    assert active[0]["id"] == 1
    assert active[0]["status"] == "pending_approval"
    assert active[0]["canApprove"] is True
    assert active[0]["taskId"] == "PR-03045"
    assert active[0]["client"] == "CRM"


def test_requests_queue_shows_module_name_and_version_columns(web):
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")

    response = client.get("/requests")

    assert "<th>Module Name</th>" in response.text
    assert "<th>Version</th>" in response.text
    assert "<td>Interface</td>" in response.text
    assert "<td>V12</td>" in response.text


def test_requests_queue_has_the_reference_time_columns_in_order(web):
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")

    text = client.get("/requests").text
    head = text[text.index("<thead>") : text.index("</thead>")]

    order = ["Requested By", "Requested At", "Status", "Deployed At", "Action"]
    positions = [head.index(f">{label}</th>") for label in order]
    assert positions == sorted(positions)
    assert ">Branch / Commit</th>" in head


def test_requests_queue_columns_can_be_dragged_into_a_saved_order(web):
    """Headers drag to reorder (e.g. Status beside Requested By, so it's on screen
    without scrolling). The order is per browser — localStorage, applied by the page
    script — so the server keeps rendering the default order every test relies on."""
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")

    text = client.get("/requests").text

    assert 'class="status-table requests-table" data-column-order="dt-request-columns"' in text
    # Reset lives in the design's table-settings (gear) menu, not a toolbar button.
    assert 'id="reset-columns"' not in text
    assert 'id="reset-table-layout"' in text
    head = text[text.index("<thead>") : text.index("</thead>")]
    assert head.index(">Requested By</th>") < head.index(">Status</th>")
    assert head.index(">Requested At</th>") < head.index(">Status</th>")


def test_requests_toolbar_has_the_table_settings_gear(web):
    """The design's gear: show / hide columns (per browser, like the order). grid.js
    builds the column list from the table's headers, leaving out the pinned Action."""
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")

    text = client.get("/requests").text

    gear = re.search(r'<button[^>]*id="request-table-settings"[^>]*>', text).group(0)
    assert 'title="Table settings (show / hide columns)"' in gear
    assert 'data-grid-gear="dt-request-columns"' in gear
    menu = text[text.index('id="request-table-menu"'):text.index('id="reset-table-layout"')]
    assert "data-grid-columns" in menu
    assert "1 of 1 items" in menu


def test_requests_queue_shows_url_column_with_copy_button(web):
    client, session = web
    request = _seed_pending_request(session)
    request.server = "http://crm-live.local"
    session.commit()
    login_as(client, "lead")

    response = client.get("/requests")

    assert "<th>URL</th>" in response.text
    assert 'href="http://crm-live.local"' in response.text
    assert 'data-copy="http://crm-live.local"' in response.text


def test_requests_queue_url_column_shows_dash_when_no_server_set(web):
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")

    response = client.get("/requests")

    assert "<th>URL</th>" in response.text


def test_requests_queue_branch_commit_has_view_button_for_full_text(web):
    # A long branch name used to force the whole table into horizontal scroll — the cell
    # is now truncated with ellipsis (branch-commit-preview, style.css) and this button
    # reveals the untruncated text in the shared modal (base.html), same pattern as the
    # Changes column but with its own title.
    client, session = web
    _seed_pending_request(session)  # git_branch="release/v12", commit_hash="a1b2c3d"
    login_as(client, "lead")

    response = client.get("/requests")

    assert 'class="branch-commit-cell"' in response.text
    assert 'class="link-button view-detail"' in response.text
    assert 'data-detail-title="Branch / Commit"' in response.text
    # "||" rather than "/" — branch names routinely contain their own slashes (e.g.
    # "bugfix/PR-03168-..."), which made "branch / commit" ambiguous about where the
    # branch ends and the commit begins (see request_list.html's own comment).
    assert 'data-detail="release/v12 || a1b2c3d"' in response.text


def _seed_many_requests(session, count):
    for i in range(count):
        session.add(
            DeploymentRequest(
                task_id=f"PR-{i:03d}",
                requested_by=1,
                status=RequestStatus.rejected,
                # Descending created_at as i increases, so i=0 is newest (sorts first —
                # list_requests() orders by created_at desc) and i=count-1 is oldest.
                created_at=datetime.now(timezone.utc) - timedelta(minutes=i),
            )
        )
    session.commit()


def test_requests_queue_paginates_at_15_per_page_by_default(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_many_requests(session, 20)  # 15 on page 1, 5 on page 2 — unambiguous at the default
    login_as(client, "rajib")

    page1 = client.get("/requests")
    assert page1.status_code == 200
    assert "Page 1 of 2 (20 total)" in page1.text
    assert "PR-000" in page1.text  # newest — first page
    assert "PR-014" in page1.text  # 15th item — still first page
    assert "PR-019" not in page1.text  # oldest — second page

    page2 = client.get("/requests", params={"page": 2})
    assert page2.status_code == 200
    assert "Page 2 of 2 (20 total)" in page2.text
    assert "PR-019" in page2.text
    assert "PR-000" not in page2.text


def test_requests_queue_page_size_is_configurable(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_many_requests(session, 20)
    login_as(client, "rajib")

    response = client.get("/requests", params={"page_size": 25})

    assert response.status_code == 200
    # Everything fits on one page at 25/page, so the pagination nav itself doesn't render
    # — but every row, including the one that was pushed to page 2 at the 15/page default,
    # must show up.
    assert 'class="pagination"' not in response.text
    assert "PR-000" in response.text
    assert "PR-019" in response.text


def test_requests_queue_rejects_out_of_range_page_size(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_many_requests(session, 20)
    login_as(client, "rajib")

    # Not one of the dropdown's allowed values (15/25/50/100) — falls back to the
    # default rather than letting a hand-edited URL request an arbitrarily large page.
    response = client.get("/requests", params={"page_size": 999})

    assert response.status_code == 200
    assert "Page 1 of 2 (20 total)" in response.text  # confirms it fell back to 15/page


# --- Auto rows per page: the page measures how many rows fit and keeps it in a cookie ---

def _auto_seed(client, session, count=40):
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_many_requests(session, count)
    login_as(client, "rajib")


def test_rows_per_page_defaults_to_auto_and_uses_the_measured_fit(web):
    client, session = web
    _auto_seed(client, session)
    client.cookies.set("dt-rows-fit", "20")

    text = client.get("/requests").text

    assert "Page 1 of 2 (40 total)" in text
    assert re.search(r'<option value="auto"[^>]*selected', text)
    assert 'data-rows-auto="1"' in text


def test_auto_without_a_measurement_yet_shows_the_old_default(web):
    client, session = web
    _auto_seed(client, session)

    text = client.get("/requests").text

    assert "Page 1 of 3 (40 total)" in text   # 15 per page
    assert 'data-rows-auto="1"' in text


def test_a_chosen_page_size_beats_the_measured_fit(web):
    client, session = web
    _auto_seed(client, session)
    client.cookies.set("dt-rows-fit", "20")

    text = client.get("/requests", params={"page_size": 25}).text

    assert "Page 1 of 2 (40 total)" in text
    assert re.search(r'<option value="25"[^>]*selected', text)
    assert 'data-rows-auto="0"' in text
    assert "page_size=25" in text[text.index('class="pagination"'):]


@pytest.mark.parametrize("cookie,pages", [("abc", 3), ("2", 8), ("500", 1)])
def test_measured_fit_is_bounded(web, cookie, pages):
    """A hand-edited cookie can't ask for a page of 500 (or of 0): 5 to 100 rows."""
    client, session = web
    _auto_seed(client, session)
    client.cookies.set("dt-rows-fit", cookie)

    text = client.get("/requests").text

    assert f"Page 1 of {pages} (40 total)" in text or (pages == 1 and 'class="pagination"' not in text)


def test_auto_pages_link_without_a_page_size(web):
    client, session = web
    _auto_seed(client, session)
    client.cookies.set("dt-rows-fit", "20")

    text = client.get("/requests").text
    nav = text[text.index('class="pagination"'):text.index("</nav>", text.index('class="pagination"'))]

    assert 'href="/requests?page=2"' in nav


def _returned_request(session, *, task_id, requested_by, created_at=None):
    """A request sitting in `returned`, with the RequestReturn row list_requests()
    eager-loads (returns->returner) so the row can render its return-log button and
    the "Returned to you" table above the main queue."""
    request = DeploymentRequest(
        task_id=task_id,
        requested_by=requested_by,
        status=RequestStatus.returned,
        request_type=RequestType.standard,
        created_at=created_at or datetime.now(timezone.utc),
    )
    session.add(request)
    session.commit()
    session.add(
        RequestReturn(
            request_id=request.id,
            returned_by=99,
            returned_from=RequestStatus.approved,
            reason="branch was deleted",
            returned_at=datetime.now(timezone.utc),
        )
    )
    session.commit()
    return request


def test_own_returned_request_shows_in_upper_table_and_not_in_main_list(web):
    client, session = web
    make_user(session, id=1, name="Dev One", username="devone", password=DEFAULT_TEST_PASSWORD)
    make_user(session, id=99, name="Zunayed Islam", username="zunayed", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _returned_request(session, task_id="PR-MINE", requested_by=1)
    login_as(client, "devone")

    response = client.get("/requests")

    assert response.status_code == 200
    assert "Returned to you" in response.text
    # Exactly once as a rendered table cell — it must not also render in the main
    # table below. (The task id also appears in active-requests-data's JSON blob for
    # desktop notifications, which is a separate, deliberate occurrence — see
    # active_requests_json in dashboard.py — so this checks the <td> specifically
    # rather than counting the whole page.)
    assert response.text.count("<td>PR-MINE</td>") == 1


def test_no_returned_requests_hides_upper_table(web):
    client, session = web
    make_user(session, id=1, name="Dev One", username="devone", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "devone")

    response = client.get("/requests")

    assert response.status_code == 200
    assert "Returned to you" not in response.text


def test_another_users_returned_request_is_not_in_my_upper_table_but_stays_in_main_list(web):
    client, session = web
    make_user(session, id=1, name="Dev One", username="devone", password=DEFAULT_TEST_PASSWORD)
    make_user(session, id=2, name="Dev Two", username="devtwo", password=DEFAULT_TEST_PASSWORD)
    make_user(session, id=99, name="Zunayed Islam", username="zunayed", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _returned_request(session, task_id="PR-OTHER", requested_by=2)
    login_as(client, "devone")

    response = client.get("/requests")

    assert response.status_code == 200
    assert "Returned to you" not in response.text
    # Still on the page once — in the main table, since it's not mine to hoist above it.
    assert response.text.count("<td>PR-OTHER</td>") == 1


def test_pagination_counts_still_correct_when_returned_rows_are_excluded(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    make_user(session, id=99, name="Zunayed Islam", username="zunayed", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_many_requests(session, 20)  # all `rejected`, none returned, none mine
    # Two of my own returned requests — hoisted into the upper table, so they must
    # not be counted (or listed) in the main paginated table below.
    _returned_request(session, task_id="PR-RET-1", requested_by=1)
    _returned_request(session, task_id="PR-RET-2", requested_by=1)
    login_as(client, "rajib")

    page1 = client.get("/requests")
    assert page1.status_code == 200
    # 20 rejected rows in the main list — the 2 returned ones are excluded from the
    # count entirely, not merely hidden, so total stays 20/2 pages, not 22.
    assert "Page 1 of 2 (20 total)" in page1.text

    page2 = client.get("/requests", params={"page": 2})
    assert page2.status_code == 200
    # Last page renders full (5 rows), not short, because total_count/total_pages
    # reflect the filtered query rather than the unfiltered one.
    assert "PR-019" in page2.text


def test_upper_table_row_carries_the_same_actions_as_the_main_table(web):
    client, session = web
    make_user(session, id=1, name="Dev One", username="devone", password=DEFAULT_TEST_PASSWORD)
    make_user(session, id=99, name="Zunayed Islam", username="zunayed", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _returned_request(session, task_id="PR-ACTIONS", requested_by=1)
    login_as(client, "devone")

    response = client.get("/requests")

    assert response.status_code == 200
    assert f'action="/requests/1/resubmit"' in response.text
    assert 'data-withdraw-action="/requests/1/withdraw"' in response.text


def test_requester_can_delete_own_pending_request(web):
    client, session = web
    _seed_pending_request(session)  # request id=1, requested_by=1 ("requester")
    login_as(client, "requester")

    response = client.post("/requests/1/delete", follow_redirects=False)

    assert response.status_code == 303
    assert session.get(DeploymentRequest, 1) is None


def test_admin_can_delete_any_pending_request(web):
    client, session = web
    _seed_pending_request(session)
    make_user(session, id=5, name="Root Admin", role=UserRole.admin, username="root", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "root")

    response = client.post("/requests/1/delete", follow_redirects=False)

    assert response.status_code == 303
    assert session.get(DeploymentRequest, 1) is None


def test_other_user_cannot_delete_someone_elses_request(web):
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")  # team_lead, but not the requester and not an admin

    response = client.post("/requests/1/delete")

    assert response.status_code == 403
    assert session.get(DeploymentRequest, 1) is not None


def test_cannot_delete_a_request_once_deployment_has_started(web):
    # DELETABLE_REQUEST_STATUSES (app/models/deployment_request.py) deliberately excludes
    # in_progress/completed — deleting either would silently erase real execution history.
    client, session = web
    _seed_pending_request(session)
    request = session.get(DeploymentRequest, 1)
    request.status = RequestStatus.in_progress
    session.commit()
    login_as(client, "requester")

    response = client.post("/requests/1/delete")

    assert response.status_code == 403
    assert session.get(DeploymentRequest, 1) is not None


def test_delete_request_requires_login(web):
    client, session = web
    _seed_pending_request(session)

    response = client.post("/requests/1/delete", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert session.get(DeploymentRequest, 1) is not None


def _seed_editable_request(session):
    """Like _seed_pending_request, but also backs the request with a real CRM position
    (id=100) referenced via crm_position_ids, so its edit form's Task ID picker has
    something real to prefill/re-validate against."""
    request = _seed_pending_request(session)
    _add_position(session, id=100, task_id="PR-03045", client_name="CRM")
    request.crm_position_ids = "100"
    session.commit()
    return request


def test_requester_can_view_edit_form_for_own_pending_request(web):
    client, session = web
    _seed_editable_request(session)
    login_as(client, "requester")

    response = client.get("/requests/1/edit")

    assert response.status_code == 200
    assert 'value="release/v12"' in response.text


def test_edit_form_still_lists_the_requests_own_client_even_if_since_deactivated(web):
    client, session = web
    _seed_editable_request(session)
    session.get(Client, 1).is_active = False
    session.commit()
    login_as(client, "requester")

    response = client.get("/requests/1/edit")

    assert response.status_code == 200
    assert "CRM" in response.text


def test_other_user_cannot_view_edit_form(web):
    client, session = web
    _seed_editable_request(session)
    login_as(client, "lead")  # team_lead, but not the requester and not an admin

    response = client.get("/requests/1/edit")

    assert response.status_code == 403


def test_cannot_view_edit_form_once_approved(web):
    client, session = web
    request = _seed_editable_request(session)
    request.status = RequestStatus.approved
    session.commit()
    login_as(client, "requester")

    response = client.get("/requests/1/edit")

    assert response.status_code == 403


def test_requester_can_edit_own_pending_request(web):
    client, session = web
    _seed_editable_request(session)
    login_as(client, "requester")

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    request = session.get(DeploymentRequest, 1)
    assert request.git_branch == "release/v13"
    assert request.commit_hash == "e5f6g7h"
    assert request.version == "V13"
    assert request.status == RequestStatus.pending_approval  # editing doesn't change status


def test_editing_a_request_stores_selected_server_url(web):
    client, session = web
    _seed_editable_request(session)
    session.add(
        ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.live, url="http://crm-live.local")
    )
    session.commit()
    login_as(client, "requester")

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
            "server": "http://crm-live.local",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert session.get(DeploymentRequest, 1).server == "http://crm-live.local"


def test_admin_can_edit_any_pending_request(web):
    client, session = web
    _seed_editable_request(session)
    make_user(session, id=5, name="Root Admin", role=UserRole.admin, username="root", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "root")

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert session.get(DeploymentRequest, 1).git_branch == "release/v13"


def test_other_user_cannot_edit_someone_elses_request(web):
    client, session = web
    _seed_editable_request(session)
    login_as(client, "lead")  # team_lead, but not the requester and not an admin

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
        },
    )

    assert response.status_code == 403
    assert session.get(DeploymentRequest, 1).git_branch == "release/v12"


def test_cannot_edit_a_request_once_approved(web):
    client, session = web
    request = _seed_editable_request(session)
    request.status = RequestStatus.approved
    session.commit()
    login_as(client, "requester")

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
        },
    )

    assert response.status_code == 403
    assert session.get(DeploymentRequest, 1).git_branch == "release/v12"


def test_cannot_edit_a_rejected_request(web):
    # Confirmed with the user: rejected is a decided outcome, same as approved — a
    # rejected request needs a brand new submission, not an edit-and-resubmit.
    client, session = web
    request = _seed_editable_request(session)
    request.status = RequestStatus.rejected
    session.commit()
    login_as(client, "requester")

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
        },
    )

    assert response.status_code == 403


def test_edit_request_allows_mixed_systems(web):
    client, session = web
    request = _seed_editable_request(session)
    _add_position(session, id=101, task_id="PR-03045", client_name="CRM", pos="20")
    session.commit()
    login_as(client, "requester")

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100,101",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    session.refresh(request)
    assert request.crm_position_ids == "100,101"


def test_edit_form_preselects_stored_positions(web):
    client, session = web
    _seed_editable_request(session)
    login_as(client, "requester")

    response = client.get("/requests/1/edit")

    assert response.status_code == 200
    assert _initial_selected_tasks(response.text) == [
        {"id": 100, "clientName": "CRM", "label": "PR-03045 / 10 — Some Item (CRM)"}
    ]


def test_edit_keeps_stored_position_even_after_its_order_closed(web):
    # A returned request whose order has since closed must still open with its pick and
    # still save — otherwise it could never be fixed and resubmitted.
    client, session = web
    request = _seed_editable_request(session)
    session.info["crm_orders"]["PR-03045"].is_closed = True
    session.commit()
    login_as(client, "requester")

    form = client.get("/requests/1/edit").text
    assert [t["id"] for t in _initial_selected_tasks(form)] == [100]

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    session.refresh(request)
    assert request.git_branch == "release/v13"


def test_edit_rejects_newly_added_position_of_closed_order(web):
    client, session = web
    request = _seed_editable_request(session)
    _add_position(session, id=101, task_id="PR-09999", client_name="CRM", order_closed=True)
    session.commit()
    login_as(client, "requester")

    response = client.post(
        "/requests/1/edit",
        data={
            "crm_position_ids": "100,101",
            "client_id": "1",
            "environment": "live",
            "git_branch": "release/v13",
            "commit_hash": "e5f6g7h",
            "version": "V13",
        },
    )

    assert response.status_code == 400
    session.refresh(request)
    assert request.git_branch == "release/v12"


def test_db_dump_restore_request_cannot_be_edited(web):
    # Editing only exists for `standard` requests — db_dump_restore/test_local requests
    # are created straight into `approved` and never have a real editable window, but
    # this pins the request_type restriction independent of status too.
    client, session = web
    make_user(session, id=1, name="Requester", username="requester", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    request = DeploymentRequest(
        request_type=RequestType.db_dump_restore,
        dump_source="crm-live DB",
        version="V12",
        requested_by=1,
        status=RequestStatus.pending_approval,  # artificial, to isolate the type check
        created_at=datetime.now(timezone.utc),
    )
    session.add(request)
    session.commit()
    login_as(client, "requester")

    response = client.get(f"/requests/{request.id}/edit")

    assert response.status_code == 403


def test_edit_request_requires_login(web):
    client, session = web
    _seed_editable_request(session)

    response = client.get("/requests/1/edit", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_requests_queue_shows_delete_button_only_to_requester_and_admin(web):
    client, session = web
    _seed_pending_request(session)

    login_as(client, "requester")
    as_requester = client.get("/requests")
    assert 'action="/requests/1/delete"' in as_requester.text

    login_as(client, "lead")
    as_other_user = client.get("/requests")
    assert 'action="/requests/1/delete"' not in as_other_user.text


def test_requests_queue_clamps_out_of_range_page(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_many_requests(session, 3)
    login_as(client, "rajib")

    response = client.get("/requests", params={"page": 999})

    # Only one page exists, so the nav itself doesn't render (same as any single-page
    # queue) — but the request must not 500/422, and page clamps down to showing
    # everything rather than an empty "page 999 of 1" table.
    assert response.status_code == 200
    assert 'class="pagination"' not in response.text
    assert "PR-000" in response.text


def test_requests_queue_hides_pagination_nav_when_everything_fits_on_one_page(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_many_requests(session, 3)
    login_as(client, "rajib")

    response = client.get("/requests")

    assert response.status_code == 200
    assert 'class="pagination"' not in response.text


def test_requests_queue_hides_approve_reject_from_team_lead_of_a_different_team(web):
    client, session = web
    _seed_pending_request(session)
    make_user(
        session, id=4, name="Other Team Lead", role=UserRole.team_lead, username="otherlead",
        password=DEFAULT_TEST_PASSWORD, machine_group_id=REQUESTER_TEAM_MACHINE_GROUP_ID + 1,
    )
    session.commit()
    login_as(client, "otherlead")

    response = client.get("/requests")

    assert "Awaiting the requester's team lead" in response.text
    assert 'action="/requests/1/approve"' not in response.text


def test_approve_requires_approver_role(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "requester")  # plain developer

    response = client.post(f"/requests/{request.id}/approve")

    assert response.status_code == 403
    session.refresh(request)
    assert request.status == RequestStatus.pending_approval


def test_approve_rejects_team_lead_of_a_different_team(web):
    # Only the REQUESTER's own team lead may approve — not just any team_lead in the CRM
    # roster, and specifically not a team_lead of some unrelated team (including the
    # deploy team itself) — app/auth.py's can_approve_deployment_request().
    client, session = web
    request = _seed_pending_request(session)
    make_user(
        session, id=4, name="Other Team Lead", role=UserRole.team_lead, username="otherlead",
        password=DEFAULT_TEST_PASSWORD, machine_group_id=REQUESTER_TEAM_MACHINE_GROUP_ID + 1,
    )
    session.commit()
    login_as(client, "otherlead")

    response = client.post(f"/requests/{request.id}/approve")

    assert response.status_code == 403
    session.refresh(request)
    assert request.status == RequestStatus.pending_approval


def test_approve_rejects_deploy_team_lead_who_is_not_the_requesters_own_lead(web):
    # Regression test for the actual reported bug: being a team_lead who belongs to the
    # deploy team does NOT make you the requester's team lead — approval must follow the
    # requester's own team, not the deploy team (app/auth.py's
    # can_approve_deployment_request(), which is deliberately independent of
    # require_deploy_team_member()).
    client, session = web
    request = _seed_pending_request(session)
    make_user(
        session, id=8, name="Deploy Team Lead", role=UserRole.team_lead, username="deployteamlead",
        password=DEFAULT_TEST_PASSWORD, machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID,
    )
    session.commit()
    login_as(client, "deployteamlead")

    response = client.post(f"/requests/{request.id}/approve")

    assert response.status_code == 403
    session.refresh(request)
    assert request.status == RequestStatus.pending_approval


def test_approve_allows_admin_with_approve_all_switch_regardless_of_team(web):
    # Admins approve other teams' requests only with User.can_approve_all_requests —
    # tests/test_approve_all_requests.py covers the admin without it.
    client, session = web
    request = _seed_pending_request(session)
    make_user(
        session, id=5, name="Root Admin", role=UserRole.admin, username="root",
        password=DEFAULT_TEST_PASSWORD, machine_group_id=None,
    ).can_approve_all_requests = True
    session.commit()
    login_as(client, "root")

    response = client.post(f"/requests/{request.id}/approve", follow_redirects=False)

    assert response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.approved


def test_start_requires_deploy_team_membership(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "lead")
    client.post(f"/requests/{request.id}/approve")
    make_user(
        session, id=6, name="Outside Developer", username="outsider",
        password=DEFAULT_TEST_PASSWORD, machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID + 1,
    )
    session.commit()
    login_as(client, "outsider")

    response = client.post(f"/requests/{request.id}/start")

    assert response.status_code == 403
    session.refresh(request)
    assert request.status == RequestStatus.approved


def test_start_before_approval_is_rejected_with_409(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "deployer")

    response = client.post(f"/requests/{request.id}/start")

    assert response.status_code == 409
    session.refresh(request)
    assert request.status == RequestStatus.pending_approval


def test_start_moves_request_to_in_progress_and_records_who(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "lead")
    client.post(f"/requests/{request.id}/approve")
    login_as(client, "deployer")

    response = client.post(f"/requests/{request.id}/start", follow_redirects=False)

    assert response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.in_progress

    execution = session.query(DeploymentExecution).filter_by(request_id=request.id).one()
    assert execution.executed_by == 3  # "deployer"
    assert execution.status == ExecutionStatus.in_progress
    assert execution.started_at is not None
    assert execution.completed_at is None


def _seed_in_progress_standard_request(
    session, *, client_id=1, environment=DeploymentEnvironment.live, version="V12"
):
    session.add(Client(id=client_id, name="CRM"))
    make_user(session, id=1, name="Requester", username="requester", password=DEFAULT_TEST_PASSWORD)
    make_user(
        session, id=3, name="Deployer", username="deployer", password=DEFAULT_TEST_PASSWORD,
        machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID,
    )
    session.commit()
    request = DeploymentRequest(
        id=1, request_type=RequestType.standard, client_id=client_id, environment=environment,
        git_branch="release/v12", commit_hash="a1b2c3d", version=version, requested_by=1,
        status=RequestStatus.in_progress, created_at=datetime.now(timezone.utc),
    )
    session.add(request)
    session.add(
        DeploymentExecution(
            request_id=1, executed_by=3, claimed_at=datetime.now(timezone.utc),
            started_at=datetime.now(timezone.utc), status=ExecutionStatus.in_progress,
        )
    )
    session.commit()
    return request


def test_requests_queue_shows_who_is_handling_an_in_progress_request(web):
    # Once a deploy-team member hits "Start Deployment", the requester (and everyone
    # else looking at the queue) should be able to tell who actually picked it up —
    # rendered under the status/rail cell, not as a new column (see
    # _seed_in_progress_standard_request: executed_by=3 is "Deployer").
    client, session = web
    _seed_in_progress_standard_request(session)
    login_as(client, "deployer")

    response = client.get("/requests")

    assert "Handling: Deployer" in response.text


def test_requests_queue_shows_who_deployed_a_completed_request(web):
    # Once "Mark Deployed" is hit the request moves to completed, but the same
    # DeploymentExecution row (now ExecutionStatus.completed) still names who did it —
    # worded "Deployed by:" rather than "Handling:" since the work is finished, not
    # in flight (see current_executor on DeploymentRequest).
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="CRM"))
    session.commit()
    _completed_request(
        session, client_id=1, environment=DeploymentEnvironment.live,
        git_branch="release/v12", commit_hash="a1b2c3d", requester_id=1,
        completed_at=datetime(2026, 7, 30, tzinfo=timezone.utc),
    )
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    assert "Deployed by: Rajib Ahamad" in response.text
    assert "Handling: Rajib Ahamad" not in response.text


def test_requests_queue_does_not_show_handler_before_deployment_starts(web):
    # No DeploymentExecution row exists yet for a merely-approved request, so there's
    # no one to attribute it to — the "Handling:" line must not appear at all.
    client, session = web
    _seed_pending_request(session)
    login_as(client, "lead")

    response = client.get("/requests")

    assert "Handling:" not in response.text


def test_deploy_request_requires_current_version_for_standard_requests(web):
    client, session = web
    _seed_in_progress_standard_request(session)
    login_as(client, "deployer")

    response = client.post("/requests/1/deploy", data={"current_version": ""})

    assert response.status_code == 400
    assert session.get(DeploymentRequest, 1).status == RequestStatus.in_progress
    assert session.query(ClientVersionStatus).count() == 0


def test_deploy_request_skips_version_tracking_for_non_v12_requests(web):
    # The Release Tracker only exists for V12 applications — a V10 (or any other
    # non-V12) request's "Mark Deployed" stays a bare submit, same as
    # db_dump_restore/test_local: no current_version requirement, no
    # ClientVersionStatus row.
    client, session = web
    _seed_in_progress_standard_request(session, version="V10")
    login_as(client, "deployer")

    response = client.post("/requests/1/deploy", data={}, follow_redirects=False)

    assert response.status_code == 303
    assert session.get(DeploymentRequest, 1).status == RequestStatus.completed
    assert session.query(ClientVersionStatus).count() == 0


def test_deploy_request_version_match_is_case_insensitive(web):
    client, session = web
    _seed_in_progress_standard_request(session, version="v12")
    session.commit()
    login_as(client, "deployer")

    response = client.post("/requests/1/deploy", data={"current_version": "2026.34.34"}, follow_redirects=False)

    assert response.status_code == 303
    row = session.query(ClientVersionStatus).one()
    assert row.live_current_version == "2026.34.34"


def test_requests_list_hides_deploy_popup_for_non_v12_requests(web):
    # The template shouldn't wire up the version-confirmation dialog for a V10
    # (or other non-V12) request — plain "Mark Deployed" submit instead, same as
    # db_dump_restore/test_local rows.
    client, session = web
    _seed_in_progress_standard_request(session, version="V10")
    login_as(client, "deployer")

    response = client.get("/requests")

    assert response.status_code == 200
    assert 'data-deploy-request-id="1"' not in response.text
    assert '<form method="post" action="/requests/1/deploy" class="inline-form">' in response.text


def test_deploy_request_creates_client_version_status(web):
    client, session = web
    _seed_in_progress_standard_request(session)
    session.add(BitbucketMainBranchStatus(id=1, version="2026.34.40", pr_number=1234))
    session.commit()
    login_as(client, "deployer")

    response = client.post("/requests/1/deploy", data={"current_version": "2026.34.34"}, follow_redirects=False)

    assert response.status_code == 303
    assert session.get(DeploymentRequest, 1).status == RequestStatus.completed
    row = session.query(ClientVersionStatus).one()
    assert row.client_id == 1
    assert row.live_current_version == "2026.34.34"  # _seed_in_progress_standard_request uses live
    assert row.live_previous_version is None
    assert row.live_deployment_request_id == 1
    assert row.live_recorded_by == 3


def test_deploy_request_fills_previous_version_from_prior_status(web):
    client, session = web
    _seed_in_progress_standard_request(session)
    session.add(
        ClientVersionStatus(
            client_id=1, live_current_version="2026.34.30",
            live_deployment_request_id=1, live_recorded_by=3,
            live_updated_at=datetime.now(timezone.utc),
        )
    )
    session.commit()
    login_as(client, "deployer")

    client.post("/requests/1/deploy", data={"current_version": "2026.34.34"})

    row = session.query(ClientVersionStatus).one()
    assert row.live_previous_version == "2026.34.30"
    assert row.live_current_version == "2026.34.34"


def test_deploy_request_works_without_a_bitbucket_sync_yet(web):
    # No BitbucketMainBranchStatus row at all — deploy confirmation doesn't touch or
    # depend on it at all now (Main Version is a live read at render time, in
    # release_tracker.py, not something the deploy path snapshots).
    client, session = web
    _seed_in_progress_standard_request(session)
    login_as(client, "deployer")

    response = client.post("/requests/1/deploy", data={"current_version": "2026.34.34"}, follow_redirects=False)

    assert response.status_code == 303
    row = session.query(ClientVersionStatus).one()
    assert row.live_current_version == "2026.34.34"


def test_deploy_request_succeeds_for_standard_request_with_null_client_id(web):
    # A `standard` request created via the older intake-skill `pending_intake` path can
    # have a null client_id/environment (both columns are nullable specifically to allow
    # this) — ClientVersionStatus.client_id is NOT NULL, so deploy_request
    # must treat this row like a non-standard request: no current_version requirement,
    # no ClientVersionStatus insert, no 500.
    client, session = web
    _seed_in_progress_standard_request(session, client_id=None, environment=None)
    login_as(client, "deployer")

    response = client.post("/requests/1/deploy", data={}, follow_redirects=False)

    assert response.status_code == 303
    assert session.get(DeploymentRequest, 1).status == RequestStatus.completed
    assert session.query(ClientVersionStatus).count() == 0


def test_deploy_request_succeeds_for_standard_request_with_null_environment(web):
    client, session = web
    _seed_in_progress_standard_request(session, environment=None)
    login_as(client, "deployer")

    response = client.post("/requests/1/deploy", data={}, follow_redirects=False)

    assert response.status_code == 303
    assert session.get(DeploymentRequest, 1).status == RequestStatus.completed
    assert session.query(ClientVersionStatus).count() == 0


def test_deploy_request_live_does_not_touch_existing_test_value(web):
    client, session = web
    _seed_in_progress_standard_request(session)  # environment=live by default
    session.add(
        ClientVersionStatus(
            client_id=1, test_current_version="1.0",
            test_deployment_request_id=99, test_recorded_by=3,
            test_updated_at=datetime.now(timezone.utc),
        )
    )
    session.commit()
    login_as(client, "deployer")

    client.post("/requests/1/deploy", data={"current_version": "2026.34.34"})

    row = session.query(ClientVersionStatus).one()
    assert row.test_current_version == "1.0"  # untouched
    assert row.live_current_version == "2026.34.34"


def test_requests_queue_renders_deploy_version_dialog_for_standard_in_progress_row(web):
    client, session = web
    _seed_in_progress_standard_request(session)
    session.add(
        ClientVersionStatus(
            client_id=1, live_current_version="2026.34.30",
            live_recorded_by=3, live_updated_at=datetime.now(timezone.utc),
        )
    )
    session.commit()
    login_as(client, "deployer")

    response = client.get("/requests")

    assert response.status_code == 200
    assert 'id="deploy-version-modal"' in response.text
    assert 'data-deploy-request-id="1"' in response.text
    assert 'data-deploy-previous-version="2026.34.30"' in response.text
    # The button itself is no longer a bare submit for standard rows:
    assert 'type="button" class="deploy" data-deploy-request-id="1"' in response.text


def test_deploy_before_start_is_rejected_with_409(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "lead")
    client.post(f"/requests/{request.id}/approve")
    login_as(client, "deployer")

    response = client.post(f"/requests/{request.id}/deploy")

    assert response.status_code == 409
    session.refresh(request)
    assert request.status == RequestStatus.approved


def test_deploy_requires_deploy_team_membership(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "lead")
    client.post(f"/requests/{request.id}/approve")
    login_as(client, "deployer")
    client.post(f"/requests/{request.id}/start")
    make_user(
        session, id=6, name="Outside Developer", username="outsider",
        password=DEFAULT_TEST_PASSWORD, machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID + 1,
    )
    session.commit()
    login_as(client, "outsider")

    response = client.post(f"/requests/{request.id}/deploy")

    assert response.status_code == 403
    session.refresh(request)
    assert request.status == RequestStatus.in_progress


def test_deploy_allows_admin_regardless_of_team(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "lead")
    client.post(f"/requests/{request.id}/approve")
    make_user(
        session, id=7, name="Root Admin", role=UserRole.admin, username="root2",
        password=DEFAULT_TEST_PASSWORD, machine_group_id=None,
    )
    session.commit()
    login_as(client, "root2")
    client.post(f"/requests/{request.id}/start")

    response = client.post(
        f"/requests/{request.id}/deploy", data={"current_version": "2026.34.34"}, follow_redirects=False
    )

    assert response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.completed


def test_deploy_can_be_done_by_a_different_deploy_team_member_than_who_started_it(web):
    # "Any member of the deploy team" (project_plan.md Section 3), not a personal claim
    # lock — starting and completing don't have to be the same person.
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "lead")
    client.post(f"/requests/{request.id}/approve")
    login_as(client, "deployer")
    client.post(f"/requests/{request.id}/start")
    make_user(
        session, id=9, name="Second Deployer", username="deployer2",
        password=DEFAULT_TEST_PASSWORD, machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID,
    )
    session.commit()
    login_as(client, "deployer2")

    response = client.post(
        f"/requests/{request.id}/deploy", data={"current_version": "2026.34.34"}, follow_redirects=False
    )

    assert response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.completed
    execution = session.query(DeploymentExecution).filter_by(request_id=request.id).one()
    assert execution.executed_by == 3  # still attributed to whoever started it
    assert execution.completed_at is not None


def test_approve_then_start_then_deploy_updates_dashboard_with_logged_in_users(web):
    client, session = web
    request = _seed_pending_request(session)

    login_as(client, "lead")
    approve_response = client.post(f"/requests/{request.id}/approve", follow_redirects=False)
    assert approve_response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.approved

    login_as(client, "deployer")
    start_response = client.post(f"/requests/{request.id}/start", follow_redirects=False)
    assert start_response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.in_progress
    assert "In Progress" in client.get("/requests").text

    deploy_response = client.post(
        f"/requests/{request.id}/deploy", data={"current_version": "2026.34.34"}, follow_redirects=False
    )
    assert deploy_response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.completed

    execution = session.query(DeploymentExecution).filter_by(request_id=request.id).one()
    assert execution.executed_by == 3  # "deployer", not a form-picked name

    dashboard_response = client.get("/dashboard")
    assert "CRM" in dashboard_response.text
    assert "release/v12" in dashboard_response.text
    assert "a1b2c3d" in dashboard_response.text
    assert "Deployer" in dashboard_response.text


def test_reject_marks_request_rejected_and_keeps_it_off_the_dashboard(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "lead")

    response = client.post(
        f"/requests/{request.id}/reject", data={"comment": "wrong branch"}, follow_redirects=False
    )

    assert response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.rejected

    dashboard_response = client.get("/dashboard")
    assert "No deployments have completed yet" in dashboard_response.text


def test_approve_twice_is_rejected_with_409(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "lead")
    client.post(f"/requests/{request.id}/approve")

    second_attempt = client.post(f"/requests/{request.id}/approve")

    assert second_attempt.status_code == 409


def test_deploy_before_approval_is_rejected_with_409(web):
    client, session = web
    request = _seed_pending_request(session)
    login_as(client, "deployer")

    response = client.post(f"/requests/{request.id}/deploy")

    assert response.status_code == 409


def test_approve_unknown_request_returns_404(web):
    client, session = web
    make_user(
        session, id=2, name="Lead", role=UserRole.team_lead, username="lead", password=DEFAULT_TEST_PASSWORD,
        machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID,
    )
    session.commit()
    login_as(client, "lead")

    response = client.post("/requests/999/approve")

    assert response.status_code == 404


# --- Database Dump & Restore requests (no approval required) -------------------------


def test_new_request_form_shows_test_local_server_suggestions(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests/new")

    assert response.status_code == 200
    assert "crm.test.local" in response.text
    assert "tmp.test.local" in response.text
    assert "vop.test.local" in response.text


def test_create_db_dump_restore_request_with_restore_source_skips_approval(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/db-dump-restore",
        data={"dump_source": "crm-live", "version": "V12", "restore_source": "crm-staging"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    request = session.query(DeploymentRequest).one()
    assert request.request_type == RequestType.db_dump_restore
    assert request.dump_source == "crm-live"
    assert request.version == "V12"
    assert request.restore_source == "crm-staging"
    assert request.share_with_requestor is False
    assert request.requested_by == 1
    # No approval required — lands straight in the deploy team's queue.
    assert request.status == RequestStatus.approved


def test_requests_queue_row_for_db_dump_restore_carries_deploy_notification_data(web):
    # Regression test: db_dump_restore (and test_local) requests skip the approval stage
    # and land straight in `approved` — the notification JS's "new pending_approval"
    # trigger never sees them arrive, and the "pending_approval -> approved" transition
    # trigger never fires either, since they never pass through pending_approval at all.
    # The only way the deploy team hears about a brand new one is a THIRD trigger keyed
    # off requestType/dumpSource in active_requests_json, which this asserts are present.
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")
    client.post(
        "/requests/db-dump-restore",
        data={"dump_source": "crm-live", "version": "V12", "restore_source": "crm-staging"},
    )

    response = client.get("/requests")

    active = _active_requests_data(response.text)
    assert len(active) == 1
    assert active[0]["status"] == "approved"
    assert active[0]["requestType"] == "db_dump_restore"
    assert active[0]["dumpSource"] == "crm-live"
    # Not sourced from deployable_tasks, so there's no module name to show — but the
    # request's own `version` (which used to be squeezed into the Details column as a
    # badge) still shows in the dedicated Version column.
    assert "<td>—</td>" in response.text
    assert "<td>V12</td>" in response.text


def test_create_db_dump_restore_request_with_share_with_requestor(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/db-dump-restore",
        data={"dump_source": "crm-live", "version": "V10", "share_with_requestor": "on"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    request = session.query(DeploymentRequest).one()
    assert request.share_with_requestor is True
    assert request.restore_source is None
    assert request.version == "V10"
    assert request.status == RequestStatus.approved


def test_create_db_dump_restore_request_requires_dump_source(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/db-dump-restore",
        data={"dump_source": "  ", "version": "V12", "restore_source": "crm-staging"},
    )

    assert response.status_code == 400
    assert "Dump source is required" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_db_dump_restore_request_requires_version(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/db-dump-restore",
        data={"dump_source": "crm-live", "version": "  ", "restore_source": "crm-staging"},
    )

    assert response.status_code == 400
    assert "Application version is required" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_db_dump_restore_request_rejects_both_restore_and_share(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/db-dump-restore",
        data={
            "dump_source": "crm-live",
            "version": "V12",
            "restore_source": "crm-staging",
            "share_with_requestor": "on",
        },
    )

    assert response.status_code == 400
    assert "not both" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_db_dump_restore_request_rejects_neither_restore_nor_share(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/db-dump-restore", data={"dump_source": "crm-live", "version": "V12"}
    )

    assert response.status_code == 400
    assert "Provide a restore source" in response.text
    assert session.query(DeploymentRequest).count() == 0


# --- Historical requests falling back to the client's configured URL -----------------


def _legacy_request(session, *, client_id=1, environment=DeploymentEnvironment.test):
    """A request from before per-client URLs existed: no `server` of its own."""
    request = DeploymentRequest(
        request_type=RequestType.standard,
        task_id="PR-OLD",
        client_id=client_id,
        environment=environment,
        server=None,
        git_branch="main",
        commit_hash="abc1234",
        version="V12",
        requested_by=1,
        status=RequestStatus.pending_approval,
        created_at=datetime(2026, 1, 1),
    )
    session.add(request)
    session.commit()
    return request


def test_a_request_without_a_stored_url_falls_back_to_the_clients_single_url(web):
    client, session = web
    make_user(session, id=1, name="Rajib", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="Intercable"))
    session.add(ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.test, url="http://ict-test.local"))
    request = _legacy_request(session)

    assert request.effective_server == "http://ict-test.local"


def test_a_stored_url_always_wins_over_the_clients_current_one(web):
    client, session = web
    make_user(session, id=1, name="Rajib", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="Intercable"))
    session.add(ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.test, url="http://new.local"))
    request = _legacy_request(session)
    request.server = "http://recorded-at-the-time.local"
    session.commit()

    # The recorded value is what actually happened; the client's current URL must not
    # override it even if the client has since been repointed.
    assert request.effective_server == "http://recorded-at-the-time.local"


def test_no_fallback_when_the_client_has_several_urls_for_that_system(web):
    client, session = web
    make_user(session, id=1, name="Rajib", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="Intercable"))
    session.add(ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.test, url="http://line1.local"))
    session.add(ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.test, url="http://line2.local"))
    request = _legacy_request(session)

    # Guessing which line an old deployment went to would assert something untrue.
    assert request.effective_server is None


def test_fallback_matches_the_requests_own_environment(web):
    client, session = web
    make_user(session, id=1, name="Rajib", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="Intercable"))
    session.add(ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.test, url="http://test.local"))
    session.add(ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.live, url="http://live.local"))
    request = _legacy_request(session, environment=DeploymentEnvironment.live)

    assert request.effective_server == "http://live.local"


def test_no_fallback_when_the_client_has_no_url_configured(web):
    client, session = web
    make_user(session, id=1, name="Rajib", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="Intercable"))
    request = _legacy_request(session)

    assert request.effective_server is None


def test_requests_queue_renders_the_fallback_url_for_a_historical_request(web):
    client, session = web
    make_user(session, id=1, name="Rajib", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.add(Client(id=1, name="Intercable"))
    session.add(ClientSystemUrl(client_id=1, environment=DeploymentEnvironment.test, url="http://ict-test.local"))
    _legacy_request(session)
    login_as(client, "rajib")

    body = client.get("/requests").text

    assert "http://ict-test.local" in body


# --- Test.local deployment requests (no approval required) ---------------------------


def test_requests_queue_does_not_repeat_the_hostname_in_the_url_column(web):
    """A test.local request's hostname belongs to the System badge only.

    It used to render in the URL column as well, putting the same value twice in adjacent
    cells, where the two visibly ran into each other.
    """
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")
    client.post(
        "/requests/test-local",
        data={"server": "ict.test.local", "git_branch": "feature/x", "version": "V12"},
        follow_redirects=False,
    )

    body = client.get("/requests").text

    # The System badge keeps it; the URL cell must not print it a second time.
    # (Counting occurrences in the whole page would also match the hidden
    # active-requests JSON that feeds the desktop-notification script.)
    assert '<span class="badge badge-testlocal">ict.test.local</span>' in body
    assert '<span class="url-preview">ict.test.local</span>' not in body


def test_create_test_local_request_skips_approval(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/test-local",
        data={
            "server": "crm.test.local",
            "git_branch": "feature/my-branch",
            "version": "V12",
            "changes_description": "quick check",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    request = session.query(DeploymentRequest).one()
    assert request.request_type == RequestType.test_local
    assert request.server == "crm.test.local"
    assert request.git_branch == "feature/my-branch"
    assert request.version == "V12"
    assert request.changes_description == "quick check"
    assert request.requested_by == 1
    assert request.status == RequestStatus.approved


def test_create_test_local_request_rejects_non_test_local_host(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/test-local",
        data={"server": "crm-live.example.com", "git_branch": "develop", "version": "V1"},
    )

    assert response.status_code == 400
    assert "test.local" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_test_local_request_requires_branch(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/test-local", data={"server": "crm.test.local", "git_branch": "  ", "version": "V1"}
    )

    assert response.status_code == 400
    assert "Branch name is required" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_create_test_local_request_requires_version(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    response = client.post(
        "/requests/test-local", data={"server": "crm.test.local", "git_branch": "develop", "version": "  "}
    )

    assert response.status_code == 400
    assert "Application version is required" in response.text
    assert session.query(DeploymentRequest).count() == 0


def test_no_approval_required_requests_go_straight_to_deploy_queue(web):
    # The whole point of these two request types: they never touch pending_approval, so
    # a deploy-team member sees "Start Deployment" immediately, with no team-lead step at
    # all — then the usual start -> deploy sequence applies from there.
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    make_user(
        session, id=2, name="Deployer", username="deployer", password=DEFAULT_TEST_PASSWORD,
        machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID,
    )
    session.commit()
    login_as(client, "rajib")
    client.post("/requests/test-local", data={"server": "tmp.test.local", "git_branch": "develop", "version": "V1"})

    login_as(client, "deployer")
    response = client.get("/requests")

    assert response.status_code == 200
    assert "Awaiting the requester's team lead" not in response.text
    request = session.query(DeploymentRequest).one()
    assert f'action="/requests/{request.id}/start"' in response.text

    start_response = client.post(f"/requests/{request.id}/start", follow_redirects=False)
    assert start_response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.in_progress

    deploy_response = client.post(f"/requests/{request.id}/deploy", follow_redirects=False)
    assert deploy_response.status_code == 303
    session.refresh(request)
    assert request.status == RequestStatus.completed


def _row_order(response_text, task_ids):
    """Task IDs in the order they appear in the table body — scoped to <tbody>
    on purpose: the notification script's active_requests_json blob near the top
    of the page also contains task ids, and matching that instead would make an
    ordering assertion pass without the table being ordered at all."""
    body = response_text[response_text.index("<tbody>") : response_text.index("</tbody>")]
    positions = [(body.index(t), t) for t in task_ids if t in body]
    return [t for _, t in sorted(positions)]


def test_requests_queue_lists_open_requests_before_finished_ones(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    now = datetime.now(timezone.utc)
    session.add_all([
        DeploymentRequest(task_id="PR-DONE", requested_by=1, status=RequestStatus.completed, created_at=now),
        DeploymentRequest(
            task_id="PR-OPEN", requested_by=1, status=RequestStatus.pending_approval,
            created_at=now - timedelta(days=9),
        ),
    ])
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    # Open beats newer-but-finished: PR-OPEN is nine days older and still comes first.
    assert _row_order(response.text, ["PR-OPEN", "PR-DONE"]) == ["PR-OPEN", "PR-DONE"]


def test_open_requests_are_grouped_by_stage_then_oldest_first(web):
    """Waiting on approval, then waiting on deployment, then being deployed —
    and within a stage the one that has waited longest is on top, because that's
    the one most likely to have been forgotten."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    now = datetime.now(timezone.utc)
    session.add_all([
        DeploymentRequest(task_id="PR-PROG", requested_by=1, status=RequestStatus.in_progress, created_at=now - timedelta(days=5)),
        DeploymentRequest(task_id="PR-APPR-NEW", requested_by=1, status=RequestStatus.approved, created_at=now),
        DeploymentRequest(task_id="PR-APPR-OLD", requested_by=1, status=RequestStatus.approved, created_at=now - timedelta(days=3)),
        DeploymentRequest(task_id="PR-WAIT", requested_by=1, status=RequestStatus.pending_approval, created_at=now),
    ])
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    assert _row_order(response.text, ["PR-WAIT", "PR-APPR-OLD", "PR-APPR-NEW", "PR-PROG"]) == [
        "PR-WAIT", "PR-APPR-OLD", "PR-APPR-NEW", "PR-PROG",
    ]


def test_returned_requests_sort_with_finished_work_not_pinned_to_the_top(web):
    """`returned` moved out of OPEN_REQUEST_STATUS_ORDER once the "Returned to you"
    box existed to surface it for its own owner — pinning someone ELSE's returned
    request above every open item was noise for admin/devops, who have nothing to
    do with it until the requester resubmits. It now sorts with finished work
    (withdrawn, completed, ...), newest first, same as those. A request that IS
    resubmitted (pending_approval/approved) goes right back to the open, oldest-
    first ordering — this only concerns it while it is actually sitting `returned`."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    make_user(session, id=2, name="Dev Two", username="devtwo")
    session.commit()
    now = datetime.now(timezone.utc)
    session.add_all([
        DeploymentRequest(
            task_id="PR-WAIT", requested_by=2, status=RequestStatus.pending_approval,
            created_at=now - timedelta(days=1),
        ),
        DeploymentRequest(
            task_id="PR-RETURNED", requested_by=2, status=RequestStatus.returned,
            created_at=now,
        ),
        DeploymentRequest(
            task_id="PR-DONE", requested_by=2, status=RequestStatus.completed,
            created_at=now - timedelta(hours=1),
        ),
    ])
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    # Still open work first (PR-WAIT), then the finished bucket newest-first:
    # PR-RETURNED (now) ahead of PR-DONE (an hour older) — not PR-RETURNED pinned
    # above PR-WAIT the way it would have been before this change.
    assert _row_order(response.text, ["PR-WAIT", "PR-RETURNED", "PR-DONE"]) == [
        "PR-WAIT", "PR-RETURNED", "PR-DONE",
    ]


def test_finished_requests_stay_newest_first(web):
    """Below the open ones the list is still a reverse-chronological history."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    now = datetime.now(timezone.utc)
    session.add_all([
        DeploymentRequest(task_id="PR-OLDER", requested_by=1, status=RequestStatus.completed, created_at=now - timedelta(days=2)),
        DeploymentRequest(task_id="PR-NEWER", requested_by=1, status=RequestStatus.completed, created_at=now),
    ])
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    assert _row_order(response.text, ["PR-NEWER", "PR-OLDER"]) == ["PR-NEWER", "PR-OLDER"]


def test_an_old_open_request_is_on_page_one_not_buried_by_pagination(web):
    """The sort runs before pagination — otherwise a forgotten request three
    pages back would only ever be hoisted within the page it already sat on,
    which is exactly where nobody looks."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_many_requests(session, 20)  # all rejected, so all "finished"
    session.add(
        DeploymentRequest(
            task_id="PR-FORGOTTEN", requested_by=1, status=RequestStatus.pending_approval,
            created_at=datetime.now(timezone.utc) - timedelta(days=30),
        )
    )
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    assert "PR-FORGOTTEN" in response.text
    assert _row_order(response.text, ["PR-FORGOTTEN", "PR-000"]) == ["PR-FORGOTTEN", "PR-000"]


def test_intake_requests_count_as_open_too(web):
    """"Open" is defined as "not finished", so the intake-skill's own stopgap
    status sorts up with the rest rather than silently landing among history."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    now = datetime.now(timezone.utc)
    session.add_all([
        DeploymentRequest(task_id="PR-DONE", requested_by=1, status=RequestStatus.completed, created_at=now),
        DeploymentRequest(task_id="PR-INTAKE", requested_by=1, status=RequestStatus.pending_intake, created_at=now - timedelta(days=1)),
    ])
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    assert _row_order(response.text, ["PR-INTAKE", "PR-DONE"]) == ["PR-INTAKE", "PR-DONE"]


def test_type_badge_carries_the_request_date_as_a_tooltip(web):
    """Hovering the Type badge shows when the request was made — the queue has
    no date column, so this is the only place that date is visible."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    session.add(
        DeploymentRequest(
            task_id="PR-DATED", requested_by=1, status=RequestStatus.pending_approval,
            created_at=datetime(2026, 3, 4, 9, 7, tzinfo=timezone.utc),
        )
    )
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    assert 'title="Requested 2026-03-04 09:07 AM UTC"' in response.text


def _seed_finished_request(session, *, task_id, status, completed_at, requester_id=1):
    """A request devops has finished, with the execution row that carries the time."""
    request = DeploymentRequest(
        task_id=task_id, requested_by=requester_id, status=status,
        created_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )
    session.add(request)
    session.flush()
    session.add(
        DeploymentExecution(
            request_id=request.id, executed_by=requester_id,
            claimed_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
            started_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
            completed_at=completed_at,
            status=ExecutionStatus.completed,
        )
    )
    session.commit()
    return request


def _row(response_text, task_id):
    body = response_text[response_text.index("<tbody>") : response_text.index("</tbody>")]
    return next(r for r in body.split("<tr>") if task_id in r)


def _cell(response_text, task_id, css_class):
    """The <td class=css_class> of the row carrying task_id."""
    row = _row(response_text, task_id)
    start = row.index(f'<td class="{css_class}">')
    return row[start : row.index("</td>", start)]


def _requested_at_cell(response_text, task_id):
    """The Requested At column — its own column, as in the design reference."""
    return _cell(response_text, task_id, "requested-at-cell")


def _deployed_at_cell(response_text, task_id):
    """The Deployed At column — its own column, as in the design reference."""
    return _cell(response_text, task_id, "deployed-at-cell")


def _action_cell(response_text, task_id):
    """The Action cell of the row carrying task_id."""
    body = response_text[response_text.index("<tbody>") : response_text.index("</tbody>")]
    row = next(r for r in body.split("<tr>") if task_id in r)
    return row[row.index('<div class="actions-inner">') :]


def test_deployed_at_column_shows_when_a_deployed_request_was_finished(web):
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_finished_request(
        session, task_id="PR-DEPLOYED", status=RequestStatus.completed,
        completed_at=datetime(2026, 9, 17, 14, 32, tzinfo=timezone.utc),
    )
    login_as(client, "rajib")

    page = client.get("/requests").text
    cell = _deployed_at_cell(page, "PR-DEPLOYED")

    assert "2026-09-17" in cell
    assert "02:32 PM UTC" in cell
    # The Action cell is for controls only now that the time has a column.
    assert "02:32 PM UTC" not in _action_cell(page, "PR-DEPLOYED")


def test_deployed_at_column_shows_the_finish_time_for_failed_and_rolled_back_too(web):
    """Also devops outcomes, and they carry a completed_at just the same."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_finished_request(
        session, task_id="PR-FAILED", status=RequestStatus.failed,
        completed_at=datetime(2026, 9, 16, 8, 5, tzinfo=timezone.utc),
    )
    _seed_finished_request(
        session, task_id="PR-ROLLED", status=RequestStatus.rolled_back,
        completed_at=datetime(2026, 9, 15, 19, 40, tzinfo=timezone.utc),
    )
    login_as(client, "rajib")

    page = client.get("/requests").text

    assert "08:05 AM UTC" in _deployed_at_cell(page, "PR-FAILED")
    assert "07:40 PM UTC" in _deployed_at_cell(page, "PR-ROLLED")


def test_deployed_at_column_is_blank_when_no_finish_time_was_recorded(web):
    """Older rows were finished before the execution row carried a time. They still
    show when they were requested; the Deployed At cell is simply empty, and the
    string "None" never appears."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_finished_request(
        session, task_id="PR-NOTIME", status=RequestStatus.completed, completed_at=None,
    )
    login_as(client, "rajib")

    page = client.get("/requests").text

    assert "None" not in _deployed_at_cell(page, "PR-NOTIME")
    assert "None" not in _requested_at_cell(page, "PR-NOTIME")
    assert "localtime" not in _deployed_at_cell(page, "PR-NOTIME")
    # The request time is still known even though the finish time never was.
    assert "localtime" in _requested_at_cell(page, "PR-NOTIME")


def test_action_cell_still_offers_mark_deployed_while_in_progress(web):
    """The finish time must not displace the button on unfinished rows."""
    client, session = web
    make_user(
        session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD,
        role=UserRole.admin,
    )
    session.commit()
    session.add(
        DeploymentRequest(
            task_id="PR-RUNNING", requested_by=1, status=RequestStatus.in_progress,
            created_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        )
    )
    session.commit()
    login_as(client, "rajib")

    cell = _action_cell(client.get("/requests").text, "PR-RUNNING")

    assert "Mark Deployed" in cell


def test_unfinished_request_shows_its_requested_time_and_no_deployed_time(web):
    """Requested At is filled on every row; Deployed At stays empty until devops is
    done; the Action cell never carries a time."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    session.add(
        DeploymentRequest(
            task_id="PR-WAITING", requested_by=1, status=RequestStatus.pending_approval,
            created_at=datetime(2026, 9, 14, 17, 20, tzinfo=timezone.utc),
        )
    )
    session.commit()
    login_as(client, "rajib")

    page = client.get("/requests").text

    assert "05:20 PM UTC" not in _action_cell(page, "PR-WAITING")
    assert "05:20 PM UTC" in _requested_at_cell(page, "PR-WAITING")
    assert "localtime" not in _deployed_at_cell(page, "PR-WAITING")


def test_finished_request_shows_requested_and_deployed_in_their_own_columns(web):
    """Both times appear only when devops is done with the row, each in its column."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_finished_request(
        session, task_id="PR-BOTH", status=RequestStatus.completed,
        completed_at=datetime(2026, 9, 17, 14, 32, tzinfo=timezone.utc),
    )
    login_as(client, "rajib")

    page = client.get("/requests").text

    # Each column carries its own fact: when it was asked for, and when it was done.
    assert "02:32 PM UTC" in _deployed_at_cell(page, "PR-BOTH")
    assert "02:32 PM UTC" not in _requested_at_cell(page, "PR-BOTH")
    assert "localtime" in _requested_at_cell(page, "PR-BOTH")


def test_page_timestamps_carry_the_instant_for_local_conversion(web):
    """Each rendered time ships the UTC instant in a <time datetime=...> so the
    browser can restate it in the viewer's own zone. The visible text stays valid
    UTC for anyone without JS."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_finished_request(
        session, task_id="PR-CONV", status=RequestStatus.completed,
        completed_at=datetime(2026, 9, 17, 14, 32, tzinfo=timezone.utc),
    )
    login_as(client, "rajib")

    cell = _deployed_at_cell(client.get("/requests").text, "PR-CONV")

    assert 'class="localtime"' in cell
    assert 'datetime="2026-09-17T14:32:00Z"' in cell


def test_type_badge_tooltip_is_convertible_too(web):
    """A title attribute can't hold markup, so the instant rides on a data
    attribute for the same script to rewrite."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    session.add(
        DeploymentRequest(
            task_id="PR-TIP", requested_by=1, status=RequestStatus.pending_approval,
            created_at=datetime(2026, 3, 4, 9, 7, tzinfo=timezone.utc),
        )
    )
    session.commit()
    login_as(client, "rajib")

    response = client.get("/requests")

    assert 'data-localtime-title="2026-03-04T09:07:00Z"' in response.text


def test_timestamps_split_date_and_time_so_narrow_columns_can_stack_them(web):
    """The Action column has no room for "2026-09-04 03:49 PM +06" on one line —
    it pushed the whole table into horizontal scroll. Date and time are separate
    elements so CSS can break between them, and so the conversion script can
    rewrite each half in place."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_finished_request(
        session, task_id="PR-SPLIT", status=RequestStatus.completed,
        completed_at=datetime(2026, 9, 17, 14, 32, tzinfo=timezone.utc),
    )
    login_as(client, "rajib")

    cell = _deployed_at_cell(client.get("/requests").text, "PR-SPLIT")

    assert '<span class="localtime-date">2026-09-17</span>' in cell
    assert '<span class="localtime-time">02:32 PM UTC</span>' in cell


def test_intake_rows_sort_below_work_that_is_actually_actionable(web):
    """pending_intake is the intake skill's stopgap state and the UI offers no way
    to action it. Ranking it first meant one stale August row sat above everything
    created since — someone would submit a request, look at the top of the queue,
    and see "Pending intake". It stays in the open group, just under the stages a
    person can actually move."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    now = datetime.now(timezone.utc)
    session.add_all([
        DeploymentRequest(task_id="PR-STALE", requested_by=1, status=RequestStatus.pending_intake, created_at=now - timedelta(days=30)),
        DeploymentRequest(task_id="PR-NEW", requested_by=1, status=RequestStatus.pending_approval, created_at=now),
        DeploymentRequest(task_id="PR-OLDDONE", requested_by=1, status=RequestStatus.completed, created_at=now - timedelta(days=60)),
    ])
    session.commit()
    login_as(client, "rajib")

    order = _row_order(client.get("/requests").text, ["PR-NEW", "PR-STALE", "PR-OLDDONE"])

    # Actionable first, intake after it, finished last — still above history.
    assert order == ["PR-NEW", "PR-STALE", "PR-OLDDONE"]


def test_status_is_the_reference_tag_with_its_icon(web):
    """The design reference's status tags: a coloured tag led by an SAP icon —
    Deployed is the positive tag with the "deployed" glyph (U+E1AB)."""
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    _seed_finished_request(
        session, task_id="PR-TAG", status=RequestStatus.completed,
        completed_at=datetime(2026, 9, 17, 14, 32, tzinfo=timezone.utc),
    )
    login_as(client, "rajib")

    row = _row(client.get("/requests").text, "PR-TAG")
    status = row[row.index('<div class="status-cell">') :]

    assert "st-positive" in status
    assert "&#xE1AB;" in status
    assert "rail-dot" not in row


def test_new_request_form_system_hint_does_not_promise_a_prefill(web):
    # System is never pre-filled from a Task ID any more (a CRM position doesn't say Test
    # or Live), so the hint under it must not claim it is.
    client, session = web
    make_user(session, id=1, name="Rajib Ahamad", username="rajib", password=DEFAULT_TEST_PASSWORD)
    session.commit()
    login_as(client, "rajib")

    html = client.get("/requests/new").text
    system_field = re.search(r'<select[^>]*id="environment".*?</div>', html, re.S).group(0)

    assert "Pre-fills from the selected Task ID" not in system_field
    assert "Choose Test or Live yourself" in system_field
    assert "Type to search open CRM orders" in html


# --- CRM time booking on Deployed (docs/superpowers/specs/2026-12-13-crm-time-booking-design.md)

from app.main import app as fastapi_app  # noqa: E402
from app.models.crm_time_booking import CrmTimeBooking  # noqa: E402
from app.routers.dashboard import get_crm_provider_factory  # noqa: E402
from app.services.task_source import OrderProjectInfo  # noqa: E402


class _FakeCrm:
    def __init__(self):
        self.booked = []

    def lookup_order_projects(self, orders):
        return {order_id: OrderProjectInfo(None, None, None) for order_id in orders}

    def book_time(self, payload):
        self.booked.append(payload)


def _booking_on(crm, path="/time-visu/external-bookings"):
    settings = get_settings().model_copy(update={"task_api_time_booking_path": path})
    fastapi_app.dependency_overrides[get_settings] = lambda: settings
    fastapi_app.dependency_overrides[get_crm_provider_factory] = lambda: (lambda: crm)


def _seed_bookable_request(session):
    _seed_in_progress_standard_request(session)
    order = CrmOrder(
        id=1, custom_id="PR-04100", project_custom_id="P106", project_checked_at=datetime(2026, 12, 13)
    )
    order.positions = [CrmOrderPosition(id=10, pos="10")]
    session.add(order)
    deployer = session.get(User, 3)
    deployer.email, deployer.source_system_id = "deployer@example.com", "101088"
    make_user(
        session, id=4, name="Finisher", username="finisher", password=DEFAULT_TEST_PASSWORD,
        machine_group_id=DEPLOY_TEAM_MACHINE_GROUP_ID,
    )
    finisher = session.get(User, 4)
    finisher.email, finisher.source_system_id = "finisher@example.com", "101099"
    session.get(DeploymentRequest, 1).crm_position_ids = "10"
    session.commit()


def test_deploy_books_time_for_whoever_clicked_deployed(web):
    client, session = web
    _seed_bookable_request(session)  # Start was clicked by "Deployer" (id 3)
    crm = _FakeCrm()
    _booking_on(crm)
    login_as(client, "finisher")

    response = client.post("/requests/1/deploy", data={"current_version": "2026.34.34"}, follow_redirects=True)

    assert session.get(DeploymentRequest, 1).status == RequestStatus.completed
    assert [(p["user_email"], p["machine_custom_id"], p["project_custom_id"]) for p in crm.booked] == [
        ("finisher@example.com", "101099", "P106")
    ]
    assert "time booked (0.25 h)" in response.text


def test_deploy_books_nothing_while_the_booking_path_is_unset(web):
    client, session = web
    _seed_bookable_request(session)
    crm = _FakeCrm()
    _booking_on(crm, path=None)  # explicit: a developer's .env may already set the real path
    login_as(client, "deployer")

    client.post("/requests/1/deploy", data={"current_version": "2026.34.34"})

    assert crm.booked == []
    assert session.query(CrmTimeBooking).count() == 0


def test_deploy_still_completes_when_time_booking_blows_up(web, monkeypatch):
    client, session = web
    _seed_bookable_request(session)
    _booking_on(_FakeCrm())

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr("app.routers.dashboard.book_request_time", _boom)
    login_as(client, "deployer")

    response = client.post("/requests/1/deploy", data={"current_version": "2026.34.34"}, follow_redirects=False)

    assert response.status_code == 303
    session.expire_all()
    assert session.get(DeploymentRequest, 1).status == RequestStatus.completed


def _seed_failed_booking(session, status="failed", error="CRM returned 500: boom"):
    _seed_bookable_request(session)
    request = session.get(DeploymentRequest, 1)
    request.status = RequestStatus.completed
    execution = session.query(DeploymentExecution).filter_by(request_id=1).one()
    execution.completed_at, execution.status = execution.started_at, ExecutionStatus.completed
    session.add(
        CrmTimeBooking(
            request_id=1, project_custom_id="P106", booked_for_user_id=4, hours=0.25,
            status=status, error=error, attempts=1,
        )
    )
    session.commit()


def _requests_table(text):
    # Assert on the table, not the whole page: the page also carries JSON blobs.
    return text[text.index("<table"):text.rindex("</table>")]


def test_a_failed_booking_shows_time_not_booked_and_retry_to_the_deploy_team(web):
    client, session = web
    _seed_failed_booking(session)
    login_as(client, "deployer")

    table = _requests_table(client.get("/requests?status=completed").text)

    assert "Time not booked" in table
    assert "CRM returned 500: boom" in table
    assert 'action="/requests/1/crm-time/retry"' in table


def test_a_failed_booking_shows_no_retry_to_the_requester(web):
    client, session = web
    _seed_failed_booking(session)
    login_as(client, "requester")

    table = _requests_table(client.get("/requests?status=completed").text)

    assert "Time not booked" in table
    assert "/crm-time/retry" not in table


def test_an_over_limit_booking_offers_book_anyway(web):
    client, session = web
    _seed_failed_booking(session, status="over_limit", error="duration 15.5 h exceeds 8 h")
    login_as(client, "deployer")

    table = _requests_table(client.get("/requests?status=completed").text)

    assert "Book anyway" in table


def test_a_booked_request_shows_nothing_about_time(web):
    client, session = web
    _seed_failed_booking(session, status="booked", error=None)
    login_as(client, "deployer")

    table = _requests_table(client.get("/requests?status=completed").text)

    assert "Time not booked" not in table and "/crm-time/retry" not in table


def test_retry_resends_the_failed_booking_for_the_original_person(web):
    client, session = web
    _seed_failed_booking(session)
    crm = _FakeCrm()
    _booking_on(crm)
    login_as(client, "deployer")  # not the person who clicked Deployed (finisher, id 4)

    response = client.post("/requests/1/crm-time/retry", follow_redirects=True)

    assert [p["user_email"] for p in crm.booked] == ["finisher@example.com"]
    session.expire_all()
    assert session.query(CrmTimeBooking).one().status == "booked"
    assert "time booked (0.25 h)" in response.text


def test_retry_is_refused_to_anyone_outside_the_deploy_team(web):
    client, session = web
    _seed_failed_booking(session)
    crm = _FakeCrm()
    _booking_on(crm)
    login_as(client, "requester")

    response = client.post("/requests/1/crm-time/retry", follow_redirects=False)

    assert response.status_code == 403
    assert crm.booked == []
