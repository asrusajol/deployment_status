"""Support jobs (called Troubleshooting in the code): timers, sharing a job, and booking the checked hours in the CRM
(docs/superpowers/specs/2026-12-23-troubleshooting-time-design.md)."""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import Settings
from app.models.crm_order import CrmOrder
from app.models.crm_time_booking import OVER_LIMIT, CrmTimeBooking
from app.models.deployment_execution import DeploymentExecution
from app.models.deployment_request import DeploymentRequest, RequestStatus
from app.models.troubleshooting import (
    ASSIGNED,
    BOOKED,
    DECLINED,
    FAILED,
    FINISHED,
    JOINED,
    PENDING,
    UNSURE,
    TroubleshootingDay,
    TroubleshootingJob,
    TroubleshootingMember,
    TroubleshootingSession,
)
from app.models.user import User, UserRole
from app.services.crm_time_booking import _as_utc, booking_date, missing_crm_ids, quarter_hours, time_payload
from app.services.sync import resolve_order_projects
from app.services.task_source import TaskSourceProvider

logger = logging.getLogger(__name__)
ProviderFactory = Callable[[], TaskSourceProvider]


class TroubleshootingError(Exception):
    """Refused, with a message for the person who tried it."""


class JobGone(Exception):
    """Withdrawn, deleted or taken back by someone else just before this click (app/main.py
    sends the person back to the list with this message)."""

    def __init__(self, job_id: int):
        super().__init__(f"Support #{job_id} was withdrawn, or you're no longer on it")


def _text(raw: str) -> str:
    """Free text as it is stored: Postgres can't hold a NUL character."""
    return raw.replace("\x00", "").strip()


# --- counting time ----------------------------------------------------------------------


def _spans(member: TroubleshootingMember, now: datetime) -> list[tuple[datetime, datetime]]:
    return [(_as_utc(session.started_at), _as_utc(session.ended_at or now)) for session in member.sessions]


def _per_day(spans: list[tuple[datetime, datetime]], tz_name: str) -> dict[date, float]:
    tz = ZoneInfo(tz_name)
    totals: dict[date, float] = {}
    for start, end in spans:
        while start < end:
            day = start.astimezone(tz).date()
            midnight = datetime.combine(day + timedelta(days=1), time(), tz).astimezone(timezone.utc)
            until = min(end, midnight)
            totals[day] = totals.get(day, 0) + (until - start).total_seconds()
            start = until
    return totals


def counted_seconds(member: TroubleshootingMember, tz_name: str, now: datetime) -> dict[date, float]:
    """Running time per local day; a stretch over midnight counts for both days."""
    return _per_day(_spans(member, now), tz_name)


def deployment_seconds(db: Session, member: TroubleshootingMember, tz_name: str, now: datetime) -> dict[date, float]:
    """The part of counted_seconds() in which this person was also deploying. Each deployment
    books its own Start → Deployed time for whoever clicked Deployed, so it isn't support time."""
    booked = db.query(CrmTimeBooking.request_id).filter(
        CrmTimeBooking.booked_for_user_id == member.user_id, CrmTimeBooking.status != OVER_LIMIT
    )
    deployments = (
        db.query(DeploymentExecution.started_at, DeploymentExecution.completed_at)
        .filter(
            DeploymentExecution.request_id.in_(booked),
            DeploymentExecution.started_at.isnot(None), DeploymentExecution.completed_at.isnot(None),
        )
        .order_by(DeploymentExecution.started_at)
    )
    merged: list[list[datetime]] = []  # two deployments at once took the time only once
    for start, end in deployments:
        start, end = _as_utc(start), _as_utc(end)
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    both = [(max(a, c), min(b, d)) for a, b in _spans(member, now) for c, d in merged]
    return _per_day(both, tz_name)


def open_deployments(db: Session, user_id: int) -> list[int]:
    """Requests this person started and nobody marked Deployed yet. Not subtracted: one left
    open by mistake would swallow the whole support time."""
    return [request_id for (request_id,) in (
        db.query(DeploymentExecution.request_id)
        .join(DeploymentRequest, DeploymentRequest.id == DeploymentExecution.request_id)
        .filter(DeploymentExecution.executed_by == user_id, DeploymentRequest.status == RequestStatus.in_progress)
        .order_by(DeploymentExecution.request_id)
    )]


def suggested_hours(counted: float, deployed: float) -> float:
    rest = counted - deployed
    return quarter_hours(rest) if rest > 0 else 0


