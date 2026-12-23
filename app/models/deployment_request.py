import enum
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

class RequestStatus(str, enum.Enum):
    pending_intake = "pending_intake"  # matches the deployment-request-intake skill's stopgap output
    submitted = "submitted"
    pending_approval = "pending_approval"
    approved = "approved"
    rejected = "rejected"
    claimed = "claimed"
    in_progress = "in_progress"
    completed = "completed"
    failed = "failed"
    rolled_back = "rolled_back"
    # DevOps could not deploy this through no fault of their own — most often the
    # git branch named on it was deleted — so it goes back to the requester to fix
    # and resubmit. Distinct from `rejected`, which is the approval gate's verdict
    # on whether the work should happen at all: returned means "not yet, and here
    # is what to fix". See docs/superpowers/specs/2026-09-17-return-request-design.md.
    returned = "returned"
    # The requester abandoned a returned request. Terminal, and deliberately not a
    # delete: the request carries a return log by this point, and deleting the row
    # would destroy exactly the history a team lead goes looking for.
    withdrawn = "withdrawn"


# Statuses a request can still be deleted from (can_delete_request() in app/auth.py) —
# anything up to and including a decision (approved/rejected), but not once execution has
# actually started. `claimed`/`in_progress` mean a DeploymentExecution row already exists
# for this request (require_deploy_team_member()'s start/deploy routes create one), and
# `completed`/`failed`/`rolled_back` are historical record at that point — deleting any of
# those would silently break the audit trail this whole tool exists for, so they're
# excluded on purpose, not just left off by omission.
DELETABLE_REQUEST_STATUSES = (
    RequestStatus.pending_intake,
    RequestStatus.submitted,
    RequestStatus.pending_approval,
    RequestStatus.approved,
    RequestStatus.rejected,
)

# Statuses a `standard` request can still be edited from (can_edit_request() in
# app/auth.py) — deliberately narrower than DELETABLE_REQUEST_STATUSES above: once a
# team lead has actually decided on it (approved OR rejected), it's a recorded decision,
# not a draft — the requester would need a brand new request instead of editing this one
# (confirmed with the user). db_dump_restore/test_local requests don't use this constant
# at all — they're created straight into `approved` with no pending_approval stage to sit
# in, so their own editable window (approved or returned, closing at in_progress) is
# expressed directly in can_edit_request() instead.
EDITABLE_REQUEST_STATUSES = (
    RequestStatus.pending_intake,
    RequestStatus.submitted,
    RequestStatus.pending_approval,
    # Fixing whatever devops flagged (usually the branch) is the entire point of a
    # return — see can_edit_request()'s request_type exception in app/auth.py.
    RequestStatus.returned,
)


# The web UI's four-stage flow (Submit -> Pending Team Lead Approval -> Pending Deployment
# -> Deployed) maps directly onto four of the RequestStatus values above — a request
# created via the form starts at `pending_approval` (skipping the bare `submitted` state,
# which exists only for the older intake-skill stopgap format), moves to `approved` once a
# team lead signs off, and to `completed` once DevOps marks it deployed. `rejected` is the
# other off-ramp from `pending_approval`. See app/routers/dashboard.py.
class DeploymentEnvironment(str, enum.Enum):
    test = "test"
    live = "live"


class RequestType(str, enum.Enum):
    # The original CRM-task-driven flow: Task ID + client + environment + git
    # branch/commit/version, gated on team-lead approval.
    standard = "standard"
    # No approval required (see project_plan.md's approval gate, Section 3) — the
    # requester just needs a dump pulled and either restored somewhere else or handed
    # back to them; still goes through the same Approved -> deploy-team-marks-Completed
    # steps as everything else, just skipping the pending_approval stage.
    db_dump_restore = "db_dump_restore"
    # Also no approval required — deploying a branch to one of the internal *.test.local
    # boxes (crm.test.local, tmp.test.local, vop.test.local, ...) rather than a real
    # client system, so it doesn't need a team lead's sign-off either.
    test_local = "test_local"


def initial_status_for(request_type: RequestType) -> RequestStatus:
    """The status a freshly created request of this type starts in.

    `standard` waits for a team lead; db_dump_restore and test_local skip the
    approval gate entirely (see RequestType). Shared by the creation routes and
    by resubmission so the two can never drift — a resubmitted request must land
    exactly where a new one of its type would.
    """
    return (
        RequestStatus.pending_approval
        if request_type == RequestType.standard
        else RequestStatus.approved
    )


