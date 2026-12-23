from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — registers all models on Base.metadata
from app.database import Base
from app.models.bitbucket_main_branch_status import BitbucketMainBranchStatus
from app.models.client import Client
from app.models.deployable_task import DeployableTask
from app.models.team import Team
from app.models.user import User, UserRole
from app.services.sync import (
    sync_bitbucket_main_status,
    sync_clients,
    sync_deployable_tasks,
    sync_team_leads,
    sync_teams,
    sync_user_contacts,
    sync_users,
)
from app.services.task_source import ClientInfo, DeployableTaskInfo, TeamInfo, TeamLeadInfo, UserContactInfo, UserInfo


class FakeBitbucketProvider:
    def __init__(self, version, pr_number):
        self._version = version
        self._pr_number = pr_number

    def get_main_branch_status(self):
        from app.services.bitbucket_source import BitbucketMainStatusInfo
        return BitbucketMainStatusInfo(version=self._version, pr_number=self._pr_number)


class FakeProvider:
    def __init__(self, users=(), teams=(), team_leads=(), user_contacts=(), deployable_tasks=(), clients=()):
        self._users = users
        self._teams = teams
        self._team_leads = team_leads
        self._user_contacts = user_contacts
        self._deployable_tasks = deployable_tasks
        self._clients = clients

    def list_users(self):
        return self._users

    def list_teams(self):
        return self._teams

    def list_team_leads(self):
        return self._team_leads

    def list_user_contacts(self):
        return self._user_contacts

    def list_deployable_tasks(self):
        return self._deployable_tasks

    def get_task(self, task_id):
        raise NotImplementedError

    def search_tasks(self, query):
        raise NotImplementedError

    def list_clients(self):
        return self._clients


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_sync_users_creates_new_users_with_developer_role_default(db_session):
    provider = FakeProvider(
        [
            UserInfo(source_system_id="101088", name="Rajib Ahamad", machine_group_id=4),
            UserInfo(source_system_id="101099", name="Farhan Ahmed", machine_group_id=None),
        ]
    )

    result = sync_users(db_session, provider)

    assert (result.created, result.updated) == (2, 0)
    users = db_session.query(User).order_by(User.source_system_id).all()
    assert [u.source_system_id for u in users] == ["101088", "101099"]
    assert users[0].name == "Rajib Ahamad"
    assert users[0].machine_group_id == 4
    assert users[0].role == UserRole.developer
    assert users[0].last_synced_at is not None
    assert users[1].machine_group_id is None


def test_sync_users_updates_existing_without_creating_duplicates(db_session):
    sync_users(db_session, FakeProvider([UserInfo(source_system_id="101088", name="Rajib Ahamad", machine_group_id=4)]))

    result = sync_users(
        db_session, FakeProvider([UserInfo(source_system_id="101088", name="Rajib A.", machine_group_id=9)])
    )

    assert (result.created, result.updated) == (0, 1)
    users = db_session.query(User).all()
    assert len(users) == 1
    assert users[0].name == "Rajib A."
    assert users[0].machine_group_id == 9


def test_sync_users_never_overwrites_a_manually_assigned_role(db_session):
    provider = FakeProvider([UserInfo(source_system_id="101088", name="Rajib Ahamad", machine_group_id=4)])
    sync_users(db_session, provider)

    user = db_session.query(User).filter_by(source_system_id="101088").one()
    user.role = UserRole.team_lead
    db_session.commit()

    sync_users(db_session, provider)

    user = db_session.query(User).filter_by(source_system_id="101088").one()
    assert user.role == UserRole.team_lead


def test_sync_users_does_not_clobber_an_existing_email(db_session):
    provider = FakeProvider([UserInfo(source_system_id="101088", name="Rajib Ahamad", machine_group_id=4)])
    sync_users(db_session, provider)

    user = db_session.query(User).filter_by(source_system_id="101088").one()
    user.email = "rahamad@schertech.com"
    db_session.commit()

    sync_users(db_session, provider)

    user = db_session.query(User).filter_by(source_system_id="101088").one()
    assert user.email == "rahamad@schertech.com"