def _lock_member(db: Session, member: TroubleshootingMember) -> None:
    """Two clicks (or two tabs) on the same person's part take turns, and the second sees
    what the first did."""
    job_id = member.job_id
    if db.query(TroubleshootingMember).filter_by(id=member.id).with_for_update().populate_existing().one_or_none() is None:
        raise JobGone(job_id)
    _wait_for_send(db, [member.id])
    db.expire(member, ["sessions", "days"])


def _wait_for_send(db: Session, member_ids: list[int]) -> None:
    """send_hours() holds a day's row while the CRM answers. Hours changed or deleted before
    the answer would be in the CRM but not here, and could be booked twice."""
    db.query(TroubleshootingDay.id).filter(TroubleshootingDay.member_id.in_(member_ids)).order_by(
        TroubleshootingDay.id
    ).with_for_update().all()


def _start(db: Session, member: TroubleshootingMember, now: datetime) -> list[int]:
    """Start the member's timer and pause this person's others. Returns the paused job ids."""
    # Locking the person, not the job: starting two different jobs at once must not leave
    # both running, or the same hour would be booked twice.
    db.query(User.id).filter_by(id=member.user_id).with_for_update().one()
    running = (
        db.query(TroubleshootingSession)
        .join(TroubleshootingMember)
        .filter(TroubleshootingMember.user_id == member.user_id, TroubleshootingSession.ended_at.is_(None))
        .populate_existing()
        .all()
    )
    paused = []
    already_running = False
    for session in running:
        if session.member_id == member.id:
            already_running = True
        else:
            session.ended_at = now
            paused.append(session.member.job_id)
    if not already_running:
        member.sessions.append(TroubleshootingSession(started_at=now))
    return paused


def start_timer(db: Session, member: TroubleshootingMember, now: datetime, settings: Settings) -> list[int]:
    """Resume. A finished part can be reopened until something was sent: its counted days
    are then counted afresh, while days added by hand are kept."""
    _lock_member(db, member)
    if member.booked_days:
        db.rollback()
        raise TroubleshootingError("Time for this job was already sent to the CRM. Open a new one to continue.")
    if member.unsure_days:
        db.rollback()
        raise TroubleshootingError("Time for this job may already be in the CRM. Open a new one to continue.")
    if member.status not in (JOINED, FINISHED):
        db.rollback()
        raise TroubleshootingError("Join this job first.")
    if member.status == FINISHED:
        for session in member.sessions:
            session.ended_at = session.ended_at or now
        counted = counted_seconds(member, settings.crm_time_booking_timezone, now)
        for row in list(member.days):
            if row.day in counted:
                member.days.remove(row)
        member.status = JOINED
    paused = _start(db, member, now)
    db.commit()
    return paused


def pause(db: Session, member: TroubleshootingMember, now: datetime) -> None:
    _lock_member(db, member)
    if member.running:
        member.running.ended_at = now
    db.commit()


# --- opening a job ------------------------------------------------------------------------


@dataclass
class Reference:
    task_custom_id: str | None = None
    order_custom_id: str | None = None
    project_custom_id: str | None = None
    title: str | None = None
    description: str | None = None
    looked_up: bool = True  # False: the CRM couldn't be asked, so "no project" isn't known


def clean_project(raw: str | None) -> str | None:
    """A project number such as "P009". Checked strictly: it goes into a CRM filter."""
    project = (raw or "").strip().upper()
    if project and not re.fullmatch(r"P\d{1,10}", project):
        raise TroubleshootingError(f'"{project}" is not a project number. It looks like P009.')
    return project or None


def look_up(db: Session, raw: str, provider_factory: ProviderFactory, now: datetime) -> Reference:
    """What a T or PR number stands for. Raises when it is malformed or doesn't exist."""
    value = raw.strip().upper()
    if not value:
        return Reference()
    if re.fullmatch(r"T\d{1,10}", value):
        db.rollback()  # a slow CRM must not keep a database connection from other pages
        try:
            task = provider_factory().find_task(value, with_text=True)
        except Exception:
            # The problem won't wait for the CRM: start now, choose the project at Finish.
            logger.warning("CRM task lookup failed for %s", value, exc_info=True)
            return Reference(task_custom_id=value, looked_up=False)
        if task is None:
            raise TroubleshootingError(f"The CRM has no task {value}.")
        return Reference(
            task_custom_id=task.custom_id, project_custom_id=task.project_custom_id,
            title=task.title, description=task.description,
        )
    if re.fullmatch(r"PR-\d{1,10}", value):
        # custom_id isn't unique across orders (see CrmOrder): prefer an open, then newer one.
        order = db.query(CrmOrder).filter_by(custom_id=value).order_by(CrmOrder.is_closed, CrmOrder.id.desc()).first()
        if order is None:
            raise TroubleshootingError(f"Order {value} isn't known here. Use its T number, or leave this empty.")
        looked_up = True
        if order.project_checked_at is None:
            try:
                resolve_order_projects(db, provider_factory(), [order], now)
            except Exception:
                logger.warning("CRM project lookup failed for %s", value, exc_info=True)
                looked_up = False
        task = None
        name, task_number, project = order.name, order.task_custom_id, order.project_custom_id
        if not db.dirty:
            db.rollback()  # as above; a project found just now stays, for create_job() to save
        if task_number and looked_up:
            try:
                task = provider_factory().find_task(task_number, with_text=True)
            except Exception:
                logger.warning("CRM task text lookup failed for %s", value, exc_info=True)
                looked_up = project is not None
        return Reference(
            # The task may have got its project after the order was last checked.
            task_custom_id=task_number, order_custom_id=value,
            project_custom_id=project or (task.project_custom_id if task else None), looked_up=looked_up,
            title=(task.title if task else None) or name, description=task.description if task else None,
        )
    raise TroubleshootingError(f'"{raw.strip()}" is not a task or order number. They look like T3139 or PR-03593.')


