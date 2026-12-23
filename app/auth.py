"""Session-cookie login: password hashing, current-user resolution, and role guards.

Deliberately simple for an internal tool — no OAuth/SSO, no JWT, no "remember me": a
signed session cookie (Starlette's SessionMiddleware, wired in app/main.py) holding just
`user_id`. Login access itself is opt-in per user, granted by an admin (app/routers/admin.py)
or bootstrapped via `python -m app.cli create-admin` — most CRM-synced employees have no
password set and simply can't log in.
"""

import bcrypt
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database import get_db
from app.models.deployment_request import (
    DELETABLE_REQUEST_STATUSES,
    EDITABLE_REQUEST_STATUSES,
    RequestStatus,
    RequestType,
)
from app.models.user import User, UserRole

SESSION_USER_ID_KEY = "user_id"

# Paths a logged-in-but-must-change-password user is still allowed to hit, so the forced
# redirect in require_login() below doesn't loop them out of the one place they can
# actually fix it (or log out and try a different account).
PASSWORD_CHANGE_EXEMPT_PATHS = {"/change-password", "/logout"}


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


class NotAuthenticatedError(Exception):
    """Raised by require_login() when there's no valid session, or the user must change
    their password first — caught by the exception handler registered in app/main.py,
    which redirects to `redirect_to` (a raised HTTPException can't itself carry a
    redirect, so a plain exception + handler is how this app does it)."""

    def __init__(self, redirect_to: str = "/login"):
        self.redirect_to = redirect_to


def require_login(request: Request, db: Session = Depends(get_db)) -> User:
    user_id = request.session.get(SESSION_USER_ID_KEY)
    if user_id is None:
        raise NotAuthenticatedError("/login")

    user = db.get(User, user_id)
    if user is None or user.password_hash is None:
        # Account was deleted, or login access was revoked, since the cookie was issued.
        request.session.clear()
        raise NotAuthenticatedError("/login")

    if user.must_change_password and request.url.path not in PASSWORD_CHANGE_EXEMPT_PATHS:
        raise NotAuthenticatedError("/change-password")

    return user


def require_admin(current_user: User = Depends(require_login)) -> User:
    if current_user.role != UserRole.admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


def require_admin_or_devops(current_user: User = Depends(require_login)) -> User:
    if current_user.role not in (UserRole.admin, UserRole.devops):
        raise HTTPException(status_code=403, detail="Admin or DevOps access required")
    return current_user


# Alias used by the Seeder Collection tab (app/routers/seeder_collection.py) — same
# admin-or-devops gate as require_admin_or_devops above (used by app/routers/clients.py);
# kept as a separate name since that's what seeder_collection.py already depends on.
require_devops = require_admin_or_devops


def can_access_management(user: User) -> bool:
    """Admins always; anyone else only with the per-user switch (User.can_access_management)."""
    return user.role == UserRole.admin or user.can_access_management


def require_management(current_user: User = Depends(require_login)) -> User:
    if not can_access_management(current_user):
        raise HTTPException(status_code=403, detail="Management access required")
    return current_user


def can_view_checklist_audit(user: User) -> bool:
    """Admins always; anyone else only with the per-user switch. Deliberately not tied to
    role or deploy-team membership — the audit is granted, not inherited."""
    return user.role == UserRole.admin or user.can_view_checklist_audit


def _is_deploy_team_member(user: User, settings: Settings) -> bool:
    # The whole app is already scoped to this one team's deploy tasks (deployable-tasks
    # only ever pulls hall/machine-group task_api_deployable_hall_id /
    # task_api_deployable_machine_group_id — see task_source.py), so "belongs to the
    # team" is exactly this same machine_group_id, reused rather than re-hardcoded.
    return user.machine_group_id == settings.task_api_deployable_machine_group_id


def can_approve_deployment_request(current_user: User, deployment_request) -> bool:
    """Whether current_user may approve/reject this specific request: a team_lead or
    admin who belongs to the *requester's own team* — not the deploy team
    (MG-00013/"Team Rajib", see require_deploy_team_member below). Those are two
    different axes on purpose: Team Rajib is who actually executes every deployment
    regardless of who requested it, but each team's own lead is who signs off on their
    own team's requests — a lead from an unrelated team has no business approving here.

    Deliberately checked by role + shared machine_group_id, not by looking up
    Team.leader_user_id: that field is only ever backfilled by sync_team_leads() at sync
    time, and is left unset if that sync ran before the team itself existed locally (see
    sync_team_leads()'s docstring) — a real gap, not hypothetical, confirmed by finding a
    team lead correctly promoted to `team_lead` whose own Team.leader_user_id was still
    NULL. Matching on machine_group_id directly is self-healing across re-syncs instead
    of depending on that one field having been populated in the right order.

    User.can_approve_all_requests lifts the same-team rule: the company gave a
    particular team lead sign-off on every team's requests. It's granted per user on
    /admin/users rather than inherited from a role — and it governs admins too, who
    without it sign off on their own team's requests only (the user asked for the switch
    to be editable on admin rows; migration c6f2a9d4e1b7 kept existing admins switched on).
    """
    if current_user.can_approve_all_requests:
        return True
    if current_user.role not in (UserRole.team_lead, UserRole.admin):
        return False
    requester = deployment_request.requester
    if requester is None or requester.machine_group_id is None:
        return False
    return current_user.machine_group_id == requester.machine_group_id


