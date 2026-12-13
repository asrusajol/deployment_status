from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

BOOKED = "booked"
FAILED = "failed"
OVER_LIMIT = "over_limit"


class CrmTimeBooking(Base):
    """One time booking sent (or held) to the CRM for a completed request: one row per
    project behind the request (docs/superpowers/specs/2026-12-13-crm-time-booking-design.md).

    Unique per (request, project) so a Retry updates the row instead of booking twice.
    project_custom_id is NULL only for the single "project could not be looked up" row;
    Postgres treats NULLs as distinct in the constraint, so that one is kept single in code.
    """

    __tablename__ = "crm_time_bookings"
    __table_args__ = (UniqueConstraint("request_id", "project_custom_id", name="uq_crm_time_bookings_request_project"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("deployment_requests.id"), index=True)
    project_custom_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Whoever clicked Deployed (the user's decision) — kept on Retry, never re-attributed.
    booked_for_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    hours: Mapped[float] = mapped_column(Numeric(5, 2))
    status: Mapped[str] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    booked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    request = relationship("DeploymentRequest", back_populates="crm_time_bookings")
    booked_for = relationship("User")