def create_job(
    db: Session, *, problem: str, reference: str, project: str, created_by: int, start: bool, now: datetime,
    provider_factory: ProviderFactory, settings: Settings, assignees: list[int] = (), note: str = "",
    is_request: bool = False,
) -> TroubleshootingJob:
    """`is_request`: asked for by someone outside the team, who neither works on it nor assigns."""
    problem = _text(problem)
    if len(problem) > 500:
        raise TroubleshootingError("Keep the problem under 500 characters.")
    assignees = [user_id for user_id in assignees if not (start and user_id == created_by)]
    if not (start or assignees or is_request):
        raise TroubleshootingError("Start the timer yourself, or assign someone.")
    chosen = clean_project(project)
    ref = look_up(db, reference, provider_factory, now)
    # Our CRM login may read tasks the requester can't, so don't hand them the task's title.
    if not is_request:
        problem = problem or (ref.title or "").strip()[:500]
    if not problem:
        raise TroubleshootingError("Describe the problem.")
    job = TroubleshootingJob(
        problem=problem, description=ref.description, created_by=created_by, created_at=now, is_request=is_request,
        task_custom_id=ref.task_custom_id,
        order_custom_id=ref.order_custom_id,
        project_custom_id=chosen or ref.project_custom_id
        or (settings.crm_time_booking_default_project if ref.looked_up else None),
    )
    db.add(job)
    db.flush()
    if start:
        member = TroubleshootingMember(user_id=created_by, status=JOINED)
        job.members.append(member)
        db.flush()
        _start(db, member, now)
    _assign(job, assignees, created_by, note)
    db.commit()
    return job


def assignable_users(db: Session, settings: Settings) -> list[User]:
    """People who can open this page and act on it: a login, and the deploy team or admin."""
    return (
        db.query(User)
        .filter(
            User.password_hash.isnot(None),
            or_(User.role == UserRole.admin, User.machine_group_id == settings.task_api_deployable_machine_group_id),
        )
        .order_by(User.name)
        .all()
    )


def project_suggestions(db: Session) -> list[tuple[str, str]]:
    """Suggestions for the project field: (number, whose orders use it). Any other number can
    be typed — the CRM is asked when the time is sent."""
    names: dict[str, set[str]] = {}
    for project, customer in db.query(CrmOrder.project_custom_id, CrmOrder.customer_name).distinct():
        if project:
            names.setdefault(project, set()).add(customer or "internal")
    return [(project, ", ".join(sorted(customers)[:3])) for project, customers in sorted(names.items())]


# What a blank New form starts with.
EMPTY_FORM = {"start": True, "assignee": []}


def new_form_context(db: Session, user: User, settings: Settings) -> dict:
    return {
        "people": [person for person in assignable_users(db, settings) if person.id != user.id],
        "projects": project_suggestions(db),
        "default_project": settings.crm_time_booking_default_project,
    }


# --- sharing it ----------------------------------------------------------------------------


def _assign(job: TroubleshootingJob, user_ids: list[int], assigned_by: int, note: str) -> list[int]:
    added = []
    for user_id in dict.fromkeys(user_ids):
        member = job.member_for(user_id)
        if member is None:
            member = TroubleshootingMember(user_id=user_id)
            job.members.append(member)
        elif member.status != DECLINED:
            continue
        member.status, member.decline_reason = ASSIGNED, None
        member.assigned_by, member.assign_note = assigned_by, _text(note) or None
        added.append(user_id)
    return added


