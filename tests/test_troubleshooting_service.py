"""Troubleshooting time (docs/superpowers/specs/2026-12-23-troubleshooting-time-design.md)."""

from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — registers all models on Base.metadata
from app.config import Settings
from app.database import Base
from app.models.crm_order import CrmOrder
from app.models.crm_time_booking import CrmTimeBooking
from app.models.deployment_execution import DeploymentExecution, ExecutionStatus
from app.models.deployment_request import DeploymentRequest, RequestStatus, RequestType
from app.models.troubleshooting import UNSURE, TroubleshootingDay, TroubleshootingJob, TroubleshootingMember
from app.models.user import User, UserRole
from app.services import troubleshooting as ts
from app.services.task_source import TaskRef

ON = Settings(_env_file=None, task_api_time_booking_path="/time-visu/registered-times")
# 09:00 UTC = 15:00 in Dhaka.
T0 = datetime(2026, 12, 22, 9, 0)


class FakeCrm:
    def __init__(self, tasks=None, down=False, book_errors=()):
        self.tasks, self.down, self.book_errors, self.booked = tasks or {}, down, list(book_errors), []

    def find_task(self, custom_id, with_text=False):
        if self.down:
            raise httpx.ConnectError("refused")
        return self.tasks.get(custom_id)

    def project_id(self, custom_id):
        if self.down:
            raise httpx.ConnectError("refused")
        return int(custom_id[1:])

    def book_time(self, payload):
        error = self.book_errors.pop(0) if self.book_errors else None
        if error:
            raise error
        self.booked.append(payload)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    session.add_all([
        User(id=1, name="Rabbi", role=UserRole.devops, crm_user_id=101, crm_machine_id=11),
        User(id=2, name="Saikat", role=UserRole.devops, crm_user_id=102, crm_machine_id=12),
    ])
    session.commit()
    yield session
    session.close()


def new_job(db, crm=None, **kwargs):
    values = {"problem": "Orders page returns 500", "created_by": 1, "reference": "", "project": "", "start": True, "now": T0}
    crm = crm or FakeCrm()
    return ts.create_job(db, provider_factory=lambda: crm, settings=ON, **{**values, **kwargs})


def send(db, member, crm):
    return ts.send_hours(db, member, provider_factory=lambda: crm, settings=ON)


def save(db, member, hours, **kwargs):
    values = {"outcome": "Disk full", "project": "P009", "as_of": T0 + timedelta(hours=1), "confirm_long": False}
    ts.save_hours(db, member, hours=hours, settings=ON, **{**values, **kwargs})


# --- counting ---------------------------------------------------------------------------

def test_only_running_time_counts_and_a_day_is_rounded_once(db):
    member = new_job(db).members[0]
    ts.pause(db, member, T0 + timedelta(minutes=10))
    ts.start_timer(db, member, T0 + timedelta(hours=3), ON)
    ts.pause(db, member, T0 + timedelta(hours=3, minutes=10))

    counted = ts.counted_seconds(member, "Asia/Dhaka", T0 + timedelta(hours=9))

    assert counted == {date(2026, 12, 22): 20 * 60}
    # 2 x 16 min is 0.75 h for the day, not 0.5 h + 0.5 h.
    assert ts.quarter_hours(2 * 16 * 60) == 0.75


def test_a_timer_left_running_is_split_at_local_midnight(db):
    member = new_job(db).members[0]
    # 15:00 Dhaka until 10:00 the next morning.
    counted = ts.counted_seconds(member, "Asia/Dhaka", T0 + timedelta(hours=19))
    assert counted == {date(2026, 12, 22): 9 * 3600, date(2026, 12, 23): 10 * 3600}


def test_starting_one_job_pauses_the_other(db):
    first, second = new_job(db), new_job(db, now=T0 + timedelta(minutes=30))
    assert first.members[0].running is None
    assert first.members[0].sessions[0].ended_at == T0 + timedelta(minutes=30)
    assert second.members[0].running is not None

    assert ts.start_timer(db, first.members[0], T0 + timedelta(hours=1), ON) == [second.id]
    assert second.members[0].running is None and first.members[0].running is not None


