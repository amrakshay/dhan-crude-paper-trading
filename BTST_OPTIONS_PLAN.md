# BTST Options (Sanket) — integration plan

Automate Sanket Thakar's "BTST BUY NFY 50 prem" as a paper strategy: NIFTY weekly
options, bought on a +50% jump and held overnight. It gets its own ₹3,00,000
portfolio and trades without a human. Strategy key `nse-btst-options`, label
"BTST Options (Sanket)".

Status: **BUILT on branch `feature/btst-options`, 2026-12-18; not merged, not
pushed, not live.** Phases 1-6 committed and the spare-port rehearsal done; the
go-live steps in section 10 are the operator's. Research is in
`experiments/sanket-btst-momentum/` (README has every number quoted here).

---

## 1. Decisions

| # | Decision | Who / when |
|---|---|---|
| D1 | Follow **Sanket's rules only**. No drawdown rule, no trend filter, no parameter changes from the research. | Operator, 2026-12-18 |
| D2 | Own portfolio **"BTST Options (Sanket)", ₹3,00,000**, attached to this strategy only. | Operator, 2026-12-18 |
| D3 | **Fully automatic:** enabled + armed, no human step in the daily loop. | Operator, 2026-12-18 |
| D4 | **Expiry day (Tuesday, or whatever day the master says):** mark and buy **next week's** contract. This is Addendum A, the version we backtested. | Operator, 2026-12-18 |
| D5 | **Size: ₹50,000 per lot, cut after losses, never above the start.** lots = min(6, floor(sizing capital ÷ 50,000)), where sizing capital = min(₹3,00,000, current equity). 6 lots per side to start. | Operator, 2026-12-18 |
| D6 | **Armed from day one.** No shadow week. The first market day after it ships trades paper money. The rehearsal in Phase 7 happens before that day, on recorded data. | Operator, 2026-12-18 |
| D7 | Fills follow the house rule: **pessimistic**. A trigger fires on the live LTP, then a MARKET order pays the ask and walks the book with the usual slippage. Sanket's AlgoTest fills at the trigger price exactly, so expect live results to be slightly worse than his. | `CLAUDE.md` §4 (not a new decision) |

What the research says, so nobody is surprised later. 2022–24 passed (₹1.72L on 1 lot, t 2.25). 2025–Nov 2026 failed (₹80k, t 0.80; 2026 −₹2.5k). At 6 lots, the backtested worst drawdown was about −₹1.85L (−62% of ₹3L). D5 shrinks lots after losses, so a live drawdown is cushioned but not prevented.

## 2. The rules as the code will run them

Sanket's six rules (R1–R6, from the video) with the house reading of each. P-numbers point at the experiment's pre-registration.

| # | Rule | How the code does it |
|---|---|---|
| R1 | NIFTY, nearest weekly, CE and PE, BUY only. | Expiries come from the instrument master (`list_expiries("NIFTY","OPTIDX")`), never from a weekday. If `expiries[0] == today`, use `expiries[1]` (D4). |
| R2 | At **09:20**, on each side, mark the option whose premium is **closest to ₹62.5 within ₹50–75**. None in range means no trade on that side today. | One `/optionchain` call for the chosen expiry at 09:20:00 (already allowlisted; the 3 s rate limit is fine). `last_price` per strike; nearest 62.5; a tie goes to the strike nearer ATM. Journal every candidate. |
| R3 | **Buy** only if the marked option trades at **1.5× the 09:20 price**, at any time that day. | trigger = ceil-to-tick(1.5 × mark). A watcher reads the pinned contract's LTP from `MarketBook`. LTP ≥ trigger sends a MARKET BUY. The trigger stays live until **15:29:59**; an untriggered side is then closed as `NOT_TRIGGERED`. |
| R4 | **Stop 50% below the entry**, no target. | stop = floor-to-tick(0.5 × the actual fill price). LTP ≤ stop during market hours sends a MARKET SELL. It stays live overnight and through the next morning, so a gap below the stop sells at the first tick after 09:15. |
| R5 | Otherwise **sell at 09:25 next trading day**. | Exit job at 09:25:00, bounded only at the bottom (late is better than never), the BTST "defended exit". `EXITED_LATE` records the delay. |
| R6 | Each side at most once a day; no re-entry after a stop. Both sides may trigger. | A leg row per side per day. Its state machine has no path back to `ARMED`. |

