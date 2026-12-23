"""The Troubleshooting page (docs/superpowers/specs/2026-12-23-troubleshooting-time-design.md)."""

import json
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import text

from app.config import Settings, get_settings
from app.main import app
from app.models.troubleshooting import TroubleshootingJob, TroubleshootingMember, TroubleshootingSession
from app.models.user import User, UserRole
from app.routers import troubleshooting as troubleshooting_router
from app.routers.dashboard import get_crm_provider_factory
from app.services.task_source import TaskRef
from tests.conftest import DEFAULT_TEST_PASSWORD, login_as, make_user

TEAM = get_settings().task_api_deployable_machine_group_id


class FakeCrm:
    def __init__(self):
        self.booked = []

    def find_task(self, custom_id, with_text=False):
        if custom_id == "T500":
            raise RuntimeError("CRM down")
        return TaskRef(3553, custom_id, "P106", "Fix <b>orders</b>", "Line 1\n- item") if custom_id == "T3139" else None

    def project_id(self, custom_id):
        return int(custom_id[1:])

    def book_time(self, payload):
        self.booked.append(payload)

    def day_hours(self, user_id, day):
        if day == "2026-12-01":
            raise RuntimeError("CRM down")
        return {101: 5.25}[user_id]


@pytest.fixture()
def page(web):
    client, session = web
    for id, name, username, role, team in [
        (1, "Rabbi", "rabbi", UserRole.devops, TEAM), (2, "Saikat", "saikat", UserRole.devops, TEAM),
        (3, "Third", "third", UserRole.devops, TEAM), (4, "Boss", "boss", UserRole.admin, None),
        (5, "Outsider", "outsider", UserRole.developer, 1),
    ]:
        user = make_user(session, id=id, name=name, username=username, role=role, machine_group_id=team, password=DEFAULT_TEST_PASSWORD)
        user.crm_user_id, user.crm_machine_id = 100 + id, 10 + id
    make_user(session, id=6, name="Nologin", machine_group_id=TEAM)
    session.commit()
    crm = FakeCrm()
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, task_api_time_booking_path="/x", task_api_deployable_machine_group_id=TEAM
    )
    app.dependency_overrides[get_crm_provider_factory] = lambda: (lambda: crm)
    login_as(client, "rabbi")
    return client, session, crm


def create(client, **data):
    return client.post("/support", data={"problem": "Orders page returns 500", "start": "1", **data}, follow_redirects=False)


def ago(session, minutes):
    timer = session.query(TroubleshootingSession).filter_by(ended_at=None).one()
    timer.started_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes)
    session.commit()


def form_fields(html):
    return {
        "as_of": re.search(r'name="as_of" value="([^"]+)"', html).group(1),
        "day": re.findall(r'name="day" value="([^"]+)"', html),
        "hours": re.findall(r'name="hours"[^>]*? value="([^"]*)"', html),
    }


def test_everyone_gets_in_but_only_the_team_can_work_on_jobs(page):
    client, session, _ = page
    create(client)
    login_as(client, "outsider")
    assert 'href="/support"' in client.get("/dashboard").text
    assert client.get("/support").status_code == 200
    for action in ("take", "join", "pause", "resume", "send", "assign", "decline", "hours", "unassign/1"):
        assert client.post(f"/support/1/{action}", follow_redirects=False).status_code == 403, action
    assert client.get("/support/1").status_code == 404
    assert client.post("/support/1/delete", follow_redirects=False).status_code == 404


def test_open_check_and_send(page):
    client, session, crm = page
    assert create(client, reference="T3139").status_code == 303
    ago(session, 40)
    listing = client.get("/support").text
    assert "T3139" in listing and "Running" in listing

    detail = client.get("/support/1").text
    fields = form_fields(detail)
    assert sum(float(h) for h in fields["hours"]) in (0.75, 1.0)  # 1.0 only when the 40 min span midnight
    assert 'value="P106"' in detail
    # A field called "action" shadows form.action, which the pop-up posts to
    # (_form_dialog.html): Send then answered "Not Found" and booked nothing.
    assert 'name="action"' not in detail

    response = client.post("/support/1/hours", data={**fields, "outcome": "Disk full", "project": "P106", "then": "send"}, follow_redirects=False)
    assert response.status_code == 303
    assert len(crm.booked) == len(fields["day"]) and crm.booked[0]["project_id"] == 106
    assert "Sent to CRM" in client.get("/support").text


