"""Keeps the CRM login token between runs, so imports and time bookings don't each log in
(docs/superpowers/specs/2026-12-13-crm-time-booking-design.md)."""

import logging
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database import SessionLocal
from app.models.crm_api_session import CrmApiSession
from app.services.task_source import InHouseTaskSourceProvider

logger = logging.getLogger(__name__)


class CrmTokenStore:
    """Uses its own short database session: saving a token must never commit or roll back
    the import that happened to need it."""

    def __init__(self, settings: Settings, session_factory: Callable[[], Session] = SessionLocal):
        self._base_url = settings.task_api_base_url or ""
        self._username = settings.task_api_username or ""
        self._session_factory = session_factory

    def load(self) -> tuple[str, int | None] | None:
        with self._session_factory() as db:
            row = db.get(CrmApiSession, 1)
            # A token from another CRM or account must not follow a changed .env: that would
            # send the test system's token to production.
            if row is None or (row.base_url, row.username) != (self._base_url, self._username):
                return None
            return row.token, row.crm_user_id

    def save(self, token: str, crm_user_id: int | None) -> None:
        try:
            with self._session_factory() as db:
                db.merge(
                    CrmApiSession(
                        id=1, base_url=self._base_url, username=self._username, token=token,
                        crm_user_id=crm_user_id, obtained_at=datetime.now(timezone.utc),
                    )
                )
                db.commit()
        except SQLAlchemyError as exc:
            # Only a cache: the caller still has the token. Log the type alone — the message
            # contains the token, and used to end up in the booking's error.
            logger.warning("Could not save the CRM login token: %s", type(exc).__name__)


def crm_provider(settings: Settings) -> InHouseTaskSourceProvider:
    """The CRM client the app uses: one that reuses the saved login token."""
    return InHouseTaskSourceProvider(settings, token_store=CrmTokenStore(settings))