def test_starting_never_pauses_a_teammates_timer(db):
    job = new_job(db)
    ts.assign(db, job, [2], assigned_by=1, note="please finish")
    ts.join(db, job, 2, T0 + timedelta(minutes=5))
    assert job.member_for(1).running and job.member_for(2).running


def test_starting_twice_keeps_one_timer(db):
    member = new_job(db).members[0]
    ts.start_timer(db, member, T0 + timedelta(minutes=5), ON)
    assert len(member.sessions) == 1


# --- what it is for ---------------------------------------------------------------------

def test_a_task_number_brings_its_project(db):
    job = new_job(db, FakeCrm({"T3139": TaskRef(3553, "T3139", "P106")}), reference=" t3139 ")
    assert (job.task_custom_id, job.project_custom_id) == ("T3139", "P106")


def test_a_task_without_a_project_falls_back_to_crm_internal(db):
    assert new_job(db, FakeCrm({"T1": TaskRef(1, "T1", None)}), reference="T1").project_custom_id == "P009"


def test_no_reference_is_crm_internal_and_a_chosen_project_wins(db):
    assert new_job(db).project_custom_id == "P009"
    crm = FakeCrm({"T1": TaskRef(1, "T1", "P106")})
    assert new_job(db, crm, reference="T1", project="p007").project_custom_id == "P007"


def test_an_order_brings_its_project_and_task(db):
    db.add(CrmOrder(id=5, custom_id="PR-03593", source_type="App\\Models\\TaskVisu\\Task", source_id=77,
                    task_custom_id="T44", project_custom_id="P016", project_checked_at=T0))
    db.commit()
    job = new_job(db, reference="PR-03593")
    assert (job.order_custom_id, job.task_custom_id, job.project_custom_id) == ("PR-03593", "T44", "P016")


@pytest.mark.parametrize("reference", ["T999", "PR-99999", "hello", "T1' or 1 eq 1"])
def test_an_unknown_or_malformed_reference_is_refused(db, reference):
    with pytest.raises(ts.TroubleshootingError):
        new_job(db, reference=reference)
    assert db.query(TroubleshootingJob).count() == 0


def test_a_malformed_project_is_refused(db):
    with pytest.raises(ts.TroubleshootingError):
        new_job(db, project="P009' or 1 eq 1")


def test_a_crm_outage_doesnt_stop_the_start_but_leaves_the_project_open(db):
    # Never P009 silently: this may well be a client's task.
    job = new_job(db, FakeCrm(down=True), reference="T3139")
    assert job.task_custom_id == "T3139" and job.project_custom_id is None
    assert job.members[0].running is not None
    with pytest.raises(ts.TroubleshootingError, match="project"):
        save(db, job.members[0], {date(2026, 12, 22): "1"}, project="")


# --- working together -------------------------------------------------------------------

def test_a_job_can_be_opened_for_a_teammate_only(db):
    job = new_job(db, start=False, assignees=[2], note="please check")
    assert [(m.user_id, m.status, m.assign_note) for m in job.members] == [(2, "assigned", "please check")]
    with pytest.raises(ts.TroubleshootingError):
        new_job(db, start=False)


def test_full_handover_closes_the_job_when_the_last_one_finishes(db):
    job = new_job(db)
    ts.assign(db, job, [2], assigned_by=1, note="logs checked")
    save(db, job.member_for(1), {date(2026, 12, 22): "1"})
    assert not job.is_closed  # still waiting for them to join
    ts.join(db, job, 2, T0 + timedelta(hours=2))
    assert not job.is_closed
    save(db, job.member_for(2), {date(2026, 12, 22): "0.5"}, as_of=T0 + timedelta(hours=3))
    assert job.is_closed


