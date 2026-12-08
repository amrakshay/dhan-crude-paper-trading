"""The Dhan mirror's own tables (DHAN_MIRROR_PLAN.md section 7).

`mirror_dhan_orders`  one row per REAL Dhan order seen, holding the cumulative
                      traded quantity and average price last seen for it. This
                      is the de-duplication memory: the stream sends an order
                      several times (pending, part-filled, traded), and the
                      trade book re-reports what the stream already delivered.
                      A fill is the INCREASE over what is here. Updated.
`mirror_positions`    the operator's real position per contract, as the mirror
                      has watched it form (decision D2: the mirror is started
                      flat and keeps this itself, because his positions cannot
                      be read -- that URL also exits them). Updated: it is live
                      state; its history is `mirror_fills`.
`mirror_fills`        one row per leg of a real fill (an ENTRY, an EXIT, or
                      both when a fill goes through zero) per portfolio, with
                      what was done about it and the paper result beside his.
                      Append-only apart from the paper result, written once the
                      paper order has finished.
"""
from sqlalchemy import Column, ForeignKey, Integer, String, UniqueConstraint

from src.database.base import Money, PreciseDateTime, TimestampedModel

# mirror_fills.leg
LEG_ENTRY = "ENTRY"
LEG_EXIT = "EXIT"

# mirror_fills.source
SOURCE_STREAM = "STREAM"
SOURCE_TRADE_BOOK = "TRADE_BOOK"
SOURCE_TRADE_POLL = "TRADE_POLL"   # the market-hours trade-book poll (the stream's backstop)
SOURCE_EXPIRY = "EXPIRY"      # not a fill: his position settled at expiry

# mirror_fills.outcome
OUTCOME_COPIED = "COPIED"              # paper filled the whole leg
OUTCOME_PARTIAL = "PARTIAL"            # paper filled part of it
OUTCOME_REFUSED = "REFUSED"            # paper order refused (funds, limits, no book)
OUTCOME_MISSED = "MISSED"              # an entry seen late (trade book): not copied
OUTCOME_NOT_ARMED = "NOT_ARMED"        # enabled, not armed: journalled only
OUTCOME_NO_PORTFOLIO = "NO_PORTFOLIO"  # armed, but no portfolio runs the strategy
OUTCOME_NOTHING_HELD = "NOTHING_HELD"  # an exit, and paper held nothing to sell
OUTCOME_IGNORED = "IGNORED"            # not copyable (uneven lots, unknown product)
OUTCOME_SAFETY_CLOSE = "SAFETY_CLOSE"  # paper held more than he does: closed
OUTCOME_EXPIRED = "EXPIRED"            # his contract expired: settled, no trade

OUTCOMES = (
    OUTCOME_COPIED, OUTCOME_PARTIAL, OUTCOME_REFUSED, OUTCOME_MISSED,
    OUTCOME_NOT_ARMED, OUTCOME_NO_PORTFOLIO, OUTCOME_NOTHING_HELD,
    OUTCOME_IGNORED, OUTCOME_SAFETY_CLOSE, OUTCOME_EXPIRED,
)


class MirrorDhanOrder(TimestampedModel):
    __tablename__ = "mirror_dhan_orders"
    __table_args__ = (UniqueConstraint("strategy_key", "order_no", name="uq_mirror_dhan_order"),)

    strategy_key = Column(String(64), nullable=False, index=True)
    order_no = Column(String(32), nullable=False, index=True)
    security_id = Column(String(32), nullable=False, index=True)
    side = Column(String(8), nullable=False)
    traded_quantity = Column(Integer, nullable=False)
    average_price = Column(Money, nullable=True)
    last_seen_at = Column(PreciseDateTime, nullable=False)


class MirrorPosition(TimestampedModel):
    __tablename__ = "mirror_positions"
    __table_args__ = (UniqueConstraint("strategy_key", "security_id", name="uq_mirror_position"),)

    strategy_key = Column(String(64), nullable=False, index=True)
    security_id = Column(String(32), nullable=False, index=True)
    trading_symbol = Column(String(64), nullable=True)
    net_quantity = Column(Integer, nullable=False)          # his, signed, in units
    average_price = Column(Money, nullable=True)            # his, of the open quantity
    realized_pnl = Column(Money, nullable=False)            # his, gross, since mirroring began


class MirrorFill(TimestampedModel):
    __tablename__ = "mirror_fills"

    strategy_key = Column(String(64), nullable=False, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"), nullable=True, index=True)
    dhan_order_no = Column(String(32), nullable=False, index=True)
    dhan_exchange_order_no = Column(String(32), nullable=True)
    security_id = Column(String(32), nullable=False, index=True)
    trading_symbol = Column(String(64), nullable=True)
    side = Column(String(8), nullable=False)                # BUY / SELL, his
    leg = Column(String(8), nullable=False)                 # ENTRY / EXIT
    quantity = Column(Integer, nullable=False)              # units, his
    lots = Column(Integer, nullable=True)
    product = Column(String(16), nullable=True)             # INTRADAY / CARRYFORWARD
    his_price = Column(Money, nullable=True)
    his_time = Column(PreciseDateTime, nullable=True)       # naive UTC
    received_at = Column(PreciseDateTime, nullable=False)   # naive UTC
    source = Column(String(16), nullable=False)
    algo_id = Column(String(64), nullable=True)
    his_position_after = Column(Integer, nullable=True)
    his_realized_pnl = Column(Money, nullable=True)         # on an EXIT leg, gross
    outcome = Column(String(16), nullable=False, index=True)
    reason = Column(String(500), nullable=False)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True, index=True)
    paper_quantity = Column(Integer, nullable=True)
    paper_price = Column(Money, nullable=True)
    paper_filled_at = Column(PreciseDateTime, nullable=True)
