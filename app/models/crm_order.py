from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# Position statuses that mean "nothing left to deploy here". Every position seen in an
# open order so far was PLANNED (one had no status at all — treated as open), so this
# is a safeguard against the CRM finishing a position while its order stays open, not
# a filter anything relies on today (docs/superpowers/specs/2026-11-18-crm-orders-import-design.md).
FINISHED_POSITION_STATUSES = ("CLOSED", "DELETED", "FINISHED")

# Operation statuses that mean a step is done. The CRM leaves a finished position's own
# status at PLANNED (seen live: PR-03457 / 10–60 all PLANNED, every step CLOSED/DELETED,
# while PlanVisu shows them done) — so a position is finished when it has steps and every
# one of them is in this set. See CrmOrderPosition.is_finished.
FINISHED_OPERATION_STATUSES = ("CLOSED", "DELETED")


class CrmOrder(Base):
    """One CRM production order (e.g. "PR-04100"), mirrored from /planvisu/orders/list.

    Keyed by the CRM's own order id, like Team.id. custom_id is what people say out loud
    but is NOT unique across orders (see DeployableTaskInfo's docstring), so it is never
    a lookup key. Orders are never deleted: once one leaves the CRM's open list (after a
    complete fetch only — see sync_crm_orders()) it is marked closed, so requests that
    point at its positions keep resolving.
    """

    __tablename__ = "crm_orders"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    custom_id: Mapped[str] = mapped_column(String(255), index=True)
    name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    customer_crm_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    customer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Task and project behind the order, for booking deploy time against the project
    # (docs/superpowers/specs/2026-12-13-crm-time-booking-design.md). Not in the orders
    # list response — filled by separate OData lookups (resolve_order_projects()).
    task_custom_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    project_crm_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_custom_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Set when a lookup for this order succeeded, project found or not: the only way to
    # tell "the CRM says no project" (skip the booking) from "never looked up" (look up now).
    project_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    positions = relationship(
        "CrmOrderPosition", back_populates="order", order_by="CrmOrderPosition.pos", cascade="all, delete-orphan"
    )


class CrmOrderPosition(Base):
    """One position (order + module, e.g. "PR-04100 / 10 — BaseVisu") — the unit a
    deployment request's Task ID picker offers. Keyed by the CRM's own position id.

    operations is the position's raw step list (Development, QA, Deployment…), kept as
    JSON rather than its own table: nothing reads it yet, and its names change in the
    CRM — which is exactly why the picker stopped classifying by operation name.
    """

    __tablename__ = "crm_order_positions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    order_id: Mapped[int] = mapped_column(ForeignKey("crm_orders.id"), index=True)
    pos: Mapped[str] = mapped_column(String(20))
    item_crm_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    item_custom_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    item_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    due_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str | None] = mapped_column(String(50), nullable=True)
    status_plan: Mapped[str | None] = mapped_column(String(50), nullable=True)
    operations: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # False once the position drops out of an order that is still open — kept, not
    # deleted, for the same reason orders are never deleted.
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # True when every operation is CLOSED/DELETED (FINISHED_OPERATION_STATUSES) — computed
    # by the sync from `operations`, stored so the picker can filter in SQL on both
    # Postgres and SQLite. A position with no operations is never "finished": there's no
    # way to tell, and hiding real work is worse than showing a stale row.
    is_finished: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    order = relationship("CrmOrder", back_populates="positions")

    @property
    def client_name(self) -> str | None:
        return self.order.customer_name if self.order is not None else None

    @property
    def label(self) -> str:
        return f"{self.order.custom_id} / {self.pos} — {self.item_name or '?'} ({self.client_name or 'internal'})"