def test_save_now_and_send_later_is_sent_once(page):
    client, session, crm = page
    create(client)
    fields = form_fields(client.get("/support/1").text)
    client.post("/support/1/hours", data={**fields, "outcome": "x", "project": "P009", "then": "save"})
    assert crm.booked == [] and "Not sent" in client.get("/support").text
    client.post("/support/1/send")
    client.post("/support/1/send")
    assert len(crm.booked) == 1


def test_a_refused_form_comes_back_with_what_was_typed(page):
    client, _, crm = page
    create(client)
    fields = form_fields(client.get("/support/1").text)
    response = client.post(
        "/support/1/hours",
        data={"as_of": fields["as_of"], "day": fields["day"][:1], "hours": ["9.5"], "outcome": "<b>long</b>", "project": "P077", "then": "send"},
    )
    assert response.status_code == 400
    assert 'value="9.5"' in response.text and 'value="P077"' in response.text and "&lt;b&gt;long" in response.text
    assert "confirm_long" in response.text and crm.booked == []

    response = create(client, reference="T999")
    assert response.status_code == 400 and "no task T999" in response.text and 'value="T999"' in response.text


def test_a_teammate_is_asked_joins_and_books_their_own_time(page):
    client, session, crm = page
    create(client, assignee=["2"], note="logs checked, please finish")
    login_as(client, "saikat")
    assert 'class="nav-badge"' in client.get("/dashboard").text
    listing = client.get("/support").text
    assert "Assigned to you" in listing and "logs checked, please finish" in listing and "Rabbi" in listing

    client.post("/support/1/join")
    assert 'class="nav-badge"' not in client.get("/dashboard").text
    fields = form_fields(client.get("/support/1").text)
    client.post("/support/1/hours", data={**fields, "outcome": "done", "project": "P009", "then": "send"})
    assert [p["user_id"] for p in crm.booked] == [102]
    session.expire_all()
    job = session.get(TroubleshootingJob, 1)
    assert job.member_for(1).running is not None and not job.is_closed


def test_decline_and_take_back_an_assignment(page):
    client, session, _ = page
    create(client, assignee=["2", "3"])
    client.post("/support/1/unassign/3")
    login_as(client, "saikat")
    client.post("/support/1/decline", data={"reason": "on leave"})
    login_as(client, "rabbi")
    assert "on leave" in client.get("/support/1").text
    assert [m.user_id for m in session.query(TroubleshootingMember).order_by(TroubleshootingMember.user_id)] == [1, 2]


def test_strangers_dont_see_or_touch_a_job(page):
    client, session, _ = page
    create(client, problem="Secret client problem")
    login_as(client, "third")
    assert "Secret client problem" not in client.get("/support").text
    assert client.get("/support/1").status_code == 404
    for action in ("join", "pause", "resume", "send", "delete", "assign", "decline", "hours", "unassign/1"):
        assert client.post(f"/support/1/{action}", follow_redirects=False).status_code == 404, action
    login_as(client, "boss")
    assert "Secret client problem" in client.get("/support").text


def test_a_member_cannot_delete_someone_elses_job(page):
    client, session, _ = page
    create(client, assignee=["2"])
    login_as(client, "saikat")
    client.post("/support/1/delete")
    assert session.query(TroubleshootingJob).count() == 1
    login_as(client, "rabbi")
    client.post("/support/1/delete")
    assert session.query(TroubleshootingJob).count() == 0


def test_only_people_who_can_take_it_can_be_assigned(page):
    client, session, _ = page
    html = client.get("/support/new").text
    assert "Saikat" in html and "Boss" in html and "Outsider" not in html and "Nologin" not in html
    assert create(client, assignee=["5"]).status_code == 400
    assert session.query(TroubleshootingJob).count() == 0


def test_a_second_click_shows_the_list_not_an_error_page(page):
    client, _, _ = page
    create(client)
    for action in ("pause", "pause", "resume", "resume", "join"):
        assert client.post(f"/support/1/{action}", follow_redirects=False).status_code == 303


def test_new_request_has_a_support_tab_that_fits_who_opens_it(page):
    client, _, _ = page
    panel = lambda: client.get("/requests/new").text.split('id="tab-support"')[1].split("</section>")[0]
    assert 'action="/support"' in panel() and 'name="reference"' in panel() and "Saikat" in panel()
    login_as(client, "outsider")
    assert 'action="/support"' in panel() and 'name="problem"' in panel()
    assert "Saikat" not in panel() and 'name="start"' not in panel() and "/support/lookup" not in panel()