def _lock_job(db: Session, job: TroubleshootingJob) -> None:
    job_id = job.id
    if db.query(TroubleshootingJob).filter_by(id=job_id).with_for_update().populate_existing().one_or_none() is None:
        raise JobGone(job_id)
    db.expire(job, ["members"])


def assign(db: Session, job: TroubleshootingJob, user_ids: list[int], *, assigned_by: int, note: str) -> list[int]:
    """Ask people to join. Anyone already asked or working is left alone. Returns who was added."""
    _lock_job(db, job)
    added = _assign(job, user_ids, assigned_by, note)
    db.commit()
    return added


def unassign(db: Session, job: TroubleshootingJob, user_id: int) -> None:
    """Take back a request nobody answered, which would otherwise keep the job open."""
    _lock_job(db, job)
    member = job.member_for(user_id)
    if member is not None and member.status == ASSIGNED:
        job.members.remove(member)
    db.commit()


def join(db: Session, job: TroubleshootingJob, user_id: int, now: datetime, *, take: bool = False) -> list[int]:
    """Start working on it. `take`: only if nobody has it, so two people don't both start."""
    _lock_job(db, job)
    others = [m.user.name for m in job.members if m.status != DECLINED and m.user_id != user_id]
    if take and others:
        db.rollback()
        raise TroubleshootingError(f"{', '.join(others)} already took this request.")
    member = job.member_for(user_id)
    if member is None:
        member = TroubleshootingMember(user_id=user_id)
        job.members.append(member)
    elif member.status not in (ASSIGNED, DECLINED):
        db.commit()
        return []
    member.status, member.decline_reason = JOINED, None
    db.flush()
    paused = _start(db, member, now)
    db.commit()
    return paused


def decline(db: Session, member: TroubleshootingMember, reason: str) -> None:
    reason = _text(reason)
    if not reason:
        raise TroubleshootingError("Say why you can't take it.")
    _lock_member(db, member)
    if member.status != ASSIGNED:
        db.rollback()
        raise TroubleshootingError("You already joined this job.")
    member.status, member.decline_reason = DECLINED, reason
    db.commit()


def delete_job(db: Session, job: TroubleshootingJob, *, by_user_id: int) -> None:
    _lock_job(db, job)
    _wait_for_send(db, [member.id for member in job.members])
    db.expire(job, ["members"])
    problem = None
    if any(member.booked_days for member in job.members):
        problem = "Time for this job was already sent to the CRM, so it can't be deleted."
    else:
        others = [m.user.name for m in job.members if m.user_id != by_user_id and (m.sessions or m.days)]
        if others:
            problem = f"{', '.join(others)} already recorded time on this job, so it can't be deleted."
    if problem:
        db.rollback()
        raise TroubleshootingError(problem)
    db.delete(job)
    db.commit()


# --- finish: check the hours, then send ------------------------------------------------------


def _clean_hours(day: date, raw: str) -> Decimal:
    try:
        hours = Decimal(str(raw).strip())
        # quantize: 1e-999999 % 0.25 rounds to 0, but the column can't store it.
        valid = 0 <= hours <= 24 and hours % Decimal("0.25") == 0 and hours == hours.quantize(Decimal("0.01"))
    except InvalidOperation:
        valid = False
    if not valid:
        raise TroubleshootingError(f"{day}: enter hours from 0 to 24 in steps of 0.25.")
    return hours


