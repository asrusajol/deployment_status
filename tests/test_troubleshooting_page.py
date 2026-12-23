"""The Troubleshooting page (docs/superpowers/specs/2026-12-23-troubleshooting-time-design.md)."""

import re
from datetime import datetime, timedelta, timezone

import pytest

from app.config import Settings, get_settings
from app.main import app
from app.models.troubleshooting import TroubleshootingJob, TroubleshootingMember, TroubleshootingSession
from app.models.user import UserRole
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
    return client.post("/troubleshooting", data={"problem": "Orders page returns 500", "start": "1", **data}, follow_redirects=False)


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


def test_only_the_deploy_team_and_admins_get_in(page):
    client, _, _ = page
    assert 'href="/troubleshooting"' in client.get("/dashboard").text
    login_as(client, "outsider")
    assert 'href="/troubleshooting"' not in client.get("/dashboard").text
    assert client.get("/troubleshooting").status_code == 403
    assert create(client).status_code == 403
    login_as(client, "boss")
    assert client.get("/troubleshooting").status_code == 200


def test_open_check_and_send(page):
    client, session, crm = page
    assert create(client, reference="T3139").status_code == 303
    ago(session, 40)
    listing = client.get("/troubleshooting").text
    assert "T3139" in listing and "Running" in listing

    detail = client.get("/troubleshooting/1").text
    fields = form_fields(detail)
    assert sum(float(h) for h in fields["hours"]) in (0.75, 1.0)  # 1.0 only when the 40 min span midnight
    assert 'value="P106"' in detail
    # A field called "action" shadows form.action, which the pop-up posts to
    # (_form_dialog.html): Send then answered "Not Found" and booked nothing.
    assert 'name="action"' not in detail

    response = client.post("/troubleshooting/1/hours", data={**fields, "outcome": "Disk full", "project": "P106", "then": "send"}, follow_redirects=False)
    assert response.status_code == 303
    assert len(crm.booked) == len(fields["day"]) and crm.booked[0]["project_id"] == 106
    assert "Sent to CRM" in client.get("/troubleshooting").text


def test_save_now_and_send_later_is_sent_once(page):
    client, session, crm = page
    create(client)
    fields = form_fields(client.get("/troubleshooting/1").text)
    client.post("/troubleshooting/1/hours", data={**fields, "outcome": "x", "project": "P009", "then": "save"})
    assert crm.booked == [] and "Not sent" in client.get("/troubleshooting").text
    client.post("/troubleshooting/1/send")
    client.post("/troubleshooting/1/send")
    assert len(crm.booked) == 1


def test_a_refused_form_comes_back_with_what_was_typed(page):
    client, _, crm = page
    create(client)
    fields = form_fields(client.get("/troubleshooting/1").text)
    response = client.post(
        "/troubleshooting/1/hours",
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
    listing = client.get("/troubleshooting").text
    assert "Assigned to you" in listing and "logs checked, please finish" in listing and "Rabbi" in listing

    client.post("/troubleshooting/1/join")
    assert 'class="nav-badge"' not in client.get("/dashboard").text
    fields = form_fields(client.get("/troubleshooting/1").text)
    client.post("/troubleshooting/1/hours", data={**fields, "outcome": "done", "project": "P009", "then": "send"})
    assert [p["user_id"] for p in crm.booked] == [102]
    session.expire_all()
    job = session.get(TroubleshootingJob, 1)
    assert job.member_for(1).running is not None and not job.is_closed


def test_decline_and_take_back_an_assignment(page):
    client, session, _ = page
    create(client, assignee=["2", "3"])
    client.post("/troubleshooting/1/unassign/3")
    login_as(client, "saikat")
    client.post("/troubleshooting/1/decline", data={"reason": "on leave"})
    login_as(client, "rabbi")
    assert "on leave" in client.get("/troubleshooting/1").text
    assert [m.user_id for m in session.query(TroubleshootingMember).order_by(TroubleshootingMember.user_id)] == [1, 2]


def test_strangers_dont_see_or_touch_a_job(page):
    client, session, _ = page
    create(client, problem="Secret client problem")
    login_as(client, "third")
    assert "Secret client problem" not in client.get("/troubleshooting").text
    assert client.get("/troubleshooting/1").status_code == 404
    for action in ("join", "pause", "resume", "send", "delete", "assign", "decline", "hours", "unassign/1"):
        assert client.post(f"/troubleshooting/1/{action}", follow_redirects=False).status_code == 404, action
    login_as(client, "boss")
    assert "Secret client problem" in client.get("/troubleshooting").text


def test_a_member_cannot_delete_someone_elses_job(page):
    client, session, _ = page
    create(client, assignee=["2"])
    login_as(client, "saikat")
    client.post("/troubleshooting/1/delete")
    assert session.query(TroubleshootingJob).count() == 1
    login_as(client, "rabbi")
    client.post("/troubleshooting/1/delete")
    assert session.query(TroubleshootingJob).count() == 0


def test_only_people_who_can_take_it_can_be_assigned(page):
    client, session, _ = page
    html = client.get("/troubleshooting/new").text
    assert "Saikat" in html and "Boss" in html and "Outsider" not in html and "Nologin" not in html
    assert create(client, assignee=["5"]).status_code == 400
    assert session.query(TroubleshootingJob).count() == 0


def test_a_second_click_shows_the_list_not_an_error_page(page):
    client, _, _ = page
    create(client)
    for action in ("pause", "pause", "resume", "resume", "join"):
        assert client.post(f"/troubleshooting/1/{action}", follow_redirects=False).status_code == 303


def test_new_request_has_a_troubleshooting_tab_for_the_team_only(page):
    client, _, _ = page
    html = client.get("/requests/new").text
    panel = html.split('id="tab-troubleshooting"')[1].split("</section>")[0]
    assert 'data-tab="troubleshooting"' in html
    assert 'action="/troubleshooting"' in panel and 'name="reference"' in panel and "Saikat" in panel
    login_as(client, "outsider")
    assert "tab-troubleshooting" not in client.get("/requests/new").text


def test_a_future_day_is_refused_and_the_picker_stops_at_today(page):
    client, session, crm = page
    create(client)
    html = client.get("/troubleshooting/1").text
    fields = form_fields(html)
    today = fields["day"][-1]
    assert f'type="date" name="day" max="{today}"' in html
    tomorrow = (datetime.fromisoformat(today) + timedelta(days=1)).date().isoformat()
    response = client.post("/troubleshooting/1/hours", data={
        "as_of": fields["as_of"], "day": [*fields["day"], tomorrow], "hours": [*fields["hours"], "1"],
        "outcome": "x", "project": "P009", "then": "send",
    })
    assert response.status_code == 400 and "future" in response.text and crm.booked == []


def test_typing_a_number_loads_its_title_and_description(page):
    client, _, _ = page
    look = lambda ref: client.get("/troubleshooting/lookup", params={"reference": ref})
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
    html = client.get("/troubleshooting/1").text
    assert "Fix &lt;b&gt;orders&lt;/b&gt;" in html and "Line 1\n- item" in html
