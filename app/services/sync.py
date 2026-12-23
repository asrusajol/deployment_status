"""Sync local mirror tables from the in-house CRM API (project_plan.md, Section 6).

Run on-demand today via `python -m app.cli sync-users` / `sync-teams` — `sync-users`
chains sync_users() -> sync_user_contacts() -> sync_team_leads() to fully populate the
User table from all three CRM endpoints (Machines, general Users, supervisor Users) in
one command. Wiring this into an APScheduler daily job is still open — project_plan.md,
Section 11 (Phase 3).
"""

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.bitbucket_main_branch_status import BitbucketMainBranchStatus
from app.models.client import Client
from app.models.crm_order import FINISHED_OPERATION_STATUSES, CrmOrder, CrmOrderPosition
from app.models.deployable_task import DeployableTask
from app.models.deployment_request import DeploymentRequest
from app.models.team import Team
from app.models.user import User, UserRole
from app.services.task_source import CrmOrderInfo, TaskSourceProvider


@dataclass
class SyncResult:
    created: int
    updated: int

    @property
    def total(self) -> int:
        return self.created + self.updated


def sync_users(db: Session, provider: TaskSourceProvider) -> SyncResult:
    """Upsert every active user/employee from the CRM API into the local User table.

    Matches on source_system_id (the CRM's custom_id) rather than name or email —
    names aren't guaranteed unique, and email isn't in this feed at all (Section 6).
    New local users default to the `developer` role; this function never changes an
    existing user's role — see sync_team_leads() below for the one thing that does.
    """
    synced_at = datetime.now(timezone.utc)
    created = updated = 0

    for info in provider.list_users():
        user = db.query(User).filter(User.source_system_id == info.source_system_id).one_or_none()
        if user is None:
            user = User(source_system_id=info.source_system_id, role=UserRole.developer)
            db.add(user)
            created += 1
        else:
            updated += 1

        user.name = info.name
        user.machine_group_id = info.machine_group_id
        user.crm_machine_id = info.crm_machine_id
        user.last_synced_at = synced_at
        if info.email:
            user.email = info.email

    db.commit()
    return SyncResult(created=created, updated=updated)


def sync_teams(db: Session, provider: TaskSourceProvider) -> SyncResult:
    """Upsert every team/machine-group from the CRM API into the local Team table.

    Matches on `id` directly (the CRM's own MachineGroups.id) rather than a separate
    source_system_id lookup, since Team.id *is* that id by design — see app/models/team.py.
    """
    synced_at = datetime.now(timezone.utc)
    created = updated = 0

    for info in provider.list_teams():
        team = db.get(Team, info.id)
        if team is None:
            team = Team(id=info.id)
            db.add(team)
            created += 1
        else:
            updated += 1

        team.source_system_id = info.source_system_id
        team.name = info.name
        team.last_synced_at = synced_at

    db.commit()
    return SyncResult(created=created, updated=updated)


def sync_clients(db: Session, provider: TaskSourceProvider) -> SyncResult:
    """Upsert every active customer from the CRM API into the local Client table.

    Matches on source_system_id (the CRM's custom_id) first, same as sync_users()/
    sync_teams(). Falls back to matching by name for a row with no source_system_id
    yet — `Client.name` is unique, and a client can already exist locally, hand-created
    via the "+ Add new client" flow on the request form (app/routers/dashboard.py)
    before this sync ever ran against it; without this fallback the insert below would
    violate that uniqueness instead of adopting the existing row.
    """
    synced_at = datetime.now(timezone.utc)
    created = updated = 0

    for info in provider.list_clients():
        client = db.query(Client).filter(Client.source_system_id == info.source_system_id).one_or_none()
        if client is None:
            client = db.query(Client).filter(Client.name == info.name).one_or_none()
        if client is None:
            client = Client(source_system_id=info.source_system_id)
            db.add(client)
            created += 1
        else:
            updated += 1

        client.source_system_id = info.source_system_id
        client.name = info.name
        client.last_synced_at = synced_at

    db.commit()
    return SyncResult(created=created, updated=updated)


@dataclass
class TeamLeadSyncResult:
    matched: int
    promoted: int


