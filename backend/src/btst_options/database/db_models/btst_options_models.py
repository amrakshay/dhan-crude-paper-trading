"""BTST Options' journal and its book of legs. BTST_OPTIONS_PLAN.md section 4.

Four tables, three of them APPEND-ONLY. The exception is `btst_options_legs`,
and it is stated rather than assumed: a leg row is the open question "where is
this side of this day now", answered by changing it. Every change is ALSO
appended to `btst_options_events` before anything else happens, so the leg
row is the current state and the event table is how it got there.

**Why not the equity BTST module's tables.** `btst_sessions` carries a regime
gate and a filter funnel over 500 stocks; this strategy has neither, and
wants an option chain snapshot, a trigger, a stop and a state machine that
module has no columns for. The two strategies share a holding period and
nothing else.

Money is the `Money` type and timestamps are naive UTC (backend CLAUDE.md
section 3). `session_date` is an IST trading date.
"""
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from src.database.base import Money, PreciseDateTime, TimestampedModel

# What kind of run produced a session record. Per module: a stored vocabulary
# two strategies share would make their journals look comparable.
RUN_MARK = "MARK"      # 09:20: read the chain, choose the strikes, arm the legs
RUN_EXIT = "EXIT"      # 09:25 next day: sell what is still held
RUN_CLOSE = "CLOSE"    # 15:30: expire the triggers that never traded
RUN_KINDS = (RUN_MARK, RUN_EXIT, RUN_CLOSE)

STATUS_RUNNING = "RUNNING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"
# The market was not trading, so there was nothing to read. Not COMPLETED:
# the missed-run detector reads the two differently.
STATUS_SKIPPED = "SKIPPED"
STATUSES = (STATUS_RUNNING, STATUS_COMPLETED, STATUS_FAILED, STATUS_SKIPPED)

# How a held leg left.
EXIT_KIND_STOP = "STOP"    # R4
EXIT_KIND_TIME = "TIME"    # R5
EXIT_KINDS = (EXIT_KIND_STOP, EXIT_KIND_TIME)


