"""Web UI: submit/approve/start/deploy requests and view current per-client/environment status.

Server-rendered with Jinja2 directly inside the FastAPI app (project_plan.md, Section 5) —
no separate frontend build. Five-stage flow: Submit -> Pending Team Lead Approval ->
Pending Deployment -> In Progress -> Deployed. A `standard` (RequestType) request lands in
`pending_approval` the moment it's created (the bare `submitted` status is left for the
older intake-skill stopgap format only). "Start Deployment" (start_request) moves
Approved -> In Progress so the requester can see a deploy-team member has picked it up,
not just that it's approved and waiting; "Mark Deployed" (deploy_request) then only
accepts In Progress. Both write to the same DeploymentExecution row (claim/start
timestamps, then the completion timestamp) rather than the bare claim/start/complete/fail
lifecycle DeploymentExecution's own model supports in full.

Two other RequestTypes — `db_dump_restore` and `test_local` — skip the approval stage
entirely by design (create_db_dump_restore_request/create_test_local_request below land
straight in `approved`), but still go through the same Start/Mark Deployed steps as
everything else, so who executed them and when is still tracked.

Every route here requires login (require_login) — this whole router is the app.
"""

import json
import math
from datetime import datetime, timezone
from io import BytesIO
import logging
from typing import Callable, NamedTuple
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, case, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from app.auth import (
    can_approve_deployment_request,
    can_delete_request,
    can_deploy,
    can_edit_request,
    can_resubmit_request,
    can_view_checklist_audit,
    require_deploy_team_member,
    require_login,
)
from app.config import Settings, get_settings
from app.database import get_db
from app.models.approval import Approval, ApprovalDecision
from app.models.client import Client
from app.models.client_system_url import ClientSystemUrl
from app.models.crm_order import FINISHED_POSITION_STATUSES, CrmOrder, CrmOrderPosition
from app.models.deployment_execution import DeploymentExecution, ExecutionStatus
from app.models.deployment_request import (
    DeploymentEnvironment,
    DeploymentRequest,
    RequestStatus,
    RequestType,
    initial_status_for,
)
from app.models.request_return import RequestReturn
from app.models.user import User, UserRole
from app.models.checklist import DUE_BEFORE_COMPLETE, DUE_BEFORE_START, ChecklistConfirmation, ChecklistItem
from app.services.checklists import (
    ChecklistError,
    active_items_by_type,
    checklist_applies,
    counted_item_ids,
    missing_items,
    required_items,
    set_tick,
)
from app.services.dashboard import clients_with_deployments, current_deployment_status, deployment_history
from app.services import overview, request_query
from app.services.export import rows_to_xlsx
from app.services.release_tracker import current_version_for, record_client_deploy
from app.services.crm_time_booking import book_request_time, retry_request_time
from app.services.crm_token_store import crm_provider
from app.services.sync import sync_crm_orders
from app.services.troubleshooting import EMPTY_FORM, new_form_context
from app.services.task_source import InHouseTaskSourceProvider
from app.static_version import STATIC_VERSION
from app.ws import manager
from app import toast

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
templates.env.globals["static_version"] = STATIC_VERSION
templates.env.globals["take_toasts"] = toast.take

# Shown instead of the raw enum value everywhere the status is displayed to a person.
STATUS_LABELS = {
    RequestStatus.pending_intake: "Pending intake",
    RequestStatus.submitted: "Submitted",
    RequestStatus.pending_approval: "Pending Team Lead Approval",
    RequestStatus.approved: "Pending Deployment",
    RequestStatus.rejected: "Rejected",
    RequestStatus.claimed: "Claimed",
    RequestStatus.in_progress: "In Progress",
    RequestStatus.completed: "Deployed",
    RequestStatus.failed: "Failed",
    RequestStatus.rolled_back: "Rolled Back",
    RequestStatus.returned: "Returned",
    RequestStatus.withdrawn: "Withdrawn",
}

# The design's status tag per status: (tag variant, SAP icon name — see _icons.html).
# The design has four states (Deployed / Withdraw / Pending / In Progress); ours has
# more, so each maps to the nearest one, and outcomes it has no tag for (Rejected,
# Failed, Rolled Back) use the negative tag. tests/test_request_status_coverage.py
# makes sure a new status gets one.
STATUS_TAGS = {
    RequestStatus.completed: ("positive", "deployed"),
    RequestStatus.returned: ("info", "withdraw"),
    RequestStatus.pending_intake: ("critical", "pending"),
    RequestStatus.submitted: ("critical", "pending"),
    RequestStatus.pending_approval: ("critical", "pending"),
    RequestStatus.approved: ("critical", "pending"),
    RequestStatus.claimed: ("neutral", "progress"),
    RequestStatus.in_progress: ("neutral", "progress"),
    RequestStatus.withdrawn: ("neutral", "decline"),
    RequestStatus.rejected: ("negative", "errorCircle"),
    RequestStatus.failed: ("negative", "errorCircle"),
    RequestStatus.rolled_back: ("negative", "errorCircle"),
}

# Sentinel option value for "create a new client from the text field below" in the
# request form's client <select> — picked because it can never collide with a real
# Client.id (those are ints).
NEW_CLIENT_VALUE = "__new__"

REQUEST_TYPE_LABELS = {
    RequestType.standard: "Standard Deployment",
    RequestType.db_dump_restore: "Database Dump & Restore",
    RequestType.test_local: "Test.local Deployment",
}

# Known *.test.local boxes, offered as quick-pick suggestions on the "Test.local
# Deployment" tab — a convenience only. Any *.test.local host can still be typed in;
# see create_test_local_request()'s validation below.
TEST_LOCAL_SERVER_SUGGESTIONS = ["crm.test.local", "tmp.test.local", "vop.test.local"]


@router.get("/")
def home() -> RedirectResponse:
    return RedirectResponse(url="/dashboard")


def _parse_filters(
    client_id: str | None, environment: str | None, task_id: str | None
) -> tuple[int | None, DeploymentEnvironment | None, str | None]:
    """Shared query-string parsing for the dashboard/history pages and their exports —
    an empty string (the filter form's "All clients"/"All systems" option) means "no
    filter", same as the param being absent entirely."""
    parsed_client_id = int(client_id) if client_id else None
    parsed_environment = DeploymentEnvironment(environment) if environment else None
    parsed_task_id = task_id.strip() if task_id and task_id.strip() else None
    return parsed_client_id, parsed_environment, parsed_task_id


def _filter_context(db: Session, client_id: int | None, environment: DeploymentEnvironment | None, task_id: str | None) -> dict:
    return {
        "filter_clients": clients_with_deployments(db),
        "filter_environments": list(DeploymentEnvironment),
        "selected_client_id": client_id,
        "selected_environment": environment,
        "selected_task_id": task_id or "",
    }


@router.get("/dashboard")
def dashboard(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    client_id: str | None = None,
    environment: str | None = None,
    task_id: str | None = None,
):
    parsed_client_id, parsed_environment, parsed_task_id = _parse_filters(client_id, environment, task_id)
    rows = current_deployment_status(db, parsed_client_id, parsed_environment, parsed_task_id)
    context = {
        "rows": rows,
        "current_user": current_user,
        # The design's overview above the status table — app/services/overview.py.
        "overview": overview.build(db, current_user),
        "ago": overview.ago,
        "pct": overview.pct,
        "status_tags": STATUS_TAGS,
        "status_labels": STATUS_LABELS,
        "request_type_labels": REQUEST_TYPE_LABELS,
    }
    context.update(_filter_context(db, parsed_client_id, parsed_environment, parsed_task_id))
    return templates.TemplateResponse(request, "dashboard.html", context)