def test_sync_teams_creates_new_teams_keyed_by_crm_id(db_session):
    provider = FakeProvider(
        teams=[
            TeamInfo(id=1, source_system_id="MG-00001", name="Team QA"),
            TeamInfo(id=3, source_system_id="MG-00003", name="Developer"),
        ]
    )

    result = sync_teams(db_session, provider)

    assert (result.created, result.updated) == (2, 0)
    teams = db_session.query(Team).order_by(Team.id).all()
    assert [(t.id, t.source_system_id, t.name) for t in teams] == [
        (1, "MG-00001", "Team QA"),
        (3, "MG-00003", "Developer"),
    ]
    assert teams[0].last_synced_at is not None


def test_sync_teams_updates_existing_without_creating_duplicates(db_session):
    sync_teams(db_session, FakeProvider(teams=[TeamInfo(id=1, source_system_id="MG-00001", name="Team QA")]))

    result = sync_teams(db_session, FakeProvider(teams=[TeamInfo(id=1, source_system_id="MG-00001", name="Team QA Renamed")]))

    assert (result.created, result.updated) == (0, 1)
    teams = db_session.query(Team).all()
    assert len(teams) == 1
    assert teams[0].name == "Team QA Renamed"


def test_sync_clients_creates_new_clients_keyed_by_crm_custom_id(db_session):
    provider = FakeProvider(
        clients=[
            ClientInfo(source_system_id="C-00001", name="Intercable (ICT)"),
            ClientInfo(source_system_id="C-00002", name="Schertech GmbH"),
        ]
    )

    result = sync_clients(db_session, provider)

    assert (result.created, result.updated) == (2, 0)
    clients = db_session.query(Client).order_by(Client.source_system_id).all()
    assert [(c.source_system_id, c.name) for c in clients] == [
        ("C-00001", "Intercable (ICT)"),
        ("C-00002", "Schertech GmbH"),
    ]
    assert clients[0].last_synced_at is not None


def test_sync_clients_updates_existing_without_creating_duplicates(db_session):
    sync_clients(db_session, FakeProvider(clients=[ClientInfo(source_system_id="C-00001", name="Intercable")]))

    result = sync_clients(
        db_session, FakeProvider(clients=[ClientInfo(source_system_id="C-00001", name="Intercable (ICT)")])
    )

    assert (result.created, result.updated) == (0, 1)
    clients = db_session.query(Client).all()
    assert len(clients) == 1
    assert clients[0].name == "Intercable (ICT)"


def test_sync_clients_matches_an_existing_manually_created_client_by_name(db_session):
    # A client created by hand via the "+ Add new client" flow on the request form
    # (app/routers/dashboard.py) has no source_system_id yet — the first sync should
    # adopt that row (matched by name) rather than creating a duplicate Client with the
    # same name.
    db_session.add(Client(name="Intercable (ICT)"))
    db_session.commit()

    result = sync_clients(db_session, FakeProvider(clients=[ClientInfo(source_system_id="C-00001", name="Intercable (ICT)")]))

    assert (result.created, result.updated) == (0, 1)
    clients = db_session.query(Client).all()
    assert len(clients) == 1
    assert clients[0].source_system_id == "C-00001"


def test_sync_team_leads_promotes_matched_developer_and_backfills_contact_info(db_session):
    sync_users(db_session, FakeProvider(users=[UserInfo(source_system_id="101088", name="Rajib Ahamad")]))

    result = sync_team_leads(
        db_session,
        FakeProvider(
            team_leads=[
                TeamLeadInfo(source_system_id="101088", name="Rajib Ahamad", email="rahamad@schertech.com", username="ahamad")
            ]
        ),
    )

    assert (result.matched, result.promoted) == (1, 1)
    user = db_session.query(User).filter_by(source_system_id="101088").one()
    assert user.role == UserRole.team_lead
    assert user.email == "rahamad@schertech.com"
    assert user.username == "ahamad"


def test_sync_team_leads_sets_team_leader_user_id_from_the_leads_own_machine_group(db_session):
    # Rajib Ahamad's own Machine record puts him in machine_group_id 13 — that's the team
    # he leads, resolved the same way User.team already resolves via machine_group_id.
    sync_users(
        db_session,
        FakeProvider(users=[UserInfo(source_system_id="101088", name="Rajib Ahamad", machine_group_id=13)]),
    )
    sync_teams(db_session, FakeProvider(teams=[TeamInfo(id=13, source_system_id="MG-00013", name="Team Rajib")]))

    sync_team_leads(
        db_session,
        FakeProvider(team_leads=[TeamLeadInfo(source_system_id="101088", name="Rajib Ahamad")]),
    )

    user = db_session.query(User).filter_by(source_system_id="101088").one()
    team = db_session.get(Team, 13)
    assert team.leader_user_id == user.id