def test_declining_keeps_the_reason_and_can_be_asked_again(db):
    job = new_job(db)
    ts.assign(db, job, [2], assigned_by=1, note="")
    with pytest.raises(ts.TroubleshootingError):
        ts.decline(db, job.member_for(2), "  ")
    ts.decline(db, job.member_for(2), "on leave")
    assert (job.member_for(2).status, job.member_for(2).decline_reason) == ("declined", "on leave")
    ts.assign(db, job, [2], assigned_by=1, note="back now?")
    assert (job.member_for(2).status, job.member_for(2).decline_reason) == ("assigned", None)


def test_assigning_someone_already_working_changes_nothing(db):
    job = new_job(db)
    assert ts.assign(db, job, [1], assigned_by=2, note="x") == []
    assert job.member_for(1).status == "joined"


# --- finish and check the hours -----------------------------------------------------------

def test_finish_stops_the_timer_at_the_time_that_was_shown(db):
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 22): "1"}, as_of=T0 + timedelta(minutes=50))
    assert member.status == "finished" and member.outcome == "Disk full"
    assert member.sessions[0].ended_at == T0 + timedelta(minutes=50)
    assert [(d.day, d.hours, d.status) for d in member.days] == [(date(2026, 12, 22), Decimal("1"), "pending")]


@pytest.mark.parametrize("hours", ["abc", "-1", "1.1", "24.25", "nan", ""])
def test_impossible_hours_are_refused_and_nothing_is_saved(db, hours):
    member = new_job(db).members[0]
    with pytest.raises(ts.TroubleshootingError):
        save(db, member, {date(2026, 12, 22): hours})
    assert member.status == "joined" and member.running and db.query(TroubleshootingDay).count() == 0


def test_a_day_over_the_limit_must_be_confirmed(db):
    member = new_job(db).members[0]
    with pytest.raises(ts.TroubleshootingError, match="8 h"):
        save(db, member, {date(2026, 12, 22): "9"})
    save(db, member, {date(2026, 12, 22): "9"}, confirm_long=True)
    assert member.days[0].hours == 9


def test_finish_needs_a_note_and_refuses_a_future_day(db):
    member = new_job(db).members[0]
    with pytest.raises(ts.TroubleshootingError):
        save(db, member, {date(2026, 12, 22): "1"}, outcome=" ")
    with pytest.raises(ts.TroubleshootingError, match="future"):
        save(db, member, {date(2026, 12, 24): "1"})


def test_a_counted_day_missing_from_the_form_is_not_dropped_silently(db):
    member = new_job(db).members[0]
    with pytest.raises(ts.TroubleshootingError, match="2026-12-23"):
        save(db, member, {date(2026, 12, 22): "8"}, as_of=T0 + timedelta(hours=12))


def test_resume_after_finish_recounts_but_keeps_days_added_by_hand(db):
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 21): "2", date(2026, 12, 22): "3"})
    ts.start_timer(db, member, T0 + timedelta(hours=2), ON)
    assert member.status == "joined"
    assert [d.day for d in member.days] == [date(2026, 12, 21)]


# --- sending ------------------------------------------------------------------------------

def test_one_crm_entry_per_day_for_the_person_who_worked(db):
    crm = FakeCrm({"T3139": TaskRef(3553, "T3139", "P106")})
    member = new_job(db, crm, reference="T3139").members[0]
    save(db, member, {date(2026, 12, 21): "2.25", date(2026, 12, 22): "0.75", date(2026, 12, 20): "0"}, project="P106")

    result = send(db, member, crm)

    assert (result.booked, result.failed) == (2, 0)
    assert [(p["date"], p["hours_split"], p["project_id"], p["registerable_id"], p["user_id"], p["machine_id"]) for p in crm.booked] == [
        ("2026-12-21", 2.25, 106, 106, 101, 11), ("2026-12-22", 0.75, 106, 106, 101, 11),
    ]
    assert crm.booked[0]["comment"] == f"Support #{member.job_id} (T3139): Orders page returns 500"
    assert crm.booked[0]["registered_times_type"] == "EMPLOYEE_MACHINE"