def can_delete_request(current_user: User, deployment_request) -> bool:
    """Whether current_user may delete this specific request: an admin, or the original
    requester — and only while it's still in DELETABLE_REQUEST_STATUSES (app/models/
    deployment_request.py). Once a deploy team member has actually started executing it
    (in_progress) or it's reached a terminal state (completed/failed/rolled_back), it's
    execution history, not a mistake to undo — deleting it would silently break the
    audit trail this tool exists for, so neither an admin nor the requester can at that
    point (there's no override; if a real correction is needed once execution has
    started, that's an operational conversation, not a delete button).

    Same reasoning rules out a request that has ever been returned, regardless of its
    current status: `returned` is deliberately left out of DELETABLE_REQUEST_STATUSES,
    but a returned request doesn't stay returned — Resubmit moves it back to
    pending_approval or approved, both of which ARE deletable, and it can end up
    rejected from there too. By then it still carries its request_returns log, which
    is the whole point of the feature (a team lead's view of why it kept coming back),
    and the FK from request_returns has no ondelete/cascade — deleting the row would
    either destroy that log or, in production, just 500 with an IntegrityError and
    leave the request permanently stuck undeletable. So checked first, independent of
    status."""
    if deployment_request.returns:
        return False
    if deployment_request.status not in DELETABLE_REQUEST_STATUSES:
        return False
    if current_user.role == UserRole.admin:
        return True
    return current_user.id == deployment_request.requested_by


def can_edit_request(current_user: User, deployment_request) -> bool:
    """Whether current_user may edit this specific request: an admin, or the original
    requester — and only while it's in its type's editable window.

    request_edit.html is type-aware now (it branches on request_type and renders that
    type's own creation-form fields), so the two non-`standard` types get their own
    window here instead of the old blanket "never editable" rule:

    - `standard`: still exactly EDITABLE_REQUEST_STATUSES (app/models/deployment_request.py).
      Once a team lead has actually decided on it (approved or rejected) it's a recorded
      decision, not a draft — the same "no override" stance can_delete_request takes once
      execution has started. `returned` is in EDITABLE_REQUEST_STATUSES for exactly this
      case: it's the one pre-decision window reopened after a return, so the requester can
      fix whatever devops flagged before resubmitting.
    - `test_local` / `db_dump_restore`: editable while `approved` or `returned`. These two
      types skip the approval gate entirely and are CREATED straight into `approved`
      (initial_status_for() in app/models/deployment_request.py) — for them `approved`
      is just "not yet acted on", not a team lead's decision, so it doesn't carry the same
      "recorded decision" weight it does for `standard`. The window closes at
      `in_progress`: once a deploy-team member has pressed Start they are deploying what
      they read on the request, so editing underneath them would be wrong — Return
      (can_resubmit_request) is the way back from there, not a silent in-place edit.
    """
    if deployment_request.request_type == RequestType.standard:
        if deployment_request.status not in EDITABLE_REQUEST_STATUSES:
            return False
    elif deployment_request.status not in (RequestStatus.approved, RequestStatus.returned):
        return False
    if current_user.id == deployment_request.requested_by:
        return True
    if deployment_request.status == RequestStatus.returned:
        # Scoped to `returned` specifically, per the user: an admin's blanket edit
        # override on every OTHER editable status (pending_approval, etc.) is
        # untouched — this is about editing someone else's request *after a
        # return*, which implies the admin has verified whatever devops flagged is
        # actually fixed. User.can_manage_other_returns (checkbox on /admin/users,
        # default off) is what an admin opts into for that. Without it they're
        # treated exactly like any other non-owner, same as devops already is —
        # the row stays fully visible in the queue either way (see list_requests()),
        # this only concerns whether the Edit control does anything for them.
        return current_user.role == UserRole.admin and current_user.can_manage_other_returns
    return current_user.role == UserRole.admin


def can_resubmit_request(current_user: User, deployment_request) -> bool:
    """Whether current_user may push a returned request back into the queue: the
    original requester, or an admin who has opted in via
    User.can_manage_other_returns (see the same gate in can_edit_request above).
    Resubmission is deliberately a separate act from saving an edit — correcting
    a typo should not silently re-enter the deploy queue."""
    if deployment_request.status != RequestStatus.returned:
        return False
    if current_user.id == deployment_request.requested_by:
        return True
    return current_user.role == UserRole.admin and current_user.can_manage_other_returns


def can_edit_client_version_status(current_user: User, row, environment) -> bool:
    """Whether current_user may correct row's `{environment}_current_version`
    — checked PER COLUMN, not per row: a user who only ever confirmed this
    client's Test deploy can fix Test but not Live on the same row, and vice
    versa. Admins and devops can edit either, on any row."""
    if current_user.role in (UserRole.admin, UserRole.devops):
        return True
    recorded_by = getattr(row, f"{environment.value}_recorded_by")
    return current_user.id == recorded_by


def can_deploy(user: User, settings: Settings) -> bool:
    return user.role == UserRole.admin or _is_deploy_team_member(user, settings)


def require_deploy_team_member(
    current_user: User = Depends(require_login), settings: Settings = Depends(get_settings)
) -> User:
    """Only an admin, or a member of the deploy team (MG-00013 / "Team Rajib" today, via
    `task_api_deployable_machine_group_id`), may mark a request deployed."""
    if can_deploy(current_user, settings):
        return current_user
    raise HTTPException(status_code=403, detail="Only a member of the deploy team (or an admin) can deploy")