class BtstOptionsSession(TimestampedModel):
    """One run of one job, for one portfolio, with what it saw."""

    __tablename__ = "btst_options_sessions"

    strategy_key = Column(String(64), nullable=False, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"), nullable=False, index=True)

    # The trading date the run is FOR. For a MARK and a CLOSE that is today;
    # for an EXIT it is the date the legs were ENTERED, so both halves of a
    # trade share a date.
    session_date = Column(Date, nullable=False, index=True)
    run_kind = Column(String(16), nullable=False, index=True)
    status = Column(String(16), nullable=False, index=True)
    started_at = Column(PreciseDateTime, nullable=False, index=True)
    completed_at = Column(PreciseDateTime, nullable=True)

    # --- the mark's inputs ------------------------------------------------
    expiry_date = Column(Date, nullable=True)
    # Whether today was itself an expiry day, so next week's contract was used
    # (Addendum A). Stored, because the master that answered it changes.
    is_expiry_day = Column(Boolean, nullable=True)
    chain_at = Column(PreciseDateTime, nullable=True)   # when the snapshot was taken
    spot = Column(Money, nullable=True)                 # NIFTY at the snapshot
    equity = Column(Money, nullable=True)               # what the lots were sized on
    lots = Column(Integer, nullable=True)

    # The rules in force, read whole: R1-R6 as they were when this ran.
    parameters_json = Column(Text, nullable=True)
    # Why it ended as it did. Always set for SKIPPED and FAILED.
    message = Column(String(500), nullable=True)

    __table_args__ = (
        Index("ix_btst_options_sessions_lookup", "strategy_key", "session_date", "run_kind"),
    )

    def __repr__(self) -> str:
        return (
            f"<BtstOptionsSession({self.strategy_key} {self.session_date} "
            f"{self.run_kind} {self.status})>"
        )


class BtstOptionsCandidate(TimestampedModel):
    """One strike of the chain at the mark, chosen or not.

    So "why THIS strike" is answerable later without the chain, which is gone
    a second after it was read.
    """

    __tablename__ = "btst_options_candidates"

    session_id = Column(
        Integer, ForeignKey("btst_options_sessions.id"), nullable=False, index=True
    )
    option_type = Column(String(2), nullable=False)
    security_id = Column(String(32), nullable=True)
    strike = Column(Money, nullable=False)
    price = Column(Money, nullable=True)
    in_range = Column(Boolean, nullable=False)
    chosen = Column(Boolean, nullable=False)

    __table_args__ = (
        Index("ix_btst_options_candidates_session_side", "session_id", "option_type"),
    )


class BtstOptionsLeg(TimestampedModel):
    """One side (CE or PE) of one trading day: its mark, trigger, fill, stop and exit.

    **The one table here that is UPDATED**, and only through
    `BtstOptionsLegRepository.move`, which validates the transition against
    `leg_states.TRANSITIONS` and appends the event first.

    The unique constraint IS rule R6 at the database: one leg per side, per
    day, per portfolio. A second BUY on the same side the same day cannot be
    recorded, whatever the code above it gets wrong.
    """

    __tablename__ = "btst_options_legs"

    strategy_key = Column(String(64), nullable=False, index=True)
    portfolio_id = Column(Integer, ForeignKey("portfolios.id"), nullable=False, index=True)
    mark_session_id = Column(
        Integer, ForeignKey("btst_options_sessions.id"), nullable=False, index=True
    )
    session_date = Column(Date, nullable=False, index=True)
    option_type = Column(String(2), nullable=False)

    state = Column(String(16), nullable=False, index=True)
    # The last transition's reason, in a sentence. The full history is in
    # btst_options_events.
    state_reason = Column(String(500), nullable=True)

    # --- the contract (null for a leg that found no strike) ---------------
    security_id = Column(String(32), nullable=True, index=True)
    display_name = Column(String(64), nullable=True)
    strike = Column(Money, nullable=True)
    expiry_date = Column(Date, nullable=True)
    lot_size = Column(Integer, nullable=True)

    # --- R2/R3: the mark and the trigger ----------------------------------
    mark_price = Column(Money, nullable=True)
    trigger_price = Column(Money, nullable=True)
    lots = Column(Integer, nullable=True)            # D5, sized at the mark
    sizing_equity = Column(Money, nullable=True)

    # --- the entry ----------------------------------------------------------
    triggered_at = Column(PreciseDateTime, nullable=True)
    trigger_ltp = Column(Money, nullable=True)       # the price that fired it
    entry_order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)
    entry_price = Column(Money, nullable=True)       # average fill
    entered_at = Column(PreciseDateTime, nullable=True)
    quantity = Column(Integer, nullable=True)        # units actually filled

    # --- R4: the stop -------------------------------------------------------
    stop_price = Column(Money, nullable=True)

    # --- R5: the exit ----------------------------------------------------------
    exit_due_date = Column(Date, nullable=True)      # next trading day
    exit_kind = Column(String(8), nullable=True)     # STOP / TIME
    exit_order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)
    exit_price = Column(Money, nullable=True)
    exited_at = Column(PreciseDateTime, nullable=True)
    # Minutes after 09:25 the time exit actually sold. Stored, not derived.
    exit_delay_minutes = Column(Integer, nullable=True)

    # --- the result, from prices actually paid (not the backtest's) ---------
    gross_pnl = Column(Money, nullable=True)
    charges = Column(Money, nullable=True)
    net_pnl = Column(Money, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "strategy_key", "portfolio_id", "session_date", "option_type",
            name="uq_btst_options_legs_one_per_side_per_day",
        ),
        Index("ix_btst_options_legs_live", "strategy_key", "portfolio_id", "state"),
    )

    def __repr__(self) -> str:
        return (
            f"<BtstOptionsLeg({self.session_date} {self.option_type} "
            f"{self.strike} {self.state})>"
        )


class BtstOptionsEvent(TimestampedModel):
    """One change of a leg's state. Append-only, and written BEFORE the order."""

    __tablename__ = "btst_options_events"

    leg_id = Column(Integer, ForeignKey("btst_options_legs.id"), nullable=False, index=True)
    from_state = Column(String(16), nullable=True)   # null for the leg's creation
    to_state = Column(String(16), nullable=False)
    at = Column(PreciseDateTime, nullable=False, index=True)
    ltp = Column(Money, nullable=True)               # the price seen, if any
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)
    reason = Column(String(500), nullable=False)