@router.get("/dashboard/export.xlsx")
def export_dashboard_xlsx(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    client_id: str | None = None,
    environment: str | None = None,
    task_id: str | None = None,
):
    parsed_client_id, parsed_environment, parsed_task_id = _parse_filters(client_id, environment, task_id)
    rows = current_deployment_status(db, parsed_client_id, parsed_environment, parsed_task_id)
    # all_client_urls matches what /dashboard shows on screen; the history export below
    # deliberately keeps the single recorded URL per deployment.
    content = rows_to_xlsx(rows, "Current Status", all_client_urls=True)
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=current-deployment-status.xlsx"},
    )


@router.get("/dashboard/history")
def dashboard_history(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    client_id: str | None = None,
    environment: str | None = None,
    task_id: str | None = None,
):
    parsed_client_id, parsed_environment, parsed_task_id = _parse_filters(client_id, environment, task_id)
    rows = deployment_history(db, parsed_client_id, parsed_environment, parsed_task_id)
    context = {"rows": rows, "current_user": current_user}
    context.update(_filter_context(db, parsed_client_id, parsed_environment, parsed_task_id))
    return templates.TemplateResponse(request, "dashboard_history.html", context)


@router.get("/dashboard/history/export.xlsx")
def export_dashboard_history_xlsx(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    client_id: str | None = None,
    environment: str | None = None,
    task_id: str | None = None,
):
    parsed_client_id, parsed_environment, parsed_task_id = _parse_filters(client_id, environment, task_id)
    rows = deployment_history(db, parsed_client_id, parsed_environment, parsed_task_id)
    content = rows_to_xlsx(rows, "Deployment History")
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=deployment-history.xlsx"},
    )


def _request_form_context(
    db: Session,
    current_user: User,
    error: str | None = None,
    active_tab: str = "standard",
    notice: str | None = None,
) -> dict:
    return {
        "current_user": current_user,
        # Inactive clients (app/routers/clients.py, admin/devops only) don't clutter this
        # picker — a new request should never be filed against a deactivated client.
        "clients": db.query(Client).filter(Client.is_active).order_by(Client.name).all(),
        # Task ID is picked from here, not typed — see create_request() below. Every
        # position of every open CRM order (all teams), kept current by `sync-orders`.
        "positions": pickable_positions_query(db).all(),
        "new_client_value": NEW_CLIENT_VALUE,
        "environments": list(DeploymentEnvironment),
        "test_local_server_suggestions": TEST_LOCAL_SERVER_SUGGESTIONS,
        # Every configured MES URL, across all clients — the Server URL dropdown
        # (request_form.html) filters this client-side by the selected Client + System,
        # same "embed everything, filter in JS" approach as positions above.
        "client_system_urls": db.query(ClientSystemUrl).all(),
        # The Support tab: the full form for the deploy team, a plain request for anyone else.
        "ts": new_form_context(db, current_user, get_settings()) if can_deploy(current_user, get_settings()) else None,
        "ts_submitted": EMPTY_FORM,
        "active_tab": active_tab,
        "error": error,
        "notice": notice,
    }


@router.get("/requests/new")
def new_request_form(
    request: Request, db: Session = Depends(get_db), current_user: User = Depends(require_login)
):
    # "synced"/"sync_error" arrive as query params after a redirect from
    # sync_deployable_tasks_now() below — a plain query-string flash message rather than a
    # session-backed one, since there's nothing else on this page worth persisting further.
    synced = request.query_params.get("synced")
    notice = f"Synced {synced} open orders from the CRM." if synced is not None else None
    error = request.query_params.get("sync_error")
    return templates.TemplateResponse(
        request, "request_form.html", _request_form_context(db, current_user, error=error, notice=notice)
    )


