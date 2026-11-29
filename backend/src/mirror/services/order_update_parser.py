"""Turns Dhan's two shapes of "an order traded" into one.

The Live Order Update stream sends an ORDER: its cumulative `TradedQty` and
`AvgTradedPrice` at that moment, re-sent at every status change. The trade
book sends TRADES: one row per exchange execution. Both are reduced here to an
`OrderFillState` -- how much of one Dhan order has traded so far, and at what
average -- and the engine copies the INCREASE over what it last saw.

Written defensively, because the documentation leaves gaps (plan section 3):

  * Status arrives as "CANCELLED" in the field table and "Cancelled" in the
    sample. It is upper-cased, and it is NOT what decides a fill: a fill is
    `TradedQty` going up, whatever the status says -- which also covers the
    partial-fill status the stream's table does not list.
  * The F&O `Segment` letter is undocumented. It is not read at all; whether a
    message is a NIFTY option is decided by its `SecurityId` against our own
    instrument master, in the engine.
  * Dhan's timestamps are IST wall-clock strings with no offset.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional

from src.core.time_utils import IST

PRODUCT_INTRADAY = "INTRADAY"
PRODUCT_CARRYFORWARD = "CARRYFORWARD"

# Stream letters and trade-book words, to this application's two products.
# CNC / MTF / CO / BO are not option products here and are not copied.
_PRODUCTS = {
    "I": PRODUCT_INTRADAY, "INTRADAY": PRODUCT_INTRADAY,
    "M": PRODUCT_CARRYFORWARD, "MARGIN": PRODUCT_CARRYFORWARD,
}

_SIDES = {"B": "BUY", "BUY": "BUY", "S": "SELL", "SELL": "SELL"}


@dataclass(frozen=True)
class OrderFillState:
    order_no: str
    security_id: str
    side: str                       # BUY / SELL
    traded_quantity: int            # cumulative, units
    average_price: Optional[Decimal]
    product_raw: str
    product: Optional[str]          # INTRADAY / CARRYFORWARD / None = not copyable
    his_time_ist: Optional[datetime]
    status: str
    exchange_order_no: Optional[str] = None
    symbol: Optional[str] = None
    algo_id: Optional[str] = None
    lot_size: Optional[int] = None


def _decimal(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number > 0 else None


def _int(value: Any) -> int:
    try:
        return int(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError):
        return 0


def _time(value: Any) -> Optional[datetime]:
    """Dhan's "YYYY-MM-DD HH:MM:SS" (or ISO with T), IST, as an aware datetime."""
    if not value or not isinstance(value, str) or value.startswith("0001"):
        return None
    text = value.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def product_for(raw: Any) -> Optional[str]:
    return _PRODUCTS.get(str(raw or "").strip().upper())


def from_stream(payload: Dict[str, Any]) -> Optional[OrderFillState]:
    """One stream message, or None if it is not an order with something traded."""
    if str(payload.get("Type") or "").lower() != "order_alert":
        return None
    data = payload.get("Data")
    if not isinstance(data, dict):
        return None
    traded = _int(data.get("TradedQty"))
    side = _SIDES.get(str(data.get("TxnType") or "").strip().upper())
    order_no = str(data.get("OrderNo") or "").strip()
    security_id = str(data.get("SecurityId") or "").strip()
    if traded <= 0 or side is None or not order_no or not security_id:
        return None
    average = _decimal(data.get("AvgTradedPrice")) or _decimal(data.get("TradedPrice"))
    product_raw = str(data.get("Product") or data.get("ProductName") or "").strip()
    return OrderFillState(
        order_no=order_no,
        security_id=security_id,
        side=side,
        traded_quantity=traded,
        average_price=average,
        product_raw=product_raw,
        product=product_for(product_raw),
        his_time_ist=_time(data.get("LastUpdatedTime")) or _time(data.get("ExchOrderTime")),
        status=str(data.get("Status") or "").strip().upper(),
        exchange_order_no=str(data.get("ExchOrderNo") or "").strip() or None,
        symbol=str(data.get("DisplayName") or data.get("Symbol") or "").strip() or None,
        algo_id=str(data.get("AlgoId") or "").strip() or None,
        lot_size=_int(data.get("LotSize")) or None,
    )


def from_trade_book(rows: Iterable[Dict[str, Any]]) -> List[OrderFillState]:
    """Today's trade book, folded into one cumulative state per order."""
    grouped: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        order_no = str(row.get("orderId") or "").strip()
        quantity = _int(row.get("tradedQuantity"))
        price = _decimal(row.get("tradedPrice"))
        side = _SIDES.get(str(row.get("transactionType") or "").strip().upper())
        if not order_no or quantity <= 0 or side is None:
            continue
        entry = grouped.setdefault(order_no, {
            "row": row, "side": side, "quantity": 0, "value": Decimal("0"),
            "priced": 0, "time": None,
        })
        entry["quantity"] += quantity
        if price is not None:
            entry["value"] += price * quantity
            entry["priced"] += quantity
        when = _time(row.get("exchangeTime")) or _time(row.get("updateTime")) or _time(row.get("createTime"))
        if when is not None and (entry["time"] is None or when > entry["time"]):
            entry["time"] = when

    states: List[OrderFillState] = []
    for order_no, entry in grouped.items():
        row = entry["row"]
        average = (entry["value"] / entry["priced"]) if entry["priced"] == entry["quantity"] else None
        product_raw = str(row.get("productType") or "").strip()
        states.append(OrderFillState(
            order_no=order_no,
            security_id=str(row.get("securityId") or "").strip(),
            side=entry["side"],
            traded_quantity=entry["quantity"],
            average_price=average,
            product_raw=product_raw,
            product=product_for(product_raw),
            his_time_ist=entry["time"],
            status="TRADED",
            exchange_order_no=str(row.get("exchangeOrderId") or "").strip() or None,
            symbol=str(row.get("customSymbol") or row.get("tradingSymbol") or "").strip() or None,
        ))
    states.sort(key=lambda state: (state.his_time_ist or datetime.min.replace(tzinfo=IST), state.order_no))
    return states


def delta_price(
    previous_quantity: int,
    previous_average: Optional[Decimal],
    state: OrderFillState,
) -> Optional[Decimal]:
    """His price for just the NEW quantity, from the change in the average.

    (avg_now * qty_now - avg_before * qty_before) / (qty_now - qty_before).
    Unknown when either average is missing on a later fill.
    """
    added = state.traded_quantity - previous_quantity
    if added <= 0 or state.average_price is None:
        return None
    if previous_quantity == 0:
        return state.average_price
    if previous_average is None:
        return None
    value = state.average_price * state.traded_quantity - previous_average * previous_quantity
    price = value / added
    return price if price > 0 else None
