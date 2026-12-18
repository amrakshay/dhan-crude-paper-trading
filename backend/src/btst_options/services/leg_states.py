"""The life of one leg -- one side (CE or PE) of one day -- as a closed table.

BTST_OPTIONS_PLAN.md section 3.2. Every change of state goes through
`check_transition`, and the repository refuses any other way of writing one,
so a leg can never be in a state this table does not allow it to reach.

R6 is a property of the table, not of the code that calls it: there is no
path from any state back to ARMED, so a side that was stopped, or whose
trigger expired, can never be bought again the same day.

    ARMED ──trigger──▶ FILLING ──fill──▶ FILLED ──stop──▶ STOPPED
      │                   │                 │
      │                   └─refused─▶ NOT_ENTERED
      ├─refused─▶ NOT_ENTERED          ├─09:25 next day─▶ EXITED | EXITED_LATE | NOT_HELD
      └─15:30─▶ NOT_TRIGGERED          └─exit refused──▶ FAILED ──retry──▶ (the same exits, or STOPPED)

    NO_STRIKE / NO_SESSION / NO_CAPITAL / MARK_FAILED -- written INSTEAD of
    ARMED at the mark, and terminal.
"""
from typing import Dict, FrozenSet

# --- at the mark: a leg that will never trade today --------------------------
NO_STRIKE = "NO_STRIKE"        # nothing priced within the premium range
NO_SESSION = "NO_SESSION"      # the market is not trading (a holiday)
NO_CAPITAL = "NO_CAPITAL"      # equity below one lot's capital
MARK_FAILED = "MARK_FAILED"    # the chain could not be read

# --- watching for the trigger --------------------------------------------------
ARMED = "ARMED"
FILLING = "FILLING"            # the BUY is sent; its result is not yet recorded

# --- entered, and held -----------------------------------------------------------
FILLED = "FILLED"
# The exit was attempted and did not sell. STILL OPEN: the stop still watches
# it and the exit retries. Counts as open everywhere, so the alarm keeps firing.
FAILED = "FAILED"

# --- ended -------------------------------------------------------------------------
NOT_ENTERED = "NOT_ENTERED"    # triggered but the BUY was refused or filled nothing
NOT_TRIGGERED = "NOT_TRIGGERED"  # the trigger never traded before the close
STOPPED = "STOPPED"            # R4: sold at the stop
EXITED = "EXITED"              # R5: sold at 09:25 next day
# Sold by the time exit, but late -- the process was down at 09:25, or the
# order could not be placed until later. Its own status for the reason the
# equity BTST module gives: a late exit recorded as a normal one would turn
# this strategy into a worse one while every report went on looking fine.
EXITED_LATE = "EXITED_LATE"
# Not held when the exit ran (closed by hand, or settled at expiry). Nothing
# sold, nothing held, and the row says both.
NOT_HELD = "NOT_HELD"

MARK_TERMINAL: FrozenSet[str] = frozenset({NO_STRIKE, NO_SESSION, NO_CAPITAL, MARK_FAILED})
WATCHING: FrozenSet[str] = frozenset({ARMED, FILLING})
OPEN: FrozenSet[str] = frozenset({FILLED, FAILED})
ENDED: FrozenSet[str] = frozenset(
    {NOT_ENTERED, NOT_TRIGGERED, STOPPED, EXITED, EXITED_LATE, NOT_HELD}
)
TERMINAL: FrozenSet[str] = MARK_TERMINAL | ENDED
# The states a leg may be CREATED in.
INITIAL: FrozenSet[str] = MARK_TERMINAL | {ARMED}
STATES: FrozenSet[str] = MARK_TERMINAL | WATCHING | OPEN | ENDED

_EXITS = frozenset({EXITED, EXITED_LATE, NOT_HELD, FAILED, STOPPED})

TRANSITIONS: Dict[str, FrozenSet[str]] = {
    ARMED: frozenset({FILLING, NOT_ENTERED, NOT_TRIGGERED}),
    FILLING: frozenset({FILLED, NOT_ENTERED}),
    FILLED: _EXITS,
    FAILED: _EXITS,
    **{state: frozenset() for state in TERMINAL},
}

# A stored string; keep it short and stable.
assert all(len(state) <= 16 for state in STATES)
assert set(TRANSITIONS) == STATES


class IllegalTransition(Exception):
    """A leg asked to move somewhere the table does not allow."""


def check_transition(current: str, new: str) -> None:
    if current not in STATES:
        raise IllegalTransition(f"unknown leg state {current!r}")
    if new not in STATES:
        raise IllegalTransition(f"unknown leg state {new!r}")
    if new not in TRANSITIONS[current]:
        allowed = ", ".join(sorted(TRANSITIONS[current])) or "nothing (terminal)"
        raise IllegalTransition(f"a {current} leg cannot become {new}; it may become {allowed}")


def check_initial(state: str) -> None:
    if state not in INITIAL:
        raise IllegalTransition(
            f"a leg starts as ARMED or a mark outcome ({', '.join(sorted(MARK_TERMINAL))}), "
            f"not {state!r}"
        )
