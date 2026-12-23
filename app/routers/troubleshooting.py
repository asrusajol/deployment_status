"""Web UI for Support (called Troubleshooting in the code): requests, timers, sharing a job with a teammate, and sending the
checked hours to the CRM. Rules live in app/services/troubleshooting.py; see
docs/superpowers/specs/2026-12-23-troubleshooting-time-design.md.
"""

import logging
from collections.abc import Callable
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload, selectinload

from app import toast
from app.auth import can_deploy, require_deploy_team_member, require_login
from app.config import Settings, get_settings
from app.database import get_db
from app.models.troubleshooting import ASSIGNED, DECLINED, FINISHED, JOINED, TroubleshootingJob, TroubleshootingMember
from app.models.user import User, UserRole
from app.routers.dashboard import get_crm_provider_factory
from app.services import troubleshooting as service
from app.services.crm_time_booking import booking_date
from app.services.troubleshooting import SendResult, TroubleshootingError
from app.static_version import STATIC_VERSION
from app.ws import manager

logger = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
templates.env.globals["static_version"] = STATIC_VERSION
templates.env.globals["take_toasts"] = toast.take

# shortcut: the list shows the newest 200 jobs, add paging when a team gets near that.
LIST_LIMIT = 200


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60} h {minutes % 60:02d} min"


templates.env.filters["duration"] = _duration


def _job_or_404(db: Session, job_id: int, user: User) -> TroubleshootingJob:
    """The job, for the people on it, whoever opened it, and admins; a request also for the
    whole deploy team. Anyone else gets the same 404 as for a job that doesn't exist."""
    job = db.get(TroubleshootingJob, job_id)
    if job is None or not (
        user.role == UserRole.admin or job.created_by == user.id or job.member_for(user.id)
        or (job.is_request and can_deploy(user, get_settings()))
    ):
        raise HTTPException(status_code=404, detail="Support job not found")
    return job


def require_worker(
    job_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
) -> User:
    """The deploy team, and anyone who left it with a part of this job open: they can still
    stop, check and send their own time, which nobody else can."""
    if not can_deploy(current_user, settings) and not (
        db.query(TroubleshootingMember.id)
        .filter_by(job_id=job_id, user_id=current_user.id)
        .filter(TroubleshootingMember.status.in_((JOINED, FINISHED)))
        .first()
    ):
        raise HTTPException(status_code=403, detail="Only a member of the deploy team (or an admin) can do this")
    return current_user


def _back(request: Request, message: str | None = None) -> RedirectResponse:
    if message:
        toast.toast(request, message)
    return RedirectResponse(url="/support", status_code=303)


def _paused_note(paused: list[int]) -> str:
    return f" — paused {', '.join(f'#{job_id}' for job_id in paused)}" if paused else ""


def _parse_assignees(raw: list[str], assignable: list[User]) -> list[int]:
    allowed = {str(user.id) for user in assignable}
    if not set(raw) <= allowed:
        raise TroubleshootingError("Only people on the deploy team, or admins, can be assigned.")
    return [int(user_id) for user_id in raw]


