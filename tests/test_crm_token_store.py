"""The saved CRM login token shared by the web app and the cron jobs."""

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — registers all models on Base.metadata
from app.config import Settings
from app.database import Base
from app.models.crm_api_session import CrmApiSession
from app.services.crm_token_store import CrmTokenStore


def _settings(base_url="http://crm.test.local/api", username="ahamad"):
    return Settings(_env_file=None, task_api_base_url=base_url, task_api_username=username)


@pytest.fixture()
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)


def test_nothing_saved_loads_as_none(factory):
    assert CrmTokenStore(_settings(), factory).load() is None


def test_a_saved_token_is_loaded_by_another_store(factory):
    CrmTokenStore(_settings(), factory).save("tok-1", 59)

    assert CrmTokenStore(_settings(), factory).load() == ("tok-1", 59)


def test_saving_again_replaces_the_single_row(factory):
    store = CrmTokenStore(_settings(), factory)
    store.save("tok-1", 59)
    store.save("tok-2", 60)

    assert store.load() == ("tok-2", 60)
    with factory() as db:
        assert db.query(CrmApiSession).count() == 1


@pytest.mark.parametrize("other", [{"base_url": "http://crm.live.local/api"}, {"username": "someone-else"}])
def test_a_saved_token_for_another_crm_or_account_is_ignored(factory, other):
    CrmTokenStore(_settings(), factory).save("tok-1", 59)

    assert CrmTokenStore(_settings(**other), factory).load() is None


def test_a_token_that_cannot_be_saved_neither_fails_the_call_nor_leaks(factory, caplog):
    # SQLAlchemy puts the statement's parameters, so the token, in its error text; that text
    # reached the booking's error, which everyone who sees the request can read.
    with factory() as db:
        db.execute(text("PRAGMA query_only = ON"))

    CrmTokenStore(_settings(), factory).save("tok-secret", 59)

    assert "OperationalError" in caplog.text
    assert "tok-secret" not in caplog.text
