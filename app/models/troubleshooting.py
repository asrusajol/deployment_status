from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Numeric, String, Text, UniqueConstraint, and_
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# TroubleshootingMember.status
ASSIGNED = "assigned"  # asked to help, hasn't answered yet
JOINED = "joined"
DECLINED = "declined"
FINISHED = "finished"

# TroubleshootingDay.status
PENDING = "pending"
BOOKED = "booked"
FAILED = "failed"


# The error of a day the CRM may or may not have saved. Sent again only after the person checked.
UNSURE = "The CRM didn't confirm it, but may have saved it. Check the CRM first, or it could be booked twice."


class TroubleshootingJob(Base):
    """One Support job: a problem being worked on, by one or more people. (The module was
    renamed from Troubleshooting before it went live; code and tables kept that name.) Not a DeploymentRequest: nothing
    is approved or deployed, and it can be paused, run over days and be shared
    (docs/superpowers/specs/2026-12-23-troubleshooting-time-design.md)."""

    __tablename__ = "troubleshooting_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    problem: Mapped[str] = mapped_column(String(500))
    # The CRM task's own description as plain text, copied when the job was opened.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What it was opened for: a CRM task ("T3139"), an order ("PR-03593"), both or neither.
    task_custom_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    order_custom_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # NULL when the CRM couldn't be asked: Finish then makes the person choose, rather than
    # quietly booking a client's time on the internal project.
    project_custom_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Asked for by someone outside the deploy team, so it starts with nobody on it.
    is_request: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime)

    creator = relationship("User")
    members = relationship(
        "TroubleshootingMember", back_populates="job", order_by="TroubleshootingMember.id", cascade="all, delete-orphan"
    )

    @property
    def is_closed(self) -> bool:
        """Everyone who joined has finished, and nobody is still being waited for."""
        statuses = {member.status for member in self.members}
        return FINISHED in statuses and not statuses & {ASSIGNED, JOINED}

    @hybrid_property
    def waiting_for_team(self) -> bool:
        """A request nobody has: not taken or assigned yet, or everyone asked declined."""
        return self.is_request and all(member.status == DECLINED for member in self.members)

    @waiting_for_team.inplace.expression
    @classmethod
    def _waiting_for_team(cls):
        return and_(cls.is_request, ~cls.members.any(TroubleshootingMember.status != DECLINED))

    @property
    def references(self) -> list[str]:
        return [ref for ref in (self.task_custom_id, self.order_custom_id) if ref]

    def member_for(self, user_id: int) -> "TroubleshootingMember | None":
        return next((member for member in self.members if member.user_id == user_id), None)


class TroubleshootingMember(Base):
    """One person on a job, with their own timer, hours and bookings."""

    __tablename__ = "troubleshooting_members"
    __table_args__ = (UniqueConstraint("job_id", "user_id", name="uq_troubleshooting_members_job_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("troubleshooting_jobs.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(20))
    assigned_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    assign_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decline_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "What was it?", written at Finish.
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Their own choice at Finish. Per person, so changing it never moves a teammate's time.
    project_custom_id: Mapped[str | None] = mapped_column(String(50), nullable=True)

    job = relationship("TroubleshootingJob", back_populates="members")
    user = relationship("User", foreign_keys=[user_id])
    assigner = relationship("User", foreign_keys=[assigned_by])
    sessions = relationship(
        "TroubleshootingSession", back_populates="member", order_by="TroubleshootingSession.started_at",
        cascade="all, delete-orphan",
    )
    days = relationship(
        "TroubleshootingDay", back_populates="member", order_by="TroubleshootingDay.day", cascade="all, delete-orphan"
    )

    @property
    def running(self) -> "TroubleshootingSession | None":
        return next((session for session in self.sessions if session.ended_at is None), None)

    @property
    def booked_days(self) -> list["TroubleshootingDay"]:
        return [day for day in self.days if day.status == BOOKED]

    @property
    def unsure_days(self) -> list["TroubleshootingDay"]:
        return [day for day in self.days if day.status != BOOKED and day.error == UNSURE]

    @property
    def unsent_days(self) -> list["TroubleshootingDay"]:
        return [day for day in self.days if day.status != BOOKED and day.hours > 0]


class TroubleshootingSession(Base):
    """One Start/Resume → Pause/Finish stretch."""

    __tablename__ = "troubleshooting_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("troubleshooting_members.id"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    member = relationship("TroubleshootingMember", back_populates="sessions")


class TroubleshootingDay(Base):
    """The hours one person books for one day: one CRM entry. Saved at Finish, after they
    checked them. 0 h means "don't book this day" and is kept so it isn't suggested again."""

    __tablename__ = "troubleshooting_days"
    __table_args__ = (UniqueConstraint("member_id", "day", name="uq_troubleshooting_days_member_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("troubleshooting_members.id"), index=True)
    day: Mapped[date] = mapped_column(Date)
    hours: Mapped[float] = mapped_column(Numeric(5, 2))
    status: Mapped[str] = mapped_column(String(20), default=PENDING)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The project it was actually booked on.
    project_custom_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    booked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    member = relationship("TroubleshootingMember", back_populates="days")