def test_sync_team_leads_skips_setting_leader_when_team_not_synced_locally_yet(db_session):
    # sync_teams() hasn't run for machine_group_id 13 — must not error, just leave it unset.
    sync_users(
        db_session,
        FakeProvider(users=[UserInfo(source_system_id="101088", name="Rajib Ahamad", machine_group_id=13)]),
    )

    result = sync_team_leads(
        db_session,
        FakeProvider(team_leads=[TeamLeadInfo(source_system_id="101088", name="Rajib Ahamad")]),
    )

    assert (result.matched, result.promoted) == (1, 1)
    assert db_session.query(Team).count() == 0


def test_sync_team_leads_never_demotes_an_existing_higher_role(db_session):
    sync_users(db_session, FakeProvider(users=[UserInfo(source_system_id="101088", name="Rajib Ahamad")]))
    user = db_session.query(User).filter_by(source_system_id="101088").one()
    user.role = UserRole.admin
    db_session.commit()

    provider = FakeProvider(
        team_leads=[TeamLeadInfo(source_system_id="101088", name="Rajib Ahamad", email="rahamad@schertech.com")]
    )
    result = sync_team_leads(db_session, provider)

    assert (result.matched, result.promoted) == (1, 0)
    user = db_session.query(User).filter_by(source_system_id="101088").one()
    assert user.role == UserRole.admin


def test_sync_team_leads_skips_a_supervisor_with_no_matching_machine_user(db_session):
    # e.g. "Theodor Scherer" / non-factory staff in the Users feed who never appeared
    # in the Machines feed at all — must not create a new User row from this alone.
    provider = FakeProvider(team_leads=[TeamLeadInfo(source_system_id="541", name="Theodor Scherer")])

    result = sync_team_leads(db_session, provider)

    assert (result.matched, result.promoted) == (0, 0)
    assert db_session.query(User).count() == 0


def test_sync_team_leads_rerun_does_not_re_promote_or_duplicate(db_session):
    sync_users(db_session, FakeProvider(users=[UserInfo(source_system_id="101088", name="Rajib Ahamad")]))
    provider = FakeProvider(
        team_leads=[TeamLeadInfo(source_system_id="101088", name="Rajib Ahamad", email="rahamad@schertech.com")]
    )

    first = sync_team_leads(db_session, provider)
    second = sync_team_leads(db_session, provider)

    assert (first.matched, first.promoted) == (1, 1)
    assert (second.matched, second.promoted) == (1, 0)  # already team_lead, nothing left to promote
    assert db_session.query(User).count() == 1


def test_sync_user_contacts_backfills_email_and_username_for_a_regular_developer(db_session):
    # e.g. Biprojit Roy — an ordinary developer, not a supervisor, so sync_team_leads()
    # never touches him; this is the only sync step that fills in his contact info.
    sync_users(db_session, FakeProvider(users=[UserInfo(source_system_id="101003", name="Biprojit Roy")]))

    result = sync_user_contacts(
        db_session,
        FakeProvider(
            user_contacts=[
                UserContactInfo(source_system_id="101003", name="Biprojit Roy", email="bproy@schertech.com", username="biprojit")
            ]
        ),
    )

    assert (result.matched, result.backfilled) == (1, 1)
    user = db_session.query(User).filter_by(source_system_id="101003").one()
    assert user.email == "bproy@schertech.com"
    assert user.username == "biprojit"
    assert user.role == UserRole.developer  # unchanged — contact sync never touches role


def test_sync_users_stores_and_refreshes_the_crm_machine_id(db_session):
    for machine_id in (37, 41):  # the CRM can recreate someone's machine under a new id
        sync_users(db_session, FakeProvider([UserInfo(source_system_id="101088", name="A", crm_machine_id=machine_id)]))
        assert db_session.query(User).one().crm_machine_id == machine_id


def test_sync_user_contacts_stores_the_crm_user_id_without_counting_it_as_backfilled(db_session):
    sync_users(db_session, FakeProvider([UserInfo(source_system_id="101088", name="A")]))
    result = sync_user_contacts(
        db_session, FakeProvider(user_contacts=[UserContactInfo(source_system_id="101088", name="A", crm_user_id=123)])
    )
    assert db_session.query(User).one().crm_user_id == 123
    assert result.backfilled == 0  # the CLI reports this number as "email/username updated"