def sync_team_leads(db: Session, provider: TaskSourceProvider) -> TeamLeadSyncResult:
    """Promote users in the CRM's "Team Leads" userGroup to `team_lead`, and record each
    one as their own team's leader.

    Matches by source_system_id (custom_id) against users already synced from Machines
    via sync_users() — run this after sync_users(), not standalone: a team lead with no
    matching Machine-derived user is intentionally skipped rather than creating a new
    user from this feed alone (the CRM's Users feed includes non-factory staff who were
    never part of the Machines roster in the first place, e.g. admins, sales).

    Only ever promotes `developer` -> `team_lead`, never demotes — same "don't overwrite
    a role downward" rule as sync_users(), whether the existing role came from a manual
    assignment or an earlier run of this same function. Also backfills email/username,
    since the Machines feed doesn't carry either.

    Also sets Team.leader_user_id for the team the lead's own machine_group_id (already
    populated by sync_users(), from the same Machines record) resolves to — run this after
    sync_teams() too, or the team may not exist locally yet to attach a leader to (skipped
    rather than created, same reasoning as an unmatched user above).
    """
    leads_by_custom_id = {lead.source_system_id: lead for lead in provider.list_team_leads()}
    if not leads_by_custom_id:
        return TeamLeadSyncResult(matched=0, promoted=0)

    matched_users = db.query(User).filter(User.source_system_id.in_(leads_by_custom_id.keys())).all()
    promoted = 0
    for user in matched_users:
        lead = leads_by_custom_id[user.source_system_id]
        if lead.email:
            user.email = lead.email
        if lead.username:
            user.username = lead.username
        if user.role == UserRole.developer:
            user.role = UserRole.team_lead
            promoted += 1
        if user.machine_group_id is not None:
            team = db.get(Team, user.machine_group_id)
            if team is not None:
                team.leader_user_id = user.id

    db.commit()
    return TeamLeadSyncResult(matched=len(matched_users), promoted=promoted)


@dataclass
class ContactSyncResult:
    matched: int
    backfilled: int


def sync_user_contacts(db: Session, provider: TaskSourceProvider) -> ContactSyncResult:
    """Backfill email/username for every active user from the CRM's general Users feed.

    Unlike sync_team_leads(), this covers everyone — developers, QA, DevOps, team leads
    alike — not just supervisors, since Machines carries neither field for anyone.
    Never touches role; that's exclusively sync_team_leads()'s job. Same skip-if-unmatched
    reasoning as sync_team_leads() applies here too.
    """
    contacts_by_custom_id = {c.source_system_id: c for c in provider.list_user_contacts()}
    if not contacts_by_custom_id:
        return ContactSyncResult(matched=0, backfilled=0)

    matched_users = db.query(User).filter(User.source_system_id.in_(contacts_by_custom_id.keys())).all()
    backfilled = 0
    for user in matched_users:
        contact = contacts_by_custom_id[user.source_system_id]
        # Not counted as `changed`: that number is reported as "email/username updated".
        user.crm_user_id = contact.crm_user_id
        changed = False
        if contact.email and user.email != contact.email:
            user.email = contact.email
            changed = True
        if contact.username and user.username != contact.username:
            user.username = contact.username
            changed = True
        if changed:
            backfilled += 1

    db.commit()
    return ContactSyncResult(matched=len(matched_users), backfilled=backfilled)


def _parse_due_date(value: str | None):
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


@dataclass
class DeployableTaskSyncResult:
    created: int
    updated: int

    @property
    def total(self) -> int:
        return self.created + self.updated


def sync_deployable_tasks(db: Session, provider: TaskSourceProvider) -> DeployableTaskSyncResult:
    """Upsert currently-PLANNED "Deployment Test system"/"Deployment Live System" operations,
    keyed by the CRM's own operation id.

    Sourced from /get-orders, a flat list with no gate/readiness concept (see
    DeployableTaskInfo in task_source.py) — this just mirrors what's currently PLANNED,
    matching the established never-delete upsert pattern used by the other sync_*()
    functions (project_plan.md, Section 12).
    """
    synced_at = datetime.now(timezone.utc)
    created = updated = 0

    for info in provider.list_deployable_tasks():
        task = db.get(DeployableTask, info.operation_id)
        if task is None:
            task = DeployableTask(id=info.operation_id)
            db.add(task)
            created += 1
        else:
            updated += 1

        task.order_id = info.order_id
        task.task_id = info.task_id
        task.order_name = info.order_name
        task.client_name = info.client_name
        task.item_custom_id = info.item_custom_id
        task.item_name = info.item_name
        task.pos_id = info.pos_id
        task.target = info.target
        task.target_status = info.target_status
        task.assigned_developer_custom_id = info.assigned_developer_custom_id
        task.assigned_developer_name = info.assigned_developer_name
        task.due_date = _parse_due_date(info.due_date)
        task.last_synced_at = synced_at

    db.commit()
    return DeployableTaskSyncResult(created=created, updated=updated)


@dataclass
class CrmOrderSyncResult:
    created: int
    updated: int
    closed: int
    total_reported: int  # the CRM's own @total — compare against PlanVisu's "Orders(N)"
    complete: bool
    # Set when the task/project lookup after the sync failed. The orders themselves are
    # synced either way; the unchecked ones are simply looked up again next run.
    project_lookup_error: str | None = None

    @property
    def open_count(self) -> int:
        return self.created + self.updated


