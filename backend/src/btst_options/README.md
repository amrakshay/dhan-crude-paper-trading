# BTST Options (Sanket) — `nse-btst-options`

NIFTY weekly options bought on a +50% jump from their 09:20 price and held
overnight. The plan, the decisions and the as-built notes are in
`BTST_OPTIONS_PLAN.md` at the repository root; the research is in
`experiments/sanket-btst-momentum/`. Paper only (root `CLAUDE.md` §1).

## One day

| When (IST) | Who | What |
|---|---|---|
| 08:45 | clock, `preflight.py` | instrument master has a tradeable weekly, credentials, not synthetic; WARNING alert on a problem |
| 09:20 | clock, `marker.py` | option chain read; per side the strike nearest Rs 62.5 in Rs 50-75 becomes an ARMED leg with trigger = 1.5x; contracts pinned to the feed (`pins.py`) |
| 09:20-15:29:59 | `leg_watcher.py` (`btst-options-legs`, 500 ms) | LTP >= trigger -> MARKET buy (`execution.py`); a held leg's LTP <= 0.5x fill -> sell |
| 15:30 | clock, `exit_service.close_out` | ARMED legs that never triggered -> NOT_TRIGGERED |
| 09:25 next trading day | clock, `exit_service.run_exit` | every due leg sold; bounded only at the bottom; CRITICAL alert if anything is still held |

## Rules that will bite a change

- **`rules.py` is pure and pinned to the backtest** by
  `tests/test_btst_options_parity.py` (golden fixture from the experiment's own
  trades, regenerated with `scripts/make_btst_options_golden_fixture.py`).
  Change the rule in the experiment first, re-measure, then here.
- **Sells sell what is HELD** (`min(held, recorded)`), never the recorded
  quantity, for the reason `backend/CLAUDE.md` §10h gives for BTST.
- **Unarmed places nothing, buy or sell.** A held leg stays held and the exit
  job alerts. This differs from the plan's original rollback text; see the plan
  §10.2.
- **The exit sells only into today's trading**, proven by the exchange's last
  trade time or by NIFTY's own bars for today. On a holiday the leg is held and
  its due date moves on; with no proof it holds, alerts and asks again.
- **Lateness is recorded, not hidden**: `EXITED_LATE` with minutes.
- **The watcher is off the tick path**: its own task and session, reads the
  book, never acts on a missing price or one from before today's open.
- `/api/btst-options/health` is admin-only; the rest of the router is open to
  any signed-in user. The page is not gated by the strategy toggle.