def test_sync_user_contacts_skips_a_user_with_no_matching_machine_record(db_session):
    provider = FakeProvider(user_contacts=[UserContactInfo(source_system_id="541", name="Theodor Scherer")])

    result = sync_user_contacts(db_session, provider)

    assert (result.matched, result.backfilled) == (0, 0)
    assert db_session.query(User).count() == 0


def test_sync_user_contacts_rerun_reports_zero_backfilled_once_up_to_date(db_session):
    sync_users(db_session, FakeProvider(users=[UserInfo(source_system_id="101003", name="Biprojit Roy")]))
    provider = FakeProvider(
        user_contacts=[
            UserContactInfo(source_system_id="101003", name="Biprojit Roy", email="bproy@schertech.com", username="biprojit")
        ]
    )

    first = sync_user_contacts(db_session, provider)
    second = sync_user_contacts(db_session, provider)

    assert (first.matched, first.backfilled) == (1, 1)
    assert (second.matched, second.backfilled) == (1, 0)  # already up to date, nothing changed


def _deploy_task(operation_id, target_status="PLANNED", **overrides):
    defaults = dict(
        operation_id=operation_id,
        order_id=552,
        task_id="PR-03045",
        order_name="Some order",
        client_name="VolaPlast GmbH & Co. KG",
        item_custom_id="ReportV",
        item_name="ReportVisu",
        pos_id="0040",
        target="test",
        target_status=target_status,
        assigned_developer_custom_id="101088",
        assigned_developer_name="Rajib Ahamad",
        due_date="2026-08-04 00:00:00",
    )
    defaults.update(overrides)
    return DeployableTaskInfo(**defaults)


def test_sync_deployable_tasks_creates_row(db_session):
    info = _deploy_task(2060)

    result = sync_deployable_tasks(db_session, FakeProvider(deployable_tasks=[info]))

    assert (result.created, result.updated) == (1, 0)

    task = db_session.get(DeployableTask, 2060)
    assert task.order_id == 552
    assert task.task_id == "PR-03045"
    assert task.pos_id == "0040"
    assert task.target_status == "PLANNED"
    assert task.due_date == datetime(2026, 8, 4)
    assert task.assigned_developer_name == "Rajib Ahamad"


def test_sync_deployable_tasks_allows_two_orders_sharing_the_same_task_id(db_session):
    # Two distinct orders (different order_id) both numbered "PR-9999" — a real scenario
    # per the user's report, not just a hypothetical. Both must persist as separate rows,
    # disambiguated by order_id, since operation_id (not task_id) is the true unique key.
    provider = FakeProvider(
        deployable_tasks=[
            _deploy_task(3001, order_id=100, task_id="PR-9999"),
            _deploy_task(3002, order_id=200, task_id="PR-9999"),
        ]
    )

    result = sync_deployable_tasks(db_session, provider)

    assert (result.created, result.updated) == (2, 0)
    rows = db_session.query(DeployableTask).filter(DeployableTask.task_id == "PR-9999").order_by(DeployableTask.id).all()
    assert [(r.id, r.order_id) for r in rows] == [(3001, 100), (3002, 200)]


def test_sync_deployable_tasks_rerun_updates_not_duplicates(db_session):
    provider = FakeProvider(deployable_tasks=[_deploy_task(2060)])

    first = sync_deployable_tasks(db_session, provider)
    second = sync_deployable_tasks(db_session, provider)

    assert (first.created, first.updated) == (1, 0)
    assert (second.created, second.updated) == (0, 1)
    assert db_session.query(DeployableTask).count() == 1  # upsert, not a duplicate row


def test_sync_bitbucket_main_status_creates_row_on_first_sync(db_session):
    sync_bitbucket_main_status(db_session, FakeBitbucketProvider("2026.34.34", 1234))

    status = db_session.get(BitbucketMainBranchStatus, 1)
    assert status is not None
    assert status.version == "2026.34.34"
    assert status.pr_number == 1234
    assert status.last_synced_at is not None


def test_sync_bitbucket_main_status_updates_in_place_not_duplicates(db_session):
    sync_bitbucket_main_status(db_session, FakeBitbucketProvider("2026.34.34", 1234))
    sync_bitbucket_main_status(db_session, FakeBitbucketProvider("2026.34.40", 1300))

    assert db_session.query(BitbucketMainBranchStatus).count() == 1
    status = db_session.get(BitbucketMainBranchStatus, 1)
    assert status.version == "2026.34.40"
    assert status.pr_number == 1300