@router.get("/support")
def troubleshooting_page(
    request: Request, db: Session = Depends(get_db),
    current_user: User = Depends(require_login), settings: Settings = Depends(get_settings),
):
    can_work = can_deploy(current_user, settings)
    query = db.query(TroubleshootingJob).options(
        joinedload(TroubleshootingJob.creator),
        selectinload(TroubleshootingJob.members).joinedload(TroubleshootingMember.user),
        selectinload(TroubleshootingJob.members).joinedload(TroubleshootingMember.assigner),
        selectinload(TroubleshootingJob.members).selectinload(TroubleshootingMember.sessions),
        selectinload(TroubleshootingJob.members).selectinload(TroubleshootingMember.days),
    )
    if current_user.role != UserRole.admin:
        query = query.filter(or_(
            TroubleshootingJob.created_by == current_user.id,
            TroubleshootingJob.members.any(TroubleshootingMember.user_id == current_user.id),
            *([TroubleshootingJob.waiting_for_team] if can_work else []),
        ))
    jobs = query.order_by(TroubleshootingJob.id.desc()).limit(LIST_LIMIT).all()
    now = _now()
    rows = []
    for job in jobs:
        me = job.member_for(current_user.id)
        seconds = sum(service.counted_seconds(me, settings.crm_time_booking_timezone, now).values()) if me else 0
        rows.append({"job": job, "me": me, "seconds": int(seconds)})
    # Open jobs first, newest first within each.
    rows.sort(key=lambda row: row["job"].is_closed)
    return templates.TemplateResponse(request, "troubleshooting.html", {
        "current_user": current_user, "rows": rows, "booking_on": bool(settings.task_api_time_booking_path),
        "can_work": can_work,
        "waiting": [row for row in rows if row["me"] and row["me"].status == ASSIGNED],
        "requested": [row for row in rows if can_work and row["job"].waiting_for_team],
    })


@router.get("/support/new")
def new_job_form(
    request: Request, db: Session = Depends(get_db),
    current_user: User = Depends(require_login), settings: Settings = Depends(get_settings),
):
    return _new_form(request, db, current_user, settings)


@router.get("/support/lookup")
def look_up_reference(
    reference: str = "", db: Session = Depends(get_db), current_user: User = Depends(require_deploy_team_member),
    crm_provider_factory: Callable = Depends(get_crm_provider_factory),
) -> dict:
    """What the New form shows while a T or PR number is typed. Nothing is saved: opening
    the job looks it up again."""
    try:
        ref = service.look_up(db, reference, crm_provider_factory, _now())
    except TroubleshootingError as exc:
        return {"error": str(exc)}
    finally:
        db.rollback()
    if not ref.looked_up:
        return {"error": "Couldn't reach the CRM. You can still open it: describe the problem yourself."}
    return {
        "reference": ", ".join(filter(None, (ref.task_custom_id, ref.order_custom_id))),
        "title": ref.title, "description": ref.description, "project": ref.project_custom_id,
    }


@router.get("/support/day-total")
def day_total(
    day: str = "", db: Session = Depends(get_db), current_user: User = Depends(require_deploy_team_member),
    crm_provider_factory: Callable = Depends(get_crm_provider_factory),
) -> dict:
    """What the CRM already has for you on one day: deployments, support, and time entered
    there by hand. The hours page asks after it opened, so a slow CRM never holds it up."""
    user_id, crm_user_id = current_user.id, current_user.crm_user_id
    db.rollback()  # a slow CRM must not keep a database connection from other pages
    try:
        wanted = date.fromisoformat(day).isoformat()
        if crm_user_id is None:
            raise ValueError("no CRM user id")
        return {"hours": crm_provider_factory().day_hours(crm_user_id, wanted)}
    except Exception:
        logger.warning("CRM day total failed for user %s on %r", user_id, day[:20], exc_info=True)
        return {"error": "Day's total unknown: couldn't read it from the CRM"}


def _new_form(request, db, current_user, settings, *, error=None, submitted=None):
    return templates.TemplateResponse(request, "troubleshooting_form.html", {
        "current_user": current_user, "error": error, "submitted": submitted or service.EMPTY_FORM,
        "ts": service.new_form_context(db, current_user, settings) if can_deploy(current_user, settings) else None,
    }, status_code=400 if error else 200)


