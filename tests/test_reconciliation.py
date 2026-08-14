from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from grid_bot.engine import GridEngine
from grid_bot.extended import ExtendedTrade, parse_account_message
from grid_bot.grid import GridPlan
from grid_bot.reconciliation import ExtendedReconciler

FIXTURE = Path(__file__).parent / "fixtures" / "extended_trade_message.json"


def trade_for_initial_order(plan: GridPlan) -> ExtendedTrade:
    raw = json.loads(FIXTURE.read_text())
    row = raw["data"]["trades"][0]
    row["externalOrderId"] = plan.orders[0].client_order_id
    row["price"] = str(plan.orders[0].limit_price)
    return parse_account_message(raw).trades[0]


def test_rest_reconciliation_recovers_missed_websocket_trade(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    trade = trade_for_initial_order(plan)
    report = ExtendedReconciler(engine).reconcile([trade], Decimal("0.00020"))
    assert report.processed_trade_ids == (trade.trade_id,)
    assert report.converged
    assert engine.net_position == Decimal("0.00020")
    assert len(engine.counter_intents) == 1


def test_rest_reconciliation_replay_is_idempotent(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    trade = trade_for_initial_order(plan)
    reconciler = ExtendedReconciler(engine)
    reconciler.reconcile([trade], Decimal("0.00020"))
    replay = reconciler.reconcile([trade], Decimal("0.00020"))
    assert replay.duplicate_trade_ids == (trade.trade_id,)
    assert replay.converged
    assert len(engine.counter_intents) == 1


def test_position_drift_halts_even_when_trade_history_has_no_missing_rows(
    plan: GridPlan,
) -> None:
    engine = GridEngine(plan)
    report = ExtendedReconciler(engine).reconcile([], Decimal("0.00010"))
    assert report.position_drift == Decimal("0.00010")
    assert not report.converged
    assert engine.halted