def upsert_crm_order(db: Session, info: CrmOrderInfo, now: datetime) -> bool:
    """Insert or update one order and all its positions; returns True if it was new.

    Shared by sync_crm_orders() and the one-off backfill_crm_orders(). Positions that are
    in the database but not in `info` are marked inactive, never deleted — a request may
    point at them. A closed order in `info` keeps any closed_at it already had, so a
    re-run doesn't move the date.
    """
    order = db.get(CrmOrder, info.id)
    created = order is None
    if created:
        order = CrmOrder(id=info.id, first_seen_at=now)
        db.add(order)

    if created or (order.source_type, order.source_id) != (info.source_type, info.source_id):
        # A new order, or one now pointing at a different task: its project must be (re)looked up.
        order.project_checked_at = None
    order.custom_id = info.custom_id
    order.name = info.name
    order.customer_crm_id = info.customer_crm_id
    order.customer_name = info.customer_name
    order.source_type = info.source_type
    order.source_id = info.source_id
    if info.is_closed:
        order.is_closed = True
        order.closed_at = order.closed_at or now
    else:
        order.is_closed = False
        order.closed_at = None
    order.last_synced_at = now

    existing = {position.id: position for position in order.positions}
    for position_info in info.positions:
        position = existing.pop(position_info.id, None)
        if position is None:
            position = CrmOrderPosition(id=position_info.id)
            order.positions.append(position)
        position.pos = position_info.pos
        position.item_crm_id = position_info.item_crm_id
        position.item_custom_id = position_info.item_custom_id
        position.item_name = position_info.item_name
        position.quantity = position_info.quantity
        position.due_date = _parse_due_date(position_info.due_date)
        position.status = position_info.status
        position.status_plan = position_info.status_plan
        position.operations = position_info.operations
        position.is_finished = bool(position_info.operations) and all(
            operation.get("status") in FINISHED_OPERATION_STATUSES for operation in position_info.operations
        )
        position.is_active = True
        position.last_synced_at = now
    for dropped in existing.values():
        dropped.is_active = False
    return created


# The PHP class the CRM stores in prod_orders.source_type for orders created from a task
# (ProdOrderSourceType::TASK = Task::class) — source_id is then the task's id.
CRM_TASK_SOURCE_TYPE = "App\\Models\\TaskVisu\\Task"


def resolve_order_projects(db: Session, provider: TaskSourceProvider, orders: list[CrmOrder], now: datetime) -> None:
    """Look up each order's task and project in the CRM and store them on the order
    (docs/superpowers/specs/2026-12-13-crm-time-booking-design.md). Raises if the CRM
    lookup fails, leaving the orders untouched; the caller commits."""
    if not orders:
        return
    found = provider.lookup_order_projects(
        {order.id: order.source_id if order.source_type == CRM_TASK_SOURCE_TYPE else None for order in orders}
    )
    for order in orders:
        info = found.get(order.id)
        if info is None:
            continue
        order.task_custom_id = info.task_custom_id
        order.project_crm_id = info.project_crm_id
        order.project_custom_id = info.project_custom_id
        order.project_checked_at = now


def sync_crm_orders(db: Session, provider: TaskSourceProvider) -> CrmOrderSyncResult:
    """Mirror every open CRM order (all teams) and its positions from /planvisu/orders/list.

    Orders we hold that aren't in the fetch are marked closed — but ONLY when the fetch
    was complete (every one of the CRM's @total orders seen). A run cut short by a
    timeout, a 500 or a short page must never close an order that is still open: the
    old deployable-tasks sync's opposite failure (it never closed anything, so all 208
    of its rows still said PLANNED) is what this import replaces, and closing too
    eagerly would be just as wrong.

    The fetch happens before any write and everything commits once at the end, so a
    failing CRM leaves the tables exactly as they were.
    """
    fetch = provider.list_orders()
    now = datetime.now(timezone.utc)
    created = updated = closed = 0
    try:
        for info in fetch.orders:
            if upsert_crm_order(db, info, now):
                created += 1
            else:
                updated += 1

        if fetch.complete:
            fetched_ids = {info.id for info in fetch.orders}
            for order in db.query(CrmOrder).filter(CrmOrder.is_closed.is_(False)).all():
                if order.id not in fetched_ids:
                    order.is_closed = True
                    order.closed_at = now
                    closed += 1
        db.commit()
    except Exception:
        db.rollback()
        raise

    # After the orders commit, never inside it: a failing lookup must not undo the sync.
    project_lookup_error = None
    unchecked = (
        db.query(CrmOrder).filter(CrmOrder.is_closed.is_(False), CrmOrder.project_checked_at.is_(None)).all()
    )
    try:
        resolve_order_projects(db, provider, unchecked, now)
        db.commit()
    except Exception as exc:
        db.rollback()
        project_lookup_error = f"{type(exc).__name__}: {exc}"

    return CrmOrderSyncResult(
        created=created, updated=updated, closed=closed, total_reported=fetch.total, complete=fetch.complete,
        project_lookup_error=project_lookup_error,
    )


