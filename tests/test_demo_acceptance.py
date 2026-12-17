from __future__ import annotations

import pandas as pd
import pytest

from smc.config import DEMO_ACCEPTANCE_SERVER, LIVE_CONFIRM_PHRASE, ConfigError, load_config
from smc.execution.execution_engine import Outcome
from smc.models.plan import PlanStatus
from tests.harness import add_plan, make_env


def acceptance_env(tmp_path, *, server=DEMO_ACCEPTANCE_SERVER, real=False, live=True, now="2026-01-07 19:00"):
    env = make_env(tmp_path, live=live, real=real, now=now)
    env.cfg.execution.demo_acceptance_enabled = True
    env.cfg.execution.demo_acceptance_symbol = "XAUUSD"
    env.broker.server = server
    return env


def ready_market_plan(env):
    env.broker.set_price(115.0, 115.05)
    return add_plan(env, status=PlanStatus.READY_TO_EXECUTE)


def test_demo_acceptance_requires_explicit_live_gates_and_symbol(monkeypatch):
    for name in (
        "SMC_LIVE_EXECUTION", "SMC_LIVE_CONFIRM", "SMC_DEMO_ACCEPTANCE",
        "SMC_DEMO_ACCEPTANCE_SYMBOL",
    ):
        monkeypatch.delenv(name, raising=False)
    assert load_config().execution.demo_acceptance_enabled is False

    monkeypatch.setenv("SMC_DEMO_ACCEPTANCE", "true")
    monkeypatch.setenv("SMC_DEMO_ACCEPTANCE_SYMBOL", "xauusd")
    assert load_config().execution.demo_acceptance_enabled is True
    assert load_config().execution.demo_acceptance_symbol == "XAUUSD"
    assert load_config().execution.live_enabled is False

    monkeypatch.setenv("SMC_LIVE_EXECUTION", "true")
    monkeypatch.setenv("SMC_LIVE_CONFIRM", LIVE_CONFIRM_PHRASE)
    assert load_config().execution.live_enabled is True

    monkeypatch.setenv("SMC_DEMO_ACCEPTANCE_SYMBOL", "NOT_ENABLED")
    with pytest.raises(ConfigError, match="enabled canonical symbol"):
        load_config()


def test_demo_acceptance_sends_only_broker_minimum_and_records_order_lifecycle(tmp_path, caplog):
    env = acceptance_env(tmp_path)
    plan = ready_market_plan(env)

    with caplog.at_level("INFO", logger="smc"):
        result = env.system.engine.process_plan(plan)

    assert result.outcome is Outcome.FILLED
    assert len(env.broker.checked) == len(env.broker.sent) == 1
    request = env.broker.sent[0]
    assert request["volume"] == env.broker.symbols["XAUUSDm"].volume_min == 0.01
    assert request["sl"] > 0 and request["tp"] > 0
    assert result.position_ticket == env.broker.positions[0].ticket
    assert "DEMO ACCEPTANCE active: account_type=demo" in caplog.text
    assert f"server={DEMO_ACCEPTANCE_SERVER}" in caplog.text
    assert "DEMO ACCEPTANCE broker response: status=done" in caplog.text

    event_types = [event["event_type"] for event in env.system.journal.events()]
    for event_type in ("order_check", "order_submitted", "order_accepted", "position_opened"):
        assert event_type in event_types
    opened = next(event for event in env.system.journal.events() if event["event_type"] == "position_opened")
    assert opened["payload"]["demo_acceptance"] is True
    env.system.close()


@pytest.mark.parametrize(
    "server,real,live,reason",
    [
        ("unexpected-server", False, True, "unexpected demo server"),
        (DEMO_ACCEPTANCE_SERVER, True, True, "refuses REAL accounts"),
        (DEMO_ACCEPTANCE_SERVER, False, False, "live execution confirmation gates"),
    ],
)
def test_demo_acceptance_rejects_wrong_server_real_account_or_missing_live_gates(
    tmp_path, server, real, live, reason
):
    env = acceptance_env(tmp_path, server=server, real=real, live=live)
    if real:
        env.cfg.execution.allow_real_account = True
    result = env.system.engine.process_plan(ready_market_plan(env))
    assert result.outcome is Outcome.BLOCKED
    assert reason in " ".join(result.reasons)
    assert env.broker.checked == [] and env.broker.sent == []
    env.system.close()