@router.post("/requests/new/sync-deployable-tasks")
def sync_deployable_tasks_now(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    """Manual trigger for the same sync the `sync-orders` CLI command runs on its own
    5-minute cron schedule (README.md) — lets someone pull in an order they *just* created
    in the CRM immediately, instead of waiting for the next scheduled run. The URL keeps
    its old name so nothing bookmarked or scripted against it breaks.
    """
    try:
        result = sync_crm_orders(db, crm_provider(settings))
    except Exception as exc:
        return RedirectResponse(
            url=f"/requests/new?sync_error={quote(f'Could not sync from the CRM: {exc}')}",
            status_code=303,
        )
    url = f"/requests/new?synced={result.open_count}"
    if result.project_lookup_error:
        url += "&sync_error=" + quote(f"Orders synced, but the task/project lookup failed: {result.project_lookup_error}")
    return RedirectResponse(url=url, status_code=303)


def pickable_positions_query(db: Session):
    """CRM positions the Task ID picker offers: active positions of open orders that
    aren't finished — every operation CLOSED/DELETED (is_finished, set by the sync), or
    the position's own status in FINISHED_POSITION_STATUSES (a null status counts as
    open). Ordered by due date, undated last, then order number; the order is eager-loaded
    because every option's label reads it."""
    return (
        db.query(CrmOrderPosition)
        .join(CrmOrder, CrmOrderPosition.order_id == CrmOrder.id)
        .options(joinedload(CrmOrderPosition.order))
        .filter(
            CrmOrder.is_closed.is_(False),
            CrmOrderPosition.is_active.is_(True),
            CrmOrderPosition.is_finished.is_(False),
            or_(CrmOrderPosition.status.is_(None), CrmOrderPosition.status.notin_(FINISHED_POSITION_STATUSES)),
        )
        .order_by(CrmOrderPosition.due_date.is_(None), CrmOrderPosition.due_date, CrmOrder.custom_id, CrmOrderPosition.pos)
    )


def _parse_id_list(raw: str | None) -> list[int]:
    """The hidden crm_position_ids field is a comma-separated list of CrmOrderPosition.id
    values, built client-side (request_form.html) as the requester adds tasks one at a
    time from the search box — never typed directly. Silently drops anything that isn't
    a plain int (a raw POST bypassing the JS) rather than 500ing; create_request() below
    treats an empty result the same as "nothing selected"."""
    if not raw:
        return []
    ids: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part.isdigit():
            continue
        task_id = int(part)
        if task_id not in ids:  # dedupe, preserve selection order
            ids.append(task_id)
    return ids


class _ValidatedStandardRequestFields(NamedTuple):
    """What create_request and edit_request both need after validating the Standard
    Deployment form's task/client fields — the two routes submit the exact same fields,
    so this is shared rather than duplicated."""

    positions: list[CrmOrderPosition]
    combined_task_id: str
    combined_module_name: str
    client: Client
    git_branch: str
    commit_hash: str
    version: str


def _validate_standard_request_fields(
    db: Session,
    crm_position_ids: str | None,
    client_id: str | None,
    new_client_name: str,
    git_branch: str,
    commit_hash: str,
    version: str,
    already_stored_ids: frozenset[int] = frozenset(),
) -> _ValidatedStandardRequestFields | str:
    """Returns the validated/derived fields, or a plain error string to show the user."""
    task_id_error = (
        "Select at least one Task ID from the list below — type to search, then pick a "
        "suggestion; typed text that doesn't match one isn't a valid selection."
    )
    position_ids = _parse_id_list(crm_position_ids)
    if not position_ids:
        return task_id_error

    # Looked up by CrmOrderPosition.id (the CRM's own position id, always unique) rather
    # than the order's PR-number, which is NOT unique across orders. A newly picked id
    # must be on offer right now (pickable_positions_query); one already stored on the
    # request being edited only has to exist — its order may have closed since, and a
    # returned request must still be fixable and resubmittable.
    pickable_ids = {
        position_id
        for (position_id,) in pickable_positions_query(db)
        .filter(CrmOrderPosition.id.in_(position_ids))
        .with_entities(CrmOrderPosition.id)
    }
    positions = [db.get(CrmOrderPosition, position_id) for position_id in position_ids]
    for position_id, position in zip(position_ids, positions):
        if position is None:
            return task_id_error
        if position_id not in pickable_ids and position_id not in already_stored_ids:
            return task_id_error

    # Multiple positions can be deployed together in one request, but only for the same
    # client (request_form.html's JS blocks this too; this is the server-side backstop).
    # There's deliberately no same-Test/Live rule any more: positions don't carry a
    # system (the CRM's operation names that used to encode it changed), and the
    # request's one Environment is chosen by the requester.
    if len({position.client_name for position in positions}) > 1:
        return "All selected Task IDs must belong to the same client."

    combined_task_id = ", ".join(position.order.custom_id for position in positions)
    combined_module_name = ", ".join(position.item_name or "?" for position in positions)

    git_branch = git_branch.strip()
    commit_hash = commit_hash.strip()
    version = version.strip()
    if not git_branch or not commit_hash or not version:
        return "Git branch, commit hash, and version are all required."

    if client_id == NEW_CLIENT_VALUE:
        new_client_name = new_client_name.strip()
        if not new_client_name:
            return "Enter a name for the new client."
        client = db.query(Client).filter(Client.name == new_client_name).one_or_none()
        if client is None:
            client = Client(name=new_client_name)
            db.add(client)
            db.flush()  # populate client.id before using it below
    elif client_id:
        client = db.get(Client, int(client_id))
        if client is None:
            return "Selected client no longer exists."
    else:
        return 'Select a client, or choose "+ Add new client".'

    return _ValidatedStandardRequestFields(
        positions=positions,
        combined_task_id=combined_task_id,
        combined_module_name=combined_module_name,
        client=client,
        git_branch=git_branch,
        commit_hash=commit_hash,
        version=version,
    )


class _ValidatedTestLocalFields(NamedTuple):
    """What create_test_local_request and edit_request both need after validating the
    Test.local Deployment form — shared so the two routes can't drift on what counts as
    a valid *.test.local host."""

    server: str
    git_branch: str
    version: str


def _validate_test_local_fields(
    server: str | None, git_branch: str | None, version: str | None
) -> _ValidatedTestLocalFields | str:
    """Returns the validated/derived fields, or a plain error string to show the user."""
    server = (server or "").strip()
    git_branch = (git_branch or "").strip()
    version = (version or "").strip()
    if not server:
        return "Server name is required."
    # The whole reason this type skips the approval gate: it can only ever land on one
    # of the internal *.test.local boxes, never a real client system — see RequestType.
    if not server.endswith(".test.local"):
        return "Server must be a *.test.local host."
    if not git_branch:
        return "Branch name is required."
    if not version:
        return "Application version is required."
    return _ValidatedTestLocalFields(server=server, git_branch=git_branch, version=version)


class _ValidatedDbDumpRestoreFields(NamedTuple):
    """What create_db_dump_restore_request and edit_request both need after validating
    the Database Dump & Restore form — shared so the either/or rule below can't drift
    between the two routes."""

    dump_source: str
    version: str
    restore_source: str | None
    share_with_requestor: bool


def _validate_db_dump_restore_fields(
    dump_source: str | None, version: str | None, restore_source: str | None, share_with_requestor: bool
) -> _ValidatedDbDumpRestoreFields | str:
    """Returns the validated/derived fields, or a plain error string to show the user."""
    dump_source = (dump_source or "").strip()
    version = (version or "").strip()
    restore_source = (restore_source or "").strip()
    if not dump_source:
        return "Dump source is required."
    if not version:
        return "Application version is required."
    # Mutually exclusive by design — a dump is either restored somewhere else, or just
    # handed back to the requester, never both and never neither.
    if share_with_requestor and restore_source:
        return "Choose either a restore source or “share with requestor”, not both."
    if not share_with_requestor and not restore_source:
        return "Provide a restore source, or check “share with requestor”."
    return _ValidatedDbDumpRestoreFields(
        dump_source=dump_source,
        version=version,
        restore_source=restore_source or None,
        share_with_requestor=share_with_requestor,
    )


@router.post("/requests")
def create_request(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    # Comma-separated CrmOrderPosition.id values — see _parse_id_list() above.
    # A plain str (not list[int] = Form(...)) so a blank/missing field re-renders the
    # friendlier "select a task" error below instead of a raw 422.
    crm_position_ids: str | None = Form(None),
    # Same reasoning: an empty-string value (e.g. a raw POST bypassing the <select>'s
    # `required` attribute) is parsed as None by Starlette's form handling, which would
    # otherwise 422 before ever reaching the friendlier "select a client" error below.
    client_id: str | None = Form(None),
    new_client_name: str = Form(""),
    environment: DeploymentEnvironment = Form(...),
    git_branch: str = Form(...),
    commit_hash: str = Form(...),
    version: str = Form(...),
    changes_description: str = Form(""),
    # Optional — picked from the Server URL dropdown (request_form.html), sourced from
    # that client+system's configured ClientSystemUrl rows. Reuses this same column
    # db_dump_restore/test_local already use for their own free-text server field.
    server: str = Form(""),
):
    def rerender(error: str):
        context = _request_form_context(db, current_user, error)
        return templates.TemplateResponse(request, "request_form.html", context, status_code=400)

    result = _validate_standard_request_fields(
        db, crm_position_ids, client_id, new_client_name, git_branch, commit_hash, version
    )
    if isinstance(result, str):
        return rerender(result)

    new_request = DeploymentRequest(
        task_id=result.combined_task_id,
        module_name=result.combined_module_name,
        crm_position_ids=",".join(str(position.id) for position in result.positions),
        client_id=result.client.id,
        environment=environment,
        server=server.strip() or None,
        git_branch=result.git_branch,
        commit_hash=result.commit_hash,
        version=result.version,
        changes_description=changes_description.strip() or None,
        requested_by=current_user.id,
        status=initial_status_for(RequestType.standard),
        created_at=datetime.now(timezone.utc),
    )
    db.add(new_request)
    db.commit()
    toast.toast(request, f"Request #{new_request.id} submitted")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


@router.post("/requests/db-dump-restore")
def create_db_dump_restore_request(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    dump_source: str = Form(...),
    version: str = Form(...),
    restore_source: str = Form(""),
    # Checkbox: absent from the POST body entirely when unchecked, so a plain bool
    # default (rather than Form(...)) is what lets "unchecked" parse cleanly.
    share_with_requestor: bool = Form(False),
):
    def rerender(error: str):
        context = _request_form_context(db, current_user, error, active_tab="db_dump_restore")
        return templates.TemplateResponse(request, "request_form.html", context, status_code=400)

    result = _validate_db_dump_restore_fields(dump_source, version, restore_source, share_with_requestor)
    if isinstance(result, str):
        return rerender(result)

    new_request = DeploymentRequest(
        request_type=RequestType.db_dump_restore,
        dump_source=result.dump_source,
        version=result.version,
        restore_source=result.restore_source,
        share_with_requestor=result.share_with_requestor,
        requested_by=current_user.id,
        # No approval required for this request type — lands straight in the
        # deploy team's "Pending Deployment" queue, same as an approved standard
        # request, so who-executed-it-and-when is still tracked.
        status=initial_status_for(RequestType.db_dump_restore),
        created_at=datetime.now(timezone.utc),
    )
    db.add(new_request)
    db.commit()
    toast.toast(request, f"Request #{new_request.id} submitted")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


@router.post("/requests/test-local")
def create_test_local_request(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    server: str = Form(...),
    git_branch: str = Form(...),
    version: str = Form(...),
    changes_description: str = Form(""),
):
    def rerender(error: str):
        context = _request_form_context(db, current_user, error, active_tab="test_local")
        return templates.TemplateResponse(request, "request_form.html", context, status_code=400)

    result = _validate_test_local_fields(server, git_branch, version)
    if isinstance(result, str):
        return rerender(result)

    new_request = DeploymentRequest(
        request_type=RequestType.test_local,
        server=result.server,
        git_branch=result.git_branch,
        version=result.version,
        changes_description=changes_description.strip() or None,
        requested_by=current_user.id,
        # No approval required for this request type — see create_db_dump_restore_request above.
        status=initial_status_for(RequestType.test_local),
        created_at=datetime.now(timezone.utc),
    )
    db.add(new_request)
    db.commit()
    toast.toast(request, f"Request #{new_request.id} submitted")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


# Statuses that can still change further — the only ones the desktop-notification
# feature (request_list.html's inline script) ever needs to watch. Used to build a
# pagination-independent "active requests" feed below: an old request three pages back
# moving to Pending Deployment shouldn't stop being notify-worthy just because
# pagination pushed it off whatever page happens to be on screen.
ACTIVE_REQUEST_STATUSES_FOR_NOTIFICATIONS = (
    RequestStatus.pending_approval,
    RequestStatus.approved,
    RequestStatus.in_progress,
    RequestStatus.returned,
)
# Requests still moving through the flow, in the order a person meets them. The
# queue lists these before anything finished (see _requests_ordering below), so
# what still needs doing is on page 1 instead of wherever pagination left it.
# Defined as "not finished" rather than by listing the active ones: a status added
# later is open until someone deliberately marks it terminal, which fails safe —
# a new status showing up in the queue is noticeable, one silently sorted into
# history is not.
# Ordered by how much a person can do about them, which is not the order the flow
# runs in. pending_intake and submitted come from the intake skill's stopgap path
# and the UI offers no way to move them along — only Edit/Delete — so they sit at
# the bottom of the open group. Ranking pending_intake first (as the flow order
# would) left a single month-old intake row permanently above everything created
# since: you would submit a request, look at the top of the queue, and find someone
# else's stale row waiting there.
OPEN_REQUEST_STATUS_ORDER = (
    # `returned` used to be pinned first here — the reasoning was that it's the
    # only status that moves backwards, so it's the easiest thing to forget. That
    # stopped being true once the "Returned to you" table existed: a request
    # returned to a specific person is already hoisted above the main queue,
    # for that person, on every page load — the whole reason a pin was needed in
    # the first place. Leaving it pinned here too meant every OTHER viewer
    # (mainly admin/devops, who manage the shared queue but usually have nothing
    # to do with someone else's return until it's resubmitted) saw it jump to the
    # top of their queue regardless of ownership — reported as noise. It now
    # falls through to the "finished" branch below (newest-first, alongside
    # withdrawn/completed/...) until the requester resubmits it, at which point
    # its new status (pending_approval/approved) is open again in the normal way.
    RequestStatus.pending_approval,
    RequestStatus.approved,
    RequestStatus.claimed,
    RequestStatus.in_progress,
    RequestStatus.pending_intake,
    RequestStatus.submitted,
)


# Devops is done with these — the Action cell has no button left to offer, so it
# shows when they finished instead (request_list.html). Deliberately all three
# outcomes, not just `completed`: a failed or rolled-back deploy is finished work
# too, and its execution row carries the same completed_at.
#
# `rejected`/`withdrawn`/`returned` were added for that Action-cell purpose, or
# (for `returned`) just to satisfy test_request_status_coverage.py's "every status
# is in exactly one of these two sets" — this constant does NOT drive queue
# ordering (that's OPEN_REQUEST_STATUS_ORDER's membership above: anything not
# listed there falls into the "finished", newest-first branch regardless of
# whether it's in this tuple too), so despite the name it's less load-bearing
# than it looks; don't assume adding a status here changes where a request sits
# in the list.
FINISHED_REQUEST_STATUSES = (
    RequestStatus.completed,
    RequestStatus.failed,
    RequestStatus.rolled_back,
    RequestStatus.rejected,
    RequestStatus.withdrawn,
    RequestStatus.returned,
)


def _requests_ordering():
    """Open requests first, grouped by stage, oldest first within a stage —
    the one that has waited longest is the one most likely to have been
    forgotten, so it sits on top. Everything finished follows, still
    newest-first: that part of the list is a history log and reads as a
    reverse chronology."""
    is_open = DeploymentRequest.status.in_(OPEN_REQUEST_STATUS_ORDER)
    return (
        case((is_open, 0), else_=1),
        case(
            *[(DeploymentRequest.status == s, i) for i, s in enumerate(OPEN_REQUEST_STATUS_ORDER)],
            else_=len(OPEN_REQUEST_STATUS_ORDER),
        ),
        # Oldest-first for open rows only. Finished rows all share the same NULL
        # here, so they fall through to the created_at DESC below untouched.
        case((is_open, DeploymentRequest.created_at), else_=None).asc(),
        DeploymentRequest.created_at.desc(),
    )


# User-selectable via the page-size dropdown (request_list.html) — DEFAULT is what a
# fresh visit (no page_size query param) gets; ALLOWED bounds the dropdown itself and
# also anything sent directly as a query param, so a hand-edited/bookmarked URL can't
# request an arbitrarily large page and turn every load into a full-table scan.
DEFAULT_REQUESTS_PAGE_SIZE = 15
ALLOWED_REQUESTS_PAGE_SIZES = (15, 25, 50, 100)
# "Auto" (the default, no page_size chosen): as many rows as fit the viewer's screen,
# measured by request_list.html's script and kept in this cookie — the server can't
# know the window height. Bounded like the dropdown, so a hand-edited cookie can't ask
# for a full-table page either.
ROWS_FIT_COOKIE = "dt-rows-fit"
ROWS_FIT_RANGE = (5, 100)


def _requests_page_size(request: Request, page_size: str | None) -> tuple[int, bool]:
    """(rows per page, whether it's Auto)."""
    if page_size and page_size.isdigit() and int(page_size) in ALLOWED_REQUESTS_PAGE_SIZES:
        return int(page_size), False
    if page_size and page_size != "auto":
        # An out-of-range number from a hand-edited URL: the old default, as before.
        return DEFAULT_REQUESTS_PAGE_SIZE, False
    fit = request.cookies.get(ROWS_FIT_COOKIE, "")
    if fit.isdigit():
        low, high = ROWS_FIT_RANGE
        return max(low, min(high, int(fit))), True
    return DEFAULT_REQUESTS_PAGE_SIZE, True


@router.get("/requests")
def list_requests(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
    page: int = 1,
    page_size: str | None = None,
):
    page_size, rows_auto = _requests_page_size(request, page_size)
    # The design's Search box and column header menus (sort, "contains" filter), run
    # in SQL before the page is cut — see app/services/request_query.py.
    list_query = request_query.ListQuery.from_params(request.query_params)

    # A request returned specifically to this user is hoisted into its own table
    # above the queue (request_list.html's "Returned to you") so it can't get lost
    # pages deep behind everything else — that's the whole point of the feature.
    # Excluded from the main query below (not just hidden in the template) so
    # total_count/total_pages reflect what's actually in the paginated list; if we
    # only skipped it while rendering, the last page could come up short.
    my_returned_requests_filter = and_(
        DeploymentRequest.requested_by == current_user.id,
        DeploymentRequest.status == RequestStatus.returned,
    )
    my_returned_requests = (
        _search(db.query(DeploymentRequest).filter(my_returned_requests_filter), list_query,
                ordering=(DeploymentRequest.created_at.asc(),))
        .options(
            joinedload(DeploymentRequest.executions).joinedload(DeploymentExecution.executor),
            selectinload(DeploymentRequest.returns).joinedload(RequestReturn.returner),
            joinedload(DeploymentRequest.withdrawer),
            # Every row with confirmations renders its audit dialog — N+1 otherwise.
            selectinload(DeploymentRequest.checklist_confirmations).joinedload(ChecklistConfirmation.confirmer),
            selectinload(DeploymentRequest.checklist_confirmations).joinedload(ChecklistConfirmation.item),
            # Every completed row checks its bookings for the "Time not booked" tag.
            selectinload(DeploymentRequest.crm_time_bookings),
        )
        # Oldest-first (unless a column is sorted), same as the open-work ordering
        # below (_requests_ordering) — the one waiting longest is the one most likely
        # to have been forgotten.
        .all()
    )

    main_query = _search(db.query(DeploymentRequest).filter(~my_returned_requests_filter), list_query)

    total_count = main_query.count()
    total_pages = max(1, math.ceil(total_count / page_size))
    page = max(1, min(page, total_pages))

    requests_ = (
        main_query
        # Feeds current_executor (request_list.html's "Handling: <name>" line) without
        # an N+1 query per in_progress row on the page.
        .options(
            joinedload(DeploymentRequest.executions).joinedload(DeploymentExecution.executor),
            # Every returned row renders its log; lazy-loading would be an N+1.
            selectinload(DeploymentRequest.returns).joinedload(RequestReturn.returner),
            # Every withdrawn row's [i] dialog renders "Withdrawn · ... · <who>" —
            # same N+1 reasoning as returner above.
            joinedload(DeploymentRequest.withdrawer),
            # Every row with confirmations renders its audit dialog — N+1 otherwise.
            selectinload(DeploymentRequest.checklist_confirmations).joinedload(ChecklistConfirmation.confirmer),
            selectinload(DeploymentRequest.checklist_confirmations).joinedload(ChecklistConfirmation.item),
            # Every completed row checks its bookings for the "Time not booked" tag.
            selectinload(DeploymentRequest.crm_time_bookings),
        )
        # Ordered (in _search) before the offset/limit below, so an old open request
        # lands on page 1 rather than only being hoisted within the page it sat on.
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    # can_deploy is the same for every row (deploy-team membership doesn't depend on
    # which request it is — require_deploy_team_member() in app/auth.py). can_approve
    # does depend on the row (each request's own requester's team lead may differ), so
    # it's a function the template calls per-row rather than a single boolean — mirrors
    # can_approve_deployment_request() so the template hides buttons a click would 403 on.
    can_deploy = (
        current_user.role == UserRole.admin
        or current_user.machine_group_id == settings.task_api_deployable_machine_group_id
    )

    # Feeds the deploy-confirmation popup's read-only "Previous version" field
    # (request_list.html) — only meaningful for in_progress rows that will actually
    # use the Release Tracker (see _uses_release_tracker), but cheap enough to just
    # compute for every distinct (client_id, environment) pair actually on this page
    # rather than filtering further.
    previous_versions: dict[str, str | None] = {}
    for r in requests_:
        if r.status == RequestStatus.in_progress and _uses_release_tracker(r):
            key = f"{r.client_id}:{r.environment.value}"
            if key not in previous_versions:
                previous_versions[key] = current_version_for(db, r.client_id, r.environment)

    active_requests = (
        db.query(DeploymentRequest)
        .filter(DeploymentRequest.status.in_(ACTIVE_REQUEST_STATUSES_FOR_NOTIFICATIONS))
        .options(selectinload(DeploymentRequest.returns).joinedload(RequestReturn.returner))
        .order_by(DeploymentRequest.created_at.desc())
        .all()
    )
    active_requests_json = json.dumps(
        [
            {
                "id": r.id,
                "status": r.status.value,
                "requestType": r.request_type.value,
                "canApprove": can_approve_deployment_request(current_user, r),
                "isRequester": r.requested_by == current_user.id,
                "taskId": r.task_id or "",
                "client": r.client.name if r.client else "",
                "dumpSource": r.dump_source or "",
                "server": r.server or "",
                "returnReason": r.latest_return.reason if r.latest_return else "",
            }
            for r in active_requests
        ]
    )

    return templates.TemplateResponse(
        request,
        "request_list.html",
        {
            "current_user": current_user,
            "requests": requests_,
            "my_returned_requests": my_returned_requests,
            "status_labels": STATUS_LABELS,
            "RequestStatus": RequestStatus,
            "FINISHED_REQUEST_STATUSES": FINISHED_REQUEST_STATUSES,
            "RequestType": RequestType,
            # Only deployers get Start buttons, so only they need the pop-ups.
            "start_checklists": active_items_by_type(db, DUE_BEFORE_START) if can_deploy else {},
            "complete_checklists": active_items_by_type(db, DUE_BEFORE_COMPLETE) if can_deploy else {},
            "checklist_applies": checklist_applies,
            # Saved ticks per row, for pre-checking a pop-up's boxes — from the loaded
            # relationships, so no query per row.
            "ticked_ids": lambda r: ",".join(str(i) for i in sorted(counted_item_ids(r))),
            "request_type_labels": REQUEST_TYPE_LABELS,
            "status_tags": STATUS_TAGS,
            "can_approve_request": lambda r: can_approve_deployment_request(current_user, r),
            "can_resubmit_request": lambda r: can_resubmit_request(current_user, r),
            "can_delete_request": lambda r: can_delete_request(current_user, r),
            "can_edit_request": lambda r: can_edit_request(current_user, r),
            "can_deploy": can_deploy,
            "can_view_audit": can_view_checklist_audit(current_user),
            "uses_release_tracker": _uses_release_tracker,
            "previous_versions": previous_versions,
            "page": page,
            "page_size": page_size,
            "rows_auto": rows_auto,
            "rows_fit_cookie": ROWS_FIT_COOKIE,
            # What links and forms carry: nothing for Auto, so the next page measures too.
            "page_size_param": {} if rows_auto else {"page_size": page_size},
            "page_size_options": ALLOWED_REQUESTS_PAGE_SIZES,
            "total_pages": total_pages,
            "total_count": total_count,
            "active_requests_json": active_requests_json,
            "list_query": list_query,
            "list_params": list_query.params(),
        },
    )


_REQUEST_LABELS = {"type": REQUEST_TYPE_LABELS, "status": STATUS_LABELS}


def _search(query, list_query, ordering=None):
    return request_query.apply(query, list_query, _REQUEST_LABELS, ordering or _requests_ordering())


def _utc(value):
    return value.strftime("%Y-%m-%d %I:%M %p UTC") if value else ""


def _request_csv_row(r: DeploymentRequest) -> dict[str, str]:
    """One request as the Requests table shows it, column key -> text."""
    if r.request_type == RequestType.db_dump_restore:
        detail = f"{r.dump_source or '—'} → " + ("share with requestor" if r.share_with_requestor else (r.restore_source or "—"))
    elif r.request_type == RequestType.test_local:
        detail = r.git_branch or ""
    else:
        detail = f"{r.git_branch or '—'} || {r.commit_hash or '—'}"
    if r.environment:
        system = r.environment.value.capitalize()
    else:
        system = r.server or "" if r.request_type == RequestType.test_local else ""
    return {
        "type": REQUEST_TYPE_LABELS.get(r.request_type, r.request_type.value),
        "task-id": r.task_id or "",
        "module-name": r.module_name or "",
        "client": r.client.name if r.client else "",
        "system": system,
        "url": "" if r.request_type == RequestType.test_local else (r.effective_server or ""),
        "version": r.version or "",
        "branch-commit": detail,
        "changes": r.changes_description or "",
        "requested-by": r.requester.name if r.requester else "",
        "requested-at": _utc(r.created_at),
        "status": STATUS_LABELS.get(r.status, r.status.value),
        "deployed-at": _utc(r.finished_at) if r.status in FINISHED_REQUEST_STATUSES else "",
    }


@router.get("/requests/export.csv")
def export_requests_csv(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
):
    """The design's "Export to CSV": every request matching the page's search, filters
    and sort — all pages, the Returned-to-you rows included — in the columns the
    user has showing (`cols`, from the gear menu), in their order."""
    list_query = request_query.ListQuery.from_params(request.query_params)
    keys = [k for k in (request.query_params.get("cols") or "").split(",") if k in request_query.COLUMNS]
    keys = list(dict.fromkeys(keys)) or list(request_query.COLUMNS)
    rows = (
        _search(db.query(DeploymentRequest), list_query)
        .options(
            joinedload(DeploymentRequest.executions),
            # URL falls back to the client's own URLs (effective_server) — one query, not one per row.
            joinedload(DeploymentRequest.client).selectinload(Client.system_urls),
            joinedload(DeploymentRequest.requester),
        )
        .all()
    )
    values = [_request_csv_row(r) for r in rows]
    body = request_query.csv_text([[v[k] for k in keys] for v in values], keys)
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="deployment-requests.csv"'},
    )


def _uses_release_tracker(deployment_request: DeploymentRequest) -> bool:
    """Whether this request's deploy should go through the version-confirmation
    popup/ClientVersionStatus tracking at all. The Release Tracker only covers V12
    applications — a `standard` request against a V10 (or any other non-V12) client
    system has no current_version to collect, same as db_dump_restore/test_local."""
    if deployment_request.request_type != RequestType.standard:
        return False
    if not (deployment_request.client_id and deployment_request.environment):
        return False
    return (deployment_request.version or "").strip().lower() == "v12"


def _get_request_or_404(db: Session, request_id: int) -> DeploymentRequest:
    deployment_request = db.get(DeploymentRequest, request_id)
    if deployment_request is None:
        raise HTTPException(status_code=404, detail="Deployment request not found")
    return deployment_request


def _require_can_approve(current_user: User, deployment_request: DeploymentRequest) -> None:
    if not can_approve_deployment_request(current_user, deployment_request):
        raise HTTPException(
            status_code=403,
            detail="Only the requester's own team lead, an admin, or a user granted "
            "approval on all requests can approve/reject this request",
        )


@router.post("/requests/{request_id}/approve")
def approve_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    comment: str = Form(""),
):
    deployment_request = _get_request_or_404(db, request_id)
    _require_can_approve(current_user, deployment_request)
    if deployment_request.status != RequestStatus.pending_approval:
        raise HTTPException(status_code=409, detail="Request is not pending approval")

    db.add(
        Approval(
            request_id=request_id,
            approver_id=current_user.id,
            decision=ApprovalDecision.approved,
            decided_at=datetime.now(timezone.utc),
            comment=comment.strip() or None,
        )
    )
    deployment_request.status = RequestStatus.approved
    db.commit()
    toast.toast(request, f"Request #{request_id} approved")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