**Size (D5):** read once at the 09:20 mark and stored on the leg, so a mid-day mark does not change a decision already made.

**Product:** `CARRYFORWARD`. Otherwise the risk desk squares off INTRADAY at 15:25.

## 3. Architecture

A new package `backend/src/btst_options/`, shaped like `src/btst/`. It reuses the clock, the defended-exit pattern, alerts and the health-tab layout. It does not reuse the equity scan, the universe subscription or `BtstParameters`.

```
conf/strategies/nse-btst-options.yaml   what the strategy IS (rules R1-R6 as parameters, read-only)
src/btst_options/
  database/   models + repository (journal append-only; legs updated)
  services/
    module_hooks.py     tick_strategy / detect_missed for the shared strategy clock
    marker.py           09:20: pick expiry, call /optionchain, choose strikes, size, write legs
    leg_watcher.py      off-tick task: buy-stop triggers and stop-losses on live LTP
    exit_service.py     09:25 defended exit; NOT_HELD / EXITED_LATE / stuck alert
    sizing.py           D5
    calendar.py         is today a session? next trading day? (see §6.4)
    health_service.py   is THIS strategy healthy
  routes/ controllers/ api_schemas/
frontend/src/pages/BtstOptionsPage.jsx + components
```

### 3.1 Who does what, through one day

| Time (IST) | Actor | What happens |
|---|---|---|
| 08:45–09:14 | clock (`tick_strategy`) | **Pre-flight:** master holds a NIFTY weekly for today's need (else refresh it); token valid; feed connected. Failure raises an alert; the mark will be attempted anyway. |
| 09:15–09:20 | clock | Pins yesterday's open legs. The leg watcher handles a gap-down stop; the exit job is due at 09:25. |
| **09:20:00** | marker | Session check (§6.4). Choose the expiry (D4) and take one chain snapshot. Pick the CE and PE strikes, compute trigger, lots and stop rule, and write two legs as `ARMED`, or `NO_STRIKE` / `NO_SESSION`. Pin the two contracts. |
| 09:20–15:29 | leg watcher (every 500 ms, own session, never on the tick path) | `ARMED` + LTP ≥ trigger: check `is_armed`, `can_execute_continuously` and funds, then `submit_paper_order(MARKET, BUY, lots, strategy_key, portfolio_id, product=CARRYFORWARD)`, and the leg goes `FILLED` with its stop. `FILLED` + LTP ≤ stop: MARKET SELL, and the leg goes `STOPPED`. |
| **09:25** next trading day | exit service | Every `FILLED` leg due today: MARKET SELL the held quantity, and the leg goes `EXITED` (or `EXITED_LATE`, `NOT_HELD`, `FAILED` with an alert). Pins are released once flat. |
| 15:30 | clock | Untriggered legs go `NOT_TRIGGERED`, and their pins are released. |
| 15:45 | clock | Refresh NIFTY's own daily bar (one `/charts/historical` call), so this strategy's calendar does not depend on the swing or VCP nightlies. |

### 3.2 Leg state machine

```
ARMED ──trigger──▶ FILLING ──fill──▶ FILLED ──stop──▶ STOPPED
  │                   │                 │
  │                   └─refused─▶ NOT_ENTERED (reason: unarmed/funds/clock/no book)
  ├─15:30─▶ NOT_TRIGGERED            └─09:25 next day─▶ EXITED | EXITED_LATE | NOT_HELD | FAILED
NO_STRIKE / NO_SESSION / MARK_FAILED  (terminal, written instead of ARMED)
```