@pytest.mark.parametrize("trade_mode", [1, 99])
def test_demo_acceptance_rejects_contest_and_unknown_account_modes(tmp_path, trade_mode):
    env = acceptance_env(tmp_path)
    env.broker.account_trade_mode = trade_mode

    result = env.system.engine.process_plan(ready_market_plan(env))

    assert result.outcome is Outcome.BLOCKED
    assert f"requires an MT5 DEMO account (trade_mode={trade_mode})" in " ".join(result.reasons)
    assert env.broker.checked == [] and env.broker.sent == []
    env.system.close()


def test_demo_acceptance_rejects_other_symbols_and_existing_account_exposure(tmp_path):
    env = acceptance_env(tmp_path)
    env.cfg.execution.demo_acceptance_symbol = "EURUSD"
    wrong_symbol = env.system.engine.process_plan(add_plan(env))
    assert wrong_symbol.outcome is Outcome.REJECTED
    assert "permits only EURUSD" in " ".join(wrong_symbol.reasons)
    assert env.broker.sent == []

    env.cfg.execution.demo_acceptance_symbol = "XAUUSD"
    env.broker.add_open_position(
        "XAUUSDm", True, 0.01, 115.0, 112.0, 150.0, magic=999, comment="manual",
    )
    occupied = env.system.engine.process_plan(ready_market_plan(env))
    assert occupied.outcome is Outcome.REJECTED
    assert "no existing open positions or pending orders" in " ".join(occupied.reasons)
    assert env.broker.checked == [] and env.broker.sent == []
    env.system.close()


@pytest.mark.parametrize("bad_field", ["stop", "target"])
def test_demo_acceptance_requires_positive_stop_and_target(tmp_path, bad_field):
    env = acceptance_env(tmp_path)
    plan = ready_market_plan(env)
    if bad_field == "stop":
        plan.invalidation = type(plan.invalidation)(0.0, "missing")
    else:
        plan.targets = [0.0]
    result = env.system.engine.process_plan(plan)
    assert result.outcome is Outcome.REJECTED
    assert env.broker.sent == []
    env.system.close()


def test_demo_acceptance_order_check_rejection_never_sends(tmp_path):
    env = acceptance_env(tmp_path)
    env.broker.check_retcode = 10019
    result = env.system.engine.process_plan(ready_market_plan(env))
    assert result.outcome is Outcome.REJECTED
    assert env.broker.checked and env.broker.sent == []
    check = next(event for event in env.system.journal.events() if event["event_type"] == "order_check")
    assert check["payload"]["passed"] is False
    env.system.close()


@pytest.mark.parametrize("behavior,expected", [("timeout_executed", Outcome.ALREADY),
                                                ("timeout_not_executed", Outcome.UNCERTAIN)])
def test_demo_acceptance_uncertain_send_is_reconciled_without_blind_resend(tmp_path, behavior, expected):
    env = acceptance_env(tmp_path)
    env.broker.behaviors.append(behavior)
    plan = ready_market_plan(env)
    first = env.system.engine.process_plan(plan)
    assert first.outcome is expected
    assert len(env.broker.sent) == 1

    second = env.system.engine.process_plan(plan)
    assert second.outcome in (Outcome.ALREADY, Outcome.AWAITING)
    assert len(env.broker.sent) == 1
    env.system.close()


def test_demo_acceptance_position_is_managed_and_closed_through_existing_path(tmp_path):
    env = acceptance_env(tmp_path)
    plan = ready_market_plan(env)
    opened = env.system.engine.process_plan(plan)
    assert opened.outcome is Outcome.FILLED
    position = env.broker.positions[0]

    env.broker.now += pd.Timedelta(hours=4)
    report = env.system.run_cycle()
    assert any(action.kind == "flatten" and action.ok for action in report.actions)
    assert env.broker.positions == []
    trade = next(row for row in env.system.journal.trades() if row["position_id"] == position.ticket)
    assert trade["status"] == "closed"
    assert any(event["event_type"] == "deal_reconciled"
               for event in env.system.journal.events())
    assert any(event["event_type"] == "management_action"
               for event in env.system.journal.events())
    env.system.close()