def test_a_future_day_is_refused_and_the_picker_stops_at_today(page):
    client, session, crm = page
    create(client)
    html = client.get("/support/1").text
    fields = form_fields(html)
    today = fields["day"][-1]
    assert f'type="date" name="day" max="{today}"' in html
    tomorrow = (datetime.fromisoformat(today) + timedelta(days=1)).date().isoformat()
    response = client.post("/support/1/hours", data={
        "as_of": fields["as_of"], "day": [*fields["day"], tomorrow], "hours": [*fields["hours"], "1"],
        "outcome": "x", "project": "P009", "then": "send",
    })
    assert response.status_code == 400 and "future" in response.text and crm.booked == []


def test_typing_a_number_loads_its_title_and_description(page):
    client, _, _ = page
    look = lambda ref: client.get("/support/lookup", params={"reference": ref})
    assert look("t3139").json() == {
        "reference": "T3139", "title": "Fix <b>orders</b>", "description": "Line 1\n- item", "project": "P106",
    }
    assert "no task T999" in look("T999").json()["error"]
    assert "reach" in look("T500").json()["error"]
    login_as(client, "outsider")
    assert look("T3139").status_code == 403


def test_the_description_is_shown_on_the_job_as_text(page):
    client, session, _ = page
    create(client, reference="T3139", problem="")
    html = client.get("/support/1").text
    assert "Fix &lt;b&gt;orders&lt;/b&gt;" in html and "Line 1\n- item" in html


# --- requests from outside the team ---------------------------------------------------------


def ask(client, **data):
    login_as(client, "outsider")
    response = client.post("/support", data={"problem": "Need a test database", **data}, follow_redirects=False)
    assert response.status_code == 303


def test_a_developers_request_reaches_the_whole_team_until_someone_takes_it(page):
    client, session, crm = page
    # Whatever else is posted, an outsider can't start a timer, assign or choose a project.
    ask(client, start="1", assignee=["2"], project="P077")
    job = session.get(TroubleshootingJob, 1)
    assert job.members == [] and job.project_custom_id == "P009"
    assert "Waiting for DevOps" in client.get("/support").text
    assert 'class="nav-badge"' not in client.get("/dashboard").text

    for name in ("rabbi", "saikat"):
        login_as(client, name)
        assert 'class="nav-badge"' in client.get("/dashboard").text
        html = client.get("/support").text
        assert "New requests (1)" in html and "Need a test database" in html and "Outsider" in html
    client.post("/support/1/take")
    assert 'class="nav-badge"' not in client.get("/dashboard").text

    login_as(client, "rabbi")
    assert "Need a test database" not in client.get("/support").text
    assert "Saikat already took" in client.post("/support/1/take").text
    session.expire_all()
    assert [m.user_id for m in job.members] == [2] and job.members[0].running

    login_as(client, "saikat")
    fields = form_fields(client.get("/support/1").text)
    client.post("/support/1/hours", data={**fields, "outcome": "Created db_test", "project": "P009", "then": "send"})
    assert crm.booked[0]["comment"] == "Support #1: Need a test database"
    login_as(client, "outsider")
    assert "Closed" in client.get("/support").text and "Created db_test" in client.get("/support/1").text


def test_a_requester_sees_no_crm_text_internal_notes_or_work_controls(page):
    client, _, _ = page
    ask(client, reference="T3139")
    login_as(client, "rabbi")
    assert "Line 1" in client.get("/support/1").text
    client.post("/support/1/assign", data={"assignee": ["2", "3"], "note": "internal remark"})
    login_as(client, "saikat")
    client.post("/support/1/decline", data={"reason": "private reason"})
    login_as(client, "outsider")
    html = client.get("/support/1").text
    assert "T3139" in html and "Third" in html
    for hidden in ("Line 1", "internal remark", "private reason", "/join", "/assign", "/unassign", 'name="hours"'):
        assert hidden not in html, hidden


def test_a_requester_must_describe_it_and_is_not_told_the_tasks_title(page):
    client, session, _ = page
    login_as(client, "outsider")
    response = client.post("/support", data={"problem": "", "reference": "T3139"})
    assert response.status_code == 400 and "Describe" in response.text and "Fix &lt;b" not in response.text
    assert session.query(TroubleshootingJob).count() == 0


def test_a_declined_request_goes_back_to_the_team(page):
    client, _, _ = page
    ask(client)
    login_as(client, "rabbi")
    client.post("/support/1/assign", data={"assignee": ["2"]})
    assert "New requests" not in client.get("/support").text
    login_as(client, "saikat")
    client.post("/support/1/decline", data={"reason": "on leave"})
    login_as(client, "third")
    assert "New requests (1)" in client.get("/support").text