class DeploymentRequest(Base):
    __tablename__ = "deployment_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_type: Mapped[RequestType] = mapped_column(
        Enum(RequestType), nullable=False, default=RequestType.standard
    )
    task_id: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    # `DeployableTask.item_name` (e.g. "Interface"), copied at request-creation time —
    # same reasoning as task_id: the source DeployableTask row can be re-synced/removed
    # later, so this is a snapshot, not a live lookup. Comma-joined the same way task_id
    # is when a request combines multiple orders (create_request() in
    # app/routers/dashboard.py). Only ever set for `standard` requests — db_dump_restore
    # and test_local aren't sourced from deployable_tasks at all.
    module_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # LEGACY: comma-joined DeployableTask.id (CRM operation) values for requests made
    # before the orders import. No longer written or read by the app — crm_position_ids
    # below replaced it, filled for these old requests by `backfill-crm-orders`. Kept
    # until the deployable_tasks table is dropped. Only ever set for `standard` requests,
    # same as task_id/module_name; not itself validated against DeployableTask at the DB
    # level, since a stale/re-synced id here should never break loading the request.
    deployable_task_ids: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Comma-joined CrmOrderPosition.id values — the picker's selection since the switch to
    # the /planvisu/orders/list import. Replaces deployable_task_ids for every request:
    # new ones write only this, old ones get it from the one-off `backfill-crm-orders`
    # command. A separate column (not a reuse of deployable_task_ids) because operation
    # ids and position ids overlap numerically, so one column couldn't tell them apart.
    crm_position_ids: Mapped[str | None] = mapped_column(String(500), nullable=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), nullable=True)
    # Freeform: the older intake skill fills this with things like "CRM Live"; for a
    # `test_local` request it holds the target host (e.g. "crm.test.local") instead.
    server: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Which system this deploys to — distinct from the freeform `server` field above.
    # This is the clean, dropdown-driven test/live split the dashboard groups current
    # status by; only ever set for `standard` requests — `test_local` requests carry
    # their target in `server` instead, since a *.test.local host isn't a client's
    # test/live system. Nullable at the DB level for migration safety on any
    # pre-existing rows; the standard web form always requires it.
    environment: Mapped[DeploymentEnvironment | None] = mapped_column(Enum(DeploymentEnvironment), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    commit_hash: Mapped[str | None] = mapped_column(String(100), nullable=True)
    version: Mapped[str | None] = mapped_column(String(100), nullable=True)
    changes_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # `db_dump_restore`-only fields. Exactly one of restore_source / share_with_requestor
    # is set (enforced in the router, not the DB) — either the dump gets restored
    # somewhere else, or it's just handed back to the requester.
    dump_source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    restore_source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    share_with_requestor: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requested_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[RequestStatus] = mapped_column(Enum(RequestStatus), default=RequestStatus.pending_intake)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    # Withdrawal, unlike a return, happens at most once and is terminal — a table
    # keyed on "how many times" makes no sense for something that can only occur
    # once, so this is columns on the request rather than a request_withdrawals
    # table (compare RequestReturn, which needs the row-per-occasion shape because
    # a request can bounce back any number of times). All three are nullable and
    # only ever set together, by withdraw_request() in app/routers/dashboard.py.
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    withdrawn_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    withdrawn_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    client = relationship("Client")
    requester = relationship("User", foreign_keys=[requested_by])
    # foreign_keys required: User now has two FKs pointing at it from this table
    # (requested_by above, withdrawn_by here), so SQLAlchemy can't infer which
    # column this relationship walks without being told.
    withdrawer = relationship("User", foreign_keys=[withdrawn_by])
    approvals = relationship("Approval", back_populates="request")
    executions = relationship("DeploymentExecution", back_populates="request")
    # Newest first: the status cell shows the most recent reason, and the info
    # dialog lists them in the order a reader wants them.
    returns = relationship(
        "RequestReturn", back_populates="request", order_by="RequestReturn.returned_at.desc()"
    )
    # Newest first, for the audit dialog. The listing must eager-load this (and
    # confirmer) — one lazy load per row is an N+1 across the queue.
    checklist_confirmations = relationship(
        "ChecklistConfirmation",
        back_populates="request",
        order_by="(ChecklistConfirmation.confirmed_at.desc(), ChecklistConfirmation.id)",
    )
    # CRM time bookings made when this request was marked Deployed. The listing
    # eager-loads it for the "Time not booked" tag.
    crm_time_bookings = relationship("CrmTimeBooking", back_populates="request", order_by="CrmTimeBooking.id")

    @property
    def unbooked_crm_time_bookings(self) -> list:
        """Bookings that failed or are held over the hour limit — drive the request row's
        "Time not booked" tag and Retry button."""
        return [booking for booking in self.crm_time_bookings if booking.status != "booked"]

    @property
    def current_executor(self) -> "User | None":
        """Who's actually handling this request right now, if anyone.

        `executions` has at most one row (DeploymentExecution.request_id is unique —
        a request can only ever be claimed once, see that model). Used by
        request_list.html to show "Handling: <name>" under the status/rail cell for
        in_progress requests, without needing a caller-supplied join.
        """
        return self.executions[0].executor if self.executions else None

    @property
    def finished_at(self) -> "datetime | None":
        """When devops finished this request — deployed, failed, or rolled back.

        Same single-row reasoning as current_executor above: `executions` holds at
        most one row, so this needs no caller-supplied join, and request_list.html
        already loads it eagerly. Null for anything still in flight, and for the
        handful of old rows finished before completed_at was recorded — the Action
        cell falls back to a dash rather than printing "None".
        """
        return self.executions[0].completed_at if self.executions else None

    @property
    def effective_server(self) -> str | None:
        """The server URL to display for this request, recorded or inferred.

        `server` is snapshotted onto the request at creation, so every request made
        before per-client URLs existed has none and showed a bare dash forever. Falling
        back to the client's configured URL for this system fills those in WITHOUT
        rewriting the stored audit record — nothing is persisted, and the value stays
        correct by itself if the client's URL changes later.

        Deliberately only falls back when the client has exactly ONE url for that
        system. A client can have several (one per production line, say — see
        ClientSystemUrl), and there is no way to know which one a historical request
        went to; picking one would assert something untrue about a past deployment,
        which is exactly what this tool exists not to do. With several configured, an
        old request keeps showing nothing.
        """
        if self.server:
            return self.server
        if self.client is None or self.environment is None:
            return None
        urls = [u.url for u in self.client.system_urls if u.environment == self.environment]
        return urls[0] if len(urls) == 1 else None

    @property
    def latest_return(self) -> "RequestReturn | None":
        """The most recent return, or None if this request has never come back.

        Same reasoning as current_executor above — `returns` is ordered newest
        first by the relationship, so the status cell needs no caller-supplied
        join. The listing must eager-load `returns`; one lazy load per row is an
        N+1 across the whole queue.
        """
        return self.returns[0] if self.returns else None