def test_sending_again_never_repeats_a_booked_day(db):
    crm = FakeCrm()
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 22): "1"})
    send(db, member, crm)
    send(db, member, crm)
    assert len(crm.booked) == 1


def test_a_failed_day_keeps_its_hours_and_only_it_is_retried(db):
    crm = FakeCrm(book_errors=[None, httpx.ConnectError("refused")])
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 21): "1", date(2026, 12, 22): "2"})
    result = send(db, member, crm)
    assert (result.booked, result.failed) == (1, 1)
    assert member.days[1].status == "failed" and "reach" in member.days[1].error and member.days[1].hours == 2

    send(db, member, crm)
    assert [p["date"] for p in crm.booked] == ["2026-12-21", "2026-12-22"]
    assert member.days[1].error is None


def refused(status):
    return httpx.HTTPStatusError("no", request=httpx.Request("POST", "http://crm"), response=httpx.Response(status, text="no"))


@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), refused(502), refused(504)])
def test_an_unclear_answer_is_only_sent_again_after_checking_the_crm(db, error):
    crm = FakeCrm(book_errors=[error])
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 22): "1"})
    send(db, member, crm)
    assert member.days[0].error == UNSURE

    assert send(db, member, crm).failed == 1 and crm.booked == []
    # Resuming would count the day afresh and lose the warning.
    with pytest.raises(ts.TroubleshootingError, match="may already be in the CRM"):
        ts.start_timer(db, member, T0 + timedelta(hours=4), ON)
    ts.send_hours(db, member, provider_factory=lambda: crm, settings=ON, checked_crm=True)
    assert len(crm.booked) == 1 and member.days[0].error is None


def test_a_real_refusal_can_simply_be_retried(db):
    crm = FakeCrm(book_errors=[refused(422)])
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 22): "1"})
    send(db, member, crm)
    assert "refused it (422)" in member.days[0].error
    assert send(db, member, crm).booked == 1


def test_a_job_resumed_between_two_days_stops_the_send(db):
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 21): "1", date(2026, 12, 22): "2"})

    class Resumes(FakeCrm):
        def book_time(self, payload):
            db.execute(text("UPDATE troubleshooting_members SET status = 'joined'"))
            super().book_time(payload)

    crm = Resumes()
    send(db, member, crm)
    assert [p["date"] for p in crm.booked] == ["2026-12-21"]


def test_a_day_deleted_during_the_send_is_not_an_error(db):
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 21): "1", date(2026, 12, 22): "2"})

    class Deletes(FakeCrm):
        def book_time(self, payload):
            db.execute(text("DELETE FROM troubleshooting_days WHERE day = '2026-12-22'"))
            super().book_time(payload)

    crm = Deletes()
    assert send(db, member, crm).booked == 1 and len(crm.booked) == 1


def test_nothing_is_sent_without_the_persons_crm_ids(db):
    db.get(User, 1).crm_machine_id = None
    crm = FakeCrm()
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 22): "1"})
    assert send(db, member, crm).failed == 1
    assert crm.booked == [] and "roster sync" in member.days[0].error


def test_sent_days_are_locked_and_the_job_cannot_be_resumed(db):
    member = new_job(db).members[0]
    save(db, member, {date(2026, 12, 22): "1"})
    send(db, member, FakeCrm())
    save(db, member, {date(2026, 12, 22): "5", date(2026, 12, 21): "0.5"})
    assert {d.day.day: float(d.hours) for d in member.days} == {21: 0.5, 22: 1.0}
    with pytest.raises(ts.TroubleshootingError, match="sent"):
        ts.start_timer(db, member, T0 + timedelta(hours=4), ON)


# --- delete ---------------------------------------------------------------------------------

