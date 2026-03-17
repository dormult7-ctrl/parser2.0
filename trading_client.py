from __future__ import annotations

"""
Вспомогательные структуры для торговли через CLOB Polymarket.

Пока реализован только dry‑run план закрытия позиции, без реальной отправки ордеров.
"""

from dataclasses import dataclass
from typing import Optional


@dataclass
class ClosePlan:
    """План закрытия позиции (dry‑run)."""

    title: str
    outcome: str  # YES / NO
    size: float
    est_price: Optional[float]  # ориентировочная цена закрытия
    token_id: Optional[str] = None  # будет использоваться при реальной торговле
    side: str = "SELL"  # для закрытия позиции всегда SELL


def build_close_plan(
    title: str,
    outcome: str,
    size: float,
    cur_price: Optional[float],
    best_bid: Optional[float] = None,
) -> ClosePlan:
    """
    Строит план закрытия позиции без реальной торговли.

    Пока просто берём текущую цену / bid, чтобы показать пользователю.
    """

    est = None
    if best_bid is not None:
        est = best_bid
    elif cur_price is not None:
        est = cur_price

    return ClosePlan(
        title=title,
        outcome=outcome,
        size=size,
        est_price=est,
    )

