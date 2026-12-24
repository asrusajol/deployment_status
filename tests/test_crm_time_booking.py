"""CRM time booking on deploy (docs/superpowers/specs/2026-12-13-crm-time-booking-design.md)."""

from datetime import datetime, timedelta, timezone

import pytest

from app.models.deployment_request import DeploymentEnvironment
from app.services.crm_time_booking import booking_comment, booking_date, booking_hours

START = datetime(2026, 12, 13, 9, 0)


@pytest.mark.parametrize(
    "elapsed, expected",
    [
        (timedelta(0), 0.25),  # never 0
        (timedelta(minutes=7), 0.25),
        (timedelta(minutes=15), 0.25),
        (timedelta(minutes=15, seconds=1), 0.5),
        (timedelta(hours=1, minutes=40), 1.75),
        (timedelta(hours=2, minutes=30), 2.5),
    ],
)
def test_booking_hours_round_up_to_the_next_quarter_hour(elapsed, expected):
    assert booking_hours(START, START + elapsed) == expected


def test_booking_hours_accepts_a_naive_start_and_an_aware_end():
    # started_at comes back from the DB naive (UTC by convention); completed_at is set in
    # memory by the deploy route as an aware UTC datetime. Subtracting them raw is a TypeError.
    end = (START + timedelta(minutes=40)).replace(tzinfo=timezone.utc)
    assert booking_hours(START, end) == 0.75


def test_booking_date_is_the_local_day_not_the_utc_day():
    # 20:30 UTC on the 12th is 02:30 on the 13th in Dhaka.
    assert booking_date(datetime(2026, 12, 12, 20, 30), "Asia/Dhaka") == "2026-12-13"
    assert booking_date(datetime(2026, 12, 12, 20, 30, tzinfo=timezone.utc), "UTC") == "2026-12-12"


def test_booking_comment_names_request_orders_and_environment():
    assert (
        booking_comment(1234, ["PR-04100", "PR-04101"], DeploymentEnvironment.live)
        == "Deployment request #1234 (PR-04100, PR-04101, Live) from DevOps"
    )


def test_booking_comment_omits_a_missing_environment():
    assert booking_comment(7, ["PR-04100"], None) == "Deployment request #7 (PR-04100) from DevOps"


# --- book_request_time() / retry_request_time() ---------------------------------------

import httpx  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import app.models  # noqa: E402,F401 — registers all models on Base.metadata
from app.config import Settings  # noqa: E402
from app.database import Base  # noqa: E402
from app.models.crm_order import CrmOrder, CrmOrderPosition  # noqa: E402
from app.models.crm_time_booking import CrmTimeBooking  # noqa: E402
from app.models.deployment_execution import DeploymentExecution, ExecutionStatus  # noqa: E402
from app.models.deployment_request import DeploymentRequest, RequestStatus, RequestType  # noqa: E402
from app.models.user import User, UserRole  # noqa: E402
from app.services.crm_time_booking import book_request_time, retry_request_time  # noqa: E402
from app.services.task_source import OrderProjectInfo  # noqa: E402

TASK_SOURCE = "App\\Models\\TaskVisu\\Task"
# _env_file=None: these tests must not change once a developer sets the real path or activity in .env.
ON = Settings(_env_file=None, task_api_time_booking_path="/time-visu/registered-times")


PROJECT_IDS = {"P106": 130, "P007": 7, "P900": 900}  # custom_id -> the CRM's Projects.id


class FakeCrm:
    def __init__(self, projects=None, lookup_error=None, book_errors=()):
        self.projects = projects or {}
        self.lookup_error = lookup_error
        self.book_errors = list(book_errors)
        self.lookups = []
        self.booked = []

    def project_id(self, custom_id):
        if self.lookup_error is not None:
            raise self.lookup_error
        return {"P009": 9}[custom_id]

    def lookup_order_projects(self, orders):
        self.lookups.append(dict(orders))
        if self.lookup_error is not None:
            raise self.lookup_error
        return {order_id: self.projects.get(order_id, OrderProjectInfo(None, None, None)) for order_id in orders}

    def book_time(self, payload):
        if self.book_errors:
            raise self.book_errors.pop(0)
        self.booked.append(payload)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _order(db, id, project=None, checked=True, task_id=4523):
    order = CrmOrder(
        id=id, custom_id=f"PR-{id:05d}", source_type=TASK_SOURCE, source_id=task_id,
        project_custom_id=project, project_crm_id=PROJECT_IDS.get(project),
        project_checked_at=datetime(2026, 12, 13) if checked else None,
    )
    order.positions = [CrmOrderPosition(id=id * 10, pos="10")]
    db.add(order)