def save_hours(
    db: Session, member: TroubleshootingMember, *, hours: dict[date, str], outcome: str, project: str,
    as_of: datetime, confirm_long: bool, settings: Settings,
) -> None:
    """Finish this person's part with the hours they checked. The timer stops at `as_of`, when
    the page they checked was opened: what they saw is what gets booked."""
    outcome = _text(outcome)
    _lock_member(db, member)
    try:
        if member.status not in (JOINED, FINISHED):
            raise TroubleshootingError("Join this job first.")
        if not outcome:
            raise TroubleshootingError("Write a short note: what was it?")
        project_custom_id = clean_project(project)
        if project_custom_id is None:
            raise TroubleshootingError("Choose the project to book this on.")
        if member.running and _as_utc(as_of) < _as_utc(member.running.started_at):
            raise TroubleshootingError("The timer was started again after you opened this page. Check the hours again.")

        existing = {row.day: row for row in member.days}
        locked = {row.day for row in member.booked_days}
        checked = {day: _clean_hours(day, raw) for day, raw in hours.items() if day not in locked}
        today = date.fromisoformat(booking_date(as_of, settings.crm_time_booking_timezone))
        if any(day > today for day in checked):
            raise TroubleshootingError("You can't book time in the future.")
        # Today counts too: at 10:00 it can't hold 12 h yet.
        midnight = datetime.combine(today, time(), ZoneInfo(settings.crm_time_booking_timezone))
        possible = quarter_hours((_as_utc(as_of) - midnight).total_seconds())
        if checked.get(today, 0) > possible:
            raise TroubleshootingError(f"You can't book time in the future: today can be {possible:g} h at most so far.")
        missing = set(counted_seconds(member, settings.crm_time_booking_timezone, as_of)) - set(checked) - locked
        if missing:
            days = ", ".join(str(day) for day in sorted(missing))
            raise TroubleshootingError(f"Time was also counted on {days}. Check the hours again.")
        limit = settings.crm_time_booking_max_hours
        too_long = [str(day) for day, value in sorted(checked.items()) if value > limit]
        if too_long and not confirm_long:
            raise TroubleshootingError(f"More than {limit:g} h on {', '.join(too_long)}. Correct it, or tick the box to confirm.")
    except TroubleshootingError:
        db.rollback()
        raise

    if member.running:
        member.running.ended_at = as_of
    for day, value in checked.items():
        row = existing.get(day)
        if row is None:
            row = TroubleshootingDay(day=day, status=PENDING)
            member.days.append(row)
        row.hours = value
    member.status, member.outcome, member.project_custom_id = FINISHED, outcome, project_custom_id
    db.commit()


@dataclass
class SendResult:
    booked: int = 0
    failed: int = 0


def booking_comment(job: TroubleshootingJob) -> str:
    refs = f" ({', '.join(job.references)})" if job.references else ""
    return f"Support #{job.id}{refs}: {job.problem[:200]}"


def _failure(exc: Exception, sending: bool) -> str:
    # Only once the entry itself was on its way can the CRM have saved it without us knowing.
    # A 5xx can come from a gateway that stopped waiting for a CRM that went on to save it.
    if sending and (
        isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.RemoteProtocolError))
        or (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500)
    ):
        return UNSURE
    if isinstance(exc, httpx.HTTPStatusError):
        return f"The CRM refused it ({exc.response.status_code}): {exc.response.text[:200]}"
    if isinstance(exc, httpx.TransportError):
        return "Couldn't reach the CRM. Your hours are kept, so you can retry later."
    return str(exc)[:300]


def send_hours(
    db: Session, member: TroubleshootingMember, *, provider_factory: ProviderFactory, settings: Settings,
    checked_crm: bool = False,
) -> SendResult:
    """Book every checked day that isn't in the CRM yet, one entry per day. Never raises for a
    CRM problem: the day keeps its hours and the reason. `checked_crm`: the person looked, and
    the UNSURE days aren't there."""
    result = SendResult()
    if not settings.task_api_time_booking_path or member.status != FINISHED:
        return result
    provider = None
    project_id = task_id = None
    project = member.project_custom_id
    task_number = member.job.task_custom_id
    for day_id in [row.id for row in member.days]:
        # Locked and committed one by one: a double click waits here and then finds the day
        # booked, and a crash halfway can't forget the days that already went through.
        row = db.query(TroubleshootingDay).filter_by(id=day_id).with_for_update().populate_existing().one_or_none()
        if row is None:  # resumed or deleted since the last day
            db.rollback()
            break
        db.refresh(member, ["status"])
        if member.status != FINISHED:
            db.rollback()
            break
        if row.status == BOOKED or row.hours <= 0:
            db.commit()
            continue
        if row.error == UNSURE and not checked_crm:
            result.failed += 1
            db.commit()
            continue
        sending = False
        try:
            if problem := missing_crm_ids(member.user):
                raise RuntimeError(problem)
            if project_id is None:
                provider = provider_factory()
                task = provider.find_task(task_number) if task_number else None
                # Never link a task that belongs to another project than the time does.
                task_id = task.id if task and task.project_custom_id in (None, project) else None
                project_id = provider.project_id(project)
            payload = time_payload(
                member.user, hours=float(row.hours), day=row.day.isoformat(),
                comment=booking_comment(member.job), settings=settings,
            )
            sending = True
            provider.book_time({**payload, "project_id": project_id, "registerable_id": project_id, "task_id": task_id})
        except Exception as exc:
            logger.warning("CRM booking failed for troubleshooting day %s", day_id, exc_info=True)
            row.status, row.error = FAILED, _failure(exc, sending)
            result.failed += 1
        else:
            row.status, row.error = BOOKED, None
            row.project_custom_id, row.booked_at = project, datetime.now(timezone.utc)
            result.booked += 1
        db.commit()
    return result