@router.post("/requests/{request_id}/reject")
def reject_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    comment: str = Form(""),
):
    deployment_request = _get_request_or_404(db, request_id)
    _require_can_approve(current_user, deployment_request)
    if deployment_request.status != RequestStatus.pending_approval:
        raise HTTPException(status_code=409, detail="Request is not pending approval")

    db.add(
        Approval(
            request_id=request_id,
            approver_id=current_user.id,
            decision=ApprovalDecision.rejected,
            decided_at=datetime.now(timezone.utc),
            comment=comment.strip() or None,
        )
    )
    deployment_request.status = RequestStatus.rejected
    db.commit()
    toast.toast(request, f"Request #{request_id} rejected")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


# A request can only be handed back from the two states where devops holds it.
RETURNABLE_REQUEST_STATUSES = (RequestStatus.approved, RequestStatus.in_progress)


@router.post("/requests/{request_id}/return")
def return_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member),
    reason: str = Form(""),
):
    """Hand a request back to its requester, with a reason.

    The fourth exit from the deploy queue, alongside Mark Deployed, Reject and
    leaving it to rot — which is what used to happen when the branch named on a
    request had been deleted. Distinct from Reject, which is the approval gate's
    verdict rather than a devops finding.
    """
    deployment_request = _get_request_or_404(db, request_id)
    if deployment_request.status not in RETURNABLE_REQUEST_STATUSES:
        raise HTTPException(status_code=409, detail="Only a request awaiting or under deployment can be returned")
    if not reason.strip():
        raise HTTPException(status_code=400, detail="A reason is required to return a request")

    returned_from = deployment_request.status
    db.add(
        RequestReturn(
            request_id=request_id,
            reason=reason.strip(),
            returned_by=current_user.id,
            returned_at=datetime.now(timezone.utc),
            returned_from=returned_from,
        )
    )
    if returned_from == RequestStatus.in_progress:
        # DeploymentExecution.request_id is unique — "a request can only ever be
        # claimed once" — so leaving the claim behind would make Start Deployment
        # fail on the constraint after the requester resubmits. The deployment did
        # not happen, and a dangling claim would also make current_executor report
        # a handler for a request nobody is handling. returned_from above keeps the
        # fact that it had been claimed.
        db.query(DeploymentExecution).filter_by(request_id=request_id).delete()
    deployment_request.status = RequestStatus.returned
    db.commit()
    toast.toast(request, f"Request #{request_id} returned to " + (deployment_request.requester.name if deployment_request.requester else "the requester"))
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