def _seed(db, *, orders=((1, "P106"),), crm_user_id=123, crm_machine_id=37, minutes=100):
    db.add(User(id=3, name="Deployer", crm_user_id=crm_user_id, crm_machine_id=crm_machine_id, role=UserRole.devops))
    for order_id, project in orders:
        _order(db, order_id, project)
    request = DeploymentRequest(
        id=1, request_type=RequestType.standard, environment=DeploymentEnvironment.live,
        crm_position_ids=",".join(str(order_id * 10) for order_id, _ in orders),
        status=RequestStatus.completed, created_at=START,
    )
    db.add(request)
    db.add(
        DeploymentExecution(
            request_id=1, executed_by=3, claimed_at=START, started_at=START,
            completed_at=START + timedelta(minutes=minutes), status=ExecutionStatus.completed,
        )
    )
    db.commit()
    return request


def _rows(db):
    return {row.project_custom_id: row for row in db.query(CrmTimeBooking).all()}


def test_booking_is_off_until_the_endpoint_path_is_set(db):
    request = _seed(db)
    crm = FakeCrm()

    outcome = book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=Settings(_env_file=None))

    assert outcome is None
    assert crm.booked == [] and crm.lookups == []
    assert db.query(CrmTimeBooking).count() == 0


def test_books_one_booking_per_distinct_project_with_full_hours_each(db):
    request = _seed(db, orders=((1, "P106"), (2, "P007"), (3, "P106")))
    crm = FakeCrm()

    outcome = book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    common = {
        "hours_split": 1.75, "user_id": 123, "machine_id": 37, "registered_times_type": "EMPLOYEE_MACHINE",
        "registerable_type": "App\\Models\\TaskVisu\\Project", "standard_value_key_activity_type_id": "1",
        "task_id": None, "prod_order_pos_operation_id": None, "date": "2026-12-13",
    }
    assert sorted(crm.booked, key=lambda p: p["project_id"]) == [
        {**common, "project_id": 7, "registerable_id": 7, "comment": "Deployment request #1 (PR-00002, Live) from DevOps"},
        {
            **common, "project_id": 130, "registerable_id": 130,
            "comment": "Deployment request #1 (PR-00001, PR-00003, Live) from DevOps",
        },
    ]
    rows = _rows(db)
    assert {key: row.status for key, row in rows.items()} == {"P106": "booked", "P007": "booked"}
    assert rows["P106"].booked_for_user_id == 3 and float(rows["P106"].hours) == 1.75
    assert outcome.unbooked == [] and len(outcome.booked) == 2
    assert crm.lookups == []  # every order was already checked by the sync


@pytest.mark.parametrize(
    "request_type, environment, comment",
    [
        (RequestType.db_dump_restore, None, "Deployment request #1 from DevOps"),
        (RequestType.test_local, None, "Deployment request #1 from DevOps"),
        (RequestType.standard, DeploymentEnvironment.live, "Deployment request #1 (Live) from DevOps"),
    ],
)
def test_a_request_without_orders_is_booked_on_crm_internal(db, request_type, environment, comment):
    request = _seed(db)
    request.crm_position_ids, request.request_type, request.environment = None, request_type, environment
    db.commit()
    crm = FakeCrm()

    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    assert [(p["project_id"], p["registerable_id"], p["hours_split"], p["comment"]) for p in crm.booked] == [
        (9, 9, 1.75, comment)
    ]
    assert _rows(db)["P009"].status == "booked"


def test_orders_without_any_project_are_booked_on_crm_internal(db):
    request = _seed(db, orders=((1, None), (2, None)))
    crm = FakeCrm()

    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    assert [(p["project_id"], p["comment"]) for p in crm.booked] == [
        (9, "Deployment request #1 (PR-00001, PR-00002, Live) from DevOps")
    ]


