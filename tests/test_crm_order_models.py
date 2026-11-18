from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — registers all models on Base.metadata
from app.config import Settings
from app.database import Base
from app.models.crm_order import CrmOrder, CrmOrderPosition
from app.models.deployment_request import DeploymentRequest


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _order(**overrides):
    defaults = dict(id=1616, custom_id="PR-04100", customer_crm_id=3083, customer_name="SCT Technology GmbH")
    defaults.update(overrides)
    return CrmOrder(**defaults)


def test_order_with_positions_round_trips_including_operations_json(db_session):
    order = _order()
    order.positions = [
        CrmOrderPosition(id=2211, pos="20", item_name="QualiVisu"),
        CrmOrderPosition(
            id=2210, pos="10", item_name="BaseVisu", operations=[{"id": 7174, "name": "Development"}]
        ),
    ]
    db_session.add(order)
    db_session.commit()
    db_session.expunge_all()

    reloaded = db_session.get(CrmOrder, 1616)
    assert [p.pos for p in reloaded.positions] == ["10", "20"]
    assert reloaded.positions[0].operations[0]["id"] == 7174
    assert reloaded.is_closed is False
    assert reloaded.positions[0].is_active is True


def test_position_label_and_client_name(db_session):
    position = CrmOrderPosition(id=2210, pos="10", item_name="BaseVisu")
    _order(positions=[position])
    assert position.label == "PR-04100 / 10 — BaseVisu (SCT Technology GmbH)"
    assert position.client_name == "SCT Technology GmbH"

    bare = CrmOrderPosition(id=2212, pos="10", item_name=None)
    _order(id=1700, customer_crm_id=None, customer_name=None, positions=[bare])
    assert bare.label == "PR-04100 / 10 — ? (internal)"
    assert bare.client_name is None


def test_deployment_request_has_crm_position_ids_column(db_session):
    request = DeploymentRequest(task_id="PR-03161", crm_position_ids="891,892", created_at=datetime(2026, 11, 18))
    db_session.add(request)
    db_session.commit()
    request_id = request.id
    db_session.expunge_all()
    assert db_session.get(DeploymentRequest, request_id).crm_position_ids == "891,892"


def test_plant_id_setting_defaults_to_1():
    assert Settings(_env_file=None).task_api_plant_id == 1