def _is_requester_or_admin(current_user: User, deployment_request: DeploymentRequest) -> bool:
    """The ownership half of can_resubmit_request (app/auth.py), with its status
    condition left out on purpose: resubmit_request/withdraw_request need to check who
    is asking before what state the request is in, or the 403-vs-409 split below would
    let anyone logged in fingerprint a `returned` request they have no business
    touching. Both callers only ever operate on `returned` requests, so gating the
    admin branch on can_manage_other_returns here is the same "return option only"
    scoping can_resubmit_request applies — no separate status check needed."""
    if current_user.id == deployment_request.requested_by:
        return True
    return current_user.role == UserRole.admin and current_user.can_manage_other_returns


@router.post("/requests/{request_id}/resubmit")
def resubmit_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
):
    deployment_request = _get_request_or_404(db, request_id)
    # Permission before status, deliberately: checking status first would let anyone
    # logged in — not just the requester — tell `returned` (409) apart from every other
    # status (403) on a request they have no business touching, without ever passing a
    # permission check. See _is_requester_or_admin above.
    if not _is_requester_or_admin(current_user, deployment_request):
        raise HTTPException(status_code=403, detail="Only the requester (or an admin) can resubmit this request")
    if deployment_request.status != RequestStatus.returned:
        raise HTTPException(status_code=409, detail="Only a returned request can be resubmitted")

    # Exactly where a new request of this type would start — a standard request goes
    # back through its team lead, since the branch changed and the original approval
    # was for something that no longer exists.
    deployment_request.status = initial_status_for(deployment_request.request_type)
    db.commit()
    toast.toast(request, f"Request #{request_id} resubmitted")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


