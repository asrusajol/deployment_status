from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CrmApiSession(Base):
    """The CRM login token shared by every process that calls the CRM: always one row, id=1.

    In the database rather than a file because the web app runs in a container while cron may
    run on the host (README). Plain text: whoever can read this table can use the CRM as the
    tracker's account until the token expires (12 h) — treat a database dump accordingly.
    """

    __tablename__ = "crm_api_session"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Which CRM and account the token belongs to — see CrmTokenStore.load().
    base_url: Mapped[str] = mapped_column(String(255))
    username: Mapped[str] = mapped_column(String(255))
    token: Mapped[str] = mapped_column(Text)
    # The account's own CRM Users.id, from the login response: time bookings' creator.
    crm_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    obtained_at: Mapped[datetime] = mapped_column(DateTime)