def test_delete_only_before_anything_is_sent_and_never_a_teammates_time(db):
    job = new_job(db)
    ts.delete_job(db, job, by_user_id=1)
    assert db.query(TroubleshootingMember).count() == 0

    sent = new_job(db)
    save(db, sent.members[0], {date(2026, 12, 22): "1"})
    send(db, sent.members[0], FakeCrm())
    with pytest.raises(ts.TroubleshootingError, match="sent"):
        ts.delete_job(db, sent, by_user_id=1)

    shared = new_job(db)
    ts.assign(db, shared, [2], assigned_by=1, note="")
    ts.join(db, shared, 2, T0 + timedelta(hours=1))
    with pytest.raises(ts.TroubleshootingError, match="Saikat"):
        ts.delete_job(db, shared, by_user_id=1)


@pytest.mark.parametrize("own, project, task_id", [("P106", "P106", 3553), ("P106", "P007", None), (None, "P009", 3553)])
def test_time_is_linked_to_the_task_unless_the_task_has_another_project(db, own, project, task_id):
    crm = FakeCrm({"T3139": TaskRef(3553, "T3139", own)})
    member = new_job(db, crm, reference="T3139").members[0]
    save(db, member, {date(2026, 12, 22): "1"}, project=project)
    send(db, member, crm)
    assert [(p["project_id"], p["task_id"]) for p in crm.booked] == [(int(project[1:]), task_id)]


def test_today_cannot_hold_more_hours_than_have_passed(db):
    # Checked at 16:10 in Dhaka: 16.25 h (rounded up) is the most today can hold.
    member = new_job(db).members[0]
    checked_at = T0 + timedelta(hours=1, minutes=10)
    with pytest.raises(ts.TroubleshootingError, match="future"):
        save(db, member, {date(2026, 12, 22): "16.5"}, as_of=checked_at, confirm_long=True)
    assert member.status == "joined"
    save(db, member, {date(2026, 12, 21): "20", date(2026, 12, 22): "16.25"}, as_of=checked_at, confirm_long=True)
    assert [float(d.hours) for d in member.days] == [20, 16.25]


# --- title and description from the CRM ------------------------------------------------------

AUDIT = TaskRef(3560, "T3141", None, title="Troubleshoot", description="Audit all local systems")


def test_an_empty_problem_takes_the_tasks_title_and_keeps_its_description(db):
    job = new_job(db, FakeCrm({"T3141": AUDIT}), reference="T3141", problem=" ")
    assert (job.problem, job.description) == ("Troubleshoot", "Audit all local systems")
    typed = new_job(db, FakeCrm({"T3141": AUDIT}), reference="T3141", problem="My words")
    assert (typed.problem, typed.description) == ("My words", "Audit all local systems")


def test_a_problem_is_still_needed_when_there_is_no_title_to_take(db):
    with pytest.raises(ts.TroubleshootingError, match="Describe"):
        new_job(db, problem="")
    with pytest.raises(ts.TroubleshootingError, match="Describe"):
        new_job(db, FakeCrm(down=True), reference="T3141", problem="")


def test_an_order_brings_its_tasks_text_or_its_own_name(db):
    for id, number, task in ((5, "PR-1", "T3141"), (6, "PR-2", None)):
        db.add(CrmOrder(id=id, custom_id=number, name="Order name", task_custom_id=task, project_custom_id="P016", project_checked_at=T0))
    db.commit()
    crm = FakeCrm({"T3141": AUDIT})
    found = ts.look_up(db, "pr-1", lambda: crm, T0)
    assert (found.title, found.description, found.project_custom_id) == ("Troubleshoot", "Audit all local systems", "P016")
    assert ts.look_up(db, "PR-2", lambda: crm, T0).title == "Order name"
    # The text is a convenience: the order's own project is known without the CRM.
    down = ts.look_up(db, "PR-1", lambda: FakeCrm(down=True), T0)
    assert (down.title, down.project_custom_id, down.looked_up) == ("Order name", "P016", True)