@router.post("/requests/{request_id}/withdraw")
def withdraw_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    note: str = Form(""),
):
    """Abandon a returned request without destroying its history.

    Not a delete: by this point the request carries a return log, and deleting the
    row would hand the person with the strongest motive to erase an unflattering
    record the means to do it.

    The note is optional, unlike a return's reason: devops needs to know why every
    time, but a developer walking away from their own request doesn't owe anyone
    an explanation — the dialog just gives them somewhere to leave one if there is
    something worth saying (e.g. "no longer needed").
    """
    deployment_request = _get_request_or_404(db, request_id)
    # Permission before status — see resubmit_request above for why.
    if not _is_requester_or_admin(current_user, deployment_request):
        raise HTTPException(status_code=403, detail="Only the requester (or an admin) can withdraw this request")
    if deployment_request.status != RequestStatus.returned:
        raise HTTPException(status_code=409, detail="Only a returned request can be withdrawn")

    deployment_request.status = RequestStatus.withdrawn
    deployment_request.withdrawn_at = datetime.now(timezone.utc)
    deployment_request.withdrawn_by = current_user.id
    # Blank stored as None, not "" — an empty string would read as "they wrote
    # something" everywhere the template checks `if r.withdrawn_note`.
    deployment_request.withdrawn_note = note.strip() or None
    db.commit()
    toast.toast(request, f"Request #{request_id} withdrawn")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