def test_sync_bitbucket_main_status_bumps_version_changed_at_when_version_differs(db_session):
    sync_bitbucket_main_status(db_session, FakeBitbucketProvider("2026.34.34", 1234))
    first = db_session.get(BitbucketMainBranchStatus, 1)
    first_changed_at = first.version_changed_at
    assert first_changed_at is not None

    sync_bitbucket_main_status(db_session, FakeBitbucketProvider("2026.34.40", 1300))
    second = db_session.get(BitbucketMainBranchStatus, 1)

    assert second.version_changed_at > first_changed_at
    assert second.version == "2026.34.40"


def test_sync_bitbucket_main_status_leaves_version_changed_at_when_version_is_the_same(db_session):
    sync_bitbucket_main_status(db_session, FakeBitbucketProvider("2026.34.34", 1234))
    first = db_session.get(BitbucketMainBranchStatus, 1)
    first_changed_at = first.version_changed_at
    first_synced_at = first.last_synced_at

    sync_bitbucket_main_status(db_session, FakeBitbucketProvider("2026.34.34", 1234))
    second = db_session.get(BitbucketMainBranchStatus, 1)

    assert second.version_changed_at == first_changed_at  # unchanged
    assert second.last_synced_at > first_synced_at  # this DOES bump every time


# --- sync_crm_orders() (docs/superpowers/specs/2026-11-18-crm-orders-import-design.md)

import httpx  # noqa: E402

from app.models.crm_order import CrmOrder, CrmOrderPosition  # noqa: E402
from app.services.sync import sync_crm_orders  # noqa: E402
from app.services.task_source import CrmOrderInfo, CrmPositionInfo, OrderProjectInfo, OrdersFetch  # noqa: E402


class FakeOrdersProvider:
    def __init__(self, fetch=None, error=None, projects=None, lookup_error=None):
        self._fetch = fetch
        self._error = error
        self.statuses = []
        self.projects = projects or {}
        self.lookup_error = lookup_error
        self.lookups = []

    def lookup_order_projects(self, orders):
        self.lookups.append(dict(orders))
        if self.lookup_error is not None:
            raise self.lookup_error
        return {order_id: self.projects.get(order_id, OrderProjectInfo(None, None, None)) for order_id in orders}

    def list_orders(self, status="active"):
        self.statuses.append(status)
        if self._error is not None:
            raise self._error
        return self._fetch


def _position(id, pos="10", item_name="BaseVisu", operations=None):
    return CrmPositionInfo(
        id=id,
        pos=pos,
        item_crm_id=3,
        item_custom_id="BaseV",
        item_name=item_name,
        quantity=8,
        due_date="2026-12-10 00:00:00",
        status="PLANNED",
        status_plan="PLANNED",
        operations=operations if operations is not None else [{"id": id * 10, "name": "Development"}],
    )


def _order_info(id, positions=None, customer_name="SCT Technology GmbH", is_closed=False):
    return CrmOrderInfo(
        id=id,
        custom_id=f"PR-{id:05d}",
        name=None,
        is_closed=is_closed,
        customer_crm_id=3083 if customer_name else None,
        customer_name=customer_name,
        source_type="App\\Models\\TaskVisu\\Task",
        source_id=4523,
        positions=positions if positions is not None else [_position(id * 10)],
    )


def _fetch(*orders, complete=True):
    return OrdersFetch(orders=list(orders), total=len(orders), complete=complete)


def _stored_order(session, id, *, is_closed=False, closed_at=None, position_ids=()):
    order = CrmOrder(id=id, custom_id=f"PR-{id:05d}", is_closed=is_closed, closed_at=closed_at)
    order.positions = [CrmOrderPosition(id=pid, pos=str(10 + i)) for i, pid in enumerate(position_ids)]
    session.add(order)
    session.commit()
    return order


def test_sync_crm_orders_creates_orders_and_positions(db_session):
    fetch = _fetch(
        _order_info(1, positions=[_position(10, "10"), _position(11, "20", item_name="QualiVisu")]),
        _order_info(2, customer_name=None),
    )
    result = sync_crm_orders(db_session, FakeOrdersProvider(fetch))

    assert (result.created, result.updated, result.closed, result.complete) == (2, 0, 0, True)
    assert result.open_count == 2
    assert db_session.query(CrmOrder).count() == 2
    assert db_session.query(CrmOrderPosition).count() == 3
    order = db_session.get(CrmOrder, 1)
    assert (order.custom_id, order.customer_name, order.is_closed) == ("PR-00001", "SCT Technology GmbH", False)
    assert order.first_seen_at is not None and order.last_synced_at is not None
    position = db_session.get(CrmOrderPosition, 11)
    assert (position.order_id, position.pos, position.item_name) == (1, "20", "QualiVisu")
    assert position.due_date == datetime(2026, 12, 10)
    assert position.operations == [{"id": 110, "name": "Development"}]
    assert db_session.get(CrmOrder, 2).customer_name is None