@dataclass
class BackfillResult:
    orders_imported: int
    requests_updated: int
    skipped_request_ids: list[int]
    complete: bool


def backfill_crm_orders(db: Session, provider: TaskSourceProvider) -> BackfillResult:
    """One-off: move requests made before the orders import onto CRM positions.

    Old requests store DeployableTask ids, which are CRM *operation* ids. Every operation
    sits inside a position, so one status=all fetch (closed orders included) maps each
    old id to its position. Verified 2026-11-18 against live data: all 208 old ids map.

    Writes only crm_orders / crm_order_positions rows for the orders behind
    deployable_tasks, and crm_position_ids on requests that don't have one yet.
    deployable_task_ids, task_id, module_name and everything else stay as they are, so
    this is safe to run again and safe to run before or after a regular sync. A request
    with any id that can't be mapped is left alone (its edit page then opens with an
    empty picker) and reported. An incomplete fetch writes nothing at all: a partial map
    would leave requests half-done in a way a re-run can't tell apart from "done".
    """
    fetch = provider.list_orders(status="all")
    if not fetch.complete:
        return BackfillResult(orders_imported=0, requests_updated=0, skipped_request_ids=[], complete=False)

    operation_to_position: dict[int, tuple[CrmOrderInfo, int]] = {}
    for order in fetch.orders:
        for position in order.positions:
            for operation in position.operations:
                operation_to_position[operation["id"]] = (order, position.id)

    now = datetime.now(timezone.utc)
    try:
        old_ids = {task_id for (task_id,) in db.query(DeployableTask.id)}
        orders_to_import = {
            operation_to_position[old_id][0].id: operation_to_position[old_id][0]
            for old_id in old_ids
            if old_id in operation_to_position
        }
        for order in orders_to_import.values():
            upsert_crm_order(db, order, now)

        updated = 0
        skipped: list[int] = []
        requests = (
            db.query(DeploymentRequest)
            .filter(DeploymentRequest.deployable_task_ids.isnot(None), DeploymentRequest.deployable_task_ids != "")
            .filter((DeploymentRequest.crm_position_ids.is_(None)) | (DeploymentRequest.crm_position_ids == ""))
            .order_by(DeploymentRequest.id)
            .all()
        )
        for request in requests:
            old = [int(part) for part in request.deployable_task_ids.split(",") if part.strip().isdigit()]
            if not old or any(old_id not in operation_to_position for old_id in old):
                skipped.append(request.id)
                continue
            position_ids: list[int] = []
            for old_id in old:
                position_id = operation_to_position[old_id][1]
                if position_id not in position_ids:
                    position_ids.append(position_id)
            request.crm_position_ids = ",".join(str(position_id) for position_id in position_ids)
            updated += 1
        db.commit()
    except Exception:
        db.rollback()
        raise

    return BackfillResult(
        orders_imported=len(orders_to_import), requests_updated=updated, skipped_request_ids=skipped, complete=True
    )


def sync_bitbucket_main_status(db: Session, provider) -> None:
    """Upserts the single BitbucketMainBranchStatus row (id=1) — a cache, not
    a history table. version_changed_at only advances when the fetched
    version actually differs from what's stored; last_synced_at bumps every
    time regardless (ops/liveness diagnostic only). See
    docs/superpowers/specs/2026-08-27-release-tracker-redesign.md.
    """
    status_info = provider.get_main_branch_status()
    now = datetime.now(timezone.utc)

    row = db.get(BitbucketMainBranchStatus, 1)
    if row is None:
        row = BitbucketMainBranchStatus(id=1)
        db.add(row)
        version_changed = status_info.version is not None
    else:
        # Only a real, non-null new version counts as "changed" — a fetch
        # that comes back None (malformed/renamed release.json response)
        # should not stamp version_changed_at fresh alongside a NULL
        # version, which would misleadingly look like "main just changed to
        # nothing" rather than "we failed to fetch main's version this
        # cycle".
        version_changed = status_info.version is not None and status_info.version != row.version

    row.version = status_info.version
    row.pr_number = status_info.pr_number
    row.last_synced_at = now
    if version_changed:
        row.version_changed_at = now
    db.commit()