def _refuse_if_checklist_incomplete(db: Session, deployment_request: DeploymentRequest, due: str) -> None:
    missing = missing_items(db, deployment_request, due)
    if missing:
        raise HTTPException(
            status_code=400,
            detail="Tick the checklist first — still open: " + "; ".join(item.label for item in missing),
        )


@router.post("/requests/{request_id}/checklist/{item_id}")
def tick_checklist_item(
    request_id: int,
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member),
    checked: str = Form("1"),
):
    """Saves one checklist tick the moment it's clicked (fetch from the pop-up), so
    closing the pop-up or a page reload loses nothing. Deliberately no manager.notify():
    a tick must not reload everyone else's queue."""
    deployment_request = _get_request_or_404(db, request_id)
    item = db.get(ChecklistItem, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Checklist term not found")
    try:
        set_tick(db, deployment_request, item, current_user, checked in ("1", "true", "on"), datetime.now(timezone.utc))
    except ChecklistError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    db.commit()
    required = required_items(db, deployment_request, item.due)
    ticked = counted_item_ids(deployment_request) & {i.id for i in required}
    return {"due": item.due, "ticked": len(ticked), "required": len(required), "done": len(ticked) == len(required)}


@router.post("/requests/{request_id}/start")
def start_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member),
):
    """The first half of execution tracking (project_plan.md Section 4/Phase 2, previously
    unsurfaced): a deploy-team member marks a request as picked up, moving it to
    `in_progress` so the requester sees "In Progress" instead of it just sitting at
    "Pending Deployment" with no sign anyone's working on it. Creates the
    DeploymentExecution row that deploy_request() below later completes."""
    deployment_request = _get_request_or_404(db, request_id)
    if deployment_request.status != RequestStatus.approved:
        raise HTTPException(status_code=409, detail="Request is not pending deployment")

    # After the permission and status checks so a rejected attempt says what it always
    # did; before the execution row so a 400 leaves nothing behind. Reads the ticks saved
    # so far (tick_checklist_item below) — the pop-up is not the gate.
    _refuse_if_checklist_incomplete(db, deployment_request, DUE_BEFORE_START)
    now = datetime.now(timezone.utc)
    db.add(
        DeploymentExecution(
            request_id=request_id,
            executed_by=current_user.id,
            claimed_at=now,
            started_at=now,
            status=ExecutionStatus.in_progress,
        )
    )
    deployment_request.status = RequestStatus.in_progress
    db.commit()
    toast.toast(request, f"Deployment for request #{request_id} started")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


logger = logging.getLogger(__name__)


def get_crm_provider_factory(settings: Settings = Depends(get_settings)) -> Callable[[], InHouseTaskSourceProvider]:
    """A factory, not a provider: building one raises when the CRM isn't configured, and
    that must surface as a failed booking, not as a 500 before Deployed even runs. Tests
    override this to swap in a fake CRM."""
    return lambda: crm_provider(settings)


def _book_time_safely(book, *args, **kwargs) -> str:
    """Run a booking and return the toast suffix. The request is already committed as
    completed when this runs, so nothing here may turn that into an error page."""
    try:
        outcome = book(*args, **kwargs)
    except Exception as exc:
        logger.exception("CRM time booking failed unexpectedly")
        return f" — time not booked: {exc}"
    return f" — {outcome.toast_suffix()}" if outcome else ""


@router.post("/requests/{request_id}/deploy")
def deploy_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member),
    # Only required/used for `standard` requests — see the Release Tracker design
    # doc. db_dump_restore/test_local requests don't carry a client+environment
    # pair, so this field is simply ignored for them (Form(None), not Form(...),
    # so their bare-submit button — which never sends this field — still works).
    current_version: str | None = Form(None),
    settings: Settings = Depends(get_settings),
    crm_provider_factory: Callable[[], InHouseTaskSourceProvider] = Depends(get_crm_provider_factory),
):
    deployment_request = _get_request_or_404(db, request_id)
    if deployment_request.status != RequestStatus.in_progress:
        raise HTTPException(status_code=409, detail="Request has not been started yet")
    # Terms that can only be done once the work has run ("after restoration…", "smoke
    # test…") gate this step rather than Start.
    _refuse_if_checklist_incomplete(db, deployment_request, DUE_BEFORE_COMPLETE)

    # A `standard` request created via the older intake-skill `pending_intake` path can
    # still have a null client_id/environment (both columns are nullable specifically to
    # allow that) — ClientVersionStatus.client_id is NOT NULL, so treat such a row like a
    # non-standard request here: no current_version requirement, no record. Same for any
    # non-V12 request — see _uses_release_tracker().
    uses_release_tracker = _uses_release_tracker(deployment_request)

    if uses_release_tracker:
        current_version = (current_version or "").strip()
        if not current_version:
            raise HTTPException(status_code=400, detail="Current version is required.")

    # Updates the row start_request() above created — DeploymentExecution.request_id is
    # unique-per-request (app/models/deployment_execution.py), so this is always exactly
    # one row, not a new insert. Deliberately not restricted to whoever ran start_request:
    # any deploy-team member may mark it deployed, same "membership, not a personal claim
    # lock" model the rest of this router already uses (see require_deploy_team_member).
    execution = db.query(DeploymentExecution).filter_by(request_id=request_id).one()
    execution.completed_at = datetime.now(timezone.utc)
    execution.status = ExecutionStatus.completed
    deployment_request.status = RequestStatus.completed

    if uses_release_tracker:
        record_client_deploy(
            db,
            client_id=deployment_request.client_id,
            environment=deployment_request.environment,
            current_version=current_version,
            recorded_by=current_user.id,
            deployment_request_id=deployment_request.id,
        )

    db.commit()
    # After the commit: the completion stands whatever the CRM does. Booked for whoever
    # clicked Deployed (decided with the user), for Start → Deployed.
    booking_note = _book_time_safely(
        book_request_time, db, deployment_request, booked_for_id=current_user.id,
        provider_factory=crm_provider_factory, settings=settings,
    )
    toast.toast(request, f"Request #{request_id} marked as deployed — " + ("history and release tracker updated" if uses_release_tracker else "history updated") + booking_note)
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


@router.post("/requests/{request_id}/crm-time/retry")
def retry_crm_time(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_deploy_team_member),
    settings: Settings = Depends(get_settings),
    crm_provider_factory: Callable[[], InHouseTaskSourceProvider] = Depends(get_crm_provider_factory),
):
    """Retry / Book anyway for a completed request's unbooked time. Still booked for whoever
    clicked Deployed, not whoever clicks Retry."""
    deployment_request = _get_request_or_404(db, request_id)
    if deployment_request.status != RequestStatus.completed or not deployment_request.unbooked_crm_time_bookings:
        raise HTTPException(status_code=409, detail="Nothing to book for this request")
    note = _book_time_safely(
        retry_request_time, db, deployment_request, provider_factory=crm_provider_factory, settings=settings
    )
    fallback = " — nothing to book" if settings.task_api_time_booking_path else " — time booking is switched off"
    toast.toast(request, f"Request #{request_id}" + (note or fallback))
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


