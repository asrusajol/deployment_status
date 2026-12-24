"""Book a completed deployment's time in the CRM's TimeVisu
(docs/superpowers/specs/2026-12-13-crm-time-booking-design.md)."""

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.orm import Session, joinedload

from app.config import Settings
from app.models.crm_order import CrmOrderPosition
from app.models.crm_time_booking import BOOKED, FAILED, OVER_LIMIT, CrmTimeBooking
from app.models.deployment_execution import DeploymentExecution
from app.models.deployment_request import DeploymentEnvironment, DeploymentRequest
from app.models.user import User
from app.services.sync import resolve_order_projects
from app.services.task_source import TaskSourceProvider


def _as_utc(value: datetime) -> datetime:
    # DateTime columns come back naive and hold UTC (see app/services/overview.py).
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def booking_hours(started_at: datetime, completed_at: datetime) -> float:
    """Start → Deployed, rounded up to the next quarter hour, never 0."""
    return quarter_hours((_as_utc(completed_at) - _as_utc(started_at)).total_seconds())


def quarter_hours(seconds: float) -> float:
    return max(1, math.ceil(seconds / 900)) / 4


def booking_date(completed_at: datetime, tz_name: str) -> str:
    # The container runs in UTC; a deployment finished at 02:00 local time belongs to that
    # local day, not the UTC one before it.
    return _as_utc(completed_at).astimezone(ZoneInfo(tz_name)).date().isoformat()


def booking_comment(request_id: int, order_custom_ids: list[str], environment: DeploymentEnvironment | None) -> str:
    parts = list(order_custom_ids)
    if environment is not None:
        parts.append(environment.value.title())
    details = f" ({', '.join(parts)})" if parts else ""
    return f"Deployment request #{request_id}{details} from DevOps"


# --- booking a completed request -------------------------------------------------------

LOOKUP_FAILED = "project could not be looked up"
# The PHP class the CRM books the time against (its registerable_type).
CRM_PROJECT_TYPE = "App\\Models\\TaskVisu\\Project"