def test_a_request_can_be_withdrawn_until_someone_works_on_it(page):
    client, session, _ = page
    ask(client)
    ask(client)
    assert "Withdraw" in client.get("/support/1").text
    client.post("/support/1/delete")
    login_as(client, "rabbi")
    assert "withdrawn" in client.post("/support/1/take").text
    client.post("/support/2/take")
    login_as(client, "outsider")
    assert "Withdraw" not in client.get("/support/2").text
    client.post("/support/2/delete")
    assert [job.id for job in session.query(TroubleshootingJob)] == [2]


@pytest.mark.parametrize("timer, runs", [("pause", False), ("keep", True)])
def test_assigning_hands_over_or_works_together(page, timer, runs):
    client, session, _ = page
    create(client)
    html = client.get("/support/1").text
    assert re.search(r'name="timer" value="pause" checked', html)
    client.post("/support/1/assign", data={"assignee": ["2"], "timer": timer})
    assert bool(session.get(TroubleshootingJob, 1).member_for(1).running) == runs


def test_the_timer_choice_is_only_there_for_a_running_timer(page):
    client, _, _ = page
    create(client)
    client.post("/support/1/pause")
    assert 'name="timer"' not in client.get("/support/1").text


def test_the_list_is_the_same_grid_as_request_and_says_who_asked(page):
    client, _, _ = page
    ask(client)
    login_as(client, "rabbi")
    client.post("/support/1/take")
    html = client.get("/support").text
    row = html.split('id="ts-table"')[1].split("<tbody>")[1].split("</tr>")[0]
    assert "Outsider" in row and "<time" in row
    assert 'data-column-order="dt-support-columns"' in html and 'data-grid-gear="dt-support-columns"' in html
    assert 'id="ts-search"' in html and "card-fill" in html


def test_an_empty_list_has_no_grid_controls(page):
    client, _, _ = page
    html = client.get("/support").text
    assert "Nothing here yet" in html and "data-grid-gear" not in html and 'id="ts-search"' not in html


def test_the_days_total_comes_from_the_crm_for_yourself_only(page):
    client, session, _ = page
    total = lambda day: client.get("/support/day-total", params={"day": day})
    assert total("2026-12-22").json() == {"hours": 5.25}
    assert "error" in total("2026-12-01").json() and "error" in total("nonsense").json()
    login_as(client, "outsider")
    assert total("2026-12-22").status_code == 403


def test_the_hours_page_asks_for_the_days_total(page):
    client, _, _ = page
    create(client)
    html = client.get("/support/1").text
    assert "/support/day-total" in html and "data-day-total" in html


