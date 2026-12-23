import enum
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, Integer, String
from sqlalchemy.orm import Mapped, joinedload, mapped_column, object_session, relationship

from app.database import Base


class UserRole(str, enum.Enum):
    developer = "developer"
    team_lead = "team_lead"
    devops = "devops"
    admin = "admin"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    # The CRM/Machines feed (project_plan.md, Section 6) doesn't carry an email address or
    # username — both nullable, keyed by source_system_id instead. Backfilled from the
    # separate CRM Users feed via sync_team_leads()/sync_user_contacts(); still null for
    # everyone else until/unless another feed can provide them.
    email: Mapped[str | None] = mapped_column(String(255), unique=True, index=True, nullable=True)
    username: Mapped[str | None] = mapped_column(String(255), unique=True, index=True, nullable=True)
    role: Mapped[UserRole] = mapped_column(Enum(UserRole))

    # Login access is opt-in per user, granted by an admin (app/routers/admin.py) — not
    # every CRM-synced employee automatically gets an account. NULL means "can't log in
    # yet." Whenever an admin (re)sets this — including the very first, via the
    # `create-admin` CLI command — must_change_password is forced True, so a temporary
    # password an admin knows is never left as someone's permanent one.
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")

    # Meaningful for admins only. Every admin used to see every OTHER user's `returned`
    # request pinned at the top of the queue (app/routers/dashboard.py's
    # OPEN_REQUEST_STATUS_ORDER), whether or not they had anything to do with it —
    # reported as pure noise for admins who manage the deploy queue but never touch
    # returns. Default False, so a returned request an admin doesn't own is excluded
    # from their main queue; a specific admin who does want to see and manage other
    # people's returns opts back in via the checkbox on /admin/users. Purely a queue
    # display preference — it does not touch can_edit_request()/can_resubmit_request()
    # (app/auth.py), which still let an admin act on any request they can reach.
    can_manage_other_returns: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # Opens the Management tab (app/routers/management.py) and view+add on checklist
    # terms. A switch rather than a fifth role: a user holds exactly one role, and making
    # "management" a role would strip a DevOps user of deploy rights. Ignored for admins,
    # who always have full access. Granted per user on /admin/users.
    can_access_management: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Shows the checklist audit (who confirmed which start-checklist term, when) on
    # request rows. Its own grant, independent of role or team — see
    # docs/superpowers/specs/2026-09-30-request-checklists-design.md. Ignored for admins.
    can_view_checklist_audit: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Approve/reject any team's request, not only the user's own team's — granted by the
    # company to one specific team lead, who must stay a team_lead, so a switch rather
    # than a role (see can_approve_deployment_request() in app/auth.py). Applies to admins too.
    can_approve_all_requests: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # Mirrored from the in-house API's daily user-roster sync (project_plan.md, Section 6):
    # employees are represented as "Machine" records in that system, hence machine_group_id.
    source_system_id: Mapped[str | None] = mapped_column(String(255), unique=True, index=True, nullable=True)
    # The CRM's own numeric ids for this person: Users.id and Machines.id. Time booking needs
    # them (app/services/crm_time_booking.py); source_system_id is the custom_id both share.
    # Only valid in the CRM they were synced from, and refreshed by every roster sync.
    crm_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_machine_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Not a DB-level ForeignKey deliberately: this is the CRM's raw MachineGroups.id, and
    # the CRM's own referential integrity is outside our control — a team could be renamed,
    # deactivated, or (rarely) deleted between a user's last sync and a team's, which would
    # turn a hard FK into an outage. `team` below resolves it at the ORM level instead, so a
    # dangling id just means `user.team is None`, not a crashed sync.
    machine_group_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    team = relationship(
        "Team",
        primaryjoin="foreign(User.machine_group_id) == Team.id",
        viewonly=True,
        uselist=False,
    )

    @property
    def support_waiting(self) -> list[dict]:
        """Support jobs waiting for this deploy-team member: assigned to them, or requested
        and not taken by anyone. For the menu badge and the desktop alert (base.html, which
        every router renders — hence here rather than in each page's context)."""
        from app.models.troubleshooting import ASSIGNED, TroubleshootingJob, TroubleshootingMember

        db = object_session(self)
        assigned = (
            db.query(TroubleshootingMember)
            .filter_by(user_id=self.id, status=ASSIGNED)
            .options(joinedload(TroubleshootingMember.job), joinedload(TroubleshootingMember.assigner))
        )
        requested = (
            db.query(TroubleshootingJob)
            .filter(TroubleshootingJob.waiting_for_team)
            .options(joinedload(TroubleshootingJob.creator))
        )
        return [
            {"id": m.job_id, "assigned": True, "problem": m.job.problem, "from": m.assigner.name if m.assigner else ""}
            for m in assigned
        ] + [{"id": job.id, "assigned": False, "problem": job.problem, "from": job.creator.name} for job in requested]