def _edit_request_context(
    db: Session, current_user: User, deployment_request: DeploymentRequest, error: str | None = None
) -> dict:
    """Context for request_edit.html, which branches on deployment_request.request_type
    and renders that type's own creation-form field block (see create_request/
    create_db_dump_restore_request/create_test_local_request above). The `standard`-only
    lookups below (deployable tasks, clients) are skipped for the other two types — they
    don't use those fields, and building them would just be wasted queries."""
    base_context = {
        "current_user": current_user,
        "deployment_request": deployment_request,
        "error": error,
    }

    if deployment_request.request_type == RequestType.test_local:
        return {**base_context, "test_local_server_suggestions": TEST_LOCAL_SERVER_SUGGESTIONS}

    if deployment_request.request_type == RequestType.db_dump_restore:
        return base_context

    # Old requests reach this column through the one-off `backfill-crm-orders` command;
    # one that couldn't be mapped has none, and simply opens with an empty picker.
    original_positions = [
        db.get(CrmOrderPosition, position_id) for position_id in _parse_id_list(deployment_request.crm_position_ids)
    ]
    original_positions = [position for position in original_positions if position is not None]

    # The picker needs both: every position on offer (so the requester can still swap in
    # a different one, same as on creation) and whichever originally-selected positions
    # aren't on offer anymore (order closed since, say) so they still show up as selected
    # instead of silently vanishing — _validate_standard_request_fields() accepts those
    # stored ids on save for the same reason.
    combined_by_id = {position.id: position for position in pickable_positions_query(db).all()}
    for position in original_positions:
        combined_by_id.setdefault(position.id, position)

    # Same "still show it if it's the original selection" rule as combined_by_id above,
    # for the Client dropdown: an active clients list, plus this request's own client
    # even if it's since been deactivated (app/routers/clients.py) — so editing an old
    # request never makes its own client silently vanish from the picker.
    clients = db.query(Client).filter(Client.is_active).order_by(Client.name).all()
    if deployment_request.client is not None and not deployment_request.client.is_active:
        clients = sorted([*clients, deployment_request.client], key=lambda c: c.name)

    return {
        "current_user": current_user,
        "deployment_request": deployment_request,
        "clients": clients,
        "positions": list(combined_by_id.values()),
        "initial_selected_tasks": [
            {"id": position.id, "clientName": position.client_name or "", "label": position.label}
            for position in original_positions
        ],
        "new_client_value": NEW_CLIENT_VALUE,
        "environments": list(DeploymentEnvironment),
        "client_system_urls": db.query(ClientSystemUrl).all(),
        "error": error,
    }


@router.get("/requests/{request_id}/edit")
def edit_request_form(
    request_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
):
    deployment_request = _get_request_or_404(db, request_id)
    if not can_edit_request(current_user, deployment_request):
        raise HTTPException(status_code=403, detail="You don't have permission to edit this request")
    context = _edit_request_context(db, current_user, deployment_request)
    return templates.TemplateResponse(request, "request_edit.html", context)


@router.post("/requests/{request_id}/edit")
def edit_request(
    request_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
    # `standard`-only fields — Form(None)/Form("") rather than Form(...), because a
    # test_local/db_dump_restore POST never submits these (request_edit.html only
    # renders the field block for the request's own type) and a required Form() would
    # 422 before validation ever gets a chance to dispatch on request_type below.
    crm_position_ids: str | None = Form(None),
    client_id: str | None = Form(None),
    new_client_name: str = Form(""),
    environment: DeploymentEnvironment | None = Form(None),
    git_branch: str | None = Form(None),
    commit_hash: str | None = Form(None),
    version: str | None = Form(None),
    changes_description: str = Form(""),
    server: str | None = Form(None),
    # `db_dump_restore`-only fields.
    dump_source: str | None = Form(None),
    restore_source: str | None = Form(None),
    share_with_requestor: bool = Form(False),
):
    """Lets the original requester (or an admin) fix up a request before it's out of its
    type's editable window (can_edit_request() in app/auth.py) — `standard` up to a team
    lead's decision, `test_local`/`db_dump_restore` up to a deploy-team member pressing
    Start. request_edit.html renders the one field block matching the request's own
    request_type, and validation below dispatches on that SAME stored request_type —
    never on which fields happen to be present in the POST body, so a crafted POST
    carrying another type's fields can't smuggle a request_type change through."""
    deployment_request = _get_request_or_404(db, request_id)
    if not can_edit_request(current_user, deployment_request):
        raise HTTPException(status_code=403, detail="You don't have permission to edit this request")

    def rerender(error: str):
        context = _edit_request_context(db, current_user, deployment_request, error=error)
        return templates.TemplateResponse(request, "request_edit.html", context, status_code=400)

    if deployment_request.request_type == RequestType.test_local:
        result = _validate_test_local_fields(server, git_branch, version)
        if isinstance(result, str):
            return rerender(result)
        deployment_request.server = result.server
        deployment_request.git_branch = result.git_branch
        deployment_request.version = result.version
        deployment_request.changes_description = changes_description.strip() or None

    elif deployment_request.request_type == RequestType.db_dump_restore:
        result = _validate_db_dump_restore_fields(dump_source, version, restore_source, share_with_requestor)
        if isinstance(result, str):
            return rerender(result)
        deployment_request.dump_source = result.dump_source
        deployment_request.version = result.version
        deployment_request.restore_source = result.restore_source
        deployment_request.share_with_requestor = result.share_with_requestor

    else:
        result = _validate_standard_request_fields(
            db,
            crm_position_ids,
            client_id,
            new_client_name,
            git_branch or "",
            commit_hash or "",
            version or "",
            already_stored_ids=frozenset(_parse_id_list(deployment_request.crm_position_ids)),
        )
        if isinstance(result, str):
            return rerender(result)
        if environment is None:
            return rerender('Select a system.')

        deployment_request.task_id = result.combined_task_id
        deployment_request.module_name = result.combined_module_name
        deployment_request.crm_position_ids = ",".join(str(position.id) for position in result.positions)
        deployment_request.client_id = result.client.id
        deployment_request.environment = environment
        deployment_request.server = (server or "").strip() or None
        deployment_request.git_branch = result.git_branch
        deployment_request.commit_hash = result.commit_hash
        deployment_request.version = result.version
        deployment_request.changes_description = changes_description.strip() or None

    db.commit()
    toast.toast(request, f"Request #{request_id} updated")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)


@router.post("/requests/{request_id}/delete")
def delete_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_login),
):
    """Lets the original requester (or an admin) undo a mistaken submission — only while
    it's still in DELETABLE_REQUEST_STATUSES (can_delete_request() in app/auth.py); once
    a deploy-team member has actually started executing it, this 403s instead."""
    deployment_request = _get_request_or_404(db, request_id)
    if not can_delete_request(current_user, deployment_request):
        raise HTTPException(status_code=403, detail="You don't have permission to delete this request")

    # Approval rows have a plain FK to this request (no cascade) — delete those first,
    # or the DB rejects the delete. No DeploymentExecution row can exist here: a request
    # that was ever claimed/in_progress is either still there (not in
    # DELETABLE_REQUEST_STATUSES) or was returned from there, and returning deletes its
    # execution row (see the return route) before handing status back to the requester —
    # so nothing reaching this point, resubmitted or not, has an execution row left to
    # clear. (A request that HAS been returned is refused above regardless of status,
    # for the request_returns log, not this.)
    for approval in list(deployment_request.approvals):
        db.delete(approval)
    db.delete(deployment_request)
    db.commit()
    toast.toast(request, f"Request #{request_id} deleted")
    manager.notify()
    return RedirectResponse(url="/requests", status_code=303)
