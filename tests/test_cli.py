import sys

import pytest

import app.cli
from app.services.sync import CrmOrderSyncResult


class _Session:
    def close(self):
        pass


@pytest.fixture()
def cli(monkeypatch):
    """Runs app.cli.main() with the CRM provider, DB session and sync stubbed out —
    these tests check the command wiring and its output, not the sync itself."""
    calls = {"sync_crm_orders": 0, "sync_deployable_tasks": 0}
    state = {"result": CrmOrderSyncResult(created=3, updated=100, closed=2, total_reported=103, complete=True)}

    def fake_sync_crm_orders(db, provider):
        calls["sync_crm_orders"] += 1
        return state["result"]

    def fake_sync_deployable_tasks(db, provider):
        calls["sync_deployable_tasks"] += 1
        raise AssertionError("the old deployable-tasks sync must not run any more")

    monkeypatch.setattr(app.cli, "sync_crm_orders", fake_sync_crm_orders)
    monkeypatch.setattr(app.cli, "sync_deployable_tasks", fake_sync_deployable_tasks)
    monkeypatch.setattr(app.cli, "InHouseTaskSourceProvider", lambda settings: object())
    monkeypatch.setattr(app.cli, "SessionLocal", _Session)

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["app.cli", *argv])
        app.cli.main()

    return run, calls, state


def test_sync_orders_prints_summary(cli, capsys):
    run, calls, _ = cli
    run("sync-orders")
    assert calls["sync_crm_orders"] == 1
    assert capsys.readouterr().out.strip() == (
        "Synced 103 open orders (3 new, 100 updated, 2 closed) — API total 103, complete: yes"
    )


def test_sync_orders_exits_nonzero_when_incomplete(cli, capsys):
    run, _, state = cli
    state["result"] = CrmOrderSyncResult(created=0, updated=80, closed=0, total_reported=103, complete=False)
    with pytest.raises(SystemExit) as excinfo:
        run("sync-orders")
    assert excinfo.value.code == 1
    assert "complete: no" in capsys.readouterr().out


def test_deployable_tasks_command_is_an_alias_for_sync_orders(cli, capsys):
    # The live server's existing */5 crontab line calls `deployable-tasks`; it must keep
    # working without a cron edit on deploy day.
    run, calls, _ = cli
    run("deployable-tasks")
    assert calls == {"sync_crm_orders": 1, "sync_deployable_tasks": 0}
    assert "Synced 103 open orders" in capsys.readouterr().out


def test_backfill_cli_exits_nonzero_when_incomplete(monkeypatch, capsys):
    from app.services.sync import BackfillResult

    monkeypatch.setattr(
        app.cli,
        "backfill_crm_orders",
        lambda db, provider: BackfillResult(orders_imported=0, requests_updated=0, skipped_request_ids=[], complete=False),
    )
    monkeypatch.setattr(app.cli, "InHouseTaskSourceProvider", lambda settings: object())
    monkeypatch.setattr(app.cli, "SessionLocal", _Session)
    monkeypatch.setattr(sys, "argv", ["app.cli", "backfill-crm-orders"])

    with pytest.raises(SystemExit) as excinfo:
        app.cli.main()

    assert excinfo.value.code == 1
    assert "incomplete" in capsys.readouterr().out


def test_backfill_cli_prints_summary(monkeypatch, capsys):
    from app.services.sync import BackfillResult

    monkeypatch.setattr(
        app.cli,
        "backfill_crm_orders",
        lambda db, provider: BackfillResult(orders_imported=24, requests_updated=47, skipped_request_ids=[65], complete=True),
    )
    monkeypatch.setattr(app.cli, "InHouseTaskSourceProvider", lambda settings: object())
    monkeypatch.setattr(app.cli, "SessionLocal", _Session)
    monkeypatch.setattr(sys, "argv", ["app.cli", "backfill-crm-orders"])

    app.cli.main()

    assert capsys.readouterr().out.strip() == "Backfill: 24 orders imported, 47 requests updated, skipped: 65"


def test_sync_orders_warns_and_exits_nonzero_when_the_project_lookup_failed(cli, capsys):
    run, _, state = cli
    state["result"] = CrmOrderSyncResult(
        created=0, updated=103, closed=0, total_reported=103, complete=True, project_lookup_error="ConnectError: down"
    )
    with pytest.raises(SystemExit) as excinfo:
        run("sync-orders")
    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "complete: yes" in out
    assert "Task/project lookup failed: ConnectError: down" in out