def test_sync_crm_orders_updates_existing_without_touching_first_seen_at(db_session):
    sync_crm_orders(db_session, FakeOrdersProvider(_fetch(_order_info(1))))
    first_seen = db_session.get(CrmOrder, 1).first_seen_at

    renamed = _order_info(1, positions=[_position(10, item_name="Renamed")])
    result = sync_crm_orders(db_session, FakeOrdersProvider(_fetch(renamed)))

    assert (result.created, result.updated) == (0, 1)
    assert db_session.get(CrmOrder, 1).first_seen_at == first_seen
    assert db_session.get(CrmOrderPosition, 10).item_name == "Renamed"


def test_sync_crm_orders_closes_open_orders_missing_from_a_complete_fetch(db_session):
    _stored_order(db_session, 1)
    _stored_order(db_session, 2)
    result = sync_crm_orders(db_session, FakeOrdersProvider(_fetch(_order_info(1))))

    assert result.closed == 1
    order = db_session.get(CrmOrder, 2)
    assert order.is_closed is True
    assert order.closed_at is not None
    assert db_session.get(CrmOrder, 1).is_closed is False


def test_sync_crm_orders_closes_nothing_when_fetch_incomplete(db_session):
    _stored_order(db_session, 1)
    _stored_order(db_session, 2)
    result = sync_crm_orders(db_session, FakeOrdersProvider(_fetch(_order_info(1), complete=False)))

    assert (result.closed, result.complete) == (0, False)
    assert db_session.get(CrmOrder, 2).is_closed is False


def test_sync_crm_orders_reopens_an_order_that_comes_back(db_session):
    _stored_order(db_session, 1, is_closed=True, closed_at=datetime(2026, 11, 1))
    sync_crm_orders(db_session, FakeOrdersProvider(_fetch(_order_info(1))))

    order = db_session.get(CrmOrder, 1)
    assert order.is_closed is False
    assert order.closed_at is None


def test_sync_crm_orders_deactivates_positions_dropped_from_an_open_order(db_session):
    _stored_order(db_session, 1, position_ids=(10, 11))
    sync_crm_orders(db_session, FakeOrdersProvider(_fetch(_order_info(1, positions=[_position(10)]))))

    assert db_session.get(CrmOrderPosition, 10).is_active is True
    dropped = db_session.get(CrmOrderPosition, 11)
    assert dropped is not None
    assert dropped.is_active is False


def test_sync_crm_orders_reactivates_a_position_that_comes_back(db_session):
    _stored_order(db_session, 1, position_ids=(10,))
    db_session.get(CrmOrderPosition, 10).is_active = False
    db_session.commit()
    sync_crm_orders(db_session, FakeOrdersProvider(_fetch(_order_info(1, positions=[_position(10)]))))
    assert db_session.get(CrmOrderPosition, 10).is_active is True


def test_sync_crm_orders_commits_nothing_when_fetch_raises(db_session):
    _stored_order(db_session, 2)
    error = httpx.HTTPStatusError("500", request=httpx.Request("GET", "http://x"), response=httpx.Response(500))

    with pytest.raises(httpx.HTTPStatusError):
        sync_crm_orders(db_session, FakeOrdersProvider(error=error))

    assert db_session.get(CrmOrder, 2).is_closed is False
    assert db_session.query(CrmOrder).count() == 1


def test_sync_crm_orders_leaves_already_closed_orders_alone(db_session):
    closed_at = datetime(2026, 11, 1, 9, 0)
    _stored_order(db_session, 2, is_closed=True, closed_at=closed_at)
    result = sync_crm_orders(db_session, FakeOrdersProvider(_fetch(_order_info(1))))

    assert result.closed == 0
    assert db_session.get(CrmOrder, 2).closed_at == closed_at


# --- backfill_crm_orders(): old requests onto CRM positions (one-off, see the spec)

