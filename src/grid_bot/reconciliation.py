from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from grid_bot.engine import FillDisposition, GridEngine, UnknownOrderError
from grid_bot.extended import ExtendedTrade, TradeType


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    processed_trade_ids: tuple[str, ...]
    duplicate_trade_ids: tuple[str, ...]
    unknown_client_order_ids: tuple[str, ...]
    local_position: Decimal
    remote_position: Decimal
    position_drift: Decimal

    @property
    def converged(self) -> bool:
        return not self.unknown_client_order_ids and self.position_drift == 0


class ExtendedReconciler:
    """Feed authoritative REST history through the same idempotent fill path."""

    def __init__(self, engine: GridEngine) -> None:
        self.engine = engine

    def reconcile(
        self,
        trades: Iterable[ExtendedTrade],
        remote_position: Decimal,
    ) -> ReconciliationReport:
        processed: list[str] = []
        duplicates: list[str] = []
        unknown: list[str] = []

        for trade in sorted(trades, key=lambda value: (value.timestamp_ms, value.trade_id)):
            if trade.trade_type is not TradeType.TRADE:
                self.engine.halt_for_liquidation(
                    f"REST history contains {trade.trade_type}; remote position is authoritative"
                )
                continue
            try:
                result = self.engine.process_execution(trade.to_execution())
            except UnknownOrderError:
                unknown.append(trade.external_order_id)
            else:
                if result.disposition is FillDisposition.DUPLICATE_IGNORED:
                    duplicates.append(trade.trade_id)
                else:
                    processed.append(trade.trade_id)

        drift = remote_position - self.engine.net_position
        if unknown or drift != 0:
            self.engine.halt(
                "Extended reconciliation found unmanaged trades or position drift; "
                "manual/automated recovery is required"
            )

        return ReconciliationReport(
            processed_trade_ids=tuple(processed),
            duplicate_trade_ids=tuple(duplicates),
            unknown_client_order_ids=tuple(dict.fromkeys(unknown)),
            local_position=self.engine.net_position,
            remote_position=remote_position,
            position_drift=drift,
        )