def test_crm_internal_that_cannot_be_found_is_a_failed_booking_that_retry_sends(db):
    request = _seed(db)
    request.crm_position_ids = None
    db.commit()
    crm = FakeCrm(lookup_error=httpx.ConnectError("CRM down"))

    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    assert (_rows(db)["P009"].status, crm.booked) == ("failed", [])

    crm.lookup_error = None
    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    assert _rows(db)["P009"].status == "booked"
    assert [p["project_id"] for p in crm.booked] == [9]


def test_a_failed_crm_internal_booking_moves_to_the_project_the_order_got_since(db):
    # Left behind, the P009 row would show "Time not booked" forever: nothing sends it again.
    request = _seed(db, orders=((1, None),))
    crm = FakeCrm(book_errors=[httpx.ReadTimeout("slow")])
    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)
    assert _rows(db)["P009"].status == "failed"

    crm.projects = {1: OrderProjectInfo("T-4523", 130, "P106")}
    outcome = retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    assert {key: row.status for key, row in _rows(db).items()} == {"P106": "booked"}
    assert [p["project_id"] for p in crm.booked] == [130]
    assert outcome.toast_suffix() == "time booked (1.75 h)"


def test_an_order_without_a_project_is_skipped_when_another_order_has_one(db):
    request = _seed(db, orders=((1, None), (2, "P007")))
    crm = FakeCrm()

    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    assert [p["project_id"] for p in crm.booked] == [7]
    assert set(_rows(db)) == {"P007"}


def test_an_order_not_looked_up_yet_is_looked_up_at_deploy_time(db):
    request = _seed(db, orders=((1, None),))
    db.get(CrmOrder, 1).project_checked_at = None
    db.commit()
    crm = FakeCrm(projects={1: OrderProjectInfo("T-4523", 9, "P106")})

    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    assert crm.lookups == [{1: 4523}]
    order = db.get(CrmOrder, 1)
    assert (order.task_custom_id, order.project_crm_id, order.project_custom_id) == ("T-4523", 9, "P106")
    assert order.project_checked_at is not None
    assert [p["project_id"] for p in crm.booked] == [9]


def test_a_failed_project_lookup_is_recorded_not_skipped_and_retry_resolves_it(db):
    request = _seed(db, orders=((1, None), (2, "P007")))
    db.get(CrmOrder, 1).project_checked_at = None
    db.commit()
    crm = FakeCrm(lookup_error=httpx.ConnectError("CRM down"))

    outcome = book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    rows = _rows(db)
    assert rows["P007"].status == "booked"
    assert rows[None].status == "failed"
    assert "project could not be looked up" in rows[None].error
    assert outcome.unbooked == [rows[None]]

    crm.lookup_error = None
    crm.projects = {1: OrderProjectInfo("T-4523", 9, "P106")}
    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    rows = _rows(db)
    assert set(rows) == {"P007", "P106"}
    assert rows["P106"].status == "booked"
    assert [p["project_id"] for p in crm.booked] == [7, 9]  # P007 not re-sent


def test_an_over_long_duration_is_held_and_only_sent_when_booked_anyway(db):
    request = _seed(db, minutes=15 * 60 + 30)
    crm = FakeCrm()

    outcome = book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    row = _rows(db)["P106"]
    assert (row.status, float(row.hours)) == ("over_limit", 15.5)
    assert row.error == "duration 15.5 h exceeds 8 h"
    assert crm.booked == [] and outcome.unbooked == [row]

    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    assert _rows(db)["P106"].status == "booked"
    assert [p["hours_split"] for p in crm.booked] == [15.5]


def test_a_rejected_booking_is_failed_with_the_crm_reason_and_retry_resends_only_it(db):
    rejected = httpx.HTTPStatusError(
        "422", request=httpx.Request("POST", "http://crm"), response=httpx.Response(422, text='{"message":"Unknown project"}')
    )
    request = _seed(db, orders=((1, "P106"), (2, "P007")))
    crm = FakeCrm(book_errors=[rejected])

    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    rows = _rows(db)
    failed = [row for row in rows.values() if row.status == "failed"]
    assert len(failed) == 1 and failed[0].error.startswith("CRM returned 422: ")
    assert "Unknown project" in failed[0].error
    assert failed[0].attempts == 1

    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    assert {row.status for row in _rows(db).values()} == {"booked"}
    assert len(crm.booked) == 2  # one first time, the failed one on retry — never the booked one twice
    assert _rows(db)[failed[0].project_custom_id].attempts == 2