from app.models.deployment_request import DeploymentRequest  # noqa: E402
from app.services.sync import backfill_crm_orders  # noqa: E402


def _old_task(session, id, order_id=1):
    session.add(
        DeployableTask(id=id, order_id=order_id, task_id="PR-03161", pos_id="0040", target="live", target_status="PLANNED")
    )


def _old_request(session, deployable_task_ids, crm_position_ids=None, task_id="PR-03161"):
    request = DeploymentRequest(
        task_id=task_id,
        module_name="BaseVisu",
        deployable_task_ids=deployable_task_ids,
        crm_position_ids=crm_position_ids,
        created_at=datetime(2026, 9, 1),
    )
    session.add(request)
    session.commit()
    return request


def _closed_order_with_ops(id, ops_by_position):
    """ops_by_position: {position_id: [operation ids]}"""
    positions = [
        _position(position_id, pos=str(10 * (i + 1)), operations=[{"id": op} for op in ops])
        for i, (position_id, ops) in enumerate(ops_by_position.items())
    ]
    return _order_info(id, positions=positions, is_closed=True)


def _backfill_fixture(session):
    _old_task(session, 2838)
    _old_task(session, 2846)
    session.commit()
    first = _old_request(session, "2838")
    second = _old_request(session, "2846,2838")
    fetch = _fetch(_closed_order_with_ops(1, {891: [2838], 892: [2846]}))
    return first, second, FakeOrdersProvider(fetch)


def test_backfill_maps_old_operation_ids_to_positions(db_session):
    first, second, provider = _backfill_fixture(db_session)

    result = backfill_crm_orders(db_session, provider)

    assert provider.statuses == ["all"]
    assert (result.requests_updated, result.skipped_request_ids, result.complete) == (2, [], True)
    assert result.orders_imported == 1
    db_session.refresh(first)
    db_session.refresh(second)
    assert first.crm_position_ids == "891"
    assert second.crm_position_ids == "892,891"
    order = db_session.get(CrmOrder, 1)
    assert order.is_closed is True
    assert order.closed_at is not None
    assert {p.id for p in order.positions} == {891, 892}


def test_backfill_leaves_deployable_task_ids_and_text_untouched(db_session):
    first, second, provider = _backfill_fixture(db_session)
    backfill_crm_orders(db_session, provider)
    db_session.refresh(second)
    assert (second.deployable_task_ids, second.task_id, second.module_name) == ("2846,2838", "PR-03161", "BaseVisu")
    assert db_session.query(DeployableTask).count() == 2


def test_backfill_never_overwrites_existing_crm_position_ids(db_session):
    _old_task(db_session, 2838)
    db_session.commit()
    already = _old_request(db_session, "2838", crm_position_ids="555")
    result = backfill_crm_orders(db_session, FakeOrdersProvider(_fetch(_closed_order_with_ops(1, {891: [2838]}))))
    db_session.refresh(already)
    assert already.crm_position_ids == "555"
    assert result.requests_updated == 0


def test_backfill_skips_request_with_unmappable_id(db_session):
    _old_task(db_session, 2838)
    _old_task(db_session, 4000)
    db_session.commit()
    partly = _old_request(db_session, "2838,4000")
    result = backfill_crm_orders(db_session, FakeOrdersProvider(_fetch(_closed_order_with_ops(1, {891: [2838]}))))
    db_session.refresh(partly)
    assert partly.crm_position_ids is None
    assert result.skipped_request_ids == [partly.id]


def test_backfill_is_idempotent(db_session):
    first, second, provider = _backfill_fixture(db_session)
    backfill_crm_orders(db_session, provider)
    closed_at = db_session.get(CrmOrder, 1).closed_at

    again = backfill_crm_orders(db_session, provider)

    assert again.requests_updated == 0
    db_session.refresh(second)
    assert second.crm_position_ids == "892,891"
    assert db_session.get(CrmOrder, 1).closed_at == closed_at
    assert db_session.query(CrmOrderPosition).count() == 2


def test_backfill_writes_nothing_when_fetch_incomplete(db_session):
    _old_task(db_session, 2838)
    db_session.commit()
    request = _old_request(db_session, "2838")
    fetch = _fetch(_closed_order_with_ops(1, {891: [2838]}), complete=False)

    result = backfill_crm_orders(db_session, FakeOrdersProvider(fetch))

    assert result.complete is False
    db_session.refresh(request)
    assert request.crm_position_ids is None
    assert db_session.query(CrmOrder).count() == 0