**Every transition is written to an append-only events table** before the order call. A restart reads `ARMED`/`FILLING`/`FILLED` legs back, re-pins them and carries on. Pins are in memory and are lost on restart; the leg rows are not.

**Unarmed (disarmed later):** the same machine runs and journals `WOULD_BUY` / `WOULD_SELL`, and places nothing. That is the house "arming is a safeguard, not a mode" rule.

## 4. Tables (one migration)

| Table | Kind | Holds |
|---|---|---|
| `btst_options_sessions` | append-only | One row per (day, portfolio, run kind MARK/EXIT/CLOSE): status, expiry chosen, whether it was an expiry day, the chain snapshot time, NIFTY spot, error. `ran_on_day` gives idempotence. |
| `btst_options_candidates` | append-only | Every strike in the chain on each side with its 09:20 price, so "why this strike" is answerable later. |
| `btst_options_legs` | **updated** (the one mutable table) | day, side, security_id, strike, expiry, mark, trigger, lots, sizing capital, state, fill price/time, order ids, stop, exit price/time/reason, delay minutes, gross/charges/net. |
| `btst_options_events` | append-only | Every state transition with time, LTP seen, and reason. |

Money is `Decimal` and timestamps are naive UTC (house rules).

## 5. Strategy YAML (sketch)

```yaml
key: nse-btst-options
label: "BTST Options (Sanket)"
enabled_by_default: false
underlying: NIFTY (NSE_FNO)
instrument_sets:            # IDENTICAL ingestion signature to nse-options-trader / nse-dhan-mirror
  - OPTIDX, code 2, lot_size_source: master, max_days_to_expiry: 70, role: index_options
reference_instruments: NIFTY index (IDX_I 13), role regime_index   # calendar + missed-run check
charges: { rate_card: nse-equity-options }
margin:  { model: nse_span, card: nse-span }    # long option = premium only
subscription: { kind: positions }               # held + pinned
capabilities: [live-price, price-chart, trade-notes, pnl-reports]
automation: { automated: true, armed_by_default: false, max_lots_per_order: 6 }
btst_options:               # R1-R6, read-only, greppable against section 2
  mark_at: "09:20"; premium_min: 50; premium_max: 75; premium_target: 62.5
  trigger_multiple: 1.5; stop_fraction: 0.5; exit_at: "09:25"; trigger_until: "15:29:59"
  capital_per_lot: 50000; max_lots: 6; expiry_day: next_weekly
```

`armed_by_default` stays false. D6 is met by arming it from the Strategies page in Phase 7, which keeps the arming switch an explicit act.

## 6. Hard parts, and how each is handled

1. **No stop order type exists.** The paper engine has MARKET and LIMIT only, and no DAY validity. The buy-stop and stop-loss are watcher-held "virtual" orders that fire MARKET orders. *Consequences:*
   - nothing is blocked in the portfolio until the trigger fires;
   - the fill is at the ask, not at the trigger price;
   - a fast option can fill well above 1.5×. The gap is recorded on every leg and shown on the page, because it is the measurement that matters.