def test_an_order_takes_the_project_its_task_got_later(db):
    db.add(CrmOrder(id=5, custom_id="PR-1", task_custom_id="T44", project_checked_at=T0))
    db.commit()
    crm = FakeCrm({"T44": TaskRef(44, "T44", "P106")})
    assert new_job(db, crm, reference="PR-1").project_custom_id == "P106"
    # Unknown, not "none": it's chosen at Finish instead of landing on the internal project.
    assert new_job(db, FakeCrm(down=True), reference="PR-1").project_custom_id is None


@pytest.mark.parametrize("reference", ["T44", "PR-1"])
def test_no_database_connection_is_held_while_the_crm_answers(db, reference):
    db.add(CrmOrder(id=5, custom_id="PR-1", task_custom_id="T44", project_custom_id="P016", project_checked_at=T0))
    db.commit()
    held = []

    class Watches(FakeCrm):
        def find_task(self, custom_id, with_text=False):
            held.append(db.in_transaction())
            return TaskRef(44, "T44", "P016")

    db.query(User).all()
    ts.look_up(db, reference, Watches, T0)
    assert held == [False]


# --- a day's hours are not counted twice ------------------------------------------------------


def deployment(db, id, start, end, *, booked_for=1, status="booked"):
    """`start` and `end` in minutes after T0; no `end` is one still open."""
    db.add(DeploymentRequest(
        id=id, requested_by=1, request_type=RequestType.db_dump_restore, created_at=T0,
        status=RequestStatus.completed if end is not None else RequestStatus.in_progress,
    ))
    db.flush()
    db.add(DeploymentExecution(
        request_id=id, executed_by=1, claimed_at=T0, started_at=T0 + timedelta(minutes=start),
        completed_at=None if end is None else T0 + timedelta(minutes=end),
        status=ExecutionStatus.in_progress if end is None else ExecutionStatus.completed,
    ))
    if end is not None:
        # Two projects are two bookings, but the time only passed once.
        for project in ("P001", "P002"):
            db.add(CrmTimeBooking(request_id=id, project_custom_id=project, booked_for_user_id=booked_for, hours=1, status=status))
    db.commit()


def test_own_deployments_during_the_timer_are_found_once(db):
    member = new_job(db).members[0]
    deployment(db, 1, -30, 30)  # began before the timer: only 30 min overlap
    deployment(db, 2, 60, 90)
    deployment(db, 3, 80, 100)  # overlaps the one before: 60-100 is 40 min
    deployment(db, 4, 120, 150, booked_for=2)  # a teammate clicked Deployed
    deployment(db, 5, 160, 230, status="over_limit")  # held back, so not in the CRM
    ts.pause(db, member, T0 + timedelta(hours=4))
    deployment(db, 6, 300, 330)  # after the timer
    found = ts.deployment_seconds(db, member, "Asia/Dhaka", T0 + timedelta(hours=9))
    assert found == {date(2026, 12, 22): 70 * 60}


def test_a_deployment_over_midnight_is_split_by_day(db):
    member = new_job(db, now=T0 + timedelta(hours=8)).members[0]  # 23:00 in Dhaka
    deployment(db, 1, 8 * 60 + 30, 10 * 60)
    found = ts.deployment_seconds(db, member, "Asia/Dhaka", T0 + timedelta(hours=12))
    assert found == {date(2026, 12, 22): 30 * 60, date(2026, 12, 23): 60 * 60}


def test_an_open_deployment_is_named_not_subtracted(db):
    member = new_job(db).members[0]
    deployment(db, 7, 10, None)
    assert ts.deployment_seconds(db, member, "Asia/Dhaka", T0 + timedelta(hours=9)) == {}
    assert ts.open_deployments(db, 1) == [7]
    assert ts.open_deployments(db, 2) == []


@pytest.mark.parametrize("counted, deployed, hours", [(4 * 3600, 3600, 3), (3600, 3600, 0), (3600, 3590, 0.25), (600, 0, 0.25)])
def test_suggested_hours_leave_deployments_out(counted, deployed, hours):
    assert ts.suggested_hours(counted, deployed) == hours