@pytest.mark.parametrize("missing, named", [("crm_user_id", "no CRM user id"), ("crm_machine_id", "no CRM machine id")])
def test_a_user_without_crm_ids_fails_without_calling_the_crm(db, missing, named):
    request = _seed(db, **{missing: None})
    crm = FakeCrm()

    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    row = _rows(db)["P106"]
    assert row.status == "failed" and row.error == f"Deployer has {named} — run the roster sync, then Retry"
    assert crm.booked == []

    setattr(db.get(User, 3), missing, 55)  # the roster sync filled it in
    db.commit()
    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    assert _rows(db)["P106"].status == "booked"
    assert len(crm.booked) == 1


def test_a_crm_client_that_cannot_even_be_built_fails_the_bookings_instead_of_raising(db):
    request = _seed(db)

    def broken_factory():
        raise RuntimeError("task_api_base_url is not configured.")

    book_request_time(db, request, booked_for_id=3, provider_factory=broken_factory, settings=ON)

    row = _rows(db)["P106"]
    assert row.status == "failed" and "task_api_base_url" in row.error


def test_toast_summary_reports_booked_hours_or_the_reason(db):
    request = _seed(db)
    outcome = book_request_time(db, request, booked_for_id=3, provider_factory=FakeCrm, settings=ON)
    assert outcome.toast_suffix() == "time booked (1.75 h)"

    request2 = _seed_second_failed(db)
    outcome = book_request_time(db, request2, booked_for_id=3, provider_factory=FakeCrm, settings=ON)
    assert outcome.toast_suffix() == "time not booked: duration 15.5 h exceeds 8 h"


def _seed_second_failed(db):
    _order(db, 9, "P900")
    request = DeploymentRequest(
        id=2, request_type=RequestType.standard, crm_position_ids="90",
        status=RequestStatus.completed, created_at=START,
    )
    db.add(request)
    db.add(
        DeploymentExecution(
            request_id=2, executed_by=3, claimed_at=START, started_at=START,
            completed_at=START + timedelta(minutes=15 * 60 + 30), status=ExecutionStatus.completed,
        )
    )
    db.commit()
    return request


def test_retry_sends_the_hours_stored_on_the_booking(db):
    rejected = httpx.ConnectError("down")
    request = _seed(db)
    crm = FakeCrm(book_errors=[rejected])
    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)
    _rows(db)["P106"].hours = 3.0
    db.commit()

    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    assert [p["hours_split"] for p in crm.booked] == [3.0]


def test_book_anyway_that_fails_is_still_sent_on_the_next_retry(db):
    request = _seed(db, minutes=15 * 60 + 30)
    crm = FakeCrm(book_errors=[httpx.ConnectError("down")])
    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)  # held
    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)  # book anyway -> fails

    assert _rows(db)["P106"].status == "failed"
    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    assert _rows(db)["P106"].status == "booked"
    assert [p["hours_split"] for p in crm.booked] == [15.5]


def test_an_order_checked_before_its_task_had_a_project_is_rechecked_at_deploy(db):
    request = _seed(db, orders=((1, None),))  # checked by the sync, no project back then
    crm = FakeCrm(projects={1: OrderProjectInfo("T-4523", 9, "P106")})

    book_request_time(db, request, booked_for_id=3, provider_factory=lambda: crm, settings=ON)

    assert crm.lookups == [{1: 4523}]
    assert [p["project_id"] for p in crm.booked] == [9]


def test_retry_does_not_resend_what_another_click_booked_meanwhile(db):
    # Two people click Retry: the second has already read "failed" when the first one's
    # booking lands. The CRM accepts exact duplicates, so it would not catch this.
    request = _seed(db)
    book_request_time(
        db, request, booked_for_id=3, provider_factory=lambda: FakeCrm(book_errors=[httpx.ReadTimeout("slow")]), settings=ON
    )
    assert request.crm_time_bookings[0].status == "failed"
    with sessionmaker(bind=db.get_bind())() as other_click:
        other_click.query(CrmTimeBooking).update({"status": "booked"})
        other_click.commit()
    crm = FakeCrm()

    retry_request_time(db, request, provider_factory=lambda: crm, settings=ON)

    assert crm.booked == []