2. **Restart safety.** State lives in `btst_options_legs`, not in memory. On startup: re-pin, `resync()`, resume the watcher. The defended exit covers a restart over 09:25.
3. **Instrument master freshness.** Nothing refreshes it on a schedule. The pre-flight refreshes it when no NIFTY weekly expiring on or after the needed expiry is known (the mirror's pattern). A failure is a CRITICAL alert before 09:20.
4. **Holidays.** `market_clock` has no holiday list. The marker's session check passes only if NIFTY's LTP has updated since 09:15 today and the chain returns today's prices; otherwise it writes `NO_SESSION`. "Next trading day" for the exit is simply the next session where the check passes. The exit job is due from 09:25 on the next weekday and waits; it does not fire on a holiday.
5. **Missed runs.** `detect_missed` checks the MARK run against NIFTY's daily-bar calendar, which this module refreshes itself at 15:45 (§3.1).
6. **NIFTY gets a third claimant.**
   - The instrument set must produce the identical ingestion signature.
   - Every order passes `strategy_key`.
   - `tests/test_strategies_registry.py:101-104` (the NIFTY claimer set) is updated deliberately.
7. **Expiry settlement.** `nse_span` brings expiry settlement. A leg should never be held into expiry, because Monday's leg exits Tuesday 09:25. If an exit fails all of expiry day, settlement at intrinsic value is the backstop, and it is CRITICAL-alerted.
8. **The 09:20 snapshot vs the backtest.** The backtest used the 09:15 bar's close. The live mark uses the 09:20:00 chain snapshot. These are the same moment, from a different source.

## 7. Phases

Each phase ends with the full test suite green (including the safety suites) and a commit on `feature/btst-options`. Pushing waits for the operator's OK.

### Phase 1 — Skeleton, visible and OFF (S)
- YAML, `MODULE_HOOKS` entry, hook stubs (policies/settings empty), registry test update (NIFTY claimers).
- Portfolio creation script: "BTST Options (Sanket)", ₹3,00,000, attached to `nse-btst-options` only. Not run until Phase 7.
- **Exit criteria:**
  - the strategy appears on the Strategies page and can be enabled;
  - it subscribes to nothing while off;
  - `test_no_real_orders`, `test_outbound_hosts` and `test_strategy_toggles` pass.

### Phase 2 — Tables and the pure state machine (M)
- Migration, models, repository (append-only guards like `btst_repository`).
- `sizing.py` (D5), strike selection (R2 incl. tie rule), tick rounding, expiry choice (D4), and the leg state machine as pure functions.
- **Tests:**
  - every transition, and every illegal transition refused;
  - sizing at ₹3L, ₹2.9L, ₹49k and after profits (never above 6);
  - expiry-day contract choice from a fixture master;
  - a tie in the strike choice.

### Phase 3 — Market data: pre-flight, 09:20 mark, pins (M)
- Pre-flight (master freshness, token, feed), `calendar.py` session check, `marker.py` (one chain call, candidates journalled), pin management and restart re-pin, 15:45 NIFTY bar refresh.
- **Tests:**
  - a fake chain gives the expected strikes;
  - no strike in range gives `NO_STRIKE`;
  - a stale chain or frozen LTP gives `NO_SESSION`;
  - a restart re-pins open legs;
  - only allowlisted Dhan URLs are used.

### Phase 4 — Execution: triggers, stops, the 09:25 exit (L)
- `leg_watcher` task (registered in `TASK_DESCRIPTIONS` and `expected_task_names`, started in `main.py`). `exit_service` is a copy of the BTST defended exit, including NOT_HELD and the stuck-exit alert. The 15:30 close-out of untriggered legs.
- Every order goes through `submit_paper_order(..., strategy_key="nse-btst-options", product="CARRYFORWARD")`, after `is_armed` and `can_execute_continuously`.
- **Tests:**
  - armed: places orders; unarmed: journals only;
  - trigger then immediate stop;
  - gap-down stop at 09:15;
  - exit after a restart at 09:40 records `EXITED_LATE`;
  - a funds refusal gives `NOT_ENTERED`;
  - a position already stopped gives `NOT_HELD` at 09:25;
  - a disabled strategy freezes everything.

### Phase 5 — Parity with the backtest (M)
- `scripts/make_btst_options_golden_fixture.py`: take ~30 historical days from the experiment's Dhan 5-min option bars (normal days, expiry days, gaps, both sides triggering).
- Feed each day's bars through the live state machine as an LTP path: open, then high and low in the pessimistic order, then close.
- **Test `test_btst_options_parity.py`:** the marked strikes, trigger bars, stop/exit reasons and exit prices match `trades_devx_pess.json` day for day.
  - Fills may differ: book vs bar. That difference is documented, not hidden.
- This is the equivalent of the VCP golden test. A rule change after go-live goes into the experiment first.

### Phase 6 — Alerts, health tab, page (M)
- **Alerts** (`alert_catalogue.py`, scoped to this strategy):
  - leg filled, stopped, exited (INFO);
  - mark failed, pre-flight failed, `NO_SESSION` on a weekday (WARNING);
  - exit stuck, held into expiry day (CRITICAL).
  - De-duplicated per the house rule.
- **Health tab** (admin-only): last mark, watcher heartbeat, pins, open legs, next due job. A no-secrets assertion for every field.
- **Page `/btst-options`:**
  - Today: both marked legs, trigger, live LTP and distance, state, P&L.
  - Journal: day by day, with the candidates behind each choice.
  - Performance: equity curve, by month, against the backtest's expectation band; fill vs trigger gap.
  - Rules: R1–R6 read-only.
  - Health and Alerts (admin).
  - How it works.
  - Route, navigation and role-pages entries.

### Phase 7 — Rehearsal and go-live (S)
- **Rehearsal on a spare port** (house verification style), the evening before go-live:
  - replay one recent day's recorded ticks or bars through the running app;
  - check that every job ran, every leg row and alert is right, and a restart mid-day resumes cleanly.
- **Go-live:**
  - run the portfolio script (₹3,00,000);
  - enable the strategy and **arm it** from the Strategies page;
  - confirm the 08:45 pre-flight alert is silent.
- **First market day:** watch the 09:20 mark, the first trigger and the 09:25 exit on the page. After that it runs unattended.
- **Rollback:** disarm. It journals but places nothing. **As built, an open leg is NOT sold while unarmed** (see section 10.2) -- disarming freezes held legs and the exit job raises its stuck alert. To get out of a held leg, either re-arm, or close it by hand on Positions. Disabling also freezes, and history stays.

## 8. What done looks like

- **Every trading day:**
  - a MARK session row;
  - two leg rows, or a recorded reason for fewer;
  - every filled leg ends `EXITED`/`STOPPED` by 09:25 next day, or raises an alert.
- **No human step** between go-live and a disarm.
- **Weekly:** the page shows live P&L next to the backtest's expectation and the fill-vs-trigger gap, so whether this paper version tracks Sanket's numbers is a measurement, not a hope.

## 9. Not in scope (for now)

- The drawdown rule, trend filter or any parameter change from the research (D1).
- BANKNIFTY / SENSEX versions.
- Real orders. Never: see `CLAUDE.md` §1. Nothing here adds a Dhan URL; `/optionchain` and `/charts/historical` are already allowlisted.
- Telegram control commands for this strategy (arming stays on the page).

---

## 10. As built (2026-12-18)

### 10.1 Commits on `feature/btst-options`

| Commit | Phase |
|---|---|
| `ca43530` | 1 -- skeleton: YAML, module hooks, visible and OFF |
| `f4460c9` | 2 -- tables (one migration), the pure rules, the leg state machine, the journal |
| `86dc8a7` | 3 -- 08:45 pre-flight, 09:20 mark from the option chain, feed pins |
| `8bfa365` | 4 -- `btst-options-legs` watcher (500 ms): triggers and stops; the 09:25 defended exit; the 15:30 close-out |
| `67eb7ac` | 5 -- parity: 40 backtest days replayed through the live rules, 41 tests; a 1.4x trigger matches 10 of 30 (negative control) |
| `fc80713` | 6 -- three alert rules, `/api/btst-options/*`, the `/btst-options` page (six tabs) |
| `6af9dcc` | sidebar fix found in the rehearsal (`/btst` lit up on `/btst-options`) |

Full suite at `fc80713`: 1,590 passed, 9 failed, all 9 failing on `main` too
(the IPO GMP fixtures, `test_near_future_is_the_front_month`, and the
order-dependent `test_alerts` dispatcher test). Safety suites pass; no Dhan URL
was added.

### 10.2 Where it differs from the plan above

- **Unarmed exits are journalled, not executed.** The plan said open legs still
  exit when disarmed. As built it follows BTST Overnight's precedent: unarmed
  places NO order, buy or sell, and the stuck-exit alert fires. Chosen because
  "unarmed places nothing" is the guarantee every other module gives; the
  rollback text above is updated. **Confirmed by the operator on 2026-12-18:
  keep it this way.**
- **Live fills pay the far side of the book**, not the trigger: a MARKET order is
  sent when the LTP reaches the trigger (there is no stop-order type in the
  paper engine). The backtest assumed the fill at the trigger; the Performance
  tab shows the gap ("fill vs trigger") as the measurement it is.

### 10.3 Rehearsal -- what was and was not checked

Checked, on port 24611 with a scratch database and the synthetic feed (never
touching :24601 or its data):
- the migration applies to a **copy of the live database**; the portfolio
  script creates the Rs 3,00,000 book there and a second run leaves it
  unchanged; on that copy only the new book runs `nse-btst-options` (the
  default portfolio's "attach every strategy" seeding runs only on a first
  start with NO portfolios, so the live Main book is not affected);
- the app starts clean, `btst-options-legs` is running and EXPECTED on the
  system health page, enable and arm work through the Strategies API, every
  endpoint answers, all six tabs render with no console error, the alert
  catalogue shows the three new rules on this page only, and the 15:30
  close-out ran on its own at 23:10.

NOT checked, and the first market day is therefore the first real test of it:
- a replay of a recorded day's ticks through the RUNNING app, and a restart
  mid-day (the plan asked for both). The rules and the state machine are
  covered by the parity and execution tests, not by a live run;
- the 08:45 pre-flight and the 09:20 mark against Dhan's real option chain
  (market closed; synthetic feed).

### 10.4 Go-live checklist (the operator's)

1. Decide merge-or-run-branch; the live :24601 app runs `main`. Merge
   `feature/btst-options` into `main` (or run the app from this worktree).
2. Stop the app, back up `backend/data/paper_trading.db`, run
   `CONFIG_PATH=conf .venv/bin/alembic upgrade head`.
3. `CONFIG_PATH=conf .venv/bin/python scripts/create_btst_options_portfolio.py`
   (`--dry-run` first if you like).
4. Start the app. Strategies page: enable **BTST Options (Sanket)**, then arm it.
5. System Health: `btst-options-legs` running and expected.
6. Next trading day: 08:45 pre-flight (no alert = OK), 09:20 mark (two legs or
   a reason), and watch the first trigger and the next 09:25 exit on
   `/btst-options`.

### 10.5 The Christmas-Day sale, and the fix (2026-12-28)

On 2026-12-25 (NSE closed) the 09:25 exit sold 325 of NIFTY 29 DEC 25300 PUT
at Rs 120.41 at 10:06. The holiday guard relied on the 09:20 mark having
recorded "no session", and no mark ran that day.

- **The exit now proves the session itself**: every due contract has a last
  trade stamped today by the exchange (`ltt`), or NIFTY has bars for today and
  the quote is fresh. No proof means hold, alert, and ask again.
- **A holiday is not a late exit**: the due date moves to the next session.
- **The trigger and the stop use the same `ltt` check.**
- **Missed marks are counted from the first completed MARK.** Counting any run
  reported 2026-12-18 (switched on at 23:29) as missed, over and over.
- **The trade was corrected in the live database** at the operator's request:
  order 90 is CANCELLED with the reason and its original fills in its event,
  its cash and charges are reversed by two new ledger entries, and position 44
  is open again. A backup was taken first
  (`paper_trading.db.backup-before-void-order90-20261228-085543`).