@router.post("/support")
def create_job(
    request: Request, db: Session = Depends(get_db),
    current_user: User = Depends(require_login), settings: Settings = Depends(get_settings),
    crm_provider_factory: Callable = Depends(get_crm_provider_factory),
    problem: str = Form(""), reference: str = Form(""), project: str = Form(""), start: str = Form(""),
    assignee: list[str] = Form([]), note: str = Form(""),
):
    is_request = not can_deploy(current_user, settings)
    if is_request:
        # Not on their form: who works on it, when, and what it's booked on is the team's call.
        project, start, assignee, note = "", "", [], ""
    before = _running_job_id(db, current_user)
    try:
        assignees = _parse_assignees(assignee, service.assignable_users(db, settings))
        job = service.create_job(
            db, problem=problem, reference=reference, project=project, start=bool(start), assignees=assignees,
            note=note, created_by=current_user.id, now=_now(), provider_factory=crm_provider_factory, settings=settings,
            is_request=is_request,
        )
    except TroubleshootingError as exc:
        db.rollback()
        return _new_form(request, db, current_user, settings, error=str(exc), submitted={
            "problem": problem, "reference": reference, "project": project, "start": bool(start),
            "assignee": assignee, "note": note,
        })
    if is_request:
        manager.notify()
        return _back(request, f"Support request #{job.id} sent to the DevOps team")
    message = f"Support #{job.id} " + ("started" if start else "assigned")
    if start and before:
        message += _paused_note([before])
    if job.project_custom_id is None:
        message += " — the CRM couldn't be asked for the project, so choose it at Finish"
    if assignees:
        manager.notify()
    return _back(request, message)


def _running_job_id(db: Session, user: User) -> int | None:
    member = (
        db.query(TroubleshootingMember)
        .filter(TroubleshootingMember.user_id == user.id, TroubleshootingMember.sessions.any(ended_at=None))
        .first()
    )
    return member.job_id if member else None


def _job_page(request, db, job, current_user, settings, *, error=None, submitted=None):
    """The job, its people, and — for someone on it — their hours to check. `as_of` is when
    these hours were counted; Finish stops the timer then, so what was checked is booked."""
    can_work = can_deploy(current_user, settings)
    me = job.member_for(current_user.id)
    if me and not can_work and me.status not in (JOINED, FINISHED):
        me = None
    as_of = submitted["as_of"] if submitted else _now()
    days = []
    if me and me.status in (JOINED, FINISHED):
        counted = service.counted_seconds(me, settings.crm_time_booking_timezone, as_of)
        deployed = service.deployment_seconds(db, me, settings.crm_time_booking_timezone, as_of)
        saved = {row.day: row for row in me.days}
        typed = submitted["hours"] if submitted else {}
        for day in sorted({*counted, *saved, *typed}):
            row = saved.get(day)
            hours = service.suggested_hours(counted.get(day, 0), deployed.get(day, 0))
            if row is not None:
                hours = float(row.hours)
            locked = row is not None and row.status == "booked"
            days.append({
                "day": day, "counted": counted.get(day), "deployed": deployed.get(day, 0), "row": row, "locked": locked,
                "hours": typed[day] if day in typed and not locked else f"{hours:g}",
            })
    return templates.TemplateResponse(request, "troubleshooting_job.html", {
        "current_user": current_user, "job": job, "me": me, "can_work": can_work, "days": days, "as_of": as_of, "error": error,
        "outcome": submitted["outcome"] if submitted else (me.outcome if me else None) or "",
        "project": submitted["project"] if submitted else (me.project_custom_id if me else None) or job.project_custom_id or "",
        "max_hours": settings.crm_time_booking_max_hours, "today": booking_date(as_of, settings.crm_time_booking_timezone), "projects": service.project_suggestions(db),
        "booking_on": bool(settings.task_api_time_booking_path),
        "open_deployments": service.open_deployments(db, current_user.id) if me and me.status == JOINED else [],
        "people": [
            user for user in service.assignable_users(db, settings)
            if job.member_for(user.id) is None or job.member_for(user.id).status == DECLINED
        ],
        "worked": {
            m.id: sum(service.counted_seconds(m, settings.crm_time_booking_timezone, as_of).values()) for m in job.members
        },
    }, status_code=400 if error else 200)