@pytest.mark.parametrize("path, data", [
    ("take", {}), ("join", {}), ("assign", {"assignee": "2"}), ("unassign/2", {}), ("pause", {}), ("resume", {}),
    ("decline", {"reason": "busy"}), ("hours", {"as_of": "2099-01-01T00:00:00", "outcome": "x", "project": "P009"}), ("delete", {}),
])
def test_a_job_deleted_just_before_the_click_is_explained_not_an_error(page, monkeypatch, path, data):
    """Someone else's withdraw commits after this request found the job, before it locks it."""
    client, session, _ = page
    create(client)
    find = troubleshooting_router._job_or_404

    def find_then_lose_it(db, job_id, user):
        job = find(db, job_id, user)
        job.member_for(user.id)
        for table in ("troubleshooting_sessions", "troubleshooting_members", "troubleshooting_jobs"):
            db.execute(text(f"DELETE FROM {table}"))
        return job

    monkeypatch.setattr(troubleshooting_router, "_job_or_404", find_then_lose_it)
    response = client.post(f"/support/1/{path}", data=data, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/support")
    assert "Support #1 was withdrawn, or you&#39;re no longer on it" in client.get("/support").text


def test_text_loses_nul_characters_that_postgres_cannot_store(page):
    client, session, _ = page
    create(client, problem="a\x00b", assignee="2", note="c\x00d")
    job = session.query(TroubleshootingJob).one()
    assert (job.problem, job.member_for(2).assign_note) == ("ab", "cd")
    fields = form_fields(client.get("/support/1").text)
    client.post("/support/1/hours", data={**fields, "outcome": "e\x00f", "project": "P009"})
    login_as(client, "saikat")
    client.post("/support/1/decline", data={"reason": "\x00"})
    assert job.member_for(2).status == "assigned"
    client.post("/support/1/decline", data={"reason": "g\x00h"})
    session.expire_all()
    assert (job.member_for(1).outcome, job.member_for(2).decline_reason) == ("ef", "gh")


@pytest.mark.parametrize("hours", ["1e-999999999", "0.001", "NaN", "1e999999"])
def test_hours_the_column_cannot_store_are_refused(page, hours):
    client, session, _ = page
    create(client)
    fields = form_fields(client.get("/support/1").text)
    response = client.post("/support/1/hours", data={**fields, "hours": hours, "outcome": "x", "project": "P009"})
    assert response.status_code == 400 and "enter hours from 0 to 24" in response.text


def test_an_unclear_day_is_checked_on_the_hours_page_not_retried_from_the_list(page):
    client, session, crm = page
    create(client)
    fields = {**form_fields(client.get("/support/1").text), "outcome": "x", "project": "P009", "then": "send"}
    book, crm.book_time = crm.book_time, lambda payload: (_ for _ in ()).throw(httpx.ReadTimeout("slow"))
    client.post("/support/1/hours", data=fields)
    crm.book_time = book
    html = client.get("/support").text
    assert "Check hours" in html and "/support/1/send" not in html
    html = client.get("/support/1").text
    assert 'name="checked_crm"' in html and "/support/1/resume" not in html
    client.post("/support/1/send")
    client.post("/support/1/hours", data=fields)
    assert crm.booked == []
    client.post("/support/1/hours", data={**fields, "checked_crm": "1"})
    assert len(crm.booked) == len(fields["day"])


def test_someone_who_left_the_team_can_still_finish_their_own_part(page):
    client, session, crm = page
    create(client, assignee=["2"])
    session.query(User).filter_by(id=1).update({"machine_group_id": 1})
    session.query(User).filter_by(id=2).update({"machine_group_id": 1})
    session.commit()
    assert client.post("/support/1/pause", follow_redirects=False).status_code == 303
    for action in ("resume", "assign", "join"):
        assert client.post(f"/support/1/{action}", follow_redirects=False).status_code == 403, action
    html = client.get("/support/1").text
    assert 'name="hours"' in html and "/assign" not in html
    client.post("/support/1/hours", data={**form_fields(html), "outcome": "x", "project": "P009", "then": "send"})
    assert [p["user_id"] for p in crm.booked] == [101]
    assert "/resume" not in client.get("/support/1").text
    # Only asked, never joined: there is nothing of theirs to finish.
    login_as(client, "saikat")
    assert 'name="hours"' not in client.get("/support/1").text
    assert client.post("/support/1/pause", follow_redirects=False).status_code == 403


def test_the_days_total_holds_no_database_connection_while_the_crm_answers(page, monkeypatch):
    client, session, crm = page
    held = []
    monkeypatch.setattr(crm, "day_hours", lambda user_id, day: held.append(session.in_transaction()) or 1)
    assert client.get("/support/day-total?day=2026-12-22").json() == {"hours": 1}
    assert held == [False]


def alerts(client, path="/requests"):
    """What the desktop alert on this page would compare with the last visit."""
    found = re.search(r"var waiting = (.*);", client.get(path).text)
    return json.loads(found.group(1)) if found else None


def test_the_deploy_team_is_alerted_on_every_page_about_what_waits_for_them(page):
    client, _, _ = page
    ask(client, problem="</script><script>alert(1)</script>")
    assert alerts(client) is None
    create(client)
    login_as(client, "rabbi")
    create(client, assignee=["2"])
    request = {"id": 1, "assigned": False, "problem": "</script><script>alert(1)</script>", "from": "Outsider"}
    assert {job["id"] for job in alerts(client)} == {1, 2}
    assert request in alerts(client, "/dashboard") and "<script>alert(1)" not in client.get("/requests").text
    login_as(client, "saikat")
    assert {"id": 3, "assigned": True, "problem": "Orders page returns 500", "from": "Rabbi"} in alerts(client, "/support")
    client.post("/support/1/take")
    client.post("/support/3/join")
    assert [job["id"] for job in alerts(client)] == [2]


def test_the_support_page_offers_desktop_notifications_to_the_team_only(page):
    client, _, _ = page
    assert 'id="enable-notifications-button"' in client.get("/support").text
    login_as(client, "outsider")
    assert 'id="enable-notifications-button"' not in client.get("/support").text
    assert 'id="enable-notifications-button"' in client.get("/requests").text