def test_backfill_only_imports_orders_behind_old_rows(db_session):
    first, second, _ = _backfill_fixture(db_session)
    unrelated = _closed_order_with_ops(2, {900: [9999]})
    fetch = _fetch(_closed_order_with_ops(1, {891: [2838], 892: [2846]}), unrelated)

    backfill_crm_orders(db_session, FakeOrdersProvider(fetch))

    assert db_session.get(CrmOrder, 2) is None


def test_sync_crm_orders_marks_position_finished_when_every_operation_is_closed_or_deleted(db_session):
    # The CRM leaves a finished position's own status at PLANNED (seen live on PR-03457
    # / 10–60); only its operations say it's done.
    fetch = _fetch(
        _order_info(
            1,
            positions=[
                _position(10, "10", operations=[{"id": 1, "status": "CLOSED"}, {"id": 2, "status": "DELETED"}]),
                _position(11, "20", operations=[{"id": 3, "status": "CLOSED"}, {"id": 4, "status": "IN_PRODUCTION"}]),
                _position(12, "30", operations=[]),
            ],
        )
    )
    sync_crm_orders(db_session, FakeOrdersProvider(fetch))

    assert db_session.get(CrmOrderPosition, 10).is_finished is True
    assert db_session.get(CrmOrderPosition, 11).is_finished is False
    assert db_session.get(CrmOrderPosition, 12).is_finished is False  # no operations: can't tell, keep it


def test_sync_crm_orders_unfinishes_a_position_that_gets_new_work(db_session):
    done = _order_info(1, positions=[_position(10, operations=[{"id": 1, "status": "CLOSED"}])])
    sync_crm_orders(db_session, FakeOrdersProvider(_fetch(done)))
    reopened = _order_info(1, positions=[_position(10, operations=[{"id": 1, "status": "CLOSED"}, {"id": 2, "status": "PLANNED"}])])
    sync_crm_orders(db_session, FakeOrdersProvider(_fetch(reopened)))
    assert db_session.get(CrmOrderPosition, 10).is_finished is False


# --- task/project lookup after the orders sync (2026-12-13-crm-time-booking-design.md)


def test_sync_crm_orders_stores_each_new_orders_task_and_project(db_session):
    provider = FakeOrdersProvider(
        _fetch(_order_info(1), _order_info(2)), projects={1: OrderProjectInfo("T-4523", 9, "P106")}
    )

    result = sync_crm_orders(db_session, provider)

    assert provider.lookups == [{1: 4523, 2: 4523}]
    order = db_session.get(CrmOrder, 1)
    assert (order.task_custom_id, order.project_crm_id, order.project_custom_id) == ("T-4523", 9, "P106")
    assert order.project_checked_at is not None
    # Looked up, CRM has no project: still marked checked, so booking skips it instead of retrying forever.
    assert db_session.get(CrmOrder, 2).project_checked_at is not None
    assert result.project_lookup_error is None


def test_sync_crm_orders_only_looks_up_orders_not_checked_yet_or_whose_task_changed(db_session):
    sync_crm_orders(db_session, FakeOrdersProvider(_fetch(_order_info(1), _order_info(2))))

    moved = _order_info(2)
    moved.source_id = 9999
    provider = FakeOrdersProvider(_fetch(_order_info(1), moved, _order_info(3)))
    sync_crm_orders(db_session, provider)

    assert provider.lookups == [{2: 9999, 3: 4523}]


def test_sync_crm_orders_sends_no_task_id_for_an_order_not_created_from_a_task(db_session):
    plain = _order_info(1)
    plain.source_type = None
    plain.source_id = None
    provider = FakeOrdersProvider(_fetch(plain))

    sync_crm_orders(db_session, provider)

    assert provider.lookups == [{1: None}]


def test_a_failed_project_lookup_never_undoes_the_orders_sync(db_session):
    _stored_order(db_session, 7)
    provider = FakeOrdersProvider(_fetch(_order_info(1)), lookup_error=httpx.ConnectError("CRM down"))

    result = sync_crm_orders(db_session, provider)

    assert db_session.get(CrmOrder, 1) is not None
    assert db_session.get(CrmOrder, 7).is_closed is True  # the complete fetch still closed it
    assert db_session.get(CrmOrder, 1).project_checked_at is None  # retried next run
    assert result.closed == 1 and result.complete is True
    assert "CRM down" in result.project_lookup_error