@router.get("/support/{job_id}")
def job_page(
    request: Request, job_id: int, db: Session = Depends(get_db),
    current_user: User = Depends(require_login), settings: Settings = Depends(get_settings),
):
    return _job_page(request, db, _job_or_404(db, job_id, current_user), current_user, settings)


def _my_part(job: TroubleshootingJob, user: User) -> TroubleshootingMember:
    member = job.member_for(user.id)
    if member is None:
        raise TroubleshootingError("Join this job first.")
    return member


@router.post("/support/{job_id}/join")
def join_job(
    request: Request, job_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_deploy_team_member),
):
    job = _job_or_404(db, job_id, current_user)
    paused = service.join(db, job, current_user.id, _now())
    manager.notify()
    return _back(request, f"You're on support #{job_id}{_paused_note(paused)}")


@router.post("/support/{job_id}/take")
def take_request(
    request: Request, job_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_deploy_team_member),
):
    # The list may be a moment old: say what happened instead of a bare 404.
    if db.get(TroubleshootingJob, job_id) is None:
        return _back(request, f"Support #{job_id} was withdrawn")
    job = _job_or_404(db, job_id, current_user)
    try:
        paused = service.join(db, job, current_user.id, _now(), take=True)
    except TroubleshootingError as exc:
        return _back(request, str(exc))
    manager.notify()
    return _back(request, f"You're on support #{job_id}{_paused_note(paused)}")


@router.post("/support/{job_id}/decline")
def decline_job(
    request: Request, job_id: int, db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member), reason: str = Form(""),
):
    job = _job_or_404(db, job_id, current_user)
    try:
        service.decline(db, _my_part(job, current_user), reason)
    except TroubleshootingError as exc:
        return _back(request, str(exc))
    manager.notify()
    return _back(request, f"Support #{job_id} declined")


@router.post("/support/{job_id}/pause")
def pause_job(
    request: Request, job_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_worker),
):
    job = _job_or_404(db, job_id, current_user)
    try:
        service.pause(db, _my_part(job, current_user), _now())
    except TroubleshootingError as exc:
        return _back(request, str(exc))
    return _back(request, f"Support #{job_id} paused")


@router.post("/support/{job_id}/resume")
def resume_job(
    request: Request, job_id: int, db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member), settings: Settings = Depends(get_settings),
):
    job = _job_or_404(db, job_id, current_user)
    try:
        paused = service.start_timer(db, _my_part(job, current_user), _now(), settings)
    except TroubleshootingError as exc:
        return _back(request, str(exc))
    return _back(request, f"Support #{job_id} running{_paused_note(paused)}")


@router.post("/support/{job_id}/assign")
def assign_people(
    request: Request, job_id: int, db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member), settings: Settings = Depends(get_settings),
    assignee: list[str] = Form([]), note: str = Form(""), timer: str = Form("keep"),
):
    job = _job_or_404(db, job_id, current_user)
    try:
        if not assignee:
            raise TroubleshootingError("Choose who to assign.")
        added = service.assign(
            db, job, _parse_assignees(assignee, service.assignable_users(db, settings)), assigned_by=current_user.id, note=note
        )
    except TroubleshootingError as exc:
        return _job_page(request, db, job, current_user, settings, error=str(exc))
    manager.notify()
    if not added:
        return _back(request, "They are already on this job")
    message = f"Support #{job_id} assigned to {', '.join(job.member_for(user_id).user.name for user_id in added)}"
    me = job.member_for(current_user.id)
    if timer == "pause" and me and me.running:
        service.pause(db, me, _now())
        message += " — your timer is paused"
    return _back(request, message)


@router.post("/support/{job_id}/unassign/{user_id}")
def unassign_person(
    request: Request, job_id: int, user_id: int, db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member),
):
    service.unassign(db, _job_or_404(db, job_id, current_user), user_id)
    manager.notify()
    return _back(request, f"Assignment on support #{job_id} taken back")