def _reason(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"CRM returned {exc.response.status_code}: {exc.response.text[:200]}"
    return f"{type(exc).__name__}: {exc}"[:300]


def missing_crm_ids(user: User | None) -> str | None:
    """Why this person's time can't be booked, or None when it can."""
    if user and user.crm_user_id and user.crm_machine_id:
        return None
    missing = "no CRM user id" if not (user and user.crm_user_id) else "no CRM machine id"
    return f"{user.name if user else 'user'} has {missing} — run the roster sync, then Retry"


def time_payload(user: User, *, hours: float, day: str, comment: str, settings: Settings) -> dict:
    """The CRM's time entry, minus project_id / registerable_id (looked up when sending)."""
    return {
        "hours_split": hours,
        "user_id": user.crm_user_id,
        "machine_id": user.crm_machine_id,
        # One entry that counts as both the person's employee and machine hours, like the
        # CRM's own Time Record page saves it (decided by the user 2026-12-24).
        "registered_times_type": "EMPLOYEE_MACHINE",
        "registerable_type": CRM_PROJECT_TYPE,
        "standard_value_key_activity_type_id": settings.crm_time_booking_activity_type_id,
        "task_id": None,
        "prod_order_pos_operation_id": None,
        "date": day,
        "comment": comment,
    }


@dataclass
class BookingOutcome:
    bookings: list[CrmTimeBooking]

    @property
    def booked(self) -> list[CrmTimeBooking]:
        return [row for row in self.bookings if row.status == BOOKED]

    @property
    def unbooked(self) -> list[CrmTimeBooking]:
        return [row for row in self.bookings if row.status != BOOKED]

    def toast_suffix(self) -> str:
        if self.unbooked:
            return "time not booked: " + "; ".join(row.error or row.status for row in self.unbooked)
        return f"time booked ({float(self.booked[0].hours):g} h)"


def _parse_ids(raw: str | None) -> list[int]:
    return [int(part) for part in (raw or "").split(",") if part.strip().isdigit()]


def book_request_time(
    db: Session,
    deployment_request: DeploymentRequest,
    *,
    booked_for_id: int,
    provider_factory: Callable[[], TaskSourceProvider],
    settings: Settings,
    force: bool = False,
) -> BookingOutcome | None:
    """Book the request's Start → Deployed time against each distinct project behind its
    CRM positions, or against the default project (CRM-Internal) when there is none,
    recording one CrmTimeBooking per project. Returns None when booking is off.

    Never raises for a CRM problem: the request is already completed when this runs, and
    a down CRM must not turn that into an error — failures become `failed` rows instead.
    `force` is Retry: it also sends `over_limit` rows. `booked` rows are never re-sent.
    """
    if not settings.task_api_time_booking_path:
        return None
    # Empty for DB dump and test.local requests, which never carry CRM orders.
    position_ids = _parse_ids(deployment_request.crm_position_ids)
    execution = db.query(DeploymentExecution).filter_by(request_id=deployment_request.id).one_or_none()
    if execution is None or execution.started_at is None or execution.completed_at is None:
        return None

    now = datetime.now(timezone.utc)
    provider = None

    def get_provider():
        nonlocal provider
        if provider is None:
            provider = provider_factory()
        return provider

    positions = (
        db.query(CrmOrderPosition)
        .options(joinedload(CrmOrderPosition.order))
        .filter(CrmOrderPosition.id.in_(position_ids))
        .order_by(CrmOrderPosition.id)
        .all()
    )
    orders = list({position.order.id: position.order for position in positions}.values())

    # Orders the sync hasn't looked up yet (created minutes ago, or its lookup failed), and
    # ones that had no project when checked — the task may have been given one since. Only
    # this request's orders, so cheap.
    lookup_error = None
    unchecked = [order for order in orders if order.project_checked_at is None or not order.project_custom_id]
    if unchecked:
        try:
            resolve_order_projects(db, get_provider(), unchecked, now)
            db.commit()
        except Exception as exc:
            db.rollback()
            lookup_error = f"{LOOKUP_FAILED}: {_reason(exc)}"

    order_ids_by_project: dict[str, list[str]] = {}
    crm_id_by_project: dict[str, int | None] = {}
    for order in orders:
        if order.project_custom_id:
            crm_id_by_project[order.project_custom_id] = order.project_crm_id
            order_ids_by_project.setdefault(order.project_custom_id, []).append(order.custom_id)
    # Not while a lookup is failing: the order may well have a project of its own.
    if not order_ids_by_project and not lookup_error:
        order_ids_by_project[settings.crm_time_booking_default_project] = [order.custom_id for order in orders]

    # Two overlapping clicks (Retry, Book anyway, Deployed) must not both send: the CRM accepts
    # exact duplicates. The second waits here until the first commits, then reads its result.
    db.query(DeploymentRequest.id).filter_by(id=deployment_request.id).with_for_update().one()
    existing = {
        row.project_custom_id: row
        for row in db.query(CrmTimeBooking).filter_by(request_id=deployment_request.id).populate_existing()
    }

    hours = booking_hours(execution.started_at, execution.completed_at)
    user = db.get(User, booked_for_id)
    rows: list[CrmTimeBooking] = []

    def row_for(project_custom_id: str | None) -> CrmTimeBooking:
        row = existing.get(project_custom_id)
        if row is None:
            row = CrmTimeBooking(
                request_id=deployment_request.id, project_custom_id=project_custom_id,
                booked_for_user_id=booked_for_id, hours=hours, attempts=0,
            )
            db.add(row)
        rows.append(row)
        return row

    for project_custom_id, order_custom_ids in order_ids_by_project.items():
        row = row_for(project_custom_id)
        if row.status == BOOKED:
            continue
        # A Retry sends what was recorded at Deployed, not a recomputation.
        row_hours = float(row.hours)
        # Retry sends every row someone has already seen unbooked — including a Book anyway
        # that then failed. A row new on this attempt is still held if it's over the limit.
        if row_hours > settings.crm_time_booking_max_hours and not (force and project_custom_id in existing):
            row.status = OVER_LIMIT
            row.error = f"duration {row_hours:g} h exceeds {settings.crm_time_booking_max_hours:g} h"
            continue
        if problem := missing_crm_ids(user):
            row.status = FAILED
            row.error = problem
            continue
        payload = time_payload(
            user, hours=row_hours, settings=settings,
            day=booking_date(execution.completed_at, settings.crm_time_booking_timezone),
            comment=booking_comment(deployment_request.id, order_custom_ids, deployment_request.environment),
        )
        row.attempts = (row.attempts or 0) + 1
        row.last_attempt_at = now
        try:
            project_id = crm_id_by_project.get(project_custom_id) or get_provider().project_id(project_custom_id)
            get_provider().book_time({**payload, "project_id": project_id, "registerable_id": project_id})
        except Exception as exc:
            row.status = FAILED
            row.error = _reason(exc)
        else:
            row.status = BOOKED
            row.error = None
            row.booked_at = now

    if lookup_error:
        # The single "couldn't look up the project" row, kept while a lookup is failing.
        row = row_for(None)
        row.status = FAILED
        row.error = lookup_error
        row.attempts = (row.attempts or 0) + 1
        row.last_attempt_at = now
    else:
        # Every order resolved, so its projects are real rows above: drop that row, and an
        # unsent default-project one if an order has been given a project since.
        for key in (None, settings.crm_time_booking_default_project):
            row = existing.get(key)
            if row is not None and row not in rows and row.status != BOOKED:
                db.delete(existing.pop(key))

    # Rows from an earlier attempt that this one didn't touch (e.g. already booked) still
    # belong to the outcome the caller reports.
    rows += [row for key, row in existing.items() if key is not None and row not in rows]
    db.commit()
    return BookingOutcome(bookings=rows)


def retry_request_time(
    db: Session,
    deployment_request: DeploymentRequest,
    *,
    provider_factory: Callable[[], TaskSourceProvider],
    settings: Settings,
) -> BookingOutcome | None:
    """Retry / Book anyway: re-send every unbooked row, still for whoever clicked Deployed."""
    rows = deployment_request.crm_time_bookings
    if not rows:
        return None
    return book_request_time(
        db, deployment_request, booked_for_id=rows[0].booked_for_user_id,
        provider_factory=provider_factory, settings=settings, force=True,
    )