def _sent_message(job_id: int, result: SendResult, booking_on: bool) -> str:
    if not booking_on:
        return f"Support #{job_id}: hours saved — time booking is switched off"
    if result.failed:
        return f"Support #{job_id}: {result.failed} day(s) not sent, open it to see why"
    return f"Support #{job_id}: " + (f"{result.booked} day(s) sent to the CRM" if result.booked else "nothing to send")


@router.post("/support/{job_id}/hours")
def save_hours(
    request: Request, job_id: int, db: Session = Depends(get_db),
    current_user: User = Depends(require_worker), settings: Settings = Depends(get_settings),
    crm_provider_factory: Callable = Depends(get_crm_provider_factory),
    as_of: str = Form(""), day: list[str] = Form([]), hours: list[str] = Form([]), outcome: str = Form(""),
    project: str = Form(""), confirm_long: str = Form(""), checked_crm: str = Form(""), then: str = Form("save"),
):
    job = _job_or_404(db, job_id, current_user)
    now = _now()
    typed: dict[date, str] = {}
    counted_at = now
    try:
        me = _my_part(job, current_user)
        try:
            # Never later than now: the timer can't be stopped in the future.
            counted_at = min(datetime.fromisoformat(as_of), now)
            # An added row left empty is nothing; hours without a date is a mistake.
            for raw_day, raw_hours in zip(day, hours, strict=True):
                if raw_day or raw_hours.strip():
                    parsed = date.fromisoformat(raw_day)
                    if parsed in typed:
                        raise TroubleshootingError(f"{parsed} is there twice. Put its hours in one row.")
                    typed[parsed] = raw_hours
        except (ValueError, TypeError):
            raise TroubleshootingError("Check the dates: every row needs a date and its hours.") from None
        service.save_hours(
            db, me, hours=typed, outcome=outcome, project=project, as_of=counted_at,
            confirm_long=bool(confirm_long), settings=settings,
        )
    except TroubleshootingError as exc:
        return _job_page(request, db, job, current_user, settings, error=str(exc), submitted={
            "as_of": counted_at, "hours": typed, "outcome": outcome, "project": project,
        })
    if job.is_request:
        manager.notify()  # the requester's list shows that it's done
    if then != "send":
        return _back(request, f"Support #{job_id} finished — hours saved, not sent yet")
    result = service.send_hours(
        db, me, provider_factory=crm_provider_factory, settings=settings, checked_crm=bool(checked_crm)
    )
    return _back(request, _sent_message(job_id, result, bool(settings.task_api_time_booking_path)))


@router.post("/support/{job_id}/send")
def send_saved_hours(
    request: Request, job_id: int, db: Session = Depends(get_db),
    current_user: User = Depends(require_worker), settings: Settings = Depends(get_settings),
    crm_provider_factory: Callable = Depends(get_crm_provider_factory),
):
    job = _job_or_404(db, job_id, current_user)
    try:
        me = _my_part(job, current_user)
    except TroubleshootingError as exc:
        return _back(request, str(exc))
    result = service.send_hours(db, me, provider_factory=crm_provider_factory, settings=settings)
    return _back(request, _sent_message(job_id, result, bool(settings.task_api_time_booking_path)))


@router.post("/support/{job_id}/delete")
def delete_job(
    request: Request, job_id: int, db: Session = Depends(get_db), current_user: User = Depends(require_login),
):
    job = _job_or_404(db, job_id, current_user)
    if current_user.role != UserRole.admin and job.created_by != current_user.id:
        return _back(request, "Only the person who opened this job, or an admin, can delete it")
    try:
        service.delete_job(db, job, by_user_id=current_user.id)
    except TroubleshootingError as exc:
        return _back(request, str(exc))
    manager.notify()
    return _back(request, f"Support #{job_id} deleted")
